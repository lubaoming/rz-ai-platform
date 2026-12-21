"""月报 / 年度报告专属统计助手的口径断言（纯 Python，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_period_analytics`

守住这些口径（2026-12 重做月报 + 新增年度报告时引入）：

1. **桶对齐**：月序列 12 桶、季度 4 桶按自然月/季固定对齐（不是按出现过的日期集合）；
   闰年 2 月 29 日与季边界 3-31 / 4-1 归到正确桶。
2. **月内自然周**：从窗口首日起 7 天一桶（1-7/8-14/…），末桶不足 7 天带 `days`；
   不用 ISO 周（2026-11 首日周日会让 ISO 周出现 1 天的残周）。
3. **结构占比迁移 `_mix_shift`**：按本期单量降序、movers 按 |占比变化| 降序；
   无上期数据时差值一律 `None`（不给 0），不进 movers。
4. **归因贡献守恒 `_delta_attribution`**：各项目贡献占比之和 = 100%（当各项目增减之和
   = 总变化量）、总变化为 0 时贡献占比 `None`；`prev` 为 `None` 与双零行跳过。
5. **月度关键率值 `_month_rates`**：分母＝当月单量（各月比率不可相加，均值 ≠ 全期比率）。
6. **重复率整年聚类后逐月占比**：同名单数守恒（逐月分子之和 = 全年重复单数）；
   不能逐月各自聚类（孤立出现的那次会被漏算）。
7. **`_severity_colors` 方向**：0 级最高 = 最暖红，数字越大越冷；5 档含 0 级。
8. **`year_repeat.top10_share`**：Top10 重复类目次数 ÷ **全年单量**（不是占重复量）；
   长期反复要求跨月 ≥3 且全年 ≥3 次。
9. **空窗口降级**：空数据 / 非法窗口返回 12 桶全 0 / 空列表，不抛异常。
"""

import pandas as pd

from service.scheduled_task.report import common as C
from service.scheduled_task.report.event_compute import compute_stats

_WIN_YEAR = {
  'period': 'yearly',
  'cur': ('2026-01-01', '2026-12-31'),
  'prev': ('2025-01-01', '2025-12-31'),
}


def _ms(y, m, d, hour=8):
  ts = pd.Timestamp(f'{y}-{m:02d}-{d:02d} {hour:02d}:00:00', tz='Asia/Shanghai')
  return int(ts.timestamp() * 1000)


def _time_frame(pairs):
  return pd.DataFrame([{'occurrenceTime': _ms(y, m, d)} for y, m, d in pairs])


def _event_row(no, y, m, d, name, level=2, status=1):
  return {
    'ticketNo': no, 'occurrenceTime': _ms(y, m, d), 'projectName': name,
    'dc': 'A分部', 'specialty': 2, 'level': level, 'status': status,
    'checkEndApprove': '', 'companyName': '廊坊园区', 'deleteTime': 0,
    'createTime': _ms(y, m, d),
  }


def test_month_and_quarter_alignment():
  cur = _time_frame([(2026, 1, 3), (2026, 1, 20), (2026, 2, 5), (2026, 12, 1),
                     (2026, 12, 2), (2026, 12, 3), (2027, 1, 5)])   # 最后一行在窗口外
  prev = _time_frame([(2025, 12, 10), (2025, 12, 11)])
  win = {'cur': ('2026-01-01', '2026-12-31'), 'prev': ('2025-01-01', '2025-12-31')}
  ms = C._month_series(cur, prev, 'occurrenceTime', win)
  assert ms['labels'] == [f'{m}月' for m in range(1, 13)], ms['labels']
  assert len(ms['cur']) == 12 and len(ms['prev']) == 12
  assert ms['cur'][0] == 2 and ms['cur'][1] == 1 and ms['cur'][11] == 3, ms['cur']
  assert sum(ms['cur']) == 6 and ms['cur_total'] == 6, ms['cur_total']
  assert ms['prev'][11] == 2 and ms['prev_total'] == 2, ms['prev']
  assert ms['peaks'] == [{'label': '12月', 'count': 3}], ms['peaks']
  assert ms['troughs'] == [{'label': '2月', 'count': 1}], ms['troughs']
  assert ms['zero_months'] == ['3月', '4月', '5月', '6月', '7月', '8月',
                               '9月', '10月', '11月'], ms['zero_months']

  qs = C._quarter_series(cur, prev, 'occurrenceTime', win)
  assert qs['labels'] == ['Q1', 'Q2', 'Q3', 'Q4']
  assert qs['cur'] == [3, 0, 0, 3] and qs['cur_total'] == 6, qs
  assert qs['prev'] == [0, 0, 0, 2] and qs['prev_total'] == 2, qs


