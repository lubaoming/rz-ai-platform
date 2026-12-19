"""解读层两道闸的口径断言（纯 Python，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_narrate_guards`

覆盖：

1. **name_guard（机构名审计，只记日志）** —— 抽取 `X分部` / `X园区` / `X数据中心` /
   `X部` 形态的片段，与本章下发载荷里出现过的机构名比对，命中的由 `narrate.py`
   打 warning 留档，**不删句、不丢条目、不置空**。2026-10-30 撤下删除行为：起因事件
   （2026-10-29 园区级变更周报第 12 章 P0 的「B1M4 分部」「技术保障部」）复核后是误杀，
   两个名字都是该数据集里的真实部门，只是没进前 12 行表；删句在 24 份报告里误删 55 句
   真部门论述。故这里的断言只测**抽取与比对**的准确性，不测处置动作。
2. **meta_guard（缺数据 → 无法判断）** —— 同一句同时含缺失标记与推断标记才丢弃；
   只说「数据未提供 X」不带推断、或只说「无法评估」不带缺失标记，一律放行。

**不依赖任何外部数据/网络**。
"""

from service.scheduled_task.report import meta_guard, name_guard
from service.scheduled_task.report.narrate import (
  _action_system, _normalize_terms, _section_payload, _trim_extras, _trim_stats,
  _validate_section, _yearly_obj)
from service.scheduled_task.report.spec import (
  EVENT_MONTHLY_SPEC, EVENT_SPEC, EVENT_YEARLY_SPEC)


# ---------------- name_guard ----------------

def test_tokens_extracts_org_names():
  got = name_guard.tokens('A1分部与 B1M4分部、惠州A3分部、技术保障部均有滞留')
  assert {'A1分部', 'B1M4分部', '惠州A3分部', '技术保障部'} <= got, got


def test_tokens_skips_generic_prose_park_phrases():
  """纯中文「…园区」是泛称，不进 token —— 2026-10-30 实测一次生成误伤 4 句。

  「与其他园区」「单一园区」「无法展开园区」「但该园区」都不是机构名。
  """
  got = name_guard.tokens(
    '各园区级别构成数据缺失，无法对比廊坊园区与其他园区；按规则转为部门维度，'
    '共覆盖 12 个主要部门；无法展开园区间差异对比，本章仅基于单一园区统计范围。')
  assert not got, got


def test_tokens_skips_generic_words():
  """部门/部分/内部/各园区 这类通用词不是机构名（贪婪截取也不能算进去）。"""
  got = name_guard.tokens('各部门与部分专业在公司内部对比，各园区表现接近')
  assert not got, got


def test_tokens_tolerates_spaced_org_name():
  """2026-10-30 三份全国月报各误杀 3 句：模型写「A2 分部」，载荷是「A2分部」。"""
  got = name_guard.tokens('M2-304 机房单点高温 30 单，全部集中在 A2 分部')
  assert got == {'A2分部'}, got
  assert name_guard.violations('全部集中在 A2 分部', {'A2分部'}) == []
  assert name_guard.violations('全部集中在 A3 分部', {'A2分部'}) == ['A3分部']


def test_tokens_skips_bu_tail_prose():
  """「表明该分部」「反映两分部」「局部聚集」不是机构名。

  `部(?!分)` 只管后一个字，管不住把「分」吃进 body 的截法（该分部 → 表明该分 + 部）。
  """
  got = name_guard.tokens('A2 分部包揽前三，表明该分部机房整体存在散热问题')
  assert got == {'A2分部'}, got          # 只认真名，不把「表明该分部」当机构
  for text in ('与前一章形成差异，反映两分部故障表现不同',
               '头部几类集中在少数机房，说明风险分布呈现明显的局部聚集特征'):
    assert not name_guard.tokens(text), (text, name_guard.tokens(text))


def test_tokens_skips_sentence_shaped_park_tokens():
  """「66单占该园区」这类带量词/指点词的截取是句子，不是机构名。

  2026-10-30 全国事件周报 14 期共误杀 17 句，其中 8 句属于这一类。
  """
  for text in ('制冷专业 66单占该园区其他专业之和',
               '单点高温 49单远超该园区其余机房',
               '11单而其余四园区合计不足 3 单',
               '仅发生 1 级事件共 2 起，3.9% 的占比说明 1级事件的园区分布集中'):
    assert not name_guard.tokens(text), (text, name_guard.tokens(text))


