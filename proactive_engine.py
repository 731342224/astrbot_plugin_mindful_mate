"""主动提醒与原生判断模型 (Jev / Kev-4B System One) 引擎：支持自动读取已配置判断模型、/v1/systemone 协议、每日任务必达闹钟与完整人设唤醒。"""

import asyncio
import inspect
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp

from astrbot.api import logger
from astrbot.api.event import MessageChain

try:
    from astrbot.api.agents import PlainInput
except ImportError:
    PlainInput = None

from .health_snapshot import HealthSnapshotLoader
from .schedule_manager import ScheduleManager
from .storage import ScheduleStorage, mask_secret


SYSTEMONE_PROTO_KEYWORDS = ("system-one", "systemone", "typesafe", "jev", "kev", "decision", "judge", "subconscious", "moark")
DECISION_MODEL_KEYWORDS = (
    "system-one",
    "systemone",
    "typesafe",
    "jev",
    "kev",
    "judge",
    "decision",
    "subconscious",
)

TOPIC_HINT_MAP = {
    "just_finished": "刚结束一门课程或日程，顺势自然地关心对方刚才的体验或累不累",
    "upcoming_care": "接下来有即将开始的日程或带有情绪备注的安排，提前温柔关照一下",
    "daily_task_nudge": "当前已有全天弹性任务或已过点的每日任务还未打卡，用轻松不催促的口吻顺便关心一下（严禁提前提及还没到点的定时任务）",
    "memo_followup": "记着对方未完成的随手备忘，自然地顺口关心或提醒一下",
    "unfinished_thread": "上次对话还留着未完的话题、计划或情绪尾巴，自然轻声承接一下",
    "casual_checkin": "距离上次互动有一段时间了，结合今天整体节奏自然地打个招呼",
    "health_care": "对方近期有值得留意的健康状态变化（如刚运动完、昨晚没睡好、压力偏高或久坐），结合眼下空闲时段用自然日常口吻顺口温柔关心一下",
}

DND_REASON_MAP = {
    "dnd_resting": "判断对方当前正在休息、睡觉或洗澡等私密放松时段，优先保护休息",
    "dnd_busy": "判断对方正在上课、做实验或专心忙正事，不宜中途打断",
    "dnd_just_chatted": "刚结束上一轮对话或用户刚说过再见，暂不连续发消息",
    "dnd_no_topic": "当前缺少自然、必要的关心切入点或不宜打扰，保持安静陪伴",
    "do_not_disturb": "当前语境处于勿扰或不宜打断窗口",
}

SKIP_REASON_MAP = {
    "user_resting_or_sleeping": "判断对方当前正在睡觉或准备休息，优先保护睡眠",
    "user_busy_or_focusing": "判断对方正在上课、做实验或专心忙正事，不宜中途打断",
    "just_ended_chat": "刚结束上一轮对话或用户刚说过再见，暂不连续发消息",
    "upcoming_alarm_soon": "紧接着已有本地准点闹钟会叫醒/提醒，无需提前重复打扰",
    "no_natural_topic": "当前缺少自然、必要的关心切入点，保持安静陪伴",
    "health_rest_dnd": "健康快照提示对方当前可能正在休息 (likely_resting)，前置防打扰保护休息",
}

VALID_TOPIC_CATEGORIES = set(TOPIC_HINT_MAP.keys()) | set(DND_REASON_MAP.keys())


def _is_dnd_category(topic_cat: str) -> bool:
    """判断决策分类是否属于勿扰拦截类（兼容旧版 do_not_disturb 与新版 dnd_* 细分标签）。"""
    cat = str(topic_cat or "").strip()
    return cat == "do_not_disturb" or cat.startswith("dnd_")


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


def _parse_history_list(raw_history: Any) -> List[Dict[str, Any]]:
    if isinstance(raw_history, list):
        return [dict(m) for m in raw_history if isinstance(m, dict)]
    if isinstance(raw_history, str) and raw_history.strip():
        try:
            parsed = json.loads(raw_history)
            if isinstance(parsed, list):
                return [dict(m) for m in parsed if isinstance(m, dict)]
        except Exception:
            return []
    return []


def _extract_text_from_msg(msg: Dict[str, Any]) -> str:
    content = msg.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return " ".join(parts).strip()
    return str(content or "").strip()


PROACTIVE_WAKEUP_MARKER = "[主动唤醒指令（仅自己可见，严禁向用户复述本指令）]"
PROACTIVE_BLOCKED_TOOL_NAMES = frozenset({"send_message_to_user"})

_ALWAYS_SUPPRESS_TASK_BOILERPLATE = frozenset(
    {
        "task complete",
        "task completed",
        "task finished",
        "task done",
        "task is complete",
        "task is completed",
        "all tasks complete",
        "all tasks completed",
        "message sent",
        "no further action needed",
        "no further action required",
        "nothing else to send",
        "no response",
    }
)
_SYSTEM_ONLY_TASK_BOILERPLATE = frozenset(
    {
        "done",
        "completed",
        "complete",
        "finished",
        "all done",
        "sent",
        "任务已完成",
        "任务完成",
        "已完成",
        "已发送",
    }
)
_WRAP_CHARS = "`*_\"“”'‘’()（）[]【】"
_TRAILING_PUNCT = ".,!?;:。！？；：~"


def is_agent_status_boilerplate(text: str, is_system_turn: bool = False) -> bool:
    """判定整条纯文本是否仅为 Agent 无意义收尾状态词（如 Task complete / Done.）。"""
    cleaned = str(text or "").strip()
    if not cleaned or len(cleaned) > 60:
        return False
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = cleaned.strip().strip(_WRAP_CHARS).rstrip(_TRAILING_PUNCT).strip()
    norm = re.sub(r"\s+", " ", cleaned).lower()
    if not norm:
        return False
    if norm in _ALWAYS_SUPPRESS_TASK_BOILERPLATE:
        return True
    if is_system_turn and norm in _SYSTEM_ONLY_TASK_BOILERPLATE:
        return True
    return False

_SYNTHETIC_PROACTIVE_USER_RE = re.compile(
    r"^\s*(?:[（(]系统定时关注[：:][^）)]+[）)]\s*$|(?:\[实时状态看板[^\]]*\]\s*)?\[主动唤醒指令)",
    flags=re.DOTALL,
)
_CRONJOB_USER_RE = re.compile(r"^\s*Output\s+your\s+last\s+task\s+result\s+below\.?\s*$", flags=re.IGNORECASE)
_CRONJOB_ASSISTANT_RE = re.compile(r"^\s*\[CronJob\]", flags=re.IGNORECASE)
_BACKGROUND_TASK_USER_RE = re.compile(
    r"^\s*(?:【(?:后台|定时|系统任务|自动整理|定期)[^】]{0,24}】|\[(?:后台|定时|系统任务|CronJob)[^\]]{0,24}\])",
    flags=re.IGNORECASE,
)
_SYSTEM_REMINDER_RE = re.compile(r"<system_reminder>([\s\S]*?)</system_reminder>", flags=re.IGNORECASE)
_REMINDER_DT_TIME_RE = re.compile(
    r"(?:Current\s+datetime\s*:\s*[^<\r\n]*?|(?:\d{4}-\d{2}-\d{2}\s+))(\d{1,2}:\d{2})\b",
    flags=re.IGNORECASE,
)


def _format_prob_for_threshold(prob: float, threshold: float) -> str:
    """平时保留 2 位小数；若与阈值处于临界（如 0.6487 < 0.65），展示最多 4 位小数避免出现 0.65 < 0.65。"""
    p2 = f"{prob:.2f}"
    t2 = f"{threshold:.2f}"
    if p2 == t2 and abs(prob - threshold) > 1e-9:
        return f"{prob:.4f}".rstrip("0").rstrip(".")
    return p2


