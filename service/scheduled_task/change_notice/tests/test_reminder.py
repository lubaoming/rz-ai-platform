"""变更超时提醒自检（纯 assert、不连库）：

指纹稳定、延期取最晚计划结束、超时判定（已完成不提醒、宽限）、升级时间点
（未确认 30 分）、固定文案、确认通知、缺值写「—」。"""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from service.scheduled_task.change_notice import reminder

_TZ = ZoneInfo('Asia/Shanghai')


def _dt(hour, minute=0, day=20):
  return datetime(2026, 11, day, hour, minute, tzinfo=_TZ)


def _ev(**over):
  base = {
    'park': '廊坊', 'dc': 'A1', 'title': '更换UPS电池', 'status': '进行中',
    'ticket_no': 'RZKJ-LF-A1-001', 'level_raw': '低风险',
    'planned_start': _dt(9), 'planned_end': _dt(11),
    'actual_start': None, 'actual_end': None,
    'sender': '张三', 'msg_time': int(_dt(8).timestamp()),
  }
  base.update(over)
  return base


def assert_equal(actual, expected, label):
  assert actual == expected, f'{label}: {actual!r} != {expected!r}'


def test_fingerprint():
  """同一工单 + 同一窗口 → 指纹/rid 稳定；换工单或换窗口就不同。"""
  a = _ev()
  b = _ev(title='别的描述', planned_end=_dt(13))  # 可变字段不影响指纹
  assert_equal(reminder.event_fingerprint(a), reminder.event_fingerprint(b), '指纹稳定')
  assert_equal(reminder.reminder_id(a), reminder.reminder_id(b), 'rid 稳定')

  c = _ev(ticket_no='RZKJ-LF-A1-002')
  assert reminder.reminder_id(a) != reminder.reminder_id(c), '换工单 rid 应不同'

  d = _ev(planned_start=_dt(10))
  assert reminder.reminder_id(a) != reminder.reminder_id(d), '换窗口 rid 应不同'

  # 无工单：退回 adhoc 键
  e = _ev(ticket_no='')
  assert reminder.reminder_id(e) != reminder.reminder_id(a), '无工单走 adhoc 键'


def test_latest_planned_end():
  """同一 (工单, 窗口) 取最晚 planned_end（延期推后截止）。"""
  a = _ev(planned_end=_dt(11))
  b = _ev(planned_end=_dt(13))
  c = _ev(ticket_no='RZKJ-LF-A1-002', planned_end=_dt(10))
  latest = reminder.latest_planned_end([a, b, c])
  key = (reminder.build._base_key(a), reminder.build._anchor(a))
  assert_equal(latest[key], _dt(13), '取最晚')
  assert_equal(len(latest), 2, '两个工单各一条')


def test_is_overdue():
  now = _dt(12)
  assert reminder.is_overdue(_ev(), _dt(11), now, 0), '过了截止应超时'
  assert not reminder.is_overdue(_ev(), _dt(13), now, 0), '未到截止不算'
  assert not reminder.is_overdue(_ev(status='已完成'), _dt(9), now, 0), '已完成不提醒'
  assert not reminder.is_overdue(_ev(status='已取消'), _dt(9), now, 0), '已取消不提醒'
  assert not reminder.is_overdue(_ev(), None, now, 0), '无截止不提醒'
  assert not reminder.is_overdue(_ev(), _dt(11), _dt(11, 30), 60), '宽限内不算'
  assert reminder.is_overdue(_ev(), _dt(11), _dt(12, 1), 60), '超宽限算'


