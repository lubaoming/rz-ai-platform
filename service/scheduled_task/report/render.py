"""固定 HTML 版式 + 沙箱出 PDF —— **全确定性，0 次 LLM**。

版式统一由 `core/sandbox/report_style.RZ_CSS` 提供（`render_pdf` 的 css 缺省就是它），
所以这里只负责把统计结果与解读文字**填进固定骨架**，不产生任何样式决策。

所有来自数据的文本一律 `html.escape`：工单名称里出现 `<`、`&` 会破坏版式甚至注入 HTML。
"""

import html as _html
import json
import re
from pathlib import Path

from config.settings import settings
from core.sandbox.runner import run_python
from service.scheduled_task.report.common import (
  DEPT_TABLE_LIMIT, _delta_text, _human_minutes, _month_key_points, _pct, _pct_text,
  _period_text, _trim0,
)
from service.scheduled_task.report.facts import impact_level, is_weekly
from service.scheduled_task.report.spec import NATIONWIDE_SCOPE_LABEL, TERM_GLOSSARY

# 报告脚本比对话里的一次性分析重（8 张图 + PDF），超时给足
_REPORT_TIMEOUT = 300

# 周报逐单详情表的单格上限：几十条工单 × 3 列，全文会把 PDF 撑到几十页
_WEEKLY_CELL_CHARS = 120

# 附录标题：目录条目、正文指路句、附录卡片的 <h2> 共用，避免三处漂移
_APPENDIX_TITLE = '附录　本期工单详情'

# 第 7 章重复清单 + 关联告警（事件报告）：全量类目 + 每个类目的告警子表体量大，
# 放附录、正文只留一句带跳转链接的指路。
_REPEAT_APPENDIX_SHORT = '重复问题与关联告警'
_REPEAT_APPENDIX_TITLE = f'附录　{_REPEAT_APPENDIX_SHORT}'
# 全国报告正文只展示次数最多的前 N 类重复问题（完整清单与全部关联告警进附录）
_REPEAT_TOP_N = 10
# 年度附录只收发生次数 > N 的重复类目（其余在表下说明省略）；周报/月报附录仍全量，逐字不变
_REPEAT_APPENDIX_MIN_COUNT = 5
# 年度「长期反复」表展示前 N 类（完整类目数写在表下说明里）
_YEAR_LONG_TERM_TOP_N = 10

# 第 8 章超时清单（故障单，>6 小时）：全量清单随周期增长，正文只留 Top5/接单人/归纳，
# 完整清单放附录、正文给指路句（与重复清单同一形态）。
_OVERDUE_APPENDIX_SHORT = '超时工单清单'
_OVERDUE_APPENDIX_TITLE = f'附录　{_OVERDUE_APPENDIX_SHORT}'

# 全部超时单的逐单故障进展详情（体量大）：放附录、正文只留跳转链接（进展分析已上移正文）。
_OVERDUE_PROGRESS_SHORT = '超时故障单故障进展详情'
_OVERDUE_PROGRESS_TITLE = f'附录　{_OVERDUE_PROGRESS_SHORT}'

# 年度事件重点单（0–1 级）：正文展示前 N 单（级别 0 级优先、影响时长降序），完整列表进附录
_HIGH_LEVEL_HEAD = '重点单的处置过程（0–1 级）'
_HIGH_LEVEL_APPENDIX_ANCHOR = 'sec-high-level-appendix'
_HIGH_LEVEL_APPENDIX_TITLE = '附录　重点单（0–1 级）完整处置过程'
_HIGH_LEVEL_TOP_N = 10

# 月度专属术语：对应内容只在月报出现（节奏图 `monthly_only`），周报第 13 章不列
_MONTHLY_ONLY_TERMS = frozenset({'周内节奏'})

# 年度术语覆盖：共享 TERM_GLOSSARY 的 '同比' 文案含「本期」，年度报告改用专属表述
# （只覆盖年度渲染，不动共享词表 → 周报/月报输出逐字不变）
_YEARLY_TERM_OVERRIDE = {'同比': '本年与去年（上一个完整自然年）对比。'}


def _clip(value, limit: int) -> str:
  text = '' if value is None else str(value)
  return text if len(text) <= limit else text[:limit] + '…'


def _e(value) -> str:
  """HTML 转义（None → 空串）。"""
  return _html.escape('' if value is None else str(value))


def _score_text(value) -> str:
  """分值显示：整数不带小数（100 / 85），其余保留一位（81.8）。"""
  num = float(value)
  return str(int(num)) if num.is_integer() else f'{num:.1f}'


def _md(value) -> str:
  """极简 markdown：`` `code` `` → `<code>`、`**strong**` → `<b>`。

  规格声明里的口径文字是按 markdown 写的（docs 与提示词都这么写），直接塞进 HTML 会把
  `**` 和反引号原样印到 PDF 上。**先转义再替换**，所以不会引入注入面。
  """
  text = _e(value)
  text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
  return re.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', text)


def _table_md(headers: list[str], rows: list[list]) -> str:
  """表格的「口径/说明」列走 `_md`（数据列仍走 `_e`，避免数据里的 * 被吃掉）。"""
  head = ''.join(f'<th>{_e(h)}</th>' for h in headers)
  body = ''.join('<tr>' + ''.join(f'<td>{_md(c)}</td>' for c in row) + '</tr>'
                 for row in rows)
  return f'<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


def _card(label: str, value: str, sub: str) -> str:
  return (f'<div class="kpi-card"><div class="kpi-label">{_e(label)}</div>'
          f'<div class="kpi-value">{_e(value)}</div>'
          f'<div class="kpi-sub">{_e(sub)}</div></div>')


def _table(headers: list[str], rows: list[list], nowrap_from: int | None = None,
           nowrap_cols: tuple[int, ...] = (), col_widths: list[str] | None = None,
           table_style: str = '') -> str:
  """`nowrap_from=N` 时第 N 列起的单元格不折行（口径列很长时数值列会被挤成「1.9 小/时」）；
  `nowrap_cols` 指定**单列**（后缀式覆盖不到首列 —— 全国逐单表前置的「园区」列曾被挤成一字一行）。

  `col_widths`（列宽百分比列表）+ `table_style` 用于**列多且各列都长**的表：自动布局会把
  剩余列挤成一字一行，此时显式给定列宽（通常配 `table-layout:fixed`）让每列都有像样的宽度。
  默认 `None` / 空 → 其余表格输出**逐字不变**（e2e 快照只为调用了它的表变化）。
  """
  def _cell(idx: int, value) -> str:
    nw = (nowrap_from is not None and idx >= nowrap_from) or idx in nowrap_cols
    cls = ' class="nw"' if nw else ''
    # 单元格传列表/元组 → 多行显示（各元素折成一行，用 <br> 分隔），用于编号+名称叠放省横向空间
    if isinstance(value, (list, tuple)):
      inner = '<br>'.join(_e(v) for v in value)
    else:
      inner = _e(value)
    return f'<td{cls}>{inner}</td>'

  head = ''.join(f'<th>{_e(h)}</th>' for h in headers)
  body = ''.join('<tr>' + ''.join(_cell(i, c) for i, c in enumerate(row)) + '</tr>'
                 for row in rows)
  colgroup = ('<colgroup>' + ''.join(f'<col style="width:{w}">' for w in col_widths)
              + '</colgroup>') if col_widths else ''
  style = f' style="{_e(table_style)}"' if table_style else ''
  return f'<table{style}>{colgroup}<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


_PAIR_CHUNK = 8   # 单张横排表最多 8 个类别列，超出分段，避免 A4 横向溢出


def _pair_table(label_head: str, value_head: str, rows: list[list]) -> str:
  """两列「标签 + 计数」表改横排：类别做表头、计数做一行（省竖向空间、便于扫读）。

  调用方已保证 rows 非空；类别多于 `_PAIR_CHUNK` 时拆成多张横表（如 Top10 → 8 + 2）。
  """
  out = []
  for i in range(0, len(rows), _PAIR_CHUNK):
    part = rows[i:i + _PAIR_CHUNK]
    head = [label_head] + [r[0] for r in part]
    body = [[value_head] + [r[1] for r in part]]
    out.append(_table(head, body))
  return ''.join(out)


def _summary(items) -> str:
  """章末「本章要点」——**数据（图/表）在前、说明在后**（用户要求：先图再说明）。
  带一个小标签，否则跟在表格后面会分不清是表的一部分还是章级结论。
  """
  body = _bullets(items)
  return f'<p class="sum-head">本章要点</p>{body}' if body else ''


def _bullets(items, cls: str = '') -> str:
  """分点列表（解读文字一律分点，不堆整段）。"""
  items = [x for x in (items or []) if str(x).strip()]
  if not items:
    return ''
  return ('<ul class="%s">' % cls if cls else '<ul>') + ''.join(
    f'<li>{_md(x)}</li>' for x in items) + '</ul>'


def _chart(fig_no: int, chart, existing: set[str], notes=(), title: str = '') -> str:
  """图：**标题在图上方**（深蓝加粗居中），图内不画标题；**紧接着放这张图自己的说明**。

  为什么说明必须就近放：原先每章把三张图排完、解读统一放章末，于是前两张图周围一片空白
  （跨页后更明显）—— 用户实测反馈「前两个图既没说明也没文字」。图号保留，正文要能引用。

  `title` 非空时覆盖 `chart.title`（周报改用详情口径沿用的同一张图，见 `Chart.weekly_title`）。
  """
  title = title or chart.title
  if chart.file not in existing:
    return f'<p class="note">图 {fig_no}（{_e(title)}）本次无可用数据，未生成。</p>'
  style = f' style="max-width:{_e(chart.width)}"' if chart.width else ''
  return (f'<div class="figblock"><div class="figure">图 {fig_no}　{_e(title)}</div>'
          f'<img src="charts/{_e(chart.file)}.png"{style}/></div>'
          + _bullets(notes, 'chart-notes'))


def _impact_level(ctx: '_Ctx') -> dict | None:
  """周报可用「级别 × 影响时长」矩阵时返回它，否则 None（月报/详情不足 → 走验收口径）。

  判据在 `facts.impact_level`（render 标题/表格、facts 事实、narrate 图表标题共用同一个），
  避免出现"标题写影响时长、表里却是验收时长"。详情在 `run_compute` 之后才取到，
  所以图由 `draw_level_duration` 二次绘制覆盖，统计阶段画不了。
  """
  return impact_level(ctx.stats, ctx.details)


def _sec(narr: dict, section_no: int) -> dict:
  """取某一章的解读（形如 {要点: [...], 图说明: {图键: [...]}}）；没有则空 dict。"""
  return ((narr or {}).get('章节') or {}).get(str(section_no)) or {}


def _narr_missing(narr: dict) -> str:
  if narr and (narr.get('章节') or narr.get('执行摘要')):
    return ''
  return ('<p class="note">（本轮解读文字未能生成——报告的数字、图表与结论口径均不受影响，'
          '由上一步确定性统计直接产出。）</p>')


class _Ctx:
  """每章渲染器共用的上下文：把「取解读 / 取图 / 拼表」等收在一处。

  这样渲染器可以写成模块级 `(ctx, no) -> str` 并放进**角色注册表** —— 「加一类报告」
  只需在 spec 里声明角色，渲染代码不动（定角色而非定章号）。
  """

  __slots__ = ('stats', 'details', 'narr', 'spec', 'existing', 'fig_no', 'appendix')

  def __init__(self, stats, details, narr, spec, existing, fig_no):
    self.stats, self.details, self.narr = stats, details, narr
    self.spec, self.existing, self.fig_no = spec, existing, fig_no
    # 附录内容：`(锚点, 标题, HTML)`。章节渲染器只负责登记，排到最后一章之后由
    # build_html 统一收尾；顺序即登记顺序（第 7 章 → 第 10 章）。
    self.appendix: list[tuple[str, str, str]] = []

  def sec(self, no: int) -> dict:
    return _sec(self.narr, no)

  def pts(self, no: int) -> list:
    return self.sec(no).get('要点') or []

  def chart(self, no: int, key: str) -> str:
    # 兜底：spec.charts 里没有这个键就跳过。踩过 —— 从 spec 里删图时忘了删渲染层的调用，
    # 直接 KeyError 让**整份报告失败**（2026-10-15）。spec 与渲染层是两处独立编辑的，值得这一行。
    if key not in self.fig_no or self.stats.get('charts_suppressed'):
      return ''
    chart = next(c for c in self.spec.charts if c.key == key)
    required = getattr(chart, 'requires_key', '')
    if required and not self.stats.get(required):
      return ''          # 本章维度不存在（如全国报告没有部门维度）：不出图，也不留占位
    period = (self.stats.get('window') or {}).get('period')
    if getattr(chart, 'monthly_only', False) and period != 'monthly':
      return ''          # 周报没有这张图的数据：不出图，也不留"未生成"占位
    # 周报改用详情口径时换标题（只有数据确实来自该口径才换，见 `_impact_level`）
    weekly_title = getattr(chart, 'weekly_title', '')
    title = weekly_title if (weekly_title and _impact_level(self)) else ''
    return _chart(self.fig_no[key], chart, self.existing,
                  (self.sec(no).get('图说明') or {}).get(key) or [], title=title)

  def charts(self, no: int) -> str:
    """本章的全部图，**按 spec.charts 的声明顺序** —— 不再在渲染层写死图键。"""
    return ''.join(self.chart(no, c.key) for c in self.spec.charts if c.section == no)

  def end(self, no: int) -> str:
    return _summary(self.pts(no))


# ==================== 章节渲染器（按 spec.roles 分派） ====================
# 角色相同的章两类工单**共用同一份实现**；差异（标签 / 行 / 列）全部来自 spec 声明。
# 固定角色 summary/kpi/action/notes 也在此注册，`build_html` 只按 roles 依次调用。

def _r_summary(ctx: _Ctx, no: int) -> str:
  points = (ctx.narr or {}).get('执行摘要') or []
  out = ('<ul>' + ''.join(f'<li>{_e(p)}</li>' for p in points) + '</ul>') if points else ''
  return out + _narr_missing(ctx.narr)


def _r_kpi(ctx: _Ctx, no: int) -> str:
  kpi = ctx.stats.get('kpi', {})
  # 周报的「超 30 天未关闭」实际是「超 3 天未关闭」：标签由 compute 按周期声明，月报无覆盖
  labels = ctx.stats.get('kpi_labels') or {}
  out = ('<div class="kpi-grid">'
         + ''.join(_card(labels.get(k.key, k.label), kpi[k.key]['value'],
                         kpi[k.key]['sub'])
                   for k in ctx.spec.kpi if k.key in kpi)
         + '</div>')
  if 'notice_tickets' in kpi:
    # 两个「数量」口径不同：本卡按工单号去重、数的是本周报文里出现过的单；
    # 「变更总量」走工单侧、按计划实施窗口归属且一单一行（跨窗口的单一算在归属那一侧）。
    out += _yt(ctx, '<p class="note">「通报涉及变更单」按工单号去重，统计的是本期变更通知报文中'
            '出现过的实际变更单数；「变更总量」取自变更工单、按计划实施窗口归属统计期，'
            '一单一计。二者口径不同，数值不必相等。</p>')
  if ctx.stats.get('charts_suppressed'):
    # 样本过少时不出图：一张只有 1~2 个柱子的图读不出分布，还会给出 0.0/0.2 这类无意义刻度
    out += _yt(ctx, f'<p class="note">本期仅 {ctx.stats.get("total", 0)} 条工单，样本过少，'
            '图表不足以呈现分布，相关章节已省略图示，直接以表格列出明细。</p>')
    return out
  # 关键指标综合评分（仅声明了 scorecard 的报告）：雷达图 + 分值表，确定性产出、无 LLM
  sc = ctx.stats.get('scorecard') or {}
  rows = sc.get('rows') or []
  if rows:
    out += ctx.charts(no)
    body = []
    for row in rows:
      cur_val, prev_val = float(row['本期']), float(row['上一期'])
      delta = cur_val - prev_val
      delta_text = ('持平' if abs(delta) < 1e-9
                    else ('+' if delta > 0 else '') + _score_text(delta))
      body.append([row['维度'], _score_text(cur_val), _score_text(prev_val),
                   delta_text])
    out += _table(('评分维度', '本年', '去年', '同比变化') if _is_yearly_report(ctx)
                  else ('评分维度', '本期', '上一期', '变化'), body)
    meanings = [(r.get('维度', ''), r.get('含义', '')) for r in rows
                if r.get('含义')]
    if meanings:
      out += ('<div class="dim-meanings"><p class="note"><b>评分维度含义</b></p><ul>'
              + ''.join(f'<li><b>{_e(d)}</b>：{_e(m)}</li>' for d, m in meanings)
              + '</ul></div>')
    if getattr(ctx.spec, 'notes_appendix', False):
      out += ('<p class="note">每项 0–100 分，越高越好；'
              '评分规则见附录「原始数据口径与补充说明」。</p>')
    else:
      out += ('<p class="note">每项 0–100 分，越高越好；'
              f'评分规则见第 {len(ctx.spec.sections)} 章「数据说明」。</p>')
  return out


def _r_month_rhythm(ctx: _Ctx, no: int) -> str:
  """月报专属：月内节奏（周表 + 节奏图 + 工作日/周末 + 星期分布）+ 环比变化 TOP。

  周报 `stats` 没有 `rhythm`/`mom_top` 两个键，直接返回空串 —— 周报章节逐字不变。
  """
  rhythm = ctx.stats.get('rhythm') or {}
  if not rhythm:
    return ''
  out = ('<p class="note"><b>月内节奏</b>：按自然周（周一为界）分组；首末周天数可能不足 '
         '7 天，比较各周请看<b>日均</b>，不要直接比单量。</p>')
  weeks = rhythm.get('weeks') or []
  out += _table(['周次', '区间', '天数', '单量', '日均', '工作日日均', '周末日均'],
                [[w['label'], f'{w["start"][5:]}~{w["end"][5:]}', w['days'], w['count'],
                  _trim0(w['avg']), _trim0(w['work_avg']), _trim0(w['rest_avg'])]
                 for w in weeks])
  out += ctx.chart(no, 'month_rhythm')
  split = rhythm.get('split') or []
  if split:
    out += '<p class="note"><b>工作日与周末</b></p>'
    out += _table(['口径', '天数', '单量', '日均'],
                  [[b['label'], b['days'], b['count'], _trim0(b['avg'])] for b in split])
  dow = rhythm.get('dow') or []
  if dow:
    out += '<p class="note"><b>星期分布</b></p>'
    out += _table(['星期', '单量'], [[d['label'], d['count']] for d in dow])
  mom = ctx.stats.get('mom_top') or []
  if mom:
    out += '<p class="note"><b>环比变化 TOP</b>（按变化量绝对值取前 5，各维度分别取行后混排）</p>'
    out += _table(['维度', '项目', '本期', '上一期', '增减', '占比变化'],
                  [[r['维度'], r['项目'], r['本期'], r['上一期'], _delta_text(r['增减']),
                    (_pct_text(r['占比变化'], signed=True).replace('%', ' 个百分点')
                     if r.get('占比变化') is not None else '—')] for r in mom])
  return out


def _r_trend(ctx: _Ctx, no: int) -> str:
  t = ctx.stats['trend']
  unit = getattr(ctx.spec, 'count_unit', '起')
  # 只取趋势图：月报的节奏图排在自己的表附近（`_r_month_rhythm`），不能一并提前渲染
  out = ctx.chart(no, 'trend')
  prev_days = t.get('prev_days') or []
  inflight = t.get('inflight') or []          # 合并版专用：当天变更统计涉及的不同变更工单数
  headers = [_yt(ctx, h) for h in ('日期', '本期工单量', '上一期同日')]
  if inflight:
    headers.append('当日进行中')
  rows = []
  for i, (lab, cur) in enumerate(zip(t['labels'], t['cur'])):
    # 月报 31 天 vs 上期 30 天：末位没有对位日期 → 「—」而不是 0（0 会被读成"上期当天零单"）
    none = prev_days and i < len(prev_days) and not prev_days[i]
    prev = '—' if none else (t['prev'][i] if i < len(t['prev']) else '—')
    row = [lab, cur, prev]
    if inflight:
      row.append(inflight[i] if i < len(inflight) else '—')
    rows.append(row)
  out += _table(headers, rows)
  if inflight:
    out += _yt(ctx, '<p class="note">「当日进行中」＝该自然日「变更统计」的变更条数，与变更统计页'
            '同日总数一致（同一取数口径）；与「本期工单量」（按计划开始日新开的单）口径不同。</p>')
  total, prev_total, mom = ctx.stats['total'], ctx.stats['prev_total'], ctx.stats['mom']
  out += _yt(ctx, f'<p>本周期共 <b>{total}</b> {_e(unit)}，上一期 <b>{prev_total}</b> {_e(unit)}，')
  if int(mom['delta'] or 0) == 0:
    out += _yt(ctx, '环比持平')
  else:
    out += _yt(ctx, f'环比 <b>{_delta_text(mom["delta"])}</b> {_e(unit)}')
    if mom['pct'] is not None:
      out += f'（{_pct_text(mom["pct"], signed=True)}）'
  cur_vals = [int(v) for v in (t.get('cur') or [])]
  if cur_vals and len(set(cur_vals)) == 1:
    # 全平序列（周报常见）：峰谷是同一批日期，写出来只会自相矛盾
    out += f'。每日均为 {cur_vals[0]} {_e(unit)}（共 {len(cur_vals)} 天）。</p>'
  else:
    out += f'。峰值出现在 {_e(t["peak_day"])}（{t["peak_n"]} {_e(unit)}），' \
           f'低谷 {_e(t["low_day"])}（{t["low_n"]} {_e(unit)}）。</p>'
  return out + _r_month_rhythm(ctx, no) + ctx.end(no)


def _month_text(label) -> str:
  """'01' → '1 月'；非纯数字原样返回。"""
  text = str(label)
  return f'{int(text)} 月' if text.isdigit() else text


