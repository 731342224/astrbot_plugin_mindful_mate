"""AstrBot 薄胶水入口：负责生命周期调度、私聊追踪锁定、极简双多态 @llm_tool、全模型安全的无感看板与统一侧边栏 API。"""

import asyncio
from datetime import datetime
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
    is_agent_status_boilerplate,
)
from .schedule_manager import ScheduleManager
from .storage import ScheduleEvent, ScheduleStorage, _coerce_bool, mask_secret

PLUGIN_NAME = "astrbot_plugin_mindful_mate"
BANNER_PREFIX = "[实时状态看板 |"


@register(
    PLUGIN_NAME,
    "夜玄",
    "心跳日程伴侣：四模块解耦智能课表、日程、周期任务与原生决策模型主动陪伴管家",
    "2.18.1",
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
            f"[{PLUGIN_NAME}] v2.18.1 已初始化 | 数据目录: {self.storage.data_dir} | "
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

    def _get_health_status(self) -> Dict[str, Any]:
        engine = self.proactive_engine or self._build_proactive_engine()
        return engine.get_health_status()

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
    # 3. 极简双多态 @llm_tool（面向 DeepSeek-V4.1-Flash-1214 优化）
    # =========================================================================

    async def _run_llm_read(self, tool_label: str, fn: Any, *args: Any, **kwargs: Any) -> str:
        """非阻塞只读执行，不阻塞事件循环。"""
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except ValueError as e:
            return f"参数错误: {e}"
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] {tool_label} 查询异常: {e}")
            return f"操作失败: {e}"

    async def _run_llm_write(self, tool_label: str, fn: Any, *args: Any, **kwargs: Any) -> str:
        """加 asyncio.Lock + storage._lock 串行保护的异步写入执行，防止同轮并发调用竞态丢失数据。"""
        def _locked_call() -> str:
            with self.storage._lock:
                return fn(*args, **kwargs)

        try:
            async with self.storage.async_lock():
                return await asyncio.to_thread(_locked_call)
        except ValueError as e:
            return f"参数错误: {e}"
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] {tool_label} 执行异常: {e}")
            return f"操作失败: {e}"

    @llm_tool(name="mindful_planner")
    async def mindful_planner(
        self,
        event: AstrMessageEvent,
        action: str = "query",
        target: str = "",
        when: str = "",
        note: str = "",
    ) -> str:
        """查个人课表日程，管理单次日程DDL、备忘与周期打卡（非日记/长期记忆）。

        Args:
            action(string): query|add_event|edit_event|add_memo|add_task|done|del|pin
            target(string): 标题/内容(query填today/tomorrow/this_week/next_week/daily/memos/日期)
            when(string): 日期或时间(如tomorrow 14:00,08:30)
            note(string): 地点/备注/重要/提前N天/置顶/周1,3,5/每N天/关闹钟
        """
        raw_act = str(action or "query").strip().lower()
        is_query = raw_act in (
            "",
            "query",
            "get",
            "list",
            "search",
            "today",
            "tomorrow",
            "day_after_tomorrow",
            "yesterday",
            "this_week",
            "next_week",
            "daily",
            "memos",
            "memo",
            "week",
        )
        if is_query:
            return await self._run_llm_read(
                "mindful_planner",
                self.manager.handle_llm_planner,
                action=action,
                target=target,
                when=when,
                note=note,
            )
        return await self._run_llm_write(
            "mindful_planner",
            self.manager.handle_llm_planner,
            action=action,
            target=target,
            when=when,
            note=note,
        )

    @llm_tool(name="mindful_course")
    async def mindful_course(
        self,
        event: AstrMessageEvent,
        action: str = "cancel",
        course: str = "",
        date: str = "today",
        to_date: str = "",
        detail: str = "",
    ) -> str:
        """既有课表临时变动：请假/放假/恢复/提前下课/调课/仅今日改教室备注。

        Args:
            action(string): cancel|restore|end_early|undo_early|move|move_day|undo_move|temp_edit|remind
            course(string): 课名/组ID(全天放假或整天调课留空)
            date(string): 当天/原日期(默认today)
            to_date(string): 目标日/放假结束日
            detail(string): 请假/教室/HH:MM/swap/备注/开或关
        """
        return await self._run_llm_write(
            "mindful_course",
            self.manager.handle_llm_course,
            action=action,
            course=course,
            date=date,
            to_date=to_date,
            detail=detail,
        )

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

    @staticmethod
    def _has_non_empty_func_tool(func_tool: Any) -> bool:
        if func_tool is None:
            return False
        if isinstance(func_tool, (list, tuple, set, dict)):
            return len(func_tool) > 0
        empty_fn = getattr(func_tool, "empty", None)
        if callable(empty_fn):
            try:
                return not bool(empty_fn())
            except Exception:
                pass
        for attr in ("tools", "func_list", "_tools", "functions"):
            if hasattr(func_tool, attr):
                val = getattr(func_tool, attr, None)
                if isinstance(val, (list, tuple, set, dict)):
                    return len(val) > 0
        desc_fn = getattr(func_tool, "get_func_desc_openai_style", None)
        if callable(desc_fn):
            try:
                return bool(desc_fn())
            except Exception:
                pass
        if hasattr(func_tool, "__len__"):
            try:
                return len(func_tool) > 0
            except Exception:
                pass
        return False

    @classmethod
    def _has_non_empty_contexts(cls, contexts: Any) -> bool:
        if not isinstance(contexts, (list, tuple)) or not contexts:
            return False
        return any(bool(cls._extract_msg_text(m).strip()) for m in contexts)

    @staticmethod
    def _has_populated_event_result(event: Any) -> bool:
        if event is None:
            return False
        try:
            res = event.get_result() if callable(getattr(event, "get_result", None)) else getattr(event, "_result", None)
            if res is None:
                return False
            chain = getattr(res, "chain", None)
            if isinstance(chain, list) and len(chain) > 0:
                return True
            if callable(getattr(res, "get_plain_text", None)):
                if str(res.get_plain_text() or "").strip():
                    return True
            if str(getattr(res, "text", "") or "").strip():
                return True
        except Exception:
            return False
        return False

    @classmethod
    def _inspect_llm_request_shape(cls, event: Any, req: Any) -> Dict[str, Any]:
        """提取用于判定辅助调用的请求结构特征，返回判定结果与关键字段。"""
        has_result = cls._has_populated_event_result(event)
        req_prompt = str(getattr(req, "prompt", "") or "")
        req_prompt_stripped = req_prompt.lstrip()
        is_proactive_prompt = req_prompt_stripped.startswith((PROACTIVE_WAKEUP_MARKER, BANNER_PREFIX))
        has_sys = bool(str(getattr(req, "system_prompt", "") or "").strip())
        has_ctx = cls._has_non_empty_contexts(getattr(req, "contexts", None))
        func_tool = getattr(req, "func_tool", None)
        has_tools = cls._has_non_empty_func_tool(func_tool)

        if has_result:
            is_aux = True
        elif is_proactive_prompt:
            is_aux = False
        else:
            is_aux = (not has_sys) and (not has_ctx) and (not has_tools)

        return {
            "is_auxiliary": is_aux,
            "has_result": has_result,
            "is_proactive_prompt": is_proactive_prompt,
            "has_sys": has_sys,
            "has_ctx": has_ctx,
            "has_tools": has_tools,
            "func_tool_cls": type(func_tool).__name__ if func_tool is not None else "None",
            "prompt_len": len(req_prompt),
            "prompt_head": req_prompt_stripped[:24].replace("\n", " "),
        }

    @classmethod
    def _is_auxiliary_llm_request(cls, event: Any, req: Any) -> bool:
        """
        识别并跳过插件内部的无状态副模型调用或回复后处理/装饰阶段的二次 LLM 调用
        （如表情包提取关键词、摘要压缩），同时严格放行主动唤醒主请求与工具循环。
        """
        return bool(cls._inspect_llm_request_shape(event, req)["is_auxiliary"])

    @classmethod
    def _contexts_show_send_tool_in_current_turn(cls, contexts: Any) -> bool:
        """仅扫描当前轮次（最后一条 user 消息之后）是否已通过 send_message_to_user 发出正文。"""
        if not isinstance(contexts, (list, tuple)) or not contexts:
            return False
        for msg in reversed(contexts):
            role = (msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "")) or ""
            role = str(role).strip().lower()
            if role == "user":
                break
            if role == "assistant":
                tcs = msg.get("tool_calls") if isinstance(msg, dict) else getattr(msg, "tool_calls", None)
                if isinstance(tcs, (list, tuple)):
                    for tc in tcs:
                        if isinstance(tc, dict):
                            fn = tc.get("function")
                            name = tc.get("name") or (fn.get("name") if isinstance(fn, dict) else "")
                        else:
                            fn = getattr(tc, "function", None)
                            name = getattr(tc, "name", "") or (getattr(fn, "name", "") if fn is not None else "")
                        if str(name or "").strip() in PROACTIVE_BLOCKED_TOOL_NAMES:
                            return True
            elif role == "tool":
                t_name = (msg.get("name") if isinstance(msg, dict) else getattr(msg, "name", "")) or ""
                if str(t_name).strip() in PROACTIVE_BLOCKED_TOOL_NAMES:
                    return True
                if "message sent to session" in cls._extract_msg_text(msg).lower():
                    return True
        return False

    @filter.on_llm_request()
    async def inject_context_banner(self, event: AstrMessageEvent, req: ProviderRequest):
        """
        仅作为临时片段附着在当前用户消息上（extra_user_content_parts + mark_as_temp），
        绝不改写 system_prompt 与 tools 前缀，且避免在历史中间插入 role=system 引发 Claude/Gemini 400。
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if umo and ProactiveEngine.is_agent_turn_active(umo):
            if self._contexts_show_send_tool_in_current_turn(getattr(req, "contexts", None)):
                ProactiveEngine.mark_agent_turn_sent_via_tool(umo)
                if callable(getattr(event, "set_extra", None)):
                    try:
                        event.set_extra("mindful_sent_via_tool", True)
                    except Exception:
                        pass
        shape = self._inspect_llm_request_shape(event, req)
        if shape["is_auxiliary"]:
            logger.debug(
                f"[{PLUGIN_NAME}] 跳过辅助/后处理 LLM 请求看板注入 | "
                f"has_result={shape['has_result']} sys={shape['has_sys']} ctx={shape['has_ctx']} "
                f"tools={shape['has_tools']}({shape['func_tool_cls']})"
            )
            return
        if not (shape["has_sys"] and shape["has_ctx"] and shape["has_tools"]):
            logger.info(
                f"[{PLUGIN_NAME}] 边界放行诊断 | sys={shape['has_sys']} ctx={shape['has_ctx']} "
                f"tools={shape['has_tools']}({shape['func_tool_cls']}) "
                f"proactive={shape['is_proactive_prompt']} prompt_len={shape['prompt_len']} "
                f"head={shape['prompt_head']!r}"
            )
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

    @staticmethod
    def _is_system_or_proactive_event(event: Any, umo: str = "") -> bool:
        if ProactiveEngine.is_agent_turn_active(umo):
            return True
        if event is None:
            return False
        sender_name = ""
        if hasattr(event, "get_sender_name") and callable(event.get_sender_name):
            try:
                sender_name = str(event.get_sender_name() or "").strip()
            except Exception:
                sender_name = ""
        if not sender_name:
            sender_name = str(getattr(event, "sender", "") or "").strip()
        if sender_name.lower() == "system":
            return True
        msg_str = str(getattr(event, "message_str", "") or "")
        if not msg_str and hasattr(event, "get_message_str") and callable(event.get_message_str):
            try:
                msg_str = str(event.get_message_str() or "")
            except Exception:
                msg_str = ""
        msg_l = msg_str.lstrip()
        return (
            PROACTIVE_WAKEUP_MARKER in msg_l
            or msg_l.lower().startswith("output your last task result")
            or msg_l.startswith(("[CronJob]", "【后台"))
        )

    @staticmethod
    def _extract_plain_only_chain_text(chain: Any) -> Optional[str]:
        if not isinstance(chain, list) or not chain:
            return None
        parts: List[str] = []
        for seg in chain:
            if isinstance(seg, str):
                parts.append(seg)
                continue
            cls_name = type(seg).__name__.lower()
            seg_type = str(getattr(seg, "type", "") or "").lower()
            if cls_name in ("plain", "text", "textpart") or seg_type in ("plain", "text"):
                txt = getattr(seg, "text", None)
                parts.append(str(txt if txt is not None else ""))
            else:
                return None
        joined = "".join(parts).strip()
        return joined or None

    @filter.on_decorating_result()
    async def suppress_task_status_tail(self, event: AstrMessageEvent):
        """静默拦截 Agent 在工具发完消息后残留的纯状态收尾词（如 Task complete / Done.）。"""
        try:
            res = event.get_result() if callable(getattr(event, "get_result", None)) else getattr(event, "_result", None)
            if res is None:
                return
            chain = getattr(res, "chain", None)
            plain_text = self._extract_plain_only_chain_text(chain)
            if not plain_text:
                return
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            is_sys = self._is_system_or_proactive_event(event, umo=umo)
            sent_via_tool = ProactiveEngine.has_agent_turn_sent_via_tool(umo)
            if not sent_via_tool and callable(getattr(event, "get_extra", None)):
                try:
                    sent_via_tool = bool(event.get_extra("mindful_sent_via_tool"))
                except Exception:
                    sent_via_tool = False
            if sent_via_tool and is_sys:
                chain.clear()
                logger.info(
                    f"[{PLUGIN_NAME}] 本轮主动唤醒已通过 send_message_to_user 发送正文，"
                    f"已静默拦截收尾文本: {plain_text[:40]!r}"
                )
                return
            if is_agent_status_boilerplate(plain_text, is_system_turn=is_sys):
                chain.clear()
                logger.info(f"[{PLUGIN_NAME}] 已静默拦截无意义任务收尾语: {plain_text!r}")
        except Exception as e:
            logger.debug(f"[{PLUGIN_NAME}] 收尾状态词过滤跳过: {e}")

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
                    "health_status": self._get_health_status(),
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
                early_end = bool(body.get("early_end", False))
                clear_early_end = bool(body.get("clear_early_end", False))
                ended_at = str(body.get("ended_at") or "").strip()

                def _day_course_sync():
                    resolved_d = self.manager.resolve_date_str(date_q).strftime("%Y-%m-%d")
                    if early_end:
                        res = self.manager.end_course_early(
                            course_id=target,
                            date_str=resolved_d,
                            ended_at=ended_at,
                        )
                        return {
                            "status": "ok",
                            "scope": "day",
                            "date": resolved_d,
                            "early_ended": True,
                            "ended_at": res["ended_at"],
                            "message": res["message"],
                            "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                            "today_overview": self.manager.get_today_overview(),
                            "advance_sync": self._build_advance_sync_stats(),
                        }
                    if clear_early_end:
                        res = self.manager.undo_end_course_early(
                            course_id=target,
                            date_str=resolved_d,
                        )
                        return {
                            "status": "ok",
                            "scope": "day",
                            "date": resolved_d,
                            "early_ended": False,
                            "message": res["message"],
                            "day_overview": self.manager.get_day_overview(date_str=resolved_d),
                            "today_overview": self.manager.get_today_overview(),
                            "advance_sync": self._build_advance_sync_stats(),
                        }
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
                    if "location" in body or "note" in body:
                        ov = self.manager.set_day_course_meta(
                            date_str=resolved_d,
                            course_id=target,
                            location=body.get("location") if "location" in body else None,
                            note=body.get("note") if "note" in body else None,
                        )
                        return {
                            "status": "ok",
                            "scope": "day",
                            "date": resolved_d,
                            "override": ov,
                            "message": f"已仅更新 {resolved_d} 当天这节课的教室/备注（不改动固定课表）",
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
                        "memos": [
                            m.to_dict()
                            for m in sorted(
                                self.storage.load_memos(),
                                key=lambda m: (1 if m.done else 0, 0 if m.pinned else 1),
                            )
                        ],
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
                elif action == "pin":
                    memo = self.manager.toggle_memo_pin(
                        target=str(body.get("id") or body.get("content") or ""),
                        pinned=body.get("pinned") if "pinned" in body else None,
                    )
                    msg = "已置顶备忘" if memo.pinned else "已取消置顶"
                elif action == "delete":
                    removed = self.manager.delete_memo(str(body.get("id") or body.get("content") or ""))
                    memo = removed[0] if removed else None
                    msg = "备忘已移入回收站"
                else:
                    raise ValueError(f"不支持的备忘操作: {action}")
                sorted_memos = sorted(
                    self.storage.load_memos(),
                    key=lambda m: (1 if m.done else 0, 0 if m.pinned else 1),
                )
                return {
                    "status": "ok",
                    "message": msg,
                    "memo": memo.to_dict() if memo else None,
                    "memos": [m.to_dict() for m in sorted_memos],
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
                        "health_status": self._get_health_status(),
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
            elif action == "refresh_health_status":
                msg = "已刷新健康快照联动状态"
            elif action == "reset_health_fingerprints":
                removed_cnt = await asyncio.to_thread(self.storage.reset_consumed_health_events)
                msg = f"已重置 {removed_cnt} 条已消费健康事件指纹"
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
                    "health_integration_enabled",
                    "health_snapshot_path",
                    "health_snapshot_ttl_min",
                    "health_rest_dnd_enabled",
                    "health_consumed_retention_days",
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
                    "health_status": self._get_health_status(),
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
                elif action == "cancel_single":
                    ok, msg = self.manager.cancel_course(
                        title=str(body.get("course_name") or body.get("title") or body.get("target") or "").strip(),
                        course_id=str(body.get("course_id") or "").strip(),
                        date_str=str(body.get("date") or body.get("from_date") or "today").strip(),
                        note=str(body.get("note") or "请假").strip(),
                    )
                    res = {"ok": ok, "message": msg}
                elif action == "cancel_day":
                    dry_run = bool(body.get("dry_run", False))
                    res = self.manager.cancel_day_courses(
                        from_date=str(body.get("from_date") or body.get("date") or "today").strip(),
                        to_date=str(body.get("to_date") or "").strip(),
                        note=str(body.get("note") or "放假停课").strip(),
                        dry_run=dry_run,
                    )
                    if dry_run:
                        return {"status": "ok", "dry_run": True, "preview": res, "message": res.get("summary", "")}
                elif action == "restore_cancel":
                    res = self.manager.restore_cancelled_course(
                        event_id=str(body.get("event_id") or body.get("id") or "").strip(),
                    )
                else:
                    raise ValueError(f"不支持的调课操作 action='{action}'（可选：single / day / undo / cancel_single / cancel_day / restore_cancel）")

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
                        event_payload["completed_at"] = ""
                    else:
                        event_payload["done"] = existing.done
                        event_payload["reopened"] = existing.reopened
                        event_payload["completed_at"] = existing.completed_at
                elif "done" in event_payload:
                    done_flag = _coerce_bool(event_payload["done"], False)
                    if done_flag and not event_payload.get("completed_at"):
                        event_payload["completed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    elif not done_flag:
                        event_payload["completed_at"] = ""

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
