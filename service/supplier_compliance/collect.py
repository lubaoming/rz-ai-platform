"""取数层：从综合管理平台拉供应商合规检查所需的全部原始数据。

只读，不写平台。工单按**供应商到场/服务开始时间**归季（列表字段 `scheduledStartTime`，
与详情的 `executionStartTime` 实测同值，就是平台上填的到场时间）：平台普遍先服务
后补录，按建单时间归季会让补录单落到不该在的季度。迟到的数据由下一季检查时自动
重跑上一季补上，重跑只把新出现的标为补录。
接口不认时间字段（实测传 startTime/endTime 报 Unrecognized field），列表按建单时间
倒序返回，靠翻页早停控制取数量，见 docs/problems/pen-ticket-api-migration.md。
"""
import asyncio
import logging

from service.query.mgmt import client as mgmt_client
from service.query.mgmt.http import MgmtError, company_registry, get_pen_company_kingdee_id
from service.scheduled_task.incident_stats import rules as incident_rules
from service.supplier_compliance.period import in_period, period_range_ms

logger = logging.getLogger(__name__)

_PAGE_SIZE = 50
# 早停余量：列表按建单时间倒序，整页建单时间都早于「季度起点 - 一个季度」时停止翻页。
# 留一个季度余量，避免误伤「提前建单、计划在目标季度服务」的单。
_EARLY_STOP_MS = 92 * 24 * 3600 * 1000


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


async def list_departments(names: list[str] | None = None,
                           companies: list[str] | None = None) -> list[dict]:
  """检查范围：复用文档更新的「园区 × 楼宇」清单（A1/A2/B1M1...）。

  `names`/`companies` 是可选筛选（部门名、公司 id），不传即清单全部楼宇；
  dept_id 由 `doc_update.depts` 注册表解析（首次联网，之后读 Mongo 缓存），
  未解析到的楼宇跳过并记日志。`building` 是园区短码 + 楼宇名（LFA1），
  无工单楼宇也据此归属。
  """
  from service.doc_update import depts as doc_depts

  out: list[dict] = []
  for row in await doc_depts.resolve_departments(names=names, companies=companies):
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


def _in_quarter(period: str, row: dict) -> bool:
  """工单是否归属该季度：按**供应商到场/服务开始时间**（列表的 scheduledStartTime）。

  先服务后补录的单（如 5 月的服务 7 月才建单）仍归 5 月所在季度，由下一季检查时
  重跑上一季补上，重跑只把新出现的标为补录，已核对过的不会再来一遍。
  该时间为空的单不归任何季度：这是平台数据缺失，不能拿建单时间替它编一个季度。
  """
  return in_period(period, row.get('scheduledStartTime'))


async def list_supplier_tickets(dept_id: str, period: str, company_id: str = '',
                                user_id: str | None = None) -> list[dict]:
  """拉某楼宇本季度全部供应商服务工单。

  分页拉取（每页 50），列表按建单时间倒序，翻到整页建单时间都早于季度起点一个季度
  以上就停，历史再长也只翻到目标季度为止。归季按供应商到场/服务开始时间过滤
  （见 _in_quarter）；dc 传楼宇部门 id，跨园区时带 company_id。同一工单号只保留
  最新一条（驳回重提会留下多条）。
  """
  page = 1
  out: list[dict] = []
  start_ms = period_range_ms(period)[0]
  while True:
    params = {'page': page, 'page_size': _PAGE_SIZE, 'dc': dept_id}
    if company_id:
      params['company_id'] = company_id
    res = await mgmt_client._query_supplier_ticket(params, user_id=user_id)
    rows = (res or {}).get('records') or []
    if not rows:
      break
    out.extend(r for r in rows if _in_quarter(period, r))
    if len(rows) < _PAGE_SIZE:
      break
    # 没有建单时间的记录不参与早停判断，避免把 0 当成「很久以前」提前停
    stamps = [int(r['createTime']) for r in rows if r.get('createTime')]
    if stamps and min(stamps) < start_ms - _EARLY_STOP_MS:
      break
    page += 1

  if not out and company_id:
    # 空结果要分清「真的没有单」和「账号没有这个园区的权限」：后者返回同样是空，
    # 报成「本季度无供应商服务单」会误导人。权限依据用平台的「账号可见公司清单」
    # （company_registry，与接口鉴权同源），不是一个默认公司：账号可能可见多个园区。
    target = await get_pen_company_kingdee_id(str(company_id), auth_user_id=user_id)
    if target:
      visible: set[str] = set()
      for comp in await company_registry(user_id):
        visible.add(str(comp.get('kingdee') or ''))
        visible.add(str(comp.get('companyId') or ''))
      visible.discard('')
      if visible and target not in visible:
        logger.warning('供应商工单查询为空且园区公司不在账号可见范围 dept=%s 园区公司=%s',
                       dept_id, target)
        raise MgmtError('无该园区权限')
  return _dedupe_tickets(out)


async def get_ticket_detail(ticket_id: str, user_id: str | None = None) -> dict:
  """单张供应商工单完整详情（含四类附件）；用户身份为空时用服务账号。"""
  res = await mgmt_client._query_supplier_ticket_detail({'ticket_id': ticket_id}, user_id=user_id)
  return res or {}


async def find_file_url(ticket_id: str, file_id: str, user_id: str | None = None) -> str:
  """按附件 id 取当前可用的下载地址（平台给的是 3 天过期的预签名地址，不能长期存）。

  用查看者身份拉一次详情再按附件 id 匹配；匹配不到返回空串（附件已换或已删）。
  """
  detail = await get_ticket_detail(ticket_id, user_id)
  content = (detail or {}).get('ticketContent') or {}
  # 附件按上传位分组存在 content 里（picture/pictureV2/V3/V4），逐组匹配文件 id
  for value in content.values():
    if not isinstance(value, list):
      continue
    for doc in value:
      if isinstance(doc, dict) and str(doc.get('fileId') or '') == file_id:
        return str(doc.get('url') or '')
  return ''


async def collect_department(dept: dict, period: str, user_id: str | None = None) -> dict:
  """拉一个楼宇检查所需的全部数据。详情并发拉取，限制并发避免打满平台。

  `user_id` 有值时按该用户的综合管理平台身份查询（数据权限按人生效），
  定时任务无用户，走服务账号。
  """
  dept_id = str(dept.get('dept_id') or '')
  dept_name = str(dept.get('dept_name') or '')
  company_id = str(dept.get('company_id') or '')
  tickets = await list_supplier_tickets(dept_id, period, company_id, user_id)
  semaphore = asyncio.Semaphore(4)

  async def _detail(ticket: dict) -> dict:
    async with semaphore:
      try:
        return await get_ticket_detail(str(ticket.get('ticketId') or ''), user_id)
      except Exception as exc:  # 单张详情失败不拖垮整批，但要标记出来，不能当成空详情
        logger.warning('供应商工单详情拉取失败 ticket=%s: %s', ticket.get('ticketNo'), exc)
        return {'_error': f'{type(exc).__name__}: {exc}'}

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
