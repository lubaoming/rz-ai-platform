"""供应商合规检查的定时任务预设（每季度首月 1 日跑上一季度）。

**默认关闭**（`SUPPLIER_COMPLIANCE_ENABLED=false`）：不建任务、不跑 cron，
页面与工具都不出现。预设是独立一族 system 任务（前缀 `supplier_compliance__`），
report_templates 的 stale 清理必须排除本前缀。
"""
import logging

from config.settings import settings

logger = logging.getLogger(__name__)

PREFIX = 'supplier_compliance__'
KEY = f'{PREFIX}quarterly'
NAME = '供应商服务管理季度合规检查'


def enabled() -> bool:
  return bool(settings.SUPPLIER_COMPLIANCE_ENABLED)


def is_preset_key(key: str) -> bool:
  return (key or '').startswith(PREFIX)


def preset_cron(_key: str = KEY) -> str:
  return settings.SUPPLIER_COMPLIANCE_CRON or '20 3 1 1,4,7,10 *'


def render_prompt(_key: str = KEY) -> str:
  """预设任务必填的指令字段。实际执行走确定性工作流，不消费这段文本。"""
  return ('按部门检查上一季度供应商服务工单（是否关单、详情必填、四类附件），'
          '输出按楼宇分组的问题清单。')


async def ensure_supplier_compliance_presets() -> list[str]:
  """启动时幂等建/同步预设（多 worker 用 Redis 选主）。"""
  if not enabled():
    return []
  from service.channels.leader import LeaderLock
  from service.scheduled_task import repository as repo

  lock = LeaderLock('sched:supplier-compliance-preset-ensure', ttl=300)
  try:
    acquired = lock.try_acquire()
  except Exception as e:
    logger.warning('供应商合规检查预设初始化锁获取失败（继续执行）: %s', e)
    acquired = True
  if not acquired:
    return []

  try:
    try:
      await repo.ensure_system_task(
        KEY,
        name=NAME,
        description='供应商服务管理季度合规检查：工单检查，按楼宇分组问题清单',
        cron_expr=preset_cron(KEY),
        prompt=render_prompt(KEY),
        task_mode='normal',
        thread_strategy='new',
      )
    except Exception as e:
      logger.warning('供应商合规检查预设初始化失败（跳过）: %s', e)
      return []
    try:
      stale = await repo.disable_stale_system_tasks([KEY], prefix=PREFIX)
      if stale:
        logger.warning('已停用下线的供应商合规检查预设: %s', stale)
    except Exception as e:
      logger.warning('清理下线供应商合规检查预设失败（不影响启动）: %s', e)
    try:
      dup = await repo.disable_duplicate_system_tasks([KEY])
      if dup:
        logger.warning('已停用 %d 条重复的供应商合规检查预设: %s', len(dup), dup)
    except Exception as e:
      logger.warning('清理重复供应商合规检查预设失败（不影响启动）: %s', e)
    return [KEY]
  finally:
    lock.release()
