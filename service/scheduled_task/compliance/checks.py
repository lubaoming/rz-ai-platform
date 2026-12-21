"""班次窗口 + 四项不合规检查（纯 SQL，确定性）。

四项均与对应告警技能逐字对齐（`skills/alarm_response_timeout` / `alarm_unclosed_order` /
`alarm_premature_close` / `alarm_repeat`）。「告警响应超时」＝**重要及以上告警、本班次发生、
超过 N 分钟仍未解除、且 N 分钟内没有建处置工单**（含事后补单 —— 工单晚到也说明当时超时了；
5 分钟内解除的不计）。四项均排除屏蔽告警（`shield_alarm IS TRUE`；NULL=老数据未上报照旧计入）。
取数自己开 `DcimRepository` 连接、自己写 SQL —— **不改**
`service/dcim_ingest/repository.py` 的既有查询（那是对话工具的取数口径，给它加过滤参数
会把技能口径搅乱）。

时间列（`alarm_time` / `response_time` / `start_time` / `end_time`）都是**秒级 epoch**，
展示前一律在这里按 Asia/Shanghai 渲染成字符串 —— 表格里不出现裸时间戳。
"""

import logging
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from config.settings import settings
from service.scheduled_task.incident_stats import rules

logger = logging.getLogger(__name__)

_TZ = ZoneInfo('Asia/Shanghai')

DAY_START = (8, 30)          # 白班开始（夜班结束）
DAY_END = (17, 30)           # 白班结束（夜班开始）

TITLE = '运营监控中心告警不合规检查'

# 检查项注册表：**唯一来源** —— xlsx 的 sheet、总览行、接口清单、前端卡片都由它生成。
# 加检查项（如以后要加的周维度项）= 这里加一条 + 写一个查询函数，其余自动跟上。
CHECKS: tuple[dict, ...] = (
  {
    'key': 'response_timeout',
    'name': '告警响应超时',
    'cadence': '班次',
    # 阈值来自配置，写进口径说明时同源 —— 改配置后页面/表头不会说谎
    'description': (f'重要及以上告警，发生超过 {settings.COMPLIANCE_ALARM_TIMEOUT_MINUTES} 分钟'
                    f'仍未解除、且在 {settings.COMPLIANCE_ALARM_TIMEOUT_MINUTES} 分钟内未建处置工单'),
    'sheet': '告警响应超时',
    'title': '告警响应超时统计',
  },
  {
    'key': 'unclosed_order',
    'name': '告警未关单',
    'cadence': '班次',
    'description': '本班次已响应、工单仍为处理中（未关单）',
    'sheet': '告警未关单',
    'title': '重要/紧急告警工单未关单统计',
  },
  {
    'key': 'premature_close',
    'name': '告警未解除关单',
    'cadence': '班次',
    'description': '工单已关单，但关联告警事件仍未解除',
    'sheet': '告警未解除关单',
    'title': '告警未解除关单统计',
  },
  {
    'key': 'repeat_alarm',
    'name': '重复告警',
    'cadence': '班次',
    'description': (f'同一自然日、同一测点、同一告警内容出现 '
                    f'{settings.COMPLIANCE_REPEAT_MIN_COUNT} 次及以上（重要及以上）'),
    'sheet': '重复告警',
    'title': '数据中心重复告警统计',
  },
)

