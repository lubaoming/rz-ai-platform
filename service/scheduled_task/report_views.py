"""分析报告预设的共享读取逻辑（内部接口与对外集成接口共用）。

内部 `/api/v1/scheduled-tasks/presets*` 与对外 `/api/v1/integrations/reports/*`
读的是同一份库数据与同一套口径（筛选、摘要、下载名、归属校验），两处必须
逐字一致，故集中到这里；调用方只负责响应包装与错误形态（内部用 HTTPException，
对外用 IntegrationError）。
"""

import re
from datetime import datetime, timedelta, timezone


def teaser(final_reply: str, limit: int = 110) -> str:
  """从运行记录里取一句摘要预览，给列表当 excerpt（不把整段 final_reply 带出去）。"""
  clean = re.sub(r'<file\b[^>]*/>', '', final_reply or '')
  lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
  for ln in lines:
    if ln[0] in '-•·*':
      return ln.lstrip('-•·* ').strip()[:limit]
  for ln in lines:
    if not ln.startswith('《') and not ln.startswith('完整报告'):
      return ln[:limit]
  return ''


def download_name(task: dict, filename: str, path) -> str:
  """下载时的可读中文文件名（磁盘文件名保持 ASCII 不动，见内部实现注释）。"""
  base = (task.get('name') or '分析报告').replace(' · ', '_').replace(' ', '')
  m = re.search(r'(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})', filename or '')
  if m:
    base = f'{base}_{m.group(1)}至{m.group(2)}'
  return f'{base}{path.suffix or ".pdf"}'


async def preset_tasks(*, include_disabled: bool = True) -> dict[str, dict]:
  """预设 key → 对应的系统任务文档（确定性选一条：启用优先、_id 升序）。"""
  from config.mongodb_conn import mongodb_manager
  from service.scheduled_task import report_templates as report_tpl
  from service.scheduled_task.repository import SYSTEM_USER_ID, TASKS_COLLECTION

  query: dict = {
    'created_by': SYSTEM_USER_ID,
    'template_id': {'$nin': [None, '']},
  }
  if not include_disabled:
    query['enabled'] = True
  cursor = mongodb_manager.db[TASKS_COLLECTION].find(query)
  out: dict[str, dict] = {}
  best: dict[str, tuple[int, object]] = {}
  async for d in cursor:
    key = d.get('template_id', '')
    if not report_tpl.is_preset_key(key):
      continue
    rank = (0 if d.get('enabled') else 1, d.get('_id'))
    if key not in best or rank < best[key]:
      best[key] = rank
      out[key] = d
  return out


def _run_teaser(r, key: str) -> str:
  """列表摘要。人员报告成功时写本次统计人数；旧记录没有这句时从产物回读。"""
  text = teaser(r.final_reply)
  if not str(key).startswith('personnel__'):
    return text
  status = r.status.value if hasattr(r.status, 'value') else r.status
  if status != 'success':
    return text
  if text.startswith('本次统计人数'):
    return text
  from service.scheduled_task.report.personnel import (
    headcount_excerpt, headcount_from_artifacts,
  )
  counted = headcount_from_artifacts(r.artifact_urls)
  if counted is None:
    return text
  return headcount_excerpt(counted)


def serialize_run(r, *, key: str, preset_name: str, meta: dict) -> dict:
  """运行记录 → 列表项（只回元信息，不回 final_reply）。"""
  return {
    'run_id': r.run_id, 'status': r.status.value, 'triggered_at': r.triggered_at.isoformat(),
    'duration_ms': r.duration_ms, 'error': r.error, 'artifact_urls': r.artifact_urls,
    'preset_key': key,
    'preset_name': preset_name,
    'ticket_name': meta.get('ticket_name', ''),
    'space_label': meta.get('space_label', ''),
    'period_key': r.period_key,
    'period_label': r.period_label or meta.get('period_label', ''),
    'period_type_label': meta.get('period_label', ''),
    'teaser': _run_teaser(r, key),
    'report_navigation': r.report_navigation,
  }


async def collect_presets(
  *, ticket_type: str = '', space: str = '', period: str = '', park: str = '',
  days: int = 0, offset: int = 0, limit: int = 20,
) -> dict:
  """预设清单 + 按期倒序的产出记录（内部格式：runs 带 artifact_urls）。"""
  from models.scheduled_task import _ensure_utc
  from service.scheduled_task import report_templates as report_tpl
  from service.scheduled_task import repository as tasks_repo

  tasks = await preset_tasks()
  presets = []
  keys: list[str] = []
  meta_by_key: dict[str, dict] = {}
  for key, task in sorted(tasks.items()):
    meta = report_tpl.preset_meta(key, task.get('name', ''))
    if not meta:
      continue
    if meta['ticket_type'] == 'supplier':
      continue
    if meta['period'] == 'yearly' and not report_tpl.yearly_enabled():
      continue
    meta_by_key[key] = meta
    if ticket_type and meta['ticket_type'] not in report_tpl.ticket_type_ids(ticket_type):
      continue
    if space and meta['space'] != space:
      continue
    if period and meta['period'] != period:
      continue
    if park and meta['park'] != park:
      continue
    keys.append(key)
    if not task.get('enabled'):
      continue
    presets.append({
      **meta,
      'task_id': task.get('task_id', ''),
      'enabled': bool(task.get('enabled')),
      'next_run_at': _ensure_utc(task.get('next_run_at')),
    })
  task_ids = [t['task_id'] for k, t in tasks.items() if k in keys and t.get('task_id')]
  since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
  runs, total = await tasks_repo.list_runs_for_tasks(
    task_ids, limit=limit, offset=offset, since=since,
  )
  status_counts = await tasks_repo.count_runs_by_status(task_ids, since=since)
  key_of = {t['task_id']: k for k, t in tasks.items() if t.get('task_id')}
  name_of = {k: t.get('name', '') for k, t in tasks.items()}
  runs_out = []
  for r in runs:
    key = r.preset_key or key_of.get(r.task_id, '')
    meta = meta_by_key.get(key) or {}
    runs_out.append(serialize_run(
      r, key=key, preset_name=name_of.get(key, ''), meta=meta,
    ))
  return {'presets': presets, 'runs': runs_out, 'total': total,
          'status_counts': status_counts, 'meta_by_key': meta_by_key}


async def preset_run_or_404(run_id: str):
  """取预设报告的某次运行；不属于任何预设任务的 run 一律抛 LookupError。"""
  from config.mongodb_conn import mongodb_manager
  from service.scheduled_task import report_templates as report_tpl
  from service.scheduled_task import repository as tasks_repo
  from service.scheduled_task.repository import SYSTEM_USER_ID, TASKS_COLLECTION

  run = await tasks_repo.get_run(run_id)
  if not run:
    raise LookupError('运行记录不存在')
  task = await mongodb_manager.db[TASKS_COLLECTION].find_one({
    'task_id': run.task_id, 'created_by': SYSTEM_USER_ID,
  })
  if not task or not report_tpl.is_preset_key(task.get('template_id') or ''):
    raise LookupError('运行记录不存在')
  return run, task
