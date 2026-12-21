"""正面结论 —— 由**数据证据**判定的「本期整体表现」（纯函数、0 次 LLM、不进沙箱）。

为什么需要：2026-10-27 做过一轮「语气去偏」，只解决了「不要把单量下降写成漏报/采集失效」，
报告全篇仍然只有负向结论（用户 2026-10-28：「我说的积极方向的评价呢，为什么一点都没有」）。
**提示词只能约束"不许编"，给不出"该夸什么"** —— 夸什么必须由平台按已有数据判定，
否则模型要么硬吹（下次被投诉），要么干脆不写（这次的情形）。

2026-10-29 用户第二次反馈「综合评价里先说积极的」→ 由 `evaluate()` 生成一段
**确定性结论文字**排在该章最前（亮点表格撤掉）：LLM 挂掉也照出，每句带数据锚点。

2026-10-29 用户第三次反馈「为什么就一句话，正面评价那么难吗，多说一些」→ 判据从 3 类扩到
**11 类**，按固定顺序拼接、**上限 5 句**（再多就变成"把每个指标都夸一遍"）。`sentences`
逐句给渲染层（每句一个 `<p>`），`summary` 是拼好的一段话（喂解读层与日志）。

**边界（用户已拍板）**：不恢复 A/B/C 处置评级（`positives.py` 已随该要求删除）。那套等级与
阈值是平台自己硬写的、不构成业务结论；本模块只陈述**已经算好的指标达标/持平事实**。

判据（全部取自 `stats` / `details`，**不新增取数、不新增 LLM 调用**；键缺失或分母为 0
一律**不出这一句**，一句都没命中就返回空串 —— 不硬夸）：

| # | 结论句 | 判据 |
|---|---|---|
| 1 | 单量规模 | 有上一期基数且环比 `delta <= 0`（与第 2 章「规模控制」同源），补日均 |
| 2 | 风险总体 | `details.risk_analysis.overall == '—'` 且有可用行（风险表里没有高/中项） |
| 3 | 诊断/处置及时 | 详情影响时长可用且「影响不足 1 小时」≥70%；否则退回 `scorecard` 的「响应时效」/「处理时效」≥80 分 |
| 4 | 闭环完成 | 未关闭占比 <10%（变更/问题/阈值）；故障用关闭率 ≥90% |
| 5 | 按时完成 | 未按时完成率 <5%（变更）、未按时执行率 <10%（阈值） |
| 6 | 高等级占比 | 1–2 级占比 ≤20%（**平台经验线**，`risks` 无对应项） |
| 7 | 重复管控 | 事件重复占比 <15%；故障/问题重复占比 <10% |
| 8 | 处置规范 | 驳回率 <10%；无驳回率的类型退回 `scorecard` 的「处置质量」/「闭环质量」≥80 分 |
| 9 | 紧急变更占比 | 紧急变更 <10% |
| 10 | 录入及时 | 问题单录入滞后 P90 <8 小时；事件单建单延迟 P90 <8 小时 |
| 11 | 详情填报完整度 | 处置总结无空填且「依据具体」占比 ≥60% |

**去重**：风险总句命中时**跳过全部「率值类」句子**（4 闭环 / 5 按时 / 7 重复 / 8 规范 /
9 紧急 / 10 录入）—— `overall == '—'` 的含义正是这些指标全部低于中风险阈值，再说一遍就是
同一件事说两遍；只保留 1 规模 / 3 时效 / 6 等级 / 11 填报。**闭环句命中时**规范句不再引用
「闭环质量」（故障的 `闭环质量 = 0.6×关闭率 + 0.4×非驳回`，与闭环句重复）。

**阈值同源**：除第 6 条外，新增阈值都是 `risks.py` 各类「中风险」线的镜像（不达标 ⟺ 风险表
记「中/高」）。`test_highlights` 用**边界用例**锁死这一对应关系：指标正好等于中阈值时，
`risks.evaluate` 必须出「中」行、而正面句**不得**出现 —— 两处阈值漂移时测试会失败。
注意第 5 条要按**未按时率**判，不能按「按时率 ≥85%」：变更的 `未按时 ≥5%` 就是「中」，
按 85% 写会出现「未按时完成率 10%（中风险）＋按时完成 90%，按期完成」这种自相矛盾。

`evaluate()` 返回行结构（`rows`，供解读层当依据）、逐句 `sentences` 与拼好的 `summary`。
纯标准库，服务端与单测都能直接调用。

**年度事件报告（2026-12-19）改「信号驱动」**：上面的严格门槛会把"浮动的指标只要有真实改善
趋势"一律挡掉（用户：「都不达标说明你的优势角度有问题」）。仅 `yearly + ticket=='event'` 时
改由 `_year_signals()` 产出**真实的改善信号**（高等级占比同比下降 / 园区分布更均衡 /
验收超时率持续回落 / 业务影响可控 / 驳回率可控 / 建单及时），每条只有数据真
支持才出、不要求全部达标；这些信号同时作为 `rows` 下发给解读层，核心优势正文由 LLM 据此
润色（`narrate` 的 `核心优势` 字段），这里的句子是 LLM 失败时的兜底。其余周期与工单逐字不变。
"""