def _pp_text(value) -> str:
  """百分点差值：带符号一位小数（None → —）。"""
  return '—' if value is None else _pct_text(value, signed=True).rstrip('%')


def _dim_order(md: dict) -> list[str]:
  dims = md.get('dims') or {}
  primary = md.get('primary')
  return ([primary] if primary and primary in dims else []) + [
    k for k in dims if k != primary]


def _r_mom_decomp(ctx: _Ctx, no: int) -> str:
  """月报专属：环比变化归因（总量变化 → 各维度逐项贡献）。"""
  md = ctx.stats.get('mom_decomp') or {}
  dims = md.get('dims') or {}
  if not dims:
    return ''
  unit = _e(getattr(ctx.spec, 'count_unit', '起'))
  cur, prev = int(md.get('cur_total') or 0), int(md.get('prev_total') or 0)
  delta = int(md.get('delta') or 0)
  out = ctx.charts(no)
  out += f'<p>本月 <b>{cur}</b> {unit}，上月 <b>{prev}</b> {unit}，'
  out += ('环比持平' if delta == 0
          else f'环比 <b>{_delta_text(delta)}</b> {unit}')
  out += ('。贡献占比＝该项增减 ÷ 总变化量绝对值（正号为增量贡献、负号为减量贡献）。</p>')
  for dim in _dim_order(md):
    rows = dims.get(dim) or []
    if not rows:
      continue
    out += f'<h3>{_e(dim)}</h3>'
    out += _table(
        ['项目', '本期', '上一期', '增减', '贡献占比'],
        [[r['项目'], r['本期'], r['上一期'], _delta_text(r['增减']),
          _pct_text(r.get('贡献占比'), signed=True)] for r in rows],
        nowrap_from=1)
  return out + ctx.end(no)


def _mix_shift_block(ctx: _Ctx, dim: str) -> str:
  """单个维度（等级/园区/专业）的占比迁移表；无数据返回空串。"""
  rows = ((ctx.stats.get('mix_shift') or {}).get('dims') or {}).get(dim) or []
  if not rows:
    return ''
  yearly = _is_yearly_report(ctx)
  cur_w, prev_w = ('本年', '去年') if yearly else ('本期', '上一期')
  out = f'<h3>{_e(dim)}结构占比变化（{cur_w} vs {prev_w}）</h3>'
  body = []
  for r in rows:
    body.append([
        r['项目'], r['本期'],
        '—' if r.get('上期') is None else r['上期'],
        _pct_text(r.get('本期占比')), _pct_text(r.get('上期占比')),
        _pp_text(r.get('占比变化')),
        '—' if r.get('增减') is None else _delta_text(r['增减'])])
  out += _table(['项目', cur_w, prev_w, f'{cur_w}占比', f'{prev_w}占比',
                 '占比变化（百分点）', '增减'], body, nowrap_from=1)
  return out


def _mix_shift_note(ctx: _Ctx) -> str:
  yearly = _is_yearly_report(ctx)
  cur_w, prev_w = ('本年', '去年') if yearly else ('本期', '上一期')
  return (f'<p class="note">占比变化＝{cur_w}占比 − {prev_w}占比（百分点）；'
          f'{prev_w}无数据时不给差值。</p>')


def _r_mix_shift(ctx: _Ctx, no: int) -> str:
  """结构占比迁移：月报（vs 上月）/ 年度（vs 去年）。"""
  ms = ctx.stats.get('mix_shift') or {}
  dims = ms.get('dims') or {}
  if not dims:
    return ''
  out = ctx.charts(no)
  for dim in dims:
    out += _mix_shift_block(ctx, dim)
  out += _mix_shift_note(ctx)
  return out + ctx.end(no)


def _r_week_trend(ctx: _Ctx, no: int) -> str:
  """月报专属：月内自然周单量与各周关键率值（+ 周率值图/累计进度图）。"""
  wm = ctx.stats.get('week_metrics') or {}
  s = wm.get('series') or {}
  rates = wm.get('rates') or {}
  if not s and not any(rates.values()):
    return ''
  out = ctx.charts(no)
  labels = [str(x) for x in (s.get('labels') or [])]
  ranges = s.get('ranges') or []
  days = s.get('days') or []
  counts = s.get('counts') or []
  avgs = s.get('avg') or []
  if labels:
    out += '<h3>月内自然周单量</h3>'
    out += _table(
        ['周次', '日期区间', '天数', '单量', '日均'],
        [[labels[i], ranges[i] if i < len(ranges) else '',
          days[i] if i < len(days) else '', counts[i] if i < len(counts) else 0,
          _trim0(avgs[i]) if i < len(avgs) else '—'] for i in range(len(labels))],
        nowrap_from=2)
    last_days = days[-1] if days else 0
    if 0 < last_days < 7:
      out += (f'<p class="note">按自然周（从当月 1 日起每 7 天一桶）；末周仅 {last_days} 天'
              f'（不足 7 天），比较各周请看<b>日均</b>，不要直接比单量；'
              f'全月共 {s.get("total_days", "")} 天。</p>')
    else:
      out += (f'<p class="note">按自然周（从当月 1 日起每 7 天一桶）；'
              f'全月共 {s.get("total_days", "")} 天。</p>')
  names = [k for k in rates if rates.get(k)]
  if names and labels:
    out += '<h3>各周关键率值</h3>'
    body = []
    for i, lab in enumerate(labels):
      row = [lab]
      for name in names:
        vals = rates.get(name) or []
        row.append(_pct_text(vals[i] if i < len(vals) else None))
      body.append(row)
    out += _table(['周次'] + names, body, nowrap_from=1)
    out += ('<p class="note">每个比率的分母是当周对应有效单量（不是整月总量），各周比率不可相加；'
            '重复率先按整月聚类出重复簇，再算每周单里属于这些簇的占比。</p>')
  return out + ctx.end(no)


def _mon_label(label) -> str:
  """'12月' → '12 月'（图注里的月份写法带空格）。"""
  text = str(label)
  return f'{text[:-1]} 月' if text.endswith('月') else text


def _month_chart_captions(ctx: _Ctx, ms: dict, labels: list) -> dict:
  """年度事件报告：趋势图 / 指标图下方的确定性图注（无 LLM）。"""
  out = {'trend': '', 'rates': ''}
  win = ctx.stats.get('window') or {}
  year = str((win.get('cur') or [''])[0])[:4]
  n_trend = ctx.fig_no.get('month_trend')
  if n_trend and not ctx.stats.get('charts_suppressed'):
    kp = _month_key_points(ms)
    parts = []
    if kp['peak']:
      peaks = '、'.join(_mon_label(labels[i]) for i in kp['peak'] if i < len(labels))
      if peaks:
        parts.append(f'{peaks}为本年峰值')
    declines = [i for i in kp['declines'] if i < len(labels)]
    if len(declines) == 1:
      parts.append(f'{_mon_label(labels[declines[0]])}为全年唯一同比回落月份')
    elif declines:
      joined = '、'.join(_mon_label(labels[i]) for i in declines)
      parts.append(f'{joined}同比下降')
    else:
      parts.append('本年无同比下降月份')
    text = f'图 {n_trend} 各月工单单量走势，统计周期 {year}.1–12；蓝色为本年，灰色为去年'
    if parts:
      text += '；' + '，'.join(parts)
    out['trend'] = f'<p class="note">{_e(text)}。</p>'
  n_rates = ctx.fig_no.get('month_rates')
  rates = ms.get('rates') or {}
  if n_rates and not ctx.stats.get('charts_suppressed'):
    segs = []
    for name, vals in rates.items():
      pts = [(i, v) for i, v in enumerate(vals or [])
             if v is not None and i < len(labels)]
      if len(pts) < 2:
        continue
      hi = max(v for _, v in pts)
      lo = min(v for _, v in pts)
      if hi == lo:
        segs.append(f'{name}各月持平（{_pct_text(hi)}）')
        continue
      hi_i = next(i for i, v in pts if v == hi)
      lo_i = next(i for i, v in pts if v == lo)
      segs.append(f'{name}最高 {_mon_label(labels[hi_i])}（{_pct_text(hi)}）、'
                  f'最低 {_mon_label(labels[lo_i])}（{_pct_text(lo)}）')
    if segs:
      text = (f'图 {n_rates} 各月关键率值。不同颜色为各率值，背景分块为 Q1–Q4；'
              + '；'.join(segs))
      out['rates'] = f'<p class="note">{_e(text)}。</p>'
  return out


def _r_month_trend(ctx: _Ctx, no: int) -> str:
  """年度专属：全年同比 + 12 月单量/各月关键率值 + 峰谷月 + 季度汇总表。"""
  ms = ctx.stats.get('month_series') or {}
  labels = [str(x) for x in (ms.get('labels') or [])]
  if not labels:
    return ''
  unit = _e(getattr(ctx.spec, 'count_unit', '起'))
  cur = [int(v or 0) for v in (ms.get('cur') or [])]
  prev = [int(v or 0) for v in (ms.get('prev') or [])]
  cur_total = int(ms.get('cur_total') or sum(cur))
  prev_total = int(ms.get('prev_total') or sum(prev))
  has_prev = prev_total > 0
  is_yearly_event = _is_yearly_report(ctx) and ctx.spec.ticket == 'event'
  caps: dict = {}
  if is_yearly_event:
    caps = _month_chart_captions(ctx, ms, labels)
    out = ctx.chart(no, 'month_trend') + caps['trend']
  else:
    out = ctx.charts(no)
  out += f'<p>本年共 <b>{cur_total}</b> {unit}'
  if has_prev:
    delta = cur_total - prev_total
    out += f'，去年 <b>{prev_total}</b> {unit}，'
    out += ('同比持平' if delta == 0
            else f'同比 <b>{_delta_text(delta)}</b> {unit}'
                 f'（{_pct_text(delta / prev_total * 100, signed=True)}）')
  else:
    out += '（去年无数据）'
  out += '。</p>'
  headers = ['月份', '本年'] + (['去年', '增减'] if has_prev else [])
  rows = []
  for i, lab in enumerate(labels):
    c = cur[i] if i < len(cur) else 0
    row = [_month_text(lab), c]
    if has_prev:
      p = prev[i] if i < len(prev) else 0
      row += [p, _delta_text(c - p)]
    rows.append(row)
  out += '<h3>月度单量</h3>'
  out += _table(headers, rows, nowrap_from=1)
  peaks = ms.get('peaks') or []
  troughs = ms.get('troughs') or []
  zeros = [str(z) for z in (ms.get('zero_months') or [])]
  notes = []
  if peaks:
    notes.append('本年峰值月：' + '、'.join(
      f'{_month_text(p["label"])}（{p["count"]} {unit}）' for p in peaks))
  if troughs:
    notes.append('本年低谷月：' + '、'.join(
      f'{_month_text(t["label"])}（{t["count"]} {unit}）' for t in troughs))
  if zeros:
    notes.append(f'本年无单月份：{"、".join(_month_text(z) for z in zeros)}')
  if notes:
    out += '<p class="note">' + '；'.join(notes) + '。</p>'
  if is_yearly_event:
    out += ctx.chart(no, 'month_rates') + caps['rates']
  rates = ms.get('rates') or {}
  names = [k for k in rates if any(v is not None for v in (rates.get(k) or []))]
  if names:
    out += '<h3>各月关键率值</h3>'
    body = []
    for i, lab in enumerate(labels):
      row = [_month_text(lab)]
      for name in names:
        vals = rates.get(name) or []
        row.append(_pct_text(vals[i] if i < len(vals) else None))
      body.append(row)
    out += _table(['月份'] + names, body, nowrap_from=1)
    note = ('<p class="note">各月比率的分母是当月对应有效单量（不是全年总量），各月不可相加；')
    if '重复率' in names:
      note += '重复率先按整年聚类出重复簇，再算每月单里属于这些簇的占比；'
    out += note + '。</p>'
  qs = ctx.stats.get('quarter_series') or {}
  q_labels = [str(x) for x in (qs.get('labels') or [])]
  if q_labels:
    qc = [int(v or 0) for v in (qs.get('cur') or [])]
    qp = [int(v or 0) for v in (qs.get('prev') or [])]
    q_has_prev = int(qs.get('prev_total') or 0) > 0
    q_headers = ['季度', '本年'] + (['去年', '增减'] if q_has_prev else [])
    q_rows = []
    for i, lab in enumerate(q_labels):
      c = qc[i] if i < len(qc) else 0
      row = [lab, c]
      if q_has_prev:
        p = qp[i] if i < len(qp) else 0
        row += [p, _delta_text(c - p)]
      q_rows.append(row)
    out += '<h3>季度汇总</h3>'
    out += _table(q_headers, q_rows, nowrap_from=1)
    out += '<p class="note">季度为各月单量合计，不单独出图。</p>'
  return out + ctx.end(no)


def _level_dist_table(ctx: _Ctx) -> str:
  return _table([ctx.spec.level_label, '工单量', '占比'],
                [[r['label'], r['count'], f'{r["pct"]}%'] for r in ctx.stats['level']])


def _level_impact_note(ctx: _Ctx) -> str:
  """级别 × 影响时长的口径说明（周报·详情口径）；不适用时返回空串。"""
  if not _impact_level(ctx):
    return ''
  # 章号按 roles 算：插章/并章后「第 N 章」写死必错（事件并掉专业章后时长章前移一位）
  dur_no = ctx.spec.roles.index('duration') + 1 if 'duration' in ctx.spec.roles else None
  where = f'第 {dur_no} 章的' if dur_no else '「处理时效」章里的'
  return ('<p class="note">级别数字越小等级越高（0 级最高），「级别 × 影响时长构成」图为'
          f'各级的影响时长档位构成。影响时长取自工单详情，与{where}验收时长是两个口径，'
          '不能互相换算。</p>')


def _level_duration_table(ctx: _Ctx, heading: str = '<h2>级别 × 验收时长</h2>',
                          show_counts: bool = True) -> str:
  """级别 × 验收时长分位表；影响时长口径或无数据时返回空串。

  `show_counts=False` 时去掉「单数/占比」两列（年度结构章：单数与占比已在
  结构占比表与级别环形图里，避免重复）；默认 True，周/月报输出逐字不变。
  """
  if _impact_level(ctx):
    return ''
  rows = (ctx.stats.get('level_duration') or {}).get('by_level') or []
  if not rows:
    return ''
  out = heading
  out += ('<p class="note">级别数字越小等级越高（0 级最高）。表内是各级的验收时长分位与'
          '验收超时率，用于看高等级单是否处置更慢；时长档位构成见上图。</p>')
  if show_counts:
    out += _table([ctx.spec.level_label, '单数', '占比', 'P50', 'P90', '超时单数', '超时率'],
                  [[r['级别'], r['单数'], f'{r["占比"]}%',
                    _human_minutes(r['P50分钟']), _human_minutes(r['P90分钟']),
                    r['超时单数'],
                    f'{r["超时率"]}%' if r['超时率'] is not None else '—']
                   for r in rows])
  else:
    out += _table([ctx.spec.level_label, 'P50', 'P90', '超时单数', '超时率'],
                  [[r['级别'],
                    _human_minutes(r['P50分钟']), _human_minutes(r['P90分钟']),
                    r['超时单数'],
                    f'{r["超时率"]}%' if r['超时率'] is not None else '—']
                   for r in rows])
  return out


def _r_level(ctx: _Ctx, no: int) -> str:
  out = ctx.charts(no)
  out += _level_dist_table(ctx)
  # 级别 × 影响时长（周报·详情口径）：用户 2026-10-28 明确要求联合分析看**业务影响时长**，
  # 不是验收时长。只陈述数据，不下"处置能力好/差"的结论（等级判据不由平台硬写）。
  # 2026-10-29 用户要求**删掉各级 P50/P90/最长表**：档位构成在图上已能读出，分位表重复且
  # 挡在章末要点之前；只留一句读图与口径说明。分位数据仍下发给解读层（`facts.impact_level`）。
  note = _level_impact_note(ctx)
  if note:
    return out + note + ctx.end(no)
  # 月报（只取代表单详情）回退验收口径：单看级别分布看不出"高等级单是否处置更慢"，
  # 联合表按级别给分位与超时率。
  out += _level_duration_table(ctx)
  return out + ctx.end(no)


def _r_park(ctx: _Ctx, no: int) -> str:
  # 单园区预设的列表**不带 `companyName`** → 无跨园区数据；别再摆空表和"未生成"占位。
  # 变更单改用**部门维度补位**（`dept` 键只在单园区写入），其余四类仍是空态说明。
  # 专业表在单园区同样要有（专业构成不依赖跨园区对比）。
  if not ctx.stats.get('park'):
    changed = bool(ctx.stats.get('dept'))
    out = ctx.charts(no) if changed else ''
    if not changed:
      out += '<p class="note">本次统计范围为单个园区，无跨园区对比数据。</p>'
    out += _dept_compare_block(ctx)
    return out + _park_specialty_block(ctx) + ctx.end(no)
  out = ctx.charts(no)
  out += _park_table_block(ctx)
  return out + _park_specialty_block(ctx) + ctx.end(no)


def _park_table_block(ctx: _Ctx) -> str:
  rows = []
  for p in ctx.stats.get('park') or []:
    delta = p['count'] - p['prev']
    pct = ('持平' if not delta else
           _pct_text(delta / p['prev'] * 100, signed=True) if p['prev'] else '—')
    rows.append([p['name'], p['count'], p['prev'], _delta_text(delta), pct, f'{p["pct"]}%'])
  if not rows:
    return ''
  return _table([_yt(ctx, h) for h in ('园区', '本期', '上一期', '环比', '环比幅度', '占比')], rows)


def _dept_compare_block(ctx: _Ctx) -> str:
  """单园区报告第 5 章的部门横比表（全国级没有 `dept` 键 → 返回空串，章内逐字不变）。"""
  rows = ((ctx.stats.get('dept') or {}).get('rows') or [])[:DEPT_TABLE_LIMIT]
  if not rows:
    return ''
  # 只留结构（单量/环比）与两类时效：紧急占比在第 7 章、按时率在第 9 章、驳回率在第 8 章异常表
  body = [[r['name'], r['count'], r['prev'], _delta_text(r['delta']), f'{r["pct"]}%',
           _human_minutes(r.get('approve_p50')), _human_minutes(r.get('exec_p50'))]
          for r in rows]
  return ('<p class="sum-head">部门效率对比</p>'
          + _table([_yt(ctx, h) for h in
                    ('部门', '本期', '上一期', '环比', '占比', '审批 P50', '实施 P50')], body)
          + f'<p class="note">部门取自变更单的「变更机房」字段（按工单量降序，'
            f'最多 {DEPT_TABLE_LIMIT} 行）；P50 样本少于 3 单时显示「—」。</p>')


def _park_specialty_block(ctx: _Ctx) -> str:
  """园区章追加的「各专业总量」（事件单并章用，2026-10-29）。

  表就是同章「各园区 × 专业构成」堆叠图的列合计，不再单独成章；`park_specialty_table`
  为假（故障/变更/问题/阈值）或没有专业数据时返回空串，那些报告的第 5 章逐字不变。
  """
  if not getattr(ctx.spec, 'park_specialty_table', False) or not ctx.stats.get('specialty'):
    return ''
  return '<p class="sum-head">各专业总量</p>' + _specialty_table(ctx)


def _specialty_table(ctx: _Ctx) -> str:
  return _table([_yt(ctx, h) for h in ('专业', '本期', '上一期', '占比')],
                [[r['label'], r['count'], r['prev'] if r.get('prev') is not None else '—',
                  f'{r["pct"]}%'] for r in ctx.stats['specialty']])


def _r_specialty(ctx: _Ctx, no: int) -> str:
  # 变更单仍用这个角色（园区章不并专业）。事件单 2026-10-29 起把专业并入园区章
  # （`_r_park` 的 `_park_specialty_block`），不再走这里。
  return ctx.charts(no) + _specialty_table(ctx) + ctx.end(no)


def _r_equipment_specialty(ctx: _Ctx, no: int) -> str:
  """专业 + **设备类型**分布（故障单专属）：专业表之后补一张设备类型 Top10 表。

  设备类型是故障单最有治理价值的维度（直接指向"哪类设备在坏"），其帕累托图由 spec.charts
  声明在本章（`equipment_pareto`），随 `ctx.charts` 一起出。
  """
  out = ctx.charts(no) + _specialty_table(ctx)
  eq = (ctx.stats.get('equipment') or {}).get('rows') or []
  if eq:
    out += _table(['设备类型', '单量', '占比'],
                  [[r['name'], r['count'], f'{r["pct"]}%'] for r in eq[:10]])
  return out + ctx.end(no)


def _r_equipment(ctx: _Ctx, no: int) -> str:
  """故障单专属：专业构成 + **设备类型分布**（帕累托 + 频次×时长散点）。

  设备类型是故障单最有治理价值的维度（事件单没有），故专业表之后是设备类型图与 Top 表。
  """
  out = _specialty_table(ctx)
  out += ctx.charts(no)          # 04 帕累托 + 05 散点
  eq = (ctx.stats.get('equipment') or {}).get('rows') or []
  if eq:
    out += _table(['设备类型', '单量', '占比'],
                  [[r['name'], r['count'], f'{r["pct"]}%'] for r in eq[:10]])
  return out + ctx.end(no)


def _r_dept(ctx: _Ctx, no: int) -> str:
  """故障单专属：**故障部门分布与处置时长**（发散条形图 + 部门表）—— 事件单没有的维度。

  表里带**本期 / 上期 P50**（处置时长）：只有两期都有 P50 才能判"恶化 / 改善"；
  单期有效样本少于 3 单显示「—」。**不截断**（用户口径：列出全部 ≥3 单的部门）。
  """
  block = ctx.stats.get('dept') or {}
  rows = block.get('rows') or []
  min_n = block.get('min_n', 3)
  rows = [r for r in rows
          if (r.get('count') or 0) >= min_n or (r.get('prev') or 0) >= min_n]
  out = ctx.charts(no)
  if rows:
    out += _table(
      [_yt(ctx, h) for h in
       ['部门', '本期单量', '上期单量', '环比增减', '本期 P50', '本期 P90', '上期 P50']],
      [[r['name'], r['count'], r.get('prev', 0), _delta_text(r['delta']),
        _human_minutes(r.get('p50')), _human_minutes(r.get('p90')),
        _human_minutes(r.get('prev_p50'))] for r in rows])
    out += _yt(ctx, '<p class="note">P50 / P90 为故障处理时长（故障发生→处理完成）；'
            '单期有效样本少于 3 单的时长显示「—」，上期无同期数据也显示「—」，'
            '此时不给趋势判断。</p>')
  return out + ctx.end(no)


