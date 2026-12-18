"""人员信息报告：在册人员快照 + 证书，服务端循环取档案，不建 Agent。

和工单报告的差别：
- 没有「上一周发生的单据」这种时间窗。证书接口不带发证日期、也不带登记时间，
  「本周新登记」只能和上一份成功快照做差（这期有、上期没有）。
- 查档案必须带这个人自己的部门 id 和公司 id。登录只用服务账号。
- 1 日若是周一，月报不和周报同时打上游，顺延到周二同一时刻。
"""

import asyncio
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
from service.scheduled_task.report.personnel_hukou import (
  average_tenure, hukou_section_html, province_counts, render_hukou_map,
)
from service.scheduled_task.report.personnel_profile import (
  education_counts, level_counts, level_section_html, politics_counts, profile_section_html,
  render_education_bars, render_level_donut, render_politics_pie,
)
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

# 只盖人员报告的表：列等宽、文字居中。工单报告仍用 report_style.RZ_CSS。
_TABLE_CSS = '''
table { table-layout: fixed; }
th, td { text-align: center; vertical-align: middle; }
img.hukou-map { width: 92%; }
img.level-donut { width: 61%; display: block; margin-left: auto; margin-right: auto; }
'''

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
_HUKOU_KEYS = ('registeredResidence', '户口所在地', '户籍所在地')
_POLITICS_KEYS = ('politicalStatus', '政治面貌')
_EDU_KEYS = ('highestEducation', '最高学历')
# 职级在部门人员列表的 level。professionLevel 与职级不是一回事，不读。
_LEVEL_KEYS = ('level', '职级', '人员等级')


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
    'hukou': _first(user, _HUKOU_KEYS) or _first(list_row, _HUKOU_KEYS),
    'politics': _first(user, _POLITICS_KEYS) or _first(list_row, _POLITICS_KEYS),
    'education': _first(user, _EDU_KEYS) or _first(list_row, _EDU_KEYS),
    'level': _first(list_row, _LEVEL_KEYS) or _first(user, _LEVEL_KEYS),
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


def _diff_cert_pairs(current: list[dict], previous: list[dict]) -> list[dict]:
  """按 (uid, 证书名) 做差。上一份可以是空列表，表示当时没有在册人员。"""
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
  return changes


def diff_certs(current: list[dict], previous: list[dict] | None) -> tuple[list[dict], bool]:
  """返回 (变动行, 是否有上期底稿)。没有底稿时变动为空，不把在册证书当成新登记。"""
  if not previous:
    return [], False
  return _diff_cert_pairs(current, previous), True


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


def specialty_kpi(rows: list[dict], profession: str) -> dict:
  """一个专业的三张卡。持专业证＝至少一张本专业允许大类的证。"""
  people = [row for row in rows if (row.get('profession') or '') == profession]
  n = len(people)
  certified = sum(1 for row in people if _holds_professional_cert(row))
  rate = f'{certified / n * 100:.1f}%' if n else '—'
  return {'n': n, 'certified': certified, 'rate': rate}


def specialty_new_count(changes: list[dict], profession: str) -> int:
  """这个专业里，至少新增一张证书名称的人数。同一人多张新证只计 1 人。"""
  return len({
    str(row.get('uid') or '')
    for row in changes
    if row.get('change') == '新登记'
    and (row.get('profession') or '') == profession
    and row.get('uid')
  })


def specialty_kpi_html(rows: list[dict], prev_rows: list[dict] | None) -> str:
  if not prev_rows:
    changes = None
    new_sub = '首份快照，不做对比'
  else:
    changes = _diff_cert_pairs(rows, rows_in_report(prev_rows))
    new_sub = '相较上一份快照，按人计'
  blocks = []
  for spec in _SPECIALTY_KPIS:
    item = specialty_kpi(rows, spec)
    new_label = '—' if changes is None else str(specialty_new_count(changes, spec))
    cards = ''.join((
      _card(f'{spec}人数', str(item['n']), '本次快照'),
      _card('持专业证人数', str(item['certified']), '持有至少一个专业证书'),
      _card('持专业证率', item['rate'], '持专业证人数 / 该专业人数'),
      _card('新登记', new_label, new_sub),
    ))
    blocks.append(f'<p class="sum-head">{_e(spec)}</p><div class="kpi-grid">{cards}</div>')
  return ''.join(blocks)


