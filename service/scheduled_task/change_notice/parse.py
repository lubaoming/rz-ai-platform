"""变更通知报文解析（纯函数：不连库、不调外部接口）。

现场有七种报文形态（实测样本 2026-12-02）：

- `lf`      【变更开始-通知】 / 【变更完成-通知】，竖线或换行分隔 `标签：值`（廊坊）
- `ph`      【…维护通告】开启 / `-开始` / 【…变更通告】-开启，编号列表 `1、标题：…`（平湖AB）
- `bracket` 【变更开始-<标题>】 / 【变更结束-…】，方括号字段 `【变更单号】值`（佛山/重庆）
- `plain`   【变更开始】<标题在括号外>，方括号字段（惠州，复用 `bracket` 解析，`fmt` 记 `bracket`）
- `repair`  【维修变更开始】 / 【维修变更完成】，方括号字段（惠州）
- `part`    【<地点>】-变更结束通知 / -变更开始通知，地点在括号里、动词在括号外（惠州 A2/A3）
- `card`    【<地点>】-变更通知-变更进展(开始|结束)（佛山/惠州机器人发的交互卡片标题）

解析全部纳入（见 `_ENABLED_FORMATS`）；**统计侧只从「交互卡片正文」取数**（2026-12-08 口径，
见 `workflow._parse_rows`）——纯文本报文不再纳入，但卡片正文可能是任意格式（lf/bracket/ph/
part/card），故格式层全开、入口只喂 interactive。`ph` 的「位置」是楼宇字母（Y楼/Z楼/W），
按 `_DC_ALIASES` 映射成数据中心代号；`part`/`card` 的园区代号从头部地点里取（`A2分部`→A2、
`平湖B1分部M3M4`→M3M4、`平湖D2分部`→D2）。
**必须保留【】**：`incident_stats.feishu._norm` 会把【】改成 []，这里不能复用。
噪声（值班名单/天气/@_all 说明）不含变更头，`detect_format` 返回空 → 丢弃。
"""

import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

_TZ = ZoneInfo('Asia/Shanghai')

_HTML_BREAK = re.compile(r'<\s*br\s*/?\s*>|<\s*/\s*(?:p|div)\s*>', re.I)
_HTML_TAG = re.compile(r'<[^>]+>')
_MD_HEADING = re.compile(r'(?m)^[ \t]{0,3}#{1,6}[ \t]+')
_MD_SEP_CELL = re.compile(r'^:?-{1,}:?$')

_RE_PH = re.compile(r'【[^】]{0,30}(?:维护通告|变更通告)】\s*[-－]?\s*(开启|开始|完成|结束|关闭)')
_RE_LF = re.compile(r'【\s*变更\s*(开始|完成|结束)\s*-?\s*通知\s*】')
_RE_REPAIR = re.compile(
  r'【\s*维修变更\s*(开始|完成|结束)\s*】\s*[|｜]?\s*([^【\n|｜]{0,60})')
_RE_BRACKET = re.compile(r'【\s*变更\s*(开始|完成|结束)\s*[-—－]\s*([^】]{1,60})】')
# 惠州另一种形态：括号里只有动词、标题紧跟在 `】` 后（不是 `【变更开始-标题】`）：
# `【变更开始】A3数据中心阈值调整` + 后续 `【变更单号】…` 方括号字段。与 `_RE_BRACKET`
# （括号内含 `-标题`）、`_RE_LF`（`-通知`）、`_RE_REPAIR`（`维修变更`）都不重叠。
_RE_BRACKET_PLAIN = re.compile(r'【\s*变更\s*(开始|完成|结束)\s*】\s*([^\n【]{1,60})')
# 佛山/惠州机器人发的**交互卡片**标题：`【A2分部】-变更通知-变更进展开始`
# （也有 `【惠州A3分部】-变更通知-变更进展结束`）。只认带「变更进展」的卡片；
# `-变更通知-变更开始`（无「进展」）**无任何时间**，不能纳入（否则出 anchor=None 幽灵行）。
_RE_CARD = re.compile(
  r'【\s*([^】]{0,40}?)\s*】\s*[-－—]\s*变更通知\s*[-－—]\s*变更进展\s*(开始|结束)')
