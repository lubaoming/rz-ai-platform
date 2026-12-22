"""报告的「内容选择」阶段 —— 把**按位置对齐的结构**摊平成带编号的自述句（确定性，0 次 LLM）。

为什么必须有这一段：此前流水线把 `stats` 里按位置对齐的数组（热力图 `dcs/levels/matrix`、
`园区×专业` 的 `parks/specialties/matrix`、帕累托的 `pareto/cum_pct`、直方图的
`labels/counts`）**原样**丢给模型，让模型自己按行列去数、去对齐。实测事故（2026-10-15）：

  热力图解读写「惠州A3分部 4 级事件分布密集且耗时长」，而那一格实为 **0**
  （真实是名字相近的 `A3分部 = [1,5,10,1]`，`惠州A3分部 = [0,4,10,0]`）。

这类错在业界叫 **intrinsic hallucination**（由**输入表示方式本身**诱发），解法是
**换表示**而不是改提示词。本模块把每个格子说成一句**坐标写全**的话并编号，模型只负责把
话写通顺，且每句必须指明依据（`narrate._validate_section` 校验）。

**边界（用户已拍板）**：只处理「必须对齐位置才读得懂」的结构。
「每条自带名字」的结构（级别/园区/专业/重复/设备类型表）读不出错，**原样保留、不在此重建**
—— 维度不收限。

⚠️ 与 `common.py` 不同：本模块**不进沙箱**（不被 `run_compute` 拼接），是服务端进程里的纯函数。
"""

from service.scheduled_task.report.common import (
  DEPT_TABLE_LIMIT, _delta_text, _human_minutes, _pct_text, _period_text,
)


def is_weekly(stats: dict | None) -> bool:
  """按 `stats['window']['period']` 判周期；缺 window 一律按月报（老 stats.json 兼容）。"""
  return ((stats or {}).get('window') or {}).get('period') == 'weekly'


def impact_level(stats: dict | None, details: dict | None) -> dict | None:
  """周报且详情影响时长可用时返回 `impact.by_level` 矩阵，否则 None（月报/样本不足走验收口径）。

  **唯一判据**：第 4 章的图标题、表格与事实都必须用它判定，否则会出现「标题写着影响时长、
  表格却是验收时长」这类同章两口径混排（render/narrate/facts 三处共用本函数）。
  """
  if not is_weekly(stats):
    return None
  imp = (details or {}).get('impact') or {}
  if not imp.get('available'):
    return None
  bl = imp.get('by_level') or {}
  return bl if bl.get('levels') and bl.get('matrix') else None


def _is_yearly(stats: dict | None, spec) -> bool:
  """按 spec.period（缺省读 stats.window.period）判年度；两处都缺按周报。"""
  period = getattr(spec, 'period', '') or (
      ((stats or {}).get('window') or {}).get('period') or '')
  return period == 'yearly'


def _is_non_weekly(stats: dict | None, spec) -> bool:
  return _is_yearly(stats, spec) or getattr(spec, 'period', '') == 'monthly'


def _change_word(delta, unit: str) -> str:
  """增减量文案（增加 N 起 / 减少 N 起 / 持平）—— 与 `_trend_facts` 同口径。"""
  d = int(delta or 0)
  if d > 0:
    return f'增加 {d} {unit}'
  if d < 0:
    return f'减少 {abs(d)} {unit}'
  return '持平'


def _has_chart(spec, key: str, role: str | None = None) -> bool:
  """本章规格是否声明了某张图 —— 事实只服务**报告真会画出来的图**（见 build_facts 说明）。

  给了 `role` 时还要**按章节收限**：图的 `section` 对应角色必须就是本章，
  否则某章会拿到别章的矩阵事实，写出离题结论。

  （事件报告 2026-10-29 起把专业并入园区章，`park` 角色因 `park_specialty` 图的
  `section` 正对本章而拿到该事实；这条原先靠「specialty 特例」实现，现已删除。）
  """
  roles = getattr(spec, 'roles', ()) or ()
  for c in (getattr(spec, 'charts', ()) or ()):
    if getattr(c, 'key', '') != key:
      continue
    if role is None:
      return True
    sec = getattr(c, 'section', 0)
    if 1 <= sec <= len(roles) and roles[sec - 1] == role:
      return True
  return False


