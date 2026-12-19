"""安防平台本机核对（发真实请求，不连库）。

用法:
  # 逐能力连通性检查（打印 instance / total）
  SECURITY_INSTANCES='[{"name":"平湖A1","base_url":"https://192.168.10.240/artemis",
    "app_key":"...","app_secret":"..."}]' \\
    python -m service.query.security.cli --check

  # 多实例时显式指定园区
  python -m service.query.security.cli --check --instance 平湖A1

  # 抓拍某监控点（落盘一张可打开的图片）
  python -m service.query.security.cli --snapshot "A1东门摄像头" --instance 平湖A1

  # 抓拍并按问题做视觉分析
  python -m service.query.security.cli --analyze "A1东门摄像头" --question "门口有没有人"

  # 录像查询 / 截取回放片段 / 实时录一段 / 视频内容分析
  python -m service.query.security.cli --recordings "A1东门摄像头" \\
    --start "2026-12-15 08:30" --end "2026-12-15 08:31"
  python -m service.query.security.cli --clip "A1东门摄像头" \\
    --start "2026-12-15 08:30" --end "2026-12-15 08:31" --seconds 15
  python -m service.query.security.cli --live-clip "A1东门摄像头" --seconds 10
  python -m service.query.security.cli --analyze-video "A1东门摄像头" \\
    --question "描述画面里发生了什么" --seconds 10

  # 本地 mp4 直连 Mage-VL（核对鉴权与入参形态）
  python -m service.query.security.cli --mage-probe /tmp/clip.mp4 \\
    --question "描述画面内容，200字以内"

  # 空间关系台账（区域/监控点/门禁点/门禁设备）手动全量同步与状态查看（读写 Mongo）
  python -m service.query.security.cli --sync-topology [--instance 平湖A1] [--force]
  python -m service.query.security.cli --topology-status [--instance 平湖A1]

抓拍/录制/分析会把产物落到会话目录 `{thread}/security/`（thread_id=security-cli），
打印可访问的 URL 与本地路径。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from core.agent.user_context import set_current_thread_id
from service.query.security import client, config, topology

# 列表查询能力 → 中文名（--check 逐条核对）
_CHECK_CAPS = (
  ('security.query_door_events', '门禁事件'),
  ('security.query_doors', '门禁点'),
  ('security.query_acs_devices', '门禁设备'),
  ('security.query_elevator_events', '梯控事件'),
  ('security.query_persons', '人员'),
  ('security.query_orgs', '组织'),
  ('security.query_regions', '区域'),
  ('security.query_cameras', '监控点'),
)
_THREAD = 'security-cli'


def _base_params(args) -> dict:
  params = {'page_no': '1', 'page_size': '5'}
  if args.instance:
    params['instance'] = args.instance
  return params


def _local_path(artifact: dict) -> str:
  """由产物名反推会话目录下的本地路径（便于直接打开核对）。"""
  from core.sandbox.datasets import thread_dir
  return str(thread_dir(_THREAD) / 'security' / str(artifact.get('name') or ''))


async def _check(args) -> int:
  failures = 0
  for cap, label in _CHECK_CAPS:
    try:
      out = await client.call(cap, _base_params(args))
      print(
        f"[OK] {cap:<38} {label}  instance={out.get('instance')}  "
        f"total={out.get('total')}  本页={len(out.get('records') or [])}"
      )
    except Exception as e:  # noqa: BLE001 —— 单条失败不阻断其余
      failures += 1
      print(f"[!!] {cap:<38} {label}  失败：{e}")
  print(f"\n完成：{len(_CHECK_CAPS) - failures}/{len(_CHECK_CAPS)} 成功")
  return failures


async def _snapshot(args) -> int:
  set_current_thread_id(_THREAD)
  params = {'camera': args.snapshot}
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.capture_camera_snapshot', params)
  artifact = (out.get('artifacts') or [{}])[0]
  print(f"抓拍成功：{out.get('camera')} -> {artifact.get('name')} "
        f"（{artifact.get('size')} 字节）")
  print(f"URL：{artifact.get('url')}")
  print(f"本地：{_local_path(artifact)}")
  return 0


async def _analyze(args) -> int:
  set_current_thread_id(_THREAD)
  params = {
    'camera': args.analyze,
    'question': args.question or '请描述画面里的内容。',
  }
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.analyze_camera_snapshot', params)
  print(f"监控点：{out.get('camera')}")
  print(f"问题：{out.get('question')}")
  print(f"结论：{out.get('answer')}")
  for art in out.get('artifacts') or []:
    print(f"图片：{art.get('url')}")
    print(f"本地：{_local_path(art)}")
  return 0


def _time_params(args) -> dict:
  params = {}
  if args.start:
    params['start_time'] = args.start
  if args.end:
    params['end_time'] = args.end
  return params


def _print_artifacts(artifacts) -> None:
  for art in artifacts or []:
    print(f"  URL：{art.get('url')}")
    print(f"  本地：{_local_path(art)}  （{art.get('size')} 字节）")


async def _recordings(args) -> int:
  params = {'camera': args.recordings, **_time_params(args)}
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.query_camera_recordings', params)
  print(f"监控点：{out.get('camera')}（{out.get('camera_id')}）")
  print(f"时间窗：{out.get('start_time')} ~ {out.get('end_time')}")
  print(f"有录像：{out.get('has_recording')}  片段数：{out.get('total')}")
  for seg in out.get('records') or []:
    print(f"  {seg.get('begin_time')} ~ {seg.get('end_time')}  "
          f"size={seg.get('size')}  lock={seg.get('lock_type')}")
  return 0


async def _clip(args) -> int:
  set_current_thread_id(_THREAD)
  params = {'cameras': args.clip, **_time_params(args)}
  if args.seconds:
    params['max_seconds'] = args.seconds
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.fetch_recording_clip', params)
  for clip in out.get('clips') or []:
    if clip.get('status') == 'ok':
      print(f"[OK] {clip.get('camera')}  window={clip.get('window')}  "
            f"seconds={clip.get('seconds')}")
      _print_artifacts(clip.get('artifacts'))
    else:
      print(f"[!!] {clip.get('camera')}  失败：{clip.get('error')}")
  return 0 if out.get('artifacts') else 1


async def _live_clip(args) -> int:
  set_current_thread_id(_THREAD)
  params = {'cameras': args.live_clip}
  if args.seconds:
    params['seconds'] = args.seconds
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.record_live_clip', params)
  for clip in out.get('clips') or []:
    if clip.get('status') == 'ok':
      print(f"[OK] {clip.get('camera')}  seconds={clip.get('seconds')}")
      _print_artifacts(clip.get('artifacts'))
    else:
      print(f"[!!] {clip.get('camera')}  失败：{clip.get('error')}")
  return 0 if out.get('artifacts') else 1


async def _analyze_video(args) -> int:
  set_current_thread_id(_THREAD)
  params = {
    'camera': args.analyze_video,
    'question': args.question or '请描述这段视频画面里的内容。',
    **_time_params(args),
  }
  if args.seconds:
    params['seconds'] = args.seconds
  if args.max_seconds:
    params['max_seconds'] = args.max_seconds
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.analyze_video_clip', params)
  print(f"监控点：{out.get('camera')}  模式：{out.get('mode')}  "
        f"时长：{out.get('seconds')}s")
  print(f"问题：{out.get('question')}")
  print(f"结论：{out.get('answer')}")
  _print_artifacts(out.get('artifacts'))
  return 0


async def _mage_probe(args) -> int:
  from service.query.security import video_vision
  raw = Path(args.mage_probe).read_bytes()
  answer = await video_vision.analyze(
    raw, args.question or '请描述这段视频画面里的内容。')
  print(f"文件：{args.mage_probe}（{len(raw)} 字节）")
  print(f"结论：{answer}")
  return 0


def _target_instances(args):
  """--instance 指定单个园区，未指定用配置里的全部实例。"""
  if args.instance:
    return [config.resolve(args.instance)]
  return config.instances()


async def _sync_topology(args) -> int:
  try:
    insts = _target_instances(args)
  except config.SecurityConfigError as e:
    print(f'配置错误：{e}')
    return 1
  failures = 0
  for inst in insts:
    for rec in await topology.sync_instance(inst, force=args.force):
      counts = rec.get('counts') or {}
      changes = rec.get('changes') or {}
      tag = 'OK' if rec.get('ok') else ('SKIP' if rec.get('skipped') else 'FAIL')
      if not rec.get('ok'):
        failures += 1
      print(
        f"[{tag}] {rec.get('instance')} / {rec.get('kind')}  "
        f"{counts.get('old', 0)} -> {counts.get('new', 0)}  "
        f"变化={changes}  {rec.get('duration_ms', 0)}ms  "
        f"{rec.get('error') or ''}"
      )
  return failures


async def _topology_status(args) -> int:
  try:
    insts = _target_instances(args)
  except config.SecurityConfigError as e:
    print(f'配置错误：{e}')
    return 1
  rows = await topology.status(insts)
  for row in rows:
    tag = 'STALE' if row.get('stale') else 'FRESH'
    print(
      f"[{tag}] {row.get('instance')} / {row.get('kind')}  "
      f"count={row.get('count')}  synced_at={row.get('synced_at') or '-'}  "
      f"{row.get('last_error') or ''}"
    )
  return 0


def main() -> None:
  parser = argparse.ArgumentParser(description='安防平台本机核对')
  group = parser.add_mutually_exclusive_group(required=True)
  group.add_argument('--check', action='store_true', help='逐能力发真实请求')
  group.add_argument('--snapshot', metavar='CAMERA', help='抓拍指定监控点')
  group.add_argument('--analyze', metavar='CAMERA', help='抓拍并按 --question 做视觉分析')
  group.add_argument('--recordings', metavar='CAMERA', help='查录像片段清单')
  group.add_argument('--clip', metavar='CAMERA', help='截取回放片段（支持逗号多路）')
  group.add_argument('--live-clip', metavar='CAMERA', help='实时录一段（支持逗号多路）')
  group.add_argument('--analyze-video', metavar='CAMERA', help='录片段并按 --question 做视频分析')
  group.add_argument('--mage-probe', metavar='MP4', help='本地 mp4 直连 Mage-VL')
  group.add_argument('--sync-topology', action='store_true', help='全量同步空间关系台账到 Mongo')
  group.add_argument('--topology-status', action='store_true', help='查看台账各园区各类型条数与同步时间')
  parser.add_argument('--instance', default='', help='园区/地点名（多实例必填）')
  parser.add_argument('--force', action='store_true', help='--sync-topology 绕过缩水保护强制覆盖')
  parser.add_argument('--question', default='', help='--analyze/--analyze-video/--mage-probe 的问题')
  parser.add_argument('--start', default='', help='起始时间（YYYY-MM-DD 或 ISO8601）')
  parser.add_argument('--end', default='', help='结束时间（YYYY-MM-DD 或 ISO8601）')
  parser.add_argument('--seconds', type=int, default=0, help='录/分析时长（秒）')
  parser.add_argument('--max-seconds', type=int, default=0, help='分析片段时长上限（秒）')
  args = parser.parse_args()

  if args.check:
    sys.exit(1 if asyncio.run(_check(args)) else 0)
  if args.sync_topology:
    sys.exit(1 if asyncio.run(_sync_topology(args)) else 0)
  if args.topology_status:
    sys.exit(asyncio.run(_topology_status(args)))
  if args.snapshot:
    sys.exit(asyncio.run(_snapshot(args)))
  if args.recordings:
    sys.exit(asyncio.run(_recordings(args)))
  if args.clip:
    sys.exit(asyncio.run(_clip(args)))
  if args.live_clip:
    sys.exit(asyncio.run(_live_clip(args)))
  if args.analyze_video:
    sys.exit(asyncio.run(_analyze_video(args)))
  if args.mage_probe:
    sys.exit(asyncio.run(_mage_probe(args)))
  sys.exit(asyncio.run(_analyze(args)))


if __name__ == '__main__':
  main()