def test_violations_allows_connective_joined_real_names():
  """「A2 及 A3 分部」两个真名连写：拆开后逐段比对，不该判编造。"""
  allowed = {'A2分部', 'A3分部'}
  assert name_guard.violations('A2及A3分部重复出现', allowed) == []
  # 拆开后有一段不在白名单 → 仍要拦（不能因为能拆就放行）
  bad = name_guard.violations('A2及B1M4分部', {'A2分部'})
  assert bad, bad


def test_allowed_from_payload_walks_nested():
  payload = {'本章数据': {'部门分布': [{'部门': 'A1分部'}, {'部门': '技术保障部'}],
                     '说明': {'园区': 'A3数据中心'}}}
  allowed = name_guard.allowed_from_payload(payload)
  assert {'A1分部', '技术保障部', 'A3数据中心'} <= allowed, allowed


def test_violations_flags_name_absent_from_payload():
  allowed = name_guard.allowed_from_payload({'部门分布': [{'部门': 'A1分部'}]})
  bad = name_guard.violations('重点解决 B1M4分部、A1分部及技术保障部的滞留问题', allowed)
  assert 'B1M4分部' in bad and '技术保障部' in bad, bad
  assert 'A1分部' not in bad, bad


def test_violations_allows_over_capture_suffix():
  """「由安全技术保障部」这类过度截取，只要以白名单名字结尾就放行。"""
  allowed = {'技术保障部'}
  assert name_guard.violations('由安全技术保障部牵头处置', allowed) == []
  # 反过来：白名单是「保障部」时，「技术保障部」也算合法（后缀匹配）
  assert name_guard.violations('技术保障部的单最多', {'保障部'}) == []


def test_filter_texts_drops_only_offending_items():
  allowed = {'A1分部'}
  kept, dropped = name_guard.filter_texts(
    ['A1分部的审批 P50 为 1.9 小时', 'B1M4分部积压最严重'], allowed)
  assert kept == ['A1分部的审批 P50 为 1.9 小时'], kept
  assert dropped and 'B1M4分部' in dropped[0][1], dropped


# ---------------- meta_guard ----------------

def test_meta_guard_drops_missing_then_cannot_conclude():
  text = '本章缺少审批与验收时长的分位数据，无法评估各环节的真实差异。'
  assert meta_guard.violations(text), text


def test_meta_guard_drops_second_real_case():
  text = '数据未提供各园区或各部门的级别构成对比，无法判断是否存在结构性问题。'
  assert meta_guard.violations(text), text


def test_meta_guard_drops_cannot_analyze_variant():
  """2026-10-30 实测漏网句：「无法分析」不在词表里就漏过去了。"""
  text = '由于数据未提供各园区或各部门的级别构成对比，无法分析廊坊园区内部的结构差异。'
  assert meta_guard.violations(text), text


def test_meta_guard_keeps_missing_without_conclusion():
  """只陈述「数据未提供某字段」、不下推断 —— 放行（宁可漏拦，不可误杀）。"""
  assert meta_guard.violations('数据未提供关闭时间戳，全流程口径不含关闭期。') == []


def test_meta_guard_keeps_conclusion_without_missing_marker():
  assert meta_guard.violations('审批 P50 为 1.9 小时，无法评估这一水平是否合理。') == []


def test_meta_guard_filter_reports_dropped_sentence():
  kept, dropped = meta_guard.filter_texts(
    ['紧急变更占比 9.5%，属正常水平。',
     '本章未提供分等级时效，无法比较各等级快慢。'])
  assert kept == ['紧急变更占比 9.5%，属正常水平。'], kept
  assert dropped and '本章未提供分等级时效' in dropped[0][0], dropped


# ---------------- 接入 _validate_section ----------------

def _chapter(text):
  return {'要点': [{'文本': text, '依据': ['F1']}]}


