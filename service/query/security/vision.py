"""安防 L3 视觉：对抓拍画面按用户问题给出文字结论（复用 model_gateway.vision）。

与 tools/upload_tools.py::analyze_uploaded_image 同形：base64 传图、10MB 上限、
异常转 SecurityError、结论按 AGENT_ANALYSIS_MAX_OUTPUT_CHARS 截断。
"""

from __future__ import annotations

import base64
import logging

from config.settings import settings
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_MAX_BYTES = 10 * 1024 * 1024
_SYSTEM_PROMPT = (
  '你是安防监控画面分析助手。只依据画面中可见的证据回答用户问题，'
  '不要臆测看不到的东西；画面模糊、过暗或无法判断时如实说明「画面无法看清/无法判断」。'
  '涉及人员时只描述可见特征与行为，不推断身份、不评价个人。回答简洁，先给结论再给依据。'
)


async def analyze(raw: bytes, question: str) -> str:
  """对一张监控画面按问题做视觉分析，返回文字结论。"""
  if not raw:
    raise SecurityError('抓拍画面为空，无法做视觉分析')
  if len(raw) > _MAX_BYTES:
    raise SecurityError('画面过大（>10MB），无法做视觉分析')

  from core.model_gateway import model_gateway

  b64 = base64.b64encode(raw).decode('ascii')
  try:
    answer = await model_gateway.vision(
      system_prompt=_SYSTEM_PROMPT,
      user_text=question or '请描述画面里的内容。',
      images=[b64],
    )
  except Exception as e:
    logger.warning('security 视觉分析失败: %s', e)
    raise SecurityError(f'视觉模型分析失败：{e}') from e

  answer = (answer or '').strip()
  if not answer:
    raise SecurityError('视觉模型未返回结论（可能图片无法识别或模型繁忙）')
  max_chars = settings.AGENT_ANALYSIS_MAX_OUTPUT_CHARS
  if len(answer) > max_chars:
    answer = answer[:max_chars] + '…（已截断）'
  return answer


async def analyze_video(raw: bytes, question: str) -> str:
  """对一段视频（mp4 字节）按问题做视频分析；引擎由 SECURITY_VIDEO_ENGINE 决定。"""
  if not raw:
    raise SecurityError('视频片段为空，无法做视频分析')
  engine = (settings.SECURITY_VIDEO_ENGINE or 'qwen').strip().lower()
  if engine == 'mage':
    from service.query.security import video_vision
    return await video_vision.analyze(raw, question)
  from service.query.security import video_vision_qwen
  return await video_vision_qwen.analyze(raw, question)
