"""人员信息报告：在册人员快照 + 证书，服务端循环取档案，不建 Agent。

和工单报告的差别：
- 没有「上一周发生的单据」这种时间窗。证书接口不带发证日期、也不带登记时间，
  「本周新登记」只能和上一份成功快照做差（这期有、上期没有）。
- 查档案必须带这个人自己的部门 id 和公司 id。登录只用服务账号。
- 1 日若是周一，月报不和周报同时打上游，顺延到周二同一时刻。
"""

import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from config.settings import settings
from core.sandbox.datasets import load_dataset_dir, save_dataset
from models.scheduled_task import RunStatus
from service.scheduled_task import repository as repo
from service.scheduled_task.report.render import _card, _e, _table, render_pdf
from service.scheduled_task.report.personnel_cert_taxonomy import (
  analyze_person_certs, order_majors,
)
from service.scheduled_task.report.personnel_scope import (
  dept_sort_key, filter_scope_rows, park_name_to_slug,
)
from service.scheduled_task.report_templates import (
  PARKS, period_of, preset_key,
)

logger = logging.getLogger(__name__)

_ARTIFACT_PREFIX = '/api/v1/chat/agent/artifacts/'
_CERT_SPLIT = re.compile(r'[、,，;；/|]+')
_CERT_LIST_KEYS = (
  'certificateList', 'certificates', 'userCertificateList', 'userCertificateVOList',
  'certificateVOList', 'cardList', 'credentials', 'credentialList', 'papers',
  '证件', '证书', '证件列表', '证书列表', '资质证书',
)
_CERT_NAME_KEYS = (
  'certificateName', 'certName', 'name', 'cardName', 'typeName', 'certificate',
  'paperName', 'qualName', '证书名称', '证件名称', '名称',
)
_NAME_KEYS = ('name', 'userName', 'realName', 'nickName', '姓名')
_UID_KEYS = ('uid', 'userId', 'id')
_DEPT_KEYS = ('deptName', 'departmentName', 'dept', '部门')
_PROF_KEYS = ('profession', 'professionName', 'specialtyName', 'major', '专业')
_POS_KEYS = ('position', 'positionName', 'postName', 'jobName', 'duty', 'title', '职位', '职务')
_WORKING_YEARS_KEYS = ('workingYears',)


def monthly_defer_local(now: datetime, *, hour: int, minute: int):
  """1 日且是周一 → 次日同一钟点（任务时区）。其他日子返回 None。"""
  local = now.astimezone(repo._get_task_tz())
  if local.weekday() != 0 or local.day != 1:
    return None
  return (local + timedelta(days=1)).replace(
    hour=hour, minute=minute, second=0, microsecond=0)


def _clock_from_cron(cron_expr: str) -> tuple[int, int]:
  parts = (cron_expr or '').split()
  if len(parts) < 2:
    return 1, 10
  return int(parts[1]), int(parts[0])


def _first(row: dict, keys: tuple[str, ...]) -> str:
  if not isinstance(row, dict):
    return ''
  for key in keys:
    value = row.get(key)
    if value is None or value == '':
      continue
    return str(value).strip()
  return ''


def normalize_cert(name: str) -> str:
  """证书名只去空白，不把简称和全称合并（没有对照表就不猜）。"""
  return re.sub(r'\s+', '', str(name or '')).strip()


def split_certs(text: str) -> list[str]:
  seen: list[str] = []
  for part in _CERT_SPLIT.split(str(text or '')):
    name = normalize_cert(part)
    if name and name not in seen:
      seen.append(name)
  return seen


def _cert_names_from_value(value) -> list[str]:
  if value is None or value == '':
    return []
  if isinstance(value, str):
    return split_certs(value)
  if isinstance(value, list):
    names: list[str] = []
    for item in value:
      if isinstance(item, str):
        names.extend(split_certs(item))
      elif isinstance(item, dict):
        picked = _first(item, _CERT_NAME_KEYS)
        if picked:
          names.extend(split_certs(picked))
    return names
  return []


def extract_certs(detail: dict | None) -> list[str]:
  """从档案信封里抽出证书名。列表字段优先，再扫一层嵌套。"""
  if not isinstance(detail, dict):
    return []
  user = detail.get('user') if isinstance(detail.get('user'), dict) else detail
  found: list[str] = []
  blobs = [user, detail]
  for blob in blobs:
    if not isinstance(blob, dict):
      continue
    for key in _CERT_LIST_KEYS:
      if key in blob:
        found.extend(_cert_names_from_value(blob.get(key)))
    for key, value in blob.items():
      if key in _CERT_LIST_KEYS:
        continue
      if any(word in str(key).lower() for word in ('cert', 'credential', '证')):
        found.extend(_cert_names_from_value(value))
  deduped: list[str] = []
  for name in found:
    if name not in deduped:
      deduped.append(name)
  return deduped


# workingYears 是十进制年。不满 8 个月 = 8/12 年，折成同一把天数尺子给宽限和排序用。
_CERT_GRACE_DAYS = int(round(8 / 12 * 365))


def tenure_from_working_years(value) -> tuple[str, int | None]:
  """档案 workingYears（年）→ 司龄文案和排序用天数。空或解析不了则留空，不写成 0。"""
  if value is None or isinstance(value, bool):
    return '', None
  text = str(value).strip().replace('年', '')
  if not text or text.lower() in ('null', 'none'):
    return '', None
  try:
    years = float(text)
  except ValueError:
    return '', None
  if years < 0:
    return '', None
  whole = int(years)
  months = int(round((years - whole) * 12))
  if months >= 12:
    whole += months // 12
    months = months % 12
  days = int(round(years * 365))
  if whole and months:
    label = f'{whole} 年 {months} 个月'
  elif whole:
    label = f'{whole} 年'
  elif months:
    label = f'{months} 个月'
  else:
    label = '不足 1 个月'
  return label, days


def _tenure_day_count(row: dict) -> int | None:
  days = row.get('tenure_days')
  if days is None or days == '' or isinstance(days, bool):
    return None
  if isinstance(days, (int, float)):
    return int(days) if days >= 0 else None
  text = str(days).strip()
  if text.lstrip('-').isdigit():
    n = int(text)
    return n if n >= 0 else None
  return None


def in_cert_grace(row: dict) -> bool:
  """workingYears 不满 8 个月。字段为空的不算新人宽限。"""
  days = _tenure_day_count(row)
  return days is not None and days < _CERT_GRACE_DAYS


# 平湖这两人职务不统一，不按职位识别。档案证书不参与统计，直接算本专业持证。
_QUALIFIED_BY_NAME = frozenset({
  ('平湖园区', '孙明华'),
  ('平湖园区', '刁强龙'),
})


def qualified_without_certs(row: dict) -> bool:
  return (str(row.get('park') or ''), str(row.get('name') or '')) in _QUALIFIED_BY_NAME


def person_cert_info(row: dict) -> dict:
  """点名的人直接持本专业证，不拆档案里的证名。"""
  if qualified_without_certs(row):
    return {
      'bucket': 'professional',
      'pro_minors': [],
      'nonpro_minors': [],
      'pro_majors': [],
      'nonpro_majors': [],
    }
  return analyze_person_certs(row.get('profession') or '', row.get('certs') or '')


def rows_in_report(rows: list[dict]) -> list[dict]:
  """无有效证且仍在 8 个月宽限内的人，不进在册、无证书人数和 4.2。"""
  kept: list[dict] = []
  for row in rows:
    if not in_cert_grace(row):
      kept.append(row)
      continue
    if person_cert_info(row)['bucket'] == 'no_cert':
      continue
    kept.append(row)
  return kept


def person_row(list_row: dict, detail: dict | None, *, park: str, dept: str,
               today) -> dict:
  user = {}
  if isinstance(detail, dict):
    user = detail.get('user') if isinstance(detail.get('user'), dict) else detail
  tenure, days = tenure_from_working_years(
    _first(user, _WORKING_YEARS_KEYS) or _first(list_row, _WORKING_YEARS_KEYS))
  certs = extract_certs(detail)
  return {
    'park': park,
    'uid': _first(list_row, _UID_KEYS) or _first(user, _UID_KEYS),
    'name': _first(user, _NAME_KEYS) or _first(list_row, _NAME_KEYS),
    'dept': dept or _first(user, _DEPT_KEYS) or _first(list_row, _DEPT_KEYS),
    'profession': _first(user, _PROF_KEYS) or _first(list_row, _PROF_KEYS) or '未填专业',
    'position': _first(user, _POS_KEYS) or _first(list_row, _POS_KEYS),
    'tenure': tenure,
    'tenure_days': days,
    'certs': '、'.join(certs),
  }


def sort_by_tenure(rows: list[dict]) -> list[dict]:
  """附录用：司龄长的在前。没有入司时间的排最后。天数相同按姓名。"""
  def key(row: dict):
    days = row.get('tenure_days')
    if not isinstance(days, int) or days < 0:
      days = None
    return (days is None, -(days if days is not None else 0), str(row.get('name') or ''))
  return sorted(rows, key=key)