# 各检查项 sheet 的列（顺序即展示顺序）。0 行也要出完整表头，所以列**显式声明**、
# 不从数据行推断；`tests/test_compliance.py` 会校验行键与这里一致（防加列漏改）。
COLUMNS: dict[str, tuple[str, ...]] = {
  'response_timeout': (
    '序号', '工单号', '园区', '空间', '设备', '测点', '级别', '告警内容',
    '告警时间', '响应时间', '超时时间(分钟)', '当前告警状态',
  ),
  'unclosed_order': (
    '序号', '工单号', '园区', '空间', '设备', '测点', '级别', '告警内容', '告警时间',
    '响应时间', '开始处理时间', '响应时长(分钟)', '未关单时长(分钟)',
    '响应人', '处理人', '当前告警状态',
  ),
  'premature_close': (
    '序号', '工单号', '园区', '空间', '设备', '测点', '级别', '告警内容', '告警时间',
    '关单时间', '处理时长', '处理人', '处理结果', '当前告警状态', '告警已持续(分钟)',
  ),
  # 前 14 列与值守台账《数据中心处置不合规统计表》的「重复告警」sheet 逐字对齐
  # （运维要能把这张表直接抄进周报）；「问题是否解决/解决办法/填报人」是人工填报列，
  # 平台不推导。末两列是「可以多」的补充信息（参考表只有一个告警时间）。
  'repeat_alarm': (
    '序号', '大楼名称', '告警时间', '等级', '次数', '地址名称', '设备名称',
    '监控项名称', '告警内容', '处理过程', '处理结果', '问题是否解决', '解决办法',
    '填报人', '首次时间', '跨度(分钟)',
  ),
}

# 页面列表读侧隐藏的列：人工填报列、无统计逻辑（恒空），xlsx 保留以对齐值守台账
LIST_HIDDEN_COLUMNS: tuple[str, ...] = ('问题是否解决', '解决办法', '填报人')

_LEVEL_LABELS = {1: '提示', 2: '一般', 3: '重要', 4: '紧急'}
_ALARM_STATUS_LABELS = {'1': '触发', '2': '刷新', '3': '恢复'}
_RESULT_LABELS = {1: '确认告警', 2: '已恢复正常'}


# ==================== 班次窗口 ====================

def _at(day: date, hm: tuple[int, int]) -> datetime:
  return datetime(day.year, day.month, day.day, hm[0], hm[1], tzinfo=_TZ)


def shift_window_for(kind: str, day: date) -> dict:
  """`night` = 当日 17:30 ~ 次日 08:30；`day` = 当日 08:30 ~ 17:30。

  `day` 是**班次开始那一天**（期号里的日期）：夜班 10-27 → 10-27 17:30 ~ 10-28
  08:30；白班 10-27 → 10-27 08:30 ~ 17:30。夜班归属开始日，即排在当日白班之后。
  """
  if kind == 'night':
    start = _at(day, DAY_END)
    end = _at(day + timedelta(days=1), DAY_START)
    suffix, name = 'n', '夜班'
  else:
    start = _at(day, DAY_START)
    end = _at(day, DAY_END)
    suffix, name = 'd', '白班'
  return {
    'start': start, 'end': end,
    'start_s': int(start.timestamp()), 'end_s': int(end.timestamp()),
    'key': f'{day.isoformat()}-{suffix}',
    'label': (f'{day.isoformat()} {name}'
              f'（{start.strftime("%m-%d %H:%M")} ~ {end.strftime("%m-%d %H:%M")}）'),
    'kind': kind,
  }


def latest_end_day(kind: str, now: datetime | None = None) -> date:
  """最近一个**已结束**的该类班次的**开始日**（CLI 缺省 `--date` 时用）。

  返回值直接喂给 `shift_window_for` 的 `day`，故夜班给的是开始日而非结束日。
  """
  now = now or datetime.now(_TZ)
  today = now.date()
  if kind == 'night':
    # 08:30 之后：刚结束的夜班是「昨日 17:30 ~ 今日 08:30」，开始日=昨日；
    # 08:30 之前（仍在进行中的夜班里）：上一班是「前日 17:30 ~ 昨日 08:30」，开始日=前日。
    if now >= _at(today, DAY_START):
      return today - timedelta(days=1)
    return today - timedelta(days=2)
  return today if now >= _at(today, DAY_END) else today - timedelta(days=1)


