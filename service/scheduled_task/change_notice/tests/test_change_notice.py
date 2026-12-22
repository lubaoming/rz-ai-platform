"""每日变更统计自检（纯 assert、不连库）：七种报文解析（lf/bracket/plain/ph/repair/part + card）、
只统计真人文本（跳过交互占位卡片）、ph 楼宇映射、配对去重、类型分桶、
负责人姓名归一（剥电话/负责人优先值班兜底）、等级匹配、页面导出 xlsx（等级匹配列 + 重点列底色）、
结果缓存/快照编解码/键、抽取有界并发。"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from service.scheduled_task.change_notice import build, parse

_TZ = ZoneInfo('Asia/Shanghai')
_T0 = int(datetime(2026, 11, 19, 7, 49, tzinfo=_TZ).timestamp())

_LF_START = (
  '【变更开始-通知】 | 变更工单号：RZKJ-LF-A1-ZL-BG-20261026-13 | 变更地点：A1数据中心 | '
  '变更内容：冷塔季度维护 | 变更等级：中级 | 变更影响范围：M3模组 | 现场负责人：崔海朋 | '
  '计划开始时间:2026-11-19 08:30 | 计划结束时间:2026-11-19 18:30 | '
  '变更描述：根据2026年制冷设备维护计划，对A1数据中心M3模组3#冷塔进行季度维护。')
_LF_DONE = (
  '【变更完成-通知】 | 变更工单号：RZKJ-LF-A1-ZL-BG-20261026-13 | 变更地点：A1数据中心 | '
  '变更内容：冷塔季度维护 | 变更等级：中级 | 变更范围：M3模组 | 现场负责人：崔海朋 | '
  '开始时间:2026-11-19 08:35 | 结束时间:2026-11-19 17:02 | 变更描述：季度维护完成。')

# 2026-11-24 A18 实测：同一工单跨班次做两轮，两轮窗口与负责人均不同 → 应算两次变更。
_A18_START1 = (
  '【变更开始-通知】 | 变更工单号：RZKJ-LF-A18-GPD-BG-20261111-3 | 变更地点：A18数据中心 | '
  '变更内容：UPS 电池组更换 | 变更等级：中级 | 现场负责人：姚天毅、崔浩 | '
  '开始时间:2026-11-24 06:30 | 结束时间:2026-11-24 08:30')
_A18_DONE1 = (
  '【变更完成-通知】 | 变更工单号：RZKJ-LF-A18-GPD-BG-20261111-3 | 变更地点：A18数据中心 | '
  '变更内容：UPS 电池组更换 | 变更等级：中级 | 现场负责人：姚天毅、崔浩 | '
  '开始时间:2026-11-24 06:30 | 结束时间:2026-11-24 07:45')
_A18_START2 = (
  '【变更开始-通知】 | 变更工单号：RZKJ-LF-A18-GPD-BG-20261111-3 | 变更地点：A18数据中心 | '
  '变更内容：UPS 电池组更换 | 变更等级：中级 | 现场负责人：王新恒、张秀峰 | '
  '开始时间:2026-11-24 08:45 | 结束时间:2026-11-24 18:00')

_PH = (
  '【ET15机房Y楼-维护通告】开启 | 1、标题：低压柜季度预防性维护 | 2、位置：Y楼 | '
  '3、内容：低压柜季度预防性维护 | 4、时间：2026年11月19日  8:40-22：00 | '
  '5、原由：按照2026年度维护计划对低压柜进行季度预防性维护 | 6、人员：张作霖、朱冯汶 | '
  '7、影响：基础设施无影响， IT供电无影响 | 8、通报：已告知值班人员，驻场人员，IT人员 | '
  '9、进度：今日维护工作前准备工作已完成')

_BRACKET = (
  '【变更开始-A1-M2-403机房机柜加电阈值设置】 | 【变更单号】RZKJ-FS-A1-ZNH-YZ-20261117-1 | '
  '【变更等级】高 | 【计划开始时间】2026年11月17日 13:00 | '
  '【计划结束时间】2026年11月17日 14:30 | 【操作原因】A1-M2-403机房机柜加电，需进行阈值设置； | '
  '【影响范围】模组11-403机房-10#列头柜； | 【相关告警】阈值设置期间会产生单路列头柜支路开关状态报警； | '
  '【进展情况】人员已准备就绪； | 【变更描述】按照客户上电工单需求，对A1数据中心-M2模组： | '
  '403机房：10-4；')

# 佛山实测（2026-12-02，RZKJ-FS-A3-GPD-BG-20261119-1）：「开始」通知把日期写错成 11-4，
# 随后以「更正：」重发正确的 12-2 窗口，最后发「结束」。错发那条若被当成独立变更，会留下
# 计划窗口在 11-04 的「进行中」幽灵行 —— 「更正：」开头的那条应顶替它。
_FS_CORR_START1 = (
  '【变更开始-A3-M1-直流配电屏月度维护】\n'
  '【变更单号】RZKJ-FS-A3-GPD-BG-20261119-1\n'
  '【变更等级】低风险\n'
  '【计划开始时间】2026-11-4-11:30\n'
  '【计划结束时间】2026-11-4-22:00\n'
  '【现场负责人】梁伟文 ：18666094221\n')
_FS_CORR_START2 = (
  '更正： 【变更开始-A3-M1-直流配电屏月度维护】\n'
  '【变更单号】RZKJ-FS-A3-GPD-BG-20261119-1\n'
  '【变更等级】低风险\n'
  '【计划开始时间】2026-12-2-11:40\n'
  '【计划结束时间】2026-12-2-22:00\n'
  '【现场负责人】梁伟文 ：18666094221\n')
_FS_CORR_DONE = (
  '【变更完成-A3-M1-直流配电屏月度维护】\n'
  '【变更单号】RZKJ-FS-A3-GPD-BG-20261119-1\n'
  '【变更等级】低风险\n'
  '开始时间：2026-12-2-11:40\n'
  '结束时间：2026-12-2-18:30\n'
  '【现场负责人】梁伟文 ：18666094221\n')

_CQ_HTML = (
  '<p>【变更开始-A1-M1-AB系统A路三相相电压阈值】</p>'
  '<p>【变更单号】RZKJ-CQ-A1-ZNH-YZ-20261119-1</p><p>【变更等级】高风险</p>'
  '<p>【计划开始时间】2026-11-19 09:22</p><p>【计划结束时间】2026-11-19 10:15</p>'
  '<p>【操作原因】市电电压波动，现调整AB系统A路三相相电压阈值</p>'
  '<p>【影响范围】AB系统A路中压柜；</p><p>【进展情况】人员已准备就绪；</p>')

_REPAIR = (
  '【维修变更开始】空调漏水维修 | 【故障维修单号】RZKJ-HZ-A1-ZL-WX-20261119-1 | 【变更等级】中 | '
  '【计划开始时间】2026-11-19 10:00 | 【计划结束时间】2026-11-19 12:00 | '
  '【操作原因】空调漏水维修 | 【影响范围】A1-M1-101机房 | '
  '【现场联系人】值班电话：0752-8883801 值班工程师：孟欣 15130286145 | '
  '【相关负责人】孟欣 15130286145 | 【发送范围】润泽&腾讯客户沟通群')
_REPAIR_DONE = (
  '【维修变更结束】空调漏水维修 | 【故障维修单号】RZKJ-HZ-A1-ZL-WX-20261119-1 | 【变更等级】中 | '
  '【计划开始时间】2026-11-19 10:00 | 【计划结束时间】2026-11-19 12:00 | '
  '【操作原因】空调漏水维修 | 【影响范围】A1-M1-101机房 | '
  '【相关负责人】孟欣 15130286145 | 【发送范围】润泽&腾讯客户沟通群')

# 惠州 A2/A3 的「地点在括号里、动词在括号外」格式（2026-12-02 口径纳入）。
_PART_START = (
  '【A2分部】-变更开始通知\n'
  '变更单号：RZKJ-HZ-A2-ZL-BG-20261202-1\n'
  '变更名称：A2-M2-冷冻站补水泵更换\n'
  '变更等级：中级\n'
  '计划开始时间：2026-12-02 09:00\n'
  '计划结束时间：2026-12-02 17:00\n'
  '现场负责人：张三\n')
_PART_DONE = (
  '【A2分部】-变更结束通知\n'
  '变更单号：RZKJ-HZ-A2-ZL-BG-20261202-1\n'
  '变更名称：A2-M2-冷冻站补水泵更换\n'
  '变更等级：中级\n'
  '计划开始时间：2026-12-02 09:00\n'
  '计划结束时间：2026-12-02 17:00\n'
  '实际开始时间：2026-12-02 09:10\n'
  '实际结束时间：2026-12-02 16:20\n'
  '现场负责人：张三\n')

# 惠州明文形态（plain）：`【变更开始】<标题在括号外>` + 方括号字段（复用 bracket 解析）。
_PLAIN_START = (
  '【变更开始】A3数据中心CCTV视频安防监控系统季度维护\n'
  '【变更单号】RZKJ-HZ-A3-ZNH-BG-20261119-1\n'
  '【变更等级】高\n'
  '【阈值计划开始时间】2026-11-19 10:00\n'
  '【阈值计划结束时间】2026-11-19 12:00\n'
  '【操作原因】季度维护\n')
_PLAIN_DONE = (
  '【变更结束】A3数据中心CCTV视频安防监控系统季度维护\n'
  '【变更单号】RZKJ-HZ-A3-ZNH-BG-20261119-1\n'
  '【变更等级】高\n'
  '【实际开始时间】2026-11-19 10:05\n'
  '【实际结束时间】2026-11-19 11:30\n'
  '【操作原因】季度维护\n')

# 重庆：`【值班工程师】` 单独成行（原先不在别名表里 → 当成上一条续行，把负责人
# 污染成带【】的原文片段）
_CQ_CONTACT = (
  '【变更开始-A2-M1-低压柜检修】\n'
  '【变更单号】RZKJ-CQ-A2-ZNH-YZ-20261119-2\n'
  '【变更等级】中级\n'
  '【计划开始时间】2026-11-19 14:00\n'
  '【计划结束时间】2026-11-19 16:00\n'
  '【影响范围】A2-M1 配电区域\n'
  '【值班工程师】孟欣 15130286145\n')

_DUTY = 'A-1 11月19日 白班值班人员： | 供配电: 尹朝露 张月明 白峻豪 | 制冷: 郭俊迪 董阔'

# 廊坊实测（2026-11-19）：`实际开始时间 / 实际结束时间 / 完成时间` 已登记为
# 实际开始/结束（确定性解析）；仅 `变更完成描述` 仍未登记，记为 `unknown` 交模型兜底，
# 且不再并入前一条字段（原先会污染「现场负责人」）。
_LF_UNKNOWN = (
  '【变更完成-通知】 | 变更工单号：RZKJ-LF-A5-ZL-BG-20261119-7 | 变更地点：A5数据中心 | '
  '变更内容：UPS 季度维护 | 变更等级：中级 | 变更影响范围：M1模组 | 现场负责人：李四 | '
  '实际开始时间:2026-11-19 16:07 | 实际结束时间:2026-11-19 17:26 | '
  '计划开始时间:2026-11-19 16:00 | 计划结束时间:2026-11-19 18:00 | '
  '完成时间:2026-11-19 17:26 | 变更完成描述：UPS 季度维护完成，运行正常。')

# 影响范围内的续行（无语义提示词）仍按续行，不能记成缺失字段。
_LF_SCOPE_CONT = (
  '【变更开始-通知】\n'
  '变更工单号：RZKJ-LF-A5-ZL-BG-20261119-8\n'
  '变更地点：A5数据中心\n'
  '变更内容：配电检修\n'
  '变更等级：中级\n'
  '变更影响范围：M1 M2\n'
  '5F-3#电力室:\n'
  '现场负责人：王五\n'
  '计划开始时间：2026-11-19 08:00\n'
  '计划结束时间：2026-11-19 12:00\n')


# 重庆生产原文（2026-11-22 11:42，工单 RZKJ-CQ-A2-ZL-GZ-20261121-1）：联系人、值班工程师、
# 变更负责人三个标签堆在一起。「变更操作人」列按「负责人优先、值班兜底」只取变更负责人（朱传佳），
# 值班工程师里的秦昊不进该列；号码一律剥掉。
_CQ_LIVE = (
  '<p>【变更开始-A2-M1-4#二次泵维修】</p>'
  '<p>【变更单号】RZKJ-CQ-A2-ZL-GZ-20261121-1</p>'
  '<p>【变更等级】中级</p>'
  '<p>【计划开始时间】2026-11-22 11:00</p>'
  '<p>【计划结束时间】2026-11-22 13:00</p>'
  '<p>【现场联系人】值班电话：023-68174134/023-68174135</p>'
  '<p>【值班工程师】朱传佳：18600886680</p>'
  '<p>秦   昊：16636732002</p>'
  '<p>【变更负责人】朱传佳：18600886680</p>')

# 只有值班电话、无任何姓名：负责人列留空，交模型兜底（needs_llm=True）。
_CQ_PHONE_ONLY = (
  '<p>【变更开始-A2-M1-某检修】</p>'
  '<p>【变更单号】RZKJ-CQ-A2-ZL-GZ-20261121-2</p>'
  '<p>【现场联系人】值班电话：023-68174134/023-68174135</p>')

# 佛山实测（2026-12-03，RZKJ-FS-A3-GPD-BG-20261119-3）：`值班室电话：…` 曾被剥出残余「室电话」
# 当成现场负责人。冒号左侧是字段标签，只取真正的联系人姓名。
_FS_CONTACT = (
  '【变更开始-A3-M1-驻场维护】\n'
  '【变更单号】RZKJ-FS-A3-GPD-BG-20261119-3\n'
  '【变更等级】低风险\n'
  '【计划开始时间】2026-11-19 09:00\n'
  '【计划结束时间】2026-11-19 11:00\n'
  '【现场联系人】值班室电话：0757-88861571    值班工程师：张羽俊 13535865311\n'
  '【相关负责人】梁伟文 ：18666094221\n')

# 惠州 part 实测：一条报文同时含「变更操作人 / 相关负责人 / 现场联系人(值班)」三个标签。
# 三档口径：有「变更操作人」就只取它，其余标签与值班名单不并入（一张卡片 4~6 人的根因）。
_PART_OPERATOR = (
  '【A2分部】-变更开始通知\n'
  '变更单号：RZKJ-HZ-A2-ZL-BG-20261205-1\n'
  '变更名称：A2-M1-某检修\n'
  '变更等级：中级\n'
  '计划开始时间：2026-12-05 09:00\n'
  '计划结束时间：2026-12-05 17:00\n'
  '变更操作人：郑术生,王焦\n'
  '相关负责人：王乐涵 15210717845\n'
  '现场联系人：值班电话:0752-8883801 值班工程师:李龙 13712345678\n')

# 「现场负责人」标签里夹值班块：张三 保留，值班电话及其后内容剥掉（`_strip_duty`）。
_OWNER_WITH_DUTY = (
  '【A2分部】-变更开始通知\n'
  '变更单号：RZKJ-HZ-A2-ZL-BG-20261205-2\n'
  '变更名称：A2-M1-某巡检\n'
  '变更等级：中级\n'
  '计划开始时间：2026-12-05 09:00\n'
  '现场负责人：张三 值班电话：0752-8883801 值班工程师：李龙\n')


def assert_equal(actual, expected, label):
  assert actual == expected, f'{label}: {actual!r} != {expected!r}'


def test_formats():
  lf = parse.parse_message(_LF_START, _T0, park='廊坊', sender='崔海朋')
  assert lf is not None and lf['fmt'] == 'lf'
  assert_equal(lf['ticket_no'], 'RZKJ-LF-A1-ZL-BG-20261026-13', 'lf 工单号')
  assert_equal(lf['dc'], 'A1', 'lf 数据中心')
  assert_equal(lf['title'], '冷塔季度维护', 'lf 维护事项')
  assert_equal(lf['type'], '中风险变更', 'lf 变更类型')
  assert_equal(lf['status'], '进行中', 'lf 状态')
  assert_equal(lf['planned_start'].strftime('%m-%d %H:%M'), '11-19 08:30', 'lf 计划开始')
  assert_equal(lf['contact'], '崔海朋', 'lf 负责人')

  done = parse.parse_message(_LF_DONE, _T0 + 4000, park='廊坊')
  assert_equal(done['status'], '已完成', 'lf 完成状态')
  assert_equal(done['actual_end'].strftime('%m-%d %H:%M'), '11-19 17:02', 'lf 实际结束')

  fs = parse.parse_message(_BRACKET, _T0, park='佛山')
  assert fs is not None and fs['fmt'] == 'bracket'
  assert_equal(fs['ticket_no'], 'RZKJ-FS-A1-ZNH-YZ-20261117-1', 'bracket 工单号')
  assert_equal(fs['dc'], 'A1', 'bracket 数据中心')
  assert_equal(fs['type'], '高风险变更', 'bracket 变更类型')
  assert_equal(fs['planned_start'].strftime('%Y-%m-%d %H:%M'), '2026-11-17 13:00',
               'bracket 计划开始')

  cq = parse.parse_message(_CQ_HTML, _T0, park='重庆')
  assert cq is not None and cq['fmt'] == 'bracket'
  assert_equal(cq['ticket_no'], 'RZKJ-CQ-A1-ZNH-YZ-20261119-1', '重庆 HTML 工单号')
  assert_equal(cq['title'], 'A1-M1-AB系统A路三相相电压阈值', '重庆 HTML 标题')
  assert_equal(cq['type'], '高风险变更', '重庆变更类型')

  cq_contact = parse.parse_message(_CQ_CONTACT, _T0, park='重庆')
  assert cq_contact is not None and cq_contact['fmt'] == 'bracket'
  assert_equal(cq_contact['contact'], '孟欣', '值班工程师单独成行、兜底只取姓名')
  assert '15130286145' not in cq_contact['contact'], '电话被剥掉'

  fs_contact = parse.parse_message(_FS_CONTACT, _T0, park='佛山')
  assert fs_contact is not None and fs_contact['fmt'] == 'bracket'
  # 现场联系人整行是「值班室电话… + 值班工程师张羽俊」，由 `_strip_duty` 从第一个值班块剥到行尾，
  # 只剩下一行的相关负责人梁伟文；值班工程师张羽俊不再并入负责人列（三档口径）。
  assert_equal(fs_contact['contact'], '梁伟文', '值班块剥掉、只留相关负责人')
  assert '室电话' not in fs_contact['contact'], '标签残余不得进负责人列'

  # 噪声（值班名单/天气）不含变更头 → 丢弃
  assert parse.parse_message(_DUTY, _T0, park='廊坊') is None


def test_contact_names():
  """负责人字段 → 姓名列表：剥电话/工号/标签前缀、合并大字间距、保序去重。"""
  cn = parse.contact_names
  assert_equal(cn('崔海朋'), ['崔海朋'], '单姓名')
  assert_equal(cn('张作霖、朱冯汶'), ['张作霖', '朱冯汶'], '顿号分隔两名')
  assert_equal(cn('值班电话：0752-8883801 值班工程师：孟欣 15130286145'),
               ['孟欣'], '电话/标签词剥掉，只留姓名')
  assert_equal(cn('0752-8883801 15130286145'), [], '纯号码串 → 空')
  assert_equal(cn('张三 李四'), ['张三', '李四'], '空格分隔两名')
  assert_equal(cn('秦   昊'), ['秦昊'], '大字间距合并')
  # 2026-11-28 实测（RZKJ-LF-A11-ZL-BG-20261105-2）：两姓名间的多个空格曾被当字间距删掉，
  # 拼成「赵磊韩利扬」。只有两侧都是单字时才算姓名内部字间距。
  assert_equal(cn('赵磊  韩利扬'), ['赵磊', '韩利扬'], '两姓名间大字间距 → 分开')
  assert_equal(cn('赵磊    韩利扬、王五'), ['赵磊', '韩利扬', '王五'], '大字间距 + 顿号混合')
  assert_equal(cn('秦   昊：16636732002'), ['秦昊'], '单字间距仍合并、号码剥掉')
  # 2026-11-28 实测（平湖 A2，RZKJ-PH-A2-ZNH-BG-20261112-1）：三名被 `.` `+` `&` `~` 连成一个
  # 8 字假名。连接符必须在切分阶段就切开，不能靠后面的标点剥离（那样三名会粘成一体）。
  assert_equal(cn('张坤.王泽涵.朱涵涛'), ['张坤', '王泽涵', '朱涵涛'], '点号连接三名 → 切开')
  assert_equal(cn('张坤+王泽涵+朱涵涛'), ['张坤', '王泽涵', '朱涵涛'], '加号连接三名 → 切开')
  assert_equal(cn('张坤&王泽涵~朱涵涛'), ['张坤', '王泽涵', '朱涵涛'], '&/~ 混用 → 切开')
  # 无任何分隔的 8 字串（三名直接拼）判非法丢弃 → 负责人留空 → 回落模型兜底；
  # 4 字真名（如「欧阳娜娜」）无法区分，仍会放过（已知残余风险）。
  assert_equal(cn('张坤王泽涵朱涵涛'), [], '无分隔 8 字粘连体 → 丢弃，不产假名')
  # 少数民族姓名里的「·」不是连接符，必须保留。
  assert_equal(cn('阿依古丽·买买提'), ['阿依古丽·买买提'], '带「·」的少数民族姓名保留')
  # 惠州实测：`相关负责人：运维部：` 把部门「运维部」当成了负责人。部门/机构词不是人名。
  assert_equal(cn('运维部：'), [], '部门词（冒号后为空）→ 空，不当姓名')
  assert_equal(cn('运维部'), [], '单独的部门词 → 剔除')
  # 「部门：姓名」结构里，部门剔除、真名保留。
  assert_equal(cn('运维部：张三'), ['张三'], '部门：姓名 → 只留真名')
  # 「科」刻意不判部门——「李科」「张科」是真实姓名，必须保留。
  assert_equal(cn('李科：13800138000'), ['李科'], '「科」结尾的两字真名保留、号码剥掉')
  # 2026-12-03 佛山实测：`值班室电话：…` 剥掉 `值班` 后剩 `室电话`（3 字）曾被当人名。
  # 冒号左侧是字段标签，不能再产姓名；只取真正的联系人姓名。
  assert_equal(cn('值班室电话：0757-88861571    值班工程师：张羽俊 13535865311\n'
                  '梁伟文 ：18666094221'),
               ['张羽俊', '梁伟文'], '值班室电话是标签、只取真名')
  # `值班室电话` **不带冒号**、作为并列片段落进值侧时，`_LABEL_PREFIX` 会把 `值班` 剥掉、
  # 剩下 `室电话`（3 字，过 2~4 字闸）。`_NON_NAME` 兜住这类字段名残余，别当姓名。
  assert_equal(cn('李鑫、值班室电话、刘德龙'), ['李鑫', '刘德龙'],
               '值侧残余「室电话」不是姓名')


def test_cq_contact():
  """重庆生产原文：负责人优先、值班兜底，号码剥掉，模型兜底闸放宽。"""
  from service.scheduled_task.change_notice import extract

  ev = parse.parse_message(_CQ_LIVE, _T0, park='重庆')
  assert ev is not None and ev['fmt'] == 'bracket'
  assert_equal(ev['contact'], '朱传佳', '只取变更负责人，值班工程师不入列')
  assert '秦昊' not in ev['contact'], '值班工程师不进负责人列'
  assert '18600886680' not in ev['contact'], '电话被剥掉'
  assert_equal(ev['unknown'], [], '所有标签都已登记')
  assert extract.needs_llm(ev) is False, '已解析出姓名 → 不调模型'

  # 只有值班电话、无姓名：负责人留空，触发模型兜底
  phone_only = parse.parse_message(_CQ_PHONE_ONLY, _T0, park='重庆')
  assert_equal(phone_only['contact'], '', '无姓名 → 负责人留空')
  assert extract.needs_llm(phone_only) is True, '有负责人标签却无姓名 → 兜底'

  # 8 字粘连体（平湖 A2 实测）：三名粘成一串被判非法丢弃 → contact 变空 + 原文有负责人标签
  # → 既有的模型兜底自动触发，从原文重新抽姓名（无需改 needs_llm 分支）。
  blob = {'contact': '', '_text': '现场负责人：张坤王泽涵朱涵涛', 'unknown': []}
  assert extract.needs_llm(blob) is True, '粘连判非法后 contact 为空 → 回落模型兜底'


def test_operator_priority():
  """变更操作人三档优先级：有「变更操作人」只取它（不并入相关负责人/值班）；负责人标签里的
  值班块由 `_strip_duty` 剥掉，只留负责人姓名。"""
  # 三标签同现：只取变更操作人 郑术生、王焦，相关负责人王乐涵/值班工程师李龙一律不进列。
  op = parse.parse_message(_PART_OPERATOR, _T0, park='惠州')
  assert op is not None and op['fmt'] == 'part'
  assert_equal(op['contact'], '郑术生、王焦', '有变更操作人就只取它、不并入其余标签')
  assert '王乐涵' not in op['contact'], '相关负责人不并入变更操作人'
  assert '李龙' not in op['contact'], '值班工程师不并入变更操作人'

  # 只有负责人标签且夹着值班块：张三 保留、值班电话/工程师剥掉。
  owner = parse.parse_message(_OWNER_WITH_DUTY, _T0, park='惠州')
  assert owner is not None and owner['fmt'] == 'part'
  assert_equal(owner['contact'], '张三', '负责人标签里的值班块剥掉、只留姓名')


def test_role_labels():
  """变更操作人带「执行人：/监督人：」角色子标签：两名都保留，角色词本身剥掉（2026-12-09）。"""
  cn = parse.contact_names
  assert_equal(cn('执行人：付明振、监督人：欧阳瑞宏'), ['付明振', '欧阳瑞宏'],
               '执行人+监督人都留、角色词剥掉')
  assert_equal(cn('付明振、监督人：欧阳瑞宏'), ['付明振', '欧阳瑞宏'],
               '无执行人前缀时同样剥监督人标签')

  msg = ('【变更开始-通知】 | 变更工单号：RZKJ-LF-A1-ZL-BG-20261209-1 | 变更地点：A1数据中心 | '
         '变更内容：冷塔季度维护 | 变更等级：中级 | '
         '变更操作人：执行人：付明振、监督人：欧阳瑞宏 | '
         '计划开始时间:2026-12-09 08:30 | 计划结束时间:2026-12-09 18:30')
  ev = parse.parse_message(msg, _T0, park='廊坊')
  assert ev is not None and ev['fmt'] == 'lf'
  assert_equal(ev['contact'], '付明振、欧阳瑞宏', '两名都进变更操作人、无角色词')
  assert '执行人' not in ev['contact'] and '监督人' not in ev['contact'], '角色词不入列'


def test_source_table():
  """变更群消息只读写自己的表，绝不回落到应急通报表。"""
  from service.scheduled_task.change_notice import source

  assert source.TABLE == 'dcim_change_reports'
  sql = ' '.join([source._MESSAGES_SQL, source._UPSERT_SQL, source._DELETE_SQL])
  assert 'dcim_change_reports' in sql
  assert 'dcim_incident_reports' not in sql, '变更统计不得读写应急通报表'


def test_pairing():
  start = parse.parse_message(_LF_START, _T0, park='廊坊')
  done = parse.parse_message(_LF_DONE, _T0 + 4000, park='廊坊')
  events = build.build_events([start, done])
  assert_equal(len(events), 1, '开始+完成配对成一条')
  assert_equal(events[0]['status'], '已完成', '合并后状态')
  assert_equal(events[0]['planned_start'].strftime('%H:%M'), '08:30', '保留计划开始')
  assert_equal(events[0]['actual_end'].strftime('%H:%M'), '17:02', '补上实际结束')

  # 同一工单、计划窗口不同 → 是两次变更（2026-11-24 A18 口径），各自成条
  shifted = parse.parse_message(
    _LF_START.replace('计划开始时间:2026-11-19 08:30', '计划开始时间:2026-11-19 09:20'),
    _T0 + 5000, park='廊坊')
  events = build.build_events([start, shifted])
  assert_equal(len(events), 2, '窗口不同 → 两条变更')
  assert_equal({e['planned_start'].strftime('%H:%M') for e in events}, {'08:30', '09:20'},
               '两条各带自己的窗口')

  # 同窗口重发 → 仍只计一条
  dup = parse.parse_message(_LF_START, _T0 + 5000, park='廊坊')
  events = build.build_events([start, dup])
  assert_equal(len(events), 1, '同窗口重发只计一条')


def test_pairing_split_by_window():
  """一个工单可对应多次变更（2026-11-24 A18 实测）：同单两轮窗口 → 拆两条。"""
  msgs = [
    _A18_START1, _A18_DONE1, _A18_START2,
  ]
  parsed = [parse.parse_message(m, _T0 + i * 60, park='廊坊')
            for i, m in enumerate(msgs)]
  assert all(parsed), '三条通知都要解析成功'
  events = build.build_events(parsed)
  assert_equal(len(events), 2, '同单两轮变更拆成两条')

  by_status = {e['status']: e for e in events}
  assert_equal(by_status['已完成']['actual_start'].strftime('%H:%M'), '06:30',
               '第一轮：完成通知配回 06:30 那条')
  assert_equal(by_status['已完成']['actual_end'].strftime('%H:%M'), '07:45',
               '第一轮实际结束')
  assert_equal(by_status['已完成']['contact'], '姚天毅、崔浩', '第一轮负责人')
  # 开始通知里的裸 开始时间/结束时间 是计划起止（现场常省「计划」二字）→ 落 planned_*
  assert_equal(by_status['进行中']['planned_start'].strftime('%H:%M'), '08:45',
               '第二轮：开始时间 → 计划开始')
  assert_equal(by_status['进行中']['planned_end'].strftime('%H:%M'), '18:00',
               '第二轮：结束时间 → 计划结束')
  assert by_status['进行中']['actual_start'] is None, '开始通知不写实际开始'
  assert_equal(by_status['进行中']['contact'], '王新恒、张秀峰', '第二轮负责人')


def test_correction_supersedes():
  """「更正：」开始通知顶替上一条未完成的开始（佛山错发日期后重发，2026-12-02 实测）。"""
  start1 = parse.parse_message(_FS_CORR_START1, _T0, park='佛山')
  start2 = parse.parse_message(_FS_CORR_START2, _T0 + 400, park='佛山')
  done = parse.parse_message(_FS_CORR_DONE, _T0 + 25000, park='佛山')
  assert start1 and start2 and done, '三条通知都要解析成功'
  assert_equal(start1['is_correction'], False, '正常开始不是更正')
  assert_equal(start2['is_correction'], True, '「更正：」开头识别为更正')
  assert_equal(start1['planned_start'].strftime('%m-%d %H:%M'), '11-04 11:30', '首条错发 11-4')

  events = build.build_events([start1, start2, done])
  assert_equal(len(events), 1, '更正顶替后只余一条')
  assert_equal(events[0]['status'], '已完成', '更正后已正常结束')
  assert_equal(events[0]['planned_start'].strftime('%m-%d %H:%M'), '12-02 11:40',
               '窗口取更正后的 12-2')
  assert not any(e['planned_start'].strftime('%m-%d') == '11-04' for e in events), \
    '不留 11-04 的幽灵行'

  # 反向保护：去掉「更正：」前缀 → 老逻辑保留两条（11-4 与 12-2 各一条，A18 多窗不误伤）
  plain = parse.parse_message(_FS_CORR_START2.replace('更正： ', ''), _T0 + 400, park='佛山')
  assert_equal(plain['is_correction'], False, '去掉前缀后不再是更正')
  events2 = build.build_events([start1, plain, done])
  assert_equal(len(events2), 2, '无「更正」标记时仍按窗口各计一条')


def test_merge_notice_keys():
  """_merge 带出逐条通知口径（内部键，不进明细列），供合规判定用。"""
  def ev(msg_time, status):
    return {'park': '廊坊', 'ticket_no': 'T1', 'msg_time': msg_time, 'status': status}

  # 开始 + 完成 → 两路都有，各自取最早
  merged = build.build_events([ev(1000, '进行中'), ev(2000, '已完成')])[0]
  assert_equal(merged['has_start'], True, '有开始通知')
  assert_equal(merged['start_msg_time'], 1000, '开始通知时刻')
  assert_equal(merged['has_end'], True, '有完成通知')
  assert_equal(merged['end_msg_time'], 2000, '完成通知时刻')

  # 只有开始（进行中 / 已取消都算发过开始）→ 没有完成通知
  for status in ('进行中', '已取消'):
    only_start = build.build_events([ev(1000, status)])[0]
    assert_equal(only_start['has_start'], True, f'{status} 算发过开始')
    assert_equal(only_start['start_msg_time'], 1000, f'{status} 开始时刻')
    assert_equal(only_start['has_end'], False, f'{status} 无完成通知')
    assert_equal(only_start['end_msg_time'], None, f'{status} 完成时刻空')

  # 只有完成（漏发开始）→ has_start 假，用于规则②
  only_done = build.build_events([ev(2000, '已完成')])[0]
  assert_equal(only_done['has_start'], False, '只有完成 → 无开始通知')
  assert_equal(only_done['has_end'], True, '有完成通知')

  # 多条完成通知取最早；内部键不进输出明细
  merged2 = build.build_events([ev(1000, '进行中'), ev(2000, '已完成'),
                                ev(3000, '已完成')])[0]
  assert_equal(merged2['end_msg_time'], 2000, '多条完成取最早')
  assert 'has_start' not in build.to_rows([merged2])[0], '内部键不进明细列'


def test_sender_fields():
  """发送人身份带出：`_parse_rows` 带上 open_id，`_merge` 按「首个非空」补齐。"""
  from service.scheduled_task.change_notice import config, source, workflow

  row = {
    'chat_id': 'oc_hz_test', 'create_time': _T0, 'sender': '张三',
    'sender_id': 'ou_abc', 'sender_id_type': 'open_id',
    'message_id': 'om_mid_1',
    'text': _PLAIN_START, 'raw': {'msg_type': 'interactive'},
  }

  orig_map = config.park_chat_map
  orig_load = source.load_messages
  orig_ready = workflow._schema_ready
  config.park_chat_map = lambda parks=None: {'惠州': 'oc_hz_test'}
  source.load_messages = lambda start_s, end_s, chat_ids=None: [row]
  workflow._schema_ready = True  # 跳过建表 DDL，避免连库
  try:
    parsed = workflow._parse_rows(0, 1, ['惠州'])
  finally:
    config.park_chat_map = orig_map
    source.load_messages = orig_load
    workflow._schema_ready = orig_ready

  assert_equal(len(parsed), 1, '解析出一条事件')
  assert_equal(parsed[0]['sender_id'], 'ou_abc', '带出 open_id')
  assert_equal(parsed[0]['sender_id_type'], 'open_id', '带出类型')
  assert_equal(parsed[0]['message_id'], 'om_mid_1', '带出 message_id（编辑稳定键）')

  # _merge：同一工单同一窗口两条通报，首条无发送人、次条有 → 合并后取次条的
  anchor = datetime(2026, 11, 20, 9, 0, tzinfo=_TZ)
  first = {'park': '廊坊', 'ticket_no': 'T1', 'msg_time': 1000, 'status': '进行中',
           'planned_start': anchor, 'sender': '', 'sender_id': '', 'sender_id_type': '',
           'message_id': 'om_b'}
  second = {'park': '廊坊', 'ticket_no': 'T1', 'msg_time': 2000, 'status': '进行中',
            'planned_start': anchor, 'sender': '李四',
            'sender_id': 'ou_lisi', 'sender_id_type': 'open_id', 'message_id': 'om_a'}
  third = {'park': '廊坊', 'ticket_no': 'T1', 'msg_time': 3000, 'status': '进行中',
           'planned_start': anchor, 'message_id': 'om_a'}  # 与 second 同 message_id → 去重
  merged = build.build_events([first, second, third])[0]
  assert_equal(merged['sender'], '李四', '合并后取到后补的姓名')
  assert_equal(merged['sender_id'], 'ou_lisi', '合并后取到 open_id')
  # 来源消息 id 去重且有序：编辑稳定键用于提醒对账
  assert_equal(merged['source_message_ids'], ['om_a', 'om_b'], '聚合去重的 source_message_ids')


def test_repair_format():
  """repair（惠州维修变更）：2026-12-02 起纳入统计，按工单号 + 计划窗口配成一条。"""
  start = parse.parse_message(_REPAIR, _T0, park='惠州')
  assert start is not None and start['fmt'] == 'repair', 'repair 纳入统计'
  assert_equal(start['ticket_no'], 'RZKJ-HZ-A1-ZL-WX-20261119-1', 'repair 工单号')
  assert_equal(start['dc'], 'A1', 'repair 数据中心取工单号')
  assert_equal(start['title'], '空调漏水维修', 'repair 标题取自头部')
  assert_equal(start['status'], '进行中', '维修变更开始 → 进行中')
  assert_equal(start['planned_start'].strftime('%H:%M'), '10:00', 'repair 计划开始')

  done = parse.parse_message(_REPAIR_DONE, _T0 + 4000, park='惠州')
  assert done is not None and done['fmt'] == 'repair'
  assert_equal(done['status'], '已完成', '维修变更结束 → 已完成')

  events = build.build_events([start, done])
  assert_equal(len(events), 1, 'repair 开始+结束配对成一条')
  assert_equal(events[0]['status'], '已完成', '合并后已完成')

  assert parse.parse_message(_BRACKET, _T0, park='佛山')['fmt'] == 'bracket', 'bracket 保留'


def test_part_and_card_formats():
  """part（`【A2分部】-变更(开始|结束)通知`）与机器人卡片（`-变更通知-变更进展结束`）。"""
  start = parse.parse_message(_PART_START, _T0, park='惠州')
  assert start is not None and start['fmt'] == 'part', 'part 纳入统计'
  assert_equal(start['ticket_no'], 'RZKJ-HZ-A2-ZL-BG-20261202-1', 'part 工单号')
  assert_equal(start['dc'], 'A2', 'part 数据中心取工单号')
  assert_equal(start['title'], 'A2-M2-冷冻站补水泵更换', 'part 标题取自正文变更名称')
  assert_equal(start['status'], '进行中', '变更开始 → 进行中')

  done = parse.parse_message(_PART_DONE, _T0 + 4000, park='惠州')
  assert done is not None and done['fmt'] == 'part'
  assert_equal(done['status'], '已完成', '变更结束 → 已完成')

  events = build.build_events([start, done])
  assert_equal(len(events), 1, 'part 开始+结束配对成一条')
  assert_equal(events[0]['status'], '已完成', '合并后已完成')

  # 无工单号时园区代号从头部地点取（A2分部→A2、惠州A3分部→A3）
  bare = parse.parse_message('【A2分部】-变更结束通知\n变更名称：X\n', _T0, park='惠州')
  assert_equal(bare['dc'], 'A2', '无工单号从头部地点取 A2')
  bare3 = parse.parse_message('【惠州A3分部】-变更开始通知\n变更名称：Y\n', _T0, park='惠州')
  assert_equal(bare3['dc'], 'A3', '惠州A3分部 → A3')

  # 机器人交互卡片：格式层本就认得（_RE_CARD），靠发送方放开进入统计，格式层零改动
  fmt, _title, status = parse.detect_format('【惠州A3分部】-变更通知-变更进展结束')
  assert_equal((fmt, status), ('card', '已完成'), '卡片结束 → card/已完成')
  card = parse.parse_message(
    '【惠州A3分部】-变更通知-变更进展结束\n变更名称：A3-某变更\n', _T0, park='惠州')
  assert card is not None and card['fmt'] == 'card'
  assert_equal(card['status'], '已完成', '卡片结束 → 已完成')


def test_dc_pinghu_m3m4_d2():
  """平湖 M3M4 / D2 分部数据中心识别：工单号段、地点文本、part/card 头部地点。"""
  # 工单号里的数据中心段：D2 原样、B1M3M4 归一为 M3M4
  assert_equal(parse._dc_of('RZKJ-PH-D2-GPD-SJ-20261220-1', ''), 'D2', '工单号 D2 段')
  assert_equal(parse._dc_of('RZKJ-PH-B1M3M4-GPD-SJ-20261010-1', ''), 'M3M4',
               '工单号 B1M3M4 → M3M4')
  # 地点文本（无工单号）：各种写法都取到正确数据中心，B1M3M4 不被截成 B1M3
  for raw, code in (('平湖D2分部', 'D2'), ('平湖M3M4分部', 'M3M4'),
                    ('平湖B1分部M3M4', 'M3M4'), ('平湖B1M3M4分部', 'M3M4')):
    assert_equal(parse._dc_of('', raw), code, f'{raw} → {code}')
  # 回归：既有映射与空串不变
  for raw, code in (('Y楼', 'A1'), ('Z楼', 'A2'), ('W楼', 'M3M4'), ('D2楼', 'D2'),
                    ('A1数据中心', 'A1'), ('', '')):
    assert_equal(parse._dc_of('', raw), code, f'{raw} → {code}')

  # card 形态：头部地点兜底（无工单号、无「变更地点」字段）
  bar = parse.parse_message(
    '【平湖D2分部】-变更通知-变更进展开始\n**变更名称**：D2-某变更\n'
    '**计划开始时间**：2026-12-22 09:00\n', _T0, park='平湖')
  assert bar is not None and bar['fmt'] == 'card', 'card 格式识别'
  assert_equal(bar['dc'], 'D2', 'card 头部地点 平湖D2分部 → D2')
  bm = parse.parse_message(
    '【平湖M3M4分部】-变更通知-变更进展开始\n**变更名称**：M3M4-某变更\n'
    '**计划开始时间**：2026-12-22 09:00\n', _T0, park='平湖')
  assert_equal(bm['dc'], 'M3M4', 'card 头部地点 平湖M3M4分部 → M3M4')

  # part 形态：头部地点 `平湖B1M3M4分部` → M3M4（不截成 B1M3）
  pv = parse.parse_message('【平湖B1M3M4分部】-变更开始通知\n变更名称：Z\n', _T0, park='平湖')
  assert_equal(pv['dc'], 'M3M4', 'part 头部地点 平湖B1M3M4分部 → M3M4')


def test_plain_format():
  """plain（`【变更开始】<标题在括号外>`，惠州）：复用 bracket 解析，按工单号 + 计划窗口配对。"""
  start = parse.parse_message(_PLAIN_START, _T0, park='惠州')
  assert start is not None and start['fmt'] == 'bracket', 'plain 复用 bracket 解析'
  assert_equal(start['ticket_no'], 'RZKJ-HZ-A3-ZNH-BG-20261119-1', 'plain 工单号')
  assert_equal(start['dc'], 'A3', 'plain 数据中心取工单号')
  assert_equal(start['title'], 'A3数据中心CCTV视频安防监控系统季度维护', 'plain 标题在括号外')
  assert_equal(start['status'], '进行中', '变更开始 → 进行中')
  assert_equal(start['type'], '高风险变更', '等级「高」→ 高风险变更')
  assert_equal(start['planned_start'].strftime('%H:%M'), '10:00',
               '阈值计划开始时间解析为计划起止')

  done = parse.parse_message(_PLAIN_DONE, _T0 + 4000, park='惠州')
  assert done is not None and done['fmt'] == 'bracket', 'plain 结束也复用 bracket'
  assert_equal(done['status'], '已完成', '变更结束 → 已完成')
  assert_equal(done['actual_end'].strftime('%H:%M'), '11:30', '实际结束时间')

  events = build.build_events([start, done])
  assert_equal(len(events), 1, 'plain 开始+结束配对成一条')
  assert_equal(events[0]['status'], '已完成', '合并后已完成')
  assert_equal(events[0]['ticket_no'], 'RZKJ-HZ-A3-ZNH-BG-20261119-1', '合并后保留工单号')


def test_only_interactive_counted():
  """`_parse_rows` 2026-12-08 起口径：只统计交互卡片；纯文本报文、占位/交接班卡片全部跳过。"""
  from service.scheduled_task.change_notice import config, source, workflow

  # 口径按消息归属日分流：本用例构造的都是 2026-12-08 及以后的消息 → 走卡片口径
  T = int(datetime(2026, 12, 8, 10, 0, tzinfo=_TZ).timestamp())

  # 1) 手发纯文本报文：格式合法、字段齐全，但 msg_type='text' → 不进统计
  text_row = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-text', 'create_time': T,
    'sender': '张三', 'sender_id': 'ou_zhang', 'sender_id_type': 'open_id',
    'title': '变更开始', 'text': _PLAIN_START, 'raw': {'msg_type': 'text'},
  }

  # 2) 完整交互卡片：正文来自 WS（`text` 全量、`**` 粗体标签）→ 计入统计，标题/工单号还原
  card_text = (
    '【惠州A3分部】-变更通知-变更进展开始\n'
    '**变更名称**：A3-冷冻站补水泵更换\n'
    '**变更单号**：RZKJ-HZ-A3-ZL-BG-20261208-1\n'
    '**计划开始时间**：2026-12-08 10:00\n'
    '**计划结束时间**：2026-12-08 12:00\n'
  )
  card_row = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-card', 'create_time': T + 60,
    'sender': '运营监控中心', 'sender_id': 'cli_app', 'sender_id_type': 'app_id',
    'title': '惠州A3分部', 'text': card_text,
    'raw': {'msg_type': 'interactive', 'body': '{}'},
  }

  # 3) 交互占位/只剩头：正文只有「头部 + 请升级…」→ 幽灵兜底丢弃
  ghost_text = '【A2分部】-变更结束通知\n请升级至最新版本客户端，以查看内容'
  ghost_row = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-ghost', 'create_time': T + 120,
    'sender': '', 'sender_id': 'cli_app', 'sender_id_type': 'app_id',
    'title': 'A2分部', 'text': ghost_text,
    'raw': {'msg_type': 'interactive', 'body': '{}'},
  }
  # 占位文本本身会解析成 part，但无单号/标题/时间 → 靠 `_is_empty_event` 丢弃
  ghost_ev = parse.parse_message(ghost_text, T + 120, park='惠州')
  assert ghost_ev is not None and ghost_ev['fmt'] == 'part', '占位卡片文本会解析成 part'
  assert workflow._is_empty_event(ghost_ev), '占位卡片无身份 → 判为空事件'

  # 4a) 交接班助手（固定发件人姓名）→ 跳过
  handover_sender = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-ho1', 'create_time': T + 180,
    'sender': '交接班助手', 'sender_id': 'ou_ho', 'sender_id_type': 'open_id',
    'title': '交接班记录', 'text': card_text,
    'raw': {'msg_type': 'interactive', 'body': '{}'},
  }
  # 4b) bot 卡片姓名可能为空 → 靠标题内容标记兜底
  handover_title = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-ho2', 'create_time': T + 240,
    'sender': '', 'sender_id': 'cli_ho', 'sender_id_type': 'app_id',
    'title': '交接班助手交接班记录', 'text': card_text,
    'raw': {'msg_type': 'interactive', 'body': '{}'},
  }
  # 4c) 园区共用 open_id 账号（`_IGNORED_SENDER_IDS`）：标题是 `…夜班值班人员`（无「交接班」），
  #     正文即便像变更卡片也按账号直接跳过
  handover_bot = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-ho3', 'create_time': T + 300,
    'sender': '', 'sender_id': 'ou_55d438ababb7d31eceddb0b45dc8ef22',
    'sender_id_type': 'open_id',
    'title': '廊坊 A1 2026-12-08 夜班值班人员', 'text': card_text,
    'raw': {'msg_type': 'interactive', 'body': '{}'},
  }
  # 4d) 占位 text（无「交接班」字样、行 title 为空）但 user_dsl 的 body.title 带「交接班」：
  #     旧顺序（先判再重建）会漏网关，重建后按 raw 头部标题排除
  ho_inner = {
    'header': {'title': {'tag': 'plain_text', 'content': '【廊坊A1数据中心】-变更开始通知'}},
    'body': {'elements': [
      {'tag': 'div', 'text': {'tag': 'lark_md', 'content': (
        '变更单号：RZKJ-LF-A1-ZL-BG-20261208-2\n'
        '变更名称：冷塔水泵检修\n'
        '计划开始时间：2026-12-08 11:00\n'
        '计划结束时间：2026-12-08 12:00\n')}},
    ]},
  }
  ho_body = {'title': '交接班助手交接班记录', 'elements': [],
             'user_dsl': json.dumps(ho_inner, ensure_ascii=False)}
  handover_rebuilt = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-ho4', 'create_time': T + 360,
    'sender': '', 'sender_id': 'cli_other_bot', 'sender_id_type': 'app_id',
    'title': '', 'text': '请升级至最新版本客户端，以查看内容',
    'raw': {'msg_type': 'interactive', 'body': json.dumps(ho_body, ensure_ascii=False)},
  }
  # 4e) 用户粘贴的交接班正文（无「交接班」字样）：重建后靠运行情况字段识别
  ho_plain_inner = {
    'header': {'title': {'tag': 'plain_text', 'content': '【廊坊A1数据中心】值班信息'}},
    'body': {'elements': [
      {'tag': 'div', 'text': {'tag': 'plain_text', 'content': (
        '智能化\n消防主机运行情况: 正常\n动环监控系统运行情况: 正常\n'
        '制冷专业\n蓄冷罐液位: 25.99M\n蓄冷罐温度均值: 13.2°C\n设备故障信息1')}},
    ]},
  }
  ho_plain_raw = {
    'msg_type': 'interactive',
    'body': json.dumps({'title': '值班信息', 'elements': [],
                        'user_dsl': json.dumps(ho_plain_inner, ensure_ascii=False)},
                       ensure_ascii=False),
  }
  ho_plain_rebuilt = workflow._card_text(ho_plain_raw)
  assert workflow._is_handover_card({'sender': '', 'title': ''}, ho_plain_rebuilt,
                                    ho_plain_raw), '无「交接班」字样靠运行情况字段排除'
  ho_rebuilt_ev = parse.parse_message(
    workflow._card_text(handover_rebuilt['raw']), T + 360, park='惠州')
  assert ho_rebuilt_ev is not None and not workflow._is_empty_event(ho_rebuilt_ev), \
    '重建正文可解析出事件（故必须被交接班闸拦下）'

  # 4f) 非屏蔽账号（惠州个人账号）+ raw 头部标题带「值班人员」（无「交接班」三字）：
  #     头部判据兜底拦掉，换账号也漏不了
  ho_duty_inner = {
    'header': {'title': {'tag': 'plain_text',
                         'content': '惠州 惠州A3分部 2026-12-01 夜班值班人员'}},
    'body': {'elements': [
      {'tag': 'div', 'text': {'tag': 'lark_md', 'content': (
        '【惠州A3分部】-变更通知-变更进展开始\n'
        '变更单号：RZKJ-HZ-A3-ZL-BG-20261208-3\n'
        '变更名称：冷塔水泵检修\n'
        '计划开始时间：2026-12-08 11:00\n'
        '计划结束时间：2026-12-08 12:00\n')}},
    ]},
  }
  ho_duty_body = {'title': '惠州A3分部', 'elements': [],
                  'user_dsl': json.dumps(ho_duty_inner, ensure_ascii=False)}
  handover_duty = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-ho5', 'create_time': T + 420,
    'sender': '', 'sender_id': 'ou_81283cf66def79a4c02b9d01afac11fa',
    'sender_id_type': 'open_id', 'title': '',
    'text': '请升级至最新版本客户端，以查看内容',
    'raw': {'msg_type': 'interactive',
            'body': json.dumps(ho_duty_body, ensure_ascii=False)},
  }
  assert workflow._is_handover_card(
    {'sender': '', 'title': ''}, workflow._card_text(handover_duty['raw']),
    handover_duty['raw']), '非屏蔽账号靠 raw 头部「值班人员」兜底拦'

  # 5) 真实变更卡片（「日常运维通知机器人」app_id）：绝不能被误拉黑
  legit_text = (
    '【惠州A3分部】-变更通知-变更进展开始\n'
    '**变更名称**：A3-空调水管道阀门更换\n'
    '**变更单号**：RZKJ-HZ-A3-ZL-BG-20261208-9\n'
    '**计划开始时间**：2026-12-08 13:00\n'
    '**计划结束时间**：2026-12-08 15:00\n'
  )
  legit_card = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-legit', 'create_time': T + 480,
    'sender': '日常运维通知机器人', 'sender_id': 'cli_c08abc1da138d00f',
    'sender_id_type': 'app_id', 'title': '惠州A3分部', 'text': legit_text,
    'raw': {'msg_type': 'interactive', 'body': '{}'},
  }

  orig_map = config.park_chat_map
  orig_load = source.load_messages
  orig_ready = workflow._schema_ready
  config.park_chat_map = lambda parks=None: {'惠州': 'oc_hz_test'}
  source.load_messages = lambda start_s, end_s, chat_ids=None: [
    text_row, card_row, ghost_row, handover_sender, handover_title,
    handover_bot, handover_rebuilt, handover_duty, legit_card,
  ]
  workflow._schema_ready = True  # 跳过建表 DDL，避免连库
  try:
    parsed = workflow._parse_rows(0, 1, ['惠州'])
  finally:
    config.park_chat_map = orig_map
    source.load_messages = orig_load
    workflow._schema_ready = orig_ready

  assert_equal(len(parsed), 2, '只留真实变更卡片；纯文本/占位/交接班全部跳过')
  by_msg = {ev['message_id']: ev for ev in parsed}
  ev = by_msg.get('m-card')
  assert ev is not None, '完整交互卡片保留'
  assert_equal(ev['fmt'], 'card', '保留交互卡片')
  assert_equal(ev['ticket_no'], 'RZKJ-HZ-A3-ZL-BG-20261208-1', '工单号还原')
  assert_equal(ev['title'], 'A3-冷冻站补水泵更换', '标题还原（** 已剥离）')
  assert ev['planned_start'] is not None, '计划开始解析'
  assert_equal(ev['message_id'], 'm-card', '来源消息 id 带出')
  legit = by_msg.get('m-legit')
  assert legit is not None, '日常运维通知机器人卡片仍解析（防误拉黑）'
  assert_equal(legit['ticket_no'], 'RZKJ-HZ-A3-ZL-BG-20261208-9', '真实卡片工单号还原')


def test_card_body_rebuild():
  """交互卡片正文在 `user_dsl` 里重建：WS `text` 只是占位符时，从 user_dsl 取真实字段。

  生产实测：WS 实时入库的卡片 `text` 只存占位符（`请升级至最新版本客户端`），真实正文在
  `raw.body.user_dsl.body.elements[].text.content`，卡片头在 `user_dsl.header.title.content`。
  """
  from service.scheduled_task.change_notice import config, source, workflow

  T = int(datetime(2026, 12, 8, 10, 0, tzinfo=_TZ).timestamp())
  inner = {
    'header': {'title': {'tag': 'plain_text', 'content': '【平湖A2分部】-变更结束通知'}},
    'body': {'elements': [
      {'tag': 'div', 'text': {'tag': 'lark_md', 'content': (
        '变更单号：RZKJ-PH-A2-ZNH-BG-20261119-1\n'
        '变更名称：消防给水及消火栓系统年度维护\n'
        '变更等级：低风险\n'
        '开始时间：2026-12-08 19:00:00\n'
        '结束时间：2026-12-08 23:00:00\n')}},
    ]},
    'config': {}, 'schema': '2.0',
  }
  body = {'title': '【平湖A2分部】-变更结束通知', 'elements': [],
          'user_dsl': json.dumps(inner, ensure_ascii=False)}
  row = {
    'chat_id': 'oc_ph_test', 'message_id': 'm-dsl', 'create_time': T,
    'sender': '', 'sender_id': 'cli_app', 'sender_id_type': 'app_id',
    'title': '平湖A2分部',
    'text': '【平湖A2分部】-变更结束通知\n请升级至最新版本客户端，以查看内容',
    'raw': {'msg_type': 'interactive', 'body': json.dumps(body, ensure_ascii=False)},
  }

  rebuilt = workflow._card_text(row['raw'])
  assert_equal(rebuilt.split('\n')[0], '【平湖A2分部】-变更结束通知',
               '卡片头取自 user_dsl.header.title.content')
  assert 'RZKJ-PH-A2-ZNH-BG-20261119-1' in rebuilt, '正文取自 user_dsl.body.elements[].text'

  orig_map, orig_load, orig_ready = (config.park_chat_map, source.load_messages,
                                     workflow._schema_ready)
  config.park_chat_map = lambda parks=None: {'平湖AB': 'oc_ph_test'}
  source.load_messages = lambda start_s, end_s, chat_ids=None: [row]
  workflow._schema_ready = True
  try:
    parsed = workflow._parse_rows(0, 1, ['平湖AB'])
  finally:
    config.park_chat_map = orig_map
    source.load_messages = orig_load
    workflow._schema_ready = orig_ready

  assert_equal(len(parsed), 1, '占位 text + user_dsl 正文 → 按重建正文解析出 1 条')
  assert_equal(parsed[0]['ticket_no'], 'RZKJ-PH-A2-ZNH-BG-20261119-1', '工单号来自 user_dsl')
  assert_equal(parsed[0]['title'], '消防给水及消火栓系统年度维护', '变更名称来自 user_dsl')


def test_card_tables():
  """卡片里的三张表（影响范围 / 变更设备 / 屏蔽设备）：markdown 表格与 `tag:'table'` 组件
  都还原成可解析文本，落到 scope / devices / shield_devices，并随明细列输出（无换行）。"""
  from service.scheduled_task.change_notice import workflow

  T = int(datetime(2026, 12, 8, 10, 0, tzinfo=_TZ).timestamp())
  md = (
    '变更单号：RZKJ-LF-A1-ZL-BG-20261208-1\n'
    '变更名称：冷塔季度维护\n'
    '变更等级：中风险\n'
    '计划开始时间：2026-12-08 08:30\n'
    '计划结束时间：2026-12-08 18:30\n'
    '### 影响范围\n'
    '| 位置 | 范围 |\n'
    '| --- | --- |\n'
    '| M3模组 | 制冷系统 |\n'
    '### 屏蔽设备\n'
    '| 设备名称 | 位置 |\n'
    '| --- | --- |\n'
    '| 3#冷塔 | M3模组 |\n')
  table_node = {
    'tag': 'table',
    'columns': [{'display_name': '设备名称'}, {'display_name': '位置'}],
    'rows': [{'cells': [{'text': '4#冷塔'}, {'text': 'M3模组'}]}],
  }
  inner = {
    'header': {'title': {'tag': 'plain_text',
                         'content': '【廊坊A1】-变更通知-变更进展开始'}},
    'body': {'elements': [
      {'tag': 'markdown', 'content': md},
      {'tag': 'markdown', 'content': '### 变更设备'},
      table_node,
    ]},
    'config': {}, 'schema': '2.0',
  }
  body = {'title': '【廊坊A1】-变更通知-变更进展开始', 'elements': [],
          'user_dsl': json.dumps(inner, ensure_ascii=False)}
  raw = {'msg_type': 'interactive', 'body': json.dumps(body, ensure_ascii=False)}

  rebuilt = workflow._card_text(raw)
  assert '| 设备名称 | 位置 |' in rebuilt, '_card_text 保留表格表头'
  assert '| 4#冷塔 | M3模组 |' in rebuilt, '_card_text 保留 table 组件数据行'

  ev = parse.parse_message(rebuilt, T, park='廊坊')
  assert ev is not None and ev['fmt'] == 'card'
  assert_equal(ev['ticket_no'], 'RZKJ-LF-A1-ZL-BG-20261208-1', '常规字段照常解析')
  assert_equal(ev['scope'], 'M3模组：制冷系统', '影响范围表数据行落入 scope')
  assert_equal(ev['devices'], '4#冷塔：M3模组', '变更设备表（table 组件）落入 devices')
  assert_equal(ev['shield_devices'], '3#冷塔：M3模组', '屏蔽设备表落入 shield_devices')
  for key in ('scope', 'devices', 'shield_devices'):
    assert '---' not in ev[key] and '位置' not in ev[key], f'{key} 不含表头/分隔行'

  rows = build.to_rows(build.build_events([ev]))
  assert_equal(rows[0]['变更设备'], '4#冷塔：M3模组', '明细输出变更设备')
  assert_equal(rows[0]['屏蔽设备'], '3#冷塔：M3模组', '明细输出屏蔽设备')
  assert_equal(rows[0]['影响范围'], 'M3模组：制冷系统', '明细输出影响范围')
  assert '\n' not in rows[0]['变更设备'], '明细单元格无换行'


def test_history_keeps_text():
  """2026-12-08 之前的历史日仍按旧口径：纯文本报文照常计入，口径切换不回头改写历史。"""
  from service.scheduled_task.change_notice import config, source, workflow

  hist_ts = int(datetime(2026, 12, 1, 10, 0, tzinfo=_TZ).timestamp())
  text_row = {
    'chat_id': 'oc_hz_test', 'message_id': 'm-hist', 'create_time': hist_ts,
    'sender': '张三', 'sender_id': 'ou_zhang', 'sender_id_type': 'open_id',
    'title': '变更开始', 'text': _PLAIN_START, 'raw': {'msg_type': 'text'},
  }

  orig_map = config.park_chat_map
  orig_load = source.load_messages
  orig_ready = workflow._schema_ready
  config.park_chat_map = lambda parks=None: {'惠州': 'oc_hz_test'}
  source.load_messages = lambda start_s, end_s, chat_ids=None: [text_row]
  workflow._schema_ready = True
  try:
    parsed = workflow._parse_rows(
      0, int(datetime(2026, 12, 2, tzinfo=_TZ).timestamp()), ['惠州'])
  finally:
    config.park_chat_map = orig_map
    source.load_messages = orig_load
    workflow._schema_ready = orig_ready

  assert_equal(len(parsed), 1, '历史日的纯文本报文照常计入（旧口径，不被卡片口径滤掉）')
  assert parsed[0].get('ticket_no'), '解析出有效事件（含工单号）'


def test_ph_format():
  """平湖 ET15 编号列表（ph）：位置楼宇字母映射数据中心，无工单号按 adhoc 配对。"""
  ev = parse.parse_message(_PH, _T0, park='平湖AB')
  assert ev is not None and ev['fmt'] == 'ph'
  assert_equal(ev['dc'], 'A1', 'Y楼 → A1')
  assert_equal(ev['title'], '低压柜季度预防性维护', '维护事项')
  assert_equal(ev['ticket_no'], '', 'ph 无工单号')
  assert_equal(ev['status'], '进行中', '开启 → 进行中')
  assert_equal(ev['contact'], '张作霖、朱冯汶', '变更操作人')
  assert_equal(ev['type'], '未标注', '无等级 → 未标注')
  assert_equal(ev['planned_start'].strftime('%H:%M'), '08:40', '计划开始')
  assert_equal(ev['planned_end'].strftime('%H:%M'), '22:00', '计划结束')
  assert_equal(ev['unknown'], [], '8、通报 无提示词 → 跳过而非未知标签')

  for letter, code in (('Z楼', 'A2'), ('W', 'M3M4'), ('W楼', 'M3M4')):
    moved = parse.parse_message(_PH.replace('2、位置：Y楼', f'2、位置：{letter}'),
                                _T0, park='平湖AB')
    assert_equal(moved['dc'], code, f'{letter} → {code}')

  # 平湖实测（2026-12-03）：楼宇别名夹在更长的地点串里（`Z楼M2模组冷冻站`），
  # 不是只有 `X楼` 三个字，仍要映射到数据中心代号。
  for raw, code in (('Z楼M2模组冷冻站', 'A2'), ('Y楼UPS电池室', 'A1'),
                    ('W楼冷冻站', 'M3M4')):
    moved = parse.parse_message(_PH.replace('2、位置：Y楼', f'2、位置：{raw}'),
                                _T0, park='平湖AB')
    assert_equal(moved['dc'], code, f'{raw} → {code}')

  done = parse.parse_message(_PH.replace('】开启', '】完成'), _T0 + 4000, park='平湖AB')
  assert_equal(done['status'], '已完成', '完成 → 已完成')


def test_ph_pairing():
  """ph 开始+完成按（园区+数据中心+标题+日期）配对；lf 与 ph 不去重，各自成行。"""
  start = parse.parse_message(_PH, _T0, park='平湖AB')
  done = parse.parse_message(_PH.replace('】开启', '】完成'), _T0 + 4000, park='平湖AB')
  events = build.build_events([start, done])
  assert_equal(len(events), 1, 'ph 开始+完成配对成一条')
  assert_equal(events[0]['status'], '已完成', '合并后状态已完成')

  # 同一园区/数据中心/标题的 lf 与 ph：不是重复，不做跨格式去重（用户口径）
  lf_same = (
    '【变更开始-通知】 | 变更工单号：RZKJ-LF-A1-ZL-BG-20261119-99 | 变更地点：A1数据中心 | '
    '变更内容：低压柜季度预防性维护 | 变更等级：中级 | 现场负责人：张三 | '
    '计划开始时间:2026-11-19 08:40 | 计划结束时间:2026-11-19 22:00')
  lf_ev = parse.parse_message(lf_same, _T0, park='平湖AB')
  events = build.build_events([start, lf_ev])
  assert_equal(len(events), 2, 'lf 与 ph 各自成行（不去重）')


def test_rows_and_overview():
  start = parse.parse_message(_LF_START, _T0, park='廊坊')
  cq = parse.parse_message(_CQ_HTML, _T0, park='重庆')
  events = build.build_events([start, cq])
  rows = build.to_rows(events)
  assert_equal(tuple(rows[0].keys()), build.COLUMNS, '列声明与行键一致')
  by_park = {r['园区']: r for r in rows}
  assert_equal(by_park['廊坊']['变更等级'], '中级', '变更等级取报文原值')
  assert_equal(by_park['廊坊']['变更操作人等级'], '', '无职级时该列留空')

  groups = build.overview(events)
  assert_equal(len(groups), 2, '两个园区')
  by_park = {g['park']: g for g in groups}
  assert_equal(by_park['廊坊']['by_type']['中风险变更'], 1, '廊坊中风险计数')
  assert_equal(by_park['重庆']['by_type']['高风险变更'], 1, '重庆高风险计数')
  assert_equal(by_park['廊坊']['by_status']['进行中'], 1, '廊坊进行中计数')

  assert_equal(build.build_events([]), [], '空窗口')
  assert_equal(build.overview([]), [], '空概览')


def test_time_parse():
  assert parse.parse_dt('2026-11-19-07:30').strftime('%H:%M') == '07:30'
  assert parse.parse_dt('2026-11-19  8:30').strftime('%H:%M') == '08:30'
  assert parse.parse_dt('2026年11月17日 13:00').strftime('%H:%M') == '13:00'
  assert parse.parse_dt('2026-11-19') is None, '只有日期没有时分 → None'
  start, end = parse.parse_range('2026年11月19日  8:40-22：00')
  assert start.strftime('%H:%M') == '08:40' and end.strftime('%H:%M') == '22:00'


def test_unknown_labels():
  """未登记但带语义提示词的标签 → 记为 unknown，且不并入前一条字段。"""
  ev = parse.parse_message(_LF_UNKNOWN, _T0, park='廊坊')
  assert ev is not None and ev['fmt'] == 'lf'
  assert_equal(ev['contact'], '李四', '未知标签不再污染负责人')
  assert ev['actual_start'].strftime('%m-%d %H:%M') == '11-19 16:07', '实际开始确定性解析'
  assert ev['actual_end'].strftime('%m-%d %H:%M') == '11-19 17:26', '实际结束确定性解析'
  assert_equal(ev['unknown'], ['变更完成描述'], '仅未登记的描述标签记为 unknown')

  cont = parse.parse_message(_LF_SCOPE_CONT, _T0, park='廊坊')
  assert_equal(cont['unknown'], [], '5F-3#电力室 不算未知语义标签')
  assert '5F-3#电力室' in cont['scope'], '影响范围续行仍并入 scope'
  assert_equal(cont['contact'], '王五', '续行不影响负责人')

  plain = parse.parse_message(_LF_START, _T0, park='廊坊')
  assert_equal(plain['unknown'], [], '正常报文无未知标签')


def test_extract_fallback():
  """模型兜底：只填空字段、越界时间丢弃、dc/等级重算（不调模型）。"""
  from service.scheduled_task.change_notice import extract

  assert extract.needs_llm(parse.parse_message(_LF_UNKNOWN, _T0, park='廊坊')) is True
  assert extract.needs_llm(parse.parse_message(_LF_START, _T0, park='廊坊')) is False

  # 只填空字段：已有 planned_start / contact 不被覆盖
  ev = parse.parse_message(_LF_UNKNOWN, _T0, park='廊坊')
  norm = extract.normalize(ev, {
    'actual_start': '2026-11-19 10:00', 'actual_end': '2026-11-19 12:00',
    'planned_start': '2026-11-19 09:00', 'contact': '张三',
  })
  assert norm['actual_start'] > 0 and norm['actual_end'] > 0
  assert_equal(norm['planned_end'], 0, '抽不到的计划结束存 0')
  assert extract.apply(ev, norm) is False, '实际时间已确定性解析，模型不覆盖'
  assert ev['actual_start'].strftime('%H:%M') == '16:07'
  assert ev['actual_end'].strftime('%H:%M') == '17:26'
  assert ev['planned_start'].strftime('%H:%M') == '16:00', '已有计划时间不被覆盖'
  assert_equal(ev['contact'], '李四', '已有负责人不被覆盖')

  # 越界时间丢弃（实际时间偏离消息时间 >7 天）
  bad = extract.normalize(parse.parse_message(_LF_UNKNOWN, _T0, park='廊坊'),
                          {'actual_start': '2026-11-01 09:00'})
  assert_equal(bad['actual_start'], 0, '越界时间丢弃')

  # level 填充后 type 重算；dc 按工单号重算
  ev3 = {'msg_time': _T0, 'ticket_no': '', 'dc': '', 'level_raw': '', 'type': '未标注',
         'planned_start': None, 'planned_end': None, 'actual_start': None,
         'actual_end': None, 'contact': '', 'reason': '', 'title': '',
         'scope': '', 'progress': ''}
  norm3 = extract.normalize(ev3, {'level': '高风险', 'ticket_no': 'RZKJ-LF-A2-ZNH-1',
                                  'dc': '某地点', 'actual_start': '2026-11-19 09:00'})
  assert_equal(norm3['dc'], 'A2', 'dc 按工单号重算')
  extract.apply(ev3, norm3)
  assert_equal(ev3['level_raw'], '高风险', '等级填充')
  assert_equal(ev3['type'], '高风险变更', 'type 随等级重算')
  assert ev3['actual_start'].strftime('%H:%M') == '09:00'


def test_contact_level():
  """负责人职级：姓名抽取、等级解码、列声明与 attach_levels（注入 resolver，不联网）。"""
  import asyncio

  from config.settings import settings
  from service.scheduled_task.change_notice import people

  assert_equal(people.extract_names('崔海朋'), ['崔海朋'], '单姓名')
  assert_equal(people.extract_names('张三、李四，张三'), ['张三', '李四'], '切分去重保序')
  assert_equal(people.extract_names('值班电话：0752-8883801 值班工程师：孟欣 15130286145'),
               ['孟欣'], '只留姓名，电话/标签词剥掉')

  assert_equal(people.decode_level('中级'), '中级', '职级原样')
  assert_equal(people.decode_level('2'), '中级', '数字档位映射')
  assert_equal(people.decode_level('无'), '', '无 → 空')
  assert_equal(people.decode_level(''), '', '空 → 空')

  assert_equal(len(build.COLUMNS), 17, '明细 17 列')
  assert_equal(build.COLUMNS[build.COLUMNS.index('维护事项') + 1:
                            build.COLUMNS.index('维护事项') + 4],
               ('影响范围', '变更设备', '屏蔽设备'), '三列紧跟维护事项')
  assert_equal(build.COLUMNS.index('变更操作人等级'),
               build.COLUMNS.index('变更操作人') + 1, '等级紧跟变更操作人')

  async def fake(name, park):
    table = {
      ('张三', '廊坊'): ('中级', 'ok'),
      ('李四', '廊坊'): ('高级', 'ok'),
      ('王五', '廊坊'): ('', 'none'),
      ('赵六', '廊坊'): ('', 'unknown'),
    }
    if name == '炸':
      raise RuntimeError('boom')
    return table.get((name, park), ('', 'unknown'))

  events = [
    {'park': '廊坊', 'contact': '张三'},
    {'park': '廊坊', 'contact': '张三、李四'},
    {'park': '廊坊', 'contact': '王五'},
    {'park': '廊坊', 'contact': '赵六'},
    {'park': '廊坊', 'contact': '炸'},
    {'park': '廊坊', 'contact': '张三、炸'},
  ]
  enabled, mgmt = (settings.CHANGE_NOTICE_CONTACT_LEVEL_ENABLED, settings.MGMT_ENABLED)
  settings.CHANGE_NOTICE_CONTACT_LEVEL_ENABLED = True
  settings.MGMT_ENABLED = True
  try:
    asyncio.run(people.attach_levels(events, resolver=fake))
  finally:
    settings.CHANGE_NOTICE_CONTACT_LEVEL_ENABLED = enabled
    settings.MGMT_ENABLED = mgmt

  assert_equal(events[0]['contact_level'], '中级', '单人等级')
  assert_equal(events[1]['contact_level'], '中级、高级', '多人拼接')
  assert_equal(events[2]['contact_level'], '无评级', '档案确无等级')
  assert_equal(events[3]['contact_level'], '', '查不出留空')
  assert_equal(events[4]['contact_level'], '', '异常不影响出表')
  assert_equal(events[5]['contact_level'], '中级', '一人失败另一人照填')

  assert_equal(people.resolve([{'level': '中级', 'level_known': True}], '廊坊'),
               ('中级', 'ok'), '单一等级')
  conflict = [{'level': '中级', 'level_known': True, 'dept_name': '廊坊A1'},
              {'level': '初级', 'level_known': True, 'dept_name': '平湖A1'}]
  assert_equal(people.resolve(conflict, '廊坊'), ('中级', 'ok'), '重名按园区消歧')
  assert_equal(people.resolve(conflict, ''), ('', 'unknown'), '分不出不猜')
  assert_equal(people.resolve([{'level': '', 'level_known': True}], '廊坊'),
               ('', 'none'), '档案无等级')
  assert_equal(people.resolve([], '廊坊'), ('', 'unknown'), '无候选人')


def test_match_matrix():
  """等级匹配：变更类型 vs 变更操作人等级（逐级对应、取最高、无等级不判定）。"""
  cases = [
    ('低风险变更', '初级', '符合'),
    ('低风险变更', '', '无法判定'),
    ('低风险变更', '无评级', '无法判定'),
    ('中风险变更', '初级', '不符合'),
    ('中风险变更', '中级', '符合'),
    ('中风险变更', '高级', '符合'),
    ('中风险变更', '初级、高级', '符合'),
    ('高风险变更', '初级', '不符合'),
    ('高风险变更', '中级', '符合'),
    ('高风险变更', '高级', '符合'),
    ('临时新增紧急变更', '初级', '不符合'),
    ('临时新增紧急变更', '中级', '符合'),
    ('临时新增紧急变更', '高级', '符合'),
    ('未标注', '高级', '无法判定'),
    ('中风险变更', '其他', '无法判定'),
  ]
  for type_, level, want in cases:
    assert_equal(build.match_of(type_, level), want, f'{type_} × {level or "空"}')

  for m in build.MATCH_ORDER:
    assert m not in build.COLUMNS, '匹配值不进明细列'
  assert build.MATCH_KEY not in build.COLUMNS, '隐藏行键不进列'

  events = [
    {'park': '廊坊', 'type': '中风险变更', 'status': '已完成', 'contact_level': '中级'},
    {'park': '廊坊', 'type': '高风险变更', 'status': '已完成', 'contact_level': '中级'},
  ]
  rows = build.to_rows(events, with_match=True)
  assert_equal(rows[0][build.MATCH_KEY], '符合', '达标')
  assert_equal(rows[1][build.MATCH_KEY], '符合', '中级可做高风险')
  assert build.MATCH_KEY not in build.to_rows(events)[0], '默认不带隐藏行键'

  groups = build.overview(events)
  assert_equal(tuple(groups[0]['by_match'].keys()), build.MATCH_ORDER, '匹配键与顺序一致')
  assert_equal(groups[0]['by_match']['符合'], 2, '符合计数')
  assert_equal(groups[0]['by_match']['不符合'], 0, '不符合计数')
  assert_equal(groups[0]['by_match']['无法判定'], 0, '无法判定计数')


def test_multi_column():
  """多人作业：≥2 人符合、单人/同名去重后 1 人不符合、无变更操作人写「未注明」。"""
  assert_equal(build.multi_of('张三、李四'), '符合', '两人合规')
  assert_equal(build.multi_of('张三、李四、王五'), '符合', '三人合规')
  assert_equal(build.multi_of('张三'), '不符合', '单人作业不合规')
  assert_equal(build.multi_of('张三、张三'), '不符合', '同名去重后仍 1 人')
  assert_equal(build.multi_of('  张三 、 '), '不符合', '空白与分隔符归一')
  assert_equal(build.multi_of(''), '未注明', '空值写未注明')
  assert_equal(build.multi_of('  '), '未注明', '全空白写未注明')

  assert build.MULTI_COLUMN in build.PAGE_COLUMNS, '页面列含多人作业'
  assert build.MULTI_COLUMN in build.GROUPED_COLUMNS, '推送分组列含多人作业'
  assert_equal(build.PAGE_COLUMNS.index(build.MULTI_COLUMN),
               build.PAGE_COLUMNS.index(build.MATCH_COLUMN) + 1, '页面：紧跟等级匹配')

  events = [
    {'park': '廊坊', 'type': '中风险变更', 'status': '已完成',
     'contact_level': '中级', 'contact': '张三、李四'},
    {'park': '廊坊', 'type': '中风险变更', 'status': '已完成',
     'contact_level': '中级', 'contact': '张三'},
    {'park': '廊坊', 'type': '中风险变更', 'status': '已完成',
     'contact_level': '中级', 'contact': ''},
  ]
  rows = build.to_rows(events, with_match=True)
  assert_equal([r[build.MULTI_COLUMN] for r in rows], ['符合', '不符合', '未注明'],
               'to_rows 逐行判定')
  assert build.MULTI_COLUMN not in build.to_rows(events)[0], '默认不带多人作业'

  # 推送分组表经 group_view 传播（实时行直接取；快照行回算）
  views = [build.group_view(r) for r in rows]
  assert_equal([v[build.MULTI_COLUMN] for v in views], ['符合', '不符合', '未注明'],
               'group_view 传播实时行')
  snap = {'变更操作人': '张三、李四'}
  assert_equal(build.group_view(snap)[build.MULTI_COLUMN], '符合', 'group_view 快照行回算')


def test_xlsx_export():
  """页面导出：多两列等级匹配/多人作业 + 重点列底色；默认路径仍 17 列无底色。"""
  import io

  from openpyxl import load_workbook

  from service.scheduled_task.change_notice import xlsx

  events = [
    {'park': '廊坊', 'dc': 'A1', 'type': '高风险变更', 'status': '已完成',
     'contact_level': '初级'},
    {'park': '廊坊', 'dc': 'A2', 'type': '未标注', 'status': '已取消',
     'contact_level': ''},
  ]
  rows = build.to_rows(events, with_match=True)
  groups = build.overview(events)

  ws = load_workbook(io.BytesIO(xlsx.to_bytes(rows, groups, page=True)))[xlsx.DETAIL_SHEET]
  header = [c.value for c in ws[1]]
  assert_equal(len(header), len(build.COLUMNS) + 2, '页面导出多两列')
  assert_equal(header.index(xlsx.MATCH_COLUMN),
               header.index('变更操作人等级') + 1, '等级匹配紧跟变更操作人等级')
  assert_equal(header.index(xlsx.MULTI_COLUMN),
               header.index(xlsx.MATCH_COLUMN) + 1, '多人作业紧跟等级匹配')
  assert_equal(xlsx.PAGE_COLUMNS, build.PAGE_COLUMNS, '页面 records / 导出列同源')
  page_rows = build.to_rows(events, with_match=True)
  for row in page_rows:
    row[build.MATCH_COLUMN] = row[build.MATCH_KEY]
  assert_equal([r[build.MATCH_COLUMN] for r in page_rows], ['不符合', '无法判定'],
               'records 可见列取值同判定')
  col = {name: i for i, name in enumerate(header, 1)}

  def fill_of(row, name):
    cell = ws.cell(row=row, column=col[name])
    return cell.value, (cell.fill.fgColor.rgb or '').upper()

  value, rgb = fill_of(2, '变更类型')
  assert_equal(value, '高风险变更', '首行变更类型')
  assert rgb.endswith('FDF0E2'), f'高风险底色与页面一致，实测 {rgb}'
  value, rgb = fill_of(2, '执行状态')
  assert rgb.endswith('E6F4EC'), f'已完成底色 = 成功色，实测 {rgb}'
  value, rgb = fill_of(2, xlsx.MATCH_COLUMN)
  assert_equal(value, '不符合', '高风险 + 初级 → 不符合')
  assert rgb.endswith('FBE3E4'), f'不符合底色 = 危险色，实测 {rgb}'
  assert_equal(fill_of(3, xlsx.MATCH_COLUMN)[0], '无法判定', '未标注 → 无法判定')
  assert fill_of(3, '变更类型')[1].endswith('F1F3F5'), '未标注灰底'
  assert ws.cell(row=2, column=col['维护事项']).fill.patternType is None, '普通列无底色'

  ws = load_workbook(io.BytesIO(xlsx.to_bytes(rows, groups)))[xlsx.DETAIL_SHEET]
  plain = [c.value for c in ws[1]]
  assert_equal(len(plain), len(build.COLUMNS), '默认路径仍与 COLUMNS 同宽')
  assert xlsx.MATCH_COLUMN not in plain, '默认路径不含等级匹配'
  assert ws.cell(row=2, column=plain.index('变更类型') + 1).fill.patternType is None, \
    '默认路径无底色'

  wb = load_workbook(io.BytesIO(xlsx.to_bytes([], [], page=True)))
  assert_equal(len([c.value for c in wb[xlsx.DETAIL_SHEET][1]]), len(xlsx.PAGE_COLUMNS),
               '0 行明细表头完整')
  overview = [c.value for c in wb[xlsx.OVERVIEW_SHEET][1]]
  assert_equal(len(overview), 2 + len(build.TYPE_ORDER) + len(build.STATUS_ORDER),
               '0 行概览表头完整（园区 + 类型 + 状态 + 合计）')


def test_cache_codec():
  """结果缓存/快照编解码：datetime 原样还原（`build._fmt_time` 只认 datetime 实例）。"""
  from service.scheduled_task.change_notice import store

  when = datetime(2026, 11, 19, 8, 30, tzinfo=_TZ)
  events = [{
    'park': '廊坊', 'msg_time': _T0, 'planned_start': when,
    'planned_end': None, 'tags': ['a', {'deep': when}],
  }]
  round_trip = store.decode(json.loads(json.dumps(store.encode(events))))
  assert isinstance(round_trip[0]['planned_start'], datetime), '时间还原成 datetime'
  assert round_trip[0]['planned_start'] == when, '时间值不变'
  assert_equal(round_trip[0]['planned_end'], None, 'None 不变')
  assert_equal(round_trip[0]['msg_time'], _T0, '整数不变')
  assert round_trip[0]['tags'][1]['deep'] == when, '嵌套时间也能还原'


def test_cache_key():
  """缓存键带数据水位：同（日、园区、count、max_id、fp）同键，任一变化即换键。"""
  from service.scheduled_task.change_notice import workflow

  k1 = workflow._events_key('2026-11-19', None, 5, 100)
  assert_equal(k1, workflow._events_key('2026-11-19', [], 5, 100), '空园区与 None 同键')
  assert_equal(workflow._parks_key(['佛山', '廊坊']), workflow._parks_key(['廊坊', '佛山']),
               '园区顺序无关')
  assert k1 != workflow._events_key('2026-11-19', None, 6, 100), '新消息 → 换键'
  assert k1 != workflow._events_key('2026-11-19', None, 5, 101), '删行/换行 → 换键'
  assert k1 != workflow._events_key('2026-11-20', None, 5, 100), '换日期 → 换键'
  assert k1 != workflow._events_key('2026-11-19', ['廊坊'], 5, 100), '园区子集不同键'
  # 文本指纹：原地改正文时 count 与 max_id 不变，只有 fp 变 → 必须换键，否则缓存/快照不失效
  assert_equal(workflow._events_key('2026-11-19', None, 5, 100, 'fpA'),
               workflow._events_key('2026-11-19', None, 5, 100, 'fpA'), '同 fp 同键')
  assert (workflow._events_key('2026-11-19', None, 5, 100, 'fpA')
          != workflow._events_key('2026-11-19', None, 5, 100, 'fpB')), '原地编辑 → fp 变 → 换键'


def test_extract_concurrency():
  """抽取有界并发：在飞不超过配置并发数且确实并发；预算仍按前 N 条裁。"""
  import asyncio

  from config.settings import settings
  from service.scheduled_task.change_notice import extract

  events = [{'msg_time': _T0 + i, 'unknown': ['标签'], '_text': 'x'} for i in range(9)]
  state = {'in_flight': 0, 'peak': 0, 'calls': 0}
  original = extract._one

  async def fake(event):
    state['in_flight'] += 1
    state['calls'] += 1
    state['peak'] = max(state['peak'], state['in_flight'])
    await asyncio.sleep(0.02)
    state['in_flight'] -= 1
    return True

  enabled = settings.CHANGE_NOTICE_EXTRACT_LLM_ENABLED
  conc = settings.CHANGE_NOTICE_EXTRACT_LLM_CONCURRENCY
  settings.CHANGE_NOTICE_EXTRACT_LLM_ENABLED = True
  settings.CHANGE_NOTICE_EXTRACT_LLM_CONCURRENCY = 3
  extract._one = fake
  try:
    filled = asyncio.run(extract.enrich(events, max_calls=6))
  finally:
    extract._one = original
    settings.CHANGE_NOTICE_EXTRACT_LLM_ENABLED = enabled
    settings.CHANGE_NOTICE_EXTRACT_LLM_CONCURRENCY = conc

  assert_equal(state['calls'], 6, '预算裁到前 6 条')
  assert_equal(filled, 6, '全部补全')
  assert state['peak'] <= 3, f'在飞不应超过并发数 3，实测 {state["peak"]}'
  assert state['peak'] > 1, f'应确实并发，实测峰值 {state["peak"]}'


def main():
  test_formats()
  test_contact_names()
  test_cq_contact()
  test_operator_priority()
  test_role_labels()
  test_repair_format()
  test_part_and_card_formats()
  test_dc_pinghu_m3m4_d2()
  test_plain_format()
  test_only_interactive_counted()
  test_card_body_rebuild()
  test_card_tables()
  test_ph_format()
  test_ph_pairing()
  test_pairing()
  test_pairing_split_by_window()
  test_correction_supersedes()
  test_merge_notice_keys()
  test_sender_fields()
  test_rows_and_overview()
  test_time_parse()
  test_source_table()
  test_unknown_labels()
  test_extract_fallback()
  test_contact_level()
  test_match_matrix()
  test_multi_column()
  test_xlsx_export()
  test_cache_codec()
  test_cache_key()
  test_extract_concurrency()
  print('每日变更统计自检通过')


if __name__ == '__main__':
  main()
