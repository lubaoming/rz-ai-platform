"""安防空间关系台账自检（纯 assert，不连网、不连库）。

仓库无 pytest，用 `python -m service.query.security.tests.test_topology` 跑。
覆盖：区域路径/环保护、派生字段、增删改名移动统计、缩水保护边界、全量拉取完整性校验、
同步更新语义（改名/移动/删除/恢复）、失败保留旧快照、多园区隔离、名称解析多候选、
区域子树展开、本地过滤分页与 `_list_result` 同形、过期判定、状态与按需同步、
client 台账优先接线（有快照时不打实时接口）。
"""

from __future__ import annotations

import asyncio
from collections import namedtuple
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from config.settings import settings
from service.query.security import client, endpoints, http, topology

_FakeInst = namedtuple('_FakeInst', 'name')

_REGIONS = [
  {'regionIndexCode': 'r1', 'regionName': '园区'},
  {'regionIndexCode': 'r2', 'regionName': 'A楼', 'parentIndexCode': 'r1'},
  {'regionIndexCode': 'r3', 'regionName': '一层', 'parentIndexCode': 'r2'},
  {'regionIndexCode': 'r4', 'regionName': 'B楼', 'parentIndexCode': 'r1'},
]
_CAMERAS = [
  {'cameraIndexCode': 'c1', 'cameraName': '东门摄像头', 'regionIndexCode': 'r2'},
  {'cameraIndexCode': 'c2', 'cameraName': '西门摄像头', 'regionIndexCode': 'r3'},
  {'cameraIndexCode': 'c3', 'cameraName': '北门摄像头', 'regionIndexCode': 'r4'},
]
_DOORS = [{'doorIndexCode': 'd1', 'doorName': '东门'}]
_DOORS_4 = [
  {'doorIndexCode': f'd{i}', 'doorName': f'门{i}'} for i in range(1, 5)
]
_ACS_DEVICES = [{'deviceIndexCode': 'dv1', 'acsDeviceName': '门禁一体机A'}]


# ---- 假 Mongo 集合 ----------------------------------------------------------

class _FakeColl:
  """内存假集合（只实现台账读侧/写快照用到的 find_one / replace_one）。"""

  def __init__(self):
    self.docs: dict = {}

  async def find_one(self, query, sort=None):
    doc = self.docs.get(query.get('_id'))
    return deepcopy(doc) if doc is not None else None

  async def replace_one(self, query, doc, upsert=False):
    if not upsert and query.get('_id') not in self.docs:
      return False
    self.docs[query.get('_id')] = deepcopy(doc)
    return True


class _FakeLog:
  """内存假同步日志集合（按查询键过滤 + started_at 倒序）。"""

  def __init__(self):
    self.rows: list[dict] = []

  async def insert_one(self, doc):
    self.rows.append(deepcopy(doc))
    return True

  async def find_one(self, query, sort=None):
    rows = [r for r in self.rows if all(r.get(k) == v for k, v in query.items())]
    if sort:
      for field, direction in reversed(sort):
        rows.sort(key=lambda r: str(r.get(field) or ''), reverse=direction < 0)
    return deepcopy(rows[0]) if rows else None


class _FakeDB:
  def __init__(self):
    self.collections: dict = {}

  def __getitem__(self, name):
    if name not in self.collections:
      self.collections[name] = _FakeColl()
    return self.collections[name]


def _seed(coll, instance: str, kind: str, raw: list[dict], synced_at: str = '') -> dict:
  items = topology.normalize_items(kind, deepcopy(raw))
  doc = {
    '_id': topology._snapshot_id(instance, kind),
    'instance': instance,
    'kind': kind,
    'synced_at': synced_at or topology._now_iso(),
    'sync_id': 'seed',
    'count': len(items),
    'items': items,
  }
  coll.docs[doc['_id']] = doc
  return doc


def _fetcher(mapping: dict):
  """可注入的 fetch：按 kind 返回记录（值为异常则抛出），记录调用序列。"""
  calls: list[tuple[str, str]] = []

  async def fetch(inst, kind):
    calls.append((inst.name, kind))
    value = mapping.get(kind)
    if isinstance(value, Exception):
      raise value
    return deepcopy(list(value or []))

  return fetch, calls