def _duration_value(token: str, a: dict) -> str:
  """第 7 章某一行（token ∈ 闭集）→ 显示值。**单位换算只在这里做**，解读层不得自算。"""
  r = a.get('readable') or {}
  if token == 'valid':
    miss = (a.get('rows') or 0) - (a.get('valid') or 0)
    return f'{a["valid"]} / {a["rows"]} 单' + (f'（未回填 {miss} 单）' if miss > 0 else '')
  if token in ('p50', 'p90', 'p95'):
    # 只给可读时长（>60 分钟自动成小时）——同时印原始分钟会出现「1958.8 分钟」这种长数字
    return r.get(token) or _human_minutes(a.get(token))
  if token == 'mean_max':
    return (f'{r.get("mean") or _human_minutes(a.get("mean"))} / '
            f'{r.get("max") or _human_minutes(a.get("max"))}')
  if token == 'timeout':
    return f'{a["timeout_n"]} / {a["timeout_base"]} 单（{a["timeout_rate"]}%）'
  if token == 'over_6h':
    return f'{a["over_6h_n"]} / {a["rows"]} 单（{a["over_6h_rate"]}%）'
  return '—'


def _r_impact(ctx: _Ctx) -> str:
  """「影响时长（业务影响口径）」小节：只在 spec 声明了 `impact_fields` 时出现。

  与上面的验收时长是**两个口径**（详情 vs 列表），刻意分小节呈现，不做加减、不做换算。
  月报只取代表单详情 → 不给分布，只写一句指向周报。
  """
  if not getattr(ctx.spec, 'impact_fields', ()):
    return ''
  imp = (ctx.details or {}).get('impact') or {}
  if not imp:
    return ''
  period = (ctx.stats.get('window') or {}).get('period')
  if period != 'weekly':
    return _yt(ctx, f'<p class="note">影响时长需要逐单详情，'
                    f'{"年度" if period == "yearly" else "月报"}只取代表单详情，'
                    '故本期不做影响时长分布分析（见同期周报）。</p>')
  if not imp.get('available'):
    return _yt(ctx, f'<p class="note">{_e(imp.get("reason") or "影响时长数据不足")}，本期不做分布分析。</p>')
  out = '<h2>影响时长（业务影响口径）</h2>'
  out += _yt(ctx, f'<p class="note">影响时长取自工单详情的「影响时长」字段，衡量业务受影响的持续时间；'
          f'与上面的{_e(ctx.spec.duration_label)}是两个口径，不能互相换算。'
          f'本期详情 {imp["n"]} 单中 {imp["valid"]} 单有可解析的影响时长'
          + (f'，{imp["missing"]} 单未填。' if imp['missing'] else '。') + '</p>')
  hist = imp['hist']
  out += _table(['指标', '数值'],
                [['影响时长 P50 / P90', f'{imp["readable"]["p50"]} / {imp["readable"]["p90"]}'],
                 ['最长影响时长', imp['readable']['max']],
                 ['影响不足 1 小时的单', f'{imp["short_pct"]}%']])
  out += _table(['影响时长档', '单数'],
                [[label, n] for label, n in zip(hist['labels'], hist['counts'])])
  # 按级别的分位表已在第 4 章「级别 × 影响时长」给出，这里不再重复（同一维度两份没有新信息）
  return out


_OVERDUE_HEADERS = ['工单号', '故障名称', '设备类型', '部门', '级别', '发生时间', '处理时长']


def _handler_map(details: dict) -> dict[str, str]:
  """ticketNo → 受理人（仅详情取到且受理人非空的行），供超时单表补「受理人」列。"""
  out = {}
  for row in (details or {}).get('rows') or []:
    if row.get('error'):
      continue
    no = str(row.get('ticketNo') or '').strip()
    h = str((row.get('fields') or {}).get('受理人') or '').strip()
    if no and h:
      out[no] = h
  return out


def _overdue_table(rows: list[dict], handler_of: dict[str, str] | None = None,
                   with_company: bool = False) -> str:
  """超时单表（Top5 与附录全量共用列口径）。故障名称截断、工单号不折行。

  第 4 列是**部门**（`dc`），不是园区；`with_company=True`（全国口径）时在「部门」前补
  「公司」列（`companyName`）—— 单园区取数不带 `companyName`，故不带该列。
  传入 `handler_of` 时末尾补「受理人」列——超时单本身就靠人盯人处理，单张工单由谁承接
  是首要信息；没有详情时（`None`）不出该列，与旧口径一致。
  """
  headers = (_OVERDUE_HEADERS[:3] + (['公司'] if with_company else []) + _OVERDUE_HEADERS[3:]
             + (['受理人'] if handler_of is not None else []))
  body = [[r.get('ticketNo') or '—', _clip(r.get('projectName') or '—', 30),
           r.get('equipmentType') or '—']
          + ([r.get('company') or '—'] if with_company else [])
          + [r.get('dc') or '—', r.get('level') or '—',
             r.get('occurred') or '—', r.get('readable') or '—']
          + ([handler_of.get(str(r.get('ticketNo') or '').strip()) or '—']
             if handler_of is not None else [])
          for r in rows]
  if with_company:
    # 全国口径多出「公司」列、共 8~9 列，自动布局会把「公司」「设备类型」挤成一字一行
    # （工单号/部门/发生时间/处理时长/受理人 都是 nowrap，占满宽度后剩余列近乎零宽）。
    # 改为显式列宽 + 定宽布局，各列都有像样宽度、长值正常折成 2~3 行，字号略缩。
    widths = (['15%', '20%', '10%', '13%', '9%', '5%', '11%', '7%', '10%']
              if handler_of is not None else
              ['17%', '22%', '11%', '14%', '10%', '5%', '12%', '9%'])
    return _table(headers, body, col_widths=widths,
                  table_style='table-layout:fixed;font-size:8.6pt')
  return _table(headers, body, nowrap_from=3, nowrap_cols=(0,))


_TIMELINE_TIME_RE = re.compile(
  r'^\s*((?:\d{1,2}-\d{1,2}\s+)?\d{1,2}[:：]\d{2}|\d{1,2}时\d{1,2}分)\s*(.*)$')

_HANDLER_MAX = 20   # 拆出的「处理人」超过此长度视为不是人名 → 并入处置内容


def _split_timeline_line(line: str) -> tuple[str, str, str]:
  """把一行处置时间线拆成 (时间, 处理人, 处置内容)。

  多数形如「11-30 15:20 陈涛、李顺利：厂家已到达现场…」。解析不到就降级、不丢行：
  无时间前缀 → 时间留空、整行作内容；时间后无冒号或「处理人」过长 → 处理人留空、整段作内容。
  """
  text = str(line or '').strip()
  m = _TIMELINE_TIME_RE.match(text)
  if not m:
    return '', '', text
  when, rest = m.group(1).strip(), m.group(2).strip()
  if not rest:
    return when, '', ''
  pos = min((rest.find(s) for s in ('：', ':') if s in rest), default=-1)
  if pos >= 0:
    handler, content = rest[:pos].strip(), rest[pos + 1:].strip()
    if handler and len(handler) <= _HANDLER_MAX:
      return when, handler, content
  return when, '', rest


def _overdue_timelines(rows: list[dict], details: dict) -> str:
  """超时单故障进展详情（确定性）：**每单一组（标题 + 表）**，不把各单混在一起。

  标题＝工单号 故障名称；单内表列＝时间 | 处理人 | 处置内容。即使模型归纳失败，也照出
  "什么时候发生了什么"用来解释为何超过 6 小时。无时间线的单直接跳过（不臆造），全空返回空串。
  """
  by_no = {str(r.get('ticketNo') or '').strip(): (r.get('fields') or {})
           for r in (details.get('rows') or []) if not r.get('error')}
  blocks = []
  for r in rows:
    no = str(r.get('ticketNo') or '').strip()
    tl = str((by_no.get(no) or {}).get('处置时间线') or '').strip()
    body = []
    for ln in (ln.strip() for ln in tl.splitlines()):
      if not ln:
        continue
      when, handler, content = _split_timeline_line(ln)
      body.append([when or '—', handler or '—', content or '—'])
    if not body:
      continue
    name = str(r.get('projectName') or '').strip()
    title = f'{no}　{name}' if name else no
    blocks.append(f'<h3>{_e(title)}</h3>'
                  + _table(['时间', '处理人', '处置内容'], body, nowrap_cols=(0, 1)))
  return ''.join(blocks)


def _overdue_summary_html(summary: str) -> str:
  """把模型逐单分析拆段：普通段落 `<p>`，末句「总结：」用绿色结论块（`.sum-panel`）标出。"""
  lines = [ln.strip() for ln in summary.splitlines() if ln.strip()]
  if not lines:
    return ''
  body, tail = [], []
  for ln in lines:
    (tail if ln.startswith('总结') else body).append(ln)
  html = ''.join(f'<p>{_e(ln)}</p>' for ln in body)
  if tail:
    html += ('<div class="sum-panel">'
             + ''.join(f'<p>{_e(ln)}</p>' for ln in tail) + '</div>')
  return html


def _overdue_status_note(rows: list[dict]) -> str:
  """按「超时情况」分桶给一句确定性汇总（不依赖模型计数，防模型算错类别数）。

  四类取值与提示词一一对应：实际处置耗时较长 / 等待外部支持 / 处置完成未及时关单 / 至今未关单。
  注意「处置完成未及时关单」含「未关单」子串，必须先判 drag 再判 open。
  """
  buckets = {'labor': 0, 'wait': 0, 'drag': 0, 'open': 0}
  for r in rows:
    s = str(r.get('status') or '')
    if '实际处置' in s or '耗时较长' in s:
      buckets['labor'] += 1
    elif '未及时关单' in s:
      buckets['drag'] += 1
    elif '未关单' in s or '尚未关' in s:
      buckets['open'] += 1
    elif '等待' in s or '外部' in s:
      buckets['wait'] += 1
  parts = []
  if buckets['labor']:
    parts.append(f'{buckets["labor"]} 单属实际处置耗时较长')
  if buckets['wait']:
    parts.append(f'{buckets["wait"]} 单属等待外部支持（备件/厂家/审批/观察期）')
  if buckets['drag']:
    parts.append(f'{buckets["drag"]} 单属处置完成未及时关单')
  if buckets['open']:
    parts.append(f'{buckets["open"]} 单属至今未关单')
  if not parts:
    return ''
  issue = buckets['drag'] + buckets['open']
  tail = (f'；其中 {issue} 单属流程问题，需关注。' if issue
          else '；均属正常运行，无需专项关注。')
  return f'上述 {len(rows)} 单超时：' + '、'.join(parts) + tail


def _r_overdue(ctx: _Ctx) -> str:
  """故障单「超时工单（>6 小时）」小节：概况 + Top5 + 频繁超时接单人 + 进展分析 + 附录链接。

  超时清单与接单人统计来自 `stats['overdue']` 与详情（`details['overdue']`）；整块只在
  **有超时单**时出现（无超时不带 `overdue` 键 → 直接返回空串，不影响其它类型）。
  逐单故障进展详情（表格）体量大，进附录（`sec-overdue-progress`），正文只给跳转链接。
  """
  od = ctx.stats.get('overdue') or {}
  n = od.get('n') or 0
  if not n:
    return ''
  threshold = od.get('threshold_min') or 360
  out = f'<h2>超时工单（处理时长 &gt; {_e(_human_minutes(threshold))}）</h2>'
  out += _yt(ctx, f'<p class="note">处理时长超过 {_e(_human_minutes(threshold))}（{threshold} 分钟）'
          f'判定为超时。本期处理时长可得的 {od.get("base")} 单中，超时 {n} 单'
          f'（{od.get("rate")}%）。</p>')

  handler_of = _handler_map(ctx.details or {})
  with_company = bool(od.get('nationwide'))
  severe = od.get('severe') or []
  if severe:
    out += '<h3>超时最严重的工单（按处理时长 Top5）</h3>'
    out += _overdue_table(severe, handler_of or None, with_company=with_company)

  info = (ctx.details or {}).get('overdue') or {}
  handlers = (info.get('handlers') or {}) if info else {}
  if handlers.get('rows'):
    out += '<h3>经常超时的接单人（超时 ≥ 2 单）</h3>'
    if handlers.get('annotated'):
      out += _table(['接单人', '超时单数', '承办总数', '超时率'],
                    [[r['handler'], r['overdue_n'],
                      r.get('total') if r.get('total') is not None else '—',
                      f'{r["rate"]}%' if r.get('rate') is not None else '—']
                     for r in handlers['rows']])
    else:
      out += _table(['接单人', '超时单数'],
                    [[r['handler'], r['overdue_n']] for r in handlers['rows']])
      out += _yt(ctx, f'<p class="note">本期详情覆盖率仅 '
              f'{round((handlers.get("coverage") or 0) * 100)}%，不足以给出承办总数与超时率，'
              '仅列超时单数。</p>')
  else:
    # 无"经常超时"（≥2）的接单人：每人均 1 单 → 成句列出，避免横向名-值错位
    roster: dict[str, int] = {}
    for r in (od.get('all') or []):
      h = handler_of.get(str(r.get('ticketNo') or '').strip())
      if h:
        roster[h] = roster.get(h, 0) + 1
    if roster:
      names = '、'.join(h for h, _ in sorted(roster.items(), key=lambda kv: (-kv[1], kv[0])))
      out += _yt(ctx, f'<h3>超时工单接单人</h3><p>本期超时单分属 {len(roster)} 位接单人'
              f'（各 1 单）：{_e(names)}。</p>')
    elif handler_of:
      out += ('<h3>超时工单接单人</h3><p class="note">详情未提供受理人，'
              '无法按人归因；逐单信息见附录。</p>')

  # 进展详情分析（模型，≤10 单全量 / >10 单按超时时长分段抽检）——放正文；
  # 逐单精简归纳成表（工单 / 关键过程 / 是否闭环），末句总结用绿色结论块标出
  summary = info.get('summary') or {}
  rows = (summary.get('rows') or []) if isinstance(summary, dict) else []
  summary_text = ((summary.get('summary') or '') if isinstance(summary, dict) else '').strip()
  if rows or summary_text:
    if n <= 10:
      out += f'<h3>进展详情分析（共 {n} 单）</h3>'
    else:
      out += (f'<h3>进展详情分析（抽检 10 单 · 共 {n} 单）</h3>'
              '<p class="note">取样口径：超时单超过 10 条时，按处理时长分段抽检'
              '（6-12h / 12-24h / 24-48h / 48-72h / &gt;72h 各取，覆盖不同量级）。</p>')
    if rows:
      body = []
      for r in rows:
        ticket = str(r.get('ticketNo') or '').strip()
        name = str(r.get('projectName') or '').strip()
        # 编号与名称分两行叠放（编号不折行、名称另起一行），比并排更省横向空间
        title = [ticket or '—', name] if name else [ticket or '—']
        body.append([title, r.get('process') or '—', r.get('status') or '—'])
      out += _table(['工单', '关键过程与拖延原因', '超时情况'], body, nowrap_cols=(0,))
    # 绿色结论块优先用确定性分桶计数（与表格逐行一致，防模型把类别数算错）；
    # 仅当没有逐单行时退回模型的总结文字
    note = _overdue_status_note(rows)
    if note:
      out += f'<div class="sum-panel"><p>{_e(note)}</p></div>'
    elif summary_text:
      out += f'<div class="sum-panel"><p>{_e(summary_text)}</p></div>'

  # 逐单故障进展详情（确定性，全部超时单）进附录，正文只留跳转链接
  timelines = _overdue_timelines(od.get('all') or [], ctx.details or {})
  if timelines:
    ctx.appendix.append(('sec-overdue-progress', _OVERDUE_PROGRESS_TITLE, timelines))
  ctx.appendix.append(('sec-overdue-appendix', _OVERDUE_APPENDIX_TITLE,
                       _overdue_table(od.get('all') or [], handler_of or None,
                                      with_company=with_company)))
  if timelines:
    out += (f'<p class="note">全部 {n} 条超时工单的逐单故障进展详情见文末'
            f'<a href="#sec-overdue-progress">附录「{_e(_OVERDUE_PROGRESS_SHORT)}」</a>，'
            f'完整清单见 <a href="#sec-overdue-appendix">'
            f'附录「{_e(_OVERDUE_APPENDIX_SHORT)}」</a>。</p>')
  elif not summary:
    out += _yt(ctx, f'<p class="note">可归集的超时单详情样本过少，本期未做故障进展归纳。'
            f'全部 {n} 条超时工单见文末附录「{_e(_OVERDUE_APPENDIX_SHORT)}」。</p>')
  else:
    out += (f'<p class="note">全部 {n} 条超时工单清单见文末'
            f'<a href="#sec-overdue-appendix">附录「{_e(_OVERDUE_APPENDIX_SHORT)}」</a>。</p>')
  return out


def _r_entry_lag_sub(ctx: _Ctx) -> str:
  """事件报告「处理时效分析」章内的建单延迟小节（建单时间 − 事件发生时间）。

  与问题单的「录入及时性」同一计算口径（`common._entry_lag_block`），措辞不同；
  只在事件报告出现（`ctx.spec.ticket == 'event'`），其它工单类型输出不变。
  """
  el = ctx.stats.get('entry_lag') or {}
  if ctx.spec.ticket != 'event' or not el.get('bins'):
    return ''
  rd = el.get('readable') or {}
  rows = [
    ['可统计建单延迟的单量', f'{el.get("valid", 0)} 单'],
    ['负值（补录或脏数据）', f'{el.get("invalid_n", 0)} 单（已剔除）'],
    ['时间缺失', f'{el.get("missing_n", 0)} 单'],
    ['建单延迟 P50', rd.get('p50', '—')],
    ['建单延迟 P90', rd.get('p90', '—')],
    ['平均建单延迟', rd.get('mean', '—')],
    ['最长建单延迟', rd.get('max', '—')],
  ]
  if el.get('over_1d_n') is not None:
    rows.append(['超过 1 天的单量', f'{el["over_1d_n"]} 单'])
  if el.get('over_1d_rate') is not None:
    rows.append(['超过 1 天占比', f'{el["over_1d_rate"]}%'])
  out = '<p class="sum-head">建单延迟（建单时间 − 事件发生时间）</p>'
  out += _table(['指标', '数值'], rows)
  out += ('<p class="note">建单延迟＝建单时间 − 事件发生时间（同一单从发生到建单的等待）；'
          '负值属于补录或脏数据，已剔除并单独计数；超过 1 天计为建单延迟。</p>')
  by_dc = el.get('over_1d_by_dc') or []
  if by_dc:
    out += '<p class="sum-head">建单延迟超过 1 天 · 按部门</p>'
    out += _table(['部门', '单量', '占可统计单'],
                  [[r['dc'], r['n'], f'{r["rate"]}%' if r.get('rate') is not None else '—']
                   for r in by_dc])
  return out


def _r_duration(ctx: _Ctx, no: int) -> str:
  is_yearly_event = _is_yearly_report(ctx) and ctx.spec.ticket == 'event'
  if is_yearly_event:
    out = ctx.chart(no, 'accept_hist') + ctx.chart(no, 'accept_box')
  else:
    out = ctx.charts(no)
  a = ctx.stats['accept']
  if a.get('available'):
    out += _table(['指标', '数值'],
                  [[label, _duration_value(token, a)]
                   for token, label in ctx.spec.duration_rows])
  else:
    out += _yt(ctx, f'<div class="callout">本周期没有可用的{_e(ctx.spec.duration_label)}记录，'
            f'该口径数据不可得。</div>')
  if is_yearly_event:
    out += ctx.chart(no, 'entry_lag_hist')
  out += _r_entry_lag_sub(ctx)
  return out + _r_impact(ctx) + _r_overdue(ctx) + ctx.end(no)


def _is_nationwide(stats: dict) -> bool:
  """全国口径 vs 园区级：`window.json` 的 scope 由 workflow 按同一常量写入。"""
  return (stats.get('window') or {}).get('scope') == NATIONWIDE_SCOPE_LABEL


def _is_yearly_report(ctx: _Ctx) -> bool:
  return (getattr(ctx.spec, 'period', '') == 'yearly'
          or (ctx.stats.get('window') or {}).get('period') == 'yearly')


def _yt(ctx: _Ctx, text: str) -> str:
  """按周期替换措辞（年度：本期→本年、上一期→去年、环比→同比）；非年度原样返回。"""
  return _period_text('yearly' if _is_yearly_report(ctx) else '', text)


def _repeat_table(spec, rows: list[dict]) -> str:
  return _table([spec.repeat_title, '次数', '涉及园区', '涉及机房'],
                [[r['name'], r['count'], '、'.join(r['parks']), '、'.join(r['dcs'])]
                 for r in rows])


