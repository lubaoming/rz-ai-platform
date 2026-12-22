"""人员信息报告自检（纯 assert，不连库、不调上游）。

跑法：python -m service.scheduled_task.report.tests.test_personnel
"""

import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

from service.query.mgmt.http import MgmtError
from service.scheduled_task.report.personnel import (
  _TABLE_CSS, _call_with_retry, build_html, dedupe_people, dept_summary, diff_certs, extract_certs,
  list_excerpt, monthly_defer_local, rows_in_report, section4_non_prof_rows, section4_no_cert_rows,
  park_summary, person_row, sort_by_tenure, specialty_cert_rows, specialty_kpi,
  cert_change_table_rows, week_change_lines, specialty_new_count,
  specialty_cert_type_table_rows, specialty_summary_rows, tenure_from_working_years,
)
from service.scheduled_task.report.personnel_cert_taxonomy import analyze_person_certs
from service.scheduled_task.report.personnel_scope import (
  dept_in_building_scope, filter_scope_rows,
)
from core.sandbox.report_style import RZ_CSS
from service.scheduled_task.report_templates import preset_cron, preset_frequency, preset_name


def _row(**kwargs):
  base = {
    'park': '廊坊园区', 'uid': 'u1', 'name': '张三', 'dept': '廊坊A1',
    'profession': '供配电', 'position': '工程师', 'tenure': '3 年', 'certs': '低压电工作业证',
  }
  base.update(kwargs)
  return base


def test_preset_name_and_clock():
  assert preset_name('personnel', '廊坊', 'weekly', '廊坊园区') == '人员信息报告 · 廊坊园区 · 每周'
  assert preset_name('personnel', 'nationwide', 'monthly') == '人员信息报告 · 全国 · 每月'
  assert '分析报告' not in preset_name('personnel', '平湖', 'weekly', '平湖园区')
  assert preset_cron('personnel__廊坊__weekly') == '30 0 * * 1'
  assert preset_cron('personnel__平湖__weekly') == '35 0 * * 1'
  assert preset_cron('personnel__惠州__weekly') == '40 0 * * 1'
  assert preset_cron('personnel__佛山__weekly') == '45 0 * * 1'
  assert preset_cron('personnel__重庆__weekly') == '50 0 * * 1'
  assert preset_cron('personnel__nationwide__weekly') == '55 0 * * 1'
  assert preset_cron('personnel__廊坊__monthly') == '30 0 1 * *'
  assert preset_frequency('personnel__平湖__weekly').startswith('每周一 ')
  monthly_freq = preset_frequency('personnel__廊坊__monthly')
  assert '1 日为周一时改到当天 07:30' in monthly_freq
  assert '周二' not in monthly_freq
  assert preset_frequency('breakdown__nationwide__weekly').startswith('每周一 ')
  assert 'table-layout: fixed' not in RZ_CSS
  assert 'table-layout: fixed' in _TABLE_CSS
  # 工单错峰不被人员条目挤偏：故障仍是类型序号 1 → 03:05
  assert preset_cron('breakdown__nationwide__weekly') == '5 3 * * 1'


def test_monday_the_first_defers_seven_hours_same_day():
  sh = ZoneInfo('Asia/Shanghai')
  # 2026-06-01 是周一。凌晨那次改到当天 07:30，07:30 这次不再改。
  deferred = monthly_defer_local(datetime(2026, 6, 1, 0, 30, tzinfo=sh), hour=0, minute=30)
  assert deferred is not None
  assert (deferred.month, deferred.day, deferred.hour, deferred.minute) == (6, 1, 7, 30)
  early = monthly_defer_local(datetime(2026, 6, 1, 1, 10, tzinfo=sh), hour=0, minute=30)
  assert (early.day, early.hour, early.minute) == (1, 7, 30)
  assert monthly_defer_local(datetime(2026, 6, 1, 7, 30, tzinfo=sh), hour=0, minute=30) is None
  later = monthly_defer_local(datetime(2026, 6, 1, 0, 55, tzinfo=sh), hour=0, minute=55)
  assert (later.hour, later.minute) == (7, 55)
  # 1 日不是周一：不顺延（2026-07-01 是周三）
  assert monthly_defer_local(datetime(2026, 7, 1, 0, 30, tzinfo=sh), hour=0, minute=30) is None


def test_tenure_blank_when_entry_missing():
  assert tenure_from_working_years(None) == ('', None)
  assert tenure_from_working_years('') == ('', None)
  assert tenure_from_working_years('1.5')[0] == '1 年 6 个月'
  assert tenure_from_working_years(2)[0] == '2 年'
  assert tenure_from_working_years('0.5')[0] == '6 个月'
  assert tenure_from_working_years(0)[0] == '不足 1 个月'


def test_certs_from_detail_and_dedupe_uid():
  detail = {'user': {'name': '张三', 'workingYears': '1.5', 'certificateList': [
    {'certificateName': '低压电工作业证'},
    {'certificateName': ' 低压电工作业证 '},
    {'certificateName': 'AOS'},
  ]}}
  assert extract_certs(detail) == ['低压电工作业证', 'AOS']
  row = person_row(
    {'uid': 'u1', 'name': '张三', 'profession': '供配电', 'entryTime': '2020-01-01'},
    detail, park='廊坊园区', dept='廊坊A1', today=date(2026, 1, 1))
  assert row['certs'] == '低压电工作业证、AOS'
  assert row['tenure'] == '1 年 6 个月'
  assert row['tenure_days'] == int(round(1.5 * 365))
  other = _row(uid='u1', certs='')
  kept = dedupe_people([other, row])
  assert len(kept) == 1
  assert 'AOS' in kept[0]['certs']


def test_diff_without_baseline_is_empty():
  current = [_row(uid='u1', certs='AOS')]
  changes, has_prev = diff_certs(current, [])
  assert changes == [] and has_prev is False
  changes, has_prev = diff_certs(current, [_row(uid='u1', certs='低压电工作业证')])
  assert has_prev is True
  kinds = {(c['change'], c['cert']) for c in changes}
  assert kinds == {('新登记', 'AOS'), ('从档案去掉', '低压电工作业证')}


def test_specialty_cross_counts_people_once_per_cert():
  rows = [
    _row(uid='u1', profession='供配电', certs='低压电工作业证、AOS'),
    _row(uid='u2', profession='供配电', certs='低压电工作业证'),
    _row(uid='u3', profession='制冷', certs=''),
  ]
  table = {(r['profession'], r['cert']): r['n'] for r in specialty_cert_rows(rows)}
  assert table[('供配电', '低压电工作业证')] == 2
  assert table[('供配电', 'AOS')] == 1
  assert table[('制冷', '无证书')] == 1


