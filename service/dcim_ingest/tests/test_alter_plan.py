"""变更计划（`ems-alter-plan` / `ems-alter-plan-alarm`）解析与落库自检（纯 assert，不联网不连库）。

    python -m service.dcim_ingest.tests.test_alter_plan

锁住几件事：
1. **计划解析**：时间窗取 parentPlan（叶子 plan.startTime 恒 0 → NULL 而非 0）；
   stop/isEnable/isExecute/isAlarm 解码；缺 planId 抛错；缺字段一律 None；
2. **告警解析**：复合 guid `eventLogId:alterationPlanId` 去重、两列拆出、value int/float、
   时间进 epoch 秒（毫秒归一）；
3. **注册与建表**：PARSERS/TABLES 登记齐全；parse 出的每个字段名都真在 DDL 里
   （写错列名不会报错，只会静默写不进）；
4. **SQL 形态**：apply_batch 生成当前态 UPSERT + 历史 `ON CONFLICT DO NOTHING`。
"""
import re

from service.dcim_ingest.models import (
  PARSERS, TABLES, parse_alter_plan, parse_alter_plan_alarm,
)
from service.dcim_ingest.repository import DcimRepository
from service.dcim_ingest.schema import SCHEMA_STATEMENTS


def _plan_raw(**extra) -> dict:
  raw = {
    'planId': 'p-leaf-1',
    'addrId': 'space-1',
    'userId': 1001,
    'time': 1797300000,
    'stop': 0,
    'plan': {
      'alterationPlanId': 'p-leaf-1',
      'alterationPlanName': '更换空调滤网',
      'alterationDescribe': 'A1 101 机房',
      'alterationAddrId': 'space-1',
      'startTime': 0,
      'endTime': 0,
      'isEnable': 1,
      'isExecute': 0,
      'isAlarm': 0,
      'executeStartTime': 0,
      'executeEndTime': 0,
      'createTime': 1797200000,
      'createUserId': 'u0',
      'executeStartUserId': '',
      'executeEndUserId': '',
      'parentId': 'p-parent-1',
    },
    'parentPlan': {
      'alterationPlanId': 'p-parent-1',
      'alterationPlanName': '空调维护',
      'startTime': 1797300000,
      'endTime': 1797386400,
      'parentId': '9999',
    },
    'shieldList': [{'mgrObjId': 'dev-1', 'operatorId': 'u1', 'operatorTime': 1797300000}],
    'scopeList': [{'mgrObjId': 'dev-1'}],
  }
  raw.update(extra)
  return raw


def _alarm_raw(**extra) -> dict:
  raw = {
    'eventLogId': 'evt-0001',
    'alterationPlanId': 'p-leaf-1',
    'addrId': 'space-1',
    'addrName': 'A1 101 机房',
    'building': 'A1',
    'mgrObjId': 'dev-1',
    'mgrObjName': '空调 1',
    'mgrObjAttributeId': 'HT_Temp',
    'mgrObjAttributeName': '回风温度',
    'standardId': 'std-1',
    'standardTypeId': 'st-1',
    'content': '回风温度过高',
    'value': 35,
    'unit': '℃',
    'alarmTime': 1797300123,
    'orderNo': 123456789012345678,
  }
  raw.update(extra)
  return raw


