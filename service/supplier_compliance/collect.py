"""取数层：从综合管理平台拉供应商合规检查所需的全部原始数据。

只读，不写平台。工单列表按季度过滤在本层完成：归属看供应商到场开始时间
（列表接口自带 scheduledStartTime），不看创建时间——补录工单（服务后才建单）
按创建时间会漏检，跨月工单统一归开始月所在季度。接口不支持时间区间筛选，
带 startTime/endTime 会报 NPE，见 docs/problems/pen-ticket-api-migration.md。
"""
import asyncio
import logging

from service.query.mgmt import client as mgmt_client
from service.scheduled_task.incident_stats import rules as incident_rules
from service.supplier_compliance.period import in_period

logger = logging.getLogger(__name__)

_PAGE_SIZE = 50


def building_code(company_name: str, dept_name: str) -> str:
  """园区 + 楼宇 → 楼宇编码：廊坊+A1 → LFA1；园区未登记返回空串。

  与工单编号解析口径一致（RZKJ-LF-A1-… → LFA1），用于无工单楼宇的归属与筛选。
  """
  name = str(company_name or '').strip()
  dept = str(dept_name or '').strip()
  if not name or not dept:
    return ''
  _, code = incident_rules.park_of(name)
  return '' if code == name else f'{code}{dept}'


async def list_departments() -> list[dict]:
  """检查范围：复用文档更新的「园区 × 楼宇」清单（A1/A2/B1M1...）。

  dept_id 由 `doc_update.depts` 注册表解析（首次联网，之后读 Mongo 缓存）；
  未解析到 id 的楼宇跳过并记日志。`building` 是园区短码 + 楼宇名（LFA1），
  无工单楼宇也据此归属。
  """
  from service.doc_update import depts as doc_depts

  out: list[dict] = []
  for row in await doc_depts.resolve_departments():
    dept_id = str(row.get('dept_id') or '')
    if not dept_id:
      logger.warning('楼宇部门 id 未解析，跳过 %s/%s',
                     row.get('company_name'), row.get('dept_name'))
      continue
    company_name = str(row.get('company_name') or '')
    dept_name = str(row.get('dept_name') or '')
    out.append({
      'dept_id': dept_id,
      'dept_name': dept_name,
      'company_id': str(row.get('company_id') or ''),
      'company_name': company_name,
      'building': building_code(company_name, dept_name),
    })
  return out


def _dedupe_tickets(tickets: list[dict]) -> list[dict]:
  """同一工单号去重：驳回后重新提交会在平台留下多条记录，保留 createTime 最新的一条。

  否则会取到驳回（stage=-1）的旧记录，把已关单的工单误报成未关单。
  """
  out: dict[str, dict] = {}
  for t in tickets:
    no = str(t.get('ticketNo') or '')
    key = no or f'_no_{id(t)}'
    cur = out.get(key)
    if cur is None or int(t.get('createTime') or 0) >= int(cur.get('createTime') or 0):
      out[key] = t
  return list(out.values())


def _in_service_period(period: str, row: dict) -> bool:
  """工单是否归属该季度：按供应商到场开始时间判定。

  平台存在服务完成后补录的工单（如 10 月建单、7-9 月服务），按 createTime 会
  整批漏检。跨月工单（月底开始、次月结束）统一归开始月所在季度，不按结束时间
  拆到两个季度。列表接口自带 scheduledStartTime（到场开始），无需额外拉详情；
  缺失时退回 createTime。
  """
  start = row.get('scheduledStartTime')
  if not start:
    return in_period(period, row.get('createTime'))
  return in_period(period, start)


async def list_supplier_tickets(dept_id: str, period: str, company_id: str = '') -> list[dict]:
  """拉某楼宇本季度全部供应商服务工单。

  分页拉全后按到场开始/结束时间过滤（见 _in_service_period）；dc 传楼宇部门 id，
  跨园区时带 company_id。同一工单号只保留最新一条（驳回重提会留下多条记录）。
  """
  page = 1
  out: list[dict] = []
  while True:
    params = {'page': page, 'page_size': _PAGE_SIZE, 'dc': dept_id}
    if company_id:
      params['company_id'] = company_id
    res = await mgmt_client._query_supplier_ticket(params)
    rows = (res or {}).get('records') or []
    if not rows:
      break
    out.extend(r for r in rows if _in_service_period(period, r))
    if len(rows) < _PAGE_SIZE:
      break
    page += 1
  return _dedupe_tickets(out)


async def get_ticket_detail(ticket_id: str) -> dict:
  """单张供应商工单完整详情（含四类附件）。"""
  res = await mgmt_client._query_supplier_ticket_detail({'ticket_id': ticket_id})
  return res or {}


async def collect_department(dept: dict, period: str) -> dict:
  """拉一个楼宇检查所需的全部数据。详情并发拉取，限制并发避免打满平台。"""
  dept_id = str(dept.get('dept_id') or '')
  dept_name = str(dept.get('dept_name') or '')
  company_id = str(dept.get('company_id') or '')
  tickets = await list_supplier_tickets(dept_id, period, company_id)
  semaphore = asyncio.Semaphore(4)

  async def _detail(ticket: dict) -> dict:
    async with semaphore:
      try:
        return await get_ticket_detail(str(ticket.get('ticketId') or ''))
      except Exception as exc:  # 单张详情失败不拖垮整批，记录后按缺失处理
        logger.warning('供应商工单详情拉取失败 ticket=%s: %s', ticket.get('ticketNo'), exc)
        return {}

  details = await asyncio.gather(*(_detail(t) for t in tickets)) if tickets else []
  return {
    'dept_id': dept_id,
    'dept_name': dept_name,
    'company_id': company_id,
    'company_name': str(dept.get('company_name') or ''),
    'building': str(dept.get('building') or ''),
    'tickets': tickets,
    'details': details,
  }