def build_facts(stats: dict, spec, role: str, details: dict | None = None) -> list[dict]:
  """本章的「数据事实」：`[{'编号': 'F1', '事实': '...'}, ...]`；本章无对齐型结构时返回 `[]`。

  编号是**章内局部**的（每次调用从 F1 开始）—— 模型只在**同一章内**引用，不需要全局唯一。
  按 `role` 分派（与 `narrate._section_payload` 同一套角色）。

  **按 spec.charts 收限**：热力图 / 园区×专业 的事实只在**该类报告确实有这两张图**时才给
  —— 故障报告已不再画它们，若仍喂这些事实，会让模型在「园区对比」章写出「园区×专业」的
  离题要点。对齐型事实化只服务报告真正展示的结构。

  `details` 只有「影响时长（详情口径）」用得上（`details['impact']`）；不传即无影响时长事实。
  """
  lines: list[str] = []
  yearly = _is_yearly(stats, spec)
  if role == 'trend':
    lines += _trend_facts(stats.get('trend'), spec)
    # 月报专属（周报不写这两个键 → 这里拿到 None/缺省，两个函数各自早退）
    lines += _rhythm_facts(stats.get('rhythm'), spec)
    lines += _mom_top_facts(stats.get('mom_top'), spec)
  elif role in ('park', 'specialty'):
    if _has_chart(spec, 'park_specialty', role):
      lines += _matrix_facts(stats.get('park_specialty'), 'parks', 'specialties', '园区×专业')
    if _has_chart(spec, 'park_level', role):
      lines += _matrix_facts(stats.get('park_level'), 'parks', 'levels', '园区×级别')
    # 单园区报告的部门维度（全国级不写该键 → 事实为空，输出逐字不变）
    if _has_chart(spec, 'dept', role):
      lines += _dept_facts(stats.get('dept'))
  # ---- 月报 / 年度专属章（周报没有这些角色）----
  elif role == 'mom_decomp':
    lines += _mom_decomp_facts(stats.get('mom_decomp'), spec)
  elif role == 'mix_shift':
    lines += _mix_shift_facts(stats.get('mix_shift'), spec, yearly)
  elif role == 'week_trend':
    lines += _week_trend_facts(stats.get('week_metrics'), spec)
  elif role == 'month_trend':
    lines += _month_trend_facts(
      stats.get('month_series'), stats.get('quarter_series'), spec)
  elif role == 'repeat':
    if stats.get('year_repeat'):
      lines += _year_repeat_facts(stats, spec)
  elif role == 'event_topics':
    lines += _event_topic_facts(stats, details, spec)
  elif role == 'equipment':
    # 周报基线不出事实（保持周报逐字不变）；月报/年度补设备类型帕累托事实
    if _is_non_weekly(stats, spec):
      lines += _pareto_facts(stats.get('equipment'))
  elif role == 'equipment_specialty':
    lines += _matrix_facts(stats.get('park_specialty'), 'parks', 'specialties', '园区×专业')
    lines += _pareto_facts(stats.get('equipment'))
  elif role == 'duration':
    lines += _hist_facts(stats.get('accept'), spec)
    # 按本章收限：年度事件报告的热力图归第 5 章「结构分布」（role=structure），
    # 本章不再拿机房×级别事实；其余 spec 的 dc_level 仍在本章 → 行为不变。
    if _has_chart(spec, 'dc_level', role):
      lines += _matrix_facts(stats.get('dc_level'), 'dcs', 'levels', '机房×级别')
    if getattr(spec, 'ticket', '') == 'event':
      lines += _entry_lag_facts(stats.get('entry_lag'))
    lines += _impact_facts((details or {}).get('impact'))
  elif role == 'structure':
    # 年度事件报告「工单多维结构分布」：合并 级别 / 专业 / 园区 三小节的事实
    bl = impact_level(stats, details)
    if bl:
      if _has_chart(spec, 'level_duration', role):
        lines += _matrix_facts(bl, 'levels', 'bins', '级别×影响时长')
      lines += _impact_level_facts((details or {}).get('impact'))
    else:
      ld = stats.get('level_duration') or {}
      if _has_chart(spec, 'level_duration', role):
        lines += _matrix_facts(ld, 'levels', 'bins', '级别×验收时长')
      lines += _level_dur_facts(ld)
    lines += _mix_shift_facts(stats.get('mix_shift'), spec, yearly)
    if _has_chart(spec, 'park_specialty', role):
      lines += _matrix_facts(stats.get('park_specialty'), 'parks', 'specialties', '园区×专业')
    if _has_chart(spec, 'dc_level', role):
      lines += _matrix_facts(stats.get('dc_level'), 'dcs', 'levels', '部门×级别')
  elif role == 'level':
    bl = impact_level(stats, details)
    # 周报改用**影响时长**（详情口径）时本表与图都是它，事实必须同源 —— 否则模型会照着
    # 验收时长的句子去解读影响时长的图（两者数值差别很大：P50 0.2 小时 vs 38.5 小时）。
    if bl:
      if _has_chart(spec, 'level_duration', role):
        lines += _matrix_facts(bl, 'levels', 'bins', '级别×影响时长')
      lines += _impact_level_facts((details or {}).get('impact'))
    else:
      ld = stats.get('level_duration') or {}
      if _has_chart(spec, 'level_duration', role):
        lines += _matrix_facts(ld, 'levels', 'bins', '级别×验收时长')
      lines += _level_dur_facts(ld)
  # ---- 问题工单 ----
  elif role == 'level_stage':
    if _has_chart(spec, 'level_stage', role):
      lines += _matrix_facts(stats.get('level_stage'), 'levels', 'stages', '级别×阶段')
  elif role == 'aging':
    ag = stats.get('aging') or {}
    lines += _bands_facts(ag.get('bins'), ag.get('counts'), '未关闭问题滞留时长')
    if _has_chart(spec, 'dc_aging', role):
      lines += _matrix_facts(stats.get('dc_aging'), 'dcs', 'bins', '空间×滞留档')
  elif role == 'entry_lag':
    el = stats.get('entry_lag') or {}
    lines += _bands_facts(el.get('bins'), el.get('counts'), '录入滞后')
  elif role == 'park_specialty':
    if _has_chart(spec, 'park_specialty', role):
      lines += _matrix_facts(stats.get('park_specialty'), 'parks', 'specialties', '园区×专业')
  # ---- 变更工单：环节耗时（单园区专属，全国级 flow 里没有这些键）----
  elif role == 'flow':
    fl = stats.get('flow') or {}
    lines += _flow_duration_facts(fl.get('durations'))
    lines += _flow_level_facts(fl.get('by_level_duration'))
  # ---- 阈值工单 ----
  elif role == 'threshold_intent':
    if _has_chart(spec, 'intent_park', role):
      lines += _matrix_facts(stats.get('intent_park'), 'intents', 'parks', '调整意图×园区')
  elif role == 'lead_time':
    h = (stats.get('lead') or {}).get('hist') or {}
    lines += _bands_facts(h.get('labels'), h.get('counts'), '计划提前期')
  elif role == 'execution':
    sd = (stats.get('execution') or {}).get('start_delay') or {}
    lines += _pair_facts(sd.get('hist'), '档位', '单数', '实际开始相对计划开始的偏差')
  return [{'编号': f'F{i}', '事实': _period_text('yearly', t) if yearly else t}
          for i, t in enumerate(lines, 1)]


