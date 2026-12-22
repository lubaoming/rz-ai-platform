"""事件工单报告统计的口径断言（纯 Python，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_event_compute`

**不依赖任何外部数据/网络** —— 用一份**合成的小数据集**，但刻意构造成能抓住已知坑的形状：

1. **"最多的那个"不能按编码位置取**（2026-10-15 事故）：样本里 `specialty` 最多的**不是**
   编码最小的（供配电），`level` 最多的**也不是**编码最大的（4级）—— 用位置下标取就会错。
2. **`checkEndApprove` 是 Python 字面量字符串**且允许为空 → 要能解析、也要能整体缺失时降级。
3. **重复问题聚类要去首尾空白**：样本里 `'X'` 与 `' X'` 各两条，不去空白会算成 2 类 4 单，
   去空白合并成 1 类 4 单。
4. **确定性**：同一份输入跑两次，结果必须逐字节一致。
"""

import json

import pandas as pd

from service.scheduled_task.report.common import _month_key_points
from service.scheduled_task.report.event_compute import (
  _diverse_detail_targets, compute_stats)

_WINDOW = {'cur': ('2026-10-05', '2026-10-11'), 'prev': ('2026-09-28', '2026-10-04')}

# 便于阅读：北京时间某天的某个钟点 → 毫秒时间戳
def _ms(day: str, hour: int = 8) -> int:
  ts = pd.Timestamp(f'2026-10-{day} {hour:02d}:00:00', tz='Asia/Shanghai')
  return int(ts.timestamp() * 1000)


def _accept(minutes: int, timeout: bool) -> str:
  """构造 `checkEndApprove` 的**真实形态**：Python 字面量字符串（不是 JSON，True 不是 true）。"""
  return str({'approveTime': minutes * 60000, 'timeOut': timeout})


def _fixture() -> pd.DataFrame:
  """8 行合成数据。每一列的分布都是刻意设计的（见模块 docstring）。"""
  return pd.DataFrame([
    # ticketNo        occur          projectName  dc       specialty level status  checkEndApprove
    ['T-1', _ms('05', 8),  'X',         'A分部',  1, 1, 1, _accept(1, True)],
    ['T-2', _ms('05', 9),  'X',         'A分部',  2, 2, 1, _accept(2, True)],
    ['T-3', _ms('05', 10), ' X',        'A分部',  2, 2, 1, _accept(3, False)],
    ['T-4', _ms('05', 11), ' X',        'A分部',  2, 2, 1, ''],
    ['T-5', _ms('05', 12), 'Y',         'A分部',  2, 2, 2, None],
    ['T-6', _ms('06', 8),  'Z',         'B分部',  4, 3, 1, ''],
    ['T-7', _ms('06', 9),  'W',         'B分部',  4, 3, 1, None],
    ['T-8', _ms('06', 10), 'V',         'B分部',  4, 4, 1, ''],
  ], columns=['ticketNo', 'occurrenceTime', 'projectName', 'dc', 'specialty', 'level',
              'status', 'checkEndApprove']).assign(
    companyName=['A园区'] * 5 + ['B园区'] * 3,
    deleteTime=0,                      # 真实数据里恒为 0（软删标记，不是恢复时间）
    createTime=lambda d: d['occurrenceTime'],
  )


