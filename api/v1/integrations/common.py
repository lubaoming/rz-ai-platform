"""对外集成接口的统一响应信封与错误形态（只作用于 `/api/v1/integrations/`）。

成功：`{"ok": true, "data": ...}`
错误：`{"ok": false, "error": {"code": "...", "message": "..."}}`，状态码由 code 决定。
不改 `main.py` 的全局异常处理，避免影响内部接口。
"""

import functools
import logging

from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

STATUS_BY_CODE = {
  'unauthorized': 401,
  'disabled': 404,
  'invalid_param': 400,
  'not_found': 404,
  'conflict': 409,
  'upstream_unavailable': 502,
  'internal': 500,
}


class IntegrationError(Exception):
  """业务错误：由 `handle_errors` 转成统一错误信封。"""

  def __init__(self, code: str, message: str, status: int | None = None):
    super().__init__(message)
    self.code = code
    self.message = message
    self.status = status or STATUS_BY_CODE.get(code, 400)


def error_response(code: str, message: str, status: int | None = None) -> JSONResponse:
  return JSONResponse(
    {'ok': False, 'error': {'code': code, 'message': message}},
    status_code=status or STATUS_BY_CODE.get(code, 400),
  )


def ok(data) -> dict:
  return {'ok': True, 'data': data}


def handle_errors(fn):
  """路由包装：IntegrationError / 未捕获异常 → 统一错误信封；返回值自动套 `ok`。"""

  @functools.wraps(fn)
  async def wrapper(*args, **kwargs):
    try:
      result = await fn(*args, **kwargs)
      if hasattr(result, 'status_code'):
        return result
      return ok(result)
    except IntegrationError as e:
      return error_response(e.code, e.message, e.status)
    except Exception:
      logger.exception('Integration API 未捕获异常: %s', fn.__name__)
      return error_response('internal', '服务内部错误')

  return wrapper
