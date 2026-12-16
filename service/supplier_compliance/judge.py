"""判定层：把原始数据转成「一行一个问题」的明细。

表1 供应商服务工单：无工单、未关单、详情必填缺失、附件缺失/传错、附件内容不完整。
每条问题带一个 `key`：同一条问题在重跑时据此认回原行（保留首次发现时间、
标出补录），所以 key 只能用「问题本身的坐标」，不能带描述里的取值。
"""

# 表1 详情必填字段（字段名 -> 中文标签，用于问题描述）。
# 覆盖详情里全部业务文本字段；dc/serviceType/specialty 等编码字段、
# correlation* 关联字段、附件数组不在其中。
REQUIRED_TICKET_FIELDS = (
  ('supplierName', '服务名称'),
  ('vendorName', '供应商名称'),
  ('applicant', '申请人'),
  ('applicantMobile', '申请人手机'),
  ('supplierParticipant', '供应商参与人'),
  ('supplierParticipantMobile', '供应商参与人手机'),
  ('equipmentName', '设备名称'),
  ('makeModel', '设备型号'),
  ('equipmentCount', '设备数量'),
  ('equipmentChannel', '设备所在通道'),
  ('otherChannel', '其他通道'),
  ('ticketObjective', '服务目标'),
  ('handleProcesses', '服务实施过程'),
  ('conclusionOpinion', '结论及意见'),
  ('executorV2', '实施人'),
  ('compositePersonV2', '复核人'),
  ('ticketScore', '满意度'),
  ('evaluation', '评价内容'),
  ('evaluator', '评价人'),
  ('evaluateTime', '评价时间'),
  ('executionStartTime', '服务开始时间'),
  ('executionEndTime', '服务结束时间'),
)

# 四类必备附件：上传位 -> (类别名, 文件名关键字)。
# 上传位是平台表单的固定位置，比文件名可靠：实测服务报告常叫「XX厂家重保.pdf」
# 「XJBG.pdf」，只按文件名判会把四类齐全的工单误报成缺失，故齐全性只看上传位。
ATTACHMENT_SLOTS = (
  ('picture', '供应商服务报告',
   ('服务报告', '重保', '巡检', '维保', '故障', '分析', '总结')),
  ('pictureV2', '供应商培训报告', ('培训', '签到', '考试', '学习', '考核')),
  ('pictureV3', '供应商服务保密协议', ('保密', '协议')),
  ('pictureV4', '供应商服务前安全交底书', ('交底',)),
)

_IMAGE_SUFFIXES = ('.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.heic')

# 需要检查内容的上传位：保密协议、安全交底书（空白模板 + 签署项）。
# 服务报告、培训报告只判上传位有没有文件，不下载不 OCR，节省大量时间。
_CONTENT_SLOTS = ('pictureV3', 'pictureV4')

_CLOSED_STAGE = 5  # 供应商工单 stage=5 为关闭期


def building_of(ticket_no: str) -> str:
  """从工单编号提取楼宇编码：RZKJ-LF-A1-GPD-GYS-... -> LFA1；取不到返回空串。

  楼宇只认编号里的园区+楼编码，部门名（如技术保障部）不是楼宇，不做替代。
  """
  parts = str(ticket_no or '').split('-')
  if len(parts) >= 3 and parts[1] and parts[2]:
    return f'{parts[1]}{parts[2]}'
  return ''


def _is_empty(value) -> bool:
  return value is None or (isinstance(value, str) and not value.strip())


def _brief(labels: list[str]) -> str:
  """字段名列表全量列出：缺哪几项要能照着补，不截断。"""
  return '、'.join(labels)


def _is_doc(att: dict) -> bool:
  """附件是否为文档：fileType=0 是现场照片，1 是文档；缺失时按扩展名判。"""
  kind = att.get('fileType')
  if kind in (0, 1, '0', '1'):
    return str(kind) == '1'
  return not str(att.get('fileName') or '').lower().endswith(_IMAGE_SUFFIXES)


def _slot_docs(content: dict, slot: str) -> list[dict]:
  """某个上传位的附件。

  服务报告位允许直接上传报告照片（现场签字后拍照），图片也算文档；
  其余三个位只认文档，现场照片不算四类材料。
  """
  items = (content or {}).get(slot)
  if not isinstance(items, list):
    return []
  if slot == 'picture':
    return [a for a in items if isinstance(a, dict) and (a.get('fileId') or a.get('url'))]
  return [a for a in items if isinstance(a, dict) and _is_doc(a)]


def _hit(name: str, keywords) -> bool:
  return any(kw in name for kw in keywords)