# 惠州 `【A2分部】-变更结束通知` / `【惠州A3分部】-变更开始通知`：地点在括号里、动词在括号外。
# 与 `_RE_CARD` 不重叠（那条要 `-变更通知-变更进展`，本条是 `-变更(开始|结束|完成)通知`）。
_RE_PART = re.compile(
  r'【\s*([^】]{0,20}?)\s*】\s*[-－—]\s*变更\s*(开始|结束|完成)\s*通知')
# 报文以「更正：」开头 = 对上一条的更正（错发日期/内容后重发）。`build._pair_bucket`
# 用它让这条开始通知顶替上一条尚未完成的开始，避免错发的旧窗口留成「进行中」幽灵行。
_RE_CORRECTION = re.compile(r'^\s*更正\s*[:：]?')

_BRACKET_FIELD = re.compile(r'^【([^】]{1,20})】\s*[:：]?\s*(.*)$')
_NUMBERED = re.compile(r'^\d{1,2}\s*[、.．]\s*(.+)$')
_PLAIN = re.compile(r'^([^：:]{1,10})\s*[：:]\s*(.*)$')

# 标签 → 内部字段键（同义标签按「文本里先出现的先认」合并；负责人除外，见
# `_ACCUMULATE_KEYS` —— 多个负责人标签要累加，否则先出现的电话串会占住整列）
_ALIASES = {
  '变更工单号': 'ticket', '变更工单': 'ticket', '变更单号': 'ticket',
  '故障维修单号': 'ticket',
  '变更地点': 'dc', '位置': 'dc',
  '标题': 'title', '变更内容': 'title', '内容': 'title',
  # 卡片正文用「变更名称」写事项名（未登记且不含「名称」提示词时会污染上一字段「变更单号」）
  '变更名称': 'title',
  '变更等级': 'level', '等级': 'level',
  '变更影响范围': 'scope', '变更范围': 'scope', '影响范围': 'scope', '影响': 'scope',
  '变更设备': 'devices', '变更设备表': 'devices', '变更设备清单': 'devices',
  '屏蔽设备': 'shield_devices', '屏蔽设备表': 'shield_devices', '屏蔽设备清单': 'shield_devices',
  # 负责人三档（出口只取命中最高的一档、不合并）：① 变更操作人 = 真正执行变更的人，最高优先；
  # ② 负责人性质标签作兜底；③ 值班工程师/值班人员最后兜底。把「变更操作人」和「相关负责人/
  # 现场联系人(值班)」并进同一列，会把值班名单也当成操作人（一张卡片 4~6 个名字的根因）。
  '变更操作人': 'contact', '操作人': 'contact',
  '现场负责人': 'contact_owner', '变更负责人': 'contact_owner',
  '相关负责人': 'contact_owner', '现场联系人': 'contact_owner', '人员': 'contact_owner',
  '值班工程师': 'contact_fallback', '值班人员': 'contact_fallback',
  '计划开始时间': 'pstart', '预计开始时间': 'pstart',
  '计划结束时间': 'pend', '预计完成时间': 'pend', '预计结束时间': 'pend',
  # 惠州阈值变更的「阈值计划开始/结束时间」：含「计划」，恒为计划起止（不随开始/结束翻转）
  '阈值计划开始时间': 'pstart', '阈值计划结束时间': 'pend',
  '开始时间': 'astart', '结束时间': 'aend',
  '实际开始时间': 'astart', '实际结束时间': 'aend', '完成时间': 'aend',
  '变更描述': 'reason', '变更开始描述': 'reason', '操作原因': 'reason',
  '原由': 'reason', '变更原因': 'reason',
  '进展情况': 'progress', '进度': 'progress',
  '相关告警': 'alarm',
  '时间': 'window',
}

# 变更「开始」通知里的裸 `开始时间 / 结束时间` 就是**计划**起止（现场常省掉「计划」二字）；
# 「完成」通知里的裸 `开始时间 / 结束时间` 才是**实际**起止。故只在「开始」通知（status 进行中）
# 里把这两个标签改写为计划键，其余标签仍按 `_ALIASES`。
_START_TIME_ALIASES = {'开始时间': 'pstart', '结束时间': 'pend'}

# 已知噪声标签：不取值、也不并入上一条字段（否则会污染「变更操作人」）
_IGNORED_LABELS = frozenset({'发送范围'})

