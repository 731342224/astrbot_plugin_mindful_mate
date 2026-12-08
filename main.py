"""AstrBot 薄胶水入口：负责生命周期调度、私聊追踪锁定、5 领域精简 @llm_tool、全模型安全的无感看板与统一侧边栏 API。"""

import asyncio
import copy
from pathlib import Path
import json
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

from astrbot.api import llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import error_response, json_response, request

try:
    from astrbot.api.agents import TextPart
except ImportError:
    try:
        from astrbot.core.agent.message import TextPart
    except ImportError:
        TextPart = None

from .proactive_engine import (
    PROACTIVE_BLOCKED_TOOL_NAMES,
    PROACTIVE_WAKEUP_MARKER,
    ProactiveEngine,
    invalidate_decision_scan_cache,
)
from .schedule_manager import ScheduleManager
from .storage import ScheduleEvent, ScheduleStorage, _coerce_bool, mask_secret

PLUGIN_NAME = "astrbot_plugin_mindful_mate"
BANNER_PREFIX = "[实时状态看板 |"


@register(
    PLUGIN_NAME,
    "夜玄",
    "心跳日程伴侣：四模块解耦智能课表、日程、周期任务与原生决策模型主动陪伴管家",
    "2.13.1",
    "https://github.com/731342224/astrbot_plugin_mindful_mate",
)
class SchedulePlugin(Star):
    """AstrBot 智能课表、日程与主动陪伴插件主入口"""

    def __init__(self, context: Context, config: Optional[Dict[str, Any]] = None):
        super().__init__(context)
        self.plugin_config: Any = config if config is not None else {}

        data_dir = self._resolve_data_dir()
        self.storage = ScheduleStorage(data_dir=data_dir)
        self.manager = ScheduleManager(self.storage)

        init_settings = self.storage.get_runtime_settings(self.plugin_config)
        self.proactive_engine: Optional[ProactiveEngine] = None
        if _coerce_bool(init_settings.get("enable_proactive_reminder"), False):
            self.proactive_engine = self._build_proactive_engine()

        self._register_web_apis()
        logger.info(
            f"[{PLUGIN_NAME}] v2.13.1 已初始化 | 数据目录: {self.storage.data_dir} | "
            f"主动引擎: {'启用' if self.proactive_engine else '关闭'}"
        )

    def _resolve_data_dir(self) -> Path:
        try:
            raw_dir = StarTools.get_data_dir(PLUGIN_NAME)
            if raw_dir:
                return Path(raw_dir)
        except TypeError:
            try:
                raw_dir = StarTools.get_data_dir()
                if raw_dir:
                    return Path(raw_dir)
            except Exception:
                pass
        except Exception:
            pass

        plugin_dir = Path(__file__).resolve().parent
        if plugin_dir.parent.name == "plugins":
            return plugin_dir.parent.parent / "plugin_data" / PLUGIN_NAME
        return Path("data") / "plugin_data" / PLUGIN_NAME

    def _build_proactive_engine(self) -> ProactiveEngine:
        return ProactiveEngine(
            context=self.context,
            storage=self.storage,
            manager=self.manager,
            plugin_config=self.plugin_config,
        )

    def _is_proactive_running(self) -> bool:
        return bool(self.proactive_engine and self.proactive_engine.is_running)

    def _get_jev_mode_info(self) -> Dict[str, Any]:
        engine = self.proactive_engine or self._build_proactive_engine()
        return engine.get_jev_mode_info()

    def _get_wakeup_mode_info(self) -> Dict[str, Any]:
        engine = self.proactive_engine or self._build_proactive_engine()
        return engine.get_wakeup_mode_info()

    def _list_available_providers(self) -> List[Dict[str, Any]]:
        engine = self.proactive_engine or self._build_proactive_engine()
        return engine.list_available_decision_sources()

    async def _apply_runtime_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """更新侧边栏单一配置真源 settings.json，并支持侧边栏热启停主动提醒引擎。"""
        def _save_rt_sync():
            patch = dict(updates)
            if "quiet_hours" in patch and patch["quiet_hours"] is not None:
                patch["quiet_hours"] = self.manager.update_quiet_hours(str(patch["quiet_hours"]))
            self.storage.update_runtime_settings(patch)
            invalidate_decision_scan_cache()
            return patch

        clean_updates = await asyncio.to_thread(_save_rt_sync)

        if "enable_proactive_reminder" in clean_updates:
            want_on = _coerce_bool(clean_updates["enable_proactive_reminder"], False)
            if want_on:
                if self.proactive_engine is None:
                    self.proactive_engine = self._build_proactive_engine()
                await self.proactive_engine.start()
            else:
                if self.proactive_engine is not None:
                    await self.proactive_engine.stop()
                    self.proactive_engine = None

        return await asyncio.to_thread(self._build_settings_snapshot)

    def _build_settings_snapshot(self) -> Dict[str, Any]:
        st = self.storage.get_runtime_settings(self.plugin_config)
        raw_key = st.pop("jev_api_key", "")
        st["has_jev_api_key"] = bool(raw_key)
        st["jev_api_key_masked"] = mask_secret(raw_key)
        return st

    async def initialize(self) -> None:
        if self.proactive_engine is not None:
            await self.proactive_engine.start()

    async def terminate(self) -> None:
        if self.proactive_engine is not None:
            await self.proactive_engine.stop()

    # =========================================================================
    # 1. 私聊活跃会话追踪与防劫持锁定
    # =========================================================================

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def track_private_session(self, event: AstrMessageEvent):
        """记录私聊活跃会话；若已锁定目标会话，则仅更新候选列表而绝不覆盖主推送目标。"""
        try:
            umo = getattr(event, "unified_msg_origin", "")
            if not umo:
                return
            sender_name = ""
            if hasattr(event, "get_sender_name") and callable(event.get_sender_name):
                sender_name = str(event.get_sender_name() or "")
            platform = ""
            if hasattr(event, "get_platform_name") and callable(event.get_platform_name):
                platform = str(event.get_platform_name() or "")
            await asyncio.to_thread(
                self.storage.record_private_activity,
                umo=umo,
                sender_name=sender_name,
                platform=platform,
            )
        except Exception as e:
            logger.debug(f"[{PLUGIN_NAME}] 记录私聊活跃状态跳过: {e}")

    # =========================================================================
    # 2. 原有聊天指令兼容 (/课表, /备忘)
    # =========================================================================

    @filter.command("课表", alias={"schedule"})
    async def cmd_schedule(self, event: AstrMessageEvent):
        """手动查询课表与日程，支持 /课表、/课表 明天、/课表 本周、/课表 全部、/课表 备忘、/课表 绑定、/课表 解绑。"""
        raw = ""
        if hasattr(event, "get_message_str") and callable(event.get_message_str):
            raw = str(event.get_message_str() or "").strip()
        elif hasattr(event, "message_str"):
            raw = str(event.message_str or "").strip()

        parts = raw.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else "today"

        if arg in ("绑定", "锁定", "pin"):
            umo = getattr(event, "unified_msg_origin", "")
            if not umo:
                yield event.plain_result("未能获取当前会话标识，请在私聊中使用 /课表 绑定。")
                return
            await asyncio.to_thread(self.storage.pin_session, umo)
            yield event.plain_result(f"已锁定当前会话为主动提醒与陪伴推送目标：\n{umo}")
            return

        if arg in ("解绑", "解锁", "unpin"):
            await asyncio.to_thread(self.storage.unpin_session)
            yield event.plain_result("已解除目标会话锁定，恢复自动跟随最近一次私聊。")
            return

        try:
            result = await asyncio.to_thread(self.manager.format_schedule_query, arg or "today")
        except Exception as e:
            result = f"查询课表失败：{e}"
        yield event.plain_result(result)

    @filter.command("备忘", alias={"memo"})
    async def cmd_memo(self, event: AstrMessageEvent):
        """快捷查看或记一条备忘：/备忘 查看 或 /备忘 买牛奶。"""
        raw = ""
        if hasattr(event, "get_message_str") and callable(event.get_message_str):
            raw = str(event.get_message_str() or "").strip()
        elif hasattr(event, "message_str"):
            raw = str(event.message_str or "").strip()

        parts = raw.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg or arg in ("查看", "列表", "list"):
            memo_txt = await asyncio.to_thread(self.manager.format_schedule_query, "memos")
            yield event.plain_result(memo_txt)
            return
        try:
            memo = await asyncio.to_thread(self.manager.add_memo, arg)
            yield event.plain_result(f"已记入备忘：{memo.content}（ID:{memo.id}）")
        except Exception as e:
            yield event.plain_result(f"记录备忘失败：{e}")

    # =========================================================================
    # 3. 单一聚合 @llm_tool（支持主动顺手记录课程、日程与备忘）
    # =========================================================================

    async def _run_llm_action(self, tool_label: str, **kwargs: Any) -> str:
        """统一在线程池执行 ScheduleManager LLM 动作，确保不阻塞事件循环。"""
        try:
            return await asyncio.to_thread(self.manager.handle_llm_action, **kwargs)
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] {tool_label} 执行异常: {e}")
            return f"操作失败：{e}"

    @llm_tool(name="query_schedule")
    async def query_schedule(
        self,
        event: AstrMessageEvent,
        date_str: str = "today",
        profile_name: str = "",
    ) -> str:
        """只读查询课表、单次日程、周期任务或备忘（如“我明天有什么课”、“查看本周安排”、“有哪些备忘”）。

        Args:
            date_str(string): 查询范围："today"、"tomorrow"、"day_after_tomorrow"、"this_week"、"next_week"、"daily"（周期任务）、"memos"（备忘）、"all"（完整总表）或 "YYYY-MM-DD"。
            profile_name(string): 可选指定课表档案名，留空查当前课表。
        """
        clean_date = str(date_str or "today").strip()
        action = "list_all" if clean_date.lower() in ("all", "list_all") else "query_day"
        return await self._run_llm_action(
            "query_schedule",
            action=action,
            date_str=clean_date or "today",
            profile_name=profile_name,
        )

    @llm_tool(name="manage_event_or_memo")
    async def manage_event_or_memo(
        self,
        event: AstrMessageEvent,
        action: str = "add_schedule",
        title: str = "",
        date_str: str = "today",
        start_time: str = "",
        end_time: str = "",
        location: str = "",
        note: str = "",
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        today_only: bool = False,
    ) -> str:
        """管理单次定时日程（如“明天两点开会”、“周五去拔牙”）与无钟点随手备忘（如“记得买牛奶”）。用户隐含提及行程时应主动调用。

        Args:
            action(string): 操作："add_schedule"（记单次日程）、"update_schedule"（修改日程/时间/开关提醒）、"complete_schedule"（标记日程已完成）、"delete_schedule"（删日程）、"add_memo"（记无钟点备忘）、"complete_memo"（完成备忘）、"delete_memo"（删备忘）。
            title(string): 日程标题或备忘内容（删除/修改/完成时填关键词即可）。
            date_str(string): 日期，如 "today"、"tomorrow"、"day_after_tomorrow"、"YYYY-MM-DD"。
            start_time(string): 开始时间 "HH:MM"，如 "14:30"（全天事件可留空）。
            end_time(string): 结束时间 "HH:MM"（可选）。
            location(string): 地点（可选）。
            note(string): 备注、感受或细节，如 "带身份证"、"有点紧张"（可选）。
            enable_remind(boolean): 是否响闹钟（默认 true；仅需知晓而不响铃时传 false）。
            advance_min(number): 提前提醒分钟数，如 15、30、60（可选）。
            today_only(boolean): 仅临时调整今天的某条日程提醒时传 true，否则 false。
        """
        raw = str(action or "add_schedule").strip().lower()
        act_map = {
            "add": "add_schedule",
            "create": "add_schedule",
            "update": "update_schedule",
            "edit": "update_schedule",
            "complete": "complete_schedule",
            "done": "complete_schedule",
            "finish": "complete_schedule",
            "delete": "delete_schedule",
            "remove": "delete_schedule",
            "memo": "add_memo",
        }
        mapped = act_map.get(raw, raw)
        return await self._run_llm_action(
            "manage_event_or_memo",
            action=mapped,
            target=title,
            date_str=date_str,
            start_time=start_time,
            end_time=end_time,
            location=location,
            note=note,
            enable_remind=enable_remind,
            advance_min=advance_min,
            today_only=today_only,
        )

    @llm_tool(name="manage_daily_task")
    async def manage_daily_task(
        self,
        event: AstrMessageEvent,
        action: str = "add",
        title: str = "",
        time_str: str = "",
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        repeat_type: str = "",
        interval_days: Optional[int] = None,
        repeat_weekdays: str = "",
        description: str = "",
        checklist: str = "",
        today_only: bool = False,
    ) -> str:
        """管理重复周期任务与每日习惯打卡（如“每天21点吃维生素”、“每周一三五健身”、“隔天敷面膜”、“我今天背完单词了”）。

        Args:
            action(string): 操作："add"（新建周期任务）、"complete"（今日打卡/完成任务）、"update"（修改时间/周期/要求/开关）、"delete"（删除周期任务）。
            title(string): 任务名称或关键词（如 "吃维生素"、"背单词"）。
            time_str(string): 固定时间 "HH:MM"，如 "21:00"（不填则为全天弹性任务）。
            enable_remind(boolean): 是否准点必达提醒（true=到点必提醒；false=弹性关心）。
            advance_min(number): 提前提醒分钟数（默认 15，可选）。
            repeat_type(string): 周期模式："daily"（每天）、"interval"（隔N天）、"weekdays"（指定星期）。
            interval_days(number): 隔几天一次（如 2 表示每 2 天一次）。
            repeat_weekdays(string): 指定星期执行（如 "1,3,5" 或 "周一,周三,周五"）。
            description(string): 详细要求或验收标准（可选）。
            checklist(string): 子步骤清单，分号或换行分隔（如 "热身10分钟; 拉伸"）。
            today_only(boolean): 仅今天临时取消或修改某任务提醒而不改长期模板时传 true。
        """
        raw = str(action or "add").strip().lower()
        act_map = {
            "add": "add_daily_task",
            "create": "add_daily_task",
            "add_daily_task": "add_daily_task",
            "complete": "complete_daily_task",
            "done": "complete_daily_task",
            "check": "complete_daily_task",
            "checkin": "complete_daily_task",
            "finish": "complete_daily_task",
            "complete_daily_task": "complete_daily_task",
            "update": "update_daily_task",
            "edit": "update_daily_task",
            "toggle": "update_daily_task",
            "update_daily_task": "update_daily_task",
            "delete": "delete_daily_task",
            "remove": "delete_daily_task",
            "delete_daily_task": "delete_daily_task",
        }
        mapped = act_map.get(raw, raw)
        return await self._run_llm_action(
            "manage_daily_task",
            action=mapped,
            target=title,
            start_time=time_str,
            enable_remind=enable_remind,
            advance_min=advance_min,
            repeat_type=repeat_type,
            interval_days=interval_days,
            repeat_weekdays=repeat_weekdays,
            description=description,
            checklist=checklist,
            today_only=today_only,
        )

    @llm_tool(name="manage_course")
    async def manage_course(
        self,
        event: AstrMessageEvent,
        action: str = "toggle_remind",
        course_name: str = "",
        date_str: str = "today",
        to_date: str = "",
        reschedule_mode: str = "move",
        day_of_week: str = "",
        start_time: str = "",
        end_time: str = "",
        start_period: int = 0,
        end_period: int = 0,
        weeks: str = "",
        from_week: Optional[int] = None,
        location: str = "",
        teacher: str = "",
        enable_remind: Optional[bool] = None,
        advance_min: Optional[int] = None,
        today_only: bool = False,
        note: str = "",
    ) -> str:
        """管理固定课表与调课：临时调课、整天调休、永久改课、开关闹钟、临时停课、增删固定课程或切换课表档案。

        Args:
            action(string): 操作："reschedule_course"（单节临时调课，把 date_str 的课调到 to_date）、"move_day_courses"（整天调课/调休，把 date_str 全天课程搬到 to_date）、"undo_reschedule"（撤销调课）、"update_course"（永久改课，可配 from_week 从第几周起生效）、"toggle_remind"（开关某门课提醒/改提前分钟）、"cancel_course"（标记某天停课）、"add_course"（新增固定课）、"delete_course"（删固定课）、"switch_profile"（切换课表）、"create_profile"（新建课表）。
            course_name(string): 课程名称、简称、课表档案名或调课组 ID（move_day_courses 时可留空）。
            date_str(string): 日期；在 reschedule_course / move_day_courses 中表示原日期（如 "周五"、"本周五"、"today"、"YYYY-MM-DD"）。
            to_date(string): 调课目标日期（仅 reschedule_course / move_day_courses 必填，如 "下周一"、"YYYY-MM-DD"）。
            reschedule_mode(string): 整天调课模式（仅 move_day_courses 可选）："move"（仅搬运，默认）、"replace"（搬运并停掉目标日原课）、"swap"（两天课程互换）。
            day_of_week(string): 星期几（如 "1"~"7" 或 "周一"~"周日"，add_course 必填，update_course 可选）。
            start_time(string): 上课时间 "HH:MM"（可选，若提供 start_period 可不填）。
            end_time(string): 下课时间 "HH:MM"（可选）。
            start_period(number): 起始节次，如 1（可选；reschedule_course 若与原节次不同则传入）。
            end_period(number): 结束节次，如 2（可选）。
            weeks(string): 上课周次，如 "1-16"、"1-15单"（add_course / update_course 可选）。
            from_week(number): 从第几教学周起永久改课生效（仅 update_course 可选，如 10 表示第 10 周起改时间，前面周次保留不变）。
            location(string): 上课教室（可选）。
            teacher(string): 任课教师（可选）。
            enable_remind(boolean): 是否开启课前闹钟（true/false）。
            advance_min(number): 课前提前提醒分钟数，如 15、30。
            today_only(boolean): 说“今天这节课先别提醒，下周照常”时传 true；永久关闭传 false。
            note(string): 停课或调课原因等备注（可选）。
        """
        raw = str(action or "toggle_remind").strip().lower()
        act_map = {
            "toggle": "toggle_course_remind",
            "toggle_remind": "toggle_course_remind",
            "toggle_course_remind": "toggle_course_remind",
            "cancel": "cancel_course",
            "cancel_course": "cancel_course",
            "reschedule": "reschedule_course",
            "reschedule_course": "reschedule_course",
            "move_course": "reschedule_course",
            "move_day": "move_day_courses",
            "move_day_courses": "move_day_courses",
            "reschedule_day": "move_day_courses",
            "swap_day_courses": "move_day_courses",
            "undo_reschedule": "undo_reschedule",
            "cancel_reschedule": "undo_reschedule",
            "revert_reschedule": "undo_reschedule",
            "update": "update_course",
            "edit": "update_course",
            "update_course": "update_course",
            "edit_course": "update_course",
            "add": "add_course",
            "add_course": "add_course",
            "delete": "delete_course",
            "remove": "delete_course",
            "delete_course": "delete_course",
            "switch": "switch_profile",
            "switch_profile": "switch_profile",
            "create": "create_profile",
            "create_profile": "create_profile",
        }
        mapped = act_map.get(raw, raw)
        return await self._run_llm_action(
            "manage_course",
            action=mapped,
            target=course_name,
            date_str=date_str,
            to_date=to_date,
            reschedule_mode=reschedule_mode,
            day_of_week=day_of_week,
            start_time=start_time,
            end_time=end_time,
            start_period=start_period,
            end_period=end_period,
            weeks=weeks,
            from_week=from_week,
            location=location,
            teacher=teacher,
            note=note,
            enable_remind=enable_remind,
            advance_min=advance_min,
            today_only=today_only,
        )

    @llm_tool(name="manage_reminder_settings")
    async def manage_reminder_settings(
        self,
        event: AstrMessageEvent,
        action: str = "get",
        quiet_hours: Optional[str] = None,
        pause_jev_during_busy: Optional[bool] = None,
        mute_hard_reminders_in_quiet: Optional[bool] = None,
        enable_proactive_reminder: Optional[bool] = None,
        enable_jev_sentinel: Optional[bool] = None,
        enable_course_reminders: Optional[bool] = None,
        enable_schedule_reminders: Optional[bool] = None,
        enable_daily_task_reminders: Optional[bool] = None,
        default_course_advance_min: Optional[int] = None,
        default_schedule_advance_min: Optional[int] = None,
        chat_cooldown_hours: Optional[float] = None,
        max_daily_proactive: Optional[int] = None,
    ) -> str:
        """查看或修改插件提醒与免打扰设置（如“设置凌晨到八点免打扰”、“上课期间别主动找我”、“关闭全部课程闹钟”、“课程默认提前20分钟提醒”）。无需手写 JSON。

        Args:
            action(string): "get"（查看当前全部设置）或 "update"（修改传入的设置项，传入任意参数时自动按更新处理）。
            quiet_hours(string): 免打扰时间段，逗号分隔，如 "00:30-08:00, 12:30-14:00"；传空字符串 "" 清空。
            pause_jev_during_busy(boolean): 上课或日程进行中是否暂停闲聊搭话（true/false）。
            mute_hard_reminders_in_quiet(boolean): 免打扰期间是否连同准点硬闹钟一起静音（true/false）。
            enable_proactive_reminder(boolean): 主动提醒与陪伴总开关（true/false）。
            enable_jev_sentinel(boolean): 潜意识决策陪伴哨兵开关（true/false）。
            enable_course_reminders(boolean): 固定课程准点闹钟总闸（true/false）。
            enable_schedule_reminders(boolean): 单次日程准点闹钟总闸（true/false）。
            enable_daily_task_reminders(boolean): 每日任务必达闹钟总闸（true/false）。
            default_course_advance_min(number): 课程默认提前提醒分钟数（0~180）。
            default_schedule_advance_min(number): 日程默认提前提醒分钟数（0~180）。
            chat_cooldown_hours(number): 主动搭话沉默冷却小时数（0.1~72）。
            max_daily_proactive(number): 每日轨道 B 主动搭话上限次数（0~20，0 代表不限制，不影响准点硬闹钟）。
        """
        raw_candidates: Dict[str, Any] = {
            "quiet_hours": quiet_hours,
            "pause_jev_during_busy": pause_jev_during_busy,
            "mute_hard_reminders_in_quiet": mute_hard_reminders_in_quiet,
            "enable_proactive_reminder": enable_proactive_reminder,
            "enable_jev_sentinel": enable_jev_sentinel,
            "enable_course_reminders": enable_course_reminders,
            "enable_schedule_reminders": enable_schedule_reminders,
            "enable_daily_task_reminders": enable_daily_task_reminders,
            "default_course_advance_min": default_course_advance_min,
            "default_schedule_advance_min": default_schedule_advance_min,
            "chat_cooldown_hours": chat_cooldown_hours,
            "max_daily_proactive": max_daily_proactive,
        }
        updates = {k: v for k, v in raw_candidates.items() if v is not None}
        try:
            if updates:
                res = await asyncio.to_thread(self.manager.update_runtime_preferences, updates)
                rt = await asyncio.to_thread(self.storage.get_runtime_settings, self.plugin_config)
                await self._apply_runtime_settings(rt)
                return res
            _ = action
            return await asyncio.to_thread(self.manager.update_runtime_preferences, None)
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] manage_reminder_settings 执行异常: {e}")
            return f"提醒设置更新失败：{e}"

    # =========================================================================
    # 4. 前缀缓存 & 全模型安全的无感状态看板 (on_llm_request)
    # =========================================================================

    @staticmethod
    def _is_banner_allowed_for_context(
        umo: str,
        is_private: bool,
        pinned_umo: str,
    ) -> bool:
        """隐私保护判定：已锁定会话时仅向锁定会话注入看板；未锁定时仅允许私聊注入，防止群聊/他人泄露个人日程。"""
        clean_pinned = str(pinned_umo or "").strip()
        clean_umo = str(umo or "").strip()
        if clean_pinned:
            return bool(clean_umo) and clean_umo == clean_pinned
        return bool(is_private)

    @staticmethod
    def _extract_tool_name(tool: Any) -> str:
        if isinstance(tool, dict):
            fn = tool.get("function")
            raw = tool.get("name") or (fn.get("name") if isinstance(fn, dict) else "")
            return str(raw or "").strip()
        return str(getattr(tool, "name", "") or "").strip()

    @staticmethod
    def _extract_msg_text(msg: Any) -> str:
        if isinstance(msg, dict):
            content = msg.get("content", "")
        else:
            raw_text = getattr(msg, "text", None)
            if raw_text is not None:
                return str(raw_text)
            content = getattr(msg, "content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: List[str] = []
            for p in content:
                if isinstance(p, dict):
                    parts.append(str(p.get("text", "") or ""))
                else:
                    p_text = getattr(p, "text", None)
                    parts.append(str(p_text if p_text is not None else p))
            return " ".join(parts)
        return str(content or "")

    @classmethod
    def _is_mindful_proactive_request(cls, event: Any, req: Any, umo: str = "") -> bool:
        def _has_proactive_kind(val: Any) -> bool:
            return isinstance(val, dict) and val.get("kind") == "proactive_message"

        if event is not None:
            if hasattr(event, "get_extra") and callable(event.get_extra):
                try:
                    if _has_proactive_kind(event.get_extra("mindful_mate")):
                        return True
                    extra_meta = event.get_extra("metadata")
                    if isinstance(extra_meta, dict) and _has_proactive_kind(extra_meta.get("mindful_mate")):
                        return True
                except Exception:
                    pass
            ev_meta = getattr(event, "metadata", None)
            if _has_proactive_kind(ev_meta) or (
                isinstance(ev_meta, dict) and _has_proactive_kind(ev_meta.get("mindful_mate"))
            ):
                return True

        prompt_txt = str(getattr(req, "prompt", "") or "")
        if PROACTIVE_WAKEUP_MARKER in prompt_txt:
            return True

        if event is not None:
            msg_str = str(getattr(event, "message_str", "") or "")
            if not msg_str and hasattr(event, "get_message_str") and callable(event.get_message_str):
                try:
                    msg_str = str(event.get_message_str() or "")
                except Exception:
                    msg_str = ""
            if PROACTIVE_WAKEUP_MARKER in msg_str:
                return True

        extra_parts = getattr(req, "extra_user_content_parts", None)
        if isinstance(extra_parts, list):
            for part in extra_parts:
                if PROACTIVE_WAKEUP_MARKER in cls._extract_msg_text(part):
                    return True

        # 工具循环第 2+ 轮：req.prompt 通常为空，仅在当前 UMO 处于主动唤醒执行期内核对最新一条 user 上下文
        if not prompt_txt.strip() and ProactiveEngine.is_agent_turn_active(umo):
            contexts = getattr(req, "contexts", None)
            if isinstance(contexts, list):
                for msg in reversed(contexts):
                    role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
                    if role == "user":
                        return PROACTIVE_WAKEUP_MARKER in cls._extract_msg_text(msg)

        return False

    @classmethod
    def _strip_proactive_blocked_tools(cls, event: Any, req: Any, umo: str = "") -> bool:
        try:
            if not cls._is_mindful_proactive_request(event, req, umo=umo):
                return False
            func_tool = getattr(req, "func_tool", None)
            if func_tool is None:
                return False

            if isinstance(func_tool, list):
                if not any(cls._extract_tool_name(t) in PROACTIVE_BLOCKED_TOOL_NAMES for t in func_tool):
                    return False
                req.func_tool = [
                    t for t in func_tool if cls._extract_tool_name(t) not in PROACTIVE_BLOCKED_TOOL_NAMES
                ]
                logger.debug(f"[{PLUGIN_NAME}] 主动唤醒轮次已临时移除防重发工具: send_message_to_user")
                return True

            if hasattr(func_tool, "tools") and isinstance(func_tool.tools, list):
                if not any(cls._extract_tool_name(t) in PROACTIVE_BLOCKED_TOOL_NAMES for t in func_tool.tools):
                    return False
                cloned = copy.copy(func_tool)
                cloned.tools = [
                    t for t in func_tool.tools if cls._extract_tool_name(t) not in PROACTIVE_BLOCKED_TOOL_NAMES
                ]
                req.func_tool = cloned
                logger.debug(f"[{PLUGIN_NAME}] 主动唤醒轮次已临时移除防重发工具: send_message_to_user")
                return True

            if hasattr(func_tool, "remove_tool") and callable(func_tool.remove_tool):
                cloned = copy.copy(func_tool)
                for name in PROACTIVE_BLOCKED_TOOL_NAMES:
                    cloned.remove_tool(name)
                req.func_tool = cloned
                logger.debug(f"[{PLUGIN_NAME}] 主动唤醒轮次已临时移除防重发工具: send_message_to_user")
                return True
        except Exception as e:
            logger.debug(f"[{PLUGIN_NAME}] 主动唤醒工具过滤跳过: {e}")
        return False

    @filter.on_llm_request()
    async def inject_context_banner(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        仅作为临时片段附着在当前用户消息上（extra_user_content_parts + mark_as_temp），
        绝不改写 system_prompt 与 tools 前缀，且避免在历史中间插入 role=system 引发 Claude/Gemini 400。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        try:
            self._strip_proactive_blocked_tools(event, req, umo=umo)
        except Exception as e:
            logger.debug(f"[{PLUGIN_NAME}] 主动唤醒工具过滤跳过: {e}")
        is_private = True
        if hasattr(event, "is_private_chat") and callable(event.is_private_chat):
            try:
                is_private = bool(event.is_private_chat())
            except Exception:
                is_private = True
        elif hasattr(event, "get_group_id") and callable(event.get_group_id):
            try:
                is_private = not bool(event.get_group_id())
            except Exception:
                is_private = True

        def _load_banner_if_enabled() -> str:
            if not self.storage.get_runtime_settings(self.plugin_config).get("enable_context_banner", True):
                return ""
            sess_state = self.storage.get_session_state()
            if not self._is_banner_allowed_for_context(umo, is_private, sess_state.get("pinned_umo", "")):
                return ""
            return self.manager.build_context_banner()

        try:
            banner = await asyncio.to_thread(_load_banner_if_enabled)
            if not banner:
                return

            if (
                hasattr(req, "extra_user_content_parts")
                and isinstance(req.extra_user_content_parts, list)
                and TextPart is not None
            ):
                part = TextPart(text=banner)
                if hasattr(part, "mark_as_temp") and callable(part.mark_as_temp):
                    part.mark_as_temp()
                elif hasattr(part, "make_as_temp") and callable(part.make_as_temp):
                    part.make_as_temp()
                req.extra_user_content_parts.append(part)
                return

            # 兜底：当运行环境未提供 extra_user_content_parts 时，浅拷贝拼接到最后一条 user 消息前
            contexts = getattr(req, "contexts", None)
            if isinstance(contexts, list) and contexts:
                new_contexts: List[Dict[str, Any]] = []
                for msg in contexts:
                    if (
                        isinstance(msg, dict)
                        and msg.get("role") == "system"
                        and str(msg.get("content", "")).startswith(BANNER_PREFIX)
                    ):
                        continue
                    new_contexts.append(dict(msg) if isinstance(msg, dict) else msg)
                banner_msg = {"role": "user", "content": banner}
                if new_contexts and isinstance(new_contexts[-1], dict) and new_contexts[-1].get("role") == "user":
                    new_contexts.insert(len(new_contexts) - 1, banner_msg)
                else:
                    new_contexts.append(banner_msg)
                req.contexts = new_contexts
        except Exception as e:
            logger.debug(f"[{PLUGIN_NAME}] 状态看板注入跳过: {e}")

    # =========================================================================
    # 5. 统一侧边栏 WebUI 后端 API 路由
    # =========================================================================

    async def _parse_request_json(self) -> Dict[str, Any]:
        try:
            if hasattr(request, "json") and callable(request.json):
                try:
                    data = await request.json(default={})
                except TypeError:
                    data = await request.json()
                return data if isinstance(data, dict) else {}
            if hasattr(request, "get_json") and callable(request.get_json):
                data = await request.get_json()
                return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 解析请求 JSON 失败: {e}")
        return {}

    def _get_query_param(self, key: str, default: str = "") -> str:
        """兼容 Quart/Flask (args)、Starlette (query_params)、query dict 与原始 query_string。"""
        for attr in ("args", "query_params", "query"):
            mapping = getattr(request, attr, None)
            if mapping is not None and hasattr(mapping, "get"):
                try:
                    val = mapping.get(key)
                    if val is not None and str(val).strip():
                        return str(val).strip()
                except Exception:
                    pass
        raw_qs = getattr(request, "query_string", None)
        if raw_qs:
            try:
                qs_text = raw_qs.decode("utf-8", errors="ignore") if isinstance(raw_qs, (bytes, bytearray)) else str(raw_qs)
                parsed = parse_qs(qs_text, keep_blank_values=False)
                vals = parsed.get(key)
                if vals and str(vals[0]).strip():
                    return str(vals[0]).strip()
            except Exception:
                pass
        return default

    def _register_web_apis(self) -> None:
        if not hasattr(self.context, "register_web_api"):
            return
        routes = [
            (f"/{PLUGIN_NAME}/overview", self.api_overview, ["GET"], "获取学期配置、课程、今日时间轴、备忘与引擎状态"),
            (f"/{PLUGIN_NAME}/day", self.api_day_overview, ["GET", "POST"], "获取指定日期的课程与日程时间轴"),
            (f"/{PLUGIN_NAME}/day/mute", self.api_day_mute, ["POST"], "一键静音或恢复指定日期全部闹钟"),
            (f"/{PLUGIN_NAME}/config/save", self.api_config_save, ["POST"], "保存学期与作息设置"),
            (f"/{PLUGIN_NAME}/import", self.api_import, ["POST"], "导入 .ics 或 .json 课表"),
            (f"/{PLUGIN_NAME}/export", self.api_export, ["GET", "POST"], "导出当前课表为 .ics 或 .json 文件"),
            (f"/{PLUGIN_NAME}/course/save", self.api_course_save, ["POST"], "新增或编辑固定课程"),
            (f"/{PLUGIN_NAME}/course/toggle", self.api_course_toggle, ["POST"], "切换单门课程提醒开关与提前分钟数"),
            (f"/{PLUGIN_NAME}/course/delete", self.api_course_delete, ["POST"], "删除固定课程"),
            (f"/{PLUGIN_NAME}/course/reschedule", self.api_course_reschedule, ["POST"], "单节临时调课、整天调休与一键撤销"),
            (f"/{PLUGIN_NAME}/events", self.api_events_list, ["GET"], "获取所有单次日程与停课记录"),
            (f"/{PLUGIN_NAME}/events/save", self.api_events_save, ["POST"], "新增、编辑或删除单次日程与停课"),
            (f"/{PLUGIN_NAME}/schedule/toggle", self.api_schedule_toggle, ["POST"], "切换单次日程提醒开关、提前分钟数或完成状态"),
            (f"/{PLUGIN_NAME}/memos", self.api_memos_manage, ["GET", "POST"], "管理随手备忘录"),
            (f"/{PLUGIN_NAME}/daily_tasks", self.api_daily_tasks_manage, ["GET", "POST"], "管理周期任务与打卡"),
            (f"/{PLUGIN_NAME}/trash", self.api_trash_manage, ["GET", "POST"], "管理回收站与保留天数"),
            (f"/{PLUGIN_NAME}/profiles", self.api_profiles_manage, ["GET", "POST"], "管理与切换多份课表档案"),
            (f"/{PLUGIN_NAME}/proactive/settings", self.api_proactive_settings, ["GET", "POST"], "获取或修改主动陪伴策略与锁定会话"),
            (f"/{PLUGIN_NAME}/proactive/test_wakeup", self.api_proactive_test_wakeup, ["POST"], "一键测试跨平台完整人设唤醒"),
            (f"/{PLUGIN_NAME}/proactive/test_judge", self.api_proactive_test_judge, ["POST"], "立即测试一次判断模型 (Jev/Kev-4B) 打分"),
        ]
        for path, handler, methods, desc in routes:
            try:
                self.context.register_web_api(path, handler, methods, desc)
            except Exception as e:
                logger.error(f"[{PLUGIN_NAME}] 注册 Web API 路由失败 ({path}): {e}")

    def _serialize_courses(self, courses: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        rt = self.storage.get_runtime_settings(self.plugin_config)
        def_adv = rt.get("default_course_advance_min", 30)
        items = self.storage.load_courses() if courses is None else courses
        return [self.storage.serialize_course_view(c, default_min=def_adv) for c in items]

    def _serialize_events(self, events: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        rt = self.storage.get_runtime_settings(self.plugin_config)
        def_adv = rt.get("default_schedule_advance_min", 30)
        if events is None:
            self.manager.auto_complete_ended_schedules()
            items = self.storage.load_events()
        else:
            items = events
        return [self.storage.serialize_event_view(e, default_min=def_adv) for e in items]

    def _build_advance_sync_stats(self) -> Dict[str, int]:
        today_str = self.manager.resolve_date_str("today").strftime("%Y-%m-%d")
        courses = self.storage.load_courses()
        events = self.storage.load_events()
        custom_course_count = sum(1 for c in courses if getattr(c, "custom_advance", False))
        day_course_adv_override_count = self.storage.count_day_advance_overrides(from_date_str=today_str)
        custom_schedule_count = sum(
            1
            for e in events
            if getattr(e, "type", "custom_event") == "custom_event" and getattr(e, "custom_advance", False)
        )
        return {
            "custom_course_count": custom_course_count,
            "day_course_adv_override_count": day_course_adv_override_count,
            "course_unfollowed_count": custom_course_count + day_course_adv_override_count,
            "custom_schedule_count": custom_schedule_count,
        }

    async def api_overview(self):
        try:
            def _load_overview_sync():
                config = self.storage.load_config()
                current_week = self.manager.calculate_teaching_week(self.manager.resolve_date_str("today"), config)
                return {
                    "status": "ok",
                    "active_profile_id": self.storage.get_active_profile_id(),
                    "profiles": self.storage.list_profiles(),
                    "config": config.to_dict(),
                    "courses": self._serialize_courses(),
                    "current_week": current_week,
                    "today_overview": self.manager.get_today_overview(),
                    "memos": [m.to_dict() for m in self.storage.load_memos()],
                    "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                    "trash": self.manager.list_trash(),
                    "settings": self._build_settings_snapshot(),
                    "advance_sync": self._build_advance_sync_stats(),
                    "session_state": self.storage.get_session_state(),
                    "proactive_running": self._is_proactive_running(),
                    "jev_mode": self._get_jev_mode_info(),
                    "wakeup_mode_info": self._get_wakeup_mode_info(),
                    "available_providers": self._list_available_providers(),
                }

            payload = await asyncio.to_thread(_load_overview_sync)
            return json_response(payload)
        except Exception as e:
            return error_response(str(e), status=500)

    async def api_day_overview(self):
        try:
            date_q = ""
            if getattr(request, "method", "GET") == "POST":
                body = await self._parse_request_json()
                date_q = str(body.get("date") or "").strip()
            if not date_q:
                date_q = self._get_query_param("date", "today") or "today"
            day_ov = await asyncio.to_thread(self.manager.get_day_overview, date_str=date_q)
            return json_response({"status": "ok", "day_overview": day_ov})
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_day_mute(self):
        try:
            body = await self._parse_request_json()
            date_q = str(body.get("date") or "today").strip()
            muted = bool(body.get("muted", True))
            reset_ov = bool(body.get("reset_overrides"))

            def _sync_mute():
                target_d_str = self.manager.resolve_date_str(date_q).strftime("%Y-%m-%d")
                today_str = self.manager.resolve_date_str("today").strftime("%Y-%m-%d")
                if reset_ov:
                    self.storage.clear_day_course_overrides(target_d_str)
                self.storage.set_date_muted(target_d_str, muted=muted, today_str=today_str)
                return {
                    "status": "ok",
                    "muted": muted,
                    "date": target_d_str,
                    "message": f"已一键静音 {target_d_str} 全部闹钟（不影响其他日期和课表）"
                    if muted
                    else f"已恢复 {target_d_str} 的提醒闹钟",
                    "day_overview": self.manager.get_day_overview(date_str=target_d_str),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_sync_mute))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_course_toggle(self):
        try:
            body = await self._parse_request_json()
            scope = str(body.get("scope", "course")).strip().lower()
            enable_remind = body.get("remind") if "remind" in body else None
            advance_min = body.get("advance_min") if "advance_min" in body else None
            reset_advance = bool(body.get("reset_advance", False))

            if scope == "all_courses":
                date_q = str(body.get("date") or "").strip()

                def _all_courses_sync():
                    cnt = self.manager.batch_update_courses_remind(
                        enable_remind=enable_remind,
                        advance_min=advance_min,
                        reset_advance=reset_advance,
                    )
                    resp_payload: Dict[str, Any] = {
                        "status": "ok",
                        "scope": "all_courses",
                        "updated_count": cnt,
                        "message": f"已将全部 {cnt} 个课程时段（含今日临时提前时间）恢复为跟随全局默认，今日单独开关已保留"
                        if reset_advance
                        else f"已批量更新全部 {cnt} 个课程时段的提醒设置",
                        "courses": self._serialize_courses(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }
                    if date_q:
                        resp_payload["day_overview"] = self.manager.get_day_overview(date_str=date_q)
                    return resp_payload

                return json_response(await asyncio.to_thread(_all_courses_sync))

            target = str(body.get("id") or body.get("name") or "").strip()
            if not target:
                return error_response("缺少课程 id 或 name", status=400)

            if scope == "day":
                date_q = str(body.get("date") or "today").strip()
                clear_ov = bool(body.get("clear_override", False))

                def _day_course_sync():
                    resolved_d = self.manager.resolve_date_str(date_q).strftime("%Y-%m-%d")
                    if clear_ov:
                        cleared = self.manager.clear_day_course_override(date_str=resolved_d, course_id=target)
                        return {
                            "status": "ok",
                            "scope": "day",
                            "date": resolved_d,
                            "cleared": cleared,
                            "message": f"已撤回 {resolved_d} 这节课的临时修改，恢复跟随课表",
                            "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                            "today_overview": self.manager.get_today_overview(),
                            "advance_sync": self._build_advance_sync_stats(),
                        }
                    ov = self.manager.toggle_day_course_remind(
                        date_str=resolved_d,
                        course_id=target,
                        enable_remind=enable_remind,
                        advance_min=advance_min,
                    )
                    return {
                        "status": "ok",
                        "scope": "day",
                        "date": resolved_d,
                        "override": ov,
                        "message": "已仅今日单独开启这节课提醒（不受课表总开关关闭影响）"
                        if ov.get("bypass_module")
                        else f"已仅修改 {resolved_d} 当天这节课的提醒（不改动课表本体）",
                        "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }

                return json_response(await asyncio.to_thread(_day_course_sync))

            def _course_sync():
                updated = self.manager.toggle_course_remind(
                    target_name=target,
                    enable_remind=enable_remind,
                    advance_min=advance_min,
                    reset_advance=reset_advance,
                )
                rt = self.storage.get_runtime_settings(self.plugin_config)
                def_adv = rt.get("default_course_advance_min", 30)
                return {
                    "status": "ok",
                    "scope": "course",
                    "message": "已恢复跟随全局默认提前时间" if reset_advance else "已更新课表默认提醒设置",
                    "updated_courses": [self.storage.serialize_course_view(c, def_adv) for c in updated],
                    "courses": self._serialize_courses(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_course_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_schedule_toggle(self):
        try:
            body = await self._parse_request_json()
            scope = str(body.get("scope", "schedule")).strip().lower()
            reset_advance = bool(body.get("reset_advance", False))

            if scope == "all_schedules":
                def _all_sched_sync():
                    cnt = self.manager.batch_reset_schedules_advance()
                    return {
                        "status": "ok",
                        "scope": "all_schedules",
                        "updated_count": cnt,
                        "message": f"已将全部 {cnt} 条单次日程恢复为跟随全局默认",
                        "events": self._serialize_events(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }

                return json_response(await asyncio.to_thread(_all_sched_sync))

            target = str(body.get("id") or body.get("title") or "").strip()
            if not target:
                return error_response("缺少日程 id 或 title", status=400)

            if scope == "day":
                date_q = str(body.get("date") or "today").strip()
                clear_ov = bool(body.get("clear_override", False))
                raw_time = body.get("start_time") if "start_time" in body else (body.get("time") if "time" in body else None)

                def _day_sched_sync():
                    resolved_d = self.manager.resolve_date_str(date_q).strftime("%Y-%m-%d")
                    if clear_ov:
                        cleared = self.manager.clear_day_course_override(date_str=resolved_d, course_id=target)
                        return {
                            "status": "ok",
                            "scope": "day",
                            "date": resolved_d,
                            "cleared": cleared,
                            "message": f"已撤回 {resolved_d} 该日程的今日临时修改，恢复跟随总开关",
                            "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                            "today_overview": self.manager.get_today_overview(),
                            "advance_sync": self._build_advance_sync_stats(),
                        }
                    ov = self.manager.toggle_day_schedule_remind(
                        date_str=resolved_d,
                        event_id=target,
                        enable_remind=body.get("remind") if "remind" in body else None,
                        advance_min=body.get("advance_min") if "advance_min" in body else None,
                        time_str=raw_time,
                    )
                    return {
                        "status": "ok",
                        "scope": "day",
                        "date": resolved_d,
                        "override": ov,
                        "message": "已单独开启今日该日程提醒（不受日程总开关关闭影响）"
                        if ov.get("bypass_module")
                        else f"已更新 {resolved_d} 该日程今日提醒状态",
                        "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }

                return json_response(await asyncio.to_thread(_day_sched_sync))

            def _sched_sync():
                evt = self.manager.update_schedule(
                    target=target,
                    remind=body.get("remind") if "remind" in body else None,
                    advance_min=body.get("advance_min") if "advance_min" in body else None,
                    done=body.get("done") if "done" in body else None,
                    reset_advance=reset_advance,
                )
                rt = self.storage.get_runtime_settings(self.plugin_config)
                def_adv = rt.get("default_schedule_advance_min", 30)
                return {
                    "status": "ok",
                    "message": "已恢复跟随全局默认提前时间" if reset_advance else "日程状态已更新",
                    "event": self.storage.serialize_event_view(evt, def_adv),
                    "events": self._serialize_events(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_sched_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_memos_manage(self):
        try:
            if getattr(request, "method", "POST") == "GET":
                payload = await asyncio.to_thread(
                    lambda: {
                        "status": "ok",
                        "memos": [m.to_dict() for m in self.storage.load_memos()],
                        "today_overview": self.manager.get_today_overview(),
                    }
                )
                return json_response(payload)
            body = await self._parse_request_json()
            action = str(body.get("action", "add")).strip().lower()

            def _memo_sync():
                if action == "add":
                    memo = self.manager.add_memo(str(body.get("content", "")))
                    msg = "已添加备忘"
                elif action in ("toggle", "complete"):
                    memo = self.manager.complete_memo(
                        target=str(body.get("id") or body.get("content") or ""),
                        done=bool(body.get("done", True)),
                    )
                    msg = "已更新备忘状态"
                elif action == "delete":
                    removed = self.manager.delete_memo(str(body.get("id") or body.get("content") or ""))
                    memo = removed[0] if removed else None
                    msg = "备忘已移入回收站"
                else:
                    raise ValueError(f"不支持的备忘操作: {action}")
                return {
                    "status": "ok",
                    "message": msg,
                    "memo": memo.to_dict() if memo else None,
                    "memos": [m.to_dict() for m in self.storage.load_memos()],
                    "trash": self.manager.list_trash(),
                    "today_overview": self.manager.get_today_overview(),
                }

            return json_response(await asyncio.to_thread(_memo_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_daily_tasks_manage(self):
        try:
            if getattr(request, "method", "POST") == "GET":
                payload = await asyncio.to_thread(
                    lambda: {
                        "status": "ok",
                        "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                        "today_overview": self.manager.get_today_overview(),
                    }
                )
                return json_response(payload)
            body = await self._parse_request_json()
            action = str(body.get("action", "add")).strip().lower()
            scope = str(body.get("scope", "task")).strip().lower()
            target = str(body.get("id") or body.get("title") or "").strip()

            if scope == "day":
                if not target:
                    return error_response("缺少周期任务 id 或 title", status=400)
                date_q = str(body.get("date") or "today").strip()
                clear_ov = bool(body.get("clear_override", False))

                def _day_task_sync():
                    resolved_d = self.manager.resolve_date_str(date_q).strftime("%Y-%m-%d")
                    if clear_ov:
                        cleared = self.manager.clear_day_course_override(date_str=resolved_d, course_id=target)
                        return {
                            "status": "ok",
                            "scope": "day",
                            "date": resolved_d,
                            "cleared": cleared,
                            "message": f"已撤回 {resolved_d} 该任务的今日临时修改，恢复跟随模板",
                            "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                            "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                            "today_overview": self.manager.get_today_overview(),
                            "advance_sync": self._build_advance_sync_stats(),
                        }
                    ov = self.manager.toggle_day_daily_task_remind(
                        date_str=resolved_d,
                        task_id=target,
                        enable_remind=body.get("remind") if "remind" in body else None,
                        advance_min=body.get("advance_min") if "advance_min" in body else None,
                        time_str=body.get("time") if "time" in body else (body.get("start_time") if "start_time" in body else None),
                    )
                    return {
                        "status": "ok",
                        "scope": "day",
                        "date": resolved_d,
                        "override": ov,
                        "message": "已仅今日单独开启该任务提醒（不受总开关关闭影响）"
                        if ov.get("bypass_module")
                        else f"已仅更新 {resolved_d} 当天该任务安排（不影响长期模板）",
                        "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                        "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }

                return json_response(await asyncio.to_thread(_day_task_sync))

            def _task_sync():
                extra_payload: Dict[str, Any] = {}
                if action == "add":
                    task = self.manager.add_daily_task(
                        title=str(body.get("title", "")),
                        time_str=str(body.get("time", "")),
                        remind=bool(body.get("remind", False)),
                        advance_min=int(body.get("advance_min", 15) if body.get("advance_min") is not None else 15),
                        note=str(body.get("note", "")),
                        description=str(body.get("description", "")),
                        checklist=body.get("checklist"),
                        repeat_type=str(body.get("repeat_type", "daily") or "daily"),
                        interval_days=body.get("interval_days", 1),
                        repeat_weekdays=body.get("repeat_weekdays"),
                        start_date=str(body.get("start_date", "") or ""),
                        end_date=str(body.get("end_date", "") or ""),
                    )
                    msg = f"已添加周期任务《{task.title}》"
                elif action in ("toggle_done", "complete"):
                    task = self.manager.complete_daily_task(
                        target=target,
                        done=bool(body.get("done", True)),
                        date_str=str(body.get("date") or "today"),
                    )
                    msg = "已更新周期任务打卡状态"
                elif action == "toggle_checklist":
                    task = self.manager.toggle_daily_task_checklist_item(
                        target=target,
                        index=int(body.get("index", 0)),
                        checked=bool(body.get("checked", True)),
                        date_str=str(body.get("date") or "today"),
                    )
                    msg = "已完成子步骤更新" if str(body.get("date") or "today") in (task.completed_dates or []) else "已更新子步骤状态"
                elif action in ("update", "toggle_remind", "edit"):
                    task = self.manager.update_daily_task(
                        target=target,
                        title=body.get("title") if body.get("id") and "title" in body else None,
                        time_str=body.get("time") if "time" in body else None,
                        remind=body.get("remind") if "remind" in body else None,
                        advance_min=body.get("advance_min") if "advance_min" in body else None,
                        note=body.get("note") if "note" in body else None,
                        enabled=body.get("enabled") if "enabled" in body else None,
                        description=body.get("description") if "description" in body else None,
                        checklist=body.get("checklist") if "checklist" in body else None,
                        repeat_type=body.get("repeat_type") if "repeat_type" in body else None,
                        interval_days=body.get("interval_days") if "interval_days" in body else None,
                        repeat_weekdays=body.get("repeat_weekdays") if "repeat_weekdays" in body else None,
                        start_date=body.get("start_date") if "start_date" in body else None,
                        end_date=body.get("end_date") if "end_date" in body else None,
                    )
                    msg = "周期任务设置已更新"
                elif action == "delete":
                    removed = self.manager.delete_daily_task(target=target)
                    task = removed[0] if removed else None
                    extra_payload["trash"] = self.manager.list_trash()
                    msg = "周期任务已移入回收站"
                else:
                    raise ValueError(f"不支持的周期任务操作: {action}")

                date_q = str(body.get("date") or "").strip()
                resp_data: Dict[str, Any] = {
                    "status": "ok",
                    "message": msg,
                    "task": task.to_dict() if task else None,
                    "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                    "today_overview": self.manager.get_today_overview(),
                    **extra_payload,
                }
                if date_q and date_q != "today":
                    resp_data["day_overview"] = self.manager.get_day_overview(date_str=date_q)
                return resp_data

            return json_response(await asyncio.to_thread(_task_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_proactive_settings(self):
        try:
            if getattr(request, "method", "POST") == "GET":
                payload = await asyncio.to_thread(
                    lambda: {
                        "status": "ok",
                        "settings": self._build_settings_snapshot(),
                        "advance_sync": self._build_advance_sync_stats(),
                        "session_state": self.storage.get_session_state(),
                        "proactive_running": self._is_proactive_running(),
                        "jev_mode": self._get_jev_mode_info(),
                        "available_providers": self._list_available_providers(),
                    }
                )
                return json_response(payload)

            body = await self._parse_request_json()
            action = str(body.get("action", "save")).strip().lower()
            if action == "pin_session":
                umo = str(body.get("umo") or await asyncio.to_thread(self.storage.get_target_umo)).strip()
                if not umo:
                    return error_response("暂无可锁定的私聊会话，请先给机器人发送一条私聊消息。", status=400)
                await asyncio.to_thread(self.storage.pin_session, umo)
                msg = "已锁定目标私聊会话"
            elif action == "unpin_session":
                await asyncio.to_thread(self.storage.unpin_session)
                msg = "已解除目标会话锁定"
            elif action == "rescan":
                invalidate_decision_scan_cache()
                msg = "已重新扫描可用决策模型与提供商"
            elif action == "delete_log":
                ok = await asyncio.to_thread(
                    self.storage.delete_jev_log,
                    log_id=str(body.get("id") or body.get("log_id") or "").strip(),
                    index=body.get("index"),
                )
                msg = "已删除该条评估日志" if ok else "未找到该条评估日志"
            elif action == "toggle_star_log":
                ok, is_starred = await asyncio.to_thread(
                    self.storage.toggle_jev_log_star,
                    log_id=str(body.get("id") or body.get("log_id") or "").strip(),
                    index=body.get("index"),
                    starred=body.get("starred"),
                )
                if not ok:
                    msg = "未找到该条评估日志"
                else:
                    msg = "已加入收藏夹（永久保留，免疫 100 条淘汰与清空）" if is_starred else "已移出收藏夹"
            elif action == "clear_skip_logs":
                removed_cnt = await asyncio.to_thread(self.storage.clear_jev_logs, skips_only=True)
                msg = f"已清除 {removed_cnt} 条未收藏「暂不打扰」记录（已推送、闹钟与收藏记录均已保留）"
            elif action == "clear_test_logs":
                removed_cnt = await asyncio.to_thread(self.storage.clear_jev_logs, tests_only=True)
                msg = f"已清除 {removed_cnt} 条未收藏手动测试记录"
            elif action == "clear_logs":
                removed_cnt = await asyncio.to_thread(self.storage.clear_jev_logs, tests_only=False)
                msg = f"已清空 {removed_cnt} 条未收藏评估日志（已收藏记录保持保留）"
            elif action == "export_full_backup":
                def _export_backup_sync():
                    bk = self.storage.export_full_backup()
                    d_tag = self.manager.resolve_date_str("today").strftime("%Y-%m-%d")
                    return bk, d_tag, json.dumps(bk, ensure_ascii=False, indent=2)

                backup_data, date_tag, content_str = await asyncio.to_thread(_export_backup_sync)
                return json_response(
                    {
                        "status": "ok",
                        "message": "已导出全量备份（含课表、日程、周期任务、备忘、回收站、收藏夹日志与设置，已剔除密钥）",
                        "filename": f"mindful_mate_full_backup_{date_tag}.json",
                        "backup": backup_data,
                        "content": content_str,
                    }
                )
            elif action == "import_full_backup":
                raw_bk = body.get("backup") if "backup" in body else body.get("content")
                if isinstance(raw_bk, str):
                    try:
                        parsed_bk = json.loads(raw_bk)
                    except Exception as exc:
                        return error_response(f"备份 JSON 解析失败：{exc}", status=400)
                elif isinstance(raw_bk, dict):
                    parsed_bk = raw_bk
                else:
                    return error_response("请提供合法的备份 JSON 数据", status=400)

                stats = await asyncio.to_thread(self.storage.import_full_backup, parsed_bk)
                rt_after = await asyncio.to_thread(self.storage.get_runtime_settings, self.plugin_config)
                await self._apply_runtime_settings({"enable_proactive_reminder": bool(rt_after.get("enable_proactive_reminder"))})
                snap_payload = await asyncio.to_thread(
                    lambda: {
                        "active_profile_id": self.storage.get_active_profile_id(),
                        "profiles": self.storage.list_profiles(),
                        "config": self.storage.load_config().to_dict(),
                        "courses": self._serialize_courses(),
                        "events": self._serialize_events(),
                        "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                        "memos": [m.to_dict() for m in self.storage.load_memos()],
                        "trash": self.manager.list_trash(),
                        "settings": self._build_settings_snapshot(),
                        "session_state": self.storage.get_session_state(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }
                )
                star_msg = f" · {stats['starred_log_count']} 条收藏日志" if stats.get("starred_log_count") else ""
                return json_response(
                    {
                        "status": "ok",
                        "message": (
                            f"恢复完成：{stats['profile_count']} 份课表 · {stats['course_count']} 门课程 · "
                            f"{stats['event_count']} 条日程 · {stats['daily_task_count']} 项周期任务 · "
                            f"{stats['memo_count']} 条备忘{star_msg}"
                        ),
                        "stats": stats,
                        **snap_payload,
                    }
                )
            else:
                updates: Dict[str, Any] = {}
                for key in (
                    "enable_context_banner",
                    "enable_proactive_reminder",
                    "enable_course_reminders",
                    "enable_schedule_reminders",
                    "enable_daily_task_reminders",
                    "default_course_advance_min",
                    "default_schedule_advance_min",
                    "quiet_hours",
                    "mute_hard_reminders_in_quiet",
                    "pause_jev_during_busy",
                    "enable_jev_sentinel",
                    "jev_provider_id",
                    "jev_protocol",
                    "jev_threshold",
                    "jev_fallback_to_main_llm",
                    "jev_api_base",
                    "jev_model",
                    "jev_check_interval_min",
                    "jev_timeout_sec",
                    "jev_context_turns",
                    "chat_cooldown_hours",
                    "max_daily_proactive",
                    "trash_retention_days",
                    "wakeup_mode",
                ):
                    if key in body:
                        updates[key] = body[key]
                if bool(body.get("clear_jev_api_key")):
                    updates["jev_api_key"] = ""
                elif "jev_api_key" in body:
                    new_key = str(body.get("jev_api_key") or "").strip()
                    if new_key and "****" not in new_key:
                        updates["jev_api_key"] = new_key
                await self._apply_runtime_settings(updates)
                msg = "主动陪伴与决策模型策略已保存"

            resp_after = await asyncio.to_thread(
                lambda: {
                    "status": "ok",
                    "message": msg,
                    "settings": self._build_settings_snapshot(),
                    "advance_sync": self._build_advance_sync_stats(),
                    "session_state": self.storage.get_session_state(),
                    "proactive_running": self._is_proactive_running(),
                    "jev_mode": self._get_jev_mode_info(),
                    "wakeup_mode_info": self._get_wakeup_mode_info(),
                    "available_providers": self._list_available_providers(),
                    "courses": self._serialize_courses(),
                    "events": self._serialize_events(),
                    "today_overview": self.manager.get_today_overview(),
                }
            )
            return json_response(resp_after)
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_proactive_test_wakeup(self):
        is_temp = self.proactive_engine is None
        engine = self.proactive_engine or self._build_proactive_engine()
        try:
            body = await self._parse_request_json()
            res = await engine.trigger_test_wakeup(custom_note=str(body.get("note", "")))
            if not res.get("ok"):
                return error_response(res.get("message", "测试唤醒失败"), status=400)
            return json_response({"status": "ok", **res})
        except Exception as e:
            return error_response(str(e), status=500)
        finally:
            if is_temp:
                await engine.stop()

    async def api_proactive_test_judge(self):
        is_temp = self.proactive_engine is None
        engine = self.proactive_engine or self._build_proactive_engine()
        try:
            res = await engine.test_jev_decision()
            if not res.get("ok"):
                return error_response(res.get("message", "判别模型测试失败"), status=400)
            return json_response({"status": "ok", **res})
        except Exception as e:
            return error_response(str(e), status=500)
        finally:
            if is_temp:
                await engine.stop()

    async def api_profiles_manage(self):
        try:
            if getattr(request, "method", "POST") == "GET":
                payload = await asyncio.to_thread(
                    lambda: {
                        "status": "ok",
                        "active_profile_id": self.storage.get_active_profile_id(),
                        "profiles": self.storage.list_profiles(),
                    }
                )
                return json_response(payload)
            body = await self._parse_request_json()
            action = str(body.get("action", "switch")).strip().lower()
            target_id = str(body.get("id", "")).strip()
            name = str(body.get("name", "")).strip()

            def _profile_sync():
                if action == "switch":
                    if not target_id and not name:
                        raise ValueError("缺少要切换的课表 id 或 name")
                    info = self.storage.switch_profile(target_id or name)
                    msg = f"已切换到课表：《{info['name']}》"
                elif action == "create":
                    if not name:
                        raise ValueError("新建课表名称不能为空")
                    info = self.storage.create_profile(
                        name=name,
                        semester_name=str(body.get("semester_name") or name).strip(),
                        start_date=str(body.get("start_date") or "").strip(),
                        total_weeks=int(body.get("total_weeks") or 20),
                        copy_from_current=bool(body.get("copy_from_current", False)),
                        switch_to_new=True,
                    )
                    msg = f"已新建并切换到课表：《{info['name']}》"
                elif action == "rename":
                    if not target_id or not name:
                        raise ValueError("重命名课表需要提供 id 与新的 name")
                    info = self.storage.rename_profile(target_id, name)
                    msg = f"已重命名课表为：《{info['name']}》"
                elif action == "delete":
                    if not target_id:
                        raise ValueError("删除课表缺少 id 参数")
                    self.storage.delete_profile(target_id)
                    msg = "已删除该课表"
                else:
                    raise ValueError(f"不支持的课表管理操作: {action}")

                config = self.storage.load_config()
                current_week = self.manager.calculate_teaching_week(self.manager.resolve_date_str("today"), config)
                return {
                    "status": "ok",
                    "message": msg,
                    "active_profile_id": self.storage.get_active_profile_id(),
                    "profiles": self.storage.list_profiles(),
                    "config": config.to_dict(),
                    "courses": self._serialize_courses(),
                    "events": self._serialize_events(),
                    "current_week": current_week,
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_profile_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_config_save(self):
        try:
            body = await self._parse_request_json()
            updated = await asyncio.to_thread(self.storage.update_config, body)
            if "enable_reminder" in body:
                await self._apply_runtime_settings({"enable_proactive_reminder": bool(body["enable_reminder"])})

            def _cfg_resp_sync():
                current_week = self.manager.calculate_teaching_week(self.manager.resolve_date_str("today"), updated)
                return {
                    "status": "ok",
                    "message": "学期与作息配置已保存",
                    "config": updated.to_dict(),
                    "current_week": current_week,
                    "today_overview": self.manager.get_today_overview(),
                    "proactive_running": self._is_proactive_running(),
                    "settings": self._build_settings_snapshot(),
                }

            return json_response(await asyncio.to_thread(_cfg_resp_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_import(self):
        try:
            body = await self._parse_request_json()
            file_type = str(body.get("file_type", "")).strip().lower().lstrip(".")
            content = str(body.get("content", ""))
            mode = str(body.get("mode", "overwrite")).strip().lower()
            if mode not in ("overwrite", "merge"):
                mode = "overwrite"
            if not content.strip():
                return error_response("导入的文件内容为空", status=400)

            def _import_sync():
                config = self.storage.load_config()
                if file_type == "ics":
                    parsed_courses = self.manager.parse_ics_content(content, config)
                elif file_type == "json":
                    parsed_courses, extracted_cfg = self.manager.parse_json_content(content)
                    if extracted_cfg:
                        config = self.storage.update_config(extracted_cfg)
                else:
                    raise ValueError(f"不支持的文件类型: {file_type}")
                final_courses = self.storage.import_courses(parsed_courses, mode=mode)
                return {
                    "status": "ok",
                    "message": f"成功解析 {len(parsed_courses)} 门课程（模式：{mode}）",
                    "imported_count": len(parsed_courses),
                    "total_count": len(final_courses),
                    "courses": self._serialize_courses(final_courses),
                    "config": config.to_dict(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            resp_imp = await asyncio.to_thread(_import_sync)
            return json_response(resp_imp)
        except Exception as e:
            return error_response(f"导入失败：{e}", status=400)

    async def api_export(self):
        try:
            body = {}
            if getattr(request, "method", "POST") == "POST":
                body = await self._parse_request_json()
            else:
                body = {
                    "file_type": self._get_query_param("file_type", "ics"),
                    "profile_id": self._get_query_param("profile_id", ""),
                }

            file_type = str(body.get("file_type", "ics")).strip().lower()
            profile_id = str(body.get("profile_id", "")).strip() or None
            include_events = bool(body.get("include_events", True))

            def _export_sync():
                pid = self.storage.resolve_profile_id(profile_id)
                config = self.storage.load_config(profile_id=pid)
                courses = self.storage.load_courses(profile_id=pid)
                events = self.storage.load_events(profile_id=pid) if include_events else []
                safe_name = config.semester_name.replace(" ", "_").replace("/", "-") or "schedule"

                if file_type == "ics":
                    content = self.manager.export_ics_content(
                        config=config, courses=courses, events=events, include_events=include_events
                    )
                    filename = f"{safe_name}.ics"
                    mime = "text/calendar;charset=utf-8"
                elif file_type == "json_courses":
                    content = self.manager.export_json_content(config=config, courses=courses, courses_only=True)
                    filename = f"{safe_name}_courses.json"
                    mime = "application/json;charset=utf-8"
                else:
                    content = self.manager.export_json_content(
                        config=config, courses=courses, events=events, courses_only=False
                    )
                    filename = f"{safe_name}_backup.json"
                    mime = "application/json;charset=utf-8"

                return {
                    "status": "ok",
                    "filename": filename,
                    "mime": mime,
                    "content": content,
                    "course_count": len(courses),
                }

            resp_exp = await asyncio.to_thread(_export_sync)
            return json_response(resp_exp)
        except Exception as e:
            return error_response(f"导出失败：{e}", status=400)

    async def api_course_save(self):
        try:
            body = await self._parse_request_json()
            course_payload = dict(body.get("course") if isinstance(body.get("course"), dict) else body)
            if not str(course_payload.get("name", "")).strip():
                return error_response("课程名称不能为空", status=400)

            def _course_save_sync():
                rt = self.storage.get_runtime_settings(self.plugin_config)
                def_adv = int(rt.get("default_course_advance_min", 30))
                if "custom_advance" not in course_payload:
                    cid = str(course_payload.get("id", "")).strip()
                    existing = next((c for c in self.storage.load_courses() if cid and c.id == cid), None)
                    if existing is not None:
                        cur_eff = self.storage.effective_course_advance(existing, def_adv)
                        if "advance_min" in course_payload and course_payload["advance_min"] is not None:
                            course_payload["custom_advance"] = (
                                True if int(course_payload["advance_min"]) != cur_eff else bool(existing.custom_advance)
                            )
                    elif "advance_min" in course_payload and course_payload["advance_min"] is not None:
                        course_payload["custom_advance"] = int(course_payload["advance_min"]) != def_adv

                saved_course = self.storage.upsert_course(course_payload)
                return {
                    "status": "ok",
                    "message": f"课程《{saved_course.name}》已保存",
                    "course": self.storage.serialize_course_view(saved_course, def_adv),
                    "courses": self._serialize_courses(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_course_save_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_course_delete(self):
        try:
            body = await self._parse_request_json()
            clear_all = bool(body.get("clear_all", False))
            course_id = str(body.get("id", "")).strip()
            course_ids = body.get("ids")

            def _course_del_sync():
                if clear_all or course_id == "__ALL__":
                    removed_count = self.storage.clear_all_courses()
                    return {
                        "status": "ok",
                        "deleted": True,
                        "removed_count": removed_count,
                        "message": f"已清空全部固定课程（共删除 {removed_count} 门课程）",
                        "courses": [],
                        "events": self._serialize_events(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }
                if isinstance(course_ids, list) and course_ids:
                    removed_count = self.storage.delete_courses_by_ids(course_ids)
                    return {
                        "status": "ok",
                        "deleted": removed_count > 0,
                        "removed_count": removed_count,
                        "message": f"已删除该课程的全部 {removed_count} 个时段",
                        "courses": self._serialize_courses(),
                        "events": self._serialize_events(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }
                if not course_id:
                    raise ValueError("缺少课程 id 参数")
                deleted = self.storage.delete_course(course_id)
                return {
                    "status": "ok",
                    "deleted": deleted,
                    "message": "课程已删除" if deleted else "未找到对应课程",
                    "courses": self._serialize_courses(),
                    "events": self._serialize_events(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_course_del_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_course_reschedule(self):
        try:
            body = await self._parse_request_json()
            action = str(body.get("action") or "single").strip().lower()
            view_date = str(body.get("view_date") or "").strip()

            def _run_sync():
                if action == "single":
                    sp = int(body["start_period"]) if body.get("start_period") not in (None, "", 0) else None
                    ep = int(body["end_period"]) if body.get("end_period") not in (None, "", 0) else None
                    res = self.manager.reschedule_course(
                        target=str(body.get("course_id") or body.get("target") or body.get("course_name") or "").strip(),
                        from_date=str(body.get("from_date") or "today").strip(),
                        to_date=str(body.get("to_date") or "").strip(),
                        start_period=sp,
                        end_period=ep,
                        start_time=str(body.get("start_time") or "").strip(),
                        end_time=str(body.get("end_time") or "").strip(),
                        location=str(body.get("location") or "").strip(),
                        note=str(body.get("note") or "").strip(),
                    )
                elif action == "update":
                    sp = int(body["start_period"]) if body.get("start_period") not in (None, "", 0) else None
                    ep = int(body["end_period"]) if body.get("end_period") not in (None, "", 0) else None
                    res = self.manager.update_reschedule(
                        event_id=str(body.get("event_id") or body.get("id") or body.get("group_id") or "").strip(),
                        to_date=str(body.get("to_date") or "").strip() or None,
                        start_period=sp,
                        end_period=ep,
                        start_time=str(body.get("start_time") or "").strip(),
                        end_time=str(body.get("end_time") or "").strip(),
                        location=body["location"] if "location" in body else None,
                        note=body["note"] if "note" in body else None,
                        remind=body["remind"] if "remind" in body else None,
                        advance_min=body["advance_min"] if "advance_min" in body else None,
                    )
                elif action == "day":
                    dry_run = bool(body.get("dry_run", False))
                    res = self.manager.move_day_courses(
                        from_date=str(body.get("from_date") or "").strip(),
                        to_date=str(body.get("to_date") or "").strip(),
                        mode=str(body.get("mode") or "move").strip(),
                        note=str(body.get("note") or "").strip(),
                        dry_run=dry_run,
                    )
                    if dry_run:
                        return {"status": "ok", "dry_run": True, "preview": res, "message": res.get("summary", "")}
                elif action == "undo":
                    res = self.manager.undo_reschedule(
                        target_id=str(body.get("group_id") or body.get("id") or body.get("target") or "").strip(),
                        move_to_trash=bool(body.get("move_to_trash", True)),
                    )
                else:
                    raise ValueError(f"不支持的调课操作 action='{action}'（可选：single / day / undo）")

                payload: Dict[str, Any] = {
                    "status": "ok",
                    "message": res.get("message", "操作成功"),
                    "result": res,
                    "events": self._serialize_events(),
                    "courses": self._serialize_courses(),
                    "trash": self.manager.list_trash(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }
                if view_date and view_date != "today":
                    payload["day_overview"] = self.manager.get_day_overview(date_str=view_date)
                return payload

            resp_data = await asyncio.to_thread(_run_sync)
            return json_response(resp_data)
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_events_list(self):
        try:
            payload = await asyncio.to_thread(
                lambda: {
                    "status": "ok",
                    "events": self._serialize_events(),
                    "advance_sync": self._build_advance_sync_stats(),
                }
            )
            return json_response(payload)
        except Exception as e:
            return error_response(str(e), status=500)

    async def api_events_save(self):
        try:
            body = await self._parse_request_json()
            action = str(body.get("action", "save")).strip().lower()
            event_payload = dict(body.get("event") if isinstance(body.get("event"), dict) else body)

            def _events_save_sync():
                if action == "archive_completed":
                    cnt = self.manager.archive_completed_schedules_to_trash()
                    return {
                        "status": "ok",
                        "archived_count": cnt,
                        "message": f"已将 {cnt} 条已完成日程或历史停课记录移入回收站"
                        if cnt > 0
                        else "当前没有需要清理的已完成日程或过期停课记录",
                        "events": self._serialize_events(),
                        "trash": self.manager.list_trash(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }
                if action == "delete":
                    event_id = str(event_payload.get("id") or body.get("id") or "").strip()
                    if not event_id:
                        raise ValueError("删除日程缺少 id 参数")
                    removed = self.manager.delete_schedule(target=event_id, move_to_trash=True)
                    deleted = bool(removed)
                    return {
                        "status": "ok",
                        "deleted": deleted,
                        "message": "日程记录已移入回收站" if deleted else "未找到该日程记录",
                        "events": self._serialize_events(),
                        "trash": self.manager.list_trash(),
                        "today_overview": self.manager.get_today_overview(),
                        "advance_sync": self._build_advance_sync_stats(),
                    }
                if not str(event_payload.get("date", "")).strip():
                    raise ValueError("日程日期不能为空")
                if not str(event_payload.get("title", "")).strip():
                    raise ValueError("日程标题或课程名不能为空")
                rt = self.storage.get_runtime_settings(self.plugin_config)
                def_adv = int(rt.get("default_schedule_advance_min", 30))
                eid = str(event_payload.get("id", "")).strip()
                existing = next((e for e in self.storage.load_events() if eid and e.id == eid), None)
                old_date = existing.date if existing is not None else ""
                if "custom_advance" not in event_payload:
                    if existing is not None:
                        cur_eff = self.storage.effective_event_advance(existing, def_adv)
                        if "advance_min" in event_payload and event_payload["advance_min"] is not None:
                            event_payload["custom_advance"] = (
                                True if int(event_payload["advance_min"]) != cur_eff else bool(existing.custom_advance)
                            )
                    elif "advance_min" in event_payload and event_payload["advance_min"] is not None:
                        event_payload["custom_advance"] = int(event_payload["advance_min"]) != def_adv

                if existing is not None and "done" not in event_payload:
                    merged_payload = {**existing.to_dict(), **event_payload}
                    candidate_evt = ScheduleEvent.from_dict(merged_payload)
                    if candidate_evt.type == "custom_event" and not self.manager._is_schedule_ended(candidate_evt):
                        event_payload["done"] = False
                        event_payload["reopened"] = False
                    else:
                        event_payload["done"] = existing.done
                        event_payload["reopened"] = existing.reopened

                saved_evt = self.storage.upsert_event(event_payload)
                if existing is not None:
                    if old_date and old_date != saved_evt.date:
                        self.storage.clear_day_course_override(old_date, saved_evt.id)
                    if saved_evt.date:
                        self.storage.clear_day_item_override_fields(
                            date_str=saved_evt.date,
                            item_id=saved_evt.id,
                            clear_remind=("remind" in event_payload),
                            clear_advance=("advance_min" in event_payload or "custom_advance" in event_payload),
                            clear_time=("start_time" in event_payload),
                        )
                return {
                    "status": "ok",
                    "message": "日程记录已保存",
                    "event": self.storage.serialize_event_view(saved_evt, def_adv),
                    "events": self._serialize_events(),
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                }

            return json_response(await asyncio.to_thread(_events_save_sync))
        except Exception as e:
            return error_response(str(e), status=400)

    async def api_trash_manage(self):
        try:
            if getattr(request, "method", "POST") == "GET":
                payload = await asyncio.to_thread(
                    lambda: {
                        "status": "ok",
                        "trash": self.manager.list_trash(),
                        "trash_retention_days": self.storage.get_runtime_settings(self.plugin_config).get("trash_retention_days", 7),
                    }
                )
                return json_response(payload)

            body = await self._parse_request_json()
            action = str(body.get("action", "list")).strip().lower()
            trash_id = str(body.get("trash_id") or body.get("id") or "").strip()

            def _trash_sync():
                msg = "操作成功"
                extra: Dict[str, Any] = {}
                if action == "restore":
                    if not trash_id:
                        raise ValueError("恢复失败：缺少 trash_id")
                    entry = self.manager.restore_trash_item(trash_id)
                    msg = f"已从回收站恢复《{entry.get('title', '')}》"
                elif action == "delete":
                    if not trash_id:
                        raise ValueError("彻底删除失败：缺少 trash_id")
                    deleted = self.storage.delete_trash_item(trash_id)
                    msg = "已彻底删除该记录" if deleted else "回收站中未找到该记录"
                elif action == "empty":
                    removed_count = self.storage.empty_trash()
                    extra["removed_count"] = removed_count
                    msg = f"已清空回收站（共彻底移除 {removed_count} 条记录）"
                elif action == "archive_completed_schedules":
                    archived_count = self.manager.archive_completed_schedules_to_trash()
                    extra["archived_count"] = archived_count
                    msg = (
                        f"已将 {archived_count} 条已完成日程/历史停课移入回收站"
                        if archived_count > 0
                        else "暂无可移入回收站的已完成日程或过期停课"
                    )
                elif action == "set_retention":
                    days = int(body.get("days", 7) if body.get("days") is not None else 7)
                    saved = self.storage.update_runtime_settings({"trash_retention_days": days})
                    extra["settings"] = self._build_settings_snapshot()
                    msg = f"回收站自动清除周期已设为 {saved.get('trash_retention_days', 7)} 天"
                elif action != "list":
                    raise ValueError(f"不支持的回收站操作: {action}")

                rt = self.storage.get_runtime_settings(self.plugin_config)
                return {
                    "status": "ok",
                    "message": msg,
                    "trash": self.manager.list_trash(),
                    "trash_retention_days": rt.get("trash_retention_days", 7),
                    "events": self._serialize_events(),
                    "daily_tasks": self.manager.list_daily_tasks(include_disabled=True),
                    "memos": [m.to_dict() for m in self.storage.load_memos()],
                    "today_overview": self.manager.get_today_overview(),
                    "advance_sync": self._build_advance_sync_stats(),
                    **extra,
                }

            return json_response(await asyncio.to_thread(_trash_sync))
        except Exception as e:
            return error_response(str(e), status=400)
