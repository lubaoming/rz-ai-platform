"""变更计划查询能力自检（纯 assert，不连库不联网）。

    python -m service.query.dcim_meta.tests.test_alter_plan_query

锁住四件事：
1. **注册**：两条能力在 `CAPABILITIES` 与 `client._HANDLERS`；category/domain/params 键；
   `param_enums` 键是 params 子集；描述含关键口径（与 mgmt 变更工单不同源等）；
   manifest 的分类/域中文名与平台定位。
2. **SQL 形态**：cluster 字符串/列表/None 三支、`NOT p.is_deleted`、LEFT JOIN dcim_spaces、
   `space_guid` → 递归子树 CTE、keyword 多列 OR、时间窗交集、count `count(*) AS n`、
   ORDER BY … DESC NULLS LAST + LIMIT/OFFSET；告警侧 LEFT JOIN dcim_alarms a。
3. **解码**：`_render_alter_plan`（epoch→北京时间、stop/is_enable 中文、None 保留）、
   `_decode_alarm`（status / alarm_level / alarm_type / shield_alarm）。
4. **handler 输出形态**（monkeypatch 掉 `client._Backend` 假连接）：`{records, total}`、
   `window` / `space` echo、行渲染、`stop='0'` 不被丢弃、默认 status='all'。
"""
from service.dcim_ingest.repository import DcimRepository
from service.query.base import manifest
from service.query.dcim_meta import capabilities as caps_mod
from service.query.dcim_meta import client


class _FakeCursor:
  def __init__(self, rows=None, one=None):
    self.calls: list = []
    self.rows = rows or []
    self.one = one

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False

  def execute(self, sql, params=None):
    self.calls.append((sql, params))

  def fetchall(self):
    return list(self.rows)

  def fetchone(self):
    return self.one


class _FakeConn:
  def __init__(self, rows=None, one=None):
    self.cur = _FakeCursor(rows=rows, one=one)

  def cursor(self):
    return self.cur


def _check_registry():
  by_id = {c.id: c for c in caps_mod.CAPABILITIES}
  plan = by_id['dcim_meta.query_alter_plans']
  alarm = by_id['dcim_meta.query_alter_plan_alarms']
  assert client._HANDLERS[plan.id] is client._query_alter_plans
  assert client._HANDLERS[alarm.id] is client._query_alter_plan_alarms

  for cap in (plan, alarm):
    assert cap.category == 'change' and cap.domain == 'alter_plan', cap.id
    assert cap.kind == 'query'
    assert cap.description
    assert cap.param_enums is not None
    assert set(cap.param_enums) <= set(cap.params), (cap.id, set(cap.param_enums) - set(cap.params))

  # 意图路由按 category 派生标签 → 新分类自动进 all_intent_labels()
  assert manifest._CATEGORY_LABELS['change'] == '变更'
  assert manifest._DOMAIN_LABELS['alter_plan'] == '变更计划'
  assert '变更计划' in manifest._PLATFORM_DEFINITIONS['dcim_meta']

  # 口径提示在描述里
  assert '变更计划' in plan.description
  assert 'mgmt' in plan.description and '变更工单' in plan.description
  assert 'parentPlan' in plan.description and '交集' in plan.description
  assert 'eventLogId:alterationPlanId' in alarm.description
  assert 'query_alarms' in alarm.description

  # 关键参数键
  base = {'cluster', 'park', 'space', 'space_guid', 'keyword', 'start_ms', 'end_ms',
          'page', 'page_size'}
  assert base <= set(plan.params)
  assert {'parent_plan_id', 'stop', 'is_enable', 'is_execute', 'is_alarm'} <= set(plan.params)
  assert base <= set(alarm.params)
  assert {'alteration_plan_id', 'event_log_id', 'mgr_obj_id', 'level', 'status'} <= set(
    alarm.params)


def _repo() -> DcimRepository:
  return DcimRepository(dsn='postgresql://unused')


