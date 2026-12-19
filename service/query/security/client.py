"""安防平台统一调用客户端：实例选择 + 名称解析 + 参数归一 + 分发到 L1/L2/L3。

共用口径（详见 docs/features/security-hikvision-integration.md）：
- **每园区独立实例**：先 `config.resolve(params.pop('instance'))` 拿到该园区的
  base_url + AK/SK，之后这次调用所有请求都在**同一个园区内**完成；同一接口在某园区
  404 时报「该园区未授权」，**不跨园区重试**（凭据与授权各自独立）。
- **名称解析「不猜」**：门/人/监控点/区域名称先解析到唯一对象；0 命中报错并列候选，
  多命中列候选让模型细化，绝不默认挑一个（对齐 dcim_meta 的 `_resolve_space_guid`）。
- **时间归一**：接受 `YYYY-MM-DD`（整天）或 ISO8601，统一 `+08:00`；默认今天 00:00 ~ 现在。
- **统一返回**：列表能力回 `records/total/total_page/page_no/page_size/instance`，并回显
  已解析的筛选项（如 `resolved_door`）；`total` 键落在 tools_factory 的 `_TOTAL_KEYS`。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from config.settings import settings
from service.query.security import config, endpoints, http, media, vision
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8))
_DATE_ONLY = re.compile(r'^\d{4}-\d{2}-\d{2}$')

# 分析沙箱按 AGENT_ANALYSIS_PAGE_SIZE(500) 拉全量；这里只做防呆上限，不回钳到 20
_PAGE_MAX = 1000
_SCAN_PAGE_SIZE = 100   # 名称解析逐页扫描的页大小
_SCAN_MAX_PAGES = 40    # 名称解析最多扫 4000 条（监控点 1824 / 人员 895 都覆盖）

# 海康响应里记录 id / 名称的候选键（不同接口字段名不一致，按顺序取第一个非空）
_ID_KEYS = (
  'indexCode', 'doorIndexCode', 'cameraIndexCode', 'personId',
  'regionIndexCode', 'orgIndexCode', 'svrIndexCode', 'deviceIndexCode',
)
_NAME_KEYS = (
  'name', 'doorName', 'cameraName', 'personName', 'orgName',
  'regionName', 'srcName', 'acsDeviceName', 'deviceName',
)
_ONLINE_KEYS = ('online', 'isOnline', 'onlineStatus', 'status')
_TRUTHY = ('1', 'true', 'yes', 'y', 'on', '在线', '是')
_FALSY = ('0', 'false', 'no', 'n', 'off', '离线', '否', '')


def _truthy(value) -> bool:
  return str(value).strip().lower() in _TRUTHY


def _int(params: dict, key: str, default: int) -> int:
  raw = params.pop(key, '')
  if raw in (None, ''):
    return default
  try:
    return int(str(raw).strip())
  except ValueError as e:
    raise SecurityError(f'参数 {key} 应为整数，收到「{raw}」') from e


def _page(params: dict) -> tuple[int, int]:
  page_no = max(1, _int(params, 'page_no', 1))
  page_size = _int(params, 'page_size', 20)
  if page_size < 1:
    page_size = 20
  if page_size > _PAGE_MAX:
    raise SecurityError(f'page_size 过大（最多 {_PAGE_MAX}），请分页或走 analysis_load')
  return page_no, page_size


def _parse_time(raw: str) -> tuple[datetime, bool]:
  """把日期/ISO 串解析成带 +08:00 的 datetime；第二项表示是否「只有日期」。"""
  text = (raw or '').strip().replace('/', '-').replace('Z', '+00:00')
  date_only = _DATE_ONLY.fullmatch(text) is not None
  try:
    dt = datetime.fromisoformat(text)
  except ValueError as e:
    raise SecurityError(
      f'时间格式无法解析：「{raw}」（支持 YYYY-MM-DD 或 ISO8601）'
    ) from e
  if dt.tzinfo is None:
    dt = dt.replace(tzinfo=_TZ)
  else:
    dt = dt.astimezone(_TZ)
  return dt, date_only


def _window(params: dict) -> tuple[str, str]:
  """归一 start_time/end_time；缺省今天 00:00 ~ 现在；只给日期的 end 取当天 23:59:59。"""
  now = datetime.now(_TZ)
  start_raw = (params.pop('start_time', '') or '').strip()
  end_raw = (params.pop('end_time', '') or '').strip()
  if start_raw:
    start, _ = _parse_time(start_raw)
  else:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
  if end_raw:
    end, end_date_only = _parse_time(end_raw)
    if end_date_only:
      end = end.replace(hour=23, minute=59, second=59)
  else:
    end = now
  if start > end:
    raise SecurityError(
      f'开始时间({start.isoformat()})晚于结束时间({end.isoformat()})，请检查'
    )
  return start.isoformat(timespec='seconds'), end.isoformat(timespec='seconds')


_CAMERA_SPLIT = re.compile(r'[,，、;；]+')


def _split_cameras(raw) -> list[str]:
  """把 cameras 参数拆成去重后的监控点名列表（支持逗号/顿号/分号或数组）。"""
  if isinstance(raw, (list, tuple)):
    parts = [str(x) for x in raw]
  else:
    parts = _CAMERA_SPLIT.split(str(raw or ''))
  out: list[str] = []
  for part in parts:
    name = part.strip()
    if name and name not in out:
      out.append(name)
  return out


def _hik_time(dt: datetime) -> str:
  """海康 playbackURLs 要求带毫秒（缺 .000 报 0x00072003）。"""
  return dt.astimezone(_TZ).strftime('%Y-%m-%dT%H:%M:%S.000+08:00')


def _window_dt(params: dict) -> tuple[datetime, datetime]:
  """同 _window，但返回 datetime（回放/分析需要精确时长与海康时间格式）。"""
  start_iso, end_iso = _window(params)
  start, _ = _parse_time(start_iso)
  end, _ = _parse_time(end_iso)
  return start, end


async def _emit_progress(message: str) -> None:
  """推进度事件防长等待被事件超时/网关读超时掐断（无 agent 上下文时静默跳过）。"""
  try:
    from langchain_core.callbacks import adispatch_custom_event

    await adispatch_custom_event(
      'security_clip_status', {'tool': 'security', 'message': message},
    )
  except Exception:
    pass


@asynccontextmanager
async def _progress_heartbeat(message: str):
  """长等待期间每 5s 推一次进度心跳（无 _clip_batch 心跳的路径用）。"""
  async def beat() -> None:
    while True:
      await asyncio.sleep(5)
      await _emit_progress(message)

  task = asyncio.create_task(beat())
  try:
    yield
  finally:
    task.cancel()
    try:
      await task
    except asyncio.CancelledError:
      pass


def _parse_segment_list(raw) -> list[tuple[datetime, datetime]]:
  """解析 segments 参数（JSON 字符串或 list），每项 {start_time, end_time}。"""
  items = raw
  if isinstance(raw, str):
    try:
      items = json.loads(raw)
    except ValueError as e:
      raise SecurityError(f'segments 不是合法 JSON：{str(raw)[:100]}') from e
  if not isinstance(items, (list, tuple)) or not items:
    raise SecurityError('segments 应为非空数组，每项 {start_time, end_time}')
  pairs: list[tuple[datetime, datetime]] = []
  for i, item in enumerate(items, 1):
    if not isinstance(item, dict):
      raise SecurityError(f'segments 第 {i} 项应为 {{start_time, end_time}} 对象')
    start_raw = str(item.get('start_time') or '').strip()
    end_raw = str(item.get('end_time') or '').strip()
    if not start_raw or not end_raw:
      raise SecurityError(f'segments 第 {i} 项缺少 start_time 或 end_time')
    start, _ = _parse_time(start_raw)
    end, end_date_only = _parse_time(end_raw)
    if end_date_only:
      end = end.replace(hour=23, minute=59, second=59)
    if end <= start:
      raise SecurityError(f'segments 第 {i} 项结束时间必须晚于开始时间')
    pairs.append((start, end))
  return pairs


def _split_span(
  start: datetime, total_seconds: int, chunk_seconds: int,
) -> list[tuple[datetime, datetime]]:
  """把 [start, start+total_seconds) 按 chunk_seconds 切成连续片段。"""
  if total_seconds < 1:
    raise SecurityError('total_seconds 必须大于 0 秒')
  pairs: list[tuple[datetime, datetime]] = []
  offset = 0
  while offset < total_seconds:
    size = min(chunk_seconds, total_seconds - offset)
    pairs.append((
      start + timedelta(seconds=offset),
      start + timedelta(seconds=offset + size),
    ))
    offset += size
  return pairs


def _pick(rec: dict, keys: tuple[str, ...]):
  for key in keys:
    value = rec.get(key)
    if value not in (None, ''):
      return value
  return None


def _rec_id(rec: dict):
  return _pick(rec, _ID_KEYS)


def _rec_name(rec: dict) -> str:
  value = _pick(rec, _NAME_KEYS)
  return '' if value is None else str(value)


def _norm(name: str) -> str:
  text = unicodedata.normalize('NFKC', name or '')
  return ''.join(text.split()).lower()


def _strip_ws(name: str) -> str:
  """NFKC + 去掉所有空白（保留大小写）：海康 name 过滤字面包含、不忽略空格。"""
  return ''.join(unicodedata.normalize('NFKC', name or '').split())


def _records(data, key: str) -> list[dict]:
  """从响应 data 里摘记录列表（顶层数组 / key / 常见包裹 / 嵌套一层 data）。"""
  if isinstance(data, list):
    return [x for x in data if isinstance(x, dict)]
  if not isinstance(data, dict):
    return []
  direct = data.get(key)
  if isinstance(direct, list):
    return [x for x in direct if isinstance(x, dict)]
  for alt in ('list', 'records', 'rows', 'data'):
    value = data.get(alt)
    if isinstance(value, list):
      return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
      inner = _records(value, key)
      if inner:
        return inner
  return []


def _total(data, records: list[dict]) -> int:
  if isinstance(data, dict):
    for key in ('total', 'totalCount', 'pageCounts', 'count'):
      value = data.get(key)
      if value is not None:
        try:
          return int(value)
        except (TypeError, ValueError):
          continue
  return len(records)


def _list_result(data, key, page_no, page_size, inst, extra=None) -> dict:
  records = _records(data, key)
  total = _total(data, records)
  out = {
    'records': records,
    'total': total,
    'total_page': (total + page_size - 1) // page_size if page_size else 1,
    'page_no': page_no,
    'page_size': page_size,
    'instance': inst.name,
  }
  if extra:
    out.update(extra)
  return out


async def _scan_once(
  inst, path: str, name_field: str, name: str, extra_body: dict | None,
) -> list[dict]:
  collected: list[dict] = []
  total = None
  for page in range(1, _SCAN_MAX_PAGES + 1):
    body: dict = {'pageNo': page, 'pageSize': _SCAN_PAGE_SIZE}
    if extra_body:
      body.update(extra_body)
    if name_field and name:
      body[name_field] = name
    data = await http.post(inst, path, body)
    recs = _records(data, 'list')
    if not recs:
      break
    collected.extend(recs)
    if total is None:
      total = _total(data, recs)
    if len(recs) < _SCAN_PAGE_SIZE:
      break
    if total is not None and len(collected) >= total:
      break
  return collected


async def _scan(
  inst, path: str, name_field: str, name: str,
  extra_body: dict | None = None,
) -> list[dict]:
  """按名称关键词逐页扫描，直到扫完或达上限（服务端若不支持按名筛则靠这里本地过滤）。

  海康若干 search 接口的 name 过滤是字面包含、不忽略空格（模型常把
  「508机房」写成「508 机房」）→ 首轮 0 条时用去空白后的关键词再扫一轮。
  """
  records = await _scan_once(inst, path, name_field, name, extra_body)
  if records or not (name_field and name):
    return records
  stripped = _strip_ws(name)
  if not stripped or stripped == name:
    return records
  return await _scan_once(inst, path, name_field, stripped, extra_body)


async def _ledger_resolve(inst, path: str, name: str, label: str) -> dict | None:
  """台账优先按名称解析（命中直接返回；无快照/0 命中返回 None 回退实时扫描）。"""
  from service.query.security import topology

  kind = topology.ledger_kind_for_path(path)
  if not kind:
    return None
  try:
    return await topology.resolve_from_ledger(inst, kind, name, label)
  except SecurityError:
    raise
  except Exception as e:
    logger.warning(
      'security 台账解析异常，回退实时扫描（%s/%s）: %s', inst.name, kind, e,
    )
    return None


async def _resolve_one(
  inst, path: str, name_field: str, name: str, label: str,
  extra_body: dict | None = None,
) -> dict:
  """名称 → 唯一对象；0/多命中报错并列候选，不猜。"""
  hit = await _ledger_resolve(inst, path, name, label)
  if hit is not None:
    return hit
  records = await _scan(inst, path, name_field, name, extra_body)
  target = _norm(name)
  exact = [r for r in records if _norm(_rec_name(r)) == target]
  if len(exact) == 1:
    return exact[0]
  if not exact and len(records) == 1:
    return records[0]
  if not records:
    logger.warning('security %s「%s」未找到（园区 %s）', label, name, inst.name)
    hint = '，可先用 security.query_cameras 按关键词确认名称原文' if label == '监控点' else ''
    raise SecurityError(f'未找到{label}「{name}」（园区 {inst.name}）{hint}')
  if not exact:
    partial = []
    if target:
      for r in records:
        cand = _norm(_rec_name(r))
        if cand and (cand in target or target in cand):
          partial.append(r)
    if len(partial) == 1:
      return partial[0]
    if partial:
      records = partial
  candidates = exact if exact else records
  names = '、'.join(_rec_name(r) or str(_rec_id(r) or '?') for r in candidates[:10])
  logger.warning(
    'security %s「%s」匹配到多个候选（园区 %s）：%s', label, name, inst.name, names,
  )
  raise SecurityError(
    f'{label}「{name}」匹配到多个候选，请写更精确的名称（园区 {inst.name}）：{names}'
  )


def _online_flag(rec: dict) -> bool:
  for key in _ONLINE_KEYS:
    if key in rec:
      value = rec[key]
      if isinstance(value, bool):
        return value
      text = str(value).strip().lower()
      if text in _TRUTHY:
        return True
      if text in _FALSY:
        return False
      return bool(value)
  return False


async def _online_map(inst) -> dict[str, bool]:
  """拉门禁设备在线状态（按 indexCode → 在线布尔）。"""
  out: dict[str, bool] = {}
  for page in range(1, 11):
    data = await http.post(inst, endpoints.ONLINE_ACS_PATH, {'pageNo': page, 'pageSize': 500})
    recs = _records(data, 'list')
    if not recs:
      break
    for rec in recs:
      rid = _rec_id(rec)
      if rid is not None:
        out[str(rid)] = _online_flag(rec)
    total = _total(data, recs)
    if len(recs) < 500 or (total and page * 500 >= total):
      break
  return out


# ---- 各能力 handler -------------------------------------------------------

async def _query_door_events(inst, params: dict) -> dict:
  start, end = _window(params)
  page_no, page_size = _page(params)
  door = (params.pop('door', '') or '').strip()
  person_name = (params.pop('person_name', '') or '').strip()
  event_type = (params.pop('event_type', '') or '').strip()
  body: dict = {'startTime': start, 'endTime': end, 'pageNo': page_no, 'pageSize': page_size}
  extra: dict = {'start_time': start, 'end_time': end}
  if door:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_doors'].path, 'name', door, '门禁点',
    )
    body['doorIndexCodes'] = [_rec_id(rec)]
    extra['resolved_door'] = _rec_name(rec)
  if person_name:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_persons'].path, 'personName',
      person_name, '人员',
    )
    body['personIds'] = [_rec_id(rec)]
    extra['resolved_person'] = _rec_name(rec)
  if event_type:
    if event_type.isdigit():
      body['eventTypes'] = [int(event_type)]
    else:
      body['eventName'] = event_type
    extra['event_filter'] = event_type
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_door_events'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _query_elevator_events(inst, params: dict) -> dict:
  start, end = _window(params)
  page_no, page_size = _page(params)
  person_name = (params.pop('person_name', '') or '').strip()
  body: dict = {'startTime': start, 'endTime': end, 'pageNo': page_no, 'pageSize': page_size}
  extra: dict = {'start_time': start, 'end_time': end}
  if person_name:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_persons'].path, 'personName',
      person_name, '人员',
    )
    body['personIds'] = [_rec_id(rec)]
    extra['resolved_person'] = _rec_name(rec)
  data = await http.post(
    inst, endpoints.ENDPOINTS['security.query_elevator_events'].path, body,
  )
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _ledger_query(inst, kind: str, **kwargs) -> dict | None:
  """台账查询（有快照走本地过滤分页；无快照/异常返回 None 回退实时接口）。"""
  from service.query.security import topology

  try:
    return await topology.query_ledger(inst, kind, **kwargs)
  except Exception as e:
    logger.warning(
      'security 台账查询异常，回退实时接口（%s/%s）: %s', inst.name, kind, e,
    )
    return None


async def _query_doors(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  page_no, page_size = _page(params)
  result = await _ledger_query(
    inst, 'doors', keyword=keyword, page_no=page_no, page_size=page_size,
  )
  if result is not None:
    return result
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['name'] = keyword
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_doors'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst)


async def _query_acs_devices(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  with_online = _truthy(params.pop('with_online', ''))
  page_no, page_size = _page(params)
  result = await _ledger_query(
    inst, 'acs_devices', keyword=keyword, page_no=page_no, page_size=page_size,
  )
  if result is None:
    body: dict = {'pageNo': page_no, 'pageSize': page_size}
    if keyword:
      body['name'] = keyword
    data = await http.post(inst, endpoints.ENDPOINTS['security.query_acs_devices'].path, body)
    result = _list_result(data, 'list', page_no, page_size, inst)
  if with_online:
    status = await _online_map(inst)
    for rec in result['records']:
      rid = _rec_id(rec)
      online = bool(status.get(str(rid))) if rid is not None else False
      rec['online'] = online
      rec['online_status'] = '在线' if online else '离线'
  return result


async def _query_persons(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  org = (params.pop('org', '') or '').strip()
  page_no, page_size = _page(params)
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['personName'] = keyword
  extra: dict = {}
  if org:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_orgs'].path, 'orgName', org, '组织',
    )
    body['orgIndexCode'] = _rec_id(rec)
    extra['resolved_org'] = _rec_name(rec)
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_persons'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _query_orgs(inst, params: dict) -> dict:
  page_no, page_size = _page(params)
  data = await http.post(
    inst, endpoints.ENDPOINTS['security.query_orgs'].path,
    {'pageNo': page_no, 'pageSize': page_size},
  )
  return _list_result(data, 'list', page_no, page_size, inst)


async def _query_regions(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  page_no, page_size = _page(params)
  result = await _ledger_query(
    inst, 'regions', keyword=keyword, page_no=page_no, page_size=page_size,
  )
  if result is not None:
    return result
  body: dict = {
    'pageNo': page_no, 'pageSize': page_size, 'resourceType': 'region',
  }
  if keyword:
    body['name'] = keyword
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_regions'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst)


async def _query_cameras(inst, params: dict) -> dict:
  from service.query.security import topology

  keyword = (params.pop('keyword', '') or '').strip()
  region = (params.pop('region', '') or '').strip()
  page_no, page_size = _page(params)
  extra: dict = {}
  region_id = None
  region_codes: set[str] | None = None
  if region:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_regions'].path, 'name', region, '区域',
      extra_body={'resourceType': 'region'},
    )
    region_id = _rec_id(rec)
    extra['resolved_region'] = _rec_name(rec)
    try:
      region_codes = await topology.camera_region_filter(inst, region_id)
    except Exception as e:
      logger.warning('security 区域子树展开异常，回退单区域过滤（%s）: %s', inst.name, e)
      region_codes = None
    if region_codes is None:
      region_codes = {str(region_id)} if region_id is not None else set()
  result = await _ledger_query(
    inst, 'cameras', keyword=keyword, page_no=page_no, page_size=page_size,
    region_codes=region_codes, extra=extra,
  )
  if result is not None:
    return result
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['name'] = keyword
  if region:
    body['regionIndexCodes'] = [region_id]
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_cameras'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _resolve_camera(inst, params: dict) -> dict:
  camera = (params.pop('camera', '') or '').strip()
  if not camera:
    raise SecurityError('请提供监控点名称（camera）')
  return await _resolve_one(
    inst, endpoints.ENDPOINTS['security.query_cameras'].path, 'name', camera, '监控点',
  )


async def _get_camera_preview_url(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  protocol = (params.pop('protocol', '') or '').strip() or 'rtsp'
  if protocol not in ('rtsp', 'rtmp', 'hls'):
    raise SecurityError(f'不支持的取流协议「{protocol}」（可选 rtsp/rtmp/hls）')
  body = {
    'cameraIndexCode': _rec_id(rec),
    'streamType': 0,
    'protocol': protocol,
    'transmode': 1,
    'expand': 'streamform=rtp',
  }
  data = await http.post(inst, endpoints.PREVIEW_PATH, body)
  url = data.get('url') or data.get('data') or ''
  if not url:
    raise SecurityError('取流接口未返回播放地址（检查监控点是否在线/平台授权）')
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'protocol': protocol,
    'url': url,
    'instance': inst.name,
  }


async def _capture_camera_snapshot(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  raw, artifact = await media.capture(inst, _rec_id(rec), _rec_name(rec))
  logger.info('security 抓拍 %s/%s -> %s', inst.name, _rec_name(rec), artifact['name'])
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'instance': inst.name,
    'artifacts': [artifact],
    'note': '已抓拍一张当前画面。要展示给用户时用一行 <file url name/> 输出。',
  }


async def _analyze_camera_snapshot(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  question = (params.pop('question', '') or '').strip() or '请描述画面里的内容。'
  raw, artifact = await media.capture(inst, _rec_id(rec), _rec_name(rec))
  answer = await vision.analyze(raw, question)
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'instance': inst.name,
    'question': question,
    'answer': answer,
    'artifacts': [artifact],
    'note': '结论基于本次抓拍的静态画面；需要给用户看图时用一行 <file url name/> 输出。',
  }


async def _query_camera_recordings(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  start, end = _window_dt(params)
  info = await media.playback_info(inst, _rec_id(rec), _hik_time(start), _hik_time(end))
  segments = info['segments']
  logger.info('security 录像查询 %s/%s -> %d 段', inst.name, _rec_name(rec), len(segments))
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'instance': inst.name,
    'start_time': start.isoformat(timespec='seconds'),
    'end_time': end.isoformat(timespec='seconds'),
    'has_recording': bool(segments),
    'records': segments,
    'total': len(segments),
  }


async def _clip_batch(inst, cameras: list[str], action) -> dict:
  """逐路并发录制（一路失败不影响其余），带静态进度心跳。"""
  total = len(cameras)
  done = 0
  results: dict[int, dict] = {}
  await _emit_progress(f'开始录制 {total} 路监控视频…')

  async def run_one(idx: int, cam: str) -> None:
    nonlocal done
    try:
      rec = await _resolve_one(
        inst, endpoints.ENDPOINTS['security.query_cameras'].path, 'name', cam, '监控点',
      )
      outcome = await action(rec)
      results[idx] = {
        'camera': _rec_name(rec),
        'camera_id': _rec_id(rec),
        'status': 'ok',
        **outcome,
      }
    except Exception as e:
      logger.warning('security 录制 %s/%s 失败: %s', inst.name, cam, e)
      results[idx] = {'camera': cam, 'status': 'error', 'error': str(e)}
    finally:
      done += 1
      await _emit_progress(f'视频录制进度（已完成 {done}/{total}）…')

  async def heartbeat() -> None:
    while True:
      await asyncio.sleep(5)
      await _emit_progress(f'正在录制视频（已完成 {done}/{total}）…')

  hb = asyncio.create_task(heartbeat())
  try:
    await asyncio.gather(*(run_one(i, c) for i, c in enumerate(cameras)))
  finally:
    hb.cancel()
    try:
      await hb
    except asyncio.CancelledError:
      pass

  clips = [results[i] for i in range(total)]
  artifacts = [
    a for c in clips if c['status'] == 'ok' for a in c.get('artifacts', [])
  ]
  ok_n = sum(1 for c in clips if c['status'] == 'ok')
  return {
    'instance': inst.name,
    'clips': clips,
    'artifacts': artifacts,
    'note': (
      f'已录制 {ok_n} 路视频（共 {total} 路）。'
      '要展示给用户时对每个 artifact 输出一行 <file url name/>。'
    ),
  }


async def _fetch_recording_clip(inst, params: dict) -> dict:
  cameras = _split_cameras(params.pop('cameras', ''))
  if not cameras:
    raise SecurityError('请提供监控点名称（cameras）')
  limit = max(1, int(settings.SECURITY_CLIP_MAX_SECONDS))
  raw_segments = params.pop('segments', None)
  total_seconds = _int(params, 'total_seconds', 0)
  multi = raw_segments is not None or total_seconds > 0
  max_seconds = _int(params, 'max_seconds', limit if multi else 15)
  if max_seconds < 1:
    raise SecurityError('截取时长必须大于 0 秒')
  if max_seconds > limit:
    raise SecurityError(f'单段录制最长 {limit} 秒，请缩短 max_seconds')

  if raw_segments is not None:
    params.pop('start_time', None)
    params.pop('end_time', None)
    pairs = _parse_segment_list(raw_segments)
  elif total_seconds > 0:
    start_raw = str(params.get('start_time', '') or '').strip()
    end_raw = str(params.get('end_time', '') or '').strip()
    if start_raw:
      start, _ = _parse_time(start_raw)
    else:
      start = datetime.now(_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    if end_raw:
      end, end_date_only = _parse_time(end_raw)
      if end_date_only:
        end = end.replace(hour=23, minute=59, second=59)
      span_end = int((end - start).total_seconds())
      if span_end < 1:
        raise SecurityError('时间窗过短（不足 1 秒）')
      total_seconds = min(total_seconds, span_end)
    params.pop('start_time', None)
    params.pop('end_time', None)
    pairs = _split_span(start, total_seconds, max_seconds)
  else:
    start, end = _window_dt(params)
    span = (end - start).total_seconds()
    if int(min(max_seconds, span)) < 1:
      raise SecurityError('时间窗过短（不足 1 秒）')
    pairs = [(start, end)]

  window = {
    'start': pairs[0][0].isoformat(timespec='seconds'),
    'end': pairs[-1][1].isoformat(timespec='seconds'),
  }

  async def action(rec: dict) -> dict:
    async def one(idx: int, seg_start: datetime, seg_end: datetime) -> dict:
      seconds = int(min(max_seconds, (seg_end - seg_start).total_seconds()))
      if seconds < 1:
        raise SecurityError('时间窗过短（不足 1 秒）')
      _raw, artifact = await media.fetch_clip(
        inst, _rec_id(rec), _rec_name(rec),
        _hik_time(seg_start), _hik_time(seg_end), seconds,
      )
      logger.info(
        'security 回放片段 %s/%s[%d/%d] -> %s',
        inst.name, _rec_name(rec), idx + 1, len(pairs), artifact['name'],
      )
      return {
        'status': 'ok',
        'index': idx + 1,
        'start': seg_start.isoformat(timespec='seconds'),
        'end': seg_end.isoformat(timespec='seconds'),
        'seconds': seconds,
        'artifacts': [artifact],
      }

    outcomes = await asyncio.gather(
      *(one(i, s, e) for i, (s, e) in enumerate(pairs)),
      return_exceptions=True,
    )
    seg_rows: list[dict] = []
    for i, outcome in enumerate(outcomes):
      if isinstance(outcome, Exception):
        logger.warning(
          'security 回放片段 %s/%s 第 %d 段失败: %s',
          inst.name, _rec_name(rec), i + 1, outcome,
        )
        seg_rows.append({
          'index': i + 1,
          'start': pairs[i][0].isoformat(timespec='seconds'),
          'end': pairs[i][1].isoformat(timespec='seconds'),
          'status': 'error',
          'error': str(outcome),
        })
      else:
        seg_rows.append(outcome)
    ok = [r for r in seg_rows if r['status'] == 'ok']
    if not ok:
      first_err = next((r.get('error') for r in seg_rows if r.get('error')), '未知错误')
      raise SecurityError(f'全部片段截取失败：{first_err}')
    return {
      'artifacts': [a for r in ok for a in r.get('artifacts', [])],
      'segments': seg_rows,
      'seconds': sum(r['seconds'] for r in ok),
      'window': window,
    }

  result = await _clip_batch(inst, cameras, action)
  if len(pairs) > 1:
    segs = [s for c in result['clips'] for s in c.get('segments', [])]
    seg_ok = sum(1 for s in segs if s['status'] == 'ok')
    result['note'] = (
      f'已截取 {seg_ok}/{len(segs)} 段回放视频（每路分 {len(pairs)} 段并行录制，'
      '每段最多 {0} 秒）。要展示给用户时对每个 artifact 输出一行 <file url name/>。'.format(
        max_seconds,
      )
    )
  return result


async def _record_live_clip(inst, params: dict) -> dict:
  cameras = _split_cameras(params.pop('cameras', ''))
  if not cameras:
    raise SecurityError('请提供监控点名称（cameras）')
  limit = max(1, int(settings.SECURITY_CLIP_MAX_SECONDS))
  seconds = _int(params, 'seconds', 15)
  if seconds < 1:
    raise SecurityError('录制时长必须大于 0 秒')
  if seconds > limit:
    raise SecurityError(f'单段录制最长 {limit} 秒，请缩短 seconds')

  async def action(rec: dict) -> dict:
    _raw, artifact = await media.record_clip(
      inst, _rec_id(rec), _rec_name(rec), seconds,
    )
    logger.info('security 实时片段 %s/%s -> %s', inst.name, _rec_name(rec), artifact['name'])
    return {'artifacts': [artifact], 'seconds': seconds}

  return await _clip_batch(inst, cameras, action)


async def _analyze_video_clip(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  question = (params.pop('question', '') or '').strip() or '请描述这段视频画面里的内容。'
  playback = bool(
    str(params.get('start_time', '') or '').strip()
    or str(params.get('end_time', '') or '').strip()
  )
  limit = max(1, int(settings.SECURITY_ANALYZE_MAX_SECONDS))
  max_seconds = _int(params, 'max_seconds', limit)
  if max_seconds < 1:
    raise SecurityError('分析片段时长上限必须大于 0 秒')
  cap = min(limit, max_seconds)
  too_long = f'单段分析最长 {cap} 秒，请缩小时段分段分析'

  if playback:
    start, end = _window_dt(params)
    seconds = _int(params, 'seconds', 15)
    if seconds < 1:
      raise SecurityError('分析片段时长必须大于 0 秒')
    if seconds > cap:
      raise SecurityError(too_long)
    span = (end - start).total_seconds()
    seconds = int(min(seconds, span))
    if seconds < 1:
      raise SecurityError('时间窗过短（不足 1 秒）')
    async with _progress_heartbeat(f'正在录制回放片段（{seconds} 秒）…'):
      raw, artifact = await media.fetch_clip(
        inst, _rec_id(rec), _rec_name(rec), _hik_time(start), _hik_time(end), seconds,
      )
    window = {
      'start': start.isoformat(timespec='seconds'),
      'end': end.isoformat(timespec='seconds'),
    }
    mode = 'playback'
  else:
    params.pop('start_time', None)
    params.pop('end_time', None)
    seconds = _int(params, 'seconds', 10)
    if seconds < 1:
      raise SecurityError('分析片段时长必须大于 0 秒')
    if seconds > cap:
      raise SecurityError(too_long)
    async with _progress_heartbeat(f'正在录制实时片段（{seconds} 秒）…'):
      raw, artifact = await media.record_clip(
        inst, _rec_id(rec), _rec_name(rec), seconds,
      )
    window = None
    mode = 'live'

  logger.info(
    'security 视频分析 %s/%s mode=%s seconds=%d -> %s',
    inst.name, _rec_name(rec), mode, seconds, artifact['name'],
  )
  await _emit_progress('正在分析视频内容…')
  async with _progress_heartbeat('正在分析视频内容…'):
    answer = await vision.analyze_video(raw, question)
  out = {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'instance': inst.name,
    'mode': mode,
    'question': question,
    'answer': answer,
    'seconds': seconds,
    'artifacts': [artifact],
    'note': '结论基于本次录制的视频片段。要展示视频时用一行 <file url name/> 输出。',
  }
  if window:
    out['window'] = window
  return out


_HANDLERS = {
  'security.query_door_events': _query_door_events,
  'security.query_elevator_events': _query_elevator_events,
  'security.query_doors': _query_doors,
  'security.query_acs_devices': _query_acs_devices,
  'security.query_persons': _query_persons,
  'security.query_orgs': _query_orgs,
  'security.query_regions': _query_regions,
  'security.query_cameras': _query_cameras,
  'security.get_camera_preview_url': _get_camera_preview_url,
  'security.capture_camera_snapshot': _capture_camera_snapshot,
  'security.analyze_camera_snapshot': _analyze_camera_snapshot,
  'security.query_camera_recordings': _query_camera_recordings,
  'security.fetch_recording_clip': _fetch_recording_clip,
  'security.record_live_clip': _record_live_clip,
  'security.analyze_video_clip': _analyze_video_clip,
}


async def call(
  capability_id: str,
  params: dict | None = None,
  *,
  on_behalf_of: str | None = None,
) -> dict:
  """执行一次安防能力调用；入口先解析园区实例，再分发到具体 handler。

  Args:
    capability_id: 能力 id（见 capabilities.py）。
    params: 调用参数（snake_case）；空值先剔除。
    on_behalf_of: 代表哪个用户发起（本期 AK/SK 是应用级，暂不参与鉴权）。

  Raises:
    SecurityError: 配置/参数/名称解析/后端调用任一失败。
  """
  _ = on_behalf_of
  clean = {
    k: v for k, v in (params or {}).items()
    if v not in (None, '', []) and not (isinstance(v, str) and not v.strip())
  }
  try:
    inst = config.resolve(clean.pop('instance', None))
  except config.SecurityConfigError as e:
    raise SecurityError(str(e)) from e

  handler = _HANDLERS.get(capability_id)
  if handler is None:
    raise SecurityError(f'未知的安防能力：{capability_id}')
  return await handler(inst, clean)