def _year_repeat_html(spec, yr: dict, rep: list[dict]) -> str:
  """年度重复章的「长期反复 + 重复集中度」块；周报/月报无 `year_repeat` → 空串。"""
  if not yr:
    return ''
  lt = yr.get('long_term') or []
  total_n = int(yr.get('long_term_n') or len(lt))
  out = '<h3>长期反复（跨月 ≥3 个月且全年 ≥3 次）</h3>'
  if lt:
    shown = lt[:_YEAR_LONG_TERM_TOP_N]
    out += _table(['名称', '全年次数', '涉及月数', '园区数', '首次', '末次'],
                  [[r['name'], r['count'], r['months'], r['parks'], r['first'], r['last']]
                   for r in shown])
    note = f'全年共 {total_n} 类长期反复'
    if total_n > len(shown):
      note += f'，表展示次数最多的前 {len(shown)} 类'
    out += f'<p class="note">{note}。</p>'
  else:
    out += '<p class="note">本年未识别到长期反复问题。</p>'
  unit = getattr(spec, 'count_unit', '起') or '起'
  rep_n = sum(int(r.get('count', 0) or 0) for r in rep)
  facts = []
  if rep:
    head = f'全年重复簇 {len(rep)} 类、涉及 {rep_n} {unit}'
    if yr.get('rate') is not None:
      head += f'（占全年 {_pct_text(yr["rate"])}）'
    facts.append(head)
  if yr.get('top10_share') is not None:
    facts.append(f'Top10 重复类目占全年单量 {_pct_text(yr["top10_share"])}')
  if yr.get('class_n'):
    facts.append(f'全年不同名称（聚类键）共 {yr["class_n"]} 个')
  if facts:
    out += ('<h3>重复集中度</h3><ul>'
            + ''.join(f'<li>{_e(f)}</li>' for f in facts) + '</ul>')
  return out


def _r_repeat(ctx: _Ctx, no: int) -> str:
  rep = ctx.stats.get('repeat') or []
  out = ctx.charts(no)      # 问题报告 §9 有图；事件/故障无图为空串
  yr = ctx.stats.get('year_repeat') or {}
  if yr:
    out += _year_repeat_html(ctx.spec, yr, rep)
  if not rep:               # 空表只剩表头，读者会以为数据丢了
    note = '' if yr else _yt(ctx, '<p class="note">本期没有识别到重复问题。</p>')
    return out + note + ctx.end(no)
  link = ctx.details.get('alarm_links') or {}
  y = _is_yearly_report(ctx)
  if _is_nationwide(ctx.stats) and len(rep) > _REPEAT_TOP_N:
    top = rep[:_REPEAT_TOP_N]
    out += _repeat_table(ctx.spec, top)
    out += _alarm_link_block(link, only={r['name'] for r in top}, yearly=y)
    if y:
      # 年度：附录只收发生次数 > N 的类目与关联告警，其余只作省略说明；全部 ≤N 不建附录
      app = [r for r in rep
             if int(r.get('count') or 0) > _REPEAT_APPENDIX_MIN_COUNT]
      omitted = len(rep) - len(app)
      if app:
        app_html = _repeat_table(ctx.spec, app)
        if omitted:
          app_html += (f'<p class="note">共 {len(rep)} 类重复问题，'
                       f'附录展示发生超过 {_REPEAT_APPENDIX_MIN_COUNT} 次的 {len(app)} 类；'
                       f'其余 {omitted} 类发生次数均不超过 '
                       f'{_REPEAT_APPENDIX_MIN_COUNT} 次，省略。</p>')
        else:
          app_html += (f'<p class="note">附录展示全部 {len(app)} 类'
                       f'（共 {len(rep)} 类）。</p>')
        alarm_html = _alarm_link_block(link, only={r['name'] for r in app}, yearly=True)
        if alarm_html:
          app_html += '<h3>关联告警及阈值</h3>' + alarm_html
        ctx.appendix.append(('sec-repeat-appendix', _REPEAT_APPENDIX_TITLE, app_html))
        alarm_ok = bool(link.get('available'))
        if alarm_ok:
          tail = (f'附录展示发生超过 {_REPEAT_APPENDIX_MIN_COUNT} 次的 {len(app)} 类与'
                  f'关联告警，其余 {omitted} 类发生均不超过 {_REPEAT_APPENDIX_MIN_COUNT} 次、'
                  f'已省略' if omitted else
                  f'附录展示全部 {len(app)} 类与关联告警')
        else:
          tail = (f'附录展示发生超过 {_REPEAT_APPENDIX_MIN_COUNT} 次的 {len(app)} 类'
                  f'（关联告警未生成，原因见附录），其余 {omitted} 类发生均不超过 '
                  f'{_REPEAT_APPENDIX_MIN_COUNT} 次、已省略' if omitted else
                  f'附录展示全部 {len(app)} 类（关联告警未生成，原因见附录）')
        out += (f'<div class="callout"><p>共 {len(rep)} 类重复问题，正文展示次数最多的前 '
                f'{len(top)} 类；{tail}，见 '
                f'<a class="appendix-link" href="#sec-repeat-appendix">'
                f'附录「{_e(_REPEAT_APPENDIX_SHORT)}」</a>。</p></div>')
      else:
        out += (f'<div class="callout"><p>共 {len(rep)} 类重复问题，正文展示次数最多的前 '
                f'{len(top)} 类；其余 {omitted} 类发生均不超过 '
                f'{_REPEAT_APPENDIX_MIN_COUNT} 次，已省略。</p></div>')
    else:
      # 全国周报/月报：正文前 N 类 + 醒目附录链接，完整清单进附录
      ctx.appendix.append(('sec-repeat-appendix', _REPEAT_APPENDIX_TITLE,
                           _repeat_table(ctx.spec, rep)
                           + _alarm_link_block(link, yearly=y)))
      out += (f'<div class="callout"><p>共 {len(rep)} 类重复问题，正文展示次数最多的前 '
              f'{len(top)} 类；完整清单与全部关联告警见 '
              f'<a class="appendix-link" href="#sec-repeat-appendix">'
              f'附录「{_e(_REPEAT_APPENDIX_SHORT)}」</a>。</p></div>')
  else:
    # 园区级（或全国 ≤ N 类）：全量直接放正文，不建附录
    out += _repeat_table(ctx.spec, rep) + _alarm_link_block(
        link, yearly=_is_yearly_report(ctx))
  return out + ctx.end(no)


_ALARM_HEADERS = ('时间', '等级', '设备 / 测点', '告警内容', '告警值',
                  '提示', '一般', '重要', '紧急', '越限档')


def _reason_distribution(clusters: list[dict]) -> str:
  """未关联类目 → 按逐次发生的判定原因分组计数（一行 = 一次发生）。"""
  reasons: dict[str, int] = {}
  for cluster in clusters:
    for occ in (cluster.get('occurrences') or [cluster.get('occurrence') or {}]):
      reason = str((occ or {}).get('reason') or '未判定')
      reasons[reason] = reasons.get(reason, 0) + 1
  return '、'.join(f'{_e(r)} {n} 次'
                  for r, n in sorted(reasons.items(), key=lambda kv: -kv[1]))


def _alarm_link_block(link: dict, only: set[str] | None = None,
                      yearly: bool = False) -> str:
  """重复类目下挂关联告警子表（事件单专属，数据来自 `details['alarm_links']`）。

  **全部关联上的类目都印**（不截断）；未关联的类目按逐次发生的判定原因分组计数，
  不静默消失；全部没关联上时只出一句按原因计数的说明，不出空表。
  `only` 给类目名集合时只渲染这些类目（全国报告正文的 top N）：受限子集上
  **不输出**「其余 N 类未关联」「N 类均未关联」这类按全量算的汇总句。
  """
  from service.scheduled_task.report import alarm_link

  if not link:
    return ''
  if not link.get('available'):
    reason = link.get('reason') or ''
    if not reason:
      return ''
    if yearly:
      parks = '、'.join(f'{p}园区' for p in alarm_link.ALARM_COVERAGE_PARKS)
      starts = alarm_link.park_starts_text()
      return (f'<p class="note">未关联到 DCIM 告警（{_e(reason)}）。'
              f'直连 DCIM 告警覆盖{_e(parks)}、各园区自其数据起始日起'
              f'（{_e(starts)}）；未关联到不等于没有告警。</p>')
    return f'<p class="note">未关联到 DCIM 告警（{_e(reason)}）。</p>'
  clusters = [c for c in (link.get('clusters') or []) if isinstance(c, dict)]
  scoped = only is not None
  if scoped:
    clusters = [c for c in clusters if c.get('name') in only]
    if not clusters:
      return ''
  linked = [c for c in clusters if c.get('alarms')]
  unlinked = [c for c in clusters if not c.get('alarms')]
  if not linked:
    if scoped:
      return ''
    dist = _reason_distribution(unlinked)
    if dist:
      return _period_text('yearly' if yearly else '',
                          f'<p class="note">本期 {len(unlinked)} 类重复问题均未关联到 DCIM 告警'
                          f'（{dist}）。</p>')
    reason = link.get('reason') or ''
    return f'<p class="note">未关联到 DCIM 告警（{_e(reason)}）。</p>'
  linked.sort(key=lambda c: int(c.get('count') or 0), reverse=True)
  out = ''
  for cluster in linked:
    rows = []
    for alarm in (cluster.get('alarms') or []):
      thresholds = alarm.get('thresholds') or {}
      rows.append([
        alarm.get('time') or '—',
        alarm.get('level') or '—',
        ' / '.join(x for x in (alarm.get('device'), alarm.get('point')) if x) or '—',
        _clip(alarm.get('content'), 40),
        alarm_link.format_value(alarm.get('value'), alarm.get('unit') or ''),
        *(alarm_link.format_trigger(thresholds.get(label))
          for label in ('提示', '一般', '重要', '紧急')),
        '、'.join(alarm.get('breached') or []) or '—',
      ])
    out += (f'<h3>{_e(cluster.get("name"))}（{_e(cluster.get("count"))} 次）</h3>'
            + _table(list(_ALARM_HEADERS), rows, nowrap_from=4))
    total = int(cluster.get('total') or 0)
    if total:
      matched_n = int(cluster.get('matched_n') or 0)
      # 次数与上面的「（N 次）」保持同一口径（按工单行数）；检索时同单号同时刻会去重，
      # 但展示上不引入第二个数字，避免同一页出现 6 和 5 两种说法。
      count = int(cluster.get('count') or 0) or total
      note = _period_text(
          'yearly' if yearly else '',
          (f'本期该类共 {count} 次发生，均关联到 DCIM 告警。' if matched_n >= count
           else f'本期该类共 {count} 次发生，其中 {matched_n} 次关联到 DCIM 告警。'))
      out += f'<p class="note">{note}</p>'
  if unlinked and not scoped:
    # 未关联类目不再静默消失：按逐次发生的判定原因分组计数（一行 = 一次发生）
    out += (f'<p class="note">其余 {len(unlinked)} 类未关联'
            f'（{_reason_distribution(unlinked)}）。</p>')
  return out


# 详情质检各行的说明（「疑似」措辞是刻意的：规则只能识别形态，不判定填报内容真伪）
_QUALITY_ROWS = (
  ('已取详情', 'n', '参与质检的详情条数（取数失败的工单不计入）'),
  ('依据具体', 'specific_n', '原因非空、不笼统，且含设备/机房/数值等可核查证据'),
  ('原因笼统', 'vague_reason_n', '原因不足 10 字，或整句为「无/暂无/按需/按要求/例行维护」等'),
  ('疑似复制', 'copy_n', '处置总结与调整原因高度重合（二元组相似度 ≥ 0.7 或为连续子串）'),
  ('总结模板化', 'boilerplate_n', '总结仅含「已完成/已处理/运行正常」等套话且无数字或单位'),
  ('未填总结', 'no_summary_n', '处置总结为空'),
)


def _quality_block(quality: dict) -> str:
  """详情质检表 + 字段汇总表（详情质检只在声明了 quality_fields 的三类报告里产出）。

  放在逐单表**之前**：先给结论（多少单依据具体/疑似复制），再让读者逐单对照。
  """
  n = int(quality.get('n') or 0)
  if not n:
    return ''
  rows = [[label, quality.get(key, 0),
           f'{round(quality.get(key, 0) / n * 100)}%', desc]
          for label, key, desc in _QUALITY_ROWS]
  out = '<p class="sum-head">详情质检（按规则识别）</p>'
  out += _table_md(['指标', '单数', '占比', '规则说明'], rows)
  out += ('<p class="note">以上为**启发式提示**：规则只识别文本形态（是否具体、是否与原因重合、'
          '是否为套话），不判定填报内容的真伪。「疑似复制」不等于处置未发生。</p>')
  sf = quality.get('summary_fields') or []
  if sf:
    rows2 = []
    for item in sf:
      top = '；'.join(f'{_clip(v["value"], 40)}（{v["n"]} 单）'
                     for v in item.get('top') or [])
      rows2.append([item.get('field', ''), item.get('filled_n', 0), top or '—'])
    out += '<p class="sum-head">详情字段汇总</p>'
    out += _table(['字段', '填写单数', '高频取值（单数）'], rows2)
    out += (f'<p class="note">共 {n} 条详情；「填写单数」为字段非空的条数，'
            '高频取值按原始文本归一化后统计 Top3。</p>')
  return out


def _et_delta(value) -> str:
  """单量变化：无上一期（None）显式显示「—」——`_delta_text(None)` 会显示成「0」。"""
  return '—' if value is None else _delta_text(value)


def _et_pp(value) -> str:
  """占比变化（百分点）：无上一期显示「—」，带正负号（+1.2 / -0.8 / 0）。"""
  if value is None:
    return '—'
  v = float(value)
  if abs(v) < 1e-9:
    return '0'
  text = str(int(v)) if v.is_integer() else f'{v:.1f}'
  return f'+{text}' if v > 0 else text


def _et_pairs(items, limit: int = 3) -> str:
  """`[[名称, 数量], ...]` → `名称 数量` 顿号连接（空 → 「—」）。"""
  shown = (items or [])[:limit]
  return '、'.join(f'{n} {c}' for n, c in shown) or '—'


def _et_levels(levels: dict, limit: int = 2) -> str:
  """级别分布取单量前 N 个 → `3级 600` 顿号连接（空 → 「—」）。"""
  rows = sorted((levels or {}).items(), key=lambda kv: (-int(kv[1]), kv[0]))[:limit]
  return '、'.join(f'{k} {v}' for k, v in rows) or '—'


def _et_chart_no(ctx: _Ctx, key: str) -> int:
  """该图本次确实会渲染时返回图号，否则 0（图注随之不出）。"""
  n = ctx.fig_no.get(key)
  if not n or ctx.stats.get('charts_suppressed'):
    return 0
  chart = next((c for c in ctx.spec.charts if c.key == key), None)
  if chart is None or chart.file not in ctx.existing:
    return 0
  return n


