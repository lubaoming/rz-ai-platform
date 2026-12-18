"""安防 L2 媒体：监控点抓拍 / 回放截取 / 实时录段 → 会话产物（仿 browser 截图的原子发布）。

取图口径：先按监控点取流地址（rtsp 优先、hls 兜底），再用后端进程的 ffmpeg
抓一帧落盘成 jpg。**字节不进工具上下文** —— 只返回 `artifacts[{name,url,size}]`，
由模型输出 `<file url name/>` 交付。

视频片段（回放/实时）也落同一会话产物目录 `{thread}/security/`，mp4 由 ffmpeg 转
H.264（海康源流是 HEVC，`-c copy` 转 mp4 失败）。全局并发上限由 Redis 槽位控制
（`SECURITY_CLIP_CONCURRENCY`，跨 worker 生效）。

产物目录与 URL 段与 browser 同构，只是在会话目录下的 `security/` 子目录、文件名为
纯 ASCII（中文监控点名会被清洗掉，改由模型在 `<file name/>` 里写可读名）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import redis.asyncio as aioredis

from config.settings import settings
from service.query.security import endpoints, http
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_GRAB_TIMEOUT = 30.0
_FFMPEG = 'ffmpeg'
_SLUG_RE = re.compile(r'[^0-9A-Za-z_-]+')
_CLIP_TIMEOUT_EXTRA = 30.0
_CLIP_SLOT_WAIT = 300.0

_clip_slots = None
_clip_redis = None
_clip_slot_key: str = ''
_clip_local_slots: asyncio.Semaphore | None = None


def _slug(name: str) -> str:
  """把监控点名清洗成 ASCII 片段（中文名会变空 → 回退 camera）。"""
  text = _SLUG_RE.sub('', name or '')[:40]
  return text or 'camera'


async def _resolve_preview(inst, camera_id, protocol: str) -> str:
  """取某协议的取流地址（rtsp/hls）。"""
  body = {
    'cameraIndexCode': camera_id,
    'streamType': 0,
    'protocol': protocol,
    'transmode': 1,
    'expand': 'streamform=rtp',
  }
  data = await http.post(inst, endpoints.PREVIEW_PATH, body)
  url = data.get('url') or data.get('data') or ''
  if not url:
    raise SecurityError(f'取流接口未返回 {protocol} 地址（监控点可能离线/未授权）')
  return str(url)


async def _grab_frame(url: str) -> bytes:
  """ffmpeg 从流里抓一帧 → jpg 字节。"""
  scheme = url.split(':', 1)[0].lower()
  with tempfile.TemporaryDirectory() as tmpdir:
    out = Path(tmpdir) / 'frame.jpg'
    args = [_FFMPEG, '-hide_banner', '-loglevel', 'error', '-y']
    if scheme == 'rtsp':
      args += ['-rtsp_transport', 'tcp']
    # 只从关键帧开始解码（直播流中途接入时直接取首帧容易解出灰屏/残帧）
    args += ['-skip_frame', 'nokey', '-i', url, '-frames:v', '1', '-q:v', '2',
             '-update', '1', str(out)]
    try:
      proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
      )
    except FileNotFoundError as e:
      raise SecurityError('后端未安装 ffmpeg，无法抓拍（请检查镜像依赖）') from e
    try:
      _, err = await asyncio.wait_for(proc.communicate(), timeout=_GRAB_TIMEOUT)
    except asyncio.TimeoutError:
      proc.kill()
      await proc.wait()
      raise SecurityError(f'抓拍超时（>{int(_GRAB_TIMEOUT)}s，流不可达或编码不适配）')
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
      detail = err.decode('utf-8', 'ignore').strip()[-300:] or '未知错误'
      raise SecurityError(f'抓拍失败（ffmpeg）：{detail}')
    return out.read_bytes()


def _is_blank_frame(raw: bytes) -> bool:
  """粗判灰屏/残帧：灰度缩图标准差极小且绝大多数像素挤在中位值附近。"""
  try:
    import io
    from PIL import Image, ImageStat
    with Image.open(io.BytesIO(raw)) as im:
      g = im.convert('L').resize((64, 36))
      std = ImageStat.Stat(g).stddev[0]
      px = g.tobytes()
      med = sorted(px)[len(px) // 2]
      near = sum(1 for v in px if abs(v - med) <= 8) / len(px)
      return std < 8.0 and near >= 0.90
  except Exception:
    return False


def _publish(camera_name: str, data: bytes, *, prefix: str = 'snap', ext: str = 'jpg') -> dict:
  """原子发布媒体产物到 {thread}/security/（绝不覆盖同名文件），返回产物描述。"""
  from core.agent.user_context import get_current_thread_id
  from core.sandbox import datasets as sandbox_datasets

  thread_id = get_current_thread_id() or 'default'
  out_dir = sandbox_datasets.thread_dir(thread_id) / 'security'
  out_dir.mkdir(parents=True, exist_ok=True)
  stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
  base = f'{prefix}-{_slug(camera_name)}-{stamp}'
  for i in range(200):
    name = f'{base}.{ext}' if i == 0 else f'{base}-{i}.{ext}'
    final = out_dir / name
    tmp = out_dir / f'.{name}.{os.getpid()}-{i}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
      with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
      st_tmp = os.stat(tmp)
      try:
        os.link(tmp, final)
      except FileExistsError:
        continue
      st_final = os.stat(final)
      if (st_tmp.st_dev, st_tmp.st_ino) != (st_final.st_dev, st_final.st_ino):
        final.unlink(missing_ok=True)
        raise SecurityError('产物发布校验失败（inode 不一致）')
    finally:
      try:
        tmp.unlink(missing_ok=True)
      except OSError:
        pass
    url = f'/api/v1/chat/agent/artifacts/{quote(thread_id)}/security/{quote(name)}'
    return {'name': name, 'url': url, 'size': len(data)}
  raise SecurityError('产物文件名冲突过多，未保存')


async def capture(inst, camera_id, camera_name: str) -> tuple[bytes, dict]:
  """抓取监控点一张当前画面：返回 (jpg 字节, artifacts 描述)。"""
  errors: list[str] = []
  for protocol in ('rtsp', 'hls'):
    try:
      url = await _resolve_preview(inst, camera_id, protocol)
      for _ in range(2):
        raw = await _grab_frame(url)
        if not _is_blank_frame(raw):
          return raw, _publish(camera_name, raw)
      errors.append(f'{protocol}: 抓拍到灰屏残帧（画面无有效内容）')
    except SecurityError as e:
      errors.append(f'{protocol}: {e}')
      continue
  raise SecurityError('抓拍失败（已尝试 rtsp/hls）：' + '；'.join(errors))


async def playback_info(inst, camera_id, begin_iso: str, end_iso: str) -> dict:
  """查询回放取流地址与录像片段清单（中心存储 recordLocation=0）。"""
  body = {
    'cameraIndexCode': camera_id,
    'beginTime': begin_iso,
    'endTime': end_iso,
    'recordLocation': 0,
    'protocol': 'rtsp',
  }
  data = await http.post(inst, endpoints.PLAYBACK_PATH, body)
  segments = []
  for item in (data.get('list') or []):
    if not isinstance(item, dict):
      continue
    segments.append({
      'begin_time': item.get('beginTime', ''),
      'end_time': item.get('endTime', ''),
      'size': item.get('size', 0),
      'lock_type': item.get('lockType', 0),
    })
  return {
    'url': str(data.get('url') or ''),
    'uuid': str(data.get('uuid') or ''),
    'segments': segments,
  }


def _get_clip_local_slots() -> asyncio.Semaphore:
  """本进程在飞的视频转码上限（进程级，压住等待者数量）。"""
  global _clip_local_slots
  if _clip_local_slots is None:
    _clip_local_slots = asyncio.Semaphore(max(1, settings.SECURITY_CLIP_CONCURRENCY))
  return _clip_local_slots


def _get_clip_slots():
  """跨 worker 的转码槽位（Redis 信号量）；建失败返回 None（降级进程内限流）。"""
  global _clip_slots, _clip_redis, _clip_slot_key
  if _clip_slots is None:
    try:
      from core.scheduler.semaphore import DistributedSemaphore
      from config.redis_conn import redis_manager

      client = aioredis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        password=settings.REDIS_PASSWORD or None,
        db=settings.REDIS_DB,
        decode_responses=True,
        socket_timeout=5,
      )
      key = redis_manager.key('security:clip:slots')
      _clip_slots = DistributedSemaphore(
        client, key, max(1, settings.SECURITY_CLIP_CONCURRENCY),
      )
      _clip_redis, _clip_slot_key = client, key
    except Exception as e:
      logger.warning(f'安防视频槽位初始化失败，降级为进程内限流: {e}')
  return _clip_slots


async def _touch_clip_slot_ttl() -> None:
  if _clip_redis is None or not _clip_slot_key:
    return
  try:
    await _clip_redis.expire(_clip_slot_key, settings.SECURITY_CLIP_SLOT_TTL_SECONDS)
  except Exception as e:
    logger.warning(f'安防视频槽位租约续期失败（不影响本次配额）: {e}')


async def _acquire_clip_slot() -> str:
  """获取全局转码槽位，返回持有类型：'redis' / 'local'。

  先过本进程信号量，再抢 Redis 跨 worker 计数；Redis 不可用降级进程内限流；
  排队超时抛 SecurityError。调用方必须用 `_release_clip_slot(held)` 归还。
  """
  deadline = time.monotonic() + _CLIP_SLOT_WAIT
  local = _get_clip_local_slots()
  try:
    await asyncio.wait_for(local.acquire(), timeout=max(0.1, deadline - time.monotonic()))
  except asyncio.TimeoutError as e:
    raise SecurityError('视频转码排队超时（服务繁忙，请稍后重试）') from e
  try:
    slots = _get_clip_slots()
    if slots is None:
      return 'local'
    while time.monotonic() < deadline:
      try:
        if await slots.try_acquire():
          await _touch_clip_slot_ttl()
          return 'redis'
      except Exception as e:
        logger.warning(f'安防视频槽位获取异常，降级为进程内限流: {e}')
        return 'local'
      await asyncio.sleep(0.2)
    raise SecurityError('视频转码排队超时（服务繁忙，请稍后重试）')
  except BaseException:
    local.release()
    raise


async def _release_clip_slot(held: str) -> None:
  if held == 'redis':
    slots = _get_clip_slots()
    if slots is not None:
      try:
        await slots.release()
      except Exception as e:
        logger.warning(f'安防视频槽位释放失败: {e}')
  if held in ('redis', 'local'):
    _get_clip_local_slots().release()


def _kill_proc(proc) -> None:
  try:
    proc.kill()
  except ProcessLookupError:
    pass


async def _ffmpeg_clip(url: str, seconds: int) -> bytes:
  """ffmpeg 录 N 秒流 → H.264/AAC mp4 字节（源流 HEVC 必须转码）。

  超时/取消时 kill 子进程，防 ffmpeg 泄漏。
  """
  scheme = url.split(':', 1)[0].lower()
  with tempfile.TemporaryDirectory() as tmpdir:
    out = Path(tmpdir) / 'clip.mp4'
    args = [_FFMPEG, '-hide_banner', '-loglevel', 'error', '-y']
    if scheme == 'rtsp':
      args += ['-rtsp_transport', 'tcp']
    args += [
      '-i', url, '-t', str(seconds),
      '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p',
      '-c:a', 'aac', '-movflags', '+faststart', str(out),
    ]
    try:
      proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
      )
    except FileNotFoundError as e:
      raise SecurityError('后端未安装 ffmpeg，无法录制视频（请检查镜像依赖）') from e
    timeout = float(seconds) + _CLIP_TIMEOUT_EXTRA
    try:
      _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
      _kill_proc(proc)
      await proc.wait()
      raise SecurityError(f'录制超时（>{int(timeout)}s，流不可达或编码不适配）')
    except asyncio.CancelledError:
      _kill_proc(proc)
      await proc.wait()
      raise
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
      detail = err.decode('utf-8', 'ignore').strip()[-300:] or '未知错误'
      raise SecurityError(f'录制失败（ffmpeg）：{detail}')
    return out.read_bytes()


async def record_clip(inst, camera_id, camera_name: str, seconds: int) -> tuple[bytes, dict]:
  """实时预览流录 N 秒：rtsp 优先、hls 兜底，返回 (mp4 字节, artifacts 描述)。"""
  errors: list[str] = []
  for protocol in ('rtsp', 'hls'):
    try:
      url = await _resolve_preview(inst, camera_id, protocol)
    except SecurityError as e:
      errors.append(f'{protocol}: {e}')
      continue
    held = await _acquire_clip_slot()
    try:
      raw = await _ffmpeg_clip(url, seconds)
    except SecurityError as e:
      errors.append(f'{protocol}: {e}')
      continue
    finally:
      await _release_clip_slot(held)
    return raw, _publish(camera_name, raw, prefix='clip', ext='mp4')
  raise SecurityError('录制失败（已尝试 rtsp/hls）：' + '；'.join(errors))


async def fetch_clip(inst, camera_id, camera_name: str,
                     begin_iso: str, end_iso: str, seconds: int) -> tuple[bytes, dict]:
  """取回放流并录 seconds 秒（转 H.264 mp4），返回 (mp4 字节, artifacts 描述)。"""
  info = await playback_info(inst, camera_id, begin_iso, end_iso)
  if not info['segments']:
    raise SecurityError('该时间窗无录像')
  if not info['url']:
    raise SecurityError('回放接口未返回取流地址（监控点可能离线/未授权）')
  held = await _acquire_clip_slot()
  try:
    raw = await _ffmpeg_clip(info['url'], seconds)
  finally:
    await _release_clip_slot(held)
  return raw, _publish(camera_name, raw, prefix='clip', ext='mp4')