def shift_window(now: datetime | None = None) -> dict:
  """**最近一个已结束**的班次。

  09:00（cron 早班）→ 夜班（昨日 17:30 ~ 今日 08:30，期号=昨日 `-n`）；18:00（cron
  晚班）→ 当日白班（08:30 ~ 17:30）。其它时刻手动触发同样取已结束的那一班（未结束的
  班次不查，否则统计到一半的班次会把"还没到时间"当成不合规）。
  """
  now = now or datetime.now(_TZ)
  today = now.date()
  if now >= _at(today, DAY_END):
    return shift_window_for('day', today)
  if now >= _at(today, DAY_START):
    # 刚结束的夜班跨了「昨日 17:30 ~ 今日 08:30」，归属它的开始日（昨日）。
    return shift_window_for('night', today - timedelta(days=1))
  return shift_window_for('day', today - timedelta(days=1))


# ==================== 格式化助手 ====================

def fmt_ts(value) -> str:
  """秒级 epoch → `YYYY-MM-DD HH:MM:SS`（北京时间）；0/空 → 空串。"""
  try:
    ts = int(value)
  except (TypeError, ValueError):
    return ''
  if ts <= 0:
    return ''
  return datetime.fromtimestamp(ts, _TZ).strftime('%Y-%m-%d %H:%M:%S')


def _minutes(start_s, end_s, digits: int = 1):
  """两个 epoch 秒之间的分钟数；任一无效或终点早于起点 → 空串。"""
  try:
    a, b = int(start_s), int(end_s)
  except (TypeError, ValueError):
    return ''
  if a <= 0 or b <= 0 or b < a:
    return ''
  return round((b - a) / 60, digits)


def _duration_text(start_s, end_s) -> str:
  """处理时长文案：不足 1 分钟写秒（`45秒`），否则写分钟（`20分钟`/`5.5分钟`）；无效或倒挂留空。"""
  try:
    a, b = int(start_s), int(end_s)
  except (TypeError, ValueError):
    return ''
  if a <= 0 or b <= 0 or b < a:
    return ''
  sec = b - a
  if sec < 60:
    return f'{sec}秒'
  return f'{round(sec / 60, 1):g}分钟'


def _text(value) -> str:
  return '' if value is None else str(value).strip()


def _repo():
  from service.dcim_ingest.repository import DcimRepository

  if not settings.DCIM_PG_DSN:
    raise RuntimeError('DCIM_PG_DSN 未配置，无法执行合规检查')
  return DcimRepository(settings.DCIM_PG_DSN)


def _query(sql: str, args: list) -> list[dict]:
  repo = _repo()
  try:
    with repo.conn.cursor() as cur:
      cur.execute(sql, args)
      return list(cur.fetchall())
  finally:
    repo.close()


