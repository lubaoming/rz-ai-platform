"""事件「详情文本聚合」分析（月度 / 年度全量详情，纯函数、零 LLM、零 I/O）。

只对**全量事件详情**做词面归类聚合：原因分析 / 处理结果按有序关键词表单标签首命中，
影响范围按标点切分计数，事件描述给出填写率与平均字数；再按事件类别（Top10）汇总
共性问题（原因/结果各 Top5 + 典型案例）并给出**确定性规则触发**的类别 / 园区 / 整体
分析与维护建议（不联网、不调模型）。整体聚合统计照常计算保留，只是渲染层不展示
整体表。**「处理过程」不做归类**（时间轴长文，用户 2026-12-22 明确不要）。

准确性边界：关键词归类只是词面启发式、不做语义理解；字段为空记「未标注」，
文本无命中记「未归类」，均如实计数展示、不强行归类（部分「处理结果」填的其实是原因/告警内容）。
形态照 `impact.py`：渲染与解读各自取用，0 条有效详情时降级为 `available=False`。
"""

import re

from service.scheduled_task.report.common import _pct, event_topic_of
from service.scheduled_task.report.impact import _TRUNC, _clip, _level_of, _park_name

TOPIC_TEXT_TOP = 10
TOPIC_EXTRA_TOP = 5
SCOPE_TOP = 10
AGG_TOP = 8

# 建议触发阈值（确定性规则，常量单点定义、便于自检边界）
_ADVICE_UNCLASSIFIED_PCT = 20
_ADVICE_HIGH_LEVEL_PCT = 3
_ADVICE_PARK_CONCENTRATION_PCT = 40
_ADVICE_PARK_DIFF_PP = 5
_UNCLASSIFIED_SAMPLE_TOP = 5
_UNCLASSIFIED_SAMPLE_LEN = 40

# 原因类别 → 一句具体排查方向（无对应项则不出该句，不硬凑）
_CAUSE_ADVICE = {
  '人员/作业': '规范作业前风险评估与审批，加强现场监督与防误操培训',
  '市电/外部': '关注外部供电计划与客户侧变更，完善市电切换与应急演练',
  '漏水/水系统': '排查管路/阀门/冷凝水渗漏点，核查水浸告警覆盖',
  '环境/温湿度': '核查该区域空调与温湿度传感阈值联动，排查温湿度波动点位',
  '负载/电流/电压': '核查负载分配与电流电压波动，评估容量裕度与三相平衡',
  '信号/通讯/采集': '检查采集模块/板卡/网络链路，补齐通讯中断告警覆盖',
  '模式/参数/配置': '复核运行模式与阈值参数设置，固化变更审批与核对流程',
  '设备/本体故障': '评估设备老化与故障率，提前安排预防性维护与备件',
  '保养/维护': '完善巡检保养计划与作业记录，落实维护到位',
}

# 处理结果类别 → 一句处置改进方向
_RESULT_ADVICE = {
  '已恢复/解除': '复核恢复后趋势，防止同类告警反复',
  '设备正常/无需处理': '复核告警阈值与策略，减少无效告警',
  '调整参数/复位重启': '固化参数调整/复位操作规范与复核',
  '更换备件': '评估备件库存与设备老化更换计划',
  '紧固/接线处理': '排查接线松动隐患，强化施工工艺与巡检',
  '清理/维护': '将清理维护纳入周期计划并跟踪效果',
  '通知厂家': '跟进厂家处理进度与闭环验证',
  '上报/跟踪观察': '明确跟踪观察责任人与关闭标准',
}

# 常见叙述前缀（「现场人员查看…」「动环查看…」「调取历史曲线…」）先剥掉，
# 否则「人员」二字会把源头是设备接线松动的单子全归到「人员/作业」。
_PREFIXES = (
  '现场人员', '值班人员', '应急人员', '运维人员', '慧运维人员', 'IT代维人员', '代维人员',
  '客户侧人员', '现场查看', '现场排查', '现场检查', '现场确认', '现场判断', '动环查看',
  '动环平台', '调取动环监控曲线', '调取动环监控', '调取历史曲线', '调取动环曲线', '查看动环',
)