from service.scheduled_task.report import year_points

_MIN_SCORE = 80
_MIN_SHORT_PCT = 70
_MIN_REJECT = 10
_MIN_SPECIFIC_PCT = 60
_MAX_SCORE_ROWS = 2
_MAX_SENTENCES = 5
# 年度报告一年一次：除 11 类通用句外再补 4 类年度专属句（月度节奏/季度走势/结构迁移/长期反复），
# 上限提到 8 句（周报/月报仍 5 句，逐字不变）。年度专属句只写正面结论，不达标不出句。
_MAX_SENTENCES_YEARLY = 8
# 年度结构稳定性线：各维度主导项占比同比变化 ≤10 个百分点才算「结构保持稳定」
_MAX_MIX_STABLE_PP = 10.0
# 「规模控制」是单量方向的分数化表达，与「单量规模」同源，重复列等于同一个成绩说两遍
_SKIP_DIMS = ('规模控制',)
_EFFICIENCY_DIMS = ('响应时效', '处理时效')   # 事件用前者，故障/问题等用后者
_QUALITY_DIMS = ('处置质量', '闭环质量')      # 事件用前者，故障用后者（关闭率+非驳回加权）
# 「处置质量」（事件的 100 − 驳回率）与驳回率是同一件事的两种写法：有驳回率就既不列它、
# 也不拿它当达标依据（它的 80 分线＝驳回率 20%，会让「驳回率 10.8%」也写成「处置规范」）。
# 「闭环质量」是加权合成分，与驳回率不是同一口径，照列。
_REJECT_MIRROR_DIMS = ('处置质量',)
# 以下阈值 = risks 各类「中风险」线的镜像（见模块 docstring 的「阈值同源」）
_MIN_CLOSED_RATE = 90      # 故障关闭率：<80 高 / 80–90 中 / ≥90 不列
_MAX_OPEN_PCT = 10         # 未关闭占比：≥20 高 / 10–20 中 / <10 不列
# 按时率按「未按时率」判，与 `risks` 的阈值同量纲（按时 95% ⟺ 未按时 5%）
_LATE_MID_CHANGE = 5       # 变更未按时完成率：≥15 高 / 5–15 中
_LATE_MID_THRESHOLD = 10   # 阈值未按时执行率：≥20 高 / 10–20 中
_MAX_REPEAT_EVENT = 15     # 事件重复占比：≥30 高 / 15–30 中
_MAX_REPEAT = 10           # 故障/问题重复占比：≥20 高 / 10–20 中
_MAX_EMERGENCY = 10        # 紧急变更占比：≥20 高 / 10–20 中
_MAX_ENTRY_LAG = 8         # 录入滞后 / 建单延迟 P90（小时）：≥24 高 / 8–24 中
_MAX_HIGH_LEVEL = 20       # 1–2 级占比：**平台经验线**，risks 无对应项
_MIN_TIMEOUT_DROP_PP = 2.0  # 验收超时率峰值→末月回落 ≥2 个百分点视为持续回落信号


def _num(value):
  try:
    return float(value)
  except (TypeError, ValueError):
    return None


def _t(value) -> str:
  """数字文案：整数不带小数（100），其余保留一位（86.5）。"""
  num = round(float(value), 1)
  return f'{0.0 if num == 0 else num:g}'


def _pct_signed(value) -> str:
  """带符号百分比：「-6.7%」「+12%」（整数值不带小数，负零归 0）。"""
  num = round(float(value), 1)
  if num == 0:
    num = 0.0
  text = f'{num:+.1f}'
  if text.endswith('.0'):
    text = text[:-2]
  return text + '%'


def _row(name: str, display: str, basis: str) -> dict:
  return {'亮点项': name, '本期表现': display, '数据依据': basis}


