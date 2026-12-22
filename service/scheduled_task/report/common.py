"""两类报告共用的**纯助手** —— 事件工单与故障工单都用它，保证口径与写法只有一份。

⚠️ **沙箱里不能 import 本模块**（`python -I` 忽略 PYTHONPATH/user site）：
`render.run_compute()` 会把**本文件源码**与该类型的 compute 源码**拼接后注入**沙箱，
所以这里只能放"纯函数 + 沙箱已有的依赖（pd/plt）"，不能 import 项目内其它模块。

compute 模块（`event_compute` / `breakdown_compute`）本进程 import 时靠一段
`try: from ...common import …` 拿到这些名字；在沙箱里那段 import 会失败并被忽略
（源码已拼接，名字本就在同一命名空间）。
"""

import ast
import math

import pandas as pd

# 图表最小样本：本期少于此单量时不出图 —— 一两条数据的"分布"没有形状，
# 只剩 0/1 刻度和 100% 占比，图反而比表格更难读（2026-10-18 实测：全国周报仅 1 单仍出 9 张图）。
CHART_MIN_ROWS = 3

# 部门表最多印几行。**渲染、事实、解读三处必须同一切片** —— 否则模型会点名表里
# 看不到的部门（2026-10-29：要点里出现 B1M4 分部，而表格只印前 12 行）。
DEPT_TABLE_LIMIT = 12


def _cur_label(period) -> str:
  """报告期当期口径词：年度写「本年」，其余周期写「本期」。"""
  return '本年' if period == 'yearly' else '本期'


def _prev_label(period) -> str:
  """报告期对比期口径词：年度写「去年」，其余周期写「上一期」。"""
  return '去年' if period == 'yearly' else '上一期'


def _mom_label(period) -> str:
  """跨期变化口径词：年度写「同比」，其余周期写「环比」。"""
  return '同比' if period == 'yearly' else '环比'


def _period_text(period, text):
  """年度报告措辞替换（本期→本年、上一期→去年、环比→同比）；非年度原样返回。

  顺序固定：本周期先于本期、上一期先于上期，避免「本年度期」这类残串。
  """
  if period != 'yearly' or not isinstance(text, str):
    return text
  for a, b in (('本周期', '本年度'), ('上一期', '去年'), ('上期', '去年'),
               ('环比', '同比'), ('本期', '本年')):
    text = text.replace(a, b)
  return text


def _trim0(value: float) -> str:
  """数值去掉无意义的 `.0`（12.0 → 12），真实差异保留一位（0.9 → 0.9）。

  **负零归一成 0**：`round(-0.04, 1)` 得到 `-0.0`，`%g` 会印出「-0」（报告里实测
  出现过「提前期 -1.9 分钟（-0 小时）」）。四舍五入到一位后等于 0 就是 0，不该带负号。
  """
  num = round(float(value), 1)
  if num == 0:
    num = 0.0
  return f'{num:g}'


def _pct(n, base):
  """占比（%）：一位小数；刚好整数值时不带小数（100.0 → 100，PDF 里不再满屏 `.0`）。"""
  if not base:
    return 0
  value = round(n / base * 100, 1)
  return int(value) if float(value).is_integer() else value


def _pct_text(value, signed: bool = False) -> str:
  """百分比显示：整数值不带小数（100% / +0%），其余保留一位（16.7%）；None → —。

  **负零归一成 0**：否则 -0.04% 会被印成「-0%」（与 `_trim0` 同一类问题）。
  """
  if value is None:
    return '—'
  num = round(float(value), 1)
  if num == 0:
    num = 0.0
  text = f'{num:+.1f}' if signed else f'{num:.1f}'
  if text.endswith('.0'):
    text = text[:-2]
  return text + '%'


def _delta_text(delta) -> str:
  """增减量显示：0 不带正号（「+0」会被读成"增加了 0"，2026-10-23 用户实测反馈）。"""
  delta = int(delta or 0)
  return '0' if delta == 0 else f'{delta:+d}'


def _int_ticks(ax, axis: str = 'y') -> None:
  """计数量轴强制整数刻度（样本小时 matplotlib 会给出 0.0/0.2/… 这类无意义小数）。"""
  from matplotlib.ticker import MaxNLocator
  (ax.yaxis if axis == 'y' else ax.xaxis).set_major_locator(MaxNLocator(integer=True))


