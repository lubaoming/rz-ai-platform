"""附件检查：四类上传位的齐全性、传错位置与保密协议/安全交底书签署项漏填。

四类附件中，服务报告/培训报告只看上传位有没有文件、文件名有没有明显传错。
保密协议和安全交底书的每份文档下载正文：先按版面标题判所属类别（发现传错位置），
再按正文栏目确定性判断签署项（供应商名称、工程师姓名、联系方式、身份证号、
交底人员、服务单位、服务人员、时间）有没有漏填。下载/解析/OCR 失败、标题对不上
任何一类时，直接报「无法读取/无法判定类别，需人工核查」并写明原因，不静默放过。

判类别只看文档标题和文件名：正文条款里也写着类别名，整篇交给模型既慢又容易误判。
两者都对不上时，才把标题行交给文本模型补判。
签署项按正文区间判空，判空的再渲染签署区交视觉模型逐栏抄写：抄到内容算已填，
抄不到才报缺填——手写签名常常既读不成文字、也不留图片标记，只有看图才认得出。

有文本层的 PDF/docx 直接读文字。PDF 和图片统一交给现场自建的 MinerU
（vlm-engine，对交底书/保密协议的手写字段识别更全）转成 markdown 文字：
电子版 PDF 用原生文本解析、扫描件开 OCR，两种方式都能读到内嵌的签名图片——
手写签名会被读成文字，读不出的会留成 `[图片N]` 标记，判签署项时都算该栏已填。
"""
import asyncio
import base64
import hashlib
import json
import logging
import re
import tempfile
import threading
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import httpx
from pymongo import UpdateOne

from config.mongodb_conn import mongodb_manager
from config.settings import settings
from service.supplier_compliance.judge import KIND_WORDS

logger = logging.getLogger(__name__)


# 四类附件名，与 judge.ATTACHMENT_SLOTS 的类别保持一致
CATEGORIES = ('供应商服务报告', '供应商培训报告', '供应商服务保密协议', '供应商服务前安全交底书')

_CACHE_COLLECTION = 'supplier_compliance_file_kind'  # 文件级缓存：包含的类别 + 签署项缺口
_CACHE_VER = 35          # 缓存口径版本：判类别/签署项规则或补判提示词变化时升版本，旧结论重判
_MAX_FILES = 5           # 单批文件数上限：控制单批下载与 OCR 的内存占用
_DOWNLOAD_TIMEOUT = 60   # 单文件下载超时（秒）
_BATCH_CONCURRENCY = 2   # 分批处理并发：每批含下载与 MinerU 解析
_CONCURRENCY = 6         # 下载/解析并发
_OCR_CONCURRENCY = 3     # MinerU 解析并发：与服务端 3 路并行对齐
_LLM_CONCURRENCY = 2     # 文本模型复核并发：只在规则判不出时触发，量很小
_CACHE_TEXT_MAX = 30000  # 缓存正文长度上限：判类别和签署项只看开头标题和文末签署区
_VISION_MAX_PAGES = 1    # 没有版面坐标时只发最后一页：签署区在文末，往前第二页极少用到
_VISION_SCALE = 2.5      # 渲染倍率：签名笔画细，放大后模型才看得清
_VISION_CROP = (0.4, 1.0)     # 没有版面坐标时的退路：裁掉页面上部 40%，保留签署区所在的下部
_VISION_MIN_WIDTH = 900       # 精确裁剪后宽度太小时放大到该值，保证手写看得清
_VISION_MAX_WIDTH = 1400     # 图片附件缩到该宽度内，控制图片 token
_VISION_CONCURRENCY = 2      # 视觉复核并发：与对话共用同一模型实例，压低同时占用量
_VISION_TIMEOUT = 180        # 视觉复核单次超时（秒）：与对话排队时 60s 默认值不够用

# 签署项视觉复核专用客户端：超时单独放宽，不改动共用的 model_gateway
_VISION_CLIENT = None


def _get_vision():
  """签署项视觉复核专用客户端；首次使用时按配置创建，进程内复用。"""
  from openai import AsyncOpenAI

  global _VISION_CLIENT
  if _VISION_CLIENT is None:
    base = settings.VISION_BASE_URL or settings.LLM_BASE_URL
    if not base:
      raise RuntimeError('视觉模型未配置 (VISION_BASE_URL / LLM_BASE_URL)')
    _VISION_CLIENT = AsyncOpenAI(
      api_key=settings.VISION_API_KEY or settings.LLM_API_KEY,
      base_url=base, timeout=_VISION_TIMEOUT, max_retries=0)
  return _VISION_CLIENT

# pypdfium2 非线程安全：多线程同时解析同一进程会触发原生崩溃（WinError 0xc000001d），
# 并发下载解析都走 to_thread，必须用全局锁串行化 PDFium 调用
_PDF_LOCK = threading.Lock()

# 保密协议与安全交底书要核查的签署项（按类别区分，字段名与文档栏目一致）
_SIGN_FIELDS = {
  '供应商服务保密协议': ('供应商名称', '服务工程师姓名', '联系方式', '身份证号'),
  '供应商服务前安全交底书': ('交底人员', '服务单位', '服务人员', '时间'),
}

def _cache():
  return mongodb_manager.db[_CACHE_COLLECTION]


def _key(item: dict) -> str:
  """缓存键：优先附件 id，缺 id 时按文件名摘要。"""
  file_id = str(item.get('file_id') or '')
  if file_id:
    return file_id
  return 'name:' + hashlib.sha1(str(item.get('file_name') or '').encode()).hexdigest()


def _file_of(item: dict) -> dict:
  """问题里带的附件：id 供后端换新链接，文件名供页面直接显示。"""
  return {'id': str(item.get('file_id') or ''), 'name': str(item.get('file_name') or '')}


def _kinds_of(value) -> list[str]:
  """把缓存里的类别列表规范成四类之内的去重列表（其他/无法判断一律忽略）。"""
  if not isinstance(value, list):
    return []
  out: list[str] = []
  for item in value:
    kind = str(item or '').strip()
    if kind in CATEGORIES and kind not in out:
      out.append(kind)
  return out


# 签署栏目在正文里的标签写法（模板是打印体，冒号后才是填写内容）
_SIGN_LABELS = {
  '供应商名称': r'(?:供应商名称|公司名称|单位名称)',
  '服务工程师姓名': r'(?:服务工程师姓名|工程师姓名|工程师|姓名)',
  '联系方式': r'(?:联系方式|联系电话|电话|手机)',
  '身份证号': r'身份证号?',
  '交底人员': r'(?:交底人员|交底人签字|交底人)',
  '服务单位': r'(?:服务单位|服务单位名称)',
  '服务人员': r'(?:服务人员|作业人员|施工人员|服务人)',
  '时间': r'(?:交底时间|签字日期|日期|时间)',
}