def _trend_facts(t: dict | None, spec) -> list[str]:
  """日趋势：**日期与数值绑在一起**，且把比较也预先算好（模型不需要做减法/比大小）。

  为什么必须给比较：只给「10-05 本期 6（上期 7）」时，正文的「高于/低于几起」要模型自己
  推。2026-10-15 实测事故就是它把「10-11 的 5 起」写成「高于 10-05 的 6 起」——
  依据校验只能查编号，查不出数值关系真假。故这里直接输出增减量、排序、零单日与峰谷。
  """
  if not t or not t.get('labels'):
    return []
  unit = getattr(spec, 'count_unit', '起')
  labels = [str(x) for x in t['labels']]
  cur = [int(v) for v in (t.get('cur') or [])]
  prev = [int(v) for v in (t.get('prev') or [])]
  prev_days = [str(x) for x in (t.get('prev_days') or [])]
  n = len(labels)

  def _has_prev(i: int) -> bool:
    return i < len(prev_days) and bool(prev_days[i])

  def _delta(a: int, b: int) -> str:
    d = a - b
    if d > 0:
      return f'增加 {d} {unit}'
    if d < 0:
      return f'减少 {abs(d)} {unit}'
    return '持平'

  out: list[str] = []
  if any(_has_prev(i) for i in range(n)):
    prev_total = sum(prev[i] if i < len(prev) else 0 for i in range(n) if _has_prev(i))
    total = sum(cur)
    out.append(f'本期共 {total} {unit}，上一期 {prev_total} {unit}'
               f'（{_delta(total, prev_total)}）')
  for i, lab in enumerate(labels):
    if _has_prev(i):
      pv = prev[i] if i < len(prev) else 0
      out.append(f'{lab}：本期 {cur[i]} {unit}，上一期同日 {pv} {unit}'
                 f'（{_delta(cur[i], pv)}）')
    else:
      out.append(f'{lab}：本期 {cur[i]} {unit}（上一期无对位日期）')
  # 全平序列（周报常见：多数日期为 0，或每天都在 1~2 单）：排序无信息、峰谷句还会写成
  # 「峰值日=低谷日=所有日期」。此时只给一句平铺事实，模型无从编出"峰谷"。
  uniform = len(set(cur)) == 1
  if uniform:
    out.append(f'每日均为 {cur[0]} {unit}（共 {n} 天）')
  else:
    ranked = sorted(((v, lab) for lab, v in zip(labels, cur) if v > 0),
                    key=lambda x: (-x[0], x[1]))
    if ranked:
      out.append('本期单量由高到低：'
                 + ' > '.join(f'{lab} {v} {unit}' for v, lab in ranked))
  zeros = [lab for lab, v in zip(labels, cur) if v == 0]
  if zeros:
    out.append(f'无单日期：{"、".join(zeros)}（共 {len(zeros)} 天，均为 0 {unit}）')
  if cur and not uniform:
    mx, mn = max(cur), min(cur)
    peak = [lab for lab, v in zip(labels, cur) if v == mx]
    low = [lab for lab, v in zip(labels, cur) if v == mn]
    out.append(f'峰值日 {_days_with_value(peak, mx, unit)}；'
               f'低谷日 {_days_with_value(low, mn, unit)}')
  return out


def _days_with_value(days: list[str], value: int, unit: str) -> str:
  """并列时把日期全列出来（「10-09、10-10（各 12 起）」），避免只报一个误导。"""
  if len(days) == 1:
    return f'{days[0]}（{value} {unit}）'
  return f'{"、".join(days)}（各 {value} {unit}）'


def _num_text(value) -> str:
  """日均等一位小数：整数值不带 `.0`（2.0 → 2），其余保留一位（2.4）。"""
  num = round(float(value or 0), 1)
  return str(int(num)) if num.is_integer() else f'{num:.1f}'


def _rhythm_facts(rhythm: dict | None, spec) -> list[str]:
  """月报「周内节奏」→ 带编号事实：逐周（含日均）、工作日/周末、星期分布、排序句。

  **比较全部算好**（与日趋势同一原则）：节奏是月报最容易写错的地方（长短不一的周直接比
  单量会得出反的结论），所以这里把"比较请用日均"写进句子里，模型只照抄。
  """
  if not rhythm:
    return []
  unit = getattr(spec, 'count_unit', '起')
  out = ['月内节奏按月内自然周（周一为界）分组；首末周天数可能不足 7 天，'
         '**比较各周只看日均，不比单量**']
  weeks = rhythm.get('weeks') or []
  for w in weeks:
    out.append(f'{w["label"]}（{w["start"][5:]}~{w["end"][5:]}，{w["days"]} 天）'
               f'共 {w["count"]} {unit}，日均 {_num_text(w["avg"])} {unit}'
               f'（工作日日均 {_num_text(w["work_avg"])}、周末日均 '
               f'{_num_text(w["rest_avg"])}）')
  split = rhythm.get('split') or []
  if split:
    out.append('；'.join(f'{b["label"]} {b["days"]} 天共 {b["count"]} {unit}'
                         f'（日均 {_num_text(b["avg"])} {unit}）' for b in split))
  dow = rhythm.get('dow') or []
  if dow:
    out.append('星期分布：' + '、'.join(f'{d["label"]} {d["count"]} {unit}' for d in dow))
    ranked = sorted(((d['count'], i, d['label']) for i, d in enumerate(dow)),
                    key=lambda x: (-x[0], x[1]))
    out.append('按星期单量由高到低：'
               + ' > '.join(f'{lab} {n} {unit}' for n, _, lab in ranked))
  return out


def _mom_top_facts(mom_top: list | None, spec) -> list[str]:
  """月报「环比变化 TOP」→ 带编号事实（变化量/占比变化平台已算好，模型只引用）。"""
  if not mom_top:
    return []
  unit = getattr(spec, 'count_unit', '起')
  out = ['环比变化 TOP（按变化量绝对值取前 5，各维度分别取行后混排，同一对象只出现一次）']
  for r in mom_top:
    delta = int(r.get('增减') or 0)
    text = (f'{r["维度"]}「{r["项目"]}」：本期 {r["本期"]} {unit}，上一期 {r["上一期"]} '
            f'{unit}（{_delta_text(delta)} {unit}'
            if delta else
            f'{r["维度"]}「{r["项目"]}」：本期 {r["本期"]} {unit}，上一期 {r["上一期"]} '
            f'{unit}（持平')
    pp = r.get('占比变化')
    if pp is not None:
      text += ('；占比变化 '
               f'{_pct_text(pp, signed=True).rstrip("%")} 个百分点')
    out.append(text + '）')
  return out


def _matrix_facts(block: dict | None, row_key: str, col_key: str, note: str) -> list[str]:
  """对齐矩阵 → **坐标写全**的逐格自述句 + 「其余为 0」兜底。

  只逐格列**非零**格（热力图最多 12×4=48 格，全铺开是噪音）；兜底句明确交代"没列出来的都是 0"
  —— 本次事故的根因正是模型替我们**猜**了某一格是否密集，兜底句把"猜"这件事本身消掉。
  """
  if not block:
    return []
  rows = block.get(row_key) or []
  cols = block.get(col_key) or []
  matrix = block.get('matrix') or []
  if not rows or not cols:
    return []
  out = [f'{note}分布（{len(rows)} 行 × {len(cols)} 列）']
  zeros = 0
  for i, r in enumerate(rows):
    row = matrix[i] if i < len(matrix) else []
    for j, c in enumerate(cols):
      v = int(row[j]) if j < len(row) else 0
      if v:
        out.append(f'{r} {c} {v} 单')
      else:
        zeros += 1
  if zeros:
    out.append(f'其余 {zeros} 个{note}组合为 0 单')
  return out


