"""故障工单报告的固定统计与绘图 —— **全确定性，0 次 LLM**。

统计结构**刻意与 `event_compute` 同构**（同样的键：`trend/level/specialty/park/park_specialty/
accept/dc_level/quality/repeat/kpi/extras`），这样渲染层与解读契约只需要换"标签"，
不需要两套骨架 —— 报告格式统一正是用户的要求。

故障单与事件单**实测差异**（2026-10-15 用真实数据核对，127 行 × 29 列）：

- **`faultHandlingTime`**：故障处理时长（**毫秒**，119/127 有值；与 `faultHandlingDuration`
  的 `"10分38秒"` 吻合并换算一致）→ 这才是故障的"处理时效"口径，比事件单只能用的
  **验收时长**贴切得多。本节把它映射到与事件单同构的 `accept` 槽位。
- **`breakdownEquipmentType`**：故障设备类型（127/127 有值、**32 类且已是中文**：
  冷水机组/UPS蓄电池/冷却塔/CDU/视频监控系统…）→ 故障单最有价值的维度（直接指向设备治理），
  出**帕累托图**。
- `checkEndApprove.approveTime`（验收时长，112/127）**同时存在** → 与处理时长对比，
  回答"卡在处理还是卡在验收"。
- `deleteTime` 恒为 0（同事件单：**没有结束时间**）。
- 详情里另有 `equipmentBrand/equipmentModel`（品牌/型号）与 `replaceSparePartsVOS`（换件）——
  「故障根因与设备质量分析」章的详情依据，由 `tools/analysis_tools.py` 的详情白名单裁出来。
"""

import json
from pathlib import Path

import pandas as pd

# 共用纯助手：本进程 import 走这条；沙箱里源码已拼接注入（import 失败即忽略）
try:
  from service.scheduled_task.report.common import (
    CHART_MIN_ROWS, _add_compare, _all_ticket_nos, _bar_offsets, _bar_width,
    _build_scorecard, _counts_by_label, _cur_label,
    _date_axis, _day_str, _delta_attribution, _delta_text, _draw_cum_trend,
    _draw_mix_comp, _draw_mom_contrib, _draw_month_rates, _draw_month_trend,
    _draw_rhythm, _draw_scorecard, _draw_week_metrics, _dt_series, _emit,
    _human_minutes, _int_ticks, _legend_below, _level_palette,
    _mix_composition, _mix_shift, _month_rates, _month_rhythm, _month_series,
    _mom_attribution, _mom_top, _park_duration_extras, _park_level_extras,
    _parse_accept, _pct, _pct_text, _peak_day_extras, _period_text, _prev_label,
    _quarter_series, _rate_score, _repeat_concentration, _scale_score,
    _severity_colors,
    _timeout_tiers, _top_card, _week_rates, _week_series, _window_trend,
    _year_repeat_block,
  )
except ImportError:      # 沙箱：名字已随 common 源码注入
  pass

# 专业编码（同 ticket_codes.py；故障单的 specialty 与事件单同一套）
SPECIALTY_LABEL = {1: '供配电', 2: '制冷', 4: '智能化', 8: '其他'}

# 处理时长分箱（分钟，固定边界 → 跨期可比）：故障通常比事件快得多，故粒度更细
_DUR_BINS = [0, 15, 30, 60, 120, 240, 480, 1440, 4320, 10 ** 9]
_DUR_BIN_LABELS = ['<15分', '15-30分', '30-60分', '1-2时', '2-4时',
                   '4-8时', '8-12时', '12-24时', '>1天']

# 热力图最多展示的机房数
_HEATMAP_MAX_DC = 12
# 帕累托图取前 N 类设备
_PARETO_TOP = 10
# 部门时长分位的最小样本：单期有效样本更少的部门不出 P50/P90（也不判趋势）
_DEPT_MIN_N = 3


def _parse_ms(series: pd.Series) -> list:
  """毫秒数值列 → 分钟列表（非数值/<=0 记 None）。"""
  out = []
  for v in series:
    try:
      ms = float(v)
    except (TypeError, ValueError):
      out.append(None)
      continue
    out.append(ms / 60000.0 if ms > 0 else None)
  return out


def _dept_duration(frame: pd.DataFrame, minutes: list) -> dict:
  """按部门（`dc`）统计处理时长分位：单期有效样本 < `_DEPT_MIN_N` 的不给值。

  `minutes` 必须与 `frame` 行对齐（同源 `faultHandlingTime` 解析结果）；长度不符直接返回空，
  不猜。返回 `{部门名: {'n': 有效样本, 'p50': 分钟, 'p90': 分钟}}`。
  """
  if frame is None or 'dc' not in frame.columns or not len(frame):
    return {}
  if not minutes or len(minutes) != len(frame):
    return {}
  df = pd.DataFrame({'dc': frame['dc'].astype(str).str.strip(), 'm': minutes})
  df = df[~df['dc'].isin(('', 'nan', 'None'))].dropna(subset=['m'])
  if df.empty:
    return {}
  out = {}
  for name, g in df.groupby('dc')['m']:
    if len(g) < _DEPT_MIN_N:
      continue
    out[str(name)] = {'n': int(len(g)),
                      'p50': round(float(g.quantile(.5)), 1),
                      'p90': round(float(g.quantile(.9)), 1)}
  return out


def _overdue_rows(df: pd.DataFrame, minutes: list, lv_col: str, threshold: int) -> list[dict]:
  """处理时长超 `threshold` 分钟的单，按时长降序（Top5 与附录全量共用同一份）。

  `minutes` 与 `df` 行对齐（同源 `faultHandlingTime` 解析）；发生时间按东八区格式化。
  """
  if not len(df) or not minutes or len(minutes) != len(df):
    return []
  oc_str = [''] * len(df)
  if 'occurrenceTime' in df.columns:
    dt = pd.to_datetime(df['occurrenceTime'], unit='ms', utc=True, errors='coerce')
    oc_str = dt.dt.tz_convert('Asia/Shanghai').dt.strftime('%Y-%m-%d %H:%M').fillna('').tolist()
  lv = df[lv_col] if lv_col in df.columns else pd.Series([None] * len(df))
  rows = []
  for i, m in enumerate(minutes):
    if m is None or m <= threshold:
      continue
    r = df.iloc[i]
    raw_lv = lv.iloc[i]
    try:
      lvl = f'{int(raw_lv)}级'
    except (TypeError, ValueError):
      lvl = '' if raw_lv is None or pd.isna(raw_lv) else str(raw_lv)
    rows.append({
      'ticketNo': str(r.get('ticketNo') or ''),
      'projectName': str(r.get('projectName') or '')[:40],
      'equipmentType': str(r.get('breakdownEquipmentType') or ''),
      'company': str(r.get('companyName') or ''),
      'dc': str(r.get('dc') or ''),
      'level': lvl,
      'occurred': oc_str[i],
      'minutes': round(float(m), 1),
      'readable': _human_minutes(float(m)),
    })
  rows.sort(key=lambda x: (-x['minutes'], x['ticketNo']))
  return rows