# 判断「栏目是否填了」时忽略的标点/占位符号（含 OCR 常见的 × ~ …）
_SIGN_NOISE = re.compile(r'[\s:：.。,，;；、_\-—~～…·/\\|()（）\[\]【】<>《》]')

# 纯占位：XX、OO 这类模板遗留，看着有字其实没填
_PLACEHOLDER = re.compile(r'[xX×oO0]{2,}')

# 下一个栏目标签：OCR 常把多个栏目压成一行，取值时截到下一个「标签：」之前
_NEXT_LABEL = re.compile(
  r'(?:供应商名称|公司名称|单位名称|服务工程师姓名|工程师姓名|姓名'
  r'|联系方式|联系电话|电话|手机'
  r'|身份证号?(?:[（(][^）)]{0,20}[）)])?|交底人员|交底人签字|交底人'
  r'|服务单位|服务人员|作业人员|施工人员|服务人'
  r'|交底时间|签字日期|日期|时间)\s*[:：]')


# 标题关键词：标题里出现这些词就归到对应类别。只匹配标题行，不看正文。
# 与 judge 共用同一张表，避免两边口径漂移（曾因「考核」只在 judge 侧有而漏判类别）
_KIND_ALIASES = KIND_WORDS
_TITLE_MAX_LEN = 30      # 标题行长度上限，超过按正文处理
_TITLE_HEAD_LINES = 3    # `#` 行没命中时回看开头几行：页眉/公司名常被标成 `#`，真标题在其后


def _match_kinds(lines: list[str]) -> list[str]:
  """在一组候选行里按别名表找类别，命中几类就是几类。"""
  flat = [re.sub(r'\s+', '', ln) for ln in lines]
  return [kind for kind, aliases in _KIND_ALIASES.items()
          if any(alias in line for line in flat for alias in aliases)]


def _title_lines(text: str) -> list[str]:
  """挑出用于判类别的候选行：有 `#` 标题就用标题，否则用开头几行短行。"""
  lines = [ln.strip() for ln in (text or '').splitlines()]
  heads = [ln.lstrip('#').strip() for ln in lines if ln.startswith('#')]
  return heads or [ln for ln in lines[:_TITLE_HEAD_LINES]
                   if 0 < len(ln) < _TITLE_MAX_LEN]


def _kinds_by_title(text: str) -> list[str]:
  """按版面标题判类别：只认标题行，条款正文里出现类别名不会误判。

  MinerU 会把版面标题输出成 `#` 行，优先用它——混装文档每份材料各有一个标题，
  逐行匹配即得多类。实测有的文件把页眉/公司名标成了 `#`、真正的标题落在下一行
  没有标记，所以 `#` 行一个都没命中时回看开头几行短行。
  一个词都对不上时返回空列表，由调用方交模型补判。
  """
  lines = [ln.strip() for ln in (text or '').splitlines()]
  kinds = _match_kinds(_title_lines(text))
  if kinds:
    return kinds
  return _match_kinds([ln for ln in lines[:_TITLE_HEAD_LINES]
                       if 0 < len(ln) < _TITLE_MAX_LEN])


def _kinds_by_name(file_name: str) -> list[str]:
  """按文件名判类别：标题被 OCR 认错、或版面根本没标题时，文件名是最直接的线索。

  只在标题一个都对不上时才看文件名，标题命中就不用它——文件名可能挂错。
  """
  stem = file_name.rsplit('.', 1)[0] if '.' in file_name else file_name
  return _match_kinds([stem])


def _filled(value: str) -> str:
  """区间里有没有实际内容：只写一个姓也算填了，纯占位和标点算空。"""
  clean = _SIGN_NOISE.sub('', value or '')
  return 'filled' if clean and not _PLACEHOLDER.fullmatch(clean) else 'empty'


def _table_values(text: str) -> dict[str, str]:
  """表格形式的签署区：MinerU 会转成 `| 标签 | 值 |`，冒号正则在这里匹配不到。"""
  out: dict[str, str] = {}
  for line in (text or '').splitlines():
    if '|' not in line:
      continue
    cells = [c.strip() for c in line.strip().strip('|').split('|')]
    for idx, cell in enumerate(cells[:-1]):
      for field, pat in _SIGN_LABELS.items():
        if re.fullmatch(pat, cell):
          out[field] = cells[idx + 1]
  return out


def _sign_status(text: str, kinds: list[str]) -> dict[str, str]:
  """按签署栏目标签从正文取值，返回 `{字段: filled/empty/unknown}`。

  - filled：标签存在且冒号后（或表格右边一格）有内容；
  - empty：标签存在但区间内为空（只有标点、下划线、占位提示）；
  - unknown：标签没识别出来（可能被截断或 OCR 漏字），不报缺。

  一份文档里常有多个签署区（多人合并扫描），每栏取最后一处标签；
  值的右边界严格截到下一个栏目标签，不能像 `[^\n]*` 那样吃到全文，
  否则第一处空标签会把后面各组的值都吞进区间、判成空。
  """
  # 去掉全部空白（含换行）：OCR 常把标签和手写值分到两行，按行取值会把值当成空
  flat = re.sub(r'\s+', '', text or '')
  table = _table_values(text)
  marks = [m.start() for m in _NEXT_LABEL.finditer(flat)]
  out: dict[str, str] = {}
  for kind in kinds:
    for field in _SIGN_FIELDS.get(kind, ()):
      pat = _SIGN_LABELS.get(field)
      if not pat:
        continue
      if field in table:
        out[field] = _filled(table[field])
        continue
      # 冒号必须有：条款里也会出现「服务人员必须…」这类词，没有冒号的不算栏目
      end = None
      for m in re.finditer(pat + r'(?:[（(][^）)\n]{0,20}[）)])?[：:]', flat):
        end = m.end()
      if end is None:
        out[field] = 'unknown'
        continue
      nxt = next((s for s in marks if s >= end), len(flat))
      out[field] = _filled(flat[end:nxt][:40])
  return out


def _judge_texts(texts: dict[str, str], names: dict[str, str]
                 ) -> tuple[dict[str, dict], list[str], dict[str, list[str]]]:
  """按正文判类别与签署项，返回 `(判出类别的结论, 需补判类别的键, 判空的栏位)`。

  缓存正文复用和正常解析都走这里，保证两条路径的判定完全一致。
  """
  verdicts: dict[str, dict] = {}
  review: list[str] = []
  blanks: dict[str, list[str]] = {}
  for key, text in texts.items():
    kinds = _kinds_by_title(text) or _kinds_by_name(names.get(key) or '')
    if not kinds:
      review.append(key)
      continue
    verdicts[key] = {'kinds': kinds, 'missing': [], 'src': 'rule'}
    missing = [f for f, s in _sign_status(text, kinds).items() if s == 'empty']
    if missing:
      blanks[key] = missing
  return verdicts, review, blanks


