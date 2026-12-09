"""运维管理体系整树 → 知识库分组。

每天（或手动）做三件事：新文件入库、时间变了且内容变了才覆盖、树上消失的删除。
同一 `fid` 的 `upload_time` / `update_time` 都没变则不下载。
"""

import asyncio
import hashlib
import logging
import re
import time
import uuid
from pathlib import Path

import httpx

from config.settings import settings

logger = logging.getLogger(__name__)

_CHUNK = 64 * 1024
_LOCK = asyncio.Lock()
_UNSAFE = re.compile(r'[\\/:*?"<>|\r\n]+')


def _stamp(value) -> str:
  if value is None or value == '':
    return ''
  return str(value)


def allowed_exts() -> set[str]:
  return {e.strip().lower() for e in settings.SUPPORTED_EXTENSIONS.split(',') if e.strip()}


def file_ext(topic: str, allowed: set[str] | None = None) -> str:
  """知识库能收的扩展名；收不了返回空串。"""
  ext = Path(str(topic or '')).suffix.lower().lstrip('.')
  if not ext:
    return ''
  return ext if ext in (allowed if allowed is not None else allowed_exts()) else ''


def disk_name(fid: str, topic: str, ext: str) -> str:
  """磁盘文件名带 fid，避免不同章节的同名制度互相覆盖，引用时仍能看到原标题。"""
  stem = Path(str(topic or '')).stem
  stem = _UNSAFE.sub('_', stem).strip(' ._')
  if len(stem) > 80:
    stem = stem[:80].rstrip(' ._')
  stem = stem or fid
  return f'{fid}_{stem}.{ext}'


def walk_dirs(root: dict) -> list[str]:
  """分类节点的路径，含下面没有文件的空章节。叶子文件不记成目录。

  路径算法与 `walk_files` 相同：父级标题用 ` / ` 串起来，并带上本章自己的标题。
  """
  from service.doc_update.fetch import _norm

  out: list[str] = []

  def walk(node: dict, trail: list[str]) -> None:
    if not isinstance(node, dict):
      return
    topic = _norm(str(node.get('topic') or ''))
    children = node.get('children') or []
    if str(node.get('type')) == '0' and not children:
      return
    here = trail + [topic] if topic else list(trail)
    if here:
      out.append(' / '.join(here))
    for child in children:
      walk(child, here)

  walk(root or {}, [])
  return out


def classify(remote: dict[str, dict], local: dict[str, dict]) -> dict[str, list[str]]:
  """按 fid 比对。返回 download / skip / delete 三组 fid（各自按 id 排序）。

  `remote` / `local` 的值至少要有 `upload_time`、`update_time`。
  本地没有这条 fid → 下载；两个时间都相同 → 跳过；任一时间不同 → 下载；
  本地有、树上没有 → 删除。
  """
  download: list[str] = []
  skip: list[str] = []
  for fid in sorted(remote):
    item = remote[fid]
    prev = local.get(fid)
    if prev is None:
      download.append(fid)
      continue
    same = (
      _stamp(prev.get('upload_time')) == _stamp(item.get('upload_time'))
      and _stamp(prev.get('update_time')) == _stamp(item.get('update_time'))
    )
    (skip if same else download).append(fid)
  delete = sorted(fid for fid in local if fid not in remote)
  return {'download': download, 'skip': skip, 'delete': delete}


def should_replace(old_sha: str, new_sha: str) -> bool:
  """有新哈希且和库里不同才覆盖。下载失败（空哈希）不覆盖。"""
  if not new_sha:
    return False
  return new_sha != (old_sha or '')


def _summary(counts: dict) -> str:
  """页面上只报这四项。失败和跳过的格式仍写在日志里。"""
  return (
    f"新增 {counts.get('added', 0)}，更新 {counts.get('updated', 0)}，"
    f"未变化 {counts.get('unchanged', 0)}，删除 {counts.get('deleted', 0)}"
  )


def group_dir() -> Path:
  from repository.vector_store.milvus_store import _safe_group_dir

  path = (Path(settings.UPLOAD_DIR) / _safe_group_dir(settings.KB_OPS_TREE_GROUP_ID)).resolve()
  path.mkdir(parents=True, exist_ok=True)
  return path