def test_overdue_cap():
  """超期上限：只提醒 1 天内到期的（默认 24h），历史超老单不再发；0＝不设上限。"""
  now = _dt(12)
  assert not reminder.overdue_exceeds_cap(_dt(11), now, 24), '1 小时内不超上限'
  assert not reminder.overdue_exceeds_cap(_dt(11), _dt(22), 24), '11h 内不超上限'
  assert reminder.overdue_exceeds_cap(_dt(11), _dt(12, 0, 21), 24), '超过 24h 判为过老'
  assert reminder.overdue_exceeds_cap(_dt(11), _dt(12, 30), 1), '上限可调（1h）'
  assert not reminder.overdue_exceeds_cap(_dt(11), _dt(12), 0), '0＝不设上限'
  assert not reminder.overdue_exceeds_cap(None, now, 24), '无截止不算过老'
  assert reminder.overdue_exceeds_cap(_dt(11), _dt(12, 0, 21), 24) is True, '默认读配置 24h'


def test_escalation_due():
  first = _dt(10)
  assert not reminder.escalation_due(first, _dt(10, 29)), '未确认 29 分不升级'
  assert reminder.escalation_due(first, _dt(10, 30)), '未确认 30 分升级'
  assert not reminder.escalation_due(None, _dt(12)), '无首次提醒时间不升级'


def test_render_change_text():
  """固定 6 行；缺值写「—」；开始时间缺计划时回落实际开始；带「通知对象」。"""
  text = reminder.render_change_text(_ev(), _dt(11))
  lines = text.split('\n')
  assert_equal(len(lines), 6, '六行')
  assert_equal(lines[0], '地点：廊坊园区A1', '地点')
  assert_equal(lines[1], '变更名称：更换UPS电池', '名称')
  assert_equal(lines[2], '通知对象：张三（廊坊园区A1 变更报文发送者）', '通知对象')
  assert_equal(lines[3], '变更计划开始时间：2026-11-20 09:00', '计划开始')
  assert_equal(lines[4], '变更计划结束时间：2026-11-20 11:00', '计划结束')
  assert lines[5].startswith('提醒：此次变更已超出变更计划结束时间'), '提醒行'

  # 传 now：补「已超过…」问题行
  text = reminder.render_change_text(_ev(), _dt(11), _dt(12))
  assert '问题：已超过计划结束时间 1小时，仍未收到变更完成通知。' in text, '问题行'
  assert text.rstrip().endswith('请发布延期通知或发送变更结束通知。'), '结尾动作'

  # 缺计划开始时回落实际开始；名称/时间缺失写「—」
  ev = _ev(title='', planned_start=None, actual_start=_dt(9, 30))
  text = reminder.render_change_text(ev, None)
  assert_equal(text.split('\n')[1], '变更名称：—', '名称缺值')
  assert_equal(text.split('\n')[3], '变更计划开始时间：2026-11-20 09:30', '回落实际开始')
  assert_equal(text.split('\n')[4], '变更计划结束时间：—', '截止缺值')


def test_human_delta():
  assert_equal(reminder._human_delta(90), '1分钟', '不足整分向下取整')
  assert_equal(reminder._human_delta(3600), '1小时', '整小时')
  assert_equal(reminder._human_delta(3720), '1小时2分钟', '小时+分钟')
  assert_equal(reminder._human_delta(0), '0分钟', '零')


def test_dm_copy():
  """升级 DM 固定写「未点击『确认』」（只服务未确认记录）。"""
  now = _dt(12, 30)
  rec = {
    'park': '廊坊', 'dc': 'A1', 'title': '更换UPS电池', 'sender_name': '张三',
    'first_reminded_at': _dt(10).isoformat(),
    'planned_start': _dt(9).isoformat(), 'planned_end': _dt(11).isoformat(),
  }
  up = reminder._escalation_dm(rec, now)
  assert '通知对象：张三' in up, '通知对象'
  assert '提醒卡片未点击「确认」' in up, '未确认文案'