def test_specialty_summary_three_rows_dedupe_certs():
  rows = [
    _row(uid='u1', profession='供配电', certs='低压电工作业证、AOS'),
    _row(uid='u2', profession='供配电', certs='AOS'),
    _row(uid='u3', profession='制冷', certs='制冷证'),
    _row(uid='u4', profession='弱电', certs='AOS'),
    _row(uid='u5', profession='智能化', certs=''),
  ]
  summary = specialty_summary_rows(rows)
  assert [r['profession'] for r in summary] == ['供配电', '制冷', '智能化']
  power = summary[0]
  assert power['n'] == 2
  assert power['certs'] == 'AOS、低压电工作业证'
  assert summary[1] == {'profession': '制冷', 'certs': '制冷证', 'n': 1}
  assert summary[2]['n'] == 1 and summary[2]['certs'] == '无证书'


def test_park_summary_aggregates_by_park_only():
  rows = [
    _row(uid='u1', park='廊坊园区', dept='A1', certs='低压电工作业证'),
    _row(uid='u2', park='廊坊园区', dept='B2', certs=''),
    _row(uid='u4', park='廊坊园区', dept='A1', certs='AOS证'),
    _row(uid='u3', park='惠州园区', dept='A3', profession='制冷', certs='制冷证'),
  ]
  summary = {r['park']: r for r in park_summary(rows)}
  assert summary['廊坊园区']['n'] == 3 and summary['廊坊园区']['certified'] == 1
  assert summary['惠州园区']['n'] == 1 and summary['惠州园区']['certified'] == 1


def test_html_nationwide_section2_by_park():
  rows = [
    _row(uid='u1', park='廊坊园区'),
    _row(uid='u2', park='惠州园区', dept='分部'),
  ]
  html = build_html(
    rows, [], has_prev=False, scope_label='全国各园区', period_label='2026 第 48 周',
    generated_at='2026-12-04 12:00', failed_profiles=0, with_park=True)
  assert '2. 专业持证统计' in html
  assert '2.2 园区持证信息' in html
  sec1 = html.split('id="sec-2"', 1)[1].split('id="sec-3"', 1)[0]
  assert sec1.find('2.1 本周持证信息变化') < sec1.find('2.2 园区持证信息')
  assert '部门' not in sec1 or '未填部门' not in sec1  # 全国第 1 章是园区表，没有部门列
  assert '廊坊园区' in sec1 and '惠州园区' in sec1
  assert '3.1' not in html


def test_html_contains_sections_and_appendix():
  html = build_html(
    [_row()], [], has_prev=False, scope_label='廊坊园区', period_label='2026 第 49 周',
    generated_at='2026-12-02 01:20', failed_profiles=0, with_park=False,
    education_chart='education-bars.png')
  assert '人员信息报告' in html
  assert '1. 总览' in html and '人员总数' in html and '中高级占比' in html
  sec1 = html.split('id="sec-1"', 1)[1].split('id="sec-2"', 1)[0]
  assert '1.1 员工入职年份' in sec1
  assert '1.2 新增员工统计' not in sec1
  assert '1.3 员工变动统计' not in sec1
  assert '1.4 离退员工统计' not in sec1
  assert html.find('id="sec-1"') < html.find('id="sec-2"')
  assert '2. 专业持证统计' in html and '在册与持证' not in html
  assert '工单统计期' not in html
  assert '3. 专业与证书统计' in html
  assert '4. 学历统计' in html and '4.1 政治面貌' not in html and '4.2 学历统计' not in html
  assert '员工户籍信息统计' not in html and '政治面貌' not in html and '3.1' not in html
  assert '按园区' not in html.split('id="sec-5"', 1)[0]
  assert '3. 相较上一份快照' not in html
  assert '2.2 部门持证信息' in html and '2.3 人员等级统计' in html
  assert 'kpi-label">新登记<' in html
  sec2cert = html.split('id="sec-2"', 1)[1].split('id="sec-3"', 1)[0]
  assert sec2cert.find('2.1 本周持证信息变化') < sec2cert.find('2.2 部门持证信息') < sec2cert.find('2.3 人员等级统计')
  assert '2.1 本周持证信息变化' in html
  assert '没有上一期正式快照，不做对比。' in html
  assert '孙明华' not in html and '刁强龙' not in html
  assert '口径' not in html and 'id="sec-notes"' not in html
  assert html.find('id="sec-4"') < html.find('id="sec-5"')
  assert '5. 附录' in html and '5.1 非专业证人员' in html and '5.2 无证书人员' in html
  assert '4.1 非专业' not in html and '4.2 无证书' not in html
  assert '供配电人数' in html and '制冷人数' in html and '智能化人数' in html
  sec2 = html.split('id="sec-3"', 1)[1].split('id="sec-4"', 1)[0]
  sec4 = html.split('id="sec-4"', 1)[1].split('id="sec-5"', 1)[0]
  assert '<h3>' not in sec4 and 'education-bars.png' in sec4 and '最高学历' in sec4
  assert '供配电人数' in sec2 and '持专业证人数' in sec2 and '持专业证率' in sec2
  assert '证书类型' in sec2 and '证书名' not in sec2
  assert 'rowspan="3"' in sec2
  assert '<details' not in html


def test_specialty_kpi_counts_people_not_extra_certs():
  rows = [
    _row(uid='u1', profession='供配电', certs='AOS、低压电工作业证'),
    _row(uid='u2', profession='供配电', certs=''),
    _row(uid='u5', profession='供配电', certs='AOS证'),
    _row(uid='u3', profession='制冷', certs='制冷证'),
    _row(uid='u4', profession='弱电', certs='AOS'),
  ]
  power = specialty_kpi(rows, '供配电')
  assert (power['n'], power['certified'], power['rate']) == (3, 1, '33.3%')
  cold = specialty_kpi(rows, '制冷')
  assert (cold['n'], cold['certified']) == (1, 1)
  assert specialty_kpi(rows, '智能化')['n'] == 0


