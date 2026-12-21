"""对外集成接口：红外图片质量检测（上传图片 → 异步判定 → 轮询结果）。"""

import shutil

from fastapi import APIRouter, File, UploadFile
from fastapi.responses import JSONResponse

from api.v1.integrations.common import IntegrationError, handle_errors, ok
from config.settings import settings
from service.infrared_quality import integration_jobs

router = APIRouter(prefix='/infrared')

_READ_CHUNK = 1024 * 1024


def _save_dir(job_id: str):
  path = integration_jobs.job_dir(job_id)
  path.mkdir(parents=True, exist_ok=True)
  return path


async def _save_uploads(job_id: str, files: list[UploadFile]) -> list[tuple[str, str]]:
  """按上传顺序落盘为 `{idx:04d}{ext}`（顺序命名规避同名文件塌缩）。"""
  max_mb = settings.INTEGRATION_API_INFRARED_MAX_IMAGE_MB
  max_bytes = max_mb * 1024 * 1024
  directory = _save_dir(job_id)
  saved: list[tuple[str, str]] = []
  try:
    for idx, upload in enumerate(files):
      original = upload.filename or f'image-{idx + 1}'
      ctype = (upload.content_type or '').lower()
      if not ctype.startswith('image/'):
        raise IntegrationError('invalid_param',
                               f'仅支持图片文件（image/*）：{original}')
      dest = directory / f'{idx:04d}{integration_jobs.safe_ext(original)}'
      size = 0
      with open(dest, 'wb') as out:
        while True:
          chunk = await upload.read(_READ_CHUNK)
          if not chunk:
            break
          size += len(chunk)
          if size > max_bytes:
            raise IntegrationError(
              'invalid_param', f'单张图片不能超过 {max_mb}MB：{original}')
          out.write(chunk)
      if size == 0:
        raise IntegrationError('invalid_param', f'图片为空：{original}')
      saved.append((original, str(dest)))
  except Exception:
    shutil.rmtree(directory, ignore_errors=True)
    raise
  return saved


@router.post('/jobs')
@handle_errors
async def create_infrared_job(files: list[UploadFile] = File(default=[])):
  if not settings.INFRARED_QUALITY_ENABLED:
    raise IntegrationError('disabled', '红外质量检测未开启')
  max_files = settings.INTEGRATION_API_INFRARED_MAX_FILES
  if not files or len(files) > max_files:
    raise IntegrationError('invalid_param', f'文件数量需为 1~{max_files} 张')
  job_id = integration_jobs.new_job_id()
  saved = await _save_uploads(job_id, files)
  await integration_jobs.create_job(job_id, saved)
  integration_jobs.schedule(job_id)
  data = ok({'job_id': job_id, 'status': 'queued', 'file_count': len(saved)})
  return JSONResponse(data, status_code=202)


@router.get('/jobs/{job_id}')
@handle_errors
async def get_infrared_job(job_id: str):
  doc = await integration_jobs.get_job(job_id)
  if not doc:
    raise IntegrationError('not_found', '任务不存在')
  return integration_jobs.public_job(doc)
