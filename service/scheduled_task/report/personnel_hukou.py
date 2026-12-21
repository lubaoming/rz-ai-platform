"""人员报告第 3 章：户口所在地归到省，画静态中国地图，并出部门或园区表。

第 1、2 章仍只看楼宇部门里的三个专业。这里用取数得到的全部在册人员，
含技术保障部等职能部门，也不限专业。没填户口的人计入人数和平均司龄，
不涂色、不进前三省份。
"""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path

from service.scheduled_task.report.personnel_scope import dept_sort_key, park_name_to_slug
from service.scheduled_task.report.render import _e, _table
from service.scheduled_task.report_templates import PARKS

logger = logging.getLogger(__name__)

_MAP_FILE = Path(__file__).resolve().parents[3] / 'assets' / 'maps' / 'china-provinces.json'

# 先看更长的写法，避免「吉林」吃掉别的词之前先命中「黑龙江」。
_PROVINCE_ALIASES: tuple[tuple[str, str], ...] = (
  ('新疆维吾尔自治区', '新疆'), ('广西壮族自治区', '广西'), ('宁夏回族自治区', '宁夏'),
  ('内蒙古自治区', '内蒙古'), ('西藏自治区', '西藏'),
  ('香港特别行政区', '香港'), ('澳门特别行政区', '澳门'),
  ('黑龙江省', '黑龙江'), ('内蒙古', '内蒙古'),
  ('北京市', '北京'), ('天津市', '天津'), ('上海市', '上海'), ('重庆市', '重庆'),
  ('河北省', '河北'), ('山西省', '山西'), ('辽宁省', '辽宁'), ('吉林省', '吉林'),
  ('江苏省', '江苏'), ('浙江省', '浙江'), ('安徽省', '安徽'), ('福建省', '福建'),
  ('江西省', '江西'), ('山东省', '山东'), ('河南省', '河南'), ('湖北省', '湖北'),
  ('湖南省', '湖南'), ('广东省', '广东'), ('海南省', '海南'), ('四川省', '四川'),
  ('贵州省', '贵州'), ('云南省', '云南'), ('陕西省', '陕西'), ('甘肃省', '甘肃'),
  ('青海省', '青海'), ('台湾省', '台湾'),
  ('黑龙江', '黑龙江'), ('北京', '北京'), ('天津', '天津'), ('河北', '河北'),
  ('山西', '山西'), ('辽宁', '辽宁'), ('吉林', '吉林'), ('上海', '上海'),
  ('江苏', '江苏'), ('浙江', '浙江'), ('安徽', '安徽'), ('福建', '福建'),
  ('江西', '江西'), ('山东', '山东'), ('河南', '河南'), ('湖北', '湖北'),
  ('湖南', '湖南'), ('广东', '广东'), ('广西', '广西'), ('海南', '海南'),
  ('重庆', '重庆'), ('四川', '四川'), ('贵州', '贵州'), ('云南', '云南'),
  ('西藏', '西藏'), ('陕西', '陕西'), ('甘肃', '甘肃'), ('青海', '青海'),
  ('宁夏', '宁夏'), ('新疆', '新疆'), ('台湾', '台湾'), ('香港', '香港'),
  ('澳门', '澳门'),
)