def test_leap_year_boundaries():
  # 闰年 2024：2-29 计入 2 月 / Q1；3-31 属 Q1；4-1 属 Q2；12-31 属 Q4
  cur = _time_frame([(2024, 2, 29), (2024, 3, 31), (2024, 4, 1), (2024, 12, 31)])
  win = {'cur': ('2024-01-01', '2024-12-31'), 'prev': ('2023-01-01', '2023-12-31')}
  ms = C._month_series(cur, pd.DataFrame(), 'occurrenceTime', win)
  assert ms['cur'][1] == 1 and ms['cur'][2] == 1 and ms['cur'][3] == 1, ms['cur']
  assert ms['cur'][11] == 1 and ms['cur_total'] == 4, ms['cur_total']
  qs = C._quarter_series(cur, pd.DataFrame(), 'occurrenceTime', win)
  assert qs['cur'] == [2, 1, 0, 1] and qs['cur_total'] == 4, qs

  # 闰年 2 月自然周桶：29 天 = 4×7 + 1
  feb = _time_frame([(2024, 2, 1), (2024, 2, 29)])
  wfeb = {'cur': ('2024-02-01', '2024-02-29')}
  ws = C._week_series(feb, 'occurrenceTime', wfeb)
  assert ws['days'] == [7, 7, 7, 7, 1] and ws['total_days'] == 29, ws
  assert ws['counts'] == [1, 0, 0, 0, 1], ws['counts']
  assert ws['ranges'][-1] == '02-29~02-29', ws['ranges']
  assert ws['labels'] == ['第1周', '第2周', '第3周', '第4周', '第5周'], ws['labels']


def test_week_series_natural_weeks_not_iso():
  # 2026-11-01 是周日：自然周从 11-01 起每 7 天切（1-7 / 8-14 / …），不出现 1 天残周
  df = _time_frame([(2026, 11, 1), (2026, 11, 8), (2026, 11, 29), (2026, 11, 30)])
  win = {'cur': ('2026-11-01', '2026-11-30')}
  ws = C._week_series(df, 'occurrenceTime', win)
  assert ws['labels'] == ['第1周', '第2周', '第3周', '第4周', '第5周'], ws
  assert ws['ranges'][0] == '11-01~11-07', ws['ranges']
  assert ws['days'] == [7, 7, 7, 7, 2] and ws['total_days'] == 30, ws['days']
  assert ws['counts'] == [1, 1, 0, 0, 2], ws['counts']
  assert ws['avg'] == [0.1, 0.1, 0.0, 0.0, 1.0], ws['avg']
  assert ws['total'] == 4, ws['total']


