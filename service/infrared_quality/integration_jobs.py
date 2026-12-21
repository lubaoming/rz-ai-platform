"""对外集成接口：红外图片质量检测的异步任务（上传图片 → 后台判定 → 轮询）。

与平台页面检测共用同一把单飞租约（`state.acquire`）与同一套推理/判定口径
（`predict` / `verdict`），避免并发打爆上游 Gradio；任务状态全量落 Mongo
（集合 `integration_infrared_jobs`）。服务重启后未完成任务自动续跑
（`resume_pending` → `run_job` 幂等跳过已出结果的下标、不重复计数）；推理期间
每 2s 续 `updated_at` 心跳，读侧只在进程消失且心跳过期后兜底收敛为 failed。
原图只作推理输入，任务结束即删（不保留、不提供下载）。
"""

import asyncio
import logging
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from config.mongodb_conn import mongodb_manager
from config.settings import settings
from service.infrared_quality import predict, state, verdict

logger = logging.getLogger(__name__)

COLLECTION = 'integration_infrared_jobs'

COUNT_KEYS = (verdict.PASS, verdict.REVIEW, verdict.BAD, verdict.FAILED)
EMPTY_COUNTS = {k: 0 for k in COUNT_KEYS}

_EXT_RE = re.compile(r'(\.[A-Za-z0-9]{1,8})$')
_TASKS: set[asyncio.Task] = set()
_MISSING_INFO = {'label': '', 'score': None, 'error': '原图已丢失'}


def _now() -> datetime:
  return datetime.now(timezone.utc)


def _aware(dt) -> datetime | None:
  if not isinstance(dt, datetime):
    return None
  return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt) -> str | None:
  aware = _aware(dt)
  return aware.isoformat() if aware else None


def _jobs():
  return mongodb_manager.db[COLLECTION]


def job_dir(job_id: str) -> Path:
  return Path(settings.INFRARED_QUALITY_IMAGE_DIR) / 'integrations' / job_id


def safe_ext(filename: str) -> str:
  """只保留形如 `.jpg` 的短扩展名；其余一律丢弃（文件名由服务端按序号生成）。"""
  m = _EXT_RE.search(filename or '')
  return m.group(1) if m else ''


def new_job_id() -> str:
  return uuid.uuid4().hex


def result_entry(index: int, filename: str, info: dict | None) -> dict:
  """单张图的判定结果：`verdict.classify` fail-closed，置信度保留原始概率串。"""
  info = info or {}
  label = str(info.get('label') or '').strip()
  error = str(info.get('error') or '').strip()
  judged, note = verdict.classify(label, error)
  return {
    'index': index,
    'filename': filename,
    'verdict': judged,
    'confidence': str(info.get('score') or ''),
    'label': label,
    'note': note,
  }


def _doc_to_public(doc: dict) -> dict:
  return {
    'job_id': doc.get('_id', ''),
    'status': doc.get('status', ''),
    'file_count': int(doc.get('file_count') or 0),
    'done_count': int(doc.get('done_count') or 0),
    'counts': {k: int((doc.get('counts') or {}).get(k) or 0) for k in COUNT_KEYS},
    'results': list(doc.get('results') or []),
    'error': doc.get('error') or '',
    'error_code': doc.get('error_code') or '',
    'created_at': _iso(doc.get('created_at')),
    'finished_at': _iso(doc.get('finished_at')),
  }


def public_job(doc: dict) -> dict:
  return _doc_to_public(doc)


async def create_job(job_id: str, files: list[tuple[str, str]]) -> None:
  """建档：`files` = `[(原始文件名, 落盘路径)]`，顺序即上传顺序。"""
  now = _now()
  await _jobs().insert_one({
    '_id': job_id,
    'status': 'queued',
    'file_count': len(files),
    'done_count': 0,
    'counts': dict(EMPTY_COUNTS),
    'results': [],
    'error': '',
    'error_code': '',
    'files': [{'filename': name, 'stored': path} for name, path in files],
    'job_dir': str(job_dir(job_id)),
    'created_at': now,
    'updated_at': now,
    'finished_at': None,
  })


async def _update(job_id: str, **fields) -> None:
  fields['updated_at'] = _now()
  await _jobs().update_one({'_id': job_id}, {'$set': fields})


async def _finish(job_id: str, status: str, error: str = '', error_code: str = '') -> None:
  now = _now()
  await _jobs().update_one({'_id': job_id}, {'$set': {
    'status': status, 'error': error, 'error_code': error_code,
    'updated_at': now, 'finished_at': now,
  }})


