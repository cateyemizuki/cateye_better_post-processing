"""Planner 行为调控：回复后等待、连续定时 wait 限制及 stop 工具。"""

import asyncio
import json
import os
import random
import re
from uuid import uuid4
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, ClassVar

from maibot_sdk import API, Field, HookHandler, PluginConfigBase, Tool
from maibot_sdk.types import HookMode, HookOrder

from .reply_wait_execution import MAX_REPLY_WAIT_SECONDS, REPLY_WAIT_TOOL, ReplyWaitExecutionMixin


_COMPATIBILITY_FILE = Path(__file__).resolve().parents[1] / "planner_host_compatibility.json"
_LEGACY_HOSTS = ("1.4.0", "1.4.1", "1.4.2", "1.4.3")
_STOP_DESCRIPTION = "不发送回复，结束本轮思考并等待新消息；无需继续行动时单独调用。"
_LIFE_WAIT_POLICY = "cateye.life_belonging_to_maimai.reply_wait_policy"
_AUTO_REPLY_WAIT_LIMIT = 3


class PlannerWaitSectionConfig(PluginConfigBase):
    __ui_label__ = "planner行为调控"
    __ui_order__ = 1
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {"en": {"title": "Planner Behavior Controls"}}

    auto_reply_wait_enabled: bool = Field(
        default=True, description="普通群聊和私聊在 reply 送达后按概率等待新消息，超时结束当前轮。",
        json_schema_extra={"label": "回复后自动等待", "i18n": {"en": {"label": "Wait after replies"}}},
    )
    auto_reply_wait_seconds: int = Field(
        default=15, ge=1, le=MAX_REPLY_WAIT_SECONDS, description="普通聊天流的基础等待秒数，生活插件联动时可根据状态调整。",
        json_schema_extra={"label": "基础等待秒数", "i18n": {"en": {"label": "Base wait seconds"}}},
    )
    auto_reply_wait_probability: float = Field(
        default=0.5, ge=0.0, le=1.0, description="普通聊天流的基础触发概率，0 为关闭，1 为每次触发。",
        json_schema_extra={"label": "基础等待概率", "i18n": {"en": {"label": "Base wait probability"}}},
    )
    auto_reply_wait_max_seconds: int = Field(
        default=30, ge=1, le=MAX_REPLY_WAIT_SECONDS, description="每次自动或插件请求追加的等待上限，单位为秒。",
        json_schema_extra={"label": "单次等待上限(秒)", "i18n": {"en": {"label": "Maximum wait seconds"}}},
    )

    enabled: bool = Field(
        default=True, description="限制普通聊天流连续定时等待；此开关不影响 stop 工具。",
        json_schema_extra={"label": "启用连续定时等待限制", "i18n": {"en": {"label": "Limit timed waits"}}},
    )
    max_consecutive_waits: int = Field(
        default=1, ge=1, description="每个聊天流在两次回复之间允许的定时 wait 次数。",
        json_schema_extra={"label": "连续定时等待上限", "i18n": {"en": {"label": "Consecutive timed wait limit"}}},
    )
    stop_enabled: bool = Field(
        default=True, description="启用无需搜索即可调用的 stop；关闭后从新 Planner 请求移除。宿主已有 stop 时不注册。",
        json_schema_extra={"label": "启用旧版 stop 工具", "i18n": {"en": {"label": "Enable legacy stop tool"}}},
    )


def _version_key(version: Any) -> tuple[int, ...] | None:
    if not isinstance(version, str) or not re.fullmatch(r"v?\d{1,6}\.\d{1,6}\.\d{1,6}", version.strip()):
        return None
    return tuple(map(int, version.strip().removeprefix("v").split(".")))


def _normalize_version(version: Any) -> str:
    return ".".join(map(str, _version_key(version) or ()))


@dataclass(frozen=True)
class PlannerHostRules:
    disabled_host_versions: tuple[str, ...]
    host_versions_with_stop: tuple[str, ...]