def test_week_change_summary_and_people_table():
  current = [
    _row(uid='u1', name='甲', profession='制冷', dept='A1分部', tenure='2 年', certs='制冷证'),
    _row(uid='u2', name='乙', profession='供配电', dept='A2分部', tenure='3 年', certs='低压电工作业证'),
  ]
  previous = [
    _row(uid='u1', name='甲', profession='制冷', dept='A1分部', tenure='2 年', certs=''),
    _row(uid='u2', name='乙', profession='供配电', dept='A2分部', tenure='3 年', certs='低压电工作业证'),
    _row(uid='u3', name='丙', profession='智能化', dept='A1分部', tenure='1 年', certs='消防设施操作员'),
  ]
  lines = week_change_lines(current, previous, '2026 第 50 周')
  assert lines == ['相较 2026 第 50 周，新取得本专业证书：供配电 0 人、制冷 1 人、智能化 0 人。']
  same = week_change_lines(current, current)
  assert same == ['相较 上一期正式快照，新取得本专业证书：供配电 0 人、制冷 0 人、智能化 0 人。']
  html = build_html(
    current, [], has_prev=True, prev_rows=current, scope_label='廊坊园区',
    period_label='2026 第 50 周', generated_at='2026-12-17 09:00',
    failed_profiles=0, with_park=False)
  assert '新取得本专业证书：供配电 0 人、制冷 0 人、智能化 0 人。' in html
  assert '无变化' not in html and '变化项' not in html
  changed = build_html(
    current, [], has_prev=True, prev_rows=previous, scope_label='廊坊园区',
    period_label='2026 第 50 周', generated_at='2026-12-17 09:00',
    failed_profiles=0, with_park=False, baseline_label='2026 第 50 周')
  assert '新增证书：制冷证' in changed and '去掉证书：消防设施操作员' not in changed
  assert '相较 2026 第 50 周，新取得本专业证书：供配电 0 人、制冷 1 人、智能化 0 人。' in changed
  assert '2.1 本周持证信息变化' in changed and '3. 相较上一份快照' not in changed
  table = cert_change_table_rows(
    [
      {'profession': '制冷', 'name': '甲', 'dept': 'A1分部', 'tenure': '2 年',
       'change': '新登记', 'cert': '制冷证', 'park': '廊坊园区'},
    ],
    with_park=True)
  assert table[0][0] == '廊坊园区' and table[0][-1] == '新增证书：制冷证'
  from service.scheduled_task.report.personnel import _diff_cert_pairs
  changes = _diff_cert_pairs(current, previous)
  assert specialty_new_count(changes, '制冷') == 1
  assert specialty_new_count(changes, '供配电') == 0
  assert specialty_new_count(changes, '智能化') == 0
  assert '相较2026 第 50 周，按人计' in changed


def test_appendix_sorted_by_tenure_desc_blanks_last():
  rows = [
    _row(uid='a', name='短', tenure='1 个月', tenure_days=40),
    _row(uid='b', name='长', tenure='12 年', tenure_days=4400),
    _row(uid='c', name='空', tenure='', tenure_days=None),
    _row(uid='d', name='乙', tenure='6 年', tenure_days=2200),
    _row(uid='e', name='甲', tenure='6 年', tenure_days=2200),
  ]
  ordered = [row['name'] for row in sort_by_tenure(rows)]
  assert ordered == ['长', '乙', '甲', '短', '空']




def test_building_scope_and_cert_buckets():
  assert dept_in_building_scope('廊坊', '廊坊A1')
  assert dept_in_building_scope('廊坊', '廊坊A7')
  assert dept_in_building_scope('廊坊', 'A18分部')
  assert dept_in_building_scope('廊坊', 'B1M2分部')
  assert dept_in_building_scope('廊坊', '廊坊A10')
  assert not dept_in_building_scope('廊坊', 'A1分部综合')
  assert not dept_in_building_scope('廊坊', '技术保障部')
  assert not dept_in_building_scope('廊坊', '客户服务部')
  assert dept_in_building_scope('平湖', '平湖B1分部M3M4')
  assert dept_in_building_scope('平湖', 'A1分部')
  assert dept_in_building_scope('惠州', 'A2分部')
  rows = [
    _row(uid='u1', dept='廊坊A1', profession='供配电', certs='低压电工作业证'),
    _row(uid='u2', dept='技术保障部', profession='供配电', certs='低压电工作业证'),
    _row(uid='u3', dept='廊坊A1', profession='弱电', certs='AOS'),
  ]
  scoped = filter_scope_rows(rows)
  assert len(scoped) == 1 and scoped[0]['uid'] == 'u1'
  pro = analyze_person_certs('供配电', '低压电工作业证、AOS证')
  assert pro['bucket'] == 'professional'
  non = analyze_person_certs('供配电', 'AOS证')
  assert non['bucket'] == 'non_professional'
  ammonia = analyze_person_certs('制冷', '低压电工作业证、涉氨制冷设备运行、维修操作作业')
  assert ammonia['bucket'] == 'professional' and '制冷空调' in ammonia['pro_majors']
  assert analyze_person_certs('制冷', '冷冻站运维')['bucket'] == 'professional'
  assert analyze_person_certs('制冷', '中央空调运维')['bucket'] == 'professional'
  assert analyze_person_certs('制冷', '已报名制冷证考试')['bucket'] == 'no_cert'
  assert analyze_person_certs('供配电', '制冷与空调作业证')['bucket'] == 'non_professional'
  fire = analyze_person_certs('智能化', '中级消防设施监控操作证')
  assert fire['bucket'] == 'professional' and fire['pro_majors'] == ['消防']
  known_fire = analyze_person_certs('智能化', '中级消防设施操作员')
  assert known_fire['bucket'] == 'professional'
  assert '消防设施操作员中级（四级）' in known_fire['pro_minors']
  assert analyze_person_certs('智能化', '消防退伍证')['bucket'] == 'no_cert'
  assert analyze_person_certs('供配电', '中级消防设施监控操作证')['bucket'] == 'non_professional'
  near = analyze_person_certs('供配电', '高压特种作业资格证书、低压电工工作证、特种登高证')
  assert near['bucket'] == 'professional'
  assert near['pro_majors'] == ['电工特种作业']
  assert 'Uptime AOS' in ''.join(non['nonpro_minors']) or '未识别' not in non['nonpro_minors'][0]


def test_specialty_cert_type_table_nine_rows():
  rows = [
    _row(uid='u1', profession='供配电', certs='低压电工作业证'),
    _row(uid='u2', profession='供配电', certs='AOS证'),
    _row(uid='u3', profession='供配电', certs=''),
    _row(uid='u4', profession='制冷', certs='制冷证'),
  ]
  table = specialty_cert_type_table_rows(rows)
  assert len(table) == 9
  power_pro = next(r for r in table if r[0] == '供配电' and r[1] == '专业证书')
  power_non = next(r for r in table if r[0] == '供配电' and r[1] == '非专业证书')
  power_none = next(r for r in table if r[0] == '供配电' and r[1] == '无证书')
  assert power_pro[3] == '1' and power_pro[2] == '电工特种作业'
  assert power_non[2] == '数据中心与弱电' and power_non[3] == '1'
  assert power_none[2] == '—' and power_none[3] == '1'
  depts = dept_summary([
    _row(uid='b', dept='B1M4分部'),
    _row(uid='a18', dept='A18分部'),
    _row(uid='a1', dept='A1分部'),
    _row(uid='a2', dept='A2分部'),
  ], with_park=False)
  assert [item['dept'] for item in depts] == ['A1分部', 'A2分部', 'A18分部', 'B1M4分部']
  only_non = dept_summary([
    _row(uid='pro', dept='A1分部', certs='低压电工作业证'),
    _row(uid='other', dept='A1分部', certs='AOS证'),
  ], with_park=False)
  assert only_non[0]['n'] == 2 and only_non[0]['certified'] == 1


