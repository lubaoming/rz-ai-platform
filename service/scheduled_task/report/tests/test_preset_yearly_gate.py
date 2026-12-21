"""年度分析报告门控自检（纯 assert，不连库、不调上游）。

跑法：python -m service.scheduled_task.report.tests.test_preset_yearly_gate

`SCHEDULED_TASK_REPORT_YEARLY_ENABLED`（默认关）：
- 关：`_ensure_preset_tasks_inner()` 不产出任何 `__yearly` 预设 key（四类工单 × 全部空间），
  weekly/monthly 不受影响；级联通知 `disable_stale_system_tasks` 的合法清单也不含 yearly
  （库里已有的年度 system 任务由它停用，不删除）。
- 开：故障/问题/事件/阈值都恢复 yearly 预设 key（与门控上线前一致）。
"""

import asyncio

from config.settings import settings
from service.scheduled_task import repository as repo
from service.scheduled_task import report_templates as rt


async def _fake_discover_parks():
  return [dict(rt.PARKS[0])]


def _stub_repo():
  """替换 repository 的四个 async 落库函数，记录 key 不碰库。"""
  calls: dict[str, list] = {'ensured': [], 'enable': [], 'stale': [], 'dup': []}

  async def ensure_system_task(key, **kwargs):
    calls['ensured'].append(key)
    return None

  async def enable_system_tasks(cron_by_key):
    calls['enable'].append(list(cron_by_key))
    return []

  async def disable_stale_system_tasks(valid_keys, **kwargs):
    calls['stale'].append(list(valid_keys))
    return []

  async def disable_duplicate_system_tasks(valid_keys):
    calls['dup'].append(list(valid_keys))
    return []

  repo.ensure_system_task = ensure_system_task
  repo.enable_system_tasks = enable_system_tasks
  repo.disable_stale_system_tasks = disable_stale_system_tasks
  repo.disable_duplicate_system_tasks = disable_duplicate_system_tasks
  return calls


def _run(enabled: bool) -> tuple[list[str], dict[str, list]]:
  """临时设置年度开关跑一次 `_ensure_preset_tasks_inner`，结束后还原。"""
  orig_discover = rt.discover_parks
  orig_enabled = settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED
  try:
    settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED = enabled
    rt.discover_parks = _fake_discover_parks
    calls = _stub_repo()
    keys = asyncio.run(rt._ensure_preset_tasks_inner())
    return keys, calls
  finally:
    rt.discover_parks = orig_discover
    settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED = orig_enabled


def test_switch_off():
  keys, calls = _run(False)
  # 任何工单/空间都没有 yearly key
  assert not any('yearly' in k for k in keys), [k for k in keys if 'yearly' in k]
  # weekly / monthly 正常产出
  for key in (
    'event__nationwide__weekly', 'event__nationwide__monthly',
    'event__廊坊__weekly', 'event__廊坊__monthly',
    'breakdown__nationwide__weekly', 'breakdown__nationwide__monthly',
    'threshold__nationwide__weekly', 'threshold__nationwide__monthly',
  ):
    assert key in keys, key
  # 问题单只出全国月度（national_only + 无 yearly）
  assert 'question__nationwide__monthly' in keys
  assert 'question__nationwide__weekly' not in keys
  assert not any(k.startswith('question__廊坊') for k in keys)
  # 已停用类型仍不产出
  assert not any(k.startswith(('change__', 'supplier__')) for k in keys)
  # stale 清理拿到的合法清单同样不含 yearly（→ 库里已有年度预设会被停用、不删）
  assert calls['stale'] and calls['stale'][0] == keys
  assert not any('yearly' in k for k in calls['stale'][0])
  # 恢复/去重照常执行
  assert calls['enable'] and calls['enable'][0] == keys
  assert calls['dup'] and calls['dup'][0] == keys


def test_switch_on():
  keys, calls = _run(True)
  # 四类工单恢复 yearly（故障/事件/阈值：全国 + 园区；问题：只全国）
  for ticket in ('breakdown', 'event', 'threshold'):
    assert f'{ticket}__nationwide__yearly' in keys, ticket
    assert f'{ticket}__廊坊__yearly' in keys, ticket
    assert f'{ticket}__nationwide__weekly' in keys, ticket
    assert f'{ticket}__nationwide__monthly' in keys, ticket
  assert 'question__nationwide__yearly' in keys
  assert 'question__nationwide__monthly' in keys
  assert not any(k.startswith('question__廊坊') for k in keys)
  # 已停用类型仍不产出
  assert not any(k.startswith(('change__', 'supplier__')) for k in keys)
  # stale 清理的合法清单包含 yearly（不会被误停）
  assert 'event__nationwide__yearly' in calls['stale'][0]


def test_yearly_enabled_reads_setting():
  orig = settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED
  try:
    settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED = False
    assert rt.yearly_enabled() is False
    settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED = True
    assert rt.yearly_enabled() is True
  finally:
    settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED = orig
  # 复原后即默认值（未被测试毒化）
  assert settings.SCHEDULED_TASK_REPORT_YEARLY_ENABLED is False


if __name__ == '__main__':
  test_switch_off()
  test_switch_on()
  test_yearly_enabled_reads_setting()
  print('OK: test_preset_yearly_gate (3)')
