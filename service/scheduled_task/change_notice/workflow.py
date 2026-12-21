"""日常运维：每日变更统计工作流（流式无 LLM）。

窗口＝**当天**（`Asia/Shanghai` 00:00 ~ 运行时刻，按消息 `create_time` 归属）。
定时预设 18:10 跑时即「当天截至 18:10」；当天更晚的消息次日那轮不再回头统计。
**只统计交互卡片**（`msg_type='interactive'`，2026-12-08 口径）：手发的纯文本报文不再进统计
（`_parse_rows` 只放行 interactive）。WS 实时入库的卡片 `text` 只是占位符
（`请升级至最新版本客户端，以查看内容`），真实正文（工单号/变更名称/等级/时间）只在
`raw.body.user_dsl` 里，故解析前先用 `_card_text` 由 `user_dsl` 重建正文。拉取回补**不回写交互
卡片**（`message.list` 对卡片只给占位符，会冲掉 WS 完整正文，见 `sync_window`）。另排除
「**交接班助手**」发的交接班卡片（非变更统计）。

落库与产物路径对齐事件统计表 / 不合规检查：`finish_run` 必写
status/artifact_urls/error/duration_ms；产物落 `{DATA_DIR}/{thread_id}/{dataset_id}/`，
**文件名纯 ASCII**。0 行**不算失败**：照出空表，摘要写「本日无变更记录」。
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config.redis_conn import redis_manager
from config.settings import settings
from core.sandbox.datasets import load_dataset_dir, save_dataset
from models.scheduled_task import RunStatus
from service.scheduled_task import repository as repo
from service.scheduled_task.change_notice import (
  build, config, extract, parse, people, store, xlsx,
)
from service.scheduled_task.change_notice import source as change_source
from service.scheduled_task.incident_stats import feishu, schema

logger = logging.getLogger(__name__)

_TZ = ZoneInfo('Asia/Shanghai')
# 卡片口径从 2026-12-08 00:00（北京时间）起生效；此前的历史日仍按**旧口径**（文本+卡片都算）
# 统计，口径切换不回头改写历史（见 `_parse_rows`）。
CARD_ONLY_FROM_S = int(datetime(2026, 12, 8, tzinfo=_TZ).timestamp())
_ARTIFACT_PREFIX = '/api/v1/chat/agent/artifacts/'

# 建表 DDL 进程内只跑一次（原先每次请求都执行 CREATE TABLE/INDEX，两个并发请求还会等锁）
_schema_ready = False

# 结果缓存与单飞（同一时刻 overview + records 两个请求只算一次）
_EVENTS_PREFIX = 'change:events:'
_LOCK_PREFIX = 'change:events:lock:'
# 锁 TTL 要盖住「冷算（最坏 ~95s）+ 等待窗口」，否则锁会中途过期、等待方再抢到锁又算一遍
_LOCK_TTL = 240
_WAIT_POLL = 0.5
# 等待方上限必须大于冷算最坏耗时（~95s），否则并发第二路等不到就绕过锁重算，冷算被打成两份
_WAIT_MAX = 180.0
_RELEASE_LUA = (
  "if redis.call('get', KEYS[1]) == ARGV[1] then"
  " return redis.call('del', KEYS[1]) else return 0 end"
)


def today_window(now: datetime | None = None) -> dict:
  """当天：[今日 00:00, 当前时刻)。"""
  current = (now or datetime.now(_TZ)).astimezone(_TZ)
  start = current.replace(hour=0, minute=0, second=0, microsecond=0)
  return {
    'start': start, 'end': current,
    'start_s': int(start.timestamp()), 'end_s': int(current.timestamp()),
    'key': start.strftime('%Y-%m-%d'), 'label': start.strftime('%Y-%m-%d'),
  }


def file_name(window: dict) -> str:
  return f"change_notice_{window['start'].strftime('%Y%m%d')}.xlsx"


def _human_only(rows: list[dict]) -> list[dict]:
  """已停用，保留备查：2026-12-08 起只统计交互卡片（回补按卡片类型过滤，见 `sync_window`），
  不再按发送方（`sender_id_type == 'app_id'`）过滤。"""
  return [r for r in rows if (r.get('sender_id_type') or '') != 'app_id']


# 佛山/惠州：早先只有这两园区的机器人卡片纳统计，`cli._diag` 仍用它做诊断标注（统计主链已按全园区）。
_CARD_PARKS = frozenset({'佛山', '惠州'})

# 「交接班助手」账号（按账号直接排除，与变更统计无关）：实际为各园区共用的 open_id 账号
# 发的「<园区> <分部> <日期> 白班/夜班值班人员」卡片（sender 为空、sender_id_type=open_id），
# 不是 app_id 机器人；生产实测这四个账号 100% 是交接班卡片。可用
# `CHANGE_NOTICE_IGNORED_SENDER_IDS`（逗号分隔）追加；另靠 `_is_handover_card` 头部「值班人员」/
# 内容标记兜底（惠州仅 1 条交互卡片交接班、来自个人账号，靠兜底拦，不拉黑个人账号）。
# 绝不能加入 `cli_c08abc1da138d00f`（日常运维通知机器人，真实变更卡片）。
_IGNORED_SENDER_IDS: frozenset[str] = frozenset({
  'ou_55d438ababb7d31eceddb0b45dc8ef22',  # 廊坊
  'ou_c873193d3c629b86e5be5d594527cd83',  # 平湖
  'ou_352d20c7c8c6bf97117433c0221ea8c4',  # 重庆
  'ou_25bcd9cbe50daf92e687066a80ef51e3',  # 佛山
})
# 交接班卡片特有的运行情况字段（命中 ≥2 个即判为交接班卡片；变更卡片不含这些字段）。
_HANDOVER_MARKERS = (
  '消防主机运行情况', '防火门监控运行情况', '应急照明及疏散指示运行情况',
  '消防电源监控运行情况', '动环监控系统运行情况', '五方对讲系统运行情况',
  '蓄冷罐液位', '蓄冷罐温度均值',
)


def _cell_text(cell) -> str:
  """表格单元格取文本（可能是裸字符串、`{text/content}` 对象或嵌套 dict）。"""
  if isinstance(cell, str):
    return cell.replace('\n', '；').strip()
  if isinstance(cell, dict):
    for key in ('content', 'text', 'display_name', 'name', 'title'):
      val = cell.get(key)
      if isinstance(val, str):
        return val.replace('\n', '；').strip()
      if isinstance(val, dict) and isinstance(val.get('content'), str):
        return val['content'].replace('\n', '；').strip()
  return ''


def _render_table(node: dict) -> str:
  """卡片表格组件（`tag:'table'` / `columns`+`rows`）→ markdown 表格文本。

  表头取 `columns[].display_name`（缺则 name/title），数据行在 `rows[].cells`（也兼容裸数组）。
  表头 + 分隔行 + 各行用标准 `| a | b |` 形态，交给 `parse._extract_fields` 按表格行归一化。
  """
  cols = node.get('columns') or []
  rows = node.get('rows') or []
  if not isinstance(cols, list) or not isinstance(rows, list):
    return ''
  header = [_cell_text(col.get('display_name') or col.get('name') or col.get('title'))
            if isinstance(col, dict) else _cell_text(col) for col in cols]
  body: list[list[str]] = []
  for row in rows:
    cells = row.get('cells') if isinstance(row, dict) else row
    if not isinstance(cells, (list, tuple)):
      cells = []
    body.append([_cell_text(cell) for cell in cells])
  lines: list[str] = []
  if header:
    lines.append('| ' + ' | '.join(header) + ' |')
    lines.append('|' + '|'.join('---' for _ in header) + '|')
  for cells in body:
    lines.append('| ' + ' | '.join(cells) + ' |')
  return '\n'.join(lines)


def _collect_texts(node, out: list[str]) -> None:
  """递归收集任意层级下的文本（顺序保真，去重交给调用方）。

  覆盖三种节点：`text`/`title` 的 dict 值（`{'content': '…'}`）、任意 dict 的字符串
  `content`（`{"tag":"markdown","content":"…"}` / `plain_text`）、卡片表格组件
  （`tag=='table'` 或带 `columns`+`rows`）→ 渲染成 markdown 表格行。
  """
  if isinstance(node, dict):
    if node.get('tag') == 'table' or ('columns' in node and 'rows' in node):
      rendered = _render_table(node)
      if rendered.strip():
        out.append(rendered)
      return
    for key, val in node.items():
      if (key in ('text', 'title') and isinstance(val, dict)
          and isinstance(val.get('content'), str)):
        if val['content'].strip():
          out.append(val['content'])
      elif key == 'content' and isinstance(val, str):
        if val.strip():
          out.append(val)
      elif isinstance(val, (dict, list)):
        _collect_texts(val, out)
  elif isinstance(node, list):
    for item in node:
      _collect_texts(item, out)


def _card_text(raw: dict) -> str:
  """交互卡片 → `卡片头\\n正文`（按 `user_dsl` 递归收集各文本块）；取不到返回 ''。

  **WS 实时入库的 `text` 只是占位符**（`请升级至最新版本客户端，以查看内容`），真实正文只在
  `user_dsl` 里，故交互卡片统计前必须走本函数重建。存储形态
  `raw = {"body": "<JSON字符串>", "msg_type": "interactive"}`，`body = {"title", "elements",
  "user_dsl"}`，`user_dsl` 再一层 JSON：卡片头 `header.title.content`（如
  `【A12分部】-变更开始通知`）+ 正文 `body.elements[*]`：整块 `text.content` / `markdown.content`
  文本或表格组件（`tag:'table'` 的 `columns`+`rows`，渲染成 markdown 表格行，
  还原「变更设备 / 屏蔽设备 / 影响范围」等表）。
  body/user_dsl 字段既可能是 str 也可能是 dict，两种都兼容；任何异常一律返回 ''，绝不送半截
  文本进解析。
  """
  try:
    body = raw.get('body') if isinstance(raw, dict) else None
    if isinstance(body, str):
      body = json.loads(body)
    if not isinstance(body, dict):
      return ''
    dsl = body.get('user_dsl')
    if isinstance(dsl, str):
      dsl = json.loads(dsl)
    if not isinstance(dsl, dict):
      return ''
    out: list[str] = []
    header = ((dsl.get('header') or {}).get('title') or {}).get('content')
    if isinstance(header, str) and header.strip():
      out.append(header)
    _collect_texts(dsl.get('body') or {}, out)
    seen: set[str] = set()
    uniq: list[str] = []
    for item in out:
      if item not in seen:
        seen.add(item)
        uniq.append(item)
    return '\n'.join(uniq)
  except Exception:
    return ''


async def sync_window(start_s: int, end_s: int, parks: list[str] | None = None) -> dict:
  """按 `CHANGE_NOTICE_FEISHU_PARK_CHATS` 回补窗口内群消息（只入库，不做告警匹配）。

  **交互卡片不走回补**：`message.list` 对 `msg_type='interactive'` 只给占位符
  （`请升级至最新版本客户端`），而 `_UPSERT_SQL` 冲突即 `text = EXCLUDED.text`
  无条件覆盖 → 会把 WS 已写入的完整卡片正文冲成占位符、统计随即塌缩。卡片只靠 WS 实时入库，
  这里把 interactive 行滤掉再存；纯文本报文照旧回补。
  """
  mapping = config.park_chat_map(parks)
  # 实时入库关闭时表可能还没建（三条入口都经这里兜底）；建表进程内只跑一次
  await asyncio.to_thread(_ensure_schema)
  saved = recalled_n = 0
  failed: list[str] = []
  for park, chat_id in mapping.items():
    try:
      rows, recalled = await feishu.fetch_messages(chat_id, start_s, end_s)
      for message_id in recalled:
        change_source.delete_report(chat_id, message_id)
      recalled_n += len(recalled)
      # 滤掉交互卡片，避免拉取侧占位符覆盖 WS 完整正文（卡片只靠 WS 实时入库）
      rows = [r for r in rows
              if not (isinstance(r.get('raw'), dict)
                      and r['raw'].get('msg_type') == 'interactive')]
      saved += change_source.save_reports(rows)
    except Exception as e:  # 单群失败不拖垮其余园区
      logger.warning('[ChangeNotice] 同步群消息失败 park=%s chat=%s: %s', park, chat_id, e)
      failed.append(park)
  return {'saved': saved, 'recalled': recalled_n, 'failed': failed}


async def resync_recent(hours: int | None = None) -> dict:
  """操作前主动刷新：把最近 N 小时（默认 `CHANGE_NOTICE_RESYNC_HOURS`=6）的群消息按
  **当前正文**重拉入库（`_UPSERT_SQL` 冲突即更新 text）。

  飞书消息可被**原地编辑**（改日期等），我们只在 WS 发送时刻入库过一次；编辑后库里还是
  旧正文，提醒/统计都会按旧文本判。只在「真要发提醒 / 真出表」时调用即可——变更群量本就低，
  6h 窗口通常个位数到几十条，1~2 页 `message.list`，不构成持续压力。返回同 `sync_window`。
  """
  span = int(hours if hours is not None
             else (getattr(settings, 'CHANGE_NOTICE_RESYNC_HOURS', 6) or 6))
  now = datetime.now(_TZ)
  end_s = int(now.timestamp())
  start_s = int((now - timedelta(hours=max(1, span))).timestamp())
  return await sync_window(start_s, end_s)


def _ensure_schema() -> None:
  global _schema_ready
  if _schema_ready:
    return
  schema.ensure_change_schema(settings.DCIM_PG_DSN)
  _schema_ready = True


def _day_of(start_s: int) -> str:
  return datetime.fromtimestamp(start_s, _TZ).strftime('%Y-%m-%d')


def _parks_key(parks: list[str] | None) -> str:
  names = sorted({p for p in (parks or []) if p})
  return '|'.join(names) if names else 'all'


def _events_key(day: str, parks: list[str] | None, count: int, max_id: int,
                fp: str = '') -> str:
  """缓存键带数据水位、正文指纹与快照版本：新消息入库 / 撤回删行 / 解析口径换代 /
  **消息被原地编辑**（count/max_id 不变、正文变 → fp 变）都会让键变化 → 下次必重算。"""
  return (f'{_EVENTS_PREFIX}{day}:{_parks_key(parks)}:'
          f'{store.SNAPSHOT_VERSION}:{count}:{max_id}:{fp}')


def _cache_ttl() -> int:
  return int(getattr(settings, 'CHANGE_NOTICE_PAGE_CACHE_SECONDS', 0) or 0)


def _cache_get(key: str) -> list[dict] | None:
  if not key or _cache_ttl() <= 0:
    return None
  try:
    raw = redis_manager.client.get(redis_manager.key(key))
  except Exception as e:
    logger.warning('[ChangeNotice] 读结果缓存失败: %s', e)
    return None
  if not raw:
    return None
  try:
    return store.decode(json.loads(raw))
  except (TypeError, ValueError):
    return None


def _cache_put(key: str, events: list[dict]) -> None:
  ttl = _cache_ttl()
  if not key or ttl <= 0:
    return
  try:
    redis_manager.client.set(
      redis_manager.key(key),
      json.dumps(store.encode(events), ensure_ascii=False), ex=ttl)
  except Exception as e:
    logger.warning('[ChangeNotice] 写结果缓存失败: %s', e)


def _lock_acquire(key: str) -> str | None:
  """抢单飞锁：`None` = Redis 不可用（调用方直接算）；`''` = 别人在算（等缓存）。"""
  token = uuid.uuid4().hex
  try:
    ok = redis_manager.client.set(
      redis_manager.key(_LOCK_PREFIX + key), token, nx=True, ex=_LOCK_TTL)
  except Exception as e:
    logger.warning('[ChangeNotice] 抢计算锁失败（直接计算）: %s', e)
    return None
  return token if ok else ''


def _lock_release(key: str, token: str) -> None:
  try:
    redis_manager.client.eval(
      _RELEASE_LUA, 1, redis_manager.key(_LOCK_PREFIX + key), token)
  except Exception as e:
    logger.warning('[ChangeNotice] 释放计算锁失败: %s', e)


async def _wait_cache(key: str) -> list[dict] | None:
  """等别的请求算完并写缓存（最多 `_WAIT_MAX` 秒，等不到就自己算）。"""
  deadline = time.monotonic() + _WAIT_MAX
  while True:
    events = _cache_get(key)
    if events is not None:
      return events
    if time.monotonic() >= deadline:
      return None
    await asyncio.sleep(_WAIT_POLL)


# ── stale-while-revalidate：后台重算（页面先拿旧快照，重算不占请求路径）──
# 强引用防止任务被 GC；同一 day|parks_key 同时只允许一个后台重算。
_BG_TASKS: set[asyncio.Task] = set()
_BG_RUNNING: set[str] = set()


def _schedule_refresh(day: str, parks_key: str, start_s: int, end_s: int,
                      parks: list[str] | None, chat_ids: list[str]) -> None:
  """排一个后台重算（已有同 key 任务在跑则跳过，不建协程以免未 await 警告）。"""
  marker = f'{day}|{parks_key}'
  if marker in _BG_RUNNING:
    return
  _BG_RUNNING.add(marker)
  task = asyncio.create_task(
    _background_refresh(marker, day, parks_key, start_s, end_s, parks, chat_ids))
  _BG_TASKS.add(task)

  def _done(_t):
    _BG_TASKS.discard(_t)
    _BG_RUNNING.discard(marker)

  task.add_done_callback(_done)


async def _background_refresh(marker: str, day: str, parks_key: str,
                              start_s: int, end_s: int,
                              parks: list[str] | None,
                              chat_ids: list[str]) -> None:
  """后台重算并落缓存/快照。抢不到锁（别人在算 / Redis 不可用）直接放弃；全程只记日志。"""
  try:
    # 重取一次水位：后台算的这段时间可能又进了新消息，按最新水位落库才对得上
    count, max_id, fp = await asyncio.to_thread(
      change_source.message_stats, start_s, end_s, chat_ids)
    key = _events_key(day, parks, count, max_id, fp)
  except Exception as e:
    logger.warning('[ChangeNotice] 后台重算取水位失败 day=%s: %s', day, e)
    return
  if not key:
    return
  token = _lock_acquire(key)
  if not token:  # '' = 别人在算 / None = Redis 不可用，均放弃（下次请求会再触发）
    return
  try:
    events = await _compute(start_s, end_s, parks)
    _cache_put(key, events)
    await store.save(day, parks_key, count, max_id, fp, events)
    logger.info('[ChangeNotice] 后台重算完成 day=%s count=%s rows=%s',
                day, count, len(events))
  except Exception:
    logger.exception('[ChangeNotice] 后台重算失败 day=%s', day)
  finally:
    _lock_release(key, token)


def _ignored_sender_ids() -> set[str]:
  ids = set(_IGNORED_SENDER_IDS)
  ids |= config.ignored_sender_ids()
  return ids


def _raw_header_titles(raw) -> list[str]:
  """卡片 raw 里的标题字段（`body.title` / `user_dsl.header.title.content`）。"""
  out: list[str] = []
  try:
    body = raw.get('body') if isinstance(raw, dict) else None
    if isinstance(body, str):
      body = json.loads(body)
    if not isinstance(body, dict):
      return out
    title = body.get('title')
    if isinstance(title, str) and title.strip():
      out.append(title)
    dsl = body.get('user_dsl')
    if isinstance(dsl, str):
      dsl = json.loads(dsl)
    if isinstance(dsl, dict):
      header = ((dsl.get('header') or {}).get('title') or {}).get('content')
      if isinstance(header, str) and header.strip():
        out.append(header)
  except Exception:
    return out
  return out


def _is_handover_card(row: dict, text: str, raw: dict | None = None) -> bool:
  """「交接班助手」发的交接班卡片（非变更统计）。

  必须在 `_card_text` 重建正文**之后**调用：WS 机器人卡片的 `sender` 姓名常为空、`text`
  只是占位符，重建后的头部/正文才是真实内容。判据：发件人姓名/库内 `title`、raw 头部标题
  （`body.title` / `user_dsl.header.title.content`）含「交接班」或「值班人员」（交接班卡片
  真实标题是 `…夜班值班人员`，不含「交接班」三字；真实变更卡片头恒为 `【地点】-变更…`，
  且正文里的「值班人员」字样只在正文、不在标题）、正文首行含「交接班」，或命中交接班特有
  的运行情况字段（`_HANDOVER_MARKERS` ≥2 个）。
  """
  if '交接班助手' in (row.get('sender') or ''):
    return True
  if '交接班' in (row.get('title') or '') or '值班人员' in (row.get('title') or ''):
    return True
  if any(('交接班' in h or '值班人员' in h) for h in _raw_header_titles(raw or {})):
    return True
  if '交接班' in text.split('\n', 1)[0]:
    return True
  return sum(1 for m in _HANDOVER_MARKERS if m in text) >= 2


def _is_empty_event(event: dict) -> bool:
  """只剩头/占位符的空卡片：工单号、标题、计划与实际起止全空 → 无身份，丢弃。

  典型是历史 `message.list` 占位符残留（`【A2分部】-变更结束通知\\n请升级至最新版本客户端`）：
  `part` 头部能取到 `dc` 且状态为已完成，但无单号/标题/时间，若留下即成幽灵行。
  `dc` 不计入身份判据（每个 `part`/`card` 头部都自带地点，单凭它区分不出真事件）。
  """
  return not any((
    event.get('ticket_no'), event.get('title'),
    event.get('planned_start'), event.get('planned_end'),
    event.get('actual_start'), event.get('actual_end'),
  ))


def parse_message_rows(rows: list[dict],
                       chat_to_park: dict[str, str]) -> list[dict]:
  """逐行确定性解析（同步；不调模型、不配对）。口径按**每条消息的归属日**分流。

  - **2026-12-08 及以后**（`create_time >= CARD_ONLY_FROM_S`）：**只统计交互卡片**
    （`msg_type='interactive'`）——手发的纯文本报文（`lf`/`bracket`/`plain`/`repair`/`part`
    等）不再进统计（用户：卡片字段更全，各群现在发的就是卡片）。WS 入库的卡片 `text` 只是
    占位符，解析前先用 `_card_text` 由 `user_dsl` 重建真实正文。两类卡片跳过：① **交接班
    助手**交接班卡片；② 只剩头/占位符的空卡片（见 `_is_empty_event`）。
  - **2026-12-08 之前**（历史日）：仍按**旧口径**——**文本+卡片都解析**，不加 msg_type/交接班/
    空事件过滤，只要 `parse_message` 能解析出事件就保留。口径切换**不回头改写历史**（否则历史
    那些纯文本报文会被滤掉整段变 0）。
  """
  parsed: list[dict] = []
  ignored_ids = _ignored_sender_ids()
  for row in rows:
    park = chat_to_park.get(row.get('chat_id') or '', '')
    text = row.get('text') or ''
    if not text:
      continue
    card_only = (row.get('create_time') or 0) >= CARD_ONLY_FROM_S
    if card_only:
      raw = row.get('raw') or {}
      # 只统计交互卡片；纯文本报文（text/post）不再纳入
      if not (isinstance(raw, dict) and raw.get('msg_type') == 'interactive'):
        continue
      # 「交接班助手」机器人账号直接排除（与变更统计无关，不解析）
      if (row.get('sender_id') or '').strip() in ignored_ids:
        continue
      # 卡片正文重建：WS 入库的 `text` 只是占位符（请升级至最新版本），真实正文在 user_dsl。
      # 必须在交接班判定**之前**重建，否则判的是占位符文本、重建后的正文绕过交接班闸。
      text = _card_text(raw) or text
      if _is_handover_card(row, text, raw):
        continue
    # 姓名未反查到时留空（别把 open_id 当名字），展示层写「未知发送者」
    event = parse.parse_message(
      text, row.get('create_time') or 0, park=park,
      sender=(row.get('sender') or ''))
    if not event:
      continue
    # 卡片口径剔除只剩头/占位符的空卡片；历史日（非 card_only）不加此过滤，否则纯文本报
    # 文会被整段滤掉变 0。
    if card_only and _is_empty_event(event):
      continue
    event['sender_id'] = (row.get('sender_id') or '').strip()
    event['sender_id_type'] = (row.get('sender_id_type') or '').strip()
    # 跨「原地编辑」稳定的来源消息 id：飞书编辑只改正文、不改 message_id，
    # 提醒对账靠它把旧记录认回当前事件（`build._merge` 聚合成 source_message_ids）。
    event['message_id'] = (row.get('message_id') or '').strip()
    parsed.append(event)
  return parsed


def _parse_rows(start_s: int, end_s: int,
                parks: list[str] | None = None) -> list[dict]:
  """读库（时间窗）→ `parse_message_rows` 逐行解析。"""
  mapping = config.park_chat_map(parks)
  if not mapping:
    raise RuntimeError('未配置 CHANGE_NOTICE_FEISHU_PARK_CHATS')
  _ensure_schema()
  chat_to_park = {chat_id: park for park, chat_id in mapping.items()}
  messages = change_source.load_messages(start_s, end_s, chat_ids=list(chat_to_park))
  return parse_message_rows(messages, chat_to_park)


async def _compute(start_s: int, end_s: int,
                   parks: list[str] | None = None) -> list[dict]:
  parsed = await asyncio.to_thread(_parse_rows, start_s, end_s, parks)
  await extract.enrich(parsed)
  events = build.build_events(parsed)
  await people.attach_levels(events)
  return events


async def collect_events(start_s: int, end_s: int,
                         parks: list[str] | None = None, *,
                         allow_stale: bool = False,
                         meta: dict | None = None) -> list[dict]:
  """读库解析 →（确定性取不到时）模型补字段 → 配对去重。

  页面/对话/定时/CLI 共用这一个口径：模型兜底只在 `parse` 记下未识别的
  语义标签时触发，且只填空白字段。负责人职级在**配对去重之后**补（`contact`
  已合并成最终值），内部 fail-open，查不到只留空。

  结果按**数据水位缓存 + Mongo 快照**：Redis 缓存只在 `CHANGE_NOTICE_PAGE_CACHE_SECONDS`
  内有效；跨过它（或换日期）后先读 Mongo 快照——同一天、同园区集合、同 count/max_id
  且版本一致就直接复用（历史日期的数据不再变，因此第二次起秒开）。水位变了才重算。
  页面 overview 与 records 并发发出时由单飞锁保证只算一次，另一个等结果。
  Redis / Mongo 不可用一律照常计算。

  `allow_stale=True`（页面用）：Mongo 有快照但水位（count/max_id）已变时，**先返回
  旧快照**并排一个后台重算，把慢路径移出请求；`meta['stale']` 标是否旧值（页面据此
  轮询、重算完再刷新）。默认 `False`（定时任务 / 导出 / cli）：水位变了就同步重算，
  保证拿到最新。
  """
  def _mark(stale: bool) -> None:
    if meta is not None:
      meta['stale'] = stale

  mapping = config.park_chat_map(parks)
  if not mapping:
    raise RuntimeError('未配置 CHANGE_NOTICE_FEISHU_PARK_CHATS')
  chat_ids = list(mapping.values())

  day = _day_of(start_s)
  parks_key = _parks_key(parks)

  key = ''
  count = max_id = None
  fp = ''
  try:
    count, max_id, fp = await asyncio.to_thread(
      change_source.message_stats, start_s, end_s, chat_ids)
    key = _events_key(day, parks, count, max_id, fp)
  except Exception as e:
    logger.warning('[ChangeNotice] 取数据水位失败（本次不缓存）: %s', e)

  if not key:
    _mark(False)
    return await _compute(start_s, end_s, parks)

  async def compute_persist() -> list[dict]:
    """算一次并写回 Redis + Mongo（任一路失败都不影响返回）。"""
    events = await _compute(start_s, end_s, parks)
    _cache_put(key, events)
    await store.save(day, parks_key, count, max_id, fp, events)
    return events

  cached = _cache_get(key)
  if cached is not None:
    _mark(False)
    return cached

  stored = await store.get(day, parks_key)
  if stored is not None:
    if (stored.get('count') == count and stored.get('max_id') == max_id
        and stored.get('fp') == fp):
      _cache_put(key, stored['events'])
      _mark(False)
      return stored['events']
    if allow_stale:
      # 水位变了：先给旧快照，后台按最新水位重算（重算完再打开 / 轮询即最新）
      _mark(True)
      _schedule_refresh(day, parks_key, start_s, end_s, parks, chat_ids)
      return stored['events']

  token = _lock_acquire(key)
  if token:
    try:
      events = await compute_persist()
    finally:
      _lock_release(key, token)
    _mark(False)
    return events
  if token is None:
    events = await compute_persist()
    _mark(False)
    return events
  # 另一个请求正在算：等它的结果，等不到再自己算一次（fail-open）
  cached = await _wait_cache(key)
  if cached is not None:
    _mark(False)
    return cached
  events = await compute_persist()
  _mark(False)
  return events


def summary_text(window: dict, rows: list[dict], groups: list[dict],
                 name: str, thread_id: str, dataset_id: str) -> str:
  url = f'{_ARTIFACT_PREFIX}{thread_id}/{dataset_id}/{name}'
  lines = [f'《每日变更统计》{window["label"]}。']
  if rows:
    counts = ' · '.join(f"{g['park']} {g['total']}" for g in groups)
    lines.append(f'- 共 {len(rows)} 条：{counts}')
  else:
    lines.append('- 本日无变更记录。')
  lines.append(f'完整表格见 xlsx 产物：<file url="{url}" name="{name}"/>')
  return '\n'.join(lines)


async def _notify_outcome(task, run, status, final_text: str, error: str) -> None:
  recipients = [task.created_by]
  batch_key = ''
  if status == RunStatus.FAILED and task.created_by == repo.SYSTEM_USER_ID:
    recipients = await repo.alert_user_ids() or [task.created_by]
    batch_key = repo.alert_batch_key()

  if batch_key:
    title = '每日变更统计执行失败'
    body = f'「{task.name}」{(final_text or error).strip()[:120]}'
  else:
    title = (f"定时任务「{task.name}」执行"
             f"{'成功' if status == RunStatus.SUCCESS else '失败'}")
    body = (final_text or error).strip()[:80]

  for user_id in recipients:
    await repo.create_notification(
      user_id=user_id, task_id=task.task_id, task_name=task.name, run_id=run.run_id,
      status=status.value, title=title, body=body, batch_key=batch_key,
    )


async def run_change_notice_task(task) -> None:
  """跑一期每日变更统计。**不抛异常**（全部落库），成败由运行记录与通知体现。"""
  run_id = uuid.uuid4().hex
  thread_id = f'rz-agent-sched-{task.task_id}-{run_id}'
  window = today_window()
  run = await repo.create_run(task.task_id, run_id=run_id, thread_id=thread_id,
                              preset_key=task.template_id, period_key=window['key'],
                              period_label=window['label'])
  start_ts = time.time()
  error, final_text, artifacts = '', '', []
  counts: dict[str, int] | None = None

  try:
    # 出表前主动刷新最近群消息（飞书可原地编辑，避免按旧正文出表）。失败只告警、照常出表。
    try:
      await resync_recent()
    except Exception as e:
      logger.warning('每日变更统计出表前刷新失败（继续出表）: %s', e)
    events = await collect_events(window['start_s'], window['end_s'])
    rows = build.to_rows(events)
    groups = build.overview(events)
    params = {
      'period': window['key'],
      'start': window['start'].isoformat(),
      'end': window['end'].isoformat(),
    }
    info = save_dataset(thread_id, 'change_notice', params, rows,
                        dataset_name='change_notice')
    dataset_id = info['dataset_id']
    ds_dir = load_dataset_dir(thread_id, dataset_id)
    name = file_name(window)
    xlsx.write_workbook(ds_dir / name, rows, groups,
                        title='变更统计明细', period=window['label'])

    artifacts = [f'{_ARTIFACT_PREFIX}{thread_id}/{dataset_id}/{name}']
    final_text = summary_text(window, rows, groups, name, thread_id, dataset_id)
    counts = {g['park']: g['total'] for g in groups}
  except Exception as e:
    logger.exception('每日变更统计工作流失败 task_id=%s', task.task_id)
    error = f'{type(e).__name__}: {str(e)[:400]}'

  duration_ms = int((time.time() - start_ts) * 1000)
  status = RunStatus.FAILED if error else RunStatus.SUCCESS
  await repo.finish_run(run.run_id, status=status, final_reply=final_text,
                        artifact_urls=artifacts, error=error, duration_ms=duration_ms,
                        thread_id=thread_id, check_counts=counts)
  await _notify_outcome(task, run, status, final_text, error)
  logger.info('每日变更统计工作流完成 task_id=%s period=%s status=%s duration_ms=%s',
              task.task_id, window['key'], status.value, duration_ms)
