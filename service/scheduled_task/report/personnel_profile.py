"""人员报告第 4 章：全部在册人员的政治面貌（饼图）和最高学历（条形图）。

和第 3 章同一批人。没填的计为「未填」，两项合计都等于人数。
"""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path

from service.scheduled_task.report.personnel_scope import dept_sort_key, park_name_to_slug
from service.scheduled_task.report.render import _e, _table
from service.scheduled_task.report_templates import PARKS

logger = logging.getLogger(__name__)

_BLANK = '未填'

# 先命中更具体的写法。预备党员含「党员」，博士研究生含「研究生」，大学专科含「大学」。
_POLITICS_ALIASES: tuple[tuple[str, str], ...] = (
  ('中共预备党员', '中共预备党员'),
  ('预备党员', '中共预备党员'),
  ('中共党员', '中共党员'),
  ('共产党员', '中共党员'),
  ('党员', '中共党员'),
  ('共青团员', '共青团员'),
  ('团员', '共青团员'),
  ('群众', '群众'),
  ('民革', '民主党派'),
  ('民盟', '民主党派'),
  ('民建', '民主党派'),
  ('民进', '民主党派'),
  ('农工党', '民主党派'),
  ('致公党', '民主党派'),
  ('九三学社', '民主党派'),
  ('台盟', '民主党派'),
  ('民主党派', '民主党派'),
  ('无党派', '无党派人士'),
)

_EDU_ALIASES: tuple[tuple[str, str], ...] = (
  ('博士', '博士'),
  ('硕士', '硕士'),
  ('研究生', '硕士'),
  ('本科', '本科'),
  ('专科', '大专'),
  ('大专', '大专'),
  ('高职', '大专'),
  ('大学', '本科'),
  ('高中', '高中/中专'),
  ('职高', '高中/中专'),
  ('中专', '高中/中专'),
  ('中技', '高中/中专'),
  ('技校', '高中/中专'),
  ('初中', '初中及以下'),
  ('小学', '初中及以下'),
)

_EDU_ORDER = ('博士', '硕士', '本科', '大专', '高中/中专', '初中及以下')

# 扇区 / 条形各用一色。未填固定灰色，不进这张表。
_SLICE_COLORS = (
  '#4C8DFF', '#1B7A45', '#3D4C7A', '#7EC8E3', '#F5C542',
  '#E07A5F', '#7B6CF6', '#2A9D8F',
)
_BLANK_COLOR = '#C5CDD6'

_GRADES = ('高级', '中级', '初级', '无')
_GRADE_NUMBERS = {'1': '初级', '2': '中级', '3': '高级'}
# 图例顺序跟参考图一致：无、初级、中级、高级。
_GRADE_DONUT = (
  ('无', '#4C8DFF'),
  ('初级', '#2EC4B6'),
  ('中级', '#F5C542'),
  ('高级', '#F08A24'),
)
_PARK_ORDER = {item['name']: index for index, item in enumerate(PARKS)}


def _clean(text) -> str:
  raw = str(text or '').strip()
  if not raw or raw.lower() in ('null', 'none', '无', '—', '-', '暂无'):
    return _BLANK
  return ''.join(raw.split())


def _label_of(text, aliases: tuple[tuple[str, str], ...]) -> str:
  compact = _clean(text)
  if compact == _BLANK:
    return _BLANK
  for alias, label in aliases:
    if alias in compact:
      return label
  return compact


def politics_of(text) -> str:
  return _label_of(text, _POLITICS_ALIASES)


def education_of(text) -> str:
  return _label_of(text, _EDU_ALIASES)


def _ranked(rows: list[dict], field: str, classify) -> list[tuple[str, int]]:
  counts: Counter[str] = Counter(classify(row.get(field)) for row in rows)
  blank = counts.pop(_BLANK, 0)
  items = sorted(((name, n) for name, n in counts.items() if n), key=lambda item: (-item[1], item[0]))
  if blank:
    items.append((_BLANK, blank))
  return items


def politics_counts(rows: list[dict]) -> list[tuple[str, int]]:
  """人数从多到少，未填放最后。"""
  return _ranked(rows, 'politics', politics_of)


def education_counts(rows: list[dict]) -> list[tuple[str, int]]:
  """学历从高到低。对不上档位的原文排在固定档之后、未填之前。人数为 0 的档不画。"""
  counts: Counter[str] = Counter(education_of(row.get('education')) for row in rows)
  items: list[tuple[str, int]] = []
  for name in _EDU_ORDER:
    n = counts.pop(name, 0)
    if n:
      items.append((name, n))
  blank = counts.pop(_BLANK, 0)
  rest = sorted(((name, n) for name, n in counts.items() if n), key=lambda item: (-item[1], item[0]))
  items.extend(rest)
  if blank:
    items.append((_BLANK, blank))
  return items