def dedupe_people(rows: list[dict]) -> list[dict]:
  """同一 uid 只留一条；后来的证书更多就换上那条。没有 uid 的行按原样保留。"""
  order: list[str] = []
  by_uid: dict[str, dict] = {}
  loose: list[dict] = []
  for row in rows:
    uid = str(row.get('uid') or '').strip()
    if not uid:
      loose.append(row)
      continue
    prev = by_uid.get(uid)
    if prev is None:
      order.append(uid)
      by_uid[uid] = row
      continue
    if len(split_certs(row.get('certs'))) > len(split_certs(prev.get('certs'))):
      by_uid[uid] = row
  return [by_uid[uid] for uid in order] + loose


def cert_pairs(rows: list[dict]) -> set[tuple[str, str]]:
  pairs: set[tuple[str, str]] = set()
  for row in rows:
    if qualified_without_certs(row):
      continue
    uid = str(row.get('uid') or row.get('name') or '')
    for cert in split_certs(row.get('certs')):
      pairs.add((uid, cert))
  return pairs


def diff_certs(current: list[dict], previous: list[dict] | None) -> tuple[list[dict], bool]:
  """返回 (变动行, 是否有上期底稿)。没有底稿时变动为空，不把在册证书当成新登记。"""
  if not previous:
    return [], False
  cur_map = {str(r.get('uid') or ''): r for r in current if r.get('uid')}
  prev_map = {str(r.get('uid') or ''): r for r in previous if r.get('uid')}
  cur_pairs = cert_pairs(current)
  prev_pairs = cert_pairs(previous)
  changes: list[dict] = []
  for uid, cert in sorted(cur_pairs - prev_pairs):
    row = cur_map.get(uid) or {}
    changes.append({**row, 'change': '新登记', 'cert': cert})
  for uid, cert in sorted(prev_pairs - cur_pairs):
    row = prev_map.get(uid) or cur_map.get(uid) or {}
    changes.append({**row, 'change': '从档案去掉', 'cert': cert})
  return changes, True


def _holds_professional_cert(row: dict) -> bool:
  """至少一张证属于该员工本专业允许的大类。点名的人直接算持证。"""
  return person_cert_info(row)['bucket'] == 'professional'


def dept_summary(rows: list[dict], *, with_park: bool) -> list[dict]:
  buckets: dict[tuple, dict] = {}
  for row in rows:
    key = (row.get('park') or '', row.get('dept') or '未填部门') if with_park else (row.get('dept') or '未填部门',)
    slot = buckets.setdefault(key, {'n': 0, 'certified': 0})
    slot['n'] += 1
    if _holds_professional_cert(row):
      slot['certified'] += 1
  out = []
  for key, slot in buckets.items():
    rate = f'{slot["certified"] / slot["n"] * 100:.1f}%' if slot['n'] else '—'
    item = {'dept': key[-1], 'n': slot['n'], 'certified': slot['certified'], 'rate': rate}
    if with_park:
      item['park'] = key[0]
    out.append(item)
  slug = park_name_to_slug(rows[0].get('park') or '') if rows else ''
  out.sort(key=lambda r: dept_sort_key(
    park_name_to_slug(r['park']) if with_park else slug, r['dept']))
  return out


def park_summary(rows: list[dict]) -> list[dict]:
  """全国报告：按园区汇总人数与持证（不含部门维度）。"""
  buckets: dict[str, dict] = {}
  for row in rows:
    park = row.get('park') or '未填园区'
    slot = buckets.setdefault(park, {'n': 0, 'certified': 0})
    slot['n'] += 1
    if _holds_professional_cert(row):
      slot['certified'] += 1
  out = []
  for park, slot in buckets.items():
    rate = f'{slot["certified"] / slot["n"] * 100:.1f}%' if slot['n'] else '—'
    out.append({'park': park, 'n': slot['n'], 'certified': slot['certified'], 'rate': rate})
  out.sort(key=lambda r: (-r['n'], r['park']))
  return out


# 第 3 章 KPI 与汇总表只认这三个字面专业名，写法不一致的不进第 3 章。
_SPECIALTY_KPIS = ('供配电', '制冷', '智能化')
_PARK_ORDER: dict[str, int] = {item['name']: i for i, item in enumerate(PARKS)}