def test_render_confirm_notice():
  """确认通知 = 原提醒要点 + 已确认与超时原因 + 确认时间（缺原因写「（未填写）」）。"""
  rec = {
    'park': '廊坊', 'dc': 'A1', 'title': '更换UPS电池', 'sender_name': '张三',
    'planned_start': _dt(9).isoformat(), 'planned_end': _dt(11).isoformat(),
  }
  now = _dt(12, 30)
  text = reminder.render_confirm_notice(rec, '现场处置难度大', now)
  assert '通知对象：张三' in text, '通知对象'
  assert '地点：廊坊园区A1' in text, '地点'
  assert '已确认，超时原因：现场处置难度大' in text, '带原因'
  assert '确认时间：2026-11-20 12:30' in text, '确认时间'
  assert '已确认，超时原因：（未填写）' in reminder.render_confirm_notice(rec, '  ', now), '空原因'

  # 机器人发的变更：姓名空、类型 app_id → 「机器人（自动发送）」，不再写「通知对象：—」
  bot = dict(rec, sender_name='', sender_id_type='app_id')
  bot_text = reminder.render_confirm_notice(bot, '', now)
  assert '通知对象：机器人（自动发送）' in bot_text, '机器人通知对象'
  assert '通知对象：—' not in bot_text, '不出现破折号'


def test_sender_display():
  assert_equal(reminder._sender_display('张三'), '张三', '有姓名用姓名')
  assert_equal(reminder._sender_display('', 'app_id'), '机器人（自动发送）', '机器人')
  assert_equal(reminder._sender_display('', 'open_id'), '未知发送者', '人但无姓名')
  assert_equal(reminder._sender_display(None), '未知发送者', '空值')


def test_recipient():
  """只有「人 + open_id 形态」才作为投递目标；机器人/空值不取（回落提醒账号）。"""
  assert_equal(reminder._recipient_for(
    _ev(sender_id='ou_abc', sender_id_type='open_id')), 'ou_abc', '人')
  assert_equal(reminder._recipient_for(
    _ev(sender_id='cli_abc', sender_id_type='app_id')), '', '机器人不取')
  assert_equal(reminder._recipient_for(
    _ev(sender_id='', sender_id_type='open_id')), '', '空 id 不取')
  assert_equal(reminder._recipient_for(
    _ev(sender_id='cli_abc', sender_id_type='open_id')), '', '非 ou_ 不取')
  assert_equal(reminder._recipient_for(_ev()), '', '缺字段不取')


def test_cc_open_ids():
  """逗号/空白分隔、保序去重、只留 ou_ 开头。"""
  old = reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS
  try:
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = 'ou_a, ou_b ou_a'
    assert_equal(reminder._cc_open_ids(), ['ou_a', 'ou_b'], '去重保序')
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = 'ou_a cli_x on_x'
    assert_equal(reminder._cc_open_ids(), ['ou_a'], '非 ou_ 丢弃')
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = ''
    assert_equal(reminder._cc_open_ids(), [], '空串不抄送')
  finally:
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = old


def test_ops_open_id():
  """运营监控中心账号：未配置时回落提醒账号（防通知无人收）。"""
  old = reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID
  try:
    reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = 'ou_ops'
    assert_equal(reminder._ops_open_id(), 'ou_ops', '取配置值')
    reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = '  '
    assert_equal(reminder._ops_open_id(), reminder._alert_open_id(), '空白回落提醒账号')
  finally:
    reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = old


def test_send_cc():
  """抄送：跳过主收件人、单个失败不中断不外抛、空配置一次不调。"""
  async def _run(raw, target='ou_a', fail=()):
    old = reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = raw
    sent = []

    async def send(cc):
      if cc in fail:
        raise RuntimeError('boom')
      sent.append(cc)

    try:
      await reminder._send_cc('rid', send, target)
    finally:
      reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = old
    return sent

  assert_equal(asyncio.run(_run('ou_a, ou_b')), ['ou_b'], '跳过主收件人')
  assert_equal(asyncio.run(_run('ou_a ou_b', target='ou_x')), ['ou_a', 'ou_b'], '无重合全发')
  assert_equal(asyncio.run(_run('ou_a ou_b', target='', fail=('ou_a',))), ['ou_b'],
               '单个失败不中断不外抛')
  assert_equal(asyncio.run(_run('')), [], '空配置不抄送')