# 综合评分维度（0~100）：故障单关注"量、处理快、闭环、不重复、高危不压手"
_SCORE_DIMS = (
  ('规模控制', '单量较上一期增长按 0.4×增幅% 扣分（最多扣 60 分、下限 40），持平或下降满分'
               '（无上期基数不扣分）。'),
  ('处理时效', '故障处理超时占比折分：100 − 0.6×处理超时占比（下限 40）。'),
  ('闭环质量', '故障关闭率与非驳回率加权（关闭率 60%，非驳回 40%）。'),
  ('重复故障管控', '未落在重复故障簇（同类设备同一地点）中的单占比。'),
  ('高危故障管控', '4 级及以上且未关闭的故障占比越低分越高。'),
)


def _score_inputs(df: pd.DataFrame, lv_col: str) -> dict:
  """评分所需的单期指标（本期/上一期同一套算法）。"""
  total = int(len(df)) if df is not None else 0
  minutes = _parse_ms(df['faultHandlingTime']) if 'faultHandlingTime' in df.columns \
      else [None] * total
  valid = [m for m in minutes if m is not None]
  repeat = _repeat_by_equipment(df) if total else []
  risk = _build_risk(df, minutes, lv_col, repeat) if total else {'high_open_n': 0}
  return {
    'total': total,
    'over_6h_rate': (_pct(sum(1 for m in valid if m > 360), len(valid))
                     if valid else None),
    'closed_rate': _pct(int((df['stage'] == 5).sum()) if 'stage' in df.columns else 0,
                        total),
    'reject_rate': _pct(int((df['status'] == 2).sum()) if 'status' in df.columns else 0,
                        total),
    'repeat_rate': _pct(sum(r['count'] for r in repeat), total),
    'high_open_rate': _pct(int(risk.get('high_open_n') or 0), total),
  }


def _scores(metrics: dict, prev_total: int) -> dict:
  return {
    '规模控制': _scale_score(metrics['total'], prev_total),
    '处理时效': _rate_score(metrics['over_6h_rate']),
    '闭环质量': 0.6 * metrics['closed_rate'] + 0.4 * (100 - metrics['reject_rate']),
    '重复故障管控': 100.0 - metrics['repeat_rate'],
    '高危故障管控': 100.0 - metrics['high_open_rate'],
  }


def _score_raw(m: dict) -> dict:
  """各维度的真实指标文案（与评分同源，趋势参考表并列展示）。"""
  over_6h = m.get('over_6h_rate')
  return {
    '规模控制': f"{m['total']} 起",
    '处理时效': f'超 6 小时占比 {over_6h}%' if over_6h is not None else '—',
    '闭环质量': f"关闭率 {m['closed_rate']}% · 驳回率 {m['reject_rate']}%",
    '重复故障管控': f"重复故障占比 {m['repeat_rate']}%",
    '高危故障管控': f"高风险未关闭占比 {m['high_open_rate']}%",
  }


def _bd_rate_specs(df, repeat_keys):
  """月报/年度关键率值：(名称, fn(sub) → 0~100)…（重复口径＝整期先聚类）。"""
  cols = getattr(df, 'columns', ())

  def _over_6h_rate(sub):
    if 'faultHandlingTime' not in getattr(sub, 'columns', ()):
      return None
    valid = [m for m in _parse_ms(sub['faultHandlingTime']) if m is not None]
    if not valid:
      return None
    return _pct(sum(1 for m in valid if m > 360), len(valid))

  def _reject_rate(sub):
    if 'status' not in getattr(sub, 'columns', ()):
      return None
    return _pct(int((sub['status'] == 2).sum()), len(sub))

  def _repeat_rate(sub):
    if not {'breakdownEquipmentType', 'occurrenceSite'} <= set(
        getattr(sub, 'columns', ())):
      return None
    key = (sub['breakdownEquipmentType'].astype(str).str.strip() + ' @ '
           + sub['occurrenceSite'].astype(str).str.strip())
    return _pct(int(key.isin(repeat_keys).sum()), len(sub))

  return [('处理超时占比', _over_6h_rate), ('驳回率', _reject_rate),
          ('重复故障率', _repeat_rate)]


def _with_prev(rows, prev_map):
  """具名计数行 → 补上一期计数：本期未出现的上期项补 0（供归因与占比迁移）。"""
  out, seen = [], set()
  for row in rows or []:
    name = str(row.get('label', row.get('name', '')) or '')
    if not name or name in seen:
      continue
    seen.add(name)
    out.append({'label': name, 'count': int(row.get('count', 0) or 0),
                'prev': int((prev_map or {}).get(name, 0) or 0)})
  for name in sorted(prev_map or {}):
    if name not in seen and int(prev_map[name] or 0) > 0:
      out.append({'label': name, 'count': 0, 'prev': int(prev_map[name])})
  return out


def _bd_mix_shift_inputs(df_prev, level, park, specialty, dept):
  """结构占比迁移四维度：本期行 + 上一期行（级别列按 prev 帧重选）。"""
  cols = getattr(df_prev, 'columns', ())
  prev_lv_col = 'breakDownLevel' if 'breakDownLevel' in cols else 'level'
  prev_level = ({str(r['label']): int(r['count'])
                 for r in (_counts_by_label(df_prev[prev_lv_col])
                           if prev_lv_col in cols else [])})
  prev_park = ({str(k): int(v) for k, v in df_prev['companyName'].value_counts().items()}
               if 'companyName' in cols else {})
  prev_specialty = {}
  if 'specialty' in cols:
    for k, v in df_prev['specialty'].value_counts().items():
      try:
        name = SPECIALTY_LABEL.get(int(k), str(k))
      except (TypeError, ValueError):
        name = str(k)
      prev_specialty[name] = int(v)
  prev_dept = {}
  if 'dc' in cols:
    s = df_prev['dc'].astype(str).str.strip()
    s = s[~s.isin(['', 'nan', 'None'])]
    prev_dept = {str(k): int(v) for k, v in s.value_counts().items()}
  dims = [
    ('级别', level, [{'label': k, 'count': v} for k, v in prev_level.items()]),
    ('园区', park, [{'name': k, 'count': v} for k, v in prev_park.items()]),
    ('专业', specialty, [{'label': k, 'count': v} for k, v in prev_specialty.items()]),
    ('部门', dept['rows'], [{'name': k, 'count': v} for k, v in prev_dept.items()]),
  ]
  return dims, {'级别': prev_level, '园区': prev_park, '专业': prev_specialty,
                '部门': prev_dept}


def _level_colors(labels):
  """故障级别色序：按严重度（0级最高＝最暖红 → 数字越大越冷）。"""
  palette = _severity_colors(5)
  out = []
  for lab in labels:
    text = str(lab)[:-1] if str(lab).endswith('级') else str(lab)
    try:
      idx = int(text)
    except ValueError:
      idx = 0
    out.append(palette[min(max(idx, 0), len(palette) - 1)])
  return out