# 有序规则表：首命中单标签（本地 390 条真实详情复验，原因命中 98.2%）
EVENT_CAUSE_RULES = (
  ('人员/作业', ('人员', '施工', '盲板', '操作', '打扫', '清洁', '作业', '测试', '演练',
                 '拆除', '遮挡', '下架', '维修', '更换', '清洗')),
  ('市电/外部', ('市电', '市政', '外部供电', '停电', '客户业务', '客户侧', '客户服务')),
  ('漏水/水系统', ('漏水', '渗水', '积水', '溢水', '水阀', '水浸', '管道', '浮球', '浮子',
                   '阀门', '冷冻水', '环网温度', '排水', '冷凝水', '结露', '滴落', '冷却水',
                   '加药', '液位', '水泵', '水系统')),
  ('环境/温湿度', ('环境温度', '环境湿度', '湿度', '温度', '温升', '受环境影响', '升温', '气流')),
  ('负载/电流/电压', ('负载', '电流', '电压', '功率', '突增', '带载', '满载')),
  ('信号/通讯/采集', ('采集', '通讯', '网络', '信号', '波动', '网线', '水晶头', '卡死',
                      '驱动', '板卡', '进程', '程序', '平台', '掉线', '传感器', '交换机', '接口')),
  ('模式/参数/配置', ('模式', '参数', '配置', '阈值', '自然冷', '均充', '浮充', '周期',
                      '切换', '轮转', '调节')),
  ('设备/本体故障', ('故障', '损坏', '异常', '卡住', '卡顿', '堵塞', '落后', '失效',
                     '不吸合', '未吸合', '未开启', '短路', '松动', '虚接', '掉落', '倾斜', '锈蚀')),
  ('保养/维护', ('维护', '保养', '检修', '巡检', '轮巡')),
)

# 有序规则表：首命中单标签（本地 390 条真实详情复验，结果命中 93.3%）
# 「已恢复/解除」与「设备正常/无需处理」必须拆开：都带「正常」会混成一类。
EVENT_RESULT_RULES = (
  ('已恢复/解除', ('解除', '恢复', '消除', '已撤销', '关闭')),
  ('设备正常/无需处理', ('运行正常', '设备正常', '无需处理', '无异常', '误报',
                         '供电正常', '参数正常', '正常')),
  ('调整参数/复位重启', ('调整', '上调', '下调', '调高', '调低', '重启', '复位',
                         '重新启动', '轮巡', '切换', '开启', '关闭', '放水', '手动')),
  ('更换备件', ('更换', '替换', '换新')),
  ('紧固/接线处理', ('紧固', '接线', '重新采集', '直连', '线束', '防水', '虚接', '插紧', '重插')),
  ('清理/维护', ('清理', '清洗', '排水', '除湿', '加湿', '维护', '打扫', '拆除', '封堵', '擦干')),
  ('通知厂家', ('厂家',)),
  ('上报/跟踪观察', ('上报', '观察', '留守', '跟进', '持续', '等待', '待')),
)

_SCOPE_SPLIT = re.compile(r'[、，,；;。\n]+')


def _clean_text(text) -> str:
  s = str(text or '').strip()
  for prefix in _PREFIXES:
    if s.startswith(prefix):
      s = s[len(prefix):].lstrip('，,：:；; ')
  return s.lower()


def _classify_text(text, rules) -> str | None:
  """文本 → 首个命中的类别名；空串/全不命中返回 None。"""
  s = _clean_text(text)
  if not s:
    return None
  for name, kws in rules:
    if any(k in s for k in kws):
      return name
  return None


def _aggregate(texts: list, rules) -> dict:
  """文本列表 → 单标签归类计数。占比分母＝有值文本数（已归类 + 未归类）。"""
  order = [name for name, _ in rules]
  counts = {}
  empty = 0
  unclassified = 0
  unc_samples = {}
  for raw in texts:
    text = str(raw or '').strip()
    if not text:
      empty += 1
      continue
    name = _classify_text(text, rules)
    if name is None:
      unclassified += 1
      key = re.sub(r'\s+', '', text)
      unc_samples[key] = unc_samples.get(key, 0) + 1
    else:
      counts[name] = counts.get(name, 0) + 1
  total = len(texts)
  classified = sum(counts.values())
  non_empty = classified + unclassified
  items = [{'name': name, 'count': counts[name], 'share': _pct(counts[name], non_empty)}
           for name in sorted(order, key=lambda n: (-counts.get(n, 0), order.index(n)))
           if counts.get(name, 0)]
  samples = [{'text': _clip(k, _UNCLASSIFIED_SAMPLE_LEN), 'count': c}
             for k, c in sorted(unc_samples.items(),
                                key=lambda kv: (-kv[1], kv[0]))[:_UNCLASSIFIED_SAMPLE_TOP]]
  return {
    'items': items,
    '总数': total,
    '未标注': empty,
    '可归类': classified,
    '未归类': unclassified,
    '未归类占比': _pct(unclassified, non_empty) if non_empty else 0,
    '未归类样例': samples,
  }