def test_render_correction_notice():
  """更正卡正文：报文被更正列当前计划起止；报文撤回无计划、只声明作废。"""
  rec = {'park': '平湖AB', 'dc': 'M3M4', 'title': '风墙开机操作',
         'sender_name': '张三', 'sender_id_type': 'open_id'}
  ev = {'park': '平湖AB', 'dc': 'M3M4', 'title': '风墙开机操作',
        'planned_start': datetime(2026, 12, 7, 9, 0, tzinfo=_TZ), 'actual_start': None}
  text = reminder.render_correction_notice(
    rec, ev, datetime(2026, 12, 7, 11, 0, tzinfo=_TZ))
  assert '通知对象：张三' in text, '通知对象'
  assert '地点：平湖AB园区M3M4' in text, '地点'
  assert '变更名称：风墙开机操作' in text, '名称'
  assert '变更计划开始时间：2026-12-07 09:00' in text, '当前计划开始'
  assert '变更计划结束时间：2026-12-07 11:00' in text, '当前计划结束'
  assert '变更报文已更正' in text and '作废' in text, '更正说明'

  gone = reminder.render_correction_notice(rec, None)
  assert '群内撤回' in gone and '作废' in gone, '撤回说明'
  assert '变更计划开始时间' not in gone, '撤回不列计划'