# ==================== 检查一：告警响应超时 ====================
# **重要及以上告警、本班次发生、超 N 分钟仍未解除、且 N 分钟内没建处置工单**。
# 口径对齐 skill `alarm_response_timeout`（有单 = 已响应；没单 = 没人响应），但**含事后补单**：
# 工单晚到也说明当时超时了，只是展示时能给出实际响应时间。5 分钟内解除的不计（status='3'）。
# 按 `alarm_time` 归属班次：告警发生在哪个班次就记哪个班次。
_RESPONSE_TIMEOUT_SQL = (
  'SELECT a.cluster,'
  "       COALESCE(s.name, '') AS space_name,"
  '       a.device_name, a.point_name, a.alarm_level, a.content,'
  '       a.alarm_time, a.status AS alarm_status,'
  '       o.guid AS order_no, o.response_time'
  '  FROM dcim_alarms a'
  '  LEFT JOIN dcim_spaces s ON s.cluster = a.cluster AND s.guid = a.space_guid'
  '  LEFT JOIN LATERAL ('
  '    SELECT o2.guid, o2.response_time'
  '      FROM dcim_alarm_orders o2'
  '     WHERE o2.cluster = a.cluster AND o2.event_log_id = a.guid'
  '       AND NOT o2.is_deleted AND o2.response_time > 0'
  '     ORDER BY o2.response_time'
  '     LIMIT 1) o ON TRUE'
  ' WHERE NOT a.is_deleted'
  # 屏蔽告警（shieldAlarm=true）不计入；NULL＝老数据未上报，照旧计入
  '   AND a.shield_alarm IS NOT TRUE'
  '   AND a.alarm_level >= 3'
  # 仍未解除（刷新态 2 也算在跑）；alarm_time <= now-N 分钟
  "   AND a.status <> '3'"
  '   AND a.alarm_time > 0'
  '   AND a.alarm_time <= %s'
  '   AND a.alarm_time >= %s AND a.alarm_time < %s'
  '   AND NOT EXISTS ('
  '     SELECT 1 FROM dcim_alarm_orders o3'
  '      WHERE o3.cluster = a.cluster AND o3.event_log_id = a.guid'
  '        AND NOT o3.is_deleted'
  '        AND o3.response_time > a.alarm_time'
  # N 分钟内已响应 → 不算超时
  '        AND o3.response_time <= a.alarm_time + %s)'
  ' ORDER BY a.cluster, a.alarm_time'
)


def _overtime(alarm_s, end_s, limit_s: int, digits: int = 1):
  """超出阈值的分钟数（end 已是「响应时刻或当前时刻」）；任一无效 → 空串。"""
  try:
    a, b = int(alarm_s), int(end_s)
  except (TypeError, ValueError):
    return ''
  if a <= 0 or b <= 0:
    return ''
  return round(max(0.0, (b - a - limit_s) / 60), digits)


def response_timeout(start_s: int, end_s: int, now_s: int | None = None) -> list[dict]:
  """`now_s` 参与判定：「发生已超 N 分钟」与无响应时的超时时长都以它为准。"""
  limit_s = int(settings.COMPLIANCE_ALARM_TIMEOUT_MINUTES) * 60
  now_s = int(now_s or time.time())
  rows = _query(_RESPONSE_TIMEOUT_SQL, [now_s - limit_s, start_s, end_s, limit_s])
  return [
    {
      '序号': i,
      '工单号': _text(r.get('order_no')),
      '园区': rules.park_of(r['cluster'])[0],
      '空间': _text(r.get('space_name')),
      '设备': _text(r.get('device_name')),
      '测点': _text(r.get('point_name')),
      '级别': _LEVEL_LABELS.get(r.get('alarm_level'), ''),
      '告警内容': _text(r.get('content')),
      '告警时间': fmt_ts(r.get('alarm_time')),
      '响应时间': fmt_ts(r.get('response_time')),
      '超时时间(分钟)': _overtime(r.get('alarm_time'),
                                 r.get('response_time') or now_s, limit_s),
      '当前告警状态': _ALARM_STATUS_LABELS.get(_text(r.get('alarm_status')), ''),
    }
    for i, r in enumerate(rows, 1)
  ]


# ==================== 检查二：告警未关单 ====================
# 按**响应时间**归属班次（用户指定口径）：本班次响应、工单仍是处理中。
_UNCLOSED_ORDER_SQL = (
  'SELECT o.cluster, o.guid AS order_no,'
  '       COALESCE(s.name, o.space_name) AS space_name,'
  '       o.device_name, o.point_name, o.alarm_level, o.content,'
  '       o.alarm_time, o.response_time, o.start_time, o.responder, o.handler,'
  '       a.status AS alarm_status'
  '  FROM dcim_alarm_orders o'
  '  LEFT JOIN dcim_alarms a ON a.cluster = o.cluster AND a.guid = o.event_log_id'
  '  LEFT JOIN dcim_spaces s ON s.cluster = o.cluster AND s.guid = o.space_guid'
  ' WHERE NOT o.is_deleted AND o.status = 1'
  '   AND a.shield_alarm IS NOT TRUE'
  '   AND o.response_time >= %s AND o.response_time < %s'
  ' ORDER BY o.cluster, o.response_time'
)


