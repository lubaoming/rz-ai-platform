"""人员报告：证书别名 → 大类/小类；按专业判断专业证/非专业证。"""

from __future__ import annotations

import re

_CERT_SPLIT = re.compile(r'[、,，;；/|]+')

def normalize_cert(name: str) -> str:
  return re.sub(r'\s+', '', str(name or '')).strip()

def split_certs(text: str) -> list[str]:
  seen: list[str] = []
  for part in _CERT_SPLIT.split(str(text or '')):
    name = normalize_cert(part)
    if name and name not in seen:
      seen.append(name)
  return seen


ALLOWED_MAJORS: dict[str, frozenset[str]] = {
  '供配电': frozenset({'电工特种作业', '电工职业技能'}),
  '制冷': frozenset({'制冷空调'}),
  '智能化': frozenset({'消防'}),
}

# 制冷专业：证名含这些词即算本专业证（别名表未覆盖的涉氨/冷冻/空调写法）。
_COLD_KEYWORDS = ('制冷', '冷冻', '空调')
_COLD_MAJOR = '制冷空调'
# 智能化专业：证名含「消防」即算本专业证。排除项（消防退伍证）即使含词也不算。
_FIRE_KEYWORD = '消防'
_FIRE_MAJOR = '消防'

_UNKNOWN_MINOR = '未识别证种'

_EXCLUDED_ALIASES = frozenset({
  '无', '无证书', '已报名制冷证考试', '消防退伍证',
})