def test_validate_section_keeps_org_outside_payload():
  """载荷外机构名**只记日志、不丢句**（2026-10-30 撤下删除行为，起因事件是误杀）。"""
  data = _chapter('B1M4分部积压最严重，需重点解决。')
  out, dropped = _validate_section(data, [], {'F1'}, require_evidence=True,
                                   allowed_orgs={'A1分部'})
  assert out['要点'] == ['B1M4分部积压最严重，需重点解决。'] and dropped == 0, out


def test_validate_section_drops_meta_complaint():
  data = _chapter('本章缺少审批分位数据，无法评估时效。')
  out, dropped = _validate_section(data, [], {'F1'}, require_evidence=True,
                                   allowed_orgs=set())
  assert out['要点'] == [] and dropped == 1, out


def test_validate_section_keeps_allowed_org():
  data = _chapter('A1分部积压最严重，需重点解决。')
  out, dropped = _validate_section(data, [], {'F1'}, require_evidence=True,
                                   allowed_orgs={'A1分部'})
  assert out['要点'] == ['A1分部积压最严重，需重点解决。'] and dropped == 0, out


def test_validate_section_without_allowed_orgs_skips_guard():
  """`allowed_orgs=None` 表示该调用点没启用这道闸（老调用点行为不变）。"""
  data = _chapter('B1M4分部积压最严重。')
  out, dropped = _validate_section(data, [], {'F1'}, require_evidence=True)
  assert out['要点'] and dropped == 0, out


# ---------------- 月报 / 年度 周期角色载荷 ----------------

def test_trim_stats_period_keys_follow_stats_presence():
  """周期专属键只在 stats 真有对应键时输出 —— 周报摘要连键都不出现（逐字不变）。"""
  weekly = _trim_stats({'window': {'period': 'weekly'}, 'total': 3})
  for k in ('环比变化归因', '结构占比变化', '月内周次', '全年月度趋势',
            '季度汇总', '长期反复'):
    assert k not in weekly, (k, list(weekly))

  monthly = _trim_stats({
    'window': {'period': 'monthly'}, 'total': 5,
    'mom_decomp': {'cur_total': 5, 'prev_total': 3, 'delta': 2, 'dims': {}},
    'mix_shift': {'dims': {}}, 'week_metrics': {'series': {}, 'rates': {}},
  })
  assert monthly['环比变化归因']['cur_total'] == 5, monthly
  assert monthly['结构占比变化'] == {'dims': {}}, monthly
  assert monthly['月内周次'] == {'series': {}, 'rates': {}}, monthly
  for k in ('全年月度趋势', '季度汇总', '长期反复'):
    assert k not in monthly, k

  yearly = _trim_stats({
    'window': {'period': 'yearly'}, 'total': 9,
    'month_series': {'labels': []}, 'quarter_series': {'labels': []},
    'year_repeat': {'long_term': []},
  })
  assert yearly['全年月度趋势'] == {'labels': []}, yearly
  assert yearly['季度汇总'] == {'labels': []}, yearly
  assert yearly['长期反复'] == {'long_term': []}, yearly
  for k in ('环比变化归因', '结构占比变化', '月内周次'):
    assert k not in yearly, k


def test_section_payload_period_roles_and_wording():
  """周期专属角色载荷键 + 对比口径措辞（月报「本期 vs 上一期」/ 年度「本年 vs 去年」）。"""
  md = {'cur_total': 12, 'prev_total': 10, 'delta': 2, 'primary': '园区', 'dims': {}}
  monthly_stats = {
    'window': {'period': 'monthly', 'scope': '全国各园区'},
    'mom_decomp': md,
    'mix_shift': {'dims': {}},
    'week_metrics': {'series': {'labels': []}, 'rates': {}},
  }
  p = _section_payload(monthly_stats, {}, EVENT_MONTHLY_SPEC, 'mom_decomp')
  assert p['总量'] == 12 and p['上一期总量'] == 10 and p['环比变化归因'] == md, p
  assert p['统计范围'] == '全国各园区', p

  p = _section_payload(monthly_stats, {}, EVENT_MONTHLY_SPEC, 'mix_shift')
  assert p['对比口径'] == '本期 vs 上一期', p
  assert p['结构占比变化'] == {'dims': {}}, p

  p = _section_payload(monthly_stats, {}, EVENT_MONTHLY_SPEC, 'week_trend')
  assert p['月内周次与率值'] == monthly_stats['week_metrics'], p

  yearly_stats = {
    'window': {'period': 'yearly', 'scope': '全国各园区'},
    'mix_shift': {'dims': {}},
    'month_series': {'labels': []},
    'quarter_series': {'labels': []},
  }
  p = _section_payload(yearly_stats, {}, EVENT_YEARLY_SPEC, 'mix_shift')
  assert p['对比口径'] == '本年 vs 去年', p

  p = _section_payload(yearly_stats, {}, EVENT_YEARLY_SPEC, 'month_trend')
  assert p['全年月度趋势'] == {'labels': []}, p
  assert p['季度汇总'] == {'labels': []}, p