def unclosed_order(start_s: int, end_s: int, now_s: int | None = None) -> list[dict]:
  now_s = int(now_s or time.time())
  rows = _query(_UNCLOSED_ORDER_SQL, [start_s, end_s])
  return [
    {
      '序号': i,
      '工单号': _text(r.get('order_no')),
      '园区': rules.park_of(r['cluster'])[0],
      '空间': _text(r.get('space_name')),
      '设备': _text(r.get('device_name')),
      '测点': _text(r.get('point_name')),
      '级别': _LEVEL_LABELS.get(r.get('alarm_level'), ''),
      '告警内容': _text(r.get('content')),
      '告警时间': fmt_ts(r.get('alarm_time')),
      '响应时间': fmt_ts(r.get('response_time')),
      '开始处理时间': fmt_ts(r.get('start_time')),
      '响应时长(分钟)': _minutes(r.get('alarm_time'), r.get('response_time')),
      '未关单时长(分钟)': _minutes(r.get('response_time'), now_s),
      '响应人': _text(r.get('responder')),
      '处理人': _text(r.get('handler')),
      '当前告警状态': _ALARM_STATUS_LABELS.get(_text(r.get('alarm_status')), ''),
    }
    for i, r in enumerate(rows, 1)
  ]


# ==================== 检查三：告警未解除关单（提前关单） ====================
# 按**关单时间**（`end_time`）归属班次；`a.status IN ('1','2')` 即"仍未解除"。
# 用 JOIN（不是 LEFT JOIN）：库内查不到告警行的单**不计入** —— 无从证明「未解除」。
_PREMATURE_CLOSE_SQL = (
  'SELECT o.cluster, o.guid AS order_no,'
  '       COALESCE(s.name, o.space_name) AS space_name,'
  '       o.device_name, o.point_name, o.alarm_level, o.content,'
  '       o.alarm_time, o.start_time, o.end_time, o.handler, o.process_result,'
  '       a.status AS alarm_status'
  '  FROM dcim_alarm_orders o'
  '  JOIN dcim_alarms a ON a.cluster = o.cluster AND a.guid = o.event_log_id'
  '  LEFT JOIN dcim_spaces s ON s.cluster = o.cluster AND s.guid = o.space_guid'
  " WHERE NOT o.is_deleted AND o.status = 2 AND a.status IN ('1', '2')"
  '   AND a.shield_alarm IS NOT TRUE'
  '   AND o.end_time >= %s AND o.end_time < %s'
  ' ORDER BY o.cluster, o.end_time'
)


def premature_close(start_s: int, end_s: int, now_s: int | None = None) -> list[dict]:
  now_s = int(now_s or time.time())
  rows = _query(_PREMATURE_CLOSE_SQL, [start_s, end_s])
  return [
    {
      '序号': i,
      '工单号': _text(r.get('order_no')),
      '园区': rules.park_of(r['cluster'])[0],
      '空间': _text(r.get('space_name')),
      '设备': _text(r.get('device_name')),
      '测点': _text(r.get('point_name')),
      '级别': _LEVEL_LABELS.get(r.get('alarm_level'), ''),
      '告警内容': _text(r.get('content')),
      '告警时间': fmt_ts(r.get('alarm_time')),
      '关单时间': fmt_ts(r.get('end_time')),
      '处理时长': _duration_text(r.get('start_time'), r.get('end_time')),
      '处理人': _text(r.get('handler')),
      '处理结果': _RESULT_LABELS.get(r.get('process_result'), ''),
      '当前告警状态': _ALARM_STATUS_LABELS.get(_text(r.get('alarm_status')), ''),
      '告警已持续(分钟)': _minutes(r.get('alarm_time'), now_s),
    }
    for i, r in enumerate(rows, 1)
  ]