def test_section4_lists_nonprof_and_no_cert_only():
  rows = [
    _row(uid='u1', name='合格', profession='供配电', certs='低压电工作业证、AOS证'),
    _row(uid='u2', name='非专', profession='供配电', certs='AOS证'),
    _row(uid='u3', name='无证', profession='供配电', certs=''),
  ]
  nonprof = section4_non_prof_rows(rows, with_park=False)
  no_cert = section4_no_cert_rows(rows, with_park=False)
  assert [r[1] for r in nonprof] == ['非专']
  assert [r[1] for r in no_cert] == ['无证'] and no_cert[0][-1] == '—'


def test_grace_no_cert_left_out_of_headcount_and_section42():
  rows = [
    _row(uid='new', name='新人', certs='', tenure='5 个月', tenure_days=150),
    _row(uid='old', name='老人', certs='', tenure='1 年', tenure_days=400),
    _row(uid='blank', name='空龄', certs='', tenure='', tenure_days=None),
    _row(uid='pro', name='有证', certs='低压电工作业证', tenure='1 个月', tenure_days=40),
  ]
  assert [r[1] for r in section4_no_cert_rows(rows, with_park=False)] == ['老人', '空龄']
  kept = rows_in_report(rows)
  assert {r['name'] for r in kept} == {'老人', '空龄', '有证'}
  power = specialty_kpi(kept, '供配电')
  assert power['n'] == 3 and power['certified'] == 1
  table = specialty_cert_type_table_rows(kept)
  none = next(r for r in table if r[0] == '供配电' and r[1] == '无证书')
  assert none[3] == '2'
  html = build_html(
    rows, [], has_prev=False, scope_label='廊坊园区', period_label='2026 第 49 周',
    generated_at='2026-12-08 10:40', failed_profiles=0, with_park=False)
  assert '新人' not in html
  assert '<div class="kpi-label">在册人数</div><div class="kpi-value">3</div>' in html


def test_section4_sort_by_specialty_dept_tenure():
  rows = [
    _row(uid='c', name='冷非', profession='制冷', dept='A2分部', certs='AOS证',
         tenure='1 年', tenure_days=365),
    _row(uid='p1', name='电非A18', profession='供配电', dept='A18分部', certs='AOS证',
         tenure='5 年', tenure_days=1800),
    _row(uid='p2', name='电非短', profession='供配电', dept='A1分部', certs='AOS证',
         tenure='2 年', tenure_days=730),
    _row(uid='p3', name='电非长', profession='供配电', dept='A1分部', certs='AOS证',
         tenure='10 年', tenure_days=3650),
  ]
  names = [r[1] for r in section4_non_prof_rows(rows, with_park=False)]
  assert names == ['电非长', '电非短', '电非A18', '冷非']


def test_pinghu_two_people_count_as_qualified_without_their_certs():
  sun = _row(park='平湖园区', uid='sun', name='孙明华', profession='供配电',
             dept='平湖A1分部', certs='A0S证、AOP、AOS、消防设施操作员')
  diao = _row(park='平湖园区', uid='diao', name='刁强龙', profession='制冷',
              dept='平湖A1分部', certs='中级消防员操作证、特种设备安全管理证、AOS')
  same_name = _row(park='廊坊园区', uid='other', name='孙明华', profession='供配电',
                   certs='AOS证')
  rows = [sun, diao, same_name]
  power = specialty_kpi(rows, '供配电')
  cold = specialty_kpi(rows, '制冷')
  assert power['certified'] == 1 and cold['certified'] == 1
  table = specialty_cert_type_table_rows(rows)
  power_pro = next(r for r in table if r[0] == '供配电' and r[1] == '专业证书')
  power_non = next(r for r in table if r[0] == '供配电' and r[1] == '非专业证书')
  cold_pro = next(r for r in table if r[0] == '制冷' and r[1] == '专业证书')
  cold_non = next(r for r in table if r[0] == '制冷' and r[1] == '非专业证书')
  assert power_pro[3] == '1' and power_non[3] == '1'
  assert '消防' not in power_non[2] and 'AOP' not in power_non[2]
  assert cold_pro[3] == '1' and cold_non[3] == '0'
  listed = section4_non_prof_rows(rows, with_park=True)
  assert [r[2] for r in listed] == ['孙明华']
  assert listed[0][0] == '廊坊园区'
  changes, has_prev = diff_certs(
    rows, [_row(park='平湖园区', uid='sun', name='孙明华', certs='AOS')])
  assert has_prev
  assert all(c.get('uid') != 'sun' for c in changes)


def test_park_fetch_retries_login_failure_only():
  calls = {'n': 0}

  async def fetch():
    calls['n'] += 1
    if calls['n'] < 3:
      raise MgmtError('综合管理平台调用失败 path=/authority/userrole/v3/current/dept: 用户未登录或登录失效')
    return ('ok',)

  slept: list[int] = []

  async def sleep(delay):
    slept.append(delay)

  got = asyncio.run(_call_with_retry('平湖园区', fetch, sleep=sleep))
  assert got == ('ok',)
  assert calls['n'] == 3 and slept == [5, 15]

  async def missing():
    raise RuntimeError('平湖园区 没有解析到公司 id')

  try:
    asyncio.run(_call_with_retry('平湖园区', missing, sleep=sleep))
  except RuntimeError as exc:
    assert '公司 id' in str(exc)
  else:
    raise AssertionError('公司解析失败不应重试')

def test_hukou_all_depts_nationwide_by_park():
  import tempfile
  from pathlib import Path

  from service.scheduled_task.report.personnel_hukou import (
    average_tenure, hukou_summary, province_of, render_hukou_map, top_province_text,
  )

  assert province_of('浙江省杭州市西湖区') == '浙江'
  assert province_of('杭州市') == '浙江'
  assert province_of('朝阳市') == '辽宁'
  assert province_of('海南藏族自治州') == '青海'
  assert province_of('') is None
  assert province_of('写了但认不出') is None

  rows = [
    _row(uid='a', dept='廊坊A1', hukou='浙江省杭州市', tenure_days=365),
    _row(uid='b', dept='廊坊A1', hukou='江苏省南京市', tenure_days=730),
    _row(uid='c', dept='廊坊A1', hukou='', tenure_days=None),
    _row(uid='d', dept='技术保障部', profession='职能', hukou='安徽省合肥市', tenure_days=365),
    _row(uid='e', park='重庆园区', dept='重庆A1', hukou='四川省成都市', tenure_days=0),
  ]
  a1 = [row for row in rows if row['dept'] == '廊坊A1']
  assert average_tenure(a1) == '1 年 6 个月'
  assert average_tenure([_row(uid='z', tenure_days=None)]) == '—'
  assert top_province_text(a1) == '江苏 1人、浙江 1人'
  dept = {item['name']: item for item in hukou_summary(rows[:4], by='dept')}
  assert dept['廊坊A1']['n'] == 3
  assert dept['技术保障部']['n'] == 1
  assert dept['技术保障部']['provinces'] == '安徽 1人'
  assert all(row['dept'] != '技术保障部' for row in filter_scope_rows(rows[:4]))

  html = build_html(
    filter_scope_rows(rows[:4]), [], has_prev=False, scope_label='廊坊园区',
    period_label='2026 第 49 周', generated_at='2026-12-17 10:00', failed_profiles=0,
    with_park=False, hukou_rows=rows[:4], hukou_map='hukou-map.png')
  assert '员工户籍信息统计' not in html and '主要城市' not in html

  assert [item['name'] for item in hukou_summary(rows, by='park')] == ['廊坊园区', '重庆园区']
  html_n = build_html(
    [], [], has_prev=False, scope_label='全国各园区', period_label='2026 第 49 周',
    generated_at='2026-12-17 10:00', failed_profiles=0, with_park=True, hukou_rows=rows)
  assert '员工户籍信息统计' not in html_n

  detail = {'user': {'registeredResidence': '杭州市', 'name': '李四', 'workingYears': '1.5'}}
  got = person_row(
    {'uid': 'u9', 'name': '李四'}, detail, park='平湖园区', dept='技术保障部',
    today=date(2026, 12, 17))
  assert got['hukou'] == '杭州市' and province_of(got['hukou']) == '浙江'

  dest = Path(tempfile.mkdtemp()) / 'hukou-map.png'
  assert render_hukou_map({'浙江': 4, '江苏': 1}, dest)
  assert dest.stat().st_size > 1000


