"""Training report with a wide history table and clickable PDF navigation."""
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
import re

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, A3, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import BaseDocTemplate, Frame, LongTable, NextPageTemplate, PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.platypus.tableofcontents import TableOfContents

from .analysis import analyze
from .summary import reporting_week, release_label
from reportlab.graphics.shapes import Drawing, Rect, String
from reportlab.graphics.charts.piecharts import Pie

BLUE = colors.HexColor('#134b70')
TINT = colors.HexColor('#e9f3fa')
LINE = colors.HexColor('#d9e7f0')
MUTED = colors.HexColor('#71859a')


def personnel_department(value):
    """Display the parent department, without shifts or shift leaders."""
    park, separator, dept = value.replace(' / ', '/').partition('/')
    if not separator:
        dept, park = park, ''
    if park and dept.startswith(park):
        dept = dept[len(park):]
    if '分部' in dept:
        dept = dept.split('分部', 1)[0] + '分部'
    else:
        dept = re.sub(r'[A-DＡ-Ｄ](?:班)?组.*$', '', dept)
        dept = re.sub(r'(?:常白|供配电|制冷|智能化)组[（(].*$', '', dept)
    return f'{park}/{dept}' if park else dept


def personnel_names(items):
    groups = {}
    for item in items:
        department = personnel_department(item['dept'])
        names = groups.setdefault(department, {})
        name = item['name']
        if item['watch_status'] == '观看状态待核对':
            name += '（观看状态待核对）'
        names[item['user_id']] = name
    return '\n\n'.join(f"（{dept}）\n{'、'.join(names.values())}"
                         for dept, names in groups.items()) or '—'


class TrainingDocument(BaseDocTemplate):
    def beforeDocument(self):
        self.navigation = []
        self.canv.showOutline()

    def afterFlowable(self, flowable):
        key = getattr(flowable, '_training_anchor', None)
        if key:
            title = flowable.getPlainText()
            level = getattr(flowable, '_training_level', 0)
            self.canv.bookmarkPage(key)
            self.canv.addOutlineEntry(title, key, level=level, closed=False)
            self.notify('TOCEntry', (level, title, self.page, key))
            self.navigation.append({'title': title, 'page': self.page, 'anchor': key, 'level': level})


