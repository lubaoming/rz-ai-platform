"""季度快照存储：run 存批次汇总，issues 存一行一个问题。

Mongo 异常只记日志，不让缓存/存储故障阻断检查本身。
"""
import logging
import uuid
from datetime import datetime, timezone

from config.mongodb_conn import mongodb_manager

logger = logging.getLogger(__name__)

RUNS_COLLECTION = 'supplier_compliance_runs'
ISSUES_COLLECTION = 'supplier_compliance_issues'


def _runs():
  return mongodb_manager.db[RUNS_COLLECTION]


def _issues():
  return mongodb_manager.db[ISSUES_COLLECTION]


def _now() -> str:
  return datetime.now(timezone.utc).isoformat()


async def start_run(period: str, dept_ids: list[str] | None = None) -> str:
  run_id = f'{period}'
  await _runs().update_one(
    {'_id': run_id},
    {'$set': {'period': period, 'status': 'running', 'started_at': _now(),
              'finished_at': '', 'total_issues': 0,
              'progress_done': 0, 'progress_total': 0}},
    upsert=True,
  )
  # 指定楼宇重跑只清这些楼宇的问题，避免把其他楼宇的结果覆盖掉
  if dept_ids:
    await _issues().delete_many({'run_id': run_id, 'dept_id': {'$in': dept_ids}})
    await _runs().update_one({'_id': run_id}, {'$pull': {'done_dept_ids': {'$in': dept_ids}}})
  else:
    await _issues().delete_many({'run_id': run_id})
    await _runs().update_one({'_id': run_id}, {'$set': {'done_dept_ids': []}})
  return run_id


async def save_issues(run_id: str, issues: list[dict]) -> None:
  if not issues:
    return
  # 楼宇并发写同一批次，主键必须全局唯一，不能用批次内序号
  docs = [{**issue, 'run_id': run_id, '_id': f'{run_id}:{uuid.uuid4().hex}',
           'created_at': _now()} for issue in issues]
  await _issues().insert_many(docs)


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
    {'$set': {'buildings': buildings, 'progress_total': scope, 'progress_done': 0}},
  )


async def bump_progress(run_id: str, dept_id: str = '') -> None:
  """一栋楼检查完（成功或失败）进度 +1，并记录该楼已完成。"""
  update: dict = {'$inc': {'progress_done': 1}}
  if dept_id:
    update['$addToSet'] = {'done_dept_ids': dept_id}
  await _runs().update_one({'_id': run_id}, update)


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
  """批次检查的全部楼宇清单：优先用批次记录，旧批次按配置清单兜底。"""
  run = await get_run(run_id)
  rows = list((run or {}).get('buildings') or [])
  if rows:
    return rows
  # 旧批次（升级前跑的）没有楼宇清单：按配置的园区 × 楼宇生成，保证下拉完整
  try:
    from service.supplier_compliance.collect import list_departments

    depts = await list_departments()
    if depts:
      return [{'building': str(d.get('building') or ''), 'dept_name': str(d.get('dept_name') or ''),
               'company_name': str(d.get('company_name') or '')} for d in depts]
  except Exception as exc:  # noqa: BLE001 清单取不到就退回按问题去重
    logger.warning('楼宇清单兜底失败（按问题去重）: %s', exc)
  seen: dict[str, dict] = {}
  async for doc in _issues().find({'run_id': run_id}, {'building': 1, 'dept_name': 1}):
    building = str(doc.get('building') or '')
    if building and building not in seen:
      seen[building] = {'building': building, 'dept_name': str(doc.get('dept_name') or ''),
                        'company_name': ''}
  return sorted(seen.values(), key=lambda r: r['building'])


async def finish_run(run_id: str, status: str = 'done') -> None:
  coll = _issues()
  total = await coll.count_documents({'run_id': run_id})
  await _runs().update_one(
    {'_id': run_id},
    {'$set': {'status': status, 'finished_at': _now(), 'total_issues': total}},
  )


async def list_runs(limit: int = 12) -> list[dict]:
  cursor = _runs().find({}, {'_id': 1, 'period': 1, 'status': 1, 'total_issues': 1,
                             'started_at': 1, 'finished_at': 1,
                             'progress_done': 1, 'progress_total': 1})
  return [dict(r, id=str(r.get('_id'))) async for r in cursor.sort('started_at', -1).limit(limit)]


async def get_run(run_id: str) -> dict | None:
  return await _runs().find_one({'_id': run_id})


async def list_issues(run_id: str, building: str | None = None) -> list[dict]:
  query: dict = {'run_id': run_id}
  if building:
    query['building'] = building
  cursor = _issues().find(query)
  rows = []
  async for doc in cursor:
    doc['id'] = str(doc.pop('_id'))
    rows.append(doc)
  # 按批次楼宇清单顺序排列（文档更新里的园区 × 楼宇顺序），同楼宇按工单号；
  # 清单外的楼宇（旧批次）排在最后，按编码稳定排序
  run = await get_run(run_id)
  order = {str(b.get('building') or ''): i
           for i, b in enumerate((run or {}).get('buildings') or [])}
  rows.sort(key=lambda r: (order.get(str(r.get('building') or ''), len(order)),
                           str(r.get('building') or ''), str(r.get('ticket_no') or '')))
  return rows


async def update_issue(issue_id: str, confirmed: str | None = None, feedback: str | None = None) -> bool:
  """人工列：问题是否属实、楼内反馈。"""
  update: dict = {}
  if confirmed is not None:
    update['confirmed'] = confirmed
  if feedback is not None:
    update['feedback'] = feedback
  if not update:
    return False
  res = await _issues().update_one({'_id': issue_id}, {'$set': update})
  return res.modified_count > 0
