"""变更超时未完成提醒（纯确定性，不调 LLM）。

口径：变更**已过计划结束时间**却仍未收到「变更完成」通知 → 提醒。计划结束时间取
同一 `(工单, 变更窗口)` 下各通知里**最晚**的 `planned_end`（延期通知会把它往后推，
`build._merge` 用的是 `min`，合并后的 `planned_end` 不能直接用）。

流程（每轮扫描一次性完成；私聊，不发群）：
0. **发前刷新**：发现有「带 `source_message_ids` 的未解决记录」或「待发超时候选」时，先
   `resync_recent(6h)` 回查群消息、用最新正文重算（挡住「编辑前已发出」的误报）。
   **对账**：报文被原地编辑改了日期/窗口 → anchor 变、rid 变 → 旧记录成孤儿（升级会一直
   升级它、完成判定永远捞不到）→ 用跨编辑稳定的 `source_message_ids` 认回当前事件：
   同一窗口仍在就交正常逻辑；rid 变了就撤销旧记录，若更正后不再超时（当初是误报）再发
   「变更超时提醒·更正」卡片作废；报文被撤回则直接撤销 + 更正。
   **「报文已撤回」只在来源消息行在库里确实不存在时才判**：滚动窗口外的 `source_message_ids`
   先按 message_id 回库补载并参与重算；消息行仍在库里却没组出事件（解析失败/被过滤）只
   warning、记录保持打开，绝不误罚没作废。
1. 新超时：给**该事件的报文发送人**发一条**含超时原因输入框 + 「确认」按钮**的提醒卡片
   （正文含「通知对象」与「已超过…」）→ 落 Mongo 记录。发送人缺失、为机器人或私聊失败
   （如 230013 未进可用范围）时**回落提醒账号**，提醒不丢；发送失败本轮不建记录（下轮重试）。
2. 点「确认」：原因选填（空则记「（未填写）」）→ 记 ack + 超时原因，并**另发一条**
   「确认通知」给运营监控中心（`CHANGE_REMINDER_OPS_OPEN_ID`）。见 `service.feishu.channel._on_card_action`。
3. 已有记录仍未确认 → 首次提醒后 `NO_ACK` 分钟升级一次（DM）给运营监控中心，之后交人工。
   **不再有「已确认后 N 分钟」升级**。
4. 事件在本轮窗口内已完成/已取消 → 置记录为已解决，不再升级。

**三类消息（首次提醒 / 升级提醒 / 确认通知）都抄送** `CHANGE_REMINDER_CC_OPEN_IDS`
（`_send_cc`；与主收件人相同的账号跳过，单个失败只告警、不影响主流程）。

扫描**不走 `workflow.collect_events`**（那是按天快照，滚动窗口会污染页面数据），
直接用 `_parse_rows` + `extract.enrich` + `build.build_events` 现算。

时间字段在 Mongo 里一律存 ISO 字符串（原生 BSON datetime 读出是 naive UTC，会差 8 小时）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config.mongodb_conn import mongodb_manager
from config.settings import settings
from service.scheduled_task.change_notice import build

logger = logging.getLogger(__name__)

_TZ = ZoneInfo('Asia/Shanghai')
_COLLECTION = 'change_reminders'
_OP_TIMEOUT = 3
_DEFAULT_ALERT_OPEN_ID = 'ou_0abbbdaf28af98fcaa900b486803d364'


# ---------------- 纯函数：指纹 / 到期判定 / 文案 ----------------

def event_fingerprint(ev: dict) -> str:
  """同一 `(pairing key, 变更窗口)` 稳定指纹（只含标识，不含可变字段）。"""
  base = build._base_key(ev)
  anchor = build._anchor(ev)
  anchor_s = anchor.isoformat() if isinstance(anchor, datetime) else ''
  return '\x1f'.join([*[str(x) for x in base], anchor_s])


def reminder_id(ev: dict) -> str:
  return hashlib.sha1(event_fingerprint(ev).encode('utf-8')).hexdigest()[:16]


def latest_planned_end(parsed: list[dict]) -> dict:
  """`(base_key, anchor) -> 最晚 planned_end`（延期通知据此推后截止时间）。"""
  latest: dict = {}
  for ev in parsed:
    pend = ev.get('planned_end')
    if not isinstance(pend, datetime):
      continue
    key = (build._base_key(ev), build._anchor(ev))
    cur = latest.get(key)
    if cur is None or pend > cur:
      latest[key] = pend
  return latest


def is_overdue(ev: dict, deadline, now: datetime, grace_minutes: int | None = None) -> bool:
  """未完成（非已完成/已取消）且已过截止 + 宽限。"""
  if (ev.get('status') or '') in ('已完成', '已取消'):
    return False
  if not isinstance(deadline, datetime):
    return False
  grace = (int(settings.CHANGE_REMINDER_GRACE_MINUTES or 0)
           if grace_minutes is None else int(grace_minutes))
  try:
    return now >= deadline + timedelta(minutes=grace)
  except TypeError:
    return False


def overdue_exceeds_cap(deadline, now: datetime, max_hours: int | None = None) -> bool:
  """超期已超过上限（默认 `CHANGE_REMINDER_MAX_OVERDUE_HOURS`，24h）→ 不再提醒。

  防止历史遗留的超老变更（如计划结束两周前、但消息近 48h 被重发才进扫描窗口）持续骚扰。
  上限 ≤0 视为不设上限。
  """
  if not isinstance(deadline, datetime):
    return False
  hours = (int(settings.CHANGE_REMINDER_MAX_OVERDUE_HOURS or 24)
           if max_hours is None else int(max_hours))
  if hours <= 0:
    return False
  try:
    return (now - deadline) > timedelta(hours=hours)
  except TypeError:
    return False


def escalation_due(first_reminded_at, now: datetime) -> bool:
  """到点该升级：从首次提醒时间起算 `NO_ACK` 分钟仍未确认即升级（无「已确认」升级）。"""
  if not isinstance(first_reminded_at, datetime):
    return False
  wait = int(settings.CHANGE_REMINDER_NO_ACK_ESCALATE_MINUTES or 30)
  return now >= first_reminded_at + timedelta(minutes=wait)


def _val(value) -> str:
  text = (value or '').strip() if isinstance(value, str) else value
  return text or '—'


def _sender_display(name, sender_id_type: str = '') -> str:
  """发送者展示名：姓名非空原样；否则机器人写「机器人（自动发送）」；再否则「未知发送者」。

  不写 open_id / app_id（内部标识不进用户可见文案）。
  """
  text = (str(name or '')).strip()
  if text:
    return text
  if (sender_id_type or '').strip() == 'app_id':
    return '机器人（自动发送）'
  return '未知发送者'


def _sender_label(ev: dict) -> str:
  """事件的发送者展示名。"""
  return _sender_display(ev.get('sender'), ev.get('sender_id_type', ''))


def _is_open_id(sender_id, sender_id_type) -> bool:
  """可私聊的人：类型是 open_id 且形如 `ou_…`（机器人 app_id 与空值都不算）。"""
  return ((sender_id_type or '').strip() == 'open_id'
          and str(sender_id or '').strip().startswith('ou_'))


def _recipient_for(ev: dict) -> str:
  """首次提醒的投递目标 open_id：可取时返回发送人，否则空串（调用方回落提醒账号）。"""
  sender_id = ev.get('sender_id') or ''
  if _is_open_id(sender_id, ev.get('sender_id_type')):
    return sender_id.strip()
  return ''


def _fmt_dt(value) -> str:
  return value.strftime('%Y-%m-%d %H:%M') if isinstance(value, datetime) else '—'


def _human_delta(seconds: float) -> str:
  seconds = int(max(0, seconds))
  days, rem = divmod(seconds, 86400)
  hours, rem = divmod(rem, 3600)
  minutes = rem // 60
  parts = []
  if days:
    parts.append(f'{days}天')
  if hours:
    parts.append(f'{hours}小时')
  if minutes or not parts:
    parts.append(f'{minutes}分钟')
  return ''.join(parts)


def _location(ev: dict) -> str:
  return f"{ev.get('park', '')}园区{ev.get('dc', '')}"


def render_change_text(ev: dict, planned_end, now: datetime | None = None) -> str:
  """提醒卡片正文（缺值写「—」）。`now` 给出时补「已超过…」问题行。"""
  start = ev.get('planned_start') or ev.get('actual_start')
  lines = [
    f'地点：{_location(ev)}',
    f"变更名称：{_val(ev.get('title'))}",
    f"通知对象：{_sender_label(ev)}（{_location(ev)} 变更报文发送者）",
    f'变更计划开始时间：{_fmt_dt(start)}',
    f'变更计划结束时间：{_fmt_dt(planned_end)}',
  ]
  if isinstance(now, datetime) and isinstance(planned_end, datetime):
    delta = _human_delta((now - planned_end).total_seconds())
    lines.append(f'问题：已超过计划结束时间 {delta}，仍未收到变更完成通知。')
    lines.append('请发布延期通知或发送变更结束通知。')
  else:
    lines.append('提醒：此次变更已超出变更计划结束时间，请核实变更进度进行发布延期通知或发送变更结束通知。')
  return '\n'.join(lines)


def render_confirm_notice(rec: dict, reason: str, now: datetime) -> str:
  """点「确认」后另发给提醒账号的「确认通知」正文（含原提醒要点与超时原因）。"""
  pstart = _parse_iso(rec.get('planned_start'))
  pend = _parse_iso(rec.get('planned_end'))
  reason_text = (reason or '').strip() or '（未填写）'
  return '\n'.join([
    f"通知对象：{_sender_display(rec.get('sender_name'), rec.get('sender_id_type', ''))}",
    f"地点：{rec.get('park', '')}园区{rec.get('dc', '')}",
    f"变更名称：{_val(rec.get('title'))}",
    f'变更计划开始时间：{_fmt_dt(pstart)}',
    f'变更计划结束时间：{_fmt_dt(pend)}',
    f'已确认，超时原因：{reason_text}',
    f'确认时间：{_fmt_dt(now)}',
  ])


def build_confirmed_card(rec: dict | None, reason: str, note: str = '',
                         at: datetime | None = None) -> dict:
  """点「确认」后原地替换的「已确认」卡片（同步纯函数，供 WS 线程当场返回）。

  `rec` 为真时正文复用 `render_confirm_notice`；读不到记录（DB 异常）时退化为
  两行（超时原因 + 确认时间），仍让用户看到卡片已变化。
  """
  from service.feishu import reply

  now = at or datetime.now(_TZ)
  if rec:
    text = render_confirm_notice(rec, reason, now)
  else:
    reason_text = (reason or '').strip() or '（未填写）'
    text = '\n'.join([
      f'已确认，超时原因：{reason_text}',
      f'确认时间：{_fmt_dt(now)}',
    ])
  if note:
    text += f'\n（{note}）'
  return reply.build_card_dict('变更超时提醒 · 已确认', text, [], template='green')


def render_correction_notice(rec: dict, ev: dict | None, deadline=None) -> str:
  """「变更超时提醒·更正」正文：取 rec 的身份字段 + 当前事件的计划起止。

  `ev` 为真表示报文被**更正**（编辑改了日期/窗口）：列当前计划起止、声明原提醒作废；
  `ev` 为 None 表示报文**已撤回/删除**：只声明原提醒作废、无可展示的当前计划。
  """
  park = (ev or rec).get('park', '')
  dc = (ev or rec).get('dc', '')
  title = (ev or rec).get('title', '')
  lines = [
    f"通知对象：{_sender_display(rec.get('sender_name'), rec.get('sender_id_type', ''))}",
    f'地点：{park}园区{dc}',
    f"变更名称：{_val(title)}",
  ]
  if ev is None:
    lines.append('说明：该变更报文已在群内撤回，此前发送的「变更超时提醒」作废。')
    return '\n'.join(lines)
  start = ev.get('planned_start') or ev.get('actual_start')
  lines.append(f'变更计划开始时间：{_fmt_dt(start)}')
  lines.append(f'变更计划结束时间：{_fmt_dt(deadline)}')
  lines.append('说明：变更报文已更正，更正后该变更未超时，此前发送的「变更超时提醒」作废。')
  return '\n'.join(lines)


def _escalation_dm(rec: dict, now: datetime) -> str:
  """升级 DM 文案（只服务未确认记录，固定写「未点击『确认』」）。"""
  first = _parse_iso(rec.get('first_reminded_at'))
  pstart = _parse_iso(rec.get('planned_start'))
  pend = _parse_iso(rec.get('planned_end'))
  return '\n'.join([
    f"通知对象：{_sender_display(rec.get('sender_name'), rec.get('sender_id_type', ''))}",
    f"地点：{rec.get('park', '')}园区{rec.get('dc', '')}",
    f"变更名称：{_val(rec.get('title'))}",
    f'变更计划开始时间：{_fmt_dt(pstart)}',
    f'变更计划结束时间：{_fmt_dt(pend)}',
    f'问题：首次提醒于 {_fmt_dt(first)}；提醒卡片未点击「确认」；'
    f'截至 {_fmt_dt(now)} 仍未完成。',
    '请人工跟进处理。',
  ])


# ---------------- Mongo 存取（fail-open） ----------------

def _coll():
  return mongodb_manager.db[_COLLECTION]


def _iso(value) -> str:
  return value.isoformat() if isinstance(value, datetime) else ''


def _parse_iso(value):
  if not value:
    return None
  try:
    return datetime.fromisoformat(value)
  except (TypeError, ValueError):
    return None


async def _get(rid: str) -> dict | None:
  try:
    return await asyncio.wait_for(_coll().find_one({'_id': rid}), timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeReminder] 读提醒记录失败 rid=%s: %s', rid, e)
    return None


def peek_state_sync(rid: str) -> dict | None:
  """同步只读一条提醒记录（WS 线程的卡片回传用它同步决定 toast）。

  卡片回调是同步的，toast 必须当场返回，所以这里走 `sync_db` 单键查询。
  连接/查询异常返回 None（调用方回退为通用反馈，不阻塞、不抛）。
  """
  try:
    return mongodb_manager.sync_db[_COLLECTION].find_one(
      {'_id': rid},
      {'resolved_at': 1, 'acked_at': 1, 'resolved_reason': 1, 'state': 1,
       'overdue_reason': 1, 'park': 1, 'dc': 1, 'title': 1,
       'planned_start': 1, 'planned_end': 1, 'actual_start': 1,
       'sender_name': 1, 'sender_id': 1, 'sender_id_type': 1})
  except Exception as e:
    logger.warning('[ChangeReminder] 同步读提醒记录失败 rid=%s: %s', rid, e)
    return None


async def _open_records() -> list[dict]:
  """未解决记录（`resolved_at` 不存在）。升级判定在其上再做（内存过滤已升级）。"""
  try:
    cursor = _coll().find({'resolved_at': {'$exists': False}})
    return await asyncio.wait_for(cursor.to_list(length=500), timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeReminder] 读未解决提醒记录失败: %s', e)
    return []


async def _create(rid: str, fingerprint: str, ev: dict, deadline,
                  remind_open_id: str, message_id: str, now: datetime) -> None:
  doc = {
    'fingerprint': fingerprint,
    'park': ev.get('park', ''),
    'dc': ev.get('dc', ''),
    'title': ev.get('title', ''),
    'ticket_no': ev.get('ticket_no', ''),
    'planned_start': _iso(ev.get('planned_start')),
    'planned_end': _iso(deadline),
    'actual_start': _iso(ev.get('actual_start')),
    'sender_name': ev.get('sender', ''),
    'sender_id': ev.get('sender_id') or '',
    'sender_id_type': ev.get('sender_id_type') or '',
    # 实际投递目标（报文发送人或回落的提醒账号），排查用。
    'remind_open_id': remind_open_id,
    'message_id': message_id or '',
    # 来源群消息 id（跨「原地编辑」稳定）：对账用它把记录认回当前事件，识别被编辑成孤儿。
    'source_message_ids': list(ev.get('source_message_ids') or []),
    'first_reminded_at': _iso(now),
    'acked_at': None,
    'acked_by': '',
    'escalated_at': None,
    'state': 'reminded',
    'created_at': _iso(now),
    'updated_at': _iso(now),
  }
  try:
    await asyncio.wait_for(
      _coll().update_one({'_id': rid}, {'$setOnInsert': doc}, upsert=True),
      timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeReminder] 写提醒记录失败 rid=%s: %s', rid, e)


async def _mark_ack(rid: str, open_id: str, now: datetime, reason: str = '') -> None:
  try:
    await asyncio.wait_for(
      _coll().update_one(
        {'_id': rid, 'acked_at': None},
        {'$set': {'acked_at': _iso(now), 'acked_by': open_id or '',
                  'overdue_reason': (reason or '').strip(),
                  'state': 'acked', 'updated_at': _iso(now)}}),
      timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeReminder] 记 ack 失败 rid=%s: %s', rid, e)


async def _mark_escalated(rid: str, now: datetime) -> None:
  try:
    await asyncio.wait_for(
      _coll().update_one(
        {'_id': rid, 'escalated_at': None},
        {'$set': {'escalated_at': _iso(now), 'state': 'escalated',
                  'updated_at': _iso(now)}}),
      timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeReminder] 记升级失败 rid=%s: %s', rid, e)


async def _mark_resolved(rid: str, reason: str, now: datetime) -> None:
  try:
    await asyncio.wait_for(
      _coll().update_one(
        {'_id': rid},
        {'$set': {'resolved_at': _iso(now), 'resolved_reason': reason or '',
                  'state': 'resolved', 'updated_at': _iso(now)}}),
      timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeReminder] 记解决失败 rid=%s: %s', rid, e)


# ---------------- 发送 ----------------

def _alert_open_id() -> str:
  return ((getattr(settings, 'CHANGE_REMINDER_ALERT_OPEN_ID', '') or '').strip()
          or _DEFAULT_ALERT_OPEN_ID)


def _ops_open_id() -> str:
  """确认通知 / 升级通知的接收账号；未配置时回落提醒账号（防通知无人收）。"""
  value = (getattr(settings, 'CHANGE_REMINDER_OPS_OPEN_ID', '') or '').strip()
  return value or _alert_open_id()


def _cc_open_ids() -> list[str]:
  """所有提醒消息（首次/升级/确认）的抄送账号（逗号/空白分隔、保序去重、只留 `ou_` 开头的 open_id）。"""
  raw = getattr(settings, 'CHANGE_REMINDER_CC_OPEN_IDS', '') or ''
  ids: list[str] = []
  for part in raw.replace(',', ' ').split():
    part = part.strip()
    if part.startswith('ou_') and part not in ids:
      ids.append(part)
  return ids


async def _send_reminder_card(open_id: str, ev: dict, deadline, rid: str, now: datetime):
  from service.feishu import reply

  text = render_change_text(ev, deadline, now)
  card = reply.build_confirm_form_card('变更超时提醒', text, rid, template='blue')
  return await reply.create_card_json(open_id, card, receive_id_type='open_id')


async def _send_notice(open_id: str, title: str, text: str, template: str):
  from service.feishu import reply

  card = reply.build_action_card(title, text, [], template=template)
  return await reply.create_card_json(open_id, card, receive_id_type='open_id')


async def _send_alert_dm(open_id: str, text: str):
  return await _send_notice(open_id, '变更超时·升级提醒（待人工处理）', text, 'orange')


async def _send_cc(rid: str, send, target: str) -> None:
  """把同一条消息抄送给 CC 账号；与主收件人相同的跳过，单个失败只告警。

  `send` 是接收 open_id 的协程闭包（各消息自行绑定正文）。失败不外抛、不影响主流程。
  """
  for cc in _cc_open_ids():
    if cc == target:
      continue
    try:
      await send(cc)
    except Exception:
      logger.warning('[ChangeReminder] 抄送发送失败 rid=%s cc=%s', rid, cc)


async def _send_correction(rec: dict, ev: dict | None, deadline,
                           now: datetime, summary: dict) -> None:
  """发「变更超时提醒·更正」给原投递账号 + 运营监控中心 + 抄送账号（去重、各自独立）。

  任一目标送达即计一次 corrected；单个失败只告警，不影响对账本身。
  """
  rid = rec.get('_id') or ''
  text = render_correction_notice(rec, ev, deadline)
  targets: list[str] = []
  first = (rec.get('remind_open_id') or '').strip()
  if first:
    targets.append(first)
  for extra in (_ops_open_id(), *_cc_open_ids()):
    if extra and extra not in targets:
      targets.append(extra)
  sent = False
  for target in targets:
    try:
      ok = await _send_notice(target, '变更超时提醒 · 更正', text, 'grey')
      sent = sent or bool(ok)
    except Exception:
      logger.warning('[ChangeReminder] 更正通知发送失败 rid=%s target=%s', rid, target)
  if sent:
    summary['corrected'] += 1


# ---------------- 扫描 ----------------

async def scan_once(now: datetime | None = None, dry_run: bool = False) -> dict:
  """扫一轮：发前刷新 → 对账撤销孤儿 → 发新提醒 / 标已解决 / 到点升级。返回计数摘要。"""
  now = now or datetime.now(_TZ)
  summary = {'scanned': 0, 'overdue': 0, 'created': 0, 'escalated': 0,
             'resolved': 0, 'reconciled': 0, 'corrected': 0, 'failed': 0}

  alert_open_id = _alert_open_id()
  if not dry_run and not alert_open_id:
    logger.warning('[ChangeReminder] 未配置提醒账号，跳过本轮扫描')
    return summary

  from service.scheduled_task.change_notice import config, extract
  from service.scheduled_task.change_notice import source as change_source
  from service.scheduled_task.change_notice.workflow import (
    _parse_rows, parse_message_rows, resync_recent)

  try:
    if not config.park_chat_map():
      logger.warning('[ChangeReminder] 未配置 CHANGE_NOTICE_FEISHU_PARK_CHATS，跳过本轮扫描')
      return summary
  except Exception as e:
    logger.warning('[ChangeReminder] 读取园区群配置失败: %s', e)
    return summary

  lookback = max(1, int(settings.CHANGE_REMINDER_LOOKBACK_HOURS or 48))
  start = now - timedelta(hours=lookback)

  chat_to_park = {chat_id: park for park, chat_id in config.park_chat_map().items()}
  open_records = [] if dry_run else await _open_records()

  async def _load_all():
    """窗口事件 + 未解决记录在窗口外的来源消息（按 message_id 回库补载，参与整体重算）。"""
    rows = await asyncio.to_thread(
      _parse_rows, int(start.timestamp()), int(now.timestamp()))
    await extract.enrich(rows)
    loaded_mids = {p.get('message_id') for p in rows if p.get('message_id')}
    want_mids: set[str] = set()
    for rec in open_records:
      for mid in rec.get('source_message_ids') or []:
        if mid not in loaded_mids:
          want_mids.add(mid)
    present_mids = set(loaded_mids)
    lookup_ok = True
    if want_mids and not dry_run:
      try:
        extra_rows = await asyncio.to_thread(
          change_source.load_messages_by_ids, sorted(want_mids), list(chat_to_park))
        present_mids |= {r['message_id'] for r in extra_rows if r.get('message_id')}
        if extra_rows:
          extra_parsed = parse_message_rows(extra_rows, chat_to_park)
          await extract.enrich(extra_parsed)
          rows += extra_parsed
      except Exception as e:
        lookup_ok = False
        logger.warning('[ChangeReminder] 按 message_id 回查来源消息失败（本轮不做撤回判定）: %s', e)
    return rows, build.build_events(rows), present_mids, lookup_ok

  try:
    parsed, events, present_mids, lookup_ok = await _load_all()
  except Exception as e:
    logger.warning('[ChangeReminder] 读取变更事件失败: %s', e)
    return summary

  deadlines = latest_planned_end(parsed)

  def _deadline_of(ev):
    return (deadlines.get((build._base_key(ev), build._anchor(ev)))
            or ev.get('planned_end'))

  def _candidate(ev) -> bool:
    if (ev.get('status') or '') in ('已完成', '已取消'):
      return False
    d = _deadline_of(ev)
    return is_overdue(ev, d, now) and not overdue_exceeds_cap(d, now)

  open_rids = {r.get('_id') for r in open_records}

  # 发前刷新：有「带来源 id 的未解决记录」需对账，或已有待发超时候选时，先回查群消息
  # 用最新正文重算（挡住「编辑前已发出」：编辑把日期 typo 改正后可能不再超时）。没这些就零额外压力。
  need_resync = (not dry_run) and (
    any(r.get('source_message_ids') for r in open_records)
    or any(_candidate(ev) and reminder_id(ev) not in open_rids for ev in events))
  if need_resync:
    try:
      await resync_recent()
      parsed, events, present_mids, lookup_ok = await _load_all()
      deadlines = latest_planned_end(parsed)
    except Exception as e:
      logger.warning('[ChangeReminder] 发送前刷新群消息失败（用库内数据继续）: %s', e)

  summary['scanned'] = len(events)

  for ev in events:
    rid = reminder_id(ev)
    deadline = _deadline_of(ev)
    status = ev.get('status') or ''

    if status in ('已完成', '已取消'):
      if dry_run:
        continue
      rec = await _get(rid)
      if rec and not rec.get('resolved_at'):
        await _mark_resolved(rid, status, now)
        summary['resolved'] += 1
      continue

    if not _candidate(ev):
      continue
    summary['overdue'] += 1

    if dry_run:
      print(f'[dry-run] 应提醒 rid={rid} | '
            + render_change_text(ev, deadline, now).replace('\n', ' / '))
      continue

    if await _get(rid) is not None:
      continue  # 已在库，升级统一在下面处理

    target = _recipient_for(ev) or alert_open_id
    try:
      message_id = await _send_reminder_card(target, ev, deadline, rid, now)
    except Exception:
      logger.exception('[ChangeReminder] 提醒卡片发送失败 rid=%s target=%s', rid, target)
      message_id = None
    if not message_id and target != alert_open_id:
      # 发送人私聊失败（多为 230013 未进可用范围 / 外部用户未开启单聊）→ 回落提醒账号，提醒不能丢
      logger.warning('[ChangeReminder] 发送给报文发送人失败，回落提醒账号 rid=%s target=%s',
                     rid, target)
      try:
        message_id = await _send_reminder_card(alert_open_id, ev, deadline, rid, now)
      except Exception:
        logger.exception('[ChangeReminder] 回落提醒账号发送失败 rid=%s', rid)
        message_id = None
      target = alert_open_id
    if not message_id:
      summary['failed'] += 1
      continue

    await _create(rid, event_fingerprint(ev), ev, deadline,
                  target, message_id, now)
    summary['created'] += 1

    # 抄送固定账号：同一张卡片，逐个独立发送；失败只告警，不影响提醒本身。
    await _send_cc(rid, lambda cc: _send_reminder_card(cc, ev, deadline, rid, now), target)

  if dry_run:
    return summary

  # 对账：把「带 source_message_ids 的未解决记录」认回当前事件。报文被原地编辑改了日期/窗口
  # → anchor 变 → rid 变 → 旧记录成孤儿（升级循环会一直升级它、完成判定永远捞不到），须主动撤销；
  # 若更正后不再超时 = 当初是误报 → 发「更正」卡片作废。
  # 「报文已撤回」只在来源消息行在库里确实不存在（且本轮查询成功）时才判：消息行仍在库里
  # 却没组出事件（解析失败/被过滤）宁可漏判撤回，也不误发「作废」更正卡。
  resolved_rids: set[str] = set()
  if open_records:
    events_by_mid: dict[str, list[dict]] = {}
    for ev in events:
      for mid in ev.get('source_message_ids') or []:
        events_by_mid.setdefault(mid, []).append(ev)
    for rec in open_records:
      mids = rec.get('source_message_ids') or []
      if not mids:
        continue
      rid = rec.get('_id')
      matched: list[dict] = []
      seen: set[int] = set()
      for mid in mids:
        for ev in events_by_mid.get(mid, []):
          if id(ev) in seen:
            continue
          seen.add(id(ev))
          matched.append(ev)
      # 同一变更窗口仍在（rid 未变）→ 交给正常逻辑（超时/完成/升级）
      if matched and any(reminder_id(ev) == rid for ev in matched):
        continue
      if not matched:
        if not lookup_ok or any(mid in present_mids for mid in mids):
          logger.warning(
            '[ChangeReminder] 未解决记录未匹配到事件但来源消息仍在库内（或查询失败），'
            '不判撤回 rid=%s lookup_ok=%s mids=%s', rid, lookup_ok, mids)
          continue
        await _mark_resolved(rid, '报文已撤回', now)
        summary['reconciled'] += 1
        resolved_rids.add(rid)
        await _send_correction(rec, None, None, now, summary)
        continue
      still_overdue = any(is_overdue(ev, _deadline_of(ev), now) for ev in matched)
      has_terminal = any((ev.get('status') or '') in ('已完成', '已取消') for ev in matched)
      await _mark_resolved(rid, '报文已更正', now)
      summary['reconciled'] += 1
      resolved_rids.add(rid)
      # 更正后不再超时、且没完成 → 原提醒是误报 → 作废并通知
      if not still_overdue and not has_terminal:
        await _send_correction(rec, matched[0], _deadline_of(matched[0]), now, summary)

  for rec in open_records:
    rid = rec.get('_id')
    if rid in resolved_rids:
      continue
    if rec.get('resolved_at') or rec.get('escalated_at') or rec.get('acked_at'):
      continue
    if not escalation_due(_parse_iso(rec.get('first_reminded_at')), now):
      continue
    ops = _ops_open_id()
    text = _escalation_dm(rec, now)
    try:
      ok = await _send_alert_dm(ops, text)
    except Exception:
      logger.exception('[ChangeReminder] 升级 DM 发送失败 rid=%s', rid)
      ok = None
    if ok:
      await _mark_escalated(rid, now)
      summary['escalated'] += 1
      # 升级同样抄送固定账号（与主收件人相同则跳过）。
      await _send_cc(rid, lambda cc: _send_alert_dm(cc, text), ops)

  return summary


async def record_confirm(reminder_id_value: str, open_id: str, reason: str) -> None:
  """卡片「确认」回传：原因选填（空则记「（未填写）」）；记录确认人/时间/原因，并另发「确认通知」。

  记录不存在、已解决或已确认（幂等）则忽略，不重复发通知。
  """
  reason = (reason or '').strip()
  now = datetime.now(_TZ)
  rec = await _get(reminder_id_value)
  if not rec:
    logger.info('[ChangeReminder] 收到未知提醒的确认，忽略 rid=%s', reminder_id_value)
    return
  if rec.get('resolved_at') or rec.get('acked_at'):
    logger.info('[ChangeReminder] 点击已结束/已确认的提醒，忽略 rid=%s resolved=%s acked=%s',
                reminder_id_value, bool(rec.get('resolved_at')), bool(rec.get('acked_at')))
    return
  await _mark_ack(reminder_id_value, open_id, now, reason)
  ops = _ops_open_id()
  text = render_confirm_notice(rec, reason, now)
  try:
    await _send_notice(ops, '变更超时·确认通知', text, 'green')
  except Exception:
    logger.exception('[ChangeReminder] 确认通知发送失败 rid=%s', reminder_id_value)
  # 确认通知同样抄送固定账号。ack 已落库、无重试，抄送兼作备份投递，故无论主投递成败都发。
  await _send_cc(reminder_id_value,
                 lambda cc: _send_notice(cc, '变更超时·确认通知', text, 'green'), ops)


# ---------------- 后台循环 ----------------

_background: asyncio.Task | None = None


async def _loop() -> None:
  from service.channels.leader import LeaderLock

  interval = max(30, int(settings.CHANGE_REMINDER_SCAN_INTERVAL_SECONDS or 600))
  lock = LeaderLock('change_reminder:scan', ttl=interval * 2)
  while True:
    leader = True
    try:
      leader = lock.is_leader() or lock.try_acquire()
      if leader:
        lock.renew()
    except Exception as e:
      logger.warning('[ChangeReminder] 选主失败: %s', e)
    if leader:
      try:
        summary = await scan_once()
        if any(summary.values()):
          logger.info('[ChangeReminder] 扫描完成 %s', summary)
      except Exception:
        logger.exception('[ChangeReminder] 扫描失败')
    await asyncio.sleep(interval)


async def start_background() -> None:
  global _background
  if _background is not None:
    return
  if not getattr(settings, 'CHANGE_REMINDER_ENABLED', False):
    return
  _background = asyncio.create_task(_loop())


async def stop_background() -> None:
  global _background
  if _background is not None:
    _background.cancel()
    _background = None


def _main(argv=None) -> int:
  import argparse

  parser = argparse.ArgumentParser(description='变更超时未完成提醒（只读/试跑）')
  parser.add_argument('--once', action='store_true', help='跑一轮扫描')
  parser.add_argument('--dry-run', action='store_true', help='只打印、不发不写库')
  args = parser.parse_args(argv)
  if not args.once:
    parser.print_help()
    return 0
  summary = asyncio.run(scan_once(dry_run=args.dry_run))
  print('summary:', json.dumps(summary, ensure_ascii=False))
  return 0


if __name__ == '__main__':
  raise SystemExit(_main())