def _is_high_level(raw) -> bool:
  return _level_of(raw) in ('0级', '1级')


def _scope_top(texts: list, limit: int = SCOPE_TOP) -> dict:
  """影响范围按标点切分 → 计数 Top N。"""
  counts = {}
  non_empty = 0
  total_tokens = 0
  for raw in texts:
    s = str(raw or '').strip()
    if not s:
      continue
    non_empty += 1
    for tok in _SCOPE_SPLIT.split(s):
      tok = tok.strip()
      if not tok:
        continue
      counts[tok] = counts.get(tok, 0) + 1
      total_tokens += 1
  items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
  return {
    'items': [{'name': k, 'count': c, 'share': _pct(c, total_tokens)} for k, c in items],
    'n_with_scope': non_empty,
    'n_tokens': total_tokens,
  }


def _desc_stats(texts: list) -> dict:
  filled = [str(t or '').strip() for t in texts if str(t or '').strip()]
  total = len(texts)
  avg = round(sum(len(t) for t in filled) / len(filled), 1) if filled else 0
  return {
    'filled': len(filled), 'total': total,
    'fill_pct': _pct(len(filled), total), 'avg_len': avg,
  }


def _valid_rows(rows) -> tuple[list, int]:
  """跳过取数失败行，按 ticketNo 去重（首次出现优先，对齐 fetch_row_details 的 ids[0]）。"""
  failed = 0
  seen = set()
  out = []
  for idx, item in enumerate(rows or []):
    if not isinstance(item, dict):
      continue
    if item.get('error'):
      failed += 1
      continue
    fields = item.get('fields') or {}
    if not fields:
      continue
    no = str(item.get('ticketNo') or fields.get('工单编号') or '').strip()
    key = no or f'#{idx}'
    if key in seen:
      continue
    seen.add(key)
    out.append((no, fields, item))
  return out, failed


def _case_of(no: str, fields: dict, item: dict) -> dict:
  park = _park_name(item.get('park'), no)
  return {
    '编号': no,
    '事件名称': _clip(fields.get('事件名称'), 60),
    '级别': _level_of(fields.get('级别')) or '—',
    '园区': park or '—',
    '原因摘要': _clip(fields.get('原因分析'), _TRUNC['原因摘要']),
    '结果摘要': _clip(fields.get('处理结果'), _TRUNC['结果摘要']),
  }


def _pick_case(t_rows: list) -> dict | None:
  """挑描述/原因/结果最完整的一条作典型案例。"""
  best = None
  best_score = -1
  for no, fields, item in t_rows:
    score = sum(len(str(fields.get(k) or '').strip())
                for k in ('事件描述', '原因分析', '处理结果'))
    if score > best_score:
      best, best_score = _case_of(no, fields, item), score
  return best


def _park_top(t_rows: list, top: int = 3) -> list[dict]:
  """详情行按园区计数 Top N（映射不到记「未标注园区」），占比分母＝该类详情单数。"""
  counts = {}
  for no, _, item in t_rows:
    park = _park_name(item.get('park'), no) or '未标注园区'
    counts[park] = counts.get(park, 0) + 1
  n = len(t_rows)
  rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
  return [{'name': k, 'count': c, 'share': _pct(c, n)} for k, c in rows]