def test_distributions():
  """分布本身：按**编码**排序（保证跨期显示顺序稳定），计数与占比要对。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  assert s['total'] == 8, s['total']
  # 日均按**统计期自然日**（7 天）算，不按"有单的 2 天"（否则与 7 天趋势图自相矛盾）
  assert s['daily_avg'] == 1.1, s['daily_avg']
  assert [(r['label'], r['count']) for r in s['level']] == [
    ('1级', 1), ('2级', 4), ('3级', 2), ('4级', 1)], s['level']
  assert [(r['label'], r['count']) for r in s['specialty']] == [
    ('供配电', 1), ('制冷', 4), ('智能化', 3)], s['specialty']
  assert s['park'][0]['name'] == 'A园区' and s['park'][0]['count'] == 5, s['park']


def test_prev_share_and_delta_pp():
  """跨期字段回归闸（2026-10-23 事故）：上期占比的分母是**上一期**，变化是百分点。

  解读层曾把「本期占比 40%」与「上期**计数** 27」相减写成「增加 13%」。这里锁住
  compute 产出的口径：本期 8 单/上期 6 单时，制冷占比 50% vs 66.7% → −16.7 个百分点，
  且 `delta_count` 与 `delta_pp` 是两个不同的量（不能互相冒充）。
  """
  df = _fixture()
  s = compute_stats(df, df.iloc[:6], _WINDOW)      # 上一期只取前 6 单
  chem = next(r for r in s['specialty'] if r['label'] == '制冷')
  assert chem['pct'] == 50, chem                     # 本期 4/8
  assert chem['prev_pct'] == 66.7, chem              # 上一期 4/6（不是 4/8，也不是计数 4）
  assert chem['delta_count'] == 0, chem
  assert chem['delta_pp'] == -16.7, chem
  park = {p['name']: p for p in s['park']}
  assert park['A园区']['prev_pct'] == 83.3, park['A园区']   # 5/6
  assert park['A园区']['delta_pp'] == -20.8, park['A园区']  # 62.5 − 83.3


def test_kpi_cards_pick_max_by_count():
  """**回归闸（2026-10-15 事故）**：卡片取"最多"必须按**计数**，不能按编码位置。

  样本刻意让"最多"既不落在编码首位、也不落在末位：
  specialty 最多的是 制冷(编码 2，既非首 1 也非末 4)；level 最多的是 2级(编码 2)。
  老实现用 `specialty[0]` / `level[-1]`，在这份数据上会分别答成 供配电 / 4级。
  """
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  for key, dist in (('top_level', s['level']), ('top_specialty', s['specialty'])):
    best = max(dist, key=lambda r: r['count'])
    card = s['kpi'][key]
    assert card['value'] == best['label'], f'{key} 卡片={card["value"]!r} 应为 {best["label"]!r}'
    assert str(best['count']) in card['sub'], f'{key} 卡片副标题没带计数: {card["sub"]!r}'
  # 具体值也钉死，防"以后改了样本却没人更新"
  assert s['kpi']['top_specialty']['value'] == '制冷', s['kpi']['top_specialty']
  assert s['kpi']['top_level']['value'] == '2级', s['kpi']['top_level']
  assert s['kpi']['park_top2']['value'] == '8', s['kpi']['park_top2']


def test_kpi_cards_agree_with_details():
  """卡片与明细/分布不能自相矛盾（事故的表现形式就是"卡片与正文打架"）。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  k = s['kpi']
  assert k['total']['value'] == str(s['total'])
  assert k['daily_avg']['value'] == str(s['daily_avg'])
  assert k['accept_timeout']['value'] == f"{s['accept']['timeout_rate']}%"
  assert k['repeat']['value'] == str(s['quality']['repeat_classes'])
  assert k['park_top2']['value'] == str(sum(p['count'] for p in s['park'][:2]))


def test_repeat_clustering_strips_whitespace():
  """重复问题聚类**要去首尾空白**：'X' 与 ' X' 是同一条告警的两种录入。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  assert s['quality']['repeat_classes'] == 1, s['quality']   # 不去空白会得 2
  assert s['quality']['repeat_n'] == 4, s['quality']         # 不去空白会得 4（但分两类）
  assert s['quality']['repeat_rate'] == 50.0, s['quality']
  assert s['repeat'][0]['name'] == 'X', s['repeat']


def test_repeat_parks_fallback_to_window_scope():
  """单园区列表不带 `companyName` → `涉及园区` 回退到 `window['scope']`（不能空白）。"""
  df = _fixture().drop(columns=['companyName'])
  s = compute_stats(df, pd.DataFrame(), {**_WINDOW, 'scope': '廊坊园区'})
  assert s['repeat'][0]['parks'] == ['廊坊园区'], s['repeat']


def test_repeat_parks_from_company_name_when_present():
  """有 `companyName`（全国口径）时按真实法人主体，不受 `scope` 影响。"""
  s = compute_stats(_fixture(), pd.DataFrame(), {**_WINDOW, 'scope': '全国各园区'})
  assert s['repeat'][0]['parks'] == ['A园区'], s['repeat']


def test_accept_duration_and_timeout():
  """验收时长解析（Python 字面量字符串）与超时率。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  a = s['accept']
  assert a['valid'] == 3, a            # 3 行有 approveTime
  assert a['p50'] == 2.0, a            # 1 / 2 / 3 分钟的中位数
  assert (a['timeout_n'], a['timeout_base']) == (2, 3), a
  assert a['timeout_rate'] == 66.7, a
  assert sum(a['hist']['counts']) == 3, a['hist']
  # 分组只包含**有验收数据**的级别：样本里 3级/4级 那几行 checkEndApprove 为空，故不出现
  # （箱线图按级别分组时同理——没有数据的组不该画出一个空箱体）
  assert a['by_level'] == {'1级': [1.0], '2级': [2.0, 3.0]}, a['by_level']