def _count_stats(rows: list[dict]) -> dict:
  total = len(rows)
  certified = sum(1 for row in rows if _holds_professional_cert(row))
  rate = round(certified / total * 100, 1) if total else None
  specs = {}
  for spec in _SPECIALTY_KPIS:
    people = [row for row in rows if (row.get('profession') or '') == spec]
    specs[spec] = (len(people), sum(1 for row in people if _holds_professional_cert(row)))
  return {'total': total, 'certified': certified, 'rate': rate, 'specs': specs}


def _people_phrase(label: str, cur: int, prev: int) -> str:
  diff = cur - prev
  if diff == 0:
    return ''
  word = '多' if diff > 0 else '少'
  return f'{label} {cur} 人，较上周{word} {abs(diff)} 人'


def _rate_phrase(cur: float | None, prev: float | None) -> str:
  if cur is None or prev is None:
    return ''
  delta = round(cur - prev, 1)
  if delta == 0:
    return ''
  word = '上升' if delta > 0 else '下降'
  return f'持证率 {cur:.1f}%，较上周{word} {abs(delta):.1f} 个百分点'


def week_change_lines(current: list[dict], previous: list[dict]) -> list[str]:
  """持证人数相对上一份快照的变化。没变的不写。三个专业都变了时合成一句。最多三句。"""
  cur = _count_stats(current)
  prev = _count_stats(previous)
  overall_bits = [
    bit for bit in (
      _people_phrase('在册人数', cur['total'], prev['total']),
      _people_phrase('持专业证人数', cur['certified'], prev['certified']),
      _rate_phrase(cur['rate'], prev['rate']),
    ) if bit
  ]
  spec_sentences = []
  for spec in _SPECIALTY_KPIS:
    cn, cc = cur['specs'][spec]
    pn, pc = prev['specs'][spec]
    bits = [
      bit for bit in (
        _people_phrase(f'{spec}人数', cn, pn),
        _people_phrase(f'{spec}持专业证', cc, pc),
      ) if bit
    ]
    if bits:
      spec_sentences.append('；'.join(bits) + '。')
  if len(spec_sentences) == 3:
    spec_sentences = ['；'.join(s[:-1] for s in spec_sentences) + '。']
  lines = []
  if overall_bits:
    lines.append('；'.join(overall_bits) + '。')
  lines.extend(spec_sentences)
  return lines[:3]


def _change_sort_key(row: dict) -> tuple:
  spec = row.get('profession') or ''
  try:
    order = _SPECIALTY_KPIS.index(spec)
  except ValueError:
    order = len(_SPECIALTY_KPIS)
  kind = 0 if row.get('change') == '新登记' else 1
  return (order, row.get('name') or '', kind, row.get('cert') or '')


def cert_change_table_rows(changes: list[dict], *, with_park: bool) -> list[list]:
  """一张证书一行。变化项只写名称增减，部门变动不进表。"""
  body = []
  for row in sorted(changes, key=_change_sort_key):
    cert = row.get('cert') or ''
    if row.get('change') == '新登记':
      item = f'新增证书：{cert}'
    elif row.get('change') == '从档案去掉':
      item = f'去掉证书：{cert}'
    else:
      continue
    line = [
      row.get('profession') or '', row.get('name') or '', row.get('dept') or '',
      row.get('tenure') or '', item,
    ]
    if with_park:
      line = [row.get('park') or '', *line]
    body.append(line)
  return body


def week_change_html(rows: list[dict], prev_rows: list[dict] | None, *, with_park: bool) -> str:
  """2.1：人数变化最多三句；证书名称有增减时在下面列人员。"""
  title = '<h3>2.1 本周持证信息变化</h3>'
  if not prev_rows:
    return title + '<p>首份快照，没有上一周可比较。</p>'
  prev = rows_in_report(prev_rows)
  lines = week_change_lines(rows, prev)
  table_rows = cert_change_table_rows(_diff_cert_pairs(rows, prev), with_park=with_park)
  if not lines and not table_rows:
    return title + '<p>无变化</p>'
  parts = [f'<p>{_e(line)}</p>' for line in lines]
  if table_rows:
    headers = ['专业', '姓名', '部门', '司龄', '变化项']
    if with_park:
      headers = ['园区', *headers]
    parts.append(_table(headers, table_rows))
  return title + ''.join(parts)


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