def specialty_kpi(rows: list[dict], changes: list[dict], profession: str, *,
                  has_prev: bool) -> dict:
  """一个专业的四张卡。持专业证＝至少一张本专业允许大类的证。新登记按人计。"""
  people = [row for row in rows if (row.get('profession') or '') == profession]
  n = len(people)
  certified = sum(1 for row in people if _holds_professional_cert(row))
  rate = f'{certified / n * 100:.1f}%' if n else '—'
  if not has_prev:
    new_n = None
  else:
    new_n = len({
      str(row.get('uid') or '')
      for row in changes
      if row.get('change') == '新登记'
      and (row.get('profession') or '') == profession
      and row.get('uid')
    })
  return {'n': n, 'certified': certified, 'rate': rate, 'new_n': new_n}


def specialty_kpi_html(rows: list[dict], changes: list[dict], *, has_prev: bool) -> str:
  blocks = []
  new_sub = '相较上一份快照，按人计' if has_prev else '首份快照，不做对比'
  for spec in _SPECIALTY_KPIS:
    item = specialty_kpi(rows, changes, spec, has_prev=has_prev)
    cards = ''.join((
      _card(f'{spec}人数', str(item['n']), '本次快照'),
      _card('持专业证人数', str(item['certified']), '持有至少一个专业证书'),
      _card('持专业证率', item['rate'], '持专业证人数 / 该专业人数'),
      _card('新登记', '—' if item['new_n'] is None else str(item['new_n']), new_sub),
    ))
    blocks.append(f'<p class="sum-head">{_e(spec)}</p><div class="kpi-grid">{cards}</div>')
  return ''.join(blocks)


def specialty_cert_rows(rows: list[dict]) -> list[dict]:
  """专业 × 证书：一个人持多张证会计入多行。人数按人去重。"""
  people: dict[tuple[str, str], set] = {}
  spec_n: dict[str, set] = {}
  for row in rows:
    spec = row.get('profession') or '未填专业'
    uid = str(row.get('uid') or row.get('name') or id(row))
    spec_n.setdefault(spec, set()).add(uid)
    certs = split_certs(row.get('certs')) or ['无证书']
    for cert in certs:
      people.setdefault((spec, cert), set()).add(uid)
  out = []
  for (spec, cert), holders in people.items():
    base = len(spec_n.get(spec) or [])
    out.append({
      'profession': spec,
      'cert': cert,
      'n': len(holders),
      'share': f'{len(holders) / base * 100:.1f}%' if base else '—',
    })
  out.sort(key=lambda r: (r['profession'], -r['n'], r['cert']))
  return out


def specialty_summary_rows(rows: list[dict]) -> list[dict]:
  """供配电 / 制冷 / 智能化各一行：证种去重后合并展示，人数=该专业在册人数。"""
  out = []
  for spec in _SPECIALTY_KPIS:
    people = [row for row in rows if (row.get('profession') or '') == spec]
    n = len(people)
    cert_names: set[str] = set()
    any_uncert = False
    for row in people:
      names = split_certs(row.get('certs'))
      if not names:
        any_uncert = True
      else:
        cert_names.update(names)
    if any_uncert:
      cert_names.add('无证书')
    if not cert_names:
      cert_text = '—'
    else:
      ordered = sorted(c for c in cert_names if c != '无证书')
      if '无证书' in cert_names:
        ordered.append('无证书')
      cert_text = '、'.join(ordered)
    out.append({'profession': spec, 'certs': cert_text, 'n': n})
  return out


_CERT_TYPE_ROWS = (
  ('专业证书', 'professional'),
  ('非专业证书', 'non_professional'),
  ('无证书', 'no_cert'),
)


def _join_minor_labels(minors: list[str]) -> str:
  ordered = sorted(set(m for m in minors if m))
  return '、'.join(ordered) if ordered else '—'


def _join_major_labels(majors: list[str]) -> str:
  ordered = order_majors(majors)
  return '、'.join(ordered) if ordered else '—'