# ---- 规范化与派生字段 -------------------------------------------------------

def test_normalize_regions():
  items = topology.normalize_items('regions', deepcopy(_REGIONS))
  by = {r['regionIndexCode']: r for r in items}
  assert by['r1']['parent_code'] == '', by['r1']
  assert by['r2']['parent_code'] == 'r1'
  assert by['r3']['parent_code'] == 'r2'
  assert by['r1']['path'] == ['园区'], by['r1']['path']
  assert by['r3']['path'] == ['园区', 'A楼', '一层'], by['r3']['path']
  assert by['r4']['path'] == ['园区', 'B楼'], by['r4']['path']
  assert by['r3']['path_codes'] == ['r1', 'r2', 'r3'], by['r3']['path_codes']
  # 入参不被修改
  assert 'path' not in _REGIONS[0] and 'parent_code' not in _REGIONS[0]

  cyc = topology.normalize_items('regions', [
    {'regionIndexCode': 'a', 'regionName': 'A', 'parentIndexCode': 'b'},
    {'regionIndexCode': 'b', 'regionName': 'B', 'parentIndexCode': 'a'},
  ])
  assert all(set(it['path_codes']) == {'a', 'b'} for it in cyc), cyc


def test_normalize_cameras():
  items = topology.normalize_items('cameras', deepcopy(_CAMERAS))
  assert [r['region_code'] for r in items] == ['r2', 'r3', 'r4'], items
  assert 'region_code' not in _CAMERAS[0]
  snake = topology.normalize_items('cameras', [
    {'cameraIndexCode': 'c9', 'cameraName': 'X', 'region_code': 'r9'},
  ])
  assert snake[0]['region_code'] == 'r9', snake


def test_diff_items():
  old = topology.normalize_items('regions', [
    {'regionIndexCode': 'r1', 'regionName': '园区'},
    {'regionIndexCode': 'r2', 'regionName': 'A楼', 'parentIndexCode': 'r1'},
    {'regionIndexCode': 'r3', 'regionName': '一层', 'parentIndexCode': 'r2'},
  ])
  new = topology.normalize_items('regions', [
    {'regionIndexCode': 'r1', 'regionName': '园区X'},
    {'regionIndexCode': 'r3', 'regionName': '一层'},
    {'regionIndexCode': 'r4', 'regionName': 'B楼', 'parentIndexCode': 'r1'},
  ])
  diff = topology.diff_items('regions', old, new)
  assert diff == {'added': 1, 'removed': 1, 'renamed': 1, 'moved': 1}, diff

  old_c = topology.normalize_items('cameras', [
    {'cameraIndexCode': 'c1', 'cameraName': '东门', 'regionIndexCode': 'r1'},
  ])
  new_c = topology.normalize_items('cameras', [
    {'cameraIndexCode': 'c1', 'cameraName': '东门', 'regionIndexCode': 'r2'},
  ])
  diff = topology.diff_items('cameras', old_c, new_c)
  assert diff == {'added': 0, 'removed': 0, 'renamed': 0, 'moved': 1}, diff
  zero = topology.diff_items('doors', [], [])
  assert zero == {'added': 0, 'removed': 0, 'renamed': 0, 'moved': 0}, zero


def test_should_guard_drop():
  with patch.object(settings, 'SECURITY_TOPOLOGY_DROP_GUARD_RATIO', 0.5):
    assert topology.should_guard_drop(0, 0) is False
    assert topology.should_guard_drop(0, 5) is False
    assert topology.should_guard_drop(10, 0) is True
    assert topology.should_guard_drop(10, 4) is True
    assert topology.should_guard_drop(10, 5) is False    # 恰好阈值不触发
    assert topology.should_guard_drop(10, 6) is False
  assert topology.should_guard_drop(10, 4, ratio=0.8) is False
  assert topology.should_guard_drop(10, 1, ratio=0) is False


# ---- 全量拉取 ---------------------------------------------------------------