# ==================== 检查四：重复告警 ====================
# 同一**自然日** × 园区 × 空间 × 测点 × 告警内容 ≥ N 次（重要及以上）。
# 夜班跨零点 → 同一设备可能出两行日期，与技能「同一天」口径一致。
# 工单侧用 `idx_dcim_alarm_orders_event (cluster, event_log_id)` 索引逐条关联，不扫全表；
# 取「末次发生那一条告警」的工单，取不到就用组内最近一条有值的（FILTER 跳过 NULL）。
_REPEAT_SQL = (
  "SELECT (to_timestamp(a.alarm_time) AT TIME ZONE 'Asia/Shanghai')::date AS day,"
  '       a.cluster, a.space_guid,'
  '       max(s.name) AS space_name, max(a.device_name) AS device_name,'
  '       max(a.point_name) AS point_name, max(a.alarm_level) AS max_level,'
  '       a.content, count(DISTINCT a.guid) AS n,'
  '       min(a.alarm_time) AS first_s, max(a.alarm_time) AS last_s,'
  '       (array_agg(a.status ORDER BY a.alarm_time DESC))[1] AS last_alarm_status,'
  '       (array_agg(o.process ORDER BY a.alarm_time DESC)'
  '         FILTER (WHERE o.process IS NOT NULL))[1] AS process,'
  '       (array_agg(o.process_result ORDER BY a.alarm_time DESC)'
  '         FILTER (WHERE o.process_result IS NOT NULL))[1] AS process_result,'
  '       (array_agg(o.status ORDER BY a.alarm_time DESC)'
  '         FILTER (WHERE o.status IS NOT NULL))[1] AS order_status,'
  '       (array_agg(o.guid ORDER BY a.alarm_time DESC)'
  '         FILTER (WHERE o.guid IS NOT NULL))[1] AS order_no'
  '  FROM dcim_alarms a'
  '  LEFT JOIN dcim_spaces s ON s.cluster = a.cluster AND s.guid = a.space_guid'
  '  LEFT JOIN dcim_alarm_orders o'
  '         ON o.cluster = a.cluster AND o.event_log_id = a.guid AND NOT o.is_deleted'
  ' WHERE NOT a.is_deleted AND a.alarm_level >= 3'
  '   AND a.shield_alarm IS NOT TRUE'
  '   AND a.alarm_time >= %s AND a.alarm_time < %s'
  ' GROUP BY day, a.cluster, a.space_guid,'
  "          COALESCE(NULLIF(a.point_guid, ''), a.point_name), a.content"
  ' HAVING count(DISTINCT a.guid) >= %s'
)


def _buildings() -> dict[tuple[str, str], str]:
  """(cluster, space_guid) → 最近的 `space_type='1'` 祖先名（如「廊坊园区A1数据中心」）。

  复用事件统计表那套（带 1h 进程缓存）。楼宇名只是展示列，取不到就留空、不拦主流程。
  """
  from service.scheduled_task.incident_stats import source

  try:
    return source.building_index(source.load_spaces())
  except Exception as e:                     # noqa: BLE001
    logger.warning('楼宇名称解析失败（大楼名称留空）: %s', e)
    return {}


def _building_code(cluster: str, name: str) -> str:
  """`('廊坊A', '廊坊园区A1数据中心')` → `LF-A1`（值守台账的「大楼名称」写法）。"""
  park, code = rules.park_of(cluster)
  rest = (name or '').strip()
  for prefix in (f'{park}园区', park):
    if rest.startswith(prefix):
      rest = rest[len(prefix):]
      break
  if rest.endswith('数据中心'):
    rest = rest[:-len('数据中心')]
  rest = rest.strip()
  if not rest:
    return ''
  return f'{code}-{rest}' if code != park else rest