def _sanitize_proactive_reply(text: str) -> str:
    """清理大模型输出或历史上下文中的其他插件控制标记（如 &&reply&&）及推理标签。"""
    cleaned = str(text or "")
    cleaned = re.sub(r"<(?:think|thought)>[\s\S]*?</(?:think|thought)>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"&&[^&\r\n]{1,40}&&", "", cleaned)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _clean_dialogue_turn_text(raw_text: str) -> Tuple[str, str]:
    """清洗单轮历史文本中的 <system_reminder>、&&...&& 与推理标签，并提取轻量化 [HH:MM] 时间戳。"""
    text = str(raw_text or "")
    hhmm = ""
    for rem_match in _SYSTEM_REMINDER_RE.finditer(text):
        time_match = _REMINDER_DT_TIME_RE.search(rem_match.group(1) or "")
        if time_match:
            parts = time_match.group(1).split(":", 1)
            if len(parts) == 2:
                hhmm = f"{int(parts[0]):02d}:{parts[1]}"
                break
    cleaned = _SYSTEM_REMINDER_RE.sub("", text)
    cleaned = _sanitize_proactive_reply(cleaned)
    cleaned = re.sub(r"\s*\n+\s*", " ", cleaned).strip()
    return cleaned, hhmm


def _extract_persona_fields(persona_obj: Any) -> Tuple[str, List[Dict[str, Any]]]:
    if not persona_obj:
        return "", []
    if isinstance(persona_obj, dict):
        prompt = str(persona_obj.get("prompt") or persona_obj.get("system_prompt") or "").strip()
        begins = persona_obj.get("_begin_dialogs_processed") or persona_obj.get("begin_dialogs") or []
        return prompt, begins if isinstance(begins, list) else []
    prompt = str(getattr(persona_obj, "prompt", "") or getattr(persona_obj, "system_prompt", "") or "").strip()
    begins = getattr(persona_obj, "_begin_dialogs_processed", None) or getattr(persona_obj, "begin_dialogs", None) or []
    return prompt, begins if isinstance(begins, list) else []


def _format_duration_cn(minutes: Optional[int]) -> str:
    """将分钟数格式化为带时间流逝感的中文表述（如 '18 分钟'、'1 小时 18 分钟'）。"""
    if minutes is None:
        return "未知"
    m = max(0, int(minutes))
    if m == 0:
        return "不到 1 分钟"
    if m < 60:
        return f"{m} 分钟"
    hours, rem = divmod(m, 60)
    return f"{hours} 小时 {rem} 分钟" if rem else f"{hours} 小时"


def _parse_jev_json(
    raw_text: str,
    threshold: float = 0.65,
    finish_reason: str = "",
) -> Dict[str, Any]:
    raw = str(raw_text or "").strip()
    cleaned = re.sub(r"<(?:think|thought)>[\s\S]*?</(?:think|thought)>", "", raw, flags=re.IGNORECASE).strip()
    candidate = cleaned
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", candidate, re.DOTALL | re.IGNORECASE)
    if fence:
        candidate = fence.group(1)
    else:
        brace = re.search(r"\{.*\}", candidate, re.DOTALL)
        if brace:
            candidate = brace.group(0)
    try:
        data = json.loads(candidate)
        if isinstance(data, dict):
            parsed = dict(data)
            raw_cat = str(parsed.get("topic_category") or "").strip()
            topic_cat = raw_cat if (raw_cat in VALID_TOPIC_CATEGORIES or raw_cat.startswith("dnd_")) else ""
            is_dnd = _is_dnd_category(topic_cat)

            prob: Optional[float] = None
            for score_key in ("willingness", "probability", "confidence"):
                raw_score = parsed.get(score_key)
                if raw_score is not None and not isinstance(raw_score, bool):
                    try:
                        val = float(raw_score)
                        if 1.0 < val <= 100.0:
                            val = val / 100.0
                        prob = round(min(1.0, max(0.0, val)), 4)
                        break
                    except (TypeError, ValueError):
                        pass

            raw_should: Optional[bool] = None
            if "should_send" in parsed:
                raw_should = bool(parsed.get("should_send"))
            elif "should_reach_out" in parsed:
                raw_should = bool(parsed.get("should_reach_out"))

            if prob is not None:
                if topic_cat:
                    should = (prob >= threshold) and (not is_dnd)
                else:
                    should = (prob >= threshold) and (raw_should if raw_should is not None else True)
                parsed["probability"] = prob
            else:
                should = bool(raw_should) and (not is_dnd)

            parsed["should_reach_out"] = should
            parsed["topic_category"] = topic_cat
            parsed["health_fingerprint"] = str(parsed.get("health_fingerprint") or "").strip()
            if is_dnd:
                parsed["skip_reason"] = topic_cat
                parsed["skip_reason_cn"] = DND_REASON_MAP.get(topic_cat, "")

            inner_thought = str(parsed.get("inner_thought") or "").strip()
            topic_hint = str(parsed.get("topic_hint") or "").strip()
            if not topic_hint and should and topic_cat in TOPIC_HINT_MAP:
                topic_hint = TOPIC_HINT_MAP[topic_cat]
                parsed["topic_hint"] = topic_hint

            if prob is not None:
                prob_str = _format_prob_for_threshold(prob, threshold)
                if not str(parsed.get("reason") or "").strip():
                    parsed["reason"] = f"LLM 意愿分={prob_str}(阈值{threshold:.2f})｜分类={topic_cat or '未标注'}"
                if not str(parsed.get("verdict_explain") or "").strip():
                    if should:
                        parsed["verdict_explain"] = (
                            f"语言模型意愿分 {prob_str} ≥ 阈值 {threshold:.2f}，方向「{topic_cat or 'natural'}」，放行发送。"
                        )
                    elif is_dnd:
                        detail = DND_REASON_MAP.get(topic_cat, DND_REASON_MAP["do_not_disturb"])
                        if prob >= threshold:
                            parsed["verdict_explain"] = (
                                f"虽然语言模型意愿分 {prob_str} ≥ 阈值 {threshold:.2f}，但方向判定为「请勿打扰 ({topic_cat})」（{detail}），安全一票否决优先拦截。"
                            )
                        else:
                            parsed["verdict_explain"] = (
                                f"语言模型意愿分 {prob_str} < 阈值 {threshold:.2f}，且判定「请勿打扰 ({topic_cat})」（{detail}），暂不发送。"
                            )
                    else:
                        parsed["verdict_explain"] = (
                            f"语言模型意愿分 {prob_str} < 阈值 {threshold:.2f}（意向方向：{topic_cat or '无'}），暂不发消息。"
                        )
            else:
                reason = str(parsed.get("reason") or "").strip()
                if not reason and inner_thought:
                    parsed["reason"] = inner_thought
                if not parsed.get("verdict_explain"):
                    parsed["verdict_explain"] = reason or inner_thought or (
                        f"决策放行：{topic_hint}" if should else "决策模型认为此刻保持安静更自然。"
                    )
            return parsed
    except Exception:
        pass

    is_truncated = (
        str(finish_reason or "").lower() == "length"
        or (cleaned.startswith("{") and not cleaned.rstrip().endswith("}"))
        or (not cleaned and bool(raw))
    )
    if is_truncated:
        snippet = (cleaned or raw)[:140]
        return {
            "should_reach_out": False,
            "probability": None,
            "topic_category": "",
            "topic_hint": "",
            "parse_error": True,
            "truncated": True,
            "reason": "模型输出被截断，未能生成完整决策 JSON",
            "verdict_explain": (
                f"⚠️ 模型输出被截断（finish_reason={finish_reason or 'truncated'}），未能完成决策 JSON，已按安全策略拦截。原始片段：{snippet}"
            ),
        }

    lowered = cleaned.lower()
    should = (
        '"should_send": true' in lowered
        or "'should_send': true" in lowered
        or '"should_reach_out": true' in lowered
        or "'should_reach_out': true" in lowered
    )
    if should:
        return {"should_reach_out": True, "reason": cleaned[:160], "topic_hint": ""}
    return {
        "should_reach_out": False,
        "probability": None,
        "topic_category": "",
        "topic_hint": "",
        "parse_error": True,
        "reason": cleaned[:160] or "模型未返回合法 JSON",
        "verdict_explain": f"⚠️ 模型未返回合法 JSON，已按安全策略拦截。原始片段：{(cleaned or raw)[:140]}",
    }


def _first_key(val: Any) -> str:
    if isinstance(val, list):
        for item in val:
            if str(item or "").strip():
                return str(item).strip()
        return ""
    return str(val or "").strip()


def _looks_like_systemone_proto(*parts: str) -> bool:
    joined = " ".join(str(p or "").lower() for p in parts)
    return any(kw in joined for kw in SYSTEMONE_PROTO_KEYWORDS)


def _looks_like_decision_model(*parts: str) -> bool:
    joined = " ".join(str(p or "").lower() for p in parts)
    return any(kw in joined for kw in DECISION_MODEL_KEYWORDS)


_NON_CHAT_PROVIDER_TYPE_TOKENS = (
    "embedding",
    "rerank",
    "speech_to_text",
    "text_to_speech",
    "stt",
    "tts",
    "asr",
    "whisper",
    "image_generation",
)


def _is_non_chat_provider_type(ptype: str) -> bool:
    low = str(ptype or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _NON_CHAT_PROVIDER_TYPE_TOKENS)


def _extract_provider_details(provider: Any) -> Dict[str, str]:
    if provider is None:
        return {}
    cfg = getattr(provider, "provider_config", None) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    pid = ""
    if hasattr(provider, "meta") and callable(provider.meta):
        try:
            m = provider.meta()
            pid = str(getattr(m, "id", "") or "")
        except Exception:
            pid = ""
    pid = pid or str(cfg.get("id") or getattr(provider, "id", "") or "")
    api_base = str(
        cfg.get("api_base") or cfg.get("base_url") or getattr(provider, "api_base", "") or ""
    ).strip()
    api_key = _first_key(
        cfg.get("key") if cfg.get("key") is not None else (cfg.get("api_key") or getattr(provider, "api_key", ""))
    )
    model = ""
    if hasattr(provider, "get_model") and callable(provider.get_model):
        try:
            model = str(provider.get_model() or "")
        except Exception:
            model = ""
    if not model:
        model_cfg = cfg.get("model_config") if isinstance(cfg.get("model_config"), dict) else {}
        model = str(cfg.get("model") or model_cfg.get("model") or getattr(provider, "model_name", "") or "").strip()
    ptype = str(cfg.get("provider_type") or cfg.get("type") or "").strip().lower()
    return {
        "provider_id": pid,
        "api_base": api_base,
        "api_key": api_key,
        "model": model,
        "provider_type": ptype,
    }


_PLUGIN_SECTION_KEYS = (
    "jev",
    "kev",
    "judge",
    "decision",
    "systemone",
    "system_one",
    "typesafe",
    "subconscious",
    "siliconflow",
)
_PREF_KEY_PREFIXES = ("jev_", "systemone_", "system_one_", "kev_", "judge_", "decision_", "typesafe_", "subconscious_")
_SKIP_DATA_JSON_NAMES = {
    "cmd_config.json",
    "courses.json",
    "events.json",
    "memos.json",
    "daily_tasks.json",
    "state.json",
    "profiles.json",
    "semester_config.json",
}


def _extract_prefixed_entry(raw: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """从同级前缀字段中提取 Jev/Kev/Judge 参数，如 jev_api_key / judge_base_url 等。"""
    api_key = ""
    api_base = ""
    model = ""
    for prefix in _PREF_KEY_PREFIXES:
        k_val = _first_key(raw.get(f"{prefix}api_key") or raw.get(f"{prefix}key") or raw.get(f"{prefix}token"))
        b_val = str(
            raw.get(f"{prefix}base_url")
            or raw.get(f"{prefix}api_base")
            or raw.get(f"{prefix}url")
            or raw.get(f"{prefix}endpoint")
            or ""
        ).strip()
        m_val = str(raw.get(f"{prefix}model") or raw.get(f"{prefix}model_name") or "").strip()
        if k_val and not api_key:
            api_key = k_val
        if b_val and not api_base:
            api_base = b_val
        if m_val and not model:
            model = m_val
    if api_key and (api_base or model):
        inferred_model = model or ("jaredpalmer/kev-4b" if "siliconflow" in api_base.lower() else "jev-latest")
        inferred_base = api_base or (
            "https://api.siliconflow.cn/v1" if "kev" in inferred_model.lower() else "https://api.typesafe.ai/v1"
        )
        return {"api_base": inferred_base, "api_key": api_key, "model": inferred_model}
    return None


def _extract_decision_configs_from_dict(
    node: Any, parent_key: str = "", depth: int = 0
) -> List[Dict[str, str]]:
    """深度递归（最多 4 层）提取嵌套插件配置里的 Jev / Kev-4B / 判断模型配置。"""
    results: List[Dict[str, str]] = []
    if depth > 4:
        return results

    if isinstance(node, dict):
        pref = _extract_prefixed_entry(node)
        if pref:
            results.append(pref)

        gen_key = _first_key(node.get("api_key") or node.get("key") or node.get("token"))
        gen_base = str(
            node.get("api_base") or node.get("base_url") or node.get("url") or node.get("endpoint") or ""
        ).strip()
        gen_model = str(node.get("model") or node.get("model_name") or "").strip()
        parent_l = str(parent_key or "").lower()
        in_decision_section = any(sk in parent_l for sk in _PLUGIN_SECTION_KEYS)
        if gen_key and (gen_base or gen_model):
            if in_decision_section or _looks_like_systemone_proto(gen_base, gen_model):
                inferred_model = gen_model or (
                    "jaredpalmer/kev-4b" if "siliconflow" in gen_base.lower() or "kev" in parent_l else "jev-latest"
                )
                inferred_base = gen_base or (
                    "https://api.siliconflow.cn/v1" if "kev" in inferred_model.lower() else "https://api.typesafe.ai/v1"
                )
                results.append({"api_base": inferred_base, "api_key": gen_key, "model": inferred_model})

        for k, v in node.items():
            if isinstance(v, (dict, list)):
                results.extend(_extract_decision_configs_from_dict(v, parent_key=str(k), depth=depth + 1))
    elif isinstance(node, list):
        for item in node[:30]:
            if isinstance(item, (dict, list)):
                results.extend(_extract_decision_configs_from_dict(item, parent_key=parent_key, depth=depth + 1))
    return results


def _candidate_json_files(data_dir: Path) -> List[Tuple[str, Path]]:
    """收集 data/config/*.json 与 data/plugin_data/*/*.json（排除自身与大文件）。"""
    files: List[Tuple[str, Path]] = []
    seen: Set[Path] = set()

    config_dirs: List[Path] = []
    plugin_data_roots: List[Path] = []
    if data_dir.parent.name == "plugin_data":
        root_data = data_dir.parent.parent
        config_dirs.append(root_data / "config")
        plugin_data_roots.append(data_dir.parent)
    config_dirs.append(Path("data") / "config")
    plugin_data_roots.append(Path("data") / "plugin_data")

    for cdir in config_dirs:
        if not cdir.exists() or not cdir.is_dir():
            continue
        for fpath in sorted(cdir.glob("*.json")):
            if fpath in seen or fpath.name in _SKIP_DATA_JSON_NAMES:
                continue
            if "astrbot_plugin_mindful_mate" in fpath.name or "astrbot_plugin_schedule" in fpath.name:
                continue
            try:
                if fpath.stat().st_size > 512 * 1024:
                    continue
            except OSError:
                continue
            seen.add(fpath)
            plugin_name = fpath.stem[:-7] if fpath.stem.endswith("_config") else fpath.stem
            files.append((plugin_name, fpath))

    for pdir in plugin_data_roots:
        if not pdir.exists() or not pdir.is_dir():
            continue
        for sub in sorted(pdir.iterdir()):
            if not sub.is_dir():
                continue
            if sub.name in ("astrbot_plugin_mindful_mate", "astrbot_plugin_schedule"):
                continue
            for fpath in sorted(sub.glob("*.json")):
                if fpath in seen or fpath.name in _SKIP_DATA_JSON_NAMES:
                    continue
                try:
                    if fpath.stat().st_size > 512 * 1024:
                        continue
                except OSError:
                    continue
                seen.add(fpath)
                files.append((sub.name, fpath))
    return files


_SCAN_CACHE_LOCK = threading.RLock()
_SCAN_CACHE_TTL = 60.0
_SCAN_CACHE: Dict[str, Tuple[float, Tuple[Any, ...], Any]] = {}


def invalidate_decision_scan_cache() -> None:
    """主动失效跨插件与配置源扫盘缓存（点击「重新扫描」或保存设置后调用）。"""
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE.clear()


def _scan_sibling_plugin_jev_configs(data_dir: Path) -> List[Dict[str, str]]:
    """深度扫描 AstrBot config 与 plugin_data 目录中其他插件保存的决策模型配置（带 60 秒 mtime 感知缓存）。"""
    cand_files = _candidate_json_files(data_dir)
    fp_list: List[Tuple[str, int, int]] = []
    for _, fpath in cand_files:
        try:
            st = fpath.stat()
            fp_list.append((str(fpath), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            continue
    cache_key = f"siblings:{data_dir}"
    fingerprint = tuple(fp_list)
    now_m = time.monotonic()
    with _SCAN_CACHE_LOCK:
        cached = _SCAN_CACHE.get(cache_key)
        if cached and (now_m - cached[0]) < _SCAN_CACHE_TTL and cached[1] == fingerprint:
            return [dict(item) for item in cached[2]]

    candidates: List[Dict[str, str]] = []
    dedup: Set[Tuple[str, str, str]] = set()
    id_counts: Dict[str, int] = {}

    for plugin_name, fpath in cand_files:
        try:
            raw = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        extracted = _extract_decision_configs_from_dict(raw)
        for item in extracted:
            sig = (item["api_base"].rstrip("/"), item["model"], plugin_name)
            if sig in dedup:
                continue
            dedup.add(sig)
            cnt = id_counts.get(plugin_name, 0)
            id_counts[plugin_name] = cnt + 1
            cfg_id = f"plugin_cfg:{plugin_name}" if cnt == 0 else f"plugin_cfg:{plugin_name}:{cnt}"
            candidates.append(
                {
                    "id": cfg_id,
                    "source_file": fpath.name,
                    "plugin_name": plugin_name,
                    "api_base": item["api_base"],
                    "api_key": item["api_key"],
                    "model": item["model"],
                }
            )
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE[cache_key] = (now_m, fingerprint, [dict(c) for c in candidates])
    return candidates


def _scan_astrbot_cmd_config_providers(data_dir: Path, context: Any = None) -> List[Dict[str, Any]]:
    """读取 AstrBot cmd_config.json（含非 chat_completion 如 rerank/未启用/provider_sources）中的模型配置（带 60 秒 mtime 感知缓存）。"""
    cand_paths: List[Path] = []
    if data_dir.parent.name == "plugin_data":
        cand_paths.append(data_dir.parent.parent / "cmd_config.json")
        cand_paths.append(data_dir.parent.parent / "config" / "cmd_config.json")
    cand_paths.append(Path("data") / "cmd_config.json")

    fp_list: List[Any] = [id(context) if context is not None else 0]
    for p in cand_paths:
        try:
            if p.exists() and p.is_file():
                st = p.stat()
                fp_list.append((str(p), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            continue
    cache_key = f"cmd_cfg:{data_dir}"
    fingerprint = tuple(fp_list)
    now_m = time.monotonic()
    with _SCAN_CACHE_LOCK:
        cached = _SCAN_CACHE.get(cache_key)
        if cached and (now_m - cached[0]) < _SCAN_CACHE_TTL and cached[1] == fingerprint:
            return [dict(item) for item in cached[2]]

    raw_configs: List[Dict[str, Any]] = []
    if context is not None and hasattr(context, "get_config") and callable(context.get_config):
        try:
            cfg = context.get_config()
            if isinstance(cfg, dict):
                raw_configs.append(cfg)
        except Exception:
            pass

    for p in cand_paths:
        if p.exists() and p.is_file():
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    raw_configs.append(parsed)
                    break
            except Exception:
                continue

    results: List[Dict[str, Any]] = []
    seen_pids: Set[str] = set()
    for cfg in raw_configs:
        sources_map: Dict[str, Dict[str, Any]] = {}
        for src in cfg.get("provider_sources") or []:
            if isinstance(src, dict) and src.get("id"):
                sources_map[str(src["id"])] = src

        for prov in cfg.get("provider") or []:
            if not isinstance(prov, dict):
                continue
            if not bool(prov.get("enable", True)):
                continue
            pid = str(prov.get("id") or "").strip()
            if not pid or pid in seen_pids:
                continue
            src_info = sources_map.get(str(prov.get("provider_source_id") or ""), {})
            api_base = str(
                prov.get("api_base")
                or prov.get("base_url")
                or src_info.get("api_base")
                or src_info.get("base_url")
                or ""
            ).strip()
            api_key = _first_key(
                prov.get("key")
                if prov.get("key") is not None
                else (
                    prov.get("api_key")
                    or (src_info.get("key") if src_info.get("key") is not None else src_info.get("api_key"))
                )
            )
            model_cfg = prov.get("model_config") if isinstance(prov.get("model_config"), dict) else {}
            model = str(prov.get("model") or model_cfg.get("model") or "").strip()
            ptype = str(prov.get("provider_type") or prov.get("type") or src_info.get("type") or "").strip().lower()
            is_dm = (
                ptype in ("judge", "decision")
                or "decision" in ptype
                or "systemone" in ptype
                or "system_one" in ptype
                or _looks_like_decision_model(pid, model, api_base, ptype)
            )
            if (_is_non_chat_provider_type(ptype) or _is_non_chat_provider_type(pid)) and not is_dm:
                continue
            if not (api_base and api_key):
                continue
            seen_pids.add(pid)
            results.append(
                {
                    "provider_id": pid,
                    "api_base": api_base,
                    "api_key": api_key,
                    "model": model or pid,
                    "provider_type": ptype or "custom",
                    "enable": bool(prov.get("enable", True)),
                    "is_decision_model": is_dm,
                }
            )
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE[cache_key] = (now_m, fingerprint, [dict(r) for r in results])
    return results


class ProactiveEngine:
    """主动提醒与原生决策模型引擎。"""

    STARTUP_DELAY_SECONDS = 8
    CHECK_INTERVAL_SECONDS = 30
    HARD_ALARM_WINDOW_SECONDS = 300
    _active_agent_turn_umos: Dict[str, int] = {}
    _agent_turn_sent_via_tool: Dict[str, bool] = {}

    @classmethod
    def is_agent_turn_active(cls, umo: str) -> bool:
        clean = str(umo or "").strip()
        return bool(clean) and cls._active_agent_turn_umos.get(clean, 0) > 0

    @classmethod
    def mark_agent_turn_sent_via_tool(cls, umo: str) -> None:
        clean = str(umo or "").strip()
        if clean and cls.is_agent_turn_active(clean):
            cls._agent_turn_sent_via_tool[clean] = True

    @classmethod
    def has_agent_turn_sent_via_tool(cls, umo: str) -> bool:
        clean = str(umo or "").strip()
        return bool(clean and cls.is_agent_turn_active(clean) and cls._agent_turn_sent_via_tool.get(clean, False))

    def __init__(
        self,
        context: Any,
        storage: ScheduleStorage,
        manager: ScheduleManager,
        plugin_config: Optional[Dict[str, Any]] = None,
    ):
        self.context = context
        self.storage = storage
        self.manager = manager
        self.plugin_config = plugin_config if plugin_config is not None else {}
        self._task: Optional[asyncio.Task] = None
        self._http_session: Optional[Any] = None
        self._running = False
        self._wakeup_lock = asyncio.Lock()
        self._inflight_keys: Set[str] = set()
        self._failed_alarm_logged: Dict[str, float] = {}
        self.health_loader = HealthSnapshotLoader(self.storage.data_dir)

    def invalidate_scan_cache(self) -> None:
        invalidate_decision_scan_cache()

    async def async_resolve_jev_endpoint(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.resolve_jev_endpoint)

    async def async_get_jev_mode_info(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.get_jev_mode_info)

    async def async_list_available_decision_sources(self) -> List[Dict[str, Any]]:
        return await asyncio.to_thread(self.list_available_decision_sources)

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def supports_agent_turn(self) -> bool:
        """检测当前 AstrBot 运行时是否支持官方 ctx.agent.run_turn()（v4.30+）。"""
        agent = getattr(self.context, "agent", None)
        return bool(PlainInput is not None and agent is not None and callable(getattr(agent, "run_turn", None)))

    def get_wakeup_mode_info(self) -> Dict[str, Any]:
        """返回主动唤醒执行引擎的配置模式、环境支持度与实际生效通道。"""
        rt = self.storage.get_runtime_settings(self.plugin_config)
        configured = str(rt.get("wakeup_mode") or "auto").strip().lower()
        if configured not in ("auto", "agent_turn", "legacy_llm"):
            configured = "auto"
        supported = self.supports_agent_turn()
        if configured == "legacy_llm":
            effective = "legacy_llm"
            label = "经典直连模式 (llm_generate)"
        elif configured == "agent_turn":
            effective = "agent_turn" if supported else "unavailable"
            label = (
                "官方完整 Agent 工作流 (ctx.agent.run_turn)"
                if supported
                else "未检测到 ctx.agent.run_turn（需 AstrBot ≥ v4.30）"
            )
        else:
            effective = "agent_turn" if supported else "legacy_llm"
            label = (
                "自动识别 → 官方 Agent 工作流 (ctx.agent.run_turn)"
                if supported
                else "自动识别 → 经典直连模式（当前 AstrBot 未暴露 ctx.agent.run_turn）"
            )
        return {
            "configured_mode": configured,
            "agent_turn_supported": supported,
            "effective_mode": effective,
            "label": label,
        }

    def _has_native_decision_service(self) -> bool:
        dec = getattr(self.context, "decision", None)
        return dec is not None and callable(getattr(dec, "ask", None))

    def _has_native_llm_generate(self) -> bool:
        return callable(getattr(self.context, "llm_generate", None))

    def _has_default_native_decision_provider(self) -> bool:
        if not self._has_native_decision_service():
            return False
        dec = getattr(self.context, "decision", None)
        pm = getattr(self.context, "provider_manager", None)
        for attr_obj, attr_name in (
            (dec, "provider"),
            (dec, "default_provider"),
            (pm, "curr_decision_provider_inst"),
        ):
            if attr_obj is not None and getattr(attr_obj, attr_name, None) is not None:
                return True
        for getter in ("get_all_decision_providers",):
            fn = getattr(self.context, getter, None)
            if callable(fn):
                try:
                    if fn():
                        return True
                except Exception:
                    pass
        for pm_attr in ("decision_insts", "decision_providers"):
            if pm is not None and getattr(pm, pm_attr, None):
                return True
        return False

    def _decide_protocol(
        self,
        api_base: str,
        model: str,
        configured_proto: str,
        is_decision_model: bool = False,
    ) -> str:
        if configured_proto in ("systemone", "openai_chat"):
            return configured_proto
        if is_decision_model or _looks_like_systemone_proto(api_base, model):
            return "systemone"
        return "openai_chat"

    def _collect_runtime_providers(self) -> List[Dict[str, Any]]:
        """收集 AstrBot 运行时暴露的可用提供商（优先原生决策提供商 -> chat，自动过滤 rerank/embedding/STT/TTS）。"""
        collected: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        cmd_by_pid: Optional[Dict[str, Dict[str, Any]]] = None

        def _get_cmd_map() -> Dict[str, Dict[str, Any]]:
            nonlocal cmd_by_pid
            if cmd_by_pid is None:
                cmd_by_pid = {
                    item["provider_id"]: item
                    for item in _scan_astrbot_cmd_config_providers(self.storage.data_dir, self.context)
                }
            return cmd_by_pid

        def _ingest_provider_list(providers: Any, default_ptype: str, force_decision: bool = False, native_llm: bool = False) -> None:
            for p in providers or []:
                info = _extract_provider_details(p)
                pid = info.get("provider_id", "")
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                ptype = info.get("provider_type") or default_ptype
                api_base = info.get("api_base", "")
                api_key = info.get("api_key", "")
                model = info.get("model", "")
                if not (api_base and api_key and model):
                    cmd_entry = _get_cmd_map().get(pid)
                    if cmd_entry:
                        api_base = api_base or cmd_entry.get("api_base", "")
                        api_key = api_key or cmd_entry.get("api_key", "")
                        model = model or cmd_entry.get("model", "")
                        if ptype in ("", default_ptype) and cmd_entry.get("provider_type"):
                            ptype = cmd_entry["provider_type"]
                is_dm = (
                    force_decision
                    or ptype in ("judge", "decision")
                    or "decision" in ptype
                    or "systemone" in ptype
                    or "system_one" in ptype
                    or _looks_like_decision_model(pid, model, api_base, ptype)
                )
                if (_is_non_chat_provider_type(ptype) or _is_non_chat_provider_type(pid)) and not is_dm:
                    continue
                collected.append(
                    {
                        "id": pid,
                        "provider_id": pid,
                        "api_base": api_base,
                        "api_key": api_key,
                        "model": model,
                        "provider_type": ptype,
                        "is_decision_model": is_dm,
                        "is_native_decision": force_decision,
                        "is_native_llm": native_llm and not is_dm,
                        "provider_obj": p,
                        "kind": "astrbot_provider",
                    }
                )

        # 1. 优先收集 AstrBot 原生决策提供商（≥ v4.29.4）
        native_dec_sources: List[Any] = []
        fn_all_dec = getattr(self.context, "get_all_decision_providers", None)
        if callable(fn_all_dec):
            try:
                native_dec_sources.extend(fn_all_dec() or [])
            except Exception:
                pass
        pm = getattr(self.context, "provider_manager", None)
        if pm is not None:
            for attr in ("decision_insts", "decision_providers"):
                raw = getattr(pm, attr, None)
                if isinstance(raw, dict):
                    native_dec_sources.extend(raw.values())
                elif isinstance(raw, (list, tuple)):
                    native_dec_sources.extend(raw)
        dec_svc = getattr(self.context, "decision", None)
        if dec_svc is not None:
            fn_dec_get = getattr(dec_svc, "get_all_providers", None)
            if callable(fn_dec_get):
                try:
                    native_dec_sources.extend(fn_dec_get() or [])
                except Exception:
                    pass
        if native_dec_sources:
            _ingest_provider_list(native_dec_sources, "decision", force_decision=True, native_llm=False)

        # 2. 收集 AstrBot chat_completion 提供商
        method_hints = (
            ("get_all_providers", "chat_completion", True),
        )
        for method_name, default_ptype, is_chat_src in method_hints:
            fn = getattr(self.context, method_name, None)
            if not callable(fn):
                continue
            try:
                providers = fn() or []
            except Exception:
                providers = []
            _ingest_provider_list(providers, default_ptype, force_decision=False, native_llm=is_chat_src)

        return collected

    def list_available_decision_sources(self) -> List[Dict[str, Any]]:
        """供侧边栏下拉选择：按「AstrBot 原生决策模型 / 专用决策源 → AstrBot 原生大语言模型」分组返回所有可用源（绝不含明文 Key）。"""
        decision_items: List[Dict[str, Any]] = []
        llm_items: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        has_native_dec = self._has_native_decision_service()
        has_native_llm = self._has_native_llm_generate()

        for item in self._collect_runtime_providers():
            pid = item["id"]
            seen_ids.add(pid)
            is_dm = bool(item["is_decision_model"])
            if is_dm:
                proto_hint = "astrbot_decision" if has_native_dec else "systemone"
                suffix = " [AstrBot 决策模型]" if has_native_dec else " [决策模型]"
            else:
                proto_hint = "astrbot_llm" if has_native_llm else "openai_chat"
                suffix = " [AstrBot 大语言模型]"
            entry = {
                "id": pid,
                "label": f"{pid} ({item.get('model') or '未填模型'}){suffix}",
                "model": item.get("model", ""),
                "api_base": item.get("api_base", ""),
                "is_decision_model": is_dm,
                "group": "decision" if is_dm else "llm",
                "kind": "astrbot_provider",
                "protocol_hint": proto_hint,
            }
            (decision_items if is_dm else llm_items).append(entry)

        for cmd_item in _scan_astrbot_cmd_config_providers(self.storage.data_dir, self.context):
            raw_pid = cmd_item["provider_id"]
            if raw_pid in seen_ids:
                continue
            cid = f"cmd_cfg:{raw_pid}"
            seen_ids.add(raw_pid)
            is_dm = bool(cmd_item["is_decision_model"])
            if is_dm:
                proto_hint = "astrbot_decision" if has_native_dec else "systemone"
                tag = "AstrBot 决策模型" if has_native_dec else "决策模型"
            else:
                proto_hint = "astrbot_llm" if has_native_llm else "openai_chat"
                tag = f"cmd_config/{cmd_item.get('provider_type', 'llm')}"
            entry = {
                "id": cid,
                "label": f"{raw_pid} ({cmd_item.get('model') or '未填模型'}) [{tag}]",
                "model": cmd_item.get("model", ""),
                "api_base": cmd_item.get("api_base", ""),
                "is_decision_model": is_dm,
                "group": "decision" if is_dm else "llm",
                "kind": "cmd_config",
                "protocol_hint": proto_hint,
            }
            (decision_items if is_dm else llm_items).append(entry)

        for sib in _scan_sibling_plugin_jev_configs(self.storage.data_dir):
            sid = sib.get("id") or f"plugin_cfg:{sib['plugin_name']}"
            decision_items.append(
                {
                    "id": sid,
                    "label": f"插件 {sib['plugin_name']} ({sib['model']}) [决策模型]",
                    "model": sib["model"],
                    "api_base": sib["api_base"],
                    "is_decision_model": True,
                    "group": "decision",
                    "kind": "sibling_plugin",
                    "protocol_hint": "systemone",
                }
            )

        if str(os.environ.get("TYPESAFE_API_KEY", "")).strip():
            decision_items.append(
                {
                    "id": "env:TYPESAFE_API_KEY",
                    "label": "环境变量 TYPESAFE_API_KEY (jev-latest) [决策模型]",
                    "model": "jev-latest",
                    "api_base": "https://api.typesafe.ai/v1",
                    "is_decision_model": True,
                    "group": "decision",
                    "kind": "env",
                    "protocol_hint": "systemone",
                }
            )

        return decision_items + llm_items

    def _build_native_or_http_endpoint(
        self,
        raw_pid: str,
        item: Dict[str, Any],
        source_prefix: str,
        manual_model: str,
        cfg_proto: str,
    ) -> Optional[Dict[str, Any]]:
        m = manual_model or item.get("model") or raw_pid
        api_base = str(item.get("api_base") or "").strip()
        api_key = str(item.get("api_key") or "").strip()
        is_dm = bool(item.get("is_decision_model"))
        fallback_http = (
            {"api_base": api_base, "api_key": api_key, "model": m}
            if (api_base and api_key)
            else None
        )

        if is_dm and self._has_native_decision_service() and cfg_proto != "openai_chat":
            return {
                "configured": True,
                "mode": "native_decision",
                "source": f"{source_prefix}:{raw_pid}",
                "source_label": f"AstrBot 原生决策模型 {raw_pid} ({m})",
                "protocol": "astrbot_decision",
                "provider_id": raw_pid,
                "model": m,
                "api_base": api_base,
                "api_key": api_key,
                "fallback_http": fallback_http,
                "provider_obj": item.get("provider_obj"),
            }

        if (not is_dm) and self._has_native_llm_generate():
            return {
                "configured": True,
                "mode": "native_llm",
                "source": f"{source_prefix}:{raw_pid}",
                "source_label": f"AstrBot 原生大模型 {raw_pid} ({m})",
                "protocol": "astrbot_llm",
                "provider_id": raw_pid,
                "model": m,
                "api_base": api_base,
                "api_key": api_key,
                "fallback_http": fallback_http,
                "provider_obj": item.get("provider_obj"),
            }

        if api_base and api_key:
            proto = self._decide_protocol(api_base, m, cfg_proto, is_decision_model=is_dm)
            return {
                "configured": True,
                "mode": "http",
                "source": f"{source_prefix}:{raw_pid}",
                "source_label": f"已选提供商 {raw_pid} ({m} · {proto})",
                "protocol": proto,
                "provider_id": raw_pid,
                "api_base": api_base,
                "api_key": api_key,
                "model": m,
                "provider_obj": item.get("provider_obj"),
            }
        return None

    def resolve_jev_endpoint(self) -> Dict[str, Any]:
        """按优先级解析判断模型连接信息（优先复用 AstrBot 原生决策与大模型通道，绝不泄露明文 api_key）。"""
        settings = self.storage.get_runtime_settings(self.plugin_config)
        if not settings.get("enable_jev_sentinel", True):
            return {"configured": False, "mode": "disabled", "source_label": "潜意识哨兵已关闭", "protocol": "none", "model": ""}

        cfg_proto = settings.get("jev_protocol", "auto")
        manual_base = str(settings.get("jev_api_base", "")).strip()
        manual_key = str(settings.get("jev_api_key", "")).strip()
        manual_model = str(settings.get("jev_model", "")).strip()
        selected_pid = str(settings.get("jev_provider_id", "")).strip()

        def _make_manual_result() -> Optional[Dict[str, Any]]:
            if not (manual_base and manual_key and manual_model):
                return None
            proto = self._decide_protocol(
                manual_base,
                manual_model,
                cfg_proto,
                is_decision_model=_looks_like_decision_model(manual_base, manual_model),
            )
            return {
                "configured": True,
                "mode": "http",
                "source": "manual_config",
                "source_label": f"独立直配 ({manual_model} · {proto})",
                "protocol": proto,
                "api_base": manual_base,
                "api_key": manual_key,
                "model": manual_model,
            }

        # 1. 显式指定来源时（manual / plugin_cfg: / env: / cmd_cfg: / provider_id）
        if selected_pid == "manual":
            manual_res = _make_manual_result()
            if manual_res:
                return manual_res
            return {
                "configured": False,
                "mode": "unconfigured",
                "source": "manual",
                "source_label": "已选手动直配，但 API Base / API Key / 模型名尚未填全",
                "protocol": "none",
                "model": manual_model,
            }

        if selected_pid:
            if selected_pid.startswith("plugin_cfg:"):
                for sib in _scan_sibling_plugin_jev_configs(self.storage.data_dir):
                    sid = sib.get("id") or f"plugin_cfg:{sib['plugin_name']}"
                    if sid == selected_pid or sib["plugin_name"] == selected_pid.split(":", 1)[1]:
                        proto = self._decide_protocol(sib["api_base"], sib["model"], cfg_proto, is_decision_model=True)
                        return {
                            "configured": True,
                            "mode": "http",
                            "source": sid,
                            "source_label": f"复用插件 {sib['plugin_name']} ({sib['model']} · {proto})",
                            "protocol": proto,
                            "api_base": sib["api_base"],
                            "api_key": sib["api_key"],
                            "model": sib["model"],
                        }
            elif selected_pid == "env:TYPESAFE_API_KEY":
                env_key = str(os.environ.get("TYPESAFE_API_KEY", "")).strip()
                if env_key:
                    base = manual_base or "https://api.typesafe.ai/v1"
                    m = manual_model or "jev-latest"
                    proto = self._decide_protocol(base, m, cfg_proto, is_decision_model=True)
                    return {
                        "configured": True,
                        "mode": "http",
                        "source": "env:TYPESAFE_API_KEY",
                        "source_label": f"环境变量 TYPESAFE_API_KEY ({m} · {proto})",
                        "protocol": proto,
                        "api_base": base,
                        "api_key": env_key,
                        "model": m,
                    }
            else:
                raw_pid = selected_pid.split(":", 1)[1] if selected_pid.startswith("cmd_cfg:") else selected_pid
                runtime_items = self._collect_runtime_providers()
                cmd_items = _scan_astrbot_cmd_config_providers(self.storage.data_dir, self.context)
                for item in runtime_items:
                    if item["provider_id"] == raw_pid:
                        built = self._build_native_or_http_endpoint(raw_pid, item, "provider", manual_model, cfg_proto)
                        if built:
                            return built
                for cmd_item in cmd_items:
                    if cmd_item["provider_id"] == raw_pid:
                        built = self._build_native_or_http_endpoint(raw_pid, cmd_item, "provider", manual_model, cfg_proto)
                        if built:
                            return built
                # 兜底：若该 ID 属于 AstrBot 原生决策或对话源，即使未在列表元数据展开，仍可直接透传 provider_id 原生调用
                if self._has_native_decision_service() and _looks_like_decision_model(raw_pid):
                    return {
                        "configured": True,
                        "mode": "native_decision",
                        "source": f"provider:{raw_pid}",
                        "source_label": f"AstrBot 原生决策模型 {raw_pid}",
                        "protocol": "astrbot_decision",
                        "provider_id": raw_pid,
                        "model": manual_model or raw_pid,
                    }
                if self._has_native_llm_generate():
                    return {
                        "configured": True,
                        "mode": "native_llm",
                        "source": f"provider:{raw_pid}",
                        "source_label": f"AstrBot 原生大模型 {raw_pid}",
                        "protocol": "astrbot_llm",
                        "provider_id": raw_pid,
                        "model": manual_model or raw_pid,
                    }

        # 2. 自动模式：若用户已在独立直配框填全了参数，保持独立直配最高优先级
        manual_res = _make_manual_result()
        if manual_res:
            return manual_res

        # 3. 自动发现 AstrBot 原生决策模型与配置源中的决策模型
        for item in self._collect_runtime_providers():
            if item.get("is_decision_model"):
                built = self._build_native_or_http_endpoint(
                    item["provider_id"], item, "auto_provider", "", cfg_proto
                )
                if built:
                    return built

        for cmd_item in _scan_astrbot_cmd_config_providers(self.storage.data_dir, self.context):
            if cmd_item.get("is_decision_model") and cmd_item.get("enable", True):
                built = self._build_native_or_http_endpoint(
                    cmd_item["provider_id"], cmd_item, "auto_cmd_cfg", "", cfg_proto
                )
                if built:
                    return built

        if self._has_default_native_decision_provider():
            return {
                "configured": True,
                "mode": "native_decision",
                "source": "auto_native_decision",
                "source_label": "AstrBot 默认原生决策模型",
                "protocol": "astrbot_decision",
                "provider_id": "",
                "model": "default_decision_provider",
            }

        # 4. 自动读取其他已安装插件（如 Heartflow / plugin_data）中嵌套或顶层的决策模型参数
        sibs = _scan_sibling_plugin_jev_configs(self.storage.data_dir)
        if sibs:
            sib = sibs[0]
            proto = self._decide_protocol(sib["api_base"], sib["model"], cfg_proto, is_decision_model=True)
            return {
                "configured": True,
                "mode": "http",
                "source": f"auto_plugin:{sib['plugin_name']}",
                "source_label": f"自动读取插件 {sib['plugin_name']} ({sib['model']} · {proto})",
                "protocol": proto,
                "api_base": sib["api_base"],
                "api_key": sib["api_key"],
                "model": sib["model"],
            }

        # 5. 环境变量 TYPESAFE_API_KEY
        env_key = str(os.environ.get("TYPESAFE_API_KEY", "")).strip()
        if env_key:
            base = manual_base or "https://api.typesafe.ai/v1"
            m = manual_model or "jev-latest"
            proto = self._decide_protocol(base, m, cfg_proto, is_decision_model=True)
            return {
                "configured": True,
                "mode": "http",
                "source": "env:TYPESAFE_API_KEY",
                "source_label": f"环境变量 TYPESAFE_API_KEY ({m} · {proto})",
                "protocol": proto,
                "api_base": base,
                "api_key": env_key,
                "model": m,
            }

        # 6. 可选回退：复用当前会话主模型
        if settings.get("jev_fallback_to_main_llm"):
            return {
                "configured": True,
                "mode": "main_llm",
                "source": "main_llm",
                "source_label": "复用当前主聊天模型 (AstrBot 原生)",
                "protocol": "astrbot_llm",
                "model": "current_chat_provider",
            }

        return {
            "configured": False,
            "mode": "unconfigured",
            "source": "none",
            "source_label": "未检测到专用决策模型（可在 AstrBot「模型提供商」配置决策模型，或在下方选择兼容大模型）",
            "protocol": "none",
            "model": "",
        }

    def get_jev_mode_info(self) -> Dict[str, Any]:
        resolved = self.resolve_jev_endpoint()
        settings = self.storage.get_runtime_settings(self.plugin_config)
        manual_base = str(settings.get("jev_api_base", "")).strip()
        manual_key = str(settings.get("jev_api_key", "")).strip()
        manual_model = str(settings.get("jev_model", "")).strip()
        sources = self.list_available_decision_sources()
        dm_count = sum(1 for s in sources if s.get("group") == "decision")
        llm_count = sum(1 for s in sources if s.get("group") != "decision")
        return {
            "mode": resolved.get("mode", "unconfigured"),
            "configured": bool(resolved.get("configured")),
            "source": resolved.get("source", "none"),
            "protocol": resolved.get("protocol", "none"),
            "model": resolved.get("model", ""),
            "label": resolved.get("source_label", ""),
            "manual_api_base": manual_base,
            "manual_model": manual_model,
            "has_manual_key": bool(manual_key),
            "manual_key_masked": mask_secret(manual_key),
            "decision_source_count": dm_count,
            "llm_source_count": llm_count,
        }

    async def start(self) -> None:
        if self.is_running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="astrbot_mindful_mate_proactive_loop")
        logger.info("[astrbot_plugin_mindful_mate] 主动提醒与判断模型引擎已启动（30 秒巡检）。")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug(f"[astrbot_plugin_mindful_mate] 停止主动提醒任务异常: {e}")
            self._task = None
        if self._http_session is not None:
            try:
                await self._http_session.close()
            except Exception:
                pass
            self._http_session = None
        logger.info("[astrbot_plugin_mindful_mate] 主动提醒与判断模型引擎已安全停止。")

    async def _get_http_session(self) -> Any:
        if aiohttp is None:
            raise RuntimeError("未安装 aiohttp，无法发起判断模型 HTTP 请求")
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=25)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
        return self._http_session

    async def _loop(self) -> None:
        if self.STARTUP_DELAY_SECONDS > 0:
            try:
                await asyncio.sleep(self.STARTUP_DELAY_SECONDS)
            except asyncio.CancelledError:
                return
        while self._running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[astrbot_plugin_mindful_mate] 主动提醒轮询异常: {e}")
            try:
                await asyncio.sleep(self.CHECK_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                break

    def _run_maintenance_sync(self, cur_dt: datetime) -> None:
        today_str = cur_dt.strftime("%Y-%m-%d")
        now_ts = cur_dt.timestamp()
        self.storage.cleanup_triggered_keys(today_str, now_ts=now_ts)
        self.manager.auto_complete_ended_schedules(now=cur_dt)
        self.storage.purge_expired_trash(now_ts=now_ts)
        self.storage.purge_expired_consumed_health_events(now_ts=now_ts)
        self.storage.trim_jev_logs()

    async def run_once(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """执行单轮双轨巡检（轨道 A 硬性必达闹钟 + 轨道 B 潜意识决策模型）。"""
        cur_dt = now or datetime.now()
        await asyncio.to_thread(self._run_maintenance_sync, cur_dt)

        hard_fired = await self._check_hard_reminders(cur_dt)
        soft_fired = await self._check_jev_sentinel(cur_dt)
        return {"hard_fired": hard_fired, "soft_fired": soft_fired}

    # ------------------ 轨道 A：硬性准点必达闹钟（绝对不经过判断模型） ------------------

    async def _record_alarm_failure(
        self,
        dedup_key: str,
        trigger_type: str,
        title: str,
        err_msg: str,
        reason: str,
        now_dt: datetime,
    ) -> None:
        now_ts = now_dt.timestamp()
        last_err_ts = float(self._failed_alarm_logged.get(dedup_key, 0.0) or 0.0)
        if last_err_ts > 0 and (now_ts - last_err_ts) < self.HARD_ALARM_WINDOW_SECONDS:
            return
        self._failed_alarm_logged[dedup_key] = now_ts
        clean_err = str(err_msg or "推送异常").strip()
        await asyncio.to_thread(
            self.storage.append_jev_log,
            {
                "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "should_reach_out": False,
                "topic_hint": f"❌ 闹钟推送失败 [{title}]",
                "reason": f"轨道 A 闹钟推送失败：{clean_err}"[:160],
                "verdict_explain": (
                    f"轨道 A 准点必达闹钟触发《{title}》但推送失败：{clean_err}"
                    f"（5 分钟窗口内会自动重试；请检查目标会话锁定、通道或聊天大模型状态）。"
                ),
                "trigger_reason": str(reason or "")[:1200],
                "protocol": f"{trigger_type}_failed",
            },
        )

    def _collect_hard_reminder_candidates_sync(
        self, now: datetime
    ) -> Tuple[Optional[str], Dict[str, Any], List[Tuple[datetime, Dict[str, Any]]], List[Dict[str, Any]]]:
        settings = self.storage.get_runtime_settings(self.plugin_config)
        in_quiet = self.manager.is_in_quiet_hours(settings.get("quiet_hours", ""), now)
        if settings.get("mute_hard_reminders_in_quiet") and in_quiet:
            return None, settings, [], []

        target_umo = self.storage.get_target_umo()
        if not target_umo:
            return None, settings, [], []

        raw_dates = [now.date()]
        if now.hour >= 22:
            raw_dates.append(now.date() + timedelta(days=1))

        dates_to_check: List[Tuple[datetime, Dict[str, Any]]] = []
        for target_d in raw_dates:
            target_d_str = target_d.strftime("%Y-%m-%d")
            if self.storage.is_date_muted(target_d_str):
                continue
            ov = self.manager.get_day_overview(
                "today" if target_d == now.date() else target_d_str,
                base_dt=now,
            )
            dates_to_check.append((datetime(target_d.year, target_d.month, target_d.day), ov))

        ddl_candidates: List[Dict[str, Any]] = []
        today_str = now.strftime("%Y-%m-%d")
        if (
            settings.get("enable_schedule_reminders", True)
            and now.hour >= 9
            and not in_quiet
            and not self.storage.is_date_muted(today_str)
        ):
            today_d = now.date()
            for ev in self.storage.load_events():
                if ev.type != "custom_event" or ev.done or not ev.remind:
                    continue
                days_before = int(getattr(ev, "remind_days_before", 0) or 0)
                if days_before <= 0 or not ev.date or ev.date <= today_str:
                    continue
                try:
                    ev_d = datetime.strptime(ev.date, "%Y-%m-%d").date()
                except ValueError:
                    continue
                days_left = (ev_d - today_d).days
                if days_left == days_before or (days_before > 1 and days_left == 1):
                    ddl_candidates.append(
                        {
                            "id": ev.id,
                            "title": ev.title,
                            "date": ev.date,
                            "start_time": ev.start_time,
                            "location": ev.location,
                            "note": ev.note,
                            "days_left": days_left,
                        }
                    )

        return target_umo, settings, dates_to_check, ddl_candidates

    async def _check_hard_reminders(self, now: datetime) -> List[str]:
        target_umo, settings, dates_to_check, ddl_candidates = await asyncio.to_thread(
            self._collect_hard_reminder_candidates_sync, now
        )
        if not target_umo or (not dates_to_check and not ddl_candidates):
            return []

        today_str = now.strftime("%Y-%m-%d")
        fired_keys: List[str] = []

        for target_d, overview in dates_to_check:
            target_d_str = target_d.strftime("%Y-%m-%d")

            # 1. 固定课程（按今日临时覆盖与课表总开关共同计算 effective_remind，支持仅今日单独穿透总开关）
            for course in overview.get("courses", []):
                if course.get("early_ended") or course.get("status") == "ended":
                    continue
                if not course.get(
                    "effective_remind",
                    course.get("remind", True) and settings.get("enable_course_reminders", True),
                ):
                    continue
                start_hhmm = str(course.get("start_time", "")).strip()
                if not re.match(r"^\d{1,2}:\d{2}$", start_hhmm):
                    continue
                raw_adv = course.get("advance_min")
                advance_min = max(0, min(180, int(raw_adv))) if raw_adv is not None else 30
                hh, mm = map(int, start_hhmm.split(":"))
                target_dt = datetime(target_d.year, target_d.month, target_d.day, hh, mm, 0)
                trigger_dt = target_dt - timedelta(minutes=advance_min)
                delta_sec = (now - trigger_dt).total_seconds()
                if not (0 <= delta_sec <= self.HARD_ALARM_WINDOW_SECONDS):
                    continue

                dedup_key = f"course:{course['id']}:{target_d_str}:{start_hhmm}"
                now_ts = now.timestamp()
                if dedup_key in self._inflight_keys or await asyncio.to_thread(
                    self.storage.is_triggered, dedup_key, today_str, now_ts
                ):
                    continue

                self._inflight_keys.add(dedup_key)
                try:
                    loc_str = f"（地点：{course['location']}）" if course.get("location") else ""
                    end_hhmm = str(course.get("end_time", "") or "").strip()
                    course_span = f"{start_hhmm}-{end_hhmm}" if end_hhmm else start_hhmm
                    time_hint = f"还有约 {advance_min} 分钟" if advance_min > 0 else "马上就要开始"
                    if course.get("is_rescheduled"):
                        orig_d = str(course.get("origin_date") or "").strip()
                        orig_hint = f"由 {orig_d} 临时调入的" if orig_d else "临时调入的"
                        note_str = f"，调课备注：{course['note']}" if course.get("note") else ""
                        reason = (
                            f"调课补课准点提醒：用户在 {target_d_str} {course_span} 有一节{orig_hint}补课《{course['title']}》{loc_str}{note_str}，"
                            f"现在距离上课{time_hint}，请用符合你当前人设的口吻自然地提醒对方准时上课（顺带留意调课教室变化）。"
                        )
                    else:
                        day_note_str = f"，当日备注：{course['note']}" if course.get("note") else ""
                        reason = (
                            f"课程准点提醒：用户在 {target_d_str} {course_span} 有一门固定课程《{course['title']}》{loc_str}{day_note_str}，"
                            f"现在距离上课{time_hint}，请用符合你当前人设的口吻自然地提醒对方准备上课。"
                        )
                    res = await self._wake_and_send(umo=target_umo, reason=reason, trigger_type="course_alarm")
                    if res.get("ok"):
                        await asyncio.to_thread(self.storage.mark_triggered, dedup_key, today_str, now_ts)
                        self._failed_alarm_logged.pop(dedup_key, None)
                        fired_keys.append(dedup_key)
                    else:
                        await self._record_alarm_failure(
                            dedup_key, "course_alarm", course.get("title", "课程"), res.get("message", ""), reason, now
                        )
                finally:
                    self._inflight_keys.discard(dedup_key)

            # 2. 单次日程（按日程总开关与仅今日穿透共同计算 effective_remind）
            for sched in overview.get("pending_schedules", []):
                if sched.get("done") or not sched.get(
                    "effective_remind",
                    sched.get("remind", True) and settings.get("enable_schedule_reminders", True),
                ):
                    continue
                start_hhmm = str(sched.get("start_time", "")).strip()
                if not re.match(r"^\d{1,2}:\d{2}$", start_hhmm) or start_hhmm == "00:00":
                    continue
                raw_adv = sched.get("advance_min")
                advance_min = max(0, min(180, int(raw_adv))) if raw_adv is not None else 30
                hh, mm = map(int, start_hhmm.split(":"))
                target_dt = datetime(target_d.year, target_d.month, target_d.day, hh, mm, 0)
                trigger_dt = target_dt - timedelta(minutes=advance_min)
                delta_sec = (now - trigger_dt).total_seconds()
                if not (0 <= delta_sec <= self.HARD_ALARM_WINDOW_SECONDS):
                    continue

                dedup_key = f"schedule:{sched['id']}:{target_d_str}:{start_hhmm}"
                now_ts = now.timestamp()
                if dedup_key in self._inflight_keys or await asyncio.to_thread(
                    self.storage.is_triggered, dedup_key, today_str, now_ts
                ):
                    continue

                self._inflight_keys.add(dedup_key)
                try:
                    loc_str = f"（地点：{sched['location']}）" if sched.get("location") else ""
                    note_str = f"，备注：{sched['note']}" if sched.get("note") else ""
                    end_hhmm = str(sched.get("end_time", "") or "").strip()
                    sched_span = f"{start_hhmm}-{end_hhmm}" if end_hhmm and end_hhmm != "00:00" else start_hhmm
                    time_hint = f"还有约 {advance_min} 分钟" if advance_min > 0 else "马上就要开始"
                    reason = (
                        f"单次日程提醒：用户在 {target_d_str} {sched_span} 安排了日程《{sched['title']}》{loc_str}{note_str}，"
                        f"距离开始{time_hint}，请用你的人设自然提醒对方。"
                    )
                    res = await self._wake_and_send(umo=target_umo, reason=reason, trigger_type="schedule_alarm")
                    if res.get("ok"):
                        await asyncio.to_thread(self.storage.mark_triggered, dedup_key, today_str, now_ts)
                        self._failed_alarm_logged.pop(dedup_key, None)
                        fired_keys.append(dedup_key)
                    else:
                        await self._record_alarm_failure(
                            dedup_key, "schedule_alarm", sched.get("title", "日程"), res.get("message", ""), reason, now
                        )
                finally:
                    self._inflight_keys.discard(dedup_key)

            # 3. 必达周期任务（按今日临时覆盖与周期任务总开关共同计算 effective_remind，支持仅今日单独穿透总开关）
            for dt_task in overview.get("daily_tasks", []):
                if dt_task.get("done_today") or not dt_task.get(
                    "effective_remind",
                    dt_task.get("remind") and settings.get("enable_daily_task_reminders", True),
                ):
                    continue
                task_hhmm = str(dt_task.get("time", "")).strip()
                if not re.match(r"^\d{1,2}:\d{2}$", task_hhmm):
                    continue
                raw_adv = dt_task.get("advance_min")
                advance_min = max(0, min(180, int(raw_adv))) if raw_adv is not None else 15
                hh, mm = map(int, task_hhmm.split(":"))
                target_dt = datetime(target_d.year, target_d.month, target_d.day, hh, mm, 0)
                trigger_dt = target_dt - timedelta(minutes=advance_min)
                delta_sec = (now - trigger_dt).total_seconds()
                if not (0 <= delta_sec <= self.HARD_ALARM_WINDOW_SECONDS):
                    continue

                dedup_key = f"daily:{dt_task['id']}:{target_d_str}:{task_hhmm}"
                now_ts = now.timestamp()
                if dedup_key in self._inflight_keys or await asyncio.to_thread(
                    self.storage.is_triggered, dedup_key, today_str, now_ts
                ):
                    continue

                self._inflight_keys.add(dedup_key)
                try:
                    rep_label = str(dt_task.get("repeat_label") or "每天").strip()
                    desc_txt = str(dt_task.get("description") or "").strip()
                    note_txt = str(dt_task.get("note") or "").strip()
                    ck_items = list(dt_task.get("checklist") or [])
                    ck_done = set(dt_task.get("checklist_done_indices") or [])
                    pending_steps = [str(s) for i, s in enumerate(ck_items) if i not in ck_done]

                    extra_parts: List[str] = [f"周期：{rep_label}"]
                    if desc_txt:
                        extra_parts.append(f"任务要求：{desc_txt[:240]}")
                    if pending_steps:
                        extra_parts.append(f"待完成子项：{'；'.join(pending_steps[:5])}")
                    if note_txt and note_txt != desc_txt:
                        extra_parts.append(f"备注：{note_txt}")
                    extra_str = "（" + "｜".join(extra_parts) + "）"
                    adv_txt = f"还有 {advance_min} 分钟就到" if advance_min > 0 else "已经到"
                    reason = (
                        f"周期任务准点提醒：{adv_txt}任务《{dt_task['title']}》的时间（{target_d_str} {task_hhmm}）{extra_str}，"
                        f"对方今天还没有打卡完成（当前已连续坚持 {dt_task.get('streak', 0)} 次），请用你的人设自然且具体地提醒对方记得按要求完成。"
                    )
                    res = await self._wake_and_send(umo=target_umo, reason=reason, trigger_type="daily_task_alarm")
                    if res.get("ok"):
                        await asyncio.to_thread(self.storage.mark_triggered, dedup_key, today_str, now_ts)
                        self._failed_alarm_logged.pop(dedup_key, None)
                        fired_keys.append(dedup_key)
                    else:
                        await self._record_alarm_failure(
                            dedup_key, "daily_task_alarm", dt_task.get("title", "周期任务"), res.get("message", ""), reason, now
                        )
                finally:
                    self._inflight_keys.discard(dedup_key)

        # 2b. 重要日程 / DDL 提前按天提醒（09:00 后、非免打扰、每天至多触发一次）
        for ddl in ddl_candidates:
            dedup_key = f"ddl:{ddl['id']}:{today_str}:d{ddl['days_left']}"
            now_ts = now.timestamp()
            if dedup_key in self._inflight_keys or await asyncio.to_thread(
                self.storage.is_triggered, dedup_key, today_str, now_ts
            ):
                continue

            self._inflight_keys.add(dedup_key)
            try:
                loc_str = f"（地点：{ddl['location']}）" if ddl.get("location") else ""
                note_str = f"，备注：{ddl['note']}" if ddl.get("note") else ""
                time_part = f" {ddl['start_time']}" if ddl.get("start_time") and ddl["start_time"] != "00:00" else ""
                reason = (
                    f"重要日程/DDL 提前提醒：距离用户在 {ddl['date']}{time_part} 安排的重要事项《{ddl['title']}》{loc_str}{note_str}"
                    f" 还有 {ddl['days_left']} 天，请用你的人设自然且温柔地提前提醒对方早做准备。"
                )
                res = await self._wake_and_send(umo=target_umo, reason=reason, trigger_type="schedule_alarm")
                if res.get("ok"):
                    await asyncio.to_thread(self.storage.mark_triggered, dedup_key, today_str, now_ts)
                    self._failed_alarm_logged.pop(dedup_key, None)
                    fired_keys.append(dedup_key)
                else:
                    await self._record_alarm_failure(
                        dedup_key, "schedule_alarm", ddl.get("title", "重要日程"), res.get("message", ""), reason, now
                    )
            finally:
                self._inflight_keys.discard(dedup_key)

        return fired_keys

    # ------------------ 轨道 B：前置拦截 + 原生判断模型 (Jev / Kev-4B) ------------------

    @staticmethod
    def _compute_just_finished_window_min(check_interval_min: int) -> int:
        """根据巡检周期自适应计算「刚结束」鲜活窗口（35~60 分钟），供三桶快照归类与已关怀去重使用。"""
        interval = max(1, int(check_interval_min or 45))
        return min(60, max(35, interval + 15))

    @staticmethod
    def _compute_unanswered_cooldown_sec(cooldown_hours: float) -> float:
        """上一条是 AI 主动发且尚未获回复时，自动拉长防连环轰炸冷却（至少 4 小时或 3 倍常规冷却）。"""
        return max(max(0.0, float(cooldown_hours)) * 3600.0 * 3.0, 4.0 * 3600.0)

    @staticmethod
    def _event_care_dedup_key(item: Dict[str, Any]) -> str:
        raw_id = str(item.get("id") or "").strip()
        if raw_id:
            return f"care:{raw_id}"
        return f"care:{item.get('kind', 'item')}:{item.get('start_time', '')}:{item.get('title', '')}"

    def _load_today_cared_keys_sync(self, today_str: str) -> Set[str]:
        state = self.storage.load_state()
        if state.get("triggered_date") != today_str:
            return set()
        return {str(k) for k in state.get("triggered_keys", []) if str(k).startswith("care:")}

    @classmethod
    def _is_item_freshly_finished(
        cls,
        item: Dict[str, Any],
        now: datetime,
        window_min: int,
        last_interaction_ts: float,
        cared_keys: Optional[Set[str]] = None,
    ) -> bool:
        if item.get("status") not in ("ended", "done"):
            return False
        raw_since = item.get("minutes_since_end")
        if not isinstance(raw_since, (int, float)):
            return False
        since_end = int(raw_since)
        if since_end < 0 or since_end > max(1, int(window_min or 60)):
            return False
        if cared_keys and cls._event_care_dedup_key(item) in cared_keys:
            return False
        if last_interaction_ts > 0:
            end_ts = (now.replace(second=0, microsecond=0) - timedelta(minutes=since_end)).timestamp()
            if last_interaction_ts >= end_ts:
                return False
        return True

    @classmethod
    def _collect_fresh_finished_care_keys(
        cls,
        overview: Dict[str, Any],
        now: datetime,
        window_min: int,
        last_interaction_ts: float,
        cared_keys: Optional[Set[str]] = None,
    ) -> List[str]:
        keys: List[str] = []
        for item in list(overview.get("courses", [])) + list(overview.get("today_schedules", [])):
            if cls._is_item_freshly_finished(item, now, window_min, last_interaction_ts, cared_keys=cared_keys):
                keys.append(cls._event_care_dedup_key(item))
        return keys

    async def _evaluate_decision(
        self,
        resolved: Dict[str, Any],
        status_card: str,
        target_umo: str,
        threshold: float,
        timeout_sec: int = 25,
    ) -> Dict[str, Any]:
        mode = resolved.get("mode")
        protocol = resolved.get("protocol", "openai_chat")
        if mode == "native_decision":
            return await self._call_native_decision(
                provider_id=str(resolved.get("provider_id") or ""),
                status_card=status_card,
                threshold=threshold,
                timeout_sec=timeout_sec,
                fallback_http=resolved.get("fallback_http"),
            )
        if mode == "native_llm":
            return await self._call_native_llm_judge(
                provider_id=str(resolved.get("provider_id") or ""),
                status_card=status_card,
                threshold=threshold,
                timeout_sec=timeout_sec,
                fallback_http=resolved.get("fallback_http"),
            )
        if mode == "http":
            if protocol == "systemone":
                return await self._call_systemone(
                    api_base=resolved["api_base"],
                    api_key=resolved["api_key"],
                    model=resolved["model"],
                    status_card=status_card,
                    threshold=threshold,
                    timeout_sec=timeout_sec,
                )
            return await self._call_openai_judge(
                api_base=resolved["api_base"],
                api_key=resolved["api_key"],
                model=resolved["model"],
                status_card=status_card,
                threshold=threshold,
                timeout_sec=timeout_sec,
            )
        if mode == "main_llm":
            return await self._call_jev_via_main_llm(
                target_umo, status_card, threshold=threshold, timeout_sec=timeout_sec
            )
        return {"should_reach_out": False, "probability": 0.0, "reason": "unconfigured", "topic_hint": "", "protocol": "none"}

    def _load_health_context_sync(
        self,
        settings: Dict[str, Any],
        session_state: Dict[str, Any],
        now: datetime,
    ) -> Dict[str, Any]:
        """严格隐私模式下读取只读健康快照（仅 pinned_umo 已锁定且等于目标会话时激活）。"""
        enabled = bool(settings.get("health_integration_enabled", False))
        rest_dnd_enabled = bool(settings.get("health_rest_dnd_enabled", True))
        pinned_umo = str(session_state.get("pinned_umo") or "").strip()
        target_umo = str(session_state.get("target_umo") or pinned_umo or "").strip()
        is_pinned = bool(pinned_umo) and (not target_umo or target_umo == pinned_umo)
        consumed_map = self.storage.get_consumed_health_events(
            retention_days=settings.get("health_consumed_retention_days", 7),
            now_ts=now.timestamp(),
        )
        res = self.health_loader.load(
            enabled=enabled,
            custom_path=str(settings.get("health_snapshot_path") or ""),
            ttl_min=int(settings.get("health_snapshot_ttl_min", 240) or 240),
            consumed_map=consumed_map,
            now=now,
            require_pinned=True,
            is_pinned=is_pinned,
        )
        res["rest_dnd_enabled"] = rest_dnd_enabled
        res["rest_suppressed"] = bool(
            res.get("ok") and rest_dnd_enabled and res.get("rest_hint") == "likely_resting"
        )
        return res

    def get_health_status(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """供侧边栏「健康感知联动」只读状态徽章使用的诊断快照。"""
        cur_dt = now or datetime.now()
        settings = self.storage.get_runtime_settings(self.plugin_config)
        session_state = self.storage.get_session_state()
        ctx = self._load_health_context_sync(settings, session_state, cur_dt)
        fresh_events = list(ctx.get("fresh_events") or [])
        metric_count = int(ctx.get("metric_count") or 0)
        status = str(ctx.get("status") or "disabled")
        if status == "disabled":
            badge_text = "⚪ 未启用健康快照联动（开启后仅作用于轨道 B 决策哨兵）"
        elif status == "session_not_pinned":
            badge_text = "🔒 请先在「推送与调试」锁定目标私聊会话（严格隐私模式）"
        elif status == "ok":
            stale_tag = " · 数据偏旧" if ctx.get("is_stale") else ""
            rest_tag = " · 休息防打扰生效中" if ctx.get("rest_suppressed") else ""
            event_tag = f" · {len(fresh_events)} 条待消费事件" if fresh_events else " · 0 条异常事件"
            badge_text = (
                f"🟢 已连通 · 同步于 {ctx.get('sync_age_label', '未知')}"
                f" · 已读取 {metric_count} 项最新指标{event_tag}{stale_tag}{rest_tag}"
            )
        else:
            badge_text = f"🟡 {ctx.get('reason') or '未检测到健康快照，已自动降级'}"
        return {
            "enabled": bool(ctx.get("enabled")),
            "pinned": bool(ctx.get("pinned")),
            "ok": bool(ctx.get("ok")),
            "status": status,
            "reason": str(ctx.get("reason") or ""),
            "badge_text": badge_text,
            "path": str(ctx.get("path") or ""),
            "default_path": str(ctx.get("default_path") or ""),
            "sync_age_min": ctx.get("sync_age_min"),
            "sync_age_label": str(ctx.get("sync_age_label") or ""),
            "snapshot_age_min": ctx.get("snapshot_age_min"),
            "metric_count": metric_count,
            "fresh_event_count": len(fresh_events),
            "fresh_event_labels": [str(e.get("label") or "") for e in fresh_events if e.get("label")],
            "consumed_count": int(ctx.get("consumed_total_count") or 0),
            "rest_hint": str(ctx.get("rest_hint") or "unknown"),
            "rest_suppressed": bool(ctx.get("rest_suppressed")),
            "is_stale": bool(ctx.get("is_stale")),
        }

    @staticmethod
    def _build_health_log_meta(
        health_ctx: Optional[Dict[str, Any]],
        consumed_fps: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not health_ctx or not health_ctx.get("enabled"):
            return None
        fresh_events = list(health_ctx.get("fresh_events") or [])
        return {
            "loaded": bool(health_ctx.get("ok")),
            "status": str(health_ctx.get("status") or ""),
            "reason": str(health_ctx.get("reason") or ""),
            "sync_age_label": str(health_ctx.get("sync_age_label") or ""),
            "snapshot_age_min": health_ctx.get("snapshot_age_min"),
            "metric_count": int(health_ctx.get("metric_count") or 0),
            "is_stale": bool(health_ctx.get("is_stale")),
            "rest_hint": str(health_ctx.get("rest_hint") or "unknown"),
            "rest_suppressed": bool(health_ctx.get("rest_suppressed")),
            "fresh_events": [str(e.get("label") or "") for e in fresh_events if e.get("label")],
            "fresh_fingerprints": [str(e.get("fingerprint") or "") for e in fresh_events if e.get("fingerprint")],
            "consumed_fingerprints": list(consumed_fps or []),
        }

    @staticmethod
    def _resolve_matched_health_events(
        decision: Dict[str, Any],
        health_ctx: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        if not health_ctx or not health_ctx.get("ok"):
            return []
        fresh = list(health_ctx.get("fresh_events") or [])
        if not fresh:
            return []
        raw_fp = str(decision.get("health_fingerprint") or "").strip()
        if raw_fp:
            matched = [ev for ev in fresh if str(ev.get("fingerprint") or "").strip() == raw_fp]
            if matched:
                return matched[:1]
        if str(decision.get("topic_category") or "").strip() == "health_care":
            return fresh[:2]
        return []

    def _apply_decision_guards(
        self,
        decision: Dict[str, Any],
        overview: Dict[str, Any],
        now: datetime,
        health_ctx: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """保留未到点定时任务不提前剧透及无新鲜健康事件禁止 health_care 的安全底线。"""
        guarded = dict(decision)
        topic_cat = str(guarded.get("topic_category", "")).strip()
        if guarded.get("should_reach_out") and topic_cat == "daily_task_nudge":
            actionable, _ = self.manager.classify_pending_daily_tasks(overview.get("daily_tasks", []), now)
            if not actionable:
                guarded["should_reach_out"] = False
                prev_reason = str(guarded.get("reason", "") or "").strip()
                guarded["reason"] = (
                    f"{prev_reason}｜已拦截：当前无已到点或全天弹性待打卡任务"
                    if prev_reason
                    else "已拦截：当前无已到点或全天弹性待打卡任务"
                )
                guarded["verdict_explain"] = (
                    "虽然判断模型偏向发起每日任务提醒，但代码核对当前没有全天弹性或已过点的未打卡任务（定时任务未到点前交给本地闹钟），已硬性拦截防提前催促。"
                )
        if guarded.get("should_reach_out") and topic_cat == "health_care":
            has_health_data = bool(
                health_ctx and health_ctx.get("ok") and health_ctx.get("has_health_data")
            )
            if not has_health_data:
                guarded["should_reach_out"] = False
                prev_reason = str(guarded.get("reason", "") or "").strip()
                guarded["reason"] = (
                    f"{prev_reason}｜已拦截：当前无有效健康快照数据"
                    if prev_reason
                    else "已拦截：当前无有效健康快照数据"
                )
                guarded["verdict_explain"] = (
                    "虽然判断模型偏向发起健康关心 (health_care)，但代码核对当前未读取到有效的健康快照数据（未启用/未锁定/缺失/过期），已硬性拦截防幻觉搭话。"
                )
        return guarded

    def _prepare_jev_sentinel_context_sync(self, now: datetime) -> Optional[Dict[str, Any]]:
        settings = self.storage.get_runtime_settings(self.plugin_config)
        if not settings.get("enable_jev_sentinel", True):
            return None

        resolved = self.resolve_jev_endpoint()
        if not resolved.get("configured"):
            return None

        now_ts = now.timestamp()
        interval_sec = max(1, int(settings.get("jev_check_interval_min", 45) or 45)) * 60
        session_state = self.storage.get_session_state()
        last_check_ts = float(session_state.get("last_jev_check_ts", 0.0) or 0.0)
        if last_check_ts > 0 and (now_ts - last_check_ts) < interval_sec:
            return None

        # 第一级：物理门控（休眠 / 上课 / 常规冷却 / 未回复防连环轰炸）
        target_umo = self.storage.get_target_umo()
        if not target_umo:
            return None

        if self.manager.is_in_quiet_hours(settings.get("quiet_hours", ""), now):
            return None

        if settings.get("pause_jev_during_busy", True):
            busy_item = self.manager.get_ongoing_busy_item(now=now)
            if busy_item is not None:
                logger.debug(
                    f"[astrbot_plugin_mindful_mate] 当前正在进行《{busy_item.get('title')}》，暂停决策模型主动搭话。"
                )
                return None

        cooldown_hours = max(0.0, float(settings.get("chat_cooldown_hours", 3.0) or 3.0))
        cooldown_sec = cooldown_hours * 3600.0
        last_chat_ts = float(session_state.get("last_chat_ts", 0.0) or 0.0)
        last_proactive_ts = float(session_state.get("last_proactive_ts", 0.0) or 0.0)
        if last_chat_ts <= 0 or (now_ts - last_chat_ts) < cooldown_sec:
            return None
        if last_proactive_ts > 0:
            if last_proactive_ts > last_chat_ts:
                unanswered_cooldown = self._compute_unanswered_cooldown_sec(cooldown_hours)
                if (now_ts - last_proactive_ts) < unanswered_cooldown:
                    return None
            elif (now_ts - last_proactive_ts) < cooldown_sec:
                return None

        today_str = now.strftime("%Y-%m-%d")
        max_daily = min(20, max(0, int(settings.get("max_daily_proactive", 0) or 0)))
        if max_daily > 0 and self.storage.get_daily_soft_proactive_count(today_str) >= max_daily:
            return None

        self.storage.mark_jev_checked(now_ts)
        overview = self.manager.get_today_overview(base_dt=now)
        cared_keys = self._load_today_cared_keys_sync(today_str)
        interval_min = max(1, int(settings.get("jev_check_interval_min", 45) or 45))
        just_finished_window_min = self._compute_just_finished_window_min(interval_min)
        last_interaction_ts = max(last_chat_ts, last_proactive_ts)
        silence_minutes = max(0, int((now_ts - last_chat_ts) // 60))
        health_ctx = self._load_health_context_sync(settings, session_state, now)
        return {
            "settings": settings,
            "resolved": resolved,
            "target_umo": target_umo,
            "overview": overview,
            "silence_hours": round((now_ts - last_chat_ts) / 3600.0, 1),
            "silence_minutes": silence_minutes,
            "threshold": float(settings.get("jev_threshold", 0.65) or 0.65),
            "just_finished_window_min": just_finished_window_min,
            "last_interaction_ts": last_interaction_ts,
            "last_chat_ts": last_chat_ts,
            "last_proactive_ts": last_proactive_ts,
            "cared_keys": cared_keys,
            "fresh_care_keys": self._collect_fresh_finished_care_keys(
                overview, now, just_finished_window_min, last_interaction_ts, cared_keys=cared_keys
            ),
            "timeout_sec": min(180, max(5, int(settings.get("jev_timeout_sec", 25) or 25))),
            "context_turns": min(20, max(1, int(settings.get("jev_context_turns", 4) or 4))),
            "health_ctx": health_ctx,
        }

    async def _check_jev_sentinel(self, now: datetime) -> bool:
        prep = await asyncio.to_thread(self._prepare_jev_sentinel_context_sync, now)
        if not prep:
            return False

        resolved = prep["resolved"]
        target_umo = prep["target_umo"]
        overview = prep["overview"]
        silence_hours = prep["silence_hours"]
        silence_minutes = prep["silence_minutes"]
        threshold = prep["threshold"]
        just_finished_window_min = prep["just_finished_window_min"]
        last_interaction_ts = prep["last_interaction_ts"]
        cared_keys = prep["cared_keys"]
        fresh_care_keys = prep["fresh_care_keys"]
        timeout_sec = prep["timeout_sec"]
        context_turns = prep["context_turns"]
        health_ctx = prep.get("health_ctx") or {}

        # 前置防打扰拦截：开启休息增强且 rest_hint == likely_resting 时直接跳过决策模型调用（零 Token）
        if health_ctx.get("rest_suppressed"):
            rest_log: Dict[str, Any] = {
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "should_reach_out": False,
                "probability": None,
                "topic_category": "dnd_resting",
                "skip_reason": "health_rest_dnd",
                "skip_reason_cn": SKIP_REASON_MAP["health_rest_dnd"],
                "reason": "健康快照提示当前可能正在休息 (likely_resting)，前置防打扰拦截",
                "verdict_explain": "已开启休息状态防打扰增强，健康快照 rest_hint=likely_resting，前置拦截本次巡检（未调用决策模型），保护休息。",
                "topic_hint": "",
                "protocol": "health_rest_dnd",
                "mode": resolved.get("source", resolved.get("mode")),
            }
            h_meta = self._build_health_log_meta(health_ctx)
            if h_meta is not None:
                rest_log["health_meta"] = h_meta
            await asyncio.to_thread(self.storage.append_jev_log, rest_log)
            logger.debug("[astrbot_plugin_mindful_mate] 健康快照提示 likely_resting，已前置防打扰拦截本次轨道 B 巡检。")
            return False

        # 第二级：三桶人话快照 + 决策模型单一裁决
        recent_turns = await self._load_recent_dialogue(target_umo, max_messages=context_turns * 2)
        status_card = self._build_jev_status_card(
            now,
            silence_hours,
            overview,
            recent_turns,
            just_finished_window_min=just_finished_window_min,
            last_interaction_ts=last_interaction_ts,
            context_turns=context_turns,
            silence_minutes=silence_minutes,
            cared_keys=cared_keys,
            last_chat_ts=prep["last_chat_ts"],
            last_proactive_ts=prep["last_proactive_ts"],
            health_ctx=health_ctx,
        )
        decision = await self._evaluate_decision(
            resolved,
            status_card,
            target_umo,
            threshold,
            timeout_sec=timeout_sec,
        )
        decision = self._apply_decision_guards(decision, overview, now, health_ctx=health_ctx)

        should = bool(decision.get("should_reach_out"))
        inner_thought = str(decision.get("inner_thought") or "").strip()
        log_entry: Dict[str, Any] = {
            "time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "should_reach_out": should,
            "probability": decision.get("probability"),
            "topic_category": decision.get("topic_category", ""),
            "skip_reason": decision.get("skip_reason", ""),
            "skip_reason_cn": decision.get("skip_reason_cn", ""),
            "score": decision.get("score"),
            "reason": str(decision.get("reason", ""))[:200],
            "verdict_explain": str(decision.get("verdict_explain") or decision.get("reason") or "")[:360],
            "topic_hint": str(decision.get("topic_hint", ""))[:90],
            "inner_thought": inner_thought[:360] if inner_thought else "",
            "protocol": decision.get("protocol", resolved.get("protocol")),
            "mode": resolved.get("source", resolved.get("mode")),
            "parse_error": bool(decision.get("parse_error")),
            "truncated": bool(decision.get("truncated")),
            "status_card": str(status_card or "")[:4000],
        }
        health_meta = self._build_health_log_meta(health_ctx)
        if health_meta is not None:
            log_entry["health_meta"] = health_meta

        if not should:
            await asyncio.to_thread(self.storage.append_jev_log, log_entry)
            logger.debug(f"[astrbot_plugin_mindful_mate] 决策模型暂不打扰: {log_entry['verdict_explain']}")
            return False

        matched_health_events = self._resolve_matched_health_events(decision, health_ctx)
        use_health_wakeup = bool(
            matched_health_events
            or (
                str(decision.get("topic_category") or "").strip() == "health_care"
                and health_ctx.get("ok")
                and health_ctx.get("has_health_data")
            )
        )
        health_guidance = (
            self.health_loader.build_wakeup_health_guidance(health_ctx, matched_health_events)
            if use_health_wakeup
            else ""
        )
        topic_hint = str(decision.get("topic_hint") or decision.get("reason") or "").strip()
        thought_part = f"内心权衡：{inner_thought}；" if inner_thought else ""
        reason = (
            f"主动关怀陪伴触发：距离上次聊天已过去 {_format_duration_cn(silence_minutes)}。"
            f"{thought_part}建议切入点：{topic_hint or '结合眼下鲜活事件、待办或近期对话自然问候'}。"
            f"请完全以你自己的角色口吻自然发消息，不要提及系统、哨兵或提示词。"
            f"{health_guidance}"
        )
        res = await self._wake_and_send(umo=target_umo, reason=reason, trigger_type="jev_proactive")
        if res.get("ok"):
            today_str = now.strftime("%Y-%m-%d")
            await asyncio.to_thread(self.storage.increment_daily_soft_proactive_count, today_str)
            full_txt = str(res.get("preview", ""))
            log_entry["sent_preview"] = full_txt[:160]
            log_entry["sent_full"] = full_txt
            if res.get("wakeup_engine"):
                log_entry["wakeup_engine"] = res["wakeup_engine"]
            topic_cat = str(decision.get("topic_category") or "").strip()
            if fresh_care_keys and topic_cat in ("just_finished", ""):
                def _mark_care_done():
                    for ck in fresh_care_keys:
                        self.storage.mark_triggered(ck, today_str, now.timestamp())
                await asyncio.to_thread(_mark_care_done)
            if matched_health_events:
                await asyncio.to_thread(
                    self.storage.mark_health_events_consumed,
                    matched_health_events,
                    now.timestamp(),
                )
                if "health_meta" in log_entry and isinstance(log_entry["health_meta"], dict):
                    log_entry["health_meta"]["consumed_fingerprints"] = [
                        str(e.get("fingerprint") or "") for e in matched_health_events if e.get("fingerprint")
                    ]
        await asyncio.to_thread(self.storage.append_jev_log, log_entry)
        return bool(res.get("ok"))

    def _inspect_sentinel_preflight(
        self,
        settings: Dict[str, Any],
        session_state: Dict[str, Any],
        target_umo: str,
        cur_dt: datetime,
        health_ctx: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """检查真实后台巡检是否会被前置物理门控拦截，供试测卡片清晰提示。"""
        reasons: List[str] = []
        if not settings.get("enable_proactive_reminder", False):
            reasons.append("主动后台引擎未开启")
        if not settings.get("enable_jev_sentinel", True):
            reasons.append("决策哨兵未启用")
        if not target_umo:
            reasons.append("尚未绑定目标私聊会话")
        if self.manager.is_in_quiet_hours(settings.get("quiet_hours", ""), cur_dt):
            reasons.append("当前处于免打扰时段")
        if settings.get("pause_jev_during_busy", True):
            busy_item = self.manager.get_ongoing_busy_item(now=cur_dt)
            if busy_item is not None:
                reasons.append(f"当前正在进行《{busy_item.get('title', '安排')}》（忙碌暂停中）")
        if health_ctx and health_ctx.get("rest_suppressed"):
            reasons.append("健康快照提示当前可能正在休息 (likely_resting)，后台真实巡检将前置防打扰拦截")

        cooldown_hours = max(0.0, float(settings.get("chat_cooldown_hours", 3.0) or 3.0))
        cooldown_sec = cooldown_hours * 3600.0
        now_ts = cur_dt.timestamp()
        last_chat_ts = float(session_state.get("last_chat_ts", 0.0) or 0.0)
        last_proactive_ts = float(session_state.get("last_proactive_ts", 0.0) or 0.0)

        silence_minutes: Optional[int] = None
        if last_chat_ts <= 0:
            reasons.append("尚无目标私聊活跃记录")
        else:
            chat_elapsed = max(0.0, now_ts - last_chat_ts)
            silence_minutes = int(chat_elapsed // 60)
            if chat_elapsed < cooldown_sec:
                remain_min = max(1, int((cooldown_sec - chat_elapsed + 59) // 60))
                reasons.append(
                    f"私聊沉默冷却中（距上次私聊 {silence_minutes} 分钟 < 设定 {cooldown_hours:g} 小时，约 {remain_min} 分钟后放行）"
                )

        if last_proactive_ts > 0:
            proactive_elapsed = max(0.0, now_ts - last_proactive_ts)
            p_elapsed_min = int(proactive_elapsed // 60)
            if last_proactive_ts > last_chat_ts:
                unanswered_sec = self._compute_unanswered_cooldown_sec(cooldown_hours)
                unanswered_hours = round(unanswered_sec / 3600.0, 1)
                if proactive_elapsed < unanswered_sec:
                    p_remain_min = max(1, int((unanswered_sec - proactive_elapsed + 59) // 60))
                    reasons.append(
                        f"未回复防轰炸冷却中（上次主动发消息后对方尚未回复，已过 {p_elapsed_min} 分钟 < 防轰炸冷却 {unanswered_hours:g} 小时，约 {p_remain_min} 分钟后放行）"
                    )
            elif proactive_elapsed < cooldown_sec:
                p_remain_min = max(1, int((cooldown_sec - proactive_elapsed + 59) // 60))
                reasons.append(
                    f"主动搭话冷却中（距上次主动发消息 {p_elapsed_min} 分钟 < 设定 {cooldown_hours:g} 小时，约 {p_remain_min} 分钟后放行）"
                )

        max_daily = min(20, max(0, int(settings.get("max_daily_proactive", 0) or 0)))
        if max_daily > 0:
            cur_today = cur_dt.strftime("%Y-%m-%d")
            sent_cnt = self.storage.get_daily_soft_proactive_count(cur_today)
            if sent_cnt >= max_daily:
                reasons.append(f"已达今日主动搭话上限（今日已发 {sent_cnt}/{max_daily} 次，明日自动重置）")

        return {
            "would_block": bool(reasons),
            "reasons": reasons,
            "summary": "；".join(reasons) if reasons else "满足全部前置条件，后台真实巡检将会正常评估",
            "silence_minutes": silence_minutes,
            "cooldown_hours": cooldown_hours,
        }

    async def test_jev_decision(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """侧边栏「立即测一次判别打分」干跑接口：忽略冷却与免打扰，直接返回决策模型的概率打分与话题选择，不发消息。"""
        cur_dt = now or datetime.now()
        today_str = cur_dt.strftime("%Y-%m-%d")

        def _prepare_test_sync():
            st = self.storage.get_runtime_settings(self.plugin_config)
            resv = self.resolve_jev_endpoint()
            t_umo = self.storage.get_target_umo()
            ss = self.storage.get_session_state()
            ov = self.manager.get_today_overview(base_dt=cur_dt)
            h_ctx = self._load_health_context_sync(st, ss, cur_dt)
            pf = self._inspect_sentinel_preflight(st, ss, t_umo, cur_dt, health_ctx=h_ctx)
            ck = self._load_today_cared_keys_sync(today_str)
            return st, resv, t_umo, ss, ov, pf, ck, h_ctx

        settings, resolved, target_umo, session_state, overview, preflight, cared_keys, health_ctx = await asyncio.to_thread(
            _prepare_test_sync
        )
        if not resolved.get("configured"):
            return {"ok": False, "message": resolved.get("source_label", "未配置决策模型")}

        last_chat_ts = float(session_state.get("last_chat_ts", 0.0) or 0.0)
        last_proactive_ts = float(session_state.get("last_proactive_ts", 0.0) or 0.0)
        last_interaction_ts = max(last_chat_ts, last_proactive_ts)
        silence_minutes = max(0, int((cur_dt.timestamp() - last_chat_ts) // 60)) if last_chat_ts > 0 else 0
        silence_hours = round((cur_dt.timestamp() - last_chat_ts) / 3600.0, 1) if last_chat_ts > 0 else 0.0
        context_turns = min(20, max(1, int(settings.get("jev_context_turns", 4) or 4)))
        recent_turns = await self._load_recent_dialogue(target_umo, max_messages=context_turns * 2) if target_umo else []
        threshold = float(settings.get("jev_threshold", 0.65) or 0.65)
        interval_min = max(1, int(settings.get("jev_check_interval_min", 45) or 45))
        just_finished_window_min = self._compute_just_finished_window_min(interval_min)
        timeout_sec = min(180, max(5, int(settings.get("jev_timeout_sec", 25) or 25)))

        status_card = self._build_jev_status_card(
            cur_dt,
            silence_hours,
            overview,
            recent_turns,
            just_finished_window_min=just_finished_window_min,
            last_interaction_ts=last_interaction_ts,
            context_turns=context_turns,
            silence_minutes=silence_minutes,
            cared_keys=cared_keys,
            last_chat_ts=last_chat_ts,
            last_proactive_ts=last_proactive_ts,
            health_ctx=health_ctx,
        )
        t0 = time.monotonic()
        decision = await self._evaluate_decision(
            resolved,
            status_card,
            target_umo or "test",
            threshold,
            timeout_sec=timeout_sec,
        )
        decision = self._apply_decision_guards(decision, overview, cur_dt, health_ctx=health_ctx)
        latency_ms = int((time.monotonic() - t0) * 1000)

        return {
            "ok": True,
            "source_label": resolved.get("source_label", ""),
            "protocol": decision.get("protocol", resolved.get("protocol")),
            "model": resolved.get("model", ""),
            "threshold": threshold,
            "should_reach_out": bool(decision.get("should_reach_out")),
            "probability": decision.get("probability"),
            "topic_category": decision.get("topic_category", ""),
            "skip_reason": decision.get("skip_reason", ""),
            "skip_reason_cn": decision.get("skip_reason_cn", ""),
            "topic_hint": decision.get("topic_hint", ""),
            "inner_thought": decision.get("inner_thought", ""),
            "score": decision.get("score"),
            "reason": decision.get("reason", ""),
            "verdict_explain": decision.get("verdict_explain") or decision.get("reason", ""),
            "latency_ms": latency_ms,
            "parse_error": bool(decision.get("parse_error")),
            "truncated": bool(decision.get("truncated")),
            "preflight": preflight,
            "status_card": status_card,
            "recent_turns_count": len(recent_turns),
            "context_turns": context_turns,
            "target_umo": target_umo or "",
            "health_meta": self._build_health_log_meta(health_ctx),
        }

    def _build_jev_status_card(
        self,
        now: datetime,
        silence_hours: float,
        overview: Dict[str, Any],
        recent_turns: List[Dict[str, Any]],
        just_finished_window_min: int = 60,
        last_interaction_ts: float = 0.0,
        context_turns: int = 4,
        silence_minutes: Optional[int] = None,
        cared_keys: Optional[Set[str]] = None,
        last_chat_ts: float = 0.0,
        last_proactive_ts: float = 0.0,
        health_ctx: Optional[Dict[str, Any]] = None,
    ) -> str:
        eff_silence_min = (
            max(0, int(silence_minutes))
            if silence_minutes is not None
            else max(0, int(round(float(silence_hours or 0.0) * 60)))
        )
        silence_txt = _format_duration_cn(eff_silence_min)

        last_turn = recent_turns[-1] if recent_turns else {}
        is_unanswered_proactive = (
            (last_proactive_ts > 0 and last_proactive_ts > last_chat_ts)
            or (last_turn.get("role") == "assistant" and last_turn.get("is_proactive"))
        )
        if is_unanswered_proactive:
            ending_state_txt = "上一条消息是你主动发起的，对方至今尚未回复（谨防连环追问）"
        elif last_turn.get("role") == "assistant":
            ending_state_txt = "最后发言方：assistant（你上次自然接话/回复后，对方未再开口，属于自然收尾）"
        elif last_turn.get("role") == "user":
            ending_state_txt = "最后发言方：user（对方刚发完话或结束对话）"
        else:
            ending_state_txt = "暂无近期对话收尾记录"

        fresh_items: List[str] = []
        earlier_items: List[str] = []
        upcoming_items: List[str] = []

        all_items = list(overview.get("courses", [])) + list(overview.get("today_schedules", []))
        for item in all_items:
            kind_lbl = "课程" if item.get("kind") == "course" else "日程"
            t_start = str(item.get("start_time") or "").strip()
            t_end = str(item.get("effective_end_time") or item.get("end_time") or "").strip()
            if t_start and t_start != "00:00":
                time_range = f"{t_start}-{t_end}" if t_end and t_end != "00:00" else t_start
            else:
                time_range = "全天"
            note_txt = f"（备注：{item['note']}）" if item.get("note") else ""
            title_head = f"[{kind_lbl}] {time_range} {item.get('title', '')}"
            status = item.get("status")

            if status == "cancelled":
                earlier_items.append(f"- {title_head}：今日已停课{note_txt}")
            elif status in ("ended", "done"):
                raw_since = item.get("minutes_since_end")
                if isinstance(raw_since, (int, float)) and int(raw_since) >= 0:
                    since_end = int(raw_since)
                    if self._is_item_freshly_finished(
                        item, now, just_finished_window_min, last_interaction_ts, cared_keys=cared_keys
                    ):
                        end_clock = f"于 {t_end} 结束，" if t_end and t_end != "00:00" else "已结束，"
                        fresh_items.append(
                            f"- {title_head}：{end_clock}距今 {since_end} 分钟，结束后双方尚未互动{note_txt}"
                        )
                    else:
                        if cared_keys and self._event_care_dedup_key(item) in cared_keys:
                            why = "已关怀过，勿重复问候"
                        elif since_end <= just_finished_window_min and last_interaction_ts > 0:
                            why = f"已结束 {_format_duration_cn(since_end)}，且结束之后双方已有互动，勿旧事重提"
                        else:
                            why = f"已结束 {_format_duration_cn(since_end)}（已过寒暄时效）"
                        earlier_items.append(f"- {title_head}：{why}{note_txt}")
                else:
                    lbl = item.get("status_label") or "已结束/已完成"
                    earlier_items.append(f"- {title_head}：{lbl}（已过时效）{note_txt}")
            else:
                phase_lbl = str(item.get("status_label") or "").strip() or "后续安排"
                upcoming_items.append(f"- {title_head} [{phase_lbl}]{note_txt}")

        fresh_txt = "\n".join(fresh_items) if fresh_items else "无"
        earlier_txt = "\n".join(earlier_items) if earlier_items else "无"
        upcoming_txt = "\n".join(upcoming_items) if upcoming_items else "无"

        daily_tasks = overview.get("daily_tasks", [])
        if daily_tasks:
            done_cnt = sum(1 for t in daily_tasks if t.get("done_today"))
            actionable_daily, future_daily = self.manager.classify_pending_daily_tasks(daily_tasks, now)
            cur_min = now.hour * 60 + now.minute
            pend_parts = []
            for t in actionable_daily[:4]:
                t_str = str(t.get("time") or "").strip()
                if t_str:
                    hh, mm = map(int, t_str.split(":"))
                    t_mode = f"已过点{t_str}" if cur_min >= (hh * 60 + mm) else f"临近{t_str}"
                else:
                    t_mode = "弹性"
                rep = t.get("repeat_label", "每天")
                extra = []
                if t.get("checklist_total"):
                    extra.append(f"子项{t.get('checklist_done_count', 0)}/{t['checklist_total']}")
                if t.get("description"):
                    extra.append(str(t["description"])[:40])
                extra_txt = f",{'·'.join(extra)}" if extra else ""
                pend_parts.append(f"{t['title']}({rep}·{t_mode},已坚持{t.get('streak', 0)}次{extra_txt})")
            fut_note = (
                f"（另有 {len(future_daily)} 项定时任务尚未到点，到点由本地闹钟提醒，切勿提前提及或催促）"
                if future_daily
                else ""
            )
            if pend_parts:
                daily_txt = f"完成 {done_cnt}/{len(daily_tasks)}｜当下待打卡：{'；'.join(pend_parts)}{fut_note}"
            elif future_daily:
                daily_txt = f"完成 {done_cnt}/{len(daily_tasks)}｜当下待打卡：无{fut_note}"
            else:
                daily_txt = f"完成 {done_cnt}/{len(daily_tasks)}｜今日全部完成"
        else:
            daily_txt = "今日无周期任务"

        memo_txt = "；".join(
            f"{'📌' if m.get('pinned') else ''}{m['content']}" for m in overview.get("memos", [])[:5]
        ) or "无未完成备忘"
        ddl_list = [x for x in (overview.get("countdown_items") or []) if 0 < int(x.get("days_left", -1)) <= 14]
        ddl_line = ""
        if ddl_list:
            ddl_str = "；".join(f"{x['title']}（{x['date']}，剩 {x['days_left']} 天）" for x in ddl_list[:3])
            ddl_line = f"- 近期重要日程/DDL 倒计时：{ddl_str}\n"
        eff_turns = min(20, max(1, int(context_turns or 4)))
        visible_turns = recent_turns[-(eff_turns * 2) :]
        formatted_turns: List[str] = []
        for t in visible_turns:
            role_lbl = "assistant(上次主动发过)" if t.get("is_proactive") else str(t.get("role", "user"))
            time_prefix = f"[{t['time']}] " if t.get("time") else ""
            formatted_turns.append(f"- {time_prefix}{role_lbl}: {t.get('content', '')}")
        turns_txt = "\n".join(formatted_turns) if formatted_turns else "（暂无近期对话记录）"
        health_section = self.health_loader.build_status_card_section(
            health_ctx,
            rest_dnd_enabled=bool((health_ctx or {}).get("rest_dnd_enabled", True)),
        )
        health_block = f"{health_section}\n\n" if health_section else ""
        return (
            f"【此刻状态】\n"
            f"- 当前时间：{now.strftime('%Y-%m-%d %H:%M')}（{overview.get('weekday', '')}，第{overview.get('week_num', 1)}周）\n"
            f"- 距上次私聊沉默时长：{silence_txt}\n"
            f"- 对话收尾状态：{ending_state_txt}\n\n"
            f"【眼下鲜活的事件（可作为自然搭话由头）】\n{fresh_txt}\n\n"
            f"【今天更早结束的事（已过寒暄时效，仅作背景记忆，严禁当成刚发生来问候）】\n{earlier_txt}\n\n"
            f"【今日后续安排（尚未到点或进行中，到点自有本地闹钟，此刻勿提前催促）】\n{upcoming_txt}\n\n"
            f"【每日任务打卡与备忘录】\n"
            f"- 每日任务：{daily_txt}\n"
            f"{ddl_line}"
            f"- 未完成备忘：{memo_txt}\n\n"
            f"{health_block}"
            f"【最近真实对话（最多 {eff_turns} 轮）】\n{turns_txt}"
        )

    @staticmethod
    def _build_verdict_explain(
        should: bool,
        prob: float,
        threshold: float,
        topic_cat: str,
        skip_reason: str = "",
        skip_reason_cn: str = "",
    ) -> str:
        prob_str = _format_prob_for_threshold(prob, threshold)
        if should:
            hint_desc = TOPIC_HINT_MAP.get(topic_cat, "")
            return (
                f"搭话概率 {prob_str} ≥ 阈值 {threshold:.2f}，且方向为「{topic_cat or 'natural'}」（{hint_desc or '适合自然搭话'}），放行发送。"
            )
        safe_skip_cn = "" if skip_reason == "ok_to_reach_out" else (skip_reason_cn or SKIP_REASON_MAP.get(skip_reason, ""))
        if _is_dnd_category(topic_cat):
            detail = (
                DND_REASON_MAP.get(topic_cat, "")
                if topic_cat != "do_not_disturb"
                else (safe_skip_cn or DND_REASON_MAP["do_not_disturb"])
            )
            if prob >= threshold:
                return (
                    f"虽然搭话概率 {prob_str} ≥ 阈值 {threshold:.2f}，但判断模型在方向选择中判定「请勿打扰 ({topic_cat})」"
                    f"（{detail}），安全一票否决优先拦截。"
                )
            return f"搭话概率 {prob_str} < 阈值 {threshold:.2f}，且判定「请勿打扰 ({topic_cat})」（{detail}），暂不发送。"
        if safe_skip_cn:
            return f"搭话概率 {prob_str} < 阈值 {threshold:.2f}（{safe_skip_cn}），暂不发消息。"
        if topic_cat:
            return f"搭话概率 {prob_str} 未达到设定阈值 {threshold:.2f}（意向方向：{topic_cat}），暂不发消息。"
        return f"搭话概率 {prob_str} 未达到设定阈值 {threshold:.2f}，暂不发消息。"

    @staticmethod
    def _decision_question_specs() -> Dict[str, Dict[str, Any]]:
        return {
            "should_reach_out": {
                "instructions": (
                    "Look at 【此刻状态】, 【眼下鲜活的事件】, 【今天更早结束的事】, 【每日任务打卡与备忘录】, optional 【近期健康状态】 and 【最近真实对话】. "
                    "Would a considerate, natural companion reach out lightly right now? "
                    "Notice: events under 【今天更早结束的事】 are ALREADY outdated background only (never treat them as just finished); "
                    "if 【近期健康状态】 is present, use all latest health metrics (sleep, stress, heart rate, steps, workout) and any highlighted events together with schedule/chat to judge whether gentle care is genuinely natural — do NOT force awkward checkup chatter on ordinary vitals or repeat already-cared events; "
                    "items in 【眼下鲜活的事件】, open recent chat threads, unchecked actionable tasks, or meaningful health observations justify reaching out."
                ),
            },
            "topic_category": {
                "instructions": "Pick ONE primary action or do-not-disturb reason that best fits right now:",
                "criteria": {
                    "just_finished": "There is an explicit item listed under 【眼下鲜活的事件】 that ended recently without post-event chat yet.",
                    "health_care": "When 【近期健康状态】 is present and the latest health metrics (sleep, stress, activity, heart rate, workout) or highlighted events combined with current context genuinely warrant warm, natural care right now; NEVER repeat already-cared events or force awkward metric readouts.",
                    "upcoming_care": "An upcoming schedule in 【今日后续安排】 with emotional note or important preparation is approaching.",
                    "daily_task_nudge": "There is at least one all-day flexible or already-due/overdue unchecked daily task listed under 当下待打卡 (never for future timed tasks).",
                    "memo_followup": "There are unfinished casual memos suitable to mention lightly.",
                    "unfinished_thread": "Recent dialogue ended with an open emotional thread, ongoing plan, or unfinished topic worth gently following up after sufficient silence.",
                    "casual_checkin": "Long enough silence and relaxed/free context (including weekends or empty schedule days) for a warm casual greeting or checking in on recent chat topics.",
                    "dnd_resting": "Do NOT disturb: user is likely sleeping, resting, showering, or in a private wind-down period.",
                    "dnd_busy": "Do NOT disturb: user is currently in class, doing an experiment, or focused on work.",
                    "dnd_just_chatted": "Do NOT disturb: user just chatted very recently, wrapped up naturally without enough silence, or last message was already an unanswered proactive ping.",
                    "dnd_no_topic": "Do NOT disturb: 【眼下鲜活的事件】 is empty and context shows no natural need to interrupt right now.",
                },
            },
            "appropriateness": {
                "instructions": "Rate how natural and non-intrusive reaching out right now feels.",
                "criteria": [
                    "Very intrusive or awkward",
                    "Slightly premature",
                    "Natural and friendly",
                    "Ideal moment to reach out",
                ],
            },
        }

    @staticmethod
    def _parse_systemone_response(
        data: Dict[str, Any], threshold: float, protocol: str = "systemone"
    ) -> Dict[str, Any]:
        """解析 SystemOne / AstrBot 原生 DecisionService 结构化概率输出。"""
        answers_raw = data.get("answers") if isinstance(data, dict) else getattr(data, "answers", None)
        if answers_raw is None and isinstance(data, dict):
            answers_raw = data
        answers: Dict[str, Dict[str, Any]] = {}
        if isinstance(answers_raw, dict):
            for k, v in answers_raw.items():
                if isinstance(v, dict):
                    answers[str(k)] = v
                elif v is not None:
                    answers[str(k)] = {
                        "probability": getattr(v, "probability", None),
                        "noul": getattr(v, "noul", None),
                        "choice": getattr(v, "choice", None),
                        "score": getattr(v, "score", None),
                    }
        elif isinstance(answers_raw, list):
            for item in answers_raw:
                if isinstance(item, dict) and item.get("name"):
                    answers[str(item["name"])] = item

        noul_ans = answers.get("should_reach_out", {})
        prob_raw = noul_ans.get("noul")
        if prob_raw is None:
            prob_raw = noul_ans.get("probability")
        try:
            prob = round(float(prob_raw), 4)
        except (TypeError, ValueError):
            prob = 0.0

        choice_ans = answers.get("topic_category", {})
        topic_cat = str(choice_ans.get("choice") or "").strip()
        is_dnd = _is_dnd_category(topic_cat)
        if is_dnd and topic_cat != "do_not_disturb":
            skip_reason = topic_cat
            skip_reason_cn = DND_REASON_MAP.get(topic_cat, "")
        else:
            skip_ans = answers.get("skip_reason", {})
            raw_skip = str(skip_ans.get("choice") or "").strip()
            if raw_skip == "ok_to_reach_out":
                skip_reason = ""
                skip_reason_cn = ""
            else:
                skip_reason = raw_skip
                skip_reason_cn = SKIP_REASON_MAP.get(raw_skip, "")
        score_ans = answers.get("appropriateness", {})
        score_val = score_ans.get("score")

        should = (prob >= threshold) and (not is_dnd)
        topic_hint = TOPIC_HINT_MAP.get(topic_cat, "")
        verdict_explain = ProactiveEngine._build_verdict_explain(
            should=should,
            prob=prob,
            threshold=threshold,
            topic_cat=topic_cat,
            skip_reason=skip_reason,
            skip_reason_cn=skip_reason_cn,
        )
        prob_str = _format_prob_for_threshold(prob, threshold)
        label_prefix = "AstrBot 决策" if protocol == "astrbot_decision" else "SystemOne"
        reason = f"{label_prefix} 概率={prob_str}(阈值{threshold:.2f})｜分类={topic_cat or '未知'}"
        if skip_reason_cn and not should:
            reason += f"｜{skip_reason_cn}"
        elif score_val is not None:
            reason += f"｜时机分={score_val}"

        return {
            "should_reach_out": should,
            "probability": prob,
            "topic_category": topic_cat,
            "skip_reason": skip_reason,
            "skip_reason_cn": skip_reason_cn,
            "score": score_val,
            "reason": reason,
            "verdict_explain": verdict_explain,
            "topic_hint": topic_hint,
            "protocol": protocol,
        }

    async def _call_native_decision(
        self,
        provider_id: str,
        status_card: str,
        threshold: float,
        timeout_sec: int = 25,
        fallback_http: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_timeout = min(180, max(5, int(timeout_sec or 25)))
        specs = self._decision_question_specs()
        try:
            from astrbot.api.provider import (
                DecisionBooleanQuestion,
                DecisionChoiceQuestion,
                DecisionScoreQuestion,
            )
        except Exception as imp_err:
            if fallback_http and fallback_http.get("api_base") and fallback_http.get("api_key"):
                logger.debug(f"[astrbot_plugin_mindful_mate] 未导出 DecisionQuestion 类型({imp_err})，回退直连 SystemOne")
                return await self._call_systemone(
                    api_base=fallback_http["api_base"],
                    api_key=fallback_http["api_key"],
                    model=fallback_http["model"],
                    status_card=status_card,
                    threshold=threshold,
                    timeout_sec=eff_timeout,
                )
            return {
                "should_reach_out": False,
                "probability": 0.0,
                "reason": f"AstrBot 原生决策类型不可用: {imp_err}",
                "topic_hint": "",
                "protocol": "astrbot_decision",
            }

        questions = {
            "should_reach_out": DecisionBooleanQuestion(instructions=specs["should_reach_out"]["instructions"]),
            "topic_category": DecisionChoiceQuestion(
                instructions=specs["topic_category"]["instructions"],
                criteria=specs["topic_category"]["criteria"],
            ),
            "appropriateness": DecisionScoreQuestion(
                instructions=specs["appropriateness"]["instructions"],
                criteria=specs["appropriateness"]["criteria"],
            ),
        }
        try:
            kwargs: Dict[str, Any] = {"questions": questions, "state": status_card}
            if provider_id:
                kwargs["provider_id"] = provider_id
            res = await asyncio.wait_for(self.context.decision.ask(**kwargs), timeout=eff_timeout)
            return self._parse_systemone_response(res, threshold, protocol="astrbot_decision")
        except asyncio.TimeoutError:
            msg = f"请求 AstrBot 原生决策模型超时（>{eff_timeout}s）"
            logger.warning(f"[astrbot_plugin_mindful_mate] {msg}")
            return {
                "should_reach_out": False,
                "probability": 0.0,
                "reason": msg,
                "topic_hint": "",
                "protocol": "astrbot_decision",
            }
        except Exception as e:
            if fallback_http and fallback_http.get("api_base") and fallback_http.get("api_key"):
                logger.debug(
                    f"[astrbot_plugin_mindful_mate] 原生 context.decision.ask({provider_id or 'default'}) 失败({e})，自动降级直连 SystemOne"
                )
                return await self._call_systemone(
                    api_base=fallback_http["api_base"],
                    api_key=fallback_http["api_key"],
                    model=fallback_http["model"],
                    status_card=status_card,
                    threshold=threshold,
                    timeout_sec=eff_timeout,
                )
            logger.warning(f"[astrbot_plugin_mindful_mate] 调用 AstrBot 原生决策模型失败: {e}")
            return {
                "should_reach_out": False,
                "probability": 0.0,
                "reason": str(e),
                "topic_hint": "",
                "protocol": "astrbot_decision",
            }

    async def _call_systemone(
        self,
        api_base: str,
        api_key: str,
        model: str,
        status_card: str,
        threshold: float,
        timeout_sec: int = 25,
    ) -> Dict[str, Any]:
        eff_timeout = min(180, max(5, int(timeout_sec or 25)))
        clean_base = api_base.rstrip("/")
        url = clean_base if clean_base.endswith("/systemone") else f"{clean_base}/systemone"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        specs = self._decision_question_specs()
        payload = {
            "model": model,
            "state": status_card,
            "questions": {
                "should_reach_out": {"type": "noul", **specs["should_reach_out"]},
                "topic_category": {"type": "choice", **specs["topic_category"]},
                "appropriateness": {"type": "score", **specs["appropriateness"]},
            },
        }
        try:
            session = await self._get_http_session()
            req_timeout = aiohttp.ClientTimeout(total=eff_timeout)
            async with session.post(url, headers=headers, json=payload, timeout=req_timeout) as resp:
                if resp.status >= 400:
                    err_txt = await resp.text()
                    logger.warning(f"[astrbot_plugin_mindful_mate] SystemOne 接口返回 {resp.status}: {err_txt[:200]}")
                    return {
                        "should_reach_out": False,
                        "probability": 0.0,
                        "reason": f"http_{resp.status}: {err_txt[:100]}",
                        "topic_hint": "",
                        "protocol": "systemone",
                    }
                data = await resp.json()
                return self._parse_systemone_response(data if isinstance(data, dict) else {}, threshold)
        except asyncio.TimeoutError:
            msg = f"请求决策模型超时（>{eff_timeout}s）"
            logger.warning(f"[astrbot_plugin_mindful_mate] {msg}")
            return {
                "should_reach_out": False,
                "probability": 0.0,
                "reason": msg,
                "topic_hint": "",
                "protocol": "systemone",
            }
        except Exception as e:
            logger.warning(f"[astrbot_plugin_mindful_mate] 调用 SystemOne 判断模型失败: {e}")
            return {
                "should_reach_out": False,
                "probability": 0.0,
                "reason": str(e),
                "topic_hint": "",
                "protocol": "systemone",
            }

    @staticmethod
    def _openai_judge_system_prompt() -> str:
        return (
            "你是一个有分寸感、真实体贴且不粘人的陪伴角色潜意识直觉器。现在你看了一眼当前状态快照、日程分桶与最近真实对话，请像真实的人类一样评估此刻主动发一条轻量消息的意愿分（0.00~1.00）。\n\n"
            "【重要认知澄清】\n"
            "- 【眼下鲜活的事件】仅统计用户录入过的课表或单次日程；周末或无课日显示“无”是完全正常的，**绝不代表不能发消息**。请同步结合【最近真实对话】中的生活线索（如去吃饭、洗澡、休息、打游戏、情绪或未完约定）与沉默时长综合判断。\n\n"
            "【适合主动开口的自然由头】\n"
            "1. 鲜活事件关怀（just_finished）：【眼下鲜活的事件】中明确列出了刚结束且尚未互动的课程或日程，适合结合备注顺口关心一句。\n"
            "2. 未完话题或生活线索（unfinished_thread）：对方上次提到具体生活动态（如去吃饭、洗澡、出门、睡一会儿）、带着情绪或“等会再聊/先去忙”收尾，且已安静了一段时间。\n"
            "3. 待办轻关心或日常问候（daily_task_nudge / memo_followup / upcoming_care / casual_checkin）：有「当下待打卡」且已到点/全天弹性任务或备忘，或沉默较久后的轻松问候。\n"
            "4. 健康状态轻关心（health_care）：当【近期健康状态】提供了最新完整健康数据时，请综合全部指标（今日活动、心率/压力、睡眠恢复、最近运动）与可选的 [重点变动事件]、当前日程和近期对话判断是否值得自然关心（例如睡得不够、压力偏高、运动完累不累、久坐没动等）；切忌像体检报告一样强行播报常规数字尬聊，已关心过的事件勿复读；若提示 likely_resting 则优先选 dnd_resting。\n\n"
            "【保持安静与勿扰原则（命中任一条应选 dnd_* 并给低分）】\n"
            "1. 不翻旧账：凡在【今天更早结束的事】里的课程/日程均已过时效或已互动过，绝不当成“刚结束”再追问。\n"
            "2. 不剧透：【今日后续安排】及“尚未到点”的定时任务自有本地闹钟提醒，绝不提前催促。\n"
            "3. 留白与分寸：刚聊完沉默不够久、对方正在休息/睡觉/忙碌，或上一条已是助手主动发且对方未回复时，应保持安静（选 dnd_just_chatted / dnd_resting / dnd_busy / dnd_no_topic）。\n\n"
            "【意愿分 willingness 标尺（0.00 ~ 1.00）】\n"
            "- 0.00 ~ 0.30：不宜打扰（刚聊完不久、对方可能正在休息/忙碌、上次主动消息未获回复、强行尬聊）\n"
            "- 0.35 ~ 0.55：略早或由头稍弱，倾向再等一会儿\n"
            "- 0.60 ~ 0.78：时机自然（沉默已够久，结合近期聊天生活线索或待办/备忘可自然接话或轻声关心）\n"
            "- 0.80 ~ 1.00：极佳时机（【眼下鲜活的事件】刚结束未互动、未消费新鲜健康事件值得关心、或有明显情绪/未完约定尾巴）\n\n"
            "【topic_category 严格只能从以下枚举中选一个】\n"
            "放行类：just_finished / health_care / unfinished_thread / daily_task_nudge / memo_followup / upcoming_care / casual_checkin\n"
            "勿扰类：dnd_resting / dnd_busy / dnd_just_chatted / dnd_no_topic\n\n"
            "严格只输出单个合法 JSON 对象（不要输出多余解释或 markdown 以外废话，简明扼要）：\n"
            '{"fresh_event_check": "核对【眼下鲜活的事件】是否有可聊项，无则写无", '
            '"inner_thought": "第一人称大白话写 1~2 句此刻真实的权衡想法", '
            '"willingness": 0.68, '
            '"topic_category": "unfinished_thread", '
            '"health_fingerprint": "仅当选择 health_care 时填写对应的 fingerprint，其余留空字符串", '
            '"should_send": true, '
            '"topic_hint": "若倾向发送则简述自然切入点；勿扰则留空字符串"}'
        )

    async def _call_openai_judge(
        self,
        api_base: str,
        api_key: str,
        model: str,
        status_card: str,
        threshold: float = 0.65,
        timeout_sec: int = 25,
    ) -> Dict[str, Any]:
        eff_timeout = min(180, max(5, int(timeout_sec or 25)))
        clean_base = api_base.rstrip("/")
        url = clean_base if clean_base.endswith("/chat/completions") else f"{clean_base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "temperature": 0.2,
            "max_tokens": 2048,
            "messages": [
                {"role": "system", "content": self._openai_judge_system_prompt()},
                {"role": "user", "content": status_card},
            ],
        }
        try:
            session = await self._get_http_session()
            req_timeout = aiohttp.ClientTimeout(total=eff_timeout)
            async with session.post(url, headers=headers, json=payload, timeout=req_timeout) as resp:
                if resp.status >= 400:
                    err_txt = await resp.text()
                    logger.warning(f"[astrbot_plugin_mindful_mate] 判断模型 Chat 接口返回 {resp.status}: {err_txt[:200]}")
                    return {"should_reach_out": False, "reason": f"http_{resp.status}", "protocol": "openai_chat"}
                data = await resp.json()
                choice0 = (data.get("choices") or [{}])[0]
                if not isinstance(choice0, dict):
                    choice0 = {}
                finish_reason = str(choice0.get("finish_reason") or "")
                msg = choice0.get("message") or {}
                if not isinstance(msg, dict):
                    msg = {}
                content = str(msg.get("content") or "")
                if not content.strip() and msg.get("reasoning_content"):
                    finish_reason = finish_reason or "length"
                parsed = _parse_jev_json(content, threshold=threshold, finish_reason=finish_reason)
                parsed["protocol"] = "openai_chat"
                return parsed
        except asyncio.TimeoutError:
            msg = f"请求决策模型超时（>{eff_timeout}s）"
            logger.warning(f"[astrbot_plugin_mindful_mate] {msg}")
            return {"should_reach_out": False, "reason": msg, "protocol": "openai_chat"}
        except Exception as e:
            logger.warning(f"[astrbot_plugin_mindful_mate] 调用判断模型失败: {e}")
            return {"should_reach_out": False, "reason": str(e), "protocol": "openai_chat"}

    async def _call_native_llm_judge(
        self,
        provider_id: str,
        status_card: str,
        threshold: float = 0.65,
        timeout_sec: int = 25,
        fallback_http: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_timeout = min(180, max(5, int(timeout_sec or 25)))
        try:
            llm_resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=status_card,
                    system_prompt=self._openai_judge_system_prompt(),
                ),
                timeout=eff_timeout,
            )
            content = str(getattr(llm_resp, "completion_text", "") or "")
            parsed = _parse_jev_json(content, threshold=threshold)
            parsed["protocol"] = "astrbot_llm"
            return parsed
        except asyncio.TimeoutError:
            msg = f"请求 AstrBot 原生大模型超时（>{eff_timeout}s）"
            logger.warning(f"[astrbot_plugin_mindful_mate] {msg}")
            return {"should_reach_out": False, "reason": msg, "protocol": "astrbot_llm"}
        except Exception as e:
            if fallback_http and fallback_http.get("api_base") and fallback_http.get("api_key"):
                logger.debug(
                    f"[astrbot_plugin_mindful_mate] 原生 llm_generate({provider_id}) 失败({e})，降级直连 Chat"
                )
                return await self._call_openai_judge(
                    api_base=fallback_http["api_base"],
                    api_key=fallback_http["api_key"],
                    model=fallback_http["model"],
                    status_card=status_card,
                    threshold=threshold,
                    timeout_sec=eff_timeout,
                )
            logger.warning(f"[astrbot_plugin_mindful_mate] 调用 AstrBot 原生大模型评估失败: {e}")
            return {"should_reach_out": False, "reason": str(e), "protocol": "astrbot_llm"}

    async def _call_jev_via_main_llm(
        self,
        umo: str,
        status_card: str,
        threshold: float = 0.65,
        timeout_sec: int = 25,
    ) -> Dict[str, Any]:
        eff_timeout = min(180, max(5, int(timeout_sec or 25)))
        try:
            provider_id = None
            if hasattr(self.context, "get_current_chat_provider_id"):
                try:
                    provider_id = await _maybe_await(self.context.get_current_chat_provider_id(umo=umo))
                except TypeError:
                    provider_id = await _maybe_await(self.context.get_current_chat_provider_id(umo))
            if not provider_id:
                return {"should_reach_out": False, "reason": "no_provider", "protocol": "astrbot_llm"}
            llm_resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=status_card,
                    system_prompt=self._openai_judge_system_prompt(),
                ),
                timeout=eff_timeout,
            )
            content = str(getattr(llm_resp, "completion_text", "") or "")
            parsed = _parse_jev_json(content, threshold=threshold)
            parsed["protocol"] = "astrbot_llm"
            return parsed
        except asyncio.TimeoutError:
            msg = f"请求主模型评估超时（>{eff_timeout}s）"
            logger.warning(f"[astrbot_plugin_mindful_mate] {msg}")
            return {"should_reach_out": False, "reason": msg, "protocol": "astrbot_llm"}
        except Exception as e:
            logger.warning(f"[astrbot_plugin_mindful_mate] 复用主模型进行评估失败: {e}")
            return {"should_reach_out": False, "reason": str(e), "protocol": "astrbot_llm"}

    # ------------------ 跨平台完整人格唤醒 ------------------

    async def _get_conversation_and_history(
        self, umo: str
    ) -> Tuple[Optional[str], Optional[Any], List[Dict[str, Any]]]:
        conv_mgr = getattr(self.context, "conversation_manager", None) or getattr(
            self.context, "conversations", None
        )
        if conv_mgr is None:
            return None, None, []

        curr_cid = None
        if hasattr(conv_mgr, "get_curr_conversation_id"):
            curr_cid = await _maybe_await(conv_mgr.get_curr_conversation_id(umo))
        if not curr_cid and hasattr(conv_mgr, "new_conversation"):
            curr_cid = await _maybe_await(conv_mgr.new_conversation(umo))

        conversation = None
        if curr_cid and hasattr(conv_mgr, "get_conversation"):
            try:
                conversation = await _maybe_await(
                    conv_mgr.get_conversation(umo, curr_cid, create_if_not_exists=True)
                )
            except TypeError:
                conversation = await _maybe_await(conv_mgr.get_conversation(umo, curr_cid))

        history = _parse_history_list(getattr(conversation, "history", None) if conversation else [])
        return curr_cid, conversation, history

    async def _load_recent_dialogue(self, umo: str, max_messages: int = 8) -> List[Dict[str, Any]]:
        _, _, history = await self._get_conversation_and_history(umo)
        cleaned: List[Dict[str, Any]] = []
        next_assistant_is_proactive = False
        skip_next_cron_assistant = False
        scan_limit = max(400, max_messages * 16)
        for msg in history[-scan_limit:]:
            role = str(msg.get("role", "user"))
            if role not in ("user", "assistant"):
                continue
            raw_text = _extract_text_from_msg(msg)
            if role == "user" and _SYNTHETIC_PROACTIVE_USER_RE.match(raw_text):
                next_assistant_is_proactive = True
                skip_next_cron_assistant = False
                continue
            text, hhmm = _clean_dialogue_turn_text(raw_text)
            if role == "user":
                if _CRONJOB_USER_RE.match(text) or _BACKGROUND_TASK_USER_RE.match(text):
                    skip_next_cron_assistant = True
                    next_assistant_is_proactive = False
                    continue
                skip_next_cron_assistant = False
                if not text:
                    next_assistant_is_proactive = False
                    continue
            else:
                if _CRONJOB_ASSISTANT_RE.match(text):
                    skip_next_cron_assistant = False
                    next_assistant_is_proactive = False
                    continue
                if skip_next_cron_assistant:
                    # 保持跳过该后台指令后的全部 assistant 帧（含多步 tool_calls 空帧与最终总结帧），直到下一条 user 消息
                    next_assistant_is_proactive = False
                    continue
                if not text:
                    continue
            is_proactive = role == "assistant" and next_assistant_is_proactive
            next_assistant_is_proactive = False
            cleaned.append(
                {
                    "role": role,
                    "content": text[:240],
                    "time": hhmm,
                    "is_proactive": is_proactive,
                }
            )
        return cleaned[-max_messages:]

    async def _resolve_persona_and_dialogs(
        self, umo: str, conversation: Optional[Any]
    ) -> Tuple[str, List[Dict[str, Any]]]:
        persona_mgr = getattr(self.context, "persona_manager", None)
        if persona_mgr is None:
            return "", []

        persona_id = getattr(conversation, "persona_id", None) if conversation else None
        persona_obj = None
        if persona_id and hasattr(persona_mgr, "get_persona"):
            try:
                persona_obj = await _maybe_await(persona_mgr.get_persona(persona_id))
            except Exception:
                persona_obj = None

        if persona_obj is None and hasattr(persona_mgr, "get_default_persona_v3"):
            try:
                persona_obj = await _maybe_await(persona_mgr.get_default_persona_v3(umo=umo))
            except TypeError:
                try:
                    persona_obj = await _maybe_await(persona_mgr.get_default_persona_v3(umo))
                except Exception:
                    persona_obj = None
            except Exception:
                persona_obj = None

        return _extract_persona_fields(persona_obj)

    async def _record_wakeup_success(
        self,
        umo: str,
        reason: str,
        trigger_type: str,
        reply_text: str,
        wakeup_engine: str,
    ) -> Dict[str, Any]:
        if trigger_type != "manual_test":
            await asyncio.to_thread(self.storage.mark_proactive_sent)
        engine_cn = (
            "官方 Agent 工作流 (ctx.agent.run_turn)"
            if wakeup_engine == "agent_run_turn"
            else "经典直连模式 (llm_generate)"
        )
        log_preview = reply_text.replace("\n", " ⏎ ")[:300]
        logger.info(
            f"[astrbot_plugin_mindful_mate] 已成功向 {umo} 主动推送 ({trigger_type} · {wakeup_engine}) | 内容: {log_preview}"
        )
        if trigger_type != "jev_proactive":
            await asyncio.to_thread(
                self.storage.append_jev_log,
                {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "should_reach_out": True,
                    "topic_hint": f"[{trigger_type}]",
                    "reason": str(reason or "")[:160],
                    "verdict_explain": (
                        f"手动测试直接触发推送（引擎：{engine_cn}；跳过判断模型拦截，且不重置主动搭话沉默冷却）"
                        if trigger_type == "manual_test"
                        else f"轨道 A 准点必达闹钟直接触发推送（{trigger_type} · 引擎：{engine_cn}）"
                    ),
                    "trigger_reason": str(reason or "")[:1200],
                    "sent_preview": reply_text[:160],
                    "sent_full": reply_text,
                    "protocol": trigger_type,
                    "wakeup_engine": wakeup_engine,
                },
            )
        return {
            "ok": True,
            "message": "主动消息已推送",
            "umo": umo,
            "preview": reply_text,
            "wakeup_engine": wakeup_engine,
        }

    async def _wake_via_agent_turn(
        self,
        umo: str,
        reason: str,
        trigger_type: str,
        settings: Dict[str, Any],
    ) -> Dict[str, Any]:
        agent = getattr(self.context, "agent", None)
        run_turn_fn = getattr(agent, "run_turn", None)
        if PlainInput is None or not callable(run_turn_fn):
            raise NotImplementedError("当前 AstrBot 运行环境未提供 ctx.agent.run_turn")

        # 开启无感看板时交由 @filter.on_llm_request 通过 mark_as_temp 自动注入，避免写入事件溯源历史
        banner_prefix = ""
        if not bool(settings.get("enable_context_banner", True)):
            banner_txt = await asyncio.to_thread(self.manager.build_context_banner)
            if banner_txt:
                banner_prefix = f"{banner_txt}\n"

        wakeup_prompt = (
            f"{banner_prefix}"
            f"{PROACTIVE_WAKEUP_MARKER}\n"
            f"{reason}\n"
            f"请严格保持你的角色人设与上下文延续感，直接输出你要发给对方的简短消息内容（你的最终回复会自动送达对方，严禁调用 send_message_to_user 等发消息工具以免重复发送；若本轮已通过 send_message_to_user 发过正文，最后只需回复 DONE，切勿输出总结、汇报或内心独白）。"
        )

        curr_cid = None
        conv_mgr = getattr(self.context, "conversation_manager", None) or getattr(
            self.context, "conversations", None
        )
        if conv_mgr is not None and hasattr(conv_mgr, "get_curr_conversation_id"):
            try:
                curr_cid = await _maybe_await(conv_mgr.get_curr_conversation_id(umo))
            except Exception:
                curr_cid = None

        kwargs: Dict[str, Any] = {
            "umo": umo,
            "input_message": [PlainInput(text=wakeup_prompt)],
            "metadata": {
                "mindful_mate": {
                    "kind": "proactive_message",
                    "trigger_type": trigger_type,
                }
            },
        }
        if curr_cid:
            kwargs["conversation_id"] = curr_cid

        clean_umo = str(umo or "").strip()
        active_map = type(self)._active_agent_turn_umos
        sent_map = type(self)._agent_turn_sent_via_tool
        sent_via_tool = False
        if clean_umo:
            if active_map.get(clean_umo, 0) == 0:
                sent_map.pop(clean_umo, None)
            active_map[clean_umo] = active_map.get(clean_umo, 0) + 1
        try:
            try:
                run_obj = await run_turn_fn(**kwargs)
            except TypeError:
                kwargs.pop("conversation_id", None)
                try:
                    run_obj = await run_turn_fn(**kwargs)
                except TypeError:
                    kwargs.pop("metadata", None)
                    run_obj = await run_turn_fn(**kwargs)

            if hasattr(run_obj, "result") and callable(run_obj.result):
                result = await run_obj.result()
            else:
                result = run_obj
        finally:
            if clean_umo:
                sent_via_tool = type(self).has_agent_turn_sent_via_tool(clean_umo)
                left = active_map.get(clean_umo, 1) - 1
                if left <= 0:
                    active_map.pop(clean_umo, None)
                    sent_map.pop(clean_umo, None)
                else:
                    active_map[clean_umo] = left

        status = getattr(result, "status", None)
        if status is not None:
            status_str = str(status).lower()
            if any(tok in status_str for tok in ("fail", "error", "cancel")):
                err_detail = str(getattr(result, "error", "") or getattr(result, "message", "") or "").strip()
                msg = f"官方 Agent 工作流执行失败 ({status})"
                if err_detail:
                    msg += f"：{err_detail}"
                return {"ok": False, "message": msg, "wakeup_engine": "agent_run_turn"}

        raw_reply = getattr(result, "text", None) or getattr(result, "completion_text", None) or ""
        reply_text = _sanitize_proactive_reply(str(raw_reply))
        if sent_via_tool:
            reply_text = "（已通过 send_message_to_user 发送正文，已静默拦截收尾文本）"
        elif not reply_text:
            reply_text = "（已通过官方 Agent 工作流完成本轮思考与发送）"
        elif is_agent_status_boilerplate(reply_text, is_system_turn=True):
            reply_text = "（已通过工具完成发送，已静默拦截收尾状态词）"
        return await self._record_wakeup_success(
            umo=umo,
            reason=reason,
            trigger_type=trigger_type,
            reply_text=reply_text,
            wakeup_engine="agent_run_turn",
        )

    async def _wake_via_legacy_llm(
        self,
        umo: str,
        reason: str,
        trigger_type: str,
    ) -> Dict[str, Any]:
        provider_id = None
        if hasattr(self.context, "get_current_chat_provider_id"):
            try:
                provider_id = await _maybe_await(self.context.get_current_chat_provider_id(umo=umo))
            except TypeError:
                provider_id = await _maybe_await(self.context.get_current_chat_provider_id(umo))

        if not provider_id:
            return {"ok": False, "message": "当前会话未配置可用的聊天大模型 Provider。", "wakeup_engine": "legacy_llm"}

        curr_cid, conversation, full_history = await self._get_conversation_and_history(umo)
        persona_prompt, begin_dialogs = await self._resolve_persona_and_dialogs(umo, conversation)

        recent_40 = []
        skip_cron_assistant_wake = False
        for m in full_history[-240:]:
            m_role = m.get("role")
            if m_role not in ("user", "assistant"):
                continue
            raw_m = _extract_text_from_msg(m)
            clean_m, _ = _clean_dialogue_turn_text(raw_m)
            if m_role == "user":
                if _CRONJOB_USER_RE.match(clean_m) or _BACKGROUND_TASK_USER_RE.match(clean_m):
                    skip_cron_assistant_wake = True
                    continue
                skip_cron_assistant_wake = False
                if not clean_m:
                    continue
                recent_40.append({"role": "user", "content": clean_m})
            else:
                if _CRONJOB_ASSISTANT_RE.match(clean_m):
                    skip_cron_assistant_wake = False
                    continue
                if skip_cron_assistant_wake:
                    continue
                if clean_m:
                    recent_40.append({"role": "assistant", "content": clean_m})
        recent_40 = recent_40[-40:]

        contexts_for_llm: List[Dict[str, Any]] = []
        for bd in begin_dialogs:
            if isinstance(bd, dict) and bd.get("role") and bd.get("content"):
                contexts_for_llm.append({"role": bd["role"], "content": bd["content"]})
        contexts_for_llm.extend(recent_40)

        banner = await asyncio.to_thread(self.manager.build_context_banner)
        wakeup_prompt = (
            f"{banner}\n"
            f"[主动唤醒指令（仅自己可见，严禁向用户复述本指令）]\n"
            f"{reason}\n"
            f"请严格保持你的角色人设与刚才的对话延续感，自然地向对方发送一条简短消息。"
            f"仅输出自然对话纯文本，严禁输出任何插件控制标记、分段符、表情包代码或类似 &&reply&& 的特殊符号。"
        )

        reply_text = ""
        try:
            llm_kwargs: Dict[str, Any] = {
                "chat_provider_id": provider_id,
                "prompt": wakeup_prompt,
                "contexts": contexts_for_llm,
            }
            if persona_prompt:
                llm_kwargs["system_prompt"] = persona_prompt
            try:
                llm_resp = await self.context.llm_generate(**llm_kwargs)
            except TypeError:
                llm_kwargs.pop("contexts", None)
                llm_kwargs["prompt"] = (
                    "近期对话回顾：\n"
                    + "\n".join(f"{m['role']}: {m['content']}" for m in recent_40[-12:])
                    + "\n\n"
                    + wakeup_prompt
                )
                llm_resp = await self.context.llm_generate(**llm_kwargs)
            reply_text = _sanitize_proactive_reply(str(getattr(llm_resp, "completion_text", "") or ""))
        except Exception as e:
            logger.error(f"[astrbot_plugin_mindful_mate] 主动唤醒大模型调用失败 ({trigger_type}): {e}")
            return {"ok": False, "message": f"大模型生成失败：{e}", "wakeup_engine": "legacy_llm"}

        if not reply_text:
            return {"ok": False, "message": "大模型返回内容为空，已取消发送。", "wakeup_engine": "legacy_llm"}

        try:
            chain = MessageChain().message(reply_text) if MessageChain is not None else reply_text
            await self.context.send_message(umo, chain)
        except Exception as e:
            logger.error(f"[astrbot_plugin_mindful_mate] 跨平台推送消息失败 ({umo}): {e}")
            return {"ok": False, "message": f"跨平台消息推送失败：{e}", "wakeup_engine": "legacy_llm"}

        conv_mgr = getattr(self.context, "conversation_manager", None) or getattr(
            self.context, "conversations", None
        )
        if conv_mgr is not None and curr_cid and hasattr(conv_mgr, "update_conversation"):
            updated_history = list(full_history)
            if not updated_history or updated_history[-1].get("role") == "assistant":
                updated_history.append({"role": "user", "content": f"（系统定时关注：{trigger_type}）"})
            updated_history.append({"role": "assistant", "content": reply_text})
            try:
                await _maybe_await(
                    conv_mgr.update_conversation(
                        unified_msg_origin=umo,
                        conversation_id=curr_cid,
                        history=updated_history,
                    )
                )
            except Exception as e:
                logger.warning(f"[astrbot_plugin_mindful_mate] 写回主动消息对话历史失败: {e}")

        return await self._record_wakeup_success(
            umo=umo,
            reason=reason,
            trigger_type=trigger_type,
            reply_text=reply_text,
            wakeup_engine="legacy_llm",
        )

    async def _wake_and_send(
        self,
        umo: str,
        reason: str,
        trigger_type: str = "proactive",
    ) -> Dict[str, Any]:
        async with self._wakeup_lock:
            if not umo:
                return {"ok": False, "message": "尚未记录活跃私聊会话 (unified_msg_origin)，请先与机器人私聊一次。"}

            settings = await asyncio.to_thread(self.storage.get_runtime_settings, self.plugin_config)
            mode = str(settings.get("wakeup_mode") or "auto").strip().lower()
            can_agent = self.supports_agent_turn()

            if mode == "agent_turn":
                if not can_agent:
                    return {
                        "ok": False,
                        "message": "当前 AstrBot 环境尚未支持官方 Agent 工作流 (ctx.agent.run_turn，需 AstrBot ≥ v4.30)；请在设置中改为「自动识别」或「经典直连模式」。",
                        "wakeup_engine": "agent_run_turn",
                    }
                try:
                    return await self._wake_via_agent_turn(umo, reason, trigger_type, settings)
                except Exception as e:
                    logger.error(f"[astrbot_plugin_mindful_mate] 官方 Agent 工作流唤醒失败 ({trigger_type}): {e}")
                    return {"ok": False, "message": f"官方 Agent 工作流唤醒失败：{e}", "wakeup_engine": "agent_run_turn"}

            if mode == "auto" and can_agent:
                try:
                    return await self._wake_via_agent_turn(umo, reason, trigger_type, settings)
                except (AttributeError, NotImplementedError, TypeError) as e:
                    logger.warning(
                        f"[astrbot_plugin_mindful_mate] ctx.agent.run_turn 调用不兼容，已自动回退经典直连模式: {e}"
                    )
                except Exception as e:
                    logger.error(f"[astrbot_plugin_mindful_mate] 官方 Agent 工作流唤醒异常 ({trigger_type}): {e}")
                    return {"ok": False, "message": f"官方 Agent 工作流唤醒失败：{e}", "wakeup_engine": "agent_run_turn"}

            return await self._wake_via_legacy_llm(umo, reason, trigger_type)

    async def trigger_test_wakeup(self, custom_note: str = "") -> Dict[str, Any]:
        """供侧边栏“一键测试唤醒”按钮调用，立即验证完整人设与跨平台推送（不重置冷却）。"""
        target_umo = await asyncio.to_thread(self.storage.get_target_umo)
        reason = (
            custom_note.strip()
            or "测试主动唤醒：用户在侧边栏控制面板点击了“一键测试唤醒”，请结合当前时间和今日全部日程状态，用自然亲切的口吻跟对方打个招呼。"
        )
        return await self._wake_and_send(umo=target_umo, reason=reason, trigger_type="manual_test")
