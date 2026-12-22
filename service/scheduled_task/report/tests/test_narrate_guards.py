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

import asyncio

from service.scheduled_task.report import meta_guard, name_guard
from service.scheduled_task.report.narrate import (
  _add_yearly_event_payload, _action_system, _clean_strengths, _normalize_terms,
  _section_payload, _trim_extras, _trim_stats, _validate, _validate_section,
  _yearly_obj)
from service.scheduled_task.report.spec import (
  BREAKDOWN_SPEC, EVENT_MONTHLY_SPEC, EVENT_SPEC, EVENT_YEARLY_SPEC)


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


# ---------------- 年度事件：核心优势模型润色 + 三层总评 + 拐点/信号载荷 ----------------

def test_action_system_yearly_event_deep_extra():
  """年度事件专属追加块只属 yearly+event；其余周期/工单逐字不变。"""
  deep = _action_system('yearly', 'event')
  for kw in ('核心优势', '稳定向好', '重点异常', '不确定待核实',
             '年度趋势拐点', '年度积极信号'):
    assert kw in deep, (kw, deep)
  for period, ticket in (('yearly', 'breakdown'), ('monthly', 'event'),
                         ('weekly', 'event')):
    text = _action_system(period, ticket)
    for kw in ('稳定向好', '不确定待核实', '年度积极信号'):
      assert kw not in text, (period, ticket, kw)
  # 非事件年度仍保留年度通用块
  assert '年度报告补充要求' in _action_system('yearly', 'breakdown')
  # 非年度与不带 ticket 的旧调用互不影响
  assert _action_system('yearly') == _action_system('yearly', '')
  assert '年度报告补充要求' not in _action_system('weekly', 'event')


def test_validate_with_strengths():
  """with_strengths=True 才解析 `核心优势`（去空、截 5 条）；否则不产出该键。"""
  raw = {'核心优势': ['  第一条  ', '', '   ', '二', '三', '四', '五', '六']}
  got = _validate(raw, with_strengths=True)
  assert got['核心优势'] == ['第一条', '二', '三', '四', '五'], got['核心优势']
  assert '核心优势' not in _validate(raw), _validate(raw)
  assert _validate({'核心优势': '不是列表'}, with_strengths=True)['核心优势'] == []


def test_yearly_event_payload_gating():
  """拐点/积极信号只在 yearly+event 注入；信号注入时去掉重复的「本期运行亮点」。"""
  ms = {'labels': [f'{m}月' for m in range(1, 13)],
        'cur': [10, 0, 20, 30, 40, 50, 60, 70, 65, 55, 68, 30],
        'prev': [10, 5, 20, 30, 40, 50, 60, 70, 65, 55, 68, 99]}
  stats = {'month_series': ms, 'quarter_series': {'labels': ['Q1'], 'cur': [30]}}
  hl = {'rows': [{'亮点项': '高等级占比', '本期表现': '可控', '数据依据': '16.4%'}]}
  p = {'本期运行亮点': hl['rows']}
  assert _add_yearly_event_payload(p, stats, hl, True, EVENT_YEARLY_SPEC) is True
  assert p['年度趋势拐点']['单量']['最高月'] == '8月 70', p['年度趋势拐点']
  assert p['年度积极信号'] == [{'角度': '高等级占比', '表现': '可控', '依据': '16.4%'}], p
  assert '本期运行亮点' not in p, p
  # 非年度：不注入、也不动原有亮点
  p2 = {'本期运行亮点': hl['rows']}
  assert _add_yearly_event_payload(p2, stats, hl, False, EVENT_YEARLY_SPEC) is False
  assert p2 == {'本期运行亮点': hl['rows']}, p2
  # 年度但非事件：不注入、返回值 False
  p3 = {'本期运行亮点': hl['rows']}
  assert _add_yearly_event_payload(p3, stats, hl, True, BREAKDOWN_SPEC) is False
  assert '年度趋势拐点' not in p3 and '年度积极信号' not in p3, p3
  # 年度事件但无 month_series：只注入信号，不造空拐点
  p4 = {}
  assert _add_yearly_event_payload(p4, {}, hl, True, EVENT_YEARLY_SPEC) is True
  assert '年度趋势拐点' not in p4 and '年度积极信号' in p4, p4