def _natural_key(value: str) -> list:
  """`LF-A2` 排在 `LF-A10` 前（纯字符串序会颠倒）。"""
  return [int(part) if part.isdigit() else part
          for part in re.split(r'(\d+)', value or '')]


def repeat_alarm(start_s: int, end_s: int, now_s: int | None = None) -> list[dict]:
  min_count = int(settings.COMPLIANCE_REPEAT_MIN_COUNT)
  rows = _query(_REPEAT_SQL, [start_s, end_s, min_count])
  buildings = _buildings()
  out = []
  for r in rows:
    cluster = r.get('cluster')
    building = buildings.get((cluster, r.get('space_guid')), '')
    out.append({
      '序号': 0,
      '大楼名称': _building_code(cluster, building),
      '告警时间': fmt_ts(r.get('last_s')),
      '等级': _LEVEL_LABELS.get(r.get('max_level'), ''),
      '次数': int(r.get('n') or 0),
      '地址名称': _text(r.get('space_name')),
      '设备名称': _text(r.get('device_name')),
      '监控项名称': _text(r.get('point_name')),
      '告警内容': _text(r.get('content')),
      '处理过程': _text(r.get('process')),
      '处理结果': rules.event_progress(
        r.get('order_no'), r.get('process_result'), r.get('order_status'),
        r.get('last_alarm_status'), matched=True,
      ),
      '问题是否解决': '',
      '解决办法': '',
      '填报人': '',
      '首次时间': fmt_ts(r.get('first_s')),
      '跨度(分钟)': _minutes(r.get('first_s'), r.get('last_s')),
      # 排序用，出表前删除
      '_last_s': int(r.get('last_s') or 0),
    })
  out.sort(key=lambda row: (_natural_key(row['大楼名称']), -row['_last_s']))
  for i, row in enumerate(out, 1):
    row['序号'] = i
    row.pop('_last_s', None)
  return out


# ==================== 汇总 / 全量执行 ====================

_RUNNERS = {
  'response_timeout': response_timeout,
  'unclosed_order': unclosed_order,
  'premature_close': premature_close,
  'repeat_alarm': repeat_alarm,
}


def summary(rows_by_key: dict[str, list[dict]]) -> list[dict]:
  """检查项清单 + 命中条数（总览、接口、前端卡片共用，列由 `CHECKS` 生成）。"""
  return [
    {
      'key': check['key'],
      'name': check['name'],
      'cadence': check['cadence'],
      'description': check['description'],
      'sheet': check['sheet'],
      'rows': len(rows_by_key.get(check['key']) or []),
    }
    for check in CHECKS
  ]


def matrix(rows_by_key: dict[str, list[dict]]) -> list[dict]:
  """园区 × 检查项命中数（总览第二张表）。"""
  names = [check['name'] for check in CHECKS]
  parks: dict[str, dict[str, int]] = {}
  for check in CHECKS:
    for row in rows_by_key.get(check['key']) or []:
      park = row.get('园区') or '未知'
      bucket = parks.setdefault(park, {name: 0 for name in names})
      bucket[check['name']] += 1
  out = [{'园区': park, **counts, '总计': sum(counts.values())}
         for park, counts in sorted(parks.items())]
  if out:
    out.append({'园区': '总计', **{name: sum(r[name] for r in out) for name in names},
                '总计': sum(r['总计'] for r in out)})
  return out


def run_all(start_s: int, end_s: int, now_s: int | None = None) -> dict:
  """跑全部检查项 → `{'rows', 'summary', 'matrix'}`。

  一次传入 `now_s`，让「已持续 / 未关单时长」在同一轮里自洽。
  """
  now_s = int(now_s or time.time())
  rows = {key: runner(start_s, end_s, now_s) for key, runner in _RUNNERS.items()}
  return {'rows': rows, 'summary': summary(rows), 'matrix': matrix(rows)}
