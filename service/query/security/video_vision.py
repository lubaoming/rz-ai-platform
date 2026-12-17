"""Mage-VL 原生视频分析（纯 httpx 模拟 Gradio REST，不引 gradio_client）。

**可选旧引擎**：默认视频分析已切到 Qwen 抽帧多图（`video_vision_qwen.py`），
本模块仅在 `SECURITY_VIDEO_ENGINE=mage` 时启用（保留备查，勿删）。

照 `service/infrared_quality/predict.py` 的三步结构：
1. 登录拿 cookie（Gradio 登录接口，用户名/密码来自 `MAGE_VL_USER`/`MAGE_VL_PASSWORD`）
2. `POST /gradio_api/upload`（multipart `files`）→ 服务器路径数组
3. `POST /gradio_api/call/analyze_video` body `{"data": [FileData, n_frames, question]}`
   → `{"event_id": …}`
4. `GET /gradio_api/call/analyze_video/{event_id}`（SSE），`event: complete` 的
   `data[0]` 即回答字符串；整段失败重试 1 次。

视频走 codec-native 路径直接吃 mp4（不支持 RTSP/HLS）。`n_frames` 保持默认 32；
单段 ≤30 秒（codec 路径采样帧数封顶 256，再长就掉召回）；输出限长 300 字
（实测超 200~300 字模型退化成复读）。**适合描述场景/读文字/留证，不要拿它做
「有没有异常/有没有人」的是非判断**（实测倾向一律答「没有」）。
"""

from __future__ import annotations

import json
import logging

import httpx

from config.settings import settings
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_ANALYZE_API = '/analyze_video'
_ANSWER_MAX_CHARS = 300
_WRAP_SUFFIX = '请用中文简洁回答，控制在 200 字以内，只描述画面中可见的内容。'


def wrap_question(question: str) -> str:
  """用户问题 + 约束后缀（限字数、只看可见内容）。"""
  text = (question or '').strip() or '请描述这段视频画面里的内容。'
  if _WRAP_SUFFIX in text:
    return text
  return f'{text} {_WRAP_SUFFIX}'


def truncate_answer(answer: str) -> str:
  """确定性截断超长回答（防模型复读）。"""
  text = (answer or '').strip()
  if len(text) > _ANSWER_MAX_CHARS:
    return text[:_ANSWER_MAX_CHARS] + '…（已截断）'
  return text


def parse_sse(lines) -> list[tuple[str, str]]:
  """SSE 行 → [(event, data)]；空行结束一个事件，注释行（`:` 开头）忽略。"""
  events: list[tuple[str, str]] = []
  event = ''
  data: list[str] = []
  for raw in lines:
    line = raw.rstrip('\n')
    if not line:
      if event or data:
        events.append((event or 'message', '\n'.join(data)))
      event, data = '', []
      continue
    if line.startswith(':'):
      continue
    if line.startswith('event:'):
      event = line[len('event:'):].strip()
    elif line.startswith('data:'):
      data.append(line[len('data:'):].lstrip())
  if event or data:
    events.append((event or 'message', '\n'.join(data)))
  return events


def file_data(server_path: str, orig_name: str = 'clip.mp4') -> dict:
  """Gradio 6 文件入参对象；缺 `meta` 会被 pydantic 拒。"""
  return {
    'path': str(server_path),
    'orig_name': orig_name,
    'meta': {'_type': 'gradio.FileData'},
    '_type': 'gradio.FileData',
  }


def extract_answer(payload) -> str:
  """从 complete 事件的 data 里取回答字符串（`data[0]`，容忍直接字符串）。"""
  if isinstance(payload, str):
    return payload
  if isinstance(payload, dict):
    payload = [payload]
  if isinstance(payload, list) and payload:
    first = payload[0]
    if isinstance(first, str):
      return first
  return ''


