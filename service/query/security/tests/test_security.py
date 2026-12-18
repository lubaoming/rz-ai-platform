"""安防平台自检（纯 assert，不连网、不连库）。

仓库无 pytest，用 `python -m service.query.security.tests.test_security` 跑。
覆盖：签名串逐行/稳定、时间归一、分页、名称解析（0/多命中报错）、total 键、
错误码映射、产物文件名 ASCII、实例选择（单/多/未指定）、能力与 handler 一一对应。
"""

from __future__ import annotations

import asyncio
import json
from collections import namedtuple
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import httpx

from config.settings import settings
from service.query.security import (
  client, config, endpoints, http, media, signing, video_vision, video_vision_qwen, vision,
)
import service.query.security.capabilities as caps

_FakeInst = namedtuple('_FakeInst', 'name')

_SETTING_DEFAULTS = {
  'SECURITY_INSTANCES': '',
  'SECURITY_INSTANCES_FILE': '',
  'SECURITY_BASE_URL': '',
  'SECURITY_APP_KEY': '',
  'SECURITY_APP_SECRET': '',
  'SECURITY_TIMEOUT': 15,
  'SECURITY_VERIFY_TLS': False,
}


@contextmanager
def _settings(**overrides):
  """临时覆盖 settings 上的安防相关字段，退出即还原。"""
  values = dict(_SETTING_DEFAULTS)
  values.update(overrides)
  with ExitStack() as stack:
    for key, value in values.items():
      stack.enter_context(patch.object(settings, key, value))
    yield


def _one_instance(name='平湖A1', base='https://h/artemis'):
  return json.dumps(
    [{'name': name, 'base_url': base, 'app_key': 'k', 'app_secret': 's'}]
  )


# ---- 签名 -----------------------------------------------------------------

def test_signature():
  path = '/artemis/api/acs/v2/door/events'
  sts = signing.build_string_to_sign('POST', path, 'myak', 'mynonce', '1700000000000')
  expected = (
    'POST\n'
    '*/*\n'
    'application/json\n'
    'x-ca-key:myak\n'
    'x-ca-nonce:mynonce\n'
    'x-ca-timestamp:1700000000000\n'
    + path
  )
  assert sts == expected, sts
  assert not sts.endswith('\n'), '待签串末尾不能多一个换行'

  kw = dict(ak='myak', now_ms=1700000000000, nonce='n1')
  h1 = signing.build_signed_headers('POST', path, b'{}', sk='s1', **kw)
  h2 = signing.build_signed_headers('POST', path, b'{}', sk='s1', **kw)
  assert h1['x-ca-signature'] == h2['x-ca-signature'], '同输入签名应稳定'
  h3 = signing.build_signed_headers('POST', path, b'{}', sk='s2', **kw)
  assert h1['x-ca-signature'] != h3['x-ca-signature'], '换 secret 签名应不同'
  assert h1['x-ca-timestamp'] == '1700000000000'
  assert h1['x-ca-nonce'] == 'n1'
  assert h1['x-ca-signature-headers'] == 'x-ca-key,x-ca-nonce,x-ca-timestamp'
  assert {'Accept', 'Content-Type', 'x-ca-key', 'x-ca-signature'} <= set(h1)


def test_build_path():
  assert signing.build_path('/x') == '/x'
  # key 排序、不 URL-encode
  assert signing.build_path('/x', {'b': 2, 'a': 1}) == '/x?a=1&b=2'
  assert signing.build_path('/x', {'flag': True, 'skip': None}) == '/x?flag=true'


# ---- 时间 / 分页 -----------------------------------------------------------

def test_window():
  start, end = client._window({'start_time': '2026-12-01', 'end_time': '2026-12-01'})
  assert start.endswith('T00:00:00+08:00'), start
  assert end.endswith('T23:59:59+08:00'), end

  start, end = client._window({
    'start_time': '2026-12-01T10:00:00+00:00',
    'end_time': '2026-12-01T12:00:00+00:00',
  })
  assert start.endswith('T18:00:00+08:00'), start
  assert end.endswith('T20:00:00+08:00'), end

  start, _ = client._window({})
  assert start.endswith('T00:00:00+08:00'), start  # 缺省今天 00:00

  try:
    client._window({'start_time': '2026-12-02', 'end_time': '2026-12-01'})
    raise AssertionError('开始晚于结束应报错')
  except client.SecurityError as e:
    assert '晚于' in str(e), e


def test_page():
  assert client._page({}) == (1, 20)
  assert client._page({'page_no': '2', 'page_size': '500'}) == (2, 500)
  assert client._page({'page_no': '0'}) == (1, 20)  # 下界钳 1

  for bad in ({'page_size': '1001'}, {'page_no': 'x'}):
    try:
      client._page(bad)
      raise AssertionError(f'应报错：{bad}')
    except client.SecurityError:
      pass


# ---- 响应摘取 ---------------------------------------------------------------

def test_records_total():
  assert client._records([{'a': 1}, 2], 'list') == [{'a': 1}]
  assert client._records({'list': [{'x': 1}]}, 'list') == [{'x': 1}]
  assert client._records({'data': {'list': [{'y': 2}]}}, 'list') == [{'y': 2}]
  assert client._records({'rows': [{'z': 3}]}, 'list') == [{'z': 3}]
  assert client._records({}, 'list') == []

  assert client._total({'total': '53'}, []) == 53
  assert client._total({'pageCounts': '12'}, []) == 12
  assert client._total({'totalCount': 7}, []) == 7
  assert client._total({}, [{'a': 1}, {'a': 2}]) == 2
  assert client._total({'total': 'x'}, [{'a': 1}]) == 1  # 不可转 → 回退 len


def test_rec_id_name():
  assert client._rec_id({'indexCode': 'abc'}) == 'abc'
  assert client._rec_id({'doorIndexCode': 'd1'}) == 'd1'
  assert client._rec_id({}) is None
  assert client._rec_name({'name': '东门'}) == '东门'
  assert client._rec_name({'cameraName': 'A1'}) == 'A1'
  assert client._rec_name({}) == ''


def test_norm():
  assert client._norm(' 东门 ') == '东门'
  assert client._norm('Ａ１ 东门') == 'a1东门'  # NFKC + 去空格 + 小写
  assert client._strip_ws('508 机房 5-6 列') == '508机房5-6列'  # 保留大小写
  assert client._strip_ws('A1 柴发西向东') == 'A1柴发西向东'
  # config.normalize 额外去后缀
  assert config.normalize('平湖A1园区') == '平湖a1'
  assert config.normalize('平湖 A1 分部') == '平湖a1'