# 标题判不出类别时的补判提示词：只把标题行交给模型，不送正文，压力最小。
# 改这里的措辞必须同步升 _CACHE_VER，否则旧结论会继续命中缓存。
_LLM_PROMPT = """把下面的文档标题归到最接近的一类，只做这一件事。

允许的类别（全称）：
1. 供应商服务报告
2. 供应商培训报告
3. 供应商服务保密协议
4. 供应商服务前安全交底书

要求：
1. 标题可能有 OCR 错字（如「交底书」被认成「文底书」），按字面最接近的类别归类。
2. 一份文档可能有多个标题（混装材料），按实际包含的类别全部列出。
3. 标题与四类都无关、看不出文种时 kinds 输出空数组，不要硬凑。
4. 只输出 JSON，不要输出其它文字：
{"kinds": ["类别全称"], "evidence": "依据的标题原文"}
"""


async def _llm_kind(titles: list[str]) -> list[str]:
  """标题对不上别名表时，把标题行交文本模型补判类别。

  只送标题、不送正文：判类别只需要知道文种，正文既费 token 又容易被条款里的
  类别字样干扰。调用失败或返回不合规时返回空列表，调用方报「无法判定类别」。
  """
  from core.model_gateway import model_gateway

  title_text = '\n'.join(titles[:10])
  try:
    raw = await model_gateway.chat(
      [{'role': 'system', 'content': _LLM_PROMPT},
       {'role': 'user', 'content': f'文档标题行：\n"""\n{title_text}\n"""'}],
      temperature=0, json_mode=True, caller='supplier_compliance',
    )
  except Exception as exc:
    logger.warning('判类别模型调用失败: %s', exc)
    return []
  try:
    data = json.loads(raw)
  except Exception:
    logger.warning('判类别模型返回非 JSON: %s', str(raw)[:120])
    return []
  kinds = _kinds_of(data.get('kinds'))
  logger.info('判类别模型补判 kinds=%s 标题=%s 依据=%s',
              kinds, title_text[:80], str(data.get('evidence') or '')[:80])
  return kinds


# 签署项视觉复核提示词：让模型逐栏抄写看到的内容，而不是判断填没填。
# 判断题看到相邻栏位的签名就会串行；抄写题抄不出内容就说明那栏是空的。
# 改这里的措辞必须同步升 _CACHE_VER。
_VISION_PROMPT = """逐栏抄写下面这些栏位在图上填写的内容，只做抄写，不做判断。

要求：
1. 每张图只对应一个栏位，按用户给出的顺序一一对应，一张图只抄它那一栏。
2. 一栏的内容是从本栏标签到下一个栏位标签之间的全部手写内容，跨行也算（比如
   身份证号常分两行写），整段原样抄下来。
3. 该栏是空白就输出空字符串，不要拿相邻栏位的内容代替。
4. 抄到的内容里不要带「某某：」这类栏位标签，只留填写的值。
5. 只输出 JSON，不要输出其它文字：
{{"slots": [{{"field": "栏位名", "value": "抄到的内容，空白则为空字符串"}}]}}
"""

_JSON_BLOCK = re.compile(r'\{.*\}', re.S)


def _pick_missing(raw: str, fields: list[str], tag: str) -> list[str]:
  """从抄写结果里判定仍缺的栏位：抄到内容才算已填。

  返回非 JSON、缺字段或调用异常时一律保留规则结论（仍算缺填），
  不让一次异常把缺填悄悄放过。
  """
  block = _JSON_BLOCK.search(raw or '')
  if not block:
    logger.warning('%s 返回非 JSON: %s', tag, str(raw)[:120])
    return fields
  try:
    parsed = json.loads(block.group(0))
  except Exception:
    logger.warning('%s JSON 解析失败: %s', tag, str(raw)[:120])
    return fields
  slots = parsed.get('slots')
  if not isinstance(slots, list):
    logger.warning('%s 返回缺少 slots 字段: %s', tag, str(raw)[:120])
    return fields
  filled: set[str] = set()
  for slot in slots:
    if not isinstance(slot, dict):
      continue
    field = str(slot.get('field') or '').strip()
    value = str(slot.get('value') or '').strip()
    # 抄到的内容里带别的栏位标签，说明这一行看串了，不能算作本栏内容
    if field in fields and value and not _NEXT_LABEL.search(value):
      filled.add(field)
  return [f for f in fields if f not in filled]


def _crop_box(blocks: list[dict], fields: list[str]) -> tuple[int, list[float]] | None:
  """在版面块里找签署标签，返回 `(页码, 裁剪框)`，坐标是 0~1000 归一化值。

  手写值可能识别不出来，但标签行一定在：把同一页里命中标签的块合成一个矩形，
  右侧留足手写位置。视觉模型只看这一小块，图像 token 比整页少一个数量级。
  """
  pats = [re.compile(_SIGN_LABELS[f]) for f in fields if f in _SIGN_LABELS]
  if not pats or not blocks:
    return None
  hits = [b for b in blocks if any(p.search(str(b.get('text') or '')) for p in pats)]
  if not hits:
    return None
  # 命中标签最多的那一页就是签署页
  page = max((int(b.get('page') or 0) for b in hits),
             key=lambda p: sum(1 for b in hits if int(b.get('page') or 0) == p))
  rows = [b['bbox'] for b in hits if int(b.get('page') or 0) == page]
  x0 = min(b[0] for b in rows)
  y0 = min(b[1] for b in rows)
  x1 = max(b[2] for b in rows)
  y1 = max(b[3] for b in rows)
  # 外扩：手写值写在标签右侧，也可能比标签行略低
  return page, [max(0.0, x0 - 30), max(0.0, y0 - 15),
                min(1000.0, x1 + 250), min(1000.0, y1 + 20)]