def _mix_comp(df_cur, df_prev, level_rows, park_rows, period, lv_col='level'):
  """结构构成图数据：全国口径行＝各园区；单园区＝去年/本年（或上月/本月）两行。"""
  def _segs(frame):
    cols = getattr(frame, 'columns', ())
    col = lv_col if lv_col in cols else (
      'breakDownLevel' if 'breakDownLevel' in cols else lv_col)
    if frame is None or col not in cols:
      return []
    return [f'{int(v)}级' if pd.notna(v) else '' for v in frame[col]]

  labels = sorted((str(r['label']) for r in (level_rows or [])
                   if str(r['label']).endswith('级')
                   and str(r['label'])[:-1].isdigit()),
                  key=lambda s: int(s[:-1]))
  cur_seg = _segs(df_cur)
  if not labels or not cur_seg:
    return [], [], []
  rows = [str(p['name']) for p in (park_rows or [])]
  if len(rows) >= 2 and 'companyName' in df_cur.columns:
    row_vals = df_cur['companyName'].astype(str).tolist()
    seg_vals = cur_seg
  else:
    first, second = ('上月', '本月') if period == 'monthly' else ('去年', '本年')
    rows = [first, second]
    prev_seg = _segs(df_prev)
    row_vals = [first] * len(prev_seg) + [second] * len(cur_seg)
    seg_vals = prev_seg + cur_seg
  return rows, labels, _mix_composition(row_vals, seg_vals, rows, labels)