# 字符串里没有省名时，用地级市 / 自治州归省。按名字从长到短匹配。
_CITY_GROUPS: dict[str, str] = {
  '北京': '东城 西城 海淀 丰台 石景山 通州 顺义 昌平 大兴 房山 门头沟 怀柔 平谷 密云 延庆',
  '天津': '和平 河东 河西 南开 红桥 东丽 西青 津南 北辰 武清 宝坻 滨海 宁河 静海 蓟州',
  '河北': '石家庄 唐山 秦皇岛 邯郸 邢台 保定 张家口 承德 沧州 廊坊 衡水 雄安',
  '山西': '太原 大同 阳泉 长治 晋城 朔州 晋中 运城 忻州 临汾 吕梁',
  '内蒙古': '呼和浩特 包头 乌海 赤峰 通辽 鄂尔多斯 呼伦贝尔 巴彦淖尔 乌兰察布 兴安 锡林郭勒 阿拉善',
  '辽宁': '沈阳 大连 鞍山 抚顺 本溪 丹东 锦州 营口 阜新 辽阳 盘锦 铁岭 朝阳 葫芦岛',
  '吉林': '长春 吉林 四平 辽源 通化 白山 松原 白城 延边',
  '黑龙江': '哈尔滨 齐齐哈尔 鸡西 鹤岗 双鸭山 大庆 伊春 佳木斯 七台河 牡丹江 黑河 绥化 大兴安岭',
  '上海': '黄浦 徐汇 长宁 静安 普陀 虹口 杨浦 闵行 宝山 嘉定 浦东 金山 松江 青浦 奉贤 崇明',
  '江苏': '南京 无锡 徐州 常州 苏州 南通 连云港 淮安 盐城 扬州 镇江 泰州 宿迁',
  '浙江': '杭州 宁波 温州 嘉兴 湖州 绍兴 金华 衢州 舟山 台州 丽水',
  '安徽': '合肥 芜湖 蚌埠 淮南 马鞍山 淮北 铜陵 安庆 黄山 滁州 阜阳 宿州 六安 亳州 池州 宣城',
  '福建': '福州 厦门 莆田 三明 泉州 漳州 南平 龙岩 宁德',
  '江西': '南昌 景德镇 萍乡 九江 新余 鹰潭 赣州 吉安 宜春 抚州 上饶',
  '山东': '济南 青岛 淄博 枣庄 东营 烟台 潍坊 济宁 泰安 威海 日照 临沂 德州 聊城 滨州 菏泽',
  '河南': '郑州 开封 洛阳 平顶山 安阳 鹤壁 新乡 焦作 濮阳 许昌 漯河 三门峡 南阳 商丘 信阳 周口 驻马店 济源',
  '湖北': '武汉 黄石 十堰 宜昌 襄阳 鄂州 荆门 孝感 荆州 黄冈 咸宁 随州 恩施 仙桃 潜江 天门 神农架',
  '湖南': '长沙 株洲 湘潭 衡阳 邵阳 岳阳 常德 张家界 益阳 郴州 永州 怀化 娄底 湘西',
  '广东': '广州 韶关 深圳 珠海 汕头 佛山 江门 湛江 茂名 肇庆 惠州 梅州 汕尾 河源 阳江 清远 东莞 中山 潮州 揭阳 云浮',
  '广西': '南宁 柳州 桂林 梧州 北海 防城港 钦州 贵港 玉林 百色 贺州 河池 来宾 崇左',
  '海南': '海口 三亚 三沙 儋州 五指山 琼海 文昌 万宁 东方',
  '重庆': '万州 涪陵 渝中 大渡口 江北 沙坪坝 九龙坡 南岸 北碚 綦江 大足 渝北 巴南 黔江 长寿 江津 合川 永川 南川',
  '四川': '成都 自贡 攀枝花 泸州 德阳 绵阳 广元 遂宁 内江 乐山 南充 眉山 宜宾 广安 达州 雅安 巴中 资阳 阿坝 甘孜 凉山',
  '贵州': '贵阳 六盘水 遵义 安顺 毕节 铜仁 黔西南 黔东南 黔南',
  '云南': '昆明 曲靖 玉溪 保山 昭通 丽江 普洱 临沧 楚雄 红河 文山 西双版纳 大理 德宏 怒江 迪庆',
  '西藏': '拉萨 日喀则 昌都 林芝 山南 那曲 阿里',
  '陕西': '西安 铜川 宝鸡 咸阳 渭南 延安 汉中 榆林 安康 商洛',
  '甘肃': '兰州 嘉峪关 金昌 白银 天水 武威 张掖 平凉 酒泉 庆阳 定西 陇南 临夏 甘南',
  '青海': '西宁 海东 海北 黄南 海南州 果洛 玉树 海西',
  '宁夏': '银川 石嘴山 吴忠 固原 中卫',
  '新疆': '乌鲁木齐 克拉玛依 吐鲁番 哈密 昌吉 博尔塔拉 巴音郭楞 阿克苏 克孜勒苏 喀什 和田 伊犁 塔城 阿勒泰 石河子',
}

# 省名会误伤的写法，先于通用匹配。
_OVERRIDES: tuple[tuple[str, str], ...] = (
  ('海南藏族', '青海'),
  ('海南州', '青海'),
)

# 和省名、外省地级市撞车的区，只在已经确定省之后用来提「主要城市」。
_DISTRICTS: dict[str, str] = {
  '北京': '朝阳',
  '天津': '河北',
}

