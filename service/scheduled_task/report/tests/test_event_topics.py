"""事件详情文本聚合分析的自检（纯 Python，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_event_topics`

**不依赖外部数据/网络**。覆盖：

1. **降级**：0 条有效详情 / 全部取数失败 → `available=False`，`failed_n` 如实计数；
   error 行跳过、空 fields 跳过、重复 ticketNo 首条优先。
2. **原因/结果归类**：有序关键词首命中、未标注（空）与未归类（无命中）分开计数，
   占比分母＝有值文本数；「已恢复/解除」与「设备正常/无需处理」拆开；
   叙述前缀（现场人员/动环查看…）先剥掉，不把设备问题抢到「人员/作业」。
3. **影响范围**：按标点切分计数 Top，`n_tokens` 为切分片段总数。
4. **事件描述**：填写率与平均字数。
5. **分事件一级共性问题**：Top5 用同一 `event_topic_of` 归详情，原因/结果各 Top3，
   典型案例取描述/原因/结果最完整的一条（截断沿用 `impact._TRUNC`）。
"""

from service.scheduled_task.report.event_topics import (
  EVENT_CAUSE_RULES, EVENT_RESULT_RULES, TOPIC_EXTRA_TOP, _TRUNC, _aggregate,
  _category_advice, _clean_text, _classify_text, _park_advice, _scope_top, analyze,
)


def _row(no: str, name: str, cause: str = '', result: str = '', desc: str = '',
         scope: str = '', level: str = '2', park: str = '') -> dict:
  fields = {'事件名称': name, '原因分析': cause, '处理结果': result,
            '事件描述': desc, '影响范围': scope, '级别': level}
  return {'ticketNo': no, 'fields': fields, 'park': park}


def test_empty_and_all_failed_degrade():
  out = analyze([])
  assert out == {'available': False, 'n_details': 0, 'failed_n': 0}, out
  out = analyze([{'ticketNo': 'T-1', 'error': '超时', 'fields': {'原因分析': '温度过高'}},
                 {'ticketNo': 'T-2', 'fields': {}}])
  assert out['available'] is False and out['n_details'] == 0, out
  assert out['failed_n'] == 1, out
  assert analyze(None) == {'available': False, 'n_details': 0, 'failed_n': 0}


def test_partial_failure_and_dedup():
  rows = [
    _row('T-1', '冷通道温度过高', cause='环境温度过高', result='已恢复'),
    {'ticketNo': 'T-2', 'error': '取数失败', 'fields': {}},
    _row('T-1', '冷通道温度过高', cause='空调停机', result='已恢复'),   # 重复编号，丢弃
    _row('T-3', '蓄电池电压低', cause='市电停电', result='设备正常'),
  ]
  out = analyze(rows)
  assert out['available'] and out['n_details'] == 2, out
  assert out['failed_n'] == 1, out
  # 重复编号丢弃的是第二条 → 原因里不应出现「空调停机」
  names = [i['name'] for i in out['cause']['items']]
  assert '环境/温湿度' in names and '设备/本体故障' not in names, out['cause']
  assert out['desc']['total'] == 2 and out['desc']['filled'] == 0, out['desc']


def test_prefix_stripping_avoids_misclassification():
  assert _clean_text('现场人员查看空调温度过高') == '查看空调温度过高'
  # 不剥前缀时「人员」会先把设备温度问题抢到人员/作业
  assert _classify_text('现场人员查看空调温度过高', EVENT_CAUSE_RULES) == '环境/温湿度'
  assert _classify_text('动环查看，发现漏水', EVENT_CAUSE_RULES) == '漏水/水系统'
  assert _classify_text('值班人员例行巡检', EVENT_CAUSE_RULES) == '保养/维护'