class _Client:
  def __init__(self):
    self.base = (settings.MAGE_VL_BASE_URL or '').rstrip('/')
    self.user = settings.MAGE_VL_USER or ''
    self.password = settings.MAGE_VL_PASSWORD or ''
    self.timeout = settings.MAGE_VL_TIMEOUT
    self.n_frames = max(4, min(64, int(settings.MAGE_VL_TARGET_CANVAS or 32)))

  async def _login(self, client: httpx.AsyncClient) -> None:
    """登录 Gradio 拿 cookie；兼容 `/gradio_api/login` 与 `/login`、json 与 form。"""
    if not self.password:
      raise SecurityError('MAGE_VL_PASSWORD 未配置，无法调用 Mage-VL 视频分析')
    creds = {'username': self.user, 'password': self.password}
    last_status = None
    for path in ('/gradio_api/login', '/login'):
      for body_kind in ('json', 'form'):
        try:
          if body_kind == 'json':
            resp = await client.post(f'{self.base}{path}', json=creds)
          else:
            resp = await client.post(f'{self.base}{path}', data=creds)
        except Exception as exc:  # noqa: BLE001
          raise SecurityError(f'Mage-VL 登录失败：{exc}') from exc
        last_status = resp.status_code
        if resp.status_code < 400:
          return
    raise SecurityError(f'Mage-VL 登录失败（HTTP {last_status}），请检查 MAGE_VL_USER/MAGE_VL_PASSWORD')

  async def _upload(self, client: httpx.AsyncClient, raw: bytes) -> str:
    files = {'files': ('clip.mp4', raw, 'video/mp4')}
    resp = await client.post(f'{self.base}/gradio_api/upload', files=files)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list) or not data:
      raise RuntimeError(f'Mage-VL 上传返回异常：{str(data)[:200]}')
    return str(data[0])

  async def _call(self, client: httpx.AsyncClient, server_path: str,
                  question: str) -> str:
    body = {
      'data': [
        file_data(server_path),
        self.n_frames,
        wrap_question(question),
      ],
    }
    resp = await client.post(
      f'{self.base}/gradio_api/call{_ANALYZE_API}', json=body,
    )
    resp.raise_for_status()
    event_id = (resp.json() or {}).get('event_id')
    if not event_id:
      raise RuntimeError(f'Mage-VL 未拿到 event_id：{resp.text[:200]}')

    lines: list[str] = []
    async with client.stream(
      'GET', f'{self.base}/gradio_api/call{_ANALYZE_API}/{event_id}',
      headers={'Accept': 'text/event-stream'},
    ) as stream:
      stream.raise_for_status()
      async for line in stream.aiter_lines():
        lines.append(line)
        if line.startswith('event:') and line.split(':', 1)[1].strip() == 'error':
          raise RuntimeError('Mage-VL 返回 error 事件')
    for event, data in parse_sse(lines):
      if event != 'complete':
        continue
      try:
        payload = json.loads(data)
      except ValueError as exc:
        raise RuntimeError(f'Mage-VL 结果解析失败：{data[:200]}') from exc
      return extract_answer(payload)
    raise RuntimeError('Mage-VL 未收到 complete 事件')

  async def _analyze_once(self, raw: bytes, question: str) -> str:
    async with httpx.AsyncClient(timeout=self.timeout) as client:
      await self._login(client)
      server_path = await self._upload(client, raw)
      return await self._call(client, server_path, question)

  async def analyze(self, raw: bytes, question: str) -> str:
    """mp4 字节 + 问题 → 文字结论；整段失败重试 1 次。"""
    if not self.base:
      raise SecurityError('MAGE_VL_BASE_URL 未配置，无法调用视频分析')
    last_exc: Exception | None = None
    answer = ''
    for attempt in (1, 2):
      try:
        answer = await self._analyze_once(raw, question)
        last_exc = None
        break
      except SecurityError:
        raise
      except Exception as exc:  # noqa: BLE001
        last_exc = exc
        logger.warning('Mage-VL 视频分析第 %s 次失败: %s', attempt, exc)
    if last_exc is not None:
      raise SecurityError(f'视频模型分析失败：{last_exc}') from last_exc
    answer = truncate_answer(answer)
    if not answer:
      raise SecurityError('视频模型未返回结论（可能视频无法解析或模型繁忙）')
    return answer


def client() -> _Client:
  return _Client()


async def analyze(raw: bytes, question: str) -> str:
  """对 mp4 片段做 Mage-VL 原生视频分析，返回**已截断**的文字结论。"""
  if not raw:
    raise SecurityError('视频片段为空，无法做视频分析')
  return await client().analyze(raw, question)