_CITIES: tuple[tuple[str, str], ...] = tuple(sorted(
  ((city, prov) for prov, text in _CITY_GROUPS.items() for city in text.split()),
  key=lambda item: len(item[0]),
  reverse=True,
))

_PARK_ORDER = {item['name']: index for index, item in enumerate(PARKS)}


def province_of(text) -> str | None:
  """户口所在地归到省。市、县能识别就归省；识别不了返回 None。"""
  raw = str(text or '').strip()
  if not raw or raw.lower() in ('null', 'none', '无', '—', '-', '暂无'):
    return None
  compact = ''.join(raw.split())
  for alias, short in _OVERRIDES:
    if alias in compact:
      return short
  best_len = 0
  hit: str | None = None
  for alias, short in _PROVINCE_ALIASES:
    if len(alias) > best_len and alias in compact:
      best_len = len(alias)
      hit = short
  if hit:
    return hit
  for city, short in _CITIES:
    if city in compact:
      return short
  return None


def city_of(text) -> str | None:
  """在已归省的前提下取地级市。直辖市取区。只写了省名时返回 None。"""
  prov = province_of(text)
  if not prov:
    return None
  compact = ''.join(str(text or '').split())
  aliases = sorted((alias for alias, short in _PROVINCE_ALIASES if short == prov), key=len, reverse=True)
  for alias in aliases:
    if alias in compact:
      compact = compact.replace(alias, '', 1)
      break
  for city in _cities_of(prov):
    if city in compact:
      return city
  return None


def _cities_of(prov: str) -> list[str]:
  names = f'{_CITY_GROUPS.get(prov, "")} {_DISTRICTS.get(prov, "")}'.split()
  return sorted(set(names), key=len, reverse=True)


def province_rank_rows(rows: list[dict], limit: int = 10) -> list[list]:
  """人数最多的省，最多 limit 行。没填市的人计入人数，不进主要城市。"""
  stats: dict[str, dict] = {}
  for row in rows:
    text = row.get('hukou')
    prov = province_of(text)
    if not prov:
      continue
    bucket = stats.setdefault(prov, {'n': 0, 'cities': Counter()})
    bucket['n'] += 1
    city = city_of(text)
    if city:
      bucket['cities'][city] += 1
  ranked = sorted(stats.items(), key=lambda item: (-item[1]['n'], item[0]))[:limit]
  body = []
  for index, (prov, info) in enumerate(ranked, 1):
    cities = sorted(info['cities'].items(), key=lambda item: (-item[1], item[0]))[:3]
    city_text = '、'.join(f'{name} {count}人' for name, count in cities) if cities else '—'
    body.append([index, prov, info['n'], city_text])
  return body


def province_counts(rows: list[dict]) -> dict[str, int]:
  counts: Counter[str] = Counter()
  for row in rows:
    name = province_of(row.get('hukou'))
    if name:
      counts[name] += 1
  return dict(counts)


def average_tenure(rows: list[dict]) -> str:
  """有司龄的人取平均。全空是「—」，不把空当成 0。"""
  from service.scheduled_task.report.personnel import tenure_from_working_years

  days = [
    row.get('tenure_days') for row in rows
    if isinstance(row.get('tenure_days'), int) and row.get('tenure_days') >= 0
  ]
  if not days:
    return '—'
  label, _ = tenure_from_working_years(sum(days) / len(days) / 365)
  return label or '—'


def top_province_text(rows: list[dict], n: int = 3) -> str:
  counts = province_counts(rows)
  if not counts:
    return '—'
  ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:n]
  return '、'.join(f'{name} {count}人' for name, count in ranked)


def hukou_summary(rows: list[dict], *, by: str) -> list[dict]:
  """by='dept' 园区报告；by='park' 全国报告。人数含未填户口的人。"""
  groups: dict[str, list[dict]] = {}
  for row in rows:
    if by == 'park':
      name = str(row.get('park') or '').strip() or '未填园区'
    else:
      name = str(row.get('dept') or '').strip() or '未填部门'
    groups.setdefault(name, []).append(row)
  items = []
  for name, people in groups.items():
    items.append({
      'name': name,
      'n': len(people),
      'tenure': average_tenure(people),
      'provinces': top_province_text(people),
      'park': str(people[0].get('park') or ''),
    })
  if by == 'park':
    items.sort(key=lambda item: (_PARK_ORDER.get(item['name'], 999), item['name']))
  else:
    items.sort(key=lambda item: (
      *dept_sort_key(park_name_to_slug(item['park']), item['name']), item['name']))
  return items