def test_section_payload_repeat_yearly_adds_long_term():
  """年度 repeat 章载荷带「长期反复」；月报没有该键 → 载荷不带它。"""
  yr = {'long_term': [], 'long_term_n': 0, 'rate': 0.0, 'class_n': 0}
  monthly = {'window': {'period': 'monthly'}, 'repeat': [], 'quality': {}}
  p = _section_payload(monthly, {}, EVENT_MONTHLY_SPEC, 'repeat')
  assert '长期反复' not in p, p
  yearly = {'window': {'period': 'yearly'}, 'repeat': [], 'year_repeat': yr, 'quality': {}}
  p = _section_payload(yearly, {}, EVENT_YEARLY_SPEC, 'repeat')
  assert p['长期反复'] == yr, p


# ---------------- 改进方向系统提示词：周期时限 / 两类条数分档 / 年度层级 ----------------

def test_action_system_period_timeboxes():
  """三周期时限各用各的；两类改进条数按周期分档（周 3+2 / 月 4+4 / 年 6+6），年度另加层级要求。"""
  weekly, monthly, yearly = (_action_system(p) for p in ('weekly', 'monthly', 'yearly'))
  assert 'P1 本周完成' in weekly and 'P2 下周完成' in weekly, weekly
  assert 'P1 本月完成' in monthly and 'P2 下季度完成' in monthly, monthly
  assert 'P1 本季度完成' in yearly and 'P2 下一年度规划' in yearly, yearly
  assert 'P0 立即执行（1 个月内）' in yearly, yearly
  assert '流程改进 ≤3 条、内容改进 ≤2 条' in weekly, weekly[:200]
  assert '流程改进 ≤4 条、内容改进 ≤4 条' in monthly, monthly[:200]
  for text in (weekly, monthly):
    assert '4~6 句' in text, text[:200]
    assert '下一年度规划' not in text and '年度报告补充要求' not in text, text[:200]
    assert '{ACTION_CAPS}' not in text and '层级' not in text, text[:200]
  assert '流程改进 ≤6 条、内容改进 ≤6 条' in yearly, yearly[:200]
  assert '5~8 句' in yearly, yearly
  assert '年度报告补充要求' in yearly and '层级' in yearly, yearly
  assert '{TIMEBUX}' not in yearly and '{ACTION_CAPS}' not in yearly
  # 未知周期回退月报（不抛错）
  assert _action_system('bogus') == monthly


def test_action_system_constant_kept():
  """`_ACTION_SYSTEM` 常量本体保留占位符（条数按周期替换、不写死）。"""
  from service.scheduled_task.report import narrate as N
  assert '{ACTION_CAPS}' in N._ACTION_SYSTEM
  assert '流程改进' in N._ACTION_SYSTEM and '内容改进' in N._ACTION_SYSTEM
  assert '周期性运行评价' in N._ACTION_SYSTEM
  assert '{TIMEBUX}' in N._ACTION_SYSTEM
  # 五段式新增输出字段（2026-12-17）
  for k in ('综合结论', '改进方向', '预期收益'):
    assert f'`{k}`' in N._ACTION_SYSTEM, k