def _volume(stats: dict, spec) -> dict | None:
  """单量规模：持平或下降视为正向（平台口径与 `common._scale_score` 同源）。"""
  mom = stats.get('mom') or {}
  total = _num(stats.get('total'))
  prev = _num(mom.get('prev_total') if mom.get('prev_total') is not None
              else stats.get('prev_total'))
  delta = _num(mom.get('delta'))
  # 没有上一期基数就不评判（"无对比也说改善"是编出来的成绩）
  if total is None or not prev or prev <= 0 or delta is None or delta > 0:
    return None
  unit = getattr(spec, 'count_unit', '起')
  avg = _num(stats.get('daily_avg'))
  head = f'{_t(total)} {unit}' + (f'，日均 {_t(avg)} {unit}' if avg is not None else '')
  if delta == 0:
    display = f'{head}，与上一期持平（{_t(prev)} {unit}）'
  else:
    pct = _num(mom.get('pct'))
    tail = f'（{_pct_signed(pct)}）' if pct is not None else ''
    display = f'{head}，较上一期减少 {_t(abs(delta))} {unit}{tail}'
  return _row('单量规模', display,
              '单量环比持平或下降视为正向（与第 2 章「规模控制」评分同源）')


def _impact(details: dict | None) -> dict | None:
  """业务影响：影响时长可用且「影响不足 1 小时」占比达 70%（当前仅事件单有该口径）。"""
  imp = (details or {}).get('impact') or {}
  if not imp.get('available'):
    return None
  short = _num(imp.get('short_pct'))
  if short is None or short < _MIN_SHORT_PCT:
    return None
  p50 = (imp.get('readable') or {}).get('p50') or ''
  tail = f'（P50 {p50}）' if p50 and p50 != '—' else ''
  return _row('业务影响', f'影响不足 1 小时的单占 {_t(short)}%{tail}',
              f'影响不足 1 小时的单占比 ≥{_MIN_SHORT_PCT}% 视为业务影响可控'
              '（影响时长取自工单详情，与验收时长是两个口径）')


def _scorecard(stats: dict) -> dict | None:
  """综合评分：本期 ≥80 分的维度（降序取前 2），带上上一期分数便于看是否改善。"""
  rows = (stats.get('scorecard') or {}).get('rows') or []
  hits = []
  for r in rows:
    dim = str(r.get('维度') or '')
    cur = _num(r.get('本期'))
    if not dim or dim in _SKIP_DIMS or cur is None or cur < _MIN_SCORE:
      continue
    prev = _num(r.get('上一期'))
    tail = f'（上一期 {_t(prev)} 分）' if prev is not None else ''
    hits.append((cur, f'{dim} {_t(cur)} 分{tail}'))
  if not hits:
    return None
  hits.sort(key=lambda x: -x[0])                 # 稳定排序：同分保留维度定义顺序
  return _row('综合评分', '、'.join(text for _, text in hits[:_MAX_SCORE_ROWS]),
              f'综合评分 ≥{_MIN_SCORE} 分视为达标（满分 100；「规模控制」见上一行）')


def _score_map(stats: dict) -> dict:
  """`scorecard.rows` → `{维度: 本期分数}`（缺分数或维度名的行直接跳过）。"""
  out = {}
  for r in (stats.get('scorecard') or {}).get('rows') or []:
    dim = str(r.get('维度') or '')
    cur = _num(r.get('本期'))
    if dim and cur is not None:
      out[dim] = cur
  return out


def _say_volume(stats: dict, spec) -> str:
  """「单量 188 起，日均 26.9 起，较上一期减少 13 起（-6.7%），规模可控」——与 `_volume` 同源。"""
  row = _volume(stats, spec)
  return f'单量 {row["本期表现"]}，规模可控' if row else ''


def _say_risk(details: dict | None) -> str:
  """风险总体：风险表里没有任何 高/中 项（`overall == '—'` 且有可用行）。

  命中时它**替代**全部「率值类」句子 —— 那些指标必然都已低于中风险阈值，展开说是同一件事。
  句子里带「核对了多少项」，否则它与「平台什么也没算」无法区分。
  """
  ra = (details or {}).get('risk_analysis') or {}
  rows = ra.get('rows') or []
  if not rows or ra.get('overall') != '—':
    return ''
  return f'质量与风险 {len(rows)} 项指标均未触及中、高风险阈值，运行状态平稳'


def _say_efficiency(stats: dict, details: dict | None) -> str:
  """效率：优先用影响时长（业务影响真实持续多久），没有该口径就退回时效类评分。"""
  row = _impact(details)
  if row:
    return f'{row["本期表现"]}，诊断、通报与现场处置及时'
  scores = _score_map(stats)
  hits = [(d, scores[d]) for d in _EFFICIENCY_DIMS
          if scores.get(d) is not None and scores[d] >= _MIN_SCORE]
  if not hits:
    return ''
  text = '、'.join(f'{d} {_t(s)} 分' for d, s in hits)
  word = ('响应与处置及时' if len(hits) > 1
          else ('响应及时' if hits[0][0] == '响应时效' else '处置及时'))
  return f'{text}，{word}'