def test_level_duration_matrix_bands_and_boundaries():
  """级别 × 验收时长：矩阵只含有验收数据的级别、等级段对比由平台算好、档位边界左闭右开。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  ld = s['level_duration']
  assert ld['bins'] == ['≤30分', '30分-2时', '2-8时', '8-24时', '1-3天', '>3天'], ld['bins']
  # 1/2/3 分钟都在第一档；3级/4级没有验收数据 → 矩阵里整行 0
  first = ld['bins'].index('≤30分')
  assert [row[first] for row in ld['matrix']] == [1, 2, 0, 0], ld['matrix']
  assert [r['级别'] for r in ld['by_level']] == ['1级', '2级'], ld['by_level']
  assert [r['单数'] for r in ld['by_level']] == [1, 2], ld['by_level']
  # 2级的两单：1 超时 / 2 有超时标记 → 50%
  assert ld['by_level'][1]['超时率'] == 50, ld['by_level'][1]
  # 等级段：1-2 级 3 单全中；3-4 级无数据 → 不出这一段
  assert [b['等级段'] for b in ld['bands']] == ['1-2级'], ld['bands']
  band = ld['bands'][0]
  assert (band['单数'], band['超时单数'], band['超时率']) == (3, 2, 66.7), band


def test_level_duration_bins_are_data_driven():
  """档位按实测分布定（一周 165 单里 156 单都 >8 小时）：8 小时以上要再拆开，不能只剩一档。"""
  from service.scheduled_task.report.event_compute import _level_dur_bin
  cases = [(0, '≤30分'), (29.9, '≤30分'), (30, '30分-2时'), (119, '30分-2时'),
           (120, '2-8时'), (479, '2-8时'), (480, '8-24时'), (1439, '8-24时'),
           (1440, '1-3天'), (4319, '1-3天'), (4320, '>3天'), (100000, '>3天')]
  for minutes, want in cases:
    assert _level_dur_bin(minutes) == want, (minutes, _level_dur_bin(minutes), want)


def test_level_duration_degrades_without_accept():
  """没有可解析的验收时长 → 联合分析整体留空（渲染层不出表，facts 也不给空句）。"""
  df = _fixture()
  df['checkEndApprove'] = ''
  s = compute_stats(df, pd.DataFrame(), _WINDOW)
  ld = s['level_duration']
  assert ld['levels'] == [] and ld['matrix'] == [] and ld['by_level'] == [], ld


def test_reject_rate():
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  assert s['quality']['reject_n'] == 1, s['quality']
  assert s['quality']['reject_rate'] == 12.5, s['quality']


def test_deterministic():
  """同一份输入 → 结果逐字节一致（"固定口径"的底线）。"""
  a = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  b = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  assert json.dumps(a, sort_keys=True, ensure_ascii=False) == \
         json.dumps(b, sort_keys=True, ensure_ascii=False)


def test_empty_accept_column_degrades():
  """`checkEndApprove` 整列缺失/全空 → 标"数据不可得"，**不崩、不编**。"""
  df = _fixture()
  df['checkEndApprove'] = None
  s = compute_stats(df, pd.DataFrame(), _WINDOW)
  a = s['accept']
  assert a['available'] is False, a
  assert a['valid'] == 0 and a['timeout_rate'] is None, a
  assert sum(a['hist']['counts']) == 0, a['hist']
  assert a['by_level'] == {}, a['by_level']
  assert s['kpi']['accept_timeout']['value'] == '—', s['kpi']['accept_timeout']
  # 其余统计不受影响
  assert s['total'] == 8 and s['kpi']['top_specialty']['value'] == '制冷'


def test_trend_uses_full_window_axis():
  """趋势按**窗口完整日期轴**：10-07 之后没单也要补 0，否则两条线按各自日期集合错位。

  2026-10-15 事故：本期 6 天有单、上一期 7 天，`labels` 与 `prev` 长度不同，
  图表和「上一期同日」表格整体错位，正文据此写出了反向的大小关系。
  """
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  t = s['trend']
  assert len(t['labels']) == 7 and len(t['cur']) == 7 and len(t['prev']) == 7, t
  assert t['labels'] == ['10-05', '10-06', '10-07', '10-08', '10-09', '10-10', '10-11'], t
  assert t['cur'] == [5, 3, 0, 0, 0, 0, 0], t['cur']
  assert sum(t['cur']) == s['total'], t
  assert t['prev_days'] == ['2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01',
                            '2026-10-02', '2026-10-03', '2026-10-04'], t['prev_days']


def test_without_prev_period():
  """没有上一期数据（首次跑/上期无记录）→ 环比为空、园区上期为 0，不崩。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  assert s['prev_total'] == 0, s['prev_total']
  assert s['mom']['pct'] is None, s['mom']
  assert all(p['prev'] == 0 for p in s['park']), s['park']
  assert s['kpi']['mom']['value'] == '—', s['kpi']['mom']