# 需要累加而非首见即定的字段键：变更操作人 / 负责人性质 / 值班兜底三档，各自可来自多个标签
_ACCUMULATE_KEYS = frozenset({'contact', 'contact_owner', 'contact_fallback'})

# 解析全部变更报文形态：廊坊式 `lf`（`【变更开始-通知】` + 标签：值）、方括号式 `bracket`
# （佛山/重庆 `【变更开始-<标题>】` + 【标签】值）、平湖编号列表 `ph`（`【…维护通告】开启`，
# 无工单号，位置按 `_DC_ALIASES` 映射数据中心）、惠州 `repair`（维修变更，无计划时间）
# 与 `part`（`【A2分部】-变更结束通知`，地点在括号里）、机器人交互卡片 `card`。
# 2026-12-08 口径：格式全开（卡片正文可能是这些形态），但**入口只喂 interactive**（见
# `workflow._parse_rows`），纯文本报文不再进统计；开始/结束按既有配对逻辑合并。
_ENABLED_FORMATS = frozenset({'lf', 'bracket', 'ph', 'card', 'repair', 'part'})

# 未登记标签里命中这些词才值得交给模型兜底；否则仍按续行处理
# （`5F-3#电力室:` 这类影响范围的续行没有语义提示词，不能被当成缺失字段）。
_HINT_RE = re.compile(r'时间|描述|负责人|联系人|操作人|地点|位置|内容|等级|范围|设备|工单|单号|标题|'
                      r'原因|进展|进度|告警|人员')

# 负责人字段清洗：先合并「秦   昊」这类大字间距，再按分隔符切，剥掉前缀标签与电话/工号。
# 现场把电话、姓名、多个负责人标签堆在同一字段里，故要能从中只挑出姓名。
_CJK_GAP = re.compile(r'(?<=[\u4e00-\u9fa5])[\s\u00a0]{2,}(?=[\u4e00-\u9fa5])')
# 分隔符：顿号/逗号/分号/斜杠/空白/冒号/括号，**外加现场用来连接多个姓名的符号**
# （`.` `+` `&` `~` 及全角变体）。这些连接符原先漏在分隔符外，会被 `_DIGIT_PUNCT` 直接删掉，
# 把「张坤.王泽涵.朱涵涛」粘成一个 8 字假姓名。`·`（少数民族名中的圆点）绝不能进这里。
_NAME_SEP = re.compile(r'[、，,；;|/\\\s：:（）()【】\[\].+&~～＆＋。]+')
_LABEL_PREFIX = re.compile(
  r'^(?:变更操作人|操作人|现场负责人|变更负责人|相关负责人|值班工程师|现场联系人|联系方式|'
  r'负责人|联系人|工程师|电话|手机|值班|人员|姓名)+')
# 普通姓名 2~4 汉字；带「·」的少数民族姓名可更长（各段 2~6）。
# 上限收紧：像「张坤王泽涵朱涵涛」这种粘连体超过 4 字直接判非法 → 交给模型兜底，不再当假姓名。
_NAME_PLAIN = re.compile(r'^[\u4e00-\u9fa5]{2,4}$')
_NAME_ETHNIC = re.compile(r'^[\u4e00-\u9fa5]{2,6}·[\u4e00-\u9fa5]{2,6}$')
# 机构/部门词不是人名（惠州实测「相关负责人：运维部：」把「运维部」当成了负责人）：
# 值按 `：` 切开后，`运维部` 恰好 3 个汉字、命中 `_NAME_PLAIN`，被误收为姓名。
# 判据：≥3 字且以强机构后缀收尾 → 整段按部门剔除；同段里的真名（如「运维部：张三」）
# 照常保留。「科」刻意排除——「李科」「张科」是常见真实姓名，与「运维科」这类部门无法
# 靠字形可靠区分，宁可不判，避免误杀真实姓名。
_ORG_SUFFIX = re.compile(r'(?:部|处|室|组|班|队|站|库|厂|所|办|中心|公司|园区|集团)$')
# 值侧剥掉标签前缀后仍残留字段名片段（`值班室电话`→`室电话`、`工号电话`→`电话`）：
# 含这些词的候选一律不是姓名。只收强非人名信号，避免误杀真实姓名。
# 角色子标签词（执行人/监督人/监护人/配合人/协助人）不是姓名：报文常写
# `变更操作人：执行人：付明振、监督人：欧阳瑞宏`，执行人和监督人**都计入变更操作人**
# （用户口径 2026-12-09），但角色词本身要被剔除，否则「执行人」「监督人」会被当 3 字姓名入列。
_NON_NAME = re.compile(
  r'电话|手机|工号|号码|邮箱|地址|人员|值班|班长|班组|负责人|联系人|工程师|姓名|'
  r'执行人|监督人|监护人|配合人|协助人')