def test_mix_shift_sort_and_none_skip():
  cur = [{'label': '1级', 'count': 30}, {'label': '2级', 'count': 60},
         {'label': '3级', 'count': 10}]
  prev = [{'label': '1级', 'count': 20}, {'label': '2级', 'count': 60},
          {'label': '3级', 'count': 20}]
  # prev_total=200：上期占比 10 / 30 / 10 → 占比变化 +20 / +30 / 0
  out = C._mix_shift([('级别', cur, prev)], prev_total=200)
  rows = out['dims']['级别']
  assert [r['项目'] for r in rows] == ['2级', '1级', '3级'], rows   # 本期降序
  by = {r['项目']: r for r in rows}
  assert by['2级']['本期占比'] == 60.0 and by['2级']['上期占比'] == 30.0, by['2级']
  assert by['2级']['占比变化'] == 30.0 and by['2级']['增减'] == 0, by['2级']
  assert by['1级']['占比变化'] == 20.0 and by['1级']['增减'] == 10, by['1级']
  assert by['3级']['占比变化'] == 0.0 and by['3级']['增减'] == -10, by['3级']
  # movers 按 |占比变化| 降序（0 变化的行保留、只是排最后），top 截断
  assert [m['项目'] for m in out['movers']] == ['2级', '1级', '3级'], out['movers']
  top1 = C._mix_shift([('级别', cur, prev)], prev_total=200, top=1)
  assert [m['项目'] for m in top1['movers']] == ['2级'], top1['movers']

  # 无上期数据：差值一律 None，不进 movers
  alone = C._mix_shift([('级别', [{'label': '1级', 'count': 5}])])
  row = alone['dims']['级别'][0]
  assert row['本期占比'] == 100.0, row
  assert row['上期'] is None and row['上期占比'] is None, row
  assert row['占比变化'] is None and row['增减'] is None, row
  assert alone['movers'] == [], alone['movers']

  # 行自带 prev 键（无 prev_rows）：读取 prev 作基准；prev 全 None 按无上期降级
  with_prev = C._mix_shift([('级别', [
    {'label': '1级', 'count': 8, 'prev': 2}, {'label': '2级', 'count': 2, 'prev': 8}])])
  wrows = {r['项目']: r for r in with_prev['dims']['级别']}
  assert wrows['1级']['占比变化'] == 60.0, wrows['1级']
  assert wrows['2级']['占比变化'] == -60.0, wrows['2级']
  none_prev = C._mix_shift([('级别', [{'label': '1级', 'count': 8, 'prev': None}])])
  assert none_prev['dims']['级别'][0]['占比变化'] is None, none_prev

  # 上期有而本期没有的类目补 0 行
  gone = C._mix_shift([('级别', [{'label': '1级', 'count': 10}],
                        [{'label': '1级', 'count': 5}, {'label': '2级', 'count': 5}])])
  grows = {r['项目']: r for r in gone['dims']['级别']}
  assert grows['2级']['本期'] == 0 and grows['2级']['上期'] == 5, grows['2级']
  assert grows['2级']['增减'] == -5, grows['2级']


def test_delta_attribution_conserves():
  rows = [
    {'label': 'A', 'count': 60, 'prev': 50},
    {'label': 'B', 'count': 30, 'prev': 40},
    {'label': 'C', 'count': 10, 'prev': 20},
    {'label': 'D', 'count': 5, 'prev': None},     # prev 缺失 → 跳过
    {'label': 'E', 'count': 0, 'prev': 0},        # 双零 → 跳过
    {'label': 'F', 'count': 0, 'prev': 3},
  ]
  # 仅看 A/B/C：cur=100 prev=110 → total_delta=-10；增减 +10/-10/-10 之和 = -10
  out = C._delta_attribution(rows, 100, 110)
  names = [r['项目'] for r in out]
  assert 'D' not in names and 'E' not in names, names
  by = {r['项目']: r for r in out}
  # 贡献占比 = 增减 ÷ |总变化量| × 100（正号为增量贡献、负号为减量贡献；符号跟增减走）
  assert by['A']['增减'] == 10 and by['A']['贡献占比'] == 100.0, by['A']
  assert by['B']['增减'] == -10 and by['B']['贡献占比'] == -100.0, by['B']
  assert by['C']['增减'] == -10 and by['C']['贡献占比'] == -100.0, by['C']
  # 贡献占比之和守恒（仅当 rows 覆盖了全部单量时）：|和| = 100（符号跟总变化方向）
  share_sum = sum(r['贡献占比'] for r in out if r['项目'] in ('A', 'B', 'C'))
  assert abs(abs(share_sum) - 100.0) < 1e-6, share_sum
  assert [r['项目'] for r in out] == ['A', 'B', 'C', 'F'], names   # |增减| 降序

  # 总量持平（total_delta == 0）→ 贡献占比 None，不给 0
  flat = C._delta_attribution([{'label': 'A', 'count': 5, 'prev': 5}], 5, 5)
  assert flat and flat[0]['贡献占比'] is None, flat
  assert C._delta_attribution([], 0, 0) == []
  assert C._delta_attribution(None, 5, 5) == []