def _event_topic_captions(ctx: _Ctx) -> dict:
  """本章各图的确定性图注（0 LLM；单章预览无 narr 也能看到）。"""
  et = ctx.stats.get('event_topics') or {}
  det = (ctx.details or {}).get('event_topics') or {}
  total = int(et.get('total') or 0)
  types = [t for t in (et.get('types') or []) if int(t.get('count') or 0)]
  groups = [g for g in (et.get('groups') or [])
            if int(g.get('count') or 0) or g.get('prev_count')]
  out = {'sunburst': '', 'topics': '', 'level': '', 'cause': '', 'result': '', 'park': ''}

  def cap(ckey: str, okey: str, text: str) -> None:
    n = _et_chart_no(ctx, ckey)
    if n and text:
      out[okey] = f'<p class="note">图 {n} {_e(_yt(ctx, text))}。</p>'

  if total:
    parts = []
    g_top = sorted(groups, key=lambda g: (-int(g.get('count') or 0), g['name']))[:3]
    if g_top:
      parts.append('专业分布前三位为' + '、'.join(
        f'{g["name"]}（{_pct_text(g.get("share"))}）' for g in g_top))
    t_top = sorted(types, key=lambda t: (-int(t.get('count') or 0), t['name']))[:3]
    if t_top:
      parts.append(f'事件类别共 {len(types)} 类，前三位为' + '、'.join(
        f'{t["name"]}（{_pct_text(t.get("share"))}）' for t in t_top))
    other_n = int(et.get('other_n') or 0)
    if other_n:
      parts.append(f'归「其他」{other_n} 条')
    unclassified = int(et.get('unclassified') or 0)
    if unclassified:
      parts.append(f'名称为空（未标注）{unclassified} 条')
    cap('event_topics_sunburst', 'sunburst', '；'.join(parts))

  top10 = types[:10]
  if top10:
    parts = ['本期单量前三位为' + '、'.join(
      f'{t["name"]}（{_pct_text(t.get("share"))}）' for t in top10[:3])]
    with_prev = [t for t in top10 if t.get('delta_count') is not None]
    if with_prev:
      up = max(with_prev, key=lambda t: (t['delta_count'], t['name']))
      down = min(with_prev, key=lambda t: (t['delta_count'], t['name']))
      if up['delta_count'] > 0:
        parts.append(f'增量最大为{up["name"]}（{_et_delta(up["delta_count"])}）')
      if down['delta_count'] < 0:
        parts.append(f'减量最大为{down["name"]}（{_et_delta(down["delta_count"])}）')
    cap('event_topics', 'topics', '；'.join(parts))

  topic_text = det.get('topic_text') or []
  if topic_text:
    parts = []
    hl = [t for t in topic_text if (t.get('high_level') or {}).get('n')]
    if hl:
      top_hl = max(hl, key=lambda t: (t['high_level']['pct'], t['n']))
      parts.append(f'0–1 级占比最高的是{top_hl["name"]}'
                   f'（{_pct_text(top_hl["high_level"]["pct"])}，'
                   f'{top_hl["high_level"]["n"]} 单）')
    by_name = {t['name']: t for t in types}
    best = None
    for t in topic_text:
      lv = (by_name.get(t['name']) or {}).get('levels') or {}
      s = sum(int(v) for v in lv.values())
      if s <= 0:
        continue
      k, v = max(lv.items(), key=lambda kv: (int(kv[1]), kv[0]))
      pct = _pct(int(v), s)
      if best is None or pct > best[0]:
        best = (pct, t['name'], k)
    if best:
      parts.append(f'级别最集中的是{best[1]}（{best[2]}占 {_pct_text(best[0])}）')
    cap('event_topics_level', 'level', '；'.join(parts))

    total_n = sum(int(t.get('n') or 0) for t in topic_text) or 0
    for ckey, okey, field, unc_field, label in (
        ('event_topics_cause', 'cause', 'causes', 'cause_unclassified', '原因'),
        ('event_topics_result', 'result', 'results', 'result_unclassified', '结果')):
      agg = {}
      for t in topic_text:
        for i in t.get(field) or []:
          agg[i['name']] = agg.get(i['name'], 0) + int(i.get('count') or 0)
      parts = []
      if agg:
        common_name, common_count = sorted(
          agg.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        parts.append(f'跨类别最常见的{label}为{common_name}（合计 {common_count} 单）')
        diff = []
        for t in topic_text:
          top = (t.get(field) or [{}])[0].get('name') if t.get(field) else None
          if top and top != common_name:
            diff.append((t['name'], top, t.get('n', 0)))
        if diff:
          diff.sort(key=lambda x: (-x[2], x[0]))
          parts.append('差异较大的类别：' + '、'.join(
            f'{n}（{c}）' for n, c, _ in diff[:3]))
      if total_n:
        unc = sum(int(t.get(unc_field) or 0) for t in topic_text)
        parts.append(f'{label}未归类/未标注合计占 {_pct_text(_pct(unc, total_n))}')
      cap(ckey, okey, '；'.join(parts))

  parks = det.get('parks') or []
  if parks:
    parts = []
    top_p = parks[0]
    items = (top_p.get('type_mix') or {}).get('items') or []
    s = f'详情单数最多的是{top_p["name"]}（{top_p["n"]} 单'
    if items:
      s += f'，Top 类别{items[0]["name"]}占 {_pct_text(items[0].get("share"))}'
    parts.append(s + '）')
    if len(parks) > 1:
      parts.append(f'最少的是{parks[-1]["name"]}（{parks[-1]["n"]} 单）')
    diffs = [p for p in parks if p.get('top_diff')]
    if diffs:
      best_p = max(diffs, key=lambda p: (p['top_diff']['pp'], p['name']))
      parts.append(f'{best_p["name"]}的{best_p["top_diff"]["name"]}占比高于整体 '
                   f'{_pp_text(best_p["top_diff"]["pp"]).lstrip("+")} 个百分点')
    cap('event_topics_park', 'park', '；'.join(parts))
  return out


def _r_event_topics(ctx: _Ctx, no: int) -> str:
  """「事件分类归类与处置汇总」（事件月报/年度，role `event_topics`）。

  `stats['event_topics']` = 全量列表数据的主题归类（专业 7 类 / 事件类别，0 额外取数）；
  `details['event_topics']` = 全量事件详情按事件类别的「原因 / 处理结果」对比 + 类别 / 园区 /
  整体分析与维护建议（整体聚合统计仍在 `analyze` 返回里，只是不再展示）。两段都确定性、
  0 LLM；详情取数失败只降级第 4/5 小节、不让整章消失。
  """
  et = ctx.stats.get('event_topics') or {}
  total = int(et.get('total') or 0)
  if not total:
    return _yt(ctx, '<p class="note">本期无事件分类归类数据。</p>') + ctx.end(no)
  groups = [g for g in (et.get('groups') or [])
            if int(g.get('count') or 0) or g.get('prev_count')]
  types = et.get('types') or []
  top_types = [t for t in types if int(t.get('count') or 0)][:10]
  caps = _event_topic_captions(ctx)

  out = f'<h3>{no}.1 事件分类构成（专业 / 事件类别）</h3>'
  out += ctx.chart(no, 'event_topics_sunburst') + caps['sunburst']
  headers = [_yt(ctx, h) for h in (
    '专业', '本期单量', '占比', '上期单量', '单量变化', '占比变化（百分点）',
    '主要级别', '主要园区', '主要部门', 'Top 事件类别')]
  rows = [[
    g['name'], g['count'], _pct_text(g['share']),
    '—' if g.get('prev_count') is None else g['prev_count'],
    _et_delta(g.get('delta_count')), _et_pp(g.get('delta_pp')),
    _et_levels(g.get('levels')), _et_pairs(g.get('parks')),
    _et_pairs(g.get('dcs')), _et_pairs(g.get('top_types')),
  ] for g in groups]
  out += _table(headers, rows,
                col_widths=['7%', '7%', '6%', '7%', '7%', '8%', '13%', '13%', '12%', '20%'],
                table_style='table-layout:fixed;font-size:8.5pt')
  cov_note = _yt(
    ctx,
    f'按「专业 / 事件类别」两级对事件名称做关键词确定性归类（首命中，未覆盖归「其他」）：'
    f'归类覆盖 {int(et.get("classified") or 0)}/{total}（{_pct_text(et.get("cov_pct"))}）；'
    f'归「其他」{int(et.get("other_n") or 0)} 条')
  other_names = _et_pairs(et.get('other_top_names'))
  if int(et.get('other_n') or 0) and other_names != '—':
    cov_note += f'（{other_names}）'
  unclassified = int(et.get('unclassified') or 0)
  cov_note += f'；名称为空（未标注）{unclassified} 条。' if unclassified else '。'
  out += f'<p class="note">{_e(cov_note)}</p>'

  out += f'<h3>{no}.2 事件类别 Top10（全量单量）</h3>'
  out += ctx.chart(no, 'event_topics') + caps['topics']
  headers2 = [_yt(ctx, h) for h in (
    '事件类别（专业）', '本期单量', '占比', '上期单量', '单量变化', '高频事件名称 Top3')]
  rows2 = [[
    f'{t["name"]}（{t.get("group") or "—"}）', t['count'], _pct_text(t['share']),
    '—' if t.get('prev_count') is None else t['prev_count'],
    _et_delta(t.get('delta_count')), _et_pairs(t.get('top_names')),
  ] for t in top_types]
  out += _table(headers2, rows2,
                col_widths=['18%', '9%', '8%', '9%', '10%', '46%'],
                table_style='table-layout:fixed;font-size:8.5pt')

  cross_types = top_types[:10]
  level_keys = []
  for t in cross_types:
    for k in (t.get('levels') or {}):
      if k not in level_keys:
        level_keys.append(k)
  level_keys.sort(key=lambda k: (0, int(k[:-1]))
                  if k.endswith('级') and k[:-1].isdigit() else (1, 0))
  if cross_types and level_keys:
    out += f'<h3>{no}.3 事件类别 Top10 × 级别</h3>'
    out += ctx.chart(no, 'event_topics_level') + caps['level']
    cross_rows = [[t['name']] + [int((t.get('levels') or {}).get(k, 0)) for k in level_keys]
                  for t in cross_types]
    out += _table(['事件类别'] + level_keys, cross_rows)

  out += f'<h3>{no}.4 事件类别原因与处理结果对比（全量事件详情）</h3>'
  det = (ctx.details or {}).get('event_topics') or {}
  if not det.get('available'):
    failed = int(det.get('failed_n') or 0)
    extra = f'（取数失败 {failed} 条）' if failed else ''
    out += _yt(ctx, f'<p class="note">本期未取得有效的事件详情{extra}，'
                    '按事件类别的原因与处理结果对比暂缺。</p>')
    return out + ctx.end(no)
  n_det = int(det.get('n_details') or 0)
  failed = int(det.get('failed_n') or 0)
  out += _yt(ctx, f'<p class="note">基于 {n_det} 条有效事件详情（另取数失败 {failed} 条）：'
                  '原因分析与处理结果按事件类别分别用关键词首命中归为单标签对比，'
                  '占比分母为该类别详情单数，「未归类」含字段为空与文本无命中关键词，'
                  '均为词面启发式、不做语义理解。</p>')
  out += ctx.chart(no, 'event_topics_cause') + caps['cause']
  out += ctx.chart(no, 'event_topics_result') + caps['result']
  topic_text = det.get('topic_text') or []
  if not topic_text:
    out += '<p class="note">本期详情样本中无足够事件类别数据。</p>'
    return out + ctx.end(no)

  def _agg_lines(t: dict, field: str, unc_field: str, unc_pct_field: str):
    lines = [f'{i["name"]} {i["count"]}（{_pct_text(i["share"])}）'
             for i in (t.get(field) or [])]
    unc = int(t.get(unc_field) or 0)
    if unc:
      lines.append(f'未归类 {unc}（{_pct_text(t.get(unc_pct_field))}）')
    return lines or '—'

  rows4 = []
  for t in topic_text:
    case = t.get('case') or {}
    case_lines = []
    if case:
      case_lines.append(case.get('事件名称') or '—')
      meta = ' · '.join(x for x in (
        case.get('级别'), case.get('园区'), case.get('编号')) if x and x != '—')
      if meta:
        case_lines.append(meta)
      if case.get('原因摘要'):
        case_lines.append('原因：' + case['原因摘要'])
      if case.get('结果摘要'):
        case_lines.append('结果：' + case['结果摘要'])
    rows4.append([
      f'{t["name"]}（{t.get("group") or "—"}）',
      t.get('n', 0),
      _agg_lines(t, 'causes', 'cause_unclassified', 'cause_unclassified_pct'),
      _agg_lines(t, 'results', 'result_unclassified', 'result_unclassified_pct'),
      case_lines or '—',
    ])
  out += _table(['事件类别（专业）', '详情单数', '原因 Top5', '结果 Top5', '典型案例'],
                rows4, col_widths=['13%', '6%', '23%', '23%', '35%'],
                table_style='table-layout:fixed;font-size:8.5pt')
  out += _yt(ctx, '<p class="note">「详情单数」为该事件类别在详情样本中的单数'
                  '（全量单量见本章前表）；占比分母为该类别详情单数；「未归类」含字段为空与'
                  '文本无命中关键词；典型案例取事件描述、原因分析与处理结果最完整的一条'
                  '（摘要截断）。</p>')

  parks = det.get('parks') or []
  overall = det.get('overall') or {}
  out += f'<h3>{no}.5 分析与维护建议</h3>'
  out += _yt(ctx, '<p class="note">建议由平台按本章数据确定性规则触发（主因/主结果/级别/'
                  '园区集中度/未归类占比），只作排查方向参考。</p>')
  if topic_text:
    out += f'<h3 class="hl-sub">{no}.5.1 事件类别针对性分析</h3>'
    rows51 = []
    for t in topic_text:
      hl = t.get('high_level') or {}
      hl_txt = ('—' if hl.get('pct') is None else (
        f'{_pct_text(hl.get("pct"))}（{hl.get("n")} 单）' if hl.get('n')
        else _pct_text(hl.get('pct'))))
      tp = t.get('parks') or []
      park_txt = f'{tp[0]["name"]}（{_pct_text(tp[0].get("share"))}）' if tp else '—'
      unc_txt = (f'原因 {_pct_text(t.get("cause_unclassified_pct"))}／'
                 f'结果 {_pct_text(t.get("result_unclassified_pct"))}')
      rows51.append([
        f'{t["name"]}（{t.get("group") or "—"}）',
        t.get('n', 0),
        hl_txt,
        park_txt,
        unc_txt,
        '；'.join(t.get('advice') or []) or '—',
      ])
    out += _table(['事件类别（专业）', '详情单数', '0–1 级占比', '主要园区（占比）',
                   '未归类占比', '针对性建议'],
                  rows51, col_widths=['12%', '6%', '10%', '17%', '12%', '43%'],
                  table_style='table-layout:fixed;font-size:8.5pt')
  if parks:
    out += f'<h3 class="hl-sub">{no}.5.2 园区针对性分析与建议</h3>'
    out += ctx.chart(no, 'event_topics_park') + caps['park']
    rows52 = []
    for p in parks[:10]:
      hl = p.get('high_level') or {}
      hl_txt = ('—' if hl.get('pct') is None else (
        f'{_pct_text(hl.get("pct"))}（{hl.get("n")} 单）' if hl.get('n')
        else _pct_text(hl.get('pct'))))
      items = (p.get('type_mix') or {}).get('items') or []
      top_txt = (f'{items[0]["name"]}（{_pct_text(items[0].get("share"))}）'
                 if items else '—')
      unc_txt = (f'原因 {_pct_text(p.get("cause_unclassified_pct"))}／'
                 f'结果 {_pct_text(p.get("result_unclassified_pct"))}')
      rows52.append([
        p['name'], p['n'], top_txt, hl_txt, unc_txt,
        '；'.join(p.get('advice') or []) or '—',
      ])
    out += _table(['园区', '详情单数', 'Top 类别（占比）', '0–1 级占比',
                   '未归类占比', '针对性建议'],
                  rows52, col_widths=['12%', '6%', '14%', '10%', '12%', '46%'],
                  table_style='table-layout:fixed;font-size:8.5pt')
    out += _yt(ctx, '<p class="note">园区按事件详情行归属（列表 companyName 映射），'
                    '未取到详情的单不计入本小节；列出详情单数前 10 个园区。</p>')
  if overall:
    out += f'<h3 class="hl-sub">{no}.5.3 整体分析与维护建议</h3>'
    analysis = overall.get('analysis') or []
    if analysis:
      out += '<p class="sum-head">整体结构分析</p>'
      out += _bullets([_yt(ctx, s) for s in analysis])
    cause = det.get('cause') or {}
    result = det.get('result') or {}
    rule_advice = list(overall.get('rule_advice') or [])[:3]
    while len(rule_advice) < 3:
      rule_advice.append('')

    def _samples(agg: dict) -> str:
      items = agg.get('未归类样例') or []
      return '、'.join(f'{s["text"]}（{s["count"]}）' for s in items[:5]) or '—'

    other_n = int(et.get('other_n') or 0)
    rows53 = [
      ['「其他」事件名称',
       f'{other_n}（{_pct_text(_pct(other_n, total))}）',
       other_names,
       _yt(ctx, rule_advice[0]) or '—'],
      ['原因未归类',
       f'{int(cause.get("未归类") or 0)}（{_pct_text(cause.get("未归类占比"))}）',
       _samples(cause),
       _yt(ctx, rule_advice[1]) or '—'],
      ['处理结果未归类',
       f'{int(result.get("未归类") or 0)}（{_pct_text(result.get("未归类占比"))}）',
       _samples(result),
       _yt(ctx, rule_advice[2]) or '—'],
    ]
    out += _table(['归类缺口', '数量（占比）', '高频文本样例', '建议'],
                  rows53, col_widths=['15%', '12%', '28%', '45%'],
                  table_style='table-layout:fixed;font-size:8.5pt')
    advice = overall.get('advice') or []
    if advice:
      out += '<p class="sum-head">整体建议</p>'
      out += _bullets([_yt(ctx, s) for s in advice])
  return out + ctx.end(no)


def _r_root_cause(ctx: _Ctx, no: int) -> str:
  """第 10 章：详情列**由 spec.detail_columns 声明**（两类字段名不同）。

  刻意**不渲染** `details['note']`：那是工具的内部提示（"一次最多取 N 条"），给模型看的，
  不该出现在给管理层读的报告里（用户实测见到过）。

  周报取**本期全部工单**详情 → 3 列紧凑视图（`weekly_detail_columns`，每格截断 120 字）
  **排到文末附录**（表下注明条数与未取到数），本章只留一句指路；事件月报/年度代表单
  按（园区 × 专业）分桶轮询去重抽样最多 20 条（表下附抽样说明），其余工单月报仍是
  5 条代表单、全文列、留在本章。

  变更/问题/阈值三类在详情之后跑过 `quality.assess_details`：本章顶部加「详情质检」与
  「详情字段汇总」两张表，逐单表末尾加「质检」列。事件/故障未声明 quality_fields，行为不变。
  """
  weekly = is_weekly(ctx.stats)
  cols = (ctx.spec.weekly_detail_columns if weekly else ()) or ctx.spec.detail_columns
  items = (ctx.details or {}).get('rows', []) or []
  # 全国口径才有 `park`（`workflow` 按 `companyName` 回填）：前置园区列，否则保持不变。
  show_park = any(str(item.get('park') or '').strip() for item in items)

  def _with_park(cells: list, item: dict) -> list:
    if not show_park:
      return cells
    return [str(item.get('park') or '').strip() or '—'] + cells

  quality = (ctx.details or {}).get('quality') or {}
  q_rows = {r.get('ticketNo'): r for r in (quality.get('rows') or [])}
  show_q = bool(quality.get('n'))
  # 长文本归纳（阈值单）：有摘要用摘要，没有就显示全文（**不再截断加省略号**）；
  # 其他报告不声明该字段，仍走原来的 120 字截断。
  condense = tuple(getattr(ctx.spec, 'detail_condense_fields', ()) or ())
  condense_set = set(condense)
  summaries = (ctx.details or {}).get('summaries') or {}
  rows, failed, truncated = [], 0, False
  for item in items:
    f = item.get('fields') or {}
    cells = [f.get(c) for c in cols]
    if not cells or cells[0] in (None, ''):
      cells = [item.get('ticketNo', '')] + cells[1:]
    cells = ['—' if c in (None, '') else c for c in cells]
    if item.get('error'):
      failed += 1
      if weekly:              # 保留编号，让读者知道是哪一单没取到
        cells = [cells[0]] + ['（详情未取到）'] * (len(cells) - 1)
        if show_q:
          cells.append('—')
        rows.append(_with_park(cells, item))
        continue
    sums = summaries.get(str(item.get('ticketNo') or '')) or {}
    if weekly:
      rendered = []
      for col, c in zip(cols, cells):
        if sums.get(col):
          rendered.append(sums[col])
        elif col in condense_set:
          rendered.append(c)                  # 归纳不可用 → 原文全文，不截断
        else:
          truncated = truncated or len(str(c)) > _WEEKLY_CELL_CHARS
          rendered.append(_clip(c, _WEEKLY_CELL_CHARS))
      cells = rendered
    elif sums:                                # 月报不截断：有归纳就替换
      cells = [sums.get(col) or c for col, c in zip(cols, cells)]
    if show_q:
      marks = (q_rows.get(item.get('ticketNo')) or {}).get('flags') or []
      cells.append('、'.join(marks) if marks else '—')
    rows.append(_with_park(cells, item))
  if not rows:
    return ('<p class="note">本轮未能取到代表单的详情，根因原文不可得。</p>'
            + _high_level_block(ctx) + ctx.end(no))
  out = _quality_block(quality)
  head = (['园区'] if show_park else []) + list(cols) + (['质检'] if show_q else [])
  # 园区列内容短、后面三列是 120 字长文本 → 自动布局会把它压到「一个字一行」，单独禁止折行
  table = _table(head, rows, nowrap_cols=(0,) if show_park else ())
  if weekly:
    note = f'共 {len(items)} 条，按工单编号去重'
    if condense:
      note += f'；{"、".join(condense)} 由平台归纳（≤50 字），未能归纳的显示原文'
    if truncated:
      note += f'；超过 {_WEEKLY_CELL_CHARS} 字已截断'
    if failed:
      note += f'；{failed} 条未取到详情'
    # 周报是全量逐单列表（实测 178 行）：留在正文会把本章的质检/成因/要点挤到最后，
    # 统一移到文末附录，正文只留一句指路
    atitle = _yt(ctx, _APPENDIX_TITLE)
    ctx.appendix.append(('sec-appendix', atitle,
                         table + f'<p class="note">{note}。</p>'))
    out += (f'<p class="note">逐单详情（共 {len(items)} 条）'
            f'见文末附录「{atitle}」。</p>')
  else:
    out += table
    if (getattr(ctx.spec, 'ticket', '') == 'event'
            and (ctx.stats.get('window') or {}).get('period') in ('monthly', 'yearly')
            and items):
      out += (f'<p class="note">以上 {len(items)} 条为高频问题代表单，'
              '按（园区 × 专业）分桶轮询去重抽样，覆盖不同园区与专业。</p>')
  return out + _high_level_block(ctx) + _impact_detail_block(ctx) + ctx.end(no)


def _high_level_block(ctx: _Ctx) -> str:
  """年度 + 月度事件重点单（0–1 级）处置过程：分布统计 + 正文 Top10 + 附录全量。

  只在 `details['high_level']['available']` 为真时出现（周报、其它工单、
  取数失败都不出块）。数据来自 `impact.analyze_high_level`（服务端纯函数）。
  标题用 `h3.hl-sub`（带 `id="sec-high-level"`）：目录插子条目、PDF 侧边栏出二级书签。
  """
  hl = (getattr(ctx, 'details', None) or {}).get('high_level') or {}
  if not hl.get('available'):
    return ''
  rows = hl.get('rows') or []
  if not rows:
    return ''
  n = int(hl.get('n') or len(rows))
  missing = int(hl.get('missing_duration') or 0)
  out = f'<h3 class="hl-sub" id="sec-high-level">{_HIGH_LEVEL_HEAD}</h3>'
  lv_text = '、'.join(f'{r["类别"]} {r["单数"]} 单'
                     for r in hl.get('level_counts') or [])
  note = f'共 {n} 单' + (f'（{lv_text}）' if lv_text else '')
  note += f'；影响时长有效样本 {n - missing} 单'
  if missing:
    note += f'（{missing} 单影响时长未填或无法解析）'
  out += (f'<p class="note">{_e(note)}。按级别 0 级优先、影响时长降序排列；'
          f'正文展示前 {min(len(rows), _HIGH_LEVEL_TOP_N)} 单。</p>')
  causes = hl.get('causes') or {}
  ranked = sorted(((k, v) for k, v in causes.items()
                   if k not in ('可归类', '未归入')),
                  key=lambda kv: (-kv[1], kv[0]))
  dist = []
  for dim, group in (('级别', hl.get('level_counts')),
                     ('影响时长档位', hl.get('duration_bands')),
                     ('专业', hl.get('specialty')),
                     ('园区', hl.get('parks'))):
    parts = [f'{r.get("类别", "")} {r.get("单数", 0)}（{r.get("占比", "—")}）'
             for r in group or []]
    if parts:
      dist.append([dim, '、'.join(parts)])
  if ranked:
    dist.append(['成因归类（按单首命中）',
                 '、'.join(f'{k} {v}（{_pct_text(_pct(v, n))}）' for k, v in ranked)])
  if dist:
    out += _table(['维度', '分布'], dist, col_widths=['22%', '78%'])
  if ranked:
    out += (f'<p class="note">成因按详情原文归类、每单只计 1 次：可归类 '
            f'{causes.get("可归类", 0)} 单，未归入 {causes.get("未归入", 0)} 单。</p>')
  has_park = bool(hl.get('parks'))
  head = (['编号'] + (['园区'] if has_park else [])
          + ['事件名称', '级别', '影响时长', '原因', '处置过程', '处理结果'])

  def _cells(r: dict) -> list:
    cells = [r.get('编号') or '—', r.get('事件名称') or '—', r.get('级别') or '—',
             r.get('影响时长') or '—', r.get('原因摘要') or '—',
             r.get('过程摘要') or '—', r.get('结果摘要') or '—']
    if has_park:
      cells.insert(1, r.get('园区') or '—')
    return cells

  # 8 列（全国含「园区」）自动布局会把「处理结果」挤出页面右边界 —— 仿 _overdue_table
  # 显式给列宽 + 定宽布局（不传 nowrap：固定布局下 nowrap 会让长编号/法人主体名溢出单元格）
  if has_park:  # 编号 园区 事件名称 级别 影响时长 原因 处置过程 处理结果
    widths = ['9%', '10%', '14%', '4%', '6%', '15%', '21%', '21%']
  else:         # 编号 事件名称 级别 影响时长 原因 处置过程 处理结果
    widths = ['10%', '16%', '5%', '7%', '16%', '23%', '23%']
  style = 'table-layout:fixed;font-size:8.5pt'
  out += _table(head, [_cells(r) for r in rows[:_HIGH_LEVEL_TOP_N]],
                col_widths=widths, table_style=style)
  if len(rows) > _HIGH_LEVEL_TOP_N:
    full = _table(head, [_cells(r) for r in rows],
                  col_widths=widths, table_style=style)
    ctx.appendix.append((
      _HIGH_LEVEL_APPENDIX_ANCHOR, _HIGH_LEVEL_APPENDIX_TITLE,
      full + (f'<p class="note">共 {n} 单完整列表，'
              f'按级别 0 级优先、影响时长降序排列。</p>')))
    out += (f'<p class="note">共 {n} 单，完整列表见 '
            f'<a class="appendix-link" href="#{_HIGH_LEVEL_APPENDIX_ANCHOR}">'
            f'附录「重点单（0–1 级）完整处置过程」</a>。</p>')
  else:
    out += f'<p class="note">共 {n} 单，已全部列出。</p>'
  return out


def _impact_detail_block(ctx: _Ctx) -> str:
  """影响时长最长单的处置过程 + 成因归类（按单首命中）。

  只对声明了 `impact_fields` 的报告出现（当前仅事件单周报）：长时段单逐单看处置过程，
  成因归类用来做**整体归纳**（按单投票，不是关键词命中次数）。
  """
  imp = (ctx.details or {}).get('impact') or {}
  if not imp.get('available') or not is_weekly(ctx.stats):
    return ''
  out = ''
  tail = imp.get('long_tail') or []
  if tail:
    out += '<p class="sum-head">影响时长最长的处置过程</p>'
    out += _table(['编号', '事件名称', '级别', '影响时长', '原因', '处置过程', '处理结果'],
                  [[r['编号'], r['事件名称'], r['级别'], r['影响时长'], r['原因摘要'],
                    r['过程摘要'], r['结果摘要']] for r in tail])
  causes = imp.get('causes') or {}
  ranked = [(k, v) for k, v in causes.items() if k not in ('可归类', '未归入')]
  if ranked:
    ranked.sort(key=lambda kv: (-kv[1], kv[0]))
    out += '<p class="sum-head">成因归类（按单首命中）</p>'
    out += _table(['成因类别', '单数'], [[k, v] for k, v in ranked])
    out += (f'<p class="note">按详情原文归类，每单只计 1 次：可归类 {causes.get("可归类", 0)} 单，'
            f'未归入 {causes.get("未归入", 0)} 单。</p>')
  return out


def _r_change_type(ctx: _Ctx, no: int) -> str:
  """变更单专属：类型分布（计划/非计划/紧急）+ 类型×等级。"""
  ct = ctx.stats.get('change_type') or {}
  out = ctx.charts(no)
  rows = [[r['label'], r['count'], r.get('prev', 0),
           _delta_text(r['count'] - r.get('prev', 0)), f'{r["pct"]}%']
          for r in ct.get('rows') or []]
  if rows:
    out += _table([_yt(ctx, h) for h in ['变更类型', '本期', '上一期', '环比增减', '占比']], rows)
  bl = ct.get('by_level') or []
  if bl:
    out += '<p class="sum-head">类型 × 变更等级</p>'
    out += _table(['类型', '单数', '低风险', '中风险', '高风险', '高风险占比'],
                  [[r['类型'], r['单数'], r.get('低风险', 0), r.get('中风险', 0),
                    r.get('高风险', 0),
                    f'{r["高风险占比"]}%' if r.get('高风险占比') is not None else '—']
                   for r in bl])
  # 「各园区紧急变更占比」表已删（用户 2026-11-26：与第 5 章园区对比、第 7 章紧急占比重复）；
  # `by_park` 仍保留在 stats 里供解读层（narrate 的「紧急变更集中园区」）使用。
  return out + ctx.end(no)


def _r_flow(ctx: _Ctx, no: int) -> str:
  """变更单专属：阶段/状态快照 + 超时 + 异常/未关闭积压（单园区另有各环节耗时）。"""
  fl = ctx.stats.get('flow') or {}
  out = ctx.charts(no)
  # 阶段与状态是同一批单的两个视角（数字一一对应），合并成一张联合表，不再印两遍
  ss = [[r['阶段'], r['状态'], r['单数'], f'{r["占比"]}%'] for r in fl.get('stage_status') or []]
  if ss:
    out += '<p class="sum-head">阶段与状态（统计时点快照）</p>'
    out += _table(['阶段', '状态', '单数', '占比'], ss)
    out += ('<p class="note">阶段与状态都是当前时点快照、不是流转史；'
            '「延期中」等状态与阶段正交，故按两列联合呈现。</p>')

  # 「审批与验收」表已删：P50/P90/P95 在「各环节耗时」里同口径重复，只留最易被忽略的超时
  to = []
  for label, block in (('审批', fl.get('approve') or {}), ('验收', fl.get('accept') or {})):
    if block.get('timeout_base'):
      to.append(f'{label}超时 {block.get("timeout_n")} / {block.get("timeout_base")} 单'
                f'（{block.get("timeout_rate")}%）')
  if to:
    out += '<p class="note">' + '；'.join(to) + '。</p>'

  # 单园区专属（全国级没有这两个键 → 本章逐字不变）
  dur = fl.get('durations') or []
  if dur:
    out += '<p class="sum-head">各环节耗时</p>'
    # 前两列（环节、口径）可折行；后面是数值，不折行否则会被挤成「1.9 小/时」逐字断行
    out += _table(['环节', '口径', '可统计单数', 'P50', 'P90'],
                  [[r['环节'], r['口径'], r['可统计'], r.get('p50可读') or '—',
                    r.get('p90可读') or '—'] for r in dur], nowrap_from=2)
    out += ('<p class="note">关闭期没有时间戳，审批＋实施＋验收三段时间之和不等于「全流程」'
            '（中间的空闲与等待期未计入）；各环节口径不同，不可相加。</p>')

  # 「分等级时效（P50）」表已删：与图 13（各等级审批/实施/验收 P50）同源，9 个数一字不差
  # 「流程异常」表已整块删除（撤回/退回/延期中实际从未出现，驳回也不单列）

  op = fl.get('open') or {}
  out += (f'<p>统计期末仍未关闭的变更单共 <b>{op.get("n", 0)}</b> 单'
          f'（占 {op.get("rate")}%），其中已过计划结束时间 <b>{op.get("overdue_n", 0)}</b> 单。</p>'
          if op.get('rate') is not None
          else f'<p>统计期末仍未关闭的变更单共 <b>{op.get("n", 0)}</b> 单。</p>')
  if op.get('rows'):
    # 单园区报告的 `companyName` 为空（只有全国聚合才补）→ 不出空的园区列
    has_park = any(r.get('园区') for r in op['rows'])
    head = ['工单编号'] + (['园区'] if has_park else []) + ['项目名称', '当前阶段', '距计划结束']
    body = []
    for r in op['rows']:
      days = r.get('超期天数')
      if days is None:
        age = '—'
      elif days > 0:
        age = f'已超期 {_trim0(days)} 天'
      else:
        # days 恰为 0.0 时 `{-days:g}` 会印成「-0」（计划结束日 = 统计期末）；交给 `_trim0` 归一
        age = f'未到期（还剩 {_trim0(-days)} 天）'
      body.append(([r.get('ticketNo', '')] + ([r.get('园区', '')] if has_park else [])
                   + [r.get('项目名称', ''), r.get('阶段', ''), age]))
    out += _table(head, body)
  # 「审批最慢部门」表已删：第 5 章部门表已有各部的审批 P50，重复且易被读成两组不同口径
  return out + ctx.end(no)


def _r_schedule(ctx: _Ctx, no: int) -> str:
  """变更单专属（本报告重点）：计划 vs 实际时长、按时率、偏差分档、按类型/园区、最严重单。"""
  sc = ctx.stats.get('schedule') or {}
  out = ctx.charts(no)
  rows = []
  for label, key in (('计划时长', 'planned'), ('实际时长', 'actual')):
    d = sc.get(key) or {}
    rd = d.get('readable') or {}
    rows.append([label, rd.get('p50', '—'), rd.get('p90', '—'), rd.get('p95', '—'),
                 rd.get('max', '—')])
  out += _table(['时长口径', 'P50', 'P90', 'P95', '最长'], rows)

  sd = sc.get('start_delay') or {}
  out += ('<p>实际开始时间较计划开始时间：延迟 <b>{}</b> 单（占 {}%），'
          '延迟中位 {}、P90 {}。</p>').format(
    sd.get('late_n', 0), sd.get('late_rate') if sd.get('late_rate') is not None else '—',
    _human_minutes(sd.get('p50')), _human_minutes(sd.get('p90')))

  if sc.get('on_time_base'):
    out += (f'<p>按时完成 <b>{sc.get("on_time_n")}</b> / '
            f'<b>{sc.get("on_time_base")}</b> 单，按时率 '
            f'<b>{sc.get("on_time_rate")}%</b>；延迟 <b>{sc.get("late_n")}</b> 单'
            f'（{sc.get("late_rate")}%），提前完成 {sc.get("early_n")} 单。</p>')
  else:
    out += _yt(ctx, '<div class="callout">本周期计划结束或实施结束时间未回填，'
                    '没有可计算按时完成率的变更单。</div>')

  # 「完成时间偏差分档」表已删（用户 2026-11-27：两列多行的分布由其横轴图 `08_delay_hist`
  # 直接呈现，再列一张表只是重复；该类数据一律以图表达，不再出同源表）。

  # 「按变更类型的按时率」表已删（用户 2026-11-26：与本章按时率总句、各园区按时率表重复，
  # 类型维度的按时率信息量低），只留各园区一张。
  bp = sc.get('by_park') or []
  if bp:
    out += '<p class="sum-head">各园区按时率</p>'
    out += _table(['园区', '参与统计', '按时单数', '按时率'],
                  [[r['园区'], r['参与统计'], r['按时单数'], f'{r["按时率"]}%']
                   for r in bp])

  worst = sc.get('worst') or []
  if worst:
    out += '<p class="sum-head">延期最严重的变更单</p>'
    has_park = any(r.get('园区') for r in worst)     # 单园区报告不出空园区列
    out += _table(['工单编号'] + (['园区'] if has_park else []) + ['项目名称', '延期时长'],
                  [[r.get('ticketNo', '')] + ([r.get('园区', '')] if has_park else [])
                   + [r.get('项目名称', ''), r.get('延迟可读', '—')] for r in worst])
  return out + ctx.end(no)


# ==================== 问题工单专属渲染 ====================

def _r_level_stage(ctx: _Ctx, no: int) -> str:
  """问题单专属：级别 × 当前处理阶段（矩阵表 + 横向堆叠图）。"""
  ls = ctx.stats.get('level_stage') or {}
  stages = ls.get('stages') or []
  rows = ls.get('rows') or []
  out = ctx.charts(no)
  if rows and stages:
    out += _table(['问题级别'] + stages + ['合计'],
                  [[r['级别']] + [r.get(s, 0) for s in stages] + [r['合计']]
                   for r in rows])
  else:
    out += _yt(ctx, '<p class="note">本周期没有问题单，无级别与阶段分布。</p>')
  return out + ctx.end(no)


def _r_aging(ctx: _Ctx, no: int) -> str:
  """问题单专属：存量老化（仅未关闭）——分档、分位、园区结构与最老单。"""
  ag = ctx.stats.get('aging') or {}
  out = ctx.charts(no)
  if not ag.get('open_n'):
    out += '<p class="note">统计期末没有问题仍处于未关闭状态，无存量老化数据。</p>'
    return out + ctx.end(no)
  rd = ag.get('readable') or {}
  # 周报老化档位只到 7 天：超期口径由 compute 声明（3 天），月报仍是 30 天
  over_label = ag.get('over_label') or '超 30 天未关闭'
  over_n = ag.get('over_n', ag.get('over_30_n', 0))
  out += _table(['指标', '数值'], [
    ['期末未关闭', f'{ag["open_n"]} 单（占 {ag["rate"]}%）'],
    [over_label, f'{over_n} 单'],
    ['滞留时长 P50', rd.get('p50', '—')],
    ['滞留时长 P90', rd.get('p90', '—')],
    ['平均滞留', rd.get('mean', '—')],
    ['最长滞留', rd.get('max', '—')],
  ])
  bins = ag.get('bins') or []
  counts = ag.get('counts') or []
  if bins:
    out += '<p class="sum-head">未关闭问题滞留时长分档</p>'
    out += _table(['滞留档位', '问题单量'],
                  [[lab, n] for lab, n in zip(bins, counts)])
  old = ag.get('rows') or []
  if old:
    has_space = any(r.get('空间') for r in old)
    head = ['工单编号'] + (['空间'] if has_space else []) + ['问题名称', '当前阶段', '滞留天数']
    body = []
    for r in old[:5]:
      days = r.get('滞留天数')
      body.append([r.get('ticketNo', '')] + ([r.get('空间', '')] if has_space else [])
                  + [r.get('问题', ''), r.get('阶段', ''),
                     '—' if days is None else f'{_trim0(days)} 天'])
    out += '<p class="sum-head">滞留最久的未关闭问题</p>'
    out += _table(head, body)
  return out + ctx.end(no)


def _r_park_specialty(ctx: _Ctx, no: int) -> str:
  """问题单专属：园区 + 专业分布（单园区时不出空的园区表）。"""
  out = ctx.charts(no)
  park = ctx.stats.get('park') or []
  if park:
    rows = []
    for p in park:
      delta = p['count'] - p['prev']
      pct = ('持平' if not delta else
             _pct_text(delta / p['prev'] * 100, signed=True) if p['prev'] else '—')
      rows.append([p['name'], p['count'], p['prev'], _delta_text(delta), pct, f'{p["pct"]}%'])
    out += _table([_yt(ctx, h) for h in ('园区', '本期', '上一期', '环比', '环比幅度', '占比')],
                  rows)
  else:
    out += '<p class="note">本次统计范围为单个园区，无跨园区对比数据。</p>'
  sp = ctx.stats.get('specialty') or []
  if sp:
    out += '<p class="sum-head">各专业问题单量</p>'
    out += _specialty_table(ctx)
  return out + ctx.end(no)


def _r_problem_objects(ctx: _Ctx, no: int) -> str:
  """问题单专属：涉及设备/系统 Top10（自由文本切分，非结构化字段）。"""
  ob = ctx.stats.get('problem_objects') or {}
  rows = ob.get('rows') or []
  out = ctx.charts(no)
  if rows:
    out += _table(['涉及设备/系统', '涉及问题单量'],
                  [[r['name'], r['count']] for r in rows])
    out += (f'<p class="note">共识别 {ob.get("classes", 0)} 个对象；'
            f'{ob.get("covered_n", 0)} 单填写了该字段，'
            f'{ob.get("blank_n", 0)} 单未填写。同一张单的多个对象分别计数，'
            f'合计可大于问题单量。</p>')
  else:
    out += _yt(ctx, '<p class="note">本周期问题单均未填写「涉及设备/系统」，无该维度数据。</p>')
  return out + ctx.end(no)


def _r_entry_lag(ctx: _Ctx, no: int) -> str:
  """问题单专属：录入及时性（建单 − 发生），负值与缺失单独计数。"""
  el = ctx.stats.get('entry_lag') or {}
  out = ctx.charts(no)
  rd = el.get('readable') or {}
  out += _table(['指标', '数值'], [
    ['可统计录入滞后的单量', f'{el.get("valid", 0)} 单'],
    ['负滞后（补录/脏数据）', f'{el.get("invalid_n", 0)} 单（已剔除）'],
    ['时间缺失', f'{el.get("missing_n", 0)} 单'],
    ['录入滞后 P50', rd.get('p50', '—')],
    ['录入滞后 P90', rd.get('p90', '—')],
    ['平均录入滞后', rd.get('mean', '—')],
    ['最长录入滞后', rd.get('max', '—')],
  ])
  bins = el.get('bins') or []
  counts = el.get('counts') or []
  if bins:
    out += '<p class="sum-head">录入滞后分档</p>'
    out += _table(['滞后档位', '问题单量'], [[lab, n] for lab, n in zip(bins, counts)])
  return out + ctx.end(no)


# ==================== 阈值工单专属渲染 ====================

def _r_threshold_intent(ctx: _Ctx, no: int) -> str:
  """阈值单专属：调整意图（固定关键词归类，未识别单独陈列）。"""
  it = ctx.stats.get('intent') or {}
  rows = it.get('rows') or []
  out = ctx.charts(no)
  if rows:
    out += _table([_yt(ctx, h) for h in ('调整意图', '本期', '上一期', '占比')],
                  [[r['label'], r['count'], r.get('prev', 0), f'{r["pct"]}%']
                   for r in rows])
  ip = ctx.stats.get('intent_park') or {}
  if ip.get('intents') and ip.get('parks'):
    out += '<p class="sum-head">调整意图 × 园区</p>'
    out += _table(['调整意图'] + list(ip['parks']),
                  [[label] + list(matrix_row)
                   for label, matrix_row in zip(ip['intents'], ip['matrix'])])
  if it.get('unrecognized_n'):
    out += (f'<p class="note">另有 {it["unrecognized_n"]} 单的问题名称无法按固定关键词'
            f'归类，已记入「未识别」，报告不做推断。</p>')
  return out + ctx.end(no)


def _r_threshold_scope(ctx: _Ctx, no: int) -> str:
  """阈值单专属：专业分布 + 发起人集中度。"""
  out = ctx.charts(no)
  sp = ctx.stats.get('specialty') or []
  if sp:
    out += _specialty_table(ctx)
  ini = ctx.stats.get('initiator') or {}
  top = ini.get('top') or []
  if top:
    out += '<p class="sum-head">发起人 Top10</p>'
    out += _table(['发起人', '单量', '占比'],
                  [[r['name'], r['count'], f'{r["pct"]}%'] for r in top])
    out += (f'<p class="note">共 {ini.get("classes", 0)} 位发起人，首位占比 '
            f'{ini.get("top_share", 0)}%'
            + (f'；{ini["unknown_n"]} 单未能解析发起人姓名，记入「未标注」。'
               if ini.get('unknown_n') else '。') + '</p>')
  ii = ctx.stats.get('initiator_intent') or {}
  if ii.get('initiators') and ii.get('intents'):
    out += '<p class="sum-head">主要发起人 × 调整意图（Top5）</p>'
    out += _table(['发起人'] + list(ii['intents']),
                  [[name] + list(matrix_row)
                   for name, matrix_row in zip(ii['initiators'], ii['matrix'])])
  return out + ctx.end(no)


def _r_hot_items(ctx: _Ctx, no: int) -> str:
  """阈值单专属：热点调整对象 + 批量规模（口径＝名称并列对象片段数）。"""
  hot = ctx.stats.get('hot_items') or {}
  bt = ctx.stats.get('batch') or {}
  out = ctx.charts(no)
  rows = hot.get('rows') or []
  if rows:
    out += _table(['调整对象（问题名称）', '单量', '占比'],
                  [[r['name'], r['count'], f'{r["pct"]}%'] for r in rows])
    out += (f'<p class="note">共 {hot.get("classes", 0)} 个不同的调整对象名称；'
            f'{hot.get("blank_n", 0)} 单名称为空已剔除。</p>')
  out += '<p class="sum-head">批量规模（名称片段数）</p>'
  out += _table(['指标', '数值'], [
    ['可统计的单量', f'{bt.get("valid", 0)} 单'],
    ['片段数 P50', str(bt.get('p50') if bt.get('p50') is not None else '—')],
    ['最大片段数', str(bt.get('max', 0))],
  ])
  hist = bt.get('hist') or {}
  if hist.get('labels'):
    out += _table(['片段数档位', '阈值单量'],
                  [[lab, n] for lab, n in zip(hist['labels'], hist['counts'])])
  out += ('<p class="note">该口径是问题名称里按标点并列的对象片段数，'
          '用于区分"逐项微调"与"整批调整"，不是设备精确台数。</p>')
  return out + ctx.end(no)


def _r_lead_time(ctx: _Ctx, no: int) -> str:
  """阈值单专属：计划提前期（计划开始 − 创建）。"""
  ld = ctx.stats.get('lead') or {}
  rd = ld.get('readable') or {}
  out = ctx.charts(no)
  out += _table(['指标', '数值'], [
    ['可统计提前期的单量', f'{ld.get("valid", 0)} 单'],
    ['负提前期（补录/脏数据）', f'{ld.get("invalid_n", 0)} 单（已剔除）'],
    ['时间缺失', f'{ld.get("missing_n", 0)} 单'],
    ['提前期 P50', rd.get('p50', '—')],
    ['提前期 P90', rd.get('p90', '—')],
    ['平均提前期', rd.get('mean', '—')],
    ['最长提前期', rd.get('max', '—')],
  ])
  hist = ld.get('hist') or {}
  if hist.get('labels'):
    out += '<p class="sum-head">计划提前期分档</p>'
    out += _table(['提前期档位', '阈值单量'],
                  [[lab, n] for lab, n in zip(hist['labels'], hist['counts'])])
  return out + ctx.end(no)


def _r_execution(ctx: _Ctx, no: int) -> str:
  """阈值单专属：执行达成（按时率、开始偏差、计划/实际时长、按专业）。"""
  ex = ctx.stats.get('execution') or {}
  out = ctx.charts(no)
  rows = []
  for label, key in (('计划实施时长', 'planned'), ('实际实施时长', 'actual')):
    d = ex.get(key) or {}
    rd = d.get('readable') or {}
    rows.append([label, rd.get('p50', '—'), rd.get('p90', '—'), rd.get('max', '—')])
  out += _table(['时长口径', 'P50', 'P90', '最长'], rows)

  if ex.get('on_time_base'):
    out += (f'<p>按时执行 <b>{ex.get("on_time_n")}</b> / '
            f'<b>{ex.get("on_time_base")}</b> 单，按时率 '
            f'<b>{ex.get("on_time_rate")}%</b>（实施结束不晚于计划结束）。</p>')
  else:
    out += _yt(ctx, '<div class="callout">本周期计划结束或实施结束时间未回填，'
                    '没有可计算按时执行率的阈值单。</div>')

  sd = ex.get('start_delay') or {}
  if sd.get('late_rate') is not None:
    out += (f'<p>实际开始晚于计划开始 <b>{sd.get("late_n")}</b> 单'
            f'（占 {sd.get("late_rate")}%），延迟中位 {_human_minutes(sd.get("p50"))}、'
            f'P90 {_human_minutes(sd.get("p90"))}。</p>')
  hist = sd.get('hist') or []
  if hist:
    out += '<p class="sum-head">实际开始相对计划开始的偏差分档</p>'
    out += _table(['偏差档位', '阈值单量'], [[r['档位'], r['单数']] for r in hist])

  bs = ex.get('by_specialty') or []
  if bs:
    out += '<p class="sum-head">各专业按时执行率</p>'
    out += _table(['专业', '参与统计', '按时单数', '按时率'],
                  [[r['专业'], r['参与统计'], r['按时单数'],
                    '—' if r.get('按时率') is None else f'{r["按时率"]}%'] for r in bs])
  return out + ctx.end(no)


def _r_threshold_flow(ctx: _Ctx, no: int) -> str:
  """阈值单专属：当前阶段/状态快照 + 未关闭积压（超期只计正天数）。"""
  fl = ctx.stats.get('threshold_flow') or {}
  out = ctx.charts(no)
  stage = [[r['label'], r['count'], f'{r["pct"]}%'] for r in fl.get('stage') or []]
  status = [[r['label'], r['count'], f'{r["pct"]}%'] for r in fl.get('status') or []]
  if stage:
    out += '<p class="sum-head">阶段分布（统计时点快照）</p>'
    out += _table(['阶段', '单数', '占比'], stage)
  if status:
    out += '<p class="sum-head">状态分布（统计时点快照）</p>'
    out += _table(['状态', '单数', '占比'], status)

  op = fl.get('open') or {}
  out += (f'<p>统计期末仍未关闭的阈值单共 <b>{op.get("n", 0)}</b> 单'
          f'（占 {op.get("rate")}%），其中已过计划结束时间 <b>{op.get("overdue_n", 0)}</b> 单；'
          f'另有驳回 <b>{fl.get("rejected_n", 0)}</b> 单、审批中 '
          f'<b>{fl.get("pending_approval_n", 0)}</b> 单。</p>')
  if op.get('rows'):
    has_space = any(r.get('空间') for r in op['rows'])   # 单园区报告不出空园区列
    head = ['工单编号'] + (['空间'] if has_space else []) + ['项目名称', '当前阶段', '距计划结束']
    body = []
    for r in op['rows']:
      days = r.get('超期天数')
      if days is None:
        age = '—'
      elif days > 0:
        age = f'已超期 {_trim0(days)} 天'
      else:
        age = f'未到期（还剩 {_trim0(-days)} 天）'
      body.append([r.get('ticketNo', '')] + ([r.get('空间', '')] if has_space else [])
                  + [r.get('项目名称', ''), r.get('阶段', ''), age])
    out += _table(head, body)
  return out + ctx.end(no)


def _action_trend_table(ctx: _Ctx) -> str:
  """「基于历史数据的趋势参考」：真实指标 + 评分（纯 stats 确定性，0 LLM）。

  **只在有解读时输出**（`ctx.narr` 非空）—— e2e 快照在无 narr 时保持原输出逐字不变。
  每维并列真实数据与评分（进度条 + 上一期刻度线 + 变化箭头），只陈述已发生的变化、
  不做外推（口径与报告定位一致）。e2e 数据集的 scorecard 行不带原始数据键时显示 `—`。
  """
  stats = ctx.stats or {}
  y = _is_yearly_report(ctx)
  rows = []
  unit = getattr(ctx.spec, 'count_unit', '起')
  total, prev_total = stats.get('total'), stats.get('prev_total')
  if total is not None and prev_total is not None:
    mom = stats.get('mom') or {}
    delta, pct = mom.get('delta'), mom.get('pct')
    change = _delta_text(delta) if delta is not None else '—'
    if delta is not None and pct is not None:
      change += f'（{_pct_text(pct, signed=True)}）'
    rows.append('<td>' + _e(f'单量（{unit}）') + '</td>'
                + f'<td>{_e(f"{prev_total} {unit}")}</td>'
                + f'<td>{_e(f"{total} {unit}")}</td>'
                + ('' if y else '<td>—</td>'
                   + f'<td>{_e(change)}</td>'))
  for row in (stats.get('scorecard') or {}).get('rows') or []:
    try:
      cur_val, prev_val = float(row['本期']), float(row['上一期'])
    except (KeyError, TypeError, ValueError):
      continue
    delta = cur_val - prev_val
    cur_s, prev_s = _score_text(cur_val), _score_text(prev_val)
    cur_p = max(0.0, min(100.0, cur_val))
    prev_p = max(0.0, min(100.0, prev_val))
    bar = (f'<span class="trk"><span class="fl" style="width:{_trim0(cur_p)}%">'
           f'</span><span class="mk" style="left:{_trim0(prev_p)}%"></span></span>'
           f'{_e(prev_s)} → {_e(cur_s)}')
    if abs(delta) < 1e-9:
      change_html = '持平'
    elif delta > 0:
      change_html = (f'<span style="color:#2a9d6e;font-weight:700">↑ '
                     f'{_e(_score_text(delta))}</span>')
    else:
      change_html = (f'<span style="color:#cb2920;font-weight:700">↓ '
                     f'{_e(_score_text(abs(delta)))}</span>')
    cur_raw = row.get('本期数据') or '—'
    prev_raw = row.get('上一期数据') or '—'
    rows.append('<td>' + _e(row.get('维度', '')) + '</td>'
                + f'<td>{_e(prev_raw)}</td>'
                + f'<td>{_e(cur_raw)}</td>'
                + ('' if y else f'<td>{bar}</td><td>{change_html}</td>'))
  if not rows:
    return ''
  cells = ''.join('<tr>' + ''.join(row) + '</tr>' for row in rows)
  prev = ' ~ '.join((stats.get('window') or {}).get('prev') or [])
  scope = f'（{_e(prev)}）' if prev else ''
  heads = ('<th style="width:20%">维度</th>'
           + ('<th>去年数据</th><th>本年数据</th>' if y
              else '<th>上一期数据</th><th>本期数据</th>'
                   '<th style="width:22%">评分（上一期 → 本期）</th><th>评分变化</th>'))
  return ('<p class="panel-head">基于历史数据的趋势参考</p>'
          '<table class="act-table trend"><thead><tr>'
          f'{heads}'
          f'</tr></thead><tbody>{cells}</tbody></table>'
          + _yt(ctx, f'<p class="note">与上一期{scope}同口径对比，仅陈述已发生的变化，'
                      '未做外推。</p>'))


def _r_action(ctx: _Ctx, no: int) -> str:
  """「综合评价与改进方向」：五段式（2026-12-17 按 DcOps 报告范式重做）——
  ① 综合总评（LLM `总体评价`，浅蓝面板）→ ② 核心优势（年度事件报告优先用模型
  在行动计划 JSON 里输出的「核心优势」润色条目；无 LLM / LLM 失败回退平台确定性
  `highlights` 要点列表，无 LLM 也照出，绿面板）→ ③ 重点改进方向（分「运维流程与机制」
  `流程改进` / 「事件内容与详情」`内容改进` 两块，各一张表：改进方向｜具体建议｜
  预期收益｜时限；年度每项带「总体/细化」层级徽标）→ ④ 基于历史数据的趋势参考
  （上一期 vs 本期，仅在有解读时输出）→ ⑤ 综合结论（LLM `综合结论`，浅蓝面板）。

  空段不出；某类为空不出那一块；两类都空在原位置留一句 `.note`；全空仍是这句。
  旧 narr 只有单个 `行动计划` 数组时走 legacy 路径：单块、无子标题、逐字不变。
  """
  narr = ctx.narr or {}
  highlights = (ctx.details or {}).get('highlights') or {}
  sentences = list(highlights.get('sentences') or [])
  if not sentences and highlights.get('summary'):     # 兼容只给 summary 的调用方
    sentences = [s.strip() for s in str(highlights['summary']).split('。') if s.strip()]
  # 年度事件报告：模型在行动计划 JSON 里输出的「核心优势」优先，缺省回退平台确定性句
  strengths = [str(s).strip() for s in (narr.get('核心优势') or []) if str(s).strip()]
  overall = narr.get('总体评价') or ''
  conclusion = narr.get('综合结论') or ''
  flow_items = narr.get('流程改进')
  content_items = narr.get('内容改进')
  legacy = flow_items is None and content_items is None
  if legacy:
    flow_items = narr.get('行动计划') or []
    content_items = []
  flow_items = list(flow_items or [])
  content_items = list(content_items or [])
  note = _yt(ctx, '<p class="note">本期各维度未发现需要专项干预的项。</p>')

  parts = []
  # ① 综合总评（先说积极方向，再写需关注方向）
  if overall:
    parts.append('<p class="panel-head">综合总评</p>'
                 f'<div class="sum-panel"><p>{_md(overall)}</p></div>')
  # ② 核心优势：要点列表（模型润色优先；无 LLM / LLM 失败回退平台确定性句）
  if strengths:
    lis = ''.join(
      f'<li>{_md(s.rstrip("。；;. "))}。</li>' for s in strengths)
    parts.append('<p class="panel-head ph-green">核心优势</p>'
                 f'<div class="sum-panel green"><ul>{lis}</ul></div>')
  elif sentences:
    lis = ''.join(f'<li>{_md(s)}。</li>' for s in sentences)
    parts.append('<p class="panel-head ph-green">核心优势</p>'
                 f'<div class="sum-panel green"><ul>{lis}</ul></div>')
  # ③ 重点改进方向：流程类 / 内容类各一张表（改进方向 | 具体建议 | 预期收益 | 时限）
  yearly = _is_yearly_report(ctx)
  if is_weekly(ctx.stats):
    timeboxes = (('P0', '立即执行'), ('P1', '本周完成'), ('P2', '下周完成'))
  elif yearly:
    timeboxes = (('P0', '立即执行'), ('P1', '本季度完成'), ('P2', '下一年度规划'))
  else:
    timeboxes = (('P0', '立即执行'), ('P1', '本月完成'), ('P2', '下季度完成'))
  labels = dict(timeboxes)

  def _rows(items) -> list[str]:
    out = []
    for pri, _ in timeboxes:
      for a in items:
        if a.get('优先级') != pri:
          continue
        resp = a.get('责任维度', '') or ''
        direction = a.get('改进方向') or resp or '—'
        badge = ('<span class="lvl">总体</span>'
                 if yearly and not legacy and a.get('层级') == '总体' else '')
        dir_html = badge + _e(direction) + (
          f'<span class="meta">{_e(resp)}</span>' if resp and resp != direction else '')
        eta = f'{pri}｜{labels[pri]}'
        if a.get('时限'):
          eta += f'<br><span class="meta">{_e(a["时限"])}</span>'
        out.append(f'<tr><td class="dir">{dir_html}</td>'
                   f'<td>{_md(a.get("行动项", ""))}</td>'
                   f'<td>{_md(a.get("预期收益", "")) or "—"}</td>'
                   f'<td class="eta">{eta}</td></tr>')
    return out

  def _table(rows: list[str]) -> str:
    return ('<table class="act-table improve"><thead><tr>'
            '<th style="width:16%">改进方向</th><th style="width:46%">具体建议</th>'
            '<th style="width:24%">预期收益</th><th style="width:14%">时限</th>'
            '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table>')

  if legacy:
    legacy_rows = _rows(flow_items)
    if legacy_rows:
      parts.append('<p class="panel-head ph-orange">重点改进方向</p>'
                   + _table(legacy_rows))
    else:
      parts.append(note)
  else:
    flow_rows = _rows(flow_items)
    content_rows = _rows(content_items)
    if flow_rows or content_rows:
      block = '<p class="panel-head ph-orange">重点改进方向</p>'
      if flow_rows:
        block += '<p class="act-sub">一、运维流程与机制</p>' + _table(flow_rows)
      if content_rows:
        block += '<p class="act-sub">二、事件内容与详情</p>' + _table(content_rows)
      parts.append(block)
    else:
      parts.append(note)
  # ④ 基于历史数据的趋势参考（仅在有解读时输出，保 e2e 无 narr 快照）
  if ctx.narr:
    trend_html = _action_trend_table(ctx)
    if trend_html:
      parts.append(trend_html)
  # ⑤ 综合结论（收束定位一句）
  if conclusion:
    parts.append('<p class="panel-head">综合结论</p>'
                 f'<div class="sum-panel"><p>{_md(conclusion)}</p></div>')
  return ''.join(parts)


def _r_risk_analysis(ctx: _Ctx, no: int) -> str:
  """「质量与风险分析」：确定性分级表（**无 LLM**），给改进项一个数据依据。

  2026-10-29 起质量指标不再单独成章（它与风险分析是同一组指标的两份视图，用户明确指出
  重复）→ 本章一张表同时给「指标 / 本期表现 / 口径 / 等级 / 判据 / 建议排查方向」，
  质量行**恒列**（未达阈值等级记「—」，指标值不隐藏）。故障单的「现存风险清单」原本在
  另一章，现作为本章第二张子表。数据全空才只留一句说明。
  """
  risk = (ctx.details or {}).get('risk_analysis') or {}
  rows = risk.get('rows') or []
  if not rows:
    return _yt(ctx, '<p class="note">本期各项指标均未达到中风险阈值，'
                    '未发现需要专项排查的风险项。</p>')
  action_no = (ctx.spec.roles.index('action') + 1
               if 'action' in ctx.spec.roles else no + 1)
  out = _yt(ctx, '<p class="note"><b>本期风险等级：'
                 f'{_e(risk.get("overall") or "—")}</b>。等级由平台按表中判据确定性计算'
                 '（取自本期统计；未达中风险阈值的项等级记「—」，指标值照常给出）；'
                 f'每项给出建议排查方向，第 {action_no} 章的改进项据此展开。</p>')
  head = ''.join(f'<th>{_e(_yt(ctx, h))}</th>'
                 for h in ('指标', '本期表现', '口径', '等级', '判据', '建议排查方向'))
  body = ''.join(
    '<tr>'
    + ''.join(f'<td>{_e(c)}</td>' for c in (r['风险项'], r['本期表现'],
                                            r.get('口径') or '—'))
    + ('<td><b>高</b></td>' if r['等级'] == '高' else f'<td>{_e(r["等级"])}</td>')
    + ''.join(f'<td>{_e(c)}</td>' for c in (r['判据'], r['建议排查方向']))
    + '</tr>' for r in rows)
  out += f'<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'
  rrows = []
  for r in (ctx.stats.get('risk') or {}).get('rows') or []:
    reps = '、'.join(r.get('代表工单') or []) or '—'
    rrows.append([r['风险'], r['单数'], r['口径'], reps])
  if rrows:
    out += '<p class="sum-head">现存风险清单（代表工单）</p>'
    out += _table(['风险类型', '单数', '口径', '代表工单'], rrows)
  out += '<p class="note">数据里没有误报/自愈/确认标记，故不提供误报率、自愈率等指标。</p>'
  return out + ctx.end(no)


# ---- 合并版通报质量章（变更通知合规审查 / 负责人职级匹配 / 通知报文质量） ----
# 数据唯一来源是 `stats['notice']`（由 `change_notice.collect_notice_stats` 注入），
# 全部**确定性渲染、0 次 LLM**（这些角色没有 `_BRIEFS`，解读层自动跳过）。
# 数据缺失只出占位说明，绝不让整份报告失败。

_NOTICE_DETAIL_HEADERS = ('园区', '数据中心', '工单号', '维护事项', '规则', '明细',
                          '计划开始', '实际结束', '消息时间')

# 变更等级不符合清单（负责人职级低于该变更等级要求）的列 + 固定列宽（%）。
# 必须用 `table-layout:fixed` 分列宽：否则「维护事项」的长文本会吃掉全部宽度，
# 把园区/负责人等短列挤成一字竖排（2026-11-26 实测）。宽度之和 = 100%。
_LEVEL_MATCH_COLS = (
  ('园区', '园区', '7%'), ('类型', '变更类型', '10%'), ('变更等级', '变更等级', '10%'),
  ('工单号', '工单号', '19%'), ('维护事项', '维护事项', '26%'),
  ('负责人', '现场负责人', '9%'), ('人员等级', '现场负责人等级', '10%'),
  ('时间', '消息时间', '9%'),
)


def _level_match_table(rows: list[dict]) -> str:
  cols = _LEVEL_MATCH_COLS
  colgroup = '<colgroup>' + ''.join(f'<col style="width:{w}">' for _, _, w in cols) + '</colgroup>'
  head = ''.join(f'<th>{_e(h)}</th>' for h, _, _ in cols)
  body = ''.join(
    '<tr>' + ''.join(f'<td>{_e(r.get(k, ""))}</td>' for _, k, _ in cols) + '</tr>'
    for r in rows)
  return (f'<table style="table-layout:fixed">{colgroup}'
          f'<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>')


def _fraction_pct(value) -> str:
  """0–1 比例 → 百分比文本；None（无分母）→ '—'。"""
  if value is None:
    return '—'
  return f'{float(value) * 100:.1f}%'


def _notice_missing() -> str:
  return ('<p class="note">本次未取到变更通知合规数据（群消息为空或解析失败），'
          '本章无可用数据；工单侧各章不受影响。</p>')


def _notice_detail_table(rows: list[dict]) -> str:
  return _table(list(_NOTICE_DETAIL_HEADERS),
                [[r.get(h, '') for h in _NOTICE_DETAIL_HEADERS] for r in rows])


def _r_notice_compliance(ctx: _Ctx, no: int) -> str:
  """第 12 章「变更通报质量」：通知合规审查 + 负责人职级匹配 + 通知报文质量。

  原三章（第 12/13/14）合并为一章、三者作小节（用户 2026-11-27：同属一个维度、分三章割裂）。
  ① 合规率 + 规则命中表 + 各园区合规对比；② 负责人职级匹配；③ 报文完整率 + 时段/园区×规则
  两图 + 原因/影响关键词分类。**每段各自判空、缺数据只跳过本小节**，不整章消失。子标题沿用
  `sum-head` 样式（`h3` 不进目录书签体系）。全部确定性渲染、无 LLM。
  """
  notice = ctx.stats.get('notice') or {}
  if not notice:
    return _notice_missing()
  out = ''

  # ---- 小节一：通知合规审查 ----
  comp = (notice.get('quality') or {}).get('compliance') or {}
  if comp.get('total'):
    total = comp['total']
    compliant = comp.get('compliant_events') or 0
    out += (f'<p>本期共 <b>{total}</b> 条变更通知，无任何不合规通知 <b>{compliant}</b> 条，'
            f'合规率 <b>{_fraction_pct(comp.get("compliance_rate"))}</b>。'
            '合规与否按下列规则逐条判定：缺数据判「无法判定」，不臆造、不计入不合规。</p>')
    rule_rows = []
    for r in comp.get('rules') or []:
      denom = r['violations'] + r['undetermined'] + r['compliant']
      rule_rows.append([r['title'], r['violations'], r['undetermined'], r['compliant'],
                        _fraction_pct(r['compliant'] / denom if denom else None)])
    out += _table(['判定规则', '违规次数', '无法判定', '合规', '合规率'], rule_rows)
    parks = comp.get('by_park') or []
    if parks:
      out += '<p class="sum-head">各园区合规对比</p>'
      out += _table(['园区', '合规', '不合规', '合规率'],
                    [[p['park'], p['compliant'], p['violation'],
                      _fraction_pct(p['compliant'] / (p['compliant'] + p['violation'])
                                    if (p['compliant'] + p['violation']) else None)]
                     for p in parks])

  # ---- 小节二：负责人职级匹配 ----
  match = (notice.get('quality') or {}).get('match') or {}
  by = match.get('by') or []
  if by:
    m_total = sum(int(b.get('count') or 0) for b in by)
    matched = int(match.get('matched') or 0)
    out += '<p class="sum-head">负责人职级匹配</p>'
    out += ('<p class="note">按变更等级核对负责人职级：低风险变更应由初级及以上人员负责，'
            '中风险、高风险与紧急变更应由中级及以上人员负责；负责人为多人时按最高职级判定，'
            '未评级或缺职级信息判「无法判定」。</p>')
    out += _pair_table('判定结果', '变更量', [[b['label'], b['count']] for b in by])
    out += (f'<p>可判定 <b>{matched}</b> 条（符合 + 不符合），符合率 '
            f'<b>{match.get("rate", "—")}</b>；剩余 {m_total - matched} 条因负责人未评级'
            '或无职级信息，无法判定。</p>')
    viol = match.get('violations') or []
    if viol:
      ctx.appendix.append(('sec-level-match-appendix', '附录　变更等级不符合清单',
                           _level_match_table(viol)))
      out += (f'<p class="note">「不符合」共 {len(viol)} 条（负责人职级低于该变更等级要求），'
              '完整清单见 <a href="#sec-level-match-appendix">'
              '附录「变更等级不符合清单」</a>。</p>')

  # ---- 小节三：通知报文质量 ----
  quality = notice.get('quality') or {}
  bottleneck = notice.get('bottleneck') or {}
  q = ''
  comp_rows = quality.get('completeness') or []
  if comp_rows:
    q += '<p class="sum-head">报文字段完整率</p>'
    q += _table(['字段', '已填', '缺失', '缺失率'],
                [[c['label'], c['present'], c['missing'], c['missing_rate']]
                 for c in comp_rows])
  # 两张图：数据在 `stats['notice']` 才出（`requires_key='notice'`），缺失不留占位
  q += ctx.chart(no, 'chart_hour')
  q += ctx.chart(no, 'chart_park_rule')
  for title, key, head in (('变更原因分类', 'reason', '原因分类'),
                           ('影响范围分类', 'scope', '影响范围分类')):
    blk = bottleneck.get(key) or {}
    rows = blk.get('rows') or []
    if not rows:
      continue
    sample = blk.get('sample') or 0
    q += (f'<p class="sum-head">{_e(title)}'
          f'（按报文文本归类，样本量 {sample}）</p>')
    q += _pair_table(head, '变更量', [[r['label'], r['count']] for r in rows])
  detail = (quality.get('compliance') or {}).get('detail_rows') or []
  if detail and getattr(ctx.spec, 'notice_appendix', True):
    ctx.appendix.append(('sec-notice-appendix', '附录　不合规明细清单',
                         _notice_detail_table(detail)))
    q += (f'<p class="note">本期共 {len(detail)} 条不合规明细，完整清单见 '
          '<a href="#sec-notice-appendix">附录「不合规明细清单」</a>。</p>')
  elif detail:
    q += _notice_detail_table(detail)
  if q:
    out += '<p class="sum-head">通知报文质量</p>' + q
  return out + ctx.end(no)


def _r_guide(ctx: _Ctx, no: int) -> str:
  """「报告导读」：1.1 报告范围与统计周期 / 1.2 关键术语快速释义（确定性，0 次 LLM）。"""
  spec = ctx.spec
  win = ctx.stats.get('window') or {}
  cur_win = ' ~ '.join(win.get('cur') or [])
  prev_win = ' ~ '.join(win.get('prev') or [])
  out = f'<h3>{no}.1 报告范围与统计周期</h3>'
  out += _table(['项目', '值'], [
    ['统计范围', win.get('scope') or '—'],
    ['统计窗口', cur_win],
    ['同比基准窗口', prev_win],
    ['参与统计的记录数', f'{ctx.stats["total"]} 条'],
    ['数据来源', spec.data_source],
  ])
  out += f'<h3>{no}.2 关键术语快速释义</h3>'
  terms = [(t, _YEARLY_TERM_OVERRIDE.get(t) or _period_text('yearly', TERM_GLOSSARY[t]))
           for t in spec.glossary if t in TERM_GLOSSARY]
  if terms:
    out += _table(['术语', '释义'], [[t, d] for t, d in terms])
  if spec.unavailable:
    out += f'<p class="note">{_md(spec.unavailable[0])}</p>'
  return out


def _r_structure(ctx: _Ctx, no: int) -> str:
  """「工单多维结构分布」（年度合并章）：5.1 事件级别 / 5.2 专业 / 5.3 园区与分部。

  去重（仅年度事件，2026-12-19）：「各专业总量」表与结构占比表的「专业」块同源 → 删；
  5.3 园区表与结构占比表的「园区」块同列（只少环比幅度）→ 有结构占比表就不出旧表；
  5.1 级别时长表不再重复「单数/占比」（已在结构占比表与级别环形图里）。
  图文穿插（2026-12-19 用户要求）：每张图紧接它的解释表/说明，不再图一组、表一组。
  """
  is_yearly_event = _is_yearly_report(ctx) and ctx.spec.ticket == 'event'
  if is_yearly_event:
    out = f'<h3>{no}.1 事件级别分布</h3>'
    out += ctx.chart(no, 'level')
    out += ctx.chart(no, 'mix_shift')
    out += _mix_shift_block(ctx, '等级')
    out += ctx.chart(no, 'level_duration')
    out += _level_duration_table(ctx, heading='<p class="sum-head">级别 × 验收时长</p>',
                                 show_counts=False)
    out += f'<h3>{no}.2 专业结构分布</h3>'
    out += _mix_shift_block(ctx, '专业')
    out += f'<h3>{no}.3 园区与分部结构分布</h3>'
    if ctx.stats.get('park'):
      out += ctx.chart(no, 'park')
      out += _mix_shift_block(ctx, '园区') or _park_table_block(ctx)
      out += ctx.chart(no, 'park_specialty')
    else:
      out += '<p class="note">本次统计范围为单个园区，无跨园区对比数据。</p>'
    out += ctx.chart(no, 'dc_level')
    out += '<p class="note">热力图取事件量靠前的部门（最多 12 个），未列出的组合为 0 单。</p>'
    return out + ctx.end(no)
  out = ctx.chart(no, 'mix_shift')
  out += f'<h3>{no}.1 事件级别分布</h3>'
  out += _mix_shift_block(ctx, '等级')
  out += ctx.chart(no, 'level')
  out += ctx.chart(no, 'level_duration')
  out += _level_duration_table(ctx, heading='<p class="sum-head">级别 × 验收时长</p>',
                               show_counts=False)
  out += f'<h3>{no}.2 专业结构分布</h3>'
  out += _mix_shift_block(ctx, '专业')
  out += f'<h3>{no}.3 园区与分部结构分布</h3>'
  if ctx.stats.get('park'):
    mix_park = _mix_shift_block(ctx, '园区')
    out += mix_park or _park_table_block(ctx)
    out += ctx.chart(no, 'park')
    out += ctx.chart(no, 'park_specialty')
  else:
    out += '<p class="note">本次统计范围为单个园区，无跨园区对比数据。</p>'
  out += ctx.chart(no, 'dc_level')
  out += '<p class="note">热力图取事件量靠前的部门（最多 12 个），未列出的组合为 0 单。</p>'
  return out + ctx.end(no)


def _notes_body(ctx: _Ctx) -> str:
  spec = ctx.spec
  win = ctx.stats.get('window') or {}
  cur_win = ' ~ '.join(win.get('cur') or [])
  prev_win = ' ~ '.join(win.get('prev') or [])
  scope = win.get('scope') or ''
  yearly = _is_yearly_report(ctx)
  out = _table(['项目', '值'], [
    ['数据来源', spec.data_source],
    ['统计范围', scope or '—'],
    ['统计窗口' if yearly else '本期窗口', cur_win],
    ['同比基准窗口' if yearly else '环比基准窗口', prev_win],
    ['参与统计的记录数', f'{ctx.stats["total"]} 条'],
  ])
  sf = ctx.stats.get('scope_filter')
  if sf:
    # 问题单缺的是"问题发生时间"，变更/阈值缺的是"计划开始时间"——由 compute 声明
    missing_label = sf.get('missing_label') or '缺计划开始时间'
    fallback_n = sf.get('fallback_n') or 0
    out += (f'<p class="note">按{_e(sf.get("basis"))}归属统计期：接口返回 {sf.get("raw")} 条，'
            f'保留 {sf.get("kept")} 条；剔除统计期外 {sf.get("out_of_window")} 条、'
            f'{_e(missing_label)} {sf.get("missing_start")} 条'
            + (f'；其中 {fallback_n} 条用创建时间补位' if fallback_n > 0 else '')
            + '。</p>')
  out += '<div class="callout"><p><b>口径说明</b></p><ul>' + ''.join(
    f'<li>{_md(n)}</li>'
    for n in (list(spec.data_notes) + list(ctx.stats.get('notes_extra') or []))) + '</ul></div>'
  # 月度专属术语（节奏图 monthly_only）：周报里没有对应内容，不列，保持周报输出不变
  monthly = (ctx.stats.get('window') or {}).get('period') == 'monthly'
  terms = [(t, TERM_GLOSSARY[t]) for t in spec.glossary
           if t in TERM_GLOSSARY and (monthly or t not in _MONTHLY_ONLY_TERMS)]
  if yearly:
    # 年度措辞只看报告口径：不写「本期」，'同比' 词条换成年度专属文案（不动共享词表）
    terms = [(t, _YEARLY_TERM_OVERRIDE.get(t) or _period_text('yearly', d))
             for t, d in terms]
  if terms and not getattr(spec, 'notes_appendix', False):
    # 年度术语已放进第 1 章「报告导读」1.2，附录不再重复
    out += '<div class="callout"><p><b>术语说明</b></p><ul>' + ''.join(
      f'<li><b>{_e(t)}</b>：{_e(d)}</li>' for t, d in terms) + '</ul></div>'
  out += '<div class="callout"><p><b>本报告不提供的项</b></p><ul>' + ''.join(
    f'<li>{_md(v)}</li>' for v in spec.unavailable) + '</ul></div>'
  return out


def _r_notes(ctx: _Ctx, no: int) -> str:
  return _notes_body(ctx) + ctx.end(no)


_SECTION_RENDERERS: dict[str, object] = {
  'summary': _r_summary, 'kpi': _r_kpi, 'trend': _r_trend, 'level': _r_level,
  # 周期专属视角：月报环比归因/结构迁移/周内递进，年度规模与节奏
  'mom_decomp': _r_mom_decomp, 'mix_shift': _r_mix_shift,
  'week_trend': _r_week_trend, 'month_trend': _r_month_trend,
  # 年度事件报告专属：导读（确定性）/ 合并版多维结构分布
  'guide': _r_guide, 'structure': _r_structure,
  'park': _r_park, 'specialty': _r_specialty, 'equipment_specialty': _r_equipment_specialty,
  'equipment': _r_equipment, 'dept': _r_dept,
  'duration': _r_duration, 'repeat': _r_repeat,
  'event_topics': _r_event_topics,
  'root_cause': _r_root_cause, 'change_type': _r_change_type, 'flow': _r_flow,
  'schedule': _r_schedule,
  # 变更/问题/阈值根因与事件/故障同构：同一份「详情列」契约，直接复用根因渲染器
  'change_cause': _r_root_cause, 'question_cause': _r_root_cause,
  'threshold_cause': _r_root_cause,
  # 问题工单专属
  'level_stage': _r_level_stage, 'aging': _r_aging,
  'park_specialty': _r_park_specialty, 'problem_objects': _r_problem_objects,
  'entry_lag': _r_entry_lag,
  # 阈值工单专属
  'threshold_intent': _r_threshold_intent, 'threshold_scope': _r_threshold_scope,
  'hot_items': _r_hot_items, 'lead_time': _r_lead_time, 'execution': _r_execution,
  'threshold_flow': _r_threshold_flow,
  # 质量与风险分析（确定性分级表）：质量行恒列 + 补充风险项，故障另带现存风险清单
  'risk_analysis': _r_risk_analysis,
  # 合并版合规章（合规审查 + 职级匹配 + 报文质量三小节合一）：只读 stats['notice']，
  # 确定性、0 次 LLM
  'notice_compliance': _r_notice_compliance,
  'action': _r_action, 'notes': _r_notes,
}


def build_html(stats: dict, details: dict, narr: dict, spec, existing: set[str],
               generated_at: str = '', scope_label: str = '', period_label: str = '') -> str:
  """把统计结果 + 详情 + 解读填进固定骨架，返回完整 HTML 字符串。

  **按 `spec.roles` 逐章取渲染器**（角色而非章号）——加一类报告只需在 spec 声明，这里不动。
  """
  win = stats.get('window') or {}
  cur_win = ' ~ '.join(win.get('cur') or [])
  prev_win = ' ~ '.join(win.get('prev') or [])
  # 图号只给**本次真会出现的图**编号：周报跳过 `monthly_only` 的节奏图，若不剔除，
  # 其后所有图的编号会整体 +1（周报输出就会变）。月报照常给它编号。
  shown = [c for c in spec.charts
           if not (getattr(c, 'monthly_only', False) and win.get('period') != 'monthly')]
  fig_no = {c.key: i for i, c in enumerate(shown, 1)}
  ctx = _Ctx(stats, details, narr, spec, existing, fig_no)

  subtitle = ' · '.join(x for x in (scope_label, period_label) if x) or spec.title
  body = ['<div class="cover">',
          f'<h1>{_e(spec.title)}</h1>',
          # 副标题写**人话**：空间 · 周期（原来印的是内部 id「event口径」——
          # `spec.ticket` 是代码里的键，不该出现在给管理层看的报告上）
          f'<p class="subtitle">{_e(subtitle)}</p>',
          f'<p class="meta"><span class="gen">{_e(generated_at)}</span>'
          f'　｜　报告周期：{_e(cur_win)}　｜　'
          + ('同比基准：' if win.get('period') == 'yearly' else '环比基准：')
          + f'{_e(prev_win)}　｜　共 {stats["total"]} 条记录</p>',
          '</div>']
  # 目录（封面同页，目录后强制分页）：条目即 `spec.sections` —— 加章不用改这里。
  # 章节用 `id="sec-N"` 做锚点；PDF 右侧页码由 CSS 的 `target-counter` 补，
  # 侧边栏书签由 `h2 { bookmark-level }` 生成。
  # 每章包一个白色圆角卡片（对齐参考件：章节是卡片、章间留白）。
  # **必须先渲染章节、再拼目录**：附录（周报逐单详情）是章节渲染器写进 `ctx.appendix` 的，
  # 目录据此多一条无编号条目。无附录时输出与旧版逐字节一致。
  chapters = []
  for i, title in enumerate(spec.sections):
    role = spec.roles[i] if i < len(spec.roles) else ''
    render = _SECTION_RENDERERS.get(role)
    inner = render(ctx, i + 1) if callable(render) else ''
    # 「综合评价与改进方向」整章加 `eval` 类：深蓝标题带 + 浅蓝章底，与其余章节区分开
    cls = 'section eval' if role == 'action' else 'section'
    chapters.append(f'<div class="{cls}" id="sec-{i + 1}">'
                    f'<h2>{i + 1}. {_e(title)}</h2>{inner}</div>')
  toc = [f'<li><a href="#sec-{i + 1}">{i + 1}. {_e(title)}</a></li>'
         for i, title in enumerate(spec.sections)]
  # 事件月/年度有 0–1 级重点单时，在根因章条目下插子条目（指向章内 `#sec-high-level`）
  hl = (details or {}).get('high_level') or {}
  if (hl.get('available') and hl.get('rows')
          and getattr(spec, 'ticket', '') == 'event'
          and 'root_cause' in getattr(spec, 'roles', ())):
    toc.insert(spec.roles.index('root_cause') + 1,
               '<li class="toc-sub"><a href="#sec-high-level">0–1 级重点单回顾</a></li>')
  if getattr(spec, 'notes_appendix', False):
    # 年度：数据说明章改挂附录（排在全部正文章节之后，目录末条无编号）
    ctx.appendix.append(('sec-notes-appendix',
                         '附录：原始数据口径与补充说明', _notes_body(ctx)))
  for anchor, title, _ in ctx.appendix:
    toc.append(f'<li><a href="#{anchor}">{_e(title)}</a></li>')
  body.append('<nav class="toc"><p class="toc-title">目录</p><ul>'
              + ''.join(toc) + '</ul></nav>')
  body.extend(chapters)
  for anchor, title, html in ctx.appendix:
    body.append(f'<div class="section appendix" id="{anchor}">'
                f'<h2>{_e(title)}</h2>{html}</div>')
  return ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
          f'<title>{_e(spec.title)}</title></head><body>' + ''.join(body)
          + '</body></html>')


