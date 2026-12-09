"""人员报告范围：楼宇部门白名单 + 三大专业过滤。"""

from __future__ import annotations

import re

from service.scheduled_task.report_templates import PARKS

_SPECIALTY_PROFESSIONS = frozenset({'供配电', '制冷', '智能化'})

# 顺序即第 2 章部门排序：先 A 后 B，人数为 0 的楼不补行。
_DEPT_ORDER: dict[str, tuple[str, ...]] = {
  '廊坊': tuple(
    [f'廊坊A{n}' for n in range(1, 19)]
    + [f'廊坊B1M{n}' for n in range(1, 5)],
  ),
  '平湖': (
    '平湖A1分部', '平湖A2分部', '平湖B1分部M1', '平湖B1分部M3M4', '平湖D2分部',
  ),
  '惠州': ('惠州A2', '惠州A3'),
  '佛山': ('佛山A1', '佛山A2', '佛山A3'),
  '重庆': ('重庆A1', '重庆A2'),
}


def _normalize_dept(dept: str) -> str:
  return re.sub(r'\s+', '', str(dept or '')).strip()


def _dept_aliases(park_slug: str, canonical: str) -> frozenset[str]:
  """白名单全称与综合管理里的短名互通。

  档案部门常见「A18分部」「B1M2分部」，清单写的是「廊坊A18」。
  只做整串相等，避免 A1 吃进 A10。
  """
  norm = _normalize_dept(canonical)
  names = {norm}
  rest = norm[len(park_slug):] if norm.startswith(park_slug) else norm
  if rest.startswith('园区'):
    rest = rest[2:]
  if not rest:
    return frozenset(names)
  stems = {rest}
  if rest.endswith('分部'):
    stems.add(rest[:-2])
  else:
    stems.add(rest + '分部')
  for stem in stems:
    if stem:
      names.add(stem)
      names.add(park_slug + stem)
  return frozenset(names)


_ORDERED_ALIASES: dict[str, tuple[frozenset[str], ...]] = {
  slug: tuple(_dept_aliases(slug, name) for name in names)
  for slug, names in _DEPT_ORDER.items()
}

_DEPT_ALIASES: dict[str, frozenset[str]] = {
  slug: frozenset().union(*groups) for slug, groups in _ORDERED_ALIASES.items()
}


def park_name_to_slug(park_name: str) -> str:
  name = str(park_name or '').strip()
  for item in PARKS:
    if name == item['name']:
      return item['slug']
  for item in PARKS:
    if item['slug'] in name:
      return item['slug']
  return ''


def dept_sort_key(park_slug: str, dept: str) -> tuple[int, str]:
  """楼号顺序。对不上白名单的排到最后。"""
  norm = _normalize_dept(dept)
  for index, aliases in enumerate(_ORDERED_ALIASES.get(park_slug, ())):
    if norm in aliases:
      return (index, norm)
  return (10_000, norm)


def dept_in_building_scope(park_slug: str, dept: str) -> bool:
  allowed = _DEPT_ALIASES.get(park_slug)
  if not allowed:
    return False
  return _normalize_dept(dept) in allowed


def filter_scope_rows(rows: list[dict]) -> list[dict]:
  out: list[dict] = []
  for row in rows:
    if (row.get('profession') or '') not in _SPECIALTY_PROFESSIONS:
      continue
    slug = park_name_to_slug(row.get('park') or '')
    if not slug or not dept_in_building_scope(slug, row.get('dept') or ''):
      continue
    out.append(row)
  return out