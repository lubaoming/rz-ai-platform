"""变更统计结果持久化（Mongo），避免历史日期每次重算。

`collect_events` 的 Redis 结果缓存只有 `CHANGE_NOTICE_PAGE_CACHE_SECONDS`（默认 120s）
且按数据水位换键，换日期就是换键 → 冷启动要重读库、调模型补字段、查负责人等级。
历史日期的数据不会再变，所以把「某天 + 某园区集合」算好的事件落一份快照：
水位（count/max_id）与版本号都对得上就直接复用。

时间字段一律走 `encode`/`decode` 的 `{'__dt__': iso}`：**不能存原生 BSON datetime**
——它读出是 naive UTC，会把北京时间显示早 8 小时。Mongo 不可用一律 fail-open。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from config.mongodb_conn import mongodb_manager

logger = logging.getLogger(__name__)

COLLECTION = 'change_notice_snapshots'
# 13 = 卡片正文改由 `user_dsl` 重建（`workflow._card_text`）：WS 入库的卡片 `text` 只是占位符
#      （`请升级至最新版本客户端，以查看内容`），真实正文（工单号/变更名称/等级/时间）只在
#      `user_dsl` 里。12 快照是按占位符解析出的空事件（整页只剩空栏）需失效重算，故换代。
#      重建后按卡片口径正常出数（12-08→96、12-09→94 条真实事件），不再借用纯文本报文。
# 12 = 卡片口径某日算出 0 事件时（卡片正文仍是占位符 `请升级至最新版本`）**回退旧口径**
#      （文本+卡片）显示此前的文本报文，避免整日空白（见 `workflow._compute`）。
#      12-08/12-09 在 11 下被存成空事件快照（n=0）且版本相符会被直接返回、兜底跑不到，
#      故换代让这两日失效重算；历史日（v4/v8）本就因版本不符每次访问重算，行为一致。
# 11 = 口径按**消息归属日**分流：2026-12-08 及以后只统计交互卡片，之前按旧口径（文本+卡片都算）。
#      上一版（10）把「只算卡片」放进了全局入口、历史日也被重算成 0 并覆盖了快照 → 历史整段消失；
#      11 让历史日按旧口径重生成回来、切换日起才算卡片，必须升版本以作废被覆盖成空的 10 快照。
# 10 = 2026-12-08 口径反转：**只统计交互卡片**（`msg_type='interactive'`）、手发纯文本报文停算、
#      排除「交接班助手」卡片、拉取回补不回写卡片（避免占位符覆盖 WS 完整正文），历史日重算一次。
# 9 = 消息**原地编辑**检测：快照水位加正文指纹 `fp`（count/max_id 不变而正文被改也要重算）。
#     旧快照无 fp 自然失效、各历史日重算一次。
# 8 = 惠州明文【变更开始/结束】<标题在括号外>纳入 + **只统计真人文本**（跳过运营监控中心
#     占位卡片，消除重复），历史日需重算一次。
# 6 = 2026-12-02 口径换代：纳入 `repair`（维修变更）与 `part`（`【A2分部】-变更结束通知`），
# 且机器人与人发的变更通知**都统计**（去除发送方过滤）。旧快照会把「已结束」算成「进行中」，
# 必须换代让历史日重算一次。
# 6 = 惠州 repair/part 与机器人卡片纳入统计（新快照口径）。
# 5 = 平湖「位置」楼宇别名按包含匹配（`Z楼M2模组冷冻站` → A2），旧快照 dc 为空需重算一次。
# 4 = 佛山/惠州纳入机器人交互卡片（`-变更通知-变更进展-` 标题 + 正文取自 raw）：
# 旧快照里这两园区缺卡片事件，必须换代让它重算一次。
# （3 = 负责人粘连再修：多姓名被 `.`/`+`/`&`/`~` 等连接符拼成一个 8 字假名；
#   2 = 2026-11-28 多姓名被大空格拼成一个的初修。）
SNAPSHOT_VERSION = 18
# 18 = 平湖 M3M4 / D2 分部数据中心识别：工单号段认 D2 / B1M3M4（B1M3M4 → M3M4）、
#      地点文本按边界取码（`平湖B1分部M3M4`→M3M4）、part/card 头部地点也参与 dc 兜底。
#      旧快照（17）这些记录 dc 为空/被截成 B1M3 → 推送图「未标注」，须失效重算。
# 17 = 「交接班助手」卡片排除修正：交接班判定改在 `_card_text` 重建正文之后、并补 raw 头部标题
#      与交接班运行情况字段兜底（另可按 `CHANGE_NOTICE_IGNORED_SENDER_IDS` 按机器人账号屏蔽）。
#      旧快照（16）把交接班卡片重建后的正文统计进去，须失效重算（历史日首次访问重算）。
# 16 = 新增「影响范围 / 变更设备 / 屏蔽设备」三列与卡片表格解析（`tag:'table'` 组件 /
#      markdown 表格）：旧快照里这三项恒空，口径变了须失效重算（历史日首次访问重算）。
# 15 = 「变更操作人」里的角色子标签（执行人/监督人/监护人/配合人/协助人）不再被当姓名：
# 15 = 「变更操作人」里的角色子标签（执行人/监督人/监护人/配合人/协助人）不再被当姓名：
#      报文写 `变更操作人：执行人：付明振、监督人：欧阳瑞宏` 时，执行人和监督人**都计入**
#      （用户口径 2026-12-09），但「执行人」「监督人」这两个 3 字词曾被当姓名混进列，出成
#      `执行人、付明振、监督人、欧阳瑞宏`。口径变了，历史日快照与 120s Redis 缓存须失效重算。
# 14 = 「变更操作人」取值改三档优先级（变更操作人 > 负责人性质 > 值班兜底，只取一档不合并）：
#      旧口径把变更操作人 + 相关负责人 + 现场联系人(值班)并进同一列，一张卡片出 4~6 人。
#      口径变了，历史日快照与 120s Redis 缓存（键含版本号）须失效重算，否则页面仍显示多人结果。
_OP_TIMEOUT = 3
_DT_TAG = '__dt__'


def encode(value):
  """datetime → `{'__dt__': iso}`（事件里的计划/实际时间要原样还原给 `build`）。"""
  if isinstance(value, datetime):
    return {_DT_TAG: value.isoformat()}
  if isinstance(value, dict):
    return {k: encode(v) for k, v in value.items()}
  if isinstance(value, (list, tuple)):
    return [encode(v) for v in value]
  return value


def decode(value):
  if isinstance(value, dict):
    if list(value.keys()) == [_DT_TAG]:
      try:
        return datetime.fromisoformat(value[_DT_TAG])
      except (TypeError, ValueError):
        return None
    return {k: decode(v) for k, v in value.items()}
  if isinstance(value, list):
    return [decode(v) for v in value]
  return value


def _key(day: str, parks_key: str) -> str:
  return f'{day}|{parks_key}'


async def get(day: str, parks_key: str) -> dict | None:
  """读快照：`{count, max_id, fp, events}`；版本不符/空/异常一律返回 None（fail-open）。"""
  try:
    doc = await asyncio.wait_for(
      mongodb_manager.db[COLLECTION].find_one({'_id': _key(day, parks_key)}),
      timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeNotice] 读结果快照失败 day=%s parks=%s: %s', day, parks_key, e)
    return None
  if not isinstance(doc, dict) or doc.get('version') != SNAPSHOT_VERSION:
    return None
  events = decode(doc.get('events'))
  if not isinstance(events, list):
    return None
  return {'count': doc.get('count'), 'max_id': doc.get('max_id'),
          'fp': doc.get('fp'), 'events': events}


async def save(day: str, parks_key: str, count: int | None, max_id: int | None,
               fp: str | None, events: list[dict]) -> None:
  """落快照（按 `(day, parks_key)` 覆盖）；任何异常只记日志，绝不影响出表。"""
  now = datetime.now(timezone.utc)
  try:
    await asyncio.wait_for(
      mongodb_manager.db[COLLECTION].update_one(
        {'_id': _key(day, parks_key)},
        {'$set': {
            'day': day, 'parks_key': parks_key, 'version': SNAPSHOT_VERSION,
            'count': count, 'max_id': max_id, 'fp': fp, 'events': encode(events),
            'updated_at': now,
          },
         '$setOnInsert': {'created_at': now}},
        upsert=True,
      ),
      timeout=_OP_TIMEOUT)
  except Exception as e:
    logger.warning('[ChangeNotice] 写结果快照失败 day=%s parks=%s: %s', day, parks_key, e)