_TAXONOMY: tuple[tuple[str, str, tuple[str, ...]], ...] = (
  ('电工特种作业', '低压电工作业', (
    '低压操作证', '低压电工', '低压电工作业', '低压电工作业操作证', '低压电工作业证',
    '低压电工证', '低压电工操作许可证', '低压电工操作证', '低压电工作证', '低压电工本',
    '低压电工证书', '低压电工工作证', '低压证',
  )),
  ('电工特种作业', '高压电工作业', (
    '高压操作证', '高压特种作业资格证', '高压特种作业资格证书', '高压电工', '高压电工作业',
    '高压电工作业操作证', '高压电工作业证', '高压电工作业资格证', '高压电工作证',
    '高压电工证', '高压电工证书', '高压电工工作证', '高压电工操作证', '高压证',
  )),
  ('电工特种作业', '电工进网作业许可', (
    '电工进网作业许可证', '高压电工入网证', '高压电工进网证', '高压电工进网许可证',
    '高压电工进网作业许可证',
  )),
  ('电工特种作业', '高处作业', ('高处作业证', '特种登高证')),
  ('电工特种作业', '高低压电工（原文未拆开）', ('高低压',)),
  ('电工职业技能', '电工中级（四级）', (
    '四级电工证', '电工四级', '电工四级证', '电工中级', '电工中级证', '中级电工证',
    '电工中级证书', '中级电工证书', '中级电工资质证', '维修电工中级证', '维修电工四级',
    '电工维修中级证', '维修电工四级证',
  )),
  ('电工职业技能', '电工高级（三级）', (
    '三级电工证', '电工三级', '电工三级证', '高级电工', '高级电工证', '高级电工维修证',
    '高级维修电工证',
  )),
  ('电工职业技能', '电工初级（五级）', ('电工初级证书',)),
  ('电工职业技能', '电工（等级不详）', ('电工', '电工证',)),
  ('电工职业技能', '维修电工中级（四级）', ('中级维修电工',)),
  ('电工职业技能', '维修电工高级（三级）', ('维修电工三级证', '高级维修电工',)),
  ('电工职业技能', '维修电工（等级不详）', ('维修电工', '维修电工证', '维修操作作业',)),
  ('电工职业技能', '维修电工技师', ('电气维修高级技师',)),
  ('电工职业技能', '电气自动化中级', ('电气自动化中级技术证',)),
  ('制冷空调', '制冷与空调设备运行操作', (
    '制冷与空调作业', '制冷与空调作业证', '制冷与空调作业资格证',
    '制冷与空调设备运行操作作业', '制冷与空调设备运行操作作业证',
    '制冷与空调设备运行操作证', '制冷与空调运行资格证',
  )),
  ('制冷空调', '制冷与空调设备安装修理', (
    '制冷与空调设备安装修理作业证', '制冷安装与维修操作证', '空调设备安装修理作业操作证',
    '空调设备运行与操作',
  )),
  ('制冷空调', '涉氢制冷设备运行', (
    '涉氢制冷作业', '涉氢制冷作业证', '涉氢制冷设备运行',
    '涉氢制冷设备运行维护操作作业证',
  )),
  ('制冷空调', '制冷设备维修工', (
    '冷中级', '制冷专业维修工', '制冷工四级', '制冷空调系统安装维修中级',
    '制冷空调设备维修工三级证', '制冷设备维修工五级', '制冷设备维修本中级',
  )),
  ('制冷空调', '制冷作业（等级不详）', (
    '制冷', '制冷操作证', '制冷证', '制冷作业证', '特种制冷作业',
  )),
  ('焊接', '焊接与热切割作业', (
    '焊工操作证', '焊接与热切割作业证', '焊工证', '焊接与热切割作业',
  )),
  ('焊接', '焊工职业技能', ('四级焊工证', '电焊工五级', '中级电焊工资格证',)),
  ('消防', '消防设施操作员初级（五级）', (
    '建筑消防员五级证', '建（构）筑物消防员五级', '建（构）筑物消防员（五级）',
    '消防设施操作证五级（结业证）', '初级消防员操作证', '初级消防设施操作员',
    '消防员初级职业技能鉴定', '消防设施操作员初级', '消防设施操作员五级',
    '消防设施操作员五级证书', '消防设施操作员证五级', '建（构）筑物消防员五级证书',
  )),
  ('消防', '消防设施操作员中级（四级）', (
    '中级消防操作员', '中级消防设施操作员', '消防设施操作员中级证',
    '中级消防员操作证', '中级消防操作员证', '消防设施操作员四级（结业证）',
  )),
  ('消防', '消防设施监控操作', (
    '中级消防设施监控操作员', '消防设施监控操作证',
  )),
  ('消防', '消防设施操作员（等级不详）', (
    '建（构）筑物消防员', '消防设施操作员', '建构筑消防员证', '建构筑物消防员证',
    '建（构）筑物消防员证', '消防设施操作证', '消防设施操作职业证',
  )),
  ('消防', '注册消防工程师', ('注册消防工程师',)),
  ('数据中心与弱电', 'Uptime AOS', (
    'AOS', 'AOS证', 'AOS认证', 'AOS证书', 'UPtimeAOS',
  )),
  ('数据中心与弱电', 'Uptime AOP', ('AOP', 'AOP证', 'UPtimeAOP',)),
  ('数据中心与弱电', 'Uptime ATD', ('ATD证',)),
  ('数据中心与弱电', '网络工程师', (
    '网络工程师', '网络工程师证', '网络应用工程师', 'H3cNE认证工程师',
    'H3c认证网络工程师',
  )),
  ('数据中心与弱电', '机房建设与运维', ('机房建设与运维管理',)),
  ('数据中心与弱电', '建筑信息模型技术员', ('中级建筑信息模型技术员证',)),
  ('数据中心与弱电', '信息安全管理员', ('网络与信息安全管理员',)),
  ('数据中心与弱电', '智能建筑弱电工程师', ('智能建筑弱电工程师',)),
  ('计算机与办公', 'CAD制图', (
    'CAD中级', 'CAD二级证书', 'CAD证', 'CAD证书', '中级CAD证', 'CAD制图证', 'cad',
  )),
  ('计算机与办公', '计算机等级', (
    '计算机', '计算机国家职业资格四级证', '计算机一级', '计算机一级B证书',
    '计算机设计与绘图资格证', '计算机设计与绘图', '计算机绘图师证',
  )),
  ('计算机与办公', '办公自动化', (
    '信息化办公证', '信息化办公', '高级文秘及办公自动化',
  )),
  ('计算机与办公', '普通话等级', (
    '普通话二级甲等', '普通话一级乙等', '普通话二级甲等证',
  )),
  ('计算机与办公', 'MO认证工程师', ('MO认证工程师',)),
  ('计算机与办公', 'CEAC', ('ceac',)),
  ('职称与建造', '助理工程师', (
    '初级助理工程师', '助理工程师证', '助理工程师', '助理工程师证书',
    '机械助理工程师证书',
  )),
  ('职称与建造', '中级工程师', (
    '中级工程师', '中级工程师（电气工程及其自动化专业）', '机电工程师',
  )),
  ('职称与建造', '建造师', ('二级建造师', '建造师',)),
  ('职称与建造', '职业资格（工种不详）', ('中级技能职业资格证书',)),
  ('安全管理', '特种设备安全管理人员', (
    '特种设备安全管理人员', '特种设备安全管理员证', '特种设备安全管理员',
  )),
  ('安全管理', '安全生产管理人员', (
    '安全生产管理人员证书', '安全管理人员', '安全员证',
  )),
  ('其他工种', '叉车司机', ('叉车司机', '叉车证',)),
  ('其他工种', '变电站值班员', ('变电站值班员', '变电站值班员高级证书',)),
  ('其他工种', '车工', (
    '车工三级', '车工三级证', '车工四级', '车工四级证', '车工四级证书',
    '中级车工证', '高级数控车工证',
  )),
  ('其他工种', '钳工', (
    '机修钳工初级', '钳工', '钳工证', '装配钳工中级证',
  )),
  ('其他工种', '体系内审员', (
    '能源管理体系内审员审核员证书', '质量管理体系内审员资格培训证书',
  )),
  ('其他工种', '化学检验员', ('化学检测员证', '化学检验员五级',)),
  ('其他工种', '锅炉工', (
    '燃油燃气锅炉工', '锅炉运行值班员证', '涉案制冷锅炉',
  )),
  ('其他工种', '电子装接、无线电调试', (
    '电子装接工三级', '电子设备装接工四级', '无线电装配工技能证书', '无线电调试工作证',
    '电子仪器', '电子设备装接工四级',
  )),
  ('其他工种', '管道工', ('管道工中级岗位证书',)),
  ('其他工种', '数控', ('数控初级',)),
  ('其他工种', '汽车维修工', ('汽车维修工四级',)),
  ('其他工种', '可编程序控制系统设计', ('可编程序控制系统设计',)),
  ('其他工种', '单板滑雪社会体育指导员', ('单板滑雪社会体育指导员',)),
  ('其他工种', '仪表装调工', ('仪表装调工',)),
  ('其他工种', '货车检修工', ('货车检修证4级',)),
  ('其他工种', '通信电力机务员', ('通信电力机务员证',)),
)