def test_scorecard_dimensions_and_meanings():
  """综合评分：5 个业务维度、0~100、含义非空，且与本章统计口径同源。"""
  s = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)
  sc = s['scorecard']
  assert [r['维度'] for r in sc['rows']] == \
         ['规模控制', '响应时效', '处置质量', '重复管控', '建单及时'], sc
  assert len(sc['cur']) == len(sc['prev']) == 5, sc
  assert all(0 <= v <= 100 for v in sc['cur'] + sc['prev']), sc
  assert all(r['含义'].strip() for r in sc['rows']), sc
  # 分数与统计值一致：响应时效 = 100 − 0.6×验收超时率（下限 40）；处置质量 = 100 − 驳回率；
  # 重复管控 = 100 − 重复占比（round 到一位，整数不带小数）
  assert sc['cur'][1] == round(max(40.0, 100 - 0.6 * s['accept']['timeout_rate']), 1), sc
  assert sc['cur'][2] == round(100 - s['quality']['reject_rate'], 1), sc
  assert sc['cur'][3] == round(100 - s['quality']['repeat_rate'], 1), sc
  # 建单及时：样本 createTime == occurrenceTime → P90 0 小时 → 满分
  assert sc['cur'][4] == 100, sc
  # 无上一期：规模控制不扣分；上一期没有验收数据 → 超时率拿不到记 0 分（不是满分）
  assert sc['rows'][0]['本期'] == 100 and sc['rows'][0]['上一期'] == 100, sc
  assert sc['rows'][1]['上一期'] == 0, sc
  # 上一期无建单延迟数据 → 同样记 0 分（不是满分）
  assert sc['rows'][4]['本期'] == 100 and sc['rows'][4]['上一期'] == 0, sc
  # 每行并列真实指标文案（趋势参考表用，与评分同源）
  assert all(r.get('本期数据') and r.get('上一期数据') for r in sc['rows']), sc
  assert sc['rows'][0]['本期数据'] == f"{s['total']} 起", sc
  assert sc['rows'][1]['本期数据'] == f"验收超时率 {s['accept']['timeout_rate']}%", sc
  assert sc['rows'][2]['本期数据'] == f"驳回率 {s['quality']['reject_rate']}%", sc
  assert sc['rows'][3]['本期数据'] == f"重复告警占比 {s['quality']['repeat_rate']}%", sc
  assert sc['rows'][4]['本期数据'] == '建单延迟 P90 0 小时', sc


def _lag_fixture() -> pd.DataFrame:
  """在 `_fixture()` 上改 `createTime` 造建单延迟：5 档 + 负值 + 缺失 + 空部门。

  T-1 0.5h / T-2 2h / T-3 30h / T-4 100h（部门置空）/ T-5 500h /
  T-6 48h / T-7 -1h（补录脏数据）/ T-8 缺 createTime。
  """
  df = _fixture().copy()
  hours = [0.5, 2, 30, 100, 500, 48, -1, None]
  df['createTime'] = [occ + int(h * 3600000) if h is not None else float('nan')
                      for occ, h in zip(df['occurrenceTime'], hours)]
  df.loc[df['ticketNo'] == 'T-4', 'dc'] = ''
  return df


