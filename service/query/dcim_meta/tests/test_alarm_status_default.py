"""`query_alarms` 默认状态口径自检（纯 assert，不连库不联网）。

    python -m service.query.dcim_meta.tests.test_alarm_status_default

2026-12-18 事故：`_query_alarms` 漏传 `status` 默认 `active`（只看未恢复）→ 问「屏蔽告警」
一会 271（触发态）一会 1252（含已恢复）；同一问题 2026-10-18 已发生过一次，上次只补了
`status=all` 入口与描述警告，默认值没改所以复发。现默认改为 `all`，锁住三件事：

1. **handler 层**（monkeypatch `client._Backend` 假连接）：不传 `status` → 传给 repo 的是 `'all'`；
   显式 `active`/`recovered` 原样透传；`shield_alarm` / `unresponded_min` 不影响默认 `'all'`。
2. **SQL 层**：`status='all'` 不加状态条件（`_alarm_status_filter` → `'TRUE'`）；
   `unresponded_min` 自己加 `a.status <> '3'`，与默认值无关。
3. **能力描述层**：`status` 参数描述写明默认 `all`/只看在跑的必须显式传 `active`；
   屏蔽告警段不再让模型「记得配 `status=all`」。
"""
from service.dcim_ingest.repository import DcimRepository
from service.query.dcim_meta import capabilities as caps_mod
from service.query.dcim_meta import client


class _FakePg:
  def __init__(self):
    self.calls: list = []

  def count_alarms(self, cluster, **kw):
    self.calls.append(('count', kw))
    return 0

  def find_alarms(self, cluster, **kw):
    self.calls.append(('find', kw))
    return []


class _FakeBackend:
  def __init__(self, pg: _FakePg):
    self.pg = pg
    self.td = None

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False


def _call(fn, params: dict) -> _FakePg:
  pg = _FakePg()
  orig = client._Backend
  client._Backend = lambda: _FakeBackend(pg)
  try:
    fn(params)
  finally:
    client._Backend = orig
  return pg


def _assert_both_status(pg: _FakePg, expected: str):
  assert len(pg.calls) == 2, pg.calls
  kinds = [k for k, _ in pg.calls]
  assert kinds == ['count', 'find'], kinds
  for _, kw in pg.calls:
    assert kw['status'] == expected, (expected, kw)


def _check_handler_default():
  # 不传 status → 默认 all（含已恢复）
  pg = _call(client._query_alarms, {'cluster': '廊坊A'})
  _assert_both_status(pg, 'all')

  # shield_alarm 筛选 + 不传 status → 仍是 all（查屏蔽告警不再需要额外传 status）
  pg = _call(client._query_alarms, {'cluster': '廊坊A', 'shield_alarm': 'true'})
  _assert_both_status(pg, 'all')
  assert pg.calls[0][1]['shield_alarm'] == 'true', pg.calls[0][1]

  # unresponded_min + 不传 status → handler 仍传 all（「未解除」由 SQL 保证）
  pg = _call(client._query_alarms, {'cluster': '廊坊A', 'unresponded_min': 5})
  _assert_both_status(pg, 'all')
  assert pg.calls[0][1]['unresponded_min'] == 5, pg.calls[0][1]

  # 显式传 status 原样透传
  for val in ('active', 'recovered', 'all', '1'):
    pg = _call(client._query_alarms, {'cluster': '廊坊A', 'status': val})
    _assert_both_status(pg, val)


def _check_sql():
  repo = DcimRepository(dsn='postgresql://unused')
  # all → 不加状态条件（恒真，不是空串——空串会拼出悬空 AND）
  assert repo._alarm_status_filter('all') == ('TRUE', []), repo._alarm_status_filter('all')
  assert repo._alarm_status_filter('全部') == ('TRUE', []), repo._alarm_status_filter('全部')

  sql_all, _ = repo._alarms_sql('廊坊A', status='all', count=True)
  assert "a.status <> '3'" not in sql_all, sql_all
  assert 'a.status = %s' not in sql_all, sql_all

  # unresponded_min 不受默认值切换影响：即使 status='all' 也限定未解除
  sql_un, _ = repo._alarms_sql('廊坊A', status='all', unresponded_min=5, count=True)
  assert "a.status <> '3'" in sql_un, sql_un

  # 库层 find/count 的默认参数保持 active（安全兜底，只有 client 显式传 status）
  import inspect
  for fn in (repo.find_alarms, repo.count_alarms):
    assert inspect.signature(fn).parameters['status'].default == 'active', fn


def _check_capability_text():
  cap = next(c for c in caps_mod.CAPABILITIES if c.id == 'dcim_meta.query_alarms')
  status_desc = cap.params['status']
  assert 'all（默认' in status_desc, status_desc
  assert '必须显式传 `active`' in status_desc, status_desc
  assert 'all（**全部**' not in status_desc, status_desc
  # 屏蔽告警段不再说「记得配 status=all / 默认 active 只查未恢复的」
  assert '记得配 `status=all`' not in cap.description, cap.description
  assert '默认 `active`' not in cap.description, cap.description
  # 开头引导仍提醒「在跑的」要显式传 active
  assert 'status=active' in cap.description, cap.description


if __name__ == '__main__':
  _check_handler_default()
  _check_sql()
  _check_capability_text()
  print('query_alarms 默认状态口径自检通过（3 项）')
