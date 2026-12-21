"""导出：一张 sheet 输出工单检查结果。"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

_TABLE1_HEADERS = ['楼宇', '工单编号', '问题描述', '附件']

_HEADER_FILL = PatternFill('solid', fgColor='D9E1F2')
_TITLE_FONT = Font(bold=True, size=12)


def building_labels(buildings: list[dict]) -> dict[str, str]:
  """楼宇编码 -> 展示名（公司 · 部门），与合规页其他模块口径一致。"""
  out: dict[str, str] = {}
  for row in buildings or []:
    code = str(row.get('building') or '')
    if not code:
      continue
    name = str(row.get('dept_name') or '') or code
    company = str(row.get('company_name') or '')
    out[code] = f'{company} · {name}' if company else name
  return out


def _building_text(issue: dict, labels: dict[str, str]) -> str:
  """楼宇列用汉字展示，取不到清单时退回问题自带的部门名，最后才用编码。"""
  code = str(issue.get('building') or '')
  return labels.get(code) or str(issue.get('dept_name') or '') or code


def _table1_row(issue: dict, labels: dict[str, str], backfill: bool) -> list:
  # 附件列只列文件名：下载地址要用查看人的平台身份实时换，Excel 里带不了身份，给了也点不开
  names = [str(f.get('name') or '') for f in issue.get('files') or [] if f.get('name')]
  row = [
    _building_text(issue, labels),
    issue.get('ticket_no') or '',
    issue.get('description') or '',
    '；'.join(names),
  ]
  if backfill:
    # 重跑上一季时，本轮才冒出来的问题来自补录工单，单独标出来方便只核对这些
    row.append('是' if issue.get('is_backfill') else '')
  return row


def build_workbook(period: str, table1: list[dict], labels: dict[str, str] | None = None) -> bytes:
  """生成检查结果 xlsx，返回字节流。labels 是楼宇编码到展示名的映射。

  本季度首轮检查没有补录，不加「补录」列；只有重跑上一季且真出现补录工单时才加。
  """
  labels = labels or {}
  backfill = any(issue.get('is_backfill') for issue in table1)
  headers = _TABLE1_HEADERS + (['补录'] if backfill else [])
  wb = Workbook()
  ws = wb.active
  ws.title = f'{period}合规性检查'

  ws.cell(row=1, column=1, value='供应商平台资料检查').font = _TITLE_FONT

  for idx, header in enumerate(headers, start=1):
    cell = ws.cell(row=2, column=idx, value=header)
    cell.fill = _HEADER_FILL
    cell.alignment = Alignment(horizontal='center', vertical='center')

  for row_idx, issue in enumerate(table1, start=3):
    for col_idx, value in enumerate(_table1_row(issue, labels, backfill), start=1):
      ws.cell(row=row_idx, column=col_idx, value=value)

  widths = [16, 34, 56, 36] + ([8] if backfill else [])
  for idx, width in enumerate(widths, start=1):
    ws.column_dimensions[get_column_letter(idx)].width = width

  buf = BytesIO()
  wb.save(buf)
  return buf.getvalue()