def test_validate_splits_flow_and_content_with_caps():
  """两类改进分别截断；越界优先级仍整行丢；年度补「层级」且「总体」最多 2 条。"""
  from service.scheduled_task.report.narrate import _ACTION_CAPS, _validate
  val = _validate({
    '总体评价': '平稳',
    '综合结论': '整体平稳，最优先事项是验收时效',
    '流程改进': [
      {'优先级': 'P0', '改进方向': '验收时效', '行动项': '建机制',
       '预期收益': '压缩长尾', '责任维度': '流程', '时限': '即刻', '多余键': 'x'},
      {'优先级': 'P3', '行动项': '越界'},
    ],
    '内容改进': [
      {'优先级': 'P1', '改进方向': '高频告警', '行动项': '点名对象', '预期收益': '收敛',
       '责任维度': '内容详情', '时限': '本周'},
    ],
  }, caps=_ACTION_CAPS['weekly'])
  assert val['综合结论'] == '整体平稳，最优先事项是验收时效', val
  assert len(val['流程改进']) == 1 and len(val['内容改进']) == 1, val
  a = val['流程改进'][0]
  assert a['改进方向'] == '验收时效' and a['预期收益'] == '压缩长尾', a
  assert '多余键' not in a and '层级' not in a, a
  # 各按 caps 截断
  many = {'流程改进': [{'优先级': 'P1', '行动项': f'f{i}'} for i in range(5)],
          '内容改进': [{'优先级': 'P1', '行动项': f'c{i}'} for i in range(5)]}
  capped = _validate(many, caps={'流程': 3, '内容': 2})
  assert len(capped['流程改进']) == 3 and len(capped['内容改进']) == 2, capped
  # 缺字段时补空串（渲染层按空回退），不抛
  empty = _validate({'内容改进': [{'优先级': 'P1', '行动项': 'x'}]})
  assert empty['综合结论'] == '' and empty['内容改进'][0]['改进方向'] == '', empty
  # 年度：层级归一（未知值按细化），「总体」超过 2 条降级为「细化」
  yr = _validate({
    '流程改进': [
      {'优先级': 'P0', '行动项': 'a', '层级': '总体'},
      {'优先级': 'P1', '行动项': 'b', '层级': '总体'},
      {'优先级': 'P1', '行动项': 'c', '层级': '总体'},
      {'优先级': 'P2', '行动项': 'd'},
    ],
  }, caps=_ACTION_CAPS['yearly'], yearly=True)
  assert [i['层级'] for i in yr['流程改进']] == ['总体', '总体', '细化', '细化'], yr
  # 非年度不带「层级」
  no_yr = _validate({'流程改进': [{'优先级': 'P0', '行动项': 'a', '层级': '总体'}]})
  assert '层级' not in no_yr['流程改进'][0], no_yr


def test_content_evidence_gate_clears_content_items():
  """内容证据闸：载荷里没有任何内容详情证据时 `内容改进` 被清空、`流程改进` 保留。"""
  from service.scheduled_task.report.narrate import _gate_content_items
  act = {'流程改进': [{'优先级': 'P0', '行动项': 'x'}],
         '内容改进': [{'优先级': 'P1', '行动项': 'y'}]}
  got = _gate_content_items(dict(act), False)
  assert got['流程改进'] == act['流程改进'] and got['内容改进'] == [], got
  kept = _gate_content_items(dict(act), True)
  assert kept['内容改进'] == act['内容改进'], kept


# ---------------- duration 载荷：只给可读串，不给裸分钟 ----------------