def hukou_section_html(rows: list[dict], *, with_park: bool, map_file: str) -> str:
  del with_park
  if map_file:
    image = f'<img class="hukou-map" src="{_e(map_file)}" alt="户口所在地"/>'
  else:
    image = '<p>地图没有生成。</p>'
  rank_body = province_rank_rows(rows)
  rank = _table(['排名', '省份', '人数', '主要城市'], rank_body) if rank_body else '<p>没有可归省的户口。</p>'
  return image + rank


def render_hukou_map(counts: dict[str, int], dest: Path) -> bool:
  """把各省人数画成 PNG。0 人的省不标文字。底图缺失或绘图失败返回 False。"""
  if not _MAP_FILE.is_file():
    logger.warning('户籍地图底图不存在：%s', _MAP_FILE)
    return False
  try:
    import json

    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.collections import PatchCollection
    from matplotlib.patches import Polygon as MplPolygon

    from config.settings import settings

    font_path = Path(getattr(settings, 'RZ_CJK_FONT', '') or '')
    if font_path.is_file():
      font_manager.fontManager.addfont(str(font_path))
      family = font_manager.FontProperties(fname=str(font_path)).get_name()
      plt.rcParams['font.family'] = family
    plt.rcParams['axes.unicode_minus'] = False

    data = json.loads(_MAP_FILE.read_text(encoding='utf-8'))
    vmax = max(counts.values(), default=0)
    patches = []
    colors = []
    labels: list[tuple[float, float, str, int]] = []
    for feature in data.get('features') or []:
      props = feature.get('properties') or {}
      short = province_of(props.get('name'))
      count = counts.get(short, 0) if short else 0
      geom = feature.get('geometry') or {}
      for ring in _exteriors(geom):
        if len(ring) < 3:
          continue
        patches.append(MplPolygon(ring, closed=True))
        colors.append(_fill(count if short else 0, vmax))
      if short and count:
        point = _label_point(props, geom)
        if point:
          labels.append((point[0], point[1], short, count))

    fig, ax = plt.subplots(figsize=(9.2, 7.4), dpi=140)
    if patches:
      ax.add_collection(PatchCollection(
        patches, facecolor=colors, edgecolor='#ffffff', linewidth=0.35))
    from matplotlib import patheffects
    stroke = [patheffects.withStroke(linewidth=3, foreground='white')]
    for x, y, short, count in labels:
      ax.text(x, y, f'{short}\n{count}', ha='center', va='center', fontsize=10,
              color='#102030', path_effects=stroke, zorder=5)
    ax.set_xlim(73, 135)
    ax.set_ylim(17, 54)
    ax.set_aspect('equal')
    ax.axis('off')
    fig.tight_layout(pad=0.2)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(dest, bbox_inches='tight', facecolor='white')
    plt.close(fig)
  except Exception:
    logger.exception('户籍地图绘制失败')
    return False
  return dest.is_file()


def _fill(count: int, vmax: int) -> str:
  if count <= 0 or vmax <= 0:
    return '#eef2f5'
  t = count / vmax
  light = (214, 230, 245)
  dark = (11, 58, 91)
  rgb = tuple(int(light[i] + (dark[i] - light[i]) * t) for i in range(3))
  return '#{:02x}{:02x}{:02x}'.format(*rgb)


def _exteriors(geom: dict):
  kind = geom.get('type')
  coords = geom.get('coordinates') or []
  if kind == 'Polygon':
    if coords:
      yield coords[0]
  elif kind == 'MultiPolygon':
    for poly in coords:
      if poly:
        yield poly[0]


def _label_point(props: dict, geom: dict) -> tuple[float, float] | None:
  for key in ('centroid', 'center'):
    point = props.get(key)
    if isinstance(point, (list, tuple)) and len(point) >= 2:
      try:
        lng, lat = float(point[0]), float(point[1])
      except (TypeError, ValueError):
        continue
      if lng and lat:
        return lng, lat
  xs: list[float] = []
  ys: list[float] = []
  for ring in _exteriors(geom):
    for pt in ring:
      if isinstance(pt, (list, tuple)) and len(pt) >= 2:
        xs.append(float(pt[0]))
        ys.append(float(pt[1]))
  if not xs:
    return None
  return sum(xs) / len(xs), sum(ys) / len(ys)
