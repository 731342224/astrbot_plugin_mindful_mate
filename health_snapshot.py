"""只读健康快照加载器：弱依赖读取 astrbot_plugin_health_pulse 产出的 health_snapshot.json，零抛错静默降级。"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HEALTH_PLUGIN_NAME = "astrbot_plugin_health_pulse"
HEALTH_SNAPSHOT_FILENAME = "health_snapshot.json"

EVENT_PRIORITY: Dict[str, int] = {
    "recent_workout": 0,
    "high_stress": 1,
    "poor_sleep": 2,
    "low_activity": 3,
}

METRIC_GROUP_ORDER: Tuple[str, ...] = ("activity", "vitals", "sleep", "workout_ops")
METRIC_GROUP_LABELS: Dict[str, str] = {
    "activity": "今日活动",
    "vitals": "实时与近期生理",
    "sleep": "睡眠与恢复",
    "workout_ops": "最近运动",
}
NON_INJECTABLE_METRIC_KEYS = frozenset({"re_login_due_in_days"})
TIMESTAMP_METRIC_KEYS = frozenset({"heart_rate", "stress"})


def _ensure_local_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.astimezone()
    return dt.astimezone()


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    """解析 ISO 8601 时间戳（兼容 Z 后缀与无时区字符串），返回本地时区 aware datetime。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return _ensure_local_dt(dt)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).astimezone()
        except ValueError:
            continue
    return None


def _format_age_minutes(minutes: Optional[int]) -> str:
    """将分钟差格式化为直观中文相对时间。"""
    if minutes is None:
        return "时间未知"
    m = max(0, int(minutes))
    if m == 0:
        return "刚刚"
    if m < 60:
        return f"{m} 分钟前"
    hours, rem = divmod(m, 60)
    return f"{hours} 小时 {rem} 分钟前" if rem else f"{hours} 小时前"


def _format_elapsed_minutes(minutes: Optional[int]) -> str:
    if minutes is None:
        return "未知"
    m = max(0, int(minutes))
    if m == 0:
        return "不到 1 分钟"
    if m < 60:
        return f"{m} 分钟"
    hours, rem = divmod(m, 60)
    return f"{hours} 小时 {rem} 分钟" if rem else f"{hours} 小时"


