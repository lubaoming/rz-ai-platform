"""对外集成接口独立入口（独立容器 rz-integrations，只挂 /api/v1/integrations/）。

与 `main.py` 同仓库同镜像：只组装集成命名空间需要的部分（Mongo/Redis + 鉴权中间件 +
集成路由 + 轻量健康检查），不含 scheduler / agent / 通道 / 权限初始化 / 技能快照 / warmup，
后端重启/升级不影响对外接口。红外未完成任务在启动时自动续跑（跳过已完成、不重复计数）。
"""

import os
import sys

# 确保项目根目录在 sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import logging
from contextlib import asynccontextmanager

from config.logger_config import setup_logging
setup_logging(level='INFO')

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from config.settings import settings
from config.mongodb_conn import mongodb_manager
from config.redis_conn import redis_manager
from config.trace_id import TraceIdMiddleware
from middleware.auth_middleware import AuthMiddleware

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
  logger.info('启动集成接口服务 v%s', settings.VERSION)

  try:
    mongodb_manager.connect()
  except Exception as e:
    logger.warning('MongoDB 连接失败: %s', e)
  try:
    redis_manager.connect()
  except Exception as e:
    logger.warning('Redis 连接失败: %s', e)

  if settings.INTEGRATION_API_ENABLED and settings.INFRARED_QUALITY_ENABLED:
    try:
      from service.infrared_quality import integration_jobs
      n = await integration_jobs.resume_pending()
      logger.info('集成红外任务续跑：%s 个', n)
    except Exception as e:
      logger.warning('集成红外任务续跑失败: %s', e)

  yield

  try:
    from service.infrared_quality import integration_jobs
    await integration_jobs.shutdown()
  except Exception as e:
    logger.warning('集成红外任务关闭异常: %s', e)
  mongodb_manager.close()
  redis_manager.close()
  logger.info('集成接口服务关闭')


app = FastAPI(
  title=f'{settings.PROJECT_NAME} Integrations',
  version=settings.VERSION,
  lifespan=lifespan,
)

origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(',') if o.strip()]
if not origins or origins == ['*']:
  origins = ['*']
  allow_creds = False
else:
  allow_creds = True

app.add_middleware(
  CORSMiddleware,
  allow_origins=origins,
  allow_credentials=allow_creds,
  allow_methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
  allow_headers=['Authorization', 'Content-Type', 'X-Trace-Id', 'X-API-Key', 'X-Caller'],
)

app.add_middleware(AuthMiddleware)
app.add_middleware(TraceIdMiddleware)


@app.get('/api/v1/health')
async def health():
  """轻量探活（Dockerfile HEALTHCHECK）：只查 Mongo + Redis。"""
  checks = {}
  ok = True

  try:
    await mongodb_manager.client.server_info()
    checks['mongodb'] = 'ok'
  except Exception as e:
    checks['mongodb'] = str(e)
    ok = False

  try:
    redis_manager.client.ping()
    checks['redis'] = 'ok'
  except Exception as e:
    checks['redis'] = str(e)
    ok = False

  return {
    'ok': ok,
    'name': settings.PROJECT_NAME,
    'version': settings.VERSION,
    'checks': checks,
  }


from api.v1.integrations import router as integrations_router
app.include_router(integrations_router, prefix='/api/v1')


if __name__ == '__main__':
  uvicorn.run(
    'integrations_main:app',
    host=settings.HOST,
    port=settings.PORT,
    workers=1,
    log_level='info',
    reload=False,
  )