def test_clean_strengths_guards():
  """核心优势逐条出口：猜测/自我否定丢弃，载荷外机构名只记日志，年度措辞归一。"""
  items = [
    '',
    '本期单量下降 4 起，需确认是否存在漏报风险',
    '本章缺少分位数据，无法评估时效。',
    'B1M4分部积压最严重，需重点解决',
    '本期验收超时率持续回落，体现了管控措施有效',
  ]
  got = _clean_strengths(items, False, {'A1分部'}, True)
  assert len(got) == 2, got
  assert got[0] == 'B1M4分部积压最严重，需重点解决', got
  assert got[1].startswith('本年验收超时率持续回落'), got
  # 有缺失证据时猜测句放行
  assert len(_clean_strengths(items, True, {'A1分部'}, True)) == 3


_HIGH_LEVEL_STATS = {
  'available': True, 'n': 3, 'missing_duration': 1,
  'level_counts': [{'类别': '0级', '单数': 2, '占比': '66.7%'},
                   {'类别': '1级', '单数': 1, '占比': '33.3%'}],
  'duration_bands': [{'类别': '≤30分', '单数': 2, '占比': '100%'}],
  'specialty': [{'类别': '制冷', '单数': 3, '占比': '100%'}],
  'parks': [{'类别': '廊坊园区', '单数': 3, '占比': '100%'}],
  'causes': {'空调停机': 2, '可归类': 2, '未归入': 1},
}


def test_section_payload_high_level_stats():
  """root_cause 载荷带重点单（0–1 级）统计；无该键 / 不可用 / 空统计块都不出现。"""
  stats = {'window': {'period': 'yearly', 'scope': '全国各园区'}}
  p = _section_payload(stats, {'high_level': _HIGH_LEVEL_STATS},
                       EVENT_YEARLY_SPEC, 'root_cause')
  assert '重点单（0–1 级）统计' in p, list(p)
  hl = p['重点单（0–1 级）统计']
  assert hl['重点单数'] == 3 and hl['影响时长有效样本'] == 2, hl
  assert hl['级别'] == _HIGH_LEVEL_STATS['level_counts'], hl
  assert hl['影响时长档位'] == _HIGH_LEVEL_STATS['duration_bands'], hl
  assert hl['专业'] == _HIGH_LEVEL_STATS['specialty'], hl
  assert hl['园区'] == _HIGH_LEVEL_STATS['parks'], hl
  assert hl['成因归类（按单，首命中）'] == _HIGH_LEVEL_STATS['causes'], hl
  # 可选键（专业/园区）缺省时不写
  no_sp = {k: v for k, v in _HIGH_LEVEL_STATS.items() if k not in ('specialty', 'parks')}
  p1 = _section_payload(stats, {'high_level': no_sp}, EVENT_YEARLY_SPEC, 'root_cause')
  assert '专业' not in p1['重点单（0–1 级）统计'], p1['重点单（0–1 级）统计']
  for details in ({}, {'high_level': {'available': False}},
                  {'high_level': {'available': True, 'n': 0, 'missing_duration': 0}}):
    p2 = _section_payload(stats, details, EVENT_YEARLY_SPEC, 'root_cause')
    assert '重点单（0–1 级）统计' not in p2, (details, list(p2))


def _root_cause_systems(stats, details, spec):
  from service.scheduled_task.report import narrate as narrate_mod
  calls = []

  async def fake_call(system, payload, *, retries, label, max_tokens=2000):
    calls.append((system, payload))
    return {}

  orig = narrate_mod._call
  narrate_mod._call = fake_call
  try:
    asyncio.run(narrate_mod.narrate(stats, details, spec, retries=0))
  finally:
    narrate_mod._call = orig
  return [s for s, p in calls
          if '章节' in p and '高频问题详情' in ((p.get('本章数据') or {}))]


def test_root_cause_brief_high_level_gating():
  """重点单 brief 追加句在年度 + 月度事件、且 high_level 可用时出现。"""
  phrase = '0–1 级重点单的处置过程表'
  yearly = {'window': {'period': 'yearly', 'scope': '全国各园区'}}
  hi = _root_cause_systems(yearly, {'high_level': _HIGH_LEVEL_STATS}, EVENT_YEARLY_SPEC)
  assert len(hi) == 1 and phrase in hi[0], len(hi)
  # 年度事件但无重点单（键缺失 / 不可用）→ 不追加
  for details in ({}, {'high_level': {'available': False}}):
    no = _root_cause_systems(yearly, details, EVENT_YEARLY_SPEC)
    assert len(no) == 1 and phrase not in no[0], details
  # 月度事件同样追加（与年度口径一致）
  monthly = {'window': {'period': 'monthly', 'scope': '全国各园区'}}
  mo = _root_cause_systems(monthly, {'high_level': _HIGH_LEVEL_STATS}, EVENT_MONTHLY_SPEC)
  assert len(mo) == 1 and phrase in mo[0], len(mo)
  for details in ({}, {'high_level': {'available': False}}):
    no = _root_cause_systems(monthly, details, EVENT_MONTHLY_SPEC)
    assert len(no) == 1 and phrase not in no[0], details
  # 周报即使带了 high_level 也不追加
  weekly = {'window': {'period': 'weekly', 'scope': '全国各园区'}}
  wk = _root_cause_systems(weekly, {'high_level': _HIGH_LEVEL_STATS}, EVENT_SPEC)
  assert len(wk) == 1 and phrase not in wk[0], len(wk)


