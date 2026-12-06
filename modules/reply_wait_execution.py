"""Run an interruptible wait after the native reply tool finishes."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
import json
import time
from typing import Any
import uuid

from maibot_sdk import HookHandler, Tool
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder


REPLY_WAIT_TOOL = "bpp_reply_wait"
MAX_REPLY_WAIT_SECONDS = 55
_TICKET_LIFETIME_SECONDS = 300
_MAX_TRACKED_TURNS = 512


@dataclass
class _ReplyWait:
    ticket: str
    call_id: str
    turn_id: str
    seconds: float
    created_at: datetime
    expires_at: float
    stop_if_unverified: bool
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    claimed: bool = False


class ReplyWaitExecutionMixin:
    def _reply_wait_state(self) -> tuple[OrderedDict[str, _ReplyWait], OrderedDict[str, tuple[str, set[str]]]]:
        if not hasattr(self, "_reply_wait_pending"):
            self._reply_wait_pending = OrderedDict()
            self._reply_wait_turns = OrderedDict()
            self._reply_wait_available_until = OrderedDict()
            self._reply_wait_manual_decisions = OrderedDict()
        return self._reply_wait_pending, self._reply_wait_turns

    def _reply_wait_available(self, session_id: str) -> bool:
        self._reply_wait_state()
        return self._reply_wait_available_until.get(session_id, 0) > time.monotonic()

    def _note_manual_reply_wait(self, session_id: str, turn_id: str, call_id: str) -> None:
        decisions = self._reply_wait_manual_decisions
        decisions[session_id] = turn_id, call_id
        decisions.move_to_end(session_id)
        if len(decisions) > _MAX_TRACKED_TURNS:
            decisions.popitem(last=False)

    def _has_manual_reply_wait(self, session_id: str, turn_id: str, call_id: str) -> bool:
        return self._reply_wait_manual_decisions.get(session_id) == (turn_id, call_id)

    def _stage_reply_wait(
        self,
        session_id: str,
        reply_call_id: str,
        seconds: float,
        *,
        logical_turn_id: str,
        max_per_turn: int = 3,
        stop_if_unverified: bool = True,
    ) -> str:
        if (
            not session_id or not reply_call_id or not logical_turn_id
            or not 0 < seconds <= MAX_REPLY_WAIT_SECONDS or max_per_turn < 1
        ):
            return ""
        pending, turns = self._reply_wait_state()
        now = time.monotonic()
        current = pending.get(session_id)
        if current and current.expires_at > now:
            if current.claimed:
                return ""
            if (current.turn_id, current.call_id) == (logical_turn_id, reply_call_id):
                return current.ticket

        turn_id, calls = turns.get(session_id, ("", set()))
        if turn_id != logical_turn_id:
            calls = set()
        if reply_call_id in calls or len(calls) >= max_per_turn:
            return ""
        calls.add(reply_call_id)
        turns[session_id] = logical_turn_id, calls
        turns.move_to_end(session_id)
        if len(turns) > _MAX_TRACKED_TURNS:
            turns.popitem(last=False)
        wait = _ReplyWait(
            ticket=uuid.uuid4().hex,
            call_id=reply_call_id,
            turn_id=logical_turn_id,
            seconds=seconds,
            created_at=datetime.now(),
            expires_at=now + _TICKET_LIFETIME_SECONDS,
            stop_if_unverified=stop_if_unverified,
        )
        pending[session_id] = wait
        pending.move_to_end(session_id)
        if len(pending) > _MAX_TRACKED_TURNS:
            _, previous = pending.popitem(last=False)
            previous.arrived.set()
        return wait.ticket

    def _release_reply_waits(self) -> None:
        pending, turns = self._reply_wait_state()
        for wait in pending.values():
            wait.arrived.set()
        pending.clear()
        turns.clear()
        self._reply_wait_available_until.clear()
        self._reply_wait_manual_decisions.clear()

    @HookHandler(
        "maisaka.planner.before_request",
        name="hide_bpp_reply_wait_tool",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
    )
    async def hide_bpp_reply_wait_tool(self, **kwargs: Any) -> dict[str, Any] | None:
        definitions = kwargs.get("tool_definitions")
        stream = kwargs.get("session_id")
        if not isinstance(definitions, list) or not isinstance(stream, str) or not stream:
            return None
        self._reply_wait_state()
        visible = []
        for item in definitions:
            function = item.get("function") if isinstance(item, dict) else None
            if not isinstance(function, dict) or function.get("name") != REPLY_WAIT_TOOL:
                visible.append(item)
        if len(visible) != len(definitions):
            # The host has already checked which tools this conversation can use.
            self._reply_wait_available_until[stream] = time.monotonic() + _TICKET_LIFETIME_SECONDS
            self._reply_wait_available_until.move_to_end(stream)
            if len(self._reply_wait_available_until) > _MAX_TRACKED_TURNS:
                self._reply_wait_available_until.popitem(last=False)
            return {"modified_kwargs": {**kwargs, "tool_definitions": visible}}
        self._reply_wait_available_until.pop(stream, None)
        return None

    @HookHandler(
        "chat.receive.after_process",
        name="wake_bpp_reply_wait",
        mode=HookMode.OBSERVE,
        order=HookOrder.NORMAL,
    )
    async def wake_bpp_reply_wait(self, **kwargs: Any) -> None:
        message = kwargs.get("message")
        if not isinstance(message, dict) or not message.get("message_id"):
            return
        pending, _ = self._reply_wait_state()
        wait = pending.get(str(message.get("session_id") or ""))
        if (
            wait and wait.expires_at > time.monotonic()
            and not message.get("is_notify") and not message.get("is_command")
            and not self._is_self_message(message)
        ):
            wait.arrived.set()

    async def _reply_wait_delivery(self, session_id: str, wait: _ReplyWait) -> bool | None:
        """Read the exact native tool receipt already written before this tool runs."""
        try:
            row = await asyncio.wait_for(self.ctx.db.query(
                "ToolRecord",
                filters={"tool_id": wait.call_id, "tool_name": "reply", "session_id": session_id},
                order_by=["-timestamp"], limit=1, single_result=True,
            ), timeout=3)
            if not isinstance(row, dict) or not isinstance(row.get("tool_data"), str):
                return None
            if datetime.fromisoformat(row["timestamp"]) < wait.created_at:
                return None
            data = json.loads(row["tool_data"])
        except (TimeoutError, OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            self.ctx.logger.warning("无法读取自动等待对应的回复回执：%s", exc)
            return None
        if (
            not isinstance(data, dict) or type(data.get("success")) is not bool
            or data.get("call_id") != wait.call_id or data.get("session_id") != session_id
        ):
            return None
        return data["success"]

    @Tool(
        REPLY_WAIT_TOOL,
        description="插件调度的回复后等待。只有对应聊天流的单次凭证可以启动。",
        parameters={
            "type": "object", "properties": {"ticket": {"type": "string"}},
            "required": ["ticket"], "additionalProperties": False,
        },
        visibility="visible",
        timeout_ms=60000,
    )
    async def handle_bpp_reply_wait(self, ticket: str = "", stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        pending, _ = self._reply_wait_state()
        wait = pending.get(stream_id)
        if not wait or wait.ticket != ticket or wait.claimed or wait.expires_at <= time.monotonic():
            return {"success": False, "error": "没有可执行的回复后等待凭证。"}
        wait.claimed = True
        try:
            delivered = await self._reply_wait_delivery(stream_id, wait)
            if delivered is False:
                return {"success": True, "content": "回复未成功，跳过回复后等待。"}
            if delivered is None or not self.config.plugin.enabled:
                return {
                    "success": True, "content": "未执行回复后等待。",
                    "stop_after_execution": wait.stop_if_unverified,
                }
            try:
                await asyncio.wait_for(wait.arrived.wait(), timeout=wait.seconds)
                content = ("回复后等待已取消。" if pending.get(stream_id) is not wait
                           else "收到同一会话的新消息，本次等待结束。")
            except TimeoutError:
                content = "等待期间没有新消息，本轮结束。"
            # The receive hook precedes host filtering and queueing. Ending the batch
            # lets the host decide whether real pending input starts the next round.
            return {"success": True, "content": content, "stop_after_execution": True}
        finally:
            if pending.get(stream_id) is wait:
                pending.pop(stream_id)