def _say_closed(stats: dict, spec) -> str:
  """闭环完成：未关闭占比 <10%（变更/问题/阈值），故障用关闭率 ≥90%。"""
  ticket = getattr(spec, 'ticket', '')
  q = stats.get('quality') or {}
  total = _num(stats.get('total'))
  if ticket == 'breakdown':
    rate = _num(q.get('closed_rate'))
    if rate is None or rate < _MIN_CLOSED_RATE:
      return ''
    closed_n = _num(q.get('closed_n'))
    tail = (f'（{_t(closed_n)}/{_t(total)} 单）'
            if closed_n is not None and total else '')
    return f'关闭率 {_t(rate)}%{tail}，闭环完成良好'
  if ticket == 'question':
    closed_n, base = _num(q.get('close_n')), _num(q.get('close_base'))
    if closed_n is None or not base:
      return ''
    open_n = base - closed_n
    rate = round(open_n / base * 100, 1)
  elif ticket == 'threshold':
    open_n = _num(((stats.get('threshold_flow') or {}).get('open') or {}).get('n'))
    base = total
    if open_n is None or not base:
      return ''
    rate = round(open_n / base * 100, 1)
  else:                                          # change（其余类型无该指标）
    open_n, base = _num(q.get('open_n')), total
    if open_n is None or not base:
      return ''
    rate = round(open_n / base * 100, 1)
  if rate >= _MAX_OPEN_PCT:
    return ''
  return f'未关闭 {_t(open_n)} 单（{_t(rate)}%），闭环完成良好'


def _say_on_time(stats: dict, spec) -> str:
  """按时率：变更未按时 <5%（即按时 >95%）、阈值未按时 <10%（即按时 >90%）。

  按**未按时率**判是为了和 `risks` 的「未按时完成率」同一量纲：按时正好 95% 时风险表
  记「中」，这里就不该再出「按期完成」。
  """
  ticket = getattr(spec, 'ticket', '')
  if ticket == 'change':
    blk, late_mid, label, word = (stats.get('schedule') or {}, _LATE_MID_CHANGE,
                                  '变更按时完成', '按期完成')
  elif ticket == 'threshold':
    blk, late_mid, label, word = (stats.get('execution') or {}, _LATE_MID_THRESHOLD,
                                  '阈值调整按时执行', '按期执行')
  else:
    return ''
  rate = _num(blk.get('on_time_rate'))
  if rate is None or round(100 - rate, 1) >= late_mid:
    return ''
  n, base = _num(blk.get('on_time_n')), _num(blk.get('on_time_base'))
  tail = f' {_t(n)}/{_t(base)} 单' if n is not None and base else ''
  return f'{label}{tail}（{_t(rate)}%），{word}'


def _level_split(stats: dict) -> tuple[float, float] | None:
  """`(1–2 级单数, 全部单数)`；级别标签不是「N级」形态时返回 None。"""
  rows = stats.get('level') or []
  high = total = 0.0
  for r in rows:
    label = str(r.get('label') or '')
    count = _num(r.get('count'))
    if not label.endswith('级') or count is None:
      continue
    try:
      lv = int(label[:-1])
    except ValueError:
      continue
    total += count
    if lv <= 2:
      high += count
  if not total:
    return None
  return high, total


def _say_high_level(stats: dict, spec) -> str:
  """高等级占比：1–2 级 ≤20%（平台经验线，`risks` 无对应项）。"""
  ticket = getattr(spec, 'ticket', '')
  if ticket not in ('event', 'breakdown'):
    return ''
  split = _level_split(stats)
  if split is None:
    return ''
  high, total = split
  pct = round(high / total * 100, 1)
  if pct > _MAX_HIGH_LEVEL:
    return ''
  noun, unit = ('事件', getattr(spec, 'count_unit', '起')) if ticket == 'event' \
    else ('故障', getattr(spec, 'count_unit', '起'))
  if _is_yearly(stats, spec):
    if not high:
      return f'全年未出现 1–2 级高等级{noun}（{_t(total)} {unit}均在 3–4 级），等级结构良好'
    return (f'1–2 级{noun} {_t(high)} {unit}（{_t(pct)}%），'
            f'低于 {_MAX_HIGH_LEVEL}% 关注线，高等级{noun}占比可控')
  if not high:
    return f'本期未出现 1–2 级高等级{noun}（{_t(total)} {unit}均在 3–4 级）'
  return f'1–2 级{noun} {_t(high)} {unit}（{_t(pct)}%），仍以 3–4 级为主'