def _check_sql_plans():
  repo = _repo()
  sql, args = repo._alter_plans_sql('廊坊A')
  assert 'FROM dcim_alter_plans p' in sql
  assert 'LEFT JOIN dcim_spaces s ON s.cluster = p.cluster AND s.guid = p.addr_id' in sql
  assert 'p.cluster = %s' in sql and 'NOT p.is_deleted' in sql, sql
  assert args == ['廊坊A'], args

  # 园区列表 → = ANY
  sql, args = repo._alter_plans_sql(['廊坊A', '廊坊B1M1'])
  assert 'p.cluster = ANY(%s)' in sql, sql
  assert args == [['廊坊A', '廊坊B1M1']], args

  # cluster 为空 → 跨园区，不拼 cluster 条件
  sql, args = repo._alter_plans_sql(None)
  assert 'p.cluster = %s' not in sql and 'p.cluster = ANY' not in sql, sql
  assert 'WHERE NOT p.is_deleted' in sql
  assert args == [], args

  # space_guid → 递归子树 CTE + JOIN sub（按 p.addr_id）
  sql, args = repo._alter_plans_sql('廊坊A', space_guid='S-GUID')
  assert sql.startswith('WITH RECURSIVE sub AS'), sql[:60]
  assert 'JOIN sub ON p.cluster = sub.cluster AND p.addr_id = sub.guid' in sql, sql
  # CTE 占俩参数（cluster, guid），WHERE 的 cluster 在第三位
  assert args == ['廊坊A', 'S-GUID', '廊坊A'], args

  # 列表 cluster + space_guid → 无园区版 CTE（只按 guid 锚定）
  sql, args = repo._alter_plans_sql(['廊坊A'], space_guid='S-GUID')
  assert 'WHERE guid = %s' in sql and 'cluster = %s' not in sql.split('SELECT', 2)[0], sql
  assert args == ['S-GUID', ['廊坊A']], args

  # 等值过滤（stop=0 不能被当成 falsy 丢掉）
  sql, args = repo._alter_plans_sql('廊坊A', stop=0, is_enable=1, is_execute=0, is_alarm=1)
  for col in ('p.stop', 'p.is_enable', 'p.is_execute', 'p.is_alarm'):
    assert f'{col} = %s' in sql, (col, sql)
  assert args == ['廊坊A', 0, 1, 0, 1], args

  sql, args = repo._alter_plans_sql('廊坊A', parent_plan_id='p-parent-1')
  assert 'p.parent_plan_id = %s' in sql and args == ['廊坊A', 'p-parent-1'], args

  # keyword → 5 列 OR
  sql, args = repo._alter_plans_sql('廊坊A', keyword='空调')
  assert sql.count('ILIKE %s') == 5, sql
  assert sql.count(' OR ') == 4, sql
  for col in ('p.guid', 'p.plan_name', 'p.plan_desc', 'p.parent_plan_name', 's.name'):
    assert f'{col} ILIKE %s' in sql, (col, sql)
  assert args == ['廊坊A'] + ['%空调%'] * 5, args

  # 时间窗交集：end_time >= start_s AND start_time <= end_s
  sql, args = repo._alter_plans_sql('廊坊A', start_s=100, end_s=200)
  assert 'p.end_time >= %s' in sql and 'p.start_time <= %s' in sql, sql
  assert args == ['廊坊A', 100, 200], args

  # count → count(*) AS n
  sql, _ = repo._alter_plans_sql('廊坊A', count=True)
  assert sql.startswith('SELECT count(*) AS n FROM dcim_alter_plans p'), sql

  # find / count 走同一套 + ORDER BY DESC NULLS LAST + LIMIT/OFFSET
  fake = _FakeConn(rows=[{'guid': 'p-1'}], one={'n': 7})
  repo._conn = fake
  rows = repo.find_alter_plans('廊坊A', stop=0, limit=50, offset=10)
  assert rows == [{'guid': 'p-1'}]
  sql, args = fake.cur.calls[0]
  assert 'ORDER BY p.start_time DESC NULLS LAST, p.guid LIMIT %s OFFSET %s' in sql, sql
  assert args == ['廊坊A', 0, 50, 10], args
  assert repo.count_alter_plans('廊坊A', keyword='空调') == 7
  sql2, _ = fake.cur.calls[1]
  assert 'SELECT count(*) AS n' in sql2


