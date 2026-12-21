"""对外集成接口：分析报告拉取（预设清单、产出记录、产物文件流）。

读的是与内部 `/api/v1/scheduled-tasks/presets*` 同一份数据与口径（见
`service/scheduled_task/report_views.py`）；这里只做响应形态转换 —— 不暴露
会话级 `artifact_urls`，改写成集成命名空间下的下载地址。
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

from api.v1.integrations.common import IntegrationError, handle_errors
from service.scheduled_task import report_templates as report_tpl
from service.scheduled_task import report_views
from service.scheduled_task import repository as tasks_repo

router = APIRouter(prefix='/reports')

_ARTIFACT_MARKER = '/artifacts/'


def _artifact_filename(url: str) -> str:
  idx = (url or '').find(_ARTIFACT_MARKER)
  if idx < 0:
    return ''
  rest = url[idx + len(_ARTIFACT_MARKER):].split('?', 1)[0]
  segs = rest.split('/')
  if len(segs) < 2 or not segs[-1] or segs[-1] in ('.', '..'):
    return ''
  return segs[-1]


def _artifacts(run_id: str, preset_name: str, urls: list[str]) -> list[dict]:
  out = []
  for url in urls or []:
    filename = _artifact_filename(url)
    if not filename:
      continue
    out.append({
      'filename': filename,
      'download_name': report_views.download_name(
        {'name': preset_name}, filename, Path(filename)),
      'download_url': f'/api/v1/integrations/reports/runs/{run_id}/artifacts/{filename}',
    })
  return out


@router.get('/presets')
@handle_errors
async def list_presets(
  ticket_type: str = '', space: str = '', period: str = '', park: str = '',
  days: int = 0, offset: int = 0, limit: int = 20,
):
  if offset < 0:
    raise IntegrationError('invalid_param', 'offset 不能小于 0')
  if limit < 1 or limit > 200:
    raise IntegrationError('invalid_param', 'limit 需在 1~200 之间')
  if days < 0 or days > 3650:
    raise IntegrationError('invalid_param', 'days 需在 0~3650 之间')
  data = await report_views.collect_presets(
    ticket_type=ticket_type, space=space, period=period, park=park,
    days=days, offset=offset, limit=limit,
  )
  data.pop('meta_by_key', None)
  for run in data['runs']:
    runs_urls = run.pop('artifact_urls', None) or []
    run['artifacts'] = _artifacts(run['run_id'], run.get('preset_name', ''), runs_urls)
  return data


@router.get('/runs/{run_id}')
@handle_errors
async def get_run(run_id: str):
  try:
    run, task = await report_views.preset_run_or_404(run_id)
  except LookupError:
    raise IntegrationError('not_found', '运行记录不存在')
  key = task.get('template_id') or run.preset_key or ''
  meta = report_tpl.preset_meta(key, task.get('name', '')) or {}
  preset_name = task.get('name') or meta.get('name', '')
  return {
    'run_id': run.run_id,
    'preset_key': key,
    'preset_name': preset_name,
    'ticket_name': meta.get('ticket_name', ''),
    'space_label': meta.get('space_label', ''),
    'period_key': run.period_key,
    'period_label': run.period_label or meta.get('period_label', ''),
    'status': run.status.value,
    'triggered_at': run.triggered_at.isoformat(),
    'duration_ms': run.duration_ms,
    'error': run.error,
    'artifacts': _artifacts(run.run_id, preset_name, run.artifact_urls),
  }


@router.get('/runs/{run_id}/artifacts/{filename}')
@handle_errors
async def download_artifact(run_id: str, filename: str):
  try:
    run, task = await report_views.preset_run_or_404(run_id)
  except LookupError:
    raise IntegrationError('not_found', '运行记录不存在')
  path = tasks_repo.resolve_artifact_path(run, filename)
  if path is None:
    raise IntegrationError('not_found', '产物不存在')
  return FileResponse(
    path,
    filename=report_views.download_name(task, filename, path),
    headers={'Cache-Control': 'no-store, max-age=0'},
  )