def _say_repeat(stats: dict, spec) -> str:
  """重复管控：事件重复占比 <15%；故障/问题 <10%。"""
  ticket = getattr(spec, 'ticket', '')
  q = stats.get('quality') or {}
  if ticket == 'event':
    noun, floor = '重复类事件', _MAX_REPEAT_EVENT
  elif ticket == 'breakdown':
    noun, floor = '重复故障', _MAX_REPEAT
  elif ticket == 'question':
    noun, floor = '重复问题', _MAX_REPEAT
  else:
    return ''
  n, rate = _num(q.get('repeat_n')), _num(q.get('repeat_rate'))
  if n is None or rate is None or rate >= floor:
    return ''
  return f'{noun}涉及 {_t(n)} 单（{_t(rate)}%），同一项反复出现的不多'


def _say_norm(stats: dict, skip_dims: tuple[str, ...] = (), yearly: bool = False) -> str:
  """规范：驳回率低或质量维度达 80 分。

  **有驳回率时「处置质量」不参与判定**：它就是 `100 − 驳回率`，它的 80 分线等于驳回率
  20% —— 拿它当依据会出现「驳回率 10.8%（风险表记『中』），处置质量 89.2 分 → 处置规范」
  这种自相矛盾。有驳回率就只按驳回率（<10%）判。「闭环质量」是加权合成分，照常参与；
  但闭环句（`_say_closed`）已命中时它也要跳过 —— 故障的闭环质量就是关闭率与驳回率的加权。
  """
  scores = _score_map(stats)
  parts = []
  reject = _num((stats.get('quality') or {}).get('reject_rate'))
  has_reject = reject is not None
  if has_reject and reject < _MIN_REJECT:
    parts.append(f'驳回率 {_t(reject)}%（低于 {_MIN_REJECT}% 关注线）' if yearly
                 else f'驳回率 {_t(reject)}%')
  skip = tuple(_REJECT_MIRROR_DIMS if has_reject else ()) + tuple(
    d for d in _QUALITY_DIMS if d in skip_dims)
  parts += [f'{d} {_t(scores[d])} 分' for d in _QUALITY_DIMS
            if d not in skip and scores.get(d) is not None and scores[d] >= _MIN_SCORE]
  if not parts:
    return ''
  return f'{"、".join(parts)}，处置规范'


def _say_emergency(stats: dict, spec) -> str:
  """紧急变更占比 <10%（变更单专属）。"""
  if getattr(spec, 'ticket', '') != 'change':
    return ''
  ct = stats.get('change_type') or {}
  rate, n = _num(ct.get('emergency_rate')), _num(ct.get('emergency_n'))
  if rate is None or rate >= _MAX_EMERGENCY:
    return ''
  tail = f' {_t(n)} 单' if n is not None else ''
  return f'紧急变更{tail}（{_t(rate)}%），变更计划性强'


def _say_entry_lag(stats: dict, spec) -> str:
  """录入 / 建单及时：问题单录入滞后或事件单建单延迟 P90 <8 小时。"""
  ticket = getattr(spec, 'ticket', '')
  if ticket not in ('question', 'event'):
    return ''
  p90 = _num((stats.get('entry_lag') or {}).get('p90'))
  if p90 is None or p90 >= _MAX_ENTRY_LAG:
    return ''
  label = '建单延迟' if ticket == 'event' else '录入滞后'
  return f'{label} P90 {_t(p90)} 小时，建单及时'


def _say_detail_fill(details: dict | None) -> str:
  """详情填报：处置总结无空填，且带具体依据的单占 ≥60%（避免只挑好的一半说）。"""
  q = (details or {}).get('quality') or {}
  n, missing = _num(q.get('n')), _num(q.get('no_summary_n'))
  specific = _num(q.get('specific_n'))
  if not n or missing != 0 or specific is None:
    return ''
  pct = round(specific / n * 100, 1)
  if pct < _MIN_SPECIFIC_PCT:
    return ''
  return f'处置总结 {_t(n)} 单全部填写，其中带具体依据的单占 {_t(pct)}%'


_YEARLY_WORDS = (
  ('本周期', '本年度'), ('上一期', '去年'), ('上期', '去年'),
  ('环比', '同比'), ('本期', '本年'),
)