def test_entry_lag_block():
  """建单延迟（建单时间 − 事件发生时间）：5 档、负值/缺失剔除、超 1 天与按部门。"""
  s = compute_stats(_lag_fixture(), pd.DataFrame(), _WINDOW)
  lag = s['entry_lag']
  assert lag['valid'] == 6 and lag['invalid_n'] == 1 and lag['missing_n'] == 1, lag
  assert lag['bins'] == ['≤1时', '1-24时', '1-3天', '3-7天', '>7天'], lag
  assert lag['counts'] == [1, 1, 2, 1, 1], lag
  assert lag['p90'] == 300.0, lag          # 0.9 分位落在 100 与 500 之间
  assert lag['over_1d_n'] == 4, lag        # 30h + 48h + 100h + 500h
  assert lag['over_1d_rate'] == 66.7, lag  # 4 / 6
  by_dc = lag['over_1d_by_dc']
  assert [r['dc'] for r in by_dc] == ['A分部', 'B分部', '未标注'], by_dc
  assert [r['n'] for r in by_dc] == [2, 1, 1], by_dc
  assert by_dc[0]['rate'] == 33.3, by_dc
  # 综合评分「建单及时」：P90 300 小时 → 最长档 40 分（≤1h 100 / ≤24h 85 / ≤72h 70 / ≤168h 55）
  row = next(r for r in s['scorecard']['rows'] if r['维度'] == '建单及时')
  assert row['本期'] == 40, row
  assert row['本期数据'] == '建单延迟 P90 12.5 天', row


def test_kpi_entry_lag_p90():
  """KPI 卡片：P90 可读串 + 超 1 天单量/占比；建单延迟全 0 时仍出卡（0 小时）。"""
  s = compute_stats(_lag_fixture(), pd.DataFrame(), _WINDOW)
  card = s['kpi']['entry_lag_p90']
  assert card['value'] == '12.5 天', card   # 300 小时
  assert card['sub'] == '超 1 天 4 单（66.7%）', card
  zero = compute_stats(_fixture(), pd.DataFrame(), _WINDOW)['kpi']['entry_lag_p90']
  assert zero['value'] == '0 小时', zero
  assert zero['sub'] == '超 1 天 0 单（0.0%）', zero


def test_month_key_points():
  """年度趋势关键点：峰值/谷值/次高/同比回落（绘图标签与图注共用口径）。"""
  labels = [f'{i + 1}月' for i in range(12)]
  # 2026 真实形状：峰值 8 月、谷值 2 月、次高 11 月、回落 12 月
  cur = [548, 453, 496, 567, 599, 700, 774, 994, 932, 891, 984, 530]
  prev = [136, 141, 135, 153, 222, 241, 302, 391, 450, 425, 379, 561]
  kp = _month_key_points({'labels': labels, 'cur': cur, 'prev': prev})
  assert kp['peak'] == [7] and kp['trough'] == [1], kp
  assert kp['second'] == 10 and kp['declines'] == [11], kp
  assert kp['has_zero'] is False
  # 存在零单月 → 不标谷值；峰值并列全列；次高跳过峰/谷取最早
  kp = _month_key_points({'labels': labels, 'cur': [0, 5, 5, 0, 8, 8, 6, 1, 1, 3, 3, 4],
                          'prev': [0] * 12})
  assert kp['peak'] == [4, 5] and kp['trough'] == [] and kp['second'] == 6, kp
  assert kp['declines'] == [] and kp['has_zero'] is True
  # 多回落月
  kp = _month_key_points({'labels': labels, 'cur': [5, 3, 2, 1], 'prev': [4, 4, 4, 4]})
  assert kp['declines'] == [1, 2, 3], kp
  # 全部相等 → 无峰谷次高
  kp = _month_key_points({'labels': labels, 'cur': [5, 5, 5], 'prev': [5, 5, 5]})
  assert kp['peak'] == [] and kp['trough'] == [] and kp['second'] is None, kp
  # 空输入
  kp = _month_key_points({})
  assert kp == {'peak': [], 'trough': [], 'second': None, 'declines': [], 'has_zero': False}


