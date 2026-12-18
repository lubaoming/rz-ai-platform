"""季度快照存储：run 存批次汇总，issues 存一行一个问题。

问题按「楼宇 + 工单 + 问题坐标」认行：重跑同一季只更新原行并保留首次发现时间，
所以能标出补录带来的问题，已修好的问题标成已解决而不是物理删除。
"""
import hashlib
from datetime import datetime, timedelta, timezone

from pymongo import UpdateOne

from config.mongodb_conn import mongodb_manager

RUNS_COLLECTION = 'supplier_compliance_runs'
ISSUES_COLLECTION = 'supplier_compliance_issues'

# 进度多久没推进才认定批次中断：只靠运行锁判断会误判（锁可能意外丢失，
# 而任务仍在跑），留足一栋楼最长的检查时间
IDLE_TIMEOUT = 600


def _runs():
  return mongodb_manager.db[RUNS_COLLECTION]


def _issues():
  return mongodb_manager.db[ISSUES_COLLECTION]


def _now() -> str:
  return datetime.now(timezone.utc).isoformat()


async def start_run(period: str) -> tuple[str, str]:
  """开一次检查批次，返回 `(run_id, 本轮标识)`。

  `first_started_at` 记这一季第一次检查的时间，与本轮不同即说明是重跑；
  只有重跑才谈得上补录。重跑不清问题表，否则首次发现时间会丢。
  """
  run_id = f'{period}'
  batch = _now()
  old = await _runs().find_one({'_id': run_id}, {'started_at': 1, 'first_started_at': 1})
  first = str((old or {}).get('first_started_at') or (old or {}).get('started_at') or batch)
  await _runs().update_one(
    {'_id': run_id},
    {'$set': {'period': period, 'status': 'running', 'started_at': batch,
              'first_started_at': first,
              'finished_at': '', 'total_issues': 0,
              'progress_done': 0, 'progress_total': 0, 'progress_at': batch}},
    upsert=True,
  )
  return run_id, batch


def _issue_id(run_id: str, issue: dict) -> str:
  """一条问题在本批次里的稳定主键：楼宇 + 工单 + 问题坐标（judge 给的 key）。

  描述会随补填变化（如缺填项从 5 项变 3 项），主键不带描述，重跑时才能认回原行。
  """
  raw = '|'.join([str(issue.get('dept_id') or ''), str(issue.get('ticket_id') or ''),
                  str(issue.get('key') or '')])
  return f'{run_id}:{hashlib.sha1(raw.encode("utf-8")).hexdigest()}'


async def save_issues(run_id: str, issues: list[dict], batch: str) -> None:
  """写入本轮发现的问题：已有的更新原行（保留 first_seen），新的插入并记首次发现时间。

  楼宇并发写同一批次，主键由问题坐标算出；`last_seen` 记本轮标识，
  楼宇跑完后由 mark_resolved 把没再出现的问题标成已解决。
  """
  if not issues:
    return
  now = _now()
  await _issues().bulk_write([
    UpdateOne({'_id': _issue_id(run_id, issue)}, {
      '$set': {**issue, 'run_id': run_id, 'last_seen': batch, 'updated_at': now},
      '$setOnInsert': {'first_seen': batch, 'created_at': now},
      '$unset': {'resolved_at': ''},
    }, upsert=True)
    for issue in issues
  ])


async def mark_resolved(run_id: str, dept_id: str, batch: str) -> None:
  """某楼宇本轮跑完：本轮没再出现的问题标成已解决（不物理删除，留作历史对比）。

  只有楼宇真正跑完才调用：检查失败的楼宇不能把旧问题全标成已解决。
  """
  await _issues().update_many(
    {'run_id': run_id, 'dept_id': dept_id, 'last_seen': {'$ne': batch},
     'resolved_at': {'$exists': False}},
    {'$set': {'resolved_at': _now()}},
  )


async def mark_out_of_scope(run_id: str, dept_ids: list[str]) -> None:
  """全量检查后，不在本次楼宇清单里的旧问题标成已解决。

  楼宇从配置（文档更新清单）里删掉后就不会再被检查，它的问题不能一直挂在列表里。
  记录保留：楼宇加回来再跑一次，问题会重新出现。
  """
  await _issues().update_many(
    {'run_id': run_id, 'dept_id': {'$nin': dept_ids}, 'resolved_at': {'$exists': False}},
    {'$set': {'resolved_at': _now()}},
  )


async def set_run_buildings(run_id: str, buildings: list[dict], merge: bool = False) -> None:
  """记录本次检查的楼宇清单（配置里的园区 × 楼宇），页面下拉据此展示。

  `merge=True`（按楼宇续跑）只更新本次涉及的楼宇，保留其他楼宇的清单。
  """
  # 进度按本次检查的楼宇数统计（续跑时是本次范围，不是合并后的完整清单），从 0 重新计
  scope = len(buildings)
  if merge:
    run = await get_run(run_id)
    current = {str(b.get('dept_id') or ''): b for b in (run or {}).get('buildings') or []}
    for row in buildings:
      current[str(row.get('dept_id') or '')] = row
    buildings = list(current.values())
  await _runs().update_one(
    {'_id': run_id},
    {'$set': {'buildings': buildings, 'progress_total': scope,
              'progress_done': 0, 'progress_at': _now()}},
  )