async def ensure_group() -> None:
  """幂等建只读分组，知识库页左侧才能看到它。"""
  from datetime import datetime

  from config.mongodb_conn import mongodb_manager

  now = datetime.now().isoformat()
  await mongodb_manager.db.knowledge_groups.update_one(
    {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'user_id': 'system'},
    {'$setOnInsert': {
      'group_id': settings.KB_OPS_TREE_GROUP_ID,
      'name': settings.KB_OPS_TREE_GROUP_NAME,
      'user_id': 'system',
      'created_at': now,
      'system': True,
    }},
    upsert=True,
  )


async def _set_dirs(paths: list[str]) -> None:
  """整份换掉章节路径。树上删掉的空目录下次同步不再出现。"""
  from config.mongodb_conn import mongodb_manager

  await mongodb_manager.db.knowledge_groups.update_one(
    {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'user_id': 'system'},
    {'$set': {'dirs': paths}},
  )


async def _set_status(status: str, message: str) -> None:
  from datetime import datetime

  from config.mongodb_conn import mongodb_manager

  payload: dict = {'sync_status': status, 'sync_message': message}
  if status == 'idle':
    payload['last_synced_at'] = datetime.now().isoformat(timespec='seconds')
  await mongodb_manager.db.knowledge_groups.update_one(
    {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'user_id': 'system'},
    {'$set': payload},
  )


async def download_to(fid: str, dest: Path) -> dict:
  """`minio/url` 换预签名地址后写入 dest。返回 `{sha256, size, error}`，失败不抛。"""
  from service.doc_update.fetch import extract_url
  from service.query.mgmt import http

  out = {'sha256': '', 'size': 0, 'error': ''}
  part = dest.with_name(dest.name + '.part')
  try:
    data = await http.request('GET', f'/file/v1/minio/url/{fid}')
    url = extract_url(data)
    if not url:
      out['error'] = '下载地址为空'
      return out
    digest = hashlib.sha256()
    total = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
      async with client.stream('GET', url) as resp:
        resp.raise_for_status()
        with part.open('wb') as handle:
          async for chunk in resp.aiter_bytes(_CHUNK):
            if not chunk:
              continue
            handle.write(chunk)
            digest.update(chunk)
            total += len(chunk)
    if total <= 0:
      part.unlink(missing_ok=True)
      out['error'] = '文件为空'
      return out
    part.replace(dest)
    out.update(sha256=digest.hexdigest(), size=total)
  except Exception as exc:  # noqa: BLE001  单文件失败不能拖垮整轮
    part.unlink(missing_ok=True)
    out['error'] = f'{type(exc).__name__}: {str(exc)[:200]}'
  return out


async def _load_local() -> dict[str, dict]:
  from config.mongodb_conn import mongodb_manager

  rows = await mongodb_manager.db.kb_files.find(
    {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'fid': {'$exists': True, '$ne': ''}},
  ).to_list(None)
  return {str(row['fid']): row for row in rows if row.get('fid')}


async def _upsert_file(doc: dict) -> None:
  from datetime import datetime

  from config.mongodb_conn import mongodb_manager
  from repository.vector_store import milvus_store as store

  doc = {
    **doc,
    'group_id': settings.KB_OPS_TREE_GROUP_ID,
    'uploaded_by': 'system',
    'uploaded_at': datetime.now(),
  }
  try:
    await mongodb_manager.db.kb_files.update_one(
      {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'source': doc['source']},
      {'$set': doc},
      upsert=True,
    )
  except Exception:
    logger.exception('[OpsTree] kb_files 写入失败，回滚向量 fid=%s', doc.get('fid'))
    try:
      vs = store.get_vector_store(settings.KB_OPS_TREE_GROUP_ID)
      escaped_source = store.VectorStoreManager._escape_expr_value(
        store.FileMetadataExtractor.normalize_path(doc['source']))
      escaped_group = store.VectorStoreManager._escape_expr_value(settings.KB_OPS_TREE_GROUP_ID)
      vs.client.delete(
        collection_name=vs.collection_name,
        filter=f'source == "{escaped_source}" && group_id == "{escaped_group}"',
      )
    except Exception:
      logger.exception('[OpsTree] 回滚向量失败 fid=%s', doc.get('fid'))
    raise


