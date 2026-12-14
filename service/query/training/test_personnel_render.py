import unittest
from .analysis_render import personnel_department, personnel_names


class PersonnelRenderTests(unittest.TestCase):
    def test_department_removes_shifts_but_preserves_distinct_parents(self):
        cases = {'佛山 / A3分部A组（徐薛冰）': '佛山/A3分部',
                 '佛山 / 佛山A3分部制冷组': '佛山/A3分部',
                 '廊坊 / 弱电分部开发组': '廊坊/弱电分部',
                 '廊坊 / 全国运营监控中心A组（班长）': '廊坊/全国运营监控中心',
                 '廊坊 / 客户服务部': '廊坊/客户服务部'}
        for actual, expected in cases.items():
            self.assertEqual(personnel_department(actual), expected)

    def test_same_department_groups_names_without_merging_distinct_people(self):
        rows = [dict(user_id='1', name='张三', dept='佛山 / A3分部A组（甲）', watch_status='未观看'),
                dict(user_id='2', name='李四', dept='佛山 / A3分部B组（乙）', watch_status='未观看'),
                dict(user_id='3', name='张三', dept='佛山 / A1分部A组（丙）', watch_status='未观看')]
        result = personnel_names(rows)
        self.assertEqual(result, '（佛山/A3分部）\n张三、李四\n\n（佛山/A1分部）\n张三')
        self.assertEqual(personnel_names([]), '—')