def compute_stats(df_cur: pd.DataFrame, df_prev: pd.DataFrame, window: dict) -> dict:
  """本期/上一期故障单 → 报告需要的全部统计（键与 `event_compute` 同构）。"""
  total = int(len(df_cur))
  prev_total = int(len(df_prev))
  cur_days = _day_str(df_cur['occurrenceTime']) if 'occurrenceTime' in df_cur else pd.Series([])
  day_counts = cur_days.value_counts().sort_index()

  mom = {'prev_total': prev_total, 'delta': total - prev_total,
         'pct': _pct(total - prev_total, prev_total) if prev_total else None}

  # 窗口完整日期轴（本期 6 天有单、上期 7 天时不再错位）；上一期按位置对位
  trend = _window_trend(df_cur, df_prev, 'occurrenceTime', window)
  day_count = len(trend['labels'])

  # 故障级别（列表字段名是 breakDownLevel，不是 level）
  lv_col = 'breakDownLevel' if 'breakDownLevel' in df_cur.columns else 'level'
  level = _counts_by_label(df_cur[lv_col]) if lv_col in df_cur else []
  specialty = (_counts_by_label(df_cur['specialty'], SPECIALTY_LABEL)
               if 'specialty' in df_cur else [])
  prev_specialty = {}
  if 'specialty' in df_prev:
    prev_specialty = {SPECIALTY_LABEL.get(int(k), str(k)): int(v)
                      for k, v in df_prev['specialty'].value_counts().items()}
  for row in specialty:
    row['prev'] = prev_specialty.get(row['label'])
  # 上一期占比的分母＝上一期非空计数（与 `_counts_by_label` 的本期口径一致）
  _add_compare(specialty, int(df_prev['specialty'].notna().sum())
               if 'specialty' in df_prev else 0)

  prev_park = {}
  if 'companyName' in df_prev:
    prev_park = {k: int(v) for k, v in df_prev['companyName'].value_counts().items()}
  park = []
  if 'companyName' in df_cur:
    for name, cnt in df_cur['companyName'].value_counts().items():
      n = int(cnt)
      park.append({'name': name, 'count': n, 'pct': _pct(n, total),
                   'prev': prev_park.get(name, 0)})
  _add_compare(park, prev_total)

  # 园区 × 专业（堆叠）
  park_specialty = {'parks': [p['name'] for p in park], 'specialties': [],
                    'matrix': [[] for _ in park]}
  if park and 'specialty' in df_cur.columns:
    for code, name in sorted(SPECIALTY_LABEL.items()):
      col = [int((df_cur[(df_cur['companyName'] == p['name'])]['specialty'] == code).sum())
             for p in park]
      if sum(col) > 0:
        park_specialty['specialties'].append(name)
        for i, v in enumerate(col):
          park_specialty['matrix'][i].append(v)

  # 园区 × 故障级别（第 5 章横向堆叠条：每个园区一条横条、按级别堆叠）。
  # ⚠️ 只做**正向堆叠**、不做「diverging（正负分列）」：级别没有负向概念，且平台未定义
  # 级别数值的大小方向（代判"哪级更严重"是禁忌），故按级别编码升序取色，颜色只表示"第几级"。
  park_level = {'parks': [p['name'] for p in park], 'levels': [],
                'matrix': [[] for _ in park]}
  if park and lv_col in df_cur.columns:
    for row in level:                      # level 已按编码升序，且只含出现过的级别
      code = int(str(row['label'])[:-1])
      col = [int((df_cur[df_cur['companyName'] == p['name']][lv_col] == code).sum())
             for p in park]
      if sum(col) > 0:
        park_level['levels'].append(row['label'])
        for i, v in enumerate(col):
          park_level['matrix'][i].append(v)

  # 故障部门分布（按 `dc` 部门/分部，已解析成中文名）+ 环比增减（本期−上期）
  # **+ 处置时长 P50/P90（本期与上一期同口径）**。
  # ⚠️ 不用 `occurrenceSite`：那是手写自由文本、**每单唯一**（实测 56 单 → 56 个地点、计数全为 1），
  # 做成 "Top10" 只会任取 10 个并列 1 的字符串，零信息量。部门才是能聚合的位置维度。
  # 时长口径：两期都从 `faultHandlingTime` 独立解析（df_prev 已取全量，不需要额外取数）——
  # 只有两期都有 P50 才给 `p50_delta`，否则 None：缺上期数据就不能判"恶化/改善"。
  cur_minutes = (_parse_ms(df_cur['faultHandlingTime'])
                 if 'faultHandlingTime' in df_cur.columns else [])
  prev_minutes = (_parse_ms(df_prev['faultHandlingTime'])
                  if 'faultHandlingTime' in df_prev.columns else [])
  dept = {'rows': [], 'classes': 0, 'min_n': _DEPT_MIN_N}
  if 'dc' in df_cur.columns:
    def _dc_counts(frame):
      if 'dc' not in frame.columns:
        return {}
      s = frame['dc'].astype(str).str.strip()
      s = s[~s.isin(['', 'nan', 'None'])]
      return {str(k): int(v) for k, v in s.value_counts().items()}
    cur_dc, prev_dc = _dc_counts(df_cur), _dc_counts(df_prev)
    cur_dur = _dept_duration(df_cur, cur_minutes)
    prev_dur = _dept_duration(df_prev, prev_minutes)
    # 键取并集：本期归零的部门（上期有、本期 0）也要出现，否则发散条形看不见"下降"
    keys = list(dict.fromkeys([*cur_dc.keys(), *prev_dc.keys()]))
    rows = []
    for k in keys:
      cd, pdur = cur_dur.get(k) or {}, prev_dur.get(k) or {}
      p50, prev_p50 = cd.get('p50'), pdur.get('p50')
      rows.append({
        'name': k, 'count': cur_dc.get(k, 0), 'prev': prev_dc.get(k, 0),
        'delta': cur_dc.get(k, 0) - prev_dc.get(k, 0),
        'pct': _pct(cur_dc.get(k, 0), total),
        'n_valid': cd.get('n', 0),
        'p50': p50, 'p90': cd.get('p90'), 'prev_p50': prev_p50,
        'p50_delta': (round(p50 - prev_p50, 1)
                      if p50 is not None and prev_p50 is not None else None),
      })
    rows.sort(key=lambda r: (-r['count'], r['name']))
    _add_compare(rows, prev_total)
    dept = {'rows': rows, 'classes': len(rows), 'min_n': _DEPT_MIN_N}

  # 设备类型（故障单标志性维度）：全部计数 + 帕累托前 N
  equip = (df_cur['breakdownEquipmentType'].astype(str).value_counts()
           if 'breakdownEquipmentType' in df_cur.columns else pd.Series([], dtype=int))
  equip_rows = [{'name': str(k), 'count': int(v), 'pct': _pct(int(v), total)}
                for k, v in equip.items()]
  pareto = equip_rows[:_PARETO_TOP]
  cum, running = [], 0
  for r in pareto:
    running += r['count']
    cum.append(_pct(running, max(sum(x['count'] for x in equip_rows), 1)))
  equipment = {'rows': equip_rows, 'pareto': pareto, 'cum_pct': cum,
               'classes': len(equip_rows)}

  # ---- 处理时效（**故障处理时长** faultHandlingTime，毫秒）----
  # 与事件单同构地放进 `accept` 槽位：渲染层只差"标签"，结构与表格形状完全一致
  minutes = cur_minutes                       # 已在部门块处解析（同一份数据）
  acc_minutes, _ = _parse_accept(df_cur)      # 验收时长（同一列 checkEndApprove）
  valid = [m for m in minutes if m is not None]
  accept = {'available': bool(valid), 'valid': len(valid), 'rows': total}
  if valid:
    s = pd.Series(valid)
    binned = pd.cut(s, bins=_DUR_BINS, labels=_DUR_BIN_LABELS,
                    include_lowest=True, right=False)
    hist_counts = binned.value_counts().reindex(_DUR_BIN_LABELS, fill_value=0)
    acc_valid = [m for m in acc_minutes if m is not None]
    accept.update({
      'p50': round(float(s.quantile(0.5)), 1),
      'p90': round(float(s.quantile(0.9)), 1),
      'p95': round(float(s.quantile(0.95)), 1),
      'min': round(float(s.min()), 1), 'max': round(float(s.max()), 1),
      'mean': round(float(s.mean()), 1),
      'readable': {'p50': _human_minutes(float(s.quantile(0.5))),
                   'p90': _human_minutes(float(s.quantile(0.9))),
                   'p95': _human_minutes(float(s.quantile(0.95))),
                   'mean': _human_minutes(float(s.mean())),
                   'max': _human_minutes(float(s.max()))},
      'hist': {'labels': list(_DUR_BIN_LABELS),
               'counts': [int(v) for v in hist_counts.tolist()]},
      # 验收时长（做"卡在处理还是卡在验收"的对比）
      'approve_valid': len(acc_valid),
      'approve_p50': round(float(pd.Series(acc_valid).quantile(0.5)), 1) if acc_valid else None,
      'approve_p90': round(float(pd.Series(acc_valid).quantile(0.9)), 1) if acc_valid else None,
      # 超 6 小时未处理完的占比（比事件单的"验收超时率"更贴切，故障有自己的时长）
      'over_6h_n': int((s > 360).sum()),
      'over_6h_rate': _pct(int((s > 360).sum()), len(s)),
      'timeout_n': None, 'timeout_base': 0, 'timeout_rate': None,
    })
    lv_of = df_cur[lv_col] if lv_col in df_cur.columns else pd.Series([None] * total)
    by_level: dict[str, list] = {}
    for lv, mins in zip(lv_of.tolist(), minutes):
      if mins is None or lv is None or pd.isna(lv):
        continue
      by_level.setdefault(f'{int(lv)}级', []).append(round(mins, 2))
    accept['by_level'] = {k: by_level[k] for k in sorted(by_level)}
    accept['by_level_stat'] = {
      k: {'单数': len(v), 'P50分钟': round(pd.Series(v).quantile(.5), 1),
          'P90分钟': round(pd.Series(v).quantile(.9), 1)}
      for k, v in accept['by_level'].items()}
  else:
    accept.update({'p50': None, 'p90': None, 'p95': None, 'readable': {},
                   'hist': {'labels': list(_DUR_BIN_LABELS),
                            'counts': [0] * len(_DUR_BIN_LABELS)},
                   'approve_valid': 0, 'approve_p50': None, 'approve_p90': None,
                   'over_6h_n': 0, 'over_6h_rate': None,
                   'timeout_n': None, 'timeout_base': 0, 'timeout_rate': None,
                   'by_level': {}, 'by_level_stat': {}})
  # 超时单清单（第 8 章 Top5 + 附录全量；纯列表数据、不依赖详情）
  overdue = {}
  if valid:
    overdue_rows = _overdue_rows(df_cur, minutes, lv_col, 360)
    n = len(overdue_rows)
    if n:
      # 超时单按维度聚合：全国口径按园区（`companyName`），单园区口径按部门（`dc`）。
      # 供第 8 章出「超时集中在哪」的分布图（数量 + 超时率双指标）。
      nationwide = 'companyName' in df_cur.columns
      gcol = 'companyName' if nationwide else 'dc'
      gkey, glabel = ('company', '园区') if nationwide else ('dc', '部门')
      gvals = df_cur[gcol] if gcol in df_cur.columns else pd.Series([None] * len(df_cur))
      # 各组有效时长单量（超时率分母）：与超时单同一分组键、同一归一（空 → 未标注）
      base_agg: dict[str, int] = {}
      for i, m in enumerate(minutes):
        if m is None:
          continue
        g = str(gvals.iloc[i] or '').strip() or '未标注'
        base_agg[g] = base_agg.get(g, 0) + 1
      agg: dict[str, int] = {}
      for r in overdue_rows:
        g = str(r.get(gkey) or '').strip() or '未标注'
        agg[g] = agg.get(g, 0) + 1
      by_group = sorted(({'name': k, 'count': v, 'base': base_agg.get(k, 0),
                          'rate': _pct(v, base_agg[k]) if base_agg.get(k) else None}
                         for k, v in agg.items()),
                        key=lambda x: (-x['count'], x['name']))
      overdue = {'threshold_min': 360, 'n': n, 'base': len(valid),
                 'rate': _pct(n, len(valid)), 'severe': overdue_rows[:5],
                 'all': overdue_rows, 'all_count': n, 'nationwide': nationwide,
                 'group_label': glabel, 'by_group': by_group}

  # 设备类型 × 处理时长（第 6 章散点：x=单量, y=P50 处理时长 → 治理优先级 = 高频且高耗时）
  scatter = []
  if valid and 'breakdownEquipmentType' in df_cur.columns:
    sc = pd.DataFrame({'equip': df_cur['breakdownEquipmentType'].astype(str).values,
                       'minutes': minutes}).dropna(subset=['minutes'])
    if len(sc):
      g = sc.groupby('equip')['minutes']
      agg = pd.DataFrame({'单量': g.count(), 'P50分钟': g.quantile(.5).round(1)}).reset_index()
      scatter = [{'name': str(r['equip']), 'count': int(r['单量']), 'p50_min': float(r['P50分钟'])}
                 for _, r in agg.sort_values(['单量', 'equip'],
                                             ascending=[False, True]).iterrows()]
  equipment['scatter'] = scatter

  # 机房 × 级别（热力图）
  dc_level = {'dcs': [], 'levels': [], 'matrix': []}
  if 'dc' in df_cur.columns and lv_col in df_cur.columns and total:
    top_dcs = [str(k) for k in df_cur['dc'].value_counts().head(_HEATMAP_MAX_DC).index]
    lv_labels = [row['label'] for row in level]
    dc_level = {'dcs': top_dcs, 'levels': lv_labels,
                'matrix': [[int((df_cur[df_cur['dc'] == dc][lv_col] == int(lab[:-1])).sum())
                            for lab in lv_labels] for dc in top_dcs]}

  # 工单质量：只用有字段支撑的派生指标
  reject_n = int((df_cur['status'] == 2).sum()) if 'status' in df_cur.columns else 0
  closed_n = int((df_cur['stage'] == 5).sum()) if 'stage' in df_cur.columns else 0
  repeat = _repeat_by_equipment(df_cur)   # 口径见函数 docstring
  repeat_n = sum(r['count'] for r in repeat)
  quality = {
    'over_6h_rate': accept.get('over_6h_rate'),
    'over_6h_n': accept.get('over_6h_n'),
    'reject_n': reject_n,
    'reject_rate': _pct(reject_n, total),
    'closed_n': closed_n,
    'closed_rate': _pct(closed_n, total),
    'repeat_classes': len(repeat),
    'repeat_n': repeat_n,
    'repeat_rate': _pct(repeat_n, total),
    'timeout_rate': None, 'timeout_n': None, 'timeout_base': 0,
  }

  # ---- 综合评分（雷达图）：本期与上一期同口径；级别列按各自帧重选（缺列回退 level）----
  period = (window or {}).get('period')
  prev_lv_col = 'breakDownLevel' if 'breakDownLevel' in df_prev.columns else 'level'
  cur_m = _score_inputs(df_cur, lv_col)
  prev_m = _score_inputs(df_prev, prev_lv_col)
  cur_scores = _scores(cur_m, prev_m['total'])
  prev_scores = _scores(prev_m, cur_m['total'])
  scorecard = _build_scorecard([
    (dim, _period_text(period, meaning), cur_scores[dim], prev_scores[dim])
    for dim, meaning in _SCORE_DIMS
  ], cur_raw=_score_raw(cur_m), prev_raw=_score_raw(prev_m))

  # 现存风险清单（第 10 章，确定性）：未关闭 / 长时间未处理 / 重复故障
  risk = _build_risk(df_cur, minutes, lv_col, repeat)

  # 可归因切片（与事件单同名同义，供解读"点名对象"）
  extras: dict = {}
  if valid and 'dc' in df_cur.columns:
    w = pd.DataFrame({'dc': df_cur['dc'], 'minutes': minutes}).dropna(subset=['dc'])
    if len(w):
      g = w.groupby('dc')['minutes']
      agg = pd.DataFrame({'单数': g.count(), 'P50分钟': g.quantile(.5).round(1),
                          'P90分钟': g.quantile(.9).round(1)}).reset_index()
      agg = agg[agg['单数'] >= 3]
      extras['最慢部门'] = [{'部门': r['dc'], '单数': int(r['单数']),
                       'P50分钟': float(r['P50分钟']), 'P90分钟': float(r['P90分钟'])}
                      for _, r in agg.sort_values(['P90分钟', 'dc'],
                                                  ascending=[False, True]).head(3).iterrows()]
    longest = pd.DataFrame({'dc': df_cur['dc'], 'minutes': minutes,
                            'name': df_cur.get('projectName'),
                            'ticketNo': df_cur.get('ticketNo')}).dropna(subset=['minutes'])
    extras['最长处理单'] = [
      {'部门': r['dc'], '分钟': round(float(r['minutes']), 1), '故障': str(r['name'])[:40],
       '工单编号': str(r.get('ticketNo') or '')}
      for _, r in longest.sort_values(['minutes', 'ticketNo'],
                                      ascending=[False, True]).head(3).iterrows()]
  extras['设备类型Top'] = equip_rows[:8]
  movers = [{'园区': p['name'], '本期': p['count'], '上一期': p['prev'],
             '环比': p['count'] - p['prev']} for p in park]
  movers.sort(key=lambda m: (-abs(m['环比']), m['园区']))
  extras['园区环比变动最大'] = movers[:4]

  # ---- 可归因切片（两类共用，实现见 common.py；本节只做装配）----
  # 缺了这些，第 4/7 章的图说明只能写"数据缺失"（实为切片没喂），行动计划也点不到具体对象。
  if valid and 'companyName' in df_cur.columns:
    extras['各园区时长'] = _park_duration_extras(df_cur, minutes)
  if 'companyName' in df_cur.columns and lv_col in df_cur.columns and len(df_cur):
    extras['各园区级别构成'] = _park_level_extras(df_cur, df_cur[lv_col])
  if valid:
    tiers = _timeout_tiers(df_cur, minutes, SPECIALTY_LABEL, first=('>6 小时', 360))
    if tiers:
      extras['超时分档'] = tiers
  if prev_total:
    attribution = _mom_attribution(df_cur, df_prev, SPECIALTY_LABEL)
    if attribution:
      extras['环比归因'] = attribution
  peak_row = _peak_day_extras(df_cur, cur_days, day_counts, total, SPECIALTY_LABEL)
  if peak_row:
    extras['峰值日构成'] = peak_row
  if repeat:
    extras['重复问题集中度'] = _repeat_concentration(repeat)

  # ---- KPI 卡片 ----
  kpi = {
    'total': {'value': str(total), 'sub': f'{_prev_label(period)} {prev_total} 单'},
    'daily_avg': {'value': f'{round(total / max(day_count, 1), 1)}',
                  'sub': f'覆盖 {day_count} 天'},
    'mom': {'value': (_delta_text(mom["delta"]) if prev_total else '—'),
            'sub': (_pct_text(mom['pct'], signed=True)
                    if mom['pct'] is not None else _period_text(period, '无上期基数'))},
    'top_level': _top_card(level, '最多级别'),
    'top_specialty': _top_card(specialty, '专业集中度'),
    'dept_top': ({'value': dept['rows'][0]['name'][:8],
                  'sub': f"{dept['rows'][0]['count']} 单（{dept['rows'][0]['pct']}%）"
                         f" · 共 {dept['classes']} 个部门"}
                 if dept['rows'] else {'value': '—', 'sub': '无数据'}),
    'park_top2': ({'value': f'{sum(p["count"] for p in park[:2])}', 'sub':
                   f'{park[0]["name"][:6]} 等前 2 个园区'}
                  if len(park) >= 2 else {'value': '—', 'sub': '无数据'}),
    'p90_duration': ({'value': accept['readable'].get('p90', '—'),
                      'sub': f"超 6 小时 {accept['over_6h_n']} 单（{accept['over_6h_rate']}%）"}
                     if accept.get('available') else {'value': '—', 'sub': '处理时长未回填'}),
    'equipment_top': ({'value': equipment['pareto'][0]['name'][:6],
                       'sub': f"{equipment['pareto'][0]['count']} 单（{equipment['pareto'][0]['pct']}%）"
                              f" · 共 {equipment['classes']} 类"}
                      if equipment['pareto'] else {'value': '—', 'sub': '无数据'}),
  }

  out = {
    'window': window, 'total': total, 'prev_total': prev_total,
    'daily_avg': round(total / max(day_count, 1), 1),
    'mom': mom, 'trend': trend, 'level': level, 'specialty': specialty,
    'park': park, 'park_specialty': park_specialty, 'park_level': park_level,
    'equipment': equipment,
    'dept': dept, 'accept': accept, 'dc_level': dc_level, 'quality': quality,
    'repeat': repeat, 'risk': risk, 'kpi': kpi, 'extras': extras,
    'scorecard': scorecard,
    # 超时单（>6 小时）：第 8 章 Top5 + 附录全量；无超时则不带该键（渲染层按 .get('n') 门控）
    **({'overdue': overdue} if overdue else {}),
    # 第 10 章要取详情的代表单（工作流按它去 fetch_row_details）
    'detail_targets': _detail_targets(df_cur, repeat, equipment),
    'detail_all': (_all_ticket_nos(df_cur)
                   if (window or {}).get('period') == 'weekly' else []),
    'charts_suppressed': total < CHART_MIN_ROWS,
  }
  # 周期专属维度（周报**不写这些键**，输出逐字不变）
  rate_specs = (_bd_rate_specs(df_cur, {r['name'] for r in repeat})
                if period in ('monthly', 'yearly') else [])
  if period == 'monthly':
    out['rhythm'] = _month_rhythm(trend, window, '起')
    out['mom_top'] = _mom_top(
      {'level': level, 'park': park, 'specialty': specialty, 'dept': dept},
      [('级别', 'level'), ('园区', 'park'), ('专业', 'specialty'), ('部门', 'dept')])
    dims, prev_maps = _bd_mix_shift_inputs(df_prev, level, park, specialty, dept)
    out['mix_shift'] = _mix_shift(dims, prev_total=prev_total)
    mom_dims = {
      dim: _with_prev(rows, prev_maps[dim])
      for dim, rows in (('级别', level), ('园区', park), ('专业', specialty),
                        ('部门', dept['rows']))}
    primary = next((k for k in ('园区', '部门', '级别', '专业')
                    if len(mom_dims[k]) >= 2), '级别')
    out['mom_decomp'] = {
      'cur_total': total, 'prev_total': prev_total, 'delta': total - prev_total,
      'primary': primary,
      'dims': {k: _delta_attribution(rows, total, prev_total)
               for k, rows in mom_dims.items()}}
    out['week_metrics'] = {
      'series': _week_series(df_cur, 'occurrenceTime', window),
      'rates': _week_rates(df_cur, 'occurrenceTime', window, rate_specs)}
  elif period == 'yearly':
    dims, _ = _bd_mix_shift_inputs(df_prev, level, park, specialty, dept)
    out['mix_shift'] = _mix_shift(dims, prev_total=prev_total)
    ms = _month_series(df_cur, df_prev, 'occurrenceTime', window)
    ms['rates'] = _month_rates(df_cur, 'occurrenceTime', rate_specs, window)
    out['month_series'] = ms
    out['quarter_series'] = _quarter_series(df_cur, df_prev, 'occurrenceTime', window)
    dt_cur = (_dt_series(df_cur['occurrenceTime'])
              if 'occurrenceTime' in df_cur.columns else None)
    names_cur = ((df_cur['breakdownEquipmentType'].astype(str).str.strip() + ' @ '
                  + df_cur['occurrenceSite'].astype(str).str.strip())
                 if {'breakdownEquipmentType', 'occurrenceSite'} <= set(df_cur.columns)
                 else None)
    out['year_repeat'] = _year_repeat_block(
      dt_cur, names_cur, repeat, total, repeat_rate=quality['repeat_rate'])
  return out