def test_diverse_detail_targets():
  """代表单跨（园区×专业）分桶轮询：每轮每桶最多 1 条、上限 cap、确定性。"""
  df = pd.DataFrame([
    ['T-1', 'A园区', 1],
    ['T-2', 'A园区', 1],
    ['T-3', 'A园区', 2],
    ['T-4', 'B园区', 2],
    ['T-6', 'B园区', 4],
  ], columns=['ticketNo', 'companyName', 'specialty'])
  repeat = [
    {'ticketNo': 'T-1', 'count': 50},
    {'ticketNo': 'T-4', 'count': 40},
    {'ticketNo': 'T-2', 'count': 30},   # 与 T-1 同桶（A园区, 供配电）
    {'ticketNo': 'T-3', 'count': 20},
    {'ticketNo': 'T-6', 'count': 10},
  ]
  picked = _diverse_detail_targets(df, repeat, cap=20)
  # 桶总次数：A/供配电 80 > B/制冷 40 > A/制冷 20 > B/智能化 10
  # 首轮每桶各取 1 条，次轮再回到 A/供配电 取 T-2
  assert picked == ['T-1', 'T-4', 'T-3', 'T-6', 'T-2'], picked
  assert _diverse_detail_targets(df, repeat, cap=2) == ['T-1', 'T-4']
  assert _diverse_detail_targets(df, []) == []
  # 单园区取数没有 companyName → 回退 park_label 作园区名
  no_park = df[['ticketNo', 'specialty']]
  assert _diverse_detail_targets(no_park, repeat[:2], park_label='廊坊园区') == ['T-1', 'T-4']
  # 上限 20：孤桶超过 20 个时只取前 20
  big = pd.DataFrame([[f'N{i}', f'P{i}', 2] for i in range(25)],
                     columns=['ticketNo', 'companyName', 'specialty'])
  rep = [{'ticketNo': f'N{i}', 'count': 30 - i} for i in range(25)]
  out = _diverse_detail_targets(big, rep, cap=20)
  assert len(out) == 20 and out[0] == 'N0' and out[-1] == 'N19', out


def test_detail_targets_monthly_yearly_sample_weekly_keeps_order():
  """月报/年度 detail_targets 按（园区×专业）分桶轮询；周报保持代表单原顺序。"""
  rows = []

  def add(no, name, park, spec):
    rows.append({
      'ticketNo': no, 'occurrenceTime': _ms('05', 8), 'projectName': name,
      'dc': 'A分部', 'specialty': spec, 'level': 2, 'status': 1,
      'checkEndApprove': '', 'companyName': park, 'deleteTime': 0,
      'createTime': _ms('05', 8),
    })

  for no in ('T1', 'T2'):
    add(no, 'A', 'P园区', 1)
  for no in ('T3', 'T3b', 'T4', 'T4b'):
    add(no, 'B', 'P园区', 2)          # B 跨园区，代表单取最小 ticketNo 'T3'（P园区, 制冷）
  add('T4c', 'B', 'Q园区', 2)
  rows[-1]['companyName'] = 'Q园区'
  for no in ('T6', 'T6b', 'T6c'):
    add(no, 'D', 'P园区', 2)
  for no in ('T5', 'T5b'):
    add(no, 'C', 'Q园区', 4)
  df = pd.DataFrame(rows)

  weekly = compute_stats(df, pd.DataFrame(), dict(
    _WINDOW, period='weekly', scope='全国各园区'))
  assert weekly['detail_targets'] == ['T3', 'T6', 'T1', 'T5'], weekly['detail_targets']
  monthly = compute_stats(df, pd.DataFrame(), {
    'period': 'monthly', 'scope': '全国各园区',
    'cur': ('2026-10-05', '2026-10-11'), 'prev': ('2026-09-28', '2026-10-04')})
  assert monthly['detail_targets'] == ['T3', 'T1', 'T5', 'T6'], monthly['detail_targets']
  yearly = compute_stats(df, pd.DataFrame(), {
    'period': 'yearly', 'scope': '全国各园区',
    'cur': ('2026-01-01', '2026-12-31'), 'prev': ('2025-01-01', '2025-12-31')})
  assert yearly['detail_targets'] == ['T3', 'T1', 'T5', 'T6'], yearly['detail_targets']


def _topic_fixture() -> pd.DataFrame:
  """8 行事件名称：覆盖多个专业 + 其他兜底 + 空名称未标注。"""
  df = _fixture()
  df['projectName'] = ['冷通道温度过高', '冷通道温度过高', '冷通道温度过低',
                       '蓄电池单体电压偏低', 'UPS输出中断', '无法归类的怪名字', '', '消防主机火警']
  return df