def render_pdf(snapshot, target: Path, font: str, scope: str):
    snapshot = reporting_week(snapshot)
    a = analyze(snapshot)
    o = a['overview']
    first, retake = a['by_type']
    if 'RzTraining' not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont('RzTraining', font))
    body = ParagraphStyle('Body', fontName='RzTraining', fontSize=9, leading=15,
                          wordWrap='CJK', spaceAfter=8, textColor=colors.HexColor('#22303f'))
    small = ParagraphStyle('Small', parent=body, fontSize=8, leading=12, spaceAfter=0)
    heading = ParagraphStyle('Heading', parent=body, fontSize=14, leading=22,
                             textColor=BLUE, spaceAfter=12, spaceBefore=8)
    subheading = ParagraphStyle('Subheading', parent=heading, fontSize=11, leading=18, spaceBefore=14)
    title = ParagraphStyle('Title', parent=heading, fontSize=21, leading=30, spaceBefore=18, spaceAfter=14)
    meta = ParagraphStyle('Meta', parent=body, fontSize=8, leading=14, textColor=MUTED)
    toc_style = ParagraphStyle('Toc', parent=body, fontSize=10, leading=20, textColor=BLUE, spaceBefore=4)
    toc_sub = ParagraphStyle('TocSub', parent=toc_style, leftIndent=14, fontSize=9, leading=17)

    def p(text, style=body):
        return Paragraph(escape(str(text if text is not None else '未提供')).replace('\n', '<br/>'), style)

    def pct(value):
        return f'{value:.2%}' if value is not None else '—'

    def section(text, anchor, *, level=0):
        flow = p(text, heading if level == 0 else subheading)
        flow._training_anchor = anchor
        flow._training_level = level
        return flow

    def table(headers, rows, widths):
        if not rows:
            return p('本期无对应记录。')
        t = LongTable([[p(h, small) for h in headers]] + [[p(c, small) for c in row] for row in rows],
                      colWidths=widths, repeatRows=1, hAlign='LEFT', splitInRow=1)
        t.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), TINT), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 5), ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 7), ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
            ('LINEBELOW', (0, 0), (-1, 0), .6, colors.HexColor('#7ba7cf')),
            ('LINEBELOW', (0, 1), (-1, -1), .25, LINE),
        ]))
        return t

    end_date = datetime.fromisoformat(snapshot['end_exclusive']).date() - timedelta(days=1)
    period = f"{snapshot['start'][:10]} ~ {end_date}"
    captured = snapshot['snapshot_at'][:16].replace('T', ' ')
    toc = TableOfContents()
    toc.levelStyles = [toc_style, toc_sub]
    toc.dotsMinLevel = 0
    story = [p('培训数据分析周报', title), p(scope, heading),
             p(f'{captured}　报告周期：{period}　培训活动：{o["activities"]} 项', meta),
             Spacer(1, 18), p('目录', heading), toc, PageBreak(),
             section('1. 培训概览', 'training-1')]

    cards = []
    for label, value in [('统计周开展培训数', o['activities']), ('参训人数', o['people']),
                         ('参训人次', o['total']), ('培训合格率', pct(o['pass_rate']))]:
        cards.append(Paragraph(f'<font color="#71859a" size="8">{escape(label)}</font><br/>'
                               f'<font color="#134b70" size="18">{escape(str(value))}</font>',
                               ParagraphStyle('Card', parent=body, leading=25, alignment=1)))
    card_table = Table([cards], colWidths=[127.5]*4)
    card_table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), TINT),
                                   ('TOPPADDING', (0, 0), (-1, -1), 12), ('BOTTOMPADDING', (0, 0), (-1, -1), 12)]))
    story += [card_table, Spacer(1, 14),
              p(f"本期培训活动 {o['activities']} 项，参训 {o['people']} 人、{o['total']} 人次；合格 {o['passed']} 人次，未合格 {o['pending']} 人次，合格率 {pct(o['pass_rate'])}。")]
    if snapshot.get('published_count') is not None:
        story.append(p(f"补充发布信息：上周按系统创建时间统计发布培训 {snapshot['published_count']} 项；下文均围绕上周开始的培训。", meta))
    parks = snapshot.get('park_overview', [])
    if parks:
        story.append(section('园区培训概览', 'training-parks', level=1))
        story += [table(['园区', '培训活动数', '参训人数', '参训人次', '未合格人次', '合格率'],
                   [[r['park'],r['activities'],r['people'],r['person_records'],r['learning_incomplete'],
                     pct(r['learning_complete']/r['person_records']) if r['person_records'] else '—'] for r in parks], [85]*6)]
        highest = max(parks, key=lambda r:r['activities'])
        story.append(p(f"{highest['park']}园区本期开始的培训活动最多，共 {highest['activities']} 项；各园区合格率按合格人次除以应参训人次计算。"))
    story.append(section('培训首补考构成', 'training-types', level=1))
    if first['activities']+retake['activities']:
        drawing=Drawing(510,115)
        pie=Pie();pie.x=5;pie.y=5;pie.width=100;pie.height=100
        pie.data=[first['activities'],retake['activities']];pie.labels=['','']
        pie.slices[0].fillColor=BLUE;pie.slices[1].fillColor=colors.HexColor('#69b9b0')
        drawing.add(pie)
        for i,(label,value,color) in enumerate([('首考',first['activities'],BLUE),('补考',retake['activities'],colors.HexColor('#69b9b0'))]):
            drawing.add(Rect(135,75-i*30,10,10,fillColor=color,strokeColor=None))
            drawing.add(String(155,76-i*30,f'{label}培训：{value} 项',fontName='RzTraining',fontSize=10))
        story.append(drawing)
    story += [table(['培训类型','培训活动数','参训人数','参训人次','未合格人次','合格率'],
                    [[x['type'],x['activities'],x['people'],x['total'],x['pending'],pct(x['pass_rate'])] for x in a['by_type']],[85]*6),
              p(f"首考培训 {first['activities']} 项，合格率 {pct(first['pass_rate'])}；补考培训 {retake['activities']} 项，合格率 {pct(retake['pass_rate'])}。人数按人员ID去重，人次按每项培训分别累计。"),
              PageBreak(), section('2. 年度计划执行','training-2')]
    from .plan_timing import report_timing
    timing = report_timing(snapshot, snapshot['publication_timing']) if 'publication_timing' in snapshot else None
    if timing is not None:
        published = {r['activity']['id']:r['activity'] for r in snapshot['activities']}
        published_retakes = sum(release_label(r['name'])=='补考' for r in published.values())
        summary_headers = ['统计周开展培训数','纳入核对（首考）','符合计划','不符合计划','符合率']
        summary_values = [len(published), timing['total'], timing['matched'], timing['mismatched'], pct(timing['matched']/timing['total']) if timing['total'] else '—']
        if timing['unconfirmed']:
            summary_headers.insert(4,'待确认')
            summary_values.insert(4,timing['unconfirmed'])
        story.append(table(summary_headers,[summary_values],[510/len(summary_headers)]*len(summary_headers)))
        story.append(p(f"本期开始培训 {len(published)} 项，其中补考 {published_retakes} 项不参与计划开始周核对；符合率按符合计划的首考数除以纳入核对的首考总数计算。本节与第一章使用相同统计范围。"))
        from .plan_timing import mismatch_reason
        mismatches=[r for r in timing['details'] if r['status']=='不符合']
        if mismatches:
            story += [section('培训计划时间偏差明细','training-plan-mismatches',level=1),
                      table(['部门','培训名称','发布人','开始时间','计划安排周','不符合原因'],
                            [[r.get('department','未提供'),r['training_name'],r.get('creator','未提供'),r['published_at'],
                              '\n'.join(r['planned_weeks']),mismatch_reason(r)] for r in mismatches],[45,140,40,70,90,125])]
        if timing['unconfirmed']:
            story += [p('待确认表示尚不能唯一确定培训主题或计划周，不认定为发布时间不符合。'),
                      table(['部门','培训名称','待确认原因'],[[r.get('department','未提供'),r['training_name'],r['reason']] for r in timing['details'] if r['status']=='待确认'],[80,230,200])]
    else:
        story.append(p('年度计划核对数据尚未取得。'))
    story += [PageBreak(), section('3. 培训进行与人员合格','training-3'),
              p('时间状态按取数时的开始、结束时间判定；全员合格按该项培训全部人员完成状态判定。'),
              table(['时间状态','培训活动数','参训人次','合格人次','不合格人次','合格率'],
                    [[x['phase'],x['activities'],x['total'],x['passed'],x['pending'],pct(x['pass_rate'])]
                     for x in a['by_phase'] if x['phase'] in ('已到期','进行中')],[80,80,90,85,90,85])]
    expired_pending = [x for x in a['pending'] if x['phase']=='已到期']
    expired_people = len({x['user_id'] for x in expired_pending})
    expired_unwatched = sum(x['watch_status']=='未观看' for x in expired_pending)
    story += [section('未合格人员清单','training-pending-people',level=1),
              p(f"已到期培训中未合格 {len(expired_pending)} 人次，涉及 {expired_people} 人，其中未观看 {expired_unwatched} 人次。首考与补考按类型分组排列于同一张表。")]
    # Group names under their parent departments within each training/status cell.
    exceptions = {}
    for item in expired_pending:
        group = exceptions.setdefault(item['activity_id'], {**item, 'unwatched': [], 'unqualified': []})
        group['unwatched' if item['watch_status'] == '未观看' else 'unqualified'].append(item)
    rows = sorted(exceptions.values(), key=lambda x:(x['type']!='首考', x['activity'], x['activity_id']))
    story.append(table(['类型','培训名称','开始时间','结束时间','未观看名单','不合格人员'],
                       [[x['type'],x['activity'],x['start'],x['end'],
                         personnel_names(x['unwatched']),personnel_names(x['unqualified'])] for x in rows], [30,110,60,60,125,125]))

    history = a.get('retake_history')
    from .retake_history import compact_unresolved
    compact = compact_unresolved(history or {})
    history_size = A4
    story += [PageBreak(), section('4. 遗留问题','training-4')]
    if history is None:
        story.append(p('补考历史尚未采集。'))
    elif not compact:
        story.append(p('本期可核验的已到期培训中，未发现连续两次未通过的人员。'))
    else:
        story.append(table(['人员所在部门','人员名称','连续未通过次数','对应考试名称'],
                           [[r['dept'],r['name'],r['failures'],'\n'.join(f"{i+1}. {name}" for i,name in enumerate(r['exams']))] for r in compact], [100,60,80,270]))

    story += [NextPageTemplate('portrait'), PageBreak(), section('5. 周度对比','training-5')]
    previous = snapshot.get('previous_week', {})
    if previous.get('available'):
        before = previous['overview']
        period_before = previous['snapshot']['start'][:10]+' 至 '+(datetime.fromisoformat(previous['snapshot']['end_exclusive'])-timedelta(days=1)).strftime('%Y-%m-%d')
        story.append(p(f'本期（{period}）与前一统计周（{period_before}）使用相同园区、部门及时间筛选口径。人员状态均为各次取数时的快照。'))
        metrics=[('培训活动数','activities'),('参训人数','people'),('参训人次','total'),('合格人次','passed'),('未合格人次','pending'),('未合格人数','pending_people'),('未观看人次','unwatched')]
        story.append(table(['指标','前一周','本期','变化'],[[name,before[key],o[key],f"{o[key]-before[key]:+d}"] for name,key in metrics]+[
            ['合格率',pct(before['pass_rate']),pct(o['pass_rate']),f"{(o['pass_rate']-before['pass_rate'])*100:+.2f} 个百分点" if o['pass_rate'] is not None and before['pass_rate'] is not None else '无可比基数']], [150,110,110,140]))
        delta = o['activities']-before['activities']
        story.append(p(f"本期培训活动数较前一周{'增加' if delta>=0 else '减少'} {abs(delta)} 项，参训人次变化 {o['total']-before['total']:+d}，未合格人次变化 {o['pending']-before['pending']:+d}。培训数量和参训规模同时变化，合格率与未合格人数需结合阅读。"))
        if o['pass_rate'] is not None and before['pass_rate'] is not None:
            story.append(p(f"本期合格率较前一周变化 {(o['pass_rate']-before['pass_rate'])*100:+.2f} 个百分点。两周的培训主题和人员构成可能不同，这一差异反映汇总结果变化，不能单独证明培训效果改善或下降。"))
    else:
        story.append(p('前一统计周数据尚未取得，暂不作周度比较，避免将缺失数据当作零。'))
    story += [Spacer(1,14), p(f'统计说明：人员状态为取数时快照（{captured}），无法还原历史截止状态。主统计仅按培训开始时间在报告周内筛选；历史记录不重复计入本期总量。', meta)]

    def decorate(canvas, doc):
        canvas.setFont('RzTraining', 7)
        canvas.setFillColor(MUTED)
        width, height = doc.pageTemplate.pagesize
        canvas.drawString(42, height-24, captured)
        canvas.drawRightString(width-42, height-24, '培训数据分析周报')
        canvas.drawString(42, 22, period)
        canvas.drawRightString(width-42, 22, str(doc.page))
    doc = TrainingDocument(str(target), pagesize=A4, leftMargin=42, rightMargin=42,
                           topMargin=42, bottomMargin=42, title='培训数据分析周报', author='智能运维平台')
    def page_template(name, size):
        width, height = size
        frame = Frame(42, 42, width-84, height-84, id=name, leftPadding=0, rightPadding=0,
                      topPadding=0, bottomPadding=0)
        return PageTemplate(id=name, frames=[frame], onPage=decorate, pagesize=size)
    doc.addPageTemplates([page_template('portrait', A4), page_template('history', history_size)])
    doc.multiBuild(story)
    return doc.navigation