def _category_advice(entry: dict) -> list[str]:
  """按数据信号确定性拼接该事件类别的针对性建议（至少 1 条、不硬凑）。"""
  out = []
  causes = entry.get('causes') or []
  if causes:
    top = causes[0]
    hint = _CAUSE_ADVICE.get(top['name'])
    if hint:
      out.append(f'主因「{top["name"]}」占 {top["share"]}%，建议{hint}')
  results = entry.get('results') or []
  if results:
    top = results[0]
    hint = _RESULT_ADVICE.get(top['name'])
    if hint:
      out.append(f'主要处置为「{top["name"]}」占 {top["share"]}%，建议{hint}')
  c_pct = entry.get('cause_unclassified_pct') or 0
  r_pct = entry.get('result_unclassified_pct') or 0
  if c_pct >= _ADVICE_UNCLASSIFIED_PCT or r_pct >= _ADVICE_UNCLASSIFIED_PCT:
    out.append(f'该类别原因/结果未归类占 {c_pct}%/{r_pct}%，建议补充该类别专属关键词')
  hl = entry.get('high_level') or {}
  if (hl.get('pct') or 0) >= _ADVICE_HIGH_LEVEL_PCT:
    out.append(f'0–1 级占 {hl["pct"]}%（{hl["n"]} 单），建议纳入重点管控与复盘')
  parks = entry.get('parks') or []
  if parks and (parks[0].get('share') or 0) >= _ADVICE_PARK_CONCENTRATION_PCT:
    out.append(f'主要发生于{parks[0]["name"]}（占 {parks[0]["share"]}%），建议园区级专项排查')
  if not out:
    out.append('继续按现有规则跟踪，必要时补充该类别专属关键词与处置规范')
  return out


def _topic_text(valid: list, stats: dict | None) -> list[dict]:
  """事件类别 Top10：用同一 event_topic_of 归详情 → 原因/结果 Top5 + 典型案例 + 建议。"""
  topic_stats = (stats or {}).get('event_topics') or {}
  top_types = [t for t in (topic_stats.get('types') or [])
               if t.get('count') and t.get('name') not in ('其他', '未标注')]
  top_types = top_types[:TOPIC_TEXT_TOP]
  if not top_types:
    return []
  by_topic = {}
  for no, fields, item in valid:
    _, topic = event_topic_of(fields.get('事件名称'))
    by_topic.setdefault(topic, []).append((no, fields, item))
  out = []
  for t in top_types:
    name = str(t.get('name') or '')
    t_rows = by_topic.get(name) or []
    if not t_rows:
      continue
    n = len(t_rows)
    cause = _aggregate([f.get('原因分析') for _, f, _ in t_rows], EVENT_CAUSE_RULES)
    result = _aggregate([f.get('处理结果') for _, f, _ in t_rows], EVENT_RESULT_RULES)
    # 类别内占比分母＝该类详情单数，与堆叠图（Top5 + 其余 + 未归类 = n）口径一致
    cause_items = [{'name': i['name'], 'count': i['count'], 'share': _pct(i['count'], n)}
                   for i in cause['items']]
    result_items = [{'name': i['name'], 'count': i['count'], 'share': _pct(i['count'], n)}
                    for i in result['items']]
    cause_unc = cause['未归类'] + cause['未标注']
    result_unc = result['未归类'] + result['未标注']
    hl_n = sum(1 for _, f, _ in t_rows if _is_high_level(f.get('级别')))
    entry = {
      'name': name,
      'group': str(t.get('group') or ''),
      'n': n,
      'total_count': int(t.get('count') or 0),
      'causes': cause_items[:TOPIC_EXTRA_TOP],
      'results': result_items[:TOPIC_EXTRA_TOP],
      'causes_rest': sum(i['count'] for i in cause_items[TOPIC_EXTRA_TOP:]),
      'results_rest': sum(i['count'] for i in result_items[TOPIC_EXTRA_TOP:]),
      'cause_unclassified': cause_unc,
      'result_unclassified': result_unc,
      'cause_unclassified_pct': _pct(cause_unc, n),
      'result_unclassified_pct': _pct(result_unc, n),
      'high_level': {'n': hl_n, 'pct': _pct(hl_n, n)},
      'parks': _park_top(t_rows),
      'case': _pick_case(t_rows),
    }
    entry['advice'] = _category_advice(entry)
    out.append(entry)
  return out