def specialty_cert_type_table_rows(rows: list[dict]) -> list[list[str]]:
  """三大专业 × 三类证书，共 9 行；第三列是大类。"""
  table: list[list[str]] = []
  for spec in _SPECIALTY_KPIS:
    people = [row for row in rows if (row.get('profession') or '') == spec]
    by_bucket: dict[str, list[dict]] = {k: [] for _, k in _CERT_TYPE_ROWS}
    majors_by_bucket: dict[str, list[str]] = {k: [] for _, k in _CERT_TYPE_ROWS}
    for row in people:
      info = person_cert_info(row)
      bucket = info['bucket']
      by_bucket[bucket].append(row)
      if bucket == 'professional':
        majors_by_bucket['professional'].extend(info['pro_majors'])
      elif bucket == 'non_professional':
        majors_by_bucket['non_professional'].extend(info['nonpro_majors'])
    for label, key in _CERT_TYPE_ROWS:
      count = len(by_bucket[key])
      if key == 'no_cert' or not count:
        names = '—'
      else:
        names = _join_major_labels(majors_by_bucket[key])
      table.append([spec, label, names, str(count)])
  return table


def _cert_type_table_html(rows: list[list[str]]) -> str:
  """专业列按连续相同专业合并。"""
  headers = ('专业', '证书', '证书类型', '人数')
  head = ''.join(f'<th>{_e(h)}</th>' for h in headers)
  body: list[str] = []
  index = 0
  while index < len(rows):
    spec = rows[index][0]
    span = 1
    while index + span < len(rows) and rows[index + span][0] == spec:
      span += 1
    for offset in range(span):
      cells: list[str] = []
      if offset == 0:
        cells.append(f'<td rowspan="{span}" style="vertical-align:middle">{_e(spec)}</td>')
      cells.extend(f'<td>{_e(cell)}</td>' for cell in rows[index + offset][1:])
      body.append('<tr>' + ''.join(cells) + '</tr>')
    index += span
  return f'<table><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def _section4_sort_key(row: dict, *, with_park: bool) -> tuple:
  """第 4 章：专业 →（全国）园区 → 部门（同第 2 章）→ 司龄降序 → 姓名。"""
  spec = row.get('profession') or ''
  spec_i = _SPECIALTY_KPIS.index(spec) if spec in _SPECIALTY_KPIS else 99
  slug = park_name_to_slug(row.get('park') or '')
  dept_i, dept_norm = dept_sort_key(slug, row.get('dept') or '')
  days = row.get('tenure_days')
  if not isinstance(days, int) or days < 0:
    tenure_key = (1, 0)
  else:
    tenure_key = (0, -days)
  name = str(row.get('name') or '')
  inner = (spec_i, dept_i, dept_norm, tenure_key, name)
  if not with_park:
    return inner
  park_name = row.get('park') or ''
  park_i = _PARK_ORDER.get(park_name, 10_000)
  if park_i == 10_000 and slug:
    for i, item in enumerate(PARKS):
      if item['slug'] == slug:
        park_i = i
        break
  return (park_i, *inner)


def _section4_bucket_rows(rows: list[dict], bucket: str, *, with_park: bool) -> list[dict]:
  picked: list[dict] = []
  for row in rows:
    spec = row.get('profession') or ''
    if spec not in _SPECIALTY_KPIS:
      continue
    if person_cert_info(row)['bucket'] != bucket:
      continue
    picked.append(row)
  picked.sort(key=lambda r: _section4_sort_key(r, with_park=with_park))
  return picked


def section4_non_prof_rows(rows: list[dict], *, with_park: bool) -> list[list]:
  body: list[list] = []
  for row in _section4_bucket_rows(rows, 'non_professional', with_park=with_park):
    spec = row.get('profession') or ''
    info = person_cert_info(row)
    line = [
      spec, row.get('name') or '', row.get('dept') or '',
      row.get('tenure') or '', _join_minor_labels(info['nonpro_minors']),
    ]
    if with_park:
      line = [row.get('park') or '', *line]
    body.append(line)
  return body


def section4_no_cert_rows(rows: list[dict], *, with_park: bool) -> list[list]:
  body: list[list] = []
  for row in _section4_bucket_rows(rows_in_report(rows), 'no_cert', with_park=with_park):
    spec = row.get('profession') or ''
    line = [spec, row.get('name') or '', row.get('dept') or '',
            row.get('tenure') or '', '—']
    if with_park:
      line = [row.get('park') or '', *line]
    body.append(line)
  return body


def _section4_html(rows: list[dict], *, with_park: bool) -> str:
  headers_non = ['专业', '姓名', '部门', '司龄', '非专业证书']
  headers_none = ['专业', '姓名', '部门', '司龄', '证书']
  if with_park:
    headers_non = ['园区', *headers_non]
    headers_none = ['园区', *headers_none]
  body_non = section4_non_prof_rows(rows, with_park=with_park)
  body_none = section4_no_cert_rows(rows, with_park=with_park)
  return (
    '<h3>4.1 非专业证人员</h3>'
    + (_table(headers_non, body_non) if body_non else '<p>无。</p>')
    + '<h3>4.2 无证书人员</h3>'
    + (_table(headers_none, body_none) if body_none else '<p>无。</p>')
  )