def _check_sql_alarms():
  repo = _repo()
  sql, args = repo._alter_plan_alarms_sql('廊坊A')
  assert 'FROM dcim_alter_plan_alarms pa' in sql
  assert (
    'LEFT JOIN dcim_alarms a ON a.cluster = pa.cluster AND a.guid = pa.event_log_id' in sql
  ), sql
  assert 'LEFT JOIN dcim_spaces s ON s.cluster = pa.cluster AND s.guid = pa.addr_id' in sql
  assert 'NOT pa.is_deleted' in sql and 'pa.cluster = %s' in sql, sql
  # 默认 status='all' → TRUE，不能是悬空条件
  assert 'TRUE' in sql, sql
  assert args == ['廊坊A'], args

  sql, args = repo._alter_plan_alarms_sql('廊坊A', status='active')
  assert "a.status <> '3'" in sql, sql

  sql, args = repo._alter_plan_alarms_sql('廊坊A', status='recovered')
  assert "a.status = '3'" in sql, sql

  sql, args = repo._alter_plan_alarms_sql('廊坊A', status='1')
  assert 'a.status = %s' in sql and args == ['廊坊A', '1'], args

  sql, args = repo._alter_plan_alarms_sql('廊坊A', level='重要')
  assert 'a.alarm_level >= %s' in sql and args == ['廊坊A', 3], args
  sql, args = repo._alter_plan_alarms_sql('廊坊A', level='urgent')
  assert args == ['廊坊A', 4], args

  sql, args = repo._alter_plan_alarms_sql(
    '廊坊A', alteration_plan_id='p-1', event_log_id='evt-1', mgr_obj_id='dev-1',
  )
  assert 'pa.alteration_plan_id = %s' in sql and 'pa.event_log_id = %s' in sql
  assert 'pa.mgr_obj_id = %s' in sql, sql
  assert args == ['廊坊A', 'p-1', 'evt-1', 'dev-1'], args

  sql, args = repo._alter_plan_alarms_sql('廊坊A', keyword='回风')
  assert sql.count('ILIKE %s') == 6, sql
  assert sql.count(' OR ') == 5, sql
  for col in ('pa.addr_name', 'pa.mgr_obj_name', 'pa.mgr_obj_attribute_name',
              'pa.content', 'pa.event_log_id', 's.name'):
    assert f'{col} ILIKE %s' in sql, (col, sql)
  assert args == ['廊坊A'] + ['%回风%'] * 6, args

  sql, args = repo._alter_plan_alarms_sql('廊坊A', start_s=100, end_s=200)
  assert 'pa.alarm_time >= %s' in sql and 'pa.alarm_time <= %s' in sql, sql
  assert args == ['廊坊A', 100, 200], args

  # space_guid → CTE + JOIN sub 按 pa.addr_id
  sql, args = repo._alter_plan_alarms_sql('廊坊A', space_guid='S-GUID')
  assert sql.startswith('WITH RECURSIVE sub AS'), sql[:60]
  assert 'JOIN sub ON pa.cluster = sub.cluster AND pa.addr_id = sub.guid' in sql, sql

  # 列表 cluster → = ANY
  sql, args = repo._alter_plan_alarms_sql(['廊坊A', '廊坊B1M1'])
  assert 'pa.cluster = ANY(%s)' in sql and args == [['廊坊A', '廊坊B1M1']], args

  sql, _ = repo._alter_plan_alarms_sql('廊坊A', count=True)
  assert sql.startswith('SELECT count(*) AS n FROM dcim_alter_plan_alarms pa'), sql

  fake = _FakeConn(rows=[{'guid': 'evt-1:p-1'}], one={'n': 3})
  repo._conn = fake
  rows = repo.find_alter_plan_alarms('廊坊A', status='active', limit=20, offset=40)
  assert rows == [{'guid': 'evt-1:p-1'}]
  sql, args = fake.cur.calls[0]
  assert 'ORDER BY pa.alarm_time DESC NULLS LAST, pa.guid LIMIT %s OFFSET %s' in sql, sql
  assert args == ['廊坊A', 20, 40], args
  assert repo.count_alter_plan_alarms('廊坊A', alteration_plan_id='p-1') == 3
  sql2, args2 = fake.cur.calls[1]
  assert 'SELECT count(*) AS n' in sql2 and args2 == ['廊坊A', 'p-1'], args2