def _park_advice(entry: dict) -> list[str]:
  out = []
  type_items = (entry.get('type_mix') or {}).get('items') or []
  causes = entry.get('causes') or []
  if type_items:
    top = type_items[0]
    if top['name'] not in ('其他', '未标注'):
      hint = _CAUSE_ADVICE.get(causes[0]['name']) if causes else ''
      tail = f'，常见原因为「{causes[0]["name"]}」，建议{hint}' if hint else ''
      out.append(f'主导事件类别为「{top["name"]}」（占 {top["share"]}%）{tail}')
    else:
      out.append(f'主导分类为「{top["name"]}」（占 {top["share"]}%），'
                 '建议补充该园区常见事件名称关键词')
  td = entry.get('top_diff')
  if td:
    out.append(f'{td["name"]}占比高于整体 {td["pp"]} 个百分点，建议作为该园区重点治理方向')
  hl = entry.get('high_level') or {}
  if (hl.get('pct') or 0) >= _ADVICE_HIGH_LEVEL_PCT:
    out.append(f'0–1 级占 {hl["pct"]}%（{hl["n"]} 单），建议园区级重点管控与复盘')
  c_pct = entry.get('cause_unclassified_pct') or 0
  r_pct = entry.get('result_unclassified_pct') or 0
  if c_pct >= _ADVICE_UNCLASSIFIED_PCT or r_pct >= _ADVICE_UNCLASSIFIED_PCT:
    out.append(f'原因/结果未归类占 {c_pct}%/{r_pct}%，建议补充关键词并规范填报')
  if not out:
    out.append('按现有规则持续跟踪，暂无突出集中问题')
  return out