def test_province_rank_top10_and_cities():
  from service.scheduled_task.report.personnel_hukou import city_of, province_of, province_rank_rows

  assert province_of('朝阳市') == '辽宁' and city_of('朝阳市') == '朝阳'
  assert province_of('北京市朝阳区') == '北京' and city_of('北京市朝阳区') == '朝阳'
  assert province_of('河北省') == '河北' and city_of('河北省') is None
  assert city_of('河北省廊坊市') == '廊坊'
  assert city_of('浙江省杭州市西湖区') == '杭州'

  rows = [
    _row(uid='lf1', hukou='河北省廊坊市'),
    _row(uid='lf2', hukou='河北省廊坊市'),
    _row(uid='lf3', hukou='河北省廊坊市'),
    _row(uid='hb', hukou='河北省'),
    _row(uid='zjk', hukou='河北省张家口市'),
    _row(uid='sjz', hukou='河北省石家庄市'),
    _row(uid='blank', hukou=''),
  ]
  sizes = {
    '浙江': 5, '江苏': 4, '广东': 4, '山东': 3, '河南': 3,
    '四川': 2, '安徽': 2, '湖北': 2, '湖南': 1, '陕西': 1, '山西': 1,
  }
  for prov, n in sizes.items():
    for i in range(n):
      rows.append(_row(uid=f'{prov}{i}', hukou=prov))
  ranked = province_rank_rows(rows)
  assert len(ranked) == 10
  assert ranked[0] == [1, '河北', 6, '廊坊 3人、张家口 1人、石家庄 1人']
  assert [row[1] for row in ranked][-1] == '山西'
  assert '湖南' not in [row[1] for row in ranked] and '陕西' not in [row[1] for row in ranked]

  html = build_html(
    [], [], has_prev=False, scope_label='廊坊园区', period_label='2026 第 49 周',
    generated_at='2026-12-17 14:00', failed_profiles=0, with_park=False,
    hukou_rows=rows)
  assert '员工户籍信息统计' not in html
  assert '廊坊 3人、张家口 1人、石家庄 1人' not in html


def test_overview_before_chapter1():
  import re
  from service.scheduled_task.report.personnel import overview_html, tenure_year_table_rows

  assert tenure_year_table_rows([
    {'tenure_days': 0}, {'tenure_days': 364}, {'tenure_days': 365},
    {'tenure_days': 1094}, {'tenure_days': 1095}, {'tenure_days': 1824},
    {'tenure_days': 1825}, {'tenure_days': None},
  ]) == [
    ['1年以下', 2, '28.6%'],
    ['1-3年', 2, '28.6%'],
    ['3-5年', 2, '28.6%'],
    ['5年以上', 1, '14.3%'],
  ]

  rows = [
    _row(uid='a', profession='供配电', level='高级', tenure_days=365),
    _row(uid='b', profession='供配电', level='中级', tenure_days=730),
    _row(uid='c', profession='制冷', level='初级', tenure_days=None),
    _row(uid='d', profession='智能化', level='无'),
    _row(uid='e', profession='职能', dept='技术保障部', level=''),
  ]
  html = overview_html(rows, '50.0%', None)
  assert html.find('人员总数') < html.find('专业持证率') < html.find('中高级占比') < html.find('平均司龄')
  assert 'kpi-label">中高级占比</div><div class="kpi-value">50.0%' in html
  assert 'kpi-label">平均司龄</div><div class="kpi-value">1 年 6 个月' in html
  assert 'kpi-value">5<' in html
  assert '<td>廊坊A1</td><td>4</td><td>1 年 6 个月</td><td>50.0%</td>' in html
  assert '<td>技术保障部</td><td>1</td><td>—</td><td>—</td>' in html
  assert '<th>部门</th><th>人数</th><th>平均司龄</th><th>中高级占比</th>' in html
  grace = _row(uid='g', profession='供配电', level='高级', tenure_days=30, certs='')
  with_grace = overview_html(rows + [grace], '50.0%', None)
  assert 'kpi-label">中高级占比</div><div class="kpi-value">60.0%' in with_grace

  full = build_html(
    rows[:4], [], has_prev=True, scope_label='平湖园区', period_label='2026 第 51 周',
    generated_at='2026-12-17 15:20', failed_profiles=0, with_park=False,
    hukou_rows=rows, prev_rows=rows[:1])
  assert '1. 总览' in full and full.find('id="sec-1"') < full.find('id="sec-2"')
  chapter = full.split('id="sec-2"', 1)[1].split('id="sec-3"', 1)[0]
  overview = full.split('id="sec-1"', 1)[1].split('id="sec-2"', 1)[0]
  assert '技术保障部' not in chapter

  def _value(fragment, label):
    match = re.search(rf'kpi-label">{label}</div><div class="kpi-value">([^<]+)', fragment)
    assert match, label
    return match.group(1)

  assert _value(overview, '专业持证率') == _value(chapter, '持专业证率')
  assert _value(overview, '人员总数') == '5'
  assert '<td>廊坊A1</td><td>4</td><td>1 年 6 个月</td><td>50.0%</td>' in overview
  assert '<td>技术保障部</td><td>1</td><td>—</td><td>—</td>' in overview