def test_online_flag():
  assert client._online_flag({'online': 1}) is True
  assert client._online_flag({'online': True}) is True
  assert client._online_flag({'onlineStatus': '在线'}) is True
  assert client._online_flag({'isOnline': False}) is False
  assert client._online_flag({'status': '0'}) is False
  assert client._online_flag({}) is False


# ---- 名称解析（不猜）-------------------------------------------------------

def _resolve_with(data, name='东门'):
  inst = _FakeInst(name='平湖A1')
  path = '/api/resource/v2/door/search'

  async def fake_post(_inst, _path, _body=None):
    return data

  async def go():
    with patch.object(http, 'post', fake_post):
      return await client._resolve_one(inst, path, 'name', name, '门禁点')

  return asyncio.run(go())


def test_resolve_one():
  rec = _resolve_with({'list': [
    {'name': '东门', 'indexCode': 'd1'},
    {'name': '西门', 'indexCode': 'd2'},
  ]})
  assert rec['indexCode'] == 'd1', '唯一精确命中'

  rec = _resolve_with({'list': [{'name': 'X东门', 'indexCode': 'd9'}]})
  assert rec['indexCode'] == 'd9', '无精确但仅一条 → 回退'

  try:
    _resolve_with({'list': []})
    raise AssertionError('0 命中应报错')
  except client.SecurityError as e:
    assert '未找到' in str(e), e

  try:
    _resolve_with({'list': [
      {'name': '东门', 'indexCode': 'a'},
      {'name': '东门', 'indexCode': 'b'},
    ]})
    raise AssertionError('多命中应报错')
  except client.SecurityError as e:
    assert '多个候选' in str(e), e


def test_scan_strip_retry():
  """海康 name 过滤不忽略空格：首轮 0 条 → 用去空白关键词重扫并命中。"""
  inst = _FakeInst(name='平湖A1')
  path = '/api/resource/v2/camera/search'
  seen: list[dict] = []

  async def fake_post(_inst, _path, body=None):
    seen.append(dict(body or {}))
    name = (body or {}).get('name', '')
    if ' ' in name:
      return {'total': 0, 'list': []}
    return {'total': 1, 'list': [{'indexCode': 'c1', 'name': '508机房冷通道5-6列南向北'}]}

  async def go():
    with patch.object(http, 'post', fake_post):
      return await client._resolve_one(
        inst, path, 'name', '508 机房冷通道 5-6 列南向北', '监控点',
      )

  rec = asyncio.run(go())
  assert rec['indexCode'] == 'c1', rec
  assert len(seen) == 2, seen
  assert seen[0]['name'] == '508 机房冷通道 5-6 列南向北'
  assert seen[1]['name'] == '508机房冷通道5-6列南向北', seen[1]

  # extra_body 合并进每次请求
  seen.clear()

  async def fake_region(_inst, _path, body=None):
    seen.append(dict(body or {}))
    return {'total': 1, 'list': [{'indexCode': 'rg1', 'name': '5F508机房'}]}

  async def go_region():
    with patch.object(http, 'post', fake_region):
      return await client._resolve_one(
        inst, endpoints.ENDPOINTS['security.query_regions'].path, 'name',
        '5F508 机房', '区域', extra_body={'resourceType': 'region'},
      )

  assert asyncio.run(go_region())['indexCode'] == 'rg1'
  assert seen and all(b.get('resourceType') == 'region' for b in seen), seen


def test_resolve_contains():
  # 包含关系唯一命中（归一后：target 是候选名子串）
  rec = _resolve_with({'list': [
    {'name': 'A1柴发西向东', 'indexCode': 'c1'},
    {'name': 'A1柴发东向西', 'indexCode': 'c2'},
  ]}, name='A1 柴发西向东')
  assert rec['indexCode'] == 'c1', rec

  # 包含命中多条 → 仍报多个候选
  try:
    _resolve_with({'list': [
      {'name': 'A1柴发西向东', 'indexCode': 'c1'},
      {'name': 'A1柴发东向西', 'indexCode': 'c2'},
    ]}, name='A1柴发')
    raise AssertionError('包含命中多条应报多个候选')
  except client.SecurityError as e:
    assert '多个候选' in str(e), e

  # 包含也 0 命中 → 未找到（监控点附 query_cameras 提示）
  try:
    _resolve_camera_name('不存在的点位', records=[])
    raise AssertionError('无命中应报未找到')
  except client.SecurityError as e:
    assert '未找到' in str(e) and 'query_cameras' in str(e), e


def _resolve_camera_name(name: str, records: list[dict] | None = None):
  inst = _FakeInst(name='平湖A1')
  rows = [{'indexCode': 'c1', 'name': 'A1柴发西向东'}] if records is None else records

  async def fake_post(_inst, _path, body=None):
    return {'total': len(rows), 'list': rows}

  async def go():
    with patch.object(http, 'post', fake_post):
      return await client._resolve_one(
        inst, endpoints.ENDPOINTS['security.query_cameras'].path, 'name', name, '监控点',
      )

  return asyncio.run(go())


def test_query_cameras_region():
  inst = _FakeInst(name='平湖A1')
  bodies: dict[str, list[dict]] = {}

  async def fake_post(_inst, path, body=None):
    bodies.setdefault(path, []).append(dict(body or {}))
    if path == endpoints.ENDPOINTS['security.query_regions'].path:
      return {'total': 2, 'list': [
        {'indexCode': 'rg1', 'name': '5F508机房'},
        {'indexCode': 'rg2', 'name': '5F509机房'},
      ]}
    return {'total': 1, 'list': [{'indexCode': 'c1', 'name': '508机房冷通道5-6列南向北'}]}

  async def go():
    with patch.object(http, 'post', fake_post):
      return await client._query_cameras(
        inst, {'region': '5F508 机房', 'page_no': '1', 'page_size': '50'},
      )

  out = asyncio.run(go())
  region_bodies = bodies[endpoints.ENDPOINTS['security.query_regions'].path]
  assert region_bodies and region_bodies[0].get('resourceType') == 'region', region_bodies
  cam_bodies = bodies[endpoints.ENDPOINTS['security.query_cameras'].path]
  assert cam_bodies[0].get('regionIndexCodes') == ['rg1'], cam_bodies
  assert 'regionIndexCode' not in cam_bodies[0], '不能再用单数 regionIndexCode'
  assert out['resolved_region'] == '5F508机房'
  assert out['total'] == 1


