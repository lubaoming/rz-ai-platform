"""First-release week vs annual-plan week only; no coverage or missing-training audit."""
from collections import Counter
from datetime import datetime, timedelta
import re

from .client import get, TrainingError
from .summary import TZ, created_at, release_label, reporting_week, started_at


def normalized(text):
    # Customer-service plans append their year to the topic, while releases put
    # it before the topic and append the session number (e.g. 培训四).
    # Ignore only this confirmed metadata suffix; keep equipment/topic numbers.
    text = re.sub(r'(客户服务培训)\s*20\d{2}年?(?!\d)', r'\1', text or '')
    text = re.sub(r'[（(]\s*(?:预防|预测)(?:\s*[+＋、/]\s*(?:预防|预测))*\s*[）)]', '', text or '')
    text = re.sub(r'[（(]\s*SOP\s*[）)]', '', text, flags=re.I)
    text = re.sub(r'[^\w\u4e00-\u9fff]', '', text).lower()
    # Explicit topic aliases confirmed for the six previously unmatched trainings.
    text = text.replace('冷冻冷却生活补水系统', '冷冻冷却恒湿生活补水系统')
    text = text.replace('水冷精密空调', '精密空调')
    text = text.replace('培训', '').replace('维护操作', '维护')
    return re.sub(r'操作(?:操作)+', '操作', text)


def monday(value):
    return value.date() - timedelta(days=value.weekday())


def label(day):
    year, week, _ = day.isocalendar()
    return f'{year}-W{week:02d}'


async def fetch_plans(category, years, *, request=get):
    records = []
    for year in sorted(set(years)):
        params = dict(categoryId=category, year=year, page=1, size=10000,
                      trainingTarget='', projectName_keyword='', discipline='', bigCategory='')
        first = await request('/training/backend/v1/year-plan-table/index', params)
        if not isinstance(first, dict) or not isinstance(first.get('total'), int) or first['total'] < 0:
            raise TrainingError('年度计划列表结构无效')
        if first['total'] == 0 and first.get('yearPlanTableVos') == []:
            continue
        size = first.get('size')
        if not isinstance(size, int) or size <= 0:
            raise TrainingError('年度计划分页参数无效')
        rows = []
        page = 1
        while True:
            d = first if page == 1 else await request('/training/backend/v1/year-plan-table/index', {**params, 'page': page})
            if d.get('total') != first['total'] or d.get('page') != page or not isinstance(d.get('yearPlanTableVos'), list):
                raise TrainingError('年度计划分页发生变化')
            rows.extend(d['yearPlanTableVos'])
            if len(rows) >= first['total']:
                break
            if not d['yearPlanTableVos']:
                raise TrainingError('年度计划分页缺少记录')
            page += 1
        if len(rows) != first['total'] or len({r['id'] for r in rows}) != len(rows):
            raise TrainingError('年度计划分页不完整或重复')
        if any(r.get('year') != year or str(r.get('categoryId')) != category for r in rows):
            raise TrainingError('年度计划年度或分类范围不符')
        records.extend(rows)
    return {'fetched_at': datetime.now(TZ).isoformat(), 'items': records}


# 年度计划接口不含课程 ID。按部门记录已核对的跨周对应关系。
# 廊坊 B1M1 第40周的 BA控制系统操作培训与第51周的 BA操作培训共用课程。
COURSE_PROJECTS = {
    ('2678121446835799037', '5810'): '建筑自动化（BA）控制系统',
}


def single_course_id(row):
    records = [record for page in row.get('statistics_pages') or []
               for record in page.get('courseRecordList') or []]
    ids = {str((record.get('course') or {}).get('id') or '').strip() for record in records}
    return next(iter(ids)) if len(ids) == 1 else None


def name_matches(name, plans):
    title = normalized(name)
    matches = [r for r in plans if normalized(r.get('projectName')) and
               normalized(r['projectName']) in title]
    # 只保留最长的包含项，独立主题的歧义留给人工核对。
    return [r for r in matches if not any(normalized(r['projectName']) != normalized(o['projectName']) and
            normalized(r['projectName']) in normalized(o['projectName']) for o in matches)]