def test_cause_aggregation_counts_and_shares():
  texts = ['市电停电导致UPS切换', '空调温度过高', '', '未知原因描述', '设备损坏', '温度波动']
  agg = _aggregate(texts, EVENT_CAUSE_RULES)
  assert agg['总数'] == 6 and agg['未标注'] == 1, agg
  assert agg['可归类'] == 4 and agg['未归类'] == 1, agg
  assert agg['未归类占比'] == 20, agg
  by = {i['name']: i for i in agg['items']}
  assert by['市电/外部']['count'] == 1 and by['环境/温湿度']['count'] == 2, agg['items']
  assert by['设备/本体故障']['count'] == 1, agg['items']
  assert by['环境/温湿度']['share'] == 40, by   # 分母＝有值文本 5
  assert agg['items'][0]['name'] == '环境/温湿度', agg['items']   # 按 count 降序


def test_result_aggregation_splits_recovered_and_normal():
  texts = ['设备已恢复正常', '现场检查为误报', '已解除告警', '2T5-UPS4通讯中断告警',
           '联系厂家更换模块', '已通知厂家', '持续观察', '']
  agg = _aggregate(texts, EVENT_RESULT_RULES)
  assert agg['未标注'] == 1 and agg['未归类'] == 1, agg
  by = {i['name']: i['count'] for i in agg['items']}
  assert by['已恢复/解除'] == 2, by      # 「已恢复正常」「已解除告警」（正常在后者也命中但已恢复先命中）
  assert by['设备正常/无需处理'] == 1, by   # 「误报」
  assert by['更换备件'] == 1, by          # 「更换」在「通知厂家」之前先命中
  assert by['通知厂家'] == 1, by
  assert by['上报/跟踪观察'] == 1, by
  assert agg['未归类'] == 1 and agg['未归类占比'] == 14.3, agg


def test_scope_top_splits_on_punctuation():
  texts = ['A1机房、B1机房', 'A1机房，C1机房；D1机房', 'E1机房\nA1机房', '']
  out = _scope_top(texts)
  assert out['n_with_scope'] == 3 and out['n_tokens'] == 7, out
  by = {i['name']: i for i in out['items']}
  assert by['A1机房']['count'] == 3 and by['A1机房']['share'] == 42.9, out['items']
  assert out['items'][0]['name'] == 'A1机房', out['items']
  assert len(out['items']) <= 10


def test_desc_stats_fill_and_avg_len():
  rows = [_row('T-1', '冷通道温度过高', desc='abc'),
          _row('T-2', '冷通道温度过高', desc='这是描述'),
          _row('T-3', '蓄电池电压低', desc='  ')]
  out = analyze(rows)
  d = out['desc']
  assert d['total'] == 3 and d['filled'] == 2, d
  assert d['fill_pct'] == 66.7 and d['avg_len'] == 3.5, d


