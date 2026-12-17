"""安防工具编排层正则路由自检（纯 assert、不联网）。

    python -m service.query.base.tests.test_security_routing

锁住：典型安防问法能走 `match_query_caps` 正则快路径命中预期能力组（不落到
LLM planner）、不串台别的平台/内置桶、含「机房」的安防问法仍拿到 security 工具。
"""

import sys

from core.agent.orchestrator import (
  match_builtin_tools,
  match_query_caps,
  regex_route,
)

_SECURITY_PREFIX = 'security.'


def _assert_security_hit(message: str, expected: set[str]) -> None:
  caps = match_query_caps(message)
  assert caps, f'应命中能力组: {message}'
  assert all(c.startswith(_SECURITY_PREFIX) for c in caps), (message, caps)
  missing = expected - set(caps)
  assert not missing, f'{message} 缺 {missing}（实际 {caps}）'


def test_camera_snapshot_route():
  _assert_security_hit(
    '查下现在 5F508 机房的监控视频',
    {'security.query_cameras', 'security.capture_camera_snapshot',
     'security.analyze_camera_snapshot'},
  )


def test_recording_clip_route():
  _assert_security_hit(
    'A1 东门今天 8 点半有录像吗，截 15 秒回放给我',
    {'security.query_camera_recordings', 'security.fetch_recording_clip',
     'security.query_cameras'},
  )


def test_record_live_regex_route():
  _assert_security_hit('把 A1 东门、西门都录 10 秒', {'security.record_live_clip'})


def test_video_analysis_route():
  _assert_security_hit(
    '描述一下这段监控视频里发生了什么',
    {'security.analyze_video_clip', 'security.record_live_clip'},
  )


def test_door_event_route():
  _assert_security_hit(
    '今天 A1 东门有哪些开门记录',
    {'security.query_door_events', 'security.query_doors'},
  )


def test_person_route():
  _assert_security_hit('查一下安防里叫张三的人', {'security.query_persons'})


def test_no_cross_talk():
  # 讲解视频仍走内置桶，且不命中 security 能力
  assert 'video_create' in match_builtin_tools('把这份PPT做成讲解视频')
  assert not any(c.startswith(_SECURITY_PREFIX) for c in match_query_caps('把这份PPT做成讲解视频'))
  # 动环监控不带 security
  assert not any(c.startswith(_SECURITY_PREFIX) for c in match_query_caps('动环监控今天告警'))
  # 变更工单不带 security
  assert not any(c.startswith(_SECURITY_PREFIX) for c in match_query_caps('查下变更工单'))


def test_machine_room_query_not_asset_only():
  # 含「机房」的安防问法：match_query_caps 命中 security（不依赖 category 快路径）
  caps = match_query_caps('5F508 机房的监控视频')
  assert caps and all(c.startswith(_SECURITY_PREFIX) for c in caps), caps
  # category 关键词仍可命中 asset，但 Step1 的精准表优先于 Step2 的 category 短路
  assert 'asset' in regex_route('5F508 机房的监控视频')


def main() -> int:
  tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
  for fn in tests:
    fn()
    print(f'  ok  {fn.__name__}')
  print(f'{len(tests)} 项通过')
  return 0


if __name__ == '__main__':
  sys.exit(main())