def _pareto_facts(equipment: dict | None) -> list[str]:
  """帕累托：把平行的 `cum_pct` **折进同一条**（累计占比与设备类型绑死，不可能挂错行）。"""
  eq = equipment or {}
  pareto, cum = eq.get('pareto') or [], eq.get('cum_pct') or []
  if not pareto:
    return []
  out = []
  for i, r in enumerate(pareto):
    tail = f'，累计 {cum[i]}%）' if i < len(cum) else '）'
    out.append(f'{r["name"]} {r["count"]} 单（占 {r["pct"]}%{tail}')
  if eq.get('classes'):
    out.append(f'共 {eq["classes"]} 类设备，上图仅列出故障最多的 {len(pareto)} 类')
  return out


def _impact_facts(imp: dict | None) -> list[str]:
  """影响时长（详情口径）→ 逐档/逐级自述句；**不把级别×档矩阵喂给模型**（表格已展示）。

  与验收时长**刻意分开编号**：模型在同一章里同时看到两个时长块时，最容易把两者混着说，
  故每句都带「影响时长」四字作锚。
  """
  if not imp:
    return []
  if not imp.get('available'):
    return [f'影响时长：{imp.get("reason") or "数据不足"}，本期不做分布分析']
  out = [f'影响时长覆盖 {imp["valid"]}/{imp["n"]} 单（其余 {imp["missing"]} 单未填或无法解析）',
         f'影响时长 P50 {imp["readable"]["p50"]}、P90 {imp["readable"]["p90"]}、'
         f'最长 {imp["readable"]["max"]}',
         f'影响不足 1 小时的单 {imp["short_pct"]}%']
  h = imp.get('hist') or {}
  out += _bands_facts(h.get('labels'), h.get('counts'), '影响时长')
  # 按级别的分位句已上移到第 4 章（`_impact_level_facts`），此处不再重复同一维度
  return out


def _impact_level_facts(imp: dict | None) -> list[str]:
  """影响时长 × 级别：逐级别一句（N 单（占 X%），P50 …、P90 …、最长 …）。

  第 4 章周报改用**影响时长**口径时用；级别数字已由 `render`/解读层与验收口径同序陈述。
  """
  out = []
  for row in ((imp or {}).get('by_level') or {}).get('stats') or []:
    out.append(f'影响时长 {row["级别"]}：{row["单数"]} 单（占 {row["占比"]}%），'
               f'P50 {_human_minutes(row["P50分钟"])}、P90 {_human_minutes(row["P90分钟"])}、'
               f'最长 {_human_minutes(row["最长分钟"])}')
  return out


def _dept_facts(dept: dict | None) -> list[str]:
  """单园区「部门维度」→ 逐部门一句。

  - **故障单**（行里带 `p50` 键）：单量/环比 + **处置时长 本期 P50/P90、上期 P50**。
    只有两期都有 P50 才写出方向（"较上期上升/下降"），缺上期数据就明写"上期无同期数据"。
    行集合与第 7 章表格同一切片（单量 ≥ `min_n`，不截断）。
  - **变更单**（无 `p50` 键）：原口径（审批/实施 P50），逐字不变。
  """
  rows = (dept or {}).get('rows') or []
  if not rows:
    return []
  if any('p50' in r for r in rows):
    min_n = (dept or {}).get('min_n', 3)
    rows = [r for r in rows
            if (r.get('count') or 0) >= min_n or (r.get('prev') or 0) >= min_n]
    if not rows:
      return []
    out = [f'部门维度共 {len(rows)} 个部门（单量 ≥{min_n} 单，按本期单量降序）']
    for r in rows:
      diff = '持平' if not r['delta'] else f'{_delta_text(r["delta"])} 单'
      head = (f'{r["name"]}：本期 {r["count"]} 单（占 {r["pct"]}%），'
              f'上一期 {r["prev"]} 单（{diff}）')
      if r.get('p50') is None:
        dur = '本期处置时长样本少于 3 单'
      else:
        dur = (f'本期处置时长 P50 {_human_minutes(r["p50"])}、'
               f'P90 {_human_minutes(r["p90"])}')
      if r.get('prev_p50') is not None:
        dur += f'；上期 P50 {_human_minutes(r["prev_p50"])}'
        d = r.get('p50_delta')
        if d is not None:
          dur += ('，与上期持平' if not d else
                  f'，较上期{"上升" if d > 0 else "下降"} {_human_minutes(abs(d))}')
      else:
        dur += '；上期无同期数据'
      out.append(f'{head}；{dur}')
    return out
  # 变更单等：原有口径（审批/实施 P50）
  # **与第 5 章表格同一切片**：事实里多出的部门，模型会点名，而读者在表里找不到
  total = dept.get('classes') or len(rows)
  rows = rows[:DEPT_TABLE_LIMIT]
  out = [(f'部门维度共 {total} 个部门，按本期单量降序列出前 {len(rows)} 个'
          if total > len(rows) else f'部门维度共 {total} 个部门（按本期单量降序）')]
  for r in rows:
    diff = '持平' if not r['delta'] else f'{_delta_text(r["delta"])} 单'
    out.append(
      f'{r["name"]}：本期 {r["count"]} 单（占 {r["pct"]}%），上一期 {r["prev"]} 单（{diff}）；'
      f'审批 P50 {_human_minutes(r.get("approve_p50"))}、'
      f'实施 P50 {_human_minutes(r.get("exec_p50"))}')
  return out


def _flow_duration_facts(rows: list | None) -> list[str]:
  """各环节耗时（审批/实施/验收/全流程）→ 逐环节一句；口径不同、不可相加。"""
  rows = rows or []
  if not rows:
    return []
  out = ['各环节耗时（各环节口径不同，不可相加；全流程不含关闭期）']
  for r in rows:
    if not r.get('可统计'):
      out.append(f'{r["环节"]}（{r["口径"]}）：无可统计的单')
      continue
    out.append(f'{r["环节"]}（{r["口径"]}）：可统计 {r["可统计"]} 单，'
               f'P50 {r.get("p50可读") or "—"}、P90 {r.get("p90可读") or "—"}')
  return out