_DIGIT_PUNCT = re.compile(r'[\d\-—+_.]+')

_DT_CN = re.compile(
  r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*'
  r'(\d{1,2})\s*[:：]\s*(\d{1,2})(?:\s*[:：]\s*(\d{1,2}))?')
_DT_DASH = re.compile(
  r'(\d{4})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*日?[\s\-T]+'
  r'(\d{1,2})\s*[:：]\s*(\d{1,2})(?:\s*[:：]\s*(\d{1,2}))?')
_RANGE_CN = re.compile(r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日')
_RANGE_DASH = re.compile(r'(\d{4})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})')
_TIME_PAIR = re.compile(r'(\d{1,2})\s*[:：]\s*(\d{1,2})')

_DC_TOKEN = re.compile(r'^(?:[ACD]\d{1,2}|B\d{1,2}M\d{1,2}(?:M\d{1,2})?|M\d{1,2}M\d{1,2})$')
# 从地点自由文本里抠数据中心代号（`平湖D2分部`→D2、`平湖B1分部M3M4`→M3M4、`A2分部`→A2、
# `平湖B1M3M4分部`→B1M3M4 整段）。前后不能紧邻字母/数字：避免把 `B1M3M4` 截成 `B1M3`。
_DC_CODE = re.compile(
  r'(?<![A-Za-z0-9])(?:[ACD]\d{1,2}|B\d{1,2}M\d{1,2}(?:M\d{1,2})?|M\d{1,2}M\d{1,2})(?![A-Za-z0-9])')
_DC_B1_MULTI = re.compile(r'^B\d{1,2}(M\d{1,2}M\d{1,2})$')
# 平湖 ET15 编号列表按楼宇字母写位置（2、位置：Y楼），映射到数据中心代号
_DC_ALIASES = {'Y楼': 'A1', 'Z楼': 'A2', 'W楼': 'M3M4', 'D2楼': 'D2',
               'Y': 'A1', 'Z': 'A2', 'W': 'M3M4'}


def _canon_dc(code: str) -> str:
  """统一数据中心代号：`B1M3M4` → `M3M4`（与既有 `W楼→M3M4` 一致），其余原样。"""
  code = (code or '').strip().upper()
  m = _DC_B1_MULTI.match(code)
  return m.group(1) if m else code


def normalize_text(text: str) -> str:
  """HTML 断行 → `\\n`、剥标签、NBSP 归空格、剥卡片 lark_md 粗体 `**`、NFKC（**保留【】**）。

  卡片正文常写 `**变更名称**：值`；不先去 `**`，`_PLAIN`/`_BRACKET_FIELD` 会把标签连 `**`
  一起捕获（`**变更名称**`），别名查不到 → 字段静默丢失。故在 NFKC 前一并剥离。
  """
  value = (text or '').replace('\u00a0', ' ').replace('**', '')
  value = _HTML_BREAK.sub('\n', value)
  value = _HTML_TAG.sub('', value)
  value = unicodedata.normalize('NFKC', value)
  # markdown 标题前缀（`### 变更设备`）剥掉，标题行才能作为字段锚点被识别
  return _MD_HEADING.sub('', value)


def _status_of(verb: str) -> str:
  return '已完成' if verb in ('完成', '结束', '关闭') else '进行中'


def _is_header_line(line: str) -> bool:
  return any(p.search(line)
             for p in (_RE_PH, _RE_LF, _RE_REPAIR, _RE_BRACKET, _RE_BRACKET_PLAIN,
                       _RE_CARD, _RE_PART))


def detect_format(text: str) -> tuple[str, str, str]:
  """→ `(fmt, 头里带的标题, 执行状态)`；非变更报文返回 `('', '', '')`。"""
  m = _RE_PH.search(text)
  if m:
    return 'ph', '', _status_of(m.group(1))
  m = _RE_LF.search(text)
  if m:
    return 'lf', '', _status_of(m.group(1))
  m = _RE_REPAIR.search(text)
  if m:
    return 'repair', (m.group(2) or '').strip(), _status_of(m.group(1))
  m = _RE_BRACKET.search(text)
  if m:
    return 'bracket', (m.group(2) or '').strip(), _status_of(m.group(1))
  m = _RE_BRACKET_PLAIN.search(text)
  if m:
    # 惠州明文形态：`【变更开始】<标题在括号外>`，复用 bracket 的方括号字段解析。
    return 'bracket', (m.group(2) or '').strip(), _status_of(m.group(1))
  m = _RE_CARD.search(text)
  if m:
    return 'card', '', _status_of(m.group(2))
  m = _RE_PART.search(text)
  if m:
    # 头部地点（`A2分部` / `惠州A3分部`）留空标题，由正文 `变更名称/标题/内容` 提供，
    # 园区代号在 `parse_message` 里从这段地点取。
    return 'part', '', _status_of(m.group(2))
  return '', '', ''


def _field_key(label: str, is_start: bool = False) -> str:
  key = label.strip()
  if is_start:
    return _START_TIME_ALIASES.get(key) or _ALIASES.get(key, '')
  return _ALIASES.get(key, '')


def _classify_line(line: str, is_start: bool = False) -> tuple[str, str, str]:
  """→ `('field', key, value)` / `('unknown', label, value)` / `('cont', '', text)` /
  `('skip', '', '')`。

  `unknown` = 未登记但带语义提示词的标签（如 `变更完成描述`）→ 交给模型兜底，
  **不并入上一条字段**（原先会污染「变更操作人」）。
  """
  m = _BRACKET_FIELD.match(line)
  if m:
    label = m.group(1).strip()
    if label in _IGNORED_LABELS:
      return 'skip', '', ''
    if _field_key(label, is_start):
      return 'field', _field_key(label, is_start), m.group(2).strip()
    if _HINT_RE.search(label):
      return 'unknown', label, m.group(2).strip()
  m = _NUMBERED.match(line)
  if m:
    inner = m.group(1).strip()
    for pattern in (_BRACKET_FIELD, _PLAIN):
      m2 = pattern.match(inner)
      if m2 and _field_key(m2.group(1), is_start):
        return 'field', _field_key(m2.group(1), is_start), m2.group(2).strip()
    m2 = _BRACKET_FIELD.match(inner) or _PLAIN.match(inner)
    label = m2.group(1).strip() if m2 else ''
    if label in _IGNORED_LABELS:
      return 'skip', '', ''
    if label and _HINT_RE.search(label):
      return 'unknown', label, m2.group(2).strip()
    return 'skip', '', ''
  m = _PLAIN.match(line)
  if m:
    label = m.group(1).strip()
    if label in _IGNORED_LABELS:
      return 'skip', '', ''
    if _field_key(label, is_start):
      return 'field', _field_key(label, is_start), m.group(2).strip()
    if _HINT_RE.search(label):
      return 'unknown', label, m.group(2).strip()
  # 无冒号的裸标题行（`变更设备` / `### 变更设备` / `【变更设备】` 剥括号后）＝字段锚点，
  # 开一个空值字段，后续表格行 / 续行并入它。
  bare = line.strip().lstrip('-•·* \t').strip()
  if bare and _field_key(bare, is_start):
    return 'field', _field_key(bare, is_start), ''
  return 'cont', '', line


def _is_table_sep(line: str) -> bool:
  """markdown 表格分隔行（`|---|---|` / `|:--|--:|`）。"""
  s = line.strip()
  if '|' not in s:
    return False
  cells = [c.strip() for c in s.strip('|').split('|')]
  return bool(cells) and all(_MD_SEP_CELL.match(c) for c in cells)


def _table_cells(line: str) -> list[str]:
  """表格行 → 去空白、去空单元格的单元格文本列表。"""
  s = line.strip()
  if s.startswith('|'):
    s = s[1:]
  if s.endswith('|'):
    s = s[:-1]
  return [c.strip() for c in s.split('|') if c.strip()]


def _extract_fields(norm: str, is_start: bool = False) -> tuple[dict[str, str], list[str]]:
  """逐行取 `标签：值`，无标签非空行作为上一条值的续行（首见标签优先）。

  负责人三档键（`contact` / `contact_owner` / `contact_fallback`）**累加**而非首见即定：
  现场常把值班电话、值班工程师、变更负责人堆在多个标签里，先出现的可能是电话串。
  返回 `(fields, unknown_labels)`；未知语义标签只记名字，值交给模型兜底。

  表格（markdown 表格 / 卡片 table 组件经 `workflow` 渲染成 markdown 行）不当普通行拆：
  分隔行与表头行跳过，数据行首格命中标签→成字段，否则作为 `last_key` 的续行并入
  （单元格用 `；` 连成一行可读文本）；非表格行仍按 `|` 拆段（`lf` 格式的 `标签：值 | 标签：值`）。
  """
  fields: dict[str, str] = {}
  unknown: list[str] = []
  last_key = ''
  lines = norm.split('\n')

  def set_field(key: str, value: str) -> None:
    if key in _ACCUMULATE_KEYS:
      prev = fields.get(key, '')
      if value and value not in prev:
        fields[key] = f'{prev}\n{value}' if prev else value
      elif not prev:
        fields[key] = value
    elif key not in fields or (not fields[key] and value):
      fields[key] = value

  in_table = False
  for idx, raw in enumerate(lines):
    line = raw.strip()
    if not line:
      continue
    if _is_table_sep(line):
      in_table = True
      continue
    nxt = next((l.strip() for l in lines[idx + 1:] if l.strip()), '')
    if '|' in line and _is_table_sep(nxt):
      # 表头行（下一行是分隔行）→ 跳过，进入表格态
      in_table = True
      continue
    # 非表格行可能是单行 `lf` 报文（`【变更开始-通知】 | 标签：值 | …`）：表头判断必须在
    # 按 `|` 拆段之后做，否则整行会被 `_is_header_line` 吞掉。
    wrapped = line.startswith('|') or line.endswith('|')
    plain = _PLAIN.match(line)
    label = plain.group(1).strip() if plain else ''
    looks_field = bool(label and (_field_key(label, is_start)
                                  or _HINT_RE.search(label)))
    is_row = '|' in line and (
      wrapped or (in_table and not looks_field and not _is_header_line(line)))
    if is_row:
      cells = _table_cells(line)
      in_table = True
      if not cells:
        continue
      first_key = _field_key(cells[0], is_start)
      if first_key:
        set_field(first_key, '；'.join(cells[1:]))
        last_key = first_key
      elif last_key:
        row_text = cells[0] if len(cells) == 1 else f'{cells[0]}：{"；".join(cells[1:])}'
        fields[last_key] = f'{fields.get(last_key, "")}\n{row_text}'.strip('\n')
      continue
    in_table = False
    for seg in raw.split('|'):
      seg = seg.strip()
      if not seg or _is_header_line(seg):
        continue
      kind, key, value = _classify_line(seg, is_start)
      if kind == 'field':
        set_field(key, value)
        last_key = key
      elif kind == 'unknown':
        if key not in unknown:
          unknown.append(key)
        last_key = ''
      elif kind == 'cont':
        if last_key and seg:
          fields[last_key] = f'{fields.get(last_key, "")}\n{seg}'.strip('\n')
  return fields, unknown


_CJK_CHAR = re.compile(r'[\u4e00-\u9fa5]')


def _merge_name_gaps(text: str) -> str:
  """大空格按语境处理：两侧都是单字才并（`秦   昊` → `秦昊`，姓名内部字间距）；
  其余（如 `赵磊   韩利扬`）替换成普通空格，交给 `_NAME_SEP` 拆成两个姓名。"""
  out: list[str] = []
  pos = 0
  for m in _CJK_GAP.finditer(text):
    left = m.start()
    while left > 0 and _CJK_CHAR.match(text[left - 1]):
      left -= 1
    right = m.end()
    while right < len(text) and _CJK_CHAR.match(text[right]):
      right += 1
    out.append(text[pos:m.start()])
    out.append('' if (m.start() - left == 1 and right - m.end() == 1) else ' ')
    pos = m.end()
  out.append(text[pos:])
  return ''.join(out)


# 负责人/负责人性质标签里常夹着值班块（`现场联系人：值班电话… 值班工程师：张羽俊…`）：
# 从第一个「值班(电话/工程师/人员/二线/一线/室/班组/联系)」起到**行尾**剥掉，避免把值班
# 名单并进负责人列（值班工程师另有 `contact_fallback` 档做最后兜底）。
_DUTY_BLOCK = re.compile(r'值班(?:电话|工程师|人员|二线|一线|室|班组|联系)')


def _strip_duty(text: str) -> str:
  """逐行剥掉从第一个值班块起到行尾的部分（保留值班块之前的负责人姓名）。"""
  if not text:
    return ''
  kept: list[str] = []
  for line in text.split('\n'):
    m = _DUTY_BLOCK.search(line)
    kept.append(line[:m.start()] if m else line)
  return '\n'.join(kept)


def contact_names(value: str) -> list[str]:
  """负责人字段 → 姓名列表（去重）。剥号码/工号/标签前缀，认不出就返回 []。

  现场写法示例：`值班电话：023-68174134\n值班工程师：朱传佳：18600886680\n秦   昊：16636732002`
  → `['朱传佳', '秦昊']`。

  冒号左侧是标签/字段名（如 `值班室电话`），右侧才是值：左侧只有本身是纯人名才收，
  绝不对标签剥前缀（否则 `值班室电话` 会剥出残余 `室电话` 当成姓名）。
  """
  names: list[str] = []
  text = _merge_name_gaps(value or '')
  pieces = re.split(r'[：:]', text)
  for idx, piece in enumerate(pieces):
    label_side = idx < len(pieces) - 1  # 后面还有冒号 → 本段是冒号左侧
    for tok in _NAME_SEP.split(piece):
      tok = tok.strip()
      if not tok:
        continue
      if label_side:
        if _LABEL_PREFIX.match(tok):     # 标签词开头 → 整段是字段标签，不产姓名
          continue
        cand = _DIGIT_PUNCT.sub('', tok).strip()
      else:
        cand = _LABEL_PREFIX.sub('', tok)          # 值侧：允许剥粘连标签前缀
        cand = _DIGIT_PUNCT.sub('', cand).strip()
      if not cand:
        continue
      if _NON_NAME.search(cand):
        continue
      if len(cand) >= 3 and _ORG_SUFFIX.search(cand):
        continue
      if (_NAME_PLAIN.match(cand) or _NAME_ETHNIC.match(cand)) and cand not in names:
        names.append(cand)
  return names


def _build(y, mo, d, h, mi, s) -> datetime | None:
  try:
    return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0), tzinfo=_TZ)
  except (TypeError, ValueError):
    return None


