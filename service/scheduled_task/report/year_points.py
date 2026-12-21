"""年度事件报告的确定性趋势拐点（纯标准库，服务端算好再交给模型引用）。

供 `highlights.py`（年度积极信号）与 `narrate.py`（行动计划载荷「年度趋势拐点」）共用：

- `rate_stats(values)`：一条月度率值序列的峰/谷/首末与最长连续下降/上升段。
- `trend_points(month_series, quarter_series=None)`：把月度单量与各关键率值的关键点
  格式化成中文表述（月份带「月」、率值保留 1 位小数）。单量的峰/谷/次高/同比回落月
  定义与 `common._month_key_points` 逐条对齐（绘图标签与这里说的是同一件事）。

纯函数：不写图、不调模型、不改入参。
"""

_MONTH_LABELS = [f'{m}月' for m in range(1, 13)]
_MIN_RUN = 3          # 连续下降/上升段至少 3 个点（两个月的方向变化只是波动）
_MINUS = '\u2212'


def _longest_run(vals, sign):
  """严格单调（sign=-1 下降 / +1 上升）的最长连续段，长度 <3 不算；并列取最早。

  `None` 断段。返回 `(start_idx, end_idx, start_val, end_val)` 或 None。
  """
  best = None
  n = len(vals)
  i = 0
  while i < n:
    if vals[i] is None:
      i += 1
      continue
    start = i
    j = i + 1
    while j < n and vals[j] is not None and (vals[j] - vals[j - 1]) * sign > 0:
      j += 1
    end = j - 1
    length = end - start + 1
    if length >= _MIN_RUN and (best is None or length > best[1] - best[0] + 1):
      best = (start, end, vals[start], vals[end])
    i = j
  return best


def rate_stats(values):
  """月度率值序列（可含 None 断段）的极值、首末值与最长连续段。"""
  vals = []
  for v in (values or []):
    try:
      vals.append(None if v is None else float(v))
    except (TypeError, ValueError):
      vals.append(None)
  out = {'max_idx': None, 'max_val': None, 'min_idx': None, 'min_val': None,
         'first_idx': None, 'first_val': None,
         'last_idx': None, 'last_val': None,
         'decline': None, 'rise': None}
  pts = [(i, v) for i, v in enumerate(vals) if v is not None]
  if not pts:
    return out
  out['first_idx'], out['first_val'] = pts[0]
  out['last_idx'], out['last_val'] = pts[-1]
  hi = max(v for _, v in pts)
  lo = min(v for _, v in pts)
  out['max_idx'], out['max_val'] = next((i, v) for i, v in pts if v == hi)
  out['min_idx'], out['min_val'] = next((i, v) for i, v in pts if v == lo)
  out['decline'] = _longest_run(vals, -1)
  out['rise'] = _longest_run(vals, 1)
  return out


def _month(idx):
  return _MONTH_LABELS[idx] if 0 <= idx < len(_MONTH_LABELS) else f'{idx + 1}月'


def _pct(v):
  return f'{v:.1f}%'


def _diff(a, b):
  """b − a 的带方向表述（负号用 U+2212，与报告文案观感一致）。"""
  d = b - a
  if abs(d) < 0.05:
    return '0.0 个百分点'
  sign = '+' if d > 0 else _MINUS
  return f'{sign}{abs(d):.1f} 个百分点'


def _run_text(run):
  if not run:
    return '无'
  s, e, a, b = run
  return f'{_month(s)} {_pct(a)} → {_month(e)} {_pct(b)}（{_diff(a, b)}）'


def _rate_points(vals):
  st = rate_stats(vals)
  if st['max_val'] is None:
    return {'最高月': '无', '最低月': '无', '首末': '无',
            '连续下降段': '无', '连续上升段': '无'}
  if st['first_idx'] == st['last_idx']:
    first = f'{_month(st["first_idx"])} {_pct(st["first_val"])}（仅此一月有值）'
  else:
    first = (f'{_month(st["first_idx"])} {_pct(st["first_val"])} → '
             f'{_month(st["last_idx"])} {_pct(st["last_val"])}'
             f'（{_diff(st["first_val"], st["last_val"])}）')
  return {
    '最高月': f'{_month(st["max_idx"])} {_pct(st["max_val"])}',
    '最低月': f'{_month(st["min_idx"])} {_pct(st["min_val"])}',
    '首末': first,
    '连续下降段': _run_text(st['decline']),
    '连续上升段': _run_text(st['rise']),
  }


def trend_points(month_series, quarter_series=None):
  """年度两张趋势图的关键点 → 中文表述（模型只引用、不得另算）。"""
  ms = month_series or {}
  cur = [int(v or 0) for v in (ms.get('cur') or [])]
  labels = [str(x) for x in (ms.get('labels') or _MONTH_LABELS)]
  n = min(len(cur), len(labels))
  cur, labels = cur[:n], labels[:n]
  prev = [int(v or 0) for v in (ms.get('prev') or [])]
  nonzero = [(i, v) for i, v in enumerate(cur) if v > 0]
  zero_months = [labels[i] for i, v in enumerate(cur) if v == 0]
  has_zero = bool(zero_months)
  peak, trough, second = [], [], None
  if len(nonzero) >= 2:
    hi = max(v for _, v in nonzero)
    lo = min(v for _, v in nonzero)
    if hi > lo:
      peak = [i for i, v in nonzero if v == hi]
      if not has_zero:
        trough = [i for i, v in nonzero if v == lo]
      cands = [(v, i) for i, v in nonzero if i not in peak and i not in trough]
      if cands:
        best = max(v for v, _ in cands)
        second = min(i for v, i in cands if v == best)
  declines = [i for i in range(n) if i < len(prev) and prev[i] > cur[i]]

  def _lbl(i):
    return labels[i] if i < len(labels) else _month(i)

  if peak:
    peak_txt = '、'.join(f'{_lbl(i)} {cur[i]}' for i in peak)
  else:
    peak_txt = '无'
  if has_zero:
    trough_txt = '零单月：' + '、'.join(zero_months)
  elif trough:
    trough_txt = '、'.join(f'{_lbl(i)} {cur[i]}' for i in trough)
  else:
    trough_txt = '无'
  second_txt = f'{_lbl(second)} {cur[second]}' if second is not None else '无'
  decline_txt = [f'{_lbl(i)} 本年 {cur[i]}｜去年 {prev[i]}' for i in declines]

  out = {
    '单量': {'最高月': peak_txt, '最低月': trough_txt, '次高月': second_txt,
             '同比回落月': decline_txt, '零单月': zero_months},
    '关键率值': {str(name): _rate_points(vals)
                 for name, vals in (ms.get('rates') or {}).items()},
  }
  qs = quarter_series or {}
  qlabels = [str(x) for x in (qs.get('labels') or [])]
  qcur = [int(v or 0) for v in (qs.get('cur') or [])]
  if qlabels and qcur:
    out['季度'] = {qlabels[i]: qcur[i]
                   for i in range(min(len(qlabels), len(qcur)))}
  return out