def load_planner_host_rules(path: Path, plugin_version: str) -> PlannerHostRules:
    """首次生成；升级时补入新默认值并保留手动追加项。"""
    current = _version_key(plugin_version)
    if current is None:
        raise ValueError("插件版本无效")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = None
    else:
        if not isinstance(raw, dict) or _version_key(raw.get("plugin_version")) is None:
            raise ValueError("兼容表缺少有效的 plugin_version")
    recorded = _version_key(raw["plugin_version"]) if raw is not None else None
    upgrade = recorded is None or recorded < current

    def versions(key: str) -> tuple[str, ...]:
        if raw is None:
            return _LEGACY_HOSTS
        entries = raw.get(key, [] if upgrade else None)
        if not isinstance(entries, list) or not all(_version_key(entry) is not None for entry in entries):
            raise ValueError(f"兼容表 {key} 必须是版本号列表")
        defaults = _LEGACY_HOSTS if upgrade else ()
        return tuple(dict.fromkeys((*defaults, *map(_normalize_version, entries))))

    rules = PlannerHostRules(versions("disabled_host_versions"), versions("host_versions_with_stop"))
    if upgrade:
        updated = {
            **(raw or {}),
            "plugin_version": plugin_version,
            "disabled_host_versions": list(rules.disabled_host_versions),
            "host_versions_with_stop": list(rules.host_versions_with_stop),
        }
        temp_path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
                temp_path = Path(handle.name)
                json.dump(updated, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            temp_path.replace(path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
    return rules


def count_timed_waits(items: list) -> int:
    """只数匹配宿主回执的调用，不把模型输出当作执行结果。"""
    pending = {}
    count = 0
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("meta"), dict):
            continue
        turn_id = item["meta"].get("logical_turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            continue
        kind = item.get("item_type")
        if kind == "FunctionCallItem":
            call = item.get("tool_call")
            if not isinstance(call, dict) or not isinstance(call.get("call_id"), str):
                continue
            args = call.get("args")
            if call.get("func_name") in ("wait", "reply") and isinstance(args, dict) and "session_id" not in args:
                pending[turn_id, call["call_id"]] = call
        elif kind == "FunctionCallOutputItem" and isinstance(item.get("call_id"), str):
            call = pending.pop((turn_id, item["call_id"]), None)
            if call is None or call.get("func_name") != item.get("tool_name"):
                continue
            if item["tool_name"] == "reply":
                output = str(item.get("output") or "")
                if item.get("success") is True or (item.get("success") is False and output and not output.startswith((
                    "未执行：", "被动式 replyer 不调用 reply", "统一工具注册表尚未初始化",
                ))):
                    count = 0
            elif item["tool_name"] == "wait" and item.get("success") is True:
                seconds = call["args"].get("seconds")
                if type(seconds) is int and seconds >= 0:
                    count += 1
    return count


class PlannerWaitMixin(ReplyWaitExecutionMixin):
    _planner_host_rules: PlannerHostRules | None = None
    _planner_host_version = ""
    _planner_rules_loaded = False
    _planner_stop_registered = False
    _planner_stop_active = False

    def _load_planner_host_rules(self) -> None:
        if self._planner_rules_loaded:
            return
        self._planner_rules_loaded = True
        self._planner_host_version = _normalize_version(os.getenv("MAIBOT_HOST_VERSION", ""))
        try:
            self._planner_host_rules = load_planner_host_rules(_COMPATIBILITY_FILE, self._plugin_version())
        except (OSError, ValueError) as exc:
            self._log_quiet("warning", "planner行为调控的兼容规则未启用：无法读取或更新宿主兼容表：%s", exc)

    def _planner_host_block_reason(self) -> str:
        version = self._planner_host_version
        if self._planner_host_rules is None:
            return "宿主兼容表未就绪或无效"
        if not version.startswith("1.4."):
            return f"不支持宿主版本 {version}" if version else "无法识别宿主版本"
        if version in self._planner_host_rules.disabled_host_versions:
            return f"宿主 {version} 在模块禁用名单中"
        return ""

    def _planner_stop_block_reason(self) -> str:
        version = self._planner_host_version
        if self._planner_host_rules is not None and version in self._planner_host_rules.host_versions_with_stop:
            return f"兼容表记录宿主 {version} 已有 stop"
        if version in _LEGACY_HOSTS:
            return f"宿主 {version} 已有内置 stop"
        return ""

    def _planner_wait_block_reason(self) -> str:
        return self._planner_host_block_reason() or (
            "宿主的 wait 不支持无参静默结束" if self._planner_host_version in _LEGACY_HOSTS else ""
        )

    @staticmethod
    def _terminal_reply(output_items: list[Any]) -> tuple[int, dict[str, Any]] | None:
        calls = [
            (index, item["tool_call"])
            for index, item in enumerate(output_items)
            if isinstance(item, dict) and item.get("item_type") == "FunctionCallItem"
            and isinstance(item.get("tool_call"), dict)
        ]
        if not calls or calls[-1][1].get("func_name") != "reply":
            return None
        for _, call in calls[:-1]:
            if call.get("func_name") in ("wait", "stop", REPLY_WAIT_TOOL):
                return None
            if call.get("func_name") == "reply":
                earlier_args = call.get("args")
                if not isinstance(earlier_args, dict) or earlier_args.get("after_reply") != "continue":
                    return None
        index, call = calls[-1]
        args = call.get("args")
        meta = output_items[index].get("meta")
        if (
            not isinstance(args, dict) or not isinstance(meta, dict)
            or not isinstance(meta.get("logical_turn_id"), str) or not meta["logical_turn_id"]
            or not isinstance(meta.get("timestamp"), str) or not meta["timestamp"]
            or not isinstance(call.get("call_id"), str) or not call["call_id"]
            or args.get("after_reply", "wait") not in ("continue", "stop", "wait")
            or any(key in args for key in ("wait_seconds", "wait_until", "arguments", "session_id"))
        ):
            return None
        return index, call

    def _can_schedule_reply_wait(self, session_id: str) -> bool:
        self._load_planner_host_rules()
        return bool(
            session_id and not session_id.startswith("focus:") and self.config.plugin.enabled
            and self._planner_host_version.startswith("1.4.")
            and self._reply_wait_available(session_id)
        )

    def append_reply_wait(
        self, session_id: str, output_items: list[Any], *, seconds: int, probability: float = 1.0,
    ) -> list[Any]:
        """Append a host-executable wait to the current reply batch, keeping the original Items intact."""
        if not self._can_schedule_reply_wait(session_id) or type(seconds) is not int or seconds < 1:
            return output_items
        candidate = self._terminal_reply(output_items)
        if (
            candidate is None or type(probability) not in (int, float) or not 0 < probability <= 1
            or (probability < 1 and random.random() >= probability)
        ):
            return output_items
        index, call = candidate
        item = output_items[index]
        meta = item["meta"]
        duration = min(seconds, self.config.planner_wait.auto_reply_wait_max_seconds)
        ticket = self._stage_reply_wait(
            session_id, call["call_id"], duration, logical_turn_id=meta["logical_turn_id"],
            max_per_turn=_AUTO_REPLY_WAIT_LIMIT, stop_if_unverified=call["args"].get("after_reply") != "continue",
        )
        if not ticket:
            return output_items
        updated = list(output_items)
        args = {**call["args"], "after_reply": "continue"}
        updated[index] = {**item, "tool_call": {**call, "args": args}}
        updated.append({
            "item_type": "FunctionCallItem",
            "meta": {**meta, "item_id": uuid4().hex},
            "tool_call": {"call_id": f"bpp-wait-{ticket}", "func_name": REPLY_WAIT_TOOL, "args": {"ticket": ticket}},
        })
        return updated

    @API("schedule_reply_wait", version="1", public=True, description="为当前 Planner 回复批次追加可定时结束的等待。")
    async def schedule_reply_wait(
        self, session_id: str, output_items: list[Any], seconds: int | None = None, probability: float = 1.0,
    ) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id or not isinstance(output_items, list):
            return {"success": False, "error": "需要当前会话 ID 和 Planner 的 output_items"}
        if seconds is None:
            seconds = self.config.planner_wait.auto_reply_wait_seconds
        if (
            type(seconds) is not int or seconds < 1
            or type(probability) not in (int, float) or not 0 <= probability <= 1
        ):
            return {"success": False, "error": "等待秒数须为正整数，概率须在 0 到 1 之间"}
        candidate = self._terminal_reply(output_items)
        if candidate is not None and self._can_schedule_reply_wait(session_id):
            index, call = candidate
            self._note_manual_reply_wait(session_id, output_items[index]["meta"]["logical_turn_id"], call["call_id"])
        updated = self.append_reply_wait(session_id, output_items, seconds=seconds, probability=probability)
        return {"success": True, "applied": updated is not output_items, "output_items": updated}

    async def _linked_reply_wait_policy(
        self, kwargs: dict[str, Any], logical_turn_id: str, call_id: str,
    ) -> tuple[int, float]:
        config = self.config.planner_wait
        base = (config.auto_reply_wait_seconds, config.auto_reply_wait_probability)
        api = getattr(self.ctx, "api", None)
        if api is None:
            return base
        try:
            result = await asyncio.wait_for(api.call(
                _LIFE_WAIT_POLICY, version="1", session_id=kwargs["session_id"],
                logical_turn_id=logical_turn_id, call_id=call_id,
                selected_history_count=kwargs.get("selected_history_count"),
                selection_reason=kwargs.get("selection_reason"),
                base_seconds=base[0], base_probability=base[1],
            ), timeout=0.5)
        except Exception as exc:
            self.ctx.logger.debug("获取生活插件的回复等待策略失败，使用基础设置：%s", type(exc).__name__)
            return base
        if not isinstance(result, dict) or result.get("success") is False:
            return base
        data = result.get("result", result)
        if not isinstance(data, dict):
            return base
        if data.get("mode") == "disabled":
            return 0, 0.0
        seconds, probability = data.get("seconds"), data.get("probability")
        if (
            data.get("mode") in ("companion", "dynamic")
            and type(seconds) is int and seconds > 0
            and type(probability) in (int, float) and 0 <= probability <= 1
        ):
            return seconds, probability
        return base

    @HookHandler(
        "maisaka.planner.after_response", name="append_automatic_reply_wait",
        mode=HookMode.BLOCKING, order=HookOrder.LATE, timeout_ms=1500,
    )
    async def handle_automatic_reply_wait(self, **kwargs: Any) -> dict[str, Any] | None:
        items = kwargs.get("output_items")
        stream = kwargs.get("session_id")
        if (
            not self.config.planner_wait.auto_reply_wait_enabled
            or not isinstance(stream, str) or not self._can_schedule_reply_wait(stream)
            or not isinstance(items, list)
        ):
            return None
        candidate = self._terminal_reply(items)
        if candidate is None:
            return None
        index, call = candidate
        turn_id = items[index]["meta"]["logical_turn_id"]
        if self._has_manual_reply_wait(stream, turn_id, call["call_id"]):
            return None
        seconds, probability = await self._linked_reply_wait_policy(
            kwargs, turn_id, call["call_id"],
        )
        updated = self.append_reply_wait(stream, items, seconds=seconds, probability=probability)
        if updated is not items:
            return {"modified_kwargs": {**kwargs, "output_items": updated}}
        return None

    def _planner_stop_requested(self) -> bool:
        return bool(
            self.config.plugin.enabled and self.config.planner_wait.stop_enabled
            and not self._planner_host_block_reason() and not self._planner_stop_block_reason()
        )

    def get_components(self) -> list[dict[str, Any]]:
        """Runner 在 on_load 前调用；冲突版本不向宿主注册同名工具。"""
        self._load_planner_host_rules()
        components = super().get_components()
        self._planner_stop_registered = not (self._planner_host_block_reason() or self._planner_stop_block_reason())
        self._planner_stop_active = self._planner_stop_requested()
        stop_entry = next(entry for entry in components if entry["type"] == "TOOL" and entry["name"] == "stop")
        if self._planner_stop_registered:
            stop_entry["metadata"]["enabled"] = self._planner_stop_active
            return components
        return [entry for entry in components if entry is not stop_entry]

    async def _sync_planner_stop(self) -> None:
        requested = self._planner_stop_requested()
        if not self._planner_stop_registered or requested == self._planner_stop_active:
            return
        component = self.ctx.component
        toggle = component.enable_component if requested else component.disable_component
        try:
            result = await toggle(f"{self.ctx.plugin_id}.stop", "TOOL")
        except Exception as exc:
            self.ctx.logger.warning("同步 stop 工具开关失败：%s", exc)
            return
        if not isinstance(result, dict) or result.get("success") is not True:
            self.ctx.logger.warning("宿主未确认 stop 工具开关：%s", result)
            return
        self._planner_stop_active = requested

    @Tool(
        "stop",
        description=_STOP_DESCRIPTION,
        parameters={"type": "object", "properties": {}, "required": []},
        visibility="visible",
    )
    async def handle_legacy_planner_stop(self, **kwargs: Any) -> dict[str, Any]:
        if not self._planner_stop_active or not self._planner_stop_requested():
            return {"success": False, "error": "插件版 stop 未启用"}
        return {"success": True, "content": "已结束本轮思考，等待新消息。", "stop_after_execution": True}

    @HookHandler(
        "maisaka.planner.after_response",
        name="legacy_planner_stop",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
    )
    async def handle_legacy_planner_stop_response(self, **kwargs: Any) -> dict[str, Any] | None:
        """能直接执行 stop 时保留工具名；有同批动作时用无参 wait 截断。"""
        session_id = kwargs.get("session_id")
        if (
            not self._planner_stop_active or not self._planner_stop_requested()
            or not isinstance(session_id, str) or not session_id or session_id.startswith("focus:")
        ):
            return None
        items = kwargs.get("output_items")
        if not isinstance(items, list):
            return None
        calls = {}
        for index, item in enumerate(items):
            if not isinstance(item, dict) or item.get("item_type") != "FunctionCallItem":
                continue
            call = item.get("tool_call")
            if isinstance(call, dict):
                calls[index] = call

        stop_index = next(
            (index for index, call in calls.items() if call.get("func_name") == "stop" and call.get("args") == {}),
            None,
        )
        if stop_index is None or len(calls) == 1:
            return None
        silent_waits = {
            index for index, call in calls.items() if call.get("func_name") == "wait" and call.get("args") == {}
        }
        if len(calls) == 1 + len(silent_waits):
            rewritten = [item for index, item in enumerate(items) if index not in silent_waits]
        else:
            rewritten = list(items)
            rewritten[stop_index] = {
                **items[stop_index], "tool_call": {**calls[stop_index], "func_name": "wait", "args": {}},
            }
        return {"modified_kwargs": {**kwargs, "output_items": rewritten}}

    @HookHandler(
        "maisaka.planner.before_request",
        name="limit_planner_timed_waits",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
    )
    async def handle_planner_wait_limit(self, **kwargs):
        """达到上限时，主 Planner 和轻量补全共用只允许无参 wait 的声明。"""
        config = self.config.planner_wait
        session_id = kwargs.get("session_id")
        if (
            not self.config.plugin.enabled or not config.enabled
            or self._planner_wait_block_reason()
            or not isinstance(session_id, str) or not session_id or session_id.startswith("focus:")
        ):
            return None

        items = kwargs.get("items")
        tools = kwargs.get("tool_definitions")
        if not isinstance(items, list) or not isinstance(tools, list):
            return None
        for index, tool in enumerate(tools):
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict) or function.get("name") != "wait":
                continue
            schema = function.get("parameters")
            properties = schema.get("properties") if isinstance(schema, dict) else None
            if not isinstance(properties, dict) or properties.keys() != {"seconds"}:
                return None
            if count_timed_waits(items) < config.max_consecutive_waits:
                return None
            restricted_tools = list(tools)
            restricted_tools[index] = {
                **tool,
                "function": {
                    **function,
                    "description": "结束本轮思考，不发送消息，等待新消息。不填写任何参数；需要回复时只调用 reply。",
                    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                },
            }
            # The host replaces the whole hook payload before invoking the next plugin.
            return {"modified_kwargs": {**kwargs, "tool_definitions": restricted_tools}}
        return None
