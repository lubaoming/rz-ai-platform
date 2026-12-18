"""供应商合规检查编排：按文档更新的园区楼宇清单跑检查，产出问题清单快照。"""
import asyncio
import logging

from service.supplier_compliance import attachments, collect, judge, store
from service.supplier_compliance.period import finished_period, prev_period

logger = logging.getLogger(__name__)

# 楼宇串行：一栋跑完再下一栋，避免多栋同时争抢共享模型服务
_DEPT_CONCURRENCY = 1

# 运行锁：页面触发与定时预设共用一把，多 worker 下只有一个真正执行。
# 锁寿命短、进程存活期间每 30s 续期，进程崩溃后最多一个 TTL 自动消失；
# 启动清理据此判断批次是否中断（锁在 = 有任务在跑，锁不在 = 已中断）。
_RUN_LOCK = 'supplier_compliance:run'
_RUN_TTL = 120
_RUN_HEARTBEAT = 30


async def running() -> bool:
  """是否有检查在跑：锁存在即运行中。"""
  from config.redis_conn import redis_manager

  return bool(redis_manager.client.exists(redis_manager.key(_RUN_LOCK)))


async def _heartbeat(lock) -> None:
  """运行期间续期运行锁，避免长任务被 TTL 提前释放。

  锁意外丢失（Redis 重启、某次续期错过）时尝试重新获取：否则清理逻辑
  会把仍在跑的任务误判成中断，其他触发也会趁机并发启动第二份检查。
  """
  while True:
    await asyncio.sleep(_RUN_HEARTBEAT)
    try:
      if not lock.is_leader():
        logger.warning('供应商检查运行锁已丢失，尝试重新获取')
        lock.try_acquire()
      else:
        lock.renew()
    except Exception as exc:
      logger.warning('供应商检查运行锁续期失败: %s', exc)


async def cleanup_interrupted() -> None:
  """启动与轮询清理：运行锁不在、且进度长时间没推进的批次，标记为中断。

  只看锁会误判——锁可能意外丢失而任务其实还在跑；实际是否中断由 store
  结合最后推进时间判断。多个 worker 重复执行也安全。
  """
  if await running():
    return
  failed = await store.fail_running_runs('进程重启，检查中断')
  if failed:
    logger.warning('已标记中断的供应商平台资料检查批次: %s', failed)


async def run_period(period: str | None = None, dept_ids: list[str] | None = None,
                     user_id: str | None = None) -> dict:
  """执行一次季度检查，运行期间独占运行锁；锁被占用说明已有任务在跑，本次跳过。

  `user_id` 有值是页面触发：按该用户的综合管理平台身份取数（数据权限按人生效）；
  定时任务没有用户，走服务账号。
  """
  from service.channels.leader import LeaderLock

  lock = LeaderLock(_RUN_LOCK, ttl=_RUN_TTL)
  if not lock.try_acquire():
    logger.warning('供应商平台资料检查已有任务在运行，本次跳过')
    return {'run_id': '', 'period': period or finished_period(), 'total_issues': 0}
  heartbeat = asyncio.create_task(_heartbeat(lock))
  try:
    return await _run_locked(period, dept_ids, user_id)
  finally:
    heartbeat.cancel()
    lock.release()