def _render_sign_pages(data: bytes, fields: list[str],
                       blocks: list[dict] | None) -> list[bytes]:
  """渲染签署区截图：有版面坐标就按标签位置精确裁剪，没有就裁页面下半部。

  签署区跟随正文末尾，但页面上不一定在下方（正文短时签署区就在页面上半部），
  固定按比例裁会把整块签署区切掉，所以优先用 MinerU 返回的坐标。
  """
  import pypdfium2 as pdfium

  with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as fh:
    fh.write(data)
    path = fh.name
  try:
    with _PDF_LOCK:
      doc = pdfium.PdfDocument(path)
      try:
        plan = _crop_box(blocks or [], fields)
        if plan and plan[0] < len(doc):
          indexes = [plan[0]]
        else:
          plan = None
          indexes = list(range(max(0, len(doc) - _VISION_MAX_PAGES), len(doc)))
        out: list[bytes] = []
        for idx in indexes:
          page = doc[idx]
          try:
            img = page.render(scale=_VISION_SCALE).to_pil().convert('RGB')
          finally:
            page.close()
          w, h = img.size
          if plan:
            box = plan[1]
            img = img.crop((int(box[0] / 1000 * w), int(box[1] / 1000 * h),
                            int(box[2] / 1000 * w), int(box[3] / 1000 * h)))
            # 裁出来太窄，放大到看得清手写笔画
            if img.width < _VISION_MIN_WIDTH:
              ratio = _VISION_MIN_WIDTH / img.width
              img = img.resize((_VISION_MIN_WIDTH, max(1, int(img.height * ratio))))
          else:
            img = img.crop((0, int(h * _VISION_CROP[0]), w, h))
          buf = BytesIO()
          img.save(buf, format='JPEG', quality=85)
          out.append(buf.getvalue())
        return out
      finally:
        doc.close()
  finally:
    Path(path).unlink(missing_ok=True)


def _sign_crops(data: bytes, fields: list[str],
                blocks: list[dict]) -> tuple[list[bytes], list[str]]:
  """按标签纵坐标把签署区逐栏切成一块图，返回 `(图列表, 对应的栏位顺序)`。

  一栏的内容就是「本栏标签到下一个栏位标签之间」：切块边界直接用标签的纵坐标，
  手写跨行也落在自己那一块里，不靠模型理解版面。之前把几栏合成一张图时，下一栏
  手写的笔画伸到上一栏高度就会被串抄（交底人员抄成服务单位的「威科水泵」）。

  找不到任何标签时返回空列表，由调用方退到整块裁剪。
  """
  import pypdfium2 as pdfium

  pats = {f: re.compile(_SIGN_LABELS[f]) for f in fields if f in _SIGN_LABELS}
  if not pats or not blocks:
    return [], []
  hits: dict[str, dict] = {}
  pages: dict[int, int] = {}
  for b in blocks:
    text = str(b.get('text') or '')
    page = int(b.get('page') or 0)
    for field, pat in pats.items():
      if pat.search(text):
        # 同一栏出现多次（多人合并扫描）时取最后一处，与正文侧取值口径一致
        hits[field] = {'page': page, 'bbox': b['bbox']}
        pages[page] = pages.get(page, 0) + 1
        break
  if not pages:
    return [], []
  page = max(pages, key=lambda p: pages[p])
  rows = sorted(((f, h['bbox']) for f, h in hits.items() if h['page'] == page),
                key=lambda r: r[1][1])
  if not rows or len(rows) < len(fields):
    # 有栏位没识别出独立标签块（OCR 把几栏并成一块）：逐栏切会漏栏，退回整块裁剪
    return [], []
  # 左边界对齐到最靠左的标签，右边界到页边：手写值写在标签右侧
  x0 = max(0.0, min(r[1][0] for r in rows) - 30)

  with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as fh:
    fh.write(data)
    path = fh.name
  try:
    with _PDF_LOCK:
      doc = pdfium.PdfDocument(path)
      try:
        if page >= len(doc):
          return [], []
        pdf_page = doc[page]
        try:
          img = pdf_page.render(scale=_VISION_SCALE).to_pil().convert('RGB')
        finally:
          pdf_page.close()
      finally:
        doc.close()
    w, h = img.size
    out: list[bytes] = []
    order: list[str] = []
    for idx, (field, box) in enumerate(rows):
      top = max(0.0, box[1] - 3)
      # 下边界是下一个栏位标签的顶边；最后一栏往下留一点给手写落笔
      bottom = min(1000.0, rows[idx + 1][1][1] if idx + 1 < len(rows) else box[3] + 30)
      if bottom - top < 12:
        bottom = min(1000.0, top + 12)
      piece = img.crop((int(x0 / 1000 * w), int(top / 1000 * h),
                        w, int(bottom / 1000 * h)))
      # 裁出来太窄，放大到看得清手写笔画
      if piece.width < _VISION_MIN_WIDTH:
        ratio = _VISION_MIN_WIDTH / piece.width
        piece = piece.resize((_VISION_MIN_WIDTH, max(1, int(piece.height * ratio))))
      buf = BytesIO()
      piece.save(buf, format='JPEG', quality=85)
      out.append(buf.getvalue())
      order.append(field)
    return out, order
  finally:
    Path(path).unlink(missing_ok=True)


def _image_jpeg(data: bytes) -> bytes:
  """图片附件直接用原图，只按宽度缩一下，控制图片 token。"""
  from PIL import Image

  img = Image.open(BytesIO(data)).convert('RGB')
  if img.width > _VISION_MAX_WIDTH:
    ratio = _VISION_MAX_WIDTH / img.width
    img = img.resize((_VISION_MAX_WIDTH, int(img.height * ratio)))
  buf = BytesIO()
  img.save(buf, format='JPEG', quality=85)
  return buf.getvalue()