def _appendix_block(anchor: str, title: str, headers: list[str], body: list[list]) -> str:
  inner = _table(headers, body) if body else '<p>无。</p>'
  return f'<div class="section" id="{anchor}"><h2>{_e(title)}</h2>{inner}</div>'


def _appendix_html(rows: list[dict], *, with_park: bool) -> str:
  """两张名单放文末，不进章节编号。h2 进 PDF 书签，标题前缀「附录」。"""
  headers_non = ['专业', '姓名', '部门', '司龄', '非专业证书']
  headers_none = ['专业', '姓名', '部门', '司龄', '证书']
  if with_park:
    headers_non = ['园区', *headers_non]
    headers_none = ['园区', *headers_none]
  return (
    '<div class="appendix">'
    + _appendix_block(
      'sec-appendix-nonprof', '附录　非专业证人员', headers_non,
      section4_non_prof_rows(rows, with_park=with_park))
    + _appendix_block(
      'sec-appendix-nocert', '附录　无证书人员', headers_none,
      section4_no_cert_rows(rows, with_park=with_park))
    + '</div>'
  )



_SPECIALTIES = ('供配电', '制冷', '智能化')


def roster_path(preset_key_value: str) -> Path:
  """全员 uid 底稿，只给总览算「新增人员」。持证快照仍只存第 1 章那批人。"""
  path = snapshot_path(preset_key_value)
  return path.with_name(path.stem + '.roster.csv')


def load_roster(path: Path) -> list[dict] | None:
  if not path.is_file():
    return None
  frame = pd.read_csv(path, dtype=str).fillna('')
  return frame.to_dict(orient='records')