# ---- 实例选择 ---------------------------------------------------------------

def test_config_resolve():
  with _settings(SECURITY_INSTANCES=_one_instance()):
    assert config.resolve(None).name == '平湖A1'
    assert config.resolve('平湖A1园区').name == '平湖A1'
    assert config.instance_names() == ('平湖A1',)
    try:
      config.resolve('不存在')
      raise AssertionError('未知园区应报错')
    except config.SecurityConfigError as e:
      assert '未找到' in str(e), e

  two = json.dumps([
    {'name': '平湖A1', 'base_url': 'https://a/artemis', 'app_key': 'k', 'app_secret': 's'},
    {'name': '平湖B1', 'base_url': 'https://b/artemis', 'app_key': 'k2', 'app_secret': 's2'},
  ])
  with _settings(SECURITY_INSTANCES=two):
    try:
      config.resolve(None)
      raise AssertionError('多实例未指定应报错')
    except config.SecurityConfigError as e:
      assert '平湖A1' in str(e) and '平湖B1' in str(e), e
    assert config.resolve('平湖B1').base_url.endswith('/b/artemis')

  with _settings(SECURITY_INSTANCES=''):
    try:
      config.resolve(None)
      raise AssertionError('无实例应报错')
    except config.SecurityConfigError as e:
      assert '未配置' in str(e), e


# ---- 能力与参数注入 ---------------------------------------------------------

def test_capabilities():
  ids = [c.id for c in caps.CAPABILITIES]
  assert len(ids) == len(set(ids)), '能力 id 不能重复'
  assert set(ids) == set(client._HANDLERS), '每个能力都要有 handler'
  assert len(ids) == 15, len(ids)

  base = {'k': 'v'}
  with patch.object(caps, '_MULTI', False):
    params = caps._params(base)
    assert 'instance' not in params and 'page_no' in params
    assert 'instance' not in caps._enums()
    assert 'page_no' not in caps._params(base, paged=False)

  with patch.object(caps, '_MULTI', True), \
       patch.object(caps, '_INSTANCES', ('平湖A1', '平湖B1')):
    assert 'instance' in caps._params(base)
    assert caps._enums()['instance'] == ('平湖A1', '平湖B1')


# ---- 错误码 / 媒体 / 视觉 ---------------------------------------------------

def test_error_message():
  msg = http._error_message({'code': '0x02401003', 'msg': 'bad'}, 400)
  assert '签名' in msg, msg
  msg = http._error_message({'code': '0x00072001'}, 200)
  assert '缺少必填参数' in msg, msg


def test_media_vision():
  assert media._slug('东门') == 'camera', '中文名清洗后回退 camera'
  assert media._slug('') == 'camera'
  assert media._slug('A1-East_2') == 'A1-East_2'
  try:
    asyncio.run(vision.analyze(b'', 'q'))
    raise AssertionError('空图应报错')
  except http.SecurityError as e:
    assert '为空' in str(e), e


def test_blank_frame_detect():
  import io
  import random

  from PIL import Image

  def to_jpg(im):
    buf = io.BytesIO()
    im.save(buf, format='JPEG', quality=90)
    return buf.getvalue()

  gray = Image.new('RGB', (1920, 1080), (130, 130, 130))
  assert media._is_blank_frame(to_jpg(gray)), '纯灰帧应判为灰屏'

  noise = Image.new('RGB', (320, 180))
  rnd = random.Random(7)
  noise.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                 for _ in range(320 * 180)])
  assert not media._is_blank_frame(to_jpg(noise)), '噪声图不应判为灰屏'

  assert not media._is_blank_frame(b'not an image'), '非法字节应回落 False'

  # _grab_frame 必须带 -skip_frame nokey 且位于 -i 之前
  calls = {}

  class _FakeProc:
    returncode = 0

    async def communicate(self):
      return b'', b''

  async def fake_exec(*args, **kwargs):
    calls['args'] = list(args)
    return _FakeProc()

  async def go():
    with patch.object(asyncio, 'create_subprocess_exec', fake_exec):
      try:
        await media._grab_frame('rtsp://x/live')
      except media.SecurityError:
        pass
      else:
        raise AssertionError('未产出文件时应报错')

  asyncio.run(go())
  args = calls['args']
  assert '-skip_frame' in args and args[args.index('-skip_frame') + 1] == 'nokey', args
  assert args.index('-skip_frame') < args.index('-i'), '关键帧选项必须在 -i 之前'

  # capture：同一协议抓到灰帧重试，第二次正常则采用；两协议全灰报灰屏错误
  blank, good = b'blank', b'good'
  seq = {}

  async def fake_resolve(inst, camera_id, protocol):
    return f'rtsp://x/{protocol}'

  async def run_capture(results, label):
    it = iter(results)
    seq.clear()

    async def fake_grab(url):
      n = seq.get(url, 0) + 1
      seq[url] = n
      return next(it)

    def fake_blank(raw):
      return raw == blank

    def fake_publish(name, raw):
      return {'name': 'x.jpg', 'url': '/u', 'size': len(raw)}

    with patch.object(media, '_resolve_preview', fake_resolve), \
         patch.object(media, '_grab_frame', fake_grab), \
         patch.object(media, '_is_blank_frame', fake_blank), \
         patch.object(media, '_publish', fake_publish):
      try:
        raw, _ = await media.capture(_FakeInst('平湖A1'), 'cid', '东门')
        return raw, ''
      except http.SecurityError as e:
        return b'', str(e)

  raw, err = asyncio.run(run_capture([blank, good], 'retry'))
  assert raw == good and not err, (raw, err)
  raw, err = asyncio.run(run_capture([blank, blank, blank, blank], 'all-blank'))
  assert raw == b'' and '灰屏' in err, (raw, err)


def test_unknown_capability():
  with _settings(SECURITY_INSTANCES=_one_instance()):
    try:
      asyncio.run(client.call('security.nope', {}))
      raise AssertionError('未知能力应报错')
    except client.SecurityError as e:
      assert '未知' in str(e), e

  two = json.dumps([
    {'name': '平湖A1', 'base_url': 'https://a/artemis', 'app_key': 'k', 'app_secret': 's'},
    {'name': '平湖B1', 'base_url': 'https://b/artemis', 'app_key': 'k2', 'app_secret': 's2'},
  ])
  with _settings(SECURITY_INSTANCES=two):
    try:
      asyncio.run(client.call('security.query_orgs', {}))
      raise AssertionError('多实例未指定应报错')
    except client.SecurityError as e:
      assert '指定' in str(e), e


