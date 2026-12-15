"""独立课表、日程与备忘录核心业务层：仅依赖 storage.py，不依赖任何后台协程或 Web 服务。"""

import json
import math
import re
import time as _time
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from dateutil import parser as date_parser
from dateutil import rrule
from icalendar import Calendar

from .storage import (
    COURSE_PALETTE,
    Course,
    DailyTask,
    MemoItem,
    ScheduleEvent,
    ScheduleStorage,
    SemesterConfig,
    _coerce_bool,
    _coerce_int,
    _short_uuid,
)

WEEKDAY_CN = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}

CN_WEEKDAY_MAP = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "日": 7,
    "天": 7,
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
}


def _time_to_minutes(t_str: str) -> Optional[int]:
    m = re.match(r"^\s*(\d{1,2})[:：](\d{1,2})\s*$", str(t_str or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def _normalize_hhmm(t_str: str) -> str:
    mins = _time_to_minutes(t_str)
    if mins is None:
        return ""
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _parse_weeks_expr(weeks_val: Any, total_weeks: int = 20) -> List[int]:
    if isinstance(weeks_val, list):
        parsed = sorted({int(w) for w in weeks_val if str(w).isdigit() and int(w) >= 1})
        return parsed or list(range(1, min(17, total_weeks + 1)))
    text = str(weeks_val or "").strip()
    if not text:
        return list(range(1, min(17, total_weeks + 1)))
    result: List[int] = []
    is_odd = "单" in text
    is_even = "双" in text
    clean = re.sub(r"[第周单双()（）\s]", "", text)
    for part in re.split(r"[,，、;；]+", clean):
        if not part:
            continue
        if "-" in part or "~" in part:
            seg = re.split(r"[-~至到]", part)
            if len(seg) == 2 and seg[0].isdigit() and seg[1].isdigit():
                a, b = int(seg[0]), int(seg[1])
                if a > b:
                    a, b = b, a
                for w in range(max(1, a), min(b, max(total_weeks, b)) + 1):
                    if is_odd and w % 2 == 0:
                        continue
                    if is_even and w % 2 == 1:
                        continue
                    result.append(w)
        elif part.isdigit():
            w = int(part)
            if w >= 1:
                result.append(w)
    return sorted(set(result)) or list(range(1, min(17, total_weeks + 1)))


def _match_periods(
    start_min: int, end_min: int, period_times: Dict[str, Dict[str, str]]
) -> Tuple[int, int]:
    if not period_times:
        return 1, 2
    if end_min <= start_min:
        end_min = start_min + 45

    sorted_periods: List[Tuple[int, int, int]] = []
    for p_str, p_val in period_times.items():
        if not str(p_str).isdigit() or not isinstance(p_val, dict):
            continue
        p_num = int(p_str)
        p_start = _time_to_minutes(p_val.get("start", "08:00"))
        p_end = _time_to_minutes(p_val.get("end", "08:45"))
        if p_start is not None and p_end is not None:
            sorted_periods.append((p_num, p_start, p_end))

    if not sorted_periods:
        return 1, 2
    sorted_periods.sort(key=lambda x: x[0])

    best_start_p = min(sorted_periods, key=lambda x: abs(start_min - x[1]))[0]
    candidates = [x for x in sorted_periods if x[0] >= best_start_p] or sorted_periods
    best_end_p = min(candidates, key=lambda x: abs(end_min - x[2]))[0]
    return best_start_p, max(best_start_p, best_end_p)


def _extract_teacher_and_location(summary: str, location: str, description: str) -> Tuple[str, str, str]:
    course_name = (summary or "").strip()
    loc = (location or "").strip()
    desc = (description or "").strip()
    teacher = ""

    if not loc and "@" in course_name:
        parts = course_name.split("@", 1)
        course_name = parts[0].strip()
        loc = parts[1].strip()

    if loc and " " in loc and not teacher:
        loc_parts = [p.strip() for p in loc.split() if p.strip()]
        if len(loc_parts) == 2:
            p0, p1 = loc_parts[0], loc_parts[1]
            p0_is_room = bool(re.search(r"(\d|楼|室|馆|区|场|教|院|堂|实验室|中心)", p0))
            p1_is_room = bool(re.search(r"(\d|楼|室|馆|区|场|教|院|堂|实验室|中心)", p1))
            if p0_is_room and not p1_is_room:
                loc, teacher = p0, p1
            elif p1_is_room and not p0_is_room:
                loc, teacher = p1, p0
            elif len(p1) <= 6 and not re.search(r"\d", p1):
                loc, teacher = p0, p1

    if desc:
        teacher_match = re.search(r"(?:教师|老师|任课教师|Teacher)[：:\s]+([^\n\r|，,;；]+)", desc, re.IGNORECASE)
        if teacher_match:
            teacher = teacher_match.group(1).strip()

        if not loc:
            loc_match = re.search(r"(?:教室|地点|位置|Location)[：:\s]+([^\n\r|]+)", desc, re.IGNORECASE)
            if loc_match:
                loc = loc_match.group(1).strip()

        if not teacher:
            lines = [line.strip() for line in re.split(r"[\n\r|]+", desc) if line.strip()]
            for item in lines:
                if re.search(r"(第.+节|第.+周|\d+-\d+周|周[一二三四五六日天]|节次|教学周|\d{1,2}:\d{2})", item):
                    continue
                if loc and (item == loc or item in loc):
                    continue
                if 2 <= len(item) <= 12 and not re.search(r"\d{2,}", item):
                    teacher = item
                    break

    return course_name or "未命名课程", teacher, loc


def _to_naive_local_datetime(dt_val: Any) -> Optional[datetime]:
    if hasattr(dt_val, "dt"):
        dt_val = dt_val.dt
    if isinstance(dt_val, datetime):
        if dt_val.tzinfo is not None:
            dt_val = dt_val.astimezone().replace(tzinfo=None)
        return dt_val
    if isinstance(dt_val, date):
        return datetime.combine(dt_val, time(8, 0))
    return None


def _expand_vevent_dates(component: Any, max_end_date: date) -> List[Tuple[datetime, datetime]]:
    dtstart_raw = component.get("DTSTART")
    if not dtstart_raw:
        return []
    start_dt = _to_naive_local_datetime(dtstart_raw)
    if not start_dt:
        return []

    dtend_raw = component.get("DTEND")
    end_dt = _to_naive_local_datetime(dtend_raw) if dtend_raw else None
    if not end_dt or end_dt <= start_dt:
        duration_raw = component.get("DURATION")
        if duration_raw and hasattr(duration_raw, "dt") and isinstance(duration_raw.dt, timedelta):
            end_dt = start_dt + duration_raw.dt
        else:
            end_dt = start_dt + timedelta(minutes=90)

    duration = end_dt - start_dt

    exdates_set = set()
    exdate_prop = component.get("EXDATE")
    if exdate_prop:
        if not isinstance(exdate_prop, list):
            exdate_prop = [exdate_prop]
        for ex_item in exdate_prop:
            dts = getattr(ex_item, "dts", [ex_item])
            for d in dts:
                ex_dt = _to_naive_local_datetime(d)
                if ex_dt:
                    exdates_set.add(ex_dt.date())

    rrule_prop = component.get("RRULE")
    if not rrule_prop or rrule is None:
        return [] if start_dt.date() in exdates_set else [(start_dt, end_dt)]

    try:
        rrule_str = rrule_prop.to_ical().decode("utf-8")
        if "UNTIL=" in rrule_str:
            rrule_str = re.sub(r"UNTIL=([0-9TZ]+)", lambda m: f"UNTIL={m.group(1).rstrip('Z')}", rrule_str)
        rule = rrule.rrulestr(rrule_str, dtstart=start_dt, ignoretz=True)
        limit_dt = datetime.combine(max_end_date, time(23, 59, 59))
        occurrences = []
        for occ_start in rule:
            if occ_start > limit_dt:
                break
            if occ_start.date() in exdates_set:
                continue
            occurrences.append((occ_start, occ_start + duration))
            if len(occurrences) >= 200:
                break
        return occurrences if occurrences else [(start_dt, end_dt)]
    except Exception:
        return [(start_dt, end_dt)]


def _escape_ics_text(val: str) -> str:
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _parse_hhmm(val: str, default_h: int = 8, default_m: int = 0) -> time:
    try:
        parts = str(val or "").strip().split(":")
        return time(int(parts[0]), int(parts[1]))
    except Exception:
        return time(default_h, default_m)


class ScheduleManager:
    """独立课表、单次日程与随手备忘录核心业务模块。"""

    def __init__(self, storage: ScheduleStorage):
        self.storage = storage

    # ------------------ 日期与基础推算 ------------------

    @staticmethod
    def parse_weekday(val: Any) -> int:
        if isinstance(val, int) and 1 <= val <= 7:
            return val
        raw = str(val or "").strip()
        for prefix in ("星期", "礼拜", "周"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):].strip()
        if raw in CN_WEEKDAY_MAP:
            return CN_WEEKDAY_MAP[raw]
        raise ValueError(f"无法识别星期参数 '{val}'，请使用 1~7 或 周一~周日。")

    @staticmethod
    def resolve_date_str(
        date_str: str,
        base_date: Optional[date] = None,
        prefer_future: bool = False,
    ) -> date:
        today = base_date or date.today()
        raw = (date_str or "today").strip().lower()

        if raw in ("", "today", "今天", "今日", "now"):
            return today
        if raw in ("tomorrow", "明天", "明日"):
            return today + timedelta(days=1)
        if raw in ("day_after_tomorrow", "后天", "后日"):
            return today + timedelta(days=2)
        if raw in ("yesterday", "昨天", "昨日"):
            return today - timedelta(days=1)

        for prefix, week_offset, strict_week in (
            ("下周", 7, True),
            ("下星期", 7, True),
            ("本周", 0, True),
            ("这周", 0, True),
            ("周", 0, False),
            ("星期", 0, False),
        ):
            if raw.startswith(prefix) and len(raw) > len(prefix):
                tail = raw[len(prefix):].strip()
                if tail in CN_WEEKDAY_MAP:
                    target_wd = CN_WEEKDAY_MAP[tail]
                    current_monday = today - timedelta(days=today.weekday())
                    candidate = current_monday + timedelta(days=week_offset + (target_wd - 1))
                    if prefer_future and not strict_week and candidate < today:
                        candidate = candidate + timedelta(days=7)
                    return candidate

        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                continue

        if re.match(r"^\d{1,2}[-/]\d{1,2}$", raw):
            sep = "-" if "-" in raw else "/"
            mm, dd = map(int, raw.split(sep))
            return date(today.year, mm, dd)

        if date_parser is not None:
            try:
                return date_parser.parse(raw).date()
            except Exception:
                pass

        raise ValueError(f"无法解析日期 '{date_str}'，请使用 today/tomorrow/YYYY-MM-DD 格式。")

    @staticmethod
    def calculate_teaching_week(target_date: date, config: SemesterConfig) -> int:
        try:
            start_dt = datetime.strptime(config.start_date, "%Y-%m-%d").date()
        except Exception:
            start_dt = target_date - timedelta(days=target_date.weekday())
        return (target_date - start_dt).days // 7 + 1

    def get_current_teaching_week(self, base_date: Optional[date] = None) -> int:
        config = self.storage.load_config()
        return self.calculate_teaching_week(base_date or date.today(), config)

    @staticmethod
    def get_course_time_range(course: Course, config: SemesterConfig) -> Tuple[str, str]:
        p_times = config.period_times or {}
        start_info = p_times.get(str(course.start_period), {})
        end_info = p_times.get(str(course.end_period), {})
        start_time = course.start_time or start_info.get("start", "08:00")
        end_time = course.end_time or end_info.get("end", "09:40")
        return start_time, end_time

    @staticmethod
    def describe_weeks_list(weeks: List[int]) -> str:
        if not weeks:
            return "无周次"
        sorted_w = sorted({int(w) for w in weeks if int(w) >= 1})
        if not sorted_w:
            return "无周次"
        if len(sorted_w) == 1:
            return f"第{sorted_w[0]}周"

        min_w, max_w = sorted_w[0], sorted_w[-1]
        is_all_odd = all(w % 2 == 1 for w in sorted_w)
        is_all_even = all(w % 2 == 0 for w in sorted_w)
        expected_half = (max_w - min_w) // 2 + 1

        if is_all_odd and len(sorted_w) == expected_half and len(sorted_w) >= 3:
            return f"{min_w}-{max_w}单周"
        if is_all_even and len(sorted_w) == expected_half and len(sorted_w) >= 3:
            return f"{min_w}-{max_w}双周"

        ranges = []
        start = prev = sorted_w[0]
        for w in sorted_w[1:]:
            if w == prev + 1:
                prev = w
            else:
                ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
                start = prev = w
        ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
        return f"{','.join(ranges)}周"

    # ------------------ 日程聚合与状态总览 ------------------

    def get_day_schedule_items(
        self, target_date: date, profile_id: Optional[str] = None
    ) -> Tuple[SemesterConfig, int, List[Dict[str, Any]], List[Dict[str, Any]]]:
        pid = self.storage.resolve_profile_id(profile_id)
        config = self.storage.load_config(profile_id=pid)
        courses = self.storage.load_courses(profile_id=pid)
        events = self.storage.load_events(profile_id=pid)

        week_num = self.calculate_teaching_week(target_date, config)
        day_of_week = target_date.weekday() + 1
        target_date_str = target_date.strftime("%Y-%m-%d")

        day_events = [e for e in events if e.date == target_date_str]
        cancel_events = [e for e in day_events if e.type == "cancel_course"]
        makeup_events = [e for e in day_events if e.type == "makeup_course"]
        custom_events = [e for e in day_events if e.type == "custom_event"]

        active_items: List[Dict[str, Any]] = []
        cancelled_items: List[Dict[str, Any]] = []

        rt_settings = self.storage.get_runtime_settings()
        def_course_adv = rt_settings.get("default_course_advance_min", 30)
        def_sched_adv = rt_settings.get("default_schedule_advance_min", 30)

        if 1 <= week_num <= config.total_weeks:
            for course in courses:
                if course.day_of_week != day_of_week or week_num not in course.weeks:
                    continue
                start_time, end_time = self.get_course_time_range(course, config)
                matched_cancel = next(
                    (ce for ce in cancel_events if self._cancel_matches_course(ce, course)),
                    None,
                )
                is_cancelled = matched_cancel is not None
                item_dict = {
                    "kind": "course",
                    "id": course.id,
                    "title": course.name,
                    "teacher": course.teacher,
                    "location": course.location,
                    "color": course.color or "#5B5BD6",
                    "start_period": course.start_period,
                    "end_period": course.end_period,
                    "start_time": start_time,
                    "end_time": end_time,
                    "remind": course.remind,
                    "advance_min": self.storage.effective_course_advance(course, def_course_adv),
                    "custom_advance": bool(course.custom_advance),
                }
                if is_cancelled:
                    item_dict["cancel_event_id"] = matched_cancel.id
                    item_dict["reschedule_group_id"] = matched_cancel.reschedule_group_id
                    item_dict["target_date"] = matched_cancel.target_date
                    item_dict["note"] = matched_cancel.note
                    cancelled_items.append(item_dict)
                else:
                    active_items.append(item_dict)

        p_times = config.period_times or {}
        for evt in makeup_events:
            sp = int(evt.start_period or 0)
            ep = int(evt.end_period or sp or 0)
            st = str(evt.start_time or "").strip()
            et = str(evt.end_time or "").strip()
            if not st and sp > 0:
                st = str((p_times.get(str(sp)) or {}).get("start") or "08:00")
            if not et and ep > 0:
                et = str((p_times.get(str(ep)) or {}).get("end") or "")
            matched_mk_cancel = next(
                (ce for ce in cancel_events if ce.target_course_id and ce.target_course_id == evt.id),
                None,
            )
            mk_dict = {
                "kind": "course",
                "id": evt.id,
                "source_course_id": evt.target_course_id,
                "title": evt.title,
                "teacher": evt.teacher,
                "location": evt.location,
                "color": evt.color or "#5B5BD6",
                "start_period": sp,
                "end_period": ep,
                "start_time": st or "08:00",
                "end_time": et,
                "note": evt.note,
                "remind": evt.remind,
                "advance_min": self.storage.effective_event_advance(evt, def_course_adv),
                "custom_advance": bool(evt.custom_advance),
                "is_rescheduled": True,
                "origin_date": evt.origin_date,
                "reschedule_group_id": evt.reschedule_group_id,
            }
            if matched_mk_cancel is not None:
                mk_dict["cancel_event_id"] = matched_mk_cancel.id
                mk_dict["reschedule_group_id"] = matched_mk_cancel.reschedule_group_id or evt.reschedule_group_id
                mk_dict["target_date"] = matched_mk_cancel.target_date
                mk_dict["note"] = matched_mk_cancel.note or evt.note
                cancelled_items.append(mk_dict)
            else:
                active_items.append(mk_dict)

        for evt in custom_events:
            active_items.append(
                {
                    "kind": "custom_event",
                    "id": evt.id,
                    "title": evt.title,
                    "location": evt.location,
                    "start_time": evt.start_time or "00:00",
                    "end_time": evt.end_time or "",
                    "note": evt.note,
                    "remind": evt.remind,
                    "advance_min": self.storage.effective_event_advance(evt, def_sched_adv),
                    "custom_advance": bool(evt.custom_advance),
                    "done": evt.done,
                    "completed_at": evt.completed_at,
                    "is_important": evt.is_important,
                    "remind_days_before": evt.remind_days_before,
                }
            )

        active_items.sort(key=lambda x: (x.get("start_time") or "00:00", 0 if x["kind"] == "course" else 1))
        return config, week_num, active_items, cancelled_items

    @staticmethod
    def _normalize_name_key(text: str) -> str:
        """统一课程/日程名称中的全角括号标点并去除多余空白，避免全半角差异导致匹配失败。"""
        raw = str(text or "").strip()
        if not raw:
            return ""
        trans = str.maketrans(
            {
                "（": "(",
                "）": ")",
                "【": "[",
                "】": "]",
                "［": "[",
                "］": "]",
                "｛": "{",
                "｝": "}",
                "：": ":",
                "；": ";",
                "，": ",",
                "。": ".",
                "、": "/",
                "—": "-",
                "－": "-",
                "～": "~",
            }
        )
        return re.sub(r"\s+", "", raw.translate(trans)).lower()

    @staticmethod
    def _classify_cancel_status(note: str = "", target_date: str = "") -> str:
        t_date = str(target_date or "").strip()
        if t_date:
            return f"已调至 {t_date[5:]}" if len(t_date) >= 10 else f"已调至 {t_date}"
        note_txt = str(note or "").strip()
        if "请假" in note_txt:
            return "已请假"
        if "假" in note_txt:
            return note_txt[:10]
        return "已停课"

    @staticmethod
    def _annotate_item_phase(
        item: Dict[str, Any], target_date: date, now_dt: datetime, is_cancelled: bool = False
    ) -> Dict[str, Any]:
        enriched = dict(item)
        if is_cancelled:
            enriched["status"] = "cancelled"
            t_date = str(enriched.get("target_date") or "").strip()
            note_txt = str(enriched.get("note") or "").strip()
            enriched["status_label"] = ScheduleManager._classify_cancel_status(note_txt, t_date)
            enriched["minutes_to_start"] = None
            enriched["minutes_since_end"] = None
            return enriched

        today_d = now_dt.date()
        start_str = str(enriched.get("start_time") or "").strip()
        end_str = str(enriched.get("end_time") or "").strip()
        s_min = _time_to_minutes(start_str)
        e_min = _time_to_minutes(end_str)
        default_dur = 60 if enriched.get("kind") == "custom_event" else 30
        eff_end = (
            (e_min if (e_min is not None and e_min > s_min) else (s_min + default_dur))
            if s_min is not None
            else None
        )
        cur_min = now_dt.hour * 60 + now_dt.minute

        if enriched.get("done"):
            enriched["status"] = "done"
            enriched["status_label"] = "已完成"
            enriched["minutes_to_start"] = None
            comp_at = str(enriched.get("completed_at") or "").strip()
            comp_hhmm = comp_at[11:16] if len(comp_at) >= 16 and comp_at.startswith(target_date.strftime("%Y-%m-%d")) else ""
            comp_min = _time_to_minutes(comp_hhmm) if comp_hhmm else None
            if target_date == today_d and comp_min is not None and cur_min >= comp_min:
                enriched["minutes_since_end"] = cur_min - comp_min
                enriched["effective_end_time"] = f"{(comp_min // 60) % 24:02d}:{comp_min % 60:02d}"
                if eff_end is None or comp_min < eff_end:
                    enriched["status_label"] = f"已完成（{comp_hhmm}）"
            elif target_date == today_d and eff_end is not None and cur_min >= eff_end:
                enriched["minutes_since_end"] = cur_min - eff_end
                enriched["effective_end_time"] = f"{(eff_end // 60) % 24:02d}:{eff_end % 60:02d}"
            else:
                enriched["minutes_since_end"] = None
            return enriched

        if enriched.get("kind") == "course" and enriched.get("early_ended"):
            ended_at_str = str(enriched.get("ended_at") or "").strip()
            ended_min = _time_to_minutes(ended_at_str) if ended_at_str else None
            enriched["status"] = "ended"
            enriched["minutes_to_start"] = None
            if target_date == today_d and ended_min is not None:
                since_end = max(0, cur_min - ended_min)
                enriched["minutes_since_end"] = since_end
                enriched["effective_end_time"] = f"{(ended_min // 60) % 24:02d}:{ended_min % 60:02d}"
                enriched["status_label"] = (
                    f"提前下课（{ended_at_str}·刚结束{since_end}分）"
                    if since_end <= 90
                    else f"提前下课（{ended_at_str}）"
                )
            else:
                enriched["minutes_since_end"] = None
                enriched["effective_end_time"] = ended_at_str or end_str
                enriched["status_label"] = f"提前下课（{ended_at_str}）" if ended_at_str else "已提前下课"
            return enriched

        if enriched.get("kind") == "custom_event" and (not start_str or start_str == "00:00"):
            enriched["status"] = "all_day"
            enriched["status_label"] = "全天待办"
            enriched["minutes_to_start"] = None
            enriched["minutes_since_end"] = None
            return enriched

        if target_date > today_d:
            enriched["status"] = "upcoming"
            enriched["status_label"] = "未开始"
            enriched["minutes_to_start"] = None
            enriched["minutes_since_end"] = None
            return enriched
        if target_date < today_d:
            enriched["status"] = "ended"
            enriched["status_label"] = "已结束"
            enriched["minutes_to_start"] = None
            enriched["minutes_since_end"] = None
            return enriched

        if s_min is None or eff_end is None:
            enriched["status"] = "all_day"
            enriched["status_label"] = "全天"
            enriched["minutes_to_start"] = None
            enriched["minutes_since_end"] = None
            return enriched

        if cur_min < s_min:
            diff = s_min - cur_min
            enriched["status"] = "upcoming"
            enriched["status_label"] = f"距开始 {diff} 分钟" if diff <= 120 else "未开始"
            enriched["minutes_to_start"] = diff
            enriched["minutes_since_end"] = None
        elif s_min <= cur_min < eff_end:
            left = eff_end - cur_min
            enriched["status"] = "ongoing"
            enriched["status_label"] = f"进行中（剩{left}分）"
            enriched["minutes_to_start"] = 0
            enriched["minutes_since_end"] = None
        else:
            since_end = cur_min - eff_end
            enriched["status"] = "ended"
            enriched["status_label"] = f"刚结束 {since_end} 分钟" if since_end <= 90 else "已结束"
            enriched["minutes_to_start"] = None
            enriched["minutes_since_end"] = since_end
            enriched["effective_end_time"] = f"{(eff_end // 60) % 24:02d}:{eff_end % 60:02d}"
        return enriched

    def get_day_overview(
        self,
        date_str: str = "today",
        base_dt: Optional[datetime] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """获取指定日期的完整时间轴、课程、日程、备忘与 AI 实时视角看板。"""
        now_dt = base_dt or datetime.now()
        target_d = self.resolve_date_str(date_str, base_date=now_dt.date())
        target_d_str = target_d.strftime("%Y-%m-%d")
        pid = self.storage.resolve_profile_id(profile_id)
        config, week_num, active_items, cancelled_items = self.get_day_schedule_items(target_d, profile_id=pid)

        day_overrides = self.storage.get_day_course_overrides(target_d_str)
        is_muted_day = self.storage.is_date_muted(target_d_str)
        rt_settings = self.storage.get_runtime_settings()
        course_mod_on = bool(rt_settings.get("enable_course_reminders", True))
        sched_mod_on = bool(rt_settings.get("enable_schedule_reminders", True))
        daily_mod_on = bool(rt_settings.get("enable_daily_task_reminders", True))
        for item in active_items:
            kind = item.get("kind")
            if kind in ("course", "custom_event"):
                mod_on = course_mod_on if kind == "course" else sched_mod_on
                item["base_remind"] = bool(item.get("remind", True))
                item["base_advance_min"] = int(item["advance_min"]) if item.get("advance_min") is not None else 30
                ov = day_overrides.get(str(item.get("id", "")))
                ended_at_val = str(ov.get("ended_at") or "").strip() if isinstance(ov, dict) else ""
                if kind == "course":
                    item["early_ended"] = bool(ended_at_val)
                    item["ended_at"] = ended_at_val
                    if ended_at_val:
                        item["base_end_time"] = item.get("end_time", "")
                if isinstance(ov, dict) and ov:
                    if "remind" in ov:
                        item["remind"] = bool(ov["remind"])
                    if ov.get("advance_min") is not None:
                        item["advance_min"] = int(ov["advance_min"])
                    if kind == "custom_event" and ov.get("time"):
                        item["base_start_time"] = item.get("start_time", "")
                        item["start_time"] = str(ov["time"]).strip()
                    has_loc_ov = False
                    has_note_ov = False
                    if kind == "course":
                        if ov.get("location"):
                            item["base_location"] = item.get("location", "")
                            item["location"] = str(ov["location"]).strip()
                            has_loc_ov = True
                        if ov.get("note"):
                            item["base_note"] = item.get("note", "")
                            item["note"] = str(ov["note"]).strip()
                            has_note_ov = True
                    has_rem_ov = "remind" in ov
                    has_adv_ov = ov.get("advance_min") is not None
                    has_time_ov = bool(kind == "custom_event" and ov.get("time"))
                    item["day_override_has_remind"] = has_rem_ov
                    item["day_override_has_advance"] = has_adv_ov
                    item["day_override_has_time"] = has_time_ov
                    item["day_override_has_location"] = has_loc_ov
                    item["day_override_has_note"] = has_note_ov
                    item["is_day_override"] = bool(has_rem_ov or has_adv_ov or has_time_ov or has_loc_ov or has_note_ov)
                    bypass = bool(ov.get("bypass_module")) and bool(ov.get("remind", False))
                else:
                    item["is_day_override"] = False
                    item["day_override_has_remind"] = False
                    item["day_override_has_advance"] = False
                    item["day_override_has_time"] = False
                    item["day_override_has_location"] = False
                    item["day_override_has_note"] = False
                    bypass = False
                item["module_enabled"] = mod_on
                item["bypass_module_off"] = (not mod_on) and bypass
                item["effective_remind"] = True if item["bypass_module_off"] else (bool(item.get("remind", True)) and mod_on)

        annotated_active = [self._annotate_item_phase(item, target_d, now_dt, is_cancelled=False) for item in active_items]
        annotated_cancelled = [self._annotate_item_phase(item, target_d, now_dt, is_cancelled=True) for item in cancelled_items]

        today_courses = [item for item in annotated_active if item["kind"] == "course"]
        today_schedules = [item for item in annotated_active if item["kind"] == "custom_event"]
        pending_schedules = [item for item in today_schedules if not item.get("done")]

        all_events = self.storage.load_events(profile_id=pid)
        today_ref_d = now_dt.date()
        today_ref_str = today_ref_d.strftime("%Y-%m-%d")
        upcoming_schedules = [
            e.to_dict()
            for e in all_events
            if e.type == "custom_event" and not e.done and e.date >= today_ref_str
        ]
        countdown_items: List[Dict[str, Any]] = []
        for e in all_events:
            if e.type != "custom_event" or e.done or not e.date or e.date < today_ref_str:
                continue
            if not (e.is_important or e.remind_days_before > 0):
                continue
            try:
                ev_d = datetime.strptime(e.date, "%Y-%m-%d").date()
            except ValueError:
                continue
            days_left = (ev_d - today_ref_d).days
            countdown_items.append(
                {
                    "id": e.id,
                    "title": e.title,
                    "date": e.date,
                    "start_time": e.start_time,
                    "location": e.location,
                    "note": e.note,
                    "days_left": days_left,
                    "is_important": bool(e.is_important),
                    "remind_days_before": int(e.remind_days_before or 0),
                }
            )
        countdown_items.sort(key=lambda x: (x["days_left"], x["date"], x.get("start_time") or "99:99"))

        all_memos = self.storage.load_memos()
        unfinished_memos = [m.to_dict() for m in sorted((m for m in all_memos if not m.done), key=lambda m: 0 if m.pinned else 1)]
        daily_tasks = self.list_daily_tasks(target_date=target_d, now_dt=now_dt, scheduled_only=True)

        timed_daily_items = []
        for dt_item in daily_tasks:
            if dt_item.get("time"):
                timed_daily_items.append(
                    {
                        "kind": "daily_task",
                        "id": dt_item["id"],
                        "title": dt_item["title"],
                        "start_time": dt_item["time"],
                        "base_start_time": dt_item.get("base_time", dt_item["time"]),
                        "end_time": "",
                        "note": dt_item.get("note", ""),
                        "description": dt_item.get("description", ""),
                        "checklist": list(dt_item.get("checklist") or []),
                        "checklist_done_indices": list(dt_item.get("checklist_done_indices") or []),
                        "repeat_type": dt_item.get("repeat_type", "daily"),
                        "repeat_label": dt_item.get("repeat_label", "每天"),
                        "remind": dt_item.get("remind", False),
                        "base_remind": dt_item.get("base_remind", dt_item.get("remind", False)),
                        "module_enabled": dt_item.get("module_enabled", daily_mod_on),
                        "bypass_module_off": dt_item.get("bypass_module_off", False),
                        "effective_remind": dt_item.get("effective_remind", False),
                        "advance_min": dt_item.get("advance_min", 15),
                        "base_advance_min": dt_item.get("base_advance_min", dt_item.get("advance_min", 15)),
                        "is_day_override": dt_item.get("is_day_override", False),
                        "day_override_has_remind": dt_item.get("day_override_has_remind", False),
                        "day_override_has_advance": dt_item.get("day_override_has_advance", False),
                        "day_override_has_time": dt_item.get("day_override_has_time", False),
                        "done": dt_item.get("done_today", False),
                        "streak": dt_item.get("streak", 0),
                        "status": dt_item.get("status", "upcoming"),
                        "status_label": dt_item.get("status_label", ""),
                    }
                )

        full_timeline = sorted(
            annotated_active + annotated_cancelled + timed_daily_items,
            key=lambda x: (x.get("start_time") or "00:00", 0 if x["kind"] == "course" else 1),
        )

        # 自动分流「活跃时间轴」与「今日已完成清单」（已结束固定课程 + 已完成单次日程 + 今日已打卡周期任务 + 今日已完成备忘）
        active_timeline: List[Dict[str, Any]] = []
        completed_items: List[Dict[str, Any]] = []
        for item in full_timeline:
            kind = item.get("kind")
            if item.get("status") == "cancelled":
                active_timeline.append(item)
            elif kind == "course" and item.get("status") == "ended":
                completed_items.append(dict(item))
            elif kind == "custom_event" and (item.get("done") or item.get("status") == "ended"):
                completed_items.append(dict(item))
            elif kind == "daily_task" and item.get("done"):
                # 统一从 daily_tasks 收集（同时涵盖定时与弹性任务）
                continue
            else:
                active_timeline.append(item)

        for dt_item in daily_tasks:
            if dt_item.get("done_today"):
                completed_items.append(
                    {
                        "kind": "daily_task",
                        "id": dt_item["id"],
                        "title": dt_item["title"],
                        "start_time": dt_item.get("time", ""),
                        "end_time": "",
                        "note": dt_item.get("note", ""),
                        "description": dt_item.get("description", ""),
                        "repeat_label": dt_item.get("repeat_label", "每天"),
                        "streak": dt_item.get("streak", 0),
                        "done": True,
                        "status": "done",
                        "status_label": "今日已打卡",
                    }
                )

        for m in all_memos:
            if m.done and str(m.completed_at or "").startswith(target_d_str):
                completed_items.append(
                    {
                        "kind": "memo",
                        "id": m.id,
                        "title": m.content,
                        "start_time": str(m.completed_at)[11:16] if len(str(m.completed_at)) >= 16 else "",
                        "end_time": "",
                        "done": True,
                        "status": "done",
                        "status_label": "已完成备忘",
                    }
                )

        completed_items.sort(key=lambda x: (x.get("start_time") or "99:99", str(x.get("kind", ""))))

        alarm_on_count = (
            0
            if is_muted_day
            else sum(
                1
                for item in (annotated_active + timed_daily_items)
                if item.get("effective_remind", item.get("remind", False))
                and not item.get("done")
                and not item.get("early_ended")
            )
        )
        daily_done_count = sum(1 for t in daily_tasks if t.get("done_today"))

        result = {
            "date": target_d_str,
            "is_today": target_d == now_dt.date(),
            "is_muted_day": is_muted_day,
            "weekday": WEEKDAY_CN.get(target_d.weekday() + 1, ""),
            "day_of_week": target_d.weekday() + 1,
            "week_num": week_num,
            "total_weeks": config.total_weeks,
            "semester_name": config.semester_name,
            "active_profile_id": pid,
            "courses": today_courses,
            "cancelled_courses": annotated_cancelled,
            "today_schedules": today_schedules,
            "pending_schedules": pending_schedules,
            "upcoming_schedules": upcoming_schedules,
            "countdown_items": countdown_items,
            "daily_tasks": daily_tasks,
            "timeline": full_timeline,
            "active_timeline": active_timeline,
            "completed_items": completed_items,
            "memos": unfinished_memos,
            "stats": {
                "course_count": len(today_courses),
                "schedule_count": len(today_schedules),
                "alarm_on_count": alarm_on_count,
                "unfinished_memo_count": len(unfinished_memos),
                "daily_done_count": daily_done_count,
                "daily_total_count": len(daily_tasks),
                "completed_count": len(completed_items),
            },
        }
        if target_d == now_dt.date():
            result["context_banner"] = self._format_banner_from_overview(now_dt, result)
        return result

    def get_today_overview(
        self, base_dt: Optional[datetime] = None, profile_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """获取今日星期、日期、排序后的今日课程、今日待触发日程以及未完成备忘录。"""
        return self.get_day_overview(date_str="today", base_dt=base_dt, profile_id=profile_id)

    def get_ongoing_busy_item(
        self, now: Optional[datetime] = None, profile_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """返回此刻正在进行中的固定课程或单次日程（不含周期打卡任务，用于智能暂停 Jev 软性闲聊）。"""
        now_dt = now or datetime.now()
        ov = self.get_today_overview(base_dt=now_dt, profile_id=profile_id)
        for item in ov.get("timeline", []):
            if item.get("kind") in ("course", "custom_event") and item.get("status") == "ongoing":
                return item
        return None

    @staticmethod
    def classify_pending_daily_tasks(
        daily_tasks: List[Dict[str, Any]], now_dt: datetime
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """将当日未完成周期任务拆分为「当下待督促」与「未到点（未来）」，避免大模型提前念叨晚间定时任务。"""
        cur_min = now_dt.hour * 60 + now_dt.minute
        actionable: List[Dict[str, Any]] = []
        future_timed: List[Dict[str, Any]] = []
        for t in daily_tasks or []:
            if t.get("done_today"):
                continue
            t_str = str(t.get("time") or "").strip()
            t_min = _time_to_minutes(t_str) if t_str else None
            if t_min is None:
                actionable.append(t)
            elif bool(t.get("effective_remind", t.get("remind"))):
                # 轨道 A 准点必达任务：到点前交由本地闹钟准点处理；只有已过设定时间仍未打卡时才转入补催
                if cur_min >= t_min:
                    actionable.append(t)
                else:
                    future_timed.append(t)
            else:
                # 定时弹性任务：临近设定时间（<=60分钟）或已过点时进入当下待督促
                if cur_min >= (t_min - 60):
                    actionable.append(t)
                else:
                    future_timed.append(t)
        return actionable, future_timed

    @staticmethod
    def _format_banner_from_overview(now_dt: datetime, ov: Dict[str, Any]) -> str:
        now_hhmm = now_dt.strftime("%H:%M")
        if 1 <= ov["week_num"] <= ov["total_weeks"]:
            week_tag = f"第{ov['week_num']}周"
        elif ov["week_num"] < 1:
            week_tag = "未开学"
        else:
            week_tag = "假期"

        course_parts = []
        for c in ov["courses"][:4]:
            flag = "" if c.get("remind", True) else "(静)"
            if c.get("early_ended"):
                e_at = str(c.get("ended_at") or "").strip()
                phase = f"({e_at}提前下课)" if e_at else "(已提前下课)"
            elif c.get("status") == "ongoing":
                phase = "(进行中)"
            else:
                phase = ""
            rs_tag = "[调课]" if c.get("is_rescheduled") else ""
            loc_tag = f"@{c['location']}" if c.get("day_override_has_location") and c.get("location") else ""
            note_tag = f"[{str(c['note'])[:10]}]" if c.get("day_override_has_note") and c.get("note") else ""
            c_start = str(c.get("start_time") or "").strip()
            c_end = str(c.get("end_time") or "").strip()
            c_time = f"{c_start}-{c_end}" if c_start and c_end else c_start
            course_parts.append(f"{c_time} {rs_tag}{c['title']}{loc_tag}{note_tag}{phase}{flag}")
        if len(ov["courses"]) > 4:
            course_parts.append(f"等{len(ov['courses'])}门")
        courses_str = "、".join(course_parts) if course_parts else "无课"

        sched_parts = []
        for s in ov["today_schedules"][:3]:
            if s.get("done"):
                continue
            t = str(s.get("start_time") or "").strip()
            t_end = str(s.get("end_time") or "").strip()
            if t and t != "00:00":
                t_str = f"{t}-{t_end} " if t_end and t_end != "00:00" else f"{t} "
            else:
                t_str = ""
            phase = "(进行中)" if s.get("status") == "ongoing" else ""
            sched_parts.append(f"{t_str}{s['title']}{phase}")
        if len(ov["pending_schedules"]) > 3:
            sched_parts.append(f"等{len(ov['pending_schedules'])}项")
        sched_str = "、".join(sched_parts) if sched_parts else "无"

        memos = ov["memos"]
        if memos:
            memo_preview = "；".join(
                f"{'📌' if m.get('pinned') else ''}{m['content'][:14]}" for m in memos[:2]
            )
            if len(memos) > 2:
                memo_preview += f"等{len(memos)}条"
            memo_str = f"{len(memos)}条({memo_preview})"
        else:
            memo_str = "0"

        daily_tasks = ov.get("daily_tasks", [])
        daily_part = ""
        if daily_tasks:
            done_cnt = sum(1 for t in daily_tasks if t.get("done_today"))
            actionable_tasks, future_tasks = ScheduleManager.classify_pending_daily_tasks(daily_tasks, now_dt)
            if actionable_tasks:
                act_labels = [
                    f"{t['time'] + ' ' if t.get('time') else ''}{t['title'][:10]}"
                    for t in actionable_tasks[:2]
                ]
                fut_suffix = f",未到点:{len(future_tasks)}项" if future_tasks else ""
                pend_txt = f"(待:{','.join(act_labels)}{fut_suffix})"
            elif future_tasks:
                fut_labels = [
                    f"{t.get('time', '')}{t['title'][:8]}"
                    for t in future_tasks[:2]
                ]
                pend_txt = f"(未到点:{','.join(fut_labels)})"
            else:
                pend_txt = "(全完)"
            daily_part = f" | 每日: {done_cnt}/{len(daily_tasks)}{pend_txt}"

        cd_items = [x for x in (ov.get("countdown_items") or []) if 0 <= int(x.get("days_left", -1)) <= 30]
        cd_part = ""
        if cd_items:
            cd_labels = []
            for cd_item in cd_items[:2]:
                d_left = int(cd_item.get("days_left", 0))
                d_tag = "今天" if d_left == 0 else f"剩{d_left}天"
                cd_labels.append(f"{str(cd_item.get('title') or '')[:12]}({d_tag})")
            cd_part = f" | 倒计时: {'、'.join(cd_labels)}"

        cancelled_list = ov.get("cancelled_courses") or []
        cancel_part = ""
        if cancelled_list:
            c_labels = []
            for cc in cancelled_list[:2]:
                c_lbl = str(cc.get("status_label") or self._classify_cancel_status(cc.get("note", ""), cc.get("target_date", "")))
                c_labels.append(f"{str(cc.get('title') or '')[:10]}({c_lbl})")
            if len(cancelled_list) > 2:
                c_labels.append(f"等{len(cancelled_list)}门")
            cancel_part = f" | 请假/停课: {'、'.join(c_labels)}"

        banner = (
            f"[实时状态看板 | {ov['date']} {ov['weekday']} {now_hhmm} {week_tag}"
            f" | 今日课: {courses_str}"
            f"{cancel_part}"
            f" | 日程: {sched_str}"
            f"{daily_part}"
            f" | 备忘: {memo_str}"
            f"{cd_part}]"
        )
        return banner[:340] + "…]" if len(banner) > 340 else banner

    def build_context_banner(
        self, base_dt: Optional[datetime] = None, profile_id: Optional[str] = None
    ) -> str:
        """生成约 80~100 tokens 的紧凑单行状态摘要 `[实时状态看板 | ...]`，供日常聊天无感注入。"""
        now_dt = base_dt or datetime.now()
        ov = self.get_today_overview(base_dt=now_dt, profile_id=profile_id)
        return ov.get("context_banner") or self._format_banner_from_overview(now_dt, ov)

    def format_all_list(self, profile_id: Optional[str] = None) -> str:
        """生成结构化的全周课表（含单课提醒开关与提前分钟数）、待办日程与备忘录文本清单。"""
        pid = self.storage.resolve_profile_id(profile_id)
        config = self.storage.load_config(profile_id=pid)
        courses = self.storage.load_courses(profile_id=pid)
        events = [e for e in self.storage.load_events(profile_id=pid) if e.type == "custom_event" and not e.done]
        memos = [m for m in self.storage.load_memos() if not m.done]
        profiles = self.storage.list_profiles()
        prof_name = next((p["name"] for p in profiles if p["id"] == pid), config.semester_name)
        cur_week = self.calculate_teaching_week(date.today(), config)
        cur_parity = "单周" if cur_week % 2 == 1 else "双周"

        lines = [f"【{prof_name}（{config.semester_name}）｜当前第 {cur_week} 教学周（{cur_parity}）】", ""]
        lines.append("📚 固定课表：")
        if not courses:
            lines.append("  （暂无固定课程）")
        else:
            for idx, c in enumerate(courses, start=1):
                wd = WEEKDAY_CN.get(c.day_of_week, f"周{c.day_of_week}")
                p_text = (
                    f"第{c.start_period}节"
                    if c.start_period == c.end_period
                    else f"第{c.start_period}-{c.end_period}节"
                )
                start_t, end_t = self.get_course_time_range(c, config)
                w_text = self.describe_weeks_list(c.weeks)
                rem_tag = f"🔔开(提前{c.advance_min}分)" if c.remind else "🔕关"
                week_tag = "本周有课" if cur_week in c.weeks else "本周无课"
                line = f"  {idx}. [{wd} {p_text} {start_t}-{end_t}] {c.name}｜{w_text}({week_tag})｜{rem_tag}｜ID:{c.id}"
                if c.location:
                    line += f"｜地点:{c.location}"
                if c.teacher:
                    line += f"｜教师:{c.teacher}"
                lines.append(line)

        lines.append("")
        lines.append("📌 待办单次日程：")
        if not events:
            lines.append("  （暂无待办日程）")
        else:
            for idx, e in enumerate(events, start=1):
                t_part = f"{e.start_time}-{e.end_time}" if e.start_time and e.end_time else (e.start_time or "全天")
                rem_tag = f"🔔开(提前{e.advance_min}分)" if e.remind else "🔕关"
                loc_part = f"｜地点:{e.location}" if e.location else ""
                lines.append(f"  {idx}. [{e.date} {t_part}] {e.title}｜{rem_tag}{loc_part}｜ID:{e.id}")

        lines.append("")
        lines.append("📝 未完成备忘录：")
        if not memos:
            lines.append("  （暂无未完成备忘）")
        else:
            for idx, m in enumerate(memos, start=1):
                lines.append(f"  {idx}. {m.content}｜ID:{m.id}")

        daily_tasks = self.list_daily_tasks()
        lines.append("")
        lines.append("🔁 周期任务与习惯打卡：")
        if not daily_tasks:
            lines.append("  （暂无周期任务）")
        else:
            for idx, dt_item in enumerate(daily_tasks, start=1):
                t_str = dt_item["time"] or "弹性"
                mode_tag = f"🔔必达(提前{dt_item['advance_min']}分)" if (dt_item["remind"] and dt_item["time"]) else "🌿弹性关心"
                done_tag = "✅今日已完成" if dt_item["done_today"] else "⬜今日未完"
                rep_tag = dt_item.get("repeat_label", "每天")
                sched_tag = "" if dt_item.get("scheduled_today", True) else "｜今日休息"
                desc_txt = f"｜要求:{dt_item['description'][:60]}" if dt_item.get("description") else ""
                lines.append(
                    f"  {idx}. [{t_str}·{rep_tag}] {dt_item['title']}｜{done_tag}｜连续{dt_item['streak']}天｜{mode_tag}{sched_tag}{desc_txt}｜ID:{dt_item['id']}"
                )

        return "\n".join(lines)

    # ------------------ 课程 CRUD 与独立提醒开关 ------------------

    @staticmethod
    def _is_subsequence(needle: str, haystack: str) -> bool:
        it = iter(haystack)
        return all(ch in it for ch in needle)

    def _find_courses(self, target: str, profile_id: Optional[str] = None) -> List[Course]:
        pid = self.storage.resolve_profile_id(profile_id)
        courses = self.storage.load_courses(profile_id=pid)
        key = str(target or "").strip()
        if not key:
            return []
        exact_id = [c for c in courses if c.id == key]
        if exact_id:
            return exact_id
        norm_key = self._normalize_name_key(key)
        if not norm_key:
            return []
        exact_name = [c for c in courses if self._normalize_name_key(c.name) == norm_key]
        if exact_name:
            return exact_name
        substr_matched = [
            c
            for c in courses
            if (cn := self._normalize_name_key(c.name)) and (norm_key in cn or cn in norm_key)
        ]
        if substr_matched:
            return substr_matched
        # 支持课程简称子序列匹配（如 "高数" -> "高等数学"、"计网" -> "计算机网络"）
        if len(norm_key) >= 2:
            return [c for c in courses if self._is_subsequence(norm_key, self._normalize_name_key(c.name))]
        return []

    def add_course(
        self,
        name: str,
        day_of_week: Any = 1,
        start_period: Optional[int] = None,
        end_period: Optional[int] = None,
        start_time: str = "",
        end_time: str = "",
        weeks: Any = None,
        location: str = "",
        teacher: str = "",
        remind: bool = True,
        advance_min: int = 30,
        profile_id: Optional[str] = None,
    ) -> Course:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("课程名称不能为空")
        pid = self.storage.resolve_profile_id(profile_id)
        config = self.storage.load_config(profile_id=pid)
        wd = self.parse_weekday(day_of_week)

        norm_start_t = _normalize_hhmm(start_time) if start_time else ""
        norm_end_t = _normalize_hhmm(end_time) if end_time else ""
        if start_period is None:
            if norm_start_t:
                s_min = _time_to_minutes(norm_start_t) or 8 * 60
                e_min = _time_to_minutes(norm_end_t) or (s_min + 90)
                start_period, end_period = _match_periods(s_min, e_min, config.period_times)
            else:
                start_period, end_period = 1, 2
        else:
            start_period = _coerce_int(start_period, 1, minimum=1)
            end_period = _coerce_int(end_period, start_period, minimum=start_period)

        weeks_list = _parse_weeks_expr(weeks, total_weeks=config.total_weeks)
        def_adv = self.storage.get_runtime_settings().get("default_course_advance_min", 30)
        eff_adv = min(180, _coerce_int(advance_min, def_adv, minimum=0)) if advance_min is not None else def_adv
        course_payload = {
            "id": f"course_{uuid.uuid4().hex[:8]}",
            "name": clean_name,
            "teacher": str(teacher or "").strip(),
            "location": str(location or "").strip(),
            "day_of_week": wd,
            "start_period": start_period,
            "end_period": end_period,
            "start_time": norm_start_t,
            "end_time": norm_end_t,
            "weeks": weeks_list,
            "remind": _coerce_bool(remind, True),
            "advance_min": eff_adv,
            "custom_advance": (eff_adv != def_adv) if advance_min is not None else False,
        }
        return self.storage.upsert_course(course_payload, profile_id=pid)

    def delete_course(self, target: str, profile_id: Optional[str] = None) -> List[Course]:
        pid = self.storage.resolve_profile_id(profile_id)
        matched = self._find_courses(target, profile_id=pid)
        if not matched:
            return []
        self.storage.delete_courses_by_ids([c.id for c in matched], profile_id=pid)
        return matched

    def toggle_course_remind(
        self,
        target_name: str,
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        reset_advance: bool = False,
        profile_id: Optional[str] = None,
    ) -> List[Course]:
        """按课程 ID 或名称模糊匹配，切换单门课的提醒开关、自定义提前分钟或重置跟随全局默认。"""
        pid = self.storage.resolve_profile_id(profile_id)
        courses = self.storage.load_courses(profile_id=pid)
        matched = self._find_courses(target_name, profile_id=pid)
        if not matched:
            raise ValueError(f"未在课表中找到匹配 '{target_name}' 的课程")

        def_adv = self.storage.get_runtime_settings().get("default_course_advance_min", 30)
        matched_ids = {c.id for c in matched}
        updated_list: List[Course] = []
        for c in courses:
            if c.id in matched_ids:
                if enable_remind is not None:
                    c.remind = _coerce_bool(enable_remind, c.remind)
                elif advance_min is None and not reset_advance:
                    c.remind = not c.remind
                if reset_advance:
                    c.custom_advance = False
                    c.advance_min = def_adv
                elif advance_min is not None:
                    c.advance_min = min(180, _coerce_int(advance_min, def_adv, minimum=0))
                    c.custom_advance = True
                updated_list.append(c)
        self.storage.save_courses(courses, profile_id=pid)
        today_str = date.today().strftime("%Y-%m-%d")
        clr_rem = (enable_remind is not None) or (advance_min is None and not reset_advance)
        clr_adv = bool(reset_advance or (advance_min is not None))
        for c in updated_list:
            self.storage.clear_day_item_override_fields(
                date_str=today_str,
                item_id=c.id,
                clear_remind=clr_rem,
                clear_advance=clr_adv,
            )
        return updated_list

    def toggle_day_course_remind(
        self,
        date_str: str,
        course_id: str,
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """仅针对指定日期临时开关/修改某节课的提醒设置（总开关关闭时单开会自动标记仅今日穿透，不改写 courses.json）。"""
        target_d = self.resolve_date_str(date_str)
        target_d_str = target_d.strftime("%Y-%m-%d")
        pid = self.storage.resolve_profile_id(profile_id)
        courses = self.storage.load_courses(profile_id=pid)
        key_id = str(course_id).strip()
        matched: Any = next((c for c in courses if c.id == key_id), None)
        if matched is None:
            matched = next(
                (e for e in self.storage.load_events(profile_id=pid) if e.type == "makeup_course" and e.id == key_id),
                None,
            )
        if matched is None:
            raise ValueError(f"未找到课程 ID '{course_id}'")

        course_mod_on = bool(self.storage.get_runtime_settings().get("enable_course_reminders", True))
        new_adv = min(180, _coerce_int(advance_min, 30, minimum=0)) if advance_min is not None else None
        if enable_remind is not None:
            want_remind = _coerce_bool(enable_remind, True)
            if not course_mod_on:
                if want_remind:
                    return self.storage.set_day_course_override(
                        date_str=target_d_str,
                        course_id=matched.id,
                        remind=True,
                        advance_min=new_adv,
                        bypass_module=True,
                    )
                return self.storage.set_day_course_override(
                    date_str=target_d_str,
                    course_id=matched.id,
                    advance_min=new_adv,
                    clear_remind=True,
                )
            return self.storage.set_day_course_override(
                date_str=target_d_str,
                course_id=matched.id,
                remind=want_remind,
                advance_min=new_adv,
                bypass_module=False,
            )
        return self.storage.set_day_course_override(
            date_str=target_d_str,
            course_id=matched.id,
            advance_min=new_adv,
        )

    def clear_day_course_override(self, date_str: str, course_id: str) -> bool:
        """撤回指定日期某节课或日程的全部今日临时覆盖，使其恢复跟随课表/日程及全局默认。"""
        target_d = self.resolve_date_str(date_str)
        target_d_str = target_d.strftime("%Y-%m-%d")
        return self.storage.clear_day_course_override(target_d_str, str(course_id or "").strip())

    def _match_day_course_item(
        self,
        courses: List[Dict[str, Any]],
        course_id: str = "",
        title: str = "",
        priority_status: str = "",
        require_early_ended: bool = False,
    ) -> Optional[Dict[str, Any]]:
        cid = str(course_id or "").strip()
        if cid:
            return next((c for c in courses if str(c.get("id") or "") == cid), None)

        pool = [c for c in courses if not require_early_ended or c.get("early_ended")]
        if not pool:
            return None

        clean_title = str(title or "").strip().lower()
        if not clean_title:
            if require_early_ended:
                return pool[-1]
            if priority_status:
                return next((c for c in pool if c.get("status") == priority_status), None)
            return pool[0]

        def _score_key(c: Dict[str, Any]) -> Tuple[int, str]:
            in_prio = 0 if (priority_status and c.get("status") == priority_status) else 1
            return (in_prio, str(c.get("start_time") or ""))

        exact = [c for c in pool if str(c.get("title") or "").strip().lower() == clean_title]
        if exact:
            return sorted(exact, key=_score_key)[0]
        substr = [
            c
            for c in pool
            if clean_title in str(c.get("title") or "").strip().lower()
            or str(c.get("title") or "").strip().lower() in clean_title
        ]
        if substr:
            return sorted(substr, key=_score_key)[0]
        if len(clean_title) >= 2:
            subseq = [c for c in pool if self._is_subsequence(clean_title, str(c.get("title") or "").strip().lower())]
            if subseq:
                return sorted(subseq, key=_score_key)[0]
        return None

    def end_course_early(
        self,
        course_id: str = "",
        title: str = "",
        date_str: str = "today",
        ended_at: str = "",
        now_dt: Optional[datetime] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """仅针对指定日期标记某节课提前下课（支持固定课程与调入补课，不改动固定课表）。"""
        cur_dt = now_dt or datetime.now()
        target_d = self.resolve_date_str(date_str, base_date=cur_dt.date())
        target_d_str = target_d.strftime("%Y-%m-%d")
        ov = self.get_day_overview(date_str=target_d_str, base_dt=cur_dt, profile_id=profile_id)
        courses = ov.get("courses", [])

        has_identifier = bool(str(course_id or "").strip() or str(title or "").strip())
        matched = self._match_day_course_item(
            courses,
            course_id=course_id,
            title=title,
            priority_status="ongoing",
            require_early_ended=False,
        )
        if matched is None:
            if not has_identifier:
                raise ValueError("当前没有正在进行的课程，请指定要提前结束的课程名称")
            raise ValueError(f"在 {target_d_str} 未找到课程 '{title or course_id}'")

        raw_end = str(ended_at or "").strip()
        if raw_end:
            eff_end = _normalize_hhmm(raw_end)
            if not eff_end:
                raise ValueError(f"无效的结束时间 '{ended_at}'，请使用 HH:MM 格式")
        else:
            eff_end = cur_dt.strftime("%H:%M")

        self.storage.set_day_course_override(
            date_str=target_d_str,
            course_id=matched["id"],
            ended_at=eff_end,
        )
        return {
            "course_id": matched["id"],
            "title": matched["title"],
            "date": target_d_str,
            "ended_at": eff_end,
            "message": f"已标记 {target_d_str}《{matched['title']}》于 {eff_end} 提前下课（仅今日生效，不影响课表）",
        }

    def undo_end_course_early(
        self,
        course_id: str = "",
        title: str = "",
        date_str: str = "today",
        now_dt: Optional[datetime] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """撤销指定日期某节课的提前下课标记，恢复按课表时间判定（保留同日其他提醒覆盖）。"""
        cur_dt = now_dt or datetime.now()
        target_d = self.resolve_date_str(date_str, base_date=cur_dt.date())
        target_d_str = target_d.strftime("%Y-%m-%d")
        ov = self.get_day_overview(date_str=target_d_str, base_dt=cur_dt, profile_id=profile_id)
        courses = ov.get("courses", [])

        matched = self._match_day_course_item(
            courses,
            course_id=course_id,
            title=title,
            require_early_ended=not bool(str(course_id or "").strip()),
        )
        if matched is None:
            raise ValueError(f"在 {target_d_str} 未找到已提前下课的课程 '{title or course_id}'")

        self.storage.set_day_course_override(
            date_str=target_d_str,
            course_id=matched["id"],
            clear_ended_at=True,
        )
        return {
            "course_id": matched["id"],
            "title": matched["title"],
            "date": target_d_str,
            "message": f"已撤销 {target_d_str}《{matched['title']}》的提前下课标记",
        }

    def set_day_course_meta(
        self,
        date_str: str,
        course_id: str,
        location: Optional[str] = None,
        note: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """仅针对指定日期临时修改某节课的教室或今日备注（不改动固定课表本体）。"""
        target_d = self.resolve_date_str(date_str)
        target_d_str = target_d.strftime("%Y-%m-%d")
        pid = self.storage.resolve_profile_id(profile_id)
        key_id = str(course_id or "").strip()
        courses = self.storage.load_courses(profile_id=pid)
        matched: Any = next((c for c in courses if c.id == key_id), None)
        if matched is None:
            matched = next(
                (e for e in self.storage.load_events(profile_id=pid) if e.type == "makeup_course" and e.id == key_id),
                None,
            )
        if matched is None:
            raise ValueError(f"未找到课程 ID '{course_id}'")
        loc_val = str(location).strip() if location is not None else None
        note_val = str(note).strip() if note is not None else None
        return self.storage.set_day_course_override(
            date_str=target_d_str,
            course_id=matched.id,
            location=loc_val,
            clear_location=(location is not None and not loc_val),
            note=note_val,
            clear_note=(note is not None and not note_val),
        )

    def toggle_day_schedule_remind(
        self,
        date_str: str,
        event_id: str,
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        time_str: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """仅针对指定日期临时开关/修改某条单次日程的提醒与今日时间（支持在日程总开关关闭时单独开启仅今日必响）。"""
        target_d = self.resolve_date_str(date_str)
        target_d_str = target_d.strftime("%Y-%m-%d")
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        matched = next((e for e in events if e.id == str(event_id).strip()), None)
        if matched is None:
            raise ValueError(f"未找到日程 ID '{event_id}'")

        sched_mod_on = bool(self.storage.get_runtime_settings().get("enable_schedule_reminders", True))
        new_adv = min(180, _coerce_int(advance_min, 30, minimum=0)) if advance_min is not None else None
        norm_time: Optional[str] = None
        if time_str is not None:
            norm_time = _normalize_hhmm(time_str) if str(time_str).strip() else ""
        if enable_remind is not None:
            want_remind = _coerce_bool(enable_remind, True)
            if not sched_mod_on:
                if want_remind:
                    return self.storage.set_day_course_override(
                        date_str=target_d_str,
                        course_id=matched.id,
                        remind=True,
                        advance_min=new_adv,
                        bypass_module=True,
                        time_str=norm_time,
                    )
                return self.storage.set_day_course_override(
                    date_str=target_d_str,
                    course_id=matched.id,
                    advance_min=new_adv,
                    clear_remind=True,
                    time_str=norm_time,
                )
            return self.storage.set_day_course_override(
                date_str=target_d_str,
                course_id=matched.id,
                remind=want_remind,
                advance_min=new_adv,
                bypass_module=False,
                time_str=norm_time,
            )
        return self.storage.set_day_course_override(
            date_str=target_d_str,
            course_id=matched.id,
            advance_min=new_adv,
            time_str=norm_time,
        )

    def toggle_day_daily_task_remind(
        self,
        date_str: str,
        task_id: str,
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        time_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """仅针对指定日期临时修改周期任务的今日时间/提前分钟/提醒开关（不影响任务模板）。"""
        target_d = self.resolve_date_str(date_str)
        target_d_str = target_d.strftime("%Y-%m-%d")
        tasks = self.storage.load_daily_tasks()
        matched = next((t for t in tasks if t.id == str(task_id).strip()), None)
        if matched is None:
            raise ValueError(f"未找到周期任务 ID '{task_id}'")

        daily_mod_on = bool(self.storage.get_runtime_settings().get("enable_daily_task_reminders", True))
        new_adv = min(180, _coerce_int(advance_min, 15, minimum=0)) if advance_min is not None else None
        norm_time: Optional[str] = None
        if time_str is not None:
            norm_time = _normalize_hhmm(time_str) if str(time_str).strip() else ""
        if enable_remind is not None:
            want_remind = _coerce_bool(enable_remind, False)
            if not daily_mod_on:
                if want_remind:
                    return self.storage.set_day_course_override(
                        date_str=target_d_str,
                        course_id=matched.id,
                        remind=True,
                        advance_min=new_adv,
                        bypass_module=True,
                        time_str=norm_time,
                    )
                return self.storage.set_day_course_override(
                    date_str=target_d_str,
                    course_id=matched.id,
                    advance_min=new_adv,
                    clear_remind=True,
                    time_str=norm_time,
                )
            return self.storage.set_day_course_override(
                date_str=target_d_str,
                course_id=matched.id,
                remind=want_remind,
                advance_min=new_adv,
                bypass_module=False,
                time_str=norm_time,
            )
        return self.storage.set_day_course_override(
            date_str=target_d_str,
            course_id=matched.id,
            advance_min=new_adv,
            time_str=norm_time,
        )

    def batch_update_courses_remind(
        self,
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        reset_advance: bool = False,
        clear_day_advance_overrides: bool = True,
        profile_id: Optional[str] = None,
    ) -> int:
        """批量修改当前课表全部课程的提醒开关、提前分钟或全部重置跟随全局默认。"""
        pid = self.storage.resolve_profile_id(profile_id)
        courses = self.storage.load_courses(profile_id=pid)
        def_adv = self.storage.get_runtime_settings().get("default_course_advance_min", 30)
        for c in courses:
            if enable_remind is not None:
                c.remind = _coerce_bool(enable_remind, c.remind)
            if reset_advance:
                c.custom_advance = False
                c.advance_min = def_adv
            elif advance_min is not None:
                c.advance_min = min(180, _coerce_int(advance_min, def_adv, minimum=0))
                c.custom_advance = True
        self.storage.save_courses(courses, profile_id=pid)
        if reset_advance and clear_day_advance_overrides:
            today_str = self.resolve_date_str("today").strftime("%Y-%m-%d")
            self.storage.clear_day_course_advance_overrides(from_date_str=today_str)
        return len(courses)

    # ------------------ 单次日程与停课管理 ------------------

    def add_schedule(
        self,
        title: str,
        date_str: str = "today",
        start_time: str = "",
        end_time: str = "",
        location: str = "",
        note: str = "",
        remind: bool = True,
        advance_min: Optional[int] = None,
        is_important: bool = False,
        remind_days_before: int = 0,
        profile_id: Optional[str] = None,
    ) -> ScheduleEvent:
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("日程标题不能为空")
        pid = self.storage.resolve_profile_id(profile_id)
        target_date = self.resolve_date_str(date_str, prefer_future=True)
        def_adv = self.storage.get_runtime_settings().get("default_schedule_advance_min", 30)
        eff_adv = min(180, _coerce_int(advance_min, def_adv, minimum=0)) if advance_min is not None else def_adv
        evt = ScheduleEvent(
            date=target_date.strftime("%Y-%m-%d"),
            type="custom_event",
            target_course_id=None,
            title=clean_title,
            start_time=_normalize_hhmm(start_time) if start_time else "",
            end_time=_normalize_hhmm(end_time) if end_time else "",
            location=str(location or "").strip(),
            note=str(note or "").strip(),
            remind=_coerce_bool(remind, True),
            advance_min=eff_adv,
            done=False,
            is_important=_coerce_bool(is_important, False),
            remind_days_before=min(30, _coerce_int(remind_days_before, 0, minimum=0)),
            custom_advance=(eff_adv != def_adv) if advance_min is not None else False,
        )
        return self.storage.upsert_event(evt.to_dict(), profile_id=pid)

    @staticmethod
    def _find_schedule(target: str, events: List[ScheduleEvent]) -> Optional[ScheduleEvent]:
        key = str(target or "").strip()
        if not key:
            return None
        exact = next((e for e in events if e.id == key), None)
        if exact is not None:
            return exact
        lowered = key.lower()
        return next(
            (e for e in events if lowered in e.title.lower() or e.title.lower() in lowered),
            None,
        )

    def update_schedule(
        self,
        target: str,
        date_str: Optional[str] = None,
        title: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        location: Optional[str] = None,
        note: Optional[str] = None,
        remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        done: Optional[bool] = None,
        is_important: Optional[bool] = None,
        remind_days_before: Optional[int] = None,
        reset_advance: bool = False,
        profile_id: Optional[str] = None,
    ) -> ScheduleEvent:
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        key = str(target or "").strip()
        if not key:
            raise ValueError("请指定要更新的日程 ID 或标题")

        matched = self._find_schedule(key, events)
        if matched is None:
            raise ValueError(f"未找到匹配 '{target}' 的日程")

        old_date = matched.date
        rescheduled = bool(date_str) or (start_time is not None) or (end_time is not None)
        def_adv = self.storage.get_runtime_settings().get("default_schedule_advance_min", 30)
        if date_str:
            matched.date = self.resolve_date_str(date_str, prefer_future=True).strftime("%Y-%m-%d")
        if title is not None and str(title).strip():
            matched.title = str(title).strip()
        if start_time is not None:
            matched.start_time = _normalize_hhmm(start_time) if start_time else ""
        if end_time is not None:
            matched.end_time = _normalize_hhmm(end_time) if end_time else ""
        if location is not None:
            matched.location = str(location).strip()
        if note is not None:
            matched.note = str(note).strip()
        if remind is not None:
            matched.remind = _coerce_bool(remind, matched.remind)
        if is_important is not None:
            matched.is_important = _coerce_bool(is_important, matched.is_important)
        if remind_days_before is not None:
            matched.remind_days_before = min(30, _coerce_int(remind_days_before, 0, minimum=0))
        if reset_advance:
            matched.custom_advance = False
            matched.advance_min = def_adv
        elif advance_min is not None:
            matched.advance_min = min(180, _coerce_int(advance_min, def_adv, minimum=0))
            matched.custom_advance = True
        if done is not None:
            new_done = _coerce_bool(done, matched.done)
            matched.done = new_done
            matched.reopened = not new_done
            matched.completed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if new_done else ""
        elif rescheduled and not self._is_schedule_ended(matched):
            matched.done = False
            matched.reopened = False
            matched.completed_at = ""

        self.storage.save_events(events, profile_id=pid)
        # 单次日程本身只生效一天：同步清掉该日程冲突的今日临时覆盖，防止“日程页关了、今日页还开着”
        if old_date and old_date != matched.date:
            self.storage.clear_day_course_override(old_date, matched.id)
        if matched.date:
            self.storage.clear_day_item_override_fields(
                date_str=matched.date,
                item_id=matched.id,
                clear_remind=(remind is not None),
                clear_advance=(reset_advance or advance_min is not None),
                clear_time=(start_time is not None),
            )
        return matched

    def batch_reset_schedules_advance(self, profile_id: Optional[str] = None) -> int:
        """把当前课表下全部单次日程重置回跟随全局默认提前分钟。"""
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        def_adv = self.storage.get_runtime_settings().get("default_schedule_advance_min", 30)
        cnt = 0
        for e in events:
            if e.type == "custom_event":
                e.custom_advance = False
                e.advance_min = def_adv
                cnt += 1
        self.storage.save_events(events, profile_id=pid)
        return cnt

    def delete_schedule(
        self,
        target: str,
        date_str: Optional[str] = None,
        profile_id: Optional[str] = None,
        move_to_trash: bool = True,
    ) -> List[ScheduleEvent]:
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        key = str(target or "").strip()
        if not key:
            raise ValueError("请指定要删除的日程 ID 或标题")

        target_date_str = self.resolve_date_str(date_str).strftime("%Y-%m-%d") if date_str else ""
        remaining: List[ScheduleEvent] = []
        removed: List[ScheduleEvent] = []
        for e in events:
            if e.id == key:
                removed.append(e)
                continue
            date_ok = (not target_date_str) or (e.date == target_date_str)
            if date_ok and (key.lower() in e.title.lower() or e.title.lower() in key.lower()):
                removed.append(e)
            else:
                remaining.append(e)

        if removed:
            # 若删到真实调课组（含 makeup_course 或 target_date）中的任意一端，自动连带清理同组全部停课/补课记录；放假整天批次不级联误删其他课
            group_ids = {
                e.reschedule_group_id
                for e in removed
                if getattr(e, "reschedule_group_id", "")
                and (
                    e.type == "makeup_course"
                    or bool(getattr(e, "target_date", ""))
                    or not str(e.reschedule_group_id).startswith("hol_")
                )
            }
            if group_ids:
                removed_ids = {e.id for e in removed}
                extra_group_evts = [
                    e for e in remaining if getattr(e, "reschedule_group_id", "") in group_ids and e.id not in removed_ids
                ]
                if extra_group_evts:
                    removed.extend(extra_group_evts)
                    extra_ids = {e.id for e in extra_group_evts}
                    remaining = [e for e in remaining if e.id not in extra_ids]

            if move_to_trash:
                grouped: Dict[str, List[ScheduleEvent]] = {}
                singles: List[ScheduleEvent] = []
                for e in removed:
                    gid = getattr(e, "reschedule_group_id", "")
                    if gid:
                        grouped.setdefault(gid, []).append(e)
                    else:
                        singles.append(e)
                for gid, grp_evts in grouped.items():
                    titles = list(dict.fromkeys(ev.title for ev in grp_evts if ev.title))
                    title_sum = "、".join(titles[:3]) + (f" 等{len(titles)}门" if len(titles) > 3 else "")
                    dates = sorted({ev.date for ev in grp_evts if ev.date})
                    self.storage.add_trash_item(
                        kind="reschedule_group",
                        title=f"调课记录：{title_sum or gid}",
                        summary=" ↔ ".join(dates) if dates else gid,
                        payload={"group_id": gid, "events": [ev.to_dict() for ev in grp_evts]},
                        profile_id=pid,
                    )
                for e in singles:
                    t_str = f" {e.start_time}" if e.start_time else ""
                    kind = e.type if e.type in ("cancel_course", "makeup_course") else "schedule"
                    self.storage.add_trash_item(
                        kind=kind,
                        title=e.title,
                        summary=f"{e.date}{t_str}".strip(),
                        payload=e.to_dict(),
                        profile_id=pid,
                    )
            self.storage.save_events(remaining, profile_id=pid)
        return removed

    @staticmethod
    def _is_schedule_ended(event: ScheduleEvent, now: Optional[datetime] = None) -> bool:
        """判断单次日程当前是否已过结束时间（全天日程在次日之后才算结束）。"""
        if event.type != "custom_event" or not event.date:
            return False
        cur_dt = now or datetime.now()
        today_str = cur_dt.strftime("%Y-%m-%d")
        if event.date < today_str:
            return True
        if event.date > today_str:
            return False
        s_min = _time_to_minutes(event.start_time)
        if s_min is None or event.start_time == "00:00":
            return False
        e_min = _time_to_minutes(event.end_time)
        end_min = e_min if (e_min is not None and e_min > s_min) else (s_min + 60)
        cur_min = cur_dt.hour * 60 + cur_dt.minute
        return cur_min >= end_min

    def auto_complete_ended_schedules(
        self, now: Optional[datetime] = None, profile_id: Optional[str] = None
    ) -> int:
        """自动将已过结束时间的单次日程标为 done=True（用户手动点过「恢复待办」则跳过不被反覆盖）。"""
        cur_dt = now or datetime.now()
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        changed = 0
        for e in events:
            if e.type != "custom_event" or e.done or e.reopened:
                continue
            if self._is_schedule_ended(e, now=cur_dt):
                e.done = True
                changed += 1
        if changed > 0:
            self.storage.save_events(events, profile_id=pid)
        return changed

    def archive_completed_schedules_to_trash(
        self, profile_id: Optional[str] = None, today_date: Optional[date] = None
    ) -> int:
        """将已完成的单次日程及历史（昨天及更早）停课记录移入回收站，绝不误删今天或未来的停课标记。"""
        pid = self.storage.resolve_profile_id(profile_id)
        if today_date is None:
            self.auto_complete_ended_schedules(profile_id=pid)
        today_str = (today_date or date.today()).strftime("%Y-%m-%d")
        events = self.storage.load_events(profile_id=pid)
        remaining: List[ScheduleEvent] = []
        archived: List[ScheduleEvent] = []
        for e in events:
            if e.type == "custom_event" and e.done:
                archived.append(e)
            elif e.type in ("cancel_course", "makeup_course") and e.date and e.date < today_str:
                archived.append(e)
            else:
                remaining.append(e)
        if archived:
            for e in archived:
                t_str = f" {e.start_time}" if e.start_time else ""
                kind = e.type if e.type in ("cancel_course", "makeup_course") else "schedule"
                self.storage.add_trash_item(
                    kind=kind,
                    title=e.title,
                    summary=f"{e.date}{t_str}".strip(),
                    payload=e.to_dict(),
                    profile_id=pid,
                )
            self.storage.save_events(remaining, profile_id=pid)
        return len(archived)

    def cancel_course(
        self,
        title: str = "",
        date_str: str = "today",
        note: str = "临时停课",
        profile_id: Optional[str] = None,
        course_id: str = "",
        to_date: str = "",
    ) -> Tuple[bool, str]:
        clean_title = str(title or "").strip()
        clean_cid = str(course_id or "").strip()
        if (
            not clean_title
            or clean_title.lower()
            in (
                "all",
                "*",
                "全天",
                "全部",
                "放假",
                "整天",
                "所有",
                "所有课",
                "所有课程",
                "全部课程",
                "全天课程",
                "整天课程",
            )
        ) and not clean_cid:
            res = self.cancel_day_courses(
                from_date=date_str or "today",
                to_date=to_date,
                note=(note or "放假停课").strip(),
                profile_id=profile_id,
            )
            return res.get("cancelled_count", 0) > 0, res["message"]

        pid = self.storage.resolve_profile_id(profile_id)
        target_date = self.resolve_date_str(date_str, prefer_future=True)
        target_date_str = target_date.strftime("%Y-%m-%d")
        config = self.storage.load_config(profile_id=pid)
        courses = self.storage.load_courses(profile_id=pid)
        events = self.storage.load_events(profile_id=pid)
        week_num = self.calculate_teaching_week(target_date, config)
        day_of_week = target_date.weekday() + 1

        matched_course: Any = None
        is_makeup = False
        if clean_cid:
            matched_course = next((c for c in courses if c.id == clean_cid), None)
            if matched_course is None:
                matched_mk = next(
                    (e for e in events if e.type == "makeup_course" and e.id == clean_cid and e.date == target_date_str),
                    None,
                )
                if matched_mk is not None:
                    matched_course = matched_mk
                    is_makeup = True
        if matched_course is None:
            day_courses = [c for c in courses if c.day_of_week == day_of_week and week_num in c.weeks]
            if not day_courses:
                day_courses = [c for c in courses if c.day_of_week == day_of_week]

            norm_clean = self._normalize_name_key(clean_title)
            for pool in (day_courses, courses):
                if matched_course is not None:
                    break
                matched_course = next(
                    (c for c in pool if self._normalize_name_key(c.name) == norm_clean),
                    None,
                )
                if matched_course is None:
                    matched_course = next(
                        (
                            c
                            for c in pool
                            if (cn := self._normalize_name_key(c.name)) and (norm_clean in cn or cn in norm_clean)
                        ),
                        None,
                    )
                if matched_course is None and len(norm_clean) >= 2:
                    matched_course = next(
                        (c for c in pool if self._is_subsequence(norm_clean, self._normalize_name_key(c.name))),
                        None,
                    )

        target_course_id = matched_course.id if matched_course else None
        course_display = (
            matched_course.title if is_makeup else matched_course.name
        ) if matched_course else clean_title
        eff_note = (note or "临时停课").strip()
        status_label = self._classify_cancel_status(eff_note)
        norm_disp = self._normalize_name_key(course_display)

        for ex in events:
            if (
                ex.date == target_date_str
                and ex.type == "cancel_course"
                and (
                    (target_course_id and ex.target_course_id == target_course_id)
                    or self._normalize_name_key(ex.title) == norm_disp
                )
            ):
                old_note = str(ex.note or "").strip()
                if eff_note and eff_note != old_note:
                    ex.note = eff_note
                    if target_course_id and not ex.target_course_id:
                        ex.target_course_id = target_course_id
                    self.storage.save_events(events, profile_id=pid)
                    return (
                        True,
                        f"已将 {target_date_str}《{course_display}》更新为「{status_label}」（备注：{eff_note}，不影响固定课表）。",
                    )
                return False, f"{target_date_str} 的《{course_display}》已标记「{self._classify_cancel_status(old_note, ex.target_date)}」，无需重复标记。"

        evt = ScheduleEvent(
            date=target_date_str,
            type="cancel_course",
            target_course_id=target_course_id,
            title=course_display,
            location=matched_course.location if matched_course else "",
            note=eff_note,
            remind=False,
        )
        self.storage.upsert_event(evt.to_dict(), profile_id=pid)
        return True, f"已成功在 {target_date_str} 标记《{course_display}》为「{status_label}」（备注：{eff_note}，不影响固定课表）。"

    def cancel_day_courses(
        self,
        from_date: str,
        to_date: str = "",
        note: str = "放假停课",
        dry_run: bool = False,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """一键停课整天或连续假期区间内的全部课程（仅生成停课标记，绝不修改固定课表）。"""
        d_start = self.resolve_date_str(from_date, prefer_future=True)
        d_end = self.resolve_date_str(to_date, prefer_future=True) if str(to_date or "").strip() else d_start
        if d_end < d_start:
            raise ValueError("结束日期不能早于开始日期")
        days_count = (d_end - d_start).days + 1
        if days_count > 31:
            raise ValueError("单次批量放假停课最多支持连续 31 天")

        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        clean_note = (note or "放假停课").strip()

        existing_keys = set()
        for ex in events:
            if ex.type == "cancel_course" and ex.date:
                existing_keys.add((ex.date, str(ex.target_course_id or ""), ex.title.strip().lower()))

        to_create: List[ScheduleEvent] = []
        affected: List[Dict[str, Any]] = []
        group_id = f"hol_{_short_uuid()}"

        for offset in range(days_count):
            cur_d = d_start + timedelta(days=offset)
            cur_d_str = cur_d.strftime("%Y-%m-%d")
            _, _, active_items, _ = self.get_day_schedule_items(cur_d, profile_id=pid)
            day_courses = [item for item in active_items if item.get("kind") == "course"]
            for item in day_courses:
                cid = str(item.get("id") or "")
                cname = str(item.get("title") or "").strip()
                if (cur_d_str, cid, cname.lower()) in existing_keys or (cur_d_str, "", cname.lower()) in existing_keys:
                    continue
                affected.append(
                    {
                        "date": cur_d_str,
                        "course_id": cid,
                        "title": cname,
                        "start_time": item.get("start_time", ""),
                        "end_time": item.get("end_time", ""),
                        "location": item.get("location", ""),
                    }
                )
                to_create.append(
                    ScheduleEvent(
                        date=cur_d_str,
                        type="cancel_course",
                        target_course_id=cid or None,
                        title=cname,
                        start_time=str(item.get("start_time") or ""),
                        end_time=str(item.get("end_time") or ""),
                        location=str(item.get("location") or ""),
                        note=clean_note,
                        remind=False,
                        reschedule_group_id=group_id,
                    )
                )
                existing_keys.add((cur_d_str, cid, cname.lower()))

        from_str = d_start.strftime("%Y-%m-%d")
        to_str = d_end.strftime("%Y-%m-%d")
        span_txt = from_str if from_str == to_str else f"{from_str} ~ {to_str}"

        if dry_run:
            if not affected:
                summary = f"{span_txt} 期间暂无需要停课的课程（可能当天无课或已停课）。"
            else:
                preview_names = "、".join(f"{a['date'][5:]}《{a['title']}》" for a in affected[:5])
                more = f" 等共 {len(affected)} 节课" if len(affected) > 5 else f"（共 {len(affected)} 节课）"
                summary = f"将把 {span_txt} 的 {preview_names}{more} 标为「{clean_note}」。"
            return {
                "from_date": from_str,
                "to_date": to_str,
                "days_count": days_count,
                "course_count": len(affected),
                "affected": affected,
                "summary": summary,
            }

        if to_create:
            events.extend(to_create)
            self.storage.save_events(events, profile_id=pid)

        dates = sorted({e.date for e in to_create})
        msg = (
            f"已为 {span_txt} 标记 {len(to_create)} 节课为「{clean_note}」，不影响固定课表。"
            if to_create
            else f"{span_txt} 当天没有需要停课的课程（无课或已标记停课）。"
        )
        return {
            "group_id": group_id if to_create else "",
            "from_date": from_str,
            "to_date": to_str,
            "cancelled_count": len(to_create),
            "dates": dates,
            "message": msg,
        }

    def restore_cancelled_course(
        self,
        event_id: str,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """恢复单节停课/请假记录；若其属于真实调课对（存在配套补课），则一并撤销整组调课。"""
        key = str(event_id or "").strip()
        if not key:
            raise ValueError("缺少停课记录 event_id")
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        matched = next((e for e in events if e.id == key and e.type == "cancel_course"), None)
        if matched is None:
            raise ValueError(f"未找到停课记录 '{event_id}'")

        gid = getattr(matched, "reschedule_group_id", "")
        has_paired_makeup = bool(
            gid and any(e.id != matched.id and e.type == "makeup_course" and e.reschedule_group_id == gid for e in events)
        )
        if has_paired_makeup:
            return self.undo_reschedule(target_id=gid, move_to_trash=True, profile_id=pid)

        t_str = f" {matched.start_time}" if matched.start_time else ""
        self.storage.add_trash_item(
            kind="cancel_course",
            title=matched.title,
            summary=f"{matched.date}{t_str}".strip(),
            payload=matched.to_dict(),
            profile_id=pid,
        )
        remaining = [e for e in events if e.id != matched.id]
        self.storage.save_events(remaining, profile_id=pid)
        return {
            "event_id": matched.id,
            "title": matched.title,
            "date": matched.date,
            "message": f"已恢复 {matched.date}《{matched.title}》正常上课。",
        }

    def restore_cancelled_course_flexible(
        self,
        target: str = "",
        date_str: str = "today",
        to_date: str = "",
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按课程ID、假期组ID、日期区间全天或课程名称灵活恢复停课/请假记录。"""
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        clean_target = str(target or "").strip()

        if clean_target:
            exact_id = next(
                (e for e in events if e.id == clean_target and e.type == "cancel_course"),
                None,
            )
            if exact_id is not None:
                return self.restore_cancelled_course(event_id=exact_id.id, profile_id=pid)

            group_cancels = [
                e for e in events
                if e.type == "cancel_course"
                and getattr(e, "reschedule_group_id", "") == clean_target
                and not any(
                    m.type == "makeup_course" and getattr(m, "reschedule_group_id", "") == clean_target
                    for m in events
                )
            ]
            if group_cancels:
                cancel_ids = {e.id for e in group_cancels}
                for e in group_cancels:
                    t_str = f" {e.start_time}" if e.start_time else ""
                    self.storage.add_trash_item(
                        kind="cancel_course",
                        title=e.title,
                        summary=f"{e.date}{t_str}".strip(),
                        payload=e.to_dict(),
                        profile_id=pid,
                    )
                self.storage.save_events([e for e in events if e.id not in cancel_ids], profile_id=pid)
                dates = sorted({e.date for e in group_cancels if e.date})
                span = f"{dates[0]}" if len(dates) == 1 else (f"{dates[0]} ~ {dates[-1]}" if dates else "")
                return {
                    "restored_count": len(group_cancels),
                    "dates": dates,
                    "message": f"已恢复 {span} 共 {len(group_cancels)} 节放假/停课课程正常上课。",
                }

        d_start = self.resolve_date_str(date_str or "today", prefer_future=True)
        d_end = self.resolve_date_str(to_date, prefer_future=True) if str(to_date or "").strip() else d_start
        if d_end < d_start:
            raise ValueError("结束日期不能早于开始日期")
        start_s = d_start.strftime("%Y-%m-%d")
        end_s = d_end.strftime("%Y-%m-%d")
        span_txt = start_s if start_s == end_s else f"{start_s} ~ {end_s}"

        in_range = [
            e for e in events
            if e.type == "cancel_course" and e.date and start_s <= e.date <= end_s
        ]

        all_day_tokens = (
            "all",
            "*",
            "全天",
            "全部",
            "放假",
            "整天",
            "所有",
            "所有课",
            "所有课程",
            "全部课程",
            "全天课程",
            "整天课程",
        )
        if not clean_target or clean_target.lower() in all_day_tokens:
            if not in_range:
                raise ValueError(f"{span_txt} 没有找到已停课/请假的课程记录。")
            makeup_gids = {
                getattr(e, "reschedule_group_id", "")
                for e in events
                if e.type == "makeup_course" and getattr(e, "reschedule_group_id", "")
            }
            pure_cancels = [
                e for e in in_range
                if not (getattr(e, "reschedule_group_id", "") in makeup_gids)
            ]
            if not pure_cancels:
                raise ValueError(
                    f"{span_txt} 的停课记录均属于已调走补课的调课对，请使用 undo_reschedule 撤销调课。"
                )
            cancel_ids = {e.id for e in pure_cancels}
            for e in pure_cancels:
                t_str = f" {e.start_time}" if e.start_time else ""
                self.storage.add_trash_item(
                    kind="cancel_course",
                    title=e.title,
                    summary=f"{e.date}{t_str}".strip(),
                    payload=e.to_dict(),
                    profile_id=pid,
                )
            self.storage.save_events([e for e in events if e.id not in cancel_ids], profile_id=pid)
            names = "、".join(f"《{e.title}》" for e in pure_cancels[:4])
            more = f" 等共 {len(pure_cancels)} 节课" if len(pure_cancels) > 4 else f"（共 {len(pure_cancels)} 节课）"
            skipped = len(in_range) - len(pure_cancels)
            skip_hint = f"（已保留 {skipped} 条调课记录未改动）" if skipped > 0 else ""
            return {
                "restored_count": len(pure_cancels),
                "dates": sorted({e.date for e in pure_cancels}),
                "message": f"已恢复 {span_txt} 的 {names}{more} 正常上课。{skip_hint}",
            }

        norm_target = self._normalize_name_key(clean_target)
        course_name_map = {c.id: c.name for c in self.storage.load_courses(profile_id=pid)}

        def _evt_keys(ev: ScheduleEvent) -> List[str]:
            keys = []
            tk = self._normalize_name_key(ev.title)
            if tk:
                keys.append(tk)
            cid = getattr(ev, "target_course_id", "") or ""
            if cid and cid in course_name_map:
                ck = self._normalize_name_key(course_name_map[cid])
                if ck and ck not in keys:
                    keys.append(ck)
            return keys

        id_matches = [e for e in in_range if getattr(e, "target_course_id", "") == clean_target]
        exact_name_matches = [
            e for e in in_range if norm_target and any(k == norm_target for k in _evt_keys(e))
        ]
        sub_matches = [
            e
            for e in in_range
            if norm_target and any((norm_target in k or k in norm_target) for k in _evt_keys(e))
        ]
        subseq_matches = (
            [
                e
                for e in in_range
                if any(self._is_subsequence(norm_target, k) for k in _evt_keys(e))
            ]
            if len(norm_target) >= 2
            else []
        )
        matched_list = id_matches or exact_name_matches or sub_matches or subseq_matches
        if not matched_list:
            if in_range:
                cur_list = "、".join(
                    f"《{e.title}》({self._classify_cancel_status(e.note, e.target_date)})"
                    for e in in_range[:5]
                )
                hint = f"（当前停课/请假记录：{cur_list}）"
            else:
                hint = "（当前该日期无任何停课/请假记录，若课程正常上课则无需恢复）"
            raise ValueError(f"在 {span_txt} 未找到匹配 '{clean_target}' 的停课/请假记录{hint}。")

        restored_msgs: List[str] = []
        for item in matched_list:
            r = self.restore_cancelled_course(event_id=item.id, profile_id=pid)
            restored_msgs.append(r["message"])
        if len(restored_msgs) == 1:
            return {"restored_count": 1, "message": restored_msgs[0]}
        names = "、".join(f"《{e.title}》" for e in matched_list[:4])
        more = f" 等共 {len(matched_list)} 节" if len(matched_list) > 4 else ""
        return {
            "restored_count": len(matched_list),
            "message": f"已恢复 {span_txt} 的 {names}{more} 正常上课。",
        }

    # ------------------ 智能调课（单节临时调课 / 整天调休 / 永久改课 / 一键撤销） ------------------

    @staticmethod
    def _cancel_matches_course(cancel_evt: ScheduleEvent, course: Course) -> bool:
        """精确判断停课事件是否对应某固定课程：有 target_course_id 时只按 ID 匹配，无 ID 时按归一化名称回退。"""
        if cancel_evt.target_course_id:
            return cancel_evt.target_course_id == course.id
        return ScheduleManager._normalize_name_key(cancel_evt.title) == ScheduleManager._normalize_name_key(course.name)

    def _resolve_course_for_reschedule(
        self,
        target: str,
        from_date: date,
        profile_id: str,
    ) -> Course:
        """按 ID、当日周次匹配、当日星期匹配与全局模糊匹配依次定位需要调课的课程。"""
        clean_target = str(target or "").strip()
        if not clean_target:
            raise ValueError("请指定要调课的课程名称或 ID")
        config = self.storage.load_config(profile_id=profile_id)
        courses = self.storage.load_courses(profile_id=profile_id)
        exact_id = next((c for c in courses if c.id == clean_target), None)
        if exact_id is not None:
            return exact_id

        week_num = self.calculate_teaching_week(from_date, config)
        wd = from_date.weekday() + 1
        candidates = self._find_courses(clean_target, profile_id=profile_id)
        if not candidates:
            raise ValueError(f"未在课表中找到匹配 '{clean_target}' 的课程")

        in_day_week = [c for c in candidates if c.day_of_week == wd and week_num in c.weeks]
        if in_day_week:
            return in_day_week[0]
        in_day = [c for c in candidates if c.day_of_week == wd]
        if in_day:
            return in_day[0]
        return candidates[0]

    def _build_reschedule_pair(
        self,
        course: Course,
        from_date_str: str,
        to_date_str: str,
        group_id: str,
        config: SemesterConfig,
        start_period: Optional[int] = None,
        end_period: Optional[int] = None,
        start_time: str = "",
        end_time: str = "",
        location: str = "",
        note: str = "",
    ) -> Tuple[ScheduleEvent, ScheduleEvent]:
        """构造一对联动生效的停课标记 (cancel_course) 与调入补课 (makeup_course)。"""
        p_times = config.period_times or {}
        orig_sp = max(1, int(course.start_period or 1))
        orig_ep = max(orig_sp, int(course.end_period or orig_sp))
        orig_st, orig_et = self.get_course_time_range(course, config)

        norm_st = _normalize_hhmm(start_time) if str(start_time or "").strip() else ""
        norm_et = _normalize_hhmm(end_time) if str(end_time or "").strip() else ""

        if start_period is not None and int(start_period) > 0:
            new_sp = int(start_period)
            if end_period is not None and int(end_period) >= new_sp:
                new_ep = int(end_period)
            else:
                new_ep = new_sp + (orig_ep - orig_sp)
            if not norm_st:
                norm_st = str((p_times.get(str(new_sp)) or {}).get("start") or orig_st)
            if not norm_et:
                norm_et = str((p_times.get(str(new_ep)) or {}).get("end") or orig_et)
        elif norm_st:
            s_min = _time_to_minutes(norm_st) or 8 * 60
            e_min = _time_to_minutes(norm_et) if norm_et else (s_min + 90)
            new_sp, new_ep = _match_periods(s_min, e_min, p_times)
            if not norm_et:
                end_dt_min = (s_min + 90) % (24 * 60)
                norm_et = f"{end_dt_min // 60:02d}:{end_dt_min % 60:02d}"
        else:
            new_sp, new_ep = orig_sp, orig_ep
            norm_st, norm_et = orig_st, orig_et

        eff_loc = str(location or "").strip() or course.location
        reason_note = str(note or "").strip()
        cancel_note = reason_note or f"已调至 {to_date_str} {norm_st}"
        makeup_note = reason_note or f"由 {from_date_str} 调入"

        def_course_adv = int(self.storage.get_runtime_settings().get("default_course_advance_min", 30))
        eff_adv = self.storage.effective_course_advance(course, default_min=def_course_adv)

        cancel_evt = ScheduleEvent(
            date=from_date_str,
            type="cancel_course",
            target_course_id=course.id,
            title=course.name,
            start_time=orig_st,
            end_time=orig_et,
            location=course.location,
            note=cancel_note,
            remind=False,
            reschedule_group_id=group_id,
            origin_date=from_date_str,
            target_date=to_date_str,
            start_period=orig_sp,
            end_period=orig_ep,
            teacher=course.teacher,
            color=course.color,
        )
        makeup_evt = ScheduleEvent(
            date=to_date_str,
            type="makeup_course",
            target_course_id=course.id,
            title=course.name,
            start_time=norm_st,
            end_time=norm_et,
            location=eff_loc,
            note=makeup_note,
            remind=course.remind,
            advance_min=eff_adv,
            custom_advance=bool(course.custom_advance),
            reschedule_group_id=group_id,
            origin_date=from_date_str,
            target_date=to_date_str,
            start_period=new_sp,
            end_period=new_ep,
            teacher=course.teacher,
            color=course.color,
        )
        return cancel_evt, makeup_evt

    def find_course_conflicts(
        self,
        target_date: date,
        start_period: int,
        end_period: int,
        exclude_event_id: str = "",
        profile_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """检测指定日期与节次区间是否存在其他有效课程重叠，用于非阻塞冲突预警。"""
        pid = self.storage.resolve_profile_id(profile_id)
        _, _, active_items, _ = self.get_day_schedule_items(target_date, profile_id=pid)
        sp = max(1, int(start_period or 1))
        ep = max(sp, int(end_period or sp))
        conflicts: List[Dict[str, Any]] = []
        for item in active_items:
            if item.get("kind") != "course":
                continue
            if exclude_event_id and str(item.get("id", "")) == exclude_event_id:
                continue
            isp = max(1, int(item.get("start_period") or 1))
            iep = max(isp, int(item.get("end_period") or isp))
            if not (ep < isp or sp > iep):
                conflicts.append(
                    {
                        "id": item.get("id", ""),
                        "title": item.get("title", ""),
                        "start_period": isp,
                        "end_period": iep,
                        "start_time": item.get("start_time", ""),
                        "end_time": item.get("end_time", ""),
                    }
                )
        return conflicts

    def reschedule_course(
        self,
        target: str,
        from_date: str,
        to_date: str,
        start_period: Optional[int] = None,
        end_period: Optional[int] = None,
        start_time: str = "",
        end_time: str = "",
        location: str = "",
        note: str = "",
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """单节临时调课：在不改动固定课表模板的前提下，联动生成原日期停课与目标日期补课记录。"""
        pid = self.storage.resolve_profile_id(profile_id)
        from_d = self.resolve_date_str(from_date)
        to_d = self.resolve_date_str(to_date, prefer_future=True)
        from_d_str = from_d.strftime("%Y-%m-%d")
        to_d_str = to_d.strftime("%Y-%m-%d")
        if from_d_str == to_d_str and start_period is None and not str(start_time or "").strip():
            raise ValueError("调课目标日期与原日期相同，且未指定新的节次或时间。")

        course = self._resolve_course_for_reschedule(target, from_d, profile_id=pid)
        config = self.storage.load_config(profile_id=pid)
        week_num = self.calculate_teaching_week(from_d, config)
        from_wd = from_d.weekday() + 1
        if course.day_of_week != from_wd or week_num not in course.weeks:
            raise ValueError(
                f"{from_d_str}（{WEEKDAY_CN.get(from_wd, '')}，第{week_num}周）未排《{course.name}》，"
                f"该课实际排在 {WEEKDAY_CN.get(course.day_of_week, '')}（{self.describe_weeks_list(course.weeks)}），请核对原上课日期。"
            )

        events = self.storage.load_events(profile_id=pid)
        dup_cancel = next(
            (
                e
                for e in events
                if e.date == from_d_str
                and e.type == "cancel_course"
                and self._cancel_matches_course(e, course)
            ),
            None,
        )
        if dup_cancel is not None:
            raise ValueError(f"{from_d_str} 的《{course.name}》已有停课或调课记录，请先撤销后再调整。")

        group_id = f"rs_{uuid.uuid4().hex[:8]}"
        cancel_evt, makeup_evt = self._build_reschedule_pair(
            course=course,
            from_date_str=from_d_str,
            to_date_str=to_d_str,
            group_id=group_id,
            config=config,
            start_period=start_period,
            end_period=end_period,
            start_time=start_time,
            end_time=end_time,
            location=location,
            note=note,
        )
        if (
            from_d_str == to_d_str
            and makeup_evt.start_period == course.start_period
            and makeup_evt.end_period == course.end_period
            and makeup_evt.location == course.location
            and makeup_evt.start_time == cancel_evt.start_time
        ):
            raise ValueError("调课后的日期、节次与教室均未变化。")
        conflicts = self.find_course_conflicts(
            to_d,
            makeup_evt.start_period,
            makeup_evt.end_period,
            profile_id=pid,
        )
        events.extend([cancel_evt, makeup_evt])
        self.storage.save_events(events, profile_id=pid)

        p_txt = (
            f"第{makeup_evt.start_period}节"
            if makeup_evt.start_period == makeup_evt.end_period
            else f"第{makeup_evt.start_period}-{makeup_evt.end_period}节"
        )
        loc_txt = f"｜地点：{makeup_evt.location}" if makeup_evt.location else ""
        conflict_txt = (
            f"（⚠️ 注意：与当天《{'、'.join(c['title'] for c in conflicts)}》时间重叠）"
            if conflicts
            else ""
        )
        msg = (
            f"已将《{course.name}》从 {from_d_str} 临时调至 {to_d_str} "
            f"{p_txt} ({makeup_evt.start_time}-{makeup_evt.end_time}){loc_txt}（原课表模板不变，支持一键撤销）。{conflict_txt}"
        )
        return {
            "group_id": group_id,
            "course_name": course.name,
            "from_date": from_d_str,
            "to_date": to_d_str,
            "start_period": makeup_evt.start_period,
            "end_period": makeup_evt.end_period,
            "start_time": makeup_evt.start_time,
            "end_time": makeup_evt.end_time,
            "location": makeup_evt.location,
            "conflicts": conflicts,
            "cancel_event": cancel_evt.to_dict(),
            "makeup_event": makeup_evt.to_dict(),
            "message": msg,
        }

    def update_reschedule(
        self,
        event_id: str,
        to_date: Optional[str] = None,
        start_period: Optional[int] = None,
        end_period: Optional[int] = None,
        start_time: str = "",
        end_time: str = "",
        location: Optional[str] = None,
        note: Optional[str] = None,
        remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """就地修改已存在的单次调课安排（日期/节次/教室/备注/闹钟），同步更新原日期停课去向。"""
        key = str(event_id or "").strip()
        if not key:
            raise ValueError("缺少要修改的调课记录 ID")
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)
        makeup = next(
            (e for e in events if e.type == "makeup_course" and (e.id == key or e.reschedule_group_id == key)),
            None,
        )
        if makeup is None:
            raise ValueError(f"未找到对应的调入补课记录 '{key}'")

        config = self.storage.load_config(profile_id=pid)
        p_times = config.period_times or {}
        old_date = makeup.date
        if to_date and str(to_date).strip():
            new_date_obj = self.resolve_date_str(to_date, prefer_future=True)
            new_date = new_date_obj.strftime("%Y-%m-%d")
        else:
            new_date = old_date
            new_date_obj = self.resolve_date_str(old_date)

        orig_span = max(0, int(makeup.end_period or 0) - int(makeup.start_period or 0))
        norm_st = _normalize_hhmm(start_time) if str(start_time or "").strip() else ""
        norm_et = _normalize_hhmm(end_time) if str(end_time or "").strip() else ""

        if start_period is not None and int(start_period) > 0:
            new_sp = int(start_period)
            new_ep = int(end_period) if (end_period is not None and int(end_period) >= new_sp) else (new_sp + orig_span)
            makeup.start_period = new_sp
            makeup.end_period = new_ep
            makeup.start_time = norm_st or str((p_times.get(str(new_sp)) or {}).get("start") or makeup.start_time or "08:00")
            makeup.end_time = norm_et or str((p_times.get(str(new_ep)) or {}).get("end") or makeup.end_time or "")
        elif norm_st:
            s_min = _time_to_minutes(norm_st) or 8 * 60
            e_min = _time_to_minutes(norm_et) if norm_et else (s_min + 90)
            new_sp, new_ep = _match_periods(s_min, e_min, p_times)
            makeup.start_period = new_sp
            makeup.end_period = new_ep
            makeup.start_time = norm_st
            makeup.end_time = norm_et or f"{((s_min + 90) // 60) % 24:02d}:{(s_min + 90) % 60:02d}"

        makeup.date = new_date
        makeup.target_date = new_date
        if location is not None:
            makeup.location = str(location).strip()
        if note is not None:
            clean_note = str(note).strip()
            makeup.note = clean_note or (f"由 {makeup.origin_date} 调入" if makeup.origin_date else "")
        if remind is not None:
            makeup.remind = _coerce_bool(remind, makeup.remind)
        if advance_min is not None:
            def_adv = int(self.storage.get_runtime_settings().get("default_course_advance_min", 30))
            eff_adv = min(180, _coerce_int(advance_min, def_adv, minimum=0))
            makeup.advance_min = eff_adv
            makeup.custom_advance = eff_adv != def_adv

        paired_cancel: Optional[ScheduleEvent] = None
        if makeup.reschedule_group_id:
            paired_cancel = next(
                (
                    e
                    for e in events
                    if e.type == "cancel_course"
                    and e.reschedule_group_id == makeup.reschedule_group_id
                    and (
                        (makeup.target_course_id and e.target_course_id == makeup.target_course_id)
                        or (makeup.origin_date and e.date == makeup.origin_date)
                    )
                ),
                None,
            )
            if paired_cancel is not None:
                paired_cancel.target_date = new_date
                if note is not None and str(note).strip():
                    paired_cancel.note = str(note).strip()
                elif str(paired_cancel.note or "").startswith("已调至 ") or not paired_cancel.note:
                    paired_cancel.note = f"已调至 {new_date} {makeup.start_time}"

        conflicts = self.find_course_conflicts(
            new_date_obj,
            makeup.start_period,
            makeup.end_period,
            exclude_event_id=makeup.id,
            profile_id=pid,
        )
        self.storage.save_events(events, profile_id=pid)
        if old_date and old_date != new_date:
            self.storage.clear_day_course_override(old_date, makeup.id)

        p_txt = (
            f"第{makeup.start_period}节"
            if makeup.start_period == makeup.end_period
            else f"第{makeup.start_period}-{makeup.end_period}节"
        )
        loc_txt = f"｜地点：{makeup.location}" if makeup.location else ""
        conflict_txt = (
            f"（⚠️ 注意：与当天《{'、'.join(c['title'] for c in conflicts)}》时间重叠）"
            if conflicts
            else ""
        )
        msg = f"已更新调课安排：《{makeup.title}》{new_date} {p_txt} ({makeup.start_time}-{makeup.end_time}){loc_txt}。{conflict_txt}"
        return {
            "group_id": makeup.reschedule_group_id,
            "conflicts": conflicts,
            "makeup_event": makeup.to_dict(),
            "cancel_event": paired_cancel.to_dict() if paired_cancel else None,
            "message": msg,
        }

    def move_day_courses(
        self,
        from_date: str,
        to_date: str,
        mode: str = "move",
        note: str = "",
        dry_run: bool = False,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """整天调课 / 节假日调休：支持 move(仅搬运)、replace(搬运并停掉目标日原课)、swap(两天课程互换)。"""
        clean_mode = str(mode or "move").strip().lower()
        if clean_mode not in ("move", "replace", "swap"):
            raise ValueError(f"不支持的整天调课模式 '{mode}'，可选：move / replace / swap。")
        pid = self.storage.resolve_profile_id(profile_id)
        from_d = self.resolve_date_str(from_date)
        to_d = self.resolve_date_str(to_date, prefer_future=True)
        from_d_str = from_d.strftime("%Y-%m-%d")
        to_d_str = to_d.strftime("%Y-%m-%d")
        if from_d_str == to_d_str:
            raise ValueError("源日期与目标日期不能相同。")

        config = self.storage.load_config(profile_id=pid)
        courses = self.storage.load_courses(profile_id=pid)
        _, _, from_active, _ = self.get_day_schedule_items(from_d, profile_id=pid)
        _, _, to_active, _ = self.get_day_schedule_items(to_d, profile_id=pid)

        from_fixed_ids = [
            str(it.get("id")) for it in from_active if it.get("kind") == "course" and not it.get("is_rescheduled")
        ]
        to_fixed_ids = [
            str(it.get("id")) for it in to_active if it.get("kind") == "course" and not it.get("is_rescheduled")
        ]
        course_map = {c.id: c for c in courses}
        from_courses = [course_map[cid] for cid in from_fixed_ids if cid in course_map]
        to_courses = [course_map[cid] for cid in to_fixed_ids if cid in course_map]

        def _brief(c: Course) -> Dict[str, Any]:
            st, et = self.get_course_time_range(c, config)
            return {
                "id": c.id,
                "name": c.name,
                "start_period": c.start_period,
                "end_period": c.end_period,
                "start_time": st,
                "end_time": et,
                "location": c.location,
            }

        from_briefs = [_brief(c) for c in from_courses]
        to_briefs = [_brief(c) for c in to_courses]
        if dry_run:
            mode_cn = {"move": "仅搬运", "replace": "覆盖目标日原课", "swap": "两天课程互换"}[clean_mode]
            day_conflicts: List[Dict[str, Any]] = []
            if clean_mode == "move":
                for fc in from_courses:
                    for tc in to_courses:
                        if not (fc.end_period < tc.start_period or fc.start_period > tc.end_period):
                            day_conflicts.append(
                                {
                                    "from_name": fc.name,
                                    "to_name": tc.name,
                                    "from_period": f"第{fc.start_period}-{fc.end_period}节",
                                    "to_period": f"第{tc.start_period}-{tc.end_period}节",
                                }
                            )
            return {
                "dry_run": True,
                "from_date": from_d_str,
                "to_date": to_d_str,
                "mode": clean_mode,
                "mode_label": mode_cn,
                "from_courses": from_briefs,
                "to_courses": to_briefs,
                "conflicts": day_conflicts,
                "summary": (
                    f"{from_d_str} 有 {len(from_courses)} 门可调固定课，"
                    f"{to_d_str} 有 {len(to_courses)} 门固定课（模式：{mode_cn}）。"
                ),
            }

        if clean_mode == "swap":
            if not from_courses and not to_courses:
                raise ValueError(f"{from_d_str} 与 {to_d_str} 均无可互换的有效固定课程。")
        elif not from_courses:
            raise ValueError(f"{from_d_str} 当天没有可调出的有效固定课程（可能本身无课或已停课）。")

        group_id = f"rsday_{uuid.uuid4().hex[:8]}"
        new_events: List[ScheduleEvent] = []
        custom_note = str(note or "").strip()

        for c in from_courses:
            ce, me = self._build_reschedule_pair(
                course=c,
                from_date_str=from_d_str,
                to_date_str=to_d_str,
                group_id=group_id,
                config=config,
                note=custom_note,
            )
            new_events.extend([ce, me])

        if clean_mode == "replace":
            for c in to_courses:
                st, et = self.get_course_time_range(c, config)
                new_events.append(
                    ScheduleEvent(
                        date=to_d_str,
                        type="cancel_course",
                        target_course_id=c.id,
                        title=c.name,
                        start_time=st,
                        end_time=et,
                        location=c.location,
                        note=custom_note or f"因 {from_d_str} 整天调课停课",
                        remind=False,
                        reschedule_group_id=group_id,
                        origin_date=to_d_str,
                        start_period=c.start_period,
                        end_period=c.end_period,
                        teacher=c.teacher,
                        color=c.color,
                    )
                )
        elif clean_mode == "swap":
            for c in to_courses:
                ce, me = self._build_reschedule_pair(
                    course=c,
                    from_date_str=to_d_str,
                    to_date_str=from_d_str,
                    group_id=group_id,
                    config=config,
                    note=custom_note,
                )
                new_events.extend([ce, me])

        events = self.storage.load_events(profile_id=pid)
        events.extend(new_events)
        self.storage.save_events(events, profile_id=pid)

        if clean_mode == "swap":
            msg = f"已完成 {from_d_str}（{len(from_courses)} 门）与 {to_d_str}（{len(to_courses)} 门）整天课程互换。"
        elif clean_mode == "replace":
            msg = (
                f"已将 {from_d_str} 的 {len(from_courses)} 门课程调至 {to_d_str}，"
                f"并同步停掉 {to_d_str} 原有的 {len(to_courses)} 门课程。"
            )
        else:
            msg = f"已将 {from_d_str} 的 {len(from_courses)} 门课程整天调至 {to_d_str}。"

        return {
            "group_id": group_id,
            "from_date": from_d_str,
            "to_date": to_d_str,
            "mode": clean_mode,
            "moved_count": len(from_courses) + (len(to_courses) if clean_mode == "swap" else 0),
            "affected_events_count": len(new_events),
            "message": msg,
        }

    def undo_reschedule(
        self,
        target_id: str,
        move_to_trash: bool = True,
        date_str: str = "",
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """一键撤销整组调课（支持传入 reschedule_group_id、任一端 event_id 或课程名称）。"""
        key = str(target_id or "").strip()
        if not key:
            raise ValueError("请指定要撤销的调课组 ID、事件 ID 或课程名称")
        pid = self.storage.resolve_profile_id(profile_id)
        events = self.storage.load_events(profile_id=pid)

        group_id = ""
        if any(e.reschedule_group_id == key for e in events):
            group_id = key
        else:
            ev_by_id = next((e for e in events if e.id == key), None)
            if ev_by_id is not None and ev_by_id.reschedule_group_id:
                group_id = ev_by_id.reschedule_group_id
            elif ev_by_id is not None:
                removed = self.delete_schedule(target=ev_by_id.id, profile_id=pid, move_to_trash=move_to_trash)
                return {
                    "group_id": "",
                    "removed_count": len(removed),
                    "removed_events": [r.to_dict() for r in removed],
                    "message": f"已撤销记录《{ev_by_id.title}》。",
                }
            else:
                eff_date = self.resolve_date_str(date_str).strftime("%Y-%m-%d") if str(date_str or "").strip() else ""
                lowered = key.lower()
                matched_ev = next(
                    (
                        e
                        for e in reversed(events)
                        if e.reschedule_group_id
                        and (not eff_date or e.date == eff_date or e.origin_date == eff_date or e.target_date == eff_date)
                        and (lowered in e.title.lower() or e.title.lower() in lowered)
                    ),
                    None,
                )
                if matched_ev is not None:
                    group_id = matched_ev.reschedule_group_id

        if not group_id:
            raise ValueError(f"未找到与 '{key}' 关联的调课记录")

        removed = [e for e in events if e.reschedule_group_id == group_id]
        remaining = [e for e in events if e.reschedule_group_id != group_id]
        if move_to_trash and removed:
            titles = list(dict.fromkeys(e.title for e in removed if e.title))
            title_sum = "、".join(titles[:3]) + (f" 等{len(titles)}门" if len(titles) > 3 else "")
            dates = sorted({e.date for e in removed if e.date})
            self.storage.add_trash_item(
                kind="reschedule_group",
                title=f"调课记录：{title_sum or group_id}",
                summary=" ↔ ".join(dates) if dates else group_id,
                payload={"group_id": group_id, "events": [e.to_dict() for e in removed]},
                profile_id=pid,
            )
        self.storage.save_events(remaining, profile_id=pid)
        titles_txt = "、".join(list(dict.fromkeys(e.title for e in removed if e.title))[:4]) or "相关课程"
        return {
            "group_id": group_id,
            "removed_count": len(removed),
            "removed_events": [e.to_dict() for e in removed],
            "message": f"已一键撤销调课（{titles_txt}，共清理 {len(removed)} 条联动记录）。",
        }

    def update_course(
        self,
        target: str,
        day_of_week: Optional[Any] = None,
        start_period: Optional[int] = None,
        end_period: Optional[int] = None,
        start_time: str = "",
        end_time: str = "",
        location: Optional[str] = None,
        teacher: Optional[str] = None,
        weeks: Any = None,
        from_week: Optional[int] = None,
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        from_day_of_week: Optional[Any] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """永久修改固定课程时间/地点/老师/周次；支持传 from_week 从指定教学周起拆分生效，保留前期历史周次。"""
        pid = self.storage.resolve_profile_id(profile_id)
        config = self.storage.load_config(profile_id=pid)
        candidates = self._find_courses(target, profile_id=pid)
        if not candidates:
            raise ValueError(f"未在课表中找到匹配 '{target}' 的课程")

        if len(candidates) > 1 and from_day_of_week not in (None, "", 0):
            from_wd = self.parse_weekday(from_day_of_week)
            filtered = [c for c in candidates if c.day_of_week == from_wd]
            if filtered:
                candidates = filtered

        course = candidates[0]
        new_wd = self.parse_weekday(day_of_week) if day_of_week not in (None, "", 0) else course.day_of_week

        norm_st = _normalize_hhmm(start_time) if str(start_time or "").strip() else ""
        norm_et = _normalize_hhmm(end_time) if str(end_time or "").strip() else ""
        has_period_arg = start_period is not None and int(start_period) > 0
        if has_period_arg:
            new_sp = int(start_period)
            if end_period is not None and int(end_period) >= new_sp:
                new_ep = int(end_period)
            else:
                new_ep = new_sp + max(0, course.end_period - course.start_period)
            # 若只改了节次而未指定具体钟点，清空写死时间以便跟随作息表
            out_st = norm_st
            out_et = norm_et
        elif norm_st:
            s_min = _time_to_minutes(norm_st) or 8 * 60
            e_min = _time_to_minutes(norm_et) if norm_et else (s_min + 90)
            new_sp, new_ep = _match_periods(s_min, e_min, config.period_times)
            out_st = norm_st
            out_et = norm_et
        else:
            new_sp, new_ep = course.start_period, course.end_period
            out_st = course.start_time
            out_et = course.end_time

        new_loc = str(location).strip() if (location is not None and str(location).strip() != "") else course.location
        new_teacher = str(teacher).strip() if (teacher is not None and str(teacher).strip() != "") else course.teacher
        new_remind = _coerce_bool(enable_remind, course.remind) if enable_remind is not None else course.remind
        def_adv = int(self.storage.get_runtime_settings().get("default_course_advance_min", 30))
        if advance_min is not None:
            new_adv = min(180, _coerce_int(advance_min, def_adv, minimum=0))
            new_custom_adv = new_adv != def_adv
        else:
            new_adv = course.advance_min
            new_custom_adv = course.custom_advance

        explicit_weeks = _parse_weeks_expr(weeks, total_weeks=config.total_weeks) if weeks not in (None, "", []) else None
        fw = int(from_week) if (from_week is not None and int(from_week) >= 1) else None
        split_created: Optional[Course] = None

        if fw is not None and explicit_weeks is None:
            before_weeks = [w for w in course.weeks if w < fw]
            after_weeks = [w for w in course.weeks if w >= fw]
            if before_weeks and after_weeks:
                old_payload = course.to_dict()
                old_payload["weeks"] = before_weeks
                self.storage.upsert_course(old_payload, profile_id=pid)

                new_payload = {
                    "id": f"course_{uuid.uuid4().hex[:8]}",
                    "name": course.name,
                    "teacher": new_teacher,
                    "location": new_loc,
                    "day_of_week": new_wd,
                    "start_period": new_sp,
                    "end_period": new_ep,
                    "start_time": out_st,
                    "end_time": out_et,
                    "weeks": after_weeks,
                    "color": course.color,
                    "remind": new_remind,
                    "advance_min": new_adv,
                    "custom_advance": new_custom_adv,
                }
                split_created = self.storage.upsert_course(new_payload, profile_id=pid)
                st, et = self.get_course_time_range(split_created, config)
                msg = (
                    f"已将《{course.name}》从第 {fw} 周起改至 {WEEKDAY_CN.get(new_wd, '')} "
                    f"第{new_sp}-{new_ep}节 ({st}-{et})，第 {self.describe_weeks_list(before_weeks)} 保持原安排不变。"
                )
                return {"course": split_created.to_dict(), "split_created_course": split_created.to_dict(), "message": msg}

        target_weeks = explicit_weeks if explicit_weeks is not None else (
            [w for w in course.weeks if w >= fw] or course.weeks if fw is not None else course.weeks
        )
        upd_payload = course.to_dict()
        upd_payload.update(
            {
                "day_of_week": new_wd,
                "start_period": new_sp,
                "end_period": new_ep,
                "start_time": out_st,
                "end_time": out_et,
                "location": new_loc,
                "teacher": new_teacher,
                "weeks": target_weeks,
                "remind": new_remind,
                "advance_min": new_adv,
                "custom_advance": new_custom_adv,
            }
        )
        saved = self.storage.upsert_course(upd_payload, profile_id=pid)
        st, et = self.get_course_time_range(saved, config)
        loc_txt = f"｜地点：{saved.location}" if saved.location else ""
        msg = (
            f"已永久更新固定课程《{saved.name}》：{WEEKDAY_CN.get(saved.day_of_week, '')} "
            f"第{saved.start_period}-{saved.end_period}节 ({st}-{et})｜周次 {self.describe_weeks_list(saved.weeks)}{loc_txt}。"
        )
        return {"course": saved.to_dict(), "split_created_course": None, "message": msg}

    # ------------------ 周期任务 / 习惯打卡管理 ------------------

    @staticmethod
    def _parse_ymd_safe(raw: str) -> Optional[date]:
        s = str(raw or "").strip()
        if not s:
            return None
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d").date()
        except Exception:
            return None

    @staticmethod
    def describe_task_repeat(task: DailyTask) -> str:
        rt = str(getattr(task, "repeat_type", "daily") or "daily").strip().lower()
        if rt == "interval":
            days = max(1, int(getattr(task, "interval_days", 1) or 1))
            return "每天" if days <= 1 else f"每隔{days}天"
        if rt == "weekdays":
            wds = sorted({int(d) for d in (getattr(task, "repeat_weekdays", []) or []) if 1 <= int(d) <= 7})
            if not wds or len(wds) == 7:
                return "每天"
            if wds == [1, 2, 3, 4, 5]:
                return "工作日"
            if wds == [6, 7]:
                return "周末"
            short_names = [WEEKDAY_CN[d].replace("周", "") for d in wds]
            return "周" + "/".join(short_names)
        return "每天"

    @classmethod
    def is_task_scheduled_on(cls, task: DailyTask, target_d: date) -> bool:
        sd = cls._parse_ymd_safe(getattr(task, "start_date", ""))
        ed = cls._parse_ymd_safe(getattr(task, "end_date", ""))
        if sd is not None and target_d < sd:
            return False
        if ed is not None and target_d > ed:
            return False

        rt = str(getattr(task, "repeat_type", "daily") or "daily").strip().lower()
        if rt == "interval":
            step = max(1, int(getattr(task, "interval_days", 1) or 1))
            anchor = sd or cls._parse_ymd_safe(getattr(task, "created_at", "")) or target_d
            delta = (target_d - anchor).days
            return delta >= 0 and (delta % step == 0)
        if rt == "weekdays":
            wds = {int(d) for d in (getattr(task, "repeat_weekdays", []) or []) if 1 <= int(d) <= 7}
            if not wds:
                return True
            return (target_d.weekday() + 1) in wds
        return True

    @classmethod
    def _calc_task_streak(cls, task: DailyTask, ref_date: date) -> int:
        done_set = set(getattr(task, "completed_dates", []) or [])
        streak = 0
        skipped_today_pending = False
        for offset in range(0, 366):
            cursor = ref_date - timedelta(days=offset)
            if not cls.is_task_scheduled_on(task, cursor):
                continue
            d_str = cursor.strftime("%Y-%m-%d")
            if d_str in done_set:
                streak += 1
            elif offset == 0 and not skipped_today_pending:
                skipped_today_pending = True
                continue
            else:
                break
        return streak

    @staticmethod
    def _calc_streak(completed_dates: List[str], ref_date: date) -> int:
        done_set = set(completed_dates or [])
        streak = 0
        cursor = ref_date
        if cursor.strftime("%Y-%m-%d") not in done_set:
            cursor = ref_date - timedelta(days=1)
        while cursor.strftime("%Y-%m-%d") in done_set:
            streak += 1
            cursor = cursor - timedelta(days=1)
        return streak

    def _find_daily_task(self, target: str, tasks: List[DailyTask]) -> Optional[DailyTask]:
        key = str(target or "").strip()
        if not key:
            return None
        exact_id = next((t for t in tasks if t.id == key), None)
        if exact_id:
            return exact_id
        lowered = key.lower()
        exact_title = next((t for t in tasks if t.title.strip().lower() == lowered), None)
        if exact_title:
            return exact_title
        substr = next((t for t in tasks if lowered in t.title.lower() or t.title.lower() in lowered), None)
        if substr:
            return substr
        if len(lowered) >= 2:
            return next((t for t in tasks if self._is_subsequence(lowered, t.title.lower())), None)
        return None

    def list_daily_tasks(
        self,
        target_date: Optional[date] = None,
        now_dt: Optional[datetime] = None,
        include_disabled: bool = False,
        scheduled_only: bool = False,
    ) -> List[Dict[str, Any]]:
        cur_dt = now_dt or datetime.now()
        ref_d = target_date or cur_dt.date()
        ref_str = ref_d.strftime("%Y-%m-%d")
        tasks = self.storage.load_daily_tasks()
        day_overrides = self.storage.get_day_course_overrides(ref_str)
        daily_mod_on = bool(self.storage.get_runtime_settings().get("enable_daily_task_reminders", True))

        result: List[Dict[str, Any]] = []
        for t in tasks:
            if not include_disabled and not t.enabled:
                continue
            scheduled_today = self.is_task_scheduled_on(t, ref_d)
            if scheduled_only and not scheduled_today:
                continue

            done_today = ref_str in (t.completed_dates or [])
            streak = self._calc_task_streak(t, ref_d)
            d = t.to_dict()

            ov = day_overrides.get(t.id)
            eff_time = t.time
            eff_remind = bool(t.remind)
            eff_adv = t.advance_min
            bypass = False
            is_override = False
            has_rem_ov = False
            has_adv_ov = False
            has_time_ov = False

            if isinstance(ov, dict) and ov:
                is_override = True
                if "remind" in ov:
                    eff_remind = bool(ov["remind"])
                    has_rem_ov = True
                if ov.get("advance_min") is not None:
                    eff_adv = int(ov["advance_min"])
                    has_adv_ov = True
                if ov.get("time"):
                    eff_time = str(ov["time"]).strip()
                    has_time_ov = True
                bypass = bool(ov.get("bypass_module")) and bool(ov.get("remind", False))

            bypass_off = (not daily_mod_on) and bypass
            effective_remind = bool(eff_time) and (True if bypass_off else (eff_remind and daily_mod_on))

            d["base_time"] = t.time
            d["base_remind"] = bool(t.remind)
            d["base_advance_min"] = t.advance_min
            d["time"] = eff_time
            d["remind"] = eff_remind
            d["advance_min"] = eff_adv
            d["module_enabled"] = daily_mod_on
            d["bypass_module_off"] = bypass_off
            d["effective_remind"] = effective_remind
            d["is_day_override"] = is_override
            d["day_override_has_remind"] = has_rem_ov
            d["day_override_has_advance"] = has_adv_ov
            d["day_override_has_time"] = has_time_ov

            ck_done_indices = list((t.checklist_done_dates or {}).get(ref_str, []))
            d["checklist_done_indices"] = ck_done_indices
            d["checklist_total"] = len(t.checklist or [])
            d["checklist_done_count"] = len(ck_done_indices)
            d["scheduled_today"] = scheduled_today
            d["repeat_label"] = self.describe_task_repeat(t)
            d["done_today"] = done_today
            d["streak"] = streak
            d["mode_label"] = "准点必达" if (eff_remind and eff_time) else "弹性关心"

            if eff_time:
                annotated = self._annotate_item_phase(
                    {
                        "kind": "daily_task",
                        "start_time": eff_time,
                        "end_time": "",
                        "done": done_today,
                    },
                    ref_d,
                    cur_dt,
                )
                d["status"] = annotated["status"]
                d["status_label"] = annotated["status_label"]
            else:
                d["status"] = "done" if done_today else "all_day"
                d["status_label"] = "今日已打卡" if done_today else ("弹性任务" if scheduled_today else "今日休息")
            result.append(d)
        return result

    def add_daily_task(
        self,
        title: str,
        time_str: str = "",
        remind: bool = False,
        advance_min: int = 15,
        note: str = "",
        description: str = "",
        checklist: Optional[Any] = None,
        repeat_type: str = "daily",
        interval_days: int = 1,
        repeat_weekdays: Optional[Any] = None,
        start_date: str = "",
        end_date: str = "",
    ) -> DailyTask:
        clean = str(title or "").strip()
        if not clean:
            raise ValueError("周期任务标题不能为空")
        norm_time = _normalize_hhmm(time_str) if time_str else ""
        rt = str(repeat_type or "daily").strip().lower()
        if rt not in ("daily", "interval", "weekdays"):
            rt = "daily"
        sd = str(start_date or "").strip()
        if rt == "interval" and not sd:
            sd = date.today().strftime("%Y-%m-%d")
        task = DailyTask(
            title=clean,
            time=norm_time,
            remind=_coerce_bool(remind, False),
            advance_min=min(180, _coerce_int(advance_min, 15, minimum=0)),
            note=str(note or "").strip(),
            description=str(description or "").strip(),
            checklist=checklist if checklist is not None else [],
            repeat_type=rt,
            interval_days=_coerce_int(interval_days, 1, minimum=1),
            repeat_weekdays=repeat_weekdays if repeat_weekdays is not None else [],
            start_date=sd,
            end_date=str(end_date or "").strip(),
            enabled=True,
        )
        return self.storage.upsert_daily_task(task.to_dict())

    def update_daily_task(
        self,
        target: str,
        title: Optional[str] = None,
        time_str: Optional[str] = None,
        remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        note: Optional[str] = None,
        enabled: Optional[bool] = None,
        description: Optional[str] = None,
        checklist: Optional[Any] = None,
        repeat_type: Optional[str] = None,
        interval_days: Optional[int] = None,
        repeat_weekdays: Optional[Any] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> DailyTask:
        tasks = self.storage.load_daily_tasks()
        matched = self._find_daily_task(target, tasks)
        if matched is None:
            raise ValueError(f"未找到匹配 '{target}' 的周期任务")
        if title is not None and str(title).strip():
            matched.title = str(title).strip()
        if time_str is not None:
            matched.time = _normalize_hhmm(time_str) if str(time_str).strip() else ""
        if remind is not None:
            matched.remind = _coerce_bool(remind, matched.remind)
        if advance_min is not None:
            matched.advance_min = min(180, _coerce_int(advance_min, matched.advance_min, minimum=0))
        if note is not None:
            matched.note = str(note).strip()
        if enabled is not None:
            matched.enabled = _coerce_bool(enabled, matched.enabled)
        if description is not None:
            matched.description = str(description).strip()
        if checklist is not None:
            raw_ck = checklist.splitlines() if isinstance(checklist, str) else list(checklist)
            matched.checklist = [str(item).strip() for item in raw_ck if str(item).strip()]
            max_idx = len(matched.checklist)
            matched.checklist_done_dates = {
                dk: sorted({int(i) for i in idxs if 0 <= int(i) < max_idx})
                for dk, idxs in (matched.checklist_done_dates or {}).items()
                if idxs
            }
        if repeat_type is not None:
            rt = str(repeat_type).strip().lower()
            if rt in ("daily", "interval", "weekdays"):
                matched.repeat_type = rt
        if interval_days is not None:
            matched.interval_days = min(365, _coerce_int(interval_days, 1, minimum=1))
        if repeat_weekdays is not None:
            raw_wds = (
                [x.strip() for x in repeat_weekdays.replace("，", ",").split(",") if x.strip()]
                if isinstance(repeat_weekdays, str)
                else list(repeat_weekdays)
            )
            matched.repeat_weekdays = sorted(
                {int(w) for w in raw_wds if str(w).lstrip("-").isdigit() and 1 <= int(w) <= 7}
            )
        if start_date is not None:
            matched.start_date = str(start_date).strip()
        if end_date is not None:
            matched.end_date = str(end_date).strip()
        if matched.repeat_type == "interval" and not matched.start_date:
            matched.start_date = date.today().strftime("%Y-%m-%d")

        self.storage.save_daily_tasks(tasks)
        today_str = date.today().strftime("%Y-%m-%d")
        self.storage.clear_day_item_override_fields(
            date_str=today_str,
            item_id=matched.id,
            clear_remind=(remind is not None),
            clear_advance=(advance_min is not None),
            clear_time=(time_str is not None),
        )
        return matched

    def complete_daily_task(
        self, target: str, done: bool = True, date_str: str = "today"
    ) -> DailyTask:
        tasks = self.storage.load_daily_tasks()
        matched = self._find_daily_task(target, tasks)
        if matched is None:
            raise ValueError(f"未找到匹配 '{target}' 的周期任务")
        target_d = self.resolve_date_str(date_str).strftime("%Y-%m-%d")
        dates = set(matched.completed_dates or [])
        if _coerce_bool(done, True):
            dates.add(target_d)
        else:
            dates.discard(target_d)
        matched.completed_dates = sorted(dates)[-60:]
        self.storage.save_daily_tasks(tasks)
        return matched

    def toggle_daily_task_checklist_item(
        self, target: str, index: int, checked: bool = True, date_str: str = "today"
    ) -> DailyTask:
        """勾选或取消勾选周期任务在指定日期的子步骤；全部勾选自动打卡，取消勾选自动撤回当日完成态。"""
        tasks = self.storage.load_daily_tasks()
        matched = self._find_daily_task(target, tasks)
        if matched is None:
            raise ValueError(f"未找到匹配 '{target}' 的周期任务")
        idx = int(index)
        if idx < 0 or idx >= len(matched.checklist):
            raise ValueError(f"子步骤序号 {idx} 超出范围（共 {len(matched.checklist)} 项）")

        target_d = self.resolve_date_str(date_str).strftime("%Y-%m-%d")
        ck_map = dict(matched.checklist_done_dates or {})
        done_idxs = set(ck_map.get(target_d, []))
        if _coerce_bool(checked, True):
            done_idxs.add(idx)
        else:
            done_idxs.discard(idx)

        if done_idxs:
            ck_map[target_d] = sorted(done_idxs)
        else:
            ck_map.pop(target_d, None)
        matched.checklist_done_dates = ck_map

        dates = set(matched.completed_dates or [])
        if matched.checklist and len(done_idxs) == len(matched.checklist):
            dates.add(target_d)
        elif not _coerce_bool(checked, True):
            dates.discard(target_d)
        matched.completed_dates = sorted(dates)[-60:]

        self.storage.save_daily_tasks(tasks)
        return matched

    def delete_daily_task(self, target: str, move_to_trash: bool = True) -> List[DailyTask]:
        tasks = self.storage.load_daily_tasks()
        matched = self._find_daily_task(target, tasks)
        if matched is None:
            return []
        if move_to_trash:
            t_str = matched.time or "弹性"
            rep = self.describe_task_repeat(matched)
            self.storage.add_trash_item(
                kind="daily_task",
                title=matched.title,
                summary=f"{rep} · {t_str}",
                payload=matched.to_dict(),
                profile_id="",
            )
        self.storage.delete_daily_task_by_id(matched.id)
        return [matched]

    # ------------------ 随手备忘录管理 ------------------

    def add_memo(self, content: str, pinned: bool = False) -> MemoItem:
        clean = str(content or "").strip()
        if not clean:
            raise ValueError("备忘内容不能为空")
        memo = MemoItem(content=clean, done=False, pinned=_coerce_bool(pinned, False))
        return self.storage.upsert_memo(memo.to_dict())

    def complete_memo(self, target: str, done: bool = True) -> MemoItem:
        memos = self.storage.load_memos()
        key = str(target or "").strip()
        if not key:
            raise ValueError("请指定要操作的备忘 ID 或关键词")
        matched = next((m for m in memos if m.id == key), None)
        if matched is None:
            matched = next(
                (m for m in memos if key.lower() in m.content.lower() or m.content.lower() in key.lower()),
                None,
            )
        if matched is None:
            raise ValueError(f"未找到匹配 '{target}' 的备忘录")
        matched.done = _coerce_bool(done, True)
        matched.completed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if matched.done else ""
        self.storage.save_memos(memos)
        return matched

    def delete_memo(self, target: str, move_to_trash: bool = True) -> List[MemoItem]:
        memos = self.storage.load_memos()
        key = str(target or "").strip()
        if not key:
            raise ValueError("请指定要删除的备忘 ID 或关键词")
        remaining: List[MemoItem] = []
        removed: List[MemoItem] = []
        for m in memos:
            if m.id == key or key.lower() in m.content.lower() or m.content.lower() in key.lower():
                removed.append(m)
            else:
                remaining.append(m)
        if removed:
            if move_to_trash:
                for m in removed:
                    self.storage.add_trash_item(
                        kind="memo",
                        title=m.content[:80],
                        summary=f"备忘录 · {m.created_at[:10]}" if m.created_at else "备忘录",
                        payload=m.to_dict(),
                        profile_id="",
                    )
            self.storage.save_memos(remaining)
        return removed

    def toggle_memo_pin(self, target: str, pinned: Optional[bool] = None) -> MemoItem:
        memos = self.storage.load_memos()
        key = str(target or "").strip()
        if not key:
            raise ValueError("请指定要置顶的备忘 ID 或关键词")
        matched = next((m for m in memos if m.id == key), None)
        if matched is None:
            matched = next(
                (m for m in memos if key.lower() in m.content.lower() or m.content.lower() in key.lower()),
                None,
            )
        if matched is None:
            raise ValueError(f"未找到匹配 '{target}' 的备忘录")
        matched.pinned = (not matched.pinned) if pinned is None else _coerce_bool(pinned, True)
        self.storage.save_memos(memos)
        return matched

    def list_memos(self, include_done: bool = False) -> List[MemoItem]:
        memos = self.storage.load_memos()
        items = memos if include_done else [m for m in memos if not m.done]
        return sorted(items, key=lambda m: (1 if m.done else 0, 0 if m.pinned else 1))

    # ------------------ 回收站查看与恢复 ------------------

    def list_trash(self, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
        cur_ts = float(now_ts if now_ts is not None else _time.time())
        rt = self.storage.get_runtime_settings()
        ret_days = max(1, min(90, _coerce_int(rt.get("trash_retention_days"), 7, minimum=1)))
        self.storage.purge_expired_trash(retention_days=ret_days, now_ts=cur_ts)
        kind_labels = {
            "schedule": "📌 单次日程",
            "cancel_course": "🚫 停课标记",
            "makeup_course": "🔄 调入补课",
            "reschedule_group": "🔄 调课记录",
            "daily_task": "🔁 周期任务",
            "memo": "📝 备忘录",
        }
        items = self.storage.load_trash()
        enriched: List[Dict[str, Any]] = []
        for item in items:
            d = dict(item)
            del_ts = float(d.get("deleted_ts", cur_ts) or cur_ts)
            expire_ts = del_ts + ret_days * 86400.0
            rem_sec = expire_ts - cur_ts
            d["kind_label"] = kind_labels.get(d.get("kind", ""), "🗑️ 已移除")
            d["retention_days"] = ret_days
            d["remaining_days"] = max(1, int(math.ceil(rem_sec / 86400.0))) if rem_sec > 0 else 1
            enriched.append(d)
        return enriched

    def restore_trash_item(self, trash_id: str) -> Dict[str, Any]:
        entry = self.storage.pop_trash_item(trash_id)
        if entry is None:
            raise ValueError(f"回收站中未找到记录 '{trash_id}'")
        kind = str(entry.get("kind", "")).strip()
        payload = dict(entry.get("payload") or {})
        raw_pid = str(entry.get("profile_id") or "").strip()
        if kind in ("schedule", "cancel_course", "makeup_course"):
            existing_pids = {p["id"] for p in self.storage.list_profiles()}
            target_pid = raw_pid if raw_pid in existing_pids else self.storage.get_active_profile_id()
            self.storage.upsert_event(payload, profile_id=target_pid)
        elif kind == "reschedule_group":
            existing_pids = {p["id"] for p in self.storage.list_profiles()}
            target_pid = raw_pid if raw_pid in existing_pids else self.storage.get_active_profile_id()
            for ev_data in payload.get("events", []):
                if isinstance(ev_data, dict):
                    self.storage.upsert_event(ev_data, profile_id=target_pid)
        elif kind == "daily_task":
            self.storage.upsert_daily_task(payload)
        elif kind == "memo":
            self.storage.upsert_memo(payload)
        else:
            raise ValueError(f"不支持恢复的回收站类型：{kind}")
        return entry

    # ------------------ 自定义免打扰时段解析与保存 ------------------

    @staticmethod
    def parse_quiet_hours(quiet_hours_str: str) -> List[Tuple[int, int]]:
        raw = str(quiet_hours_str or "").strip()
        if not raw:
            return []
        segments = [seg.strip() for seg in re.split(r"[,，;；]+", raw) if seg.strip()]
        ranges: List[Tuple[int, int]] = []
        for seg in segments:
            m = re.match(r"^(\d{1,2}[:：]\d{2})\s*[-~至到]\s*(\d{1,2}[:：]\d{2})$", seg)
            if not m:
                raise ValueError(f"免打扰时间段格式无效：'{seg}'，请使用如 '00:30-08:00, 12:30-14:00'。")
            s_min = _time_to_minutes(m.group(1))
            e_min = _time_to_minutes(m.group(2))
            if s_min is None or e_min is None:
                raise ValueError(f"免打扰时间段超出 24 小时范围：'{seg}'")
            ranges.append((s_min, e_min))
        return ranges

    @classmethod
    def is_in_quiet_hours(cls, quiet_hours_str: str, now: Optional[datetime] = None) -> bool:
        try:
            ranges = cls.parse_quiet_hours(quiet_hours_str)
        except ValueError:
            return False
        if not ranges:
            return False
        cur_dt = now or datetime.now()
        cur_min = cur_dt.hour * 60 + cur_dt.minute
        for s_min, e_min in ranges:
            if s_min == e_min:
                return True
            if s_min < e_min:
                if s_min <= cur_min < e_min:
                    return True
            else:
                # 跨午夜，例如 23:30-08:00 或 00:30-08:00
                if cur_min >= s_min or cur_min < e_min:
                    return True
        return False

    def update_quiet_hours(self, quiet_hours_str: str) -> str:
        clean = str(quiet_hours_str or "").strip()
        if clean:
            ranges = self.parse_quiet_hours(clean)
            normalized = ", ".join(
                f"{s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}" for s, e in ranges
            )
        else:
            normalized = ""
        self.storage.update_runtime_settings({"quiet_hours": normalized})
        return normalized

    def update_runtime_preferences(self, updates: Optional[Dict[str, Any]] = None) -> str:
        """查看或安全更新提醒/免打扰偏好（写入唯一配置真源 settings.json）。"""
        cur = self.storage.get_runtime_settings()
        if not updates:
            return (
                "当前提醒与陪伴设置（唯一配置真源 settings.json）：\n"
                f"- 主动引擎总开关 (enable_proactive_reminder): {cur.get('enable_proactive_reminder')}\n"
                f"- 固定课程准点闹钟 (enable_course_reminders): {cur.get('enable_course_reminders')}\n"
                f"- 单次日程准点闹钟 (enable_schedule_reminders): {cur.get('enable_schedule_reminders')}\n"
                f"- 每日任务必达闹钟 (enable_daily_task_reminders): {cur.get('enable_daily_task_reminders')}\n"
                f"- 课程默认提前分钟 (default_course_advance_min): {cur.get('default_course_advance_min')}\n"
                f"- 日程默认提前分钟 (default_schedule_advance_min): {cur.get('default_schedule_advance_min')}\n"
                f"- 免打扰时段 (quiet_hours): {cur.get('quiet_hours') or '未设置（全天允许）'}\n"
                f"- 免打扰同时静音闹钟 (mute_hard_reminders_in_quiet): {cur.get('mute_hard_reminders_in_quiet')}\n"
                f"- 上课/日程期间暂停主动搭话 (pause_jev_during_busy): {cur.get('pause_jev_during_busy')}\n"
                f"- 潜意识判断模型哨兵 (enable_jev_sentinel): {cur.get('enable_jev_sentinel')}\n"
                f"- 主动关心冷却小时 (chat_cooldown_hours): {cur.get('chat_cooldown_hours')}\n"
                f"- 每日主动搭话上限 (max_daily_proactive, 0=不限): {cur.get('max_daily_proactive', 0)}\n"
                f"- 回收站自动清除天数 (trash_retention_days): {cur.get('trash_retention_days', 7)}\n"
                f"- 主动唤醒执行引擎 (wakeup_mode: auto/agent_turn/legacy_llm): {cur.get('wakeup_mode', 'auto')}"
            )

        bool_keys = {
            "pause_jev_during_busy",
            "mute_hard_reminders_in_quiet",
            "enable_course_reminders",
            "enable_schedule_reminders",
            "enable_daily_task_reminders",
            "enable_proactive_reminder",
            "enable_jev_sentinel",
            "enable_context_banner",
        }
        int_keys = {"default_course_advance_min", "default_schedule_advance_min"}
        clean_updates: Dict[str, Any] = {}
        ignored_keys: List[str] = []

        for raw_k, raw_v in updates.items():
            k = str(raw_k or "").strip()
            if not k:
                continue
            if k == "quiet_hours":
                clean_updates["quiet_hours"] = self.update_quiet_hours("" if raw_v is None else str(raw_v))
            elif k in bool_keys:
                clean_updates[k] = _coerce_bool(raw_v, bool(cur.get(k, False)))
            elif k in int_keys:
                clean_updates[k] = min(180, _coerce_int(raw_v, int(cur.get(k, 30)), minimum=0))
            elif k == "trash_retention_days":
                clean_updates[k] = min(90, _coerce_int(raw_v, int(cur.get(k, 7)), minimum=1))
            elif k == "max_daily_proactive":
                clean_updates[k] = min(20, _coerce_int(raw_v, int(cur.get(k, 0)), minimum=0))
            elif k == "wakeup_mode":
                wm_val = str(raw_v or "").strip().lower()
                if wm_val not in ("auto", "agent_turn", "legacy_llm"):
                    raise ValueError(f"wakeup_mode 无效：{raw_v}（可选 auto / agent_turn / legacy_llm）")
                clean_updates[k] = wm_val
            elif k == "chat_cooldown_hours":
                try:
                    clean_updates[k] = round(max(0.1, min(72.0, float(raw_v))), 2)
                except (TypeError, ValueError):
                    raise ValueError(f"chat_cooldown_hours 值无效：{raw_v}")
            else:
                ignored_keys.append(k)

        if not clean_updates:
            if ignored_keys:
                raise ValueError(
                    f"以下设置项不支持通过对话修改（涉及接口密钥或受限配置）：{', '.join(ignored_keys)}；请在侧边栏「⚙️ 设置」操作。"
                )
            return self.update_runtime_preferences(None)

        saved = self.storage.update_runtime_settings(clean_updates)
        changed_summary = "；".join(f"{k}={saved.get(k)}" for k in clean_updates)
        note_extra = f"（已跳过受限字段：{', '.join(ignored_keys)}）" if ignored_keys else ""
        return f"已更新设置并实时写入 settings.json（无需重载插件）：{changed_summary}{note_extra}"

    # ------------------ 自然语言文本格式化与高容错 LLM 动作分发 ------------------

    def format_week_schedule_summary(
        self, week_num: Optional[int] = None, profile_id: Optional[str] = None
    ) -> str:
        pid = self.storage.resolve_profile_id(profile_id)
        config = self.storage.load_config(profile_id=pid)
        courses = self.storage.load_courses(profile_id=pid)
        events = self.storage.load_events(profile_id=pid)
        target_week = week_num if week_num is not None else self.calculate_teaching_week(date.today(), config)
        parity = "单周" if target_week % 2 == 1 else "双周"

        try:
            monday_start = datetime.strptime(config.start_date, "%Y-%m-%d").date()
        except Exception:
            today_d = date.today()
            monday_start = today_d - timedelta(days=today_d.weekday())
        week_dates = {
            d: (monday_start + timedelta(days=(target_week - 1) * 7 + (d - 1))).strftime("%Y-%m-%d")
            for d in range(1, 8)
        }
        date_to_wd = {ymd: d for d, ymd in week_dates.items()}
        cancel_by_date: Dict[str, List[ScheduleEvent]] = {}
        for ev in events:
            if ev.type == "cancel_course" and ev.date in date_to_wd:
                cancel_by_date.setdefault(ev.date, []).append(ev)

        entries: List[Tuple[int, int, str, str]] = []
        cancelled_notes: List[str] = []

        for c in courses:
            if target_week not in c.weeks:
                continue
            c_date = week_dates.get(c.day_of_week, "")
            matched_cancel = next(
                (ce for ce in cancel_by_date.get(c_date, []) if self._cancel_matches_course(ce, c)),
                None,
            )
            wd = WEEKDAY_CN.get(c.day_of_week, f"周{c.day_of_week}")
            if matched_cancel is not None:
                status_txt = self._classify_cancel_status(matched_cancel.note, matched_cancel.target_date)
                cancelled_notes.append(f"{wd}《{c.name}》({status_txt})")
                continue
            p_text = f"第{c.start_period}节" if c.start_period == c.end_period else f"第{c.start_period}-{c.end_period}节"
            start_t, end_t = self.get_course_time_range(c, config)
            rem = "🔔" if c.remind else "🔕"
            line = f"[{wd} {p_text} ({start_t}-{end_t})] {c.name} {rem}"
            if c.location:
                line += f"｜地点：{c.location}"
            if c.teacher:
                line += f"｜教师：{c.teacher}"
            entries.append((c.day_of_week, c.start_period, start_t, line))

        p_times = config.period_times or {}
        for ev in events:
            if ev.type != "makeup_course" or ev.date not in date_to_wd:
                continue
            wd_num = date_to_wd[ev.date]
            wd = WEEKDAY_CN.get(wd_num, f"周{wd_num}")
            sp = max(1, int(ev.start_period or 1))
            ep = max(sp, int(ev.end_period or sp))
            p_text = f"第{sp}节" if sp == ep else f"第{sp}-{ep}节"
            start_t = ev.start_time or str((p_times.get(str(sp)) or {}).get("start") or "08:00")
            end_t = ev.end_time or str((p_times.get(str(ep)) or {}).get("end") or "")
            rem = "🔔" if ev.remind else "🔕"
            orig_tag = f"[调课·原{ev.origin_date[5:]}] " if ev.origin_date and len(ev.origin_date) >= 10 else "[调课] "
            line = f"[{wd} {p_text} ({start_t}-{end_t})] {orig_tag}{ev.title} {rem}"
            if ev.location:
                line += f"｜地点：{ev.location}"
            if ev.teacher:
                line += f"｜教师：{ev.teacher}"
            entries.append((wd_num, sp, start_t, line))

        lines = [f"【{config.semester_name}｜第 {target_week} 教学周（{parity}）周课表】"]
        if not entries:
            lines.append("本周暂无有效课程安排。")
        else:
            entries.sort(key=lambda item: (item[0], item[1], item[2]))
            for idx, (_, _, _, line) in enumerate(entries, start=1):
                lines.append(f"{idx}. {line}")
        if cancelled_notes:
            lines.append(f"（本周停课/调出：{'、'.join(cancelled_notes)}）")
        return "\n".join(lines)

    def format_schedule_query(
        self, date_str: str = "today", base_date: Optional[date] = None, profile_name: str = ""
    ) -> str:
        raw_q = (date_str or "today").strip().lower()
        if raw_q in ("profiles", "list_profiles", "课表列表", "所有课表", "全部课表"):
            profiles = self.storage.list_profiles()
            lines = [f"【已保存课表列表（共 {len(profiles)} 份）】"]
            for idx, p in enumerate(profiles, start=1):
                tag = " [当前使用]" if p.get("is_active") else ""
                lines.append(f"{idx}. {p['name']}{tag}｜学期：{p['semester_name']}｜共 {p['course_count']} 门课")
            return "\n".join(lines)

        if raw_q in ("memos", "memo", "备忘", "备忘录"):
            memos = self.list_memos(include_done=False)
            if not memos:
                return "【随手备忘录】当前没有未完成的备忘事项。"
            lines = [f"【随手备忘录（未完成 {len(memos)} 条）】"]
            for idx, m in enumerate(memos, start=1):
                lines.append(f"{idx}. {m.content}（ID: {m.id}）")
            return "\n".join(lines)

        if raw_q in ("daily", "daily_tasks", "每日任务", "周期任务", "每日", "打卡"):
            tasks = self.list_daily_tasks()
            if not tasks:
                return "【周期任务】当前尚未添加任何周期任务。"
            lines = [f"【今日周期任务打卡（共 {len(tasks)} 项）】"]
            for idx, t in enumerate(tasks, start=1):
                done_tag = "✅" if t["done_today"] else ("⏸今日休息" if not t.get("scheduled_today", True) else "⬜")
                t_str = t["time"] or "弹性"
                mode = f"🔔必达(提前{t['advance_min']}分)" if t.get("effective_remind") else "🌿弹性关心"
                rep = t.get("repeat_label", "每天")
                desc_part = f"｜要求：{t['description'][:60]}" if t.get("description") else ""
                lines.append(f"{idx}. {done_tag} [{t_str}·{rep}] {t['title']}｜连续{t['streak']}天｜{mode}{desc_part}（ID:{t['id']}）")
            return "\n".join(lines)

        pid = self.storage.resolve_profile_id(profile_name) if profile_name else self.storage.get_active_profile_id()

        if raw_q in ("all", "all_courses", "全部", "所有课程", "全部课程"):
            return self.format_all_list(profile_id=pid)
        if raw_q in ("this_week", "week", "本周", "这周", "本周课表", "这周课表"):
            return self.format_week_schedule_summary(profile_id=pid)
        if raw_q in ("next_week", "下周", "下周课表"):
            cur_w = self.calculate_teaching_week(base_date or date.today(), self.storage.load_config(profile_id=pid))
            return self.format_week_schedule_summary(week_num=cur_w + 1, profile_id=pid)

        target_date = self.resolve_date_str(date_str, base_date=base_date)
        config, week_num, active_items, cancelled_items = self.get_day_schedule_items(target_date, profile_id=pid)
        date_fmt = target_date.strftime("%Y-%m-%d")
        weekday_str = WEEKDAY_CN.get(target_date.weekday() + 1, "")
        parity_str = "单周" if week_num % 2 == 1 else "双周"

        if week_num < 1:
            week_label = f"未开学（距第一周还有 {abs(week_num - 1)} 周）"
        elif week_num > config.total_weeks:
            week_label = f"已结课/假期（第 {week_num} 周，总 {config.total_weeks} 周）"
        else:
            week_label = f"第 {week_num} 教学周（{parity_str}）"

        lines = [f"【{date_fmt}（{weekday_str}）｜{week_label}】"]
        if not active_items:
            lines.append("今日暂无课程或临时日程安排。")
        else:
            for idx, item in enumerate(active_items, start=1):
                rem = "🔔" if item.get("remind", True) else "🔕"
                if item["kind"] == "course":
                    p_s, p_e = item["start_period"], item["end_period"]
                    p_text = f"第{p_s}节" if p_s == p_e else (f"第{p_s}-{p_e}节" if p_s > 0 else "调课")
                    rs_prefix = f"[调课·原{item['origin_date'][5:]}] " if item.get("is_rescheduled") and item.get("origin_date") else ("[调课] " if item.get("is_rescheduled") else "")
                    line = f"{idx}. {rs_prefix}{item['start_time']}-{item['end_time']}（{p_text}）{item['title']} {rem}"
                    if item.get("location"):
                        line += f"｜地点：{item['location']}"
                    if item.get("teacher"):
                        line += f"｜教师：{item['teacher']}"
                    lines.append(line)
                else:
                    st = item.get("start_time") or ""
                    et = item.get("end_time") or ""
                    time_part = f"{st}-{et} " if (st and et) else (f"{st} " if st and st != "00:00" else "")
                    done_tag = "[已完成] " if item.get("done") else ""
                    line = f"{idx}. [日程] {done_tag}{time_part}{item['title']} {rem}"
                    if item.get("location"):
                        line += f"｜地点：{item['location']}"
                    if item.get("note"):
                        line += f"｜备注：{item['note']}"
                    lines.append(line)

        if cancelled_items:
            c_parts = []
            for c_item in cancelled_items:
                c_note = str(c_item.get("note") or "").strip()
                c_td = str(c_item.get("target_date") or "").strip()
                c_lbl = str(c_item.get("status_label") or self._classify_cancel_status(c_note, c_td))
                if c_note and c_note != c_lbl and not (c_lbl == "已请假" and c_note == "请假") and not (c_lbl == "已停课" and c_note == "临时停课"):
                    c_parts.append(f"{c_item['title']}[{c_lbl}：{c_note}]")
                else:
                    c_parts.append(f"{c_item['title']}[{c_lbl}]")
            lines.append(f"（注：今日停课/请假/调出：{'、'.join(c_parts)}）")
        return "\n".join(lines)

    @staticmethod
    def _parse_weekday_list(raw: Any) -> Optional[List[int]]:
        """解析星期列表（支持 [1,3,5] 或 '周一,周三,周五' / '1,3,5'）。"""
        if raw is None:
            return None
        tokens = (
            [p.strip() for p in re.split(r"[,，、;；/\s]+", str(raw)) if p.strip()]
            if isinstance(raw, str)
            else list(raw)
        )
        parsed: List[int] = []
        for tok in tokens:
            s = str(tok).strip()
            if not s:
                continue
            if s.lstrip("-").isdigit():
                val = int(s)
                if 1 <= val <= 7:
                    parsed.append(val)
                continue
            s_clean = s.replace("星期", "").replace("礼拜", "").replace("周", "")
            if s_clean in CN_WEEKDAY_MAP:
                parsed.append(CN_WEEKDAY_MAP[s_clean])
        return sorted(set(parsed)) or None

    @staticmethod
    def _parse_checklist_input(raw: Any) -> Optional[List[str]]:
        """解析周期任务子步骤清单（支持数组或换行/分号分隔文本）。"""
        if raw is None:
            return None
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return None
            items = [x.strip() for x in re.split(r"[\r\n;；|]+", text) if x.strip()]
            return items or None
        items = [str(x).strip() for x in list(raw) if str(x).strip()]
        return items or None

    def handle_llm_action(
        self,
        action: str = "list_all",
        target: str = "",
        date_str: str = "today",
        day_of_week: str = "",
        start_time: str = "",
        end_time: str = "",
        start_period: int = 0,
        end_period: int = 0,
        weeks: str = "",
        location: str = "",
        teacher: str = "",
        note: str = "",
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        quiet_hours: str = "",
        profile_name: str = "",
        settings_json: str = "",
        today_only: bool = False,
        description: str = "",
        checklist: Any = None,
        repeat_type: str = "",
        interval_days: Optional[int] = None,
        repeat_weekdays: Any = None,
        to_date: str = "",
        reschedule_mode: str = "move",
        from_week: Optional[int] = None,
        is_important: Optional[bool] = None,
        remind_days_before: Optional[int] = None,
    ) -> str:
        """领域工具统一动作分发器（支持常见动词别名与周期自动推导）。"""
        raw_act = str(action or "list_all").strip().lower()
        action_aliases = {
            "list": "list_all",
            "query_all": "list_all",
            "all": "list_all",
            "query": "query_day",
            "get": "query_day",
            "toggle": "toggle_course_remind",
            "toggle_remind": "toggle_course_remind",
            "cancel": "cancel_course",
            "leave": "cancel_course",
            "ask_leave": "cancel_course",
            "leave_course": "cancel_course",
            "cancel_day": "cancel_day_courses",
            "holiday": "cancel_day_courses",
            "cancel_day_courses": "cancel_day_courses",
            "restore_cancel": "restore_cancel",
            "undo_cancel": "restore_cancel",
            "uncancel": "restore_cancel",
            "restore_course": "restore_cancel",
            "restore_cancelled_course": "restore_cancel",
            "end_early": "end_course_early",
            "early_end": "end_course_early",
            "finish_early": "end_course_early",
            "end_course_early": "end_course_early",
            "undo_end_early": "undo_end_course_early",
            "undo_early_end": "undo_end_course_early",
            "undo_end_course_early": "undo_end_course_early",
            "reschedule": "reschedule_course",
            "move_course": "reschedule_course",
            "move_day": "move_day_courses",
            "reschedule_day": "move_day_courses",
            "swap_day_courses": "move_day_courses",
            "cancel_reschedule": "undo_reschedule",
            "revert_reschedule": "undo_reschedule",
            "edit_course": "update_course",
            "modify_course": "update_course",
            "remove_course": "delete_course",
            "switch": "switch_profile",
            "new_profile": "create_profile",
            "add_event": "add_schedule",
            "edit_schedule": "update_schedule",
            "done_schedule": "complete_schedule",
            "finish_schedule": "complete_schedule",
            "delete_event": "delete_schedule",
            "remove_schedule": "delete_schedule",
            "done_memo": "complete_memo",
            "finish_memo": "complete_memo",
            "pin_memo": "pin_memo",
            "pin": "pin_memo",
            "top_memo": "pin_memo",
            "unpin_memo": "unpin_memo",
            "unpin": "unpin_memo",
            "toggle_pin_memo": "toggle_pin_memo",
            "remove_memo": "delete_memo",
            "done_daily_task": "complete_daily_task",
            "finish_daily_task": "complete_daily_task",
            "checkin_daily_task": "complete_daily_task",
            "edit_daily_task": "update_daily_task",
            "remove_daily_task": "delete_daily_task",
        }
        act = action_aliases.get(raw_act, raw_act)

        if act == "list_all":
            if date_str and date_str.strip().lower() not in ("", "all"):
                if date_str.strip().lower() in ("today", "tomorrow", "day_after_tomorrow", "this_week", "next_week", "profiles", "memos"):
                    return self.format_schedule_query(date_str=date_str, profile_name=profile_name)
                try:
                    self.resolve_date_str(date_str)
                    return self.format_schedule_query(date_str=date_str, profile_name=profile_name)
                except ValueError:
                    pass
            pid = self.storage.resolve_profile_id(profile_name) if profile_name else None
            return self.format_all_list(profile_id=pid)

        if act == "query_day":
            return self.format_schedule_query(date_str=date_str or "today", profile_name=profile_name)

        if act == "toggle_course_remind":
            if not str(target or "").strip():
                raise ValueError("toggle_course_remind 需要提供课程名称或课程 ID（target）。")
            pid = self.storage.resolve_profile_id(profile_name) if profile_name else None
            if _coerce_bool(today_only, False):
                eff_date = self.resolve_date_str(date_str or "today").strftime("%Y-%m-%d")
                ov = self.get_day_overview(date_str=eff_date, profile_id=pid)
                day_hit = self._match_day_course_item(ov.get("courses", []), title=target)
                matched = [type("_C", (), {"id": day_hit["id"], "name": day_hit["title"]})()] if day_hit else self._find_courses(target, profile_id=pid)
                if not matched:
                    raise ValueError(f"未在课表中找到匹配 '{target}' 的课程")
                clear_words = ("清空", "清除", "恢复", "无", "none", "clear")
                loc_clean = str(location or "").strip()
                note_clean = str(note or "").strip()
                loc_arg = "" if loc_clean.lower() in clear_words else (loc_clean or None)
                note_arg = "" if note_clean.lower() in clear_words else (note_clean or None)
                for c in matched:
                    if enable_remind is not None or advance_min is not None or (loc_arg is None and note_arg is None):
                        self.toggle_day_course_remind(
                            date_str=eff_date,
                            course_id=c.id,
                            enable_remind=enable_remind,
                            advance_min=advance_min,
                            profile_id=pid,
                        )
                    if loc_arg is not None or note_arg is not None:
                        self.set_day_course_meta(
                            date_str=eff_date,
                            course_id=c.id,
                            location=loc_arg,
                            note=note_arg,
                            profile_id=pid,
                        )
                names = "、".join(f"《{c.name}》" for c in matched)
                return f"已仅修改 {eff_date} 当天 {names} 的临时设置（不影响下周固定课表）。"
            updated = self.toggle_course_remind(
                target_name=target,
                enable_remind=enable_remind,
                advance_min=advance_min,
                profile_id=pid,
            )
            desc_list = [
                f"《{c.name}》({'开启' if c.remind else '关闭'}, 提前 {c.advance_min} 分钟)"
                for c in updated
            ]
            return "已更新课表长期提醒设置（并已同步清除今日冲突覆盖）：" + "；".join(desc_list)

        if act == "add_course":
            wd = day_of_week or 1
            sp = int(start_period) if start_period and int(start_period) > 0 else None
            ep = int(end_period) if end_period and int(end_period) > 0 else sp
            course = self.add_course(
                name=target,
                day_of_week=wd,
                start_period=sp,
                end_period=ep,
                start_time=start_time,
                end_time=end_time,
                weeks=weeks or "1-16",
                location=location,
                teacher=teacher,
                remind=True if enable_remind is None else enable_remind,
                advance_min=30 if advance_min is None else advance_min,
            )
            st, et = self.get_course_time_range(course, self.storage.load_config())
            return (
                f"已添加课程《{course.name}》：{WEEKDAY_CN[course.day_of_week]} "
                f"第{course.start_period}-{course.end_period}节 ({st}-{et})｜"
                f"周次 {self.describe_weeks_list(course.weeks)}｜"
                f"提醒：{'开启' if course.remind else '关闭'}（提前 {course.advance_min} 分钟）"
            )

        if act == "delete_course":
            removed = self.delete_course(target)
            if not removed:
                return f"未找到名称或 ID 包含 '{target}' 的课程。"
            return f"已删除课程：{'、'.join(c.name for c in removed)}。"

        if act in ("add_schedule", "add_event"):
            eff_days = (
                min(30, _coerce_int(remind_days_before, 0, minimum=0))
                if remind_days_before is not None
                else 0
            )
            eff_imp = (
                _coerce_bool(is_important, False)
                if is_important is not None
                else (eff_days > 0)
            )
            evt = self.add_schedule(
                title=target,
                date_str=date_str or "today",
                start_time=start_time,
                end_time=end_time,
                location=location,
                note=note,
                remind=True if enable_remind is None else enable_remind,
                advance_min=30 if advance_min is None else advance_min,
                is_important=eff_imp,
                remind_days_before=eff_days,
            )
            t_desc = f" {evt.start_time}" if evt.start_time else ""
            imp_tags = []
            if evt.is_important:
                imp_tags.append("⭐重要DDL")
            if evt.remind_days_before > 0:
                imp_tags.append(f"提前{evt.remind_days_before}天提醒")
            extra_txt = f"｜{' · '.join(imp_tags)}" if imp_tags else ""
            return f"已添加单次日程：{evt.date}{t_desc} {evt.title}（ID:{evt.id}，提前 {evt.advance_min} 分钟提醒{extra_txt}）。"

        if act == "update_schedule":
            if _coerce_bool(today_only, False):
                pid = self.storage.resolve_profile_id(profile_name) if profile_name else None
                evt = self._find_schedule(target, self.storage.load_events(profile_id=pid))
                if evt is None:
                    raise ValueError(f"未找到匹配 '{target}' 的日程")
                eff_date = self.resolve_date_str(date_str if (date_str and date_str != "today") else (evt.date or "today")).strftime("%Y-%m-%d")
                self.toggle_day_schedule_remind(
                    date_str=eff_date,
                    event_id=evt.id,
                    enable_remind=enable_remind,
                    advance_min=advance_min,
                    time_str=start_time or None,
                    profile_id=pid,
                )
                return f"已仅更新 {eff_date} 当天日程《{evt.title}》的提醒安排（不影响原日程模板）。"
            upd_days = (
                min(30, _coerce_int(remind_days_before, 0, minimum=0))
                if remind_days_before is not None
                else None
            )
            upd_imp = is_important
            if upd_imp is None and upd_days is not None and upd_days > 0:
                upd_imp = True
            evt = self.update_schedule(
                target=target,
                date_str=date_str if date_str and date_str != "today" else None,
                start_time=start_time or None,
                end_time=end_time or None,
                location=location or None,
                note=note or None,
                remind=enable_remind,
                advance_min=advance_min,
                is_important=upd_imp,
                remind_days_before=upd_days,
            )
            ddl_txt = ""
            if evt.is_important or evt.remind_days_before > 0:
                ddl_txt = f"｜{'⭐重要DDL' if evt.is_important else ''}{f' 提前{evt.remind_days_before}天' if evt.remind_days_before > 0 else ''}"
            return f"已更新日程《{evt.title}》：{evt.date} {evt.start_time}｜提醒：{'开启' if evt.remind else '关闭'}{ddl_txt}（今日与日程视图已同步）。"

        if act == "complete_schedule":
            evt = self.update_schedule(target=target, done=True)
            return f"已将单次日程《{evt.title}》标记为已完成（{evt.date}）。"

        if act == "delete_schedule":
            removed = self.delete_schedule(target=target, date_str=date_str if date_str else None)
            if not removed:
                return f"未找到匹配 '{target}' 的日程或停课记录。"
            return f"已删除日程：{'、'.join(e.title for e in removed)}。"

        if act == "cancel_course":
            default_note = "请假" if raw_act in ("leave", "ask_leave", "leave_course") else "临时停课"
            _, msg = self.cancel_course(
                title=target,
                date_str=date_str or "today",
                note=note or default_note,
                to_date=to_date,
            )
            return msg

        if act == "cancel_day_courses":
            pid = self.storage.resolve_profile_id(profile_name) if profile_name else None
            res = self.cancel_day_courses(
                from_date=date_str or "today",
                to_date=to_date,
                note=note or "放假停课",
                profile_id=pid,
            )
            return res["message"]

        if act == "restore_cancel":
            pid = self.storage.resolve_profile_id(profile_name) if profile_name else None
            res = self.restore_cancelled_course_flexible(
                target=target,
                date_str=date_str or "today",
                to_date=to_date,
                profile_id=pid,
            )
            return res["message"]

        if act == "end_course_early":
            res = self.end_course_early(
                title=target,
                date_str=date_str or "today",
                ended_at=end_time or "",
            )
            return res["message"]

        if act == "undo_end_course_early":
            res = self.undo_end_course_early(
                title=target,
                date_str=date_str or "today",
            )
            return res["message"]

        if act == "reschedule_course":
            if not str(to_date or "").strip():
                raise ValueError("临时调课需要提供目标日期 to_date（如 '下周一' 或 'YYYY-MM-DD'）。")
            sp = int(start_period) if start_period and int(start_period) > 0 else None
            ep = int(end_period) if end_period and int(end_period) > 0 else None
            res = self.reschedule_course(
                target=target,
                from_date=date_str or "today",
                to_date=to_date,
                start_period=sp,
                end_period=ep,
                start_time=start_time,
                end_time=end_time,
                location=location,
                note=note,
                profile_id=self.storage.resolve_profile_id(profile_name) if profile_name else None,
            )
            return res["message"]

        if act == "move_day_courses":
            if not str(to_date or "").strip():
                raise ValueError("整天调课需要提供目标日期 to_date（如 '下周一' 或 'YYYY-MM-DD'）。")
            res = self.move_day_courses(
                from_date=date_str or "today",
                to_date=to_date,
                mode=reschedule_mode or "move",
                note=note,
                profile_id=self.storage.resolve_profile_id(profile_name) if profile_name else None,
            )
            return res["message"]

        if act == "undo_reschedule":
            res = self.undo_reschedule(
                target_id=target,
                date_str=date_str if (date_str and date_str != "today") else "",
                profile_id=self.storage.resolve_profile_id(profile_name) if profile_name else None,
            )
            return res["message"]

        if act == "update_course":
            pid = self.storage.resolve_profile_id(profile_name) if profile_name else None
            if _coerce_bool(today_only, False):
                eff_date = self.resolve_date_str(date_str or "today").strftime("%Y-%m-%d")
                ov = self.get_day_overview(date_str=eff_date, profile_id=pid)
                day_hit = self._match_day_course_item(ov.get("courses", []), title=target)
                if day_hit is not None:
                    cid = day_hit["id"]
                    cname = day_hit["title"]
                else:
                    matched_list = self._find_courses(target, profile_id=pid)
                    if not matched_list:
                        raise ValueError(f"在 {eff_date} 及课表中未找到匹配 '{target}' 的课程")
                    cid = matched_list[0].id
                    cname = matched_list[0].name

                clear_words = ("清空", "清除", "恢复", "无", "none", "clear")
                loc_clean = str(location or "").strip()
                note_clean = str(note or "").strip()
                loc_arg = "" if loc_clean.lower() in clear_words else (loc_clean or None)
                note_arg = "" if note_clean.lower() in clear_words else (note_clean or None)

                if (
                    loc_arg is None
                    and note_arg is None
                    and enable_remind is None
                    and advance_min is None
                ):
                    raise ValueError("仅今日修改课程请至少提供教室(location)、备注(note)或提醒设置(enable_remind/advance_min)")

                parts: List[str] = []
                if loc_arg is not None or note_arg is not None:
                    self.set_day_course_meta(
                        date_str=eff_date,
                        course_id=cid,
                        location=loc_arg,
                        note=note_arg,
                        profile_id=pid,
                    )
                    if loc_arg == "":
                        parts.append("恢复原教室")
                    elif loc_arg is not None:
                        parts.append(f"临时教室={loc_arg}")
                    if note_arg == "":
                        parts.append("清空当日备注")
                    elif note_arg is not None:
                        parts.append(f"当日备注={note_arg}")
                if enable_remind is not None or advance_min is not None:
                    self.toggle_day_course_remind(
                        date_str=eff_date,
                        course_id=cid,
                        enable_remind=enable_remind,
                        advance_min=advance_min,
                        profile_id=pid,
                    )
                    if enable_remind is not None:
                        parts.append(f"提醒={'开启' if _coerce_bool(enable_remind, True) else '关闭'}")
                    if advance_min is not None:
                        parts.append(f"提前{advance_min}分钟")
                return f"已仅更新 {eff_date} 当天《{cname}》的{'、'.join(parts)}（仅今日生效，不改动固定课表）。"

            sp = int(start_period) if start_period and int(start_period) > 0 else None
            ep = int(end_period) if end_period and int(end_period) > 0 else None
            fw = int(from_week) if (from_week is not None and int(from_week) >= 1) else None
            res = self.update_course(
                target=target,
                day_of_week=day_of_week or None,
                start_period=sp,
                end_period=ep,
                start_time=start_time,
                end_time=end_time,
                location=location if str(location or "").strip() else None,
                teacher=teacher if str(teacher or "").strip() else None,
                weeks=weeks or None,
                from_week=fw,
                enable_remind=enable_remind,
                advance_min=advance_min,
                profile_id=pid,
            )
            return res["message"]

        if act == "add_memo":
            pinned_flag = _coerce_bool(is_important, False)
            memo = self.add_memo(content=target or note, pinned=pinned_flag)
            prefix = "已记入并置顶备忘录" if memo.pinned else "已记入备忘录"
            return f"{prefix}：{memo.content}（ID:{memo.id}）"

        if act in ("pin_memo", "unpin_memo", "toggle_pin_memo"):
            want_pin: Optional[bool] = (
                True if act == "pin_memo" else (False if act == "unpin_memo" else None)
            )
            memo = self.toggle_memo_pin(target=target or note, pinned=want_pin)
            return f"已置顶备忘录 📌：{memo.content}" if memo.pinned else f"已取消置顶备忘录：{memo.content}"

        if act == "complete_memo":
            memo = self.complete_memo(target=target, done=True)
            return f"已将备忘标记为完成：{memo.content}"

        if act == "delete_memo":
            removed = self.delete_memo(target=target)
            if not removed:
                return f"未找到匹配 '{target}' 的备忘录。"
            return f"已删除备忘录：{'、'.join(m.content for m in removed)}"

        if act == "add_daily_task":
            extra: Dict[str, Any] = {}
            if str(settings_json or "").strip():
                try:
                    loaded = json.loads(str(settings_json).strip())
                    if isinstance(loaded, dict):
                        extra = loaded
                except Exception:
                    pass
            eff_desc = (
                str(description).strip()
                or str(extra.get("description") or "").strip()
                or str(note or "").strip()
            )
            eff_checklist = self._parse_checklist_input(checklist)
            if eff_checklist is None and "checklist" in extra:
                eff_checklist = self._parse_checklist_input(extra.get("checklist"))
            eff_interval = interval_days if (interval_days is not None and int(interval_days) >= 1) else extra.get("interval_days", 1)
            eff_weekdays = self._parse_weekday_list(repeat_weekdays)
            if eff_weekdays is None and "repeat_weekdays" in extra:
                eff_weekdays = self._parse_weekday_list(extra.get("repeat_weekdays"))
            raw_rt = str(repeat_type or "").strip().lower() or str(extra.get("repeat_type") or "").strip().lower()
            if eff_weekdays and raw_rt in ("", "daily"):
                eff_repeat_type = "weekdays"
            elif eff_interval is not None and int(eff_interval) > 1 and raw_rt in ("", "daily"):
                eff_repeat_type = "interval"
            else:
                eff_repeat_type = raw_rt or "daily"
            task = self.add_daily_task(
                title=target,
                time_str=start_time,
                remind=False if enable_remind is None else enable_remind,
                advance_min=15 if advance_min is None else advance_min,
                note=note,
                description=eff_desc,
                checklist=eff_checklist,
                repeat_type=eff_repeat_type,
                interval_days=eff_interval,
                repeat_weekdays=eff_weekdays,
                start_date=str(extra.get("start_date") or ""),
                end_date=str(extra.get("end_date") or ""),
            )
            rep = self.describe_task_repeat(task)
            mode = f"🔔准点必达({task.time} 提前{task.advance_min}分)" if (task.remind and task.time) else "🌿弹性关心(由判断模型择机督促)"
            return f"已添加周期任务《{task.title}》({rep})：{mode}（ID:{task.id}）。"

        if act == "complete_daily_task":
            task = self.complete_daily_task(
                target=target,
                done=True if enable_remind is None else enable_remind,
                date_str=date_str or "today",
            )
            return f"已打卡完成周期任务《{task.title}》（ID:{task.id}）。"

        if act == "update_daily_task":
            if _coerce_bool(today_only, False):
                tasks = self.storage.load_daily_tasks()
                matched = self._find_daily_task(target, tasks)
                if matched is None:
                    raise ValueError(f"未找到匹配 '{target}' 的周期任务")
                eff_date = self.resolve_date_str(date_str or "today").strftime("%Y-%m-%d")
                self.toggle_day_daily_task_remind(
                    date_str=eff_date,
                    task_id=matched.id,
                    enable_remind=enable_remind,
                    advance_min=advance_min,
                    time_str=start_time or None,
                )
                return f"已仅调整 {eff_date} 当天周期任务《{matched.title}》的提醒设置（不影响长期任务模板）。"
            extra = {}
            if str(settings_json or "").strip():
                try:
                    loaded = json.loads(str(settings_json).strip())
                    if isinstance(loaded, dict):
                        extra = loaded
                except Exception:
                    pass
            upd_desc = str(description).strip() if str(description or "").strip() else (extra.get("description") if "description" in extra else None)
            upd_checklist = self._parse_checklist_input(checklist)
            if upd_checklist is None and "checklist" in extra:
                upd_checklist = self._parse_checklist_input(extra.get("checklist"))
            upd_interval = interval_days if (interval_days is not None and int(interval_days) >= 1) else (extra.get("interval_days") if "interval_days" in extra else None)
            upd_weekdays = self._parse_weekday_list(repeat_weekdays)
            if upd_weekdays is None and "repeat_weekdays" in extra:
                upd_weekdays = self._parse_weekday_list(extra.get("repeat_weekdays"))
            raw_upd_rt = str(repeat_type).strip().lower() if str(repeat_type or "").strip() else (str(extra.get("repeat_type") or "").strip().lower() if "repeat_type" in extra else None)
            if upd_weekdays and raw_upd_rt in (None, "", "daily"):
                upd_repeat_type = "weekdays"
            elif upd_interval is not None and int(upd_interval) > 1 and raw_upd_rt in (None, "", "daily"):
                upd_repeat_type = "interval"
            else:
                upd_repeat_type = raw_upd_rt
            task = self.update_daily_task(
                target=target,
                time_str=start_time if start_time else None,
                remind=enable_remind,
                advance_min=advance_min,
                note=note or None,
                description=upd_desc,
                checklist=upd_checklist,
                repeat_type=upd_repeat_type,
                interval_days=upd_interval,
                repeat_weekdays=upd_weekdays,
                start_date=extra.get("start_date") if "start_date" in extra else None,
                end_date=extra.get("end_date") if "end_date" in extra else None,
            )
            rep = self.describe_task_repeat(task)
            mode = f"🔔准点必达({task.time})" if (task.remind and task.time) else "🌿弹性关心"
            return f"已更新周期任务《{task.title}》({rep})：{mode}。"

        if act == "delete_daily_task":
            removed = self.delete_daily_task(target=target)
            if not removed:
                return f"未找到匹配 '{target}' 的周期任务。"
            return f"已将周期任务移入回收站：{'、'.join(t.title for t in removed)}。"

        if act == "update_quiet_hours":
            saved = self.update_quiet_hours(quiet_hours or target)
            return f"已更新免打扰时段为：{saved or '已清空（全天允许）'}"

        if act in ("update_settings", "get_settings"):
            raw_json = str(settings_json or "").strip()
            if not raw_json and str(target or "").strip().startswith("{"):
                raw_json = str(target).strip()
            parsed: Dict[str, Any] = {}
            if raw_json:
                try:
                    loaded = json.loads(raw_json)
                except Exception as exc:
                    raise ValueError(
                        "settings_json 必须是合法的 JSON 对象字符串，"
                        '例如 \'{"pause_jev_during_busy": false, "quiet_hours": "23:45-07:00"}\''
                    ) from exc
                if not isinstance(loaded, dict):
                    raise ValueError("settings_json 必须是 JSON 对象（键值对），不能是数组或纯文本")
                parsed = dict(loaded)
            if str(quiet_hours or "").strip() and "quiet_hours" not in parsed:
                parsed["quiet_hours"] = str(quiet_hours).strip()
            if act == "get_settings" and not parsed:
                return self.update_runtime_preferences(None)
            return self.update_runtime_preferences(parsed or None)

        if act == "switch_profile":
            info = self.storage.switch_profile(target or profile_name)
            return f"已切换当前课表为：《{info['name']}》"

        if act == "create_profile":
            name = (target or profile_name).strip()
            if not name:
                raise ValueError("新建课表名称不能为空")
            info = self.storage.create_profile(name=name, semester_name=name, switch_to_new=True)
            return f"已新建并切换到课表：《{info['name']}》"

        raise ValueError(
            f"不支持的操作 action='{action}'。可用值：list_all, query_day, toggle_course_remind, "
            "add_course, update_course, delete_course, reschedule_course, move_day_courses, undo_reschedule, "
            "end_course_early, undo_end_course_early, cancel_course, cancel_day_courses, restore_cancel, "
            "add_schedule, update_schedule, complete_schedule, delete_schedule, "
            "add_memo, complete_memo, pin_memo, unpin_memo, delete_memo, "
            "add_daily_task, complete_daily_task, update_daily_task, "
            "delete_daily_task, update_quiet_hours, update_settings, switch_profile, create_profile。"
        )

    # ------------------ 面向轻量模型的极简多态 LLM 接口（v2.17.0） ------------------

    @staticmethod
    def _clean_llm_str(val: Any, strip_hash: bool = True) -> str:
        """清洗参数首尾空白、全角空格及多余前导 # 符号。"""
        text = str(val or "").replace("\u3000", " ").strip()
        if strip_hash:
            text = re.sub(r"^#+\s*", "", text).strip()
        return text

    @staticmethod
    def _parse_llm_when(when: str) -> Tuple[str, str, str]:
        """从复合 when 字符串中拆分 (date_token, start_time, end_time)。"""
        raw = ScheduleManager._clean_llm_str(when)
        if not raw:
            return "", "", ""
        norm = raw.replace("：", ":").replace("～", "~").replace("—", "-")
        start_time = ""
        end_time = ""

        # 1. 优先匹配 HH:MM-HH:MM 或 HH:MM~HH:MM
        m_range = re.search(r"(\d{1,2}:\d{2})\s*[-~至到]\s*(\d{1,2}:\d{2})", norm)
        if m_range:
            start_time = _normalize_hhmm(m_range.group(1))
            end_time = _normalize_hhmm(m_range.group(2))
            norm = (norm[:m_range.start()] + " " + norm[m_range.end():]).strip()
        else:
            # 2. 匹配单个 HH:MM
            m_single = re.search(r"\b(\d{1,2}:\d{2})\b", norm)
            if m_single:
                start_time = _normalize_hhmm(m_single.group(1))
                norm = (norm[:m_single.start()] + " " + norm[m_single.end():]).strip()
            else:
                # 3. 口语时间如 下午2点半 / 14点30分 / 9点
                m_cn = re.search(r"(上午|早上|凌晨|中午|下午|晚上|傍晚)?\s*(\d{1,2})\s*点\s*(半|\d{1,2})?\s*分?", norm)
                if m_cn:
                    period_word = m_cn.group(1) or ""
                    hh = int(m_cn.group(2))
                    mm_raw = m_cn.group(3) or ""
                    mm = 30 if mm_raw == "半" else (int(mm_raw) if mm_raw.isdigit() else 0)
                    if period_word in ("下午", "晚上", "傍晚") and 1 <= hh < 12:
                        hh += 12
                    elif period_word == "中午" and 1 <= hh <= 10:
                        hh += 12
                    if 0 <= hh <= 23 and 0 <= mm <= 59:
                        start_time = f"{hh:02d}:{mm:02d}"
                        norm = (norm[:m_cn.start()] + " " + norm[m_cn.end():]).strip()

        date_token = re.sub(r"\s+", " ", norm).strip(" ,，;；|-")
        return date_token, start_time, end_time

    def _parse_planner_note(self, note: str) -> Dict[str, Any]:
        """容错解析 mindful_planner 的 note 通用参数，提取结构化指令并保留自然备注。"""
        text = self._clean_llm_str(note, strip_hash=False)
        out: Dict[str, Any] = {
            "location": "",
            "remind_days_before": None,
            "is_important": None,
            "pinned": None,
            "enable_remind": None,
            "advance_min": None,
            "interval_days": None,
            "repeat_weekdays": None,
            "kind_hint": "",
            "clean_note": "",
        }
        if not text:
            return out

        work = text.replace("：", ":")

        # 提前N天提醒 / ddl=N
        m_days = re.search(r"(?:提前|前)\s*(\d{1,2})\s*天(?:硬?提醒)?", work)
        if not m_days:
            m_days = re.search(r"\b(?:ddl|days)\s*[=:]\s*(\d{1,2})\b", work, re.IGNORECASE)
        if m_days:
            out["remind_days_before"] = min(30, max(0, int(m_days.group(1))))
            if out["remind_days_before"] > 0:
                out["is_important"] = True
            work = work[:m_days.start()] + " " + work[m_days.end():]

        # 提前N分钟提醒
        m_adv = re.search(r"提前\s*(\d{1,3})\s*(?:分钟|分|min|m)\b", work, re.IGNORECASE)
        if m_adv:
            out["advance_min"] = min(180, max(0, int(m_adv.group(1))))
            work = work[:m_adv.start()] + " " + work[m_adv.end():]

        # 隔N天 / 每N天
        m_intv = re.search(r"(?:每隔|每|隔)\s*(\d{1,3})\s*天", work)
        if m_intv:
            out["interval_days"] = max(1, int(m_intv.group(1)))
            work = work[:m_intv.start()] + " " + work[m_intv.end():]

        # 指定星期：周1,3,5 / 每周一三五
        m_wds = re.search(
            r"(?:每周|每星期|星期|周)\s*([一二三四五六日天1-7](?:[\s,，、/]*[一二三四五六日天1-7])*)",
            work,
        )
        if m_wds:
            raw_wd = m_wds.group(1)
            if re.search(r"[,，、/\s]", raw_wd):
                parsed_wds = self._parse_weekday_list(raw_wd)
            else:
                parsed_wds = self._parse_weekday_list(list(raw_wd))
            if parsed_wds:
                out["repeat_weekdays"] = parsed_wds
                work = work[:m_wds.start()] + " " + work[m_wds.end():]

        # 显式地点/位置/教室
        m_loc = re.search(r"(?:地点|位置|教室|loc)\s*:\s*([^,，;；|\n]+)", work, re.IGNORECASE)
        if m_loc:
            out["location"] = m_loc.group(1).strip()
            work = work[:m_loc.start()] + " " + work[m_loc.end():]

        # 开关指令
        tokens = [t.strip() for t in re.split(r"[,，;；|\n]+", work) if t.strip()]
        kept_tokens: List[str] = []
        for tok in tokens:
            low = tok.lower()
            if low in ("取消置顶", "不置顶", "unpin"):
                out["pinned"] = False
                continue
            if low in ("置顶", "pin", "top"):
                out["pinned"] = True
                continue
            if low in ("取消重要", "普通"):
                out["is_important"] = False
                continue
            if low in ("重要", "ddl", "deadline", "⭐", "important", "重要ddl"):
                out["is_important"] = True
                continue
            if low in ("关闹钟", "关闭闹钟", "关闭提醒", "不提醒", "不用提醒", "关提醒", "静音", "弹性", "no_remind", "remind=false", "off"):
                out["enable_remind"] = False
                continue
            if low in ("开闹钟", "开启闹钟", "开启提醒", "准点", "必达", "remind=true", "on"):
                out["enable_remind"] = True
                continue
            if low in ("日程", "单次日程", "event", "schedule"):
                out["kind_hint"] = "event"
                continue
            if low in ("任务", "周期任务", "每日任务", "打卡", "周期", "task", "daily"):
                out["kind_hint"] = "task"
                continue
            if low in ("备忘", "备忘录", "memo"):
                out["kind_hint"] = "memo"
                continue

            # 行内子关键词剥离（如空格连接 "重要 记得带身份证"）
            sub = tok
            if re.search(r"\b(?:unpin)\b|取消置顶|不置顶", sub, re.IGNORECASE):
                out["pinned"] = False
                sub = re.sub(r"\b(?:unpin)\b|取消置顶|不置顶", "", sub, flags=re.IGNORECASE)
            elif re.search(r"置顶|\bpin\b", sub, re.IGNORECASE):
                out["pinned"] = True
                sub = re.sub(r"置顶|\bpin\b", "", sub, flags=re.IGNORECASE)
            if re.search(r"关闹钟|关闭提醒|不提醒|不用提醒", sub):
                out["enable_remind"] = False
                sub = re.sub(r"关闹钟|关闭提醒|不提醒|不用提醒", "", sub)
            elif re.search(r"开闹钟|开启提醒", sub):
                out["enable_remind"] = True
                sub = re.sub(r"开闹钟|开启提醒", "", sub)
            if re.search(r"重要|\bddl\b|⭐", sub, re.IGNORECASE):
                out["is_important"] = True
                sub = re.sub(r"重要|\bddl\b|⭐", "", sub, flags=re.IGNORECASE)

            sub = re.sub(r"\s+", " ", sub).strip(" ,，;；|-")
            if sub:
                kept_tokens.append(sub)

        out["clean_note"] = "，".join(kept_tokens)
        return out

    @staticmethod
    def _looks_like_room_token(token: str) -> bool:
        s = str(token or "").strip()
        if not s or len(s) > 24:
            return False
        if re.match(r"^[A-Za-z]{1,4}\s*[-_]?\s*\d{2,4}[A-Za-z]?$", s):
            return True
        if re.search(r"(楼|教室|室|教|馆|场|院|堂|实验室|中心|阶梯|机房)", s) and (
            re.search(r"\d", s) or len(s) <= 8
        ):
            return True
        return False

    def _parse_course_detail(self, detail: str) -> Dict[str, Any]:
        """解析 mindful_course 的 detail 复合参数。"""
        text = self._clean_llm_str(detail, strip_hash=False)
        out: Dict[str, Any] = {
            "start_time": "",
            "end_time": "",
            "start_period": None,
            "end_period": None,
            "reschedule_mode": "move",
            "enable_remind": None,
            "advance_min": None,
            "today_only": False,
            "location": None,
            "note": None,
            "clear_location": False,
            "clear_note": False,
            "raw": text,
        }
        if not text:
            return out

        work = text.replace("：", ":").replace("～", "~")

        # 节次 第1-2节 / 3-4节
        m_sec = re.search(r"第?\s*(\d{1,2})\s*(?:[-~至到]\s*(\d{1,2}))?\s*节", work)
        if m_sec:
            sp = int(m_sec.group(1))
            ep = int(m_sec.group(2)) if m_sec.group(2) else sp
            if 1 <= sp <= 20 and sp <= ep <= 20:
                out["start_period"] = sp
                out["end_period"] = ep
                work = work[:m_sec.start()] + " " + work[m_sec.end():]

        # 时间 HH:MM-HH:MM 或 HH:MM
        m_tr = re.search(r"(\d{1,2}:\d{2})\s*[-~至到]\s*(\d{1,2}:\d{2})", work)
        if m_tr:
            out["start_time"] = _normalize_hhmm(m_tr.group(1))
            out["end_time"] = _normalize_hhmm(m_tr.group(2))
            work = work[:m_tr.start()] + " " + work[m_tr.end():]
        else:
            m_t = re.search(r"\b(\d{1,2}:\d{2})\b", work)
            if m_t:
                out["start_time"] = _normalize_hhmm(m_t.group(1))
                work = work[:m_t.start()] + " " + work[m_t.end():]
            else:
                m_cn = re.search(r"(\d{1,2})\s*点\s*(半|\d{1,2})?\s*分?", work)
                if m_cn:
                    hh = int(m_cn.group(1))
                    mm_raw = m_cn.group(2) or ""
                    mm = 30 if mm_raw == "半" else (int(mm_raw) if mm_raw.isdigit() else 0)
                    if 0 <= hh <= 23 and 0 <= mm <= 59:
                        out["start_time"] = f"{hh:02d}:{mm:02d}"
                        work = work[:m_cn.start()] + " " + work[m_cn.end():]

        # 提前N分钟
        m_adv = re.search(r"提前\s*(\d{1,3})\s*(?:分钟|分|min|m)\b", work, re.IGNORECASE)
        if m_adv:
            out["advance_min"] = min(180, max(0, int(m_adv.group(1))))
            work = work[:m_adv.start()] + " " + work[m_adv.end():]

        # 显式教室 / 备注
        m_loc = re.search(r"(?:教室|地点|位置|loc)\s*:\s*([^,，;；|\n]+)", work, re.IGNORECASE)
        if m_loc:
            val = m_loc.group(1).strip()
            if val.lower() in ("清空", "清除", "恢复", "无", "none", "clear"):
                out["clear_location"] = True
            else:
                out["location"] = val
            work = work[:m_loc.start()] + " " + work[m_loc.end():]

        m_note = re.search(r"(?:备注|说明|note)\s*:\s*([^,，;；|\n]+)", work, re.IGNORECASE)
        if m_note:
            val = m_note.group(1).strip()
            if val.lower() in ("清空", "清除", "恢复", "无", "none", "clear"):
                out["clear_note"] = True
            else:
                out["note"] = val
            work = work[:m_note.start()] + " " + work[m_note.end():]

        tokens = [t.strip() for t in re.split(r"[,，;；|\n]+", work) if t.strip()]
        rest_tokens: List[str] = []
        for tok in tokens:
            low = tok.lower()
            if low in ("swap", "对调", "互换"):
                out["reschedule_mode"] = "swap"
                continue
            if low in ("replace", "覆盖"):
                out["reschedule_mode"] = "replace"
                continue
            if low in ("move", "搬运"):
                out["reschedule_mode"] = "move"
                continue
            if low in ("仅今日", "仅今天", "today_only", "今天", "今日"):
                out["today_only"] = True
                continue
            if low in ("关", "关闭", "关闹钟", "关闭闹钟", "关闭提醒", "不提醒", "静音", "off", "false"):
                out["enable_remind"] = False
                continue
            if low in ("开", "开启", "开闹钟", "开启闹钟", "开启提醒", "on", "true"):
                out["enable_remind"] = True
                continue
            if low in ("清空", "清除", "恢复", "clear", "none"):
                if out["location"] is None and out["note"] is None:
                    out["clear_location"] = True
                    out["clear_note"] = True
                continue
            rest_tokens.append(tok)

        for tok in rest_tokens:
            if out["location"] is None and not out["clear_location"] and self._looks_like_room_token(tok):
                out["location"] = tok
            elif out["note"] is None and not out["clear_note"]:
                out["note"] = tok
            elif out["note"]:
                out["note"] = f"{out['note']}，{tok}"

        return out

    def format_llm_query(
        self,
        target: str = "today",
        base_date: Optional[date] = None,
        limit: int = 5,
    ) -> str:
        """生成面向 LLM 的极简紧凑单行查询结果（无内部 UUID、限制条数、保留关键状态标签）。"""
        raw_q = self._clean_llm_str(target or "today")
        low_q = raw_q.lower()
        max_items = max(1, int(limit or 5))

        if low_q in ("all", "list_all", "全部", "所有", "全部课程", "所有课程", "profiles", "list_profiles", "课表列表"):
            now_dt = datetime.combine(base_date, datetime.now().time()) if base_date else datetime.now()
            ov = self.get_day_overview("today", base_dt=now_dt)
            stats = ov.get("stats", {})
            n_today = len(ov.get("courses", [])) + len(ov.get("today_schedules", []))
            n_evt = len(ov.get("upcoming_schedules", []))
            n_memo = stats.get("unfinished_memo_count", 0)
            n_task = stats.get("daily_total_count", 0)
            return f"概览: 今日{n_today}项 | 待办日程{n_evt} | 未完备忘{n_memo} | 周期{n_task} (明细查today/this_week/daily/memos;全表在WebUI)"

        if low_q in ("memos", "memo", "备忘", "备忘录"):
            memos = self.list_memos(include_done=False)
            if not memos:
                return "无未完备忘"
            shown = memos[:max_items]
            lines = [f"备忘({len(memos)}):"]
            for m in shown:
                pin_prefix = "📌" if m.pinned else ""
                txt = m.content.replace("\n", " ").strip()
                if len(txt) > 50:
                    txt = txt[:49] + "…"
                lines.append(f"{pin_prefix}{txt}")
            if len(memos) > max_items:
                lines.append(f"(+{len(memos) - max_items}条略)")
            return "\n".join(lines)

        if low_q in ("daily", "daily_tasks", "每日任务", "周期任务", "每日", "打卡"):
            tasks = self.list_daily_tasks(target_date=base_date)
            if not tasks:
                return "无周期任务"
            shown = tasks[:max_items]
            lines = [f"周期任务({len(tasks)}):"]
            for t in shown:
                mark = "✅" if t.get("done_today") else ("⏸" if not t.get("scheduled_today", True) else "⬜")
                t_str = t.get("time") or "弹性"
                rep = t.get("repeat_label", "每天")
                lines.append(f"{mark} {t_str} | {t['title']} | {rep}·连{t.get('streak', 0)}天")
            if len(tasks) > max_items:
                lines.append(f"(+{len(tasks) - max_items}项略)")
            return "\n".join(lines)

        if low_q in ("this_week", "week", "本周", "这周", "本周课表", "这周课表", "next_week", "下周", "下周课表"):
            pid = self.storage.get_active_profile_id()
            config = self.storage.load_config(profile_id=pid)
            courses = self.storage.load_courses(profile_id=pid)
            events = self.storage.load_events(profile_id=pid)
            cur_w = self.calculate_teaching_week(base_date or date.today(), config)
            target_w = cur_w + 1 if low_q in ("next_week", "下周", "下周课表") else cur_w
            parity = "单" if target_w % 2 == 1 else "双"
            try:
                monday_start = datetime.strptime(config.start_date, "%Y-%m-%d").date()
            except Exception:
                today_d = base_date or date.today()
                monday_start = today_d - timedelta(days=today_d.weekday())
            week_dates = {
                d: (monday_start + timedelta(days=(target_w - 1) * 7 + (d - 1))).strftime("%Y-%m-%d")
                for d in range(1, 8)
            }
            date_to_wd = {ymd: d for d, ymd in week_dates.items()}
            cancel_by_date: Dict[str, List[ScheduleEvent]] = {}
            for ev in events:
                if ev.type == "cancel_course" and ev.date in date_to_wd:
                    cancel_by_date.setdefault(ev.date, []).append(ev)

            by_wd: Dict[int, List[Tuple[str, str]]] = {d: [] for d in range(1, 8)}
            cancelled_notes: List[str] = []
            for c in courses:
                if target_w not in c.weeks:
                    continue
                c_date = week_dates.get(c.day_of_week, "")
                matched_cancel = next(
                    (ce for ce in cancel_by_date.get(c_date, []) if self._cancel_matches_course(ce, c)),
                    None,
                )
                if matched_cancel is not None:
                    st_lbl = self._classify_cancel_status(matched_cancel.note, matched_cancel.target_date)
                    cancelled_notes.append(f"{WEEKDAY_CN[c.day_of_week]}{c.name}({st_lbl})")
                    continue
                st, _ = self.get_course_time_range(c, config)
                loc = f"({c.location})" if c.location else ""
                by_wd[c.day_of_week].append((st, f"{st}{c.name}{loc}"))

            p_times = config.period_times or {}
            for ev in events:
                if ev.type != "makeup_course" or ev.date not in date_to_wd:
                    continue
                wd_num = date_to_wd[ev.date]
                sp = max(1, int(ev.start_period or 1))
                st = ev.start_time or str((p_times.get(str(sp)) or {}).get("start") or "08:00")
                loc = f"({ev.location})" if ev.location else ""
                by_wd[wd_num].append((st, f"{st}[调]{ev.title}{loc}"))

            lines = [f"第{target_w}周({parity}):"]
            for d in range(1, 8):
                if by_wd[d]:
                    items_sorted = [txt for _, txt in sorted(by_wd[d], key=lambda x: x[0])]
                    lines.append(f"{WEEKDAY_CN[d]}: {', '.join(items_sorted)}")
            if len(lines) == 1:
                lines.append("本周无课")
            if cancelled_notes:
                c_show = "、".join(cancelled_notes[:4])
                if len(cancelled_notes) > 4:
                    c_show += f"等{len(cancelled_notes)}门"
                lines.append(f"停/调: {c_show}")
            return "\n".join(lines)

        now_dt = datetime.combine(base_date, datetime.now().time()) if base_date else datetime.now()
        ov = self.get_day_overview(date_str=raw_q or "today", base_dt=now_dt)
        date_fmt = ov["date"]
        wd_cn = ov["weekday"]
        week_num = ov["week_num"]
        total_weeks = ov["total_weeks"]
        if week_num < 1:
            wk_txt = "未开学"
        elif week_num > total_weeks:
            wk_txt = "假期"
        else:
            wk_txt = f"第{week_num}周({'单' if week_num % 2 == 1 else '双'})"

        combined: List[Dict[str, Any]] = list(ov.get("courses", [])) + list(ov.get("today_schedules", []))
        combined.sort(key=lambda x: (x.get("start_time") or "00:00", 0 if x.get("kind") == "course" else 1))
        cancelled = list(ov.get("cancelled_courses", []))

        if not combined and not cancelled:
            return f"{date_fmt[5:]}({wd_cn}) {wk_txt} 无安排"

        lines = [f"{date_fmt[5:]}({wd_cn}) {wk_txt}:"]
        if combined:
            if len(combined) > max_items:
                priority = [x for x in combined if x.get("status") in ("ongoing", "upcoming", "all_day")]
                others = [x for x in combined if x.get("status") not in ("ongoing", "upcoming", "all_day")]
                chosen_ids = {id(x) for x in (priority + others)[:max_items]}
                shown = [x for x in combined if id(x) in chosen_ids][:max_items]
            else:
                shown = combined

            for item in shown:
                st = str(item.get("start_time") or "").strip()
                et = str(item.get("end_time") or "").strip()
                if item.get("kind") == "custom_event" and (not st or st == "00:00"):
                    t_part = "全天"
                elif st and et:
                    t_part = f"{st}-{et}"
                else:
                    t_part = st or "全天"

                tags: List[str] = []
                if item.get("location"):
                    tags.append(str(item["location"]))
                if item.get("is_rescheduled"):
                    tags.append("调入")
                if item.get("done"):
                    tags.append("已完成")
                elif item.get("early_ended"):
                    tags.append(f"提前下课@{item.get('ended_at') or ''}".rstrip("@"))
                elif item.get("is_important"):
                    tags.append("重要")
                if item.get("note"):
                    n_txt = str(item["note"]).replace("\n", " ").strip()
                    if len(n_txt) > 18:
                        n_txt = n_txt[:17] + "…"
                    tags.append(n_txt)
                tail = f" | {'·'.join(tags)}" if tags else ""
                lines.append(f"{t_part} | {item['title']}{tail}")

            if len(combined) > len(shown):
                lines.append(f"(+{len(combined) - len(shown)}项略)")

        if cancelled:
            c_parts = []
            for c_item in cancelled[:4]:
                c_note = str(c_item.get("note") or "").strip()
                c_td = str(c_item.get("target_date") or "").strip()
                c_lbl = str(c_item.get("status_label") or self._classify_cancel_status(c_note, c_td))
                c_parts.append(f"{c_item['title']}({c_lbl})")
            if len(cancelled) > 4:
                c_parts.append(f"等{len(cancelled)}门")
            lines.append(f"停/请假: {'、'.join(c_parts)}")

        return "\n".join(lines)

    def _resolve_planner_matches(
        self,
        target: str,
        kind_hint: str = "",
        date_hint: str = "",
        include_done: bool = False,
    ) -> List[Tuple[str, Any, str, int]]:
        """跨日程/周期任务/备忘统一匹配器，返回 [(kind, obj, label, score)]，score 越小越精确。"""
        key = self._clean_llm_str(target)
        if not key:
            return []
        norm_key = self._normalize_name_key(key)
        low_key = key.lower()

        if not kind_hint:
            if low_key.startswith(("evt_", "sched_")):
                kind_hint = "event"
            elif low_key.startswith("daily_"):
                kind_hint = "task"
            elif low_key.startswith("memo_"):
                kind_hint = "memo"

        hits: List[Tuple[str, Any, str, int]] = []

        if kind_hint in ("", "event"):
            eff_date = self.resolve_date_str(date_hint, prefer_future=True).strftime("%Y-%m-%d") if date_hint else ""
            events = [
                e for e in self.storage.load_events()
                if e.type == "custom_event" and (include_done or not e.done)
            ]
            for e in events:
                if eff_date and e.date != eff_date and e.id != key:
                    continue
                if e.id == key:
                    hits.append(("event", e, f"{e.date[5:]} {e.title}", 0))
                else:
                    n_title = self._normalize_name_key(e.title)
                    if n_title == norm_key:
                        hits.append(("event", e, f"{e.date[5:]} {e.title}", 1))
                    elif norm_key in n_title or n_title in norm_key:
                        hits.append(("event", e, f"{e.date[5:]} {e.title}", 2))

        if kind_hint in ("", "task"):
            tasks = [t for t in self.storage.load_daily_tasks() if t.enabled]
            for t in tasks:
                if t.id == key:
                    hits.append(("task", t, t.title, 0))
                else:
                    n_title = self._normalize_name_key(t.title)
                    if n_title == norm_key:
                        hits.append(("task", t, t.title, 1))
                    elif norm_key in n_title or n_title in norm_key:
                        hits.append(("task", t, t.title, 2))
                    elif len(norm_key) >= 2 and self._is_subsequence(norm_key, n_title):
                        hits.append(("task", t, t.title, 3))

        if kind_hint in ("", "memo"):
            memos = [m for m in self.storage.load_memos() if include_done or not m.done]
            for m in memos:
                if m.id == key:
                    hits.append(("memo", m, m.content[:30], 0))
                else:
                    n_content = self._normalize_name_key(m.content)
                    if n_content == norm_key:
                        hits.append(("memo", m, m.content[:30], 1))
                    elif norm_key in n_content or n_content in norm_key:
                        hits.append(("memo", m, m.content[:30], 2))

        if not hits:
            return []
        min_score = min(h[3] for h in hits)
        return [h for h in hits if h[3] == min_score]

    def handle_llm_planner(
        self,
        action: str = "query",
        target: str = "",
        when: str = "",
        note: str = "",
    ) -> str:
        """极简多态规划工具处理器（mindful_planner）：查询、日程DDL、备忘与周期打卡。"""
        raw_act = self._clean_llm_str(action or "query").lower()
        clean_target = self._clean_llm_str(target)
        clean_when = self._clean_llm_str(when)
        clean_note = self._clean_llm_str(note, strip_hash=False)

        query_tokens = ("today", "tomorrow", "day_after_tomorrow", "yesterday", "this_week", "next_week", "daily", "memos", "memo", "week")
        if raw_act in query_tokens and not clean_target:
            clean_target = raw_act
            raw_act = "query"

        act_map = {
            "query": "query",
            "get": "query",
            "list": "query",
            "search": "query",
            "add_event": "add_event",
            "add_schedule": "add_event",
            "create_event": "add_event",
            "edit_event": "edit_event",
            "update_event": "edit_event",
            "update_schedule": "edit_event",
            "add_memo": "add_memo",
            "memo": "add_memo",
            "add_task": "add_task",
            "add_daily_task": "add_task",
            "done": "done",
            "complete": "done",
            "finish": "done",
            "checkin": "done",
            "complete_event": "done",
            "complete_schedule": "done",
            "complete_task": "done",
            "complete_daily_task": "done",
            "complete_memo": "done",
            "del": "del",
            "delete": "del",
            "remove": "del",
            "delete_event": "del",
            "delete_schedule": "del",
            "delete_task": "del",
            "delete_daily_task": "del",
            "delete_memo": "del",
            "pin": "pin",
            "pin_memo": "pin",
            "unpin": "pin",
            "unpin_memo": "pin",
        }
        act = act_map.get(raw_act, raw_act)

        if act == "query":
            q_str = clean_target or clean_when or "today"
            return self.format_llm_query(target=q_str)

        parsed_when_date, start_t, end_t = self._parse_llm_when(clean_when)
        parsed_note = self._parse_planner_note(clean_note)

        if act == "add_event":
            if not clean_target:
                return "缺参: target(日程标题)"
            eff_days = parsed_note["remind_days_before"] if parsed_note["remind_days_before"] is not None else 0
            eff_imp = parsed_note["is_important"] if parsed_note["is_important"] is not None else (eff_days > 0)
            evt = self.add_schedule(
                title=clean_target,
                date_str=parsed_when_date or "today",
                start_time=start_t,
                end_time=end_t,
                location=parsed_note["location"],
                note=parsed_note["clean_note"],
                remind=True if parsed_note["enable_remind"] is None else parsed_note["enable_remind"],
                advance_min=parsed_note["advance_min"],
                is_important=eff_imp,
                remind_days_before=eff_days,
            )
            parts = [f"+日程 {evt.date[5:]}"]
            if evt.start_time:
                parts[0] += f" {evt.start_time}"
            parts[0] += f" {evt.title}"
            if evt.location:
                parts.append(evt.location)
            if evt.remind_days_before > 0:
                parts.append(f"DDL提前{evt.remind_days_before}天")
            elif evt.is_important:
                parts.append("重要")
            if not evt.remind:
                parts.append("关闹钟")
            return "OK | " + " | ".join(parts)

        if act == "edit_event":
            if not clean_target:
                return "缺参: target(日程标题或ID)"
            upd_days = parsed_note["remind_days_before"]
            upd_imp = parsed_note["is_important"]
            evt = self.update_schedule(
                target=clean_target,
                date_str=parsed_when_date or None,
                start_time=start_t or None,
                end_time=end_t or None,
                location=parsed_note["location"] or None,
                note=parsed_note["clean_note"] or None,
                remind=parsed_note["enable_remind"],
                advance_min=parsed_note["advance_min"],
                is_important=upd_imp,
                remind_days_before=upd_days,
            )
            parts = [f"改日程 {evt.date[5:]}"]
            if evt.start_time:
                parts[0] += f" {evt.start_time}"
            parts[0] += f" {evt.title}"
            if evt.remind_days_before > 0:
                parts.append(f"DDL提前{evt.remind_days_before}天")
            elif evt.is_important:
                parts.append("重要")
            if not evt.remind:
                parts.append("关闹钟")
            return "OK | " + " | ".join(parts)

        if act == "add_memo":
            pinned_flag = bool(parsed_note["pinned"] is True or parsed_note["is_important"] is True)
            content = clean_target
            if content and parsed_note["clean_note"] and parsed_note["clean_note"] != content:
                content = f"{content}（{parsed_note['clean_note']}）"
            elif not content:
                content = parsed_note["clean_note"] or clean_note
            if not content:
                return "缺参: target(备忘内容)"
            memo = self.add_memo(content=content, pinned=pinned_flag)
            pin_tag = "📌" if memo.pinned else ""
            return f"OK | +备忘 {pin_tag}{memo.content}"

        if act == "add_task":
            if not clean_target:
                return "缺参: target(任务名)"
            eff_wds = parsed_note["repeat_weekdays"]
            eff_intv = parsed_note["interval_days"] or 1
            if eff_wds:
                rep_type = "weekdays"
            elif eff_intv > 1:
                rep_type = "interval"
            else:
                rep_type = "daily"
            if parsed_note["enable_remind"] is not None:
                rem_flag = parsed_note["enable_remind"]
            else:
                rem_flag = bool(start_t)
            task = self.add_daily_task(
                title=clean_target,
                time_str=start_t,
                remind=rem_flag,
                advance_min=15 if parsed_note["advance_min"] is None else parsed_note["advance_min"],
                description=parsed_note["clean_note"],
                repeat_type=rep_type,
                interval_days=eff_intv,
                repeat_weekdays=eff_wds,
            )
            rep = self.describe_task_repeat(task)
            t_lbl = f"{task.time}" if (task.remind and task.time) else (f"{task.time}弹性" if task.time else "弹性")
            return f"OK | +周期 {task.title} | {rep}·{t_lbl}"

        if act == "pin":
            if not clean_target:
                return "缺参: target(备忘关键词)"
            want_pin: Optional[bool]
            if raw_act in ("unpin", "unpin_memo") or parsed_note["pinned"] is False:
                want_pin = False
            elif parsed_note["pinned"] is True:
                want_pin = True
            else:
                want_pin = True
            memo = self.toggle_memo_pin(target=clean_target, pinned=want_pin)
            lbl = "置顶备忘" if memo.pinned else "取消置顶"
            return f"OK | {lbl} {memo.content}"

        if act in ("done", "del"):
            if not clean_target:
                return f"缺参: target({'标题/关键词' if act == 'done' else '待删关键词'})"
            include_done = act == "del"
            hits = self._resolve_planner_matches(
                target=clean_target,
                kind_hint=parsed_note["kind_hint"],
                date_hint=parsed_when_date,
                include_done=include_done,
            )
            if not hits:
                return f"未找到: {clean_target}"
            kinds = {h[0] for h in hits}
            if len(kinds) > 1 or (len(hits) > 1 and hits[0][3] >= 2):
                cand = " | ".join(
                    f"[{'日程' if k == 'event' else ('周期' if k == 'task' else '备忘')}]{lbl}({obj.id})"
                    for k, obj, lbl, _ in hits[:4]
                )
                return f"多项匹配请指明类型或ID: {cand}"

            kind, obj, _, _ = hits[0]
            if act == "done":
                if kind == "event":
                    evt = self.update_schedule(target=obj.id, done=True)
                    return f"OK | 完成日程 {evt.date[5:]} {evt.title}"
                if kind == "task":
                    eff_d = parsed_when_date or "today"
                    task = self.complete_daily_task(target=obj.id, done=True, date_str=eff_d)
                    ref_d = self.resolve_date_str(eff_d)
                    streak = self._calc_task_streak(task, ref_d)
                    return f"OK | 打卡 {task.title} (连{streak}天)"
                memo = self.complete_memo(target=obj.id, done=True)
                return f"OK | 完成备忘 {memo.content}"

            # act == "del"
            if kind == "event":
                removed = self.delete_schedule(target=obj.id)
                return f"OK | 删日程 {removed[0].title if removed else obj.title}"
            if kind == "task":
                removed = self.delete_daily_task(target=obj.id)
                return f"OK | 删周期 {removed[0].title if removed else obj.title}"
            removed = self.delete_memo(target=obj.id)
            return f"OK | 删备忘 {removed[0].content if removed else obj.content}"

        return f"无效action: {action} (可选: query|add_event|edit_event|add_memo|add_task|done|del|pin)"

    def handle_llm_course(
        self,
        action: str = "cancel",
        course: str = "",
        date: str = "today",
        to_date: str = "",
        detail: str = "",
    ) -> str:
        """极简多态课表工具处理器（mindful_course）：请假/放假/恢复/提前下课/调课/仅今日改教室备注。"""
        raw_act = self._clean_llm_str(action or "cancel").lower()
        clean_course = self._clean_llm_str(course)
        clean_date = self._clean_llm_str(date or "today") or "today"
        clean_to = self._clean_llm_str(to_date)
        clean_detail = self._clean_llm_str(detail, strip_hash=False)

        if raw_act in (
            "add",
            "add_course",
            "delete",
            "delete_course",
            "remove_course",
            "switch",
            "switch_profile",
            "create_profile",
        ):
            return "不支持: 固定课表增删与档案切换请在侧边栏WebUI操作"

        act_map = {
            "cancel": "cancel",
            "cancel_course": "cancel",
            "leave": "cancel",
            "ask_leave": "cancel",
            "leave_course": "cancel",
            "holiday": "cancel",
            "cancel_day": "cancel",
            "cancel_day_courses": "cancel",
            "restore": "restore",
            "restore_cancel": "restore",
            "undo_cancel": "restore",
            "uncancel": "restore",
            "restore_course": "restore",
            "end_early": "end_early",
            "end_course_early": "end_early",
            "early_end": "end_early",
            "finish_early": "end_early",
            "undo_early": "undo_early",
            "undo_end_early": "undo_early",
            "undo_end_course_early": "undo_early",
            "move": "move",
            "reschedule": "move",
            "reschedule_course": "move",
            "move_course": "move",
            "move_day": "move_day",
            "move_day_courses": "move_day",
            "reschedule_day": "move_day",
            "swap_day": "move_day",
            "swap_day_courses": "move_day",
            "undo_move": "undo_move",
            "undo_reschedule": "undo_move",
            "cancel_reschedule": "undo_move",
            "revert_reschedule": "undo_move",
            "temp_edit": "temp_edit",
            "edit_today": "temp_edit",
            "update_today": "temp_edit",
            "change_room": "temp_edit",
            "edit_course": "temp_edit",
            "update_course": "temp_edit",
            "remind": "remind",
            "toggle_remind": "remind",
            "toggle_course_remind": "remind",
            "alarm": "remind",
        }
        act = act_map.get(raw_act, raw_act)
        parsed = self._parse_course_detail(clean_detail)

        if act == "cancel":
            all_day_tokens = ("", "all", "*", "全天", "整天", "全部", "放假", "所有", "所有课", "所有课程", "全天课程")
            if clean_course.lower() in all_day_tokens or raw_act in ("holiday", "cancel_day", "cancel_day_courses"):
                eff_note = clean_detail or "放假停课"
                res = self.cancel_day_courses(from_date=clean_date, to_date=clean_to, note=eff_note)
                cnt = res.get("cancelled_count", 0)
                span = res["from_date"] if res["from_date"] == res["to_date"] else f"{res['from_date']}~{res['to_date']}"
                if cnt == 0:
                    return f"无课可停: {span}"
                lbl = "放假停课" if "假" in eff_note else "已停课"
                return f"OK | {lbl} {span} {cnt}节 (组:{res['group_id']})"

            default_note = "请假" if raw_act in ("leave", "ask_leave", "leave_course") else "临时停课"
            eff_note = clean_detail or default_note
            changed, msg = self.cancel_course(
                title=clean_course,
                date_str=clean_date,
                note=eff_note,
                to_date=clean_to,
            )
            eff_d = self.resolve_date_str(clean_date, prefer_future=True).strftime("%Y-%m-%d")
            status_lbl = self._classify_cancel_status(eff_note)
            if changed:
                return f"OK | {status_lbl} {eff_d[5:]} {clean_course}"
            return f"已标记{status_lbl}: {eff_d[5:]} {clean_course}" if "已" in msg else msg

        if act == "restore":
            res = self.restore_cancelled_course_flexible(
                target=clean_course,
                date_str=clean_date,
                to_date=clean_to,
            )
            if "restored_count" in res:
                dates = res.get("dates") or []
                span = dates[0][5:] if len(dates) == 1 else (f"{dates[0][5:]}~{dates[-1][5:]}" if dates else clean_date)
                return f"OK | 恢复上课 {span} {res['restored_count']}节"
            return f"OK | 恢复上课 {str(res.get('date') or clean_date)[5:]} {res.get('title') or clean_course}"

        if act == "end_early":
            res = self.end_course_early(
                title=clean_course,
                date_str=clean_date,
                ended_at=parsed["start_time"],
            )
            return f"OK | 提前下课 {res['date'][5:]} {res['title']} @{res['ended_at']}"

        if act == "undo_early":
            res = self.undo_end_course_early(
                title=clean_course,
                date_str=clean_date,
            )
            return f"OK | 撤销提前下课 {res['date'][5:]} {res['title']}"

        if act == "move":
            if not clean_course or not clean_to:
                return "缺参: course(课名) 与 to_date(目标日期)"
            res = self.reschedule_course(
                target=clean_course,
                from_date=clean_date,
                to_date=clean_to,
                start_period=parsed["start_period"],
                end_period=parsed["end_period"],
                start_time=parsed["start_time"],
                end_time=parsed["end_time"],
                location=parsed["location"] or "",
                note=parsed["note"] or "",
            )
            loc_part = f" {res['location']}" if res.get("location") else ""
            conf_part = f" ⚠️冲突:{','.join(c['title'] for c in res['conflicts'][:2])}" if res.get("conflicts") else ""
            return f"OK | 调课 {res['course_name']} {res['from_date'][5:]}->{res['to_date'][5:]} {res['start_time']}{loc_part} (组:{res['group_id']}){conf_part}"

        if act == "move_day":
            if not clean_to:
                return "缺参: to_date(目标日期)"
            mode = "swap" if ("swap" in raw_act) else parsed["reschedule_mode"]
            res = self.move_day_courses(
                from_date=clean_date,
                to_date=clean_to,
                mode=mode,
                note=parsed["note"] or "",
            )
            return f"OK | 整天调课({res['mode']}) {res['from_date'][5:]}->{res['to_date'][5:]} {res['moved_count']}门 (组:{res['group_id']})"

        if act == "undo_move":
            if not clean_course:
                return "缺参: course(课名或组ID)"
            res = self.undo_reschedule(
                target_id=clean_course,
                date_str=clean_date if (clean_date and clean_date.lower() != "today") else "",
            )
            return f"OK | 撤销调课 {clean_course} (-{res['removed_count']}条)"

        if act == "temp_edit":
            if not clean_course:
                return "缺参: course(课名)"
            eff_date = self.resolve_date_str(clean_date).strftime("%Y-%m-%d")
            ov = self.get_day_overview(date_str=eff_date)
            day_hit = self._match_day_course_item(ov.get("courses", []), title=clean_course)
            if day_hit is not None:
                cid = day_hit["id"]
                cname = day_hit["title"]
            else:
                matched_list = self._find_courses(clean_course)
                if not matched_list:
                    return f"未找到课程: {clean_course}"
                cid = matched_list[0].id
                cname = matched_list[0].name

            loc_arg: Optional[str] = "" if parsed["clear_location"] else parsed["location"]
            note_arg: Optional[str] = "" if parsed["clear_note"] else parsed["note"]
            en_rem = parsed["enable_remind"]
            adv_m = parsed["advance_min"]
            if loc_arg is None and note_arg is None and en_rem is None and adv_m is None:
                return "缺参: detail(临时教室/备注/闹钟)"

            parts: List[str] = []
            if loc_arg is not None or note_arg is not None:
                self.set_day_course_meta(
                    date_str=eff_date,
                    course_id=cid,
                    location=loc_arg,
                    note=note_arg,
                )
                if loc_arg == "":
                    parts.append("恢复教室")
                elif loc_arg is not None:
                    parts.append(f"教室={loc_arg}")
                if note_arg == "":
                    parts.append("清空备注")
                elif note_arg is not None:
                    parts.append(f"备注={note_arg}")
            if en_rem is not None or adv_m is not None:
                self.toggle_day_course_remind(
                    date_str=eff_date,
                    course_id=cid,
                    enable_remind=en_rem,
                    advance_min=adv_m,
                )
                if en_rem is not None:
                    parts.append(f"闹钟={'开' if en_rem else '关'}")
                if adv_m is not None:
                    parts.append(f"提前{adv_m}分")
            return f"OK | 仅今日 {eff_date[5:]} {cname} | {' '.join(parts)}"

        if act == "remind":
            if not clean_course:
                return "缺参: course(课名)"
            if parsed["today_only"]:
                eff_date = self.resolve_date_str(clean_date).strftime("%Y-%m-%d")
                ov = self.get_day_overview(date_str=eff_date)
                day_hit = self._match_day_course_item(ov.get("courses", []), title=clean_course)
                if day_hit is not None:
                    cid = day_hit["id"]
                    cname = day_hit["title"]
                else:
                    matched_list = self._find_courses(clean_course)
                    if not matched_list:
                        return f"未找到课程: {clean_course}"
                    cid = matched_list[0].id
                    cname = matched_list[0].name
                self.toggle_day_course_remind(
                    date_str=eff_date,
                    course_id=cid,
                    enable_remind=parsed["enable_remind"],
                    advance_min=parsed["advance_min"],
                )
                return f"OK | 仅今日闹钟 {eff_date[5:]} {cname}"

            updated = self.toggle_course_remind(
                target_name=clean_course,
                enable_remind=parsed["enable_remind"],
                advance_min=parsed["advance_min"],
            )
            names = ",".join(c.name for c in updated[:2])
            c0 = updated[0]
            return f"OK | 闹钟 {names} {'开' if c0.remind else '关'} 提前{c0.advance_min}分"

        return f"无效action: {action} (可选: cancel|restore|end_early|undo_early|move|move_day|undo_move|temp_edit|remind)"

    # ------------------ 导入 / 导出工具（兼容原侧边栏 WebUI） ------------------

    @staticmethod
    def parse_json_content(content: str) -> Tuple[List[Course], Optional[Dict[str, Any]]]:
        data = json.loads(content.strip())
        extracted_config: Optional[Dict[str, Any]] = None

        if isinstance(data, dict):
            if "config" in data and isinstance(data["config"], dict):
                extracted_config = data["config"]
            raw_list = data.get("courses") or data.get("data") or data.get("schedule") or []
        elif isinstance(data, list):
            raw_list = data
        else:
            raise ValueError("JSON 课表格式无效：根节点必须是数组或包含 courses 字段的对象。")

        if not isinstance(raw_list, list):
            raise ValueError("JSON 课表 courses 字段必须是数组。")

        courses: List[Course] = []
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("course_name") or item.get("courseName") or item.get("title") or ""
            if not str(name).strip():
                continue
            course_dict = {
                "id": item.get("id") or f"course_{uuid.uuid4().hex[:8]}",
                "name": name,
                "teacher": item.get("teacher") or item.get("teacher_name") or item.get("instructor") or "",
                "location": item.get("location") or item.get("room") or item.get("classroom") or item.get("place") or "",
                "day_of_week": item.get("day_of_week") or item.get("dayOfWeek") or item.get("weekday") or item.get("day") or 1,
                "start_period": item.get("start_period") or item.get("startPeriod") or item.get("start_section") or item.get("start_node") or 1,
                "end_period": item.get("end_period") or item.get("endPeriod") or item.get("end_section") or item.get("end_node") or 1,
                "start_time": item.get("start_time") or "",
                "end_time": item.get("end_time") or "",
                "weeks": item.get("weeks") or item.get("week_list") or list(range(1, 17)),
                "color": item.get("color") or COURSE_PALETTE[idx % len(COURSE_PALETTE)],
                "remind": item.get("remind", True),
                "advance_min": item.get("advance_min", 30),
            }
            courses.append(Course.from_dict(course_dict))
        return courses, extracted_config

    @staticmethod
    def parse_ics_content(content: str, config: SemesterConfig) -> List[Course]:
        if Calendar is None:
            raise RuntimeError("未安装 icalendar 依赖库，请先执行 pip install icalendar>=5.0.0")

        cal = Calendar.from_ical(content)
        try:
            semester_start = datetime.strptime(config.start_date, "%Y-%m-%d").date()
        except Exception:
            today = date.today()
            semester_start = today - timedelta(days=today.weekday())

        semester_start_monday = semester_start - timedelta(days=semester_start.weekday())
        max_end_date = semester_start_monday + timedelta(days=max(config.total_weeks, 30) * 7)

        raw_occurrences: List[Dict[str, Any]] = []
        earliest_dt: Optional[date] = None

        for component in cal.walk():
            if component.name != "VEVENT":
                continue
            summary = str(component.get("SUMMARY", "")).strip()
            location = str(component.get("LOCATION", "")).strip()
            description = str(component.get("DESCRIPTION", "")).strip()
            course_name, teacher, loc = _extract_teacher_and_location(summary, location, description)

            dtstart_raw = component.get("DTSTART")
            first_dt = _to_naive_local_datetime(dtstart_raw) if dtstart_raw else None
            if not first_dt:
                continue

            local_max_end = max(max_end_date, first_dt.date() + timedelta(days=30 * 7))
            for occ_start, occ_end in _expand_vevent_dates(component, local_max_end):
                occ_date = occ_start.date()
                if earliest_dt is None or occ_date < earliest_dt:
                    earliest_dt = occ_date
                raw_occurrences.append(
                    {
                        "name": course_name,
                        "teacher": teacher,
                        "location": loc,
                        "start_dt": occ_start,
                        "end_dt": occ_end,
                        "description": description,
                    }
                )

        if not raw_occurrences:
            return []

        in_range_count = sum(
            1
            for occ in raw_occurrences
            if 1 <= ((occ["start_dt"].date() - semester_start_monday).days // 7 + 1) <= config.total_weeks
        )
        ref_monday = (
            earliest_dt - timedelta(days=earliest_dt.weekday())
            if in_range_count == 0 and earliest_dt is not None
            else semester_start_monday
        )

        grouped: Dict[Tuple[str, str, str, int, int, int], List[int]] = {}
        for occ in raw_occurrences:
            occ_date = occ["start_dt"].date()
            day_of_week = occ_date.weekday() + 1
            week_num = (occ_date - ref_monday).days // 7 + 1
            if week_num < 1 or week_num > max(config.total_weeks, 30):
                continue

            s_min = occ["start_dt"].hour * 60 + occ["start_dt"].minute
            e_min = occ["end_dt"].hour * 60 + occ["end_dt"].minute
            start_p, end_p = _match_periods(s_min, e_min, config.period_times)

            sec_match = re.search(r"第\s*(\d+)\s*[-~至到]\s*(\d+)\s*节", occ["description"])
            if sec_match:
                sp, ep = int(sec_match.group(1)), int(sec_match.group(2))
                if 1 <= sp <= ep <= 20:
                    start_p, end_p = sp, ep

            key = (occ["name"], occ["teacher"], occ["location"], day_of_week, start_p, end_p)
            grouped.setdefault(key, []).append(week_num)

        courses: List[Course] = []
        color_map: Dict[str, str] = {}
        for (name, teacher, loc, day_of_week, start_p, end_p), weeks in grouped.items():
            if name not in color_map:
                color_map[name] = COURSE_PALETTE[len(color_map) % len(COURSE_PALETTE)]
            courses.append(
                Course(
                    id=f"course_{uuid.uuid4().hex[:8]}",
                    name=name,
                    teacher=teacher,
                    location=loc,
                    day_of_week=day_of_week,
                    start_period=start_p,
                    end_period=end_p,
                    weeks=sorted(set(weeks)),
                    color=color_map[name],
                    remind=True,
                    advance_min=30,
                )
            )
        courses.sort(key=lambda c: (c.day_of_week, c.start_period, c.end_period, c.name))
        return courses

    @staticmethod
    def export_json_content(
        config: SemesterConfig,
        courses: List[Course],
        events: Optional[List[Any]] = None,
        courses_only: bool = False,
    ) -> str:
        course_dicts = [c.to_dict() if hasattr(c, "to_dict") else dict(c) for c in courses]
        if courses_only:
            return json.dumps(course_dicts, ensure_ascii=False, indent=2)
        event_dicts = [e.to_dict() if hasattr(e, "to_dict") else dict(e) for e in (events or [])]
        payload = {
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "version": "2.0.0",
            "config": config.to_dict(),
            "courses": course_dicts,
            "events": event_dicts,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def export_ics_content(
        config: SemesterConfig,
        courses: List[Course],
        events: Optional[List[Any]] = None,
        include_events: bool = True,
    ) -> str:
        try:
            start_dt = datetime.strptime(config.start_date, "%Y-%m-%d").date()
        except Exception:
            today = date.today()
            start_dt = today - timedelta(days=today.weekday())
        monday_start = start_dt - timedelta(days=start_dt.weekday())
        now_utc_str = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        p_times = config.period_times or {}

        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//AstrBot//Schedule Plugin 2.0//CN",
            "CALSCALE:GREGORIAN",
            "METHOD:PUBLISH",
            f"X-WR-CALNAME:{_escape_ics_text(config.semester_name)}",
            "X-WR-TIMEZONE:Asia/Shanghai",
        ]

        cancelled_ids = set()
        cancelled_titles = set()
        if events:
            for e in events:
                e_type = getattr(e, "type", "") or (e.get("type") if isinstance(e, dict) else "")
                if e_type == "cancel_course":
                    e_date = getattr(e, "date", "") or (e.get("date") if isinstance(e, dict) else "")
                    e_cid = getattr(e, "target_course_id", "") or (e.get("target_course_id") if isinstance(e, dict) else "")
                    e_title = getattr(e, "title", "") or (e.get("title") if isinstance(e, dict) else "")
                    if e_date and e_cid:
                        cancelled_ids.add((e_date, str(e_cid)))
                    elif e_date and e_title:
                        cancelled_titles.add((e_date, str(e_title).strip().lower()))

        for course in courses:
            start_str = course.start_time or p_times.get(str(course.start_period), {}).get("start", "08:00")
            end_str = course.end_time or p_times.get(str(course.end_period), {}).get("end", "09:40")
            t_start = _parse_hhmm(start_str, 8, 0)
            t_end = _parse_hhmm(end_str, 9, 40)
            p_label = (
                f"第{course.start_period}节"
                if course.start_period == course.end_period
                else f"第{course.start_period}-{course.end_period}节"
            )

            for w in sorted(set(course.weeks)):
                if w < 1 or w > max(config.total_weeks, 30):
                    continue
                class_date = monday_start + timedelta(days=(w - 1) * 7 + (course.day_of_week - 1))
                class_date_str = class_date.strftime("%Y-%m-%d")
                if (class_date_str, course.id) in cancelled_ids or (
                    class_date_str,
                    course.name.strip().lower(),
                ) in cancelled_titles:
                    continue

                dt_start = datetime.combine(class_date, t_start).strftime("%Y%m%dT%H%M%S")
                dt_end = datetime.combine(class_date, t_end).strftime("%Y%m%dT%H%M%S")
                uid = f"{course.id}_w{w}_{class_date.strftime('%Y%m%d')}@astrbot.schedule"
                desc_parts = [f"教学周：第{w}周", f"节次：{p_label}"]
                if course.teacher:
                    desc_parts.append(f"教师：{course.teacher}")
                if course.location:
                    desc_parts.append(f"教室：{course.location}")

                lines.extend(
                    [
                        "BEGIN:VEVENT",
                        f"UID:{uid}",
                        f"DTSTAMP:{now_utc_str}",
                        f"DTSTART;TZID=Asia/Shanghai:{dt_start}",
                        f"DTEND;TZID=Asia/Shanghai:{dt_end}",
                        f"SUMMARY:{_escape_ics_text(course.name)}",
                        f"LOCATION:{_escape_ics_text(course.location)}",
                        f"DESCRIPTION:{'\\n'.join(_escape_ics_text(p) for p in desc_parts)}",
                        "END:VEVENT",
                    ]
                )

        if include_events and events:
            for e in events:
                e_dict = e.to_dict() if hasattr(e, "to_dict") else (e if isinstance(e, dict) else {})
                e_type = e_dict.get("type")
                if e_type not in ("custom_event", "makeup_course"):
                    continue
                e_date_str = str(e_dict.get("date", "")).strip()
                if not e_date_str:
                    continue
                try:
                    e_date = datetime.strptime(e_date_str, "%Y-%m-%d").date()
                except Exception:
                    continue
                if e_type == "makeup_course":
                    sp = int(e_dict.get("start_period") or 1)
                    ep = max(sp, int(e_dict.get("end_period") or sp))
                    st_raw = e_dict.get("start_time") or p_times.get(str(sp), {}).get("start", "08:00")
                    et_raw = e_dict.get("end_time") or p_times.get(str(ep), {}).get("end", "09:40")
                    t_start = _parse_hhmm(st_raw, 8, 0)
                    t_end = _parse_hhmm(et_raw, 9, 40)
                    if t_end <= t_start:
                        t_end = (datetime.combine(e_date, t_start) + timedelta(hours=1)).time()
                    p_label = f"第{sp}节" if sp == ep else f"第{sp}-{ep}节"
                    desc_parts = [f"节次：{p_label}"]
                    if e_dict.get("origin_date"):
                        desc_parts.append(f"原日期：{e_dict['origin_date']}")
                    if e_dict.get("teacher"):
                        desc_parts.append(f"教师：{e_dict['teacher']}")
                    if e_dict.get("location"):
                        desc_parts.append(f"教室：{e_dict['location']}")
                    if e_dict.get("note"):
                        desc_parts.append(f"备注：{e_dict['note']}")
                    summary_txt = f"[调课] {e_dict.get('title', '调入课程')}"
                    desc_txt = "\\n".join(_escape_ics_text(p) for p in desc_parts)
                else:
                    t_start = _parse_hhmm(e_dict.get("start_time") or "09:00", 9, 0)
                    t_end = _parse_hhmm(e_dict.get("end_time") or "10:00", 10, 0)
                    if t_end <= t_start:
                        t_end = (datetime.combine(e_date, t_start) + timedelta(hours=1)).time()
                    summary_txt = f"[日程] {e_dict.get('title', '临时日程')}"
                    desc_txt = _escape_ics_text(e_dict.get("note", ""))

                dt_start = datetime.combine(e_date, t_start).strftime("%Y%m%dT%H%M%S")
                dt_end = datetime.combine(e_date, t_end).strftime("%Y%m%dT%H%M%S")
                uid = f"{e_dict.get('id', uuid.uuid4().hex[:8])}@astrbot.schedule"
                lines.extend(
                    [
                        "BEGIN:VEVENT",
                        f"UID:{uid}",
                        f"DTSTAMP:{now_utc_str}",
                        f"DTSTART;TZID=Asia/Shanghai:{dt_start}",
                        f"DTEND;TZID=Asia/Shanghai:{dt_end}",
                        f"SUMMARY:{_escape_ics_text(summary_txt)}",
                        f"LOCATION:{_escape_ics_text(e_dict.get('location', ''))}",
                        f"DESCRIPTION:{desc_txt}",
                        "END:VEVENT",
                    ]
                )

        lines.append("END:VCALENDAR")
        return "\r\n".join(lines)