_ALIAS_MAP: dict[str, tuple[str, str]] = {}
_MAJOR_RANK: dict[str, int] = {}
for _major, _minor, _aliases in _TAXONOMY:
  if _major not in _MAJOR_RANK:
    _MAJOR_RANK[_major] = len(_MAJOR_RANK)
  for _alias in _aliases:
    _ALIAS_MAP[normalize_cert(_alias)] = (_major, _minor)
_MAJOR_RANK[_UNKNOWN_MINOR] = len(_MAJOR_RANK)


def order_majors(majors: list[str]) -> list[str]:
  """大类按别名表出现顺序，未识别放最后。"""
  return sorted(set(m for m in majors if m), key=lambda name: (_MAJOR_RANK.get(name, 999), name))


def resolve_cert_label(raw: str) -> tuple[str, str] | None:
  key = normalize_cert(raw)
  if not key or key in _EXCLUDED_ALIASES:
    return None
  hit = _ALIAS_MAP.get(key)
  if hit:
    return hit
  return ('', _UNKNOWN_MINOR)


def _keyword_cert(raw: str, words: tuple[str, ...]) -> bool:
  """排除项（报名未取证、消防退伍证等）即使含关键词也不算。"""
  key = normalize_cert(raw)
  if not key or key in _EXCLUDED_ALIASES:
    return False
  return any(word in key for word in words)


def _cold_keyword_cert(raw: str) -> bool:
  return _keyword_cert(raw, _COLD_KEYWORDS)


def _fire_keyword_cert(raw: str) -> bool:
  return _keyword_cert(raw, (_FIRE_KEYWORD,))


def analyze_person_certs(profession: str, certs_text: str) -> dict:
  allowed = ALLOWED_MAJORS.get(profession, frozenset())
  pro_minors: list[str] = []
  nonpro_minors: list[str] = []
  pro_majors: list[str] = []
  nonpro_majors: list[str] = []
  has_any = False
  for raw in split_certs(certs_text):
    resolved = resolve_cert_label(raw)
    if profession == '制冷' and _cold_keyword_cert(raw):
      if resolved and resolved[0] == _COLD_MAJOR:
        major, minor = resolved
      else:
        major, minor = _COLD_MAJOR, _COLD_MAJOR
    elif profession == '智能化' and _fire_keyword_cert(raw):
      if resolved and resolved[0] == _FIRE_MAJOR:
        major, minor = resolved
      else:
        major, minor = _FIRE_MAJOR, _FIRE_MAJOR
    elif resolved is None:
      continue
    else:
      major, minor = resolved
    has_any = True
    major_label = major or _UNKNOWN_MINOR
    if major in allowed:
      if minor not in pro_minors:
        pro_minors.append(minor)
      if major_label not in pro_majors:
        pro_majors.append(major_label)
    else:
      if minor not in nonpro_minors:
        nonpro_minors.append(minor)
      if major_label not in nonpro_majors:
        nonpro_majors.append(major_label)
  if pro_minors:
    bucket = 'professional'
  elif has_any:
    bucket = 'non_professional'
  else:
    bucket = 'no_cert'
  return {
    'bucket': bucket,
    'pro_minors': pro_minors,
    'nonpro_minors': nonpro_minors,
    'pro_majors': order_majors(pro_majors),
    'nonpro_majors': order_majors(nonpro_majors),
  }


def classify_person_bucket(profession: str, certs_text: str) -> str:
  return analyze_person_certs(profession, certs_text)['bucket']