def _ytext(text: str) -> str:
  """年度措辞归一（与 `common._period_text` 同序）：年度报告不写「本期/上一期/环比」。"""
  out = str(text or '')
  for old, new in _YEARLY_WORDS:
    out = out.replace(old, new)
  return out


def _is_yearly(stats: dict, spec) -> bool:
  """年度报告判据：`spec.period` 或 `stats.window.period` 任一为 yearly。"""
  return (getattr(spec, 'period', '') == 'yearly'
          or (stats.get('window') or {}).get('period') == 'yearly')


def _say_year_quarters(stats: dict, spec) -> str:
  """季度均衡：各季度单量相同才出正面句，有起落不出（仅年度报告）。"""
  qs = stats.get('quarter_series') or {}
  labels = [str(x) for x in (qs.get('labels') or [])]
  raw = qs.get('cur') or []
  if len(labels) < 2 or len(raw) < len(labels):
    return ''
  cur = [int(n or 0) for n in raw[:len(labels)]]
  if not sum(cur):
    return ''
  hi, lo = max(cur), min(cur)
  unit = getattr(spec, 'count_unit', '起')
  if hi != lo:
    return ''
  return f'{len(labels)} 个季度单量均衡，各季度均为 {hi} {unit}'


def _say_year_mix(stats: dict, spec) -> str:
  """结构稳定：各维度主导项占比同比变化均在 10 个百分点以内才出句（仅年度报告）。"""
  movers = [m for m in ((stats.get('mix_shift') or {}).get('movers') or [])
            if m.get('占比变化') is not None and _num(m.get('占比变化')) is not None]
  if not movers:
    return ''
  if not all(abs(_num(m.get('占比变化'))) <= _MAX_MIX_STABLE_PP for m in movers):
    return ''
  return (f'结构保持稳定，各维度主导项占比同比变化均在 '
          f'{_t(_MAX_MIX_STABLE_PP)} 个百分点以内')


def _say_year_repeat(stats: dict, spec) -> str:
  """长期反复：只保留「全年 0 类跨月反复」的正面句，有长期反复类目则不出（仅年度报告）。"""
  yr = stats.get('year_repeat') or {}
  if not yr:
    return ''
  lt = list(yr.get('long_term') or [])
  n = _num(yr.get('long_term_n'))
  if n is None:
    n = len(lt)
  if lt or n:
    return ''
  return '全年未出现跨月长期反复的重复类目（跨月 ≥3 个月且全年 ≥3 次的类目为 0 类）'


def _month_label(labels: list[str], idx) -> str:
  if idx is not None and 0 <= idx < len(labels):
    return labels[idx]
  return f'{int(idx) + 1}月' if idx is not None else ''


def _prev_high_level_pct(stats: dict) -> float | None:
  """去年 1–2 级事件占比合计（取 `mix_shift.dims['等级']` 的 `上期占比` 求和）。"""
  rows = ((stats.get('mix_shift') or {}).get('dims') or {}).get('等级')
  if not isinstance(rows, list) or not rows:
    return None
  total = 0.0
  seen = False
  for r in rows:
    label = str(r.get('项目') or '')
    if not label.endswith('级'):
      continue
    try:
      lv = int(label[:-1])
    except ValueError:
      continue
    prev = _num(r.get('上期占比'))
    if prev is None:
      return None
    seen = True
    if lv <= 2:
      total += prev
  return round(total, 1) if seen else None


def _sig_high_level(stats: dict, spec) -> dict | None:
  """高等级占比：≤20% 且低于去年（同比改善即可，不要求去年也达标）。"""
  split = _level_split(stats)
  if split is None:
    return None
  high, total = split
  if not high:
    return None
  pct = round(high / total * 100, 1)
  prev_pct = _prev_high_level_pct(stats)
  if prev_pct is None or pct > _MAX_HIGH_LEVEL or pct >= prev_pct:
    return None
  diff = round(prev_pct - pct, 1)
  unit = getattr(spec, 'count_unit', '起')
  head = f'1–2 级事件 {_t(high)} {unit}（{_t(pct)}%）'
  display = f'{head}，较去年（{_t(prev_pct)}%）下降 {_t(diff)} 个百分点'
  sentence = (f'{head}，较去年（{_t(prev_pct)}%）下降 {_t(diff)} 个百分点，'
              f'低于 {_MAX_HIGH_LEVEL}% 关注线，高等级事件占比可控，'
              f'表明高等级事件的源头管控与早期处置保持在较好水平')
  basis = (f'1–2 级事件占比 {_t(pct)}% ≤{_MAX_HIGH_LEVEL}% 关注线，'
           f'且低于去年 {_t(prev_pct)}%')
  return {'亮点项': '高等级占比', '本期表现': display, '数据依据': basis, '句子': sentence}