def test_month_rates_denominator_is_month_total():
  df = pd.DataFrame([
    {'occurrenceTime': _ms(2026, 1, 5), 'flag': True},
    {'occurrenceTime': _ms(2026, 1, 6), 'flag': False},
    {'occurrenceTime': _ms(2026, 1, 7), 'flag': False},
    {'occurrenceTime': _ms(2026, 1, 8), 'flag': False},
    {'occurrenceTime': _ms(2026, 2, 1), 'flag': True},
    {'occurrenceTime': _ms(2026, 2, 2), 'flag': True},
  ])
  specs = [('超时率', lambda sub: sub['flag'].mean() * 100),
           ('坏函数', lambda sub: 1 / 0)]
  win = {'cur': ('2026-01-01', '2026-12-31'), 'prev': ('2025-01-01', '2025-12-31')}
  rates = C._month_rates(df, 'occurrenceTime', specs, win)
  assert len(rates['超时率']) == 12
  assert rates['超时率'][0] == 25.0 and rates['超时率'][1] == 100.0, rates['超时率']
  assert all(v is None for v in rates['超时率'][2:]), rates['超时率']
  # 每个非空值在 0~100 内；各月比率不可相加、简单平均 ≠ 全期比率
  vals = [v for v in rates['超时率'] if v is not None]
  assert all(0 <= v <= 100 for v in vals), vals
  overall = round(3 / 6 * 100, 1)                       # 全期 3/6 = 50
  monthly_mean = sum(vals) / len(vals)                  # (25+100)/2 = 62.5
  assert overall == 50.0 and abs(monthly_mean - overall) > 1, (monthly_mean, overall)
  # 异常率函数 → None（不炸）
  assert all(v is None for v in rates['坏函数']), rates['坏函数']
  # 上期（which='prev'）窗口内无数据 → 全 None
  prev_rates = C._month_rates(df, 'occurrenceTime', specs, win, which='prev')
  assert all(v is None for v in prev_rates['超时率']), prev_rates['超时率']
  # 空数据降级
  empty = C._month_rates(pd.DataFrame(), 'occurrenceTime', specs, win)
  assert empty['超时率'] == [None] * 12, empty['超时率']
  assert C._rate_value(lambda sub: None, df) is None
  assert C._rate_value(lambda sub: float('nan'), df) is None