# ---- 视频片段 / 回放 / Mage-VL ---------------------------------------------

def test_hik_time():
  from datetime import datetime, timedelta, timezone
  tz8 = timezone(timedelta(hours=8))
  dt = datetime(2026, 12, 15, 8, 30, 0, tzinfo=tz8)
  assert client._hik_time(dt) == '2026-12-15T08:30:00.000+08:00', client._hik_time(dt)
  utc = datetime(2026, 12, 15, 0, 30, 0, tzinfo=timezone.utc)
  assert client._hik_time(utc) == '2026-12-15T08:30:00.000+08:00'
  start, end = client._window_dt({
    'start_time': '2026-12-15 08:30', 'end_time': '2026-12-15 08:31',
  })
  assert int((end - start).total_seconds()) == 60
  assert start.tzinfo is not None


def test_split_cameras():
  assert client._split_cameras('A, B、C；D;A') == ['A', 'B', 'C', 'D']
  assert client._split_cameras(['A', ' B ', 'A', '', 'C']) == ['A', 'B', 'C']
  assert client._split_cameras('') == []
  assert client._split_cameras(None) == []


def test_playback_info():
  inst = _FakeInst(name='平湖A1')
  captured = {}

  async def fake_post(_inst, path, body=None):
    captured['path'] = path
    captured['body'] = body
    return {
      'url': 'rtsp://x/live',
      'uuid': 'u-1',
      'list': [{
        'beginTime': '2026-12-15T08:30:00.000+08:00',
        'endTime': '2026-12-15T08:31:00.000+08:00',
        'size': 123,
        'lockType': 1,
      }],
    }

  async def go():
    with patch.object(http, 'post', fake_post):
      return await media.playback_info(
        inst, 'cam1',
        '2026-12-15T08:30:00.000+08:00', '2026-12-15T08:31:00.000+08:00',
      )

  out = asyncio.run(go())
  body = captured['body']
  assert captured['path'] == endpoints.PLAYBACK_PATH
  assert body['recordLocation'] == 0 and isinstance(body['recordLocation'], int)
  assert body['beginTime'].endswith('.000+08:00'), body['beginTime']
  assert out['uuid'] == 'u-1'
  assert out['segments'][0]['size'] == 123
  assert out['segments'][0]['lock_type'] == 1


def test_clip_limits():
  inst = _FakeInst(name='平湖A1')
  rec = {'name': 'A1东门摄像头', 'indexCode': 'cam1'}

  async def fake_resolve(_inst, _path, _field, _name, _label):
    return rec

  async def fake_emit(_msg):
    return None

  async def go():
    with _settings(SECURITY_CLIP_MAX_SECONDS=60, SECURITY_ANALYZE_MAX_SECONDS=30,
                   SECURITY_CLIP_CONCURRENCY=1), \
         patch.object(client, '_resolve_one', fake_resolve), \
         patch.object(client, '_emit_progress', fake_emit):
      try:
        await client._fetch_recording_clip(inst, {
          'cameras': 'A1东门摄像头', 'max_seconds': 61,
        })
        raise AssertionError('超过录制上限应报错')
      except client.SecurityError as e:
        assert '最长 60 秒' in str(e), e
      try:
        await client._fetch_recording_clip(inst, {
          'cameras': 'A1东门摄像头', 'max_seconds': 0,
        })
        raise AssertionError('max_seconds=0 应报错')
      except client.SecurityError as e:
        assert '大于 0' in str(e), e
      try:
        await client._fetch_recording_clip(inst, {'cameras': ' , '})
        raise AssertionError('空监控点应报错')
      except client.SecurityError as e:
        assert '监控点' in str(e), e
      try:
        await client._record_live_clip(inst, {'cameras': 'A', 'seconds': 61})
        raise AssertionError('超过录制上限应报错')
      except client.SecurityError as e:
        assert '最长 60 秒' in str(e), e
      try:
        await client._analyze_video_clip(inst, {
          'camera': 'A1东门摄像头', 'seconds': 31,
        })
        raise AssertionError('超过分析上限应报错')
      except client.SecurityError as e:
        assert '单段分析最长 30 秒' in str(e), e
      try:
        await client._analyze_video_clip(inst, {
          'camera': 'A1东门摄像头', 'max_seconds': 10, 'seconds': 11,
        })
        raise AssertionError('超过 max_seconds 应报错')
      except client.SecurityError as e:
        assert '单段分析最长 10 秒' in str(e), e
      try:
        await client._analyze_video_clip(inst, {
          'camera': 'A1东门摄像头',
          'start_time': '2026-12-15 08:30', 'end_time': '2026-12-15 08:31',
          'seconds': 31,
        })
        raise AssertionError('回放分析超限应报错')
      except client.SecurityError as e:
        assert '单段分析最长 30 秒' in str(e), e

  asyncio.run(go())


def test_analyze_video_clip():
  inst = _FakeInst(name='平湖A1')
  rec = {'name': 'A1东门摄像头', 'indexCode': 'cam1'}
  seen = {}

  async def fake_resolve(*_args, **_kwargs):
    return rec

  async def fake_emit(_msg):
    return None

  async def fake_record(_inst, _cid, _cname, seconds):
    seen['seconds'] = seconds
    return b'mp4', {'name': 'clip-x.mp4', 'url': '/u', 'size': 3}

  async def fake_analyze(raw, question):
    assert raw == b'mp4' and question == '描述一下'
    return '画面中有人在走动'

  async def go():
    with _settings(SECURITY_ANALYZE_MAX_SECONDS=30), \
         patch.object(client, '_resolve_one', fake_resolve), \
         patch.object(client, '_emit_progress', fake_emit), \
         patch.object(media, 'record_clip', fake_record), \
         patch.object(vision, 'analyze_video', fake_analyze):
      return await client._analyze_video_clip(inst, {
        'camera': 'A1东门摄像头', 'question': '描述一下',
      })

  out = asyncio.run(go())
  assert out['mode'] == 'live', out
  assert out['seconds'] == 10 and seen['seconds'] == 10
  assert out['answer'] == '画面中有人在走动'
  assert out['artifacts'][0]['name'] == 'clip-x.mp4'
  assert 'window' not in out, '实时模式不带 window'