def snapshot_path(preset_key_value: str) -> Path:
  root = Path(settings.AGENT_ANALYSIS_DATA_DIR) / 'personnel_snapshots'
  safe = re.sub(r'[^0-9A-Za-z_.\u4e00-\u9fff-]+', '_', preset_key_value or 'personnel')
  return root / f'{safe}.csv'


def load_snapshot(path: Path) -> list[dict]:
  if not path.is_file():
    return []
  frame = pd.read_csv(path, dtype=str).fillna('')
  return frame.to_dict(orient='records')


def save_snapshot(path: Path, rows: list[dict]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  columns = ['park', 'uid', 'name', 'dept', 'profession', 'position', 'tenure', 'certs']
  pd.DataFrame(rows, columns=columns).to_csv(path, index=False)


def build_html(rows: list[dict], changes: list[dict], *, has_prev: bool,
               scope_label: str, period_label: str, generated_at: str,
               failed_profiles: int, with_park: bool) -> str:
  rows = rows_in_report(rows)
  total = len(rows)
  certified = sum(1 for row in rows if _holds_professional_cert(row))
  rate = f'{certified / total * 100:.1f}%' if total else '—'
  new_n = sum(1 for row in changes if row.get('change') == '新登记')
  gone_n = sum(1 for row in changes if row.get('change') == '从档案去掉')
  cards = ''.join((
    _card('在册人数', str(total), '本次快照'),
    _card('持专业证人数', str(certified), '持有至少一个专业证书'),
    _card('持专业证率', rate, '持专业证人数 / 在册人数'),
    _card('新登记', str(new_n) if has_prev else '—', '相较上一份快照' if has_prev else '首份快照，不做对比'),
  ))
  if with_park:
    scope_title = '按园区'
    scope_headers = ['园区', '人数', '持专业证人数', '持专业证率']
    scope_rows = [
      [item['park'], item['n'], item['certified'], item['rate']]
      for item in park_summary(rows)
    ]
    scope_empty = '<p>没有园区数据。</p>'
  else:
    scope_title = '按部门'
    scope_headers = ['部门', '人数', '持专业证人数', '持专业证率']
    scope_rows = [
      [item['dept'], item['n'], item['certified'], item['rate']]
      for item in dept_summary(rows, with_park=False)
    ]
    scope_empty = '<p>没有部门数据。</p>'
  type_table = specialty_cert_type_table_rows(rows)
  change_note = ('本期是首份快照，档案里已有的证书不计入新登记。下一期再和这份底稿比较。'
                 if not has_prev else
                 f'相较上一份快照：新登记 {new_n} 条，从档案去掉 {gone_n} 条。'
                 '这是名单差，不是发证日期，区分不了「这周新考」和「早就有、这周才录入」。')
  change_headers = ['变化', '证书', '姓名', '部门', '专业']
  if with_park:
    change_headers.append('园区')
  change_body = []
  for row in changes:
    line = [row.get('change') or '', row.get('cert') or '', row.get('name') or '',
            row.get('dept') or '', row.get('profession') or '']
    if with_park:
      line.append(row.get('park') or '')
    change_body.append(line)
  fail_note = f'有 {failed_profiles} 人的档案没有取到，这些人的证书按空计。' if failed_profiles else ''
  sections = [
    ('在册与持证', f'<div class="kpi-grid">{cards}</div>'),
    (scope_title, _table(scope_headers, scope_rows) if scope_rows else scope_empty),
    ('专业与证书', specialty_kpi_html(rows, changes, has_prev=has_prev)
      + _cert_type_table_html(type_table)),
    ('非专业证与无证书人员', _section4_html(rows, with_park=with_park)),
    ('相较上一份快照', _table(change_headers, change_body) if change_body else f'<p>{_e(change_note)}</p>'),
  ]
  body = ['<div class="cover">',
          '<h1>人员信息报告</h1>',
          f'<p class="subtitle">{_e(" · ".join(x for x in (scope_label, period_label) if x))}</p>',
          f'<p class="meta"><span class="gen">{_e(generated_at)}</span>'
          '　｜　在册人员快照，不是工单统计期</p>',
          '</div>',
          '<nav class="toc"><p class="toc-title">目录</p><ul>',
          ''.join(f'<li><a href="#sec-{i}">{i}. {_e(title)}</a></li>'
                  for i, (title, _) in enumerate(sections, 1)),
          '</ul></nav>']
  for i, (title, html) in enumerate(sections, 1):
    body.append(f'<div class="section" id="sec-{i}"><h2>{i}. {_e(title)}</h2>{html}</div>')
  notes = (
    '统计范围：指定楼宇部门 + 供配电/制冷/智能化专业。',
    '第 1 章、第 2 章和第 3 章卡片的持专业证，都是至少一张本专业允许大类的证。'
    '制冷证名含制冷、冷冻或空调，智能化证名含消防，也算本专业证；消防退伍证不算。',
    '第 3 章下表：专业证书=至少一张证属本专业允许大类；非专业证书=有证但无专业证；'
    '无证书=档案完全无有效证，且 workingYears 已满 8/12 年；'
    '不满 8 个月又无有效证的人不进在册人数、无证书人数和 4.2。workingYears 为空的仍统计。'
    '第三列是归一后的大类，不是小类。',
    '第 4 章分 4.1 非专业证、4.2 无证书；兼有专业证者不列出。'
    '排序：专业（供配电/制冷/智能化）→ 全国报告再按园区 → 部门（同第 2 章）→ 司龄降序。',
    '司龄直接用档案 workingYears（单位：年）。1.5 显示为 1 年 6 个月。空值留空，不写成 0 年。',
    '同一人出现在多个部门时按 uid 只保留一条。',
    '新登记和去掉只比较证书名称。换证、续期如果名称没变，不会出现在变动里。',
    '平湖园区的孙明华、刁强龙不统计档案证书，直接计入本专业持专业证人数。',
  )
  if fail_note:
    notes = (fail_note, *notes)
  body.append('<div class="section" id="sec-notes"><h2>口径</h2><ul>'
              + ''.join(f'<li>{_e(n)}</li>' for n in notes) + '</ul></div>')
  return ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
          '<title>人员信息报告</title></head><body>' + ''.join(body) + '</body></html>')


