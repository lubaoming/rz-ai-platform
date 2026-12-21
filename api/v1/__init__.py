from fastapi import APIRouter
from config.settings import settings
from api.v1.health import router as health_router
from api.v1.auth import router as auth_router
from api.v1.admin import router as admin_router
from api.v1.rag import router as rag_router
from api.v1.chat import router as chat_router
from api.v1.risk import router as risk_router
from api.v1.video import router as video_router
from api.v1.stats import router as stats_router
from api.v1.feedback import router as feedback_router
from api.v1.scheduled_tasks import router as scheduled_tasks_router
from api.v1.feishu import router as feishu_router
from api.v1.feishu_risk import router as feishu_risk_router
from api.v1.wechat import router as wechat_router
from api.v1.skills import router as skills_router
from api.v1.tools import router as tools_router
from api.v1.integrations import router as integrations_router

api_v1_router = APIRouter(prefix='/api/v1')
api_v1_router.include_router(health_router, tags=['health'])
api_v1_router.include_router(auth_router, tags=['auth'])
api_v1_router.include_router(admin_router, tags=['admin'])
api_v1_router.include_router(rag_router, tags=['rag'])
api_v1_router.include_router(chat_router, tags=['chat'])
api_v1_router.include_router(risk_router, tags=['risk'])
api_v1_router.include_router(video_router, tags=['video'])
api_v1_router.include_router(stats_router, tags=['stats'])
api_v1_router.include_router(feedback_router, tags=['feedback'])
api_v1_router.include_router(scheduled_tasks_router, tags=['scheduled-tasks'])
api_v1_router.include_router(feishu_router, tags=['feishu'])
api_v1_router.include_router(feishu_risk_router, tags=['feishu-risk'])
api_v1_router.include_router(wechat_router, tags=['wechat'])
api_v1_router.include_router(skills_router, tags=['skills'])
api_v1_router.include_router(tools_router, tags=['tools'])
api_v1_router.include_router(integrations_router, tags=['integrations'])

if settings.AGENT_ENABLED:
  from api.v1.agent import router as agent_router
  api_v1_router.include_router(agent_router, tags=['agent'])

# 对话窗口「讲解视频」（独立于表单页视频功能）：仅 VIDEO_AGENT_ENABLED 时挂载；
# 关闭时连路由都不注册，行为与改动前完全一致。
if settings.VIDEO_AGENT_ENABLED:
  from api.v1.agent_video import router as agent_video_router
  api_v1_router.include_router(agent_video_router, tags=['agent-video'])