async def _vision_missing(file_name: str, data: bytes, kinds: list[str],
                          fields: list[str], blocks: list[dict] | None = None) -> list[str]:
  """签署项判空时渲染签署区，交视觉模型逐栏抄写，返回仍判为未填的栏位。

  MinerU 对潦草的手写签名既读不成文字、也不给 `[图片N]` 标记，正文里就是空白，
  只能看图。PDF 按版面坐标把每栏切成一张图：边界就是「本栏标签到下一栏标签」，
  手写跨行也在本栏里，不会串抄相邻栏。没有坐标才退到页面下半部一张图。
  请求里不带正文片段：实测模型会直接从文字里抄值，明明那栏是空的也判成已填，
  所以只给栏位名，让它必须从图上抄。
  """
  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  order: list[str] = []
  try:
    if suffix in ('jpg', 'jpeg', 'png'):
      images = [await asyncio.to_thread(_image_jpeg, data)]
      order = list(fields)
    elif suffix == 'pdf':
      images, order = await asyncio.to_thread(_sign_crops, data, fields, blocks or [])
      if not images:
        images = await asyncio.to_thread(_render_sign_pages, data, fields, blocks)
    else:
      return fields  # docx/xlsx 渲染不出版面，保留规则结论
  except Exception as exc:
    logger.warning('签署区渲染失败 %s: %s', file_name, exc)
    return fields
  if not images:
    return fields

  # 逐栏切块时把「第几张图对应哪一栏」写明，模型不用自己对着版面找
  if len(order) == len(images):
    slot_text = '\n'.join(f'第{i + 1}张图：{f}' for i, f in enumerate(order))
  else:
    slot_text = '待抄写栏位：' + '、'.join(fields)
  user_text = f'文档类别：{"、".join(kinds)}\n{slot_text}'
  content: list[dict] = [{'type': 'text', 'text': user_text}]
  for img in images:
    content.append({'type': 'image_url', 'image_url': {
      'url': f'data:image/jpeg;base64,{base64.b64encode(img).decode()}'}})
  try:
    resp = await _get_vision().chat.completions.create(
      model=settings.VISION_MODEL,
      messages=[{'role': 'system', 'content': _VISION_PROMPT},
                {'role': 'user', 'content': content}],
      temperature=0, max_tokens=400,
      extra_body={'chat_template_kwargs': {'enable_thinking': False}},
    )
    raw = resp.choices[0].message.content or ''
    logger.info('签署项视觉复核 %s 图 %d 张 tokens_in=%s', file_name, len(images),
                resp.usage.prompt_tokens if resp.usage else '?')
  except Exception as exc:
    logger.warning('签署项视觉复核失败 %s: %s', file_name, exc)
    return fields

  out = _pick_missing(raw, fields, f'签署项视觉复核 {file_name}')
  logger.info('签署项视觉复核 %s 规则判空=%s 仍判空=%s（图 %d 张）',
              file_name, fields, out, len(images))
  return out


def _pdf_text(data: bytes) -> str:
  import pypdfium2 as pdfium

  with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as fh:
    fh.write(data)
    path = fh.name
  try:
    with _PDF_LOCK:
      doc = pdfium.PdfDocument(path)
      try:
        parts: list[str] = []
        for idx in range(len(doc)):
          page = doc[idx]
          try:
            parts.append(page.get_textpage().get_text_range() or '')
          finally:
            page.close()
        return '\n'.join(parts)
      finally:
        doc.close()
  finally:
    Path(path).unlink(missing_ok=True)


def _docx_text(data: bytes) -> str:
  """docx 正文：段落 + 表格都读（模板类文档的内容基本都在表格里）。"""
  from docx import Document

  doc = Document(BytesIO(data))
  parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
  for table in doc.tables:
    for row in table.rows:
      cells = [c.text.strip() for c in row.cells if c.text.strip()]
      if cells:
        parts.append(' '.join(cells))
  return '\n'.join(parts)


def _xlsx_text(data: bytes) -> str:
  """xlsx/xlsm 单元格文本：逐行拼接非空单元格。"""
  from openpyxl import load_workbook

  book = load_workbook(BytesIO(data), read_only=True, data_only=True)
  try:
    parts: list[str] = []
    for sheet in book.worksheets:
      for row in sheet.iter_rows(values_only=True):
        cells = [str(v).strip() for v in row if v is not None and str(v).strip()]
        if cells:
          parts.append(' '.join(cells))
    return '\n'.join(parts)
  finally:
    book.close()


def _xls_text(data: bytes) -> str:
  """老格式 xls 单元格文本。"""
  import xlrd

  book = xlrd.open_workbook(file_contents=data)
  parts: list[str] = []
  for sheet in book.sheets():
    for idx in range(sheet.nrows):
      cells = [str(v).strip() for v in sheet.row_values(idx) if str(v).strip()]
      if cells:
        parts.append(' '.join(cells))
  return '\n'.join(parts)


def _text_of(file_name: str, data: bytes) -> str:
  """按扩展名提取正文；PDF 交给 MinerU，其他格式不支持时返回空串（后续报待核查）。"""
  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  try:
    if suffix == 'docx':
      return _docx_text(data)
    if suffix in ('xlsx', 'xlsm'):
      return _xlsx_text(data)
    if suffix == 'xls':
      return _xls_text(data)
  except Exception as exc:  # 加密文档等解析失败都算判断不了
    logger.warning('附件解析失败 %s: %s', file_name, exc)
  return ''


_SCAN_MIN_TEXT = 50  # 文本层少于该字符数的 PDF 按扫描件处理

# 能直接取正文的格式；不在这张表里的交给人工
_TEXT_SUFFIXES = ('pdf', 'docx', 'xlsx', 'xlsm', 'xls')
_ARCHIVE_SUFFIXES = ('zip', 'rar', '7z', 'tar', 'gz')


def _unreadable_reason(file_name: str) -> str:
  """取不到正文的原因要写具体：压缩包、不支持的格式、文件损坏，处理方式完全不同。"""
  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  if suffix in _ARCHIVE_SUFFIXES:
    return '压缩包需解压'
  if suffix and suffix not in _TEXT_SUFFIXES:
    return f'不支持 {suffix} 格式'
  return '文档损坏'


def _ocr_text(file_name: str, data: bytes, layout_out: dict | None = None) -> str:
  """PDF/图片统一交 MinerU 解析成 markdown 文字。

  走现场自建 Gradio 服务的 vlm-engine，档位由 `MINERU_GRADIO_BACKEND` 配置决定。
  该函数是同步 requests，必须在 `asyncio.to_thread` 里调。图片先转成一页 PDF
  （MinerU 只接受 PDF）。

  有文本层的电子版 PDF 用原生文本解析（is_ocr=False）：文字不经 OCR 不失真，
  同时 vlm-engine 会把内嵌的签名图片读成文字，签名栏不会因为「是图片」被判空；
  扫描件和图片没有文本层，开 OCR（is_ocr=True）。
  不生成图片描述（`describe_images=False`）：这里只需要知道该栏有没有内容。
  传 `layout_out` 时顺带取回每块文字在页面上的坐标，供签署区精确裁剪。
  失败返回空串，由调用方记待核查。
  """
  from repository.ingestion.loader import _load_pdf_mineru_gradio

  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  raw = ''
  with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as fh:
    if suffix in ('jpg', 'jpeg', 'png'):
      from PIL import Image

      Image.open(BytesIO(data)).convert('RGB').save(fh, format='PDF')
    else:
      fh.write(data)
    path = fh.name
  try:
    if suffix == 'pdf':
      try:
        raw = _pdf_text(data)
      except Exception:
        raw = ''
    docs = _load_pdf_mineru_gradio(
      path, is_ocr=len(raw.strip()) < _SCAN_MIN_TEXT, describe_images=False,
      layout_out=layout_out)
    return '\n'.join(d.page_content for d in docs)
  except Exception as exc:
    logger.warning('MinerU 解析失败 %s: %s', file_name, exc)
    return ''
  finally:
    Path(path).unlink(missing_ok=True)