def _date_axis(ax, labels, max_ticks: int = 8) -> None:
  """日期刻度抽稀：标签数超过 `max_ticks` 时等距抽稀（**强制保留最后一天**）并 45° 旋转。

  月报 30/31 个 `MM-DD` 挤在 9.6in 图上会糊成一团（用户实测反馈）；周报 7 个标签走
  全量分支、旋转 0 —— 与旧输出逐字一致（e2e 快照可验）。
  """
  labels = [str(x) for x in (labels or [])]
  n = len(labels)
  if not n:
    return
  if n <= max_ticks:
    ax.set_xticks(range(n))
    ax.set_xticklabels(labels)
    return
  step = -(-(n - 1) // (max_ticks - 1))     # 向上取整，不引 math
  idx = sorted(set(list(range(0, n, step)) + [n - 1]))
  ax.set_xticks(idx)
  ax.set_xticklabels([labels[i] for i in idx], rotation=45, ha='right')


def _day_str(ms_series: pd.Series) -> pd.Series:
  """"毫秒时间戳 → 北京时间日期串。显式转时区，不依赖宿主机 TZ。"""
  return (pd.to_datetime(ms_series, unit='ms', utc=True)
          .dt.tz_convert('Asia/Shanghai').dt.strftime('%Y-%m-%d'))

def _window_trend(df_cur: pd.DataFrame, df_prev: pd.DataFrame,
                  column: str, window: dict) -> dict:
  """按**窗口完整日期轴**统计日趋势（含无单的日期），上一期按位置对齐到本期日期轴。

  为什么不用「有单的日期集合」：本期 5 天有单、上一期 7 天有单时，两条线会各自从
  自己的第一天开始画，日期与数值整体错位；事实化后「日期 + 上一期数值」也会错配
  （2026-10-16 变更报告实测）。上一期与本期长度可能不同（月报 30/31 天），故按**位置**
  对齐，缺位补 0。
  """
  def _axis(which: str) -> list[str]:
    win = (window or {}).get(which) or []
    if len(win) < 2:
      return []
    start, end = str(win[0])[:10], str(win[1])[:10]
    return [d.strftime('%Y-%m-%d') for d in pd.date_range(start, end, freq='D')]

  def _counts(df: pd.DataFrame) -> dict:
    if df is None or not len(df) or column not in df.columns:
      return {}
    days = _day_str(pd.to_numeric(df[column], errors='coerce'))
    return {str(k): int(v) for k, v in days.value_counts().items()}

  cur_axis, prev_axis = _axis('cur'), _axis('prev')
  cur_counts, prev_counts = _counts(df_cur), _counts(df_prev)
  # 窗口缺失时回退到「有单的日期集合」（保持旧调用方的行为，趋势不至于变空）
  if not cur_axis:
    cur_axis = sorted(cur_counts)
  if not prev_axis and prev_counts:
    prev_axis = sorted(prev_counts)
  # 上一期**按位置**对位到本期日期轴；月报 30/31 天时末位没有对位日期（记 ''，不是 0）
  prev_days = [prev_axis[i] if i < len(prev_axis) else '' for i in range(len(cur_axis))]
  cur = [cur_counts.get(d, 0) for d in cur_axis]
  prev = [prev_counts.get(d, 0) for d in prev_days]
  if cur:
    low_i = min(range(len(cur)), key=lambda i: (cur[i], cur_axis[i]))
    peak_i = max(range(len(cur)), key=lambda i: (cur[i], cur_axis[i]))
    peak_day, peak_n = cur_axis[peak_i], cur[peak_i]
    low_day, low_n = cur_axis[low_i], cur[low_i]
  else:
    peak_day, peak_n, low_day, low_n = '', 0, '', 0
  return {'labels': [d[5:] for d in cur_axis], 'cur': cur, 'prev': prev,
          'prev_days': prev_days,
          'peak_day': peak_day, 'peak_n': peak_n, 'low_day': low_day, 'low_n': low_n}


_DOW_LABELS = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')


def _month_rhythm(trend: dict, window: dict, unit: str = '起') -> dict:
  """月报专属「周内节奏」：按**日趋势的完整日期轴**切自然周 + 工作日/周末 + 星期分布。

  直接吃 `_window_trend` 的结果（位置对齐），不再从帧里重算日期 —— 否则补位/缺失口径
  可能与趋势图不一致。按自然周（周一为界）分组；首末周必然不足 7 天，故每桶都带
  `days` 与 `avg`（日均）—— **比较长短不一的周只能用日均**，原始单量会误判。
  """
  win = (window or {}).get('cur') or []
  cur = (trend or {}).get('cur') or []
  if len(win) < 2 or not cur:
    return {}
  start, end = str(win[0])[:10], str(win[1])[:10]
  axis = [d.strftime('%Y-%m-%d') for d in pd.date_range(start, end, freq='D')]
  counts = {d: int(v) for d, v in zip(axis, cur)}

  weeks: list[dict] = []
  cur_week = None
  dow_counts = [0] * 7
  for d in axis:
    ts = pd.Timestamp(d)
    idx = ts.weekday()
    n = counts.get(d, 0)
    dow_counts[idx] += n
    week_key = ts.isocalendar()[1]
    if week_key != cur_week:
      weeks.append({'label': f'第{len(weeks) + 1}周', 'start': d, 'end': d,
                    'days': 0, 'count': 0, 'work_days': 0, 'work_count': 0,
                    'rest_days': 0, 'rest_count': 0})
      cur_week = week_key
    w = weeks[-1]
    w['end'] = d
    w['days'] += 1
    w['count'] += n
    if idx < 5:
      w['work_days'] += 1
      w['work_count'] += n
    else:
      w['rest_days'] += 1
      w['rest_count'] += n
  for w in weeks:
    w['avg'] = round(w['count'] / w['days'], 1) if w['days'] else 0
    w['work_avg'] = round(w['work_count'] / w['work_days'], 1) if w['work_days'] else 0
    w['rest_avg'] = round(w['rest_count'] / w['rest_days'], 1) if w['rest_days'] else 0

  work = {'label': '工作日', 'days': sum(1 for d in axis if pd.Timestamp(d).weekday() < 5),
          'count': sum(counts.get(d, 0) for d in axis if pd.Timestamp(d).weekday() < 5)}
  rest = {'label': '周末', 'days': sum(1 for d in axis if pd.Timestamp(d).weekday() >= 5),
          'count': sum(counts.get(d, 0) for d in axis if pd.Timestamp(d).weekday() >= 5)}
  for b in (work, rest):
    b['avg'] = round(b['count'] / b['days'], 1) if b['days'] else 0
  return {'weeks': weeks, 'split': [work, rest],
          'dow': [{'label': lab, 'count': n} for lab, n in zip(_DOW_LABELS, dow_counts)],
          'total': sum(counts.get(d, 0) for d in axis), 'unit': unit}


def _parse_accept(df: pd.DataFrame, column: str = 'checkEndApprove') -> tuple[list, list]:
  """解析审批/验收列 → (时长分钟列表, 是否超时列表)；解析不到的为 None。

  该列是**字符串**形如 `{'approveTime': 225307815, 'timeOut': True}` —— Python 字面量
  **不是 JSON**（`True` 不是 `true`），用 `ast.literal_eval`；`json.loads` 会失败。
  事件的 `checkEndApprove` 是验收，变更单的 `checkBeginApprove` 是审批、`checkEndApprove`
  是验收，故列名参数化；字段整体缺失或全空时返回 ([], [])，由调用方标"数据不可得"。
  """
  if column not in df.columns:
    return [], []
  minutes: list = []
  timeouts: list = []
  for raw in df[column]:
    mins, to = None, None
    if isinstance(raw, str) and raw.strip():
      try:
        parsed = ast.literal_eval(raw)
      except (ValueError, SyntaxError):
        parsed = None
      if isinstance(parsed, dict):
        ms = parsed.get('approveTime')
        if isinstance(ms, (int, float)) and ms > 0:
          mins = float(ms) / 60000.0
        flag = parsed.get('timeOut')
        if isinstance(flag, bool):
          to = flag
    minutes.append(mins)
    timeouts.append(to)
  return minutes, timeouts

def _top_card(rows: list[dict], _label: str, unit: str = '起') -> dict:
  """指标卡：取**计数最多**的那一项（计数并列时按名称升序，保证跨期稳定）。

  `unit` 随工单类型走（事件/故障「起」、变更「单」），免得卡片与全篇单位不一致。
  """
  if not rows:
    return {'value': '—', 'sub': '无数据'}
  top = sorted(rows, key=lambda r: (-r['count'], r['label']))[0]
  return {'value': top['label'], 'sub': f'{top["count"]} {unit}（{top["pct"]}%）'}

def _human_minutes(m) -> str:
  """分钟 → 可读时长。**统计与解读共用同一个换算**（模型不得自己换单位）。

  超过 60 分钟才换算成小时/天：48 分钟写成「0.8 小时」反而不好读（用户 2026-10-29 要求）。
  """
  if m is None:
    return '—'
  if m < 60:
    return f'{_trim0(m)} 分钟'
  hours = m / 60.0
  return (f'{_trim0(hours)} 小时' if hours < 48
          else f'{_trim0(hours / 24)} 天')

def _num(df: pd.DataFrame, column: str) -> pd.Series:
  """取数值列（缺失列返回全 NaN，非法值转 NaN）。"""
  if column not in df.columns:
    return pd.Series([float('nan')] * len(df), index=df.index, dtype='float64')
  return pd.to_numeric(df[column], errors='coerce')

# 建单延迟 5 档（小时，固定边界；问题单叫「录入滞后」、事件单叫「建单延迟」，同一口径）
_LAG_BANDS = (
  ('≤1时', 0, 1),
  ('1-24时', 1, 24),
  ('1-3天', 24, 72),
  ('3-7天', 72, 168),
  ('>7天', 168, 10 ** 9),
)
_LAG_LABELS = [b[0] for b in _LAG_BANDS]

# 建单延迟 P90（小时）→ 分：≤1h 100、≤24h 85、≤72h 70、≤168h 55，更长 40
_LAG_SCORE_BANDS = ((1, 100), (24, 85), (72, 70), (168, 55), (10 ** 9, 40))


def _human_hours(h) -> str:
  if h is None:
    return '—'
  return f'{_trim0(h)} 小时' if h < 48 else f'{_trim0(h / 24)} 天'


def _dist_hours(values: list) -> dict:
  """建单延迟分布（小时）。"""
  vals = [float(v) for v in values if v is not None and v >= 0]
  if not vals:
    return {'p50': None, 'p90': None, 'mean': None, 'max': None, 'readable': {}}
  s = pd.Series(vals)
  q50, q90 = float(s.quantile(0.5)), float(s.quantile(0.9))
  return {'p50': round(q50, 1), 'p90': round(q90, 1),
          'mean': round(float(s.mean()), 1), 'max': round(float(s.max()), 1),
          'readable': {'p50': _human_hours(q50), 'p90': _human_hours(q90),
                       'mean': _human_hours(float(s.mean())),
                       'max': _human_hours(float(s.max()))}}


def _entry_lag_block(df: pd.DataFrame) -> dict:
  """建单延迟（创建 − 发生，小时）；负值属补录/脏数据，剔除并计数。"""
  occ, cre = _num(df, 'occurrenceTime'), _num(df, 'createTime')
  vals, invalid_n, missing_n = [], 0, 0
  for i in df.index:
    o, c = occ.at[i], cre.at[i]
    if pd.isna(o) or pd.isna(c) or o <= 0 or c <= 0:
      missing_n += 1
      continue
    diff = float((c - o) / 3600000.0)
    if diff < 0:
      invalid_n += 1
    else:
      vals.append(diff)
  counts = [sum(1 for v in vals if lo <= v < hi) for _, lo, hi in _LAG_BANDS]
  return {**_dist_hours(vals), 'valid': len(vals), 'invalid_n': invalid_n,
          'missing_n': missing_n, 'bins': _LAG_LABELS, 'counts': counts}

def _counts_by_label(series: pd.Series, labels: dict | None = None) -> list[dict]:
  """按值计数 → 稳定的 [{label,count,pct}]（按值的自然顺序排，保证跨期一致）。"""
  counts = series.value_counts().to_dict()
  total = int(series.notna().sum())
  out = []
  for value in sorted(counts):
    label = labels.get(value, f'{value}级') if labels else f'{value}级'
    n = int(counts[value])
    out.append({'label': label, 'count': n, 'pct': _pct(n, total)})
  return out

def _add_compare(rows: list[dict], prev_total) -> list[dict]:
  """给具名计数行补齐**可比的上一期字段**：`prev_pct` / `delta_count` / `delta_pp`。

  为什么要补：行里原来只有本期的 `pct` 和上一期的**计数** `prev`，解读层拿到的就是
  这两样 —— 实测它把 `40%`（占本期）和 `27`（上期计数）相减，写出「智能化占比 40%，
  较上期增加 13%」（真实变化是 40% vs 48.2%，即 −8.2 个百分点）。可比量必须在**平台
  算好**再下发，和「占比/换算不算模型自己算」是同一条规矩。

  - `prev_pct`：上一期占比，分母是**该块自己的上一期总量**（不是本期总量）。
  - `delta_count`：本期计数 − 上一期计数。
  - `delta_pp`：本期占比 − 上一期占比，单位是**百分点**（不是 %）。
  - 无上一期数据（`prev_total` 为 0/None）时三者一律 `None`：写 0 会被读成
    「上一期占比 0%」，是另一句假话。
  """
  for row in rows or []:
    prev_n = row.get('prev')
    if prev_n is None or not prev_total:
      row['prev_pct'] = row['delta_count'] = row['delta_pp'] = None
      continue
    prev_n = int(prev_n)
    row['prev_pct'] = _pct(prev_n, prev_total)
    row['delta_count'] = int(row.get('count') or 0) - prev_n
    row['delta_pp'] = (round(float(row['pct']) - float(row['prev_pct']), 1)
                       if row.get('pct') is not None else None)
  return rows


def _repeat_problems(df: pd.DataFrame, park_label: str = '') -> list[dict]:
  """按 `projectName` 聚类出**全部**重复发生的问题（≥2 次），按 (次数降序, 名称升序) 排。

  `park_label` 是单园区报告的园区名（`window['scope']`）：单园区取数**不带
  `companyName` 列**，只靠 `companyName` 会让「涉及园区」整列为空；有园区名时兜底。

  ⚠️ **不要在这里截断**：质量指标（重复问题类别数、涉及单数、占比）与 KPI 卡片都基于它 ——
  截断会让这些数字系统性少报（2026-10-14 实测：截到 top10 时是 10 类/23 单，
  实际 16 类/35 单）。展示层只取前若干条，那是渲染的事。

  并列名次要按名称二次排序：否则同次数的类目顺序取决于 `value_counts` 的内部顺序，
  跨期/跨次不稳定，违背"固定口径"的前提。
  """
  if 'projectName' not in df.columns:
    return []
  names = df['projectName'].astype(str).str.strip()
  counts = names.value_counts()
  rows = sorted(((str(n), int(c)) for n, c in counts[counts >= 2].items()),
                key=lambda t: (-t[1], t[0]))
  out = []
  for name, cnt in rows:
    sub = df[names == name]
    parks = sorted({str(p) for p in sub.get('companyName', []) if isinstance(p, str)})
    if not parks and park_label:
      parks = [str(park_label)]
    dcs = sorted({str(d) for d in sub.get('dc', []) if isinstance(d, str)})
    # 代表单编号：取排最前的一行（供第 10 章服务端按 ticketNo 换 id 取详情）
    no = ''
    if 'ticketNo' in sub.columns:
      vals = sorted(str(v) for v in sub['ticketNo'].tolist()
                    if isinstance(v, str) and v.strip())
      no = vals[0] if vals else ''
    # 同一问题在**单个机房**内的最大重复次数：区分「同一机房反复同一告警」（要治设备）
    # 与「多机房各一次」（要治共性），这是"重复问题"里唯一还没被算出来的维度
    top_dc, top_n = '', 0
    if dcs:
      dc_counts = sub['dc'].value_counts()
      top_dc, top_n = str(dc_counts.index[0]), int(dc_counts.iloc[0])
    out.append({'name': name, 'count': cnt, 'parks': parks, 'dcs': dcs, 'ticketNo': no,
                '集中机房': top_dc, '集中机房单数': top_n})
  return out


_DETAIL_ALL_LIMIT = 500


def _all_ticket_nos(df: pd.DataFrame, limit: int = _DETAIL_ALL_LIMIT) -> list[str]:
  """本期全部 ticketNo（去重、保序、去空/NaN）——周报逐单取详情用。

  为什么放在这里：五个 compute 都要用，且**沙箱里不能读 settings**（本文件源码被拼接注入）。
  上限只防 stats.json 过大；真正的取数上限在 workflow 里按配置再裁一次。
  """
  if 'ticketNo' not in df.columns:
    return []
  out, seen = [], set()
  for v in df['ticketNo'].tolist():
    if pd.isna(v):
      continue
    s = str(v).strip()
    if not s or s in ('nan', 'None') or s in seen:
      continue
    seen.add(s)
    out.append(s)
    if len(out) >= limit:
      break
  return out


# ==================== 可归因切片（两类共用） ====================
# 这些切片是「解读能点名具体对象」的前提：不喂它们，模型写不出"哪个园区高等级多""最慢的是
# 哪个部门"，只能给放之四海而皆准的空话（用户实测反馈过）。列名不同（level/breakDownLevel）
# 用**传入的 Series** 抹平，专业编码表由调用方传入（`SPECIALTY_LABEL`）。

def _park_level_extras(df: pd.DataFrame, lv_series: pd.Series,
                       labels: dict | None = None) -> list[dict]:
  """各园区级别构成**与占比**：图表解析要写"哪个园区高等级占比高"。

  占比由平台算好（解读层禁四则运算）—— 否则模型会自己除（实测写出"4 级占比 83.3%"是它自算的）。
  `labels` 把级别码换成业务名（变更单是低/中/高风险）；不传仍用「N级」。
  """
  if 'companyName' not in df.columns or len(df) == 0:
    return []
  lvs = sorted(int(v) for v in lv_series.dropna().unique())
  out = []
  for name, _ in df['companyName'].value_counts().items():
    sub = lv_series[df['companyName'] == name]
    total = int(sub.notna().sum())
    row: dict = {'园区': name, '合计': total}
    for lv in lvs:
      n = int((sub == lv).sum())
      label = labels.get(lv, f'{lv}级') if labels else f'{lv}级'
      row[label] = n
      row[f'{label}占比'] = _pct(n, total)
    out.append(row)
  return out

def _park_duration_extras(df: pd.DataFrame, minutes: list) -> list[dict]:
  """各园区时长（样本≥3 的园区、按 P90 降序 Top8）：第 7 章的图说明要写"园区差异"。"""
  if 'companyName' not in df.columns:
    return []
  pw = pd.DataFrame({'园区': df['companyName'], 'minutes': minutes}).dropna(subset=['园区'])
  if not len(pw):
    return []
  g = pw.groupby('园区')['minutes']
  agg = pd.DataFrame({'单数': g.count(), 'P50分钟': g.quantile(.5).round(1),
                      'P90分钟': g.quantile(.9).round(1)}).reset_index()
  agg = agg[agg['单数'] >= 3]          # 样本太少的园区不参与排名
  return [{'园区': r['园区'], '单数': int(r['单数']), 'P50分钟': float(r['P50分钟']),
           'P90分钟': float(r['P90分钟'])}
          for _, r in agg.sort_values(['P90分钟', '园区'], ascending=[False, True])
          .head(8).iterrows()]

def _timeout_tiers(df: pd.DataFrame, minutes: list, specialty_label: dict,
                   first: tuple[str, int] | None = None) -> list[dict]:
  """>{1,3,7} 天各多少单，每档按部门 Top3 与专业分解（供行动计划点名具体对象）。

  `first` 给定 `(标签, 阈值分钟)` 时在最前面补一档（如故障报告 `('>6 小时', 360)`）；
  默认 None → 输出与旧行为逐字相同（事件/变更不受影响）。
  """
  tier = pd.DataFrame({'minutes': minutes})
  if 'dc' in df.columns:
    tier['dc'] = df['dc'].values
  if 'specialty' in df.columns:
    tier['specialty'] = df['specialty'].values
  out = []
  bands = ((('>1 天', 1440), ('>3 天', 4320), ('>7 天', 10080))
           if first is None else (first, ('>1 天', 1440), ('>3 天', 4320), ('>7 天', 10080)))
  for label, th in bands:
    sub = tier[tier['minutes'] > th]
    if not len(sub):
      continue
    row = {'阈值': label, '单数': int(len(sub))}
    if 'dc' in sub.columns:
      vc = sub['dc'].value_counts()
      row['按部门Top3'] = [{'部门': str(k), '单数': int(v)} for k, v in vc.head(3).items()]
    if 'specialty' in sub.columns:
      vc = sub['specialty'].value_counts()
      row['按专业'] = [{'专业': specialty_label.get(int(k), str(k)), '单数': int(v)}
                     for k, v in vc.items()]
    out.append(row)
  return out

def _mom_attribution(df_cur, df_prev, specialty_label: dict, top: int = 5) -> list[dict]:
  """本期/上一期按「空间 × 专业」求差，取 |Δ| 最大若干项（"少的那些是谁贡献的"）。

  ⚠️ 单园区查询的列表**不带 `companyName`**（该字段只有全国聚合时才补），此时改用
  **部门（`dc`）× 专业**（"哪个部门变化最大"）—— 否则只剩专业一个键，`groupby` 的索引
  退化成标量，`k[-1]` 直接 TypeError（2026-10-16 真实数据实测崩溃）。
  """
  if 'companyName' in df_cur.columns and 'companyName' in df_prev.columns:
    space = 'companyName'
  elif 'dc' in df_cur.columns and 'dc' in df_prev.columns:
    space = 'dc'
  else:
    space = ''
  keys = ([space] if space else []) + [
    c for c in ('specialty',) if c in df_cur.columns and c in df_prev.columns]
  if not keys:
    return []
  idx = df_cur.groupby(keys).size().index.union(df_prev.groupby(keys).size().index)
  cur_g = df_cur.groupby(keys).size().reindex(idx, fill_value=0)
  prev_g = df_prev.groupby(keys).size().reindex(idx, fill_value=0)
  delta = cur_g - prev_g
  order = delta.abs().sort_values(ascending=False).index[:top]
  out = []
  for k in order:
    vals = k if isinstance(k, tuple) else (k,)
    row = {'园区': '', '部门': '', '专业': '',
           '本期': int(cur_g[k]), '上一期': int(prev_g[k]), '增减': int(delta[k])}
    for name, v in zip(keys, vals):
      if name == 'companyName':
        row['园区'] = str(v)
      elif name == 'dc':
        row['部门'] = str(v)
      else:
        try:
          row['专业'] = specialty_label.get(int(v), str(v))
        except (TypeError, ValueError):
          row['专业'] = str(v)
    out.append({k2: v2 for k2, v2 in row.items() if v2 != ''})
  return out

def _mom_top(stats: dict, dims, top: int = 5) -> list[dict]:
  """月报专属「环比变化 TOP」：跨维度挑 |本期 − 上一期| 最大的若干项。

  只吃**已带 `count`/`prev` 的具名计数块**（`_add_compare` 补过 `delta_count`/`delta_pp`）：
  `prev is None`（无可比数据）与双零项跳过，`prev=0` 的新增项保留。各维度混排后按变化量
  取前 N，回答"这个月到底是谁在变"。数字全部平台算好，模型只照抄。
  """
  candidates: list[dict] = []
  for dim_label, key in dims:
    block = stats.get(key)
    rows = block.get('rows') if isinstance(block, dict) else block
    for row in rows or []:
      if not isinstance(row, dict):
        continue
      name = row.get('label') or row.get('name')
      if not name:
        continue
      prev = row.get('prev')
      if prev is None:
        continue
      cur_n, prev_n = int(row.get('count') or 0), int(prev)
      if cur_n == 0 and prev_n == 0:
        continue
      delta = row.get('delta_count')
      item = {'维度': dim_label, '项目': str(name), '本期': cur_n, '上一期': prev_n,
              '增减': int(delta) if delta is not None else cur_n - prev_n}
      if row.get('delta_pp') is not None:
        item['占比变化'] = row['delta_pp']
      candidates.append(item)
  candidates.sort(key=lambda r: (-abs(r['增减']), r['维度'], r['项目']))
  return candidates[:top]


def _peak_day_extras(df: pd.DataFrame, cur_days: pd.Series, day_counts: pd.Series,
                     total: int, specialty_label: dict) -> dict:
  """峰值日构成：那一天的专业/园区分布（与日均对比）。"""
  if not len(day_counts) or 'occurrenceTime' not in df.columns:
    return {}
  peak = str(day_counts.idxmax())
  sub = df[cur_days == peak]
  row: dict = {'日期': peak, '单数': int(len(sub)),
               '日均': round(total / max(len(day_counts), 1), 1)}
  if 'specialty' in sub.columns:
    vc = sub['specialty'].value_counts()
    row['按专业'] = [{'专业': specialty_label.get(int(k), str(k)), '单数': int(v)}
                   for k, v in vc.head(4).items()]
  if 'companyName' in sub.columns:
    vc = sub['companyName'].value_counts()
    row['按园区Top3'] = [{'园区': str(k), '单数': int(v)} for k, v in vc.head(3).items()]
  return row

def _repeat_concentration(repeat: list[dict]) -> list[dict]:
  """重复 Top5 的"集中机房"（同一机房反复 vs 多机房各一次）。"""
  return [{'问题': r['name'][:40], '次数': r['count'], '涉及机房数': len(r['dcs']),
           '最集中机房': r['集中机房'], '该机房单数': r['集中机房单数']}
          for r in (repeat or [])[:5]]


# ==================== 绘图（两类共用；图表上不加数据标签） ====================

def _level_palette(labels: list, palette: list) -> list:
  """级别标签（升序）→ 从给定色板**等跨度**取 len(labels) 个色，跨期/跨园区稳定。

  级别数少于色板时颜色跨度更大（如 3 级取首/中/末 → 蓝/橙/红），相邻段不易同色难辨。
  """
  n = len(palette)
  k = max(len(labels), 1)
  if k <= 1 or n <= 1:
    return list(palette[:1]) or list(palette)
  idx = [round(i * (n - 1) / (k - 1)) for i in range(k)]
  return [palette[j] for j in idx]

def _bar_width(n: int, series: int = 1) -> float:
  """单根柱宽（占一个类别间距的比例）：**类别越少越窄**。

  matplotlib 默认 0.8，而图宽固定 9.6in、A4 满宽排版 —— 类别只有 3~4 个时一根柱就占
  36mm，整张图变成一排大色块（用户实测反馈"事件级别分布和专业这种类型少的，柱形特别宽"）。
  这条曲线让 3~4 类 ≈0.35、10 类以上 ≈0.6，中间平滑过渡；多序列时整组按同一密度分布，
  组内再留 12% 的缝，两根柱不会贴死。
  """
  group = min(0.62, max(0.30, 0.24 + 0.036 * max(int(n), 1)))
  return round(group if series <= 1 else group / series * 0.88, 3)


def _bar_offsets(n: int, series: int = 1) -> list[float]:
  """同组各根柱相对类别中心的横坐标偏移（居中、对称）；单序列返回 `[0.0]`。"""
  if series <= 1:
    return [0.0]
  w = _bar_width(n, series)
  span = w * series
  return [round(-span / 2 + w / 2 + i * w, 3) for i in range(series)]


def _legend_below(ax, ncol: int = 4, y: float | None = None,
                  handles=None, labels=None) -> None:
  """图例放**图下方居中**（对齐参考件；默认的 'best' 会飘到右上角压住数据）。

  `y` 缺省时按 x 刻度标签的旋转角自动下移：`03_park` 的公司名斜着写，图例停在 −0.16
  正好压在上面（用户截图可见）。无旋转仍用 −0.16，与旧输出逐字一致。

  `handles`/`labels` 给双轴图用（帕累托的柱子与累计折线在两个 Axes 上）：传合并后的
  句柄即可，位置仍按本轴刻度旋转自动下移。
  """
  if y is None:
    ticks = ax.get_xticklabels()
    rot = abs(float(ticks[0].get_rotation())) if ticks else 0.0
    y = -0.16 - (0.14 if rot >= 10 else 0.0) - (0.06 if rot >= 30 else 0.0)
  kwargs = {'loc': 'upper center', 'bbox_to_anchor': (0.5, y), 'ncol': ncol,
            'frameon': False}
  if handles is None:            # `legend(None, None, …)` 会报 TypeError，只能不传参数
    ax.legend(**kwargs)
  else:
    ax.legend(handles, labels, **kwargs)

def _emit(fig, name: str, plt, rz_save) -> None:
  """存图后立刻关闭 figure（同一进程要连画 8 张，别攒着占内存）。"""
  rz_save(fig, name)
  plt.close(fig)


def _draw_rhythm(rhythm, name: str, plt, rz_save) -> None:
  """月报「月内周节奏」分组柱：x=第1..N周，两序列=工作日/周末**日均**。

  画日均不画单量：首末周天数不足 7 天，画单量等于把长短不一的周放进同一根尺子。
  图上不加任何文字/数字（硬规则），均值轴也不强制整数刻度。
  """
  weeks = (rhythm or {}).get('weeks') or []
  if not weeks:
    return
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  xs = list(range(len(weeks)))
  w = _bar_width(len(xs), 2)
  left_off, right_off = _bar_offsets(len(xs), 2)
  fig, ax = plt.subplots()
  ax.bar([x + left_off for x in xs], [w2['work_avg'] for w2 in weeks], width=w,
         label='工作日日均', color=colors[0])
  ax.bar([x + right_off for x in xs], [w2['rest_avg'] for w2 in weeks], width=w,
         label='周末日均', color=colors[1])
  ax.set_xticks(xs)
  ax.set_xticklabels([wk['label'] for wk in weeks])
  ax.set_xlabel('月内周次'), ax.set_ylabel('日均单量')
  ax.grid(True, axis='y')
  _legend_below(ax)
  _emit(fig, name, plt, rz_save)


# ==================== 综合评分（雷达图）：五类报告共用 ====================
# 把分散在各章的率/时长折成 3~6 个业务维度的 0~100 分，一眼看出强项/短板与环比。
# **全部确定性**：评分规则写进各 spec 的「数据说明」，维度含义由各 compute 逐维给出。
# 2026-12-19 用户要求：规模控制与时效类不再线性「100−增幅/100−率」（单量翻倍直接 0 分、
# 超时率 95% 只剩 4.9 分，雷达视觉放大负面影响）→ 压缩线性 + 下限 40。
_SCALE_SLOPE = 0.4          # 规模控制：每 1% 增幅扣 0.4 分
_SCALE_MAX_DEDUCT = 60.0    # 规模控制最多扣 60 分（下限 40）
_RATE_SLOPE = 0.6           # 时效类：100 − 0.6 × 超时率
_RATE_FLOOR = 40.0          # 时效类下限 40 分


def _clamp_score(value) -> float:
  return max(0.0, min(100.0, float(value)))


def _round_score(value) -> float:
  """分值取整：整数不带小数（100 / 85），其余保留一位（81.8）。"""
  value = round(_clamp_score(value), 1)
  return int(value) if float(value).is_integer() else value


def _scale_score(total, prev_total) -> float:
  """规模控制：增长按增幅扣 0.4×增幅% 分，最多扣 60 分（下限 40）；持平或下降满分；
  无上期基数不扣分。"""
  if not prev_total:
    return 100.0
  growth = (int(total) - int(prev_total)) / float(prev_total) * 100
  return 100.0 - min(_SCALE_MAX_DEDUCT, _SCALE_SLOPE * max(0.0, growth))


# 单量增减的极性按「报告对象含义」区分（与 narrate._TICKET_MEANINGS 同源）：
# 事件 / 故障单由告警或故障触发，单量减少是改善方向；变更 / 问题 / 阈值单单量只反映
# 活动或需求规模，增减本身不直接判好坏（口径按 ticket 给专属说明）。评分「规模控制」
# 口径不变（增长扣分、持平或下降满分）。
_GOOD_WHEN_DOWN = {'event', 'breakdown'}
# 中性口径的「单量是什么」按 ticket 专属描述（2026-12-17 用户口径）：
# 变更＝对设备或参数的调整次数；问题＝由经常发生的事件或人工发现的问题建立的新登记问题数；
# 阈值＝调整告警阈值的申请数。
_NEUTRAL_VOLUME_CALIBER = {
  'change': '单量＝对设备或参数的调整次数，反映调整活动规模',
  'question': '单量＝由经常发生的事件或人工发现的问题建立、本期新登记的问题数',
  'threshold': '单量＝调整告警阈值的申请数',
}
_NEUTRAL_CALIBER_DEFAULT = '单量反映活动或需求规模'


def _volume_verdict(total, prev_total, unit: str = '起', ticket: str = '',
                    period: str = '') -> dict | None:
  """单量方向判据（确定性）：下降 / 上升 / 持平 + 口径说明。

  为什么要有：解读层只拿到「环比 −4」这类**无极性**差值时，会按运维报告的先验把它当
  异常去解释（2026-10-27 实测：26/51 份报告把单量下降写成「疑似漏报/采集失效」，而同页
  「规模控制」评分是 100）。这里把平台**已有**的口径直接告诉模型——与 `_scale_score`
  同源（增长扣分、持平或下降满分），**不新增判断标准**。

  `ticket` 为空或事件 / 故障单时按「下降为正向」口径（单量＝告警或故障触发的事件数，
  减少是改善方向）；变更 / 问题 / 阈值单给出中性口径（按 `_NEUTRAL_VOLUME_CALIBER`
  写明该类单的量是什么，增减本身不直接判好坏），但仍注明评分维度「规模控制」口径不变，
  避免与第 2 章矛盾。

  `period == 'yearly'` 时用「本年 / 去年」措辞（年度报告不写「本期 / 上一期」）。

  无上期基数（或基数 ≤ 0）返回 `None`：没有对比就不评判，避免"无对比也说改善"。
  """
  try:
    cur, prev = int(total), int(prev_total)
  except (TypeError, ValueError):
    return None
  if prev <= 0:
    return None
  delta = cur - prev
  if delta < 0:
    direction, word = '下降', '减少'
  elif delta > 0:
    direction, word = '上升', '增加'
  else:
    direction, word = '持平', '持平'
  cur_w, prev_w = _cur_label(period), _prev_label(period)
  detail = (f'{cur_w} {cur} {unit}，与{prev_w} {prev} {unit} 持平' if delta == 0
            else f'{cur_w} {cur} {unit}，较{prev_w} {prev} {unit}{word} {abs(delta)} {unit}')
  neutral = (ticket and ticket not in _GOOD_WHEN_DOWN and ticket != '')
  if neutral:
    caliber = (f'{_NEUTRAL_VOLUME_CALIBER.get(ticket, _NEUTRAL_CALIBER_DEFAULT)}，'
               '增减本身不直接等于好坏（如实写「规模扩大 / 收缩」）；'
               '第 2 章综合评分「规模控制」口径不变：增长扣分、持平或下降满分；'
               '不写成「恶化」')
  else:
    caliber = ('单量下降为正向（与第 2 章综合评分「规模控制」同口径：增长扣分、持平或下降满分）；'
               '增长如实写「规模扩大」，不写成「恶化」')
  if period == 'yearly':
    detail = detail.replace('本期', cur_w).replace('上一期', prev_w)
    caliber = caliber.replace('本期', cur_w).replace('上一期', prev_w)
  return {
    '方向': direction,
    '说明': detail,
    '口径': caliber,
  }


def _rate_score(rate) -> float:
  """时效类：率越低越好，100 − 0.6×rate（下限 40）；字段拿不到（None）记 0 分。"""
  return max(_RATE_FLOOR, 100.0 - _RATE_SLOPE * float(rate)) if rate is not None else 0.0


def _band_score(value, bands) -> float:
  """分档给分：bands=((上限, 分数), …) 升序；超过最后一档取该档分数，None → 0。"""
  if value is None:
    return 0.0
  for cut, score in bands:
    if float(value) <= cut:
      return float(score)
  return float(bands[-1][1]) if bands else 0.0


def _build_scorecard(items, cur_raw: dict = None, prev_raw: dict = None) -> dict:
  """[(维度, 含义, 本期分, 上一期分)] → 渲染与绘图共用的 scorecard 结构。

  `cur_raw`/`prev_raw`：`{维度: 真实指标文案}`（如「验收超时率 12%」）—— 趋势参考表
  同时列真实数据与评分；两参数都 None 时不加这两个键（老路径逐字不变）。
  """
  rows, cur, prev = [], [], []
  has_raw = cur_raw is not None or prev_raw is not None
  for dim, meaning, cur_score, prev_score in items:
    c, p = _round_score(cur_score), _round_score(prev_score)
    row = {'维度': dim, '含义': meaning, '本期': c, '上一期': p}
    if has_raw:
      row['本期数据'] = (cur_raw or {}).get(dim) or '—'
      row['上一期数据'] = (prev_raw or {}).get(dim) or '—'
    rows.append(row)
    cur.append(c)
    prev.append(p)
  return {'rows': rows, 'cur': cur, 'prev': prev}


def _draw_scorecard(sc, name, plt, rz_save, show_prev: bool = True,
                    cur_label: str = '本期', prev_label: str = '上一期') -> None:
  """雷达图：上一期虚线 + 本期实线，环线不标刻度数字。

  2026-12-19 用户要求撤掉雷达径向刻度（此前曾作为唯一业务例外保留 20/40/60/80/100），
  现回到「图上不加任何数值标签」硬规则。

  `show_prev=False`（无上一期可用时）不画上一期虚线/填充，图例只留本期。
  默认 True → 五类兄弟报告行为逐字不变。年度报告传「本年 / 去年」。
  """
  rows = (sc or {}).get('rows') or []
  if len(rows) < 3:
    return
  from math import pi
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  cur_c, prev_c = colors[0], colors[1]
  labels = [r['维度'] for r in rows]
  n = len(labels)
  angles = [i * 2 * pi / n for i in range(n)] + [0]
  cur_vals = [float(v) for v in sc['cur']] + [float(sc['cur'][0])]
  fig, ax = plt.subplots(figsize=(5.4, 4.8), subplot_kw={'polar': True})
  ax.set_theta_offset(pi / 2)
  ax.set_theta_direction(-1)
  ax.set_xticks(angles[:-1])
  ax.set_xticklabels(labels)
  ax.set_ylim(0, 100)
  # 环线位置固定但**不标刻度数字**（2026-12-21 用户反馈径向数字压线难看）；
  # tick_params(length=0) 去掉轴上的小刻度短线，刻度只留维度名。
  ax.set_yticks([20, 40, 60, 80, 100])
  ax.set_yticklabels([])
  ax.tick_params(axis='both', length=0)
  ax.grid(color='#e3ecf4')
  ax.spines['polar'].set_color('#9db3c8')
  ax.spines['polar'].set_linewidth(1.0)
  if show_prev:
    prev_vals = [float(v) for v in sc['prev']] + [float(sc['prev'][0])]
    ax.plot(angles, prev_vals, color=prev_c, linewidth=1.6, linestyle='--',
            label=prev_label)
    ax.fill(angles, prev_vals, color=prev_c, alpha=0.10)
  ax.plot(angles, cur_vals, color=cur_c, linewidth=2.0, label=cur_label)
  ax.fill(angles, cur_vals, color=cur_c, alpha=0.18)
  _legend_below(ax)
  _emit(fig, name, plt, rz_save)


def _dumbbell(ax, labels: list, cur: list, prev: list, colors: list,
              cur_label: str = '本期', prev_label: str = '上一期') -> None:
  """横向哑铃图：同一对象的上一期 → 本期两点用细线连接。

  分组柱在 5~7 类时柱体互相挤压、读者先数柱再看差；哑铃图把注意力放在**变化方向与
  幅度**上。**不写数值标签**（用户硬规则）。
  """
  if not labels:
    return
  ys = list(range(len(labels)))[::-1]
  cur, prev = list(cur)[:len(labels)], list(prev)[:len(labels)]
  ax.set_yticks(ys)
  ax.set_yticklabels(labels)
  # 连接线：更细、更淡的中性灰，圆端点收口（原先 2.2 粗线观感偏「块状」）
  for y, p, c in zip(ys, prev, cur):
    ax.plot([p, c], [y, y], color='#dbe2ea', linewidth=1.5, zorder=1,
            solid_capstyle='round')
  # 上一期：空心白点 + 细灰描边；本期：实心主色点 + 白色描边环，
  # 白色环把圆点从连接线里「压」出来，整体更干净利落（用户 2026-11-26：原点/线条不精致）
  ax.scatter(prev, ys, s=50, facecolors='white', edgecolors='#a7b4c2',
             linewidths=1.3, zorder=2, label=prev_label)
  ax.scatter(cur, ys, s=58, color=colors[0], edgecolors='white',
             linewidths=1.6, zorder=3, label=cur_label)
  ax.set_xlabel('工单量')
  ax.set_xlim(0, max([*cur, *prev, 1]) * 1.15)
  ax.grid(True, axis='x')
  ax.grid(False, axis='y')
  ax.legend(loc='upper center', bbox_to_anchor=(0.5, -0.16), ncol=2,
            frameon=False)


def _donut(ax, labels: list, values: list, colors: list,
           center=None, ncol=None) -> None:
  """环形图（构成对比）：楔形上不写数值，类别靠图例（图例是名称，不是数据标签）。

  `center`：`(headline, note)` 环心文字（用户明确要求的例外：环心总量 + 说明）；
  `ncol`：图例列数，None 保持原 `min(max(len(labels), 1), 4)`。
  """
  vals = [float(v) for v in values]
  if not vals or sum(vals) <= 0:
    return
  wedges, _ = ax.pie(
    vals, startangle=90, counterclock=False,
    colors=[colors[i % len(colors)] for i in range(len(vals))],
    wedgeprops={'width': 0.42, 'edgecolor': 'white', 'linewidth': 1.2})
  ax.set_aspect('equal')
  ax.set_xticks([])
  ax.set_yticks([])
  ax.grid(False)
  if center:
    head, note = center
    ax.text(0, 0.10 if note else 0, head, ha='center', va='center',
            fontsize=15, fontweight='bold', color='#134b70')
    if note:
      ax.text(0, -0.16, note, ha='center', va='center', fontsize=8.5,
              color='#6b7a8d', linespacing=1.5)
  ax.legend(wedges, labels, loc='upper center', bbox_to_anchor=(0.5, -0.02),
            ncol=min(max(len(labels), 1), 4) if ncol is None else ncol,
            frameon=False)


def _dots_rate(ax, labels: list, values: list, colors: list) -> None:
  """0–100% 点线图：横向从 0 拉到各对象的比率，100% 画参考线。

  比率用柱形画时"离 100% 还差多少"要靠读者自己比对坐标轴；点线 + 参考线直接读差距。
  **不写数值标签**。
  """
  if not labels:
    return
  ys = list(range(len(labels)))[::-1]
  vals = [0.0 if v is None else float(v) for v in values]
  color = (colors or ['#134b70'])[0]
  ax.set_yticks(ys)
  ax.set_yticklabels(labels)
  ax.hlines(ys, 0, vals, color=color, linewidth=3.0, alpha=0.35)
  ax.scatter(vals, ys, s=52, color=color, zorder=3)
  ax.axvline(100, color='#8a97a6', linewidth=1, linestyle='--', zorder=1)
  ax.set_xlim(0, 100)
  ax.set_xlabel('按时率（%）')
  ax.grid(True, axis='x')
  ax.grid(False, axis='y')
  ax.spines['left'].set_visible(False)
  ax.tick_params(axis='y', length=0)


# 时长档顺序色（快→慢）：深蓝 → 中蓝 → 浅蓝 → 绿 → 橙 → 红，与 `event_compute._LEVEL_DUR_LABELS`
# 同序取色。色值全部取自 `core/sandbox/report_style.py` 的既有色板（沙箱不能 import 该模块，
# 故以字面量给出；改色请同步那边，别另发明）。**只服务验收时长**（第 4 章月报的 6 档联合图）。
_TIME_LADDER = ('#134b70', '#2d7fb9', '#7ba7cf', '#2a9d6e', '#d98c2a', '#CB2920')

# 影响时长 5 档的顺序色（快→慢）：蓝 → 浅蓝 → 近白 → 橙 → 红，**由用户 2026-10-29 指定**
# （AntV G2「条形图-diverging」示例的全五色，含此前因近白被判不可见的 `#D9F0F6`）。
# 档数必须与 `impact._IMPACT_LABELS` 一致：一档一色，否则 `_stacked_barh` 会循环取色、
# 最慢一档反而拿到最冷色。自检 `test_report_spec` 钉住这条。
_IMPACT_LADDER = ('#3561A7', '#80B2D3', '#D9F0F6', '#EC7743', '#CB2920')


def _hex_lerp(a: str, b: str, t: float) -> str:
  """两个 `#rrggbb` 之间按 t∈[0,1] 线性插值（纯 Python，沙箱不能 import colors）。"""
  ar, ag, ab = int(a[1:3], 16), int(a[3:5], 16), int(a[5:7], 16)
  br, bg, bb = int(b[1:3], 16), int(b[3:5], 16), int(b[5:7], 16)
  r = round(ar + (br - ar) * t)
  g = round(ag + (bg - ag) * t)
  bl = round(ab + (bb - ab) * t)
  return '#%02x%02x%02x' % (r, g, bl)


def _ordered_colors(n: int, anchors=None) -> list:
  """从冷→暖顺序色板（缺省 `_TIME_LADDER`）按 n 等分取色，用于**有序档位**直方/时段图。

  整数位置直接返回锚点原文（保住 `#CB2920` 这类大写与既有色值），其余位置 RGB 插值；
  无 matplotlib.colors 依赖，沙箱里也跑得动。
  """
  anchors = anchors or _TIME_LADDER
  if n <= 0:
    return []
  if n == 1:
    return [anchors[0]]
  span = len(anchors) - 1
  out = []
  for i in range(n):
    pos = i * span / (n - 1)
    lo = int(pos)
    if lo >= span:
      out.append(anchors[-1])
      continue
    frac = pos - lo
    out.append(anchors[lo] if frac == 0 else _hex_lerp(anchors[lo], anchors[lo + 1], frac))
  return out


def _stacked_barh(ax, rows: list, cols: list, matrix: list, colors: list,
                  ncol: int = 4, labels: bool = False) -> None:
  """横向堆叠条：`rows[i]` 为纵轴类别，`cols[j]` 为堆叠段，`matrix[i][j]` 为计数。

  `ncol` 是图例列数：段数比默认的 4 多时（如时长 6 档）传段数本身，让图例排成一行；
  否则折成 4+2 两行，与 x 轴标签挤在一起。
  `labels`：条末写行合计、段内份额 ≥10% 写数值（年度事件报告专用，默认关）。
  """
  if not rows or not cols:
    return
  ys = list(range(len(rows)))[::-1]
  left = [0] * len(rows)
  height = _bar_width(len(rows))
  totals = [sum(matrix[i]) if i < len(matrix) else 0 for i in range(len(rows))]
  for j, col in enumerate(cols):
    vals = [matrix[i][j] if i < len(matrix) and j < len(matrix[i]) else 0
            for i in range(len(rows))]
    ax.barh(ys, vals, left=left, height=height, color=colors[j % len(colors)],
            edgecolor='white', linewidth=0.8, label=col)
    if labels:
      for i, v in enumerate(vals):
        if v > 0 and totals[i] > 0 and v / totals[i] >= 0.10:
          ax.text(left[i] + v / 2.0, ys[i], f'{int(v)}', ha='center',
                  va='center', fontsize=8.5, color='white', fontweight='bold')
    left = [a + b for a, b in zip(left, vals)]
  if labels:
    for i, total in enumerate(totals):
      if total > 0:
        ax.annotate(f'{int(total)}', (total, ys[i]), xytext=(4, 0),
                    textcoords='offset points', ha='left', va='center',
                    fontsize=8.5, color='#134b70', fontweight='bold')
    hi = max(totals) if totals else 0
    if hi > 0:
      ax.set_xlim(0, hi * 1.12)
  ax.set_yticks(ys)
  ax.set_yticklabels(rows)
  ax.set_xlabel('工单量')
  ax.grid(True, axis='x')
  ax.grid(False, axis='y')
  _int_ticks(ax, 'x')
  _legend_below(ax, ncol=ncol)


# 旭日图配色（专业 → 色相，确定性；未登记专业按 `_SUNBURST_FALLBACK` 轮取）
_SUNBURST_GROUP_COLORS = {
  '供配电': '#2d7fb9', '制冷': '#2a9d6e', '智能化': '#7b5ea7',
  '消防': '#CB2920', '温湿度': '#d98c2a', '建筑物': '#8c6d4b',
  '其他': '#8a97a6', '未标注': '#c3ccd6',
}
_SUNBURST_FALLBACK = ('#2d7fb9', '#2a9d6e', '#7b5ea7', '#CB2920', '#d98c2a',
                      '#8c6d4b', '#8a97a6')
# 内环专业名放环内所需的扇区张开阈值（面积占比 / 角度）；小于者走外侧引导线
_SUNBURST_INNER_FRAC = 0.06
_SUNBURST_INNER_DEG = 14.0
# 引导线标签的纵向最小间距与可用半高（数据坐标）
_SUNBURST_LABEL_GAP = 0.135
_SUNBURST_YMAX = 1.62


def _sunburst(ax, sectors: list) -> None:
  """旭日图：内环＝专业、外环＝全部事件类别（**扇区标名、不写数值**）。

  `sectors = [{'name': 专业, 'children': [{'name': 类别, 'value': n}]}]`。
  外环用同色系由深到浅区分同类内的各个类别。内环大扇区把专业名写在环内；
  小扇区（及外环全部类别）走左右两侧引导线，按 y 方向做最小间距避让防重叠。
  例外自 2026-12-22 用户指定（该类图允许扇区写名称）。
  """
  items = []
  for idx, sec in enumerate(sectors or []):
    kids = [k for k in (sec.get('children') or []) if float(k.get('value') or 0) > 0]
    total = sum(float(k.get('value') or 0) for k in kids)
    if total <= 0:
      continue
    name = str(sec.get('name') or '')
    color = (_SUNBURST_GROUP_COLORS.get(name)
             or _SUNBURST_FALLBACK[idx % len(_SUNBURST_FALLBACK)])
    items.append({'name': name, 'color': color, 'children': kids, 'total': total})
  if not items:
    return
  grand = sum(it['total'] for it in items)
  inn_wedges, _ = ax.pie(
      [it['total'] for it in items], radius=0.98, startangle=90, counterclock=False,
      colors=[it['color'] for it in items],
      wedgeprops={'width': 0.40, 'edgecolor': 'white', 'linewidth': 1.0})
  outer_vals, outer_cols, outer_meta = [], [], []
  for it in items:
    kids = sorted(it['children'], key=lambda k: -float(k.get('value') or 0))
    m = len(kids)
    for k, kid in enumerate(kids):
      t = 0.10 if m == 1 else 0.10 + 0.48 * k / (m - 1)
      outer_vals.append(float(kid.get('value') or 0))
      outer_cols.append(_hex_lerp(it['color'], '#ffffff', t))
      outer_meta.append((str(kid.get('name') or ''), it['name'], it['color']))
  out_wedges, _ = ax.pie(
      outer_vals, radius=1.48, startangle=90, counterclock=False, colors=outer_cols,
      wedgeprops={'width': 0.46, 'edgecolor': 'white', 'linewidth': 1.0})
  ax.set_aspect('equal')
  ax.set_xticks([])
  ax.set_yticks([])
  ax.grid(False)
  labels = []

  def _mid(w):
    return math.radians((w.theta1 + w.theta2) / 2.0)

  for it, w in zip(items, inn_wedges):
    span = abs(w.theta2 - w.theta1)
    frac = it['total'] / grand if grand else 0
    ang = _mid(w)
    if span >= _SUNBURST_INNER_DEG or frac >= _SUNBURST_INNER_FRAC:
      ax.text(0.78 * math.cos(ang), 0.78 * math.sin(ang), it['name'], ha='center',
              va='center', fontsize=10 if span >= 40 else 8.5, fontweight='bold',
              color='white', zorder=5)
    elif not (len(it['children']) == 1
              and str(it['children'][0].get('name') or '') == it['name']):
      labels.append({'text': it['name'], 'angle': ang, 'r': 0.99,
                     'side': 1 if math.cos(ang) >= 0 else -1,
                     'color': _hex_lerp(it['color'], '#1f2937', 0.25),
                     'weight': 'bold', 'size': 8.5})
  for (text, _group, gcolor), w in zip(outer_meta, out_wedges):
    ang = _mid(w)
    labels.append({'text': text, 'angle': ang, 'r': 1.50,
                   'side': 1 if math.cos(ang) >= 0 else -1,
                   'color': _hex_lerp(gcolor, '#1f2937', 0.35),
                   'weight': 'normal', 'size': 8})
  for side in (1, -1):
    group = [lb for lb in labels if lb['side'] == side]
    if not group:
      continue
    group.sort(key=lambda lb: lb['r'] * math.sin(lb['angle']))
    ys = [lb['r'] * math.sin(lb['angle']) for lb in group]
    for i in range(1, len(ys)):
      if ys[i] - ys[i - 1] < _SUNBURST_LABEL_GAP:
        ys[i] = ys[i - 1] + _SUNBURST_LABEL_GAP
    if ys[-1] > _SUNBURST_YMAX:
      ys[-1] = _SUNBURST_YMAX
      for i in range(len(ys) - 2, -1, -1):
        ys[i] = min(ys[i], ys[i + 1] - _SUNBURST_LABEL_GAP)
    if ys[0] < -_SUNBURST_YMAX:
      ys[0] = -_SUNBURST_YMAX
      for i in range(1, len(ys)):
        ys[i] = max(ys[i], ys[i - 1] + _SUNBURST_LABEL_GAP)
    for lb, y in zip(group, ys):
      x0, y0 = lb['r'] * math.cos(lb['angle']), lb['r'] * math.sin(lb['angle'])
      elbow_x, text_x = side * 1.58, side * 1.68
      ax.plot([x0, elbow_x, text_x], [y0, y, y], color='#9fb0c2', linewidth=0.8, zorder=1)
      ax.text(text_x + side * 0.02, y, lb['text'], ha='left' if side > 0 else 'right',
              va='center', fontsize=lb['size'], color=lb['color'],
              fontweight=lb['weight'], zorder=6)
  ax.set_xlim(-1.6, 1.6)
  ax.set_ylim(-1.72, 1.72)


def _matrix_counts(row_vals, col_vals, row_labels: list,
                   col_labels: list) -> list[list[int]]:
  """两个分类序列 → 按给定标签顺序的计数矩阵；不在标签集内的组合忽略（缺省为 0）。"""
  ri = {label: i for i, label in enumerate(row_labels)}
  ci = {label: j for j, label in enumerate(col_labels)}
  matrix = [[0] * len(col_labels) for _ in row_labels]
  for r, c in zip(row_vals, col_vals):
    i, j = ri.get(r), ci.get(c)
    if i is not None and j is not None:
      matrix[i][j] += 1
  return matrix


# ---------------------------------------------------------------------------
# 月报 / 年度报告专属统计助手（纯函数，沙箱可执行）
# ---------------------------------------------------------------------------

_MONTH_LABELS = [f'{m}月' for m in range(1, 13)]
_QUARTER_LABELS = ['Q1', 'Q2', 'Q3', 'Q4']


def _dt_series(ms_series):
  """毫秒时间戳 → 上海本地时间（无时区）；不可解析为 NaT。"""
  return pd.to_datetime(
      pd.to_numeric(ms_series, errors='coerce'), unit='ms', utc=True,
      errors='coerce').dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)