async def run_in_sandbox(code: str, ds_dir: Path, *, label: str) -> dict:
  """在沙箱子进程里跑一段固定脚本（统计出图 / HTML→PDF 都走它）。

  为什么继续走沙箱而不是服务端进程内：WeasyPrint 依赖的 Pango/Cairo 与中文字体
  只在子进程被验证过（`extra_lib_path` + `RZ_CJK_FONT`），服务端进程还要自己复刻
  字体注册与本地资源 url_fetcher，漏一处就**静默丢图**。
  """
  result = await run_python(
    code,
    cwd=str(ds_dir),
    timeout=_REPORT_TIMEOUT,
    max_memory_mb=max(settings.AGENT_ANALYSIS_MAX_MEMORY_MB, 1024),
    max_artifact_mb=settings.AGENT_ANALYSIS_MAX_ARTIFACT_MB,
    max_artifacts=settings.AGENT_ANALYSIS_MAX_ARTIFACTS,
    cjk_font_path=settings.RZ_CJK_FONT,
    extra_lib_path=settings.AGENT_ANALYSIS_EXTRA_LIB_PATH or None,
  )
  if result.get('timed_out'):
    raise RuntimeError(f'{label} 超时（{_REPORT_TIMEOUT}s）')
  if result.get('error'):
    raise RuntimeError(f'{label} 失败：{result["error"]}｜stderr：'
                       f'{(result.get("stderr") or "").strip()[-800:]}')
  return result