async def bump_progress(run_id: str) -> None:
  """一栋楼检查完（成功或失败）进度 +1，同时记下最后推进时间供中断判定。"""
  await _runs().update_one(
    {'_id': run_id}, {'$inc': {'progress_done': 1}, '$set': {'progress_at': _now()}})


async def set_run_building(run_id: str, dept_id: str, building: str) -> None:
  """某楼宇检查完，用工单编号解析出的实际编码修正清单；解析不到保持原值。"""
  if not building:
    return
  await _runs().update_one(
    {'_id': run_id, 'buildings.dept_id': dept_id},
    {'$set': {'buildings.$.building': building}},
  )


async def set_run_building_error(run_id: str, dept_id: str, error: str) -> None:
  """记录楼宇检查失败原因：页面标出失败楼宇，避免与「真的 0 问题」混为一谈。"""
  await _runs().update_one(
    {'_id': run_id, 'buildings.dept_id': dept_id},
    {'$set': {'buildings.$.error': error[:300]}},
  )


async def clear_run_building_error(run_id: str, dept_id: str) -> None:
  """楼宇重跑成功后清掉失败标记。"""
  await _runs().update_one(
    {'_id': run_id, 'buildings.dept_id': dept_id},
    {'$unset': {'buildings.$.error': ''}},
  )


async def list_buildings(run_id: str) -> list[dict]:
  """批次检查的楼宇清单：没有问题的楼宇也在列，页面下拉据此展示。"""
  run = await get_run(run_id)
  return list((run or {}).get('buildings') or [])


async def fail_running_runs(reason: str = '') -> list[str]:
  """把已经中断的 running 批次标记失败。

  运行锁是主要依据，但锁可能意外丢失（Redis 重启、续期错过），任务其实还在跑：
  所以还要求进度在 `IDLE_TIMEOUT` 内没有推进，才认定真的中断。
  """
  deadline = datetime.now(timezone.utc) - timedelta(seconds=IDLE_TIMEOUT)
  ids: list[str] = []
  async for doc in _runs().find({'status': 'running'}, {'_id': 1, 'progress_at': 1,
                                                        'started_at': 1}):
    last = str(doc.get('progress_at') or doc.get('started_at') or '')
    try:
      stamp = datetime.fromisoformat(last)
    except ValueError:
      stamp = None
    if stamp is None or stamp <= deadline:
      ids.append(doc['_id'])
  if not ids:
    return []
  await _runs().update_many(
    {'_id': {'$in': ids}},
    {'$set': {'status': 'failed', 'finished_at': _now(), 'error': reason}},
  )
  return ids


async def finish_run(run_id: str, status: str = 'done') -> None:
  """收尾：总问题数只算未解决的，页面上「共 N 条」与明细一致。"""
  total = await _issues().count_documents({'run_id': run_id, 'resolved_at': {'$exists': False}})
  await _runs().update_one(
    {'_id': run_id},
    {'$set': {'status': status, 'finished_at': _now(), 'total_issues': total},
     '$unset': {'error': ''}},
  )


async def list_runs(limit: int = 12) -> list[dict]:
  cursor = _runs().find({}, {'_id': 1, 'period': 1, 'status': 1, 'total_issues': 1,
                             'started_at': 1, 'finished_at': 1,
                             'progress_done': 1, 'progress_total': 1})
  return [dict(r, id=str(r.get('_id'))) async for r in cursor.sort('started_at', -1).limit(limit)]


async def get_run(run_id: str) -> dict | None:
  return await _runs().find_one({'_id': run_id})


async def list_issues(run_id: str, building: str | None = None) -> list[dict]:
  """未解决的问题明细；重跑时本轮才出现的标 is_backfill（补录）。

  已解决的不返回：重跑上一季时，已经补好整改的问题不该再让人核对一遍。
  """
  run = await get_run(run_id)
  batch = str((run or {}).get('started_at') or '')
  # 这一季第一次检查时，所有问题都是首次发现，没有「补录」一说，统一不标
  rerun = str((run or {}).get('first_started_at') or batch) != batch
  query: dict = {'run_id': run_id, 'resolved_at': {'$exists': False}}
  if building:
    query['building'] = building
  cursor = _issues().find(query)
  rows = []
  async for doc in cursor:
    doc['id'] = str(doc.pop('_id'))
    doc['is_backfill'] = bool(rerun and batch
                              and str(doc.get('first_seen') or '') == batch)
    rows.append(doc)
  # 顺序与平时一致：按批次楼宇清单顺序（文档更新里的园区 × 楼宇），同楼宇按工单号；
  # 清单外的楼宇（旧批次）排在最后，按编码稳定排序。补录不置顶，避免顶部顺序和平时不同
  order = {str(b.get('building') or ''): i
           for i, b in enumerate((run or {}).get('buildings') or [])}
  rows.sort(key=lambda r: (order.get(str(r.get('building') or ''), len(order)),
                           str(r.get('building') or ''), str(r.get('ticket_no') or '')))
  return rows


