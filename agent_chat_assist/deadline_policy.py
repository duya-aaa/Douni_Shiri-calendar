"""按来源时区解析日报候选的期限及日期歧义。"""
from datetime import datetime, timedelta, tzinfo
import re
from typing import Any

WEEKDAY_MAP = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6, '天': 6}


def parse_deadline_text(text: object, base_dt: datetime, zone: tzinfo) -> datetime | None:
    """从中文期限文本解析绝对时间（带时区，zone 为简报时区）；失败返回 None。"""
    if not text:
        return None
    text = str(text).strip()
    if not text or text in ('无', '无明确期限', '原文未注明', '未知'):
        return None
    base = base_dt.astimezone(zone)
    base_date = base.date()

    def with_time(day):
        m = re.search(r'(\d{1,2})[:：时](\d{1,2})分?', text)
        if m and int(m[1]) <= 23 and int(m[2]) <= 59:
            return day.replace(hour=int(m[1]), minute=int(m[2]))
        return day.replace(hour=23, minute=59)

    def as_day(y, mth, d):
        try:
            return datetime(y, mth, d, tzinfo=zone)
        except ValueError:
            return None

    m = re.search(r'(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?', text)
    if m:
        day = as_day(int(m[1]), int(m[2]), int(m[3]))
        return with_time(day) if day else None
    m = re.search(r'(\d{1,2})月(\d{1,2})日?', text)
    if m:
        day = as_day(base_date.year, int(m[1]), int(m[2]))
        if not day:
            return None
        if (day.date() - base_date).days < -30:
            day = day.replace(year=day.year + 1)
        return with_time(day)
    weekday = re.search(r'(本|这|下)?(?:周|星期)([一二三四五六日天])', text)
    if weekday:
        offset = (WEEKDAY_MAP[weekday[2]] - base_date.weekday()) % 7
        # “下周X”：仅当即将到来的周X仍在本周内时才加一周；周一的 next-week 边界为 7 天。
        if weekday[1] == '下' and (offset == 0 or offset < (7 if base_date.weekday() == 0 else 7 - base_date.weekday())):
            offset += 7
        day = as_day(base_date.year, base_date.month, base_date.day) + timedelta(days=offset)
        return with_time(day)
    m = re.search(r'(?<!\d)(\d{1,2})[-/](\d{1,2})(?!\d)', text)
    if m and (len(m[1]) == 2 or len(m[2]) == 2):
        day = as_day(base_date.year, int(m[1]), int(m[2]))
        if not day:
            return None
        if (day.date() - base_date).days < -30:
            day = day.replace(year=day.year + 1)
        return with_time(day)
    relative = re.search(r'(今天|今日|明天|明日|后天)', text)
    if relative:
        offset = {'今天': 0, '今日': 0, '明天': 1, '明日': 1, '后天': 2}[relative[1]]
        return with_time(base + timedelta(days=offset))
    m = re.fullmatch(r'\s*(\d{1,2})[:：时](\d{2})分?\s*', text)
    if m and int(m[1]) <= 23 and int(m[2]) <= 59:
        candidate = base.replace(hour=int(m[1]), minute=int(m[2]))
        if candidate < base:
            candidate += timedelta(days=1)
        return candidate
    return None


def mark_notice_deadline(notice: dict[str, Any], base: datetime, zone: tzinfo, *,
                         from_email: bool = False, has_backfill: bool = False) -> dict[str, Any]:
    """保留原期限，并向本地候选传递推断及需要核查的状态。"""
    raw = str(notice.get('deadline') or '').strip()
    if not raw or raw in ('无', '无明确期限', '原文未注明', '未知'):
        return notice
    relative = bool(re.search(r'今天|今日|明天|明日|后天|(?:周|星期)[一二三四五六日天]', raw))
    if from_email and notice.get('received'):
        try:
            received = datetime.fromisoformat(notice['received'])
            base = received if received.tzinfo else received.replace(tzinfo=zone)
        except (TypeError, ValueError):
            pass
    try:
        explicit = datetime.fromisoformat(raw) if re.fullmatch(r'\d{4}-\d\d-\d\d[T ]\d\d:\d\d.*', raw) else None
        if explicit and explicit.tzinfo:
            deadline = explicit
        else:
            deadline = None if relative and has_backfill else parse_deadline_text(raw, base, zone)
    except (OverflowError, ValueError):
        deadline = None
    return dict(notice, deadline_ts=int(deadline.timestamp()) if deadline else None,
                deadline_needs_review=deadline is None or (relative and not from_email))