# ---------------- 行动计划调用预算 / json_mode 降级 ----------------

class _BadRequest(Exception):
  status_code = 400


def test_call_parse_failure_keeps_json_mode():
  """截断/坏 JSON 只是解析失败：返回 {}，但不关 json_mode（否则污染同进程后续报告）。"""
  from core.model_gateway import model_gateway
  from service.scheduled_task.report import narrate as narrate_mod
  seen = []

  async def chat(**kw):
    seen.append(kw)
    return '{"总体评价":"甲'

  orig_chat, orig_ok = model_gateway.chat, narrate_mod._JSON_MODE_OK
  model_gateway.chat = chat
  narrate_mod._JSON_MODE_OK = True
  try:
    out = asyncio.run(narrate_mod._call('s', {'a': 1}, retries=1, label='x'))
    ok_after = narrate_mod._JSON_MODE_OK
  finally:
    model_gateway.chat = orig_chat
    narrate_mod._JSON_MODE_OK = orig_ok
  assert out == {}, out
  assert ok_after is True, ok_after
  assert len(seen) == 2 and all(kw.get('json_mode') is True for kw in seen), seen


def test_call_timeout_keeps_json_mode():
  """超时/网络错误不关 json_mode。"""
  from core.model_gateway import model_gateway
  from service.scheduled_task.report import narrate as narrate_mod

  async def chat(**kw):
    raise asyncio.TimeoutError('chat timeout after 60s')

  orig_chat, orig_ok = model_gateway.chat, narrate_mod._JSON_MODE_OK
  model_gateway.chat = chat
  narrate_mod._JSON_MODE_OK = True
  try:
    out = asyncio.run(narrate_mod._call('s', {'a': 1}, retries=1, label='x'))
    ok_after = narrate_mod._JSON_MODE_OK
  finally:
    model_gateway.chat = orig_chat
    narrate_mod._JSON_MODE_OK = orig_ok
  assert out == {}, out
  assert ok_after is True, ok_after


def test_call_rejection_disables_json_mode():
  """上游明确拒绝 response_format（400 且文案提到它）→ 降级普通模式重试。"""
  from core.model_gateway import model_gateway
  from service.scheduled_task.report import narrate as narrate_mod
  seen = []

  async def chat(**kw):
    seen.append(kw)
    if len(seen) == 1:
      raise _BadRequest('unsupported response_format parameter')
    return '{"a":1}'

  orig_chat, orig_ok = model_gateway.chat, narrate_mod._JSON_MODE_OK
  model_gateway.chat = chat
  narrate_mod._JSON_MODE_OK = True
  try:
    out = asyncio.run(narrate_mod._call('s', {'a': 1}, retries=1, label='x'))
    ok_after = narrate_mod._JSON_MODE_OK
  finally:
    model_gateway.chat = orig_chat
    narrate_mod._JSON_MODE_OK = orig_ok
  assert out == {'a': 1}, out
  assert len(seen) == 2, seen
  assert seen[0].get('json_mode') is True and seen[1].get('json_mode') is False, seen
  assert ok_after is False, ok_after


def test_action_call_tokens_by_period():
  """年度事件行动计划预算 6000，其余周期 2000，其它章仍 2000。"""
  from service.scheduled_task.report import narrate as narrate_mod
  seen = []

  async def fake_call(system, payload, *, retries, label, max_tokens=2000):
    seen.append((label, max_tokens))
    return {}

  orig = narrate_mod._call
  narrate_mod._call = fake_call
  try:
    asyncio.run(narrate_mod.narrate(
      {'window': {'period': 'yearly', 'scope': '全国各园区'}}, {},
      EVENT_YEARLY_SPEC, retries=0))
    yearly_seen = list(seen)
    seen.clear()
    asyncio.run(narrate_mod.narrate(
      {'window': {'period': 'weekly', 'scope': '全国各园区'}}, {},
      EVENT_SPEC, retries=0))
    weekly_seen = list(seen)
  finally:
    narrate_mod._call = orig
  y = [t for lbl, t in yearly_seen if lbl == '行动计划']
  w = [t for lbl, t in weekly_seen if lbl == '行动计划']
  assert y == [narrate_mod._YEARLY_ACTION_MAX_TOKENS] == [6000], y
  assert w == [narrate_mod._ACTION_MAX_TOKENS] == [2000], w
  others = [t for lbl, t in yearly_seen if lbl != '行动计划']
  assert others and all(t == 2000 for t in others), others