def _window_bounds(window, which='cur'):
  """window[which] 的 ['YYYY-MM-DD', …] → (start, end) Timestamp；非法返回 (None, None)。"""
  win = (window or {}).get(which) or []
  if not isinstance(win, (list, tuple)) or len(win) < 2:
    return None, None
  try:
    start = pd.Timestamp(str(win[0])[:10])
    end = pd.Timestamp(str(win[1])[:10])
  except (ValueError, TypeError):
    return None, None
  if pd.isna(start) or pd.isna(end) or end < start:
    return None, None
  return start, end


def _empty_masks(df, n):
  idx = df.index if df is not None and hasattr(df, 'index') else pd.Index([])
  return [pd.Series(False, index=idx, dtype=bool) for _ in range(n)]


def _day_mask(dt, start, end):
  """日期级布尔掩码：[start, end] 闭区间（dt 为无时区时间序列）。"""
  if dt is None or start is None or end is None or len(dt) == 0:
    idx = dt.index if dt is not None and hasattr(dt, 'index') else pd.Index([])
    return pd.Series(False, index=idx, dtype=bool)
  day = dt.dt.normalize()
  return (day >= start) & (day <= end)


def _month_masks(df, dt_col, window=None, which='cur'):
  """12 个自然月掩码（1 月..12 月）；window 给定时先裁到该侧窗口内。"""
  if df is None or len(df) == 0 or dt_col not in getattr(df, 'columns', ()):
    return _empty_masks(df, 12)
  dt = _dt_series(df[dt_col])
  if window is None:
    inw = pd.Series(True, index=df.index, dtype=bool)
  else:
    start, end = _window_bounds(window, which)
    if start is None:
      return _empty_masks(df, 12)
    inw = _day_mask(dt, start, end)
  month = dt.dt.month
  return [inw & (month == m) for m in range(1, 13)]


