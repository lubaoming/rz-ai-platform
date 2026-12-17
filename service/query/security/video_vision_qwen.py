"""Qwen 抽帧多图视频分析（默认引擎）。

用后端 ffmpeg 按固定帧率抽帧（mjpeg pipe）→ base64 → `model_gateway.vision` 单次
多图输入。相比 Mage-VL-4B 原生视频（见 `video_vision.py`）：Qwen3.5 对 30 秒片段
按 1 fps 抽帧即可读出 OSD 时间并准确描述人物起立/走动等动作，不再出现「是非题
一律答没有」与长输出退化。

流程：`extract_frames`（ffmpeg + 按 JPEG SOI/EOI 切帧）→ 超 `SECURITY_VIDEO_MAX_FRAMES`
均匀抽稀 → `build_user_text` 说明帧序与问题 → `model_gateway.vision` → 限长截断。
纯分析路径，不落磁盘产物；Mage 引擎保留，可由 `SECURITY_VIDEO_ENGINE=mage` 切回。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import subprocess
import tempfile
from pathlib import Path

from config.settings import settings
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_FFMPEG = 'ffmpeg'
_EXTRACT_TIMEOUT = 60.0
_JPEG_SOI = b'\xff\xd8'
_JPEG_EOI = b'\xff\xd9'

_SYSTEM_PROMPT = (
  '你是安防监控视频分析助手。下面按时间顺序给出同一段监控视频的多张截图（每张左上/右上角'
  '可能有 OSD 时间）。只依据画面中可见的证据回答用户问题，不要臆测看不到的东西；'
  '按时间顺序描述画面中人物/物体的状态与动作变化，能让步时给出对应画面时间（OSD 时间，'
  '或按帧顺序换算的秒数）；不确定或画面看不清时如实说明。先给结论再给依据，'
  '涉及人员时只描述可见特征与行为，不推断身份、不评价个人。请用中文回答，控制在 200 字以内。'
)


def split_jpeg_stream(data: bytes) -> list[bytes]:
  """把 ffmpeg `image2pipe` 输出的连续 JPEG 流按 SOI/EOI 切成每帧字节。"""
  frames: list[bytes] = []
  i = 0
  n = len(data)
  while i < n:
    start = data.find(_JPEG_SOI, i)
    if start < 0:
      break
    end = data.find(_JPEG_EOI, start + 2)
    if end < 0:
      break
    frames.append(data[start:end + 2])
    i = end + 2
  return frames


def subsample(frames: list[bytes], max_frames: int) -> list[bytes]:
  """超过上限时均匀抽稀（保留首尾、等距），不截短视频时间范围。"""
  n = len(frames)
  if max_frames <= 0 or n <= max_frames:
    return frames
  if max_frames == 1:
    return frames[:1]
  return [frames[i * (n - 1) // (max_frames - 1)] for i in range(max_frames)]


def build_user_text(question: str, n_frames: int, fps: float) -> str:
  """帧序列说明 + 用户问题。"""
  interval = 1.0 / fps
  whole = abs(interval - round(interval)) < 1e-6
  interval_text = f'{interval:.0f} 秒' if whole else f'{interval:.1f} 秒'
  q = (question or '').strip() or '请描述这段视频画面里的内容。'
  return (
    f'以下 {n_frames} 张图片是按时间顺序从同一段监控视频中截取的画面：'
    f'第 1 张为片段开始（0 秒），之后每隔 {interval_text} 一张。'
    f'请根据这些画面回答问题：{q}'
  )


def _extract_frames_sync(raw: bytes, fps: float, width: int) -> list[bytes]:
  """写临时 mp4 → ffmpeg 抽帧到 stdout → 切帧；失败抛 SecurityError。"""
  with tempfile.TemporaryDirectory() as tmpdir:
    path = Path(tmpdir) / 'clip.mp4'
    path.write_bytes(raw)
    args = [
      _FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error',
      '-i', str(path),
      '-vf', f'fps={fps:g},scale={width}:-2',
      '-f', 'image2pipe', '-vcodec', 'mjpeg', '-q:v', '5', '-',
    ]
    try:
      proc = subprocess.run(args, capture_output=True, timeout=_EXTRACT_TIMEOUT)
    except FileNotFoundError as e:
      raise SecurityError('后端未安装 ffmpeg，无法做视频分析（请检查镜像依赖）') from e
    except subprocess.TimeoutExpired as e:
      raise SecurityError(f'视频抽帧超时（>{int(_EXTRACT_TIMEOUT)}s）') from e
  if proc.returncode != 0:
    detail = proc.stderr.decode('utf-8', 'ignore').strip()[-300:] or '未知错误'
    raise SecurityError(f'视频抽帧失败（ffmpeg）：{detail}')
  return split_jpeg_stream(proc.stdout or b'')


async def analyze(raw: bytes, question: str) -> str:
  """mp4 片段 + 问题 → Qwen 多图视频分析结论（已按输出上限截断）。"""
  if not raw:
    raise SecurityError('视频片段为空，无法做视频分析')

  fps = float(settings.SECURITY_VIDEO_FRAME_FPS or 1.0)
  if fps <= 0:
    fps = 1.0
  width = int(settings.SECURITY_VIDEO_FRAME_WIDTH or 960)
  max_frames = int(settings.SECURITY_VIDEO_MAX_FRAMES or 60)

  frames = await asyncio.to_thread(_extract_frames_sync, raw, fps, width)
  if not frames:
    raise SecurityError('视频抽帧失败：未提取到任何画面帧')
  frames = subsample(frames, max_frames)
  images = [base64.b64encode(f).decode('ascii') for f in frames]

  from core.model_gateway import model_gateway

  try:
    answer = await model_gateway.vision(
      system_prompt=_SYSTEM_PROMPT,
      user_text=build_user_text(question, len(frames), fps),
      images=images,
    )
  except Exception as e:
    logger.warning('security 视频分析失败: %s', e)
    raise SecurityError(f'视频模型分析失败：{e}') from e

  answer = (answer or '').strip()
  if not answer:
    raise SecurityError('视频模型未返回结论（可能视频无法解析或模型繁忙）')
  max_chars = settings.AGENT_ANALYSIS_MAX_OUTPUT_CHARS
  if len(answer) > max_chars:
    answer = answer[:max_chars] + '…（已截断）'
  return answer
