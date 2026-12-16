"""附件检查：四类上传位的齐全性、传错位置与保密协议/安全交底书签署项漏填。

四类附件中，服务报告/培训报告只看上传位有没有文件、文件名有没有明显传错。
保密协议和安全交底书的每份文档下载正文：先判所属类别（发现传错位置），
再按正文栏目确定性判断签署项（供应商名称、工程师姓名、联系方式、身份证号、
交底人员、服务单位、服务人员、时间）有没有漏填。下载/解析/OCR 失败或模型
给不出结论时，直接报「无法读取」并写明原因（附件下载失败/文件解析失败/扫描件识别失败/
模型未给出结论），不静默放过。

有文本层的 PDF/docx 直接读文字。扫描件和图片没有可靠文本层，先交给现场自建的
MinerU（vlm-engine，对交底书/保密协议的手写字段识别更全）转成 markdown 文字。
签署项判空时，用视觉模型看一遍签署区——实测手写姓名会整栏被 OCR 漏掉
（图上明明有字），只靠文本会误报。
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
from openai import AsyncOpenAI
from pymongo import UpdateOne

from config.mongodb_conn import mongodb_manager
from config.settings import settings

logger = logging.getLogger(__name__)


class ModelUnavailable(RuntimeError):
  """模型服务整体不可用：本轮检查应失败提示，而不是把附件全部静默放过。"""

# 四类附件名，与 judge.ATTACHMENT_SLOTS 的类别保持一致
CATEGORIES = ('供应商服务报告', '供应商培训报告', '供应商服务保密协议', '供应商服务前安全交底书')

_CACHE_COLLECTION = 'supplier_compliance_file_kind'  # 文件级缓存：包含的类别 + 签署项缺口
_CACHE_VER = 19          # 缓存口径版本：19 起模型只判类别（不再判空白模板），旧结论重判
_MAX_TEXT = 12000        # 每份文档交给模型的正文长度（混装扫描件要看到后段材料）
_MAX_FILES = 5           # 单次送入模型的文件数上限（全文后控制单批上下文）
_DOWNLOAD_TIMEOUT = 60   # 单文件下载超时（秒）
_MODEL_CONCURRENCY = 2   # 分批判模型的并发
_CONCURRENCY = 6         # 下载/解析并发
_OCR_CONCURRENCY = 3     # 扫描件 OCR 并发：与 MinerU 服务端 3 路并行对齐
_TOTAL_CONCURRENCY = 2   # 本模块模型请求总并发：只约束供应商检查，不影响其他模块

# 模型请求走流式：首 token 单独限时（prefill 慢），之后按 chunk 间隔判断卡死。
# 流式下客户端断开/超时能让服务端及时中止推理，不会出现超时后仍在计算、没人收
# 持续占用资源的情况。
_STREAM_TOTAL_TIMEOUT = 300       # httpx 兜底总超时，实际语义由下面的 wait_for 控制
_FIRST_TOKEN_TIMEOUT = 60         # 文本首 token 上限
_VISION_FIRST_TOKEN_TIMEOUT = 90  # 视觉首 token 上限（多图 prefill 更慢）
_CHUNK_IDLE_TIMEOUT = 20          # 相邻 chunk 最大间隔，超了视为卡死
_VISION_MAX_PAGES = 3          # 视觉复核最多看文档末尾几页（签署区通常在文末）

# pypdfium2 非线程安全：多线程同时解析/渲染同一进程会触发原生崩溃（WinError 0xc000001d），
# 并发下载解析都走 to_thread，必须用全局锁串行化 PDFium 调用
_PDF_LOCK = threading.Lock()

# 保密协议与安全交底书要核查的签署项（按类别区分，字段名与文档栏目一致）
_SIGN_FIELDS = {
  '供应商服务保密协议': ('供应商名称', '服务工程师姓名', '联系方式', '身份证号'),
  '供应商服务前安全交底书': ('交底人员', '服务单位', '服务人员', '时间'),
}

_PROMPT = """你是供应商合规检查助手。下面是工单附件（保密协议/安全交底书上传位）的文件名与正文。

列出每份文档包含的全部类别，类别只能是以下四个：
1. 供应商服务报告：厂家/供应商的服务、维修、巡检、重保、故障处理等记录
2. 供应商培训报告：培训记录、签到表、培训考试等
3. 供应商服务保密协议：保密协议、保密承诺等
4. 供应商服务前安全交底书：安全交底、安全告知等