def test_scan_reconcile():
  """孤儿提醒对账：编辑改了窗口（anchor 变 → rid 变）→ 旧记录 resolve；
  更正后不再超时发更正卡作废、仍超时只撤销不发更正、同 rid 不动。"""
  from service.scheduled_task.change_notice import build, config, extract, workflow
  from service.scheduled_task.change_notice import source as change_source

  orig = {
    'parse': workflow._parse_rows, 'build_events': build.build_events,
    'resync': workflow.resync_recent, 'enrich': extract.enrich,
    'park_map': config.park_chat_map, 'open_records': reminder._open_records,
    'get': reminder._get, 'mark': reminder._mark_resolved,
    'send_notice': reminder._send_notice, 'send_card': reminder._send_reminder_card,
    'send_cc': reminder._send_cc, 'create': reminder._create,
    'load_by_ids': change_source.load_messages_by_ids,
    'cc': reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS,
    'ops': reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID,
  }
  state = {'events': [], 'records': [], 'get': {}, 'resolved': [], 'corrections': []}

  async def fake_enrich(events):
    return 0

  async def fake_resync(hours=None):
    return {}

  async def fake_open_records():
    return list(state['records'])

  async def fake_get(rid):
    return state['get'].get(rid)

  async def fake_mark(rid, reason, now):
    state['resolved'].append((rid, reason))

  async def fake_create(*a, **k):
    return None

  async def fake_card(*a, **k):
    return 'om_new'

  async def fake_cc(*a, **k):
    return None

  async def fake_send_notice(open_id, title, text, template):
    state['corrections'].append((open_id, title, text))
    return 'om'

  workflow._parse_rows = lambda *a, **k: []
  build.build_events = lambda parsed: list(state['events'])
  workflow.resync_recent = fake_resync
  change_source.load_messages_by_ids = lambda *a, **k: []
  extract.enrich = fake_enrich
  config.park_chat_map = lambda parks=None: {'廊坊': 'oc_x'}
  reminder._open_records = fake_open_records
  reminder._get = fake_get
  reminder._mark_resolved = fake_mark
  reminder._create = fake_create
  reminder._send_reminder_card = fake_card
  reminder._send_cc = fake_cc
  reminder._send_notice = fake_send_notice
  reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = ''
  reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = 'ou_ops'
  try:
    # A：编辑改了窗口且更正后不再超时（now 早于新截止）→ resolve「报文已更正」+ 更正卡
    state['events'] = [_ev(source_message_ids=['om_edit'],
                           planned_start=_dt(9), planned_end=_dt(11))]
    state['records'] = [{'_id': 'old_rid', 'source_message_ids': ['om_edit'],
                         'remind_open_id': 'ou_sender', 'sender_name': '张三'}]
    state['get'] = {}
    summary = asyncio.run(reminder.scan_once(now=_dt(10)))
    assert_equal(summary['reconciled'], 1, 'A 孤儿记录被对账')
    assert_equal(summary['corrected'], 1, 'A 误报发更正卡')
    assert_equal(state['resolved'], [('old_rid', '报文已更正')], 'A resolve 原因')
    assert_equal([c[0] for c in state['corrections']], ['ou_sender', 'ou_ops'],
                 'A 更正卡发给原投递账号 + 运营中心')
    assert state['corrections'][0][1] == '变更超时提醒 · 更正', 'A 更正卡标题'
    assert '变更报文已更正' in state['corrections'][0][2], 'A 更正卡正文'

    # B：编辑改了窗口但仍超时 → resolve，但不发更正（新提醒由首轮正常重发）
    state['resolved'].clear()
    state['corrections'].clear()
    state['events'] = [_ev(source_message_ids=['om_edit2'],
                           planned_start=_dt(9), planned_end=_dt(13))]
    state['records'] = [{'_id': 'old_rid2', 'source_message_ids': ['om_edit2'],
                         'remind_open_id': 'ou_s2'}]
    state['get'] = {}
    summary = asyncio.run(reminder.scan_once(now=_dt(14)))
    assert_equal(summary['reconciled'], 1, 'B 孤儿记录被对账')
    assert_equal(summary['corrected'], 0, 'B 仍超时不发更正')
    assert_equal(summary['created'], 1, 'B 按新窗口重新提醒')
    assert_equal(state['resolved'], [('old_rid2', '报文已更正')], 'B resolve 原因')
    assert_equal(state['corrections'], [], 'B 不发更正卡')

    # C：rid 未变（同一窗口仍超时）→ 交给正常逻辑，不对账、不 resolve
    state['resolved'].clear()
    ev_c = _ev(source_message_ids=['om_same'], planned_start=_dt(9), planned_end=_dt(13))
    rid_c = reminder.reminder_id(ev_c)
    state['events'] = [ev_c]
    state['records'] = [{'_id': rid_c, 'source_message_ids': ['om_same'],
                         'remind_open_id': 'ou_s3',
                         'first_reminded_at': _dt(13, 45).isoformat()}]  # 15 分内不升级
    state['get'] = {rid_c: {'_id': rid_c}}
    summary = asyncio.run(reminder.scan_once(now=_dt(14)))
    assert_equal(summary['reconciled'], 0, 'C 同 rid 不对账')
    assert_equal(state['resolved'], [], 'C 不 resolve')
  finally:
    workflow._parse_rows = orig['parse']
    build.build_events = orig['build_events']
    workflow.resync_recent = orig['resync']
    extract.enrich = orig['enrich']
    config.park_chat_map = orig['park_map']
    reminder._open_records = orig['open_records']
    reminder._get = orig['get']
    reminder._mark_resolved = orig['mark']
    reminder._send_notice = orig['send_notice']
    reminder._send_reminder_card = orig['send_card']
    reminder._send_cc = orig['send_cc']
    reminder._create = orig['create']
    change_source.load_messages_by_ids = orig['load_by_ids']
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = orig['cc']
    reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = orig['ops']


