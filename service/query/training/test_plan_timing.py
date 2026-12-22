import unittest

from .plan_timing import audit, fetch_plans, conclusion


def training(aid, name, date='2026-11-23 10:00:00'):
    return {'activity': {'id': aid, 'name': name, 'createdAt': date, 'startTime': date, 'endTime': '2026-11-29 23:59:59'}}


def snapshot(rows, outside=None):
    return {'start': '2026-11-23T00:00:00+08:00', 'end_exclusive': '2026-11-30T00:00:00+08:00',
            'activities': rows, 'out_of_period_activities': outside or []}


def plan(name='供应商管理流程', date='2026-11-23 00:00:00'):
    return {'id': name, 'projectName': name, 'yearPlanTableTimeVos': [{'startTime': date, 'isLink': False}]}


class PlanTimingTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def course(aid, name, *ids):
        row = training(aid, name)
        row['statistics_pages'] = [{'courseRecordList': [{'course': {'id': cid}} for cid in ids]}]
        return row

    def test_verified_course_scoped_and_week_still_checked(self):
        row = self.course('a', 'B1M1-BA操作培训', 5810)
        s = snapshot([row])
        annual = {'items': [plan('建筑自动化（BA）控制系统'), plan('液冷BA操作培训')]}
        self.assertEqual(audit(s, annual)['unconfirmed'], 1)
        s['category_id'] = '2678121446835799037'
        item = audit(s, annual)['details'][0]
        self.assertEqual((item['project'], item['course_id'], item['status']),
                         ('建筑自动化（BA）控制系统', '5810', '符合'))
        annual['items'][0]['yearPlanTableTimeVos'][0]['startTime'] = '2026-11-16 00:00:00'
        self.assertEqual(audit(s, annual)['mismatched'], 1)
        annual['items'].pop(0)
        self.assertEqual(audit(s, annual)['unconfirmed'], 1)

    def test_course_inference_is_order_independent_and_rejects_conflicts(self):
        rows = [self.course('a', '简称', 23), self.course('b', '消防安全培训', '23')]
        annual = {'items': [plan('消防安全培训'), plan('设备管理培训')]}
        self.assertEqual(audit(snapshot(rows), annual)['matched'], 2)
        rows.append(self.course('c', '设备管理培训', 23))
        result = audit(snapshot(rows), annual)
        self.assertEqual((result['matched'], result['unconfirmed']), (2, 1))

    def test_multiple_courses_and_retakes_not_used_for_inference(self):
        rows = [self.course('a', '简称', 23, 24), self.course('b', '消防安全培训', 23),
                self.course('c', '消防安全培训（重考1）', 24), self.course('d', '简称', 24)]
        result = audit(snapshot(rows), {'items': [plan('消防安全培训')]})
        self.assertEqual((result['total'], result['matched'], result['unconfirmed']), (3, 1, 2))

    def test_customer_service_year_position_and_session_number(self):
        for name in ('客户服务部-客户服务培训四', '数据中心运维A1分部-2026客户服务培训四',
                     '平湖客服部-2026客户服务培训四'):
            result = audit(snapshot([training('1', name)]), {'items': [plan('客户服务培训2026'), plan('信息安全培训2026年客服部')]})
            self.assertEqual(result['matched'], 1, name)
            self.assertEqual(result['details'][0]['project'], '客户服务培训2026')
        result = audit(snapshot([training('1', '2026客户服务培训四')]),
                       {'items': [plan('客户服务培训2026', '2026-11-16 00:00:00')]})
        self.assertEqual(result['mismatched'], 1)
        result = audit(snapshot([training('1', '2026客户服务培训四与信息安全培训')]),
                       {'items': [plan('客户服务培训2026'), plan('信息安全培训')]})
        self.assertEqual(result['unconfirmed'], 1)
        result = audit(snapshot([training('1', '110kv变电站操作培训')]),
                       {'items': [plan('220kv变电站操作培训')]})
        self.assertEqual(result['unconfirmed'], 1)

    def test_matching_week_uses_report_scope_and_ignores_link_flag(self):
        s = snapshot([training('1', 'LFA8-供应商管理流程（2026年48周）'),
                          training('2', 'LFA8-供应商管理流程（重考1）')])
        r = audit(s, {'items': [plan()]})
        self.assertEqual((r['total'], r['matched'], r['mismatched']), (1, 1, 0))
        self.assertEqual(r['details'][0]['published_week'], '2026-W48')

    def test_non_plan_week_is_not_compliant(self):
        r = audit(snapshot([training('1', '供应商管理流程')]), {'items': [plan(date='2026-11-16 00:00:00')]})
        self.assertEqual(r['mismatched'], 1)
        self.assertEqual(r['details'][0]['planned_weeks'], ['2026-W47'])

    def test_unmatched_ambiguous_or_unavailable_stay_unconfirmed(self):
        for annual in ({'items': []}, {'items': [plan('另一培训')]},
                       {'items': [plan('供应商管理流程'), plan('配置管理流程')]}):
            r = audit(snapshot([training('1', '供应商管理流程与配置管理流程')]), annual)
            self.assertEqual(r['unconfirmed'], 1)
            self.assertEqual(r['mismatched'], 0)

    def test_publication_week_not_name_week_and_no_missing_plan_check(self):
        r = audit(snapshot([training('1', '供应商管理流程（2026年47周）')]),
                  {'items': [plan(), plan('尚未发布的其他主题')]})
        self.assertEqual(r['matched'], 1)
        self.assertEqual(len(r['details']), 1)

    def test_multiple_scheduled_weeks_and_first_second_boundary(self):
        p = plan(date='2026-11-16 00:00:01')
        p['yearPlanTableTimeVos'].append({'startTime': '2026-11-23 00:00:01'})
        r = audit(snapshot([training('1', '供应商管理流程', '2026-11-23 00:00:00'),
                            training('2', '供应商管理流程', '2026-11-30 00:00:00')]), {'items': [p]})
        self.assertEqual((r['total'], r['matched']), (1, 1))

    def test_conclusion_explicitly_compares_previous_week(self):
        timing = audit(snapshot([training('1', '供应商管理流程')]), {'items': [plan()]})
        self.assertIn('发布周符合上周的培训计划', conclusion(timing))
        for result in (dict(total=0, matched=0, mismatched=0, unconfirmed=0),
                       dict(total=1, matched=0, mismatched=0, unconfirmed=1),
                       dict(total=2, matched=1, mismatched=1, unconfirmed=0)):
            self.assertNotIn('均安排', conclusion(result))

    def test_optional_maintenance_qualifiers_and_retake_exclusion(self):
        for suffix in ('（预防）', '（预测）', '（预防+预测）'):
            result = audit(snapshot([training('1', 'A1供应商管理流程')]), {'items': [plan('供应商管理流程'+suffix)]})
            self.assertEqual(result['matched'], 1)
        result = audit(snapshot([training('1', '供应商管理流程（补考）')]), {'items': [plan()]})
        self.assertEqual(result['total'], 0)
        result = audit(snapshot([training('1', '供应商管理流程')]), {'items': [plan('供应商管理流程（预测）'), plan('供应商管理流程（预防）')]})
        self.assertEqual(result['matched'], 1)

    def test_six_confirmed_topic_variants(self):
        pairs = [('冷却塔操作（SOP）', '冷却塔操作培训'),
                 ('制冷单元操作（SOP）', '制冷单元操作培训'),
                 ('A3冷冻、冷却、生活补水系统操作培训操作', '冷冻、冷却、恒湿、生活补水系统操作培训'),
                 ('佛山A1数据中心-制冷单元操作（49周）', '制冷单元操作培训'),
                 ('润惠科技数据中心-A1-精密空调维护培训（49周）', '精密空调维护操作培训（预防）'),
                 ('A2-水冷精密空调维护培训（预防）（48周）', '精密空调维护操作培训（预防）')]
        for actual, planned in pairs:
            r = audit(snapshot([training('1', actual)]), {'items': [plan(planned)]})
            self.assertEqual(r['matched'], 1, actual)
        r = audit(snapshot([training('1', pairs[2][0])]), {'items': [plan(pairs[2][1], '2026-11-30 00:00:00')]})
        self.assertEqual(r['mismatched'], 1)
        self.assertEqual(audit(snapshot([training('1', '精密空调维护培训')]), {'items': [plan('精密空调操作培训')]})['unconfirmed'], 1)

    def test_cross_week_end_included_when_started_in_report_week(self):
        r = training('future','供应商管理流程')
        r['activity']['endTime']='2026-12-06 23:59:59'
        self.assertEqual(audit(snapshot([r]),{'items':[plan()]})['total'],1)

    async def test_complete_annual_plan_pagination(self):
        calls = []
        async def request(path, params):
            calls.append(params['page'])
            return {'total': 2, 'size': 1, 'page': params['page'], 'yearPlanTableVos': [
                {'id': str(params['page']), 'year': 2026, 'categoryId': 'cat'}]}
        result = await fetch_plans('cat', [2026], request=request)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(result['items']), 2)


if __name__ == '__main__':
    unittest.main()