def _park_block(valid: list, stats: dict | None) -> list[dict]:
  """全量详情行按园区聚合：类别构成、原因/结果 Top3、0–1 级占比、与整体差异、建议。"""
  topic_stats = (stats or {}).get('event_topics') or {}
  overall_counts = {str(t.get('name') or ''): int(t.get('count') or 0)
                    for t in (topic_stats.get('types') or []) if t.get('name')}
  overall_total = int(topic_stats.get('total') or 0) or sum(overall_counts.values())
  by_park = {}
  for no, fields, item in valid:
    park = _park_name(item.get('park'), no) or '未标注'
    by_park.setdefault(park, []).append((no, fields, item))
  n_all = len(valid)
  out = []
  for park, rows in by_park.items():
    n = len(rows)
    fields_list = [f for _, f, _ in rows]
    type_counts = {}
    for f in fields_list:
      _, topic = event_topic_of(f.get('事件名称'))
      type_counts[topic] = type_counts.get(topic, 0) + 1
    type_sorted = sorted(type_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    type_items = [{'name': k, 'count': c, 'share': _pct(c, n)}
                  for k, c in type_sorted[:TOPIC_EXTRA_TOP]]
    rest_n = sum(c for _, c in type_sorted[TOPIC_EXTRA_TOP:])
    cause = _aggregate([f.get('原因分析') for f in fields_list], EVENT_CAUSE_RULES)
    result = _aggregate([f.get('处理结果') for f in fields_list], EVENT_RESULT_RULES)
    hl_n = sum(1 for f in fields_list if _is_high_level(f.get('级别')))
    c_unc = cause['未归类'] + cause['未标注']
    r_unc = result['未归类'] + result['未标注']
    best = None
    if overall_total:
      for name, c in type_counts.items():
        if name in ('其他', '未标注'):
          continue
        diff = c / n * 100 - overall_counts.get(name, 0) / overall_total * 100
        if diff >= _ADVICE_PARK_DIFF_PP and (best is None or diff > best[1]):
          best = (name, diff)
    entry = {
      'name': park,
      'n': n,
      'share': _pct(n, n_all),
      'type_mix': {'items': type_items, 'rest_n': rest_n},
      'causes': cause['items'][:3],
      'results': result['items'][:3],
      'high_level': {'n': hl_n, 'pct': _pct(hl_n, n)},
      'cause_unclassified_pct': _pct(c_unc, n),
      'result_unclassified_pct': _pct(r_unc, n),
      'top_diff': ({'name': best[0], 'pp': round(best[1], 1)} if best else None),
      'advice': [],
    }
    entry['advice'] = _park_advice(entry)
    out.append(entry)
  out.sort(key=lambda e: (-e['n'], e['name']))
  return out


def _overall_block(valid: list, stats: dict | None, cause: dict, result: dict,
                   parks: list) -> dict:
  """整体结构分析 + 整体建议 + 归类规则维护建议（确定性规则触发）。"""
  n = len(valid)
  topic_stats = (stats or {}).get('event_topics') or {}
  total = int(topic_stats.get('total') or 0) or n
  types = [t for t in (topic_stats.get('types') or []) if int(t.get('count') or 0) > 0]
  analysis = []
  if types:
    top3 = '、'.join(f'{t["name"]}（{t.get("share", 0)}%）' for t in types[:3])
    analysis.append(f'事件类别前三位：{top3}')
  if cause.get('items'):
    top = cause['items'][0]
    analysis.append(f'主要原因「{top["name"]}」占 {top["share"]}%')
  if result.get('items'):
    top = result['items'][0]
    analysis.append(f'主要处理结果「{top["name"]}」占 {top["share"]}%')
  hl_n = sum(1 for _, f, _ in valid if _is_high_level(f.get('级别')))
  analysis.append(f'0–1 级重点单 {hl_n} 条（占 {_pct(hl_n, n)}%）')

  advice = []
  if cause.get('items'):
    top = cause['items'][0]
    hint = _CAUSE_ADVICE.get(top['name'])
    if hint:
      advice.append(f'主因「{top["name"]}」占 {top["share"]}%，建议{hint}')
  if result.get('items'):
    top = result['items'][0]
    hint = _RESULT_ADVICE.get(top['name'])
    if hint:
      advice.append(f'主要处置为「{top["name"]}」占 {top["share"]}%，建议{hint}')
  diff_parks = [p for p in parks if p.get('top_diff')]
  if diff_parks:
    best = max(diff_parks, key=lambda p: (p['top_diff']['pp'], p['name']))
    td = best['top_diff']
    advice.append(f'{best["name"]}的「{td["name"]}」占比高于整体 {td["pp"]} 个百分点，'
                  '建议作为园区级重点治理方向')
  if not advice:
    advice.append('整体分布未见明显集中问题，按现有规则持续跟踪')

  rule_advice = []
  other_n = int(topic_stats.get('other_n') or 0)
  if other_n > 0:
    names = '、'.join(f'{k}（{c}）' for k, c in (topic_stats.get('other_top_names') or [])[:5])
    tail = f'，高频名称：{names}' if names else ''
    rule_advice.append(f'事件名称归「其他」{other_n} 条（占 {_pct(other_n, total)}%）{tail}，'
                       '建议评估是否新增事件类别或补充关键词')
  else:
    rule_advice.append('事件名称归类覆盖完整，无归「其他」的单')
  c_unc = int(cause.get('未归类') or 0)
  if c_unc > 0:
    samples = '、'.join(f'{s["text"]}（{s["count"]}）'
                       for s in (cause.get('未归类样例') or []))
    rule_advice.append(f'原因分析未归类 {c_unc} 条（占 {cause.get("未归类占比", 0)}%），'
                       f'高频文本：{samples}，建议补充原因关键词')
  else:
    rule_advice.append('原因分析归类覆盖完整，无未归类文本')
  r_unc = int(result.get('未归类') or 0)
  if r_unc > 0:
    samples = '、'.join(f'{s["text"]}（{s["count"]}）'
                       for s in (result.get('未归类样例') or []))
    rule_advice.append(f'处理结果未归类 {r_unc} 条（占 {result.get("未归类占比", 0)}%），'
                       f'高频文本：{samples}，建议补充处理结果关键词')
  else:
    rule_advice.append('处理结果归类覆盖完整，无未归类文本')

  return {
    'cause_unclassified_samples': cause.get('未归类样例') or [],
    'result_unclassified_samples': result.get('未归类样例') or [],
    'analysis': analysis,
    'advice': advice,
    'rule_advice': rule_advice,
  }


def analyze(rows, stats: dict | None = None, spec=None) -> dict:
  """全量详情行 → 原因/结果归类、影响范围 Top、描述填写率、分事件类别共性、园区与整体分析。

  `rows` = `fetch_row_details` 返回的 rows（含可能失败的行）。
  0 条有效详情 → `available=False`，渲染与解读据此退化成一句说明。
  """
  valid, failed = _valid_rows(rows)
  n = len(valid)
  if n == 0:
    return {'available': False, 'n_details': 0, 'failed_n': failed}
  fields_list = [f for _, f, _ in valid]
  cause = _aggregate([f.get('原因分析') for f in fields_list], EVENT_CAUSE_RULES)
  result = _aggregate([f.get('处理结果') for f in fields_list], EVENT_RESULT_RULES)
  topic_text = _topic_text(valid, stats)
  parks = _park_block(valid, stats)
  return {
    'available': True,
    'n_details': n,
    'failed_n': failed,
    'cause': cause,
    'result': result,
    'scope_top': _scope_top([f.get('影响范围') for f in fields_list]),
    'desc': _desc_stats([f.get('事件描述') for f in fields_list]),
    'topic_text': topic_text,
    'parks': parks,
    'overall': _overall_block(valid, stats, cause, result, parks),
  }
