"""年度趋势拐点自检（纯 assert，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_year_points`

守住四件事：

1. `rate_stats`：峰/谷/首末、`None` 断段、连续下降/上升段只在严格单调且长度 ≥3 时成立。
2. `trend_points`：月度单量的峰/谷/次高/同比回落月/零单月与 `common._month_key_points`
   逐条一致（绘图标签与喂模型的拐点说的是同一件事）；率值首末差带方向、月份带「月」。
3. 真实 2026 年度数据集（本机存在时）：验收超时率 4 月 97.5% → 10 月 93.7% 连续 7 个月
   下降、12 月 91.6%、单量峰 8 月 994 / 谷 2 月 453 / 同比回落月 12 月。
4. 纯函数：不修改入参。
"""

import json
from pathlib import Path

from service.scheduled_task.report import year_points as Y
from service.scheduled_task.report import common as C

_REAL_STATS = (Path(__file__).resolve().parents[4]
               / 'data/analysis/rz-agent-sched-local-yearly-2026/'
               'event-report-0713a56c/stats.json')


def test_rate_stats_single_peak_decline():
  st = Y.rate_stats([90.0, 92.0, 97.5, 96.0, 94.0, 91.6])
  assert st['max_idx'] == 2 and st['max_val'] == 97.5
  assert st['min_idx'] == 0 and st['min_val'] == 90.0
  assert st['first_val'] == 90.0 and st['last_val'] == 91.6
  assert st['decline'] == (2, 5, 97.5, 91.6), st['decline']
  assert st['rise'] == (0, 2, 90.0, 97.5), st['rise']


def test_rate_stats_none_breaks_run():
  st = Y.rate_stats([90.0, 88.0, None, 86.0, 84.0, 82.0])
  assert st['decline'][0] == 3 and st['decline'][1] == 5, st['decline']
  assert st['first_idx'] == 0 and st['last_idx'] == 5
  assert Y.rate_stats([])['max_val'] is None
  assert Y.rate_stats([None, None])['max_val'] is None


def test_rate_stats_min_run_length():
  # 长度 2 不算连续下降（只是波动）
  assert Y.rate_stats([10, 9, 9, 8])['decline'] is None
  # 长度 3 成立；并列取最早
  st = Y.rate_stats([10, 9, 8, 9, 8, 7])
  assert st['decline'][0] == 0 and st['decline'][1] == 2, st['decline']
  assert st['rise'] is None, st['rise']


def test_rate_stats_flat_has_no_run():
  st = Y.rate_stats([5, 5, 5, 5])
  assert st['decline'] is None and st['rise'] is None
  assert st['max_val'] == 5 and st['min_val'] == 5


def test_trend_points_month_series_and_zero():
  ms = {'labels': [f'{m}月' for m in range(1, 13)],
        'cur': [10, 0, 20, 30, 40, 50, 60, 70, 65, 55, 68, 30],
        'prev': [10, 5, 20, 30, 40, 50, 60, 70, 65, 55, 68, 99]}
  out = Y.trend_points(ms)
  d = out['单量']
  assert d['最高月'] == '8月 70', d
  assert d['最低月'] == '零单月：2月', d
  assert d['次高月'] == '11月 68', d
  assert d['同比回落月'] == ['2月 本年 0｜去年 5', '12月 本年 30｜去年 99'], d
  assert d['零单月'] == ['2月']
  # 季度透传（有才带）
  q = Y.trend_points(ms, {'labels': ['Q1', 'Q2'], 'cur': [30, 120]})
  assert q['季度'] == {'Q1': 30, 'Q2': 120}
  assert '季度' not in out


def test_trend_points_rates_formatting():
  ms = {'labels': [f'{m}月' for m in range(1, 13)],
        'cur': [1] * 12, 'prev': [1] * 12,
        'rates': {'验收超时率': [90.0, 92.0, 95.0, 94.0, 93.0, 91.0,
                             90.0, 90.0, 90.0, 90.0, 90.0, 88.0]}}
  r = Y.trend_points(ms)['关键率值']['验收超时率']
  assert r['最高月'] == '3月 95.0%', r
  assert r['最低月'] == '12月 88.0%', r
  assert r['首末'] == '1月 90.0% → 12月 88.0%（\u22122.0 个百分点）', r
  assert r['连续下降段'] == '3月 95.0% → 7月 90.0%（\u22125.0 个百分点）', r
  assert r['连续上升段'] == '1月 90.0% → 3月 95.0%（+5.0 个百分点）', r


def test_trend_points_flat_series_no_peak():
  ms = {'labels': ['1月', '2月', '3月'], 'cur': [5, 5, 5], 'prev': [5, 5, 5]}
  d = Y.trend_points(ms)['单量']
  assert d['最高月'] == '无' and d['最低月'] == '无', d
  assert d['次高月'] == '无' and d['同比回落月'] == []


def test_trend_points_does_not_mutate_input():
  ms = {'labels': ['1月', '2月'], 'cur': [3, 4], 'prev': [2, 5],
        'rates': {'驳回率': [1.0, 2.0]}}
  snapshot = json.dumps(ms, sort_keys=True)
  Y.trend_points(ms)
  assert json.dumps(ms, sort_keys=True) == snapshot


def test_matches_common_month_key_points():
  ms = {'labels': [f'{m}月' for m in range(1, 13)],
        'cur': [10, 0, 20, 30, 40, 50, 60, 70, 65, 55, 68, 30],
        'prev': [10, 5, 20, 30, 40, 50, 60, 70, 65, 55, 68, 99]}
  kp = C._month_key_points(ms)
  d = Y.trend_points(ms)['单量']
  assert kp['peak'] == [7] and d['最高月'] == '8月 70'
  assert kp['trough'] == [] and kp['has_zero'] and d['最低月'].startswith('零单月：2月')
  assert d['次高月'] == '11月 68' and kp['second'] == 10
  assert kp['declines'] == [1, 11] and len(d['同比回落月']) == 2


def test_real_yearly_dataset():
  if not _REAL_STATS.is_file():
    print('  SKIP  test_real_yearly_dataset: 本机无年度事件 stats.json')
    return
  stats = json.loads(_REAL_STATS.read_text(encoding='utf-8'))
  out = Y.trend_points(stats['month_series'], stats.get('quarter_series'))
  d = out['单量']
  assert d['最高月'] == '8月 994', d
  assert d['最低月'] == '2月 453', d
  assert d['次高月'] == '11月 984', d
  assert d['同比回落月'] == ['12月 本年 530｜去年 561'], d
  assert d['零单月'] == []
  r = out['关键率值']['验收超时率']
  assert r['最高月'] == '4月 97.5%', r
  assert r['最低月'] == '12月 91.6%', r
  assert r['首末'] == '1月 93.6% → 12月 91.6%（\u22122.0 个百分点）', r
  assert r['连续下降段'] == '4月 97.5% → 10月 93.7%（\u22123.8 个百分点）', r
  assert out['季度'] == {'Q1': 1497, 'Q2': 1866, 'Q3': 2700, 'Q4': 2405}, out['季度']
  # 与绘图标签口径一致
  kp = C._month_key_points(stats['month_series'])
  assert kp['peak'] == [7] and kp['trough'] == [1] and kp['second'] == 10
  assert kp['declines'] == [11] and not kp['has_zero']


def main() -> int:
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