def parse_dt(value: str) -> datetime | None:
  """`2026-11-19 08:30` / `2026-11-19-07:30` / `2026年11月17日 13:00` → datetime。

  只有日期没有时分返回 None（不拿 00:00 硬凑）。
  """
  text = (value or '').strip()
  if not text:
    return None
  m = _DT_CN.search(text) or _DT_DASH.search(text)
  if not m:
    return None
  groups = m.groups()
  return _build(groups[0], groups[1], groups[2], groups[3], groups[4],
                groups[5] if len(groups) > 5 else None)


def parse_range(value: str) -> tuple[datetime | None, datetime | None]:
  """平湖 `时间：2026年11月19日 8:40-22:00` → (开始, 结束)。"""
  text = (value or '').strip()
  if not text:
    return None, None
  m = _RANGE_CN.search(text) or _RANGE_DASH.search(text)
  if not m:
    return None, None
  y, mo, d = m.groups()
  pairs = _TIME_PAIR.findall(text[m.end():])
  if not pairs:
    return None, None
  start = _build(y, mo, d, pairs[0][0], pairs[0][1], 0)
  end = _build(y, mo, d, pairs[1][0], pairs[1][1], 0) if len(pairs) > 1 else None
  return start, end


def _dc_of(ticket_no: str, dc_raw: str) -> str:
  """工单号里的数据中心代号优先（`RZKJ-LF-A6-…` → A6），再退回地点文本。"""
  for part in (ticket_no or '').split('-'):
    token = part.strip().upper()
    if _DC_TOKEN.match(token):
      return _canon_dc(token)
  plain = (dc_raw or '').strip()
  m = _DC_CODE.search(plain.upper())
  if m:
    return _canon_dc(m.group(0))
  if plain in _DC_ALIASES:
    return _DC_ALIASES[plain]
  # 平湖「位置」常把楼宇别名夹进更长的地点串（如 `Z楼M2模组冷冻站`）。
  # 只按「X楼」形态做包含匹配；裸字母 Y/Z/W 太宽（任意文本都能命中）不参与。
  upper = plain.upper()
  for alias in ('Y楼', 'Z楼', 'W楼', 'D2楼'):
    if alias in upper:
      return _DC_ALIASES[alias]
  # 仅当地点文本本身就是数据中心编码形态才采用；`平湖D2分部` 这类整串不原样当 dc
  return _canon_dc(upper) if _DC_TOKEN.match(upper) else ''