def _detail_targets(df: pd.DataFrame, repeat: list[dict], equipment: dict,
                    top_n: int = 5) -> list[str]:
  """第 10 章"取详情"的代表单编号：**先重复故障、不足则按设备类型 Top 补足**。

  为什么不能只看重复：全国·周窗口里"同类设备同地点 ≥2 次"很可能是 0（实测 56 单 → 0 类），
  于是最有治理价值的第 10 章（品牌/型号/备件/原因）会整章空着。设备类型才是故障单的主维度，
  所以按设备类型 Top 各取一张代表单兜底 —— 这一章本就叫「高频故障根因与备件分析」。
  """
  out: list[str] = []
  for r in repeat:
    no = r.get('ticketNo')
    if no and no not in out:
      out.append(no)
  if len(out) >= top_n or 'breakdownEquipmentType' not in df.columns:
    return out[:top_n]
  for row in equipment.get('rows') or []:
    sub = df[df['breakdownEquipmentType'].astype(str) == row['name']]
    nos = sorted(str(v) for v in sub.get('ticketNo', pd.Series(dtype=str)).tolist()
                 if isinstance(v, str) and v.strip())
    if nos and nos[0] not in out:
      out.append(nos[0])
    if len(out) >= top_n:
      break
  return out[:top_n]