async def _run_locked(period: str | None, dept_ids: list[str] | None,
                      user_id: str | None = None) -> dict:
  """持锁后的检查流程：period 缺省取最近一个已结束的季度；dept_ids 缺省查全部园区楼宇。"""
  period = period or finished_period()
  # 按楼宇续跑也要带上园区/楼宇信息：company_id 缺失会导致跨园区楼宇拉不到工单，
  # building 缺失会让无工单问题归属为空、并覆盖批次里的楼宇清单
  departments = await collect.list_departments()
  if dept_ids:
    wanted = {str(d) for d in dept_ids}
    departments = [d for d in departments if str(d.get('dept_id') or '') in wanted]
  run_id, batch = await store.start_run(period)
  # 批次记录完整楼宇清单：没有问题的楼宇也要出现在页面下拉里；
  # 按楼宇续跑时只合并本次楼宇，保留其余楼宇的清单
  await store.set_run_buildings(run_id, [
    {'dept_id': str(d.get('dept_id') or ''), 'dept_name': str(d.get('dept_name') or ''),
     'company_name': str(d.get('company_name') or ''), 'building': str(d.get('building') or '')}
    for d in departments if str(d.get('dept_id') or '')
  ], merge=bool(dept_ids))
  try:
    sem = asyncio.Semaphore(_DEPT_CONCURRENCY)

    async def _check_one(dept: dict) -> int:
      async with sem:
        dept_id = str(dept.get('dept_id') or '')
        dept_name = str(dept.get('dept_name') or '')
        try:
          data = await collect.collect_department(dept, period, user_id)
          issues, pending = judge.judge_department(data)
          if pending:
            issues += await attachments.resolve(pending)
          await store.save_issues(run_id, issues, batch)
          # 本楼宇跑完才判定旧问题是否已修好：检查失败的楼宇不能让旧问题全标成已解决
          await store.mark_resolved(run_id, dept_id, batch)
          # 用工单编号解析出的实际编码修正清单；解析不到保留园区推算值
          actual = judge.building_of(str((data['tickets'][0] if data['tickets'] else {}
                                          ).get('ticketNo') or ''))
          await store.set_run_building(run_id, dept_id, actual)
          await store.clear_run_building_error(run_id, dept_id)
          logger.info('供应商合规检查 %s %s/%s 问题数=%d',
                      period, dept.get('company_name'), dept_name, len(issues))
          return len(issues)
        except Exception as exc:
          logger.exception('供应商合规检查楼宇失败 %s %s: %s', period, dept_name, exc)
          # 失败楼宇单独记录原因：不能静默当成「0 个问题」，页面要能看出这栋没跑成
          await store.set_run_building_error(run_id, dept_id, f'{type(exc).__name__}: {exc}')
          return 0
        finally:
          await store.bump_progress(run_id)

    # 用显式 task 列表：本轮被取消（用户手动停止）时一并取消其余楼宇，
    # 直接用 gather 不会取消其他协程，后台会继续跑。
    tasks = [asyncio.create_task(_check_one(d))
             for d in departments if str(d.get('dept_id') or '')]
    try:
      counts = await asyncio.gather(*tasks)
    except BaseException:
      for task in tasks:
        task.cancel()
      await asyncio.gather(*tasks, return_exceptions=True)
      raise
    total = sum(counts)
    # 全量检查时按本次楼宇清单收尾：配置里已删掉的楼宇不在清单里，它们的历史问题
    # 要标成已解决，否则会一直挂在列表和计数里。楼宇清单为空（没取到）时不动，
    # 否则会把整批问题误标成已解决
    scope_ids = [str(d.get('dept_id') or '') for d in departments if str(d.get('dept_id') or '')]
    if not dept_ids and scope_ids:
      await store.mark_out_of_scope(run_id, scope_ids)
    await store.finish_run(run_id)
    return {'run_id': run_id, 'period': period, 'total_issues': total}
  except Exception:
    await store.finish_run(run_id, status='failed')
    raise


def _dept_filter() -> tuple[list[str], list[str]]:
  """`SUPPLIER_COMPLIANCE_DEPTS` → `(部门名, 公司)`。

  格式直接沿用文档更新的 `DOC_UPDATE_DEPTS`（由 `parse_spec` 解析），这里只把它
  摊平成 `resolve_departments` 需要的两个筛选条件；配置为空即全部楼宇。
  """
  from config.settings import settings
  from service.doc_update import depts as doc_depts

  groups = doc_depts.parse_spec(settings.SUPPLIER_COMPLIANCE_DEPTS or '',
                                settings.DOC_UPDATE_COMPANY_ID or '')
  names = [name for group in groups for name in group['names']]
  companies = [group['company_id'] for group in groups]
  return names, companies


async def run_scheduled() -> dict:
  """定时预设入口：跑上一季，并先重跑上上季收下跨季补录的工单。

  检查范围取文档更新的园区 × 楼宇清单（`SUPPLIER_COMPLIANCE_DEPTS` 为空即全部，
  新增楼宇自动跟上）。归季按供应商到场/服务开始时间，补录单（如 Q2 的服务、Q3 才建单）
  只有重跑 Q2 才查得到；重跑只更新原行，新出现的标「补录」。
  """
  names, companies = _dept_filter()
  dept_ids: list[str] = []
  if names:
    rows = await collect.list_departments(names, companies or None)
    dept_ids = [str(r.get('dept_id') or '') for r in rows if str(r.get('dept_id') or '')]
    # 配了范围却一栋都没匹配到：不能退化成全量，直接跳过并告警
    if not dept_ids:
      logger.warning('供应商合规检查配置的楼宇没匹配到，跳过: %s', names)
      return {'run_id': '', 'period': finished_period(), 'total_issues': 0}
  current = finished_period()
  # 先重跑上上季收补录，再跑上一季：后跑的那季成为「最近批次」，页面默认展示它
  await run_period(prev_period(current), dept_ids or None)
  return await run_period(current, dept_ids or None)


async def overview() -> dict:
  """看板：最近批次列表 + 最新批次汇总。"""
  runs = await store.list_runs()
  return {'runs': runs, 'latest': runs[0] if runs else None}
