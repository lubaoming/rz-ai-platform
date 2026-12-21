"""安防平台能力数据（海康 iSecure Center · Artemis OpenAPI，L1 查询 + L2 抓拍 + L3 视觉分析）。

分层口径（详见 docs/features/security-hikvision-integration.md）：
- L1 查询：资源（人员/组织/区域/门禁点/门禁设备/监控点）与事件（门禁/梯控）两类**数据能力**，
  统一分页/时间/total 契约，全部走 endpoints.py 的 EndpointSpec。
- L2 媒体：监控点抓拍 —— 取一张当前画面落盘成会话产物，**字节不进工具上下文**，
  只回 artifacts[{name,url,size}]，由模型输出 `<file url name/>` 交付。
- L3 视觉：对抓拍画面做 model_gateway.vision()，按用户问题给文字结论。

多园区实例：`instance`（园区/地点名）只在**配置了多个实例**时注入参数与 enum ——
单实例时自动用它、模型不感知这个参数（避免多传/填错）。实例名是
`param_enums['instance']` 的取值，**不透明 ID 一律不进 enum**（门/人/监控点名称
靠 client 的「不猜」解析先查唯一对象）。

category 是意图路由与分类清单的统一词汇：acs（门禁）/video（视频监控）/
org（人员组织）/resource（区域资源）；intent_labels 供绑定表聚合。
"""

from service.query.base.capability import Capability
from service.query.security import config


def _instance_names() -> tuple[str, ...]:
  """读取已配置的园区实例名；配置非法时返回空（不让注册流程整体失败）。"""
  try:
    return config.instance_names()
  except config.SecurityConfigError:
    return ()


_INSTANCES = _instance_names()
_MULTI = len(_INSTANCES) > 1
_PROTOCOLS = ('rtsp', 'rtmp', 'hls')

_INSTANCE_DESC = (
  '园区/地点名称（不同园区是相互独立的多套平台，数据不可互查）。'
  '只有一个园区时可留空；配置了多个园区时必须指定，不确定就先问用户。'
)
_PAGE_PARAMS = {
  'page_no': '页码，从 1 开始，默认 1。',
  'page_size': '每页条数，默认 20，最大 20（更多请分页或走 analysis_load）。',
}
_TIME_START = '开始时间：YYYY-MM-DD（表示整天起点）或 ISO8601；留空默认今天 00:00。'
_TIME_END = '结束时间：YYYY-MM-DD（表示整天含当天）或 ISO8601；留空默认现在。'


def _params(base: dict[str, str], *, paged: bool = True) -> dict[str, str]:
  """拼参数表：业务参数在前，分页在后，`instance` 仅多实例时追加。"""
  out = dict(base)
  if paged:
    out.update(_PAGE_PARAMS)
  if _MULTI:
    out['instance'] = _INSTANCE_DESC
  return out


def _enums(base: dict[str, tuple[str, ...]] | None = None) -> dict[str, tuple[str, ...]]:
  """拼 enum 表：只给**真正固定**的取值；`instance` 仅多实例时注入。"""
  out = dict(base or {})
  if _MULTI:
    out['instance'] = _INSTANCES
  return out