async def _append_results(job_id: str, entries: list[dict], done_count: int) -> None:
  inc: dict[str, int] = {}
  for e in entries:
    key = e.get('verdict', '')
    if key in EMPTY_COUNTS:
      inc[f'counts.{key}'] = inc.get(f'counts.{key}', 0) + 1
  update: dict = {
    '$set': {'done_count': done_count, 'updated_at': _now()},
  }
  if entries:
    update['$push'] = {'results': {'$each': entries}}
  if inc:
    update['$inc'] = inc
  await _jobs().update_one({'_id': job_id}, update)


async def get_job(job_id: str) -> dict | None:
  """读任务（含读侧兜底：进行中且心跳超时 → 收敛为 failed 并回写）。"""
  doc = await _jobs().find_one({'_id': job_id})
  if not doc:
    return None
  if doc.get('status') in ('queued', 'running'):
    updated = _aware(doc.get('updated_at') or doc.get('created_at'))
    stale = settings.INTEGRATION_API_INFRARED_STALE_SECONDS
    if updated and (_now() - updated).total_seconds() > stale:
      await _finish(job_id, 'failed', '任务已中断（服务重启）', 'internal')
      doc = await _jobs().find_one({'_id': job_id}) or doc
  return doc


def schedule(job_id: str) -> None:
  """后台跑任务；保留任务引用防被 GC，结束自动移除。"""
  task = asyncio.create_task(run_job(job_id))
  _TASKS.add(task)
  task.add_done_callback(_TASKS.discard)


def pending_indices(results, total: int) -> list[int]:
  """按上传顺序返回还没有结果的下标（续跑用）。

  容错：非 dict、非 int（含 bool）、越界、重复的 `index` 一律忽略。
  """
  done: set[int] = set()
  for item in results or []:
    if not isinstance(item, dict):
      continue
    idx = item.get('index')
    if isinstance(idx, bool) or not isinstance(idx, int):
      continue
    if 0 <= idx < total:
      done.add(idx)
  return [i for i in range(total) if i not in done]


async def resume_pending() -> int:
  """启动时续跑未完成任务（queued/running）。

  先统一推 `updated_at`（防启动瞬间被读侧判 stale），再逐个调度。
  """
  docs = await _jobs().find(
    {'status': {'$in': ['queued', 'running']}}, {'_id': 1}).to_list(None)
  ids = [d['_id'] for d in docs if d.get('_id')]
  if not ids:
    return 0
  try:
    await _jobs().update_many({'_id': {'$in': ids}},
                              {'$set': {'updated_at': _now()}})
  except Exception as exc:  # noqa: BLE001
    logger.warning('集成红外任务续跑推心跳失败: %s', exc)
  for job_id in ids:
    schedule(job_id)
  return len(ids)


async def shutdown(timeout: float = 5.0) -> None:
  """优雅关闭：取消在跑任务（`run_job` 取消时保留原图，下次启动续跑）。"""
  tasks = [t for t in _TASKS if not t.done()]
  if not tasks:
    return
  for task in tasks:
    task.cancel()
  await asyncio.wait(tasks, timeout=timeout)


async def _heartbeat_loop(job_id: str) -> None:
  """推理期间每 2s 续 `updated_at`，防读侧按 STALE_SECONDS 误判中断。"""
  while True:
    await asyncio.sleep(2.0)
    try:
      await _update(job_id, updated_at=_now())
    except asyncio.CancelledError:
      raise
    except Exception as exc:  # noqa: BLE001
      logger.warning('集成红外任务 %s 心跳失败: %s', job_id, exc)


async def _wait_lease(job_id: str):
  """等单飞租约：拿不到保持在 queued 轮询重试，期间续心跳，超时返回 None。"""
  timeout = settings.INTEGRATION_API_INFRARED_QUEUE_TIMEOUT
  deadline = time.monotonic() + max(0, timeout)
  while True:
    lease = state.acquire('integration', '')
    if lease is not None:
      return lease
    if time.monotonic() >= deadline:
      return None
    await _update(job_id, updated_at=_now())
    await asyncio.sleep(2.0)


def _batch_failed_info(exc: Exception) -> dict:
  return {'label': '', 'score': None,
          'error': f'{type(exc).__name__}: {str(exc)[:100]}'}


def _exists(path: str) -> bool:
  return bool(path) and Path(path).exists()