async def run_compute(ds_dir: Path, compute_file: Path) -> dict:
  """跑固定统计脚本（源码注入沙箱）；返回 stats.json 的内容。"""
  # 注入**两段源码**：共用的 common.py + 该类型的 compute.py。沙箱是 `python -I`，
  # 不能 import 项目模块，所以只能拼接；两段在同一命名空间，compute 里那句
  # `try: from ...common import …` 在沙箱里失败即忽略（名字已由这里提供）。
  common_file = compute_file.with_name('common.py')
  code = ((common_file.read_text(encoding='utf-8') if common_file.is_file() else '')
          + '\n' + compute_file.read_text(encoding='utf-8')
          + '\nmain(rz_setup(), rz_save, RZ_HEAT)\n')
  await run_in_sandbox(code, ds_dir, label='统计出图')
  stats_path = ds_dir / 'stats.json'
  if not stats_path.is_file():
    raise RuntimeError('统计脚本未产出 stats.json')
  return json.loads(stats_path.read_text(encoding='utf-8'))


async def draw_level_duration(ds_dir: Path, by_level: dict) -> None:
  """用**影响时长**矩阵覆盖第 4 章的 `02b` 图（文件名与图号都不变）。

  为什么必须二次绘制：详情在 `run_compute` 之后才取到（`workflow` 先用列表数据出统计与图），
  统计阶段根本没有影响时长可用。月报只取代表单详情 → 不调用本函数，仍是 compute 画的验收口径。
  """
  common_file = Path(__file__).with_name('common.py')
  data = json.dumps({'levels': by_level.get('levels') or [],
                     'bins': by_level.get('bins') or [],
                     'matrix': by_level.get('matrix') or []}, ensure_ascii=False)
  # `plt` 不能直接用：common.py 里只有函数参数名，模块级是 `import ast/pandas`。
  # 沙箱 wrapper 注入了 `rz_setup()`（返回 plt，且设好中文字体/Agg 后端/配色），必须调一次。
  code = ((common_file.read_text(encoding='utf-8') if common_file.is_file() else '')
          + '\nimport json as _json\n'
          + '_plt = rz_setup()\n'
          + f'_ld = _json.loads({data!r})\n'
          + "_fig, _ax = _plt.subplots(figsize=(8.2, 4.8))\n"
          # 一档一色（用户 2026-10-29 指定的 5 色，见 `common._IMPACT_LADDER`）。
          # 多余的档补末色而不是循环取色 —— 循环会让最慢一档拿到最冷色（档数=5 由自检钉住）
          + "_colors = [_IMPACT_LADDER[j] if j < len(_IMPACT_LADDER)\n"
          + "           else _IMPACT_LADDER[-1] for j in range(len(_ld['bins']))]\n"
          + "_stacked_barh(_ax, _ld['levels'], _ld['bins'], _ld['matrix'], _colors,\n"
          + "              ncol=len(_ld['bins']))\n"
          + "_emit(_fig, '02b_level_duration', _plt, rz_save)\n")
  await run_in_sandbox(code, ds_dir, label='影响时长出图')