def _dept_id_of(row: dict) -> str:
  return str(row.get('deptId') or row.get('id') or row.get('dept_id') or '').strip()


def _dept_name_of(row: dict) -> str:
  return str(row.get('deptName') or row.get('name') or row.get('shortName') or '').strip()


async def _defer_task(task, when: datetime) -> None:
  await repo.mongodb_manager.db[repo.TASKS_COLLECTION].update_one(
    {'task_id': task.task_id},
    {'$set': {'next_run_at': when.astimezone(timezone.utc), 'updated_at': datetime.now(timezone.utc)}},
  )


async def _internal_company_id(kingdee: str, user_id: str | None) -> str:
  from service.query.mgmt.client import _internal_company_id as _resolve
  return await _resolve(user_id, kingdee)


async def _fetch_park(park_slug: str, park_name: str, kingdee: str,
                      user_id: str | None, today) -> tuple[list[dict], int]:
  from service.query.mgmt.client import call
  from tools.analysis_tools import fetch_all_pages

  company_id = await _internal_company_id(kingdee, user_id)
  if not company_id:
    raise RuntimeError(f'{park_name} 没有解析到公司 id（kingdee={kingdee}）')
  dept_data = await call('mgmt.query_dept_list', {'company_id': company_id}, on_behalf_of=user_id)
  depts = dept_data if isinstance(dept_data, list) else (
    dept_data.get('records') or dept_data.get('data') or [])
  rows: list[dict] = []
  failed = 0
  for dept in depts if isinstance(depts, list) else []:
    if not isinstance(dept, dict):
      continue
    dept_id = _dept_id_of(dept)
    if not dept_id:
      continue
    dept_name = _dept_name_of(dept)
    people, _truncated = await fetch_all_pages(
      'mgmt.query_user_list', {'dept_id': dept_id}, user_id=user_id)
    for person in people:
      if not isinstance(person, dict):
        continue
      uid = _first(person, _UID_KEYS)
      detail = None
      if uid:
        try:
          detail = await call(
            'mgmt.query_person_by_id',
            {'uid': uid, 'dept_id': dept_id, 'company_id': company_id},
            on_behalf_of=user_id,
          )
        except Exception as exc:  # 单人失败不拖垮整份
          failed += 1
          logger.warning('人员档案失败 park=%s dept=%s uid=%s err=%s',
                         park_slug, dept_name, uid, str(exc)[:160])
      rows.append(person_row(person, detail, park=park_name, dept=dept_name, today=today))
  return rows, failed