def _finish_late_ingest(task: asyncio.Task) -> None:
  """超时后仍在跑的入库线程结束时取走异常，避免未读取的 Future 报错。"""
  try:
    exc = task.exception()
  except asyncio.CancelledError:
    return
  if exc:
    logger.info('[OpsTree] 超时文件的入库线程已结束: %s', exc)


async def _ingest(path: Path) -> int:
  """解析并写入向量库。超过 KB_OPS_TREE_FILE_TIMEOUT 秒抛 TimeoutError，不写账本。"""
  from repository.ingestion.loader import ingest_deadline
  from service.rag.pipeline.rag_service import rag_service

  call = (
    rag_service.add_file, str(path), settings.KB_OPS_TREE_GROUP_ID, 'system',
  )
  timeout = int(settings.KB_OPS_TREE_FILE_TIMEOUT or 0)
  if timeout <= 0:
    return await asyncio.to_thread(*call)
  token = ingest_deadline.set(time.monotonic() + timeout)
  task = asyncio.create_task(asyncio.to_thread(*call))
  try:
    return await asyncio.wait_for(asyncio.shield(task), timeout)
  except TimeoutError:
    task.add_done_callback(_finish_late_ingest)
    raise
  finally:
    ingest_deadline.reset(token)


async def _remove(source: str) -> None:
  from config.mongodb_conn import mongodb_manager
  from service.rag.pipeline.rag_service import rag_service

  await asyncio.to_thread(rag_service.delete_file, source, settings.KB_OPS_TREE_GROUP_ID)
  await mongodb_manager.db.kb_files.delete_one(
    {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'source': source},
  )


def _remote_index(files: list[dict]) -> tuple[dict[str, dict], int]:
  allowed = allowed_exts()
  remote: dict[str, dict] = {}
  skipped = 0
  for item in files:
    fid = str(item.get('fid') or '')
    if not fid:
      continue
    ext = file_ext(item.get('topic') or '', allowed)
    if not ext:
      skipped += 1
      continue
    remote[fid] = {
      'fid': fid,
      'topic': item.get('topic') or fid,
      'rel_path': item.get('path') or '',
      'upload_time': _stamp(item.get('upload_time')),
      'update_time': _stamp(item.get('update_time')),
      'ext': ext,
    }
  return remote, skipped


async def perform_sync() -> dict:
  """跑一轮同步。已有一轮在进行时返回 `{running: True}`，不抛异常。"""
  if _LOCK.locked():
    return {'running': True}

  from service.channels.leader import LeaderLock
  from service.doc_update.fetch import load_tree, walk_files

  async with _LOCK:
    lock = LeaderLock('kb_ops_tree:sync', ttl=600)
    held = False
    redis_down = False
    try:
      held = bool(lock.try_acquire())
    except Exception as exc:
      logger.warning('[OpsTree] 同步锁获取失败，按单进程继续: %s', exc)
      redis_down = True
    if not held and not redis_down:
      return {'running': True}

    counts = {
      'added': 0, 'updated': 0, 'unchanged': 0,
      'deleted': 0, 'failed': 0, 'skipped_type': 0,
    }
    try:
      await ensure_group()
      await _set_status('running', '正在拉取目录')
      tree = await load_tree(settings.DOC_UPDATE_TREE_ID)
      await _set_dirs(walk_dirs(tree))
      remote, skipped = _remote_index(walk_files(tree))
      counts['skipped_type'] = skipped
      local = await _load_local()
      plan = classify(remote, local)
      counts['unchanged'] = len(plan['skip'])
      total = len(plan['download'])
      folder = group_dir()

      for index, fid in enumerate(plan['download'], 1):
        item = remote[fid]
        if held:
          try:
            lock.renew()
          except Exception:
            pass
        await _set_status('running', f'同步中 {index}/{total}：{item["topic"][:40]}')
        dest = (folder / disk_name(fid, item['topic'], item['ext'])).resolve()
        got = await download_to(fid, dest)
        if got['error']:
          counts['failed'] += 1
          logger.warning('[OpsTree] 下载失败 fid=%s: %s', fid, got['error'])
          continue
        prev = local.get(fid) or {}
        old_source = str(prev.get('source') or '')
        changed = should_replace(str(prev.get('sha256') or ''), got['sha256'])
        renamed = bool(old_source) and Path(old_source).resolve() != dest
        if not changed and not renamed:
          counts['unchanged'] += 1
          await _touch_times(prev, item, got['sha256'])
          continue
        if renamed:
          try:
            await _remove(old_source)
          except Exception:
            logger.exception('[OpsTree] 清理旧路径失败 fid=%s', fid)
        try:
          chunks = await _ingest(dest)
          await _upsert_file({
            'source': str(dest),
            'file_name': item['topic'],
            'size': got['size'],
            'chunks': chunks,
            'fid': fid,
            'rel_path': item['rel_path'],
            'upload_time': item['upload_time'],
            'update_time': item['update_time'],
            'sha256': got['sha256'],
          })
          counts['added' if not prev else 'updated'] += 1
        except TimeoutError:
          counts['failed'] += 1
          logger.warning('[OpsTree] 入库超时，跳过 fid=%s name=%s', fid, item['topic'][:40])
        except Exception:
          counts['failed'] += 1
          logger.exception('[OpsTree] 入库失败 fid=%s', fid)

      for fid in plan['delete']:
        source = str((local.get(fid) or {}).get('source') or '')
        if not source:
          continue
        if held:
          try:
            lock.renew()
          except Exception:
            pass
        try:
          await _remove(source)
          counts['deleted'] += 1
        except Exception:
          counts['failed'] += 1
          logger.exception('[OpsTree] 删除失败 fid=%s', fid)

      await _set_status('idle', _summary(counts))
      logger.info(
        '[OpsTree] %s，失败 %s，跳过不支持的格式 %s',
        _summary(counts), counts['failed'], counts['skipped_type'],
      )
      return counts
    except Exception:
      logger.exception('[OpsTree] 同步失败')
      try:
        await _set_status('failed', '同步失败，下次将重试')
      except Exception:
        logger.exception('[OpsTree] 写入失败状态也失败了')
      raise
    finally:
      if held:
        lock.release()


