"""海康 Artemis 接口声明（按能力 id 映射到后端路径与参数位置）。

只声明「列表型查询」的通用形状（路径 / 名称过滤字段 / 记录与总数所在键）；带组合逻辑的
能力（在线状态合并、取流、抓拍、视觉分析）在 client/media/vision 里各自处理。

路径均相对 `base_url`（`base_url` 含 `/artemis` 网关前缀），签名时由 http.py 拼上前缀。
未实测/未授权的接口**不在这里登记**（见 docs/features/security-hikvision-integration.md）。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EndpointSpec:
  """一个列表型接口的声明。

  Attributes:
    path: 相对 base_url 的接口路径（如 `/api/acs/v2/door/events`）。
    name_field: 服务端名称/关键字过滤的 body 字段（空 = 后端不支持按名筛）。
    page: 是否在 body 带 pageNo/pageSize。
    records_key: 响应 `data` 里记录列表的键。
    total_keys: 响应 `data` 里总数的候选键（按顺序取第一个可转整数的）。
  """

  path: str
  name_field: str = ''
  page: bool = True
  records_key: str = 'list'
  total_keys: tuple[str, ...] = ('total',)


# 列表查询能力 → 接口
ENDPOINTS: dict[str, EndpointSpec] = {
  'security.query_door_events': EndpointSpec('/api/acs/v2/door/events'),
  'security.query_doors': EndpointSpec('/api/resource/v2/door/search', name_field='name'),
  'security.query_acs_devices': EndpointSpec(
    '/api/resource/v2/acsDevice/search', name_field='name',
  ),
  'security.query_persons': EndpointSpec(
    '/api/resource/v1/person/personList', name_field='personName',
  ),
  'security.query_orgs': EndpointSpec('/api/resource/v1/org/orgList'),
  'security.query_regions': EndpointSpec(
    '/api/irds/v2/region/nodesByParams', name_field='name',
  ),
  'security.query_cameras': EndpointSpec(
    '/api/resource/v2/camera/search', name_field='name',
  ),
  'security.query_elevator_events': EndpointSpec('/api/ecs/v1/access_events/search'),
}

# 非列表型接口
PREVIEW_PATH = '/api/video/v2/cameras/previewURLs'
PLAYBACK_PATH = '/api/video/v2/cameras/playbackURLs'
ONLINE_ACS_PATH = '/api/nms/v1/online/acs_device/get'