def _repeat_by_equipment(df: pd.DataFrame) -> list[dict]:
  """故障单的「重复」= **同类设备在同一地点反复故障**。

  为什么不用事件单那套"按故障名称聚类"：实测故障名几乎不重名（本周 30 条 → 重复类别 0），
  按名称聚类会让这一整章永远空着。故障的重复要看"哪台/哪类设备在哪个机房反复出问题"，
  这才是指向设备治理的口径。
  """
  if not {'breakdownEquipmentType', 'occurrenceSite'} <= set(df.columns):
    return []
  key = (df['breakdownEquipmentType'].astype(str).str.strip() + ' @ '
         + df['occurrenceSite'].astype(str).str.strip())
  counts = key.value_counts()
  rows = sorted(((str(k), int(v)) for k, v in counts[counts >= 2].items()),
                key=lambda t: (-t[1], t[0]))
  out = []
  for name, cnt in rows:
    sub = df[key == name]
    tickets = sorted(str(v) for v in sub.get('ticketNo', pd.Series(dtype=str)).tolist()
                     if isinstance(v, str) and v.strip())
    parks = sorted({str(p) for p in sub.get('companyName', []) if isinstance(p, str)})
    dcs = sorted({str(d) for d in sub.get('dc', []) if isinstance(d, str)})
    out.append({'name': name, 'count': cnt, 'parks': parks, 'dcs': dcs,
                '集中机房': dcs[0] if dcs else '', '集中机房单数': cnt,
                'ticketNo': tickets[0] if tickets else ''})
  return out