def _check_render():
  row = {
    'cluster': '廊坊A', 'guid': 'p-leaf-1', 'plan_name': '更换空调滤网',
    'start_time': 1797300000, 'end_time': 1797386400,
    'execute_start_time': None, 'execute_end_time': None,
    'create_time': 1797200000, 'operator_time': 1797300000,
    'stop': 0, 'is_enable': 1, 'is_execute': 0, 'is_alarm': 1,
  }
  out = client._render_alter_plan(dict(row))
  assert out['start_time'] == '2026-12-15 10:00:00', out['start_time']
  assert out['end_time'] == '2026-12-16 10:00:00', out['end_time']
  assert out['create_time'] == '2026-12-14 06:13:20', out['create_time']
  assert out['operator_time'] == '2026-12-15 10:00:00', out['operator_time']
  assert out['execute_start_time'] is None and out['execute_end_time'] is None
  assert out['stop'] == '进行中' and out['is_enable'] == '启用', out
  assert out['is_execute'] == 0 and out['is_alarm'] == 1, out
  # 原入参不被改坏（handler 传入的是 DB 行副本）
  assert row['stop'] == 0

  end = client._render_alter_plan(dict(
    row, stop=1, is_enable=2, execute_start_time=1797303600,
  ))
  assert end['stop'] == '已结束' and end['is_enable'] == '停用', end
  assert end['execute_start_time'] == '2026-12-15 11:00:00', end['execute_start_time']

  # 未知码值原样保留；None 保留
  other = client._render_alter_plan({
    'stop': 9, 'is_enable': None, 'start_time': None,
  })
  assert other['stop'] == 9 and other['is_enable'] is None and other['start_time'] is None

  # 告警行解码
  a = {
    'status': '1', 'alarm_level': 3, 'alarm_type': 0,
    'shield_alarm': False, 'remove_time': None,
  }
  client._decode_alarm(a)
  assert a['status'] == '触发' and a['alarm_level'] == '重要', a
  assert a['alarm_type'] == '普通告警' and a['shield_alarm'] == '未屏蔽', a
  assert a['remove_time'] is None

  b = {'status': '3', 'alarm_level': 4, 'alarm_type': 1, 'shield_alarm': True}
  client._decode_alarm(b)
  assert b == {
    'status': '恢复', 'alarm_level': '紧急',
    'alarm_type': '通讯告警', 'shield_alarm': '屏蔽告警',
  }, b

  # shield_alarm=None（老数据未上报）保持 NULL，别当未屏蔽
  c = {'status': None, 'alarm_level': None, 'alarm_type': None, 'shield_alarm': None}
  client._decode_alarm(c)
  assert all(v is None for v in c.values()), c