def test_clip_batch():
  inst = _FakeInst(name='平湖A1')

  async def fake_resolve(_inst, _path, _field, name, _label):
    if name == '坏点':
      raise client.SecurityError(f'未找到监控点「{name}」')
    return {'name': name, 'indexCode': f'id-{name}'}

  async def fake_emit(_msg):
    return None

  async def action(rec):
    return {
      'artifacts': [{
        'name': f"clip-{rec['indexCode']}.mp4", 'url': '/u', 'size': 1,
      }],
      'seconds': 5,
    }

  async def go():
    with patch.object(client, '_resolve_one', fake_resolve), \
         patch.object(client, '_emit_progress', fake_emit):
      return await client._clip_batch(inst, ['东门', '坏点', '西门'], action)

  out = asyncio.run(go())
  assert [c['status'] for c in out['clips']] == ['ok', 'error', 'ok']
  assert out['clips'][1]['camera'] == '坏点'
  assert '未找到' in out['clips'][1]['error']
  assert [a['name'] for a in out['artifacts']] == [
    'clip-id-东门.mp4', 'clip-id-西门.mp4',
  ]
  assert '已录制 2 路' in out['note']
  assert '共 3 路' in out['note']


def test_clip_slot_gate():
  old = (media._clip_local_slots, media._clip_slots,
         media._clip_redis, media._clip_slot_key)
  media._clip_local_slots = asyncio.Semaphore(1)
  media._clip_slots = None
  media._clip_redis = None
  media._clip_slot_key = ''

  async def go():
    # Redis 不可用 → 降级进程内槽位，有进有出
    with patch.object(media, '_get_clip_slots', return_value=None):
      held = await media._acquire_clip_slot()
      assert held == 'local'
      assert media._get_clip_local_slots().locked()
      await media._release_clip_slot(held)
      assert not media._get_clip_local_slots().locked()

    # Redis 槽位路径
    class _FakeSlots:
      def __init__(self):
        self.acquired = 0
        self.released = 0

      async def try_acquire(self):
        self.acquired += 1
        return True

      async def release(self):
        self.released += 1

    fake = _FakeSlots()
    with patch.object(media, '_get_clip_slots', return_value=fake):
      held = await media._acquire_clip_slot()
      assert held == 'redis' and fake.acquired == 1
      await media._release_clip_slot(held)
      assert fake.released == 1
      assert not media._get_clip_local_slots().locked()

    # 槽位占满 → 排队超时报错（不泄漏本进程槽位）
    with patch.object(media, '_get_clip_slots', return_value=None), \
         patch.object(media, '_CLIP_SLOT_WAIT', 0.05):
      first = await media._acquire_clip_slot()
      try:
        await media._acquire_clip_slot()
        raise AssertionError('槽位被占满应超时报错')
      except client.SecurityError as e:
        assert '排队超时' in str(e), e
      await media._release_clip_slot(first)
      assert not media._get_clip_local_slots().locked()

  try:
    asyncio.run(go())
  finally:
    (media._clip_local_slots, media._clip_slots,
     media._clip_redis, media._clip_slot_key) = old


def test_ffmpeg_clip_kill():
  class _FakeProc:
    def __init__(self, exc):
      self.exc = exc
      self.killed = False
      self.waited = False
      self.returncode = -9

    async def communicate(self):
      raise self.exc

    def kill(self):
      self.killed = True

    async def wait(self):
      self.waited = True

  calls = {}

  def make_exec(proc):
    async def fake_exec(*args, **kwargs):
      calls['args'] = args
      return proc

    return fake_exec

  # 超时 → kill + wait + SecurityError；顺带核对转码参数（HEVC 必须转 H.264）
  proc = _FakeProc(asyncio.TimeoutError())

  async def go_timeout():
    with patch.object(asyncio, 'create_subprocess_exec', make_exec(proc)):
      try:
        await media._ffmpeg_clip('rtsp://x/live', 2)
        return ''
      except media.SecurityError as e:
        return str(e)

  msg = asyncio.run(go_timeout())
  assert '录制超时' in msg, msg
  assert proc.killed and proc.waited, '超时必须 kill 并 wait 子进程'
  args = list(calls['args'])
  assert args[0] == media._FFMPEG
  assert '-rtsp_transport' in args and 'tcp' in args
  assert 'libx264' in args and '-pix_fmt' in args and 'yuv420p' in args
  assert '-crf' in args and args[args.index('-crf') + 1] == '18', '转码需固定高画质 CRF 18'
  assert '-t' in args and '2' in args
  assert str(args[-1]).endswith('clip.mp4')

  # 取消 → kill + wait + 原样抛出 CancelledError
  proc2 = _FakeProc(asyncio.CancelledError())

  async def go_cancel():
    with patch.object(asyncio, 'create_subprocess_exec', make_exec(proc2)):
      try:
        await media._ffmpeg_clip('http://x/live.flv', 1)
        return 'no-error'
      except asyncio.CancelledError:
        return 'cancelled'

  assert asyncio.run(go_cancel()) == 'cancelled'
  assert proc2.killed and proc2.waited, '取消时必须 kill 并 wait 子进程'
  assert '-rtsp_transport' not in list(calls['args']), '非 rtsp 流不加 rtsp 参数'


