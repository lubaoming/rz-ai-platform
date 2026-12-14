"""供应商合规检查编排：按文档更新的园区楼宇清单跑检查，产出问题清单快照。"""
import asyncio
import logging

from service.supplier_compliance import attachments, collect, judge, store
from service.supplier_compliance.period import finished_period

logger = logging.getLogger(__name__)

# 楼宇串行：一栋跑完再下一栋，避免多栋同时争抢共享模型服务
_DEPT_CONCURRENCY = 1


async def run_period(period: str | None = None, dept_ids: list[str] | None = None) -> dict:
  """执行一次季度检查。period 缺省取最近一个已结束的季度；dept_ids 缺省查全部园区楼宇。"""
  period = period or finished_period()
  # 按楼宇续跑也要带上园区/楼宇信息：company_id 缺失会导致跨园区楼宇拉不到工单，
  # building 缺失会让无工单问题归属为空、并覆盖批次里的楼宇清单
  departments = await collect.list_departments()
  if dept_ids:
    wanted = {str(d) for d in dept_ids}
    departments = [d for d in departments if str(d.get('dept_id') or '') in wanted]
  run_id = await store.start_run(period, dept_ids)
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
          data = await collect.collect_department(dept, period)
          issues, pending = judge.judge_department(data)
          if pending:
            issues += await attachments.resolve(pending)
          await store.save_issues(run_id, issues)
          # 用工单编号解析出的实际编码修正清单；解析不到保留园区推算值
          actual = judge.building_of(str((data['tickets'][0] if data['tickets'] else {}
                                          ).get('ticketNo') or ''))
          await store.set_run_building(run_id, dept_id, actual)
          await store.clear_run_building_error(run_id, dept_id)
          logger.info('供应商合规检查 %s %s/%s 问题数=%d',
                      period, dept.get('company_name'), dept_name, len(issues))
          return len(issues)
        except attachments.ModelUnavailable:
          raise  # 模型整体不可用：整轮检查失败提示，避免附件被静默放过
        except Exception as exc:
          logger.exception('供应商合规检查楼宇失败 %s %s: %s', period, dept_name, exc)
          # 失败楼宇单独记录原因：不能静默当成「0 个问题」，页面要能看出这栋没跑成
          await store.set_run_building_error(run_id, dept_id, f'{type(exc).__name__}: {exc}')
          return 0
        finally:
          await store.bump_progress(run_id, dept_id)

    # 用显式 task 列表：任一楼宇抛异常（如模型整体不可用）时取消其余任务。
    # 直接用 gather 不会取消其他协程，会导致本次检查已失败、后台仍在调模型。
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
    await store.finish_run(run_id)
    return {'run_id': run_id, 'period': period, 'total_issues': total}
  except Exception:
    await store.finish_run(run_id, status='failed')
    raise


async def run_scheduled() -> dict:
  """定时预设入口：每季度首月跑上一季度。部门清单取 SUPPLIER_COMPLIANCE_DEPTS。"""
  from config.settings import settings

  period = finished_period()
  dept_ids = [d.strip() for d in (settings.SUPPLIER_COMPLIANCE_DEPTS or '').split(',') if d.strip()]
  if not dept_ids:
    logger.warning('供应商合规检查未配置楼宇，跳过（禁止全量检查）')
    return {'run_id': '', 'period': period, 'total_issues': 0}
  return await run_period(period, dept_ids)


async def overview() -> dict:
  """看板：最近批次列表 + 最新批次汇总。"""
  runs = await store.list_runs()
  return {'runs': runs, 'latest': runs[0] if runs else None}