def test_repeat_rate_clusters_whole_period():
  # 全期重复簇 {X, Z}：X 跨 1/2 月共 3 次、Z 跨 2/3/4 月共 4 次；Y 只出现 1 次
  # Feb 的 Z 单月只出现 1 次 —— 逐月各自聚类会漏算，整期聚类后 Feb 应为 100%
  rows = [
    _event_row('T1', 2026, 1, 5, 'X'), _event_row('T5', 2026, 1, 6, 'X'),
    _event_row('T2', 2026, 1, 7, 'Y'),
    _event_row('T3', 2026, 2, 1, 'X'), _event_row('T6', 2026, 2, 2, 'Z'),
    _event_row('T7', 2026, 3, 1, 'Z'), _event_row('T8', 2026, 3, 2, 'Z'),
    _event_row('T9', 2026, 4, 1, 'Z'),
  ]
  df = pd.DataFrame(rows)
  s = compute_stats(df, pd.DataFrame(), dict(_WIN_YEAR, scope='廊坊园区'))
  ms = s['month_series']
  assert ms['cur'][:4] == [3, 2, 2, 1], ms['cur']
  assert ms['cur_total'] == 8 and ms['prev_total'] == 0, ms
  rep = ms['rates']['重复率']
  assert rep[:4] == [66.7, 100.0, 100.0, 100.0], rep
  assert all(v is None for v in rep[4:]), rep
  # 同名单数守恒：逐月分子之和 = 全年重复单数（7 单 = X 3 + Z 4）
  nums = [round(v * n / 100, 1) for v, n in zip(rep[:4], ms['cur'][:4])]
  assert abs(sum(nums) - 7) < 0.2, nums
  assert s['quality']['repeat_rate'] == 87.5, s['quality']['repeat_rate']
  # 年度长期反复：Z 跨 3 个月且 4 次 → 入表；X 跨 2 个月 → 不入
  yr = s['year_repeat']
  assert [r['name'] for r in yr['long_term']] == ['Z'], yr['long_term']
  z = yr['long_term'][0]
  assert z['count'] == 4 and z['months'] == 3 and z['parks'] == 1, z
  assert z['first'] == '2026-02-02' and z['last'] == '2026-04-01', z
  assert yr['long_term_n'] == 1, yr
  assert yr['rate'] == 87.5, yr
  assert yr['class_n'] == 3, yr              # 全期不同名称：X / Y / Z
  # Top10 重复类目次数 ÷ 全年单量（7/8）
  assert yr['top10_share'] == 87.5, yr
  # 未要求年度键在周报出现：period=weekly 时不应有 month_series / year_repeat
  wk = compute_stats(df, pd.DataFrame(), {
    'period': 'weekly', 'scope': '廊坊园区',
    'cur': ('2026-01-01', '2026-01-07'), 'prev': ('2025-12-25', '2025-12-31')})
  assert 'month_series' not in wk and 'year_repeat' not in wk, list(wk)
  assert 'mix_shift' not in wk and 'mom_decomp' not in wk, list(wk)


def test_year_repeat_top10_share_and_long_term():
  # 12 个重复类目（count 12..1）、全年单量 100：Top10 = 12+11+…+3 = 75 → 75.0%
  repeat = [{'name': f'N{i:02d}', 'count': 12 - i, 'parks': ['A园区', 'B园区']}
            for i in range(12)]
  # N00 在 1/3/5 月各出现 4 次（3 月 × 4 = 12，与 count=12 一致）
  dates = ([pd.Timestamp(f'2026-{m:02d}-{d:02d}') for m in (1, 3, 5)
            for d in (1, 2, 3, 4)]
           + [pd.Timestamp('2026-07-01')])
  names = pd.Series(['N00'] * 12 + ['N01'])
  dt = pd.Series(dates)
  out = C._year_repeat_block(dt, names, repeat, 100, repeat_rate=50.0)
  assert out['top10_share'] == 75.0, out['top10_share']  # 占全年单量，不是占重复量
  assert out['class_n'] == 2, out['class_n']
  assert out['rate'] == 50.0, out
  assert [r['name'] for r in out['long_term']] == ['N00'], out['long_term']
  n0 = out['long_term'][0]
  assert n0['months'] == 3 and n0['count'] == 12, n0
  assert n0['parks'] == 2, n0                       # 列表 → 园区数
  assert n0['first'] == '2026-01-01' and n0['last'] == '2026-05-04', n0
  # 全年单量 0 → top10_share None
  zero = C._year_repeat_block(dt, names, repeat, 0)
  assert zero['top10_share'] is None, zero
  # 没有 dt / names（缺字段）→ 不出长期反复，但集中度照算
  no_dt = C._year_repeat_block(None, None, repeat, 100)
  assert no_dt['long_term'] == [] and no_dt['class_n'] == 0, no_dt
  assert no_dt['top10_share'] == 75.0, no_dt


def test_severity_colors_direction():
  colors = C._severity_colors(5)
  assert len(colors) == 5 and len(set(colors)) == 5, colors
  # 0 级最高 = 最暖红；数字越大越冷 → 首色红、末色蓝
  assert colors == ['#CB2920', '#EC7743', '#E8B33F', '#80B2D3', '#3561A7'], colors
  assert colors[0] == C._severity_colors(1)[0], colors
  assert C._severity_colors(3) == colors[:3], C._severity_colors(3)
  assert C._severity_colors(0) == [], C._severity_colors(0)