def test_duration_payload_is_readable_not_raw_minutes():
  """处理时效与按级别分位一律下发 `_human_minutes` 可读串（几千分钟不再喂给模型）。"""
  stats = {
    'window': {'period': 'weekly', 'scope': '全国各园区'},
    'accept': {
      'valid': 10, 'rows': 12,
      'p50': 3937.9, 'p90': 5000, 'p95': 6000, 'mean': 2500, 'max': 8000,
      'readable': {'p50': '65.6 小时', 'p90': '83.3 小时', 'p95': '100 小时',
                   'mean': '41.7 小时', 'max': '5.6 天'},
      'timeout_rate': 10, 'timeout_n': 1, 'timeout_base': 10,
      'by_level_stat': {'1级': {'单数': 2, 'P50分钟': 120, 'P90分钟': 180},
                        '3级': {'单数': 8, 'P50分钟': 45, 'P90分钟': 70}},
    },
  }
  p = _section_payload(stats, {}, EVENT_SPEC, 'duration')
  dur = p['处理时效']
  assert dur['P50'] == '65.6 小时' and dur['P90'] == '83.3 小时', dur
  assert dur['均值'] == '41.7 小时' and dur['最长'] == '5.6 天', dur
  # 不再有裸分钟键/裸数值
  for k in ('p50', 'p90', 'p95', 'mean', 'max', 'P50分钟', 'P90分钟'):
    assert k not in dur, (k, dur)
  lv = p['按级别的时长分位']
  assert lv['1级'] == {'单数': 2, 'P50': '2 小时', 'P90': '3 小时'}, lv
  assert lv['3级'] == {'单数': 8, 'P50': '45 分钟', 'P90': '1.2 小时'}, lv
  # readable 缺失时按同一口径从裸分钟换算（不会把分钟原样漏出去）
  raw = {'window': {'period': 'weekly'},
         'accept': {'valid': 3, 'rows': 3, 'p50': 3937.9, 'p90': 60}}
  dur2 = _section_payload(raw, {}, EVENT_SPEC, 'duration')['处理时效']
  assert dur2['P50'] == '2.7 天' and dur2['P90'] == '1 小时', dur2
  # 各园区时长/最慢部门/最长单同样不给裸分钟（模型曾照抄「6859.5 分钟」）
  with_extras = dict(stats, extras={
    '各园区时长': [{'园区': '廊坊', '单数': 5, 'P50分钟': 120, 'P90分钟': 5000}],
    '最慢部门': [{'部门': '技术保障部', '单数': 4, 'P50分钟': 90, 'P90分钟': 300}],
    '最长验收单': [{'部门': 'A1', '分钟': 6859.5, '事件': '某事件'}],
  })
  p3 = _section_payload(with_extras, {}, EVENT_SPEC, 'duration')
  assert p3['各园区时长'][0] == {
    '园区': '廊坊', '单数': 5, 'P50': '2 小时', 'P90': '3.5 天'}, p3['各园区时长']
  assert p3['最慢部门'][0] == {
    '部门': '技术保障部', '单数': 4, 'P50': '1.5 小时', 'P90': '5 小时'}, p3['最慢部门']
  assert p3['最长单'][0] == {'部门': 'A1', '时长': '4.8 天', '事件': '某事件'}, p3['最长单']
  # 行动计划的「可归因切片」同口径（不把裸分钟喂给模型）
  ex = _trim_extras(with_extras)
  assert ex['最慢部门'][0]['P90'] == '5 小时' and 'P90分钟' not in ex['最慢部门'][0], ex
  assert ex['最长验收单'][0]['时长'] == '4.8 天', ex


def test_yearly_wording_normalization_and_payload():
  """年度出口归一：本期→本年、上一期/上期→去年、环比→同比、本周期→本年度；非年度原样。"""
  s = '本期单量较上一期环比增加，本周期趋势'
  assert _normalize_terms(s) == s
  assert _normalize_terms(s, yearly=True) == '本年单量较去年同比增加，本年度趋势'
  obj = _yearly_obj({'本期单量': 3,
                     '对比': {'上一期总量': 5, '环比': {'delta': -2}},
                     '列表': ['本期数据']})
  assert obj == {'本年单量': 3,
                 '对比': {'去年总量': 5, '同比': {'delta': -2}},
                 '列表': ['本年数据']}, obj


def main() -> int:
  """无框架跑法：逐个跑测试函数，打印结果并返回退出码。"""
  tests = [(n, f) for n, f in sorted(globals().items())
           if n.startswith('test_') and callable(f)]
  failed = []
  for name, fn in tests:
    try:
      fn()
      print(f'  OK    {name}')
    except AssertionError as e:
      failed.append(name)
      print(f'  FAIL  {name}: {e}')
    except Exception as e:                        # noqa: BLE001 — 自检脚本要报告一切异常
      failed.append(name)
      print(f'  ERROR {name}: {type(e).__name__}: {e}')
  print(f'\n{len(tests) - len(failed)}/{len(tests)} 通过'
        + (f'，失败：{failed}' if failed else ''))
  return 1 if failed else 0


if __name__ == '__main__':
  raise SystemExit(main())