def test_mage_video_vision():
  events = video_vision.parse_sse([
    'event: heartbeat',
    'data: {"ignored": 1}',
    '',
    ': comment',
    'event: complete',
    'data: ["第一行",',
    'data: "第二行"]',
    '',
  ])
  assert events[0] == ('heartbeat', '{"ignored": 1}'), events
  assert events[1][0] == 'complete'
  assert json.loads(events[1][1]) == ['第一行', '第二行']

  assert video_vision.extract_answer('hello') == 'hello'
  assert video_vision.extract_answer(['ok']) == 'ok'
  assert video_vision.extract_answer([{'a': 1}]) == ''
  assert video_vision.extract_answer([]) == ''

  q = video_vision.wrap_question('画面里在做什么')
  assert q.startswith('画面里在做什么')
  assert q.endswith(video_vision._WRAP_SUFFIX)
  assert video_vision.wrap_question('').startswith('请描述')
  assert video_vision.wrap_question(q) == q, '已带后缀不重复追加'

  cut = video_vision.truncate_answer('a' * 400)
  assert cut.endswith('…（已截断）')
  assert len(cut) == 300 + len('…（已截断）')
  assert video_vision.truncate_answer(' 短 ') == '短'

  for canvas, expect in ((32, 32), (100, 64), (1, 4)):
    with patch.object(settings, 'MAGE_VL_TARGET_CANVAS', canvas):
      assert video_vision._Client().n_frames == expect
  with patch.object(settings, 'MAGE_VL_TARGET_CANVAS', 0):
    assert video_vision._Client().n_frames == 32

  # 未配密码 / 地址 / 空片段 → SecurityError
  with patch.object(settings, 'MAGE_VL_BASE_URL', 'http://m'), \
       patch.object(settings, 'MAGE_VL_PASSWORD', ''):
    try:
      asyncio.run(video_vision.analyze(b'mp4', '问题'))
      raise AssertionError('未配密码应报错')
    except http.SecurityError as e:
      assert 'MAGE_VL_PASSWORD' in str(e), e
  with patch.object(settings, 'MAGE_VL_BASE_URL', ''), \
       patch.object(settings, 'MAGE_VL_PASSWORD', 'p'):
    try:
      asyncio.run(video_vision.analyze(b'mp4', '问题'))
      raise AssertionError('未配地址应报错')
    except http.SecurityError as e:
      assert 'MAGE_VL_BASE_URL' in str(e), e
  try:
    asyncio.run(video_vision.analyze(b'', '问题'))
    raise AssertionError('空片段应报错')
  except http.SecurityError as e:
    assert '为空' in str(e), e

  # 登录：/gradio_api/login json → form → /login json 兼容
  class _LoginResp:
    def __init__(self, status):
      self.status_code = status

  class _LoginHttp:
    def __init__(self, statuses):
      self.statuses = list(statuses)
      self.calls = []

    async def post(self, url, json=None, data=None):
      self.calls.append((url, 'json' if json is not None else 'form'))
      return _LoginResp(self.statuses.pop(0))

  with patch.object(settings, 'MAGE_VL_BASE_URL', 'http://m'), \
       patch.object(settings, 'MAGE_VL_USER', 'u'), \
       patch.object(settings, 'MAGE_VL_PASSWORD', 'pw'):
    c = video_vision._Client()
    login_http = _LoginHttp([404, 404, 200])
    asyncio.run(c._login(login_http))
    assert login_http.calls == [
      ('http://m/gradio_api/login', 'json'),
      ('http://m/gradio_api/login', 'form'),
      ('http://m/login', 'json'),
    ], login_http.calls
    bad = _LoginHttp([500, 500, 500, 500])
    try:
      asyncio.run(c._login(bad))
      raise AssertionError('登录全失败应报错')
    except http.SecurityError as e:
      assert '登录失败' in str(e), e

    # _call：POST 入参形态（FileData + n_frames + 包装后的问题）+ SSE complete 取答案
    class _FakeStream:
      def __init__(self, lines):
        self._lines = lines

      async def __aenter__(self):
        return self

      async def __aexit__(self, *exc):
        return False

      def raise_for_status(self):
        return None

      async def aiter_lines(self):
        for line in self._lines:
          yield line

    class _Resp:
      def __init__(self, payload):
        self._payload = payload
        self.text = json.dumps(payload)

      def raise_for_status(self):
        return None

      def json(self):
        return self._payload

    class _FakeHttp:
      def __init__(self):
        self.posted = None

      async def post(self, url, json=None, **kwargs):
        self.posted = (url, json)
        return _Resp({'event_id': 'e1'})

      def stream(self, method, url, headers=None):
        return _FakeStream([
          'event: heartbeat', 'data: {}', '',
          'event: complete', 'data: ["画面里有两人"]', '',
        ])

    fake = _FakeHttp()
    answer = asyncio.run(c._call(fake, '/tmp/clip.mp4', '里面有几个人'))
    assert answer == '画面里有两人', answer
    url, body = fake.posted
    assert url.endswith('/gradio_api/call/analyze_video'), url
    data = body['data']
    assert data[0]['path'] == '/tmp/clip.mp4'
    assert data[0]['meta']['_type'] == 'gradio.FileData'
    assert data[1] == c.n_frames
    assert data[2].startswith('里面有几个人')
    assert data[2].endswith(video_vision._WRAP_SUFFIX)


def test_qwen_video_vision():
  import base64
  from core.model_gateway import model_gateway

  vq = video_vision_qwen
  f1 = b'\xff\xd8AAA\xff\xd9'
  f2 = b'\xff\xd8BBB\xff\xd9'
  assert vq.split_jpeg_stream(f1 + f2) == [f1, f2]
  assert vq.split_jpeg_stream(f1 + b'\xff\xd8NOEND') == [f1]
  assert vq.split_jpeg_stream(b'') == []

  frames = [bytes([i]) for i in range(100)]
  sub = vq.subsample(frames, 60)
  assert len(sub) == 60 and sub[0] == frames[0] and sub[-1] == frames[-1]
  assert vq.subsample(frames, 200) == frames
  assert vq.subsample(frames, 0) == frames
  assert vq.subsample(frames, 1) == frames[:1]

  text = vq.build_user_text('有没有人走动', 30, 1.0)
  assert '30' in text and '1 秒' in text and '有没有人走动' in text, text
  text_half = vq.build_user_text('', 15, 0.5)
  assert '15' in text_half and '2 秒' in text_half and '请描述' in text_half, text_half
  assert '0.3 秒' in vq.build_user_text('q', 3, 3.0)

  class _Proc:
    def __init__(self, code, stdout=b'', stderr=b''):
      self.returncode = code
      self.stdout = stdout
      self.stderr = stderr

  captured = {}

  async def fake_vision(**kwargs):
    captured.update(kwargs)
    return '画面里有一人站起来走动'

  def fake_run(args, **kwargs):
    captured['args'] = args
    return _Proc(0, f1 + f2)

  try:
    asyncio.run(vq.analyze(b'', '问题'))
    raise AssertionError('空片段应报错')
  except http.SecurityError as e:
    assert '为空' in str(e), e

  with patch.object(vq.subprocess, 'run', fake_run), \
       patch.object(model_gateway, 'vision', fake_vision):
    out = asyncio.run(vq.analyze(b'mp4-bytes', '有没有人走动'))
  assert out == '画面里有一人站起来走动', out
  assert len(captured['images']) == 2
  assert base64.b64decode(captured['images'][0]) == f1
  assert base64.b64decode(captured['images'][1]) == f2
  assert '有没有人走动' in captured['user_text']
  assert any('fps=1' in a for a in captured['args']), captured['args']

  # 0 帧 → SecurityError
  with patch.object(vq.subprocess, 'run', lambda *a, **k: _Proc(0, b'')):
    try:
      asyncio.run(vq.analyze(b'mp4', '问题'))
      raise AssertionError('0 帧应报错')
    except http.SecurityError as e:
      assert '未提取到' in str(e), e

  # ffmpeg 缺失 → SecurityError
  def missing(*_a, **_k):
    raise FileNotFoundError('ffmpeg')

  with patch.object(vq.subprocess, 'run', missing):
    try:
      asyncio.run(vq.analyze(b'mp4', '问题'))
      raise AssertionError('缺 ffmpeg 应报错')
    except http.SecurityError as e:
      assert 'ffmpeg' in str(e), e

  # 模型异常 → SecurityError
  async def broken(**_kwargs):
    raise RuntimeError('boom')

  with patch.object(vq.subprocess, 'run', lambda *a, **k: _Proc(0, f1)), \
       patch.object(model_gateway, 'vision', broken):
    try:
      asyncio.run(vq.analyze(b'mp4', '问题'))
      raise AssertionError('模型异常应报错')
    except http.SecurityError as e:
      assert '视频模型分析失败' in str(e), e

  # 分派：默认 qwen，=mage 走旧引擎
  called = {}

  async def fake_mage(raw, question):
    called['engine'] = 'mage'
    return 'm'

  async def fake_qwen(raw, question):
    called['engine'] = 'qwen'
    return 'q'

  with patch.object(video_vision, 'analyze', fake_mage), \
       patch.object(video_vision_qwen, 'analyze', fake_qwen):
    with _settings(SECURITY_VIDEO_ENGINE='mage'):
      assert asyncio.run(vision.analyze_video(b'mp4', 'q')) == 'm'
      assert called['engine'] == 'mage'
    with _settings(SECURITY_VIDEO_ENGINE=''):
      assert asyncio.run(vision.analyze_video(b'mp4', 'q')) == 'q'
      assert called['engine'] == 'qwen'