async def _touch_times(prev: dict, item: dict, sha: str) -> None:
  """时间变了但内容没变：只改账本上的时间，不重新解析。"""
  from config.mongodb_conn import mongodb_manager

  source = str(prev.get('source') or '')
  if not source:
    return
  await mongodb_manager.db.kb_files.update_one(
    {'group_id': settings.KB_OPS_TREE_GROUP_ID, 'source': source},
    {'$set': {
      'upload_time': item['upload_time'],
      'update_time': item['update_time'],
      'sha256': sha or prev.get('sha256') or '',
      'rel_path': item['rel_path'],
      'file_name': item['topic'],
    }},
  )


def start_background() -> bool:
  """页面上的「立即同步」。已有任务在跑则返回 False。"""
  if _LOCK.locked():
    return False
  asyncio.create_task(_guarded())
  return True


async def _guarded() -> None:
  try:
    await perform_sync()
  except Exception:
    logger.exception('[OpsTree] 后台同步失败')


async def run_kb_ops_tree_task(task) -> None:
  """定时任务入口。不抛异常，结果写运行记录。"""
  from models.scheduled_task import RunStatus
  from service.scheduled_task import repository as repo

  run_id = uuid.uuid4().hex
  thread_id = f'rz-agent-sched-{task.task_id}-{run_id}'
  run = await repo.create_run(
    task.task_id, run_id=run_id, thread_id=thread_id, preset_key=task.template_id,
  )
  started = time.time()
  error, final_text = '', ''
  try:
    result = await perform_sync()
    if result.get('running'):
      final_text = '已有同步在进行，本次跳过'
    else:
      final_text = _summary(result)
  except Exception as exc:
    logger.exception('运维管理体系同步失败 task_id=%s', task.task_id)
    error = f'{type(exc).__name__}: {str(exc)[:400]}'

  status = RunStatus.FAILED if error else RunStatus.SUCCESS
  await repo.finish_run(
    run.run_id, status=status, final_reply=final_text, error=error,
    duration_ms=int((time.time() - started) * 1000), thread_id=thread_id,
  )
  title = f"定时任务「{task.name}」执行{'成功' if status == RunStatus.SUCCESS else '失败'}"
  try:
    await repo.create_notification(
      user_id=task.created_by, task_id=task.task_id, task_name=task.name,
      run_id=run.run_id, status=status.value, title=title,
      body=(final_text or error).strip()[:80],
    )
  except Exception:
    logger.exception('[OpsTree] 写通知失败')