def grade_of(raw) -> str:
  """职级归到四档。空、无、认不出的都算无。不用 professionLevel。"""
  text = str(raw or '').strip()
  if text in _GRADE_NUMBERS:
    return _GRADE_NUMBERS[text]
  if text in ('高级', '中级', '初级'):
    return text
  return '无'


def level_counts(rows: list[dict]) -> dict[str, int]:
  counts: Counter[str] = Counter(grade_of(row.get('level')) for row in rows)
  return {name: counts.get(name, 0) for name in _GRADES}


def _share_text(counts: list[int]) -> str:
  """四档百分比，整数，合计 100。"""
  total = sum(counts)
  if total <= 0:
    return '—'
  raw = [count * 100 / total for count in counts]
  base = [int(value) for value in raw]
  left = 100 - sum(base)
  order = sorted(range(len(counts)), key=lambda i: (raw[i] - base[i], counts[i]), reverse=True)
  for index in range(left):
    base[order[index]] += 1
  return '/'.join(f'{value}%' for value in base)


def level_table_rows(rows: list[dict], *, with_park: bool) -> tuple[list[str], list[list]]:
  headers = ['园区' if with_park else '部门', '总人数', '高级', '中级', '初级', '无', '占比']
  groups: dict[str, list[dict]] = {}
  for row in rows:
    if with_park:
      name = str(row.get('park') or '').strip() or '未填园区'
    else:
      name = str(row.get('dept') or '').strip() or '未填部门'
    groups.setdefault(name, []).append(row)
  if with_park:
    names = sorted(groups, key=lambda name: (_PARK_ORDER.get(name, 999), name))
  else:
    slug = park_name_to_slug(rows[0].get('park') or '') if rows else ''
    names = sorted(groups, key=lambda name: dept_sort_key(slug, name))
  body = []
  for name in names:
    people = groups[name]
    counts = [sum(1 for row in people if grade_of(row.get('level')) == grade) for grade in _GRADES]
    body.append([name, len(people), *counts, _share_text(counts)])
  return headers, body


def level_section_html(rows: list[dict], *, with_park: bool, chart: str) -> str:
  headers, body = level_table_rows(rows, with_park=with_park)
  table = _table(headers, body) if body else '<p>没有人员。</p>'
  image = _chart(chart, '人员等级', 'level-donut')
  return f'<h3>2.3 人员等级统计</h3>{image}{table}'


def render_level_donut(counts: dict[str, int], dest: Path) -> bool:
  """环形图。颜色和中间总计不变，外侧用折线标名称、人数、占比。"""
  total = sum(counts.get(name, 0) for name, _color in _GRADE_DONUT)
  if total <= 0:
    return False
  try:
    import math

    plt = _pyplot()
    shown = [(name, counts.get(name, 0), color) for name, color in _GRADE_DONUT if counts.get(name, 0)]
    fig, ax = plt.subplots(figsize=(8.6, 5.2), dpi=140)
    wedges, _ = ax.pie(
      [count for _name, count, _color in shown], startangle=90,
      colors=[color for _name, _count, color in shown],
      wedgeprops={'width': 0.42, 'edgecolor': 'white', 'linewidth': 2})
    ax.text(0, 0.06, str(total), ha='center', va='center', fontsize=26, color='#1a1a1a')
    ax.text(0, -0.16, '总计', ha='center', va='center', fontsize=14, color='#5c6b7a')
    left: list[tuple] = []
    right: list[tuple] = []
    for wedge, (name, count, _color) in zip(wedges, shown):
      mid = math.radians((wedge.theta1 + wedge.theta2) / 2)
      x, y = math.cos(mid), math.sin(mid)
      text = f'{name}\n{count}人  {count / total * 100:.1f}%'
      (right if x >= 0 else left).append((y, text, x, y))
    _place_pie_labels(ax, right, 1, fontsize=14)
    _place_pie_labels(ax, left, -1, fontsize=14)
    ax.set_xlim(-2.15, 2.15)
    ax.set_ylim(-1.55, 1.55)
    ax.set_aspect('equal')
    ax.axis('off')
    fig.tight_layout(pad=0.2)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(dest, bbox_inches='tight', facecolor='white')
    plt.close(fig)
  except Exception:
    logger.exception('人员等级环形图绘制失败')
    return False
  return dest.is_file()


def profile_section_html(*, politics_file: str, education_file: str) -> str:
  return (
    '<h3>4.1 政治面貌</h3>' + _chart(politics_file, '政治面貌')
    + '<h3>4.2 学历统计</h3>' + _chart(education_file, '最高学历')
  )


def _chart(filename: str, alt: str, css: str = 'hukou-map') -> str:
  if filename:
    return f'<img class="{css}" src="{_e(filename)}" alt="{_e(alt)}"/>'
  return '<p>图没有生成。</p>'


