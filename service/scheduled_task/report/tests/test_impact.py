"""影响时长分析（详情口径）的自检（纯 Python，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_impact`

**不依赖外部数据/网络**。覆盖：

1. **单位解析**：平台给的是可读串（`'0天 0小时 19分钟'`，空格有无不稳定），
   按天/小时/分钟/秒累加成分钟；认不出必须是 `None` 而不是 0（0 与"没填"不能混）。
2. **降级**：有效样本 < 3 时 `available=False` 并给出「X/N 单有值」。
3. **分布与矩阵**：直方图计数之和 = 有效单数；级别矩阵只统计有级别的行。
4. **长尾单**：按影响时长降序、最多 5 条，字段按声明截断。
5. **成因按单首命中**：一张单只投 1 票。
6. **分位口径**与 pandas 默认一致（与第 4 章可并读）。
"""

import json

import pandas as pd

from service.scheduled_task.report.common import _IMPACT_LADDER
from service.scheduled_task.report.impact import (
  LONG_TAIL_TOP, _IMPACT_LABELS, _impact_bin, _parse_minutes, _quantile, analyze,
  analyze_high_level,
)


def _row(no: str, dur, **fields) -> dict:
  f = {'影响时长': dur, '事件名称': f'事件{no}', '原因分析': '空调停机',
       '处理过程': '现场检查并重启', '处理结果': '已恢复'}
  f.update(fields)
  return {'ticketNo': no, 'fields': f}


def _details(rows: list[dict]) -> dict:
  return {'rows': rows}


def test_parse_minutes_variants():
  assert _parse_minutes('0天0小时3分钟') == 3.0
  assert _parse_minutes('0天 0小时 19分钟') == 19.0      # 空格有无不稳定
  assert _parse_minutes('1天2小时30分钟') == 1590.0
  assert _parse_minutes('2小时') == 120.0
  assert _parse_minutes('0天0小时30秒') == 0.5
  assert _parse_minutes('0天0小时0分钟') == 0.0           # 真实的 0，不是缺失
  assert _parse_minutes('') is None
  assert _parse_minutes(None) is None
  assert _parse_minutes('19') is None                     # 裸数字不猜单位
  assert _parse_minutes('未填写') is None


def test_quantile_matches_pandas():
  vals = [3, 19, 47, 200, 1500, 4000]
  s = pd.Series(vals)
  for q in (0.5, 0.9):
    assert _quantile(vals, q) == round(float(s.quantile(q)), 1), (q, _quantile(vals, q))


def test_degrade_below_min_valid():
  out = analyze(_details([_row('T-1', '0天0小时1分钟'), _row('T-2', '未填写'),
                          _row('T-3', '')]))
  assert out['available'] is False and out['valid'] == 1 and out['n'] == 3, out
  assert '1/3' in out['reason'], out


def test_hist_sum_and_level_matrix():
  det = _details([
    _row('T-1', '0天0小时10分钟', 级别='3'),
    _row('T-2', '0天0小时50分钟', 级别='3'),
    _row('T-3', '0天3小时0分钟', 级别='4'),
    _row('T-4', '2天0小时0分钟', 级别=''),        # 无级别：进整体分布、不进矩阵
  ])
  out = analyze(det)
  assert out['available'] and out['valid'] == 4
  assert sum(out['hist']['counts']) == 4, out['hist']
  bl = out['by_level']
  assert bl['levels'] == ['3级', '4级'], bl['levels']
  assert sum(sum(r) for r in bl['matrix']) == 3, bl['matrix']
  assert [r['单数'] for r in bl['stats']] == [2, 1], bl['stats']
  # 占比分母是「有级别的行数」（3 单，不含无级别的 T-4），合计 100 —— 与第 4 章验收口径同构
  assert [r['占比'] for r in bl['stats']] == [66.7, 33.3], bl['stats']
  assert sum(r['占比'] for r in bl['stats']) == 100


def test_long_tail_sorted_and_truncated():
  rows = [_row(f'T-{i}', f'0天0小时{i}分钟') for i in range(1, 9)]
  rows.append(_row('T-X', '3天0小时0分钟', 处理过程='过' * 500))
  out = analyze(_details(rows))
  tail = out['long_tail']
  assert len(tail) == LONG_TAIL_TOP, len(tail)
  assert tail[0]['编号'] == 'T-X' and tail[0]['影响时长'] == '3天0小时0分钟'
  assert len(tail[0]['过程摘要']) == 200
  mins = [int(t['影响时长'].replace('0天0小时', '').replace('分钟', ''))
          for t in tail[1:]]
  assert mins == sorted(mins, reverse=True), mins


def test_causes_count_tickets_not_hits():
  det = _details([
    _row('T-1', '0天0小时5分钟', 原因分析='厂家备件未到，供应商发货延迟'),
    _row('T-2', '0天0小时6分钟', 原因分析='机房漏水'),
    _row('T-3', '0天0小时7分钟', 原因分析='未说明'),
  ])
  causes = analyze(det)['causes']
  assert causes.get('厂家/备件/更换') == 1, causes
  assert causes.get('温度/湿度/漏水') == 1, causes
  assert causes['可归类'] == 2 and causes['未归入'] == 1, causes


def test_impact_bands_match_color_ladder():
  """影响时长 5 档（左闭右开）与 `common._IMPACT_LADDER` 的 5 色**一一对应**。

  档数多于色数时 `_stacked_barh` 会循环取色 → 最慢一档拿到最冷的深蓝（2026-10-29 用户
  直接指定了这 5 个色值，别再换）；档数少了则末端颜色根本用不上。
  """
  assert len(_IMPACT_LABELS) == len(_IMPACT_LADDER) == 5, (_IMPACT_LABELS, _IMPACT_LADDER)
  assert _IMPACT_LADDER == ('#3561A7', '#80B2D3', '#D9F0F6', '#EC7743', '#CB2920'), \
    _IMPACT_LADDER
  # 边界左闭右开：30 分钟落第二档、24 小时落最后一档（与验收口径的切法一致）
  assert _impact_bin(0) == '≤30分' and _impact_bin(29.9) == '≤30分'
  assert _impact_bin(30) == '30分-2时'
  assert _impact_bin(1439.9) == '8-24时' and _impact_bin(1440) == '>1天'
  assert _impact_bin(24 * 60 * 30) == '>1天'


def test_short_pct_uses_hour_boundary():
  det = _details([_row('T-1', '0天0小时59分钟'), _row('T-2', '0天1小时0分钟'),
                  _row('T-3', '0天0小时30分钟')])
  out = analyze(det)
  assert out['short_pct'] == 66.7, out['short_pct']


def test_high_level_degraded_on_empty_or_errors():
  assert analyze_high_level(None) == {'available': False, 'n': 0}
  assert analyze_high_level([]) == {'available': False, 'n': 0}
  only_err = [{'ticketNo': 'X', 'error': 'boom'}, {'ticketNo': 'Y', 'fields': {}}]
  assert analyze_high_level(only_err) == {'available': False, 'n': 0}


def test_high_level_sort_stats_and_errors_skipped():
  rows = [
    _row('T-5', '1天0小时0分钟', 级别='2'),
    _row('T-1', '0天0小时30分钟', 级别='1'),
    _row('T-3', '0天2小时0分钟', 级别='0'),
    {'ticketNo': 'T-E', 'error': '取数失败', 'fields': {'影响时长': '1天0小时0分钟'}},
    _row('T-2', '0天0小时5分钟', 级别='0'),
    _row('T-4', '', 级别='1'),
    _row('T-6', '', 级别=''),
  ]
  out = analyze_high_level(rows)
  assert out['available'] and out['n'] == 6, out
  assert out['missing_duration'] == 2, out['missing_duration']
  # 级别 0 级优先 → 同级别按时长降序、缺时长排后 → 未标注最末
  assert [r['编号'] for r in out['rows']] == [
    'T-3', 'T-2', 'T-1', 'T-4', 'T-5', 'T-6'], [r['编号'] for r in out['rows']]
  lv = out['level_counts']
  assert [r['类别'] for r in lv] == ['0级', '1级', '2级', '未标注'], lv
  assert [r['单数'] for r in lv] == [2, 2, 1, 1], lv
  assert lv[0]['占比'] == '33.3%' and lv[2]['占比'] == '16.7%', lv
  bands = out['duration_bands']
  assert [r['类别'] for r in bands] == list(_IMPACT_LABELS), bands
  assert [r['单数'] for r in bands] == [1, 1, 1, 0, 1], bands   # 5/30/120/>1天，0 单档位照列
  assert 'specialty' not in out and 'parks' not in out, list(out)
  causes = out['causes']
  assert causes['可归类'] + causes['未归入'] == 6, causes


def test_high_level_specialty_parks_and_input_untouched():
  r1 = _row('T-1', '0天0小时10分钟', 级别='0', 专业='制冷')
  r1['park'] = '廊坊园区'
  r2 = _row('T-2', '0天0小时20分钟', 级别='1', 专业='配电')
  r2['park'] = '廊坊园区'
  r3 = _row('T-3', '0天0小时30分钟', 级别='1')
  rows = [r1, r2, r3]
  before = json.dumps(rows, ensure_ascii=False, sort_keys=True)
  out = analyze_high_level(rows)
  assert json.dumps(rows, ensure_ascii=False, sort_keys=True) == before, '入参被修改'
  sp = out['specialty']
  assert {r['类别']: r['单数'] for r in sp} == {'制冷': 1, '配电': 1, '未标注': 1}, sp
  parks = out['parks']
  assert {r['类别']: r['单数'] for r in parks} == {'廊坊园区': 2, '未标注': 1}, parks
  assert out['rows'][0]['园区'] == '廊坊园区', out['rows'][0]
  assert out['rows'][0]['专业'] == '制冷', out['rows'][0]