一份文档可能是多份材料合并扫描（如同时含保密协议和安全交底书），包含哪几类就列出哪几类；都不属于以上类别返回空数组。

只依据文档实际内容判断，不要根据文件名猜测上传位置。
只输出 JSON 对象，键是序号（从 1 开始），值为：
{"kinds": ["包含的类别，可多个；不属于四类时为空数组"]}
"""

_JSON_BLOCK = re.compile(r'\{.*\}', re.S)


_model_gate: asyncio.Semaphore | None = None


def _gate() -> asyncio.Semaphore:
  """本模块模型请求总闸门：不论内部多少批次并发，同时最多 _TOTAL_CONCURRENCY 个。"""
  global _model_gate
  if _model_gate is None:
    _model_gate = asyncio.Semaphore(_TOTAL_CONCURRENCY)
  return _model_gate


_llm_client: AsyncOpenAI | None = None


def _get_llm() -> AsyncOpenAI:
  """本模块专用文本客户端：不重试，只给供应商检查用，不经过全局网关。"""
  global _llm_client
  if _llm_client is None:
    _llm_client = AsyncOpenAI(
      api_key=settings.LLM_API_KEY,
      base_url=settings.LLM_BASE_URL,
      timeout=httpx.Timeout(_STREAM_TOTAL_TIMEOUT, connect=10),
      max_retries=0,
    )
  return _llm_client


_vision_client: AsyncOpenAI | None = None


def _get_vision() -> AsyncOpenAI:
  """本模块专用视觉客户端：不重试，避免超时后 SDK 再补发请求放大占用。"""
  global _vision_client
  if _vision_client is None:
    _vision_client = AsyncOpenAI(
      api_key=settings.VISION_API_KEY or settings.LLM_API_KEY,
      base_url=settings.VISION_BASE_URL or settings.LLM_BASE_URL,
      timeout=httpx.Timeout(_STREAM_TOTAL_TIMEOUT, connect=10),
      max_retries=0,
    )
  return _vision_client


def _delta_text(chunk) -> str:
  """取流式 chunk 的正文；usage 等 choices 为空的 chunk 返回空串。"""
  if not chunk.choices:
    return ''
  return chunk.choices[0].delta.content or ''


async def _stream_text(client: AsyncOpenAI, *, model: str, messages: list[dict],
                       first_timeout: float, **kwargs) -> str:
  """流式取完整回复。

  首 token 单独限时（prefill 慢），之后按 chunk 间隔判断卡死；超时或断开时
  关闭流，让服务端感知并中止推理，避免请求算完了却没人接收、持续占用资源。
  """
  stream = await client.chat.completions.create(
    model=model, messages=messages, stream=True, **kwargs)
  parts: list[str] = []
  try:
    it = stream.__aiter__()
    try:
      first = await asyncio.wait_for(it.__anext__(), timeout=first_timeout)
    except StopAsyncIteration:
      return ''
    parts.append(_delta_text(first))
    while True:
      try:
        chunk = await asyncio.wait_for(it.__anext__(), timeout=_CHUNK_IDLE_TIMEOUT)
      except StopAsyncIteration:
        break
      parts.append(_delta_text(chunk))
  finally:
    await stream.close()
  return ''.join(parts)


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
  """把模型返回的类别列表规范成四类之内的去重列表（其他/无法判断一律忽略）。"""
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
  '供应商名称': r'供应商名称',
  '服务工程师姓名': r'(?:服务工程师姓名|工程师姓名)',
  '联系方式': r'(?:联系方式|联系电话)',
  '身份证号': r'身份证',
  '交底人员': r'(?:交底人员|交底人)',
  '服务单位': r'(?:服务单位|单位名称)',
  '服务人员': r'(?:服务人员|作业人员)',
  '时间': r'(?:交底时间|日期|时间)',
}

# 判断「栏目是否填了」时忽略的标点/占位符号（含 OCR 常见的 × ~ …）
_SIGN_NOISE = re.compile(r'[\s:：.。,，;；、_\-—~～…·()（）\[\]【】<>《》]')

# 下一个栏目标签：OCR 常把多个栏目压成一行，取值时截到下一个「标签：」之前
_NEXT_LABEL = re.compile(
  r'(?:供应商名称|服务工程师姓名|工程师姓名|联系方式|联系电话'
  r'|身份证(?:[（(][^）)]{0,20}[）)])?|交底人员|交底人|服务单位|单位名称'
  r'|服务人员|作业人员|交底时间|日期|时间)\s*[:：]')


def _sign_status(text: str, kinds: list[str]) -> dict[str, str]:
  """按签署栏目标签从正文取值，返回 `{字段: filled/empty/unknown}`。

  - filled：标签存在且冒号后有内容；
  - empty：标签存在但冒号后为空（只有标点、下划线、占位提示）；
  - unknown：标签没识别出来（可能被截断或 OCR 漏字），不报缺。
  """
  # 去掉全部空白（含换行）：OCR 常把标签和手写值分到两行，按行取值会把值当成空。
  # 值由 _NEXT_LABEL 截断到下一个栏目标签，不会吞掉后续内容。
  flat = re.sub(r'\s+', '', text or '')
  out: dict[str, str] = {}
  for kind in kinds:
    for field in _SIGN_FIELDS.get(kind, ()):
      pat = _SIGN_LABELS.get(field)
      if not pat:
        continue
      value = None
      # 取最后一处标签：签署区在文末；标签后可能带（前6位、后4位）这类说明
      for m in re.finditer(pat + r'(?:[（(][^）)\n]{0,20}[）)])?[：:]?([^\n]*)', flat):
        value = m.group(1)
      if value is None:
        out[field] = 'unknown'
        continue
      # OCR 常把多个栏目压到同一行，值后面可能紧跟下一个「标签：」，先截断
      value = _NEXT_LABEL.split(value[:40])[0]
      out[field] = 'empty' if len(_SIGN_NOISE.sub('', value)) < 2 else 'filled'
  return out


def _sign_missing(text: str, kinds: list[str]) -> list[str]:
  """正文里明确空白的签署项（标签没识别出来的不算）。"""
  return [field for field, state in _sign_status(text, kinds).items() if state == 'empty']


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
  from docx import Document

  doc = Document(BytesIO(data))
  return '\n'.join(p.text for p in doc.paragraphs if p.text.strip())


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
  """按扩展名提取正文；不支持的格式返回空串（后续报待核查）。"""
  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  try:
    if suffix == 'pdf':
      return _pdf_text(data)
    if suffix == 'docx':
      return _docx_text(data)
    if suffix in ('xlsx', 'xlsm'):
      return _xlsx_text(data)
    if suffix == 'xls':
      return _xls_text(data)
  except Exception as exc:  # 扫描件/加密文档等解析失败都算判断不了
    logger.warning('附件解析失败 %s: %s', file_name, exc)
  return ''


_SCAN_MIN_TEXT = 50  # 文本层少于该字符数的 PDF 按扫描件处理


def _is_scan(file_name: str, text: str) -> bool:
  """PDF 文本层几乎为空（或只有零星几个字）就是扫描件，需要走 OCR。"""
  return file_name.lower().endswith('.pdf') and len(text.strip()) < _SCAN_MIN_TEXT


def _ocr_text(file_name: str, data: bytes) -> str:
  """扫描件/图片用 MinerU 转成 markdown 文字。

  走现场自建 Gradio 服务的 vlm-engine（手写签名也能识别出文字），档位由
  `MINERU_GRADIO_BACKEND` 配置决定。该函数是同步 requests，必须在
  `asyncio.to_thread` 里调。图片先转成一页 PDF（MinerU 只接受 PDF）。
  失败返回空串，由调用方记待核查。
  """
  from repository.ingestion.loader import _load_pdf_mineru_gradio

  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as fh:
    if suffix in ('jpg', 'jpeg', 'png'):
      from PIL import Image

      Image.open(BytesIO(data)).convert('RGB').save(fh, format='PDF')
    else:
      fh.write(data)
    path = fh.name
  try:
    docs = _load_pdf_mineru_gradio(path, is_ocr=True)
    return '\n'.join(d.page_content for d in docs)
  except Exception as exc:
    logger.warning('扫描件 OCR 失败 %s: %s', file_name, exc)
    return ''
  finally:
    Path(path).unlink(missing_ok=True)


def _sign_region(image):
  """裁出页面下半部分：签署区在这里，放大后手写小字才看得清，也少了正文干扰。"""
  w, h = image.size
  return image.crop((0, int(h * 0.45), w, int(h * 0.95)))


def _page_images(file_name: str, data: bytes) -> list[str]:
  """把 PDF/图片渲染成 base64 JPEG，供签署项视觉复核。

  PDF 只取文末几页（签署区通常在最后），每页裁下半放大渲染；图片按原图送。
  pypdfium2 非线程安全，调用方需在 `to_thread` 里跑，并在本函数内持全局锁串行化 PDFium。
  """
  from PIL import Image

  suffix = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
  raws: list[bytes] = []
  if suffix == 'pdf':
    import pypdfium2 as pdfium

    with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as fh:
      fh.write(data)
      path = fh.name
    try:
      with _PDF_LOCK:
        doc = pdfium.PdfDocument(path)
        try:
          start = max(0, len(doc) - _VISION_MAX_PAGES)
          for idx in range(start, len(doc)):
            page = doc[idx]
            try:
              image = _sign_region(page.render(scale=3.0).to_pil().convert('RGB'))
            finally:
              page.close()
            buf = BytesIO()
            image.save(buf, format='JPEG', quality=92)
            raws.append(buf.getvalue())
        finally:
          doc.close()
    finally:
      Path(path).unlink(missing_ok=True)
  else:
    image = Image.open(BytesIO(data)).convert('RGB')
    buf = BytesIO()
    image.save(buf, format='JPEG', quality=90)
    raws.append(buf.getvalue())
  return [base64.b64encode(raw).decode() for raw in raws]


# 视觉模型回答「有没有字」的等价说法
_VISION_YES = {'有', '是', '已填', '填写'}
_VISION_NO = {'无', '否', '空', '未填', '空白'}


def _vision_flag(parsed: dict, field: str) -> str:
  """取某栏的「有/无」判定；兼容「身份证（前6位、后4位）」这类键名变体。"""
  base = field.replace('号', '')
  for key, value in parsed.items():
    if str(key) == field or base in str(key):
      text = str(value or '').strip()
      if text in _VISION_YES:
        return 'yes'
      if text in _VISION_NO:
        return 'no'
  return ''


async def _vision_missing(file_name: str, data: bytes, kinds: list[str],
                          fields: list[str]) -> list[str]:
  """视觉复核：OCR 判空的签署项，用视觉模型看签署区是否真的没写。

  实测手写姓名会被 OCR 整栏漏掉（图上明明有字），只看 OCR 文本会误报缺填。
  让模型只回答「有/无」而不是复述内容：整页缩略时它容易把下一栏的值串过来，
  放大签署区并只判有无后结果稳定。调用失败或答不出「有」时保留原判缺，不放过。
  """
  try:
    images = await asyncio.to_thread(_page_images, file_name, data)
    if not images:
      return fields
    prompt = (
      f'这是《{kinds[0]}》扫描件的签署区截图（共 {len(images)} 页）。逐栏核对：'
      f'{"、".join(fields)}。\n'
      '只有当栏目名后面的冒号之后紧跟手写文字或签名时才回答"有"，否则回答"无"；'
      '冒号后面直接换行、或紧接着下一个栏目名，都算"无"。\n'
      '不要根据栏目名推测内容。只输出 JSON，键是栏目名，值是"有"或"无"。'
    )
    content: list[dict] = [{'type': 'text', 'text': prompt}]
    for img in images:
      if not img.startswith('data:'):
        img = f'data:image/jpeg;base64,{img}'
      content.append({'type': 'image_url', 'image_url': {'url': img}})
    async with _gate():
      raw = await _stream_text(
        _get_vision(),
        model=settings.VISION_MODEL,
        messages=[
          {'role': 'system', 'content': '你是文档签署项核对助手，只依据图片内容回答。'},
          {'role': 'user', 'content': content},
        ],
        first_timeout=_VISION_FIRST_TOKEN_TIMEOUT,
        temperature=0, max_tokens=400,
        extra_body={'chat_template_kwargs': {'enable_thinking': False}},
      )
    match = _JSON_BLOCK.search(raw or '')
    if not match:
      return fields
    parsed = json.loads(match.group(0))
  except Exception as exc:
    logger.warning('签署项视觉复核失败 %s: %s', file_name, exc)
    return fields

  return [field for field in fields if _vision_flag(parsed, field) != 'yes']


async def _load_cache(keys: list[str]) -> dict[str, dict]:
  """读缓存 `{缓存键: {kinds, missing}}`；旧版本记录不算命中。"""
  if not keys:
    return {}
  rows = _cache().find({'_id': {'$in': keys}}, {'kinds': 1, 'missing': 1, 'ver': 1})
  out: dict[str, dict] = {}
  async for r in rows:
    if r.get('ver') != _CACHE_VER:
      continue
    out[str(r['_id'])] = {
      'kinds': _kinds_of(r.get('kinds')),
      'missing': list(r.get('missing') or []),
    }
  return out


async def _save_cache(verdicts: dict[str, dict]) -> None:
  if not verdicts:
    return
  now = datetime.now(timezone.utc).isoformat()
  await _cache().bulk_write([
    UpdateOne({'_id': key}, {'$set': {
      'kinds': verdict['kinds'], 'missing': verdict.get('missing') or [],
      'checked_at': now, 'ver': _CACHE_VER,
    }}, upsert=True)
    for key, verdict in verdicts.items()
  ])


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
  """按文本层拆分：`(有文字的 {键: 正文}, 需 OCR 的 [(键, 文件名, 原始字节)], 解析不出的 {键: 原因})`。

  只读文本层不做 OCR；文本层几乎为空的 PDF 和图片交给 MinerU 识别。
  既不是扫描件、正文也为空的（未知格式或解析失败）在这里记原因。
  """
  if not files:
    return {}, [], {}
  sem = asyncio.Semaphore(_CONCURRENCY)
  texts: dict[str, str] = {}
  scans: list[tuple[str, str, bytes]] = []
  unreadable: dict[str, str] = {}

  async def one(key: str, name: str, data: bytes) -> None:
    async with sem:
      text = await asyncio.to_thread(_text_of, name, data)
      suffix = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
      if _is_scan(name, text) or suffix in ('jpg', 'jpeg', 'png'):
        scans.append((key, name, data))
      elif text.strip():
        texts[key] = text
      else:
        unreadable[key] = '文件解析失败或内容为空'

  await asyncio.gather(*(one(k, n, d) for k, (n, d) in files.items()))
  return texts, scans, unreadable


async def _classify(items: list[dict], texts: dict[str, str]) -> dict[str, dict]:
  """一次模型调用判断本批文件的类别，返回 `{缓存键: {kinds}}`。"""
  blocks = []
  for idx, item in enumerate(items, 1):
    text = re.sub(r'\s+', ' ', texts.get(_key(item)) or '')
    if len(text) > _MAX_TEXT:
      text = text[:_MAX_TEXT] + ' [已截断]'
    blocks.append(f'{idx}. 文件名：{item.get("file_name")}\n内容：{text}')
  async with _gate():
    raw = await _stream_text(
      _get_llm(),
      model=settings.LLM_MODEL,
      messages=[{'role': 'system', 'content': _PROMPT},
                {'role': 'user', 'content': '请判断以下附件：\n\n' + '\n\n'.join(blocks)}],
      first_timeout=_FIRST_TOKEN_TIMEOUT,
      temperature=0, max_tokens=400,
      response_format={'type': 'json_object'},
      extra_body={'chat_template_kwargs': {'enable_thinking': False}},
    )
  match = _JSON_BLOCK.search(raw or '')
  if not match:
    return {}
  try:
    data = json.loads(match.group(0))
  except json.JSONDecodeError:
    logger.warning('附件判断模型输出无法解析: %s', str(raw)[:200])
    return {}
  out: dict[str, dict] = {}
  for idx, item in enumerate(items, 1):
    value = data.get(str(idx))
    if not isinstance(value, dict):
      continue
    out[_key(item)] = {
      'kinds': _kinds_of(value.get('kinds')),
      'missing': [],  # 签署项由 _judge_batch 按正文确定性判定，模型不输出
    }
  return out


async def _run(pending: list[dict]) -> list[dict]:
  unique: dict[str, dict] = {}
  for item in pending:
    unique.setdefault(_key(item), item)

  verdicts = await _load_cache(list(unique))
  todo = [item for key, item in unique.items() if key not in verdicts]
  # 分批送模型，避免单次上下文过长；缓存命中的文件不再下载
  batches = [todo[start:start + _MAX_FILES] for start in range(0, len(todo), _MAX_FILES)]

  async def _judge_batch(batch: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    files, failed = await _download_files(batch)
    # 原因要落到问题描述里，人工才知道是下载、识别还是模型的问题
    unreadable: dict[str, str] = {_key(item): '附件下载失败' for item in failed}
    texts, scans, parse_failed = await _split_texts(files)
    unreadable.update(parse_failed)
    ocr_sem = asyncio.Semaphore(_OCR_CONCURRENCY)
    # 扫描件/图片没有文本层，用 MinerU OCR 转成文字，再和电子文档一起判
    if scans:
      async def ocr_one(key: str, name: str, data: bytes) -> None:
        async with ocr_sem:
          text = await asyncio.to_thread(_ocr_text, name, data)
        if text.strip():
          texts[key] = text
        else:
          unreadable[key] = '扫描件识别失败'

      await asyncio.gather(*(ocr_one(k, n, d) for k, n, d in scans))
    judged = [item for item in batch if _key(item) in texts]
    verdicts: dict[str, dict] = {}
    if judged:
      try:
        verdicts = await _classify(judged, texts)
      except Exception as exc:
        # 只有模型调用本身失败才重试一次；不重新下载/OCR，避免白耗资源
        logger.warning('附件判断模型调用失败，重试一次: %s', exc)
        verdicts = await _classify(judged, texts)
    # 签署项按正文确定性判定：模型只判类别。
    # 主档位报某栏空白时，直接交视觉模型看签署区——实测手写会被 OCR 整栏漏掉，
    # 只看文本会误报缺填。
    async def _sign_of(key: str, verdict: dict) -> list[str]:
      kinds = verdict['kinds']
      missing = [f for f, s in _sign_status(texts.get(key) or '', kinds).items()
                 if s == 'empty']
      if not missing:
        return []
      name, data = files.get(key, ('', b''))
      suffix = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
      if not data or suffix not in ('pdf', 'jpg', 'jpeg', 'png'):
        return missing
      left = await _vision_missing(name, data, kinds, missing)
      if len(left) < len(missing):
        # 视觉复核「放过」的结论置信度低（偶发会把真缺读成有字），不落缓存，
        # 下次重新判，避免一次误判被长期固化
        verdict['vision'] = True
      return left

    for key, verdict in verdicts.items():
      verdict['missing'] = await _sign_of(key, verdict)
    # 模型没给出结论（调用失败或返回无法解析）的文件直接报无法读取，不静默放过
    for item in judged:
      if _key(item) not in verdicts:
        unreadable[_key(item)] = '模型未给出结论'
    return verdicts, unreadable

  unreadable: dict[str, str] = {}
  # 第一批串行试跑：模型不可用直接让本轮检查失败，避免静默放过
  rest: list[list[dict]] = []
  if batches:
    try:
      first, bad = await _judge_batch(batches[0])
    except Exception as again:
      raise ModelUnavailable(f'附件判断模型不可用: {again}') from again
    verdicts.update(first)
    unreadable.update(bad)
    rest = batches[1:]

  sem = asyncio.Semaphore(_MODEL_CONCURRENCY)

  async def _run_one(batch: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    async with sem:
      try:
        return await _judge_batch(batch)
      except Exception as exc:
        # 不再整批重跑（会重复下载/OCR），该批文件直接报无法读取
        logger.warning('附件判断批次失败（报待核查）: %s', exc)
        return {}, {_key(i): '附件判断批次失败' for i in batch}

  results = await asyncio.gather(*(_run_one(b) for b in rest))
  for got, bad in results:
    verdicts.update(got)
    unreadable.update(bad)

  # 只缓存判出四类、且没有签署项缺口的结论：报缺的文件不落库，
  # 避免一次 OCR 漏字把误报长期固化在缓存里；
  # 经过视觉复核才放过的同样不落库（视觉偶发误判不能固化成合格）
  await _save_cache({
    k: v for k, v in verdicts.items()
    if v['kinds'] and not v['missing'] and not v.get('vision')
  })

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
    files = row['files']
    slot_label = row.pop('slot_label')
    reason = row.pop('reason')
    more = f'，共 {len(files)} 个文件' if len(files) > 1 else ''
    issues.append({**row, 'description': f'{slot_label}无法读取（{reason}）{more}，需人工核查'})

  for item in pending:
    key = _key(item)
    if key in unreadable:
      continue
    verdict = verdicts.get(key)
    if not verdict:
      continue
    kinds = verdict.get('kinds') or []
    slot_label = item.get('slot_label')
    # 包容口径：文档中包含本上传位要求的类别就算合格，混装多种材料不报传错；
    # 只有完全不含本类、且明确属于另一类时才报传错
    if item.get('need_kind') and kinds and slot_label not in kinds:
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
        'description': f"{slot_label}传成{other}",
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
          'description': f"{slot_label}缺填：{'、'.join(own)}",
          'files': [_file_of(item)],
        })
  return issues


async def resolve(pending: list[dict]) -> list[dict]:
  """检查保密协议/安全交底书附件的类别与签署项漏填。

  单个文件读不了报「无法读取，需人工核查」；模型整体不可用抛 ModelUnavailable，
  由调用方让本轮检查失败，避免整批附件被静默当成合格。
  """
  if not pending or not getattr(settings, 'SUPPLIER_COMPLIANCE_LLM_CHECK', True):
    return []
  return await _run(pending)