def _flow_level_facts(rows: list | None) -> list[str]:
  """分等级时效：逐等级一句（审批/实施/验收 P50 + 按时率）。"""
  rows = rows or []
  if not rows:
    return []
  out = ['分等级时效（P50）']
  for r in rows:
    ot = _pct_text(r['按时率']) if r.get('按时率') is not None else '无法判定'
    out.append(f'{r["等级"]}：{r["单数"]} 单，审批 P50 '
               f'{_human_minutes(r.get("审批P50分钟"))}、实施 P50 '
               f'{_human_minutes(r.get("实施P50分钟"))}、验收 P50 '
               f'{_human_minutes(r.get("验收P50分钟"))}，按时率 {ot}')
  return out


def _bands_facts(labels, counts, note: str) -> list[str]:
  """分档直方图（bins/counts 或 hist.labels/counts）→ **逐档一句**，档位与计数绑死。"""
  labels = labels or []
  counts = counts or []
  if not labels:
    return []
  return [f'{note}分布（共 {len(labels)} 档）'] + [
    f'{lab} {counts[i] if i < len(counts) else 0} 单' for i, lab in enumerate(labels)]


def _entry_lag_facts(el: dict | None) -> list[str]:
  """事件单建单延迟（建单时间 − 事件发生时间）事实：分档 + 分位 + 超 1 天 + 按部门。"""
  el = el or {}
  if not el.get('bins'):
    return []
  rd = el.get('readable') or {}
  out = _bands_facts(el.get('bins'), el.get('counts'), '建单延迟')
  out.append(
    f'建单延迟 P50 {rd.get("p50", "—")}、P90 {rd.get("p90", "—")}、'
    f'平均 {rd.get("mean", "—")}、最长 {rd.get("max", "—")}'
    f'（可统计 {el.get("valid", 0)} 单；负值 {el.get("invalid_n", 0)} 单已剔除；'
    f'时间缺失 {el.get("missing_n", 0)} 单）')
  if el.get('over_1d_n') is not None:
    head = f'建单延迟超过 1 天的工单 {el["over_1d_n"]} 单'
    if el.get('over_1d_rate') is not None:
      head += f'（占可统计单 {el["over_1d_rate"]}%）'
    by_dc = el.get('over_1d_by_dc') or []
    if by_dc:
      head += '，按部门：' + '、'.join(f'{r["dc"]} {r["n"]} 单' for r in by_dc)
      if len(by_dc) >= 10:
        head += '（列出前 10）'
    out.append(head)
  return out


def _pair_facts(rows, label_key: str, value_key: str, note: str) -> list[str]:
  """`[{档位, 单数}]` 形状的分档 → 逐档一句（档位名与数值在原记录里已绑定）。"""
  rows = rows or []
  if not rows:
    return []
  return [f'{note}分布（共 {len(rows)} 档）'] + [
    f'{r.get(label_key)} {r.get(value_key)} 单' for r in rows]


def _level_dur_facts(ld: dict | None) -> list[str]:
  """级别 × 验收时长：各级分位/超时率 + 等级段对比。

  比较**全部算好**（与日趋势同一原则）：同一句里给出两段的 P50 差值与超时率，模型不需要
  做减法，也就不会把「3 小时 vs 40 小时」写反（2026-10-15 趋势章同类事故的解法）。
  """
  ld = ld or {}
  rows = ld.get('by_level') or []
  if not rows:
    return []
  def _rate(v) -> str:
    return f'{v}%' if v is not None else '无法判定'

  out = []
  for r in rows:
    out.append(f'{r["级别"]} {r["单数"]} 单（占 {r["占比"]}%），验收时长 P50 '
               f'{_human_minutes(r["P50分钟"])}、P90 {_human_minutes(r["P90分钟"])}，'
               f'验收超时 {r["超时单数"]} 单（{_rate(r["超时率"])}）')
  bands = ld.get('bands') or []
  for b in bands:
    out.append(f'{b["等级段"]}（{b["级别"]}）合计 {b["单数"]} 单（占 {b["占比"]}%），'
               f'P50 {_human_minutes(b["P50分钟"])}、P90 {_human_minutes(b["P90分钟"])}，'
               f'超时率 {_rate(b["超时率"])}')
  if len(bands) == 2:
    hi, lo = bands[0], bands[1]
    diff = round(abs(float(hi['P50分钟']) - float(lo['P50分钟'])), 1)
    word = '更长' if hi['P50分钟'] > lo['P50分钟'] else (
      '更短' if hi['P50分钟'] < lo['P50分钟'] else '相同')
    tail = '' if word == '相同' else f' {_human_minutes(diff)}'
    out.append(f'对比：{hi["等级段"]}的验收时长 P50 比 {lo["等级段"]} {word}{tail}；'
               f'验收超时率 {_rate(hi["超时率"])} vs {_rate(lo["超时率"])}')
  return out


def _hist_facts(accept: dict | None, spec) -> list[str]:
  """直方图：**逐档一句**（档位与计数绑在一起）；档位**全列**（含 0 单档，只有 10 档，全给最省事）。"""
  h = (accept or {}).get('hist') or {}
  labels, counts = h.get('labels') or [], h.get('counts') or []
  if not labels:
    return []
  out = [f'{spec.duration_label}区间分布（共 {len(labels)} 档）']
  out += [f'{lab} {counts[i] if i < len(counts) else 0} 单' for i, lab in enumerate(labels)]
  return out