def test_topic_text_top_and_case_selection():
  rows = [
    _row('RZKJ-LF-0001', '冷通道温度过高', cause='环境温度过高', result='已恢复',
         desc='发现温度过高', scope='A1机房', level='2'),
    _row('RZKJ-LF-0002', '冷通道温度过低', cause='设定温度过低', result='调整参数',
         desc='发现温度过低并调高设定值', scope='A1机房', level='1'),
    _row('RZKJ-LF-0003', '蓄电池单体电压偏低', cause='设备老化', result='更换备件',
         desc='巡检发现', scope='电池室', level='3'),
  ]
  stats = {'event_topics': {'types': [
    {'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 2},
    {'name': '蓄电池', 'group': '供配电', 'count': 1},
    {'name': '其他', 'group': '其他', 'count': 9},
    {'name': '未标注', 'group': '未标注', 'count': 4},
  ]}}
  out = analyze(rows, stats=stats)
  tt = out['topic_text']
  assert [t['name'] for t in tt] == ['冷通道温湿度传感器', '蓄电池'], tt
  wh = tt[0]
  assert wh['group'] == '温湿度' and wh['n'] == 2 and wh['total_count'] == 2, wh
  # 原因：两条都含「温度」→ 环境/温湿度 2（100%）
  assert wh['causes'] == [{'name': '环境/温湿度', 'count': 2, 'share': 100}], wh['causes']
  # 结果：「已恢复/解除」与「调整参数/复位重启」各 1
  assert len(wh['results']) == 2, wh['results']
  assert len(wh['causes']) == 1 and len(wh['causes']) <= TOPIC_EXTRA_TOP, wh['causes']
  assert wh['causes_rest'] == 0 and wh['results_rest'] == 0, wh
  assert wh['cause_unclassified'] == 0 and wh['result_unclassified'] == 0, wh
  assert wh['high_level'] == {'n': 1, 'pct': 50}, wh['high_level']
  assert wh['parks'] == [{'name': '廊坊园区', 'count': 2, 'share': 100}], wh['parks']
  assert wh['advice'] == [
    '主因「环境/温湿度」占 100%，建议核查该区域空调与温湿度传感阈值联动，排查温湿度波动点位',
    '主要处置为「已恢复/解除」占 50%，建议复核恢复后趋势，防止同类告警反复',
    '0–1 级占 50%（1 单），建议纳入重点管控与复盘',
    '主要发生于廊坊园区（占 100%），建议园区级专项排查',
  ], wh['advice']
  case = wh['case']
  assert case['编号'] == 'RZKJ-LF-0002', case       # 描述/原因/结果字数最多
  assert case['园区'] == '廊坊园区' and case['级别'] == '1级', case
  bt = tt[1]
  assert bt['n'] == 1 and bt['case']['编号'] == 'RZKJ-LF-0003', bt
  assert len(bt['case']['原因摘要']) <= _TRUNC['原因摘要']
  assert len(bt['case']['结果摘要']) <= _TRUNC['结果摘要']
  # 非 Top5 类型（其他/未标注）不进入 topic_text
  assert all(t['name'] not in ('其他', '未标注') for t in tt)


def test_aggregate_unclassified_samples_top_and_clip():
  texts = ['u0001', 'u0002', 'u0003', 'u0004', 'u0005', 'u0006'] + ['u0006'] * 5
  agg = _aggregate(texts, EVENT_CAUSE_RULES)
  assert agg['未归类'] == 11, agg
  names = [s['text'] for s in agg['未归类样例']]
  assert len(names) == 5, names
  assert names == ['u0006', 'u0001', 'u0002', 'u0003', 'u0004'], names
  assert agg['未归类样例'][0] == {'text': 'u0006', 'count': 6}, agg['未归类样例']
  long_text = 'q' * 39 + 'A' + 'z' * 10
  agg2 = _aggregate([long_text, long_text, ' ab cd ', 'abcd'], EVENT_CAUSE_RULES)
  assert agg2['未归类'] == 4, agg2
  by = {s['text']: s['count'] for s in agg2['未归类样例']}
  assert by == {'abcd': 2, 'q' * 39 + 'A': 2}, by


def test_analyze_keeps_overall_aggregates():
  rows = [
    _row('T-1', '冷通道温度过高', cause='环境温度过高', result='已恢复',
         desc='abc', scope='A1机房'),
    _row('T-2', '蓄电池电压低', cause='市电停电', result='更换备件',
         desc='', scope='A1机房、B1机房'),
  ]
  out = analyze(rows)
  assert out['available'] and out['n_details'] == 2, out
  assert {i['name'] for i in out['cause']['items']} == {'环境/温湿度', '市电/外部'}
  assert {i['name'] for i in out['result']['items']} == {'已恢复/解除', '更换备件'}
  assert out['scope_top']['n_tokens'] == 3 and out['scope_top']['n_with_scope'] == 2
  assert out['desc'] == {'filled': 1, 'total': 2, 'fill_pct': 50, 'avg_len': 3.0}, out['desc']
  assert out['topic_text'] == []
  assert [p['name'] for p in out['parks']] == ['未标注'], out['parks']
  assert out['overall']['analysis'], out['overall']
  assert '未归类样例' in out['cause'] and '未归类样例' in out['result']


def test_category_advice_thresholds():
  base = {
    'causes': [{'name': '环境/温湿度', 'count': 8, 'share': 80}],
    'results': [],
    'cause_unclassified_pct': 20,
    'result_unclassified_pct': 0,
    'high_level': {'n': 1, 'pct': 3},
    'parks': [{'name': '廊坊园区', 'count': 4, 'share': 40}],
  }
  adv = _category_advice(base)
  assert len(adv) == 4, adv
  assert adv[0] == ('主因「环境/温湿度」占 80%，'
                    '建议核查该区域空调与温湿度传感阈值联动，排查温湿度波动点位'), adv
  assert adv[1] == '该类别原因/结果未归类占 20%/0%，建议补充该类别专属关键词', adv
  assert adv[2] == '0–1 级占 3%（1 单），建议纳入重点管控与复盘', adv
  assert adv[3] == '主要发生于廊坊园区（占 40%），建议园区级专项排查', adv
  low = {
    'causes': [{'name': '环境/温湿度', 'count': 8, 'share': 80}],
    'results': [],
    'cause_unclassified_pct': 19.9,
    'result_unclassified_pct': 19.9,
    'high_level': {'n': 1, 'pct': 2.9},
    'parks': [{'name': '廊坊园区', 'count': 4, 'share': 39.9}],
  }
  adv = _category_advice(low)
  assert len(adv) == 1 and adv[0].startswith('主因「环境/温湿度」'), adv
  assert _category_advice({'result_unclassified_pct': 25}) == [
    '该类别原因/结果未归类占 0%/25%，建议补充该类别专属关键词']
  assert _category_advice({}) == [
    '继续按现有规则跟踪，必要时补充该类别专属关键词与处置规范']


def test_topic_text_top5_and_advice_from_data():
  causes = ['人员操作', '市电停电', '漏水报警', '温度过高', '电流波动',
            '通讯中断', '参数错误', '设备损坏', '例行维护']
  rows = [_row(f'A-{i + 1:02d}', '冷通道温度过高', cause=c, result='已恢复',
               level='1' if i == 0 else '2',
               park='廊坊园区' if i < 9 else '佛山园区')
          for i, c in enumerate(causes + ['qq未知1', 'qq未知2', 'qq未知3'])]
  stats = {'event_topics': {
    'types': [{'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 12}],
    'total': 12}}
  out = analyze(rows, stats=stats)
  tt = out['topic_text']
  assert len(tt) == 1, tt
  e = tt[0]
  assert e['n'] == 12 and e['total_count'] == 12, e
  assert [c['name'] for c in e['causes']] == [
    '人员/作业', '市电/外部', '漏水/水系统', '环境/温湿度', '负载/电流/电压'], e['causes']
  assert len(e['causes']) == TOPIC_EXTRA_TOP
  assert e['causes_rest'] == 4 and e['cause_unclassified'] == 3, e
  assert e['cause_unclassified_pct'] == 25, e
  assert e['results'] == [{'name': '已恢复/解除', 'count': 12, 'share': 100}], e['results']
  assert e['results_rest'] == 0 and e['result_unclassified'] == 0, e
  assert e['high_level'] == {'n': 1, 'pct': 8.3}, e['high_level']
  assert e['parks'] == [
    {'name': '廊坊园区', 'count': 9, 'share': 75},
    {'name': '佛山园区', 'count': 3, 'share': 25}], e['parks']
  adv = e['advice']
  assert len(adv) == 5, adv
  assert adv[0] == ('主因「人员/作业」占 8.3%，'
                    '建议规范作业前风险评估与审批，加强现场监督与防误操培训')
  assert adv[1] == '主要处置为「已恢复/解除」占 100%，建议复核恢复后趋势，防止同类告警反复'
  assert adv[2] == '该类别原因/结果未归类占 25%/0%，建议补充该类别专属关键词'
  assert adv[3] == '0–1 级占 8.3%（1 单），建议纳入重点管控与复盘'
  assert adv[4] == '主要发生于廊坊园区（占 75%），建议园区级专项排查'


def test_park_block_aggregation_and_top_diff():
  rows = [_row(f'RZKJ-LF-{i + 1:04d}', '冷通道温度过高', cause='环境温度过高',
               result='已恢复', level='1' if i == 0 else '2', park='')
          for i in range(11)]
  rows += [_row(f'X-{i + 1:02d}', '蓄电池电压低', cause='市电停电',
                result='更换备件', park='广东润惠科技发展有限公司')
           for i in range(9)]
  stats = {'event_topics': {
    'types': [
      {'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 11},
      {'name': '蓄电池', 'group': '供配电', 'count': 9},
    ],
    'total': 20}}
  out = analyze(rows, stats=stats)
  parks = out['parks']
  assert [p['name'] for p in parks] == ['廊坊园区', '佛山园区'], parks
  lf, fs = parks
  assert lf['n'] == 11 and lf['share'] == 55, lf
  assert lf['type_mix'] == {
    'items': [{'name': '冷通道温湿度传感器', 'count': 11, 'share': 100}], 'rest_n': 0}, lf
  assert lf['causes'][0] == {'name': '环境/温湿度', 'count': 11, 'share': 100}, lf['causes']
  assert lf['results'][0] == {'name': '已恢复/解除', 'count': 11, 'share': 100}, lf['results']
  assert lf['high_level'] == {'n': 1, 'pct': 9.1}, lf['high_level']
  assert lf['cause_unclassified_pct'] == 0 and lf['result_unclassified_pct'] == 0, lf
  assert lf['top_diff'] == {'name': '冷通道温湿度传感器', 'pp': 45.0}, lf['top_diff']
  assert lf['advice'] == [
    '主导事件类别为「冷通道温湿度传感器」（占 100%），常见原因为「环境/温湿度」，'
    '建议核查该区域空调与温湿度传感阈值联动，排查温湿度波动点位',
    '冷通道温湿度传感器占比高于整体 45.0 个百分点，建议作为该园区重点治理方向',
    '0–1 级占 9.1%（1 单），建议园区级重点管控与复盘',
  ], lf['advice']
  assert fs['n'] == 9 and fs['share'] == 45, fs
  assert fs['top_diff'] == {'name': '蓄电池', 'pp': 55.0}, fs['top_diff']
  assert fs['advice'] == [
    '主导事件类别为「蓄电池」（占 100%），常见原因为「市电/外部」，'
    '建议关注外部供电计划与客户侧变更，完善市电切换与应急演练',
    '蓄电池占比高于整体 55.0 个百分点，建议作为该园区重点治理方向',
  ], fs['advice']
  assert out['overall']['advice'][-1] == (
    '佛山园区的「蓄电池」占比高于整体 55.0 个百分点，建议作为园区级重点治理方向'), \
    out['overall']['advice']


def test_park_top_diff_ignores_other_and_unclassified():
  rows = [_row(f'B-{i + 1:02d}', '奇怪事件甲', cause='温度过高', result='已恢复',
               park='廊坊园区') for i in range(10)]
  rows.append(_row('B-11', '冷通道温度过高', cause='温度过高', result='已恢复',
                   park='廊坊园区'))
  stats = {'event_topics': {
    'types': [
      {'name': '其他', 'group': '其他', 'count': 100},
      {'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 10},
    ],
    'total': 110}}
  out = analyze(rows, stats=stats)
  p = out['parks'][0]
  assert p['name'] == '廊坊园区' and p['n'] == 11, p
  assert p['type_mix']['items'][0] == {'name': '其他', 'count': 10, 'share': 90.9}, p
  assert p['top_diff'] is None, p['top_diff']
  assert p['advice'] == [
    '主导分类为「其他」（占 90.9%），建议补充该园区常见事件名称关键词'], p['advice']


def test_park_advice_thresholds():
  base = {
    'type_mix': {'items': [{'name': '其他', 'count': 1, 'share': 100}]},
    'causes': [],
    'top_diff': {'name': '蓄电池', 'pp': 5.0},
    'high_level': {'n': 1, 'pct': 3},
    'cause_unclassified_pct': 20,
    'result_unclassified_pct': 0,
  }
  adv = _park_advice(base)
  assert adv == [
    '主导分类为「其他」（占 100%），建议补充该园区常见事件名称关键词',
    '蓄电池占比高于整体 5.0 个百分点，建议作为该园区重点治理方向',
    '0–1 级占 3%（1 单），建议园区级重点管控与复盘',
    '原因/结果未归类占 20%/0%，建议补充关键词并规范填报',
  ], adv
  low = {
    'type_mix': {'items': [{'name': '其他', 'count': 1, 'share': 100}]},
    'causes': [],
    'top_diff': None,
    'high_level': {'n': 1, 'pct': 2.9},
    'cause_unclassified_pct': 19.9,
    'result_unclassified_pct': 3,
  }
  adv = _park_advice(low)
  assert len(adv) == 1 and adv[0].startswith('主导分类为「其他」'), adv
  assert _park_advice({}) == ['按现有规则持续跟踪，暂无突出集中问题']


def test_overall_positive_rule_advice_when_fully_classified():
  rows = [_row('T-1', '冷通道温度过高', cause='环境温度过高', result='已恢复'),
          _row('T-2', '冷通道温度过高', cause='环境温度过高', result='已恢复')]
  stats = {'event_topics': {
    'types': [{'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 2, 'share': 100}],
    'total': 2, 'other_n': 0}}
  ov = analyze(rows, stats=stats)['overall']
  assert ov['analysis'] == [
    '事件类别前三位：冷通道温湿度传感器（100%）',
    '主要原因「环境/温湿度」占 100%',
    '主要处理结果「已恢复/解除」占 100%',
    '0–1 级重点单 0 条（占 0%）',
  ], ov['analysis']
  assert len(ov['advice']) == 2, ov['advice']
  assert ov['rule_advice'] == [
    '事件名称归类覆盖完整，无归「其他」的单',
    '原因分析归类覆盖完整，无未归类文本',
    '处理结果归类覆盖完整，无未归类文本',
  ], ov['rule_advice']
  assert ov['cause_unclassified_samples'] == [] and ov['result_unclassified_samples'] == []


def test_overall_rule_advice_lists_other_and_unclassified_samples():
  rows = [
    _row('T-1', '冷通道温度过高', cause='环境温度过高', result='已恢复'),
    _row('T-2', '冷通道温度过高', cause='环境温度过高', result='已恢复'),
    _row('T-3', '未知事件甲', cause='xyz未知', result='zznotmatch'),
    _row('T-4', '未知事件乙', cause='xyz未知', result='zznotmatch'),
  ]
  stats = {'event_topics': {
    'types': [
      {'name': '冷通道温湿度传感器', 'group': '温湿度', 'count': 2, 'share': 50},
      {'name': '其他', 'group': '其他', 'count': 2, 'share': 50},
    ],
    'total': 4, 'other_n': 2,
    'other_top_names': [['未知事件甲', 1], ['未知事件乙', 1]]}}
  ov = analyze(rows, stats=stats)['overall']
  assert ov['cause_unclassified_samples'] == [{'text': 'xyz未知', 'count': 2}], ov
  assert ov['result_unclassified_samples'] == [{'text': 'zznotmatch', 'count': 2}], ov
  assert ov['rule_advice'] == [
    '事件名称归「其他」2 条（占 50%），高频名称：未知事件甲（1）、未知事件乙（1），'
    '建议评估是否新增事件类别或补充关键词',
    '原因分析未归类 2 条（占 50%），高频文本：xyz未知（2），建议补充原因关键词',
    '处理结果未归类 2 条（占 50%），高频文本：zznotmatch（2），建议补充处理结果关键词',
  ], ov['rule_advice']


if __name__ == '__main__':
  tests = [(name, fn) for name, fn in sorted(globals().items())
           if name.startswith('test_') and callable(fn)]
  failed = 0
  for name, fn in tests:
    try:
      fn()
      print(f'  OK    {name}')
    except AssertionError as exc:
      failed += 1
      print(f'  FAIL  {name}: {exc}')
  print(f'\n{len(tests) - failed}/{len(tests)} 通过')
  raise SystemExit(1 if failed else 0)