def test_http_retry():
  inst = config.Instance(
    base_url='https://h/artemis', app_key='k', app_secret='s',
    timeout=15.0, verify_tls=False, name='平湖A1',
  )

  def make_client(outcomes, calls):
    class _Client:
      def __init__(self, *a, **kw):
        pass

      async def __aenter__(self):
        return self

      async def __aexit__(self, *exc):
        return False

      async def post(self, url, content=None, headers=None):
        calls.append(('post', url))
        out = outcomes.pop(0)
        if isinstance(out, BaseException):
          raise out
        return out

      async def get(self, target, headers=None):
        calls.append(('get', target))
        out = outcomes.pop(0)
        if isinstance(out, BaseException):
          raise out
        return out

    return _Client

  class _Resp:
    def __init__(self, payload=None, status=200, content=b''):
      self._payload = payload
      self.status_code = status
      self.content = content
      self.text = json.dumps(payload, ensure_ascii=False) if payload is not None else ''

    def json(self):
      if self._payload is None:
        raise ValueError('not json')
      return self._payload

  delays = []

  async def fake_sleep(delay):
    delays.append(delay)

  def run_post(outcomes, calls):
    async def go():
      with patch.object(http.httpx, 'AsyncClient', make_client(outcomes, calls)), \
           patch.object(http, '_sleep', fake_sleep):
        try:
          return await http.post(inst, '/api/x', {})
        except http.SecurityError as e:
          return str(e)

    return asyncio.run(go())

  # 超时：重试 2 次（退避 1s/2s）后报错，消息带异常类型与「请求超时」
  outcomes = [httpx.ReadTimeout('')] * 3
  calls = []
  msg = run_post(outcomes, calls)
  assert isinstance(msg, str), msg
  assert '请求超时' in msg and 'ReadTimeout' in msg, msg
  assert len(calls) == 3, calls
  assert delays == [1.0, 2.0], delays

  # 瞬态错误后重试成功
  delays.clear()
  outcomes = [httpx.ConnectError('boom'), _Resp({'code': '0', 'data': {'ok': 1}})]
  calls = []
  assert run_post(outcomes, calls) == {'ok': 1}
  assert len(calls) == 2 and delays == [1.0], (calls, delays)

  # 业务错误码不重试
  delays.clear()
  outcomes = [_Resp({'code': '0x02401003', 'msg': 'bad'})]
  calls = []
  msg = run_post(outcomes, calls)
  assert '签名' in msg, msg
  assert len(calls) == 1 and delays == [], (calls, delays)

  # 非瞬态 RequestError 不重试，消息带类型与原文
  outcomes = [httpx.TooManyRedirects('loop')]
  calls = []
  msg = run_post(outcomes, calls)
  assert 'TooManyRedirects' in msg and 'loop' in msg, msg
  assert len(calls) == 1, calls

  # get_bytes 同口径（超时重试 2 次 + 正确取回字节不重试）
  delays.clear()
  outcomes = [httpx.ReadTimeout('')] * 3
  calls = []

  async def go_bytes():
    with patch.object(http.httpx, 'AsyncClient', make_client(outcomes, calls)), \
         patch.object(http, '_sleep', fake_sleep):
      try:
        await http.get_bytes(inst, 'https://h/artemis/api/pic')
        return None
      except http.SecurityError as e:
        return str(e)

  msg = asyncio.run(go_bytes())
  assert msg and '取图失败' in msg and '请求超时' in msg and 'ReadTimeout' in msg, msg
  assert len(calls) == 3 and delays == [1.0, 2.0], (calls, delays)

  outcomes = [_Resp(content=b'JPG')]
  calls = []

  async def go_bytes_ok():
    with patch.object(http.httpx, 'AsyncClient', make_client(outcomes, calls)), \
         patch.object(http, '_sleep', fake_sleep):
      return await http.get_bytes(inst, 'https://h/artemis/api/pic')

  assert asyncio.run(go_bytes_ok()) == b'JPG'
  assert len(calls) == 1