async def run_personnel_task(task, now=None) -> None:
  """跑一份人员信息报告。不抛异常，成败都落库。周一且是 1 日的月报只改下次运行时间。"""
  template_id = getattr(task, 'template_id', '') or ''
  parts = template_id.split('__')
  if len(parts) != 3:
    logger.error('人员报告 key 无法解析：%s', template_id)
    return
  _ticket, park, period = parts
  moment = now or datetime.now(timezone.utc)
  if period == 'monthly':
    hour, minute = _clock_from_cron(getattr(task, 'cron_expr', '') or '')
    deferred = monthly_defer_local(moment, hour=hour, minute=minute)
    if deferred is not None:
      try:
        await _defer_task(task, deferred)
        logger.info('人员月报 1 日逢周一，顺延到 %s task=%s', deferred.isoformat(), task.task_id)
        return
      except Exception:
        logger.exception('人员月报顺延失败，改为当次生成 task=%s', getattr(task, 'task_id', ''))

  run_id = uuid.uuid4().hex
  thread_id = f'rz-agent-sched-{task.task_id}-{run_id}'
  period_key, period_label = period_of(template_id, moment)
  run = await repo.create_run(
    task.task_id, run_id=run_id, thread_id=thread_id,
    preset_key=template_id, period_key=period_key, period_label=period_label)
  start_ts = time.time()
  error = ''
  final_text = ''
  artifacts: list[str] = []
  try:
    from service.query.base.platform import get_capability
    if get_capability('mgmt.query_user_list') is None:
      from service.query.bootstrap import register_enabled_platforms
      register_enabled_platforms()

    user_id = settings.SCHEDULED_TASK_SERVICE_USER_ID or None
    today = moment.astimezone(repo._get_task_tz()).date()
    scopes = list(PARKS) if park == 'nationwide' else [
      p for p in PARKS if p['slug'] == park]
    if not scopes:
      raise RuntimeError(f'园区 {park} 不在人员报告的园区清单里')
    scope_label = '全国各园区' if park == 'nationwide' else scopes[0]['name']
    rows: list[dict] = []
    failed = 0
    for item in scopes:
      part, part_failed = await _fetch_park(
        item['slug'], item['name'], item['kingdee'], user_id, today)
      rows.extend(part)
      failed += part_failed
    rows = dedupe_people(rows)
    rows = filter_scope_rows(rows)
    if not rows:
      final_text = f'人员信息报告｜{scope_label}｜没有取到在册人员，未生成 PDF。'
      logger.info('人员报告无人 task=%s', task.task_id)
    else:
      key = preset_key('personnel', park, period)
      prev = load_snapshot(snapshot_path(key))
      changes, has_prev = diff_certs(rows, prev)
      info = save_dataset(thread_id, 'mgmt.query_user_list', {'park': park}, rows,
                          dataset_name='personnel-report')
      dataset_id = info['dataset_id']
      ds_dir = load_dataset_dir(thread_id, dataset_id)
      html = build_html(
        rows, changes, has_prev=has_prev, scope_label=scope_label,
        period_label=period_label, generated_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
        failed_profiles=failed, with_park=(park == 'nationwide'))
      (ds_dir / 'report.html').write_text(html, encoding='utf-8')
      pdf_name = f'personnel-{period_key}.pdf'
      pdf_path = await render_pdf(ds_dir, pdf_name)
      if not pdf_path.is_file():
        raise RuntimeError(f'PDF 未落盘：{pdf_name}')
      save_snapshot(snapshot_path(key), rows)
      url = f'{_ARTIFACT_PREFIX}{thread_id}/{dataset_id}/{pdf_name}'
      artifacts = [url]
      final_text = (
        f'《人员信息报告》已生成（{scope_label}，{period_label}）。\n'
        f'在册 {len(rows)} 人。\n'
        f'<file url="{url}" name="{pdf_name}"/>'
      )
  except Exception as exc:
    logger.exception('人员报告失败 task_id=%s', getattr(task, 'task_id', ''))
    error = f'{type(exc).__name__}: {str(exc)[:400]}'

  status = RunStatus.FAILED if error else RunStatus.SUCCESS
  await repo.finish_run(
    run.run_id, status=status, final_reply=final_text or error,
    artifact_urls=artifacts, error=error,
    duration_ms=int((time.time() - start_ts) * 1000), thread_id=thread_id)
  from service.scheduled_task.report.workflow import _notify_outcome
  await _notify_outcome(task, run, status, False, final_text, error)
