"""对外集成接口命名空间（静态 API Key 鉴权，见 middleware/auth_middleware.py）。"""

from fastapi import APIRouter

from api.v1.integrations import infrared, reports

router = APIRouter(prefix='/integrations')
router.include_router(infrared.router)
router.include_router(reports.router)