def test_fetch_all():
  inst = _FakeInst('平湖A1')

  async def go():
    calls = []

    async def fake_post(inst_arg, path, body):
      calls.append((inst_arg.name, path, dict(body)))
      if body.get('pageNo') == 1:
        return {'list': [{'regionIndexCode': 'r1'}, {'regionIndexCode': 'r2'}], 'total': 3}
      return {'list': [{'regionIndexCode': 'r3'}], 'total': 3}

    with patch.object(http, 'post', fake_post), \
        patch.object(topology, '_SYNC_PAGE_SIZE', 2), \
        patch.object(topology, '_SYNC_MAX_PAGES', 2):
      items = await topology.fetch_all(inst, 'regions')
    assert [i['regionIndexCode'] for i in items] == ['r1', 'r2', 'r3'], items
    assert len(calls) == 2, calls
    assert calls[0][1] == endpoints.ENDPOINTS['security.query_regions'].path
    assert calls[0][2] == {'pageNo': 1, 'pageSize': 2, 'resourceType': 'region'}, calls[0]
    assert calls[1][2]['pageNo'] == 2

    async def short_post(_inst, _path, _body):
      return {'list': [{'regionIndexCode': 'r1'}], 'total': 5}

    with patch.object(http, 'post', short_post), \
        patch.object(topology, '_SYNC_PAGE_SIZE', 2), \
        patch.object(topology, '_SYNC_MAX_PAGES', 2):
      try:
        await topology.fetch_all(inst, 'regions')
        raise AssertionError('total 对不上应报错')
      except http.SecurityError as e:
        assert '拉取不完整' in str(e) and 'total=5' in str(e), e

    async def endless_post(_inst, _path, _body):
      return {'list': [{'regionIndexCode': 'x'}, {'regionIndexCode': 'y'}], 'total': 99}

    with patch.object(http, 'post', endless_post), \
        patch.object(topology, '_SYNC_PAGE_SIZE', 2), \
        patch.object(topology, '_SYNC_MAX_PAGES', 2):
      try:
        await topology.fetch_all(inst, 'regions')
        raise AssertionError('触达页数上限应报错')
      except http.SecurityError as e:
        assert '触达页数上限' in str(e), e

  asyncio.run(go())


# ---- 同步与更新语义 ---------------------------------------------------------