def _check_parse_plan():
  rec = parse_alter_plan(_plan_raw())
  assert rec.guid == 'p-leaf-1', rec.guid
  assert rec.op == 'upsert'
  v = rec.values
  # 时间窗取 parentPlan，不是叶子 plan（那边恒 0 → None）
  assert v['start_time'] == 1797300000 and v['end_time'] == 1797386400, v
  assert v['parent_plan_id'] == 'p-parent-1' and v['parent_plan_name'] == '空调维护', v
  assert v['plan_name'] == '更换空调滤网' and v['plan_desc'] == 'A1 101 机房', v
  assert v['addr_id'] == 'space-1'
  assert v['stop'] == 0 and v['is_enable'] == 1 and v['is_execute'] == 0 and v['is_alarm'] == 0
  assert v['operator_id'] == '1001' and v['operator_time'] == 1797300000, v
  assert v['create_time'] == 1797200000 and v['create_user_id'] == 'u0'
  assert v['execute_start_time'] is None and v['execute_end_time'] is None
  assert v['execute_start_user_id'] is None and v['execute_end_user_id'] is None
  assert rec.payload is not None and 'scopeList' in rec.payload

  # 结束推送：stop=1, isEnable=2, isExecute=1, isAlarm=1 + 执行时间
  end = _plan_raw(stop=1, plan={
    **_plan_raw()['plan'],
    'isEnable': 2, 'isExecute': 1, 'isAlarm': 1,
    'executeStartTime': 1797300600, 'executeEndTime': 1797303600,
    'executeStartUserId': 'u2', 'executeEndUserId': 'u3',
  })
  ev = parse_alter_plan(end).values
  assert ev['stop'] == 1 and ev['is_enable'] == 2 and ev['is_execute'] == 1 and ev['is_alarm'] == 1
  assert ev['execute_start_time'] == 1797300600 and ev['execute_end_time'] == 1797303600
  assert ev['execute_start_user_id'] == 'u2' and ev['execute_end_user_id'] == 'u3'

  # 毫秒时间戳归一成秒（防上游改口径）
  ms = _plan_raw(plan={**_plan_raw()['plan'], 'createTime': 1797200000000})
  assert parse_alter_plan(ms).values['create_time'] == 1797200000

  # 缺字段 → None，不报错
  bare = parse_alter_plan({'planId': 'p-bare'})
  assert bare.guid == 'p-bare'
  assert all(x is None for x in bare.values.values()), bare.values

  # planId 缺失 → 报错（进 DLQ，不能静默落一条空 guid）
  try:
    parse_alter_plan({'plan': {}})
    assert False, 'missing planId should raise'
  except ValueError:
    pass


def _check_parse_alarm():
  rec = parse_alter_plan_alarm(_alarm_raw())
  assert rec.guid == 'evt-0001:p-leaf-1', rec.guid
  v = rec.values
  assert v['event_log_id'] == 'evt-0001' and v['alteration_plan_id'] == 'p-leaf-1', v
  assert v['alarm_time'] == 1797300123
  assert v['alarm_value'] == 35.0 and isinstance(v['alarm_value'], float)
  assert v['order_no'] == 123456789012345678
  assert v['addr_id'] == 'space-1' and v['addr_name'] == 'A1 101 机房' and v['building'] == 'A1'
  assert v['mgr_obj_id'] == 'dev-1' and v['mgr_obj_attribute_id'] == 'HT_Temp'
  assert v['standard_id'] == 'std-1' and v['standard_type_id'] == 'st-1'
  assert v['content'] == '回风温度过高' and v['unit'] == '℃'

  # 同一 eventLogId 挂不同计划 → 两个 guid，不互相覆盖
  other = parse_alter_plan_alarm(_alarm_raw(alterationPlanId='p-leaf-2'))
  assert other.guid == 'evt-0001:p-leaf-2' and other.guid != rec.guid
  assert other.values['alteration_plan_id'] == 'p-leaf-2'

  # value 小数 / 垃圾值；alarmTime 毫秒归一
  fl = parse_alter_plan_alarm(_alarm_raw(value=12.5))
  assert fl.values['alarm_value'] == 12.5
  bad = parse_alter_plan_alarm(_alarm_raw(value='oops'))
  assert bad.values['alarm_value'] is None
  ms = parse_alter_plan_alarm(_alarm_raw(alarmTime=1797300123000))
  assert ms.values['alarm_time'] == 1797300123

  # 缺关键键 → 报错
  for drop in ('eventLogId', 'alterationPlanId'):
    raw = _alarm_raw()
    raw.pop(drop)
    try:
      parse_alter_plan_alarm(raw)
      assert False, f'missing {drop} should raise'
    except ValueError:
      pass


