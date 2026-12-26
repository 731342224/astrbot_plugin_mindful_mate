"""底层统一数据层：负责课程、日程、备忘录、多课表档案、会话绑定与防重状态的协程/线程安全读写与无损迁移。"""

import asyncio
import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_PERIOD_TIMES: Dict[str, Dict[str, str]] = {
    "1": {"start": "08:00", "end": "08:45"},
    "2": {"start": "08:55", "end": "09:40"},
    "3": {"start": "10:00", "end": "10:45"},
    "4": {"start": "10:55", "end": "11:40"},
    "5": {"start": "14:00", "end": "14:45"},
    "6": {"start": "14:55", "end": "15:40"},
    "7": {"start": "16:00", "end": "16:45"},
    "8": {"start": "16:55", "end": "17:40"},
    "9": {"start": "19:00", "end": "19:45"},
    "10": {"start": "19:55", "end": "20:40"},
    "11": {"start": "20:50", "end": "21:35"},
    "12": {"start": "21:45", "end": "22:30"},
}

DEFAULT_RUNTIME_SETTINGS: Dict[str, Any] = {
    "enable_context_banner": True,
    "enable_proactive_reminder": False,
    "enable_course_reminders": True,
    "enable_schedule_reminders": True,
    "enable_daily_task_reminders": True,
    "default_course_advance_min": 30,
    "default_schedule_advance_min": 30,
    "quiet_hours": "00:30-08:00",
    "mute_hard_reminders_in_quiet": False,
    "pause_jev_during_busy": True,
    "enable_jev_sentinel": True,
    "jev_provider_id": "",
    "jev_protocol": "auto",
    "jev_threshold": 0.65,
    "jev_fallback_to_main_llm": False,
    "jev_api_base": "",
    "jev_api_key": "",
    "jev_model": "",
    "jev_check_interval_min": 45,
    "jev_timeout_sec": 25,
    "jev_context_turns": 4,
    "chat_cooldown_hours": 3.0,
    "max_daily_proactive": 0,
    "trash_retention_days": 7,
    "wakeup_mode": "auto",
    "health_integration_enabled": False,
    "health_snapshot_path": "",
    "health_snapshot_ttl_min": 240,
    "health_rest_dnd_enabled": True,
    "health_consumed_retention_days": 7,
}

COURSE_PALETTE = [
    "#4F46E5",
    "#0EA5E9",
    "#10B981",
    "#F59E0B",
    "#EC4899",
    "#8B5CF6",
    "#EF4444",
    "#14B8A6",
    "#F97316",
    "#3B82F6",
]


def _short_uuid() -> str:
    return uuid.uuid4().hex[:8]