def test_high_level_decodes_specialty_and_park_names():
  """平台码值专业（1/2/4/8）与法人主体园区名解码成短名；未登记/中文/未知原样透传。"""
  rows = [
    _row('RZKJ-FS-0001', '0天0小时10分钟', 级别='0', 专业='2'),
    _row('RZKJ-LF-0002', '0天0小时20分钟', 级别='1', 专业='1'),
    _row('RZKJ-ZZ-0003', '0天0小时30分钟', 级别='1', 专业='9'),
    _row('T-5', '0天0小时40分钟', 级别='2', 专业='制冷'),
  ]
  rows[0]['park'] = '广东润惠科技发展有限公司'
  rows[1]['park'] = '润泽科技发展有限公司'
  rows[2]['park'] = '未知公司'
  rows[3]['park'] = '廊坊园区'
  before = json.dumps(rows, ensure_ascii=False, sort_keys=True)
  out = analyze_high_level(rows)
  assert json.dumps(rows, ensure_ascii=False, sort_keys=True) == before, '入参被修改'
  by_no = {r['编号']: r for r in out['rows']}
  assert by_no['RZKJ-FS-0001']['专业'] == '制冷', by_no['RZKJ-FS-0001']
  assert by_no['RZKJ-FS-0001']['园区'] == '佛山园区', by_no['RZKJ-FS-0001']
  assert by_no['RZKJ-LF-0002']['专业'] == '供配电', by_no['RZKJ-LF-0002']
  assert by_no['RZKJ-LF-0002']['园区'] == '廊坊园区', by_no['RZKJ-LF-0002']
  assert by_no['RZKJ-ZZ-0003']['专业'] == '专业9', by_no['RZKJ-ZZ-0003']
  assert by_no['RZKJ-ZZ-0003']['园区'] == '未知公司', by_no['RZKJ-ZZ-0003']
  assert by_no['T-5']['专业'] == '制冷', by_no['T-5']
  assert by_no['T-5']['园区'] == '廊坊园区', by_no['T-5']
  spec = {r['类别']: r['单数'] for r in out['specialty']}
  assert spec == {'制冷': 2, '供配电': 1, '专业9': 1}, spec
  parks = {r['类别']: r['单数'] for r in out['parks']}
  assert parks == {'佛山园区': 1, '廊坊园区': 2, '未知公司': 1}, parks


def test_high_level_render_table_one_row_per_dimension():
  """第 9 章分布统计表：一个维度一行（维度 | 分布），不逐类别展开。"""
  from types import SimpleNamespace
  from service.scheduled_task.report.render import _high_level_block
  rows = [
    _row('T-1', '0天0小时10分钟', 级别='0', 专业='2', 原因分析='机房漏水'),
    _row('T-2', '0天1小时30分钟', 级别='1', 专业='1', 原因分析='空调停机'),
    _row('T-3', '0天0小时20分钟', 级别='1', 专业='1', 原因分析='空调停机'),
  ]
  for r in rows:
    r['park'] = '润泽科技发展有限公司'
  ctx = SimpleNamespace(details={'high_level': analyze_high_level(rows)}, appendix=[])
  html = _high_level_block(ctx)
  assert '>维度<' in html and '>分布<' in html, html
  assert html.count('<td>级别</td>') == 1, html
  assert '>影响时长档位<' in html and '>专业<' in html and '>园区<' in html, html
  assert '0级 1（33.3%）' in html and '1级 2（66.7%）' in html, html
  assert '供配电 2（66.7%）、制冷 1（33.3%）' in html, html
  assert '廊坊园区 3（100%）' in html, html
  assert html.count('<td>成因归类（按单首命中）</td>') == 1, html
  assert '温度/湿度/漏水 1（33.3%）' in html, html


if __name__ == '__main__':
  tests = [(name, fn) for name, fn in sorted(globals().items())
           if name.startswith('test_') and callable(fn)]
  failed = 0
  for name, fn in tests:
    try:
      fn()
      print(f'  OK    {name}')
    except AssertionError as exc:
      failed += 1
      print(f'  FAIL  {name}: {exc}')
  print(f'\n{len(tests) - failed}/{len(tests)} 通过')
  raise SystemExit(1 if failed else 0)