CAPABILITIES: tuple[Capability, ...] = (
  Capability(
    id='security.query_door_events',
    name='门禁通行事件',
    description=(
      '查询门禁通行/开门/刷卡记录（事件）。可按时间窗、门禁点名称、人员姓名、'
      '事件类型筛选。门禁事件量大，**必须带时间窗**（默认今天 00:00 至现在），'
      '需要全量统计请走 analysis_load + 沙箱。'
      '返回的记录须逐条列出（含重复的系统事件，不得合并、去重、折叠成时间区间），'
      '明细行数必须等于返回条数。'
    ),
    params=_params({
      'start_time': _TIME_START,
      'end_time': _TIME_END,
      'door': '门禁点名称（如「东门」）。名称会解析到唯一门禁点，多个候选时会返回候选让你细化。',
      'person_name': '人员姓名（如「张三」）。',
      'event_type': '事件类型关键词（如「开门」「关门」「认证失败」），按事件名称过滤。',
    }),
    category='acs',
    domain='event',
    kind='query',
    intent_labels=('门禁', '门禁事件', '开门记录', '刷卡记录', '通行记录'),
  ),
  Capability(
    id='security.query_doors',
    name='门禁点',
    description='查询门禁点/门/闸机清单（点位资源），可按名称关键词筛选并分页。',
    params=_params({
      'keyword': '门禁点名称关键词，留空列出全部。',
    }),
    category='acs',
    domain='door',
    kind='query',
    intent_labels=('门禁点', '门', '闸机'),
  ),
  Capability(
    id='security.query_acs_devices',
    name='门禁设备',
    description=(
      '查询门禁设备清单；with_online=true 时合并每台设备的在线/离线状态'
      '（设备不在一体机时显示为离线）。'
    ),
    params=_params({
      'keyword': '设备名称关键词，留空列出全部。',
      'with_online': '是否附带在线状态，true/false，默认 false。',
    }),
    category='acs',
    domain='device',
    kind='query',
    intent_labels=('门禁设备', '一体机', '在线状态'),
  ),
  Capability(
    id='security.query_elevator_events',
    name='梯控通行事件',
    description=(
      '查询电梯/梯控通行事件（谁在何时乘梯、去往楼层等），可按时间窗与人员姓名筛选。'
      '返回的记录须逐条列出（含重复的系统事件，不得合并、去重、折叠成时间区间），'
      '明细行数必须等于返回条数。'
    ),
    params=_params({
      'start_time': _TIME_START,
      'end_time': _TIME_END,
      'person_name': '人员姓名。',
    }),
    category='acs',
    domain='elevator',
    kind='query',
    intent_labels=('梯控', '电梯', '电梯通行'),
  ),
  Capability(
    id='security.query_persons',
    name='安防人员',
    description='查询安防平台人员档案（姓名、工号、所属组织等），可按姓名关键词与组织筛选。',
    params=_params({
      'keyword': '人员姓名关键词，留空列出全部。',
      'org': '所属组织名称关键词（如「安保部」），可选。',
    }),
    category='org',
    domain='person',
    kind='query',
    intent_labels=('安防人员', '人员档案'),
  ),
  Capability(
    id='security.query_orgs',
    name='安防组织',
    description='查询安防平台组织/部门树（组织清单），分页返回。',
    params=_params({}),
    category='org',
    domain='dept',
    kind='query',
    intent_labels=('安防组织', '部门'),
  ),
  Capability(
    id='security.query_regions',
    name='区域树',
    description='查询安防平台区域/园区/楼宇/机房区域树，可按名称关键词筛选。',
    params=_params({
      'keyword': '区域名称关键词，留空列出全部。',
    }),
    category='resource',
    domain='region',
    kind='query',
    intent_labels=('区域', '园区', '楼宇', '机房区域'),
  ),
  Capability(
    id='security.query_cameras',
    name='监控点列表',
    description='查询监控点/摄像头清单（名称、编号、所属区域等），可按名称关键词与区域筛选。',
    params=_params({
      'keyword': '监控点名称关键词，如「东门」。',
      'region': '所属区域名称关键词，可选（命中区域时自动包含其下属子区域的监控点）。',
    }),
    category='video',
    domain='camera',
    kind='query',
    intent_labels=('监控点', '摄像头', '视频取流', '现场画面', '抓拍'),
  ),
  Capability(
    id='security.get_camera_preview_url',
    name='监控点取流地址',
    description=(
      '解析监控点并返回实时取流地址（rtsp/rtmp/hls），适合「给我播放地址」；'
      '不会生成图片文件。要看画面内容请用抓拍/视觉分析。'
    ),
    params=_params({
      'camera': '监控点名称（如「A1东门摄像头」），会解析到唯一监控点；多个候选时返回候选。建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格。',
      'protocol': '取流协议，默认 rtsp。',
    }, paged=False),
    param_enums=_enums({'protocol': _PROTOCOLS}),
    category='video',
    domain='camera',
    kind='query',
    intent_labels=('监控点', '摄像头', '视频取流'),
  ),
  Capability(
    id='security.capture_camera_snapshot',
    name='监控点抓拍',
    description=(
      '解析监控点并抓取一张当前画面，落盘为会话产物（图片），返回可展示的文件卡片。'
      '需要判断画面内容时配合 analyze_camera_snapshot 或视觉分析技能。'
    ),
    params=_params({
      'camera': '监控点名称，会解析到唯一监控点；多个候选时返回候选。建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格。',
    }, paged=False),
    category='video',
    domain='camera',
    kind='media',
    intent_labels=('监控点', '摄像头', '现场画面', '抓拍'),
  ),
  Capability(
    id='security.analyze_camera_snapshot',
    name='监控画面视觉分析',
    description=(
      '抓取一张监控点当前画面并做视觉分析：按 question 回答画面里有什么'
      '（如「门口有没有人」「机房有没有积水/冒烟」）。返回文字结论，并可同时交付抓拍图。'
    ),
    params=_params({
      'camera': '监控点名称，会解析到唯一监控点；多个候选时返回候选。建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格。',
      'question': '要问画面内容的问题，如「画面里有人吗」「有没有冒烟或积水」。',
    }, paged=False),
    category='video',
    domain='camera',
    kind='analysis',
    intent_labels=('监控点', '摄像头', '现场画面', '抓拍', '视觉分析'),
  ),
  Capability(
    id='security.query_camera_recordings',
    name='监控点录像查询',
    description=(
      '查询某监控点在时间窗内有没有录像（中心存储）与录像片段清单'
      '（每段起止时间、大小），适合「这段时间有录像吗」。要取视频片段请用 fetch_recording_clip。'
    ),
    params=_params({
      'camera': '监控点名称，会解析到唯一监控点；多个候选时返回候选。建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格。',
      'start_time': _TIME_START,
      'end_time': _TIME_END,
    }, paged=False),
    category='video',
    domain='camera',
    kind='query',
    intent_labels=('录像', '回放', '视频片段', '监控录像'),
  ),
  Capability(
    id='security.fetch_recording_clip',
    name='取回放视频片段',
    description=(
      '按时间窗从监控点回放录像截取视频，转码成 mp4 落盘为会话产物。'
      '录制按 1x 实时速度（录 60 秒就要等约 60 秒），所以大于单段上限的连续区间要用 '
      'total_seconds 或 segments 在**一次调用**里自动分段并发（推荐，别再拆成多轮调用）。'
      '默认取 15 秒、单段最长 60 秒（用 total_seconds/segments 时 max_seconds 默认 60）。'
      'cameras 可传多个监控点（逗号分隔），服务端并发处理；'
      '回放没有录像时会明确报错。片段只是会话产物，不长期入库。'
    ),
    params=_params({
      'cameras': (
        '监控点名称，多个用逗号分隔（如「A1东门摄像头,A1西门摄像头」），'
        '建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格；'
        '单次建议不超过 5 路。'
      ),
      'start_time': '回放起点：YYYY-MM-DD（当天 00:00）或 ISO8601；留空默认今天 00:00。',
      'end_time': '回放终点：YYYY-MM-DD（含当天）或 ISO8601；留空默认现在。',
      'max_seconds': (
        '单段截取时长上限（秒），最长 60；单段模式默认 15，'
        '用 total_seconds/segments 分段时默认 60；不会越过各段结束时间。'
      ),
      'total_seconds': (
        '要连续截取的总秒数（从 start_time 起，超过单段上限时自动按 max_seconds 切成多段、'
        '服务端并发录制）。给了它就按多段时间窗处理；'
        '同时给了 end_time 时总时长不超过 end_time - start_time。'
      ),
      'segments': (
        '显式多段：JSON 数组字符串，每项 {"start_time":"…","end_time":"…"}（如 '
        '[{"start_time":"2026-12-15 11:00:00","end_time":"2026-12-15 11:01:00"}, …]）；'
        '给了它会忽略 start_time/end_time，服务端并发截取所有段。'
      ),
    }, paged=False),
    category='video',
    domain='camera',
    kind='media',
    intent_labels=('录像', '回放', '视频片段', '录制'),
  ),
  Capability(
    id='security.record_live_clip',
    name='实时录制视频片段',
    description=(
      '从监控点实时画面录制 N 秒视频（默认 15 秒，最长 60 秒），转码成 mp4 落盘为会话产物。'
      '**按 1x 实时速度**：录 60 秒就要等约 60 秒；'
      'cameras 可传多个监控点（逗号分隔），服务端并发处理。'
      '片段只是会话产物，不长期入库。'
    ),
    params=_params({
      'cameras': (
        '监控点名称，多个用逗号分隔（如「A1东门摄像头,A1西门摄像头」），'
        '建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格；'
        '单次建议不超过 5 路。'
      ),
      'seconds': '录制时长（秒），默认 15，最长 60。',
    }, paged=False),
    category='video',
    domain='camera',
    kind='media',
    intent_labels=('录像', '录制', '视频片段'),
  ),
  Capability(
    id='security.analyze_video_clip',
    name='监控视频内容分析',
    description=(
      '录一段监控视频（实时或回放片段，最长 30 秒）并按帧抽图交多模态模型回答关于视频内容的问题'
      '（如「描述画面里发生了什么」「有没有人站起来走动」）。'
      '可回答画面中人物/物体状态与动作（含大致时间段，模型会引用画面 OSD 时间）。'
      '返回文字结论与 mp4 产物。'
    ),
    params=_params({
      'camera': '监控点名称，会解析到唯一监控点；多个候选时返回候选。建议直接传 query_cameras 返回的 name 原文，不要自行改写或加空格。',
      'question': '关于视频内容的问题，如「描述这段画面里发生了什么」。',
      'start_time': '回放起点：YYYY-MM-DD 或 ISO8601；留空则录实时画面。',
      'end_time': '回放终点：YYYY-MM-DD 或 ISO8601；留空则录实时画面。',
      'seconds': '实时录制时长（秒），默认 10；有 start_time 时表示回放截取时长，默认 15。',
      'max_seconds': '分析片段时长上限（秒），最长 30，超过会报错要求缩小时段。',
    }, paged=False),
    category='video',
    domain='camera',
    kind='analysis',
    intent_labels=('视频分析', '录像', '回放', '视频内容'),
  ),
)