def test_level_same_scope_as_certified_table():
  import tempfile
  from pathlib import Path

  from service.scheduled_task.report.personnel_profile import (
    grade_of, level_counts, level_table_rows, render_level_donut,
  )

  assert grade_of('') == '无' and grade_of('无') == '无'
  assert grade_of('2') == '中级' and grade_of('初级') == '初级'
  rows = [
    _row(uid='a', park='平湖园区', dept='平湖A1分部', level='高级'),
    _row(uid='b', park='平湖园区', dept='平湖A1分部', level='中级'),
    _row(uid='c', park='平湖园区', dept='平湖A1分部', level=''),
    _row(uid='d', park='平湖园区', dept='平湖A2分部', level='初级'),
    _row(uid='e', dept='技术保障部', profession='职能', level='高级'),
  ]
  kept = rows_in_report(filter_scope_rows(rows))
  assert [row['uid'] for row in kept] == ['a', 'b', 'c', 'd']
  headers, body = level_table_rows(kept, with_park=False)
  assert headers == ['部门', '总人数', '高级', '中级', '初级', '无']
  assert body[0] == ['平湖A1分部', 3, 1, 1, 0, 1]
  assert len(body[0]) == 6
  assert body[1][0] == '平湖A2分部'
  assert '技术保障部' not in str(body)

  national = [
    _row(uid='n1', park='惠州园区', dept='惠州A2', level='无'),
    _row(uid='n2', park='廊坊园区', dept='廊坊A1', level='高级'),
  ]
  headers_n, body_n = level_table_rows(national, with_park=True)
  assert headers_n[0] == '园区'
  assert [row[0] for row in body_n] == ['廊坊园区', '惠州园区']

  got = person_row(
    {'uid': 'u9', 'name': '李四', 'level': '中级'},
    {'user': {'professionLevel': 3, 'name': '李四'}},
    park='平湖园区', dept='平湖A1分部', today=date(2026, 12, 17))
  assert got['level'] == '中级'
  assert level_counts([got])['中级'] == 1

  dest = Path(tempfile.mkdtemp()) / 'level-donut.png'
  assert render_level_donut(level_counts(kept), dest)
  assert dest.stat().st_size > 1000


def test_politics_and_education_charts():
  import tempfile
  from pathlib import Path

  from service.scheduled_task.report.personnel_profile import (
    education_counts, education_of, politics_counts, politics_of,
    render_education_bars, render_politics_pie,
  )

  assert politics_of('中共预备党员') == '中共预备党员'
  assert politics_of('预备党员') == '中共预备党员'
  assert politics_of('党员') == '中共党员'
  assert politics_of('') == '未填'
  assert education_of('博士研究生') == '博士'
  assert education_of('大学本科') == '本科'
  assert education_of('大学专科') == '大专'
  assert education_of('高中') == '高中/中专'
  assert education_of('') == '未填'

  rows = [
    _row(uid='a', politics='预备党员', education='博士研究生'),
    _row(uid='b', politics='党员', education='大学本科'),
    _row(uid='c', politics='党员', education='大学专科'),
    _row(uid='d', dept='技术保障部', profession='职能', politics='群众', education='高中'),
    _row(uid='e', politics='', education=''),
  ]
  assert politics_counts(rows) == [('中共党员', 2), ('中共预备党员', 1), ('群众', 1), ('未填', 1)]
  assert [name for name, _ in education_counts(rows)] == ['博士', '本科', '大专', '高中/中专', '未填']
  assert sum(n for _, n in politics_counts(rows)) == len(rows)
  assert sum(n for _, n in education_counts(rows)) == len(rows)

  folder = Path(tempfile.mkdtemp())
  pie = folder / 'politics-pie.png'
  bars = folder / 'education-bars.png'
  assert render_politics_pie(politics_counts(rows), pie)
  assert render_education_bars(education_counts(rows), bars)
  assert pie.stat().st_size > 1000 and bars.stat().st_size > 1000

  detail = {'user': {'politicalStatus': '共青团员', 'highestEducation': '硕士研究生', 'name': '李四'}}
  got = person_row(
    {'uid': 'u9', 'name': '李四'}, detail, park='平湖园区', dept='技术保障部',
    today=date(2026, 12, 17))
  assert got['politics'] == '共青团员' and politics_of(got['politics']) == '共青团员'
  assert got['education'] == '硕士研究生' and education_of(got['education']) == '硕士'


def test_staff_moves_names_and_park_column():
  from service.scheduled_task.report.personnel import overview_html, staff_move_tables

  current = [
    _row(uid='new', name='新人', profession='职能', dept='技术保障部', park='平湖园区'),
    _row(uid='stay', name='未动', profession='供配电', dept='平湖A1分部', park='平湖园区'),
    _row(uid='move', name='调动', profession='制冷', dept='平湖A2分部', park='平湖园区'),
    _row(uid='cross', name='跨园', profession='智能化', dept='惠州A1', park='惠州园区'),
  ]
  prev = [
    {'uid': 'stay', 'name': '未动', 'profession': '供配电', 'dept': '平湖A1分部', 'park': '平湖园区'},
    {'uid': 'move', 'name': '调动', 'profession': '供配电', 'dept': '平湖A1分部', 'park': '平湖园区'},
    {'uid': 'gone', 'name': '离职', 'profession': '制冷', 'dept': '平湖A1分部', 'park': '平湖园区'},
    {'uid': 'cross', 'name': '跨园', 'profession': '智能化', 'dept': '惠州A1', 'park': '廊坊园区'},
  ]
  tables = staff_move_tables(current, prev, with_park=True)
  assert tables['joined'] == [['平湖园区', '职能', '技术保障部', '新人']]
  assert tables['left'] == [['平湖园区', '制冷', '平湖A1分部', '离职', '']]
  aged = staff_move_tables(
    current, [{**prev[2], 'birthday': '1990-01-01'}], with_park=True, as_of=date(2026, 12, 18))
  assert aged['left'] == [['平湖园区', '制冷', '平湖A1分部', '离职', '36']]
  assert ['平湖园区', '调动', '平湖A1分部', '平湖A2分部', '供配电', '制冷'] in tables['moved']
  assert ['廊坊园区 → 惠州园区', '跨园', '惠州A1', '惠州A1', '智能化', '智能化'] in tables['moved']
  flat = ''.join(''.join(row) for row in tables['joined'] + tables['moved'] + tables['left'])
  assert '未动' not in flat

  old = staff_move_tables(current, [{'uid': 'stay', 'profession': '供配电'}], with_park=False)
  assert old == {'joined': None, 'moved': None, 'left': None}
  window = (date(2026, 12, 7), date(2026, 12, 13))
  current[0]['entry_on'] = '2026-12-08'
  current[0]['age'] = '23'
  current[0]['education'] = '大学本科'
  html = overview_html(
    current, '1.0%', prev, with_park=False, joined_window=window, period='weekly')
  assert '1.1 员工入职年份' in html
  assert '1.2 新增员工统计' not in html and '新人' not in html
  assert '1.3 员工变动统计' not in html and '调动' not in html
  assert '1.4 离退员工统计' not in html and '离职' not in html
  assert overview_html(current, '1.0%', None).count('<p>—</p>') == 0
  assert overview_html([], '—', []).count('<p>无</p>') == 0