async def _load_cache(keys: list[str]) -> dict[str, dict]:
  """读缓存 `{缓存键: {kinds, missing, src}}`；旧版本记录不算命中。"""
  if not keys:
    return {}
  rows = _cache().find({'_id': {'$in': keys}}, {'kinds': 1, 'missing': 1, 'src': 1, 'ver': 1})
  out: dict[str, dict] = {}
  async for r in rows:
    if r.get('ver') != _CACHE_VER:
      continue
    out[str(r['_id'])] = {
      'kinds': _kinds_of(r.get('kinds')),
      'missing': list(r.get('missing') or []),
      'src': r.get('src') or 'rule',
    }
  return out


async def _load_texts(keys: list[str]) -> dict[str, str]:
  """读历史解析正文（不限缓存版本）：结论会随规则升级过期，正文仍然有效。

  没有坐标的记录不算命中：签署项判空时要按坐标精确裁图，缺坐标只能裁整页，
  所以旧记录一律重新解析一次把坐标补上。
  """
  if not keys:
    return {}
  rows = _cache().find({'_id': {'$in': keys}, 'text': {'$exists': True},
                        'boxes': {'$exists': True}}, {'text': 1})
  return {str(r['_id']): str(r.get('text') or '') async for r in rows}


async def _load_boxes(keys: list[str]) -> dict[str, list[dict]]:
  """读每份文件版面块坐标：签署区按它裁剪，图片只截签署那一小块。"""
  if not keys:
    return {}
  rows = _cache().find({'_id': {'$in': keys}, 'boxes': {'$exists': True}}, {'boxes': 1})
  return {str(r['_id']): list(r.get('boxes') or []) async for r in rows}


async def _load_texts_by_hash(hashes: set[str]) -> dict[str, str]:
  """按内容哈希查已解析正文：同一份文件被多个工单重复上传时，省掉重复 OCR。"""
  if not hashes:
    return {}
  rows = _cache().find({'h': {'$in': list(hashes)}, 'text': {'$exists': True},
                        'boxes': {'$exists': True}}, {'h': 1, 'text': 1})
  return {str(r['h']): str(r.get('text') or '') async for r in rows}


async def _load_boxes_by_hash(hashes: set[str]) -> dict[str, list[dict]]:
  """按内容哈希读版面坐标，配合 `_load_texts_by_hash` 一起复用。"""
  if not hashes:
    return {}
  rows = _cache().find({'h': {'$in': list(hashes)}, 'boxes': {'$exists': True}},
                       {'h': 1, 'boxes': 1})
  return {str(r['h']): list(r.get('boxes') or []) async for r in rows}


async def _save_cache(verdicts: dict[str, dict], texts: dict[str, str],
                      boxes: dict[str, list[dict]] | None = None) -> None:
  """写缓存：结论供直接命中，正文和版面坐标供下次重判免 OCR。"""
  if not verdicts:
    return
  now = datetime.now(timezone.utc).isoformat()
  rows = []
  for key, verdict in verdicts.items():
    row = {
      'kinds': verdict['kinds'], 'missing': verdict.get('missing') or [],
      'src': verdict.get('src') or 'rule',
      'checked_at': now, 'ver': _CACHE_VER,
    }
    text = (texts.get(key) or '').strip()
    if text:
      # 超长时保留开头标题和文末签署区，中间条款截掉：判类别和签署项只看这两头
      half = _CACHE_TEXT_MAX // 2
      row['text'] = text if len(text) <= _CACHE_TEXT_MAX else text[:half] + '\n' + text[-half:]
    blocks = (boxes or {}).get(key)
    if blocks:
      row['boxes'] = blocks
    if verdict.get('h'):
      row['h'] = verdict['h']
    rows.append(UpdateOne({'_id': key}, {'$set': row}, upsert=True))
  await _cache().bulk_write(rows)


async def _download_files(items: list[dict]) -> tuple[dict[str, tuple[str, bytes]], list[dict]]:
  """并发下载附件，返回 `({缓存键: (文件名, 原始字节)}, 下载失败的条目)`。"""
  if not items:
    return {}, []
  sem = asyncio.Semaphore(_CONCURRENCY)
  out: dict[str, tuple[str, bytes]] = {}
  failed: list[dict] = []

  async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
    async def one(item: dict) -> None:
      async with sem:
        url = str(item.get('url') or '')
        if not url:
          failed.append(item)
          return
        last_exc: Exception | None = None
        for _ in range(3):  # 失败重试两次，仍失败记为无法读取
          try:
            resp = await client.get(url)
            resp.raise_for_status()
            out[_key(item)] = (str(item.get('file_name') or ''), resp.content)
            return
          except Exception as exc:
            last_exc = exc
        logger.warning('附件下载失败 %s: %s', item.get('file_name'), last_exc)
        failed.append(item)

    await asyncio.gather(*(one(i) for i in items))
  return out, failed


async def _split_texts(files: dict[str, tuple[str, bytes]]
                       ) -> tuple[dict[str, str], list[tuple[str, str, bytes]], dict[str, str]]:
  """按格式拆分：`(直接读出文字的 {键: 正文}, 需 MinerU 的 [(键, 文件名, 原始字节)], 解析不出的 {键: 原因})`。

  PDF 一律交给 MinerU：实测供应商上传的保密协议/交底书基本都是扫描件或拍照件，
  文本层为空（抽一栋楼 102 份全是这样），只能靠 OCR。电子版 PDF 也让 MinerU
  走原生文本解析，顺带能读到签名图片。
  docx/xlsx 直接读文本；既读不出、格式也不支持的在这里记原因。
  """
  if not files:
    return {}, [], {}
  sem = asyncio.Semaphore(_CONCURRENCY)
  texts: dict[str, str] = {}
  scans: list[tuple[str, str, bytes]] = []
  unreadable: dict[str, str] = {}

  async def one(key: str, name: str, data: bytes) -> None:
    async with sem:
      suffix = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
      if suffix == 'pdf' or suffix in ('jpg', 'jpeg', 'png'):
        scans.append((key, name, data))
        return
      text = await asyncio.to_thread(_text_of, name, data)
      if text.strip():
        texts[key] = text
      else:
        unreadable[key] = _unreadable_reason(name)

  await asyncio.gather(*(one(k, n, d) for k, (n, d) in files.items()))
  return texts, scans, unreadable