def _ddl_chunk(table: str) -> str:
  for stmt in SCHEMA_STATEMENTS:
    if f'CREATE TABLE IF NOT EXISTS {table} ' in stmt:
      return stmt.split('(', 1)[1].rsplit(')', 1)[0]
  raise AssertionError(f'DDL missing table {table}')


def _check_registry_and_ddl():
  assert PARSERS['alter_plan'] is parse_alter_plan
  assert PARSERS['alter_plan_alarm'] is parse_alter_plan_alarm
  assert TABLES['alter_plan'] == ('dcim_alter_plans', 'dcim_alter_plan_history')
  assert TABLES['alter_plan_alarm'] == (
    'dcim_alter_plan_alarms', 'dcim_alter_plan_alarm_history',
  )
  # parse 出的每个字段名必须真在 DDL 里（拼错列名不会报错、只会静默写不进去）
  for kind, sample in (
    ('alter_plan', parse_alter_plan(_plan_raw()).values),
    ('alter_plan_alarm', parse_alter_plan_alarm(_alarm_raw()).values),
  ):
    cur_table, hist_table = TABLES[kind]
    chunk = _ddl_chunk(cur_table)
    for col in sample:
      assert re.search(rf'^\s*{col}\s+', chunk, re.M), (cur_table, col)
    for col in ('cluster', 'guid', 'payload', 'is_deleted', 'deleted_at',
                'created_at', 'updated_at'):
      assert re.search(rf'^\s*{col}\s+', chunk, re.M), (cur_table, col)
    assert 'PRIMARY KEY (cluster, guid)' in chunk, cur_table
    hchunk = _ddl_chunk(hist_table)
    assert 'UNIQUE (cluster, kafka_topic, partition, "offset")' in hchunk, hist_table


class _FakeCursor:
  def __init__(self):
    self.calls: list[tuple[str, tuple]] = []

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False

  def execute(self, sql, params=None):
    self.calls.append((sql, params))


class _FakeConn:
  def __init__(self):
    self.cur = _FakeCursor()
    self.commits = 0

  def cursor(self):
    return self.cur

  def commit(self):
    self.commits += 1


def _check_apply_sql():
  repo = DcimRepository(dsn='postgresql://unused')
  fake = _FakeConn()
  repo._conn = fake
  meta = {'cluster': '廊坊A', 'topic': 't', 'partition': 0, 'offset': 1}
  repo.apply_batch('alter_plan', [(parse_alter_plan(_plan_raw()), meta)])
  assert len(fake.cur.calls) == 2, fake.cur.calls
  upsert, hist = fake.cur.calls[0][0], fake.cur.calls[1][0]
  assert 'INSERT INTO "dcim_alter_plans"' in upsert
  assert 'ON CONFLICT (cluster, guid) DO UPDATE SET' in upsert, upsert
  assert 'is_deleted = FALSE, deleted_at = NULL, updated_at = now()' in upsert
  assert 'INSERT INTO "dcim_alter_plan_history"' in hist
  assert 'ON CONFLICT (cluster, kafka_topic, partition, "offset") DO NOTHING' in hist
  assert fake.commits == 1

  fake2 = _FakeConn()
  repo._conn = fake2
  repo.apply_batch('alter_plan_alarm', [(parse_alter_plan_alarm(_alarm_raw()), meta)])
  upsert2, hist2 = fake2.cur.calls[0][0], fake2.cur.calls[1][0]
  assert 'INSERT INTO "dcim_alter_plan_alarms"' in upsert2, upsert2
  assert 'INSERT INTO "dcim_alter_plan_alarm_history"' in hist2, hist2
  # 复合 guid 落在 guid 参数位
  assert fake2.cur.calls[0][1][1] == 'evt-0001:p-leaf-1', fake2.cur.calls[0][1]


if __name__ == '__main__':
  _check_parse_plan()
  _check_parse_alarm()
  _check_registry_and_ddl()
  _check_apply_sql()
  print('变更计划接入自检通过（4 项）')