def test_segment_parsing():
  from datetime import datetime, timedelta, timezone
  tz8 = timezone(timedelta(hours=8))

  pairs = client._parse_segment_list(json.dumps([
    {'start_time': '2026-12-15 11:00:00', 'end_time': '2026-12-15 11:01:00'},
  ]))
  assert len(pairs) == 1
  assert int((pairs[0][1] - pairs[0][0]).total_seconds()) == 60

  # list 入参 + date-only end 取当天 23:59:59
  pairs = client._parse_segment_list([
    {'start_time': '2026-12-15 11:00:00', 'end_time': '2026-12-15'},
  ])
  assert pairs[0][1].strftime('%H:%M:%S') == '23:59:59', pairs[0][1]

  bad_cases = [
    ('{not json', '不是合法 JSON'),
    ('[]', '非空数组'),
    ('[1]', '对象'),
    ([{'start_time': '2026-12-15 11:00:00'}], '缺少'),
    ([{'start_time': '2026-12-15 11:02:00', 'end_time': '2026-12-15 11:01:00'}], '晚于'),
  ]
  for bad, needle in bad_cases:
    try:
      client._parse_segment_list(bad)
      raise AssertionError(f'应报错：{bad!r}')
    except client.SecurityError as e:
      assert needle in str(e), (bad, str(e))

  start = datetime(2026, 12, 15, 11, 0, 0, tzinfo=tz8)
  segs = client._split_span(start, 300, 60)
  assert len(segs) == 5
  assert all(int((e - s).total_seconds()) == 60 for s, e in segs)
  assert segs[0][0] == start and segs[-1][1] == start + timedelta(seconds=300)
  segs = client._split_span(start, 125, 60)
  assert [int((e - s).total_seconds()) for s, e in segs] == [60, 60, 5]
  assert segs[1][0] == segs[0][1] and segs[2][0] == segs[1][1], '分段必须连续不重叠'
  try:
    client._split_span(start, 0, 60)
    raise AssertionError('total_seconds=0 应报错')
  except client.SecurityError as e:
    assert '大于 0' in str(e), e


def test_fetch_recording_multi_segment():
  inst = _FakeInst(name='平湖A1')
  rec = {'name': 'A1东门摄像头', 'indexCode': 'cam1'}
  calls = []

  async def fake_resolve(*_a, **_kw):
    return rec

  async def fake_emit(_m):
    return None

  async def fake_fetch(_inst, cid, cname, begin, end, seconds):
    calls.append((cid, begin, end, seconds))
    return b'mp4', {'name': f'clip-{begin}.mp4', 'url': '/u', 'size': 3}

  def run(params, fetch_fn=None):
    async def go():
      with _settings(SECURITY_CLIP_MAX_SECONDS=60, SECURITY_CLIP_CONCURRENCY=1), \
           patch.object(client, '_resolve_one', fake_resolve), \
           patch.object(client, '_emit_progress', fake_emit), \
           patch.object(media, 'fetch_clip', fetch_fn or fake_fetch):
        return await client._fetch_recording_clip(inst, dict(params))

    return asyncio.run(go())

  # start_time + total_seconds：5 分钟 → 5 段 60s 并行（分段时 max_seconds 默认 60）
  out = run({'cameras': 'A1东门摄像头', 'start_time': '2026-12-15 11:00:00',
             'total_seconds': '300'})
  calls.sort(key=lambda c: c[1])
  assert len(calls) == 5, calls
  assert [c[3] for c in calls] == [60, 60, 60, 60, 60]
  assert calls[0][1] == '2026-12-15T11:00:00.000+08:00', calls[0]
  assert calls[1][1] == '2026-12-15T11:01:00.000+08:00', calls[1]
  assert calls[-1][2] == '2026-12-15T11:05:00.000+08:00', calls[-1]
  clip = out['clips'][0]
  assert clip['status'] == 'ok', clip
  assert len(out['artifacts']) == 5
  assert clip['seconds'] == 300
  assert len(clip['segments']) == 5
  assert clip['window'] == {
    'start': '2026-12-15T11:00:00+08:00', 'end': '2026-12-15T11:05:00+08:00',
  }, clip['window']
  assert '5/5 段' in out['note'] and '60 秒' in out['note'], out['note']

  # end_time 截断 total_seconds：11:00~11:01:30 → 60s + 30s
  calls.clear()
  out = run({'cameras': 'A1东门摄像头', 'start_time': '2026-12-15 11:00:00',
             'end_time': '2026-12-15 11:01:30', 'total_seconds': '300'})
  calls.sort(key=lambda c: c[1])
  assert [c[3] for c in calls] == [60, 30], calls
  assert out['clips'][0]['seconds'] == 90

  # segments：逐段失败隔离，部分成功照出
  calls.clear()

  async def flaky_fetch(_inst, cid, cname, begin, end, seconds):
    calls.append((cid, begin, end, seconds))
    if begin.endswith('T11:01:00.000+08:00'):
      raise client.SecurityError('该时间窗无录像')
    return b'mp4', {'name': f"clip-{begin[-13:-5]}.mp4", 'url': '/u', 'size': 3}

  segs_param = json.dumps([
    {'start_time': '2026-12-15 11:00:00', 'end_time': '2026-12-15 11:01:00'},
    {'start_time': '2026-12-15 11:01:00', 'end_time': '2026-12-15 11:02:00'},
    {'start_time': '2026-12-15 11:02:00', 'end_time': '2026-12-15 11:03:00'},
  ])
  out = run({'cameras': 'A1东门摄像头', 'segments': segs_param}, flaky_fetch)
  clip = out['clips'][0]
  assert [s['status'] for s in clip['segments']] == ['ok', 'error', 'ok'], clip['segments']
  assert '无录像' in clip['segments'][1]['error']
  assert len(out['artifacts']) == 2
  assert clip['seconds'] == 120
  assert '2/3 段' in out['note'], out['note']

  # 全部段失败 → 该路 error 且明说全部失败
  async def always_fail(*_a, **_kw):
    raise client.SecurityError('该时间窗无录像')

  out = run({'cameras': 'A1东门摄像头', 'segments': segs_param}, always_fail)
  clip = out['clips'][0]
  assert clip['status'] == 'error', clip
  assert '全部片段截取失败' in clip['error'] and '无录像' in clip['error'], clip['error']
  assert out['artifacts'] == []


def main():
  tests = [
    test_signature,
    test_build_path,
    test_window,
    test_page,
    test_records_total,
    test_rec_id_name,
    test_norm,
    test_online_flag,
    test_resolve_one,
    test_scan_strip_retry,
    test_resolve_contains,
    test_query_cameras_region,
    test_config_resolve,
    test_capabilities,
    test_error_message,
    test_media_vision,
    test_blank_frame_detect,
    test_unknown_capability,
    test_hik_time,
    test_split_cameras,
    test_playback_info,
    test_clip_limits,
    test_analyze_video_clip,
    test_clip_batch,
    test_clip_slot_gate,
    test_ffmpeg_clip_kill,
    test_mage_video_vision,
    test_qwen_video_vision,
    test_http_retry,
    test_segment_parsing,
    test_fetch_recording_multi_segment,
  ]
  for test in tests:
    test()
    print(f'ok  {test.__name__}')
  print(f'\n全部通过（{len(tests)} 项）')


if __name__ == '__main__':
  main()
