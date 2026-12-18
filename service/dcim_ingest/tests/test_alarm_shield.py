"""屏蔽告警（`shieldAlarm`）落库与查询自检（纯 assert，不联网、不连库）。

    python -m service.dcim_ingest.tests.test_alarm_shield

锁住四件事：
1. **报文解析**：`shieldAlarm` 是布尔/数字/字符串宽松解析（true/false），缺省或认不出 → None；
2. **筛选片段**：`_alarm_shield_filter` 各写法映射，空/认不出不加条件（`IS FALSE` 不含 NULL）；
3. **SQL 构造**：带 `shield_alarm` 时 WHERE 加条件，不传时与旧行为一致；
4. **返回解码**：`_decode_alarm` 的 bool → 中文，NULL 保持 None（不当未屏蔽）。
"""
from service.dcim_ingest.models import _bool_or_none, parse_alarm
from service.dcim_ingest.repository import DcimRepository
from service.query.dcim_meta.client import _decode_alarm


def _raw(**extra) -> dict:
  raw = {'event_log_id': 'evt-0001', 'status': '1', 'timestamp': 1792479166}
  raw.update(extra)
  return raw


def _check_bool_or_none():
  assert _bool_or_none(None) is None
  assert _bool_or_none(True) is True
  assert _bool_or_none(False) is False
  assert _bool_or_none(1) is True
  assert _bool_or_none(0) is False
  assert _bool_or_none('true') is True and _bool_or_none(' TRUE ') is True
  assert _bool_or_none('false') is False and _bool_or_none(' False ') is False
  assert _bool_or_none('1') is True and _bool_or_none('0') is False
  assert _bool_or_none('yes') is True and _bool_or_none('no') is False
  for junk in ('', '  ', 'maybe', '2', '未知'):
    assert _bool_or_none(junk) is None, junk


def _check_parse_alarm():
  assert parse_alarm(_raw(shieldAlarm=True)).values['shield_alarm'] is True
  assert parse_alarm(_raw(shieldAlarm=False)).values['shield_alarm'] is False
  # 缺键 / 垃圾值 → None（老数据未上报，不是「未屏蔽」）
  assert parse_alarm(_raw()).values['shield_alarm'] is None
  assert parse_alarm(_raw(shieldAlarm='garbage')).values['shield_alarm'] is None
  assert parse_alarm(_raw(shieldAlarm='true')).values['shield_alarm'] is True


def _check_filter():
  repo = DcimRepository(dsn='postgresql://unused')
  for val in ('true', '1', '屏蔽', '屏蔽告警', '已屏蔽', ' TRUE '):
    assert repo._alarm_shield_filter(val) == 'a.shield_alarm IS TRUE', val
  for val in ('false', '0', '未屏蔽', '未屏蔽告警', '不屏蔽', 'False'):
    assert repo._alarm_shield_filter(val) == 'a.shield_alarm IS FALSE', val
  for val in ('all', '全部', '所有'):
    assert repo._alarm_shield_filter(val) == 'TRUE', val
  for val in ('', '  ', 'weird'):
    assert repo._alarm_shield_filter(val) == '', val


def _check_sql():
  repo = DcimRepository(dsn='postgresql://unused')
  # 带 shield_alarm：WHERE 出现屏蔽条件（count 与列表同判据）
  sql_true, _ = repo._alarms_sql('廊坊A', shield_alarm='true', count=True)
  assert 'a.shield_alarm IS TRUE' in sql_true, sql_true
  sql_false, _ = repo._alarms_sql(['廊坊A'], shield_alarm='未屏蔽', count=True)
  assert 'a.shield_alarm IS FALSE' in sql_false, sql_false
  # 不带 / 认不出：与旧行为一致，WHERE 无 shield 条件
  for kw in ({}, {'shield_alarm': None}, {'shield_alarm': 'weird'}):
    sql, _ = repo._alarms_sql('廊坊A', count=True, **kw)
    assert 'a.shield_alarm IS' not in sql and 'TRUE' not in sql.split('WHERE', 1)[1], sql
  # all → 恒真不加筛选
  sql_all, _ = repo._alarms_sql('廊坊A', shield_alarm='all', count=True)
  assert 'a.shield_alarm IS' not in sql_all, sql_all
  # 与 status 同时给：两个条件都在（AND 连接）
  sql_both, _ = repo._alarms_sql('廊坊A', status='all', shield_alarm='true', count=True)
  assert 'a.shield_alarm IS TRUE' in sql_both, sql_both
  sql_st, _ = repo._alarms_sql('廊坊A', status='active', shield_alarm='true', count=True)
  assert "a.status <> '3' AND a.shield_alarm IS TRUE" in sql_st, sql_st


def _check_decode():
  row = {'shield_alarm': True}
  _decode_alarm(row)
  assert row['shield_alarm'] == '屏蔽告警', row
  row = {'shield_alarm': False}
  _decode_alarm(row)
  assert row['shield_alarm'] == '未屏蔽', row
  row = {'shield_alarm': None}
  _decode_alarm(row)
  assert row['shield_alarm'] is None, row     # NULL 保持 None，不当未屏蔽
  row = {}
  _decode_alarm(row)
  assert 'shield_alarm' not in row, row


if __name__ == '__main__':
  _check_bool_or_none()
  _check_parse_alarm()
  _check_filter()
  _check_sql()
  _check_decode()
  print('屏蔽告警落库与查询自检通过（5 项）')
