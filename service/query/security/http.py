"""安防平台 HTTP 层：AK/SK 签名 + 错误码映射 + 超时/TLS。

只做「一次带签名的 HTTP 调用」；实例选择在 config.py、字段映射在 client/endpoints。
海康成功返回 `{"code":"0","msg":"SUCCESS","data":{...}}`，本模块把 `data` 交给上层，
非 0 的 code / 网关错误统一抛 `SecurityError`（消息面向模型，可读且带下一步）。

签名路径要点：`base_url` 含网关前缀（如 `https://host/artemis`），待签 path 必须
**带上前缀**（`/artemis/api/...`），否则服务端验签失败。
"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import urlparse

import httpx

from service.query.security.config import Instance
from service.query.security.signing import build_path, build_signed_headers

logger = logging.getLogger(__name__)

# 常见错误码 → 中文下一步（服务端有时会回显期望的签名串，一并放进错误消息便于排障）
_ERROR_HINTS = {
  '0x02401003': '签名错误（AK/SK 不匹配，或本机与平台时间偏差过大）',
  '0x00072001': '缺少必填参数',
  '0x00000001': '参数错误（检查请求体字段与类型）',
  '0x10010000': '应用无权访问该接口（检查海康 app 授权）',
}


class SecurityError(Exception):
  """安防平台调用失败（消息面向模型，可读且带下一步）。"""


# 瞬态网络错误：只读幂等接口重试 2 次（退避 1s/2s）；业务错误码与 4xx 不重试
_TRANSIENT_ERRORS = (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError)
_RETRY_BACKOFF = (1.0, 2.0)
_sleep = asyncio.sleep  # 测试可 patch


def _describe_request_error(e: Exception, timeout_s: float) -> str:
  """httpx 0.28 的超时异常 str(e) 为空，这里补上异常类型与超时时长。"""
  if isinstance(e, httpx.TimeoutException):
    return f'请求超时（{timeout_s:.0f}s，{type(e).__name__}）'
  return f'{type(e).__name__}: {str(e) or repr(e)}'


def _gateway_prefix(base_url: str) -> str:
  """base_url 的路径部分即网关前缀（如 `/artemis`）；无则空串。"""
  return (urlparse(base_url).path or '').rstrip('/')


def _error_message(payload: dict, status: int) -> str:
  code = str(payload.get('code') or '')
  msg = str(payload.get('msg') or payload.get('message') or '')[:300]
  hint = _ERROR_HINTS.get(code)
  if hint:
    return f'安防平台返回错误 {code}：{hint}（原始信息：{msg}）'
  return f'安防平台返回错误 {code or status}：{msg or "未知错误"}'


async def post(instance: Instance, path: str, body: dict | None = None) -> dict:
  """POST 一个接口，返回响应里的 `data`（dict）。

  失败统一抛 SecurityError；404 明确提示「路径不存在 / 该园区可能未授权该模块」。
  """
  url = f'{instance.base_url}{path}'
  sign_path = _gateway_prefix(instance.base_url) + path
  raw = json.dumps(body or {}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
  headers = build_signed_headers(
    'POST', sign_path, raw,
    ak=instance.app_key, sk=instance.app_secret,
  )
  timeout_s = float(instance.timeout)
  timeout = httpx.Timeout(timeout_s, connect=5.0)
  resp = None
  for attempt in range(len(_RETRY_BACKOFF) + 1):
    try:
      async with httpx.AsyncClient(timeout=timeout, verify=instance.verify_tls) as client:
        resp = await client.post(url, content=raw, headers=headers)
      break
    except httpx.RequestError as e:
      if isinstance(e, _TRANSIENT_ERRORS) and attempt < len(_RETRY_BACKOFF):
        delay = _RETRY_BACKOFF[attempt]
        logger.warning(
          '安防平台请求失败（%s，%s），%.0fs 后重试 %d/%d：%s',
          instance.name, path, delay, attempt + 1, len(_RETRY_BACKOFF), e,
        )
        await _sleep(delay)
        continue
      raise SecurityError(
        f'安防平台不可达（{instance.name}）：{_describe_request_error(e, timeout_s)}'
      ) from e
  assert resp is not None

  try:
    payload = resp.json()
  except ValueError:
    if resp.status_code == 404:
      raise SecurityError(
        f'接口路径不存在（{instance.name} 可能未授权该模块或平台版本不支持）：{path}'
      )
    raise SecurityError(
      f'安防平台返回非 JSON（HTTP {resp.status_code}，园区 {instance.name}）：'
      f'{resp.text[:200]}'
    )

  if not isinstance(payload, dict):
    raise SecurityError(f'安防平台返回格式异常（园区 {instance.name}）')

  code = str(payload.get('code') if payload.get('code') is not None else '')
  if code != '0':
    # 签名错误时服务端常在 msg 里回显期望串，保留完整 msg（已在 _error_message 截断）
    raise SecurityError(_error_message(payload, resp.status_code))

  data = payload.get('data')
  if data is None:
    return {}
  if isinstance(data, dict):
    return data
  return {'data': data}


async def get_bytes(instance: Instance, url: str) -> bytes:
  """取二进制（L2 抓拍/取图）。绝对 URL（含预签名 token）直连，否则按签名 GET。"""
  parsed = urlparse(url)
  if parsed.scheme in ('http', 'https') and parsed.netloc:
    target, headers = url, {}
  else:
    target = f'{instance.base_url}{url}'
    sign_path = build_path(_gateway_prefix(instance.base_url) + url)
    headers = build_signed_headers(
      'GET', sign_path, None,
      ak=instance.app_key, sk=instance.app_secret,
    )

  timeout_s = float(instance.timeout) + 10.0
  timeout = httpx.Timeout(timeout_s, connect=5.0)
  resp = None
  for attempt in range(len(_RETRY_BACKOFF) + 1):
    try:
      async with httpx.AsyncClient(timeout=timeout, verify=instance.verify_tls) as client:
        resp = await client.get(target, headers=headers)
      break
    except httpx.RequestError as e:
      if isinstance(e, _TRANSIENT_ERRORS) and attempt < len(_RETRY_BACKOFF):
        delay = _RETRY_BACKOFF[attempt]
        logger.warning(
          '安防平台取图失败（%s），%.0fs 后重试 %d/%d：%s',
          instance.name, delay, attempt + 1, len(_RETRY_BACKOFF), e,
        )
        await _sleep(delay)
        continue
      raise SecurityError(
        f'安防平台取图失败（{instance.name}）：{_describe_request_error(e, timeout_s)}'
      ) from e
  assert resp is not None
  if resp.status_code >= 400:
    raise SecurityError(
      f'安防平台取图失败（园区 {instance.name}，HTTP {resp.status_code}）'
    )
  return resp.content