# 事件类别原因/结果/园区堆叠图的前 5 段固定配色（与 `_EVENT_TOPIC` 图色一致）
_ET_CAUSE_COLORS = ('#2d7fb9', '#2a9d6e', '#d98c2a', '#7b5ea7', '#8c6d4b')
_ET_REST_COLOR = '#c3ccd6'
_ET_UNCLASSIFIED_COLOR = '#8a97a6'


def _et_compare_matrix(items: list, field: str, rest_field: str,
                       unc_field: str) -> tuple[list, list, list, list]:
  """按类别对比的堆叠矩阵：跨行出现最多的 5 个名称 + 「其余」 + 「未归类」。

  每行合计恒等于该类别详情单数（`causes[:5] + rest + unclassified = n`）。
  """
  totals: dict[str, int] = {}
  for it in items:
    for c in (it.get(field) or []):
      totals[c['name']] = totals.get(c['name'], 0) + int(c.get('count') or 0)
  names = [k for k, _ in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
  rows = [str(it.get('name') or '') for it in items]
  cols = names + ['其余', '未归类']
  matrix = []
  for it in items:
    m = {c['name']: int(c.get('count') or 0) for c in (it.get(field) or [])}
    vals = [m.get(nm, 0) for nm in names]
    other = int(it.get(rest_field) or 0) + sum(v for k, v in m.items() if k not in names)
    matrix.append(vals + [other, int(it.get(unc_field) or 0)])
  colors = list(_ET_CAUSE_COLORS[:len(names)]) + [_ET_REST_COLOR, _ET_UNCLASSIFIED_COLOR]
  return rows, cols, matrix, colors


def _et_park_matrix(parks: list) -> tuple[list, list, list, list]:
  """各园区事件类别构成（Top10 园区）：跨园区出现最多的 5 个类别 + 「其余」。"""
  entries = parks[:10]
  totals: dict[str, int] = {}
  for e in entries:
    for t in ((e.get('type_mix') or {}).get('items') or []):
      totals[t['name']] = totals.get(t['name'], 0) + int(t.get('count') or 0)
  names = [k for k, _ in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
  rows = [str(e.get('name') or '') for e in entries]
  cols = names + ['其余']
  matrix = []
  for e in entries:
    tm = e.get('type_mix') or {}
    m = {t['name']: int(t.get('count') or 0) for t in (tm.get('items') or [])}
    vals = [m.get(nm, 0) for nm in names]
    other = int(tm.get('rest_n') or 0) + sum(v for k, v in m.items() if k not in names)
    matrix.append(vals + [other])
  colors = list(_ET_CAUSE_COLORS[:len(names)]) + [_ET_REST_COLOR]
  return rows, cols, matrix, colors


async def draw_event_topic_charts(ds_dir: Path, details_et: dict) -> None:
  """详情取到后二次绘制 3 张堆叠图：原因 / 结果 / 园区类别构成。

  详情在 `run_compute` 之后才取到，故只能在这里补画（文件名与 `spec.charts` 一致）。
  失败由调用方捕获 —— 出图失败不拖垮报告。
  """
  common_file = Path(__file__).with_name('common.py')
  common_src = common_file.read_text(encoding='utf-8') if common_file.is_file() else ''
  jobs = []
  items = details_et.get('topic_text') or []
  if items:
    for key, field, rest, unc, fsize, label in (
        ('10_event_topics_cause', 'causes', 'causes_rest', 'cause_unclassified',
         min(6.0, max(4.8, 0.30 * len(items) + 1.6)), '事件类别原因出图'),
        ('10_event_topics_result', 'results', 'results_rest', 'result_unclassified',
         min(6.0, max(4.8, 0.30 * len(items) + 1.6)), '事件类别结果出图')):
      rows, cols, matrix, colors = _et_compare_matrix(items, field, rest, unc)
      jobs.append((key, rows, cols, matrix, colors, fsize, label, 7))
  parks = details_et.get('parks') or []
  if parks:
    rows, cols, matrix, colors = _et_park_matrix(parks)
    fsize = min(6.0, max(4.8, 0.35 * len(rows) + 1.6))
    jobs.append(('10_event_topics_park', rows, cols, matrix, colors,
                 fsize, '事件类别园区出图', len(cols)))
  for key, rows, cols, matrix, colors, fsize, label, ncol in jobs:
    payload = json.dumps({'rows': rows, 'cols': cols, 'matrix': matrix,
                          'colors': colors}, ensure_ascii=False)
    code = (common_src
            + '\nimport json as _json\n'
            + '_plt = rz_setup()\n'
            + f'_d = _json.loads({payload!r})\n'
            + f"_fig, _ax = _plt.subplots(figsize=(8.2, {fsize:.2f}))\n"
            + "_stacked_barh(_ax, _d['rows'], _d['cols'], _d['matrix'], _d['colors'],\n"
            + f'              ncol={ncol})\n'
            + f"_emit(_fig, {key!r}, _plt, rz_save)\n")
    await run_in_sandbox(code, ds_dir, label=label)


async def render_pdf(ds_dir: Path, pdf_name: str, *, css_extra: str = '') -> Path:
  """把 ds_dir/report.html 用沙箱内置的 render_pdf（缺省套统一 CSS）转成 PDF。

  css_extra 只追加给这一次渲染，盖在统一样式后面，不改别的报告。
  """
  if css_extra:
    code = (f"render_pdf('report.html', {pdf_name!r}, css=_RZ_CSS + {css_extra!r})\n"
            "print('pdf ready')\n")
  else:
    code = f"render_pdf('report.html', {pdf_name!r})\nprint('pdf ready')\n"
  await run_in_sandbox(code, ds_dir, label='PDF 渲染')
  pdf_path = ds_dir / pdf_name
  if not pdf_path.is_file():
    raise RuntimeError(f'PDF 未生成：{pdf_name}')
  return pdf_path