def _sig_park_balance(stats: dict) -> dict | None:
  """园区分布更均衡：最大园区占比低于去年（各园区占比来自结构占比迁移）。"""
  rows = ((stats.get('mix_shift') or {}).get('dims') or {}).get('园区')
  if not isinstance(rows, list) or len(rows) < 2:
    return None
  cur_vals, prev_vals = [], []
  for r in rows:
    cur, prev = _num(r.get('本期占比')), _num(r.get('上期占比'))
    if cur is None or prev is None:
      return None
    cur_vals.append(cur)
    prev_vals.append(prev)
  cur_max, prev_max = max(cur_vals), max(prev_vals)
  if cur_max >= prev_max:
    return None
  diff = round(prev_max - cur_max, 1)
  head = (f'事件分布于 {len(rows)} 个园区，最大园区占比由去年 {_t(prev_max)}% '
          f'降至 {_t(cur_max)}%')
  sentence = (f'{head}（下降 {_t(diff)} 个百分点），分布更均衡，'
              f'事件未过度集中于单一园区，各园区处置能力趋于均衡')
  basis = (f'各园区占比（结构占比迁移）：本年最高 {_t(cur_max)}% '
           f'低于去年最高 {_t(prev_max)}%')
  return {'亮点项': '园区分布', '本期表现': head, '数据依据': basis, '句子': sentence}


def _sig_timeout_trend(stats: dict) -> dict | None:
  """验收超时率持续回落：峰值→末月回落 ≥2 个百分点，或存在 ≥3 个月连续下降段。"""
  ms = stats.get('month_series') or {}
  vals = (ms.get('rates') or {}).get('验收超时率')
  if not vals:
    return None
  st = year_points.rate_stats(vals)
  if st['max_val'] is None or st['last_val'] is None:
    return None
  labels = [str(x) for x in (ms.get('labels') or [])]
  drop = round(st['max_val'] - st['last_val'], 1)
  decline = st.get('decline')
  if drop < _MIN_TIMEOUT_DROP_PP and not decline:
    return None
  peak_lbl = _month_label(labels, st['max_idx'])
  last_lbl = _month_label(labels, st['last_idx'])
  avg = _num((stats.get('quality') or {}).get('timeout_rate'))
  if drop >= _MIN_TIMEOUT_DROP_PP:
    core = (f'验收超时率自 {peak_lbl} {_t(st["max_val"])}% 回落至 '
            f'{last_lbl} {_t(st["last_val"])}%（下降 {_t(drop)} 个百分点）')
  else:
    core = ''
  if decline:
    s, e, a, b = decline
    k = e - s + 1
    seg = (f'{_month_label(labels, s)} {_t(a)}% → {_month_label(labels, e)} '
           f'{_t(b)}% 连续 {k} 个月下降')
    if core:
      sentence = f'{core}，其中 {seg}'
    else:
      core = f'验收超时率 {seg}'
      sentence = core
  else:
    sentence = core
  if avg is not None:
    display = f'{core}，全年 {_t(avg)}% 仍处高位'
    sentence += (f'，说明验收环节时效管控已有改善；'
                 f'全年 {_t(avg)}% 仍处高位，需持续巩固')
  else:
    display = core
  basis = (f'验收超时率月度序列峰值 {_t(st["max_val"])}%、末月 '
           f'{_t(st["last_val"])}%')
  if decline:
    basis += f'，最长连续下降 {decline[1] - decline[0] + 1} 个月'
  return {'亮点项': '验收超时率', '本期表现': display, '数据依据': basis,
          '句子': sentence}


def _sig_impact(details: dict | None) -> dict | None:
  row = _impact(details)
  if not row:
    return None
  return {**row, '句子': f'{row["本期表现"]}，诊断、通报与现场处置及时，业务影响控制良好'}


def _sig_norm(stats: dict) -> dict | None:
  """驳回率可控：<10% 关注线（与风险章中风险线同源）。"""
  reject = _num((stats.get('quality') or {}).get('reject_rate'))
  if reject is None or reject >= _MIN_REJECT:
    return None
  sentence = _say_norm(stats, yearly=True)
  if not sentence:
    return None
  sentence += '，工单填报与处置流程规范性保持良好'
  display = f'驳回率 {_t(reject)}%（低于 {_MIN_REJECT}% 关注线）'
  basis = f'驳回率 <{_MIN_REJECT}% 视为处置规范（与质量与风险章中风险线同源）'
  return {'亮点项': '处置规范', '本期表现': display, '数据依据': basis, '句子': sentence}