async def _review_missing(todo: dict[str, tuple[list[str], str, bytes, list[dict] | None]],
                          verdicts: dict[str, dict]) -> None:
  """判空文件交视觉模型复核：逐栏抄图上的内容，抄不到才算缺填。

  文本复核看的是和规则同一段 MinerU 正文，信息完全重叠，救不了手写签名，
  也纠不了正则漏抽，所以不设这一层。`todo` 的值是
  `(判空栏位, 文件名, 原始字节, 版面坐标)`，由批次带出来。
  """
  if not todo:
    return
  logger.info('签署项规则判空，交视觉复核: %d 份', len(todo))
  sem = asyncio.Semaphore(_VISION_CONCURRENCY)

  async def one(key: str) -> tuple[str, list[str]]:
    fields, name, data, blocks = todo[key]
    if not data:
      return key, fields
    async with sem:
      return key, await _vision_missing(name, data, verdicts[key]['kinds'], fields, blocks)

  for key, still in await asyncio.gather(*(one(k) for k in todo)):
    verdicts[key]['missing'] = still


async def _run(pending: list[dict]) -> list[dict]:
  unique: dict[str, dict] = {}
  for item in pending:
    unique.setdefault(_key(item), item)
  names = {key: str(item.get('file_name') or '') for key, item in unique.items()}

  verdicts = await _load_cache(list(unique))
  unreadable: dict[str, str] = {}

  # 缓存正文：规则升级后结论失效，但正文仍然有效，直接重跑规则即可，
  # 不必重新下载和 OCR（MinerU 是整条链路最慢的一步）
  texts = await _load_texts([key for key in unique if key not in verdicts])
  boxes = await _load_boxes(list(texts))
  got, review, blanks = _judge_texts(texts, names)
  verdicts.update(got)

  # 有正文却判不出类别的：只把标题交模型补判，同样不需要原文件
  if review:
    review_sem = asyncio.Semaphore(_LLM_CONCURRENCY)

    async def review_one(key: str) -> tuple[str, list[str]]:
      async with review_sem:
        return key, await _llm_kind(_title_lines(texts.get(key) or ''))

    for key, kinds in await asyncio.gather(*(review_one(k) for k in review)):
      if not kinds:
        unreadable[key] = '无法判定类别'
        continue
      verdicts[key] = {'kinds': kinds, 'missing': [], 'src': 'llm'}
      # 模型补判出类别后签署项照样要判：否则这类文档的缺填永远不会被发现，
      # 还会带着 missing=[] 落库，之后每次重跑都直接命中缓存
      empty = [f for f, s in _sign_status(texts.get(key) or '', kinds).items()
               if s == 'empty']
      if empty:
        blanks[key] = empty

  # 判空的需要原文件才能看图：只补下载，不重新解析
  todo_all: dict[str, tuple[list[str], str, bytes, list[dict] | None]] = {}
  if blanks:
    files, failed = await _download_files([unique[k] for k in blanks])
    unreadable.update({_key(item): '下载失败' for item in failed})
    for key, fields in blanks.items():
      pair = files.get(key)
      if pair:
        todo_all[key] = (fields, pair[0], pair[1], boxes.get(key))

  # 剩下没有正文的才走下载 + 解析
  rest = [item for key, item in unique.items()
          if key not in verdicts and key not in unreadable and key not in blanks]
  batches = [rest[start:start + _MAX_FILES] for start in range(0, len(rest), _MAX_FILES)]

  async def _judge_batch(
      batch: list[dict]
  ) -> tuple[dict[str, dict], dict[str, str],
             dict[str, tuple[list[str], str, bytes, list[dict] | None]], dict[str, str],
             dict[str, list[dict]]]:
    files, failed = await _download_files(batch)
    # 原因要落到问题描述里，人工才知道是下载还是识别的问题
    unreadable: dict[str, str] = {_key(item): '下载失败' for item in failed}
    texts, scans, parse_failed = await _split_texts(files)
    unreadable.update(parse_failed)
    boxes: dict[str, list[dict]] = {}
    names = {key: pair[0] for key, pair in files.items()}
    hashes = {key: hashlib.sha1(pair[1]).hexdigest() for key, pair in files.items()}
    # 同一份文件被多个工单重复上传（附件 id 不同但内容一样）：正文和坐标直接复用，
    # 省掉最贵的 OCR；缓存里没有正文时照常解析
    need_hashes = {digest for key, digest in hashes.items() if key not in texts}
    by_hash = await _load_texts_by_hash(need_hashes)
    boxes_by_hash = await _load_boxes_by_hash(need_hashes)
    reused = {key for key, digest in hashes.items()
              if key not in texts and by_hash.get(digest)}
    for key in reused:
      texts[key] = by_hash[hashes[key]]
      if boxes_by_hash.get(hashes[key]):
        boxes[key] = boxes_by_hash[hashes[key]]
    if reused:
      logger.info('内容重复的附件复用已有正文: %d 份', len(reused))
    scans = [row for row in scans if row[0] not in reused]

    async def ocr_one(key: str, name: str, data: bytes) -> bool:
      layout: dict = {}
      async with ocr_sem:
        text = await asyncio.to_thread(_ocr_text, name, data, layout)
      if not text.strip():
        unreadable[key] = '空文件'
        return False
      texts[key] = text
      boxes[key] = layout.get('blocks') or []
      return True

    # 扫描件和图片没有文本层，直接交 MinerU 开 OCR
    if scans:
      await asyncio.gather(*(ocr_one(k, n, d) for k, n, d in scans))

    got, review_keys, blanks = _judge_texts(texts, names)

    # 判类别先走标题，标题对不上再看文件名；两者都不行才交文本模型补判（量很小）
    if review_keys:
      logger.info('标题和文件名都判不出类别，交文本模型补判: %d 份', len(review_keys))
      review_sem = asyncio.Semaphore(_LLM_CONCURRENCY)

      async def review(key: str) -> tuple[str, list[str]]:
        async with review_sem:
          return key, await _llm_kind(_title_lines(texts.get(key) or ''))

      for key, kinds in await asyncio.gather(*(review(k) for k in review_keys)):
        if not kinds:
          unreadable[key] = '无法判定类别'
          continue
        got[key] = {'kinds': kinds, 'missing': [], 'src': 'llm'}
        # 同批内的补判类别也要判签署项：blanks 在下面才用于构造 todo，
        # 这里并入后能和规则判空的文件一起走视觉复核
        empty = [f for f, s in _sign_status(texts.get(key) or '', kinds).items()
                 if s == 'empty']
        if empty:
          blanks[key] = empty

    # 记下内容哈希：后续工单上传同一份文件时，直接复用这份正文
    for key, digest in hashes.items():
      if key in got:
        got[key]['h'] = digest

    # 签署项复核放到批次外：这里只把判空栏位、原始字节和版面坐标带出去，
    # 让复核和后续批次的下载/解析重叠，不占批次时间
    todo = {key: (fields, names.get(key) or '', files.get(key, ('', b''))[1], boxes.get(key))
            for key, fields in blanks.items()}
    return got, unreadable, todo, texts, boxes

  sem = asyncio.Semaphore(_BATCH_CONCURRENCY)
  # MinerU 并发必须全局算：每批各建一个信号量时，两批并行会同时打 2×3 路过去，
  # 实测 3 路吞吐 0.207 份/秒、5 路只有 0.163 份/秒，超了反而更慢
  ocr_sem = asyncio.Semaphore(_OCR_CONCURRENCY)

  async def _run_one(
      batch: list[dict]
  ) -> tuple[dict[str, dict], dict[str, str],
             dict[str, tuple[list[str], str, bytes, list[dict] | None]], dict[str, str],
             dict[str, list[dict]]]:
    async with sem:
      try:
        return await _judge_batch(batch)
      except Exception as exc:
        # 不再整批重跑（会重复下载/OCR），该批文件直接报无法读取
        logger.warning('附件判断批次失败（报待核查）: %s', exc)
        return {}, {_key(i): '判断过程出错' for i in batch}, {}, {}, {}

  results = await asyncio.gather(*(_run_one(b) for b in batches))
  for got_batch, bad, need, batch_texts, batch_boxes in results:
    verdicts.update(got_batch)
    unreadable.update(bad)
    todo_all.update(need)
    texts.update(batch_texts)
    boxes.update(batch_boxes)

  # 所有批次的下载与解析都发出去之后，再统一复核签署项：复核时间和前面的
  # MinerU 解析重叠，模型并发仍只有视觉 2 路
  await _review_missing(todo_all, verdicts)

  # 判出类别的结论全部落库，含判缺填的：缓存键是附件 id，同一份文件内容不变，
  # 补填后换的是新文件、不会命中缓存；月初要连跑两季，重跑时不必再下载和解析。
  # 判不出类别、无法读取的不缓存：判空后下载失败的 key 本身有类别，但缺填没复核完，
  # 写进缓存会让下次重跑直接放过这份文件，所以 unreadable 里的同样排除
  await _save_cache({k: v for k, v in verdicts.items()
                     if v['kinds'] and k not in unreadable}, texts, boxes)

  issues: list[dict] = []
  seen: set[tuple] = set()
  # 无法读取的附件按「工单 + 上传位 + 原因」合并成一条：一个工单挂了多份附件时
  # 不刷出多行一样的「无法读取」，描述里写明涉及的文件数
  unreadable_rows: dict[tuple, dict] = {}
  for item in pending:
    reason = unreadable.get(_key(item))
    if not reason:
      continue
    mark = (item.get('ticket_id'), item.get('slot_label'), reason)
    if mark in unreadable_rows:
      unreadable_rows[mark]['files'].append(_file_of(item))
      continue
    unreadable_rows[mark] = {
      'dept_id': item.get('dept_id') or '',
      'dept_name': item.get('dept_name') or '',
      'building': item.get('building') or '',
      'ticket_id': item.get('ticket_id') or '',
      'ticket_no': item.get('ticket_no') or '',
      # key 带上原因：同一上传位不同原因（下载失败/识别失败）是两行，不能共用一个主键
      'key': f"attachment_unreadable:{item.get('slot') or item.get('slot_label')}:{reason}",
      'issue_type': 'attachment_unreadable',
      'slot_label': item.get('slot_label') or '',
      'reason': reason,
      'files': [_file_of(item)],
    }
  for row in unreadable_rows.values():
    slot_label = row.pop('slot_label')
    row.pop('reason')
    # 只写检查项名称：人工点附件一看就知道是哪份，不必带供应商乱起的文件名和原因
    issues.append({**row, 'description': f'{slot_label}需人工核查'})

  for item in pending:
    key = _key(item)
    if key in unreadable:
      continue
    verdict = verdicts.get(key)
    if not verdict:
      continue
    kinds = verdict.get('kinds') or []
    slot_label = item.get('slot_label')
    # 规则判不出、由文本模型补判的，描述上标出来，人工复核时一眼能分辨来源
    tag = '（模型判定）' if verdict.get('src') == 'llm' else ''
    # 包容口径：文档中包含本上传位要求的类别就算合格，混装多种材料不报传错；
    # 只有完全不含本类时才报传错。文件名写对了也不豁免——「文件名对、内容错」
    # 同样要看出来（文件名叫保密协议、内容其实是交底书的，就是典型传错）
    if kinds and slot_label not in kinds:
      other = kinds[0]
      mark = (item.get('ticket_id'), item.get('slot') or slot_label, other)
      if mark in seen:
        continue
      seen.add(mark)
      issues.append({
        'dept_id': item.get('dept_id') or '',
        'dept_name': item.get('dept_name') or '',
        'building': item.get('building') or '',
        'ticket_id': item.get('ticket_id') or '',
        'ticket_no': item.get('ticket_no') or '',
        'key': f"attachment_wrong:{item.get('slot') or slot_label}:{other}",
        'issue_type': 'attachment_wrong',
        'description': f'{slot_label}传成{other}{tag}',
        'files': [_file_of(item)],
      })
      continue
    if slot_label in kinds:
      # 保密协议/交底书要核查签署处签名、日期、单位、身份证号。
      # 混装文档（如保密协议和交底书合并扫描）的缺口可能属于另一类，
      # 只报当前上传位对应类别自己的字段，避免「保密协议缺填：交底人员」错位。
      own = [f for f in (verdict.get('missing') or [])
             if f in _SIGN_FIELDS.get(slot_label, ())]
      if own:
        mark = (item.get('ticket_id'), _key(item), 'sign')
        if mark in seen:
          continue
        seen.add(mark)
        issues.append({
          'dept_id': item.get('dept_id') or '',
          'dept_name': item.get('dept_name') or '',
          'building': item.get('building') or '',
          'ticket_id': item.get('ticket_id') or '',
          'ticket_no': item.get('ticket_no') or '',
          # key 带文件：同一上传位可以有多份文件，每份文件的问题是独立一行
          'key': f"attachment_incomplete:{item.get('slot') or slot_label}:{_key(item)}",
          'issue_type': 'attachment_incomplete',
          'description': f"{slot_label}缺填：{'、'.join(own)}{tag}",
          'files': [_file_of(item)],
        })
  return issues


async def resolve(pending: list[dict]) -> list[dict]:
  """检查保密协议/安全交底书附件的类别与签署项漏填。

  单个文件读不了、标题判不出类别时报「需人工核查」，不静默放过。
  """
  if not pending or not settings.SUPPLIER_COMPLIANCE_CONTENT_CHECK:
    return []
  return await _run(pending)