def _week_masks(df, dt_col, window):
  """月内自然周桶掩码（1-7 / 8-14 / …，从窗口首日起每 7 天切，不用 ISO 周）。"""
  if df is None or len(df) == 0 or dt_col not in getattr(df, 'columns', ()):
    return []
  start, end = _window_bounds(window, 'cur')
  if start is None:
    return []
  dt = _dt_series(df[dt_col])
  inw = _day_mask(dt, start, end)
  day_idx = (dt.dt.normalize() - start).dt.days.fillna(-1)
  n_weeks = int((end - start).days // 7) + 1
  return [inw & (day_idx // 7 == i) for i in range(n_weeks)]


def _month_series(df_cur, df_prev, dt_col, window=None):
  """12 月对齐单量序列（本年 / 去年）+ 峰谷月 + 零单月。"""
  cur_masks = _month_masks(df_cur, dt_col, window, 'cur')
  prev_masks = _month_masks(df_prev, dt_col, window, 'prev')
  cur = [int(m.sum()) for m in cur_masks]
  prev = [int(m.sum()) for m in prev_masks]
  nonzero = [(lbl, n) for lbl, n in zip(_MONTH_LABELS, cur) if n > 0]
  peaks, troughs = [], []
  if len(nonzero) >= 2:
    hi = max(n for _, n in nonzero)
    lo = min(n for _, n in nonzero)
    if hi > lo:
      peaks = [{'label': lbl, 'count': n} for lbl, n in nonzero if n == hi]
      troughs = [{'label': lbl, 'count': n} for lbl, n in nonzero if n == lo]
  zero_months = [lbl for lbl, n in zip(_MONTH_LABELS, cur) if n == 0]
  return {'labels': list(_MONTH_LABELS), 'cur': cur, 'prev': prev,
          'cur_total': sum(cur), 'prev_total': sum(prev),
          'peaks': peaks, 'troughs': troughs, 'zero_months': zero_months}


def _month_key_points(ms):
  """年度单量走势的关键点（绘图标签与图注共用同一口径）。

  返回 `{'peak': [i], 'trough': [i], 'second': i|None, 'declines': [i], 'has_zero': bool}`：
  峰值＝本年最大月（并列全列；各月全同则无）；谷值＝无零单月时的非零最小月；
  次高＝非峰非谷月里最大的那个月（并列取第一个）；回落月＝去年有值且去年 > 本年的月份。
  """
  ms = ms or {}
  cur = [int(v or 0) for v in (ms.get('cur') or [])]
  if not cur:
    return {'peak': [], 'trough': [], 'second': None, 'declines': [],
            'has_zero': False}
  labels = list(ms.get('labels') or _MONTH_LABELS)
  n = min(len(cur), len(labels))
  cur = cur[:n]
  prev = [int(v or 0) for v in (ms.get('prev') or [])]
  has_zero = any(v == 0 for v in cur)
  nonzero = [(i, v) for i, v in enumerate(cur) if v > 0]
  peak, trough, second = [], [], None
  if len(nonzero) >= 2:
    hi = max(v for _, v in nonzero)
    lo = min(v for _, v in nonzero)
    if hi > lo:
      peak = [i for i, v in nonzero if v == hi]
      if not has_zero:
        trough = [i for i, v in nonzero if v == lo]
      cands = [(v, i) for i, v in nonzero
               if i not in peak and i not in trough]
      if cands:
        best = max(v for v, _ in cands)
        second = min(i for v, i in cands if v == best)
  declines = [i for i in range(n)
              if i < len(prev) and prev[i] > cur[i]]
  return {'peak': peak, 'trough': trough, 'second': second,
          'declines': declines, 'has_zero': has_zero}


def _quarter_series(df_cur, df_prev, dt_col, window=None):
  """Q1–Q4 单量（本年 / 去年）。"""

  def _q(df, which):
    if df is None or len(df) == 0 or dt_col not in getattr(df, 'columns', ()):
      return [0, 0, 0, 0]
    dt = _dt_series(df[dt_col])
    if window is None:
      inw = pd.Series(True, index=df.index, dtype=bool)
    else:
      start, end = _window_bounds(window, which)
      if start is None:
        return [0, 0, 0, 0]
      inw = _day_mask(dt, start, end)
    q = (dt.dt.month - 1) // 3 + 1
    return [int((inw & (q == i)).sum()) for i in range(1, 5)]

  cur, prev = _q(df_cur, 'cur'), _q(df_prev, 'prev')
  return {'labels': list(_QUARTER_LABELS), 'cur': cur, 'prev': prev,
          'cur_total': sum(cur), 'prev_total': sum(prev)}


def _week_series(df, dt_col, window):
  """月内自然周桶（7 天一段，起点=窗口首日）：单量 / 天数 / 日均。"""
  if df is None or len(df) == 0 or dt_col not in getattr(df, 'columns', ()):
    return {}
  start, end = _window_bounds(window, 'cur')
  if start is None:
    return {}
  masks = _week_masks(df, dt_col, window)
  if not masks:
    return {}
  labels, ranges, days, counts, avgs = [], [], [], [], []
  for i, mask in enumerate(masks):
    s = start + pd.Timedelta(days=7 * i)
    e = min(s + pd.Timedelta(days=6), end)
    n_days = int((e - s).days) + 1
    c = int(mask.sum())
    labels.append(f'第{i + 1}周')
    ranges.append(f'{s.strftime("%m-%d")}~{e.strftime("%m-%d")}')
    days.append(n_days)
    counts.append(c)
    avgs.append(round(c / n_days, 1) if n_days else 0)
  return {'labels': labels, 'ranges': ranges, 'days': days, 'counts': counts,
          'avg': avgs, 'total': sum(counts), 'total_days': sum(days)}


def _rate_value(fn, sub):
  """子集 → 单个率值（0~100，1 位小数）；空子集 / 异常 / None / NaN 返回 None。"""
  if sub is None or len(sub) == 0:
    return None
  try:
    value = fn(sub)
  except Exception:
    return None
  if value is None:
    return None
  try:
    f = float(value)
  except (TypeError, ValueError):
    return None
  if pd.isna(f):
    return None
  return round(f, 1)


def _rates_by_subset(df, masks, rate_specs):
  """按掩码逐桶复算关键率值；rate_specs = [(名称, fn(sub) → 0~100), …]。"""
  out = {}
  for name, fn in rate_specs:
    out[name] = [_rate_value(fn, df[m]) for m in masks]
  return out


def _month_rates(df, dt_col, rate_specs, window=None, which='cur'):
  masks = _month_masks(df, dt_col, window, which)
  return _rates_by_subset(df, masks, rate_specs)


def _week_rates(df, dt_col, window, rate_specs):
  masks = _week_masks(df, dt_col, window)
  if not masks:
    return {name: [] for name, _ in rate_specs}
  return _rates_by_subset(df, masks, rate_specs)


def _mix_shift(dims, prev_total=None, top=8):
  """结构占比迁移：各维度逐项目算本期/上期占比与变化（百分点）。

  dims = [(维度名, 本期行, 去年行=可选), …]；行取 label/name + count。
  去年行缺省时取本期行的 prev 键（无该键视为无去年数据，差值一律 None）。
  """
  out_dims = {}
  movers = []
  for entry in dims:
    if len(entry) == 2:
      dim, cur_rows = entry
      prev_rows = None
    else:
      dim, cur_rows, prev_rows = entry
    cur_rows = list(cur_rows or [])
    cur_map = {}
    for row in cur_rows:
      name = str(row.get('label', row.get('name', '')) or '')
      if name:
        cur_map[name] = int(row.get('count', 0) or 0)
    prev_map = {}
    if prev_rows is not None:
      for row in prev_rows:
        name = str(row.get('label', row.get('name', '')) or '')
        if name:
          prev_map[name] = int(row.get('count', 0) or 0)
    elif any('prev' in row for row in cur_rows):
      for row in cur_rows:
        name = str(row.get('label', row.get('name', '')) or '')
        raw = row.get('prev')
        if name and raw is not None:
          prev_map[name] = int(raw or 0)
    cur_base = sum(cur_map.values())
    has_prev = bool(prev_map)
    prev_base = int(prev_total) if prev_total else (
        sum(prev_map.values()) if has_prev else 0)
    names = sorted(cur_map, key=lambda n: (-cur_map[n], n))
    names += sorted(n for n in prev_map if n not in cur_map)
    rows = []
    for name in names:
      c = cur_map.get(name, 0)
      cur_pct = _pct(c, cur_base) if cur_base else 0
      if has_prev and prev_base:
        p = prev_map.get(name, 0)
        prev_pct = _pct(p, prev_base)
        rows.append({
            '项目': name, '本期': c, '上期': p, '本期占比': cur_pct,
            '上期占比': prev_pct, '占比变化': round(cur_pct - prev_pct, 1),
            '增减': c - p})
      else:
        rows.append({
            '项目': name, '本期': c, '上期': None, '本期占比': cur_pct,
            '上期占比': None, '占比变化': None, '增减': None})
    out_dims[dim] = rows
    for row in rows:
      if row['占比变化'] is not None:
        movers.append({'维度': dim, **row})
  movers.sort(key=lambda r: (-abs(r['占比变化']), r['维度'], r['项目']))
  if top:
    movers = movers[:top]
  return {'dims': out_dims, 'movers': movers}


def _delta_attribution(rows, cur_total, prev_total, top=None):
  """环比变化归因：总变化量下各项目增减与贡献占比（%，正号为增量贡献、负号为减量贡献）。"""
  cur_total = int(cur_total or 0)
  prev_total = int(prev_total or 0)
  total_delta = cur_total - prev_total
  out = []
  for row in rows or []:
    prev = row.get('prev')
    if prev is None:
      continue
    name = str(row.get('label', row.get('name', '')) or '')
    count = int(row.get('count', 0) or 0)
    prev_n = int(prev or 0)
    if not name or (count == 0 and prev_n == 0):
      continue
    delta = count - prev_n
    share = round(delta / abs(total_delta) * 100, 1) if total_delta else None
    out.append({'项目': name, '本期': count, '上一期': prev_n,
                '增减': delta, '贡献占比': share})
  out.sort(key=lambda r: (-abs(r['增减']), r['项目']))
  if top:
    out = out[:top]
  return out


def _diverging_bar(ax, labels, values):
  """发散条：蓝=增加、橙=减少、0 轴居中；图上不加任何文字/数字标签。"""
  from matplotlib.patches import Patch

  ys = list(range(len(labels)))[::-1]
  vals = [float(v or 0) for v in values]
  ax.barh(ys, vals, height=0.5,
          color=['#134b70' if v >= 0 else '#d98c2a' for v in vals])
  ax.set_yticks(ys)
  ax.set_yticklabels(list(labels))
  ax.axvline(0, color='#8a97a6', linewidth=1)
  ax.grid(True, axis='x')
  ax.grid(False, axis='y')
  _legend_below(ax, ncol=2, handles=[
      Patch(color='#134b70', label='增加'),
      Patch(color='#d98c2a', label='减少')], labels=['增加', '减少'])


def _mix_composition(row_vals, seg_vals, row_labels, seg_labels):
  """行 × 段 的 100% 构成百分比矩阵（行内归一）。"""
  matrix = _matrix_counts(row_vals, seg_vals, row_labels, seg_labels)
  out = []
  for row in matrix:
    base = sum(row)
    out.append([round(v * 100.0 / base, 1) if base else 0 for v in row])
  return out


def _composition_barh(ax, rows, cols, pct, colors, ncol=4, labels=False):
  """100% 横向堆叠条（行=rows，列=cols）。

  `labels`：段份额 ≥10% 时在段内写百分数（年度事件报告专用，默认关）。
  """
  from matplotlib.patches import Patch

  y = list(range(len(rows)))[::-1]
  left = [0.0] * len(rows)
  for j, col in enumerate(cols):
    vals = [pct[i][j] if i < len(pct) and j < len(pct[i]) else 0
            for i in range(len(rows))]
    ax.barh(y, vals, left=left, height=0.52,
            color=colors[j % len(colors)], label=col,
            edgecolor='white', linewidth=1.6)
    if labels:
      for i, v in enumerate(vals):
        if v >= 10:
          ax.text(left[i] + v / 2.0, y[i], f'{v:.0f}%', ha='center',
                  va='center', fontsize=8.5, color='white',
                  fontweight='bold')
    left = [l + v for l, v in zip(left, vals)]
  ax.set_yticks(y)
  ax.set_yticklabels(list(rows))
  ax.set_xlim(0, 100)
  ax.set_xlabel('占比（%）')
  ax.grid(False, axis='y')
  ax.legend(handles=[Patch(color=colors[j % len(colors)], label=c)
                     for j, c in enumerate(cols)],
            loc='upper center', bbox_to_anchor=(0.5, -0.20), ncol=ncol,
            frameon=False)


def _cum_trend(trend):
  """日趋势 → 月内累计单量进度（上期只截有对位日期的前缀）。"""
  trend = trend or {}
  labels = list(trend.get('labels') or [])
  cur = list(trend.get('cur') or [])
  prev = list(trend.get('prev') or [])
  prev_days = list(trend.get('prev_days') or [])
  n = min(len(labels), len(cur))
  cum_cur, acc = [], 0
  for i in range(n):
    acc += int(cur[i] or 0)
    cum_cur.append(acc)
  if not prev_days:
    m = min(n, len(prev))
  else:
    m = 0
    while m < min(n, len(prev), len(prev_days)) and prev_days[m] != '':
      m += 1
  cum_prev, acc = [], 0
  for i in range(m):
    acc += int(prev[i] or 0)
    cum_prev.append(acc)
  return {'labels': labels[:n], 'cur': cum_cur, 'prev': cum_prev}


_SEVERITY_COLORS = ('#CB2920', '#EC7743', '#E8B33F', '#80B2D3', '#3561A7')


def _severity_colors(n: int = 5) -> list[str]:
  """严重级别顺序色：**数字越小级别越高（0 级最高）= 最暖红 → 数字越大越冷蓝**。

  0–4 五档各一色（红/橙/黄/浅蓝/蓝）；与 `_level_palette` 的升序冷→暖方向相反，
  只用于事件严重级别（0 级最高、含 0 级），变更等级（1 低→3 高）仍走 `RZ_LEVEL_COLORS`。
  """
  palette = list(_SEVERITY_COLORS)
  if n <= 0:
    return []
  if n <= len(palette):
    return palette[:n]
  return [palette[round(i * (len(palette) - 1) / (n - 1))] for i in range(n)]


def _year_repeat_block(dt, names, repeat, total, repeat_rate=None):
  """年度长期反复：跨月 ≥3 且 全年 ≥3 次的重复类目 + 集中度。

  `dt` = 当年的日期 Series（`_dt_series` 产物，可按原索引）；`names` = 同一帧的
  去空白名称 Series（重复聚类用的键）；`repeat` = 该帧的重复类目行（`name`/`count`/
  `parks` 为园区列表）；`total` = 全年单量；`repeat_rate` = 该类型已有的重复率。
  `top10_share` = Top10 重复类目次数占**全年单量**（%，非占重复量）。
  """
  total = int(total or 0)
  repeat = list(repeat or [])
  name_s = (names.astype(str).str.strip().reset_index(drop=True)
            if names is not None else None)
  dt_s = dt.reset_index(drop=True) if dt is not None else None
  class_n = int(name_s.nunique()) if name_s is not None else 0
  top10_share = (round(sum(int(r.get('count', 0) or 0) for r in repeat[:10])
                       / total * 100, 1) if total else None)
  long_term = []
  for row in repeat:
    count = int(row.get('count', 0) or 0)
    name = row.get('name')
    if count < 3 or not name or name_s is None or dt_s is None:
      continue
    hit = dt_s[name_s == name].dropna()
    months = int(hit.dt.to_period('M').nunique()) if len(hit) else 0
    if months < 3:
      continue
    parks = row.get('parks')
    long_term.append({
      'name': name, 'count': count, 'months': months,
      'parks': len(parks) if isinstance(parks, (list, tuple, set)) else int(parks or 0),
      'first': hit.min().strftime('%Y-%m-%d'),
      'last': hit.max().strftime('%Y-%m-%d')})
  long_term.sort(key=lambda r: (-r['count'], -r['months'], r['name']))
  return {'long_term': long_term, 'long_term_n': len(long_term),
          'rate': repeat_rate, 'top10_share': top10_share, 'class_n': class_n}


def _draw_mom_contrib(rows, name, plt, rz_save, unit='起'):
  """月报环比变化归因发散条：行来自 `_delta_attribution`（项目/增减）。"""
  rows = list(rows or [])
  if not rows:
    return
  labels = [str(r['项目']) for r in rows]
  values = [r['增减'] for r in rows]
  h = min(6.0, max(4.8, 0.42 * len(rows) + 1.8))
  fig, ax = plt.subplots(figsize=(8.2, h))
  _diverging_bar(ax, labels, values)
  ax.set_xlabel(f'单量变化（本月 − 上月，{unit}）')
  _int_ticks(ax, 'x')
  _emit(fig, name, plt, rz_save)


def _draw_week_metrics(wm, name, plt, rz_save):
  """月报周内关键率值折线：wm = {'series': _week_series(...), 'rates': {...}}。"""
  wm = wm or {}
  labels = list((wm.get('series') or {}).get('labels') or [])
  rates = wm.get('rates') or {}
  if not labels or not rates:
    return
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  fig, ax = plt.subplots()
  xs = list(range(len(labels)))
  for j, (series_name, vals) in enumerate(rates.items()):
    ys = [None if v is None else float(v) for v in (vals or [])]
    ax.plot(range(len(ys)), ys, marker='o', markersize=5, linewidth=2.0,
            color=colors[j % len(colors)], label=series_name)
  ax.set_xticks(xs)
  ax.set_xticklabels(labels)
  ax.set_xlabel('月内周次（按自然周）')
  ax.set_ylabel('比率（%）')
  ax.grid(True, axis='y')
  ax.grid(False, axis='x')
  _legend_below(ax, ncol=min(3, len(rates)))
  _emit(fig, name, plt, rz_save)


def _draw_cum_trend(trend, name, plt, rz_save, unit='起'):
  """月报累计单量进度：本月实线 vs 上月同期虚灰线。"""
  cum = _cum_trend(trend)
  labels, cur, prev = cum['labels'], cum['cur'], cum['prev']
  if not labels or not cur:
    return
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  fig, ax = plt.subplots()
  if prev:
    ax.plot(range(len(prev)), prev, color='#8a97a6', linewidth=1.8,
            linestyle='--', label='上月同期累计')
  ax.plot(range(len(cur)), cur, color=colors[0], linewidth=2.2,
          label='本月累计')
  _date_axis(ax, labels)
  ax.set_xlabel('日期')
  ax.set_ylabel(f'累计单量（{unit}）')
  ax.grid(True, axis='y')
  _int_ticks(ax)
  _legend_below(ax, ncol=2)
  _emit(fig, name, plt, rz_save)


_QUARTER_FILLS = ('#f5f9fd', '#ecf4fb')


def _quarter_shading(ax, n: int) -> None:
  """12 月 X 轴后铺 Q1–Q4 极淡分块底色（年度事件报告专用）。"""
  if n != 12:
    return
  edges = [-0.5, 2.5, 5.5, 8.5, 11.5]
  for q in range(4):
    ax.axvspan(edges[q], edges[q + 1], color=_QUARTER_FILLS[q % 2],
               zorder=0, linewidth=0)
    ax.text((edges[q] + edges[q + 1]) / 2.0, 0.96, _QUARTER_LABELS[q],
            transform=ax.get_xaxis_transform(), ha='center', va='top',
            fontsize=8.5, color='#9db3c8', zorder=1)
  ax.set_xlim(-0.5, 11.5)
  ax.set_axisbelow(True)


def _month_trend_labels(ax, ms, cur, prev, unit) -> None:
  """本年峰值/谷值/次高/同比回落月标签（年度事件报告专用）。"""
  kp = _month_key_points(ms)
  placed = set()

  def _put(i, text, dy, color):
    if i is None or i >= len(cur) or i in placed:
      return
    placed.add(i)
    ax.annotate(text, (i, cur[i]), xytext=(0, dy),
                textcoords='offset points', ha='center',
                va='bottom' if dy > 0 else 'top', fontsize=9,
                fontweight='bold', color=color)

  for i in kp['peak']:
    _put(i, f'{cur[i]} {unit}', 10, '#134b70')
  for i in kp['trough']:
    _put(i, f'{cur[i]} {unit}', -18, '#5a6b7d')
  for i in kp['declines']:
    pv = prev[i] if i < len(prev) else 0
    _put(i, f'本年 {cur[i]}｜去年 {pv}', -18, '#5a6b7d')
  _put(kp['second'], f'{cur[kp["second"]]} {unit}' if kp['second'] is not None
       else '', 10, '#134b70')


def _rate_extreme_labels(ax, ys, color, seen=None) -> None:
  """率值线最高/最低月的数值标签（年度事件报告专用）。

  `seen`：跨线共用的月份撞位计数，同月多处标签时逐级上/下错开；
  最低点贴近轴底时标签改放点上方，避免压到 X 轴刻度文字。
  """
  pts = [(i, v) for i, v in enumerate(ys) if v is not None]
  if len(pts) < 2:
    return
  hi = max(v for _, v in pts)
  lo = min(v for _, v in pts)
  if hi == lo:
    return
  hi_i = next(i for i, v in pts if v == hi)
  lo_i = next(i for i, v in pts if v == lo)
  seen = seen if seen is not None else {}
  ymin, ymax = ax.get_ylim()
  span = (ymax - ymin) or 1.0
  bump_hi = seen.get(('hi', hi_i), 0)
  seen[('hi', hi_i)] = bump_hi + 1
  ax.annotate(f'{hi:.1f}%', (hi_i, hi), xytext=(0, 10 + 11 * bump_hi),
              textcoords='offset points', ha='center', va='bottom',
              fontsize=8, fontweight='bold', color=color)
  below = lo - 0.10 * span >= ymin
  bump_lo = seen.get(('lo', lo_i), 0)
  seen[('lo', lo_i)] = bump_lo + 1
  dy = (-16 - 11 * bump_lo) if below else (10 + 11 * bump_lo)
  ax.annotate(f'{lo:.1f}%', (lo_i, lo), xytext=(0, dy),
              textcoords='offset points', ha='center',
              va='top' if below else 'bottom',
              fontsize=8, fontweight='bold', color=color)


def _draw_month_trend(ms, name, plt, rz_save, unit='起', enhance=False):
  """年度月度单量走势：本年实线 vs 去年虚灰线（12 月对齐）。

  `enhance`：年度事件报告专用（默认关，其它报告逐字不变）—— 本年深蓝加粗实线、
  去年深灰虚线、Q1–Q4 极淡底色、峰值/谷值/次高/同比回落月标签。
  """
  ms = ms or {}
  labels = list(ms.get('labels') or _MONTH_LABELS)
  cur = list(ms.get('cur') or [])
  prev = list(ms.get('prev') or [])
  if not cur:
    return
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  fig, ax = plt.subplots(figsize=(8.2, 4.8))
  xs = list(range(len(labels)))
  if enhance:
    _quarter_shading(ax, len(labels))
  if len(prev) >= len(cur):
    ax.plot(xs, prev[:len(xs)], color='#5a6b7d' if enhance else '#8a97a6',
            linewidth=1.8, linestyle='--', marker='o', markersize=4, label='去年')
  ax.plot(xs, cur, color='#134b70' if enhance else colors[0],
          linewidth=2.5 if enhance else 2.2, marker='o',
          markersize=5, label='本年')
  ax.set_xticks(xs)
  ax.set_xticklabels(labels)
  ax.set_xlabel('月份')
  ax.set_ylabel(f'单量（{unit}）')
  ax.grid(True, axis='y')
  ax.grid(False, axis='x')
  if enhance:
    vals = list(cur) + [v for v in prev[:len(xs)] if v is not None]
    hi = max(vals) if vals else 0
    if hi:
      ax.set_ylim(top=hi * 1.25)  # 顶部留白给 Q1–Q4 标签
  _int_ticks(ax)
  if enhance:
    _month_trend_labels(ax, ms, cur, prev, unit)
  _legend_below(ax, ncol=2)
  _emit(fig, name, plt, rz_save)


def _draw_month_rates(ms, name, plt, rz_save, enhance=False):
  """年度各月关键率值折线：ms['rates'] = {率名: [12 个月]}。

  `enhance`：年度事件报告专用 —— Q1–Q4 底色、顶部留白、每条线标最高/最低月
  （线条配色沿用默认 prop_cycle）。
  """
  ms = ms or {}
  labels = list(ms.get('labels') or _MONTH_LABELS)
  rates = ms.get('rates') or {}
  rates = {k: v for k, v in rates.items() if v and any(x is not None for x in v)}
  if not rates:
    return
  colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
  fig, ax = plt.subplots(figsize=(8.2, 4.8))
  xs = list(range(len(labels)))
  if enhance:
    _quarter_shading(ax, len(labels))
  series = []
  for j, (series_name, vals) in enumerate(rates.items()):
    ys = [None if v is None else float(v) for v in (vals or [])]
    color = colors[j % len(colors)]
    ax.plot(range(len(ys)), ys, marker='o', markersize=5, linewidth=2.0,
            color=color, label=series_name)
    series.append((ys, color))
  if enhance:
    vals_all = [v for ys, _ in series for v in ys if v is not None]
    if vals_all:
      gmin, gmax = min(vals_all), max(vals_all)
      span = (gmax - gmin) or 1.0
      # 顶部留白给 Q1–Q4 标签，底部按数据下缘留边距
      ax.set_ylim(max(0.0, gmin - 0.15 * span), gmax + 0.30 * span)
    seen = {}
    for ys, color in series:
      _rate_extreme_labels(ax, ys, color, seen)
  ax.set_xticks(xs)
  ax.set_xticklabels(labels)
  ax.set_xlabel('月份')
  ax.set_ylabel('当月比率（%）')
  ax.grid(True, axis='y')
  ax.grid(False, axis='x')
  _legend_below(ax, ncol=min(3, len(rates)))
  _emit(fig, name, plt, rz_save)


def _draw_mix_comp(rows, cols, pct, colors, name, plt, rz_save, ncol=None,
                   enhance=False):
  """100% 横向堆叠构成图（结构占比迁移）。`enhance`：段内 ≥10% 写百分数。"""
  if not rows or not cols:
    return
  h = min(6.0, max(4.8, 0.42 * len(rows) + 1.8))
  fig, ax = plt.subplots(figsize=(8.2, h))
  _composition_barh(ax, rows, cols, pct, colors,
                    ncol=ncol or min(max(len(cols), 2), 4), labels=enhance)
  _emit(fig, name, plt, rz_save)


# --- 事件主题归类（参照《润泽科技-廊坊-AX-事件等级表》V4.2 的专业 / 事件一级） ---------------
# 确定性关键词首命中，不用模型；顺序防误归类（如蓄电池在 UPS/低压前、市政供电在中压前、
# 冷源在精密空调前）。名称空 → ('未标注','未标注')，全不命中 → ('其他','其他')。
EVENT_TOPIC_GROUPS = ('供配电', '制冷', '智能化', '消防', '温湿度', '建筑物', '其他')

EVENT_TOPIC_RULES = (
    ('柴油发电机组', '供配电', ('柴油', '柴发', '发电机组', '发电机', 'emcp', '油罐', '油箱', '漏油')),
    ('蓄电池', '供配电', ('蓄电池', '电池组', '电池内阻', '电池电压', '电池温度', '电池环境温度',
                         '电池开关柜', '电池通讯', '电池巡检', '电池放电', '电池供电', '电池断路器',
                         '电池采集', '电池故障', '内阻', '均差值', '充放电', '节温度', '氢气', 'ubsc')),
    ('不间断电源', '供配电', ('ups', '不间断电源', 'sts', '旁路', '逆变器', 'mcu', '辅助电源',
                             '功率模块', 'upm')),
    ('变压器', '供配电', ('变压器',)),
    ('市政供电', '供配电', ('市电', '市政供电', '外部供电', '停电', '线路', '变电站')),
    ('列头柜', '供配电', ('列头柜',)),
    ('冷板液冷', '制冷', ('cdu', '冷板')),
    ('浸没液冷', '制冷', ('浸没',)),
    ('氟泵一体机', '制冷', ('一体机',)),
    ('氟泵多联（相变冷却）', '制冷', ('氟泵', '多联', '相变')),
    ('恒湿机', '制冷', ('恒湿', '加湿器', '除湿')),
    ('冷源（水冷系统）', '制冷', ('冷源', '冷机', '冷水机组', '冷却塔', '冷塔', '制冷单元',
                                 '冷冻', '冷站', '冷却泵', '一次泵', '二次泵', '定压补水',
                                 '冷却补水', '补水泵', '水泵', '水表', '液位', '板换', '蓄冷',
                                 '冷却回水', '冷却水', '一次侧', '二次侧', '回水', '出水温度',
                                 '冷却', '泵', '总供水', '总管', '阀门', '流量')),
    ('末端精密空调', '制冷', ('精密空调', '空调', '风墙', '送风', '回风', '风冷', 'crac', 'crah')),
    ('PDU', '供配电', ('pdu', '机柜电流', '机柜功率', '机柜支路', '机柜单路掉电', '机柜双路掉电',
                       '机柜掉电', '服务器电源丢失', '机柜超过半数', '机柜a路', '机柜b路',
                       '机柜a相', '机柜b相', '机柜c相', '电流归零', '电流过低', '支路电流',
                       '满载百分比', '负载过高', '电源输出')),
    ('中压配电', '供配电', ('中压', '高压', '10kv配电', '10kv高压')),
    ('低压配电', '供配电', ('低压', '配电柜', '直流屏', '开关断开', '主进开关', '熔丝', '断路器',
                            '空开', '跳闸', '分闸', '一次测量', '相电压', '线电压', '进线柜',
                            '出线柜', '受电柜', '馈线柜', 'ats', '过流')),
    ('冷通道温湿度传感器', '温湿度', ('冷通道', '热通道', '温湿度', '温度过高', '温度过低',
                                     '温度高', '温度低', '湿度过高', '湿度过低', '湿度高', '湿度低',
                                     '单点高温', '多点高温', '单点温度', '多点温度', '温度点',
                                     '湿度点', '温升过快', '进风口', '环境温度', '环境湿度',
                                     '高温', '低温', '温度', '湿度')),
    ('市政供水', '制冷', ('市政供水', '市政', '无负压', '停水', '自来水')),
    ('本地监控', '智能化', ('嵌入式', '视频监控', '监控', 'dcim', '平台掉线', '动环', '采集',
                           '通讯状态', '通讯中断', 'ba掉线', 'ba系统', '磁盘阵列')),
    ('消防', '消防', ('消防', '烟感', '火警', '喷淋')),
    ('建筑环境', '建筑物', ('漏水', '溢水', '渗水', '积水', '浸水', '水浸', '建筑', '门禁',
                           '门磁', '墙体', '地板')),
    ('电梯困人', '其他', ('电梯',)),
    ('人员入侵', '其他', ('入侵',)),
)


def event_topic_of(name):
  """事件名称 → (专业, 事件一级)，确定性关键词首命中。

  名称空 → ('未标注','未标注')；全不命中 → ('其他','其他')（不隐藏，报告展示覆盖率）。
  """
  s = str(name or '').strip().lower()
  if not s:
    return ('未标注', '未标注')
  for topic, group, keywords in EVENT_TOPIC_RULES:
    if any(k in s for k in keywords):
      return (group, topic)
  return ('其他', '其他')