def audit(snapshot, annual):
    start, end = datetime.fromisoformat(snapshot['start']), datetime.fromisoformat(snapshot['end_exclusive'])
    candidates = {r['activity']['id']: r for r in reporting_week(snapshot)['activities']}
    first = [r['activity'] for r in candidates.values() if release_label(r['activity']['name']) == '首考']
    plans = annual.get('items', [])
    by_name = {p['id']: name_matches(p['name'], plans) for p in first}
    course_ids = {p['id']: single_course_id(candidates[p['id']]) for p in first}
    # 仅从同部门、本期首考的原始名称匹配提取证据，禁止推断结果反向传播。
    topics = {}
    for aid, cid in course_ids.items():
        if not cid:
            continue
        titles = topics.setdefault(cid, set())
        known = COURSE_PROJECTS.get((str(snapshot.get('category_id')), cid))
        if known:
            titles.add(normalized(known))
        titles.update(normalized(r['projectName']) for r in by_name[aid])
    output = []
    for p in sorted(first, key=lambda p: (p['startTime'], p['id'])):
        week = monday(started_at(p))
        item = dict(activity_id=p['id'], training_name=p['name'], published_at=p['startTime'], created_at=p.get('createdAt'),
                    published_week=label(week), creator=p.get('createUserName') or '未提供', project='', plan_ids=[], planned_weeks=[], status='待确认', reason='')
        matches = by_name[p['id']]
        cid = course_ids[p['id']]
        if not matches and cid and len(topics[cid]) == 1:
            topic = next(iter(topics[cid]))
            matches = [r for r in plans if normalized(r.get('projectName')) == topic]
            if matches:
                item.update(match_method='course_id', course_id=cid)
        if annual.get('error') or not plans:
            item['reason'] = '年度计划数据不可用，不能判断发布时间是否符合'
        elif not matches:
            item['reason'] = '未唯一识别年度计划培训类，不据此判断时间不符合'
        elif len({normalized(r['projectName']) for r in matches}) != 1:
            item['reason'] = '对应多个培训类，需确认主题后核对发布时间'
        else:
            item['project'] = matches[0]['projectName']
            item['plan_ids'] = [r['id'] for r in matches]
            scheduled = set()
            bad_date = False
            for r in matches:
                for slot in r.get('yearPlanTableTimeVos', []):
                    try:
                        value = datetime.strptime(slot['startTime'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
                        scheduled.add(monday(value))
                    except (KeyError, ValueError, TypeError):
                        bad_date = True
            item['planned_weeks'] = [label(d) for d in sorted(scheduled)]
            if week in scheduled:
                item.update(status='符合', reason='首考发布周属于对应培训类的年度计划安排周')
            elif bad_date or not scheduled:
                item['reason'] = '对应年度计划的周安排数据不完整'
            else:
                item.update(status='不符合', reason=f"实际发布于 {label(week)}；对应计划安排在 {'、'.join(item['planned_weeks'])}，未安排在实际发布周")
        output.append(item)
    counts = Counter(r['status'] for r in output)
    groups = {}
    for row in output:
        key = (row['project'] or '培训类待确认', row['published_week'], tuple(row['planned_weeks']), row['status'])
        g = groups.setdefault(key, dict(project=key[0], published_week=key[1], planned_weeks=list(key[2]), status=key[3], count=0))
        g['count'] += 1
    for item in output:
        if item['status'] == '不符合':
            item['reason'] = mismatch_reason(item)
    return {'scope': '仅核对首考培训发布周，不检查对象覆盖、培训结束、漏发或补考',
            'total': len(output), 'matched': counts['符合'], 'mismatched': counts['不符合'], 'unconfirmed': counts['待确认'],
            'details': output, 'groups': list(groups.values()), 'annual_fetched_at': annual.get('fetched_at')}


def conclusion(timing):
    """State publication-week compliance without treating unknown or empty data as success."""
    total = timing['total']
    if not total:
        return '上周没有可核对的首考培训活动，暂无发布时间与培训计划的符合性结论。'
    if timing['matched'] == total:
        return (f"上周发布的 {total} 项首考培训活动，其对应培训类均安排在年度培训计划的上周，"
                '发布周符合上周的培训计划。')
    return (f"上周发布的 {total} 项首考培训活动中，{timing['matched']} 项发布周符合上周的培训计划，"
            f"{timing['mismatched']} 项不符合，{timing['unconfirmed']} 项待确认。")


def mismatch_reason(item):
    def week(value):
        year, number = value.split('-W')
        return f'{year}年第{int(number)}周'
    planned = '、'.join(week(v) for v in item['planned_weeks'])
    return (f"按照年度计划应在{planned}发布；实际开始于{item['published_at']}（{week(item['published_week'])}）发布，未按照计划时间发布。")


def report_timing(snapshot, timing):
    """Also constrain stored audits to the report's current activity IDs."""
    ids = {r['activity']['id'] for r in reporting_week(snapshot)['activities']}
    details = [r for r in timing.get('details', []) if r['activity_id'] in ids]
    counts = Counter(r['status'] for r in details)
    groups = {}
    for row in details:
        key = (row['project'] or '培训类待确认',row['published_week'],tuple(row['planned_weeks']),row['status'])
        group = groups.setdefault(key,dict(project=key[0],published_week=key[1],planned_weeks=list(key[2]),status=key[3],count=0))
        group['count'] += 1
    return {**timing, 'groups':list(groups.values()), 'details':details, 'total':len(details),
            'matched':counts['符合'], 'mismatched':counts['不符合'], 'unconfirmed':counts['待确认']}
