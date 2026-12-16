"""季度窗口工具：把 2026Q3 这样的期号换算成毫秒时间戳区间。"""
from datetime import datetime, timedelta, timezone

# 平台时间戳均为毫秒（createTime/executionStartTime 等）
_QUARTER_MONTHS = {1: (1, 3), 2: (4, 6), 3: (7, 9), 4: (10, 12)}
# 业务时间按北京时间划分季度：用 UTC 会把季度首尾各 8 小时算错归属
_TZ = timezone(timedelta(hours=8))


def parse_period(period: str) -> tuple[int, int]:
  """'2026Q3' -> (year, quarter)。"""
  text = str(period or '').strip().upper()
  if 'Q' not in text:
    raise ValueError(f'季度期号格式应为 2026Q3，实际: {period!r}')
  year_text, q_text = text.split('Q', 1)
  year = int(year_text)
  quarter = int(q_text)
  if quarter not in _QUARTER_MONTHS:
    raise ValueError(f'季度只能是 1-4，实际: {quarter}')
  return year, quarter


def current_period(now: datetime | None = None) -> str:
  """当前自然季度（北京时间），如 2026Q4。"""
  now = now or datetime.now(_TZ)
  return f'{now.year}Q{(now.month - 1) // 3 + 1}'


def finished_period(now: datetime | None = None) -> str:
  """最近一个已结束的季度（北京时间）：季度未过完不能检查，如 12 月时返回 2026Q3。"""
  return prev_period(current_period(now))


def prev_period(period: str) -> str:
  """上一个季度：2026Q1 -> 2025Q4。重跑上一季时用来找它的前一季。"""
  year, quarter = parse_period(period)
  if quarter == 1:
    return f'{year - 1}Q4'
  return f'{year}Q{quarter - 1}'


def is_finished(period: str, now: datetime | None = None) -> bool:
  """该季度是否已经结束（北京时间季末最后一刻已过）。"""
  _, end = period_range_ms(period)
  return end <= int((now or datetime.now(_TZ)).timestamp() * 1000)


def period_range_ms(period: str) -> tuple[int, int]:
  """季度起止毫秒时间戳 [start, end)，边界按北京时间自然季度。"""
  year, quarter = parse_period(period)
  start_month, end_month = _QUARTER_MONTHS[quarter]
  start = datetime(year, start_month, 1, tzinfo=_TZ)
  if end_month == 12:
    end = datetime(year + 1, 1, 1, tzinfo=_TZ)
  else:
    end = datetime(year, end_month + 1, 1, tzinfo=_TZ)
  return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def in_period(period: str, timestamp_ms: int | float | None) -> bool:
  """判断毫秒时间戳是否落在该季度内。"""
  if not timestamp_ms:
    return False
  start, end = period_range_ms(period)
  return start <= int(timestamp_ms) < end