def _mom_decomp_facts(md: dict | None, spec) -> list[str]:
  """月报「环比变化归因」→ 总量变化 + 各维度逐项增减与贡献占比（全部平台算好）。"""
  if not md:
    return []
  unit = getattr(spec, 'count_unit', '起')
  cur = int(md.get('cur_total') or 0)
  prev = int(md.get('prev_total') or 0)
  delta = int(md.get('delta') or (cur - prev))
  out = [f'本月共 {cur} {unit}，上月 {prev} {unit}（{_change_word(delta, unit)}）；'
         '贡献占比＝该项增减 ÷ 总变化量绝对值（正号为增量贡献、负号为减量贡献）']
  dims = md.get('dims') or {}
  primary = md.get('primary')
  order = ([primary] if primary else []) + [k for k in dims if k != primary]
  for dim in order:
    rows = dims.get(dim) or []
    if not rows:
      continue
    out.append(f'{dim}对总量变化的归因（按增减绝对值降序）')
    for r in rows:
      share = r.get('贡献占比')
      tail = (f'，贡献占比 {_pct_text(share, signed=True)}'
              if share is not None else '，总变化量为 0 不计算贡献占比')
      out.append(f'{dim}「{r["项目"]}」：本期 {r["本期"]} {unit}，上一期 {r["上一期"]} '
                 f'{unit}（{_change_word(r["增减"], unit)}{tail}）')
  return out


def _mix_shift_facts(ms: dict | None, spec, yearly: bool) -> list[str]:
  """结构占比迁移（vs 上月 / 去年）→ 各维度逐项目：本期/上期占比、占比变化、单量增减。"""
  if not ms:
    return []
  dims = ms.get('dims') or {}
  if not dims:
    return []
  unit = getattr(spec, 'count_unit', '起')
  cur_w, prev_w = ('本年', '去年') if yearly else ('本期', '上一期')
  out: list[str] = []
  for dim, rows in dims.items():
    if not rows:
      continue
    out.append(f'{dim}结构占比迁移（按{cur_w}单量降序）')
    for r in rows:
      name = r.get('项目')
      cur_c = int(r.get('本期') or 0)
      cur_pct = _pct_text(r.get('本期占比'))
      if r.get('上期') is None or r.get('占比变化') is None:
        out.append(f'{dim}「{name}」：{cur_w} {cur_c} {unit}（占 {cur_pct}），无{prev_w}数据')
        continue
      prev_c = int(r.get('上期') or 0)
      prev_pct = _pct_text(r.get('上期占比'))
      pp = _pct_text(r.get('占比变化'), signed=True).rstrip('%')
      out.append(
        f'{dim}「{name}」：{cur_w} {cur_c} {unit}（占 {cur_pct}），'
        f'{prev_w} {prev_c} {unit}（占 {prev_pct}），'
        f'单量{_change_word(r.get("增减"), unit)}，占比变化 {pp} 个百分点')
  movers = (ms.get('movers') or [])[:5]
  if movers:
    parts = [f'{m["维度"]}「{m["项目"]}」'
             f'{_pct_text(m.get("占比变化"), signed=True).rstrip("%")} 个百分点'
             for m in movers]
    out.append('占比变化最大的项：' + '、'.join(parts))
  return out


def _week_trend_facts(wm: dict | None, spec) -> list[str]:
  """月报「月内周次」→ 逐周单量/天数/日均 + 各周关键率值（周与率名都写全）。"""
  if not wm:
    return []
  unit = getattr(spec, 'count_unit', '起')
  s = wm.get('series') or {}
  labels = [str(x) for x in (s.get('labels') or [])]
  out: list[str] = []
  if labels:
    out.append('月内按自然周分桶（从当月 1 日起每 7 天一段）；末周天数可能不足 7 天，'
               '比较各周只看日均、不比单量')
    ranges = s.get('ranges') or []
    days = s.get('days') or []
    counts = s.get('counts') or []
    avgs = s.get('avg') or []
    for i, lab in enumerate(labels):
      rg = ranges[i] if i < len(ranges) else ''
      d = int(days[i]) if i < len(days) else 0
      c = int(counts[i]) if i < len(counts) else 0
      a = avgs[i] if i < len(avgs) else 0
      out.append(f'{lab}（{rg}，{d} 天）：{c} {unit}，日均 {_num_text(a)} {unit}')
  rates = wm.get('rates') or {}
  names = [k for k in rates if any(v is not None for v in (rates.get(k) or []))]
  if names:
    out.append('各周关键率值（按当周工单重新计算，各周不可相加）')
    for i, lab in enumerate(labels):
      parts = []
      for name in names:
        vals = rates.get(name) or []
        v = vals[i] if i < len(vals) else None
        parts.append(f'{name} {_pct_text(v)}' if v is not None else f'{name} —')
      out.append(f'{lab}：' + '、'.join(parts))
  return out


def _month_trend_facts(ms: dict | None, qs: dict | None, spec) -> list[str]:
  """年度「规模与节奏」→ 全年同比 + 12 月单量/各月关键率值 + 峰谷/零单月 + 季度汇总。"""
  if not ms or not ms.get('labels'):
    return []
  unit = getattr(spec, 'count_unit', '起')
  labels = [str(x) for x in (ms.get('labels') or [])]
  cur = [int(v or 0) for v in (ms.get('cur') or [])]
  prev = [int(v or 0) for v in (ms.get('prev') or [])]
  n = len(labels)
  cur_total = int(ms.get('cur_total') or sum(cur))
  prev_total = int(ms.get('prev_total') or sum(prev))
  has_prev = prev_total > 0
  out: list[str] = []
  if has_prev:
    out.append(f'本年共 {cur_total} {unit}，去年 {prev_total} {unit}'
               f'（同比{_change_word(cur_total - prev_total, unit)}）')
  else:
    out.append(f'本年共 {cur_total} {unit}（去年无数据）')
  out.append('月度单量（12 个自然月）')
  for i, lab in enumerate(labels):
    c = cur[i] if i < len(cur) else 0
    if has_prev:
      p = prev[i] if i < len(prev) else 0
      out.append(f'{lab}：本年 {c} {unit}，去年 {p} {unit}'
                 f'（{_change_word(c - p, unit)}）')
    else:
      out.append(f'{lab}：本年 {c} {unit}')
  peaks = ms.get('peaks') or []
  if peaks:
    out.append('本年峰值月：' + '、'.join(
      f'{p["label"]}（{p["count"]} {unit}）' for p in peaks))
  troughs = ms.get('troughs') or []
  if troughs:
    out.append('本年低谷月：' + '、'.join(
      f'{p["label"]}（{p["count"]} {unit}）' for p in troughs))
  zeros = [str(z) for z in (ms.get('zero_months') or [])]
  if zeros:
    out.append(f'本年无单月份：{"、".join(zeros)}（共 {len(zeros)} 个月，均为 0 {unit}）')
  rates = ms.get('rates') or {}
  names = [k for k in rates if any(v is not None for v in (rates.get(k) or []))]
  if names:
    note = '各月关键率值（%，按当月工单重新计算，各月不可相加'
    if '重复率' in names:
      note += '；“重复率”分母＝当月单量，当月属于全年重复簇的单数 ÷ 当月单数'
    out.append(note + '）')
    for i, lab in enumerate(labels):
      parts = []
      for name in names:
        vals = rates.get(name) or []
        v = vals[i] if i < len(vals) else None
        parts.append(f'{name} {_pct_text(v)}' if v is not None else f'{name} —')
      out.append(f'{lab}：' + '、'.join(parts))
  qs = qs or {}
  q_labels = [str(x) for x in (qs.get('labels') or [])]
  if q_labels:
    qc = [int(v or 0) for v in (qs.get('cur') or [])]
    qp = [int(v or 0) for v in (qs.get('prev') or [])]
    q_has_prev = int(qs.get('prev_total') or 0) > 0
    out.append('季度汇总（Q1–Q4）')
    for i, lab in enumerate(q_labels):
      c = qc[i] if i < len(qc) else 0
      if q_has_prev:
        p = qp[i] if i < len(qp) else 0
        out.append(f'{lab}：本年 {c} {unit}，去年 {p} {unit}'
                   f'（{_change_word(c - p, unit)}）')
      else:
        out.append(f'{lab}：本年 {c} {unit}')
  return out