def test_scan_reconcile_out_of_window():
  """窗口外来源消息按 message_id 回库补载：
  D 补载到行且组出同 rid 事件 → 不 resolve、不发更正（核心回归）；
  E 库里查不到该行 → 判「报文已撤回」+ 提供更正；
  F 行还在但解析不出事件 → 不判撤回；
  G 回查失败 → 不判撤回。"""
  from service.scheduled_task.change_notice import build, config, extract, workflow
  from service.scheduled_task.change_notice import source as change_source

  orig = {
    'parse': workflow._parse_rows, 'parse_rows_fn': workflow.parse_message_rows,
    'build_events': build.build_events, 'resync': workflow.resync_recent,
    'enrich': extract.enrich, 'park_map': config.park_chat_map,
    'open_records': reminder._open_records, 'get': reminder._get,
    'mark': reminder._mark_resolved, 'send_notice': reminder._send_notice,
    'send_card': reminder._send_reminder_card, 'send_cc': reminder._send_cc,
    'create': reminder._create, 'load_by_ids': change_source.load_messages_by_ids,
    'cc': reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS,
    'ops': reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID,
  }
  state = {
    'events': [], 'records': [], 'get': {}, 'resolved': [], 'corrections': [],
    'rows': [], 'row_events': {}, 'load_error': False, 'load_calls': 0,
  }

  async def fake_enrich(parsed):
    return 0

  async def fake_resync(hours=None):
    return {}

  async def fake_open_records():
    return list(state['records'])

  async def fake_get(rid):
    return state['get'].get(rid)

  async def fake_mark(rid, reason, now):
    state['resolved'].append((rid, reason))

  async def fake_create(*a, **k):
    return None

  async def fake_card(*a, **k):
    return 'om_new'

  async def fake_cc(*a, **k):
    return None

  async def fake_send_notice(open_id, title, text, template):
    state['corrections'].append((open_id, title, text))
    return 'om'

  def fake_load_by_ids(message_ids, chat_ids=None):
    state['load_calls'] += 1
    if state['load_error']:
      raise RuntimeError('db down')
    wanted = set(message_ids)
    return [r for r in state['rows'] if r['message_id'] in wanted]

  def fake_parse_message_rows(rows, chat_to_park):
    return [{'message_id': r['message_id'], 'ev': state['row_events'].get(r['message_id'])}
            for r in rows]

  def fake_build_events(parsed):
    out = list(state['events'])
    for p in parsed:
      if p.get('ev') is not None:
        out.append(p['ev'])
    return out

  workflow._parse_rows = lambda *a, **k: []
  workflow.parse_message_rows = fake_parse_message_rows
  build.build_events = fake_build_events
  workflow.resync_recent = fake_resync
  extract.enrich = fake_enrich
  config.park_chat_map = lambda parks=None: {'廊坊': 'oc_x'}
  change_source.load_messages_by_ids = fake_load_by_ids
  reminder._open_records = fake_open_records
  reminder._get = fake_get
  reminder._mark_resolved = fake_mark
  reminder._create = fake_create
  reminder._send_reminder_card = fake_card
  reminder._send_cc = fake_cc
  reminder._send_notice = fake_send_notice
  reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = ''
  reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = 'ou_ops'
  try:
    # D：窗口内无事件，但窗口外的来源消息在库里且能组出同 rid 事件 → 不误判撤回
    ev_d = _ev(source_message_ids=['om_out'], planned_start=_dt(9), planned_end=_dt(11))
    rid_d = reminder.reminder_id(ev_d)
    state.update(events=[], rows=[{'message_id': 'om_out'}],
                 row_events={'om_out': ev_d},
                 records=[{'_id': rid_d, 'source_message_ids': ['om_out'],
                           'remind_open_id': 'ou_sender'}],
                 get={rid_d: {'_id': rid_d}}, load_error=False, load_calls=0)
    state['resolved'].clear()
    state['corrections'].clear()
    summary = asyncio.run(reminder.scan_once(now=_dt(12)))
    assert state['load_calls'] >= 1, 'D 应回库补载窗口外来源消息'
    assert_equal(summary['reconciled'], 0, 'D 不判撤回')
    assert_equal(summary['corrected'], 0, 'D 不发更正卡')
    assert_equal(state['resolved'], [], 'D 记录保持打开')

    # E：库里查不到该行（真撤回，行被删）→ 判撤回 + 更正卡
    state.update(events=[], rows=[], row_events={},
                 records=[{'_id': 'gone_rid', 'source_message_ids': ['om_gone'],
                           'remind_open_id': 'ou_sender', 'sender_name': '张三'}],
                 get={}, load_error=False, load_calls=0)
    state['resolved'].clear()
    state['corrections'].clear()
    summary = asyncio.run(reminder.scan_once(now=_dt(12)))
    assert_equal(summary['reconciled'], 1, 'E 真撤回被对账')
    assert_equal(summary['corrected'], 1, 'E 发更正卡')
    assert_equal(state['resolved'], [('gone_rid', '报文已撤回')], 'E resolve 原因')
    assert '群内撤回' in state['corrections'][0][2], 'E 更正卡正文写撤回'

    # F：行还在库里但解析不出事件（解析失败/被过滤）→ 不判撤回、不发更正
    state.update(events=[], rows=[{'message_id': 'om_bad'}], row_events={},
                 records=[{'_id': 'bad_rid', 'source_message_ids': ['om_bad'],
                           'remind_open_id': 'ou_sender'}],
                 get={}, load_error=False, load_calls=0)
    state['resolved'].clear()
    state['corrections'].clear()
    summary = asyncio.run(reminder.scan_once(now=_dt(12)))
    assert_equal(summary['reconciled'], 0, 'F 不判撤回')
    assert_equal(summary['corrected'], 0, 'F 不发更正卡')
    assert_equal(state['resolved'], [], 'F 记录保持打开')

    # G：回查异常 → 本轮不做撤回判定
    state.update(events=[], rows=[], row_events={},
                 records=[{'_id': 'err_rid', 'source_message_ids': ['om_err'],
                           'remind_open_id': 'ou_sender'}],
                 get={}, load_error=True, load_calls=0)
    state['resolved'].clear()
    state['corrections'].clear()
    summary = asyncio.run(reminder.scan_once(now=_dt(12)))
    assert_equal(summary['reconciled'], 0, 'G 查询失败不判撤回')
    assert_equal(summary['corrected'], 0, 'G 不发更正卡')
    assert_equal(state['resolved'], [], 'G 记录保持打开')
  finally:
    workflow._parse_rows = orig['parse']
    workflow.parse_message_rows = orig['parse_rows_fn']
    build.build_events = orig['build_events']
    workflow.resync_recent = orig['resync']
    extract.enrich = orig['enrich']
    config.park_chat_map = orig['park_map']
    change_source.load_messages_by_ids = orig['load_by_ids']
    reminder._open_records = orig['open_records']
    reminder._get = orig['get']
    reminder._mark_resolved = orig['mark']
    reminder._send_notice = orig['send_notice']
    reminder._send_reminder_card = orig['send_card']
    reminder._send_cc = orig['send_cc']
    reminder._create = orig['create']
    reminder.settings.CHANGE_REMINDER_CC_OPEN_IDS = orig['cc']
    reminder.settings.CHANGE_REMINDER_OPS_OPEN_ID = orig['ops']


def main():
  test_fingerprint()
  test_latest_planned_end()
  test_is_overdue()
  test_overdue_cap()
  test_escalation_due()
  test_render_change_text()
  test_human_delta()
  test_dm_copy()
  test_render_confirm_notice()
  test_sender_display()
  test_recipient()
  test_cc_open_ids()
  test_ops_open_id()
  test_send_cc()
  test_render_correction_notice()
  test_scan_reconcile()
  test_scan_reconcile_out_of_window()
  print('变更超时提醒自检通过')


if __name__ == '__main__':
  main()