async def run_job(job_id: str) -> None:
  """后台执行（幂等、可续跑）：等租约 → 预检 → 分批推理/落结果 → 释放租约。

  - 已出结果的下标跳过（重启续跑不重复计数）；原图丢失直接记检测失败、不送推理。
  - 拿到租约后重读文档，见终态即退（不被重复调度覆盖）。
  - 取消（优雅关闭）保留原图供重启续跑；正常结束删临时目录。
  """
  doc = await _jobs().find_one({'_id': job_id})
  if not doc or doc.get('status') in ('succeeded', 'failed'):
    return
  files = list(doc.get('files') or [])
  stored_paths = [f.get('stored', '') for f in files]
  filenames = [f.get('filename', '') for f in files]
  work_dir = Path(doc.get('job_dir') or job_dir(job_id))
  total = len(files)

  lease = None
  heartbeat: asyncio.Task | None = None
  keep_files = False
  try:
    lease = await _wait_lease(job_id)
    if lease is None:
      fresh = await _jobs().find_one({'_id': job_id})
      if not fresh or fresh.get('status') in ('succeeded', 'failed'):
        return
      await _finish(job_id, 'failed',
                    '排队超时：检测服务繁忙，请稍后重试', 'conflict')
      return

    fresh = await _jobs().find_one({'_id': job_id})
    if not fresh or fresh.get('status') in ('succeeded', 'failed'):
      return
    pending = pending_indices(fresh.get('results'), total)
    if not pending:
      await _finish(job_id, 'succeeded')
      return
    await _update(job_id, status='running')
    heartbeat = asyncio.create_task(_heartbeat_loop(job_id))

    client = predict.client()
    try:
      await client.preflight()
    except Exception as exc:  # noqa: BLE001
      await _finish(job_id, 'failed', f'检测服务不可用：{exc}',
                    'upstream_unavailable')
      return

    batch_size = int(settings.INFRARED_QUALITY_BATCH or 0)
    done = total - len(pending)
    consecutive_failures = 0
    pos = 0
    for chunk in predict.chunks(pending, batch_size):
      pos += len(chunk)
      valid = [i for i in chunk if _exists(stored_paths[i])]
      missing = set(chunk) - set(valid)
      try:
        info_by_path = (await client.predict_batch(
          [stored_paths[i] for i in valid]) if valid else {})
      except Exception as exc:  # noqa: BLE001
        consecutive_failures += 1
        logger.warning('集成红外任务 %s 一批推理失败（连续 %s 次）: %s',
                       job_id, consecutive_failures, exc)
        fail_info = _batch_failed_info(exc)
        entries = [
          result_entry(i, filenames[i], _MISSING_INFO if i in missing else fail_info)
          for i in chunk
        ]
        done += len(entries)
        await _append_results(job_id, entries, done)
        if consecutive_failures >= 3:
          rest = pending[pos:]
          if rest:
            rest_info = {'label': '', 'score': None,
                         'error': '检测服务连续 3 批推理失败'}
            rest_entries = [
              result_entry(i, filenames[i],
                           rest_info if _exists(stored_paths[i]) else _MISSING_INFO)
              for i in rest
            ]
            await _append_results(job_id, rest_entries, total)
          await _finish(job_id, 'failed',
                        '检测服务连续 3 批推理失败，剩余图片已标记为检测失败',
                        'upstream_unavailable')
          return
        continue
      consecutive_failures = 0
      entries = []
      for i in chunk:
        if i in missing:
          info = _MISSING_INFO
        else:
          info = info_by_path.get(stored_paths[i]) or {
            'label': '', 'score': None, 'error': '结果缺失'}
        entries.append(result_entry(i, filenames[i], info))
      done += len(entries)
      await _append_results(job_id, entries, done)
      lease.update(done, total)
    await _finish(job_id, 'succeeded')
  except asyncio.CancelledError:
    keep_files = True
    logger.info('集成红外任务 %s 被取消（保留原图，重启后续跑）', job_id)
    raise
  except Exception as exc:  # noqa: BLE001
    logger.exception('集成红外任务 %s 意外异常', job_id)
    try:
      await _finish(job_id, 'failed', f'服务内部错误：{type(exc).__name__}',
                    'internal')
    except Exception:  # noqa: BLE001
      logger.warning('集成红外任务 %s 失败状态写库失败', job_id)
  finally:
    if heartbeat is not None and not heartbeat.done():
      heartbeat.cancel()
    if lease is not None:
      try:
        lease.release()
      except Exception:  # noqa: BLE001
        pass
    if not keep_files:
      shutil.rmtree(work_dir, ignore_errors=True)