def _year_repeat_facts(stats: dict, spec) -> list[str]:
  """年度「长期反复」→ 长期反复类目（跨月 ≥3 且全年 ≥3 次）+ 重复集中度事实。"""
  yr = stats.get('year_repeat') or {}
  if not yr:
    return []
  out: list[str] = []
  lt = yr.get('long_term') or []
  total_n = int(yr.get('long_term_n') or len(lt))
  out.append(f'长期反复（跨月 ≥3 个月且全年 ≥3 次）共 {total_n} 类')
  for r in lt[:10]:
    out.append(f'{r["name"]}：全年 {r["count"]} 次，涉及 {r["months"]} 个月、'
               f'{r["parks"]} 个园区，首次 {r["first"]}，末次 {r["last"]}')
  if total_n > 10:
    out.append(f'其余 {total_n - 10} 类长期反复未列出（表仅展示前 10 类）')
  repeat_rows = stats.get('repeat') or []
  rep_n = sum(int(r.get('count', 0) or 0) for r in repeat_rows)
  facts = []
  if repeat_rows:
    head = f'全年重复簇 {len(repeat_rows)} 类、涉及 {rep_n} 单'
    if yr.get('rate') is not None:
      head += f'（占全年 {_pct_text(yr["rate"])}）'
    facts.append(head)
  if yr.get('top10_share') is not None:
    facts.append(f'Top10 重复类目占全年单量 {_pct_text(yr["top10_share"])}')
  if yr.get('class_n'):
    facts.append(f'全年不同名称（聚类键）共 {yr["class_n"]} 个')
  if facts:
    out.append('重复集中度：' + '；'.join(facts))
  return out


def _et_pairs_text(items, limit: int = 3) -> str:
  """`[[名称, 数量], ...]` → `名称 数量` 顿号连接（空 → 空串）。"""
  return '、'.join(f'{n} {c}' for n, c in (items or [])[:limit])


def _et_top_text(items, limit: int = 5) -> str:
  """`[{name,count,share}]` → `名称 数量（占 X%）` 顿号连接。"""
  return '、'.join(
    f'{i["name"]} {i["count"]}（占 {_pct_text(i.get("share"))}）'
    for i in (items or [])[:limit])


def _et_samples_text(items, limit: int = 5) -> str:
  """`[{text,count}]` → `文本（N 次）` 顿号连接。"""
  return '、'.join(f'「{s.get("text") or "—"}」（{int(s.get("count") or 0)} 次）'
                   for s in (items or [])[:limit])