def change_type(level_raw: str) -> str:
  """原等级 → 变更类型分桶（无依据不推断，空即「未标注」）。"""
  text = level_raw or ''
  if '紧急' in text or '临时' in text:
    return '临时新增紧急变更'
  if '高' in text:
    return '高风险变更'
  if '中' in text:
    return '中风险变更'
  if '低' in text:
    return '低风险变更'
  return '未标注'


def parse_message(text: str, create_time: int, park: str = '', sender: str = '') -> dict | None:
  """一条群消息 → 变更事件 dict；不是变更通知返回 None。"""
  norm = normalize_text(text)
  is_correction = bool(_RE_CORRECTION.match(norm))
  fmt, header_title, status = detect_format(norm)
  if fmt not in _ENABLED_FORMATS:
    return None
  # 「开始」通知里的裸 开始时间/结束时间 = 计划起止（现场常省「计划」二字）；在「取消」翻转前定。
  fields, unknown = _extract_fields(norm, status == '进行中')

  ticket_no = fields.get('ticket', '')
  title = fields.get('title', '') or header_title
  level_raw = fields.get('level', '')

  planned_start = parse_dt(fields.get('pstart', ''))
  planned_end = parse_dt(fields.get('pend', ''))
  if planned_start is None and planned_end is None and fields.get('window'):
    planned_start, planned_end = parse_range(fields['window'])

  # 「取消」只可能改写未完成的单；已完成的通知不因描述里出现该词被翻转
  if status == '进行中' and '取消' in norm[:200]:
    status = '已取消'

  # 变更操作人 = 三档按优先级**只取一档**（or 短路，不合并）：变更操作人 > 负责人性质（剥值班块）
  # > 值班兜底；只保留姓名（电话/工号剥掉）。命中高档即止，低档不再并进来。
  contact = (contact_names(_strip_duty(fields.get('contact', '')))
             or contact_names(_strip_duty(fields.get('contact_owner', '')))
             or contact_names(fields.get('contact_fallback', '')))

  dc = _dc_of(ticket_no, fields.get('dc', ''))
  if not dc and fmt in ('part', 'card'):
    # 正文常不带「地点」字段，园区代号写在头部地点里（`A2分部`→A2、`惠州A3分部`→A3、
    # `平湖B1分部M3M4`→M3M4、`平湖D2分部`→D2）
    hm = (_RE_PART if fmt == 'part' else _RE_CARD).search(norm)
    dm = _DC_CODE.search((hm.group(1) if hm else '').upper())
    dc = _canon_dc(dm.group(0)) if dm else ''

  return {
    'park': park,
    'dc': dc,
    'title': title.strip(),
    'status': status,
    'type': change_type(level_raw),
    'level_raw': level_raw.strip(),
    'ticket_no': ticket_no.strip(),
    'planned_start': planned_start,
    'planned_end': planned_end,
    'actual_start': parse_dt(fields.get('astart', '')),
    'actual_end': parse_dt(fields.get('aend', '')),
    'reason': fields.get('reason', '').strip(),
    'scope': fields.get('scope', '').strip(),
    'devices': fields.get('devices', '').strip(),
    'shield_devices': fields.get('shield_devices', '').strip(),
    'contact': '、'.join(contact),
    'progress': fields.get('progress', '').strip(),
    'sender': (sender or '').strip(),
    'msg_time': int(create_time or 0),
    'fmt': fmt,
    # 内部键：未识别的语义标签 + 归一后的原文，供 `extract.py` 模型兜底；
    # `build` 只读声明字段，这两个键不进任何输出列。
    'unknown': unknown,
    # 内部键：以「更正：」开头 = 对上一条的更正，`build._pair_bucket` 据此顶替上一条
    # 未完成的开始（错发日期/内容后重发）；不进任何输出列。
    'is_correction': is_correction,
    '_text': norm,
  }
