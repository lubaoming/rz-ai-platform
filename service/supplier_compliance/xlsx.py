"""导出：一张 sheet 输出工单检查结果。"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

_TABLE1_HEADERS = ['楼宇', '工单编号', '是否关单', '问题描述', '问题是否属实', '楼内反馈']

_HEADER_FILL = PatternFill('solid', fgColor='D9E1F2')
_TITLE_FONT = Font(bold=True, size=12)


def _closed_text(value) -> str:
  if value is True:
    return '是'
  if value is False:
    return '否'
  return ''


def _table1_row(issue: dict) -> list:
  return [
    issue.get('building') or '',
    issue.get('ticket_no') or '',
    _closed_text(issue.get('closed')),
    issue.get('description') or '',
    issue.get('confirmed') or '',
    issue.get('feedback') or '',
  ]


def build_workbook(period: str, table1: list[dict]) -> bytes:
  """生成检查结果 xlsx，返回字节流。"""
  wb = Workbook()
  ws = wb.active
  ws.title = f'{period}合规性检查'

  ws.cell(row=1, column=1, value='供应商服务管理工单').font = _TITLE_FONT

  for idx, header in enumerate(_TABLE1_HEADERS, start=1):
    cell = ws.cell(row=2, column=idx, value=header)
    cell.fill = _HEADER_FILL
    cell.alignment = Alignment(horizontal='center', vertical='center')

  for row_idx, issue in enumerate(table1, start=3):
    for col_idx, value in enumerate(_table1_row(issue), start=1):
      ws.cell(row=row_idx, column=col_idx, value=value)

  widths = [12, 34, 10, 40, 14, 20]
  for idx, width in enumerate(widths, start=1):
    ws.column_dimensions[get_column_letter(idx)].width = width

  buf = BytesIO()
  wb.save(buf)
  return buf.getvalue()