def save_roster(path: Path, rows: list[dict]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  pd.DataFrame(
    [{
      'uid': row.get('uid') or '',
      'name': row.get('name') or '',
      'park': row.get('park') or '',
      'dept': row.get('dept') or '',
      'profession': row.get('profession') or '',
    } for row in rows],
    columns=['uid', 'name', 'park', 'dept', 'profession'],
  ).to_csv(path, index=False)


def _roster_has_dept(prev: list[dict] | None) -> bool:
  """旧底稿只有 uid 和专业，对不上部门。空名单算有底稿。"""
  if prev is None:
    return False
  return not prev or 'dept' in prev[0]


def _specialty_name(row: dict) -> str:
  name = str(row.get('profession') or '').strip()
  return name if name in _SPECIALTIES else '其他'


def _senior_share_text(rows: list[dict]) -> str:
  """高级人数占人员总数。"""
  total = len(rows)
  if not total:
    return '—'
  return f'{level_counts(rows)["高级"] / total * 100:.1f}%'


def _new_people_text(rows: list[dict], prev_uids: set[str] | None) -> str:
  if prev_uids is None:
    return '—'
  n = 0
  for row in rows:
    uid = str(row.get('uid') or '').strip()
    if uid and uid not in prev_uids:
      n += 1
  return str(n)


def tenure_year_table_rows(rows: list[dict]) -> list[list]:
  """司龄分档。满 1/3/5 年进下一档。没填司龄的不进表，占比以表内人数为分母。"""
  counts = [0, 0, 0, 0]
  for row in rows:
    days = _tenure_day_count(row)
    if days is None:
      continue
    if days < 365:
      counts[0] += 1
    elif days < 365 * 3:
      counts[1] += 1
    elif days < 365 * 5:
      counts[2] += 1
    else:
      counts[3] += 1
  total = sum(counts)
  labels = ('1年以下', '1-3年', '3-5年', '5年以上')
  return [
    [label, n, f'{n / total * 100:.1f}%' if total else '—']
    for label, n in zip(labels, counts)
  ]


def _filled(value, fallback: str = '—') -> str:
  text = str(value or '').strip()
  return text or fallback


def _staff_sort_tuple(park: str, dept: str, profession: str, name: str) -> tuple:
  bucket = profession if profession in _SPECIALTIES else '其他'
  spec_i = (*_SPECIALTIES, '其他').index(bucket)
  slug = park_name_to_slug(park)
  dept_i, dept_norm = dept_sort_key(slug, dept)
  return (spec_i, profession, slug, dept_i, dept_norm, name)


def _roster_index(prev: list[dict]) -> dict[str, dict]:
  found: dict[str, dict] = {}
  for row in prev:
    uid = str(row.get('uid') or '').strip()
    if uid:
      found[uid] = row
  return found


def staff_move_tables(rows: list[dict], prev: list[dict] | None, *, with_park: bool) -> dict[str, list[list] | None]:
  """新增、变动、离退。没有带部门的底稿时三张表都是 None，页面写「—」。"""
  if not _roster_has_dept(prev):
    return {'joined': None, 'moved': None, 'left': None}
  previous = _roster_index(prev or [])
  current: dict[str, dict] = {}
  for row in rows:
    uid = str(row.get('uid') or '').strip()
    if uid:
      current[uid] = row
  joined = [row for uid, row in current.items() if uid not in previous]
  left = [row for uid, row in previous.items() if uid not in current]
  moved = []
  for uid, row in current.items():
    old = previous.get(uid)
    if not old:
      continue
    same = (
      _filled(row.get('dept')) == _filled(old.get('dept'))
      and _filled(row.get('profession')) == _filled(old.get('profession'))
      and _filled(row.get('park')) == _filled(old.get('park'))
    )
    if not same:
      moved.append((old, row))

  def _person_key(row: dict) -> tuple:
    return _staff_sort_tuple(
      str(row.get('park') or ''), str(row.get('dept') or ''),
      str(row.get('profession') or '').strip(), str(row.get('name') or ''))

  joined.sort(key=_person_key)
  left.sort(key=_person_key)
  moved.sort(key=lambda pair: _person_key(pair[1]))

  def _person_line(row: dict) -> list:
    line = [
      _filled(row.get('profession'), '未填'),
      _filled(row.get('dept'), '未填部门'),
      _filled(row.get('name')),
    ]
    if with_park:
      line = [_filled(row.get('park')), *line]
    return line

  def _move_line(old: dict, row: dict) -> list:
    old_park = _filled(old.get('park'))
    new_park = _filled(row.get('park'))
    park = new_park if old_park == new_park else f'{old_park} → {new_park}'
    line = [
      _filled(row.get('name')),
      _filled(old.get('dept'), '未填部门'),
      _filled(row.get('dept'), '未填部门'),
      _filled(old.get('profession'), '未填'),
      _filled(row.get('profession'), '未填'),
    ]
    if with_park:
      line = [park, *line]
    return line

  return {
    'joined': [_person_line(row) for row in joined],
    'moved': [_move_line(old, row) for old, row in moved],
    'left': [_person_line(row) for row in left],
  }


def _move_block(title: str, headers: list[str], body: list[list] | None) -> str:
  if body is None:
    inner = '<p>—</p>'
  elif not body:
    inner = '<p>无</p>'
  else:
    inner = _table(headers, body)
  return f'<h3>{title}</h3>{inner}'


def overview_html(rows: list[dict], cert_rate: str, prev_roster: list[dict] | None, *,
                  with_park: bool = False) -> str:
  """第一章前的总览。人员总数含其他专业；持证率与第 1 章相同。"""
  prev_uids = None
  if prev_roster is not None:
    prev_uids = {str(row.get('uid') or '').strip() for row in prev_roster if str(row.get('uid') or '').strip()}
  cards = ''.join((
    _card('人员总数', str(len(rows)), '全部在册人员'),
    _card('专业持证率', cert_rate, '持专业证人数 / 在册人数'),
    _card('高级占比', _senior_share_text(rows), '占人员总数'),
    _card('平均司龄', average_tenure(rows), '空值不计入'),
  ))
  groups: dict[str, list[dict]] = {name: [] for name in (*_SPECIALTIES, '其他')}
  for row in rows:
    groups[_specialty_name(row)].append(row)
  body = [
    [name, len(people), average_tenure(people), _new_people_text(people, prev_uids)]
    for name, people in groups.items()
  ]
  table = _table(['专业', '人数', '平均司龄', '新增人员'], body)
  year_table = _table(['入职年限', '人数', '占比'], tenure_year_table_rows(rows))
  moves = staff_move_tables(rows, prev_roster, with_park=with_park)
  person_headers = ['专业', '部门', '姓名']
  move_headers = ['姓名', '原部门', '现部门', '原专业', '现专业']
  if with_park:
    person_headers = ['园区', *person_headers]
    move_headers = ['园区', *move_headers]
  return (
    f'<div class="kpi-grid">{cards}</div>{table}'
    f'<h3>1.1 员工年份统计</h3>{year_table}'
    + _move_block('1.2 新增员工统计', person_headers, moves['joined'])
    + _move_block('1.3 员工变动统计', move_headers, moves['moved'])
    + _move_block('1.4 离退员工统计', person_headers, moves['left'])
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
               failed_profiles: int, with_park: bool,
               prev_rows: list[dict] | None = None,
               hukou_rows: list[dict] | None = None,
               hukou_map: str = '',
               politics_chart: str = '',
               education_chart: str = '',
               level_chart: str = '',
               prev_roster: list[dict] | None = None) -> str:
  del changes, has_prev  # 2.1 直接用上一份快照重算，避免和在册口径不一致
  # 户籍用全部在册人员。没单独传入时，退回本章过滤前的名单。
  hukou_source = list(rows if hukou_rows is None else hukou_rows)
  rows = rows_in_report(rows)
  total = len(rows)
  certified = sum(1 for row in rows if _holds_professional_cert(row))
  rate = f'{certified / total * 100:.1f}%' if total else '—'
  if not prev_rows:
    new_label, new_sub = '—', '首份快照，不做对比'
  else:
    new_n = sum(
      1 for row in _diff_cert_pairs(rows, rows_in_report(prev_rows))
      if row.get('change') == '新登记')
    new_label, new_sub = str(new_n), '相较上一份快照'
  cards = ''.join((
    _card('在册人数', str(total), '本次快照'),
    _card('持专业证人数', str(certified), '持有至少一个专业证书'),
    _card('持专业证率', rate, '持专业证人数 / 在册人数'),
    _card('新登记', new_label, new_sub),
  ))
  if with_park:
    scope_headers = ['园区', '人数', '持专业证人数', '持专业证率']
    scope_rows = [
      [item['park'], item['n'], item['certified'], item['rate']]
      for item in park_summary(rows)
    ]
    scope_empty = '<p>没有园区数据。</p>'
  else:
    scope_headers = ['部门', '人数', '持专业证人数', '持专业证率']
    scope_rows = [
      [item['dept'], item['n'], item['certified'], item['rate']]
      for item in dept_summary(rows, with_park=False)
    ]
    scope_empty = '<p>没有部门数据。</p>'
  scope_html = _table(scope_headers, scope_rows) if scope_rows else scope_empty
  scope_title = '2.2 园区持证信息' if with_park else '2.2 部门持证信息'
  type_table = specialty_cert_type_table_rows(rows)
  fail_note = f'有 {failed_profiles} 人的档案没有取到，这些人的证书按空计。' if failed_profiles else ''
  sections = [
    ('总览', overview_html(hukou_source, rate, prev_roster, with_park=with_park)),
    ('专业持证统计', week_change_html(rows, prev_rows, with_park=with_park)
     + f'<h3>{scope_title}</h3><div class="kpi-grid">{cards}</div>{scope_html}'
     + level_section_html(rows, with_park=with_park, chart=level_chart)),
    ('专业与证书统计', specialty_kpi_html(rows, prev_rows) + _cert_type_table_html(type_table)),
    ('政治面貌与学历统计', profile_section_html(
      politics_file=politics_chart, education_file=education_chart)),
    ('员工户籍信息统计', hukou_section_html(
      hukou_source, with_park=with_park, map_file=hukou_map)),
  ]
  appendix_links = (
    ('sec-appendix-nonprof', '附录　非专业证人员'),
    ('sec-appendix-nocert', '附录　无证书人员'),
  )
  body = ['<div class="cover">',
          '<h1>人员信息报告</h1>',
          f'<p class="subtitle">{_e(" · ".join(x for x in (scope_label, period_label) if x))}</p>',
          f'<p class="meta"><span class="gen">{_e(generated_at)}</span></p>',
          '</div>',
          '<nav class="toc"><p class="toc-title">目录</p><ul>',
          ''.join(f'<li><a href="#sec-{i}">{i}. {_e(title)}</a></li>'
                  for i, (title, _) in enumerate(sections, 1)),
          ''.join(f'<li><a href="#{anchor}">{_e(title)}</a></li>'
                  for anchor, title in appendix_links),
          '</ul></nav>']
  for i, (title, html) in enumerate(sections, 1):
    body.append(f'<div class="section" id="sec-{i}"><h2>{i}. {_e(title)}</h2>{html}</div>')
  notes = (
    '第 2、3 章和附录的统计范围：指定楼宇部门 + 供配电/制冷/智能化专业。'
    '第 1 章人员总数含其他专业和职能部门。专业持证率与第 2 章相同。'
    '平均司龄是全部在册人员的平均，没填的不计入。'
    '1.1 按司龄分 1 年以下、1-3 年、3-5 年、5 年以上，含职能部门和其他专业。'
    '没填司龄的不进这张表。占比以表内人数为分母。'
    '1.2 是上一份全员底稿没有的人，1.4 是底稿有、这一份没有的人，1.3 是专业、部门或园区变了的人。'
    '底稿还没有部门时这三节写「—」。全国报告这三张表多一列园区。'
    '高级占比是高级人数占人员总数。'
    '新增人员是上一份全员底稿里没有的人；没有上一份底稿时写「—」。',
    '2.3 与 2.2 是同一批人。等级取档案职级，空和「无」都计入无。'
    '占比按高级、中级、初级、无的顺序，四项合计 100%。'
    '园区报告按部门列出，全国报告按园区列出。',
    '第 4、5 章统计取到的全部在册人员，含技术保障部等职能部门，不限专业。'
    '户口所在地归到省；写成市或县、且能对上地级市的，归到所属省。'
    '没填户口的人不画进地图，也不进省份排名。'
    '地图下的表只列人数最多的 10 个省。主要城市是该省人数最多的三个地级市，直辖市写区。'
    '只写了省名、没有市的人计入该省人数，不进主要城市。',
    '第 4 章政治面貌按档案归类，预备党员单独计。'
    '最高学历按博士、硕士、本科、大专、高中/中专、初中及以下归一。'
    '没填的计为未填。全国报告与园区报告一样，各出一张合计图。',
    '第 2 章卡片和部门表（全国为园区表）的持专业证，都是至少一张本专业允许大类的证。'
    '制冷证名含制冷、冷冻或空调，智能化证名含消防，也算本专业证；消防退伍证不算。',
    '第 3 章下表：专业证书=至少一张证属本专业允许大类；非专业证书=有证但无专业证；'
    '无证书=档案完全无有效证，且 workingYears 已满 8/12 年；'
    '不满 8 个月又无有效证的人不进在册人数、无证书人数和附录。workingYears 为空的仍统计。'
    '第三列是归一后的大类，不是小类。',
    '附录分非专业证人员、无证书人员；兼有专业证者不列出。'
    '排序：专业（供配电/制冷/智能化）→ 全国报告再按园区 → 部门（同第 2 章部门表）→ 司龄降序。',
    '司龄直接用档案 workingYears（单位：年）。1.5 显示为 1 年 6 个月。空值留空，不写成 0 年。',
    '同一人出现在多个部门时按 uid 只保留一条。',
    '2.1 比较上一份成功快照的在册人数、持专业证人数、持证率，以及三个专业的人数和持专业证人数。'
    '证书名称有增减时列出人员。换证、续期如果名称没变，不会出现。',
  )
  if fail_note:
    notes = (fail_note, *notes)
  body.append('<div class="section" id="sec-notes"><h2>口径</h2><ul>'
              + ''.join(f'<li>{_e(n)}</li>' for n in notes) + '</ul></div>')
  body.append(_appendix_html(rows, with_park=with_park))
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


# 整园取数（部门列表、人员列表）偶发登录失效。隔几秒再试，等旁边的报告把 token 写好。
# 单人档案失败仍在 _fetch_park 里跳过，不进这里。
_PARK_RETRY_DELAYS = (5, 15)


def _park_retryable(exc: Exception) -> bool:
  """平台短暂失败才重试。公司解析不到、园区不在清单里不重试。"""
  import httpx
  from service.query.mgmt.http import MgmtError

  if isinstance(exc, (MgmtError, httpx.TransportError)):
    return True
  return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500


async def _call_with_retry(what: str, fetch, *, delays: tuple[int, ...] = _PARK_RETRY_DELAYS,
                           sleep=asyncio.sleep):
  for attempt in range(len(delays) + 1):
    try:
      return await fetch()
    except Exception as exc:
      if attempt >= len(delays) or not _park_retryable(exc):
        raise
      delay = delays[attempt]
      logger.warning('%s 失败（%s: %s），%ds 后重试（第 %d/%d 次）',
                     what, type(exc).__name__, str(exc)[:200], delay,
                     attempt + 1, len(delays))
      await sleep(delay)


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
      part, part_failed = await _call_with_retry(
        f'人员报告取数 {item["name"]}',
        lambda item=item: _fetch_park(
          item['slug'], item['name'], item['kingdee'], user_id, today))
      rows.extend(part)
      failed += part_failed
    all_rows = dedupe_people(rows)
    scoped = filter_scope_rows(all_rows)
    if not all_rows:
      final_text = f'人员信息报告｜{scope_label}｜没有取到在册人员，未生成 PDF。'
      logger.info('人员报告无人 task=%s', task.task_id)
    else:
      key = preset_key('personnel', park, period)
      prev = load_snapshot(snapshot_path(key))
      prev_roster = load_roster(roster_path(key))
      changes, has_prev = diff_certs(scoped, prev)
      info = save_dataset(thread_id, 'mgmt.query_user_list', {'park': park}, all_rows,
                          dataset_name='personnel-report')
      dataset_id = info['dataset_id']
      ds_dir = load_dataset_dir(thread_id, dataset_id)
      map_name = ''
      map_path = ds_dir / 'hukou-map.png'
      if render_hukou_map(province_counts(all_rows), map_path):
        map_name = map_path.name
      politics_name = ''
      education_name = ''
      politics_path = ds_dir / 'politics-pie.png'
      education_path = ds_dir / 'education-bars.png'
      if render_politics_pie(politics_counts(all_rows), politics_path):
        politics_name = politics_path.name
      if render_education_bars(education_counts(all_rows), education_path):
        education_name = education_path.name
      level_name = ''
      level_path = ds_dir / 'level-donut.png'
      if render_level_donut(level_counts(rows_in_report(scoped)), level_path):
        level_name = level_path.name
      html = build_html(
        scoped, changes, has_prev=has_prev, prev_rows=prev or None,
        scope_label=scope_label, period_label=period_label,
        generated_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
        failed_profiles=failed, with_park=(park == 'nationwide'),
        hukou_rows=all_rows, hukou_map=map_name,
        politics_chart=politics_name, education_chart=education_name,
        level_chart=level_name, prev_roster=prev_roster)
      (ds_dir / 'report.html').write_text(html, encoding='utf-8')
      pdf_name = f'personnel-{period_key}.pdf'
      pdf_path = await render_pdf(ds_dir, pdf_name, css_extra=_TABLE_CSS)
      if not pdf_path.is_file():
        raise RuntimeError(f'PDF 未落盘：{pdf_name}')
      if scoped:
        save_snapshot(snapshot_path(key), scoped)
      save_roster(roster_path(key), all_rows)
      url = f'{_ARTIFACT_PREFIX}{thread_id}/{dataset_id}/{pdf_name}'
      artifacts = [url]
      final_text = (
        f'《人员信息报告》已生成（{scope_label}，{period_label}）。\n'
        f'在册 {len(scoped)} 人，户籍统计 {len(all_rows)} 人。\n'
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