def test_cum_trend_prefix_alignment():
  trend = {
    'labels': ['11-01', '11-02', '11-03', '11-04'],
    'cur': [1, 2, 3, 4],
    'prev': [10, 20, 30, 40],
    'prev_days': ['10-01', '10-02', '10-03', ''],   # 上月只有 3 天对位
  }
  out = C._cum_trend(trend)
  assert out['labels'] == ['11-01', '11-02', '11-03', '11-04'], out
  assert out['cur'] == [1, 3, 6, 10], out['cur']
  assert out['prev'] == [10, 30, 60], out['prev']     # 只截有对位日期的前缀
  # 无 prev_days 时按两序列较短者对齐
  out2 = C._cum_trend({'labels': ['a', 'b'], 'cur': [1, 1], 'prev': [2, 3]})
  assert out2['prev'] == [2, 5], out2['prev']


def test_empty_window_degrades():
  empty = pd.DataFrame()
  win = {'cur': ('2026-01-01', '2026-12-31'), 'prev': ('2025-01-01', '2025-12-31')}
  ms = C._month_series(empty, empty, 'occurrenceTime', win)
  assert ms['cur'] == [0] * 12 and ms['prev'] == [0] * 12, ms
  assert ms['cur_total'] == 0 and ms['prev_total'] == 0, ms
  assert ms['peaks'] == [] and ms['troughs'] == [], ms
  assert len(ms['zero_months']) == 12, ms['zero_months']
  # 非法窗口 → 全 0（不抛异常）
  bad = C._month_series(_time_frame([(2026, 1, 1)]), empty, 'occurrenceTime',
                        {'cur': ('2026-13-40', '2026-13-41')})
  assert bad['cur_total'] == 0 and len(bad['cur']) == 12, bad
  qs = C._quarter_series(empty, empty, 'occurrenceTime', win)
  assert qs['cur'] == [0, 0, 0, 0] and qs['cur_total'] == 0, qs
  assert C._week_series(empty, 'occurrenceTime', win) == {}
  assert C._week_series(_time_frame([(2026, 1, 1)]), 'occurrenceTime',
                        {'cur': ()}) == {}
  assert C._week_rates(empty, 'occurrenceTime', win, [('率', lambda s: 50)]) == {'率': []}
  assert C._mix_shift([('级别', [])]) == {'dims': {'级别': []}, 'movers': []}
  assert C._mix_shift([('级别', None, None)]) == {'dims': {'级别': []}, 'movers': []}


def test_event_yearly_high_level_targets():
  """年度/月度事件都写上 0–1 级重点单目标（去重保序）；周报不写该键。"""
  rows = [
    _event_row('T1', 2026, 1, 5, 'X', level=1),
    _event_row('T2', 2026, 1, 6, 'Y', level=2),
    _event_row('T0', 2026, 2, 1, 'Z', level=0),
    _event_row('T1', 2026, 3, 1, 'X', level=1),     # 重复编号只留一次
    _event_row('T3', 2026, 4, 2, 'W', level=4),
  ]
  df = pd.DataFrame(rows)
  s = compute_stats(df, pd.DataFrame(), dict(_WIN_YEAR, scope='廊坊园区'))
  assert s['high_level_targets'] == ['T1', 'T0'], s['high_level_targets']
  assert s['high_level_n'] == 2, s['high_level_n']
  wk = compute_stats(df, pd.DataFrame(), {
    'period': 'weekly', 'scope': '廊坊园区',
    'cur': ('2026-01-01', '2026-01-07'), 'prev': ('2025-12-25', '2025-12-31')})
  assert 'high_level_targets' not in wk and 'high_level_n' not in wk, list(wk)
  mo = compute_stats(df, pd.DataFrame(), {
    'period': 'monthly', 'scope': '廊坊园区',
    'cur': ('2026-01-01', '2026-01-31'), 'prev': ('2025-12-01', '2025-12-31')})
  assert mo['high_level_targets'] == ['T1', 'T0'], mo['high_level_targets']
  assert mo['high_level_n'] == 2, mo['high_level_n']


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