def _event_topic_facts(stats: dict, details: dict | None, spec) -> list[str]:
  """事件「事件分类归类与处置汇总」章的数据事实（数字全部平台算好，模型只照抄）。"""
  et = (stats or {}).get('event_topics') or {}
  total = int(et.get('total') or 0)
  if not total:
    return []
  unit = getattr(spec, 'count_unit', '起')
  out: list[str] = []
  head = (f'事件分类归类（按专业 / 事件类别，全量 {total} {unit}）：'
          f'覆盖 {int(et.get("classified") or 0)} {unit}（占 {_pct_text(et.get("cov_pct"))}）')
  if et.get('other_n'):
    names = _et_pairs_text(et.get('other_top_names'))
    head += f'，归「其他」{int(et["other_n"])} {unit}' + (f'（{names}）' if names else '')
  if et.get('unclassified'):
    head += f'，事件名称为空（未标注）{int(et["unclassified"])} {unit}'
  if et.get('prev_total') is None:
    head += '；无上一期数据'
  else:
    head += (f'；{_change_word(total - int(et["prev_total"]), unit)}'
             f'（上一期 {int(et["prev_total"])} {unit}）')
  out.append(head)
  groups = [g for g in (et.get('groups') or [])
            if int(g.get('count') or 0) or g.get('prev_count')]
  if groups:
    out.append('各专业（按本期单量降序）')
    for g in groups:
      s = f'专业「{g["name"]}」：本期 {int(g["count"])} {unit}（占 {_pct_text(g.get("share"))}）'
      if g.get('prev_count') is None:
        s += '，无上一期数据'
      else:
        pp = _pct_text(g.get('delta_pp'), signed=True).rstrip('%')
        s += (f'，上一期 {int(g["prev_count"])} {unit}'
              f'（{_change_word(g.get("delta_count"), unit)}），占比变化 {pp} 个百分点')
      lv = sorted((g.get('levels') or {}).items(), key=lambda kv: (-int(kv[1]), kv[0]))[:3]
      if lv:
        s += '；主要级别 ' + '、'.join(f'{k} {v}' for k, v in lv)
      if g.get('parks'):
        s += '；主要园区 ' + _et_pairs_text(g.get('parks'), 3)
      if g.get('dcs'):
        s += '；主要部门 ' + _et_pairs_text(g.get('dcs'), 3)
      if g.get('top_types'):
        s += '；Top 事件类别 ' + _et_pairs_text(g.get('top_types'), 3)
      out.append(s)
  types = [t for t in (et.get('types') or []) if int(t.get('count') or 0)][:10]
  if types:
    out.append('事件类别 Top10（按本期单量降序）')
    for t in types:
      s = (f'事件类别「{t["name"]}」（{t.get("group") or "—"}）：'
           f'本期 {int(t["count"])} {unit}（占 {_pct_text(t.get("share"))}）')
      if t.get('prev_count') is None:
        s += '，无上一期数据'
      else:
        pp = _pct_text(t.get('delta_pp'), signed=True).rstrip('%')
        s += (f'，上一期 {int(t["prev_count"])} {unit}'
              f'（{_change_word(t.get("delta_count"), unit)}），占比变化 {pp} 个百分点')
      lv = sorted((t.get('levels') or {}).items(), key=lambda kv: (-int(kv[1]), kv[0]))[:4]
      if lv:
        s += '；级别分布 ' + '、'.join(f'{k} {v}' for k, v in lv)
      if t.get('top_names'):
        s += '；高频事件名称 ' + _et_pairs_text(t.get('top_names'), 3)
      out.append(s)
  all_types = [t for t in (et.get('types') or []) if int(t.get('count') or 0)]
  if all_types:
    out.append('事件专业与事件类别构成（旭日图数据）：专业 ' + '、'.join(
      f'{g["name"]} {int(g["count"])}{unit}（占 {_pct_text(g.get("share"))}）'
      for g in (et.get('groups') or []) if int(g.get('count') or 0) or g.get('prev_count')))
    out.append(f'事件类别共 {len(all_types)} 类：' + '、'.join(
      f'{t["name"]}（{t.get("group") or "—"}）{int(t["count"])}{unit}'
      f'（占 {_pct_text(t.get("share"))}）' for t in all_types))
    out.append('事件类别 × 级别（Top10）：')
    for t in types:
      lv = sorted((t.get('levels') or {}).items(),
                  key=lambda kv: (-int(kv[1]), kv[0]))
      if lv:
        out.append(f'事件类别「{t["name"]}」（{t.get("group") or "—"}）级别分布：'
                   + '、'.join(f'{k} {v}' for k, v in lv))
  det = (details or {}).get('event_topics') or {}
  if not det.get('available'):
    out.append('本期事件详情不可用，按事件类别的原因/结果对比与针对性分析不可用'
               f'（取数失败 {int(det.get("failed_n") or 0)} 条）')
    return out
  n_det = int(det.get('n_details') or 0)
  out.append(f'事件详情有效样本 {n_det} 条（另取数失败 {int(det.get("failed_n") or 0)} 条）')
  topic_text = det.get('topic_text') or []
  if topic_text:
    out.append('按事件类别对比原因与处理结果（Top10 事件类别，占比分母为该类别详情单数）')
    for t in topic_text:
      s = (f'事件类别「{t["name"]}」（{t.get("group") or "—"}，'
           f'详情 {int(t.get("n") or 0)} 条 / 全量 {int(t.get("total_count") or 0)} {unit}）')
      if t.get('causes'):
        s += '；原因 Top5 ' + _et_top_text(t['causes'])
      if t.get('results'):
        s += '；结果 Top5 ' + _et_top_text(t['results'])
      if t.get('cause_unclassified'):
        s += (f'；原因未归类/未标注 {int(t["cause_unclassified"])} 条'
              f'（占 {_pct_text(t.get("cause_unclassified_pct"))}）')
      if t.get('result_unclassified'):
        s += (f'；结果未归类/未标注 {int(t["result_unclassified"])} 条'
              f'（占 {_pct_text(t.get("result_unclassified_pct"))}）')
      case = t.get('case') or {}
      if case:
        s += (f'；典型案例 {case.get("编号") or "—"}「{case.get("事件名称") or "—"}」'
              f'（{case.get("级别") or "—"}，{case.get("园区") or "—"}）')
        if case.get('原因摘要'):
          s += f'，原因摘要：{case["原因摘要"]}'
        if case.get('结果摘要'):
          s += f'，结果摘要：{case["结果摘要"]}'
      out.append(s)
  if topic_text:
    adv = [f'事件类别「{t["name"]}」：' + '；'.join(t.get('advice') or [])
           for t in topic_text if t.get('advice')]
    if adv:
      out.append('事件类别针对性建议（平台按本章数据确定性规则触发）：')
      out.extend(adv)
  parks = det.get('parks') or []
  if parks:
    out.append('园区针对性分析（按详情行归属园区）：')
    for p in parks[:10]:
      s = (f'园区「{p.get("name")}」详情 {int(p.get("n") or 0)} 条'
           f'（占 {_pct_text(p.get("share"))}）')
      items = (p.get('type_mix') or {}).get('items') or []
      if items:
        s += '；Top 类别 ' + _et_top_text(items, 3)
      hl = p.get('high_level') or {}
      if hl:
        s += f'；0–1 级 {int(hl.get("n") or 0)} 条（占 {_pct_text(hl.get("pct"))}）'
      if p.get('cause_unclassified_pct') is not None:
        s += f'；原因未归类 {_pct_text(p.get("cause_unclassified_pct"))}'
      if p.get('result_unclassified_pct') is not None:
        s += f'；结果未归类 {_pct_text(p.get("result_unclassified_pct"))}'
      td = p.get('top_diff') or {}
      if td:
        s += f'；高于整体最多的类别 {td.get("name")}（高 {td.get("pp")} 个百分点）'
      if p.get('advice'):
        s += '；建议：' + '；'.join(p['advice'])
      out.append(s)
  overall = det.get('overall') or {}
  if overall.get('analysis'):
    out.append('整体分析：' + '；'.join(overall['analysis']))
  if overall.get('advice'):
    out.append('整体建议：' + '；'.join(overall['advice']))
  if overall.get('rule_advice'):
    out.append('归类规则维护建议：' + '；'.join(overall['rule_advice']))
  if overall.get('cause_unclassified_samples'):
    out.append('原因未归类高频样例：'
               + _et_samples_text(overall['cause_unclassified_samples']))
  if overall.get('result_unclassified_samples'):
    out.append('处理结果未归类高频样例：'
               + _et_samples_text(overall['result_unclassified_samples']))
  return out