def _build_risk(df: pd.DataFrame, minutes: list, lv_col: str, repeat: list[dict]) -> dict:
  """现存风险清单（**确定性**）：未关闭 / 长时间未处理（>3 天）/ 重复故障。

  为什么单列这一章：故障报告要回答"现在还有哪些没收干净"，这是管理层最关心的一张清单，
  且与事件报告的口径不同（事件单没有"未关闭/重复设备"这套风险口径）。每类附代表工单编号。
  """
  total = len(df)

  def _tickets(sub: pd.DataFrame, k: int = 5) -> list[str]:
    if 'ticketNo' not in sub.columns:
      return []
    return sorted(str(v) for v in sub['ticketNo'].tolist()
                  if isinstance(v, str) and v.strip())[:k]

  open_mask = (df['stage'] != 5).to_numpy() if 'stage' in df.columns else None
  long_mask = ((pd.Series(minutes) > 4320).to_numpy()
               if minutes and len(minutes) == total else None)
  high_open_n = 0
  if open_mask is not None and lv_col in df.columns:
    lv = pd.to_numeric(df[lv_col], errors='coerce')
    high_open_n = int(((lv >= 4) & open_mask).sum())

  open_n = int(open_mask.sum()) if open_mask is not None else 0
  long_n = int(long_mask.sum()) if long_mask is not None else 0
  repeat_n = sum(r['count'] for r in repeat)
  rows = [
    {'风险': '未关闭故障单', '单数': open_n, '口径': '阶段不为「故障关闭」',
     '代表工单': _tickets(df[open_mask]) if open_mask is not None else []},
    {'风险': '长时间未处理（超 3 天）', '单数': long_n, '口径': '故障处理时长超过 3 天',
     '代表工单': _tickets(df[long_mask]) if long_mask is not None else []},
    {'风险': '重复故障（设备类型 @ 地点）', '单数': repeat_n,
     '口径': '同类设备在同一地点发生 2 次及以上',
     '代表工单': [r['ticketNo'] for r in repeat[:5] if r.get('ticketNo')]},
  ]
  return {'open_n': open_n, 'open_rate': _pct(open_n, total),
          'long_n': long_n, 'long_rate': _pct(long_n, total),
          'high_open_n': high_open_n, 'rows': rows}


# ==================== 绘图（9 张，全确定性；图表上不加数据标签） ====================