def _sig_entry_lag(stats: dict, spec) -> dict | None:
  sentence = _say_entry_lag(stats, spec)
  if not sentence:
    return None
  p90 = _num((stats.get('entry_lag') or {}).get('p90'))
  if p90 is None:
    return None
  basis = f'建单延迟 P90 <{_MAX_ENTRY_LAG} 小时视为建单及时（与质量与风险章中风险线同源）'
  return {'亮点项': '建单及时', '本期表现': f'建单延迟 P90 {_t(p90)} 小时',
          '数据依据': basis, '句子': sentence}


def _year_signals(stats: dict, details: dict | None, spec) -> list[dict]:
  """年度事件报告的「真实改善信号」列表（其它周期/工单恒空，保证行为逐字不变）。"""
  if not (_is_yearly(stats, spec) and getattr(spec, 'ticket', '') == 'event'):
    return []
  sigs = [
    _sig_high_level(stats, spec),
    _sig_park_balance(stats),
    _sig_timeout_trend(stats),
    _sig_impact(details),
    _sig_norm(stats),
    _sig_entry_lag(stats, spec),
  ]
  return [s for s in sigs if s]


def _active_signals(stats: dict, details: dict | None, spec) -> list[dict]:
  """`_year_signals` 再套风险总句过滤（rows 与 sentences 共用，口径一致）。"""
  signals = _year_signals(stats, details, spec)
  if _say_risk(details):
    # 风险总句命中时率值类信号与率值类通用句一样跳过（同一件事不说两遍）
    signals = [s for s in signals if s.get('亮点项') not in ('处置规范', '建单及时')]
  return signals


def _sentences(stats: dict, details: dict | None, spec) -> list[str]:
  """按固定顺序拼句，去重后截到上限（周报/月报 5 句，年度 8 句）。"""
  yearly = _is_yearly(stats, spec)
  risk = _say_risk(details)
  closed = '' if risk else _say_closed(stats, spec)
  signals = _active_signals(stats, details, spec)
  covered = {s.get('亮点项') for s in signals}
  seq = [
    _say_volume(stats, spec),
    risk,
    '' if '业务影响' in covered else _say_efficiency(stats, details),
    closed,
    '' if risk else _say_on_time(stats, spec),
    '' if '高等级占比' in covered else _say_high_level(stats, spec),
    '' if risk else _say_repeat(stats, spec),
    '' if (risk or '处置规范' in covered)
    else _say_norm(stats, ('闭环质量',) if closed else (), yearly=yearly),
    '' if risk else _say_emergency(stats, spec),
    '' if (risk or '建单及时' in covered) else _say_entry_lag(stats, spec),
    _say_detail_fill(details),
  ]
  if yearly:
    # 年度专属 3 类（不是率值句，risk 命中时也保留）
    seq += [
      _say_year_quarters(stats, spec),
      _say_year_mix(stats, spec),
      _say_year_repeat(stats, spec),
    ]
  sig_seq = [s['句子'] for s in signals if s.get('句子')]
  if sig_seq:
    seq = [seq[0], *sig_seq, *seq[1:]]
  limit = _MAX_SENTENCES_YEARLY if yearly else _MAX_SENTENCES
  return [s for s in seq if s][:limit]


def evaluate(stats: dict, details: dict | None, spec) -> dict:
  """返回 `{'rows': [...], 'summary': str, 'sentences': [...]}`。

  无达标信号时 `rows` 为空、`sentences` 为空列表、`summary` 为空串。
  行序固定（规模 → 影响 → 评分），最多 3 行 —— 亮点是结论摘要，不是把每个指标都夸一遍。
  年度事件改由 `_year_signals` 生成 rows（每条一个改善信号）。
  """
  stats = stats or {}
  signals = _active_signals(stats, details, spec)
  if signals:
    rows = [_row(s['亮点项'], s['本期表现'], s['数据依据']) for s in signals]
  else:
    rows = [r for r in (_volume(stats, spec), _impact(details), _scorecard(stats)) if r]
  sentences = _sentences(stats, details, spec)
  if _is_yearly(stats, spec):
    # 年度措辞只改显示文本（'本期表现' 键名不动，见 `_row`），周报/月报原样不变
    rows = [{**r, '本期表现': _ytext(r['本期表现']), '数据依据': _ytext(r['数据依据'])}
            for r in rows]
    sentences = [_ytext(s) for s in sentences]
  summary = ''.join(f'{s}。' for s in sentences)
  return {'rows': rows, 'summary': summary, 'sentences': sentences}