def _event_topics_stats(prev: bool = True) -> dict:
  g = {'name': '温度', 'count': 5, 'share': 50,
       'prev_count': 4 if prev else None, 'delta_count': 1 if prev else None,
       'delta_pp': 6.0 if prev else None, 'levels': {'1级': 2}, 'parks': [['A园区', 3]],
       'dcs': [['A分部', 3]], 'top_types': [['冷通道温湿度传感器', 5]]}
  t = {'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 5, 'share': 50,
       'prev_count': 4 if prev else None, 'delta_count': 1 if prev else None,
       'delta_pp': 6.0 if prev else None, 'levels': {'1级': 2},
       'top_names': [['冷通道温度过高', 3]]}
  return {'total': 10, 'prev_total': 8 if prev else None, 'classified': 9, 'other_n': 1,
          'unclassified': 0, 'cov_pct': 90, 'groups': [g], 'types': [t],
          'other_top_names': [['怪名字', 1]], 'unclassified_top_names': []}


def _event_topics_details(available: bool = True) -> dict:
  if not available:
    return {'available': False, 'n_details': 0, 'failed_n': 2}
  agg = {'items': [{'name': '环境/温湿度', 'count': 3, 'share': 75}],
         '总数': 4, '未标注': 1, '可归类': 3, '未归类': 1, '未归类占比': 25,
         '未归类样例': [{'text': '不明原因', 'count': 1}]}
  return {
    'available': True, 'n_details': 4, 'failed_n': 1,
    'cause': agg, 'result': agg,
    'scope_top': {'items': [{'name': 'A1机房', 'count': 2, 'share': 50}],
                  'n_with_scope': 3, 'n_tokens': 4},
    'desc': {'filled': 3, 'total': 4, 'fill_pct': 75, 'avg_len': 12.5},
    'topic_text': [{
      'name': '冷通道温湿度传感器', 'group': '温湿度', 'n': 3, 'total_count': 5,
      'causes': [{'name': '环境/温湿度', 'count': 2, 'share': 66.7}],
      'results': [{'name': '已恢复/解除', 'count': 2, 'share': 66.7}],
      'causes_rest': 0, 'results_rest': 0,
      'cause_unclassified': 1, 'cause_unclassified_pct': 33.3,
      'result_unclassified': 1, 'result_unclassified_pct': 33.3,
      'high_level': {'n': 1, 'pct': 33.3},
      'parks': [{'name': 'A园区', 'count': 2, 'share': 66.7}],
      'advice': ['主因「环境/温湿度」占 66.7%，建议核查空调与温湿度阈值'],
      'case': {'编号': 'T-1', '事件名称': '冷通道温度过高', '级别': '1级',
               '园区': 'A园区', '原因摘要': '温度过高', '结果摘要': '已恢复'}}],
    'parks': [{
      'name': 'A园区', 'n': 3, 'share': 75,
      'type_mix': {'items': [{'name': '冷通道温湿度传感器', 'count': 2, 'share': 66.7}],
                   'rest_n': 1},
      'causes': [{'name': '环境/温湿度', 'count': 2, 'share': 66.7}],
      'results': [{'name': '已恢复/解除', 'count': 2, 'share': 66.7}],
      'high_level': {'n': 1, 'pct': 33.3},
      'cause_unclassified_pct': 33.3, 'result_unclassified_pct': 33.3,
      'top_diff': {'name': '冷通道温湿度传感器', 'pp': 12.5},
      'advice': ['主导类别「冷通道温湿度传感器」占 66.7%']}],
    'overall': {
      'analysis': ['主类别 Top3 占比 80%'],
      'advice': ['整体重心：优先治理温湿度类事件'],
      'rule_advice': ['事件名称归「其他」1 条（占 10%），建议补充类别规则'],
      'cause_unclassified_samples': [{'text': '不明原因', 'count': 1}],
      'result_unclassified_samples': [{'text': '待观察', 'count': 1}],
    },
  }