def test_sync_and_update_semantics():
  inst = _FakeInst('平湖A1')

  async def go():
    coll, log = _FakeColl(), _FakeLog()
    first = [
      {'cameraIndexCode': 'c1', 'cameraName': '东门', 'regionIndexCode': 'r1'},
      {'cameraIndexCode': 'c2', 'cameraName': '西门', 'regionIndexCode': 'r1'},
      {'cameraIndexCode': 'c3', 'cameraName': '北门', 'regionIndexCode': 'r2'},
    ]
    fetch1, _ = _fetcher({'cameras': first})
    rec1 = await topology.sync_kind(
      inst, 'cameras', collection=coll, log_collection=log, fetch=fetch1)
    assert rec1['ok'] is True, rec1
    assert rec1['counts'] == {'old': 0, 'new': 3}, rec1['counts']
    assert rec1['changes'] == {
      'added': 3, 'removed': 0, 'renamed': 0, 'moved': 0,
    }, rec1['changes']
    doc = coll.docs['平湖A1:cameras']
    assert doc['count'] == 3 and doc['instance'] == '平湖A1' and doc['kind'] == 'cameras'
    assert doc['synced_at'] and len(doc['items']) == 3

    hit = await topology.resolve_from_ledger(
      inst, 'cameras', '东门', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c1', hit
    hit = await topology.resolve_from_ledger(
      inst, 'cameras', ' 东 门 ', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c1', hit
    assert await topology.resolve_from_ledger(
      inst, 'cameras', '南门', '监控点', collection=coll) is None

    second = [
      {'cameraIndexCode': 'c1', 'cameraName': '正门', 'regionIndexCode': 'r1'},
      {'cameraIndexCode': 'c4', 'cameraName': '南门', 'regionIndexCode': 'r3'},
      {'cameraIndexCode': 'c5', 'cameraName': '侧门', 'regionIndexCode': 'r2'},
      {'cameraIndexCode': 'c6', 'cameraName': '后门', 'regionIndexCode': 'r2'},
    ]
    fetch2, _ = _fetcher({'cameras': second})
    rec2 = await topology.sync_kind(
      inst, 'cameras', collection=coll, log_collection=log, fetch=fetch2)
    assert rec2['ok'] is True, rec2
    assert rec2['counts'] == {'old': 3, 'new': 4}, rec2['counts']
    assert rec2['changes'] == {
      'added': 3, 'removed': 2, 'renamed': 1, 'moved': 0,
    }, rec2['changes']
    assert coll.docs['平湖A1:cameras']['count'] == 4
    # 改名/删除后旧名失效，新名生效
    assert await topology.resolve_from_ledger(
      inst, 'cameras', '东门', '监控点', collection=coll) is None
    assert await topology.resolve_from_ledger(
      inst, 'cameras', '西门', '监控点', collection=coll) is None
    hit = await topology.resolve_from_ledger(
      inst, 'cameras', '正门', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c1', hit
    hit = await topology.resolve_from_ledger(
      inst, 'cameras', '南门', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c4', hit
    assert len(log.rows) == 2 and all(r['ok'] for r in log.rows)
    assert log.rows[1]['changes']['renamed'] == 1

  asyncio.run(go())


def test_failed_pull_keeps_snapshot():
  inst = _FakeInst('平湖A1')

  async def go():
    coll, log = _FakeColl(), _FakeLog()
    _seed(coll, '平湖A1', 'doors', _DOORS, synced_at='2026-01-01T00:00:00+00:00')
    fetch, _ = _fetcher({
      'doors': http.SecurityError('拉取不完整：total=10，实拉 3 条'),
    })
    rec = await topology.sync_kind(
      inst, 'doors', collection=coll, log_collection=log, fetch=fetch)
    assert rec['ok'] is False and '拉取不完整' in (rec['error'] or ''), rec
    assert rec['counts'] == {'old': 1, 'new': 0}, rec['counts']
    doc = coll.docs['平湖A1:doors']
    assert doc['count'] == 1 and doc['synced_at'] == '2026-01-01T00:00:00+00:00', doc
    assert len(log.rows) == 1 and log.rows[0]['ok'] is False

  asyncio.run(go())


def test_drop_guard_in_sync():
  inst = _FakeInst('平湖A1')

  async def go():
    coll, log = _FakeColl(), _FakeLog()
    _seed(coll, '平湖A1', 'doors', _DOORS_4)
    fetch, _ = _fetcher({'doors': _DOORS[:1]})
    with patch.object(settings, 'SECURITY_TOPOLOGY_DROP_GUARD_RATIO', 0.5):
      rec = await topology.sync_kind(
        inst, 'doors', collection=coll, log_collection=log, fetch=fetch)
      assert rec['ok'] is False and rec.get('skipped') is True, rec
      assert '缩水保护' in (rec['error'] or ''), rec['error']
      assert rec['counts'] == {'old': 4, 'new': 1}, rec['counts']
      assert coll.docs['平湖A1:doors']['count'] == 4

      rec2 = await topology.sync_kind(
        inst, 'doors', force=True, collection=coll, log_collection=log, fetch=fetch)
      assert rec2['ok'] is True and not rec2.get('skipped'), rec2
      assert coll.docs['平湖A1:doors']['count'] == 1

  asyncio.run(go())


def test_multi_instance_isolation():
  async def go():
    coll = _FakeColl()
    a1, b1 = _FakeInst('平湖A1'), _FakeInst('平湖B1')
    _seed(coll, '平湖A1', 'cameras', [
      {'cameraIndexCode': 'c1', 'cameraName': 'A1东门', 'regionIndexCode': 'r1'},
    ])
    _seed(coll, '平湖B1', 'cameras', [
      {'cameraIndexCode': 'c1', 'cameraName': 'B1东门', 'regionIndexCode': 'r1'},
    ])
    assert {'平湖A1:cameras', '平湖B1:cameras'} <= set(coll.docs)
    hit = await topology.resolve_from_ledger(
      a1, 'cameras', 'A1东门', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c1' and hit['cameraName'] == 'A1东门', hit
    hit = await topology.resolve_from_ledger(
      b1, 'cameras', 'B1东门', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c1' and hit['cameraName'] == 'B1东门', hit
    assert await topology.resolve_from_ledger(
      a1, 'cameras', 'B1东门', '监控点', collection=coll) is None

  asyncio.run(go())


# ---- 读侧：解析 / 子树 / 查询 ------------------------------------------------

def test_resolve_candidates():
  inst = _FakeInst('平湖A1')

  async def go():
    coll = _FakeColl()
    _seed(coll, '平湖A1', 'cameras', [
      {'cameraIndexCode': 'c1', 'cameraName': '东门摄像头', 'regionIndexCode': 'r1'},
      {'cameraIndexCode': 'c2', 'cameraName': '西门摄像头', 'regionIndexCode': 'r1'},
      {'cameraIndexCode': 'c3', 'cameraName': '东门', 'regionIndexCode': 'r1'},
    ])
    hit = await topology.resolve_from_ledger(
      inst, 'cameras', '东门', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c3', hit
    hit = await topology.resolve_from_ledger(
      inst, 'cameras', '西', '监控点', collection=coll)
    assert hit['cameraIndexCode'] == 'c2', hit
    assert await topology.resolve_from_ledger(
      inst, 'cameras', '南', '监控点', collection=coll) is None
    try:
      await topology.resolve_from_ledger(
        inst, 'cameras', '摄像头', '监控点', collection=coll)
      raise AssertionError('多候选应报错')
    except http.SecurityError as e:
      msg = str(e)
      assert '多个候选' in msg and '东门摄像头' in msg and '西门摄像头' in msg, msg
    assert await topology.resolve_from_ledger(
      inst, 'cameras', '东门', '监控点', collection=_FakeColl()) is None

    dup = _FakeColl()
    _seed(dup, '平湖A1', 'doors', [
      {'doorIndexCode': 'd1', 'doorName': '东门'},
      {'doorIndexCode': 'd2', 'doorName': '东门'},
    ])
    try:
      await topology.resolve_from_ledger(
        inst, 'doors', '东门', '门禁点', collection=dup)
      raise AssertionError('同名多候选应报错')
    except http.SecurityError as e:
      assert '多个候选' in str(e), e

  asyncio.run(go())


def test_subtree_and_region_filter():
  inst = _FakeInst('平湖A1')

  async def go():
    items = topology.normalize_items('regions', deepcopy(_REGIONS))
    assert topology.subtree_codes(items, 'r1') == {'r1', 'r2', 'r3', 'r4'}
    assert topology.subtree_codes(items, 'r2') == {'r2', 'r3'}
    assert topology.subtree_codes(items, 'r4') == {'r4'}
    assert topology.subtree_codes(items, '') == set()
    coll = _FakeColl()
    _seed(coll, '平湖A1', 'regions', _REGIONS)
    assert await topology.camera_region_filter(
      inst, 'r2', collection=coll) == {'r2', 'r3'}
    assert await topology.camera_region_filter(inst, '', collection=coll) == set()
    assert await topology.camera_region_filter(
      inst, 'r2', collection=_FakeColl()) is None

  asyncio.run(go())


def test_filter_paginate_query():
  inst = _FakeInst('平湖A1')

  async def go():
    items = topology.normalize_items('cameras', deepcopy(_CAMERAS))
    kw = topology.filter_items('cameras', items, keyword='东门')
    assert [r['cameraIndexCode'] for r in kw] == ['c1'], kw
    picked = topology.filter_items('cameras', items, region_codes={'r2', 'r3'})
    assert [r['cameraIndexCode'] for r in picked] == ['c1', 'c2'], picked

    page = topology.paginate(items, 2, 2, inst)
    assert page['total'] == 3 and page['total_page'] == 2, page
    assert [r['cameraIndexCode'] for r in page['records']] == ['c3'], page['records']
    page['records'][0]['cameraName'] = '改'
    assert items[2]['cameraName'] == '北门摄像头', '分页记录应为副本'

    expected_keys = set(
      client._list_result({'list': [], 'total': 0}, 'list', 1, 20, inst).keys()
    ) | {'resolved_region'}
    full = topology.paginate(items, 1, 2, inst, extra={'resolved_region': 'A楼'})
    assert set(full.keys()) == expected_keys, (set(full.keys()), expected_keys)

    coll = _FakeColl()
    _seed(coll, '平湖A1', 'cameras', _CAMERAS)
    out = await topology.query_ledger(
      inst, 'cameras', keyword='门', page_no=1, page_size=2, collection=coll)
    assert out['total'] == 3 and len(out['records']) == 2, out
    out = await topology.query_ledger(
      inst, 'cameras', region_codes={'r2', 'r3'}, collection=coll)
    assert out['total'] == 2, out
    assert [r['cameraIndexCode'] for r in out['records']] == ['c1', 'c2'], out
    assert await topology.query_ledger(
      inst, 'cameras', collection=_FakeColl()) is None

    empty = _FakeColl()
    _seed(empty, '平湖A1', 'cameras', [])
    out = await topology.query_ledger(inst, 'cameras', collection=empty)
    assert out is not None and out['total'] == 0 and out['records'] == [], out

  asyncio.run(go())


def test_is_stale_and_kind_path():
  now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
  assert topology.is_stale(None, now=now) is True
  assert topology.is_stale({}, now=now) is True
  assert topology.is_stale({'synced_at': 'not-a-time'}, now=now) is True
  fresh = {'synced_at': '2026-12-17T11:50:00+00:00'}
  assert topology.is_stale(fresh, now=now, interval=3600) is False
  assert topology.is_stale(fresh, now=now, interval=60) is True
  old = {'synced_at': '2026-12-17T09:00:00+00:00'}
  assert topology.is_stale(old, now=now, interval=3600) is True
  ancient = {'synced_at': '2026-12-08T12:00:00+00:00'}
  assert topology.is_stale(ancient, now=now, interval=0) is False
  naive = {'synced_at': '2026-12-17T11:55:00'}
  assert topology.is_stale(naive, now=now, interval=3600) is False
  with patch.object(settings, 'SECURITY_TOPOLOGY_SYNC_INTERVAL_SECONDS', 3600):
    assert topology.is_stale(fresh, now=now) is False

  assert topology.ledger_kind_for_path(
    endpoints.ENDPOINTS['security.query_cameras'].path) == 'cameras'
  assert topology.ledger_kind_for_path(
    endpoints.ENDPOINTS['security.query_doors'].path) == 'doors'
  assert topology.ledger_kind_for_path(
    endpoints.ENDPOINTS['security.query_acs_devices'].path) == 'acs_devices'
  assert topology.ledger_kind_for_path(
    endpoints.ENDPOINTS['security.query_regions'].path) == 'regions'
  assert topology.ledger_kind_for_path(
    endpoints.ENDPOINTS['security.query_persons'].path) is None
  assert topology.ledger_kind_for_path('') is None


def test_status_and_sync_due():
  now = datetime.now(timezone.utc)
  inst = _FakeInst('平湖A1')
  coll, log = _FakeColl(), _FakeLog()
  _seed(coll, '平湖A1', 'cameras', _CAMERAS,
        synced_at=(now - timedelta(seconds=30)).isoformat(timespec='seconds'))
  _seed(coll, '平湖A1', 'regions', _REGIONS,
        synced_at=(now - timedelta(hours=2)).isoformat(timespec='seconds'))
  log.rows.append({
    'instance': '平湖A1', 'kind': 'doors',
    'started_at': '2026-12-17T00:00:00+00:00', 'ok': False, 'error': 'boom',
  })

  async def go_status():
    with patch.object(settings, 'SECURITY_TOPOLOGY_SYNC_INTERVAL_SECONDS', 3600):
      return await topology.status(
        [inst], now=now, collection=coll, log_collection=log)

  rows = asyncio.run(go_status())
  assert len(rows) == 4, rows
  by = {r['kind']: r for r in rows}
  cam = by['cameras']
  assert cam['count'] == 3 and cam['stale'] is False, cam
  assert cam['synced_at'] == coll.docs['平湖A1:cameras']['synced_at']
  assert by['regions']['stale'] is True, by['regions']
  door = by['doors']
  assert door['count'] == 0 and door['stale'] is True and door['synced_at'] == '', door
  assert door['last_error'] == 'boom', door
  assert by['acs_devices']['count'] == 0 and by['acs_devices']['synced_at'] == ''

  coll2, log2 = _FakeColl(), _FakeLog()
  mapping = {
    'regions': _REGIONS, 'cameras': _CAMERAS,
    'doors': _DOORS, 'acs_devices': _ACS_DEVICES,
  }
  fetch, calls = _fetcher(mapping)

  async def go_due():
    with patch.object(settings, 'SECURITY_TOPOLOGY_SYNC_INTERVAL_SECONDS', 3600), \
        patch.object(topology.config, 'instances', lambda: [inst]):
      first = await topology.sync_due(
        now=now, collection=coll2, log_collection=log2, fetch=fetch)
      second = await topology.sync_due(
        now=now, collection=coll2, log_collection=log2, fetch=fetch)
      third = await topology.sync_due(
        now=now + timedelta(seconds=3601),
        collection=coll2, log_collection=log2, fetch=fetch)
      return first, second, third

  first, second, third = asyncio.run(go_due())
  assert len(first) == 4 and all(r['ok'] for r in first), first
  assert second == [], second
  # 首次 4 次 + 未过期 0 次 + 过期后 4 次（同序重拉）
  assert len(third) == 4 and len(calls) == 8, (third, calls)
  assert calls[:4] == calls[4:], calls


# ---- client 台账优先接线 ----------------------------------------------------

def test_client_ledger_wiring():
  from config.mongodb_conn import mongodb_manager

  inst = _FakeInst('平湖A1')
  db = _FakeDB()
  coll = db[topology._COLLECTION]
  _seed(coll, '平湖A1', 'regions', _REGIONS)
  _seed(coll, '平湖A1', 'cameras', _CAMERAS)
  _seed(coll, '平湖A1', 'doors', _DOORS)
  _seed(coll, '平湖A1', 'acs_devices', _ACS_DEVICES)

  async def fail_post(*_a, **_kw):
    raise AssertionError('台账有快照时不应调实时接口')

  async def go():
    rec = await client._resolve_one(
      inst, endpoints.ENDPOINTS['security.query_regions'].path, 'name', 'A楼', '区域',
      extra_body={'resourceType': 'region'},
    )
    assert rec['regionIndexCode'] == 'r2', rec

    out = await client._query_cameras(inst, {'region': 'A楼'})
    assert out['total'] == 2 and out['instance'] == '平湖A1', out
    assert {r['cameraIndexCode'] for r in out['records']} == {'c1', 'c2'}, out
    assert out['resolved_region'] == 'A楼', out

    out = await client._query_cameras(inst, {})
    assert out['total'] == 3 and 'resolved_region' not in out, out

    out = await client._query_doors(inst, {})
    assert out['total'] == 1 and out['records'][0]['doorIndexCode'] == 'd1', out

    out = await client._query_regions(inst, {'keyword': '楼'})
    assert out['total'] == 2, out
    assert {r['regionIndexCode'] for r in out['records']} == {'r2', 'r4'}, out

    out = await client._query_acs_devices(inst, {})
    assert out['total'] == 1 and out['records'][0]['deviceIndexCode'] == 'dv1', out

  with patch.object(mongodb_manager, '_db', db), patch.object(http, 'post', fail_post):
    asyncio.run(go())


def main():
  tests = [
    test_normalize_regions,
    test_normalize_cameras,
    test_diff_items,
    test_should_guard_drop,
    test_fetch_all,
    test_sync_and_update_semantics,
    test_failed_pull_keeps_snapshot,
    test_drop_guard_in_sync,
    test_multi_instance_isolation,
    test_resolve_candidates,
    test_subtree_and_region_filter,
    test_filter_paginate_query,
    test_is_stale_and_kind_path,
    test_status_and_sync_due,
    test_client_ledger_wiring,
  ]
  for test in tests:
    test()
    print(f'ok  {test.__name__}')
  print(f'\n全部通过（{len(tests)} 项）')


if __name__ == '__main__':
  main()