def test_event_topic_classification_samples():
  """事件名称 →（专业, 事件一级）关键词首命中：覆盖 7 专业 + 顺序不误归类 + 兜底。"""
  from service.scheduled_task.report.common import event_topic_of
  samples = [
    ('柴油发电机组启动失败', ('供配电', '柴油发电机组')),
    ('柴发市电中断停机', ('供配电', '柴油发电机组')),
    ('蓄电池单体电压偏低', ('供配电', '蓄电池')),
    ('电池内阻异常告警', ('供配电', '蓄电池')),
    ('UPS输出中断', ('供配电', '不间断电源')),
    ('ups故障切换失败', ('供配电', '不间断电源')),
    ('STS旁路异常', ('供配电', '不间断电源')),
    ('变压器温度过高', ('供配电', '变压器')),
    ('市电中断告警', ('供配电', '市政供电')),
    ('列头柜A相电流过高', ('供配电', '列头柜')),
    ('CDU泵故障', ('制冷', '冷板液冷')),
    ('浸没式液冷异常', ('制冷', '浸没液冷')),
    ('氟泵一体机故障', ('制冷', '氟泵一体机')),
    ('氟泵多联机组故障', ('制冷', '氟泵多联（相变冷却）')),
    ('恒湿机加湿异常', ('制冷', '恒湿机')),
    ('冷冻水出水温度高', ('制冷', '冷源（水冷系统）')),
    ('冷却塔风扇故障', ('制冷', '冷源（水冷系统）')),
    ('精密空调压缩机故障', ('制冷', '末端精密空调')),
    ('风墙送风温度异常', ('制冷', '末端精密空调')),
    ('PDU支路电流过低', ('供配电', 'PDU')),
    ('机柜A路掉电', ('供配电', 'PDU')),
    ('10KV配电柜故障', ('供配电', '中压配电')),
    ('低压配电柜跳闸', ('供配电', '低压配电')),
    ('ATS切换失败', ('供配电', '低压配电')),
    ('冷通道温度过高', ('温湿度', '冷通道温湿度传感器')),
    ('B1M2-4F湿度偏低', ('温湿度', '冷通道温湿度传感器')),
    ('市政供水停水', ('制冷', '市政供水')),
    ('视频监控平台掉线', ('智能化', '本地监控')),
    ('DCIM采集异常', ('智能化', '本地监控')),
    ('消防主机火警', ('消防', '消防')),
    ('烟感报警', ('消防', '消防')),
    ('机房漏水', ('建筑物', '建筑环境')),
    ('门禁故障', ('建筑物', '建筑环境')),
    ('电梯困人', ('其他', '电梯困人')),
    ('人员入侵告警', ('其他', '人员入侵')),
    ('未知事件XYZ', ('其他', '其他')),
    ('', ('未标注', '未标注')),
    ('   ', ('未标注', '未标注')),
  ]
  for name, want in samples:
    got = event_topic_of(name)
    assert got == want, (name, got, want)
  # 顺序防误归类：蓄电池 / 列头柜 / 冷源 都要抢在更宽的关键词之前
  assert event_topic_of('蓄电池室温度过高')[1] == '蓄电池'
  assert event_topic_of('列头柜支路电流过高')[1] == '列头柜'
  assert event_topic_of('冷源冷冻水温度高')[1] == '冷源（水冷系统）'
  assert event_topic_of('冷通道温度过高')[1] == '冷通道温湿度传感器'


def test_event_topics_stats_structure():
  """月/年度写 `stats['event_topics']`（专业 7 类 + 事件一级 + 其他/未标注 + 园区回退），周报无该键。"""
  from service.scheduled_task.report.common import EVENT_TOPIC_GROUPS, EVENT_TOPIC_RULES
  df = _topic_fixture()
  weekly = compute_stats(df, pd.DataFrame(), _WINDOW)
  assert 'event_topics' not in weekly, '周报不写 event_topics 键'
  monthly = compute_stats(df, pd.DataFrame(), dict(
    _WINDOW, period='monthly', scope='全国各园区'))
  et = monthly['event_topics']
  assert et['total'] == 8 and et['prev_total'] == 0, et
  assert (et['classified'], et['other_n'], et['unclassified']) == (6, 1, 1), et
  assert et['cov_pct'] == 75.0, et['cov_pct']
  assert [g['name'] for g in et['groups']] == list(EVENT_TOPIC_GROUPS) + ['未标注'], et['groups']
  by_type = {t['name']: t for t in et['types']}
  top = by_type['冷通道温湿度传感器']
  assert (top['group'], top['count'], top['share']) == ('温湿度', 3, 37.5), top
  assert top['prev_count'] is None and top['delta_count'] is None and top['delta_pp'] is None, top
  assert top['levels'] == {'1级': 1, '2级': 2}, top['levels']
  assert top['top_names'] == [['冷通道温度过高', 2], ['冷通道温度过低', 1]], top['top_names']
  assert by_type['蓄电池']['count'] == 1 and by_type['不间断电源']['count'] == 1
  assert by_type['消防']['group'] == '消防' and by_type['其他']['group'] == '其他'
  assert by_type['未标注']['count'] == 1 and by_type['未标注']['share'] == 12.5
  assert et['other_top_names'] == [['无法归类的怪名字', 1]], et['other_top_names']
  assert et['unclassified_top_names'] == [['（空事件名称）', 1]], et['unclassified_top_names']
  g_wh = next(g for g in et['groups'] if g['name'] == '温湿度')
  assert g_wh['count'] == 3 and g_wh['top_types'] == [['冷通道温湿度传感器', 3]], g_wh
  assert g_wh['parks'][0] == ['A园区', 3], g_wh['parks']     # 三条冷通道单都在 A园区
  assert g_wh['dcs'] == [['A分部', 3]], g_wh['dcs']
  # 有上一期 → prev_count / delta 有真值
  y = compute_stats(df, df, {'period': 'yearly', 'scope': '全国各园区',
                             'cur': ('2026-01-01', '2026-12-31'),
                             'prev': ('2025-01-01', '2025-12-31')})
  yt = next(t for t in y['event_topics']['types'] if t['name'] == '冷通道温湿度传感器')
  assert yt['prev_count'] == 3 and yt['delta_count'] == 0 and yt['delta_pp'] == 0.0, yt
  # 单园区无 companyName → 园区回退 window scope
  nopark = df.drop(columns=['companyName'])
  single = compute_stats(nopark, pd.DataFrame(), dict(
    _WINDOW, period='monthly', scope='廊坊园区'))
  gs = next(g for g in single['event_topics']['groups'] if g['name'] == '温湿度')
  assert gs['parks'][0] == ['廊坊园区', 3], gs['parks']
  # 规则表覆盖 7 个专业
  assert {g for _, g, _ in EVENT_TOPIC_RULES} == set(EVENT_TOPIC_GROUPS) - {'其他'} | {'其他'}
  assert all(callable(f) for f in (compute_stats,))