def _wrong_label(name: str, slot: str) -> str:
  """文件名明显属于另一个上传位的类别时返回该类别名，否则返回空。

  只用于不做内容检查的上传位（服务报告/培训报告）：命中本类关键词就放过，
  避免「巡检报告」「培训签到表」这类正常名称误报。
  """
  own = next((kws for s, _, kws in ATTACHMENT_SLOTS if s == slot), ())
  if _hit(name, own):
    return ''
  for s, label, kws in ATTACHMENT_SLOTS:
    if s != slot and _hit(name, kws):
      return label
  return ''


def judge_ticket_table(dept_id: str, dept_name: str, tickets: list[dict], details: list[dict],
                       building: str = '') -> tuple[list[dict], list[dict]]:
  """表1：一个楼宇本季度供应商工单的问题清单。

  `building` 是该楼宇的编码（如 LFA1），用于无工单这类部门级问题；
  有工单时逐单按工单编号解析。返回 `(issues, pending)`；`pending` 是四个上传位
  的全部文档附件，交给模型判断内容是否填写完整；其中文件名看不出本类别的条目
  `need_kind=True`，同时由模型兜底判断是否传错位置。
  """
  issues: list[dict] = []
  pending: list[dict] = []
  base = {'dept_id': dept_id, 'dept_name': dept_name}

  if not tickets:
    return [{**base, 'building': building, 'ticket_id': '', 'ticket_no': '',
             'key': 'no_ticket', 'issue_type': 'no_ticket',
             'description': f'本季度无供应商服务单'}], []

  for ticket, detail in zip(tickets, details):
    ticket_no = str(ticket.get('ticketNo') or '')
    ticket_id = str(ticket.get('ticketId') or '')
    closed = ticket.get('stage') == _CLOSED_STAGE
    row = {**base, 'building': building_of(ticket_no),
           'ticket_id': ticket_id, 'ticket_no': ticket_no}
    content = (detail or {}).get('ticketContent') or {}

    if not closed:
      issues.append({**row, 'key': 'not_closed',
                     'issue_type': 'not_closed', 'description': '工单未关单'})

    missing = [label for field, label in REQUIRED_TICKET_FIELDS if _is_empty(content.get(field))]
    if missing:
      issues.append({**row, 'key': 'field_missing', 'issue_type': 'field_missing',
                     'description': '详情缺填：' + _brief(missing)})

    # 齐全性按上传位判（不看文件名）：四个上传位没文件就报缺失。
    # 传错：服务报告/培训报告按文件名发现明显传错（不下载、不 OCR、不进模型）；
    # 保密协议/安全交底书要下载看内容（空白模板 + 签署项），传错由模型判类别。
    for slot, label, keywords in ATTACHMENT_SLOTS:
      docs = _slot_docs(content, slot)
      if not docs:
        issues.append({**row, 'key': f'attachment_missing:{slot}',
                       'issue_type': 'attachment_missing', 'description': f'缺少{label}'})
        continue
      if slot not in _CONTENT_SLOTS:
        # 不做内容检查，只按文件名发现明显传错（如把「保密协议」传到服务报告位）
        # 同一上传位多个文件判成同一类只报一条，避免重复记录；附件按 id + 文件名带上，
        # 页面点击时由后端用当前用户身份实时换新链接（平台地址 3 天过期，不能存）
        wrong: dict[str, list[dict]] = {}
        for doc in docs:
          other = _wrong_label(str(doc.get('fileName') or ''), slot)
          if not other:
            continue
          files = wrong.setdefault(other, [])
          info = {'id': str(doc.get('fileId') or ''), 'name': str(doc.get('fileName') or '')}
          if info not in files:
            files.append(info)
        for other, files in wrong.items():
          issues.append({**row, 'key': f'attachment_wrong:{slot}:{other}',
                         'issue_type': 'attachment_wrong',
                         'description': f'{label}传成{other}', 'files': files})
        continue
      for doc in docs:
        name = str(doc.get('fileName') or '')
        # 文件名看不出本类别的交模型判类别：文件名会撞词（「重保/巡检」的报告也可能是
        # 交底书、「签到」也可能是培训记录），只按文件名判传错误报率高，统一交模型。
        pending.append({**row, 'slot': slot, 'slot_label': label, 'file_name': name,
                        'file_id': str(doc.get('fileId') or ''), 'url': str(doc.get('url') or ''),
                        'need_kind': not _hit(name, keywords)})
  return issues, pending


def judge_department(data: dict) -> tuple[list[dict], list[dict]]:
  """汇总一个楼宇的全部问题，返回 `(issues, pending)`。

  有工单时楼宇编码从工单编号解析；无工单时用检查范围带来的园区楼宇编码
  （如 LFA1），保证「无服务单」这类问题也归到楼宇。
  """
  tickets = data['tickets']
  building = (building_of(str(tickets[0].get('ticketNo') or '')) if tickets
              else str(data.get('building') or ''))
  return judge_ticket_table(data['dept_id'], data['dept_name'], tickets,
                            data['details'], building)