def draw_charts(df_cur: pd.DataFrame, df_prev: pd.DataFrame, stats: dict, plt, rz_save,
                rz_heat=(), rz_level=()) -> None:
  """画 9 张图到 charts/。`plt`/`rz_save`/`rz_heat`/`rz_level` 由调用方传入（沙箱预置 / 单测自备）。"""
  if stats.get('charts_suppressed'):
    return                                  # 样本 < CHART_MIN_ROWS：图表没有分布可言，章节用表格呈现
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  _MAIN, _CUR, _PREV, _ACCENT = colors[0], colors[0], colors[1], colors[3]
  _UP, _DOWN = colors[2], colors[1]          # 发散条形：增（恶化）＝橙，减（改善）＝绿
  period = (stats.get('window') or {}).get('period')
  cur_l, prev_l = _cur_label(period), _prev_label(period)
  # 图 0 综合评分（雷达：本期 vs 上一期；分数见第 2 章表格）
  _draw_scorecard(stats.get('scorecard'), '00_scorecard', plt, rz_save,
                  cur_label=cur_l, prev_label=prev_l)

  # 图 1 日趋势（本期深蓝 / 上一期绿）
  fig, ax = plt.subplots()
  ax.plot(range(len(stats['trend']['cur'])), stats['trend']['cur'], marker='o',
          label=cur_l, color=_CUR)
  ax.plot(range(len(stats['trend']['prev'])), stats['trend']['prev'], marker='o',
          linestyle='--', label=prev_l, color=_PREV)
  _date_axis(ax, stats['trend']['labels'])
  ax.set_xlabel('日期'), ax.set_ylabel('故障单量')
  _int_ticks(ax)
  _legend_below(ax)
  _emit(fig, '01_trend', plt, rz_save)

  # 图 1b 月内周节奏（工作日 vs 周末 日均）：仅月报有数据，周报直接跳过
  if stats.get('rhythm'):
    _draw_rhythm(stats['rhythm'], '01b_month_rhythm', plt, rz_save)

  # 月报/年度专属图（按 stats 键存在与否门控，周报不画、图号不变）
  if stats.get('mom_decomp'):
    md = stats['mom_decomp']
    rows = list((md.get('dims') or {}).get(md.get('primary')) or [])[:8]
    _draw_mom_contrib(rows, '01c_mom_contrib', plt, rz_save, '起')
  if stats.get('mix_shift'):
    lv_col = ('breakDownLevel' if 'breakDownLevel' in df_cur.columns
              else 'level')
    rows, cols, pct = _mix_comp(
      df_cur, df_prev, stats.get('level') or [], stats.get('park') or [],
      period, lv_col)
    _draw_mix_comp(rows, cols, pct, _level_colors(cols), '03b_mix_shift',
                   plt, rz_save)
  if stats.get('week_metrics'):
    _draw_week_metrics(stats['week_metrics'], '02c_week_metrics', plt, rz_save)
    _draw_cum_trend(stats['trend'], '02b_cum_trend', plt, rz_save, '起')
  if stats.get('month_series'):
    _draw_month_trend(stats['month_series'], '01b_month_trend', plt, rz_save, '起')
    _draw_month_rates(stats['month_series'], '02c_month_rates', plt, rz_save)

  # 图 2 故障级别分布
  fig, ax = plt.subplots()
  ax.bar([r['label'] for r in stats['level']], [r['count'] for r in stats['level']],
         width=_bar_width(len(stats['level'])), color=_MAIN)
  ax.set_xlabel('故障级别'), ax.set_ylabel('故障单量')
  _int_ticks(ax)
  _emit(fig, '02_level', plt, rz_save)

  # 图 3 各园区（本期 vs 上一期）
  fig, ax = plt.subplots()
  names = [p['name'] for p in stats['park']]
  xs = range(len(names))
  width = _bar_width(len(names), 2)
  cur_off, prev_off = _bar_offsets(len(names), 2)
  ax.bar([x + cur_off for x in xs], [p['count'] for p in stats['park']], width=width,
         label=cur_l, color=_CUR)
  ax.bar([x + prev_off for x in xs], [p['prev'] for p in stats['park']], width=width,
         label=prev_l, color=_PREV)
  ax.set_xticks(list(xs)), ax.set_xticklabels(names, rotation=15)
  ax.set_ylabel('故障单量')
  _int_ticks(ax)
  _legend_below(ax)
  _emit(fig, '03_park', plt, rz_save)

  # 图 4 各园区 × 故障级别结构（横向堆叠条，第 5 章）—— 一眼横向比较"哪个园区的级别结构更重"。
  # 配色取用户提供的示例色板（蓝→橙→红，按级别升序等跨度取）；图内不画数据标签，靠轴读数。
  pl = stats.get('park_level') or {}
  pl_parks, pl_levels = pl.get('parks') or [], pl.get('levels') or []
  pl_matrix = pl.get('matrix') or []
  if pl_parks and pl_levels:
    order = sorted(range(len(pl_parks)),
                   key=lambda i: -(sum(pl_matrix[i]) if i < len(pl_matrix) else 0))
    park_names = [pl_parks[i] for i in order]
    pal = _level_palette(pl_levels, rz_level or colors)
    fig, ax = plt.subplots(figsize=(9.0, max(2.6, 0.5 * len(park_names) + 1.4)))
    lefts = [0] * len(park_names)
    height = _bar_width(len(park_names))
    for j, lab in enumerate(pl_levels):
      vals = [(pl_matrix[i][j] if i < len(pl_matrix) and j < len(pl_matrix[i]) else 0)
              for i in order]
      ax.barh(park_names, vals, left=lefts, height=height, color=pal[j], label=lab,
              edgecolor='white', linewidth=0.8)
      lefts = [l + v for l, v in zip(lefts, vals)]
    ax.invert_yaxis()                          # 单量最大的园区在最上
    ax.set_xlabel('故障单量')
    _int_ticks(ax, 'x')
    _legend_below(ax)
    _emit(fig, '09_park_level', plt, rz_save)

  # 图 4 **设备类型帕累托**（柱 + 累计占比折线）—— 故障单的标志性图：
  # 一眼看出"哪几类设备贡献了 80% 的故障"。累计占比是**轴线数字**不是数据标签，不违反"图不加标签"。
  eq = stats['equipment']['pareto']
  if eq:
    fig, ax = plt.subplots()
    xs = range(len(eq))
    ax.bar(xs, [r['count'] for r in eq], width=_bar_width(len(eq)), color=_MAIN,
           label='故障单量')
    ax.set_xticks(list(xs))
    ax.set_xticklabels([r['name'] for r in eq], rotation=30, ha='right')
    ax.set_ylabel('故障单量')
    _int_ticks(ax)
    ax2 = ax.twinx()
    ax2.plot(list(xs), stats['equipment']['cum_pct'], marker='o', color=_ACCENT,
             label='累计占比')
    ax2.set_ylabel('累计占比（%）')
    ax2.set_ylim(0, 105)
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    _legend_below(ax, ncol=2, handles=h1 + h2, labels=l1 + l2)
    _emit(fig, '04_equipment_pareto', plt, rz_save)

  # 图 5 设备类型 × 处理时长 散点（x=单量, y=P50 处理时长）—— 故障单专属：
  # 右上象限＝"高频且高耗时"＝治理优先级最高。中位象限线是辅助线，不是数据标签（不加点标注）。
  sc = stats['equipment'].get('scatter') or []
  if len(sc) >= 2:
    fig, ax = plt.subplots()
    xs = [r['count'] for r in sc]
    ys = [r['p50_min'] for r in sc]
    ax.scatter(xs, ys, s=70, color=_MAIN, alpha=0.75, edgecolors='white',
               linewidths=0.8, zorder=3)
    ax.axvline(pd.Series(xs).median(), color=_ACCENT, linestyle='--', linewidth=1)
    ax.axhline(pd.Series(ys).median(), color=_ACCENT, linestyle='--', linewidth=1)
    ax.set_xlabel('故障单量'), ax.set_ylabel('处理时长 P50（分钟）')
    _int_ticks(ax, 'x')
    _emit(fig, '05_equipment_scatter', plt, rz_save)

  # 图 6 各部门故障环比增减（发散条形：本期 − 上期）—— 事件单没有的维度。
  # 增（恶化）＝橙向右，减（改善）＝绿向左，绕 0 分列；不画数据标签，靠轴读数。
  dept_rows = (stats.get('dept') or {}).get('rows') or []
  changed = [r for r in dept_rows if r.get('delta')]        # 只列有变化的部门，0 变化不占位置
  if changed:
    sel = sorted(changed, key=lambda r: -abs(r['delta']))[:12]   # 取变动最大的 12 个
    sel.sort(key=lambda r: r['delta'])                           # barh 自下而上 → 升序让增幅最大在最上
    fig, ax = plt.subplots(figsize=(8.4, max(2.6, 0.42 * len(sel) + 1.2)))
    ax.barh([r['name'] for r in sel], [r['delta'] for r in sel],
            height=_bar_width(len(sel)),
            color=[_UP if r['delta'] > 0 else _DOWN for r in sel])
    ax.axvline(0, color='#8a8f98', linewidth=0.8)
    ax.set_xlabel(_period_text(period, '环比增减（本期 − 上期，单）'))
    _int_ticks(ax, 'x')
    _emit(fig, '06_dept_bar', plt, rz_save)

  # 图 7 处理时长区间分布（直方图）
  fig, ax = plt.subplots()
  hist = stats['accept']['hist']
  ax.bar(hist['labels'], hist['counts'], width=_bar_width(len(hist['labels'])),
         color=_MAIN)
  ax.set_xlabel('故障处理时长'), ax.set_ylabel('故障单量')
  ax.set_xticklabels(hist['labels'], rotation=30, ha='right')
  _int_ticks(ax)
  _emit(fig, '07_duration_hist', plt, rz_save)

  # 图「超时工单分布」（第 8 章）：全国按园区、单园区按部门 —— 一眼看超时集中在哪。
  # 双指标但**分两张并排小图**（不叠双轴）：左「超时单数」蓝条（整数计数轴），右「超时率」
  # 绿条（0~100%），共享公司名 y 轴。两个量纲各占一条轴、各自可比 —— 单数与百分比并排比
  # 长短是无效比较（同一行谁长取决于刻度），双轴会误导，故拆开。某组无有效时长样本时该组
  # 比例留空（nan 不绘制）；全为 None 时只画左图。
  info = stats.get('overdue') or {}
  og = info.get('by_group') or []
  if og:
    glabel = info.get('group_label') or ''
    rows = og[::-1]                               # barh 自下而上 → 数量最多在最上
    ys = list(range(len(rows)))
    labels = [r['name'] for r in rows]
    counts = [r['count'] for r in rows]
    has_rate = any(r.get('rate') is not None for r in rows)
    height = max(3.4, 0.6 * len(rows) + 2.0)
    if has_rate:
      fig, (axc, axr) = plt.subplots(1, 2, figsize=(8.4, height), sharey=True)
    else:
      fig, axc = plt.subplots(figsize=(8.4, height))
      axr = None
    bw = _bar_width(len(rows))
    axc.barh(ys, counts, height=bw, color=_MAIN)
    axc.set_yticks(ys)
    axc.set_yticklabels(labels)
    if glabel:
      axc.set_ylabel(glabel)
    axc.set_xlabel('超时单数')
    _int_ticks(axc, 'x')
    if axr is not None:
      rates = [r['rate'] if r.get('rate') is not None else float('nan') for r in rows]
      axr.barh(ys, rates, height=bw, color=_DOWN)
      axr.set_xlim(0, 100)
      axr.set_xlabel('超时率（%）')
    _emit(fig, '10_overdue_group', plt, rz_save)


def main(plt, rz_save, rz_heat=(), rz_level=()) -> None:
  """沙箱入口：读 cwd 下的 data.csv / prev.csv → 写 stats.json + charts/。

  `rz_level`（示例级别色板）缺省时从沙箱命名空间取 `RZ_LEVEL_COLORS`（由样式注入）——
  这样 `render.run_compute` 对事件/故障两类 compute 用**同一条 `main(...)` 调用**，无需分支。
  """
  cur = pd.read_csv('data.csv')
  prev_path = Path('prev.csv')
  prev = pd.read_csv(prev_path) if prev_path.is_file() else pd.DataFrame()
  window_path = Path('window.json')
  window = json.loads(window_path.read_text(encoding='utf-8')) if window_path.is_file() else {}
  stats = compute_stats(cur, prev, window)
  Path('stats.json').write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
  draw_charts(cur, prev, stats, plt, rz_save, rz_heat,
              rz_level or globals().get('RZ_LEVEL_COLORS') or ())
  print(json.dumps({'rows_cur': stats['total'], 'rows_prev': stats['prev_total'],
                    'equipment_classes': stats['equipment']['classes'],
                    'charts': len(list(Path('charts').glob('*.png')))}, ensure_ascii=False))
