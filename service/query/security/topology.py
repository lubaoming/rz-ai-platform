"""安防固定空间关系台账（区域树 / 监控点 / 门禁点 / 门禁设备）落 Mongo。

安防每园区是一套独立的海康平台：`regionIndexCode` / `cameraIndexCode` / 门禁 `indexCode`
只在单园区内唯一，与 DCIM 空间树 `space_guid`、mgmt 巡检点位不是一套 ID/名称，故单独落库，
且 `instance` 必须是主键维度。

- 一园区 × 一类型 = 一条**快照文档**：`_id = f"{instance}:{kind}"`，
  `kind ∈ regions / cameras / doors / acs_devices`；文档带 `synced_at` / `sync_id` /
  `count` / `items`（上游原始记录 + 派生字段：区域 `parent_code` / `path` / `path_codes`，
  监控点 `region_code`）。
- **整文档原子替换**：一次成功全量拉取 = 原子替换，拉一半失败天然保持旧快照；
  异常缩水（旧快照非空而新拉 0 条或骤降超阈值）默认不覆盖，`--force` / `force=True` 强制。
- **上游更新**：按稳定 code 对比旧快照只用于统计与日志（`added/removed/renamed/moved`）；
  改名/移动 code 不变 → 旧名失效、新名生效；删除即从快照消失；同 code 再现即恢复。
  两次同步之间新加的实体由读侧「台账 0 命中回退实时扫描」兜住。
- **多园区**：配置实例名是稳定命名空间（改配置里的园区名 = 新命名空间，旧文档留作历史，
  不自动删）；同步逐实例逐 kind 异常隔离；多 worker 用 `LeaderLock('security:topology:sync')`
  选主，只有一个 worker 拉，读侧所有进程读同一份 Mongo。
- **变更日志**：`security_topology_syncs` 每次同步一条，便于排查「上游改了没有」。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from config.settings import settings
from service.query.security import config, endpoints, http
from service.query.security.client import _norm, _pick, _rec_id, _rec_name, _records
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

KINDS: tuple[str, ...] = ('regions', 'cameras', 'doors', 'acs_devices')

_KIND_SPEC: dict[str, dict] = {
  'regions': {
    'capability': 'security.query_regions',
    'label': '区域',
    'extra_body': {'resourceType': 'region'},
  },
  'cameras': {'capability': 'security.query_cameras', 'label': '监控点'},
  'doors': {'capability': 'security.query_doors', 'label': '门禁点'},
  'acs_devices': {'capability': 'security.query_acs_devices', 'label': '门禁设备'},
}

_SYNC_PAGE_SIZE = 1000
_SYNC_MAX_PAGES = 100
_COLLECTION = 'security_topology'
_SYNC_COLLECTION = 'security_topology_syncs'
_TOTAL_KEYS = ('total', 'totalCount', 'pageCounts', 'count')

# 能力接口路径 → 台账 kind（_resolve_one 按路径查台账，无需调用方额外传 kind）
_PATH_KINDS: dict[str, str] = {
  endpoints.ENDPOINTS[spec['capability']].path: kind
  for kind, spec in _KIND_SPEC.items()
}


def _now_iso() -> str:
  return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _inst_name(inst_or_name) -> str:
  return inst_or_name if isinstance(inst_or_name, str) else str(inst_or_name.name)


def _code(rec: dict) -> str:
  value = _rec_id(rec)
  return '' if value is None else str(value)


def _snapshot_id(instance: str, kind: str) -> str:
  return f'{instance}:{kind}'


# ---- 规范化与派生字段 -------------------------------------------------------

def _fill_region_paths(items: list[dict]) -> None:
  """给区域条目补 `parent_code` / `path`（根→自身名称链）/ `path_codes`（带环保护）。"""
  by_code: dict[str, dict] = {}
  for item in items:
    code = _code(item)
    if code:
      by_code[code] = item
  for item in items:
    parent = _pick(item, ('parentIndexCode', 'parent_code'))
    item['parent_code'] = '' if parent is None else str(parent)
  for item in items:
    names: list[str] = []
    codes: list[str] = []
    seen: set[str] = set()
    cur: dict | None = item
    while cur is not None:
      code = _code(cur)
      if code in seen:
        break
      seen.add(code)
      names.append(_rec_name(cur))
      codes.append(code)
      parent_code = str(cur.get('parent_code') or '')
      if not parent_code or parent_code in seen:
        break
      cur = by_code.get(parent_code)
    names.reverse()
    codes.reverse()
    item['path'] = names
    item['path_codes'] = codes


def normalize_items(kind: str, records: list[dict]) -> list[dict]:
  """拷贝上游记录并算好读侧派生字段（不改入参）。"""
  items = [dict(r) for r in records if isinstance(r, dict)]
  if kind == 'regions':
    _fill_region_paths(items)
  elif kind == 'cameras':
    for item in items:
      region = _pick(item, ('regionIndexCode', 'region_code'))
      item['region_code'] = '' if region is None else str(region)
  return items


def _move_key(kind: str, item: dict) -> str:
  if kind == 'regions':
    return str(item.get('parent_code') or '')
  if kind == 'cameras':
    value = item.get('region_code')
    if value in (None, ''):
      value = _pick(item, ('regionIndexCode',))
    return '' if value is None else str(value)
  return ''


def diff_items(kind: str, old_items: list[dict], new_items: list[dict]) -> dict:
  """按稳定 code 对比旧/新快照，仅用于统计与日志（结果即新快照）。"""
  old_by = {_code(r): r for r in old_items if _code(r)}
  new_by = {_code(r): r for r in new_items if _code(r)}
  added = removed = renamed = moved = 0
  for code, rec in new_by.items():
    old = old_by.get(code)
    if old is None:
      added += 1
      continue
    if _rec_name(old) != _rec_name(rec):
      renamed += 1
    if _move_key(kind, old) != _move_key(kind, rec):
      moved += 1
  for code in old_by:
    if code not in new_by:
      removed += 1
  return {'added': added, 'removed': removed, 'renamed': renamed, 'moved': moved}


def should_guard_drop(
  old_count: int, new_count: int, ratio: float | None = None,
) -> bool:
  """异常缩水保护：旧快照非空而新拉 0 条或骤降超阈值 → 判为上游异常，不覆盖旧快照。"""
  if old_count <= 0:
    return False
  if new_count <= 0:
    return True
  threshold = settings.SECURITY_TOPOLOGY_DROP_GUARD_RATIO if ratio is None else ratio
  try:
    threshold = float(threshold)
  except (TypeError, ValueError):
    threshold = 0.5
  if threshold <= 0:
    return False
  return (old_count - new_count) / old_count > threshold


def _explicit_total(data) -> int | None:
  """只取响应里**显式**的总数（缺失返回 None，不用 len 兜底，完整性校验才分得清）。"""
  if not isinstance(data, dict):
    return None
  for key in _TOTAL_KEYS:
    value = data.get(key)
    if value is None:
      continue
    try:
      return int(value)
    except (TypeError, ValueError):
      continue
  return None


# ---- 全量拉取 ---------------------------------------------------------------

async def fetch_all(inst, kind: str) -> list[dict]:
  """按页全量拉取某 kind 的上游记录；触页数上限或 total 对不上都算失败（不静默截断）。"""
  spec = _KIND_SPEC[kind]
  ep = endpoints.ENDPOINTS[spec['capability']]
  extra_body = spec.get('extra_body') or {}
  collected: list[dict] = []
  total: int | None = None
  for page in range(1, _SYNC_MAX_PAGES + 1):
    body: dict = {'pageNo': page, 'pageSize': _SYNC_PAGE_SIZE}
    body.update(extra_body)
    data = await http.post(inst, ep.path, body)
    recs = _records(data, ep.records_key)
    if not recs:
      break
    collected.extend(recs)
    if total is None:
      total = _explicit_total(data)
    if len(recs) < _SYNC_PAGE_SIZE:
      break
    if total is not None and len(collected) >= total:
      break
  else:
    logger.warning(
      'security 拓扑同步 %s/%s 触达页数上限 %d 页', inst.name, kind, _SYNC_MAX_PAGES,
    )
    raise SecurityError(f'拉取不完整：触达页数上限 {_SYNC_MAX_PAGES} 页')
  if total is not None and len(collected) < total:
    raise SecurityError(f'拉取不完整：total={total}，实拉 {len(collected)} 条')
  return collected


# ---- Mongo 读写 -------------------------------------------------------------

def _collections():
  from config.mongodb_conn import mongodb_manager

  db = mongodb_manager.db
  return db[_COLLECTION], db[_SYNC_COLLECTION]


def _resolve_collections(collection=None, log_collection=None):
  """测试可只注入集合对象，避免触碰真实 Mongo。"""
  if collection is not None and log_collection is not None:
    return collection, log_collection
  coll, log_coll = _collections()
  return (
    collection if collection is not None else coll,
    log_collection if log_collection is not None else log_coll,
  )


async def get_snapshot(inst_or_name, kind: str, *, collection=None) -> dict | None:
  """读某园区某 kind 的快照文档；不存在或读库异常返回 None（读侧退回实时扫描）。"""
  name = _inst_name(inst_or_name)
  try:
    if collection is None:
      from config.mongodb_conn import mongodb_manager

      if mongodb_manager._db is None:
        return None
      collection = mongodb_manager._db[_COLLECTION]
    return await collection.find_one({'_id': _snapshot_id(name, kind)})
  except Exception as e:
    logger.warning('security 台账读取失败 %s/%s: %s', name, kind, e)
    return None


async def _write_log(log_coll, record: dict) -> None:
  try:
    await log_coll.insert_one(dict(record))
  except Exception as e:
    logger.warning(
      'security 同步日志写入失败 %s/%s: %s',
      record.get('instance'), record.get('kind'), e,
    )


async def sync_kind(
  inst, kind: str, *, force: bool = False,
  collection=None, log_collection=None, fetch=None,
) -> dict:
  """同步某园区某 kind 的全量快照；任何失败都不外抛（记日志 + 返回记录）。"""
  name = _inst_name(inst)
  started = datetime.now(timezone.utc)
  sync_id = uuid.uuid4().hex[:12]
  record: dict = {
    'sync_id': sync_id,
    'instance': name,
    'kind': kind,
    'started_at': started.isoformat(timespec='seconds'),
    'ok': False,
    'duration_ms': 0,
    'counts': {'old': 0, 'new': 0},
    'changes': {'added': 0, 'removed': 0, 'renamed': 0, 'moved': 0},
    'error': None,
  }
  coll = log_coll = None
  try:
    coll, log_coll = _resolve_collections(collection, log_collection)
    old_doc = await get_snapshot(name, kind, collection=coll)
    old_items = list(old_doc.get('items') or []) if isinstance(old_doc, dict) else []
    record['counts']['old'] = len(old_items)
    fetch_fn = fetch or fetch_all
    raw_items = await fetch_fn(inst, kind)
    new_items = normalize_items(kind, raw_items)
    record['counts']['new'] = len(new_items)
    record['changes'] = diff_items(kind, old_items, new_items)
    if not force and should_guard_drop(len(old_items), len(new_items)):
      record['skipped'] = True
      record['error'] = (
        f'缩水保护：旧快照 {len(old_items)} 条，本次仅拉到 {len(new_items)} 条，'
        '未覆盖（确认上游无误可用 --force 强制覆盖）'
      )
      logger.warning('security 拓扑同步跳过 %s/%s：%s', name, kind, record['error'])
    else:
      doc = {
        '_id': _snapshot_id(name, kind),
        'instance': name,
        'kind': kind,
        'synced_at': _now_iso(),
        'sync_id': sync_id,
        'count': len(new_items),
        'items': new_items,
      }
      await coll.replace_one({'_id': doc['_id']}, doc, upsert=True)
      record['ok'] = True
      logger.info(
        'security 拓扑同步 %s/%s：%d → %d 条，变化 %s',
        name, kind, len(old_items), len(new_items), record['changes'],
      )
  except Exception as e:
    record['ok'] = False
    record['error'] = f'{type(e).__name__}: {str(e)[:300]}'
    logger.warning('security 拓扑同步失败 %s/%s: %s', name, kind, record['error'])
  finally:
    record['duration_ms'] = int(
      (datetime.now(timezone.utc) - started).total_seconds() * 1000,
    )
    if log_coll is not None:
      await _write_log(log_coll, record)
  return record


async def sync_instance(
  inst, *, force: bool = False, collection=None, log_collection=None, fetch=None,
) -> list[dict]:
  """同步单个园区的全部 kind（逐 kind 异常隔离）。"""
  out: list[dict] = []
  for kind in KINDS:
    out.append(await sync_kind(
      inst, kind, force=force, collection=collection,
      log_collection=log_collection, fetch=fetch,
    ))
  return out


def _parse_iso(value) -> datetime | None:
  if not isinstance(value, str) or not value:
    return None
  try:
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
  except ValueError:
    return None
  if dt.tzinfo is None:
    dt = dt.replace(tzinfo=timezone.utc)
  return dt


def is_stale(
  doc: dict | None, *, now: datetime | None = None, interval: int | None = None,
) -> bool:
  """快照是否已过期（无快照 / 时间不可解析 / 超过同步间隔）。"""
  if not isinstance(doc, dict) or not doc:
    return True
  synced = _parse_iso(doc.get('synced_at'))
  if synced is None:
    return True
  if interval is None:
    interval = settings.SECURITY_TOPOLOGY_SYNC_INTERVAL_SECONDS
  try:
    interval = int(interval)
  except (TypeError, ValueError):
    interval = 3600
  if interval <= 0:
    return False
  ref = now or datetime.now(timezone.utc)
  if ref.tzinfo is None:
    ref = ref.replace(tzinfo=timezone.utc)
  return (ref - synced).total_seconds() >= interval


async def sync_due(
  *, force: bool = False, now: datetime | None = None,
  collection=None, log_collection=None, fetch=None,
) -> list[dict]:
  """按 `config.instances()` 逐园区逐 kind：过期（或 force）才同步。"""
  try:
    insts = config.instances()
  except config.SecurityConfigError as e:
    logger.warning('security 拓扑同步跳过：%s', e)
    return []
  records: list[dict] = []
  for inst in insts:
    for kind in KINDS:
      if not force:
        doc = await get_snapshot(inst, kind, collection=collection)
        if not is_stale(doc, now=now):
          continue
      try:
        rec = await sync_kind(
          inst, kind, force=force, collection=collection,
          log_collection=log_collection, fetch=fetch,
        )
      except Exception as e:      # noqa: BLE001 — 单园区/单 kind 不拖累其余
        logger.warning('security 拓扑同步 %s/%s 异常: %s', inst.name, kind, e)
        continue
      records.append(rec)
  return records


# ---- 后台循环（多 worker 选主） ---------------------------------------------

_TASK: asyncio.Task | None = None


async def _loop() -> None:
  from service.channels.leader import LeaderLock

  interval = max(60, int(settings.SECURITY_TOPOLOGY_SYNC_INTERVAL_SECONDS or 3600))
  lock = LeaderLock('security:topology:sync', ttl=max(300, min(interval, 3600)))
  delay = min(interval, 60)
  while True:
    leader = False
    try:
      leader = lock.is_leader() or lock.try_acquire()
      if leader:
        lock.renew()
    except Exception as e:
      logger.warning('security 拓扑同步选主失败: %s', e)
    if leader:
      try:
        records = await sync_due()
        if records:
          ok = sum(1 for r in records if r.get('ok'))
          logger.info('security 拓扑同步一轮完成：%d/%d 成功', ok, len(records))
      except Exception as e:
        logger.warning('security 拓扑同步一轮失败: %s', e)
    await asyncio.sleep(delay)


async def start_background() -> None:
  global _TASK
  if _TASK is not None and not _TASK.done():
    return
  _TASK = asyncio.create_task(_loop())


async def stop_background() -> None:
  global _TASK
  if _TASK is None:
    return
  _TASK.cancel()
  try:
    await _TASK
  except asyncio.CancelledError:
    pass
  except Exception:
    pass
  _TASK = None


# ---- 读侧：解析 / 列表查询 / 子树展开 --------------------------------------

def ledger_kind_for_path(path: str) -> str | None:
  return _PATH_KINDS.get(path or '')


async def resolve_from_ledger(
  inst, kind: str, name: str, label: str, *, collection=None,
) -> dict | None:
  """台账解析名称 → 唯一对象；无快照或 0 命中返回 None（调用方回退实时扫描）。

  多候选沿用 client「不猜」语义：报错并列候选（≤10 个）让模型/用户细化。
  """
  doc = await get_snapshot(inst, kind, collection=collection)
  if not isinstance(doc, dict):
    return None
  items = [r for r in (doc.get('items') or []) if isinstance(r, dict)]
  if not items:
    return None
  target = _norm(name)
  exact = [r for r in items if _norm(_rec_name(r)) == target]
  if len(exact) == 1:
    return exact[0]
  partial: list[dict] = []
  if target:
    for rec in items:
      cand = _norm(_rec_name(rec))
      if cand and (cand in target or target in cand):
        partial.append(rec)
  if not exact and len(partial) == 1:
    return partial[0]
  if not exact and not partial:
    return None
  candidates = exact if exact else partial
  names = '、'.join(_rec_name(r) or _code(r) or '?' for r in candidates[:10])
  logger.warning(
    'security %s「%s」匹配到多个候选（园区 %s）：%s', label, name, inst.name, names,
  )
  raise SecurityError(
    f'{label}「{name}」匹配到多个候选，请写更精确的名称（园区 {inst.name}）：{names}'
  )


def filter_items(
  kind: str, items: list[dict], *, keyword: str = '', region_codes=None,
) -> list[dict]:
  out = [r for r in items if isinstance(r, dict)]
  kw = _norm(keyword)
  if kw:
    out = [r for r in out if kw in _norm(_rec_name(r))]
  if region_codes is not None:
    codes = {str(c) for c in region_codes if c not in (None, '')}
    out = [
      r for r in out
      if str(r.get('region_code') or _pick(r, ('regionIndexCode',)) or '') in codes
    ]
  return out


def paginate(
  items: list[dict], page_no: int, page_size: int, inst, extra: dict | None = None,
) -> dict:
  """与 client._list_result 同形的本地分页结果（records 为副本，改它不影响快照）。"""
  total = len(items)
  start = (page_no - 1) * page_size
  page = [dict(r) for r in items[start:start + page_size]]
  out = {
    'records': page,
    'total': total,
    'total_page': (total + page_size - 1) // page_size if page_size else 1,
    'page_no': page_no,
    'page_size': page_size,
    'instance': _inst_name(inst),
  }
  if extra:
    out.update(extra)
  return out


async def query_ledger(
  inst, kind: str, *, keyword: str = '', page_no: int = 1, page_size: int = 20,
  region_codes=None, extra: dict | None = None, collection=None,
) -> dict | None:
  """有快照时本地过滤 + 分页；无快照返回 None（调用方回退实时 API）。"""
  doc = await get_snapshot(inst, kind, collection=collection)
  if not isinstance(doc, dict):
    return None
  items = filter_items(
    kind, list(doc.get('items') or []), keyword=keyword, region_codes=region_codes,
  )
  return paginate(items, page_no, page_size, inst, extra)


def subtree_codes(region_items: list[dict], region_code) -> set[str]:
  """区域子树 code 展开（`path_codes` 含目标 code 的即为其后代）。"""
  target = str(region_code or '')
  out: set[str] = set()
  if not target:
    return out
  out.add(target)
  for item in region_items or []:
    if not isinstance(item, dict):
      continue
    code = _code(item)
    path_codes = item.get('path_codes')
    if not code or not isinstance(path_codes, (list, tuple)):
      continue
    if target in {str(c) for c in path_codes}:
      out.add(code)
  return out


async def camera_region_filter(
  inst, region_code, *, collection=None,
) -> set[str] | None:
  """区域过滤展开为子树 code 集合；无区域快照返回 None（调用方按单区域处理）。"""
  code = '' if region_code is None else str(region_code)
  if not code:
    return set()
  doc = await get_snapshot(inst, 'regions', collection=collection)
  if not isinstance(doc, dict):
    return None
  return subtree_codes(list(doc.get('items') or []), code)


# ---- 状态 -------------------------------------------------------------------

async def status(
  instances=None, *, now: datetime | None = None,
  collection=None, log_collection=None,
) -> list[dict]:
  """各园区各 kind 的条数 / 同步时间 / 是否过期 / 最近一次失败信息（读库展示用）。"""
  if instances is None:
    try:
      instances = config.instances()
    except config.SecurityConfigError as e:
      logger.warning('security 拓扑状态：%s', e)
      return []
  try:
    coll, log_coll = _resolve_collections(collection, log_collection)
  except Exception as e:
    logger.warning('security 拓扑状态读取失败: %s', e)
    return []
  rows: list[dict] = []
  for inst in instances:
    name = _inst_name(inst)
    for kind in KINDS:
      doc = await get_snapshot(name, kind, collection=coll)
      if isinstance(doc, dict):
        count = int(doc.get('count', len(doc.get('items') or [])) or 0)
      else:
        count = 0
      row = {
        'instance': name,
        'kind': kind,
        'count': count,
        'synced_at': doc.get('synced_at', '') if isinstance(doc, dict) else '',
        'sync_id': doc.get('sync_id', '') if isinstance(doc, dict) else '',
        'stale': is_stale(doc, now=now),
        'last_error': '',
      }
      try:
        last = await log_coll.find_one(
          {'instance': name, 'kind': kind}, sort=[('started_at', -1)],
        )
        if isinstance(last, dict) and not last.get('ok'):
          row['last_error'] = str(last.get('error') or '')
      except Exception:
        pass
      rows.append(row)
  return rows