def test_official_window_keeps_last_term_apart_from_tests():
  import tempfile
  from pathlib import Path
  from service.scheduled_task.report import personnel as personnel_mod
  from service.scheduled_task.report.personnel import (
    _term_files, in_official_window, load_official_baseline, save_term_snapshot,
  )

  sh = ZoneInfo('Asia/Shanghai')
  # 2026-12-21 是周一。周报正式窗口 00:30–03:30。
  assert in_official_window(datetime(2026, 12, 21, 0, 29, tzinfo=sh), 'weekly') is False
  assert in_official_window(datetime(2026, 12, 21, 0, 30, tzinfo=sh), 'weekly') is True
  assert in_official_window(datetime(2026, 12, 21, 3, 29, tzinfo=sh), 'weekly') is True
  assert in_official_window(datetime(2026, 12, 21, 3, 30, tzinfo=sh), 'weekly') is False
  assert in_official_window(datetime(2026, 12, 20, 22, 30, tzinfo=sh), 'weekly') is False
  # 2026-07-01 是周三。月报仍是 1 日 00:30–03:30。
  assert in_official_window(datetime(2026, 7, 1, 0, 29, tzinfo=sh), 'monthly') is False
  assert in_official_window(datetime(2026, 7, 1, 0, 30, tzinfo=sh), 'monthly') is True
  assert in_official_window(datetime(2026, 7, 1, 3, 29, tzinfo=sh), 'monthly') is True
  assert in_official_window(datetime(2026, 7, 1, 3, 30, tzinfo=sh), 'monthly') is False
  assert in_official_window(datetime(2026, 7, 2, 0, 30, tzinfo=sh), 'monthly') is False
  # 2026-06-01 是周一。月报正式窗口改到当天 07:30–10:30，凌晨那档不算。
  assert in_official_window(datetime(2026, 6, 1, 0, 30, tzinfo=sh), 'monthly') is False
  assert in_official_window(datetime(2026, 6, 1, 7, 29, tzinfo=sh), 'monthly') is False
  assert in_official_window(datetime(2026, 6, 1, 7, 30, tzinfo=sh), 'monthly') is True
  assert in_official_window(datetime(2026, 6, 1, 10, 29, tzinfo=sh), 'monthly') is True
  assert in_official_window(datetime(2026, 6, 1, 10, 30, tzinfo=sh), 'monthly') is False
  assert in_official_window(datetime(2026, 6, 1, 0, 30, tzinfo=sh), 'weekly') is True

  folder = Path(tempfile.mkdtemp())
  original = personnel_mod.snapshot_path

  def _fake_snapshot(key):
    return folder / f'{key}.csv'

  personnel_mod.snapshot_path = _fake_snapshot
  try:
    key = 'personnel__平湖__weekly'
    people = [_row(uid='old', name='正式', certs='AOS')]
    save_term_snapshot(key, 'last', people, people, period_key='2026-W50', period_label='2026 第 50 周')
    tested = [_row(uid='new', name='测试', certs='')]
    save_term_snapshot(key, 'latest', tested, tested, period_key='2026-W51', period_label='2026 第 51 周')
    cert_rows, roster_rows, label = load_official_baseline(key, 'weekly')
    assert label == '2026 第 50 周'
    assert [row['name'] for row in cert_rows] == ['正式']
    assert [row['name'] for row in roster_rows] == ['正式']
    latest_cert = _term_files(key, 'latest')[0]
    assert '测试' in latest_cert.read_text(encoding='utf-8')
  finally:
    personnel_mod.snapshot_path = original