def render_politics_pie(items: list[tuple[str, int]], dest: Path) -> bool:
  """饼图。名称、人数、占比写在圆外，细线指到扇区。"""
  total = sum(n for _, n in items)
  if total <= 0:
    return False
  try:
    import math

    plt = _pyplot()
    colors = _series_colors(items)
    fig, ax = plt.subplots(figsize=(8.6, 5.2), dpi=140)
    wedges, _ = ax.pie(
      [n for _, n in items], startangle=90, colors=colors,
      wedgeprops={'linewidth': 1.2, 'edgecolor': 'white'})
    left: list[tuple[float, str]] = []
    right: list[tuple[float, str]] = []
    for wedge, (name, count) in zip(wedges, items):
      mid = math.radians((wedge.theta1 + wedge.theta2) / 2)
      x, y = math.cos(mid), math.sin(mid)
      text = f'{name}\n{count}人  {count / total * 100:.1f}%'
      (right if x >= 0 else left).append((y, text, x, y))
    _place_pie_labels(ax, right, 1)
    _place_pie_labels(ax, left, -1)
    ax.set_xlim(-2.15, 2.15)
    ax.set_ylim(-1.55, 1.55)
    ax.set_aspect('equal')
    ax.axis('off')
    fig.tight_layout(pad=0.2)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(dest, bbox_inches='tight', facecolor='white')
    plt.close(fig)
  except Exception:
    logger.exception('政治面貌饼图绘制失败')
    return False
  return dest.is_file()


def _place_pie_labels(ax, rows: list[tuple], sign: int, fontsize: int = 11) -> None:
  """同一侧的标签按高度错开，避免小扇区的字叠在一起。"""
  if not rows:
    return
  gap = 0.34
  order = sorted(range(len(rows)), key=lambda i: rows[i][0])
  placed = [rows[i][0] for i in order]
  for i in range(1, len(placed)):
    if placed[i] - placed[i - 1] < gap:
      placed[i] = placed[i - 1] + gap
  overflow = placed[-1] - 1.25
  if overflow > 0:
    placed = [y - overflow for y in placed]
  underflow = -1.25 - placed[0]
  if underflow > 0:
    placed = [y + underflow for y in placed]
  for slot, index in enumerate(order):
    _y, text, x, y = rows[index]
    ax.annotate(
      text,
      xy=(x * 1.0, y * 1.0),
      xytext=(sign * 1.55, placed[slot]),
      ha='left' if sign > 0 else 'right', va='center', fontsize=fontsize, color='#243040',
      arrowprops={
        'arrowstyle': '-', 'color': '#8E99A4', 'lw': 0.8,
        'connectionstyle': 'angle,angleA=0,angleB=90',
      },
      annotation_clip=False,
    )


def render_education_bars(items: list[tuple[str, int]], dest: Path) -> bool:
  """横向条形。传入顺序的第一项画在最上面。"""
  if not items:
    return False
  try:
    plt = _pyplot()
    names = [name for name, _ in reversed(items)]
    values = [n for _, n in reversed(items)]
    fig_h = max(2.8, 0.55 * len(items) + 0.8)
    fig, ax = plt.subplots(figsize=(8.2, fig_h), dpi=140)
    ax.barh(names, values, color=_series_colors([(name, 1) for name in names]), height=0.62)
    ceiling = max(values) or 1
    for index, value in enumerate(values):
      ax.text(value + ceiling * 0.02, index, str(value), va='center', ha='left', fontsize=11, color='#102030')
    ax.set_xlim(0, ceiling * 1.18)
    ax.tick_params(axis='y', labelsize=12)
    ax.tick_params(axis='x', labelsize=10)
    for spine in ('top', 'right'):
      ax.spines[spine].set_visible(False)
    fig.tight_layout(pad=0.4)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(dest, bbox_inches='tight', facecolor='white')
    plt.close(fig)
  except Exception:
    logger.exception('学历条形图绘制失败')
    return False
  return dest.is_file()


def _series_colors(items: list[tuple[str, int]]) -> list[str]:
  colors = []
  used = 0
  for name, _count in items:
    if name == _BLANK:
      colors.append(_BLANK_COLOR)
      continue
    colors.append(_SLICE_COLORS[used % len(_SLICE_COLORS)])
    used += 1
  return colors


def _pyplot():
  import matplotlib
  matplotlib.use('Agg')
  import matplotlib.pyplot as plt
  from matplotlib import font_manager

  from config.settings import settings

  font_path = Path(getattr(settings, 'RZ_CJK_FONT', '') or '')
  if font_path.is_file():
    font_manager.fontManager.addfont(str(font_path))
    family = font_manager.FontProperties(fname=str(font_path)).get_name()
    plt.rcParams['font.family'] = family
  plt.rcParams['axes.unicode_minus'] = False
  return plt
