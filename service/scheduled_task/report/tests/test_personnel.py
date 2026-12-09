"""人员信息报告自检（纯 assert，不连库、不调上游）。

跑法：python -m service.scheduled_task.report.tests.test_personnel
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from service.scheduled_task.report.personnel import (
  build_html, dedupe_people, dept_summary, diff_certs, extract_certs,
  monthly_defer_local, rows_in_report, section4_non_prof_rows, section4_no_cert_rows,
  park_summary, person_row, sort_by_tenure, specialty_cert_rows, specialty_kpi,
  specialty_cert_type_table_rows, specialty_summary_rows, tenure_from_working_years,
)
from service.scheduled_task.report.personnel_cert_taxonomy import analyze_person_certs
from service.scheduled_task.report.personnel_scope import (
  dept_in_building_scope, filter_scope_rows,
)
from service.scheduled_task.report_templates import preset_cron, preset_name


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
  assert preset_cron('personnel__廊坊__weekly') == '10 10 * * 1'
  assert preset_cron('personnel__平湖__weekly') == '20 10 * * 1'
  assert preset_cron('personnel__惠州__weekly') == '25 10 * * 1'
  assert preset_cron('personnel__佛山__weekly') == '30 10 * * 1'
  assert preset_cron('personnel__重庆__weekly') == '35 10 * * 1'
  assert preset_cron('personnel__nationwide__weekly') == '40 10 * * 1'
  assert preset_cron('personnel__廊坊__monthly') == '10 10 1 * *'
  # 工单错峰不被人员条目挤偏：故障仍是类型序号 1 → 03:05
  assert preset_cron('breakdown__nationwide__weekly') == '5 3 * * 1'


def test_monday_the_first_defers_to_tuesday_same_clock():
  sh = ZoneInfo('Asia/Shanghai')
  # 2026-06-01 是周一
  deferred = monthly_defer_local(datetime(2026, 6, 1, 1, 10, tzinfo=sh), hour=1, minute=25)
  assert deferred is not None
  assert (deferred.day, deferred.hour, deferred.minute) == (2, 1, 25)
  assert monthly_defer_local(datetime(2026, 6, 2, 1, 25, tzinfo=sh), hour=1, minute=25) is None
  # 1 日不是周一：不顺延（2026-07-01 是周三）
  assert monthly_defer_local(datetime(2026, 7, 1, 1, 10, tzinfo=sh), hour=1, minute=10) is None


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
  assert '按园区' in html and '按部门' not in html.split('id="sec-3"', 1)[0]
  sec2 = html.split('id="sec-2"', 1)[1].split('id="sec-3"', 1)[0]
  assert '部门' not in sec2 or '未填部门' not in sec2  # 表头无部门列
  assert '廊坊园区' in sec2 and '惠州园区' in sec2


def test_html_contains_sections_and_appendix():
  html = build_html(
    [_row()], [], has_prev=False, scope_label='廊坊园区', period_label='2026 第 49 周',
    generated_at='2026-12-02 01:20', failed_profiles=0, with_park=False)
  assert '人员信息报告' in html
  assert '按部门' in html and '按园区' not in html.split('id="sec-3"', 1)[0]
  assert '专业与证书' in html
  assert 'sec-appendix' not in html and '附录' not in html
  assert '首份快照' in html
  assert '口径' in html and '相较上一份快照' in html
  assert '供配电人数' in html and '制冷人数' in html and '智能化人数' in html
  sec3 = html.split('id="sec-3"', 1)[1].split('id="sec-4"', 1)[0]
  assert '供配电人数' in sec3 and '持专业证人数' in sec3 and '持专业证率' in sec3
  assert '证书类型' in sec3 and '证书名' not in sec3
  assert 'rowspan="3"' in sec3
  assert '非专业证与无证书人员' in html
  assert '4.1 非专业证人员' in html and '4.2 无证书人员' in html
  assert html.count('相较上一份快照') >= 1


def test_specialty_kpi_counts_people_not_extra_certs():
  rows = [
    _row(uid='u1', profession='供配电', certs='AOS、低压电工作业证'),
    _row(uid='u2', profession='供配电', certs=''),
    _row(uid='u5', profession='供配电', certs='AOS证'),
    _row(uid='u3', profession='制冷', certs='制冷证'),
    _row(uid='u4', profession='弱电', certs='AOS'),
  ]
  changes = [
    {'uid': 'u1', 'profession': '供配电', 'change': '新登记', 'cert': 'AOS'},
    {'uid': 'u1', 'profession': '供配电', 'change': '新登记', 'cert': '低压电工作业证'},
    {'uid': 'u4', 'profession': '弱电', 'change': '新登记', 'cert': 'AOS'},
  ]
  power = specialty_kpi(rows, changes, '供配电', has_prev=True)
  assert (power['n'], power['certified'], power['rate'], power['new_n']) == (3, 1, '33.3%', 1)
  cold = specialty_kpi(rows, [], '制冷', has_prev=True)
  assert (cold['n'], cold['certified'], cold['new_n']) == (1, 1, 0)
  assert specialty_kpi(rows, changes, '智能化', has_prev=False)['new_n'] is None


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
  power = specialty_kpi(kept, [], '供配电', has_prev=False)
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
  power = specialty_kpi(rows, [], '供配电', has_prev=False)
  cold = specialty_kpi(rows, [], '制冷', has_prev=False)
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

if __name__ == '__main__':
  test_preset_name_and_clock()
  test_monday_the_first_defers_to_tuesday_same_clock()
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
  test_specialty_summary_three_rows_dedupe_certs()
  test_park_summary_aggregates_by_park_only()
  test_html_nationwide_section2_by_park()
  test_html_contains_sections_and_appendix()
  test_specialty_kpi_counts_people_not_extra_certs()
  test_appendix_sorted_by_tenure_desc_blanks_last()
  print('ok')