class _FakePg:
  def __init__(self, *, spaces=None, plan_rows=None, plan_total=0,
               alarm_rows=None, alarm_total=0):
    self.spaces = spaces or []
    self.plan_rows = plan_rows or []
    self.plan_total = plan_total
    self.alarm_rows = alarm_rows or []
    self.alarm_total = alarm_total
    self.calls: list = []

  def find_space_roots(self, cluster, space):
    self.calls.append(('find_space_roots', cluster, {'space': space}))
    return list(self.spaces)

  def count_alter_plans(self, cluster, **kw):
    self.calls.append(('count_alter_plans', cluster, kw))
    return self.plan_total

  def find_alter_plans(self, cluster, **kw):
    self.calls.append(('find_alter_plans', cluster, kw))
    return [dict(r) for r in self.plan_rows]

  def count_alter_plan_alarms(self, cluster, **kw):
    self.calls.append(('count_alter_plan_alarms', cluster, kw))
    return self.alarm_total

  def find_alter_plan_alarms(self, cluster, **kw):
    self.calls.append(('find_alter_plan_alarms', cluster, kw))
    return [dict(r) for r in self.alarm_rows]


class _FakeBackend:
  def __init__(self, pg: _FakePg):
    self.pg = pg
    self.td = None

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False


def _call(pg: _FakePg, fn, params: dict):
  orig = client._Backend
  client._Backend = lambda: _FakeBackend(pg)
  try:
    return fn(params)
  finally:
    client._Backend = orig


def _plan_row(**extra) -> dict:
  raw = {
    'cluster': '廊坊A', 'guid': 'p-leaf-1', 'plan_name': '更换空调滤网',
    'plan_desc': 'A1 101 机房', 'addr_id': 'space-1',
    'space_name': '廊坊园区A1数据中心M1一层101机房',
    'parent_plan_id': 'p-parent-1', 'parent_plan_name': '空调维护',
    'start_time': 1797300000, 'end_time': 1797386400,
    'stop': 0, 'is_enable': 1, 'is_execute': 0, 'is_alarm': 1,
    'execute_start_time': None, 'execute_end_time': None,
    'create_time': 1797200000, 'create_user_id': 'u0',
    'execute_start_user_id': None, 'execute_end_user_id': None,
    'operator_id': '1001', 'operator_time': 1797300000,
  }
  raw.update(extra)
  return raw


def _alarm_row(**extra) -> dict:
  raw = {
    'cluster': '廊坊A', 'guid': 'evt-0001:p-leaf-1', 'event_log_id': 'evt-0001',
    'alteration_plan_id': 'p-leaf-1', 'addr_id': 'space-1',
    'space_name': '廊坊园区A1数据中心M1一层101机房', 'addr_name': 'A1 101 机房',
    'building': 'A1', 'mgr_obj_id': 'dev-1', 'mgr_obj_name': '空调 1',
    'mgr_obj_attribute_id': 'HT_Temp', 'mgr_obj_attribute_name': '回风温度',
    'standard_id': 'std-1', 'standard_type_id': 'st-1', 'content': '回风温度过高',
    'alarm_value': 35.0, 'unit': '℃', 'alarm_time': 1797300123, 'order_no': 123,
    'status': '1', 'alarm_level': 3, 'alarm_type': 0,
    'shield_alarm': False, 'remove_time': 0,
  }
  raw.update(extra)
  return raw


def _check_handler_plans():
  space_row = {'cluster': '廊坊A', 'name': '廊坊园区A1数据中心', 'guid': 'guid-a1'}
  pg = _FakePg(
    spaces=[space_row],
    plan_rows=[_plan_row()],
    plan_total=3,
  )
  out = _call(pg, client._query_alter_plans, {
    'cluster': '廊坊A', 'space': 'A1', 'stop': '0',
    'start_ms': '2026-12-15', 'end_ms': '2026-12-16',
  })
  assert out['total'] == 3, out
  assert out['space'] == space_row, out['space']
  assert out['window'] == {
    'start': '2026-12-15 00:00:00', 'end': '2026-12-16 23:59:59',
  }, out['window']
  assert len(out['records']) == 1
  rec = out['records'][0]
  assert rec['start_time'] == '2026-12-15 10:00:00', rec
  assert rec['end_time'] == '2026-12-16 10:00:00', rec
  assert rec['create_time'] == '2026-12-14 06:13:20', rec
  assert rec['stop'] == '进行中' and rec['is_enable'] == '启用', rec
  assert rec['is_execute'] == 0 and rec['is_alarm'] == 1, rec
  assert rec['execute_start_time'] is None, rec

  names = [c[0] for c in pg.calls]
  assert names[0] == 'find_space_roots' and pg.calls[0][2] == {'space': 'A1'}, pg.calls
  count_kw = pg.calls[1][2]
  find_kw = pg.calls[2][2]
  for kw in (count_kw, find_kw):
    assert kw['space_guid'] == 'guid-a1', kw
    assert kw['stop'] == 0, kw          # 0 不能被当 falsy 丢掉
    assert kw['start_s'] == client._epoch_seconds('2026-12-15'), kw
    assert kw['end_s'] == client._epoch_seconds('2026-12-16 23:59:59'), kw
    assert kw['keyword'] is None and kw['parent_plan_id'] is None, kw
  assert find_kw['limit'] == 100 and find_kw['offset'] == 0, find_kw

  # 无 space / 无时间窗 → 不带 space / window 键；跨园区（cluster 不传）
  pg2 = _FakePg(plan_rows=[], plan_total=0)
  out2 = _call(pg2, client._query_alter_plans, {'page': '2', 'page_size': '20'})
  assert out2 == {'records': [], 'total': 0}, out2
  kw2 = pg2.calls[1][2]
  assert pg2.calls[0][1] is None, pg2.calls
  assert kw2['space_guid'] is None and kw2['start_s'] is None and kw2['end_s'] is None
  assert kw2['stop'] is None and kw2['is_enable'] is None, kw2
  assert kw2['limit'] == 20 and kw2['offset'] == 20, kw2


def _check_handler_alarms():
  pg = _FakePg(alarm_rows=[_alarm_row()], alarm_total=2)
  out = _call(pg, client._query_alter_plan_alarms, {
    'cluster': '廊坊A', 'alteration_plan_id': 'p-leaf-1',
    'status': 'active', 'start_ms': 1797300000,
  })
  assert out['total'] == 2 and len(out['records']) == 1, out
  assert 'space' not in out, out
  assert out['window'] == {'start': '2026-12-15 10:00:00', 'end': None}, out['window']
  rec = out['records'][0]
  assert rec['alarm_time'] == '2026-12-15 10:02:03', rec
  assert rec['remove_time'] is None, rec      # 0 是未恢复哨兵 → None
  assert rec['status'] == '触发' and rec['alarm_level'] == '重要', rec
  assert rec['alarm_type'] == '普通告警' and rec['shield_alarm'] == '未屏蔽', rec
  assert rec['guid'] == 'evt-0001:p-leaf-1'

  find_kw = pg.calls[1][2]
  assert find_kw['alteration_plan_id'] == 'p-leaf-1', find_kw
  assert find_kw['status'] == 'active', find_kw
  assert find_kw['start_s'] == 1797300000 and find_kw['end_s'] is None, find_kw
  assert find_kw['limit'] == 100 and find_kw['offset'] == 0, find_kw

  # 默认 status='all'；无 space / 时间窗 → 不 echo
  pg2 = _FakePg(alarm_rows=[_alarm_row(shield_alarm=None, status=None,
                                        alarm_level=None, alarm_type=None)])
  out2 = _call(pg2, client._query_alter_plan_alarms, {'cluster': '廊坊A'})
  assert set(out2) == {'records', 'total'}, out2
  kw = pg2.calls[0][2]
  assert kw['status'] == 'all', kw
  r2 = out2['records'][0]
  assert r2['shield_alarm'] is None and r2['status'] is None, r2
  assert r2['alarm_level'] is None and r2['alarm_type'] is None, r2


if __name__ == '__main__':
  _check_registry()
  _check_sql_plans()
  _check_sql_alarms()
  _check_render()
  _check_handler_plans()
  _check_handler_alarms()
  print('变更计划查询能力自检通过（6 项）')