def test_event_topics_payload_and_yearly_wording():
  """event_topics 载荷：类别构成 + 按类别对比原因/结果 + 三块建议；年度转本年/去年。"""
  stats = {'window': {'period': 'monthly', 'scope': '全国各园区'},
           'event_topics': _event_topics_stats(prev=True)}
  details = {'event_topics': _event_topics_details()}
  p = _section_payload(stats, details, EVENT_MONTHLY_SPEC, 'event_topics')
  assert p['总量'] == 10 and p['覆盖率%'] == 90, p
  assert '事件等级表' not in p['分类口径'] and '事件类别' in p['分类口径'], p['分类口径']
  g = p['专业汇总'][0]
  assert g['专业'] == '温度' and g['本期单量'] == 5 and g['本期占比%'] == 50, g
  assert g['上期单量'] == 4 and g['单量变化（本期−上期）'] == 1, g
  assert g['占比变化（百分点，本期−上期）'] == 6.0, g
  t = p['事件类别 Top10'][0]
  assert t['事件类别'] == '冷通道温湿度传感器' and t['专业'] == '温湿度', t
  assert t['高频事件名称 Top3'] == [['冷通道温度过高', 3]], t
  comp = p['事件专业与类别构成']
  assert comp['专业'][0] == {'专业': '温度', '单量': 5, '占比%': 50}, comp
  assert comp['事件类别'][0]['事件类别'] == '冷通道温湿度传感器', comp
  lv = p['事件类别 × 级别（Top10）'][0]
  assert lv['事件类别'] == '冷通道温湿度传感器' and lv['级别分布'] == {'1级': 2}, lv
  # 旧的整体聚合键已不存在（统计仍在 analyze 里，只是不再下发展示）
  for gone in ('处置文本聚合', '原因分析', '处理结果', '影响范围 Top5', '事件描述'):
    assert gone not in p, gone
  det = p['按事件类别处置原因与结果']
  assert det['有效详情单数'] == 4 and det['取数失败单数'] == 1, det
  c0 = det['类别对比'][0]
  assert c0['事件类别'] == '冷通道温湿度传感器' and c0['详情单数'] == 3, c0
  assert c0['全量单数'] == 5, c0
  assert c0['原因 Top5'][0] == {'类别': '环境/温湿度', '单数': 2, '占比%': 66.7}, c0
  assert c0['结果 Top5'][0] == {'类别': '已恢复/解除', '单数': 2, '占比%': 66.7}, c0
  assert c0['原因未归类/未标注'] == {'单数': 1, '占比%': 33.3}, c0
  assert c0['结果未归类/未标注'] == {'单数': 1, '占比%': 33.3}, c0
  assert c0['典型案例']['编号'] == 'T-1', c0
  ca = p['事件类别针对性分析'][0]
  assert ca['事件类别'] == '冷通道温湿度传感器', ca
  assert ca['0–1级占比'] == {'n': 1, 'pct': 33.3}, ca
  assert ca['主要园区'][0]['name'] == 'A园区', ca
  assert ca['原因未归类占比%'] == 33.3 and ca['建议'], ca
  pa = p['园区针对性分析'][0]
  assert pa['园区'] == 'A园区' and pa['详情单数'] == 3, pa
  assert pa['Top 类别'][0]['类别'] == '冷通道温湿度传感器', pa
  assert pa['与整体差异'] == {'name': '冷通道温湿度传感器', 'pp': 12.5}, pa
  assert pa['建议'], pa
  ov = p['整体分析与维护建议']
  assert ov['结构分析'] == ['主类别 Top3 占比 80%'], ov
  assert ov['整体建议'] and ov['归类规则维护建议'], ov
  assert ov['原因未归类样例'][0]['text'] == '不明原因', ov
  # 年度：键名转本年/去年
  yp = _yearly_obj(p)
  yg = yp['专业汇总'][0]
  assert '本年单量' in yg and '去年单量' in yg, yg
  assert '单量变化（本年−去年）' in yg and '占比变化（百分点，本年−去年）' in yg, yg
  # 无上一期：不给上期/变化键（不补 0）
  stats_np = {'window': {'period': 'monthly'}, 'event_topics': _event_topics_stats(prev=False)}
  pn = _section_payload(stats_np, details, EVENT_MONTHLY_SPEC, 'event_topics')
  gn = pn['专业汇总'][0]
  assert '上期单量' not in gn and '单量变化（本期−上期）' not in gn, gn
  assert '占比变化（百分点，本期−上期）' not in gn, gn
  # 详情不可用 → 4 个新键都降级说明
  pu = _section_payload(stats, {'event_topics': _event_topics_details(False)},
                        EVENT_MONTHLY_SPEC, 'event_topics')
  for key in ('按事件类别处置原因与结果', '事件类别针对性分析',
              '园区针对性分析', '整体分析与维护建议'):
    u = pu[key]
    assert u['可用'] is False and u['取数失败单数'] == 2 and '说明' in u, (key, u)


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