def test_new_hires_follow_entry_date_window():
  from service.scheduled_task.report.personnel import (
    _join_sort_key, _join_summary, _joined_people, overview_html,
  )
  from service.scheduled_task.report_templates import window_for

  now = datetime(2026, 12, 18, 22, 30, tzinfo=ZoneInfo('Asia/Shanghai'))
  assert window_for('weekly', now) == (date(2026, 12, 7), date(2026, 12, 13))
  assert window_for('monthly', now) == (date(2026, 11, 1), date(2026, 11, 30))

  born = int(datetime(1998, 6, 1, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp() * 1000)
  entered = int(datetime(2026, 12, 7, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp() * 1000)
  got = person_row(
    {'uid': 'n1', 'name': '周新人', 'inCompanyTime': entered, 'age': '99'},
    {'user': {'birthday': born, 'highestEducation': '硕士研究生', 'name': '周新人'}},
    park='平湖园区', dept='平湖A2分部', today=date(2026, 12, 18))
  assert got['entry_on'] == '2026-12-07' and got['age'] == '28'
  assert got['education'] == '硕士研究生'

  pinghu = [
    got,
    _row(uid='edge', name='十三', dept='综合部', park='平湖园区', profession='职能',
         entry_on='2026-12-13', age='', education=''),
    _row(uid='early', name='六号', dept='平湖A2分部', park='平湖园区', entry_on='2026-12-06'),
    _row(uid='late', name='十四', dept='平湖A1分部', park='平湖园区', entry_on='2026-12-14'),
    _row(uid='blank', name='没日期', dept='平湖A1分部', park='平湖园区', entry_on=''),
  ]
  huizhou = _row(uid='hz', name='惠州人', dept='惠州A2', park='惠州园区', profession='制冷',
                 entry_on='2026-12-08', age='30', education='高中')
  weekly = (date(2026, 12, 7), date(2026, 12, 13))
  joined = _joined_people(pinghu, weekly)
  assert _join_summary(joined, with_park=False, window=weekly, period='weekly') == (
    '上周（12月7日–12月13日）新增 2 人：平湖A2分部 1 人、综合部 1 人。')
  names = [row['name'] for row in sorted(joined, key=lambda row: _join_sort_key(row, with_park=False))]
  assert names == ['周新人', '十三']
  html = overview_html(pinghu, '—', None, with_park=False, joined_window=weekly, period='weekly')
  assert '1.2 新增员工统计' not in html and '周新人' not in html

  langfang = _row(uid='lf', name='廊坊晚', dept='廊坊A1', park='廊坊园区', profession='供配电',
                  entry_on='2026-12-13', age='26', education='本科')
  national_rows = pinghu + [huizhou, langfang]
  national_joined = _joined_people(national_rows, weekly)
  assert _join_summary(national_joined, with_park=True, window=weekly, period='weekly') == (
    '上周（12月7日–12月13日）新增 4 人：廊坊园区 1 人、平湖园区 2 人、惠州园区 1 人。')
  nation_names = [
    row['name'] for row in sorted(national_joined, key=lambda row: _join_sort_key(row, with_park=True))
  ]
  assert nation_names == ['廊坊晚', '周新人', '十三', '惠州人']
  national = overview_html(
    national_rows, '—', None, with_park=True, joined_window=weekly, period='weekly')
  assert '1.2 新增员工统计' not in national
  assert '<th>园区</th><th>人数</th><th>平均司龄</th><th>中高级占比</th>' in national
  assert national.find('<td>廊坊园区</td>') < national.find('<td>平湖园区</td>') < national.find('<td>惠州园区</td>')

  same_day_rows = [
    _row(uid='late-dept', name='乙', dept='平湖A2分部', park='平湖园区', entry_on='2026-12-08', age='21'),
    _row(uid='early-dept', name='甲', dept='平湖A1分部', park='平湖园区', entry_on='2026-12-08', age='21'),
  ]
  same_names = [
    row['name'] for row in sorted(
      _joined_people(same_day_rows, weekly), key=lambda row: _join_sort_key(row, with_park=False))
  ]
  assert same_names == ['甲', '乙']

  monthly_row = _row(uid='nov', name='十一月', dept='客服部', park='廊坊园区', profession='职能',
                     entry_on='2026-11-30', age='22', education='大专')
  monthly_window = (date(2026, 11, 1), date(2026, 11, 30))
  assert _join_summary(
    _joined_people([monthly_row], monthly_window),
    with_park=False, window=monthly_window, period='monthly') == (
    '上月（11月1日–11月30日）新增 1 人：客服部 1 人。')
  monthly = overview_html(
    [monthly_row], '—', None, joined_window=monthly_window, period='monthly')
  assert '1.2 新增员工统计' not in monthly and '十一月' not in monthly


def test_long_detail_tables_move_ahead_of_nonprof_appendix():
  from service.scheduled_task.report.personnel import overview_html, week_change_html

  weekly = (date(2026, 12, 7), date(2026, 12, 13))
  people = [
    _row(uid=f'j{i}', name=f'新{i:02d}', dept='综合部', park='平湖园区', profession='职能',
         entry_on='2026-12-08', age='22', education='大专')
    for i in range(11)
  ]
  html = build_html(
    people, [], has_prev=False, scope_label='平湖园区', period_label='2026 第 50 周',
    generated_at='2026-12-18', failed_profiles=0, with_park=False,
    hukou_rows=people, joined_window=weekly)
  sec1 = html.split('id="sec-1"', 1)[1].split('id="sec-2"', 1)[0]
  assert '1.2 新增员工统计' not in sec1
  assert '数据超过10行见第5章' not in sec1
  assert '新00' not in html
  assert 'id="sec-appendix-joined"' not in html
  assert '5.1 非专业证人员' in html and '5.2 无证书人员' in html

  ten = people[:10]
  stay = overview_html(ten, '—', None, joined_window=weekly, period='weekly')
  assert '1.2 新增员工统计' not in stay and '新00' not in stay

  moved_now = [
    _row(uid=f'm{i}', name=f'调{i}', dept='平湖A2分部', profession='制冷') for i in range(11)
  ]
  moved_prev = [
    _row(uid=f'm{i}', name=f'调{i}', dept='平湖A1分部', profession='供配电') for i in range(11)
  ]
  box: list = []
  moved_html = overview_html(moved_now, '—', moved_prev, overflow=box)
  assert '1.3 员工变动统计' not in moved_html
  assert box == []

  current = [_row(uid=f'c{i}', name=f'证{i}', certs='低压电工作业证') for i in range(11)]
  previous = [_row(uid=f'c{i}', name=f'证{i}', certs='') for i in range(11)]
  cert_box: list = []
  cert_html = week_change_html(current, previous, with_park=False, overflow=cert_box)
  assert '数据超过10行见第5章' in cert_html
  assert cert_box and cert_box[0][0] == 'sec-appendix-certs' and len(cert_box[0][3]) == 11


def test_success_teaser_says_headcount():
  from service.scheduled_task.report.personnel import headcount_excerpt
  from service.scheduled_task.report_views import teaser

  reply = (
    '《人员信息报告》已生成（全国各园区，2026 第 51 周）。\n'
    f'{headcount_excerpt(2381)}\n'
    '<file url="/api/v1/chat/agent/artifacts/t/d/personnel.pdf" name="personnel.pdf"/>'
  )
  assert headcount_excerpt(2381) == '本次统计人数2381人'
  assert teaser(reply) == '本次统计人数2381人'
  assert teaser('《人员信息报告》已生成（全国各园区，2026 第 51 周）。\n'
                '<file url="/x" name="personnel.pdf"/>') == ''


def test_list_excerpt_matches_new_hires_and_moves():
  window = (date(2026, 12, 14), date(2026, 12, 20))
  current = [
    _row(uid='a', name='新人', entry_on='2026-12-15', dept='廊坊A1'),
    _row(uid='b', name='旧人', entry_on='2020-01-01', dept='廊坊A2'),
  ]
  prev = [{
    'uid': 'b', 'name': '旧人', 'park': '廊坊园区', 'dept': '廊坊A1',
    'profession': '供配电', 'birthday': '',
  }]
  assert list_excerpt(current, prev, place='廊坊园区', window=window) == (
    '本期廊坊园区新增 1 名员工，员工变动 1 名。')
  assert list_excerpt(current, None, place='全国园区', window=window) == (
    '本期全国园区新增 1 名员工，员工变动 —。')


if __name__ == '__main__':
  test_preset_name_and_clock()
  test_monday_the_first_defers_seven_hours_same_day()
  test_tenure_blank_when_entry_missing()
  test_certs_from_detail_and_dedupe_uid()
  test_diff_without_baseline_is_empty()
  test_specialty_cross_counts_people_once_per_cert()
  test_building_scope_and_cert_buckets()
  test_specialty_cert_type_table_nine_rows()
  test_section4_lists_nonprof_and_no_cert_only()
  test_grace_no_cert_left_out_of_headcount_and_section42()
  test_section4_sort_by_specialty_dept_tenure()
  test_pinghu_two_people_count_as_qualified_without_their_certs()
  test_park_fetch_retries_login_failure_only()
  test_specialty_summary_three_rows_dedupe_certs()
  test_park_summary_aggregates_by_park_only()
  test_html_nationwide_section2_by_park()
  test_html_contains_sections_and_appendix()
  test_hukou_all_depts_nationwide_by_park()
  test_province_rank_top10_and_cities()
  test_overview_before_chapter1()
  test_staff_moves_names_and_park_column()
  test_official_window_keeps_last_term_apart_from_tests()
  test_new_hires_follow_entry_date_window()
  test_long_detail_tables_move_ahead_of_nonprof_appendix()
  test_level_same_scope_as_certified_table()
  test_politics_and_education_charts()
  test_specialty_kpi_counts_people_not_extra_certs()
  test_week_change_summary_and_people_table()
  test_success_teaser_says_headcount()
  test_list_excerpt_matches_new_hires_and_moves()
  test_appendix_sorted_by_tenure_desc_blanks_last()
  print('ok')
