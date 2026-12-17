"""`<file>` 标签服务端权威化：工具产物登记表 + 流式规范化 + 回合末自动补卡。

模型写的 url 一律不信任：按「本轮工具返回的权威产物登记表」+ 会话目录文件系统校验，
抄错自动修复、无法解析降级为纯文本（不再出坏卡片）；`<file name="..."/>` 无 url 时由
服务端解析补全；本轮工具产出的权威产物若正文没引用，回合末由服务端自动追加卡片。

对照先例：`core/agent/chart_spec.py::assemble_chart_bodies`（落库前把 chart_data 写回
`<chart>` 标签体，恢复数据与正文同源）。
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from urllib.parse import parse_qs, unquote

from core.sandbox import datasets as sandbox_datasets

logger = logging.getLogger(__name__)

_FILE_TAG_RE = re.compile(r'<file\b([^>]*)/>')
_ATTR_URL_RE = re.compile(r'url="([^"]*)"')
_ATTR_NAME_RE = re.compile(r'name="([^"]*)"')
_FILE_OPEN_RE = re.compile(r'<file(?=[\s/>])')
_TOOL_BLOCK_RE = re.compile(
  r'<tool-(?:call|result)\b[^>]*>.*?</tool-(?:call|result)>', re.S,
)

_ARTIFACT_PREFIX = '/api/v1/chat/agent/artifacts/'
_VIDEO_RE = re.compile(r'^/api/v1/chat/agent-video/[A-Za-z0-9_-]+/video(?:\?.*)?$')
_SAFE_DATASET_RE = re.compile(r'^[A-Za-z0-9_.-]+$')
_KINDS = {'artifact', 'video', 'records', 'file_tag'}
_DELIVERABLE_KINDS = {'artifact', 'video', 'records', 'file_tag'}

_MAX_UNCLOSED_TAG_CHARS = 600
_FILE_OPEN_LEN = len('<file')


def _is_safe_filename(name: str) -> bool:
  """单段安全文件名：非空、无路径分隔符、非 . / ..。"""
  return (
    bool(name)
    and name not in ('.', '..')
    and '/' not in name
    and '\\' not in name
    and '\x00' not in name
  )


def _url_basename(url: str) -> str:
  """取 URL 路径末段文件名（去 query、unquote）。"""
  path = (url or '').split('?', 1)[0].rstrip('/')
  if '/' not in path:
    return ''
  seg = path.rsplit('/', 1)[-1]
  try:
    return unquote(seg)
  except Exception:
    return seg


def _norm_basename(name: str) -> str:
  return re.sub(r'\s+', '', (name or '').lower())


def dedupe_key(url: str) -> str:
  """同一产物的判定键：agent-video 去掉 `?t=` 签名，其余按原 url。"""
  text = (url or '').strip()
  if text.startswith('/api/v1/chat/agent-video/'):
    return text.split('?', 1)[0]
  return text


def _default_name(url: str, kind: str) -> str:
  if kind == 'records':
    return '交互表格'
  if kind == 'video':
    return '视频'
  return _url_basename(url) or ('交互表格' if kind == 'file_tag' else '文件')


class ArtifactRegistry:
  """本轮工具返回的权威产物登记表（只收已知权威键，不抓泛化 url 字段）。"""

  def __init__(self) -> None:
    self._entries: list[dict] = []
    self._keys: set[str] = set()

  def _add(self, name: str, url: str, kind: str) -> None:
    url = (url or '').strip()
    if not url:
      return
    key = dedupe_key(url)
    if key in self._keys:
      return
    final_name = (name or '').strip() or _default_name(url, kind)
    self._entries.append({'name': final_name, 'url': url, 'kind': kind})
    self._keys.add(key)

  def _add_file_tag(self, tag: str) -> None:
    m = _FILE_TAG_RE.search(tag or '')
    attrs = m.group(1) if m else (tag or '')
    url_m = _ATTR_URL_RE.search(attrs)
    if not url_m or not url_m.group(1):
      return
    name_m = _ATTR_NAME_RE.search(attrs)
    self._add(name_m.group(1) if name_m else '', url_m.group(1), 'file_tag')

  def _collect(self, node, tool_name: str, top_level: bool = False) -> None:
    if isinstance(node, dict):
      artifacts = node.get('artifacts')
      if isinstance(artifacts, list):
        for item in artifacts:
          if isinstance(item, dict) and isinstance(item.get('url'), str):
            name = item.get('name')
            self._add(name if isinstance(name, str) else '', item['url'], 'artifact')
      video_url = node.get('video_url')
      if isinstance(video_url, str) and video_url:
        self._add('', video_url, 'video')
      records_url = node.get('records_url')
      if isinstance(records_url, str) and records_url:
        self._add('', records_url, 'records')
      file_tag = node.get('file_tag')
      if isinstance(file_tag, str) and file_tag:
        self._add_file_tag(file_tag)
      # 特例：analysis_write_file 的 workspace 产物是裸顶层 url（无 artifacts 包装）
      if top_level and tool_name == 'analysis_write_file':
        u = node.get('url')
        if isinstance(u, str) and u:
          name = node.get('name') or node.get('filename') or ''
          self._add(name if isinstance(name, str) else '', u, 'artifact')
      for key, value in node.items():
        if key in ('artifacts', 'video_url', 'records_url', 'file_tag'):
          continue
        if isinstance(value, (dict, list)):
          self._collect(value, tool_name)
    elif isinstance(node, list):
      for item in node:
        if isinstance(item, (dict, list)):
          self._collect(item, tool_name)

  def _collect_from_text(self, text: str, tool_name: str) -> None:
    """非合法 JSON 的兜底：只正则捞 `<file .../>` 标签与带键的 url 字符串。"""
    for m in _FILE_TAG_RE.finditer(text):
      attrs = m.group(1)
      url_m = _ATTR_URL_RE.search(attrs)
      if not url_m or not url_m.group(1):
        continue
      name_m = _ATTR_NAME_RE.search(attrs)
      self._add(name_m.group(1) if name_m else '', url_m.group(1), 'file_tag')
    for key, kind in (('video_url', 'video'), ('records_url', 'records')):
      pat = re.compile(r'"' + key + r'"\s*:\s*"([^"]+)"')
      for m in pat.finditer(text):
        url = m.group(1).replace('\\/', '/').replace('\\"', '"')
        self._add('', url, kind)
    if tool_name == 'analysis_write_file':
      m = re.search(r'"url"\s*:\s*"([^"]+)"', text)
      if m:
        self._add('', m.group(1).replace('\\/', '/'), 'artifact')

  def add_tool_result(self, tool_name: str, result_str: str) -> None:
    if not result_str or not isinstance(result_str, str):
      return
    try:
      data = json.loads(result_str)
    except (ValueError, TypeError):
      self._collect_from_text(result_str, tool_name)
      return
    self._collect(data, tool_name, top_level=True)

  def all_entries(self) -> list[dict]:
    return list(self._entries)

  def find_by_url(self, url: str) -> dict | None:
    key = dedupe_key(url)
    for entry in self._entries:
      if dedupe_key(entry['url']) == key:
        return entry
    return None

  def find_by_name(self, name: str) -> dict | None:
    target = (name or '').strip()
    if not target:
      return None
    for entry in self._entries:
      if entry['name'] == target:
        return entry
    return None

  def match_similar(self, url: str) -> dict | None:
    """抄错的 url 按 basename 相似度找唯一最优产物（宁降级不错配）。

    先按归一化 basename 精确匹配；再 difflib.SequenceMatcher ≥0.9 且唯一最优。
    同名多候选（如多个 `/records`）一律不猜。
    """
    norm = _norm_basename(_url_basename(url))
    if not norm:
      return None
    exact = [
      e for e in self._entries
      if _norm_basename(_url_basename(e['url'])) == norm
    ]
    if len(exact) == 1:
      return exact[0]
    if len(exact) > 1:
      return None
    best: dict | None = None
    best_ratio = 0.0
    tied = False
    for entry in self._entries:
      other = _norm_basename(_url_basename(entry['url']))
      if not other:
        continue
      ratio = difflib.SequenceMatcher(None, norm, other).ratio()
      if ratio > best_ratio:
        best, best_ratio, tied = entry, ratio, False
      elif ratio == best_ratio:
        tied = True
    if best is not None and best_ratio >= 0.9 and not tied:
      return best
    return None


def validate_artifact_url(thread_id: str, url: str) -> str | None:
  """校验 url 是否指向本会话真实产物；合法返回原 url，否则 None。

  - 讲解视频：形状匹配即通过（`?t=` 签名由前端按 task_id 刷新，这里不校验）。
  - artifacts：thread_id 必须一致；dataset 单段安全名；普通文件必须真实存在于
    该数据集目录（resolve + relative_to 防穿越）；`records` 校验目录（带 `?file=`
    再校验该 csv 文件存在）。
  """
  if not url or not isinstance(url, str):
    return None
  if url.startswith('/api/v1/chat/agent-video/'):
    return url if _VIDEO_RE.match(url) else None
  if not url.startswith(_ARTIFACT_PREFIX):
    return None
  path, _, query = url.partition('?')
  rest = path[len(_ARTIFACT_PREFIX):]
  parts = rest.split('/')
  if len(parts) < 2:
    return None
  tid = unquote(parts[0])
  dataset = unquote(parts[1])
  if tid != thread_id:
    return None
  if not dataset or not _SAFE_DATASET_RE.match(dataset) or dataset in ('.', '..'):
    return None
  root = sandbox_datasets.thread_dir(thread_id).resolve()
  ds_dir = sandbox_datasets.thread_dir(thread_id) / dataset
  try:
    ds_resolved = ds_dir.resolve()
    ds_resolved.relative_to(root)
  except (ValueError, OSError):
    return None
  if not ds_resolved.is_dir():
    return None
  tail = parts[2:]
  if tail == ['records']:
    qs = parse_qs(query)
    file_param = (qs.get('file') or [''])[0]
    if file_param:
      if not _is_safe_filename(file_param):
        return None
      target = (ds_resolved / file_param).resolve()
      try:
        target.relative_to(ds_resolved)
      except ValueError:
        return None
      if not target.is_file():
        return None
    return url
  if len(tail) != 1:
    return None
  filename = unquote(tail[0])
  if not _is_safe_filename(filename):
    return None
  target = (ds_resolved / filename).resolve()
  try:
    target.relative_to(ds_resolved)
  except ValueError:
    return None
  return url if target.is_file() else None


def _render_tag(url: str, name: str) -> str:
  """渲染 `<file>` 标签：name 里的双引号会打断前端属性解析，换成单引号。"""
  clean_name = (name or '').replace('"', "'").strip()
  return f'<file url="{url}" name="{clean_name}"/>'


def _resolve_by_name(thread_id: str, name: str) -> str | None:
  """按纯文件名在会话目录反查权威 url（只接受单段文件名，防穿越）。"""
  if not _is_safe_filename(name):
    return None
  resolved = sandbox_datasets.resolve_artifact_url(thread_id, name)
  if not resolved:
    return None
  return resolved if validate_artifact_url(thread_id, resolved) else None


def canonicalize_tag(
  attrs: str, registry: ArtifactRegistry | None, thread_id: str,
) -> str:
  """按序规范化单个 `<file .../>` 标签（attrs 为 `<file` 之后到 `/>` 之前的部分）。"""
  raw_tag = f'<file{attrs}/>'
  url_m = _ATTR_URL_RE.search(attrs or '')
  name_m = _ATTR_NAME_RE.search(attrs or '')
  url = url_m.group(1) if url_m else ''
  name = name_m.group(1) if name_m else ''
  # 规则 6：attrs 两个属性都解析不出（如 tool-result 预览里转义成 \" 的标签）原样保留
  if not url and not name:
    return raw_tag
  # 规则 1：url 合法且真实存在 → 保留模型给的可读 name
  if url and validate_artifact_url(thread_id, url):
    fallback_name = ''
    if not name and registry is not None:
      entry = registry.find_by_url(url)
      fallback_name = entry['name'] if entry else ''
    return _render_tag(url, name or fallback_name or _url_basename(url))
  # 规则 2/3：url 命中登记表 → 权威 url；抄错 url → 相似修复（保留模型 name）
  if url and registry is not None:
    entry = registry.find_by_url(url)
    if entry is None:
      entry = registry.match_similar(url)
    if entry is not None:
      return _render_tag(entry['url'], name or entry['name'])
  # 规则 4：无 url 或仍无效 → 登记表按 name 精确匹配 → 按文件名反查
  if name and registry is not None:
    entry = registry.find_by_name(name)
    if entry is not None:
      return _render_tag(entry['url'], name)
  if name:
    resolved = _resolve_by_name(thread_id, name)
    if resolved:
      return _render_tag(resolved, name)
  # 规则 5：全解析不到 → 降级为纯文本（不出坏卡片）
  plain = name or _url_basename(url)
  if plain:
    logger.warning(
      'file 标签产物无法解析，降级为纯文本: url=%r name=%r thread_id=%s',
      url, name, thread_id,
    )
    return plain
  return raw_tag


class FileTagStreamFilter:
  """流式增量缓冲：只对已闭合的 `<file .../>` 做规范化，残片截留等下一 chunk。"""

  def __init__(self, registry: ArtifactRegistry | None, thread_id: str) -> None:
    self._registry = registry
    self._thread_id = thread_id
    self._buf = ''

  @staticmethod
  def _partial_prefix_len(buf: str) -> int:
    """buffer 末尾是 `<file` 的前缀（含裸 `<`）的长度，需截留。"""
    limit = min(len(buf), _FILE_OPEN_LEN)
    for k in range(limit, 0, -1):
      if buf.endswith('<file'[:k]):
        return k
    return 0

  def feed(self, chunk: str) -> str:
    if not chunk:
      return ''
    self._buf += chunk
    out: list[str] = []
    while True:
      buf = self._buf
      if not buf:
        break
      m = _FILE_OPEN_RE.search(buf)
      if m is None:
        keep = self._partial_prefix_len(buf)
        out.append(buf[:len(buf) - keep])
        self._buf = buf[len(buf) - keep:] if keep else ''
        break
      start = m.start()
      if start > 0:
        out.append(buf[:start])
        self._buf = buf[start:]
        buf = self._buf
      gt = buf.find('>', _FILE_OPEN_LEN)
      if gt == -1:
        if len(buf) > _MAX_UNCLOSED_TAG_CHARS:
          # 超长不开合 → 判定非标签，原样放出一个字符防吞输出
          out.append(buf[0])
          self._buf = buf[1:]
          continue
        break
      if buf[gt - 1] != '/':
        # 畸形 `<file ...>`（没有 `/>`）→ 原样放出一段，继续扫描
        out.append(buf[:gt + 1])
        self._buf = buf[gt + 1:]
        continue
      attrs = buf[_FILE_OPEN_LEN:gt - 1]
      out.append(canonicalize_tag(attrs, self._registry, self._thread_id))
      self._buf = buf[gt + 1:]
    return ''.join(out)

  def flush(self) -> str:
    rest, self._buf = self._buf, ''
    return rest


def canonicalize_text(
  text: str, registry: ArtifactRegistry | None, thread_id: str,
) -> str:
  """全文版规范化（幂等；供 save_messages 兜底与流式规范同一口径）。"""
  if not text or '<file' not in text:
    return text
  return _FILE_TAG_RE.sub(
    lambda m: canonicalize_tag(m.group(1), registry, thread_id), text,
  )


def append_unreferenced(
  text: str, registry: ArtifactRegistry | None, thread_id: str,
) -> tuple[str, str]:
  """本轮工具产出但正文未引用的权威产物补成 `<file>` 卡片追加到末尾。

  先剥掉 `<tool-call>` / `<tool-result>` 服务端标记块再收集已引用 url——工具结果
  预览里的 `file_tag` 字符串不算「模型正文已引用」。返回 (追加文本, 新正文)。
  """
  if registry is None:
    return '', text
  body = _TOOL_BLOCK_RE.sub('', text or '')
  referenced: set[str] = set()
  for m in _FILE_TAG_RE.finditer(body):
    url_m = _ATTR_URL_RE.search(m.group(1))
    if url_m and url_m.group(1):
      referenced.add(dedupe_key(url_m.group(1)))
  tags: list[str] = []
  seen: set[str] = set()
  for entry in registry.all_entries():
    if entry.get('kind') not in _DELIVERABLE_KINDS:
      continue
    key = dedupe_key(entry['url'])
    if key in referenced or key in seen:
      continue
    if not validate_artifact_url(thread_id, entry['url']):
      continue
    seen.add(key)
    tags.append(_render_tag(entry['url'], entry['name']))
  if not tags:
    return '', text
  appended = ('\n' if text else '') + '\n'.join(tags)
  return appended, (text or '') + appended