def test_event_topic_rules_coverage_on_local_data():
  """本地有 2026 年度真实数据集时核对归「其他」占比 ≤2%（无数据自动跳过）。"""
  import os
  from service.scheduled_task.report.common import event_topic_of
  path = 'data/analysis/rz-agent-sched-local-yearly-2026/event-report-0713a56c/data.csv'
  if not os.path.exists(path):
    return
  df = pd.read_csv(path)
  if 'projectName' not in df.columns or not len(df):
    return
  names = [str(x or '').strip() for x in df['projectName'].tolist()]
  other = sum(1 for n in names if event_topic_of(n)[1] == '其他')
  pct = other / len(names) * 100
  assert pct <= 2.0, f'归「其他」{other}/{len(names)}（{pct:.1f}%）超过 2%'


def test_event_topic_charts_outputs():
  """本地有年度数据集时：draw_charts 产出旭日图与级别构成图（无数据自动跳过）。"""
  import asyncio
  import shutil
  import tempfile
  from pathlib import Path
  src = Path('data/analysis/rz-agent-sched-local-yearly-2026/event-report-0713a56c')
  if not ((src / 'data.csv').is_file() and (src / 'window.json').is_file()):
    return
  from service.scheduled_task.report.render import run_compute
  report_dir = Path(__file__).resolve().parents[1]
  with tempfile.TemporaryDirectory(prefix='rz-charts-') as tmp:
    tmp = Path(tmp)
    for name in ('data.csv', 'prev.csv', 'window.json'):
      if (src / name).is_file():
        shutil.copy(src / name, tmp / name)
    asyncio.run(run_compute(tmp, report_dir / 'event_compute.py'))
    for fig in ('10_event_topics_sunburst', '10_event_topics_level'):
      assert (tmp / 'charts' / f'{fig}.png').is_file(), f'缺少 {fig}.png'


def main() -> int:
  """无框架跑法：逐个跑测试函数，打印结果并返回退出码。"""
  tests = [(n, f) for n, f in sorted(globals().items())
           if n.startswith('test_') and callable(f)]
  failed = []
  for name, fn in tests:
    try:
      fn()
      print(f'  OK    {name}')
    except AssertionError as e:
      failed.append(name)
      print(f'  FAIL  {name}: {e}')
    except Exception as e:                        # noqa: BLE001 — 自检脚本要报告一切异常
      failed.append(name)
      print(f'  ERROR {name}: {type(e).__name__}: {e}')
  print(f'\n{len(tests) - len(failed)}/{len(tests)} 通过'
        + (f'，失败：{failed}' if failed else ''))
  return 1 if failed else 0


if __name__ == '__main__':
  raise SystemExit(main())