def _format_metrics_summary(raw_metrics: Any, ref_now: datetime) -> Tuple[str, int]:
    """将 snapshot['metrics'] 格式化为紧凑分组中文摘要，自动过滤运维字段 re_login_due_in_days。"""
    if not isinstance(raw_metrics, dict) or not raw_metrics:
        return "", 0
    ordered_groups: List[str] = list(METRIC_GROUP_ORDER)
    for k in raw_metrics.keys():
        if k not in ordered_groups:
            ordered_groups.append(str(k))

    lines: List[str] = []
    metric_count = 0
    for g_key in ordered_groups:
        g_items = raw_metrics.get(g_key)
        if not isinstance(g_items, dict) or not g_items:
            continue
        parts: List[str] = []
        for m_key, item in g_items.items():
            if m_key in NON_INJECTABLE_METRIC_KEYS or not isinstance(item, dict):
                continue
            display = str(item.get("display") or "").strip()
            if not display:
                continue
            metric_count += 1
            label = str(item.get("label") or m_key).strip()
            text = f"{label} {display}"
            if m_key in TIMESTAMP_METRIC_KEYS and item.get("updated_at"):
                u_dt = _parse_iso_dt(item.get("updated_at"))
                if u_dt is not None:
                    age_min = max(0, int(max(0.0, (ref_now - u_dt).total_seconds()) // 60))
                    text += f"（{_format_age_minutes(age_min)}）"
            parts.append(text)
        if parts:
            g_label = METRIC_GROUP_LABELS.get(g_key, g_key)
            lines.append(f"- {g_label}：{'、'.join(parts)}")
    return "\n".join(lines), metric_count


def _extract_prompt_summary_body(prompt_summary: str) -> str:
    """当快照 metrics 为空时，从 prompt_summary 中剥离旧头尾并保留正文指标行兜底。"""
    raw = str(prompt_summary or "").strip()
    if not raw:
        return ""
    out: List[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("[华为健康状态") or s.startswith("近期留意："):
            continue
        out.append(s if s.startswith("- ") else f"- {s}")
    return "\n".join(out)


class HealthSnapshotLoader:
    """带 mtime_ns + size 内存缓存的只读健康快照加载器（绝不向调用方抛出异常）。"""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()
        self._cache: Dict[str, Tuple[int, int, int, Dict[str, Any]]] = {}

    def resolve_default_path(self) -> Path:
        if self.data_dir.parent.name == "plugin_data":
            return self.data_dir.parent / HEALTH_PLUGIN_NAME / HEALTH_SNAPSHOT_FILENAME
        return Path("data") / "plugin_data" / HEALTH_PLUGIN_NAME / HEALTH_SNAPSHOT_FILENAME

    def resolve_path(self, custom_path: str = "") -> Path:
        clean = str(custom_path or "").strip()
        if clean:
            return Path(clean).expanduser()
        return self.resolve_default_path()

    def _read_cached_json(self, path: Path) -> Tuple[Optional[Dict[str, Any]], str]:
        try:
            if not path.exists() or not path.is_file():
                return None, "snapshot_not_found"
            st = path.stat()
            sig = (int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
            key = str(path)
        except OSError:
            return None, "snapshot_not_found"

        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[:3] == sig:
                return dict(cached[3]), "ok"

        try:
            raw_text = path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except Exception:
            return None, "invalid_json"

        if not isinstance(parsed, dict):
            return None, "invalid_json"

        with self._lock:
            self._cache[key] = (sig[0], sig[1], sig[2], parsed)
        return dict(parsed), "ok"

    def load(
        self,
        *,
        enabled: bool,
        custom_path: str = "",
        ttl_min: int = 240,
        consumed_map: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
        require_pinned: bool = True,
        is_pinned: bool = True,
    ) -> Dict[str, Any]:
        default_path = self.resolve_default_path()
        target_path = self.resolve_path(custom_path)
        consumed = consumed_map if isinstance(consumed_map, dict) else {}

        base: Dict[str, Any] = {
            "enabled": bool(enabled),
            "ok": False,
            "status": "disabled",
            "reason": "健康快照联动未启用",
            "path": str(target_path),
            "default_path": str(default_path),
            "generated_at": "",
            "ha_last_synced_at": "",
            "snapshot_age_min": None,
            "sync_age_min": None,
            "sync_age_label": "未同步",
            "is_stale": True,
            "freshness_reason": "",
            "rest_hint": "unknown",
            "prompt_summary": "",
            "metrics_summary": "",
            "metric_count": 0,
            "has_health_data": False,
            "fresh_events": [],
            "consumed_visible_events": [],
            "consumed_total_count": len(consumed),
            "pinned": bool(is_pinned),
        }

        try:
            if not enabled:
                return base

            if require_pinned and not is_pinned:
                base["status"] = "session_not_pinned"
                base["reason"] = "严格隐私模式：请先锁定目标私聊会话"
                return base

            raw, read_status = self._read_cached_json(target_path)
            if raw is None:
                base["status"] = read_status
                base["reason"] = (
                    "未检测到健康快照文件，已自动降级"
                    if read_status == "snapshot_not_found"
                    else "健康快照 JSON 损坏或结构非法，已自动降级"
                )
                return base

            schema_ver = str(raw.get("schema_version") or "").strip()
            major_ver = schema_ver.split(".", 1)[0] if schema_ver else ""
            if major_ver != "1":
                base["status"] = "unsupported_schema"
                base["reason"] = f"不支持的快照 schema_version: {schema_ver or '空'}"
                return base

            ref_now = _ensure_local_dt(now or datetime.now())
            gen_raw = str(raw.get("generated_at") or "").strip()
            gen_dt = _parse_iso_dt(gen_raw)
            eff_ttl_min = max(10, min(1440, int(ttl_min or 240)))
            if gen_dt is None:
                base["status"] = "snapshot_expired"
                base["reason"] = "快照缺少有效的 generated_at 时间戳，已自动降级"
                return base

            age_sec = max(0.0, (ref_now - gen_dt).total_seconds())
            snapshot_age_min = int(age_sec // 60)
            base["generated_at"] = gen_raw
            base["snapshot_age_min"] = snapshot_age_min

            sync_raw = str(raw.get("ha_last_synced_at") or raw.get("last_poll_at") or gen_raw).strip()
            sync_dt = _parse_iso_dt(sync_raw) or gen_dt
            sync_age_min = max(0, int(max(0.0, (ref_now - sync_dt).total_seconds()) // 60))
            base["ha_last_synced_at"] = str(raw.get("ha_last_synced_at") or "").strip()
            base["sync_age_min"] = sync_age_min
            base["sync_age_label"] = _format_age_minutes(sync_age_min)

            if age_sec > eff_ttl_min * 60:
                base["status"] = "snapshot_expired"
                base["reason"] = f"健康快照已超过有效期（{snapshot_age_min} 分钟 > TTL {eff_ttl_min} 分钟），已自动降级"
                return base

            rest_hint = str(raw.get("rest_hint") or "unknown").strip().lower()
            if rest_hint not in ("likely_resting", "active", "unknown"):
                rest_hint = "unknown"

            fresh_events: List[Dict[str, Any]] = []
            consumed_visible: List[Dict[str, Any]] = []
            raw_events = raw.get("events")
            if isinstance(raw_events, list):
                for ev in raw_events:
                    if not isinstance(ev, dict):
                        continue
                    fp = str(ev.get("fingerprint") or "").strip()
                    ev_type = str(ev.get("type") or "").strip().lower()
                    severity = str(ev.get("severity") or "").strip().lower()
                    label = str(ev.get("label") or "").strip()
                    if not fp or not label:
                        continue
                    # 排除 normal 占位事件，绝不触发关心也不写入已消费列表
                    if ev_type == "normal" or severity == "normal":
                        continue
                    exp_raw = ev.get("expires_at")
                    exp_dt = _parse_iso_dt(exp_raw) if exp_raw else None
                    if exp_dt is not None and exp_dt < ref_now:
                        continue
                    clean_ev = {
                        "fingerprint": fp,
                        "type": ev_type,
                        "label": label,
                        "severity": severity or "info",
                        "occurred_at": str(ev.get("occurred_at") or "").strip(),
                        "expires_at": str(exp_raw or "").strip(),
                    }
                    if fp in consumed:
                        consumed_visible.append(clean_ev)
                    else:
                        fresh_events.append(clean_ev)

            fresh_events.sort(
                key=lambda item: (EVENT_PRIORITY.get(str(item.get("type") or ""), 10), str(item.get("occurred_at") or ""))
            )

            prompt_summary = str(raw.get("prompt_summary") or "").strip()
            metrics_summary, metric_count = _format_metrics_summary(raw.get("metrics"), ref_now)
            if not metrics_summary:
                metrics_summary = _extract_prompt_summary_body(prompt_summary)

            base.update(
                {
                    "ok": True,
                    "status": "ok",
                    "reason": "健康快照读取成功",
                    "is_stale": bool(raw.get("is_stale", False)),
                    "freshness_reason": str(raw.get("freshness_reason") or "").strip(),
                    "rest_hint": rest_hint,
                    "prompt_summary": prompt_summary,
                    "metrics_summary": metrics_summary,
                    "metric_count": metric_count,
                    "has_health_data": bool(metric_count > 0 or metrics_summary or fresh_events),
                    "fresh_events": fresh_events,
                    "consumed_visible_events": consumed_visible,
                }
            )
            return base
        except Exception:
            base["status"] = "invalid_json"
            base["reason"] = "读取健康快照时发生未知异常，已自动降级"
            return base

    def build_status_card_section(
        self,
        health_ctx: Optional[Dict[str, Any]],
        rest_dnd_enabled: bool = True,
    ) -> str:
        """构建喂给轨道 B 决策模型的最新完整健康数据块（含全部有效指标与可选重点事件）。"""
        if not health_ctx or not health_ctx.get("ok"):
            return ""

        sync_elapsed = _format_elapsed_minutes(health_ctx.get("sync_age_min"))
        stale_note = "数据偏旧，仅供参考" if health_ctx.get("is_stale") else "时效正常"
        metric_count = int(health_ctx.get("metric_count") or 0)
        count_part = f"，共 {metric_count} 项最新指标" if metric_count > 0 else ""
        lines = [
            "【近期健康状态（最新完整体征，供综合判断）】",
            f"- 数据同步：距云端同步约 {sync_elapsed}（{stale_note}）{count_part}",
        ]

        metrics_summary = str(health_ctx.get("metrics_summary") or "").strip()
        if metrics_summary:
            lines.extend(metrics_summary.splitlines())
        else:
            lines.append("- 指标明细：暂无具体数值")

        fresh_events = list(health_ctx.get("fresh_events") or [])
        consumed_events = list(health_ctx.get("consumed_visible_events") or [])
        if fresh_events:
            for ev in fresh_events[:4]:
                lines.append(f"- [重点变动事件] {ev['label']} (fingerprint={ev['fingerprint']})")

        if consumed_events:
            labels = "；".join(str(ev.get("label") or "") for ev in consumed_events[:3] if ev.get("label"))
            if labels:
                lines.append(f"- 已关心过的事件（勿复读）：{labels}")

        if health_ctx.get("rest_hint") == "likely_resting":
            dnd_hint = "，建议优先保护休息避免打扰" if rest_dnd_enabled else "，请结合上下文谨慎决定是否打扰"
            lines.append(f"- 休息状态参考：当前可能正在休息/睡眠 (likely_resting){dnd_hint}。")

        lines.append(
            "- 判断提示：请结合以上全部最新健康数据、当前日程与近期对话综合判断是否值得自然关心（可选 health_care）；若体征平稳且当前缺乏自然切入点请保持安静，切勿强行播报数字尬聊，已关心过的事件勿复读。"
        )
        return "\n".join(lines)

    def build_wakeup_health_guidance(
        self,
        health_ctx: Dict[str, Any],
        matched_events: List[Dict[str, Any]],
    ) -> str:
        """构造仅在命中健康关心时临时注入给主聊天模型的两段式背景与口吻约束。"""
        sync_elapsed = _format_elapsed_minutes(health_ctx.get("sync_age_min"))
        snap_elapsed = _format_elapsed_minutes(health_ctx.get("snapshot_age_min"))
        summary = (
            str(health_ctx.get("metrics_summary") or "").strip()
            or str(health_ctx.get("prompt_summary") or "").strip()
        )
        if not summary:
            labels = "；".join(str(e.get("label") or "") for e in matched_events if e.get("label"))
            summary = f"[近期健康留意] {labels}" if labels else "对方近期有值得留意的健康状态变化。"

        matched_labels = "；".join(str(e.get("label") or "") for e in matched_events if e.get("label"))
        event_line = f"重点留意事件：{matched_labels}\n" if matched_labels else ""
        stale_warning = (
            "（注意：健康数据已偏旧，只能作为大致背景轻轻提起）"
            if health_ctx.get("is_stale")
            else ""
        )
        return (
            f"\n\n[本次主动关心附带的健康背景（距上次云端同步已过去 {sync_elapsed}，快照生成于 {snap_elapsed} 前）{stale_warning}]\n"
            f"{event_line}"
            f"{summary}\n"
            f"表达要求：\n"
            f"- 用亲近自然、像青梅竹马或好朋友一样的日常口吻顺口关心，严禁像体检报告一样罗列数字或播报指标。\n"
            f"- 严格遵守数据时效性：距今若已过去数小时，只能作为大致背景提及，严禁说成“看你刚跑完步”或“你现在压力好大”。"
        )