def mask_secret(secret: Any) -> str:
    """对敏感密钥进行脱敏显示，绝不向前端或日志泄露完整明文。"""
    text = str(secret or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return "****"
    return f"{text[:4]}****{text[-4:]}"


def _coerce_bool(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    text = str(val).strip().lower()
    if text in ("true", "1", "yes", "on", "y", "开", "开启", "是"):
        return True
    if text in ("false", "0", "no", "off", "n", "关", "关闭", "否"):
        return False
    return default


def _coerce_int(val: Any, default: int, minimum: Optional[int] = None) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        num = default
    if minimum is not None:
        num = max(minimum, num)
    return num


@dataclass
class SemesterConfig:
    """学期与作息配置模型 (config.json)"""

    semester_name: str = "2026-2027第一学期"
    start_date: str = "2026-09-07"
    total_weeks: int = 20
    enable_reminder: bool = False
    remind_advance_minutes: int = 30
    period_times: Dict[str, Dict[str, str]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_PERIOD_TIMES.items()}
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SemesterConfig":
        raw_periods = data.get("period_times")
        if isinstance(raw_periods, dict) and raw_periods:
            period_times = {
                str(k): {
                    "start": str(v.get("start", "08:00")).strip(),
                    "end": str(v.get("end", "08:45")).strip(),
                }
                for k, v in raw_periods.items()
                if isinstance(v, dict)
            }
        else:
            period_times = {k: dict(v) for k, v in DEFAULT_PERIOD_TIMES.items()}

        return cls(
            semester_name=str(data.get("semester_name") or "2026-2027第一学期").strip(),
            start_date=str(data.get("start_date") or "2026-09-07").strip(),
            total_weeks=_coerce_int(data.get("total_weeks"), 20, minimum=1),
            enable_reminder=_coerce_bool(data.get("enable_reminder"), False),
            remind_advance_minutes=_coerce_int(data.get("remind_advance_minutes"), 30, minimum=1),
            period_times=period_times,
        )


@dataclass
class Course:
    """固定课程模型 (courses.json)"""

    id: str = ""
    name: str = ""
    teacher: str = ""
    location: str = ""
    day_of_week: int = 1
    start_period: int = 1
    end_period: int = 2
    start_time: str = ""
    end_time: str = ""
    weeks: List[int] = field(default_factory=lambda: list(range(1, 17)))
    color: str = "#4F46E5"
    remind: bool = True
    advance_min: int = 30
    custom_advance: bool = False

    def __post_init__(self):
        if not self.id:
            self.id = f"course_{_short_uuid()}"
        self.day_of_week = max(1, min(7, _coerce_int(self.day_of_week, 1)))
        self.start_period = _coerce_int(self.start_period, 1, minimum=1)
        self.end_period = max(self.start_period, _coerce_int(self.end_period, self.start_period, minimum=1))
        self.start_time = str(self.start_time or "").strip()
        self.end_time = str(self.end_time or "").strip()
        if isinstance(self.weeks, list):
            self.weeks = sorted({int(w) for w in self.weeks if str(w).lstrip("-").isdigit() and int(w) >= 1})
        else:
            self.weeks = list(range(1, 17))
        if not self.color:
            self.color = COURSE_PALETTE[abs(hash(self.name)) % len(COURSE_PALETTE)]
        self.remind = _coerce_bool(self.remind, True)
        self.advance_min = min(180, _coerce_int(self.advance_min, 30, minimum=0))
        self.custom_advance = _coerce_bool(self.custom_advance, False)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Course":
        weeks_raw = data.get("weeks", list(range(1, 17)))
        if isinstance(weeks_raw, str):
            weeks_list = [int(x.strip()) for x in weeks_raw.split(",") if x.strip().isdigit()]
        elif isinstance(weeks_raw, list):
            weeks_list = [int(w) for w in weeks_raw if str(w).isdigit()]
        else:
            weeks_list = list(range(1, 17))

        name = str(data.get("name", "")).strip()
        teacher = str(data.get("teacher", "")).strip()
        location = str(data.get("location", "")).strip()

        # 自动纠正旧版本导入造成的教室与教师字段错位
        if location and " " in location:
            loc_parts = [p.strip() for p in location.split() if p.strip()]
            if len(loc_parts) == 2:
                part_room, part_teacher = loc_parts[0], loc_parts[1]
                if not teacher or teacher == part_room or teacher == location:
                    location = part_room
                    teacher = part_teacher
        elif location and teacher and teacher == location:
            teacher = ""

        color = str(data.get("color", "")).strip() or COURSE_PALETTE[abs(hash(name)) % len(COURSE_PALETTE)]
        start_p = _coerce_int(data.get("start_period"), 1, minimum=1)
        end_p = max(start_p, _coerce_int(data.get("end_period"), start_p, minimum=1))

        raw_id = str(data.get("id", "")).strip()
        if not raw_id:
            raw_id = f"course_{_short_uuid()}"

        return cls(
            id=raw_id,
            name=name,
            teacher=teacher,
            location=location,
            day_of_week=_coerce_int(data.get("day_of_week"), 1),
            start_period=start_p,
            end_period=end_p,
            start_time=str(data.get("start_time", "")).strip(),
            end_time=str(data.get("end_time", "")).strip(),
            weeks=weeks_list,
            color=color,
            remind=_coerce_bool(data.get("remind"), True),
            advance_min=min(180, _coerce_int(data.get("advance_min"), 30, minimum=0)),
            custom_advance=_coerce_bool(data.get("custom_advance"), False),
        )


@dataclass
class ScheduleEvent:
    """单次日程、临时停课与调课补课模型 (events.json)"""

    id: str = ""
    date: str = ""
    type: str = "custom_event"  # "cancel_course" | "custom_event" | "makeup_course"
    target_course_id: Optional[str] = None
    title: str = ""
    start_time: str = ""
    end_time: str = ""
    location: str = ""
    note: str = ""
    remind: bool = True
    advance_min: int = 30
    done: bool = False
    completed_at: str = ""
    is_important: bool = False
    remind_days_before: int = 0
    custom_advance: bool = False
    reopened: bool = False
    reschedule_group_id: str = ""
    origin_date: str = ""
    target_date: str = ""
    start_period: int = 0
    end_period: int = 0
    teacher: str = ""
    color: str = ""

    def __post_init__(self):
        if not self.id:
            self.id = f"evt_{_short_uuid()}"
        if self.type not in ("cancel_course", "custom_event", "makeup_course"):
            self.type = "custom_event"
        default_remind = False if self.type == "cancel_course" else True
        self.remind = _coerce_bool(self.remind, default_remind)
        self.advance_min = min(180, _coerce_int(self.advance_min, 30, minimum=0))
        self.done = _coerce_bool(self.done, False)
        self.completed_at = str(self.completed_at or "").strip()
        self.is_important = _coerce_bool(self.is_important, False)
        self.remind_days_before = min(30, _coerce_int(self.remind_days_before, 0, minimum=0))
        self.custom_advance = _coerce_bool(self.custom_advance, False)
        self.reopened = _coerce_bool(self.reopened, False)
        self.reschedule_group_id = str(self.reschedule_group_id or "").strip()
        self.origin_date = str(self.origin_date or "").strip()
        self.target_date = str(self.target_date or "").strip()
        self.start_period = _coerce_int(self.start_period, 0, minimum=0)
        self.end_period = _coerce_int(self.end_period, 0, minimum=0)
        self.teacher = str(self.teacher or "").strip()
        self.color = str(self.color or "").strip()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ScheduleEvent":
        target_id = data.get("target_course_id")
        if target_id is not None:
            target_id = str(target_id).strip() or None
        evt_type = str(data.get("type", "custom_event")).strip()
        if evt_type not in ("cancel_course", "custom_event", "makeup_course"):
            evt_type = "custom_event"
        default_remind = False if evt_type == "cancel_course" else True
        return cls(
            id=str(data.get("id", "")).strip() or f"evt_{_short_uuid()}",
            date=str(data.get("date", "")).strip(),
            type=evt_type,
            target_course_id=target_id,
            title=str(data.get("title", "")).strip(),
            start_time=str(data.get("start_time", "")).strip(),
            end_time=str(data.get("end_time", "")).strip(),
            location=str(data.get("location", "")).strip(),
            note=str(data.get("note", "")).strip(),
            remind=_coerce_bool(data.get("remind"), default_remind),
            advance_min=min(180, _coerce_int(data.get("advance_min"), 30, minimum=0)),
            done=_coerce_bool(data.get("done"), False),
            completed_at=str(data.get("completed_at", "")).strip(),
            is_important=_coerce_bool(data.get("is_important"), False),
            remind_days_before=min(30, _coerce_int(data.get("remind_days_before", 0), 0, minimum=0)),
            custom_advance=_coerce_bool(data.get("custom_advance"), False),
            reopened=_coerce_bool(data.get("reopened"), False),
            reschedule_group_id=str(data.get("reschedule_group_id", "")).strip(),
            origin_date=str(data.get("origin_date", "")).strip(),
            target_date=str(data.get("target_date", "")).strip(),
            start_period=_coerce_int(data.get("start_period", 0), 0, minimum=0),
            end_period=_coerce_int(data.get("end_period", 0), 0, minimum=0),
            teacher=str(data.get("teacher", "")).strip(),
            color=str(data.get("color", "")).strip(),
        )


@dataclass
class MemoItem:
    """无固定钟点的随手备忘录模型 (memos.json)"""

    id: str = ""
    content: str = ""
    done: bool = False
    pinned: bool = False
    created_at: str = ""
    completed_at: str = ""

    def __post_init__(self):
        if not self.id:
            self.id = f"memo_{_short_uuid()}"
        self.content = str(self.content or "").strip()
        self.done = _coerce_bool(self.done, False)
        self.pinned = _coerce_bool(self.pinned, False)
        if not self.created_at:
            self.created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.completed_at = str(self.completed_at or "").strip()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoItem":
        return cls(
            id=str(data.get("id", "")).strip() or f"memo_{_short_uuid()}",
            content=str(data.get("content", "")).strip(),
            done=_coerce_bool(data.get("done"), False),
            pinned=_coerce_bool(data.get("pinned"), False),
            created_at=str(data.get("created_at", "")).strip(),
            completed_at=str(data.get("completed_at", "")).strip(),
        )


@dataclass
class DailyTask:
    """周期重复任务 / 习惯打卡模型 (daily_tasks.json)"""

    id: str = ""
    title: str = ""
    time: str = ""  # 可选 HH:MM；留空则仅作弹性任务
    remind: bool = False  # True=准点必达闹钟（不经判断模型），False=弹性关心（交由判断模型）
    advance_min: int = 15
    note: str = ""
    description: str = ""
    checklist: List[str] = field(default_factory=list)
    checklist_done_dates: Dict[str, List[int]] = field(default_factory=dict)
    repeat_type: str = "daily"  # daily | interval | weekdays
    interval_days: int = 1
    repeat_weekdays: List[int] = field(default_factory=list)
    start_date: str = ""
    end_date: str = ""
    enabled: bool = True
    completed_dates: List[str] = field(default_factory=list)
    created_at: str = ""

    def __post_init__(self):
        if not self.id:
            self.id = f"daily_{_short_uuid()}"
        self.title = str(self.title or "").strip()
        self.time = str(self.time or "").strip()
        self.remind = _coerce_bool(self.remind, False)
        self.advance_min = min(180, _coerce_int(self.advance_min, 15, minimum=0))
        self.note = str(self.note or "").strip()
        self.description = str(self.description or "").strip()

        raw_checklist = self.checklist
        if isinstance(raw_checklist, str):
            raw_checklist = raw_checklist.splitlines()
        if isinstance(raw_checklist, list):
            self.checklist = [str(item).strip() for item in raw_checklist if str(item).strip()]
        else:
            self.checklist = []

        max_idx = len(self.checklist)
        clean_ck_dates: Dict[str, List[int]] = {}
        if isinstance(self.checklist_done_dates, dict):
            for d_key in sorted(self.checklist_done_dates.keys())[-60:]:
                d_str = str(d_key or "").strip()
                raw_idxs = self.checklist_done_dates.get(d_key)
                if not d_str or not isinstance(raw_idxs, list):
                    continue
                valid_idxs = sorted(
                    {
                        int(i)
                        for i in raw_idxs
                        if str(i).lstrip("-").isdigit() and 0 <= int(i) < max_idx
                    }
                )
                if valid_idxs:
                    clean_ck_dates[d_str] = valid_idxs
        self.checklist_done_dates = clean_ck_dates

        rt = str(self.repeat_type or "daily").strip().lower()
        if rt not in ("daily", "interval", "weekdays"):
            rt = "daily"
        self.repeat_type = rt
        self.interval_days = min(365, _coerce_int(self.interval_days, 1, minimum=1))

        raw_wds = self.repeat_weekdays
        if isinstance(raw_wds, str):
            raw_wds = [x.strip() for x in raw_wds.replace("，", ",").split(",") if x.strip()]
        if isinstance(raw_wds, list):
            self.repeat_weekdays = sorted(
                {int(w) for w in raw_wds if str(w).lstrip("-").isdigit() and 1 <= int(w) <= 7}
            )
        else:
            self.repeat_weekdays = []

        self.start_date = str(self.start_date or "").strip()
        self.end_date = str(self.end_date or "").strip()
        self.enabled = _coerce_bool(self.enabled, True)
        if isinstance(self.completed_dates, list):
            clean_dates = sorted({str(d).strip() for d in self.completed_dates if str(d).strip()})
            self.completed_dates = clean_dates[-60:]
        else:
            self.completed_dates = []
        if not self.created_at:
            self.created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DailyTask":
        raw_ck_dates = data.get("checklist_done_dates")
        ck_dates = dict(raw_ck_dates) if isinstance(raw_ck_dates, dict) else {}
        return cls(
            id=str(data.get("id", "")).strip() or f"daily_{_short_uuid()}",
            title=str(data.get("title", "")).strip(),
            time=str(data.get("time", "")).strip(),
            remind=_coerce_bool(data.get("remind"), False),
            advance_min=min(180, _coerce_int(data.get("advance_min"), 15, minimum=0)),
            note=str(data.get("note", "")).strip(),
            description=str(data.get("description", "")).strip(),
            checklist=list(data.get("checklist") or []) if not isinstance(data.get("checklist"), str) else str(data.get("checklist")),
            checklist_done_dates=ck_dates,
            repeat_type=str(data.get("repeat_type", "daily") or "daily").strip(),
            interval_days=_coerce_int(data.get("interval_days"), 1, minimum=1),
            repeat_weekdays=data.get("repeat_weekdays") if data.get("repeat_weekdays") is not None else [],
            start_date=str(data.get("start_date", "") or "").strip(),
            end_date=str(data.get("end_date", "") or "").strip(),
            enabled=_coerce_bool(data.get("enabled"), True),
            completed_dates=list(data.get("completed_dates") or []),
            created_at=str(data.get("created_at", "")).strip(),
        )


class ScheduleStorage:
    """全局唯一数据持久化中枢：管理四库读写、旧数据无损迁移、运行时配置覆盖与会话/防重状态。"""

    JEV_LOG_MAX_ITEMS = 100

    def __init__(self, data_dir: Optional[Path] = None):
        if data_dir is None:
            plugin_dir = Path(__file__).resolve().parent
            if plugin_dir.parent.name == "plugins":
                base_data_dir = plugin_dir.parent.parent / "plugin_data" / "astrbot_plugin_mindful_mate"
            else:
                base_data_dir = Path("data") / "plugin_data" / "astrbot_plugin_mindful_mate"
            self.data_dir = base_data_dir
        else:
            self.data_dir = Path(data_dir)

        self._lock = threading.RLock()
        self._async_locks: Dict[int, asyncio.Lock] = {}
        self._legacy_overrides_purged: bool = False

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.profiles_dir = self.data_dir / "profiles"
        self.profiles_dir.mkdir(parents=True, exist_ok=True)

        self.profiles_file = self.data_dir / "profiles.json"
        self.config_file = self.data_dir / "config.json"
        self.courses_file = self.data_dir / "courses.json"
        self.events_file = self.data_dir / "events.json"
        self.memos_file = self.data_dir / "memos.json"
        self.daily_tasks_file = self.data_dir / "daily_tasks.json"
        self.trash_file = self.data_dir / "trash.json"
        self.state_file = self.data_dir / "state.json"
        self.settings_file = self.data_dir / "settings.json"

        self._ensure_files_initialized()
        self.migrate_legacy_data()

    def async_lock(self) -> asyncio.Lock:
        """返回绑定当前事件循环的协程锁，保障异步并发安全。"""
        loop = asyncio.get_running_loop()
        key = id(loop)
        if key not in self._async_locks:
            self._async_locks[key] = asyncio.Lock()
        return self._async_locks[key]

    @staticmethod
    def _default_state() -> Dict[str, Any]:
        return {
            "active_umo": "",
            "pinned_umo": "",
            "last_chat_ts": 0.0,
            "last_proactive_ts": 0.0,
            "last_jev_check_ts": 0.0,
            "sessions": {},
            "jev_logs": [],
            "triggered_date": "",
            "triggered_keys": [],
            "triggered_key_ts": {},
            "daily_soft_proactive_date": "",
            "daily_soft_proactive_count": 0,
            "daily_course_overrides": {},
            "muted_dates": [],
            "consumed_health_events": {},
        }

    def _ensure_files_initialized(self) -> None:
        with self._lock:
            if not self.config_file.exists():
                self._atomic_write_json(self.config_file, SemesterConfig().to_dict())
            if not self.courses_file.exists():
                self._atomic_write_json(self.courses_file, [])
            if not self.events_file.exists():
                self._atomic_write_json(self.events_file, [])
            if not self.memos_file.exists():
                self._atomic_write_json(self.memos_file, [])
            if not self.daily_tasks_file.exists():
                self._atomic_write_json(self.daily_tasks_file, [])
            if not self.trash_file.exists():
                self._atomic_write_json(self.trash_file, [])
            if not self.state_file.exists():
                self._atomic_write_json(self.state_file, self._default_state())
            if not self.profiles_file.exists():
                cfg = self._read_json(self.config_file, {})
                default_name = cfg.get("semester_name", "默认课表") if isinstance(cfg, dict) else "默认课表"
                init_meta = {
                    "active_profile_id": "default",
                    "profiles": [{"id": "default", "name": default_name or "默认课表"}],
                }
                self._atomic_write_json(self.profiles_file, init_meta)

    def _read_json(self, file_path: Path, default_value: Any) -> Any:
        with self._lock:
            if not file_path.exists():
                return default_value
            try:
                content = file_path.read_text(encoding="utf-8").strip()
                if not content:
                    return default_value
                return json.loads(content)
            except Exception:
                return default_value

    def _atomic_write_json(self, file_path: Path, data: Any) -> None:
        with self._lock:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = file_path.with_suffix(".tmp")
            temp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp_path, file_path)

    # ------------------ 旧版数据自动无损迁移 ------------------

    def migrate_legacy_data(self) -> Dict[str, int]:
        """
        扫描已有课表与日程文件：
        0. 若当前数据目录为空且存在旧版 astrbot_plugin_schedule 数据目录，自动无损迁移原有课表/日程/档案。
        1. 若存在旧格式 schedule.json 而 courses.json 为空，则无损导入其中课程与日程。
        2. 为缺少 id / remind / advance_min / done 的旧版课程或日程自动补全默认值。
        3. 补全 memos.json、daily_tasks.json 与 state.json 默认结构。
        """
        stats = {"courses_migrated": 0, "events_migrated": 0, "profiles_scanned": 0}
        with self._lock:
            old_plugin_data = self.data_dir.parent / "astrbot_plugin_schedule"
            if (
                self.data_dir.name == "astrbot_plugin_mindful_mate"
                and old_plugin_data.exists()
                and old_plugin_data.is_dir()
                and not self._read_json(self.courses_file, [])
                and not self._read_json(self.events_file, [])
            ):
                for fname in ("config.json", "courses.json", "events.json", "profiles.json", "memos.json", "daily_tasks.json"):
                    src_f = old_plugin_data / fname
                    dst_f = self.data_dir / fname
                    if src_f.exists() and src_f.is_file():
                        shutil.copy2(src_f, dst_f)
                old_prof_dir = old_plugin_data / "profiles"
                if old_prof_dir.exists() and old_prof_dir.is_dir():
                    for sub in old_prof_dir.iterdir():
                        if sub.is_dir():
                            dst_sub = self.profiles_dir / sub.name
                            if not dst_sub.exists():
                                shutil.copytree(sub, dst_sub)

            legacy_single = self.data_dir / "schedule.json"
            if legacy_single.exists():
                raw_legacy = self._read_json(legacy_single, None)
                existing_courses = self._read_json(self.courses_file, [])
                if isinstance(raw_legacy, dict) and not existing_courses:
                    legacy_courses = raw_legacy.get("courses")
                    if isinstance(legacy_courses, list) and legacy_courses:
                        self._atomic_write_json(self.courses_file, legacy_courses)
                    legacy_events = raw_legacy.get("schedules") or raw_legacy.get("events")
                    if isinstance(legacy_events, list) and legacy_events:
                        self._atomic_write_json(self.events_file, legacy_events)
                    legacy_memos = raw_legacy.get("memos")
                    if isinstance(legacy_memos, list) and legacy_memos and not self._read_json(self.memos_file, []):
                        self._atomic_write_json(self.memos_file, legacy_memos)

            meta = self._load_profiles_meta()
            profile_ids = [
                str(p["id"]) for p in meta.get("profiles", []) if isinstance(p, dict) and p.get("id")
            ]
            if "default" not in profile_ids:
                profile_ids.insert(0, "default")

            for pid in profile_ids:
                stats["profiles_scanned"] += 1
                _, crs_f, evt_f = self._get_profile_files(pid)

                raw_courses = self._read_json(crs_f, [])
                if isinstance(raw_courses, list):
                    migrated_courses: List[Dict[str, Any]] = []
                    course_changed = False
                    for item in raw_courses:
                        if not isinstance(item, dict):
                            continue
                        needs_fill = (
                            not str(item.get("id", "")).strip()
                            or "remind" not in item
                            or "advance_min" not in item
                        )
                        course_obj = Course.from_dict(item)
                        migrated_courses.append(course_obj.to_dict())
                        if needs_fill:
                            course_changed = True
                            stats["courses_migrated"] += 1
                    if course_changed:
                        self._atomic_write_json(crs_f, migrated_courses)

                raw_events = self._read_json(evt_f, [])
                if isinstance(raw_events, list):
                    migrated_events: List[Dict[str, Any]] = []
                    event_changed = False
                    for item in raw_events:
                        if not isinstance(item, dict):
                            continue
                        needs_fill = (
                            not str(item.get("id", "")).strip()
                            or "remind" not in item
                            or "advance_min" not in item
                            or "done" not in item
                        )
                        evt_obj = ScheduleEvent.from_dict(item)
                        migrated_events.append(evt_obj.to_dict())
                        if needs_fill:
                            event_changed = True
                            stats["events_migrated"] += 1
                    if event_changed:
                        self._atomic_write_json(evt_f, migrated_events)

            raw_memos = self._read_json(self.memos_file, [])
            if not isinstance(raw_memos, list):
                self._atomic_write_json(self.memos_file, [])

            raw_state = self._read_json(self.state_file, {})
            if not isinstance(raw_state, dict):
                self._atomic_write_json(self.state_file, self._default_state())
            else:
                merged_state = self._default_state()
                merged_state.update(raw_state)
                if merged_state != raw_state:
                    self._atomic_write_json(self.state_file, merged_state)

        return stats

    # ------------------ 多课表 Profile 管理 ------------------

    def _load_profiles_meta(self) -> Dict[str, Any]:
        with self._lock:
            raw = self._read_json(self.profiles_file, {})
            if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), list) or not raw["profiles"]:
                cfg = self._read_json(self.config_file, {})
                default_name = cfg.get("semester_name", "默认课表") if isinstance(cfg, dict) else "默认课表"
                raw = {
                    "active_profile_id": "default",
                    "profiles": [{"id": "default", "name": default_name or "默认课表"}],
                }
                self._atomic_write_json(self.profiles_file, raw)
            return raw

    def get_active_profile_id(self) -> str:
        meta = self._load_profiles_meta()
        active_id = str(meta.get("active_profile_id", "default")).strip() or "default"
        valid_ids = {p.get("id") for p in meta.get("profiles", []) if isinstance(p, dict)}
        if active_id not in valid_ids:
            active_id = "default" if "default" in valid_ids else next(iter(valid_ids), "default")
        return active_id

    def list_profiles(self) -> List[Dict[str, Any]]:
        with self._lock:
            meta = self._load_profiles_meta()
            active_id = self.get_active_profile_id()
            result = []
            for p in meta.get("profiles", []):
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                pid = str(p["id"])
                p_cfg = self.load_config(profile_id=pid)
                p_courses = self.load_courses(profile_id=pid)
                unique_names = {c.name.strip() for c in p_courses if c.name and c.name.strip()}
                result.append(
                    {
                        "id": pid,
                        "name": str(p.get("name") or p_cfg.semester_name or pid),
                        "semester_name": p_cfg.semester_name,
                        "course_count": len(unique_names),
                        "slot_count": len(p_courses),
                        "is_active": pid == active_id,
                    }
                )
            return result

    def resolve_profile_id(self, identifier: Optional[str] = None) -> str:
        if not identifier or not str(identifier).strip():
            return self.get_active_profile_id()
        target = str(identifier).strip()
        meta = self._load_profiles_meta()
        profiles = meta.get("profiles", [])
        for p in profiles:
            if p.get("id") == target or str(p.get("name", "")).strip().lower() == target.lower():
                return str(p["id"])
        for p in profiles:
            p_name = str(p.get("name", "")).strip().lower()
            if target.lower() in p_name or p_name in target.lower():
                return str(p["id"])
        raise ValueError(f"未找到名为 '{identifier}' 的课表")

    def _get_profile_files(self, profile_id: Optional[str] = None) -> Tuple[Path, Path, Path]:
        pid = profile_id or self.get_active_profile_id()
        if pid == "default":
            return self.config_file, self.courses_file, self.events_file
        p_dir = self.profiles_dir / pid
        p_dir.mkdir(parents=True, exist_ok=True)
        cfg_f = p_dir / "config.json"
        crs_f = p_dir / "courses.json"
        evt_f = p_dir / "events.json"
        if not cfg_f.exists():
            self._atomic_write_json(cfg_f, SemesterConfig().to_dict())
        if not crs_f.exists():
            self._atomic_write_json(crs_f, [])
        if not evt_f.exists():
            self._atomic_write_json(evt_f, [])
        return cfg_f, crs_f, evt_f

    def create_profile(
        self,
        name: str,
        semester_name: str = "",
        start_date: str = "2026-09-07",
        total_weeks: int = 20,
        copy_from_current: bool = False,
        switch_to_new: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            clean_name = (name or "").strip() or "新课表"
            meta = self._load_profiles_meta()
            new_id = f"schedule_{_short_uuid()}"

            current_cfg = self.load_config()
            new_cfg = SemesterConfig(
                semester_name=(semester_name or clean_name).strip(),
                start_date=start_date or current_cfg.start_date,
                total_weeks=total_weeks or current_cfg.total_weeks,
                enable_reminder=current_cfg.enable_reminder,
                remind_advance_minutes=current_cfg.remind_advance_minutes,
                period_times=dict(current_cfg.period_times),
            )

            cfg_f, crs_f, evt_f = self._get_profile_files(new_id)
            self._atomic_write_json(cfg_f, new_cfg.to_dict())
            if copy_from_current:
                self._atomic_write_json(crs_f, [c.to_dict() for c in self.load_courses()])
            else:
                self._atomic_write_json(crs_f, [])
            self._atomic_write_json(evt_f, [])

            meta["profiles"].append({"id": new_id, "name": clean_name})
            if switch_to_new:
                meta["active_profile_id"] = new_id
            self._atomic_write_json(self.profiles_file, meta)
            return {"id": new_id, "name": clean_name}

    def switch_profile(self, identifier: str) -> Dict[str, Any]:
        with self._lock:
            target_id = self.resolve_profile_id(identifier)
            meta = self._load_profiles_meta()
            meta["active_profile_id"] = target_id
            self._atomic_write_json(self.profiles_file, meta)
            self._get_profile_files(target_id)
            return next(
                (p for p in meta["profiles"] if p.get("id") == target_id),
                {"id": target_id, "name": target_id},
            )

    def rename_profile(self, profile_id: str, new_name: str) -> Dict[str, Any]:
        with self._lock:
            clean_name = (new_name or "").strip()
            if not clean_name:
                raise ValueError("课表名称不能为空")
            target_id = self.resolve_profile_id(profile_id)
            meta = self._load_profiles_meta()
            for p in meta["profiles"]:
                if p.get("id") == target_id:
                    p["name"] = clean_name
                    self._atomic_write_json(self.profiles_file, meta)
                    return p
            raise ValueError("未找到目标课表")

    def delete_profile(self, profile_id: str) -> bool:
        with self._lock:
            target_id = self.resolve_profile_id(profile_id)
            meta = self._load_profiles_meta()
            profiles = meta.get("profiles", [])
            if len(profiles) <= 1:
                raise ValueError("至少需要保留一份课表，无法删除最后一份课表")
            new_profiles = [p for p in profiles if p.get("id") != target_id]
            if len(new_profiles) == len(profiles):
                return False
            meta["profiles"] = new_profiles
            if meta.get("active_profile_id") == target_id:
                meta["active_profile_id"] = new_profiles[0]["id"]
            self._atomic_write_json(self.profiles_file, meta)

            if target_id != "default":
                p_dir = self.profiles_dir / target_id
                if p_dir.exists() and p_dir.is_dir():
                    shutil.rmtree(p_dir, ignore_errors=True)
            return True

    # ------------------ Config (config.json) ------------------

    def load_config(self, profile_id: Optional[str] = None) -> SemesterConfig:
        cfg_f, _, _ = self._get_profile_files(profile_id)
        raw = self._read_json(cfg_f, {})
        if not isinstance(raw, dict):
            raw = {}
        return SemesterConfig.from_dict(raw)

    def save_config(self, config: SemesterConfig, profile_id: Optional[str] = None) -> None:
        cfg_f, _, _ = self._get_profile_files(profile_id)
        self._atomic_write_json(cfg_f, config.to_dict())

    def update_config(self, partial: Dict[str, Any], profile_id: Optional[str] = None) -> SemesterConfig:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            current = self.load_config(profile_id=pid).to_dict()
            for key in ("semester_name", "start_date", "total_weeks", "enable_reminder", "remind_advance_minutes"):
                if key in partial and partial[key] is not None:
                    current[key] = partial[key]
            if "period_times" in partial and isinstance(partial["period_times"], dict):
                current["period_times"] = partial["period_times"]
            updated = SemesterConfig.from_dict(current)
            self.save_config(updated, profile_id=pid)
            return updated

    # ------------------ Courses (courses.json) ------------------

    def load_courses(self, profile_id: Optional[str] = None) -> List[Course]:
        _, crs_f, _ = self._get_profile_files(profile_id)
        raw = self._read_json(crs_f, [])
        if not isinstance(raw, list):
            return []
        courses: List[Course] = []
        for item in raw:
            if isinstance(item, dict):
                try:
                    courses.append(Course.from_dict(item))
                except Exception:
                    continue
        courses.sort(key=lambda c: (c.day_of_week, c.start_period, c.end_period, c.name))
        return courses

    def save_courses(self, courses: List[Course], profile_id: Optional[str] = None) -> List[Course]:
        _, crs_f, _ = self._get_profile_files(profile_id)
        courses.sort(key=lambda c: (c.day_of_week, c.start_period, c.end_period, c.name))
        self._atomic_write_json(crs_f, [c.to_dict() for c in courses])
        return courses

    def upsert_course(self, course_data: Dict[str, Any], profile_id: Optional[str] = None) -> Course:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            courses = self.load_courses(profile_id=pid)
            incoming_id = str(course_data.get("id", "")).strip()
            existing = next((c for c in courses if incoming_id and c.id == incoming_id), None)
            merged_payload = dict(course_data)
            if existing is not None:
                # 保留前端未显式传递的提醒开关、提前分钟数等字段，防止编辑课程时被重置
                for key in ("remind", "advance_min", "custom_advance", "start_time", "end_time", "color"):
                    if key not in merged_payload or merged_payload[key] is None:
                        merged_payload[key] = getattr(existing, key)
            course = Course.from_dict(merged_payload)
            replaced = False
            for idx, cur in enumerate(courses):
                if cur.id == course.id:
                    courses[idx] = course
                    replaced = True
                    break
            if not replaced:
                courses.append(course)
            self.save_courses(courses, profile_id=pid)
            return course

    def delete_course_related_events(
        self,
        course_ids: Optional[List[str]] = None,
        clear_all_course_events: bool = False,
        profile_id: Optional[str] = None,
    ) -> int:
        """删除课程或清空课表时，自动清理关联的停课与调入补课记录，避免产生孤儿事件。"""
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            events = self.load_events(profile_id=pid)
            id_set = {str(cid).strip() for cid in (course_ids or []) if str(cid).strip()}
            kept: List[ScheduleEvent] = []
            removed = 0
            for e in events:
                if e.type in ("cancel_course", "makeup_course"):
                    if clear_all_course_events or (e.target_course_id and e.target_course_id in id_set):
                        removed += 1
                        continue
                kept.append(e)
            if removed > 0:
                self.save_events(kept, profile_id=pid)
            return removed

    def delete_course(self, course_id: str, profile_id: Optional[str] = None) -> bool:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            courses = self.load_courses(profile_id=pid)
            new_courses = [c for c in courses if c.id != course_id]
            if len(new_courses) == len(courses):
                return False
            self.save_courses(new_courses, profile_id=pid)
            self.delete_course_related_events(course_ids=[course_id], profile_id=pid)
            return True

    def delete_courses_by_ids(self, course_ids: List[str], profile_id: Optional[str] = None) -> int:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            id_set = {str(cid).strip() for cid in course_ids if str(cid).strip()}
            if not id_set:
                return 0
            courses = self.load_courses(profile_id=pid)
            new_courses = [c for c in courses if c.id not in id_set]
            removed = len(courses) - len(new_courses)
            if removed > 0:
                self.save_courses(new_courses, profile_id=pid)
                self.delete_course_related_events(course_ids=list(id_set), profile_id=pid)
            return removed

    def clear_all_courses(self, profile_id: Optional[str] = None) -> int:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            courses = self.load_courses(profile_id=pid)
            count = len(courses)
            self.save_courses([], profile_id=pid)
            self.delete_course_related_events(clear_all_course_events=True, profile_id=pid)
            return count

    def import_courses(
        self, imported_courses: List[Course], mode: str = "overwrite", profile_id: Optional[str] = None
    ) -> List[Course]:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            if mode == "overwrite":
                self.save_courses(imported_courses, profile_id=pid)
                return imported_courses

            existing_courses = self.load_courses(profile_id=pid)
            for inc in imported_courses:
                matched = None
                for ex in existing_courses:
                    if (
                        ex.name == inc.name
                        and ex.day_of_week == inc.day_of_week
                        and ex.start_period == inc.start_period
                        and ex.end_period == inc.end_period
                        and ex.location == inc.location
                    ):
                        matched = ex
                        break
                if matched:
                    matched.weeks = sorted(set(matched.weeks) | set(inc.weeks))
                    if inc.teacher and not matched.teacher:
                        matched.teacher = inc.teacher
                else:
                    existing_courses.append(inc)
            self.save_courses(existing_courses, profile_id=pid)
            return existing_courses

    # ------------------ Schedules / Events (events.json) ------------------

    def load_events(self, profile_id: Optional[str] = None) -> List[ScheduleEvent]:
        _, _, evt_f = self._get_profile_files(profile_id)
        raw = self._read_json(evt_f, [])
        if not isinstance(raw, list):
            return []
        events: List[ScheduleEvent] = []
        for item in raw:
            if isinstance(item, dict):
                try:
                    events.append(ScheduleEvent.from_dict(item))
                except Exception:
                    continue
        events.sort(key=lambda e: (e.date, e.start_time or "00:00", e.id))
        return events

    def save_events(self, events: List[ScheduleEvent], profile_id: Optional[str] = None) -> List[ScheduleEvent]:
        _, _, evt_f = self._get_profile_files(profile_id)
        events.sort(key=lambda e: (e.date, e.start_time or "00:00", e.id))
        self._atomic_write_json(evt_f, [e.to_dict() for e in events])
        return events

    def upsert_event(self, event_data: Dict[str, Any], profile_id: Optional[str] = None) -> ScheduleEvent:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            events = self.load_events(profile_id=pid)
            incoming_id = str(event_data.get("id", "")).strip()
            existing = next((e for e in events if incoming_id and e.id == incoming_id), None)
            merged_payload = dict(event_data)
            if existing is not None:
                for key in ("remind", "advance_min", "custom_advance", "done"):
                    if key not in merged_payload or merged_payload[key] is None:
                        merged_payload[key] = getattr(existing, key)
            evt = ScheduleEvent.from_dict(merged_payload)
            replaced = False
            for idx, cur in enumerate(events):
                if cur.id == evt.id:
                    events[idx] = evt
                    replaced = True
                    break
            if not replaced:
                events.append(evt)
            self.save_events(events, profile_id=pid)
            return evt

    def delete_event_by_id(self, event_id: str, profile_id: Optional[str] = None) -> bool:
        with self._lock:
            pid = profile_id or self.get_active_profile_id()
            events = self.load_events(profile_id=pid)
            new_events = [e for e in events if e.id != event_id]
            if len(new_events) == len(events):
                return False
            self.save_events(new_events, profile_id=pid)
            return True

    load_schedules = load_events
    save_schedules = save_events
    upsert_schedule = upsert_event
    delete_schedule_by_id = delete_event_by_id

    # ------------------ Memos (memos.json) ------------------

    def load_memos(self) -> List[MemoItem]:
        raw = self._read_json(self.memos_file, [])
        if not isinstance(raw, list):
            return []
        memos: List[MemoItem] = []
        for item in raw:
            if isinstance(item, dict):
                try:
                    memos.append(MemoItem.from_dict(item))
                except Exception:
                    continue
        return memos

    def save_memos(self, memos: List[MemoItem]) -> List[MemoItem]:
        self._atomic_write_json(self.memos_file, [m.to_dict() for m in memos])
        return memos

    def upsert_memo(self, memo_data: Dict[str, Any]) -> MemoItem:
        with self._lock:
            memos = self.load_memos()
            memo = MemoItem.from_dict(memo_data)
            replaced = False
            for idx, existing in enumerate(memos):
                if existing.id == memo.id:
                    memos[idx] = memo
                    replaced = True
                    break
            if not replaced:
                memos.append(memo)
            self.save_memos(memos)
            return memo

    def delete_memo_by_id(self, memo_id: str) -> bool:
        with self._lock:
            memos = self.load_memos()
            new_memos = [m for m in memos if m.id != memo_id]
            if len(new_memos) == len(memos):
                return False
            self.save_memos(new_memos)
            return True

    # ------------------ Daily Tasks (daily_tasks.json) ------------------

    def load_daily_tasks(self) -> List[DailyTask]:
        raw = self._read_json(self.daily_tasks_file, [])
        if not isinstance(raw, list):
            return []
        tasks: List[DailyTask] = []
        for item in raw:
            if isinstance(item, dict):
                try:
                    tasks.append(DailyTask.from_dict(item))
                except Exception:
                    continue
        tasks.sort(key=lambda t: (0 if t.time else 1, t.time or "99:99", t.created_at, t.id))
        return tasks

    def save_daily_tasks(self, tasks: List[DailyTask]) -> List[DailyTask]:
        tasks.sort(key=lambda t: (0 if t.time else 1, t.time or "99:99", t.created_at, t.id))
        self._atomic_write_json(self.daily_tasks_file, [t.to_dict() for t in tasks])
        return tasks

    def upsert_daily_task(self, task_data: Dict[str, Any]) -> DailyTask:
        with self._lock:
            tasks = self.load_daily_tasks()
            incoming_id = str(task_data.get("id", "")).strip()
            existing = next((t for t in tasks if incoming_id and t.id == incoming_id), None)
            merged = dict(task_data)
            if existing is not None:
                for key in (
                    "remind",
                    "advance_min",
                    "enabled",
                    "completed_dates",
                    "created_at",
                    "description",
                    "checklist",
                    "checklist_done_dates",
                    "repeat_type",
                    "interval_days",
                    "repeat_weekdays",
                    "start_date",
                    "end_date",
                ):
                    if key not in merged or merged[key] is None:
                        merged[key] = getattr(existing, key)
            task = DailyTask.from_dict(merged)
            replaced = False
            for idx, cur in enumerate(tasks):
                if cur.id == task.id:
                    tasks[idx] = task
                    replaced = True
                    break
            if not replaced:
                tasks.append(task)
            self.save_daily_tasks(tasks)
            return task

    def delete_daily_task_by_id(self, task_id: str) -> bool:
        with self._lock:
            tasks = self.load_daily_tasks()
            new_tasks = [t for t in tasks if t.id != task_id]
            if len(new_tasks) == len(tasks):
                return False
            self.save_daily_tasks(new_tasks)
            return True

    # ------------------ Trash (trash.json) ------------------

    def load_trash(self) -> List[Dict[str, Any]]:
        with self._lock:
            raw = self._read_json(self.trash_file, [])
            if not isinstance(raw, list):
                return []
            items = [dict(item) for item in raw if isinstance(item, dict) and item.get("trash_id")]
            items.sort(key=lambda x: float(x.get("deleted_ts", 0.0) or 0.0), reverse=True)
            return items

    def save_trash(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        with self._lock:
            clean = [dict(item) for item in items if isinstance(item, dict) and item.get("trash_id")]
            clean.sort(key=lambda x: float(x.get("deleted_ts", 0.0) or 0.0), reverse=True)
            self._atomic_write_json(self.trash_file, clean)
            return clean

    def add_trash_item(
        self,
        kind: str,
        title: str,
        summary: str,
        payload: Dict[str, Any],
        profile_id: str = "",
        deleted_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = float(deleted_ts if deleted_ts is not None else time.time())
        entry: Dict[str, Any] = {
            "trash_id": f"trash_{_short_uuid()}",
            "kind": str(kind or "").strip(),
            "profile_id": str(profile_id or "").strip(),
            "title": str(title or "").strip() or "未命名项目",
            "summary": str(summary or "").strip(),
            "deleted_at": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            "deleted_ts": ts,
            "payload": dict(payload) if isinstance(payload, dict) else {},
        }
        with self._lock:
            items = self.load_trash()
            items.insert(0, entry)
            self.save_trash(items)
            return entry

    def pop_trash_item(self, trash_id: str) -> Optional[Dict[str, Any]]:
        key = str(trash_id or "").strip()
        if not key:
            return None
        with self._lock:
            items = self.load_trash()
            matched = next((x for x in items if x.get("trash_id") == key), None)
            if matched is None:
                return None
            remaining = [x for x in items if x.get("trash_id") != key]
            self.save_trash(remaining)
            return matched

    def delete_trash_item(self, trash_id: str) -> bool:
        key = str(trash_id or "").strip()
        if not key:
            return False
        with self._lock:
            items = self.load_trash()
            remaining = [x for x in items if x.get("trash_id") != key]
            if len(remaining) == len(items):
                return False
            self.save_trash(remaining)
            return True

    def empty_trash(self) -> int:
        with self._lock:
            items = self.load_trash()
            cnt = len(items)
            if cnt > 0:
                self.save_trash([])
            return cnt

    def purge_expired_trash(
        self, retention_days: Optional[int] = None, now_ts: Optional[float] = None
    ) -> int:
        cur_ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            if retention_days is None:
                retention_days = self.get_runtime_settings().get("trash_retention_days", 7)
            days = max(1, min(90, _coerce_int(retention_days, 7, minimum=1)))
            max_age_sec = days * 86400.0
            items = self.load_trash()
            if not items:
                return 0
            kept: List[Dict[str, Any]] = []
            purged = 0
            for item in items:
                del_ts = float(item.get("deleted_ts", 0.0) or 0.0)
                if del_ts > 0 and (cur_ts - del_ts) >= max_age_sec:
                    purged += 1
                else:
                    kept.append(item)
            if purged > 0:
                self.save_trash(kept)
            return purged

    # ------------------ 状态、会话绑定与防重锁 (state.json) ------------------

    def load_state(self) -> Dict[str, Any]:
        with self._lock:
            raw = self._read_json(self.state_file, {})
            state = self._default_state()
            if isinstance(raw, dict):
                state.update(raw)
            if not isinstance(state.get("sessions"), dict):
                state["sessions"] = {}
            if not isinstance(state.get("jev_logs"), list):
                state["jev_logs"] = []
            if not isinstance(state.get("triggered_keys"), list):
                state["triggered_keys"] = []
            state.pop("settings_overrides", None)
            if not isinstance(state.get("daily_course_overrides"), dict):
                state["daily_course_overrides"] = {}
            if not isinstance(state.get("muted_dates"), list):
                state["muted_dates"] = []
            if not isinstance(state.get("consumed_health_events"), dict):
                state["consumed_health_events"] = {}
            return state

    def save_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            merged = self._default_state()
            merged.update(state)
            merged.pop("settings_overrides", None)
            self._atomic_write_json(self.state_file, merged)
            return merged

    @staticmethod
    def _normalize_runtime_settings(raw: Dict[str, Any]) -> Dict[str, Any]:
        src = raw if isinstance(raw, dict) else {}

        def _val(key: str) -> Any:
            return src[key] if key in src and src[key] is not None else DEFAULT_RUNTIME_SETTINGS[key]

        raw_thr = _val("jev_threshold")
        try:
            thr_val = max(0.05, min(0.99, float(raw_thr)))
        except (TypeError, ValueError):
            thr_val = float(DEFAULT_RUNTIME_SETTINGS["jev_threshold"])

        proto = str(_val("jev_protocol")).strip().lower()
        if proto not in ("auto", "systemone", "openai_chat"):
            proto = "auto"

        wm = str(_val("wakeup_mode")).strip().lower()
        if wm not in ("auto", "agent_turn", "legacy_llm"):
            wm = "auto"

        raw_cd = _val("chat_cooldown_hours")
        try:
            cd_val = max(0.0, min(72.0, float(raw_cd)))
        except (TypeError, ValueError):
            cd_val = float(DEFAULT_RUNTIME_SETTINGS["chat_cooldown_hours"])

        return {
            "enable_context_banner": _coerce_bool(_val("enable_context_banner"), True),
            "enable_proactive_reminder": _coerce_bool(_val("enable_proactive_reminder"), False),
            "enable_course_reminders": _coerce_bool(_val("enable_course_reminders"), True),
            "enable_schedule_reminders": _coerce_bool(_val("enable_schedule_reminders"), True),
            "enable_daily_task_reminders": _coerce_bool(_val("enable_daily_task_reminders"), True),
            "default_course_advance_min": min(180, _coerce_int(_val("default_course_advance_min"), 30, minimum=0)),
            "default_schedule_advance_min": min(180, _coerce_int(_val("default_schedule_advance_min"), 30, minimum=0)),
            "quiet_hours": str(_val("quiet_hours")).strip(),
            "mute_hard_reminders_in_quiet": _coerce_bool(_val("mute_hard_reminders_in_quiet"), False),
            "pause_jev_during_busy": _coerce_bool(_val("pause_jev_during_busy"), True),
            "enable_jev_sentinel": _coerce_bool(_val("enable_jev_sentinel"), True),
            "jev_provider_id": str(_val("jev_provider_id")).strip(),
            "jev_protocol": proto,
            "jev_threshold": thr_val,
            "jev_fallback_to_main_llm": _coerce_bool(_val("jev_fallback_to_main_llm"), False),
            "jev_api_base": str(_val("jev_api_base")).strip(),
            "jev_api_key": str(_val("jev_api_key")).strip(),
            "jev_model": str(_val("jev_model")).strip(),
            "jev_check_interval_min": _coerce_int(_val("jev_check_interval_min"), 45, minimum=1),
            "jev_timeout_sec": min(180, _coerce_int(_val("jev_timeout_sec"), 25, minimum=5)),
            "jev_context_turns": min(20, _coerce_int(_val("jev_context_turns"), 4, minimum=1)),
            "chat_cooldown_hours": cd_val,
            "max_daily_proactive": min(20, _coerce_int(_val("max_daily_proactive"), 0, minimum=0)),
            "trash_retention_days": min(90, _coerce_int(_val("trash_retention_days"), 7, minimum=1)),
            "wakeup_mode": wm,
            "health_integration_enabled": _coerce_bool(_val("health_integration_enabled"), False),
            "health_snapshot_path": str(_val("health_snapshot_path")).strip(),
            "health_snapshot_ttl_min": min(1440, _coerce_int(_val("health_snapshot_ttl_min"), 240, minimum=10)),
            "health_rest_dnd_enabled": _coerce_bool(_val("health_rest_dnd_enabled"), True),
            "health_consumed_retention_days": min(30, _coerce_int(_val("health_consumed_retention_days"), 7, minimum=1)),
        }

    def _purge_legacy_settings_overrides(self) -> None:
        """移除旧版遗留在 state.json 中的 settings_overrides，确保磁盘只保留唯一配置源 settings.json。"""
        if self._legacy_overrides_purged:
            return
        if self.state_file.exists():
            raw = self._read_json(self.state_file, {})
            if isinstance(raw, dict) and "settings_overrides" in raw:
                cleaned = dict(raw)
                cleaned.pop("settings_overrides", None)
                self._atomic_write_json(self.state_file, cleaned)
        self._legacy_overrides_purged = True

    def get_runtime_settings(self, plugin_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """读取唯一配置真源 settings.json；仅在首次尚无 settings.json 时无损迁移旧配置并清理遗留字段。"""
        with self._lock:
            if self.settings_file.exists():
                self._purge_legacy_settings_overrides()
                raw = self._read_json(self.settings_file, {})
                return self._normalize_runtime_settings(raw if isinstance(raw, dict) else {})

            # 首次运行/升级：合并 DEFAULT_RUNTIME_SETTINGS <- 原始 state.json["settings_overrides"] <- 旧 plugin_config（非默认值优先保留）
            merged: Dict[str, Any] = dict(DEFAULT_RUNTIME_SETTINGS)
            raw_state = self._read_json(self.state_file, {})
            overrides = raw_state.get("settings_overrides", {}) if isinstance(raw_state, dict) else {}
            if isinstance(overrides, dict):
                for k, v in overrides.items():
                    if k in DEFAULT_RUNTIME_SETTINGS and v is not None:
                        merged[k] = v
            merged = self._normalize_runtime_settings(merged)

            cfg = plugin_config or {}
            if isinstance(cfg, dict) and cfg:
                cfg_norm = self._normalize_runtime_settings(cfg)
                for k in DEFAULT_RUNTIME_SETTINGS:
                    if k in cfg and cfg[k] is not None:
                        if cfg_norm[k] != DEFAULT_RUNTIME_SETTINGS[k] or merged[k] == DEFAULT_RUNTIME_SETTINGS[k]:
                            merged[k] = cfg_norm[k]
                merged = self._normalize_runtime_settings(merged)

            self._atomic_write_json(self.settings_file, merged)
            self._purge_legacy_settings_overrides()
            return merged

    def update_runtime_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """更新唯一配置真源 settings.json 并持久化。"""
        with self._lock:
            cur = self.get_runtime_settings()
            for k, v in (updates or {}).items():
                if k in DEFAULT_RUNTIME_SETTINGS and v is not None:
                    cur[k] = v
            normalized = self._normalize_runtime_settings(cur)
            self._atomic_write_json(self.settings_file, normalized)
            return normalized

    def effective_course_advance(self, course: Course, default_min: Optional[int] = None) -> int:
        if course.custom_advance:
            return min(180, max(0, int(course.advance_min)))
        if default_min is None:
            default_min = self.get_runtime_settings().get("default_course_advance_min", 30)
        return min(180, max(0, int(default_min)))

    def effective_event_advance(self, evt: ScheduleEvent, default_min: Optional[int] = None) -> int:
        if evt.custom_advance:
            return min(180, max(0, int(evt.advance_min)))
        if default_min is None:
            default_min = self.get_runtime_settings().get("default_schedule_advance_min", 30)
        return min(180, max(0, int(default_min)))

    def serialize_course_view(self, course: Course, default_min: Optional[int] = None) -> Dict[str, Any]:
        d = course.to_dict()
        d["advance_min"] = self.effective_course_advance(course, default_min=default_min)
        d["custom_advance"] = bool(course.custom_advance)
        return d

    def serialize_event_view(self, evt: ScheduleEvent, default_min: Optional[int] = None) -> Dict[str, Any]:
        d = evt.to_dict()
        d["advance_min"] = self.effective_event_advance(evt, default_min=default_min)
        d["custom_advance"] = bool(evt.custom_advance)
        return d

    def record_private_activity(
        self,
        umo: str,
        sender_name: str = "",
        platform: str = "",
        ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        clean_umo = str(umo or "").strip()
        if not clean_umo:
            return self.load_state()
        now_ts = float(ts if ts is not None else time.time())
        with self._lock:
            state = self.load_state()
            pinned = str(state.get("pinned_umo", "")).strip()
            if not pinned:
                state["active_umo"] = clean_umo
                state["last_chat_ts"] = now_ts
            elif clean_umo == pinned:
                state["active_umo"] = clean_umo
                state["last_chat_ts"] = now_ts

            sessions = dict(state.get("sessions", {}))
            sessions[clean_umo] = {
                "last_chat_ts": now_ts,
                "sender_name": str(sender_name or "").strip(),
                "platform": str(platform or "").strip(),
                "updated_at": datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S"),
            }
            if len(sessions) > 20:
                sorted_items = sorted(
                    sessions.items(),
                    key=lambda kv: float(kv[1].get("last_chat_ts", 0)),
                    reverse=True,
                )[:20]
                sessions = dict(sorted_items)
            state["sessions"] = sessions
            return self.save_state(state)

    def get_target_umo(self) -> str:
        state = self.load_state()
        return str(state.get("pinned_umo") or state.get("active_umo") or "").strip()

    def pin_session(self, umo: str) -> str:
        clean = str(umo or "").strip()
        if not clean:
            raise ValueError("会话 ID 不能为空")
        with self._lock:
            state = self.load_state()
            state["pinned_umo"] = clean
            state["active_umo"] = clean
            sess = state.get("sessions", {}).get(clean)
            if isinstance(sess, dict) and sess.get("last_chat_ts"):
                state["last_chat_ts"] = float(sess["last_chat_ts"])
            self.save_state(state)
            return clean

    def unpin_session(self) -> None:
        with self._lock:
            state = self.load_state()
            state["pinned_umo"] = ""
            self.save_state(state)

    @staticmethod
    def _resolve_log_ts(entry: Dict[str, Any]) -> float:
        raw_ts = entry.get("ts")
        if raw_ts is not None:
            try:
                val = float(raw_ts)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        raw_time = str(entry.get("time", "") or "").strip()
        if raw_time:
            try:
                return datetime.strptime(raw_time[:19], "%Y-%m-%d %H:%M:%S").timestamp()
            except Exception:
                pass
        return 0.0

    @staticmethod
    def _is_foldable_skip_log(entry: Any) -> bool:
        """判断一条评估日志是否属于可折叠的普通「暂不打扰」拦截记录。"""
        if not isinstance(entry, dict):
            return False
        if bool(entry.get("should_reach_out")) or bool(entry.get("starred")):
            return False
        proto = str(entry.get("protocol", "") or "").strip().lower()
        hint = str(entry.get("topic_hint", "") or "").strip()
        if proto == "manual_test" or proto.endswith("_alarm") or proto.endswith("_failed"):
            return False
        if "[manual_test]" in hint or "闹钟推送失败" in hint:
            return False
        return True

    @classmethod
    def _jev_log_fold_key(cls, entry: Any) -> str:
        """生成连续同类暂不打扰的折叠归类键；非可折叠记录返回空串。"""
        if not cls._is_foldable_skip_log(entry):
            return ""
        proto = str(entry.get("protocol", "") or "").strip().lower()
        cat = str(entry.get("topic_category", "") or "").strip().lower()
        skip_r = str(entry.get("skip_reason", "") or "").strip().lower()
        hint = str(entry.get("topic_hint", "") or "").strip().lower()
        reason = str(entry.get("reason", "") or "").strip().lower()[:40]
        base = cat or skip_r or hint or reason
        return f"{proto}|{base}" if base else ""

    @classmethod
    def _trim_jev_logs_list(
        cls, logs: List[Any], max_items: int = JEV_LOG_MAX_ITEMS
    ) -> List[Dict[str, Any]]:
        """仅保留最近 max_items 条未收藏日志；已收藏日志永久保留、不占配额。"""
        limit = max(1, int(max_items or cls.JEV_LOG_MAX_ITEMS))
        kept: List[Dict[str, Any]] = []
        unstarred_cnt = 0
        for lg in logs:
            if not isinstance(lg, dict):
                continue
            if bool(lg.get("starred")):
                kept.append(lg)
                continue
            if unstarred_cnt < limit:
                kept.append(lg)
                unstarred_cnt += 1
        return kept

    def append_jev_log(
        self, entry: Dict[str, Any], max_items: Optional[int] = None, now_ts: Optional[float] = None
    ) -> Dict[str, Any]:
        cur_ts = float(now_ts if now_ts is not None else time.time())
        limit = int(max_items) if (max_items is not None and int(max_items) > 0) else self.JEV_LOG_MAX_ITEMS
        with self._lock:
            state = self.load_state()
            item = dict(entry)
            if not item.get("id"):
                item["id"] = f"log_{_short_uuid()}"
            if not item.get("ts"):
                item["ts"] = self._resolve_log_ts(item) or cur_ts

            logs = list(state.get("jev_logs", []))
            fold_key = self._jev_log_fold_key(item)
            if logs and fold_key and self._jev_log_fold_key(logs[0]) == fold_key:
                prev = dict(logs[0])
                merged = dict(prev)
                for key in (
                    "time",
                    "ts",
                    "probability",
                    "score",
                    "reason",
                    "verdict_explain",
                    "topic_hint",
                    "topic_category",
                    "skip_reason",
                    "skip_reason_cn",
                    "status_card",
                    "protocol",
                    "mode",
                    "health_meta",
                ):
                    if key in item:
                        merged[key] = item[key]
                merged["id"] = prev.get("id") or item["id"]
                merged["first_time"] = str(prev.get("first_time") or prev.get("time") or item.get("time") or "")
                try:
                    prev_cnt = max(1, int(prev.get("repeat_count") or 1))
                except (TypeError, ValueError):
                    prev_cnt = 1
                merged["repeat_count"] = prev_cnt + 1
                merged["starred"] = False
                logs[0] = merged
                logs = self._trim_jev_logs_list(logs, max_items=limit)
                state["jev_logs"] = logs
                self.save_state(state)
                return merged

            logs = self._trim_jev_logs_list([item] + logs, max_items=limit)
            state["jev_logs"] = logs
            self.save_state(state)
            return item

    def trim_jev_logs(self, max_items: Optional[int] = None) -> int:
        limit = int(max_items) if (max_items is not None and int(max_items) > 0) else self.JEV_LOG_MAX_ITEMS
        with self._lock:
            state = self.load_state()
            logs = list(state.get("jev_logs", []))
            if not logs:
                return 0
            trimmed = self._trim_jev_logs_list(logs, max_items=limit)
            removed = len(logs) - len(trimmed)
            if removed > 0:
                state["jev_logs"] = trimmed
                self.save_state(state)
            return removed

    def purge_expired_jev_logs(
        self, retention_days: Optional[int] = None, now_ts: Optional[float] = None
    ) -> int:
        """兼容保留的清理入口：改为执行最近 100 条滚动裁剪（收藏夹免疫）。"""
        return self.trim_jev_logs()

    def toggle_jev_log_star(
        self, log_id: str = "", index: Optional[int] = None, starred: Optional[bool] = None
    ) -> Tuple[bool, bool]:
        key = str(log_id or "").strip()
        with self._lock:
            state = self.load_state()
            logs = list(state.get("jev_logs", []))
            if not logs:
                return False, False
            target_idx = -1
            if key:
                for i, lg in enumerate(logs):
                    if isinstance(lg, dict) and str(lg.get("id", "")) == key:
                        target_idx = i
                        break
            if target_idx < 0 and index is not None:
                try:
                    idx = int(index)
                except (TypeError, ValueError):
                    return False, False
                if 0 <= idx < len(logs) and isinstance(logs[idx], dict):
                    target_idx = idx
            if target_idx < 0:
                return False, False
            entry = dict(logs[target_idx])
            new_val = (not bool(entry.get("starred"))) if starred is None else bool(starred)
            entry["starred"] = new_val
            logs[target_idx] = entry
            state["jev_logs"] = logs
            self.save_state(state)
            return True, new_val

    def delete_jev_log(self, log_id: str = "", index: Optional[int] = None) -> bool:
        key = str(log_id or "").strip()
        with self._lock:
            state = self.load_state()
            logs = list(state.get("jev_logs", []))
            if not logs:
                return False
            if key:
                removed = False
                new_logs: List[Dict[str, Any]] = []
                for lg in logs:
                    if not removed and isinstance(lg, dict) and str(lg.get("id", "")) == key:
                        removed = True
                    else:
                        new_logs.append(lg)
                if removed:
                    state["jev_logs"] = new_logs
                    self.save_state(state)
                    return True
            if index is not None:
                try:
                    idx = int(index)
                except (TypeError, ValueError):
                    return False
                if 0 <= idx < len(logs):
                    logs.pop(idx)
                    state["jev_logs"] = logs
                    self.save_state(state)
                    return True
            return False

    def clear_jev_logs(self, tests_only: bool = False, skips_only: bool = False) -> int:
        with self._lock:
            state = self.load_state()
            logs = list(state.get("jev_logs", []))
            if not logs:
                return 0
            kept: List[Dict[str, Any]] = []
            removed_cnt = 0
            for lg in logs:
                if not isinstance(lg, dict):
                    continue
                if bool(lg.get("starred")):
                    kept.append(lg)
                    continue
                if tests_only:
                    is_test = (
                        str(lg.get("protocol", "")) == "manual_test"
                        or "[manual_test]" in str(lg.get("topic_hint", ""))
                    )
                    if is_test:
                        removed_cnt += 1
                    else:
                        kept.append(lg)
                elif skips_only:
                    proto = str(lg.get("protocol", "") or "")
                    hint = str(lg.get("topic_hint", "") or "")
                    is_failed_alarm = proto.endswith("_failed") or "闹钟推送失败" in hint
                    if not bool(lg.get("should_reach_out")) and not is_failed_alarm:
                        removed_cnt += 1
                    else:
                        kept.append(lg)
                else:
                    removed_cnt += 1
            if removed_cnt <= 0:
                return 0
            state["jev_logs"] = kept
            self.save_state(state)
            return removed_cnt

    def get_session_state(self) -> Dict[str, Any]:
        self.trim_jev_logs()
        state = self.load_state()
        pinned = str(state.get("pinned_umo", "")).strip()
        active = str(state.get("active_umo", "")).strip()
        return {
            "active_umo": active,
            "pinned_umo": pinned,
            "target_umo": pinned or active,
            "last_chat_ts": float(state.get("last_chat_ts", 0.0) or 0.0),
            "last_proactive_ts": float(state.get("last_proactive_ts", 0.0) or 0.0),
            "last_jev_check_ts": float(state.get("last_jev_check_ts", 0.0) or 0.0),
            "daily_soft_proactive_date": str(state.get("daily_soft_proactive_date", "")).strip(),
            "daily_soft_proactive_count": int(state.get("daily_soft_proactive_count", 0) or 0),
            "sessions": state.get("sessions", {}),
            "jev_logs": state.get("jev_logs", []),
        }

    def get_daily_soft_proactive_count(self, today_str: str) -> int:
        with self._lock:
            state = self.load_state()
            if str(state.get("daily_soft_proactive_date", "")).strip() != today_str:
                return 0
            return max(0, int(state.get("daily_soft_proactive_count", 0) or 0))

    def increment_daily_soft_proactive_count(self, today_str: str) -> int:
        with self._lock:
            state = self.load_state()
            if str(state.get("daily_soft_proactive_date", "")).strip() != today_str:
                state["daily_soft_proactive_date"] = today_str
                state["daily_soft_proactive_count"] = 1
            else:
                state["daily_soft_proactive_count"] = max(0, int(state.get("daily_soft_proactive_count", 0) or 0)) + 1
            self.save_state(state)
            return int(state["daily_soft_proactive_count"])

    def set_active_umo(self, umo: str) -> None:
        with self._lock:
            state = self.load_state()
            state["active_umo"] = str(umo or "").strip()
            self.save_state(state)

    def mark_proactive_sent(self, ts: Optional[float] = None) -> None:
        with self._lock:
            state = self.load_state()
            state["last_proactive_ts"] = float(ts if ts is not None else time.time())
            self.save_state(state)

    def mark_jev_checked(self, ts: Optional[float] = None) -> None:
        with self._lock:
            state = self.load_state()
            state["last_jev_check_ts"] = float(ts if ts is not None else time.time())
            self.save_state(state)

    def get_day_course_overrides(self, date_str: str) -> Dict[str, Dict[str, Any]]:
        state = self.load_state()
        raw_map = state.get("daily_course_overrides", {})
        day_map = raw_map.get(str(date_str).strip(), {}) if isinstance(raw_map, dict) else {}
        return dict(day_map) if isinstance(day_map, dict) else {}

    def set_day_course_override(
        self,
        date_str: str,
        course_id: str,
        remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        bypass_module: Optional[bool] = None,
        clear_remind: bool = False,
        time_str: Optional[str] = None,
        clear_time: bool = False,
        ended_at: Optional[str] = None,
        clear_ended_at: bool = False,
        location: Optional[str] = None,
        clear_location: bool = False,
        note: Optional[str] = None,
        clear_note: bool = False,
    ) -> Dict[str, Any]:
        d_key = str(date_str or "").strip()
        c_key = str(course_id or "").strip()
        if not d_key or not c_key:
            return {}
        with self._lock:
            state = self.load_state()
            all_ov = dict(state.get("daily_course_overrides", {}))
            day_ov = dict(all_ov.get(d_key, {})) if isinstance(all_ov.get(d_key), dict) else {}
            entry = dict(day_ov.get(c_key, {})) if isinstance(day_ov.get(c_key), dict) else {}
            if clear_remind:
                entry.pop("remind", None)
                entry.pop("bypass_module", None)
            else:
                if remind is not None:
                    entry["remind"] = _coerce_bool(remind, True)
                if bypass_module is not None:
                    if bool(bypass_module):
                        entry["bypass_module"] = True
                    else:
                        entry.pop("bypass_module", None)
            if advance_min is not None:
                entry["advance_min"] = min(180, _coerce_int(advance_min, 30, minimum=0))
            if clear_time:
                entry.pop("time", None)
            elif time_str is not None:
                clean_t = str(time_str or "").strip()
                if clean_t:
                    entry["time"] = clean_t
                else:
                    entry.pop("time", None)
            if clear_ended_at:
                entry.pop("ended_at", None)
            elif ended_at is not None:
                clean_e = str(ended_at or "").strip()
                if clean_e:
                    entry["ended_at"] = clean_e
                else:
                    entry.pop("ended_at", None)
            if clear_location:
                entry.pop("location", None)
            elif location is not None:
                clean_loc = str(location or "").strip()
                if clean_loc:
                    entry["location"] = clean_loc
                else:
                    entry.pop("location", None)
            if clear_note:
                entry.pop("note", None)
            elif note is not None:
                clean_note = str(note or "").strip()
                if clean_note:
                    entry["note"] = clean_note
                else:
                    entry.pop("note", None)
            if entry:
                day_ov[c_key] = entry
                all_ov[d_key] = day_ov
            else:
                day_ov.pop(c_key, None)
                if day_ov:
                    all_ov[d_key] = day_ov
                else:
                    all_ov.pop(d_key, None)
            state["daily_course_overrides"] = all_ov
            self.save_state(state)
            return entry

    def clear_day_course_overrides(self, date_str: str) -> None:
        d_key = str(date_str or "").strip()
        with self._lock:
            state = self.load_state()
            all_ov = dict(state.get("daily_course_overrides", {}))
            if d_key in all_ov:
                all_ov.pop(d_key, None)
                state["daily_course_overrides"] = all_ov
                self.save_state(state)

    def clear_day_course_override(self, date_str: str, course_id: str) -> bool:
        """清除指定日期单门课程的临时覆盖（含开关与提前时间）。"""
        d_key = str(date_str or "").strip()
        c_key = str(course_id or "").strip()
        if not d_key or not c_key:
            return False
        with self._lock:
            state = self.load_state()
            all_ov = dict(state.get("daily_course_overrides", {}))
            day_ov = all_ov.get(d_key)
            if not isinstance(day_ov, dict) or c_key not in day_ov:
                return False
            day_ov = dict(day_ov)
            day_ov.pop(c_key, None)
            if day_ov:
                all_ov[d_key] = day_ov
            else:
                all_ov.pop(d_key, None)
            state["daily_course_overrides"] = all_ov
            self.save_state(state)
            return True

    def clear_day_item_override_fields(
        self,
        date_str: str,
        item_id: str,
        clear_remind: bool = False,
        clear_advance: bool = False,
        clear_time: bool = False,
    ) -> bool:
        """按字段清理指定日期某项的今日临时覆盖（用于模板/总表改写时消除与今日视图的冲突）。"""
        d_key = str(date_str or "").strip()
        c_key = str(item_id or "").strip()
        if not d_key or not c_key or not (clear_remind or clear_advance or clear_time):
            return False
        with self._lock:
            state = self.load_state()
            raw_all = state.get("daily_course_overrides", {})
            if not isinstance(raw_all, dict):
                return False
            day_ov = raw_all.get(d_key)
            if not isinstance(day_ov, dict) or c_key not in day_ov:
                return False
            entry = day_ov.get(c_key)
            if not isinstance(entry, dict):
                return False
            new_entry = dict(entry)
            changed = False
            if clear_remind:
                for rk in ("remind", "bypass_module"):
                    if rk in new_entry:
                        new_entry.pop(rk, None)
                        changed = True
            if clear_advance and "advance_min" in new_entry:
                new_entry.pop("advance_min", None)
                changed = True
            if clear_time and "time" in new_entry:
                new_entry.pop("time", None)
                changed = True
            if not changed:
                return False
            all_ov = dict(raw_all)
            new_day = dict(day_ov)
            if new_entry:
                new_day[c_key] = new_entry
            else:
                new_day.pop(c_key, None)
            if new_day:
                all_ov[d_key] = new_day
            else:
                all_ov.pop(d_key, None)
            state["daily_course_overrides"] = all_ov
            self.save_state(state)
            return True

    def clear_day_course_advance_overrides(self, from_date_str: Optional[str] = None) -> int:
        """清除今日及之后临时覆盖中的 advance_min，保留 remind 开关覆盖；若条目变空则一并清理。"""
        cutoff = str(from_date_str or "").strip()
        with self._lock:
            state = self.load_state()
            raw_ov = state.get("daily_course_overrides", {})
            if not isinstance(raw_ov, dict) or not raw_ov:
                return 0
            all_ov = dict(raw_ov)
            cleared = 0
            for d_key in list(all_ov.keys()):
                if cutoff and str(d_key) < cutoff:
                    continue
                day_ov = all_ov.get(d_key)
                if not isinstance(day_ov, dict):
                    continue
                new_day_ov = dict(day_ov)
                for c_key in list(new_day_ov.keys()):
                    entry = new_day_ov.get(c_key)
                    if not isinstance(entry, dict):
                        continue
                    if "advance_min" in entry:
                        new_entry = dict(entry)
                        new_entry.pop("advance_min", None)
                        cleared += 1
                        if new_entry:
                            new_day_ov[c_key] = new_entry
                        else:
                            new_day_ov.pop(c_key, None)
                if new_day_ov:
                    all_ov[d_key] = new_day_ov
                else:
                    all_ov.pop(d_key, None)
            if cleared > 0:
                state["daily_course_overrides"] = all_ov
                self.save_state(state)
            return cleared

    def count_day_advance_overrides(self, from_date_str: Optional[str] = None) -> int:
        """统计今日及之后仍存在临时提前分钟覆盖的课程条数。"""
        cutoff = str(from_date_str or "").strip()
        state = self.load_state()
        raw_ov = state.get("daily_course_overrides", {})
        if not isinstance(raw_ov, dict):
            return 0
        count = 0
        for d_key, day_ov in raw_ov.items():
            if cutoff and str(d_key) < cutoff:
                continue
            if not isinstance(day_ov, dict):
                continue
            for entry in day_ov.values():
                if isinstance(entry, dict) and entry.get("advance_min") is not None:
                    count += 1
        return count

    def is_date_muted(self, date_str: str) -> bool:
        state = self.load_state()
        muted = state.get("muted_dates", [])
        return str(date_str or "").strip() in muted if isinstance(muted, list) else False

    def set_date_muted(
        self, date_str: str, muted: bool, today_str: Optional[str] = None
    ) -> List[str]:
        d_key = str(date_str or "").strip()
        with self._lock:
            state = self.load_state()
            cur = [str(d).strip() for d in state.get("muted_dates", []) if str(d).strip()]
            if today_str:
                cur = [d for d in cur if d >= today_str]
            if muted:
                if d_key and d_key not in cur:
                    cur.append(d_key)
            else:
                cur = [d for d in cur if d != d_key]
            state["muted_dates"] = sorted(set(cur))
            self.save_state(state)
            return state["muted_dates"]

    def cleanup_triggered_keys(
        self, today_str: str, now_ts: Optional[float] = None, ttl_sec: float = 86400.0
    ) -> None:
        cur_ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            state = self.load_state()
            changed = False
            if state.get("triggered_date") != today_str:
                state["triggered_date"] = today_str
                state["triggered_keys"] = []
                changed = True
            key_ts = state.get("triggered_key_ts", {})
            if isinstance(key_ts, dict):
                pruned_kts = {
                    str(k): float(v)
                    for k, v in key_ts.items()
                    if isinstance(v, (int, float)) and (cur_ts - float(v)) <= max(ttl_sec, 3600.0)
                }
                if len(pruned_kts) != len(key_ts):
                    state["triggered_key_ts"] = pruned_kts
                    changed = True
            elif key_ts is not None:
                state["triggered_key_ts"] = {}
                changed = True
            all_ov = state.get("daily_course_overrides", {})
            if isinstance(all_ov, dict):
                pruned_ov = {k: v for k, v in all_ov.items() if str(k) >= today_str}
                if len(pruned_ov) != len(all_ov):
                    state["daily_course_overrides"] = pruned_ov
                    changed = True
            muted = state.get("muted_dates", [])
            if isinstance(muted, list):
                pruned_muted = [d for d in muted if str(d) >= today_str]
                if len(pruned_muted) != len(muted):
                    state["muted_dates"] = pruned_muted
                    changed = True
            if changed:
                self.save_state(state)

    # ------------------ 健康感知联动事件指纹去重 (state.json) ------------------

    def get_consumed_health_events(
        self, retention_days: Optional[int] = None, now_ts: Optional[float] = None
    ) -> Dict[str, Dict[str, Any]]:
        """返回仍在保留期内的已消费健康事件指纹映射。"""
        cur_ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            if retention_days is None:
                retention_days = self.get_runtime_settings().get("health_consumed_retention_days", 7)
            days = max(1, min(30, _coerce_int(retention_days, 7, minimum=1)))
            max_age_sec = days * 86400.0
            state = self.load_state()
            raw = state.get("consumed_health_events", {})
            if not isinstance(raw, dict):
                return {}
            valid: Dict[str, Dict[str, Any]] = {}
            for fp, meta in raw.items():
                key = str(fp or "").strip()
                if not key or not isinstance(meta, dict):
                    continue
                try:
                    rec_ts = float(meta.get("ts", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if rec_ts > 0 and (cur_ts - rec_ts) < max_age_sec:
                    valid[key] = dict(meta)
            return valid

    def mark_health_events_consumed(
        self, events: List[Dict[str, Any]], now_ts: Optional[float] = None
    ) -> int:
        """将已成功触发主动关心的健康事件 fingerprint 写入 state.json，防止后续巡检复读。"""
        if not events:
            return 0
        cur_ts = float(now_ts if now_ts is not None else time.time())
        iso_now = datetime.fromtimestamp(cur_ts).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            retention_days = self.get_runtime_settings().get("health_consumed_retention_days", 7)
            days = max(1, min(30, _coerce_int(retention_days, 7, minimum=1)))
            max_age_sec = days * 86400.0
            state = self.load_state()
            cur_map = dict(self.get_consumed_health_events(retention_days=days, now_ts=cur_ts))
            added = 0
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                fp = str(ev.get("fingerprint") or "").strip()
                ev_type = str(ev.get("type") or "").strip().lower()
                if not fp or ev_type == "normal":
                    continue
                if fp not in cur_map:
                    added += 1
                cur_map[fp] = {
                    "ts": cur_ts,
                    "consumed_at": iso_now,
                    "type": ev_type,
                    "label": str(ev.get("label") or "").strip()[:120],
                }
            pruned = {
                k: v
                for k, v in cur_map.items()
                if (cur_ts - float(v.get("ts", 0.0) or 0.0)) < max_age_sec
            }
            state["consumed_health_events"] = pruned
            self.save_state(state)
            return added

    def purge_expired_consumed_health_events(
        self, retention_days: Optional[int] = None, now_ts: Optional[float] = None
    ) -> int:
        """清理超过保留天数的旧健康事件指纹。"""
        cur_ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            if retention_days is None:
                retention_days = self.get_runtime_settings().get("health_consumed_retention_days", 7)
            days = max(1, min(30, _coerce_int(retention_days, 7, minimum=1)))
            max_age_sec = days * 86400.0
            state = self.load_state()
            raw = state.get("consumed_health_events", {})
            if not isinstance(raw, dict) or not raw:
                return 0
            kept: Dict[str, Dict[str, Any]] = {}
            removed = 0
            for fp, meta in raw.items():
                key = str(fp or "").strip()
                if not key or not isinstance(meta, dict):
                    removed += 1
                    continue
                try:
                    rec_ts = float(meta.get("ts", 0.0) or 0.0)
                except (TypeError, ValueError):
                    removed += 1
                    continue
                if rec_ts > 0 and (cur_ts - rec_ts) < max_age_sec:
                    kept[key] = dict(meta)
                else:
                    removed += 1
            if removed > 0:
                state["consumed_health_events"] = kept
                self.save_state(state)
            return removed

    def reset_consumed_health_events(self) -> int:
        """清空全部已消费的健康事件指纹（调试/重新验证用）。"""
        with self._lock:
            state = self.load_state()
            raw = state.get("consumed_health_events", {})
            cnt = len(raw) if isinstance(raw, dict) else 0
            if cnt > 0:
                state["consumed_health_events"] = {}
                self.save_state(state)
            return cnt

    def is_triggered(
        self, key: str, today_str: str, now_ts: Optional[float] = None, ttl_sec: float = 86400.0
    ) -> bool:
        cur_ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            state = self.load_state()
            key_ts = state.get("triggered_key_ts", {})
            if isinstance(key_ts, dict) and key in key_ts:
                try:
                    if (cur_ts - float(key_ts[key])) < ttl_sec:
                        return True
                except (TypeError, ValueError):
                    pass
            if state.get("triggered_date") != today_str:
                state["triggered_date"] = today_str
                state["triggered_keys"] = []
                self.save_state(state)
                return False
            return key in state.get("triggered_keys", [])

    def mark_triggered(self, key: str, today_str: str, now_ts: Optional[float] = None) -> None:
        cur_ts = float(now_ts if now_ts is not None else time.time())
        with self._lock:
            state = self.load_state()
            if state.get("triggered_date") != today_str:
                state["triggered_date"] = today_str
                state["triggered_keys"] = []
            keys = list(state.get("triggered_keys", []))
            if key not in keys:
                keys.append(key)
            state["triggered_keys"] = keys

            raw_kts = state.get("triggered_key_ts", {})
            key_ts = dict(raw_kts) if isinstance(raw_kts, dict) else {}
            key_ts[key] = cur_ts
            state["triggered_key_ts"] = {
                str(k): float(v)
                for k, v in key_ts.items()
                if isinstance(v, (int, float)) and (cur_ts - float(v)) <= 129600.0
            }
            self.save_state(state)

    # ------------------ 全量数据导出与导入恢复 ------------------

    def export_full_backup(self) -> Dict[str, Any]:
        """导出全量插件数据（多课表档案、课程、日程、周期任务、备忘、回收站与设置，严格剔除 jev_api_key）。"""
        with self._lock:
            meta = self._load_profiles_meta()
            profiles_dump: List[Dict[str, Any]] = []
            for p in meta.get("profiles", []):
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                pid = str(p["id"])
                profiles_dump.append(
                    {
                        "id": pid,
                        "name": str(p.get("name") or pid),
                        "config": self.load_config(profile_id=pid).to_dict(),
                        "courses": [c.to_dict() for c in self.load_courses(profile_id=pid)],
                        "events": [e.to_dict() for e in self.load_events(profile_id=pid)],
                    }
                )
            settings_dump = dict(self.get_runtime_settings())
            settings_dump.pop("jev_api_key", None)
            state_data = self.load_state()
            starred_jev_logs = [
                dict(lg)
                for lg in state_data.get("jev_logs", [])
                if isinstance(lg, dict) and bool(lg.get("starred"))
            ]
            return {
                "backup_type": "mindful_mate_full_backup",
                "version": "2.8.0",
                "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "active_profile_id": self.get_active_profile_id(),
                "profiles": profiles_dump,
                "daily_tasks": [t.to_dict() for t in self.load_daily_tasks()],
                "memos": [m.to_dict() for m in self.load_memos()],
                "trash": self.load_trash(),
                "starred_jev_logs": starred_jev_logs,
                "settings": settings_dump,
            }

    def import_full_backup(self, data: Dict[str, Any]) -> Dict[str, int]:
        """从全量备份安全恢复多课表、日程、周期任务、备忘、回收站与非密钥配置（保留本地已有 jev_api_key）。"""
        if not isinstance(data, dict):
            raise ValueError("备份数据格式无效：根节点必须是 JSON 对象")
        if data.get("backup_type") != "mindful_mate_full_backup" and not any(
            k in data for k in ("profiles", "daily_tasks", "memos", "settings")
        ):
            raise ValueError("不是有效的「心跳日程伴侣」全量备份文件")

        with self._lock:
            total_courses = 0
            total_events = 0
            raw_profiles = data.get("profiles")
            meta_profiles: List[Dict[str, str]] = []
            if isinstance(raw_profiles, list) and raw_profiles:
                for idx, item in enumerate(raw_profiles):
                    if not isinstance(item, dict):
                        continue
                    pid = str(item.get("id") or ("default" if idx == 0 else f"schedule_{_short_uuid()}")).strip()
                    p_name = str(item.get("name") or pid).strip()
                    meta_profiles.append({"id": pid, "name": p_name})

                    cfg = SemesterConfig.from_dict(item.get("config") or {})
                    courses = [Course.from_dict(c) for c in (item.get("courses") or []) if isinstance(c, dict)]
                    events = [ScheduleEvent.from_dict(e) for e in (item.get("events") or []) if isinstance(e, dict)]

                    cfg_f, crs_f, evt_f = self._get_profile_files(pid)
                    self._atomic_write_json(cfg_f, cfg.to_dict())
                    self.save_courses(courses, profile_id=pid)
                    self.save_events(events, profile_id=pid)
                    total_courses += len(courses)
                    total_events += len(events)

                active_pid = str(data.get("active_profile_id") or meta_profiles[0]["id"]).strip()
                if active_pid not in {p["id"] for p in meta_profiles}:
                    active_pid = meta_profiles[0]["id"]
                self._atomic_write_json(
                    self.profiles_file,
                    {"active_profile_id": active_pid, "profiles": meta_profiles},
                )

            daily_tasks = []
            if isinstance(data.get("daily_tasks"), list):
                daily_tasks = [DailyTask.from_dict(t) for t in data["daily_tasks"] if isinstance(t, dict)]
                self.save_daily_tasks(daily_tasks)
            else:
                daily_tasks = self.load_daily_tasks()

            memos = []
            if isinstance(data.get("memos"), list):
                memos = [MemoItem.from_dict(m) for m in data["memos"] if isinstance(m, dict)]
                self.save_memos(memos)
            else:
                memos = self.load_memos()

            trash_items = []
            if isinstance(data.get("trash"), list):
                trash_items = [t for t in data["trash"] if isinstance(t, dict) and t.get("trash_id")]
                self.save_trash(trash_items)
            else:
                trash_items = self.load_trash()

            if isinstance(data.get("settings"), dict):
                cur_rt = self.get_runtime_settings()
                existing_key = cur_rt.get("jev_api_key", "")
                incoming_rt = dict(data["settings"])
                incoming_rt.pop("jev_api_key", None)
                updated_rt = self.update_runtime_settings(incoming_rt)
                if existing_key and not updated_rt.get("jev_api_key"):
                    self.update_runtime_settings({"jev_api_key": existing_key})

            restored_starred_cnt = 0
            raw_starred = data.get("starred_jev_logs")
            if isinstance(raw_starred, list) and raw_starred:
                st_now = self.load_state()
                cur_logs = [dict(lg) for lg in st_now.get("jev_logs", []) if isinstance(lg, dict)]
                existing_ids = {str(lg.get("id", "")).strip() for lg in cur_logs if lg.get("id")}
                for raw_lg in raw_starred:
                    if not isinstance(raw_lg, dict):
                        continue
                    lg_copy = dict(raw_lg)
                    lg_copy["starred"] = True
                    lg_id = str(lg_copy.get("id", "")).strip()
                    if not lg_id:
                        lg_id = f"log_{_short_uuid()}"
                        lg_copy["id"] = lg_id
                    if lg_id in existing_ids:
                        continue
                    existing_ids.add(lg_id)
                    cur_logs.append(lg_copy)
                    restored_starred_cnt += 1
                if restored_starred_cnt > 0:
                    cur_logs.sort(key=lambda x: self._resolve_log_ts(x), reverse=True)
                    st_now["jev_logs"] = cur_logs
                    self.save_state(st_now)

            return {
                "profile_count": len(meta_profiles),
                "course_count": total_courses,
                "event_count": total_events,
                "daily_task_count": len(daily_tasks),
                "memo_count": len(memos),
                "trash_count": len(trash_items),
                "starred_log_count": restored_starred_cnt,
            }
