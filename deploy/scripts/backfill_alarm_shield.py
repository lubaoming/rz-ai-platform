#!/usr/bin/env python3
"""把告警 payload 里已有的 `shieldAlarm` 回填到 `dcim_alarms.shield_alarm` 列（默认 dry-run）。

背景：对方 Kafka 告警报文早就带了 `shieldAlarm`（true/false），但生产 `rz-dcim-ingest`
长期跑旧代码、没解析这个键，列一直是 NULL（列本身是早先手工建的）。ingest 更新后新告警
会自动落列，历史行用本脚本回填。

口径：
  - 只处理 `payload` 里明确是 `'true'` / `'false'` 的行（缺键/其它值保持 NULL）。
  - 只更新 `shield_alarm IS NULL` 的行（已落列的增量不动）。
  - 不改 `payload`、不改其它列；`dcim_alarms_history` 只有 payload JSONB，无需处理。

用法（在 ingest / backend 容器里跑，PG 凭据在容器环境里）：

    docker cp deploy/scripts/backfill_alarm_shield.py rz-dcim-ingest:/tmp/
    docker exec -w /app rz-dcim-ingest python /tmp/backfill_alarm_shield.py         # dry-run
    docker exec -w /app rz-dcim-ingest python /tmp/backfill_alarm_shield.py --yes   # 真回填

退出码：0 正常（dry-run 也返回 0）；1 DSN 缺失。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 既支持「仓库内直接跑」，也支持 docker cp 到 /tmp 后用 `-w /app` 跑。
for _root in (Path.cwd(), Path(__file__).resolve().parent.parent.parent):
  if (_root / 'service').is_dir() and str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

import psycopg  # noqa: E402

from config.settings import settings  # noqa: E402

_BATCH = 50000
_WHERE = (
  "shield_alarm IS NULL AND payload->>'shieldAlarm' IN ('true', 'false')"
)
_COUNT_SQL = (
  'SELECT count(*) FILTER (WHERE shield_alarm IS NULL),'
  '       count(*) FILTER (WHERE shield_alarm IS TRUE),'
  '       count(*) FILTER (WHERE shield_alarm IS FALSE)'
  '  FROM dcim_alarms'
)
_PENDING_SQL = f'SELECT count(*) FROM dcim_alarms WHERE {_WHERE}'
_UPDATE_SQL = (
  'UPDATE dcim_alarms'
  "   SET shield_alarm = (payload->>'shieldAlarm')::boolean"
  f' WHERE ctid IN (SELECT ctid FROM dcim_alarms WHERE {_WHERE} LIMIT %s)'
)


def main() -> int:
  ap = argparse.ArgumentParser(description='回填 dcim_alarms.shield_alarm（默认 dry-run）')
  ap.add_argument('--yes', action='store_true', help='真正执行 UPDATE（默认只统计）')
  args = ap.parse_args()

  if not settings.DCIM_PG_DSN:
    print('! DCIM_PG_DSN 未配置')
    return 1

  with psycopg.connect(settings.DCIM_PG_DSN) as conn:
    with conn.cursor() as cur:
      cur.execute(_COUNT_SQL)
      nulls, shielded, unshielded = cur.fetchone()
      cur.execute(_PENDING_SQL)
      pending = int(cur.fetchone()[0])
    print(f"shield_alarm 回填（{'APPLY' if args.yes else 'DRY-RUN'}）："
          f"当前 NULL {nulls} 行 / TRUE {shielded} 行 / FALSE {unshielded} 行")
    print(f'payload 里带明确 true/false 且列仍 NULL、待回填：{pending} 行')
    if pending == 0:
      print('\n没有需要回填的行。')
      return 0
    if not args.yes:
      conn.rollback()
      print('\nDRY-RUN：未改动任何数据。确认无误后加 --yes 执行。')
      return 0

    updated = 0
    with conn.cursor() as cur:
      while True:
        cur.execute(_UPDATE_SQL, (_BATCH,))
        n = cur.rowcount
        if not n:
          break
        updated += n
        conn.commit()
        print(f'  已回填：本批 {n}，累计 {updated}')
    print(f'\n完成：回填 {updated} 行。')
  return 0


if __name__ == '__main__':
  sys.exit(main())
