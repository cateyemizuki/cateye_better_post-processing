"""离线验证 Planner 定时等待。运行 python -m pytest checks/planner_wait_regression.py。"""

import asyncio
import importlib
import json
import logging
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from maibot_sdk.config import generate_plugin_config_schema


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "bpp_wait_" + ROOT.name.replace("-", "_").replace(".", "_")
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
planner_wait = importlib.import_module(PACKAGE + ".modules.planner_wait")
implementation = importlib.import_module(PACKAGE + ".plugin")

TOOLS = [
    {"type": "function", "function": {"name": "reply", "parameters": {"type": "object"}}},
    {"type": "function", "function": {
        "name": "wait", "description": "定时等待或结束本轮",
        "parameters": {"type": "object", "properties": {"seconds": {"type": "integer"}},
                       "additionalProperties": False},
    }},
]


def proposal(name, args, call_id, turn_id="turn"):
    return {"item_type": "FunctionCallItem", "meta": {"logical_turn_id": turn_id},
            "tool_call": {"call_id": call_id, "func_name": name, "args": args}}


def receipt(call, *, success=True, output=""):
    return {"item_type": "FunctionCallOutputItem", "meta": call["meta"],
            "call_id": call["tool_call"]["call_id"], "tool_name": call["tool_call"]["func_name"],
            "success": success, "output": output}


@pytest.fixture(autouse=True)
def compatibility_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIBOT_HOST_VERSION", "1.4.6")
    path = tmp_path / "planner_host_compatibility.json"
    monkeypatch.setattr(planner_wait, "_COMPATIBILITY_FILE", path)
    return path


def harness(*, plugin_enabled=True, **config):
    plugin = implementation.BetterPostProcessingPlugin()
    plugin._plugin_config_instance = implementation.BetterPostProcessingConfig(
        plugin=implementation.PluginSectionConfig(enabled=plugin_enabled),
        planner_wait=planner_wait.PlannerWaitSectionConfig(**config),
    )
    plugin._ctx = SimpleNamespace(logger=logging.getLogger("bpp.planner.regression"))
    plugin._registered_components = plugin.get_components()
    return plugin


async def apply(plugin, items, session_id="chat-a", tools=TOOLS):
    result = await plugin.handle_planner_wait_limit(session_id=session_id, items=items, tool_definitions=tools)
    return result["modified_kwargs"]["tool_definitions"] if result else tools


def test_default_first_wait_passes_second_is_silent():
    plugin = harness()
    assert plugin.config.planner_wait.enabled is True
    assert plugin.config.planner_wait.max_consecutive_waits == 1
    first = proposal("wait", {"seconds": 600}, "wait-1")
    original_tools = deepcopy(TOOLS)
    assert asyncio.run(apply(plugin, [])) == original_tools
    restricted = asyncio.run(apply(plugin, [first, receipt(first)]))
    assert restricted[0] == original_tools[0]
    assert restricted[1]["function"]["parameters"] == {
        "type": "object", "properties": {}, "additionalProperties": False,
    }
    assert TOOLS == original_tools


def test_wait_limit_keeps_the_full_payload_for_later_hooks():
    plugin = harness()
    first = proposal("wait", {"seconds": 600}, "wait-1")
    payload = {"session_id": "chat-a", "items": [first, receipt(first)], "tool_definitions": TOOLS,
               "item_schema_version": 1, "selected_history_count": 7, "selection_reason": "test"}
    rewritten = asyncio.run(plugin.handle_planner_wait_limit(**payload))["modified_kwargs"]
    assert rewritten == {**payload, "tool_definitions": asyncio.run(apply(plugin, payload["items"]))}
    assert rewritten["tool_definitions"][1]["function"]["parameters"]["properties"] == {}


@pytest.mark.parametrize("reply_succeeded", [True, False])
def test_executed_reply_resets_before_next_wait(reply_succeeded):
    first = proposal("wait", {"seconds": 600}, "wait-1")
    reply = proposal("reply", {}, "reply")
    second = proposal("wait", {"seconds": 0}, "wait-2")
    history = [first, receipt(first), reply, receipt(reply, success=reply_succeeded, output="tool invoked")]
    plugin = harness()
    assert asyncio.run(apply(plugin, history)) is TOOLS
    assert asyncio.run(apply(plugin, [*history, second, receipt(second)])) is not TOOLS


def test_unexecuted_and_failed_waits_do_not_count():
    first = proposal("wait", {"seconds": 600}, "interrupted")
    invalid = proposal("wait", {"seconds": 60}, "failed")
    silent = proposal("wait", {}, "silent")
    wrong_turn = {**receipt(first), "meta": {"logical_turn_id": "other"}}
    history = [first, wrong_turn, invalid, receipt(invalid, success=False), silent, receipt(silent)]
    assert asyncio.run(apply(harness(), history)) is TOOLS


def test_unexecuted_reply_does_not_reset():
    first = proposal("wait", {"seconds": 600}, "wait")
    skipped = proposal("reply", {}, "skipped")
    history = [first, receipt(first), skipped,
               receipt(skipped, success=False, output="未执行：前面的 reply 已选择 after_reply=wait。"),
               proposal("reply", {}, "interrupted")]
    assert asyncio.run(apply(harness(), history)) is not TOOLS


def test_concurrent_streams_are_independent_and_use_current_receipts():
    async def scenario():
        plugin = harness()
        first = proposal("wait", {"seconds": 600}, "shared-id")
        result = await asyncio.gather(apply(plugin, [first, receipt(first)], "chat-a"),
                                      apply(plugin, [first], "chat-b"),
                                      apply(plugin, [], "chat-c"))
        assert result[0] is not TOOLS
        assert result[1] is TOOLS
        assert result[2] is TOOLS
        assert await apply(plugin, [], "chat-a") is TOOLS

    asyncio.run(scenario())


@pytest.mark.parametrize("version", ["1.4.0", "1.4.1", "1.4.2", "1.4.3", "1.4.4rc1", ""])
def test_old_or_unverified_host_untouched(monkeypatch, version):
    monkeypatch.setenv("MAIBOT_HOST_VERSION", version)
    first = proposal("wait", {"seconds": 600}, "wait")
    assert asyncio.run(apply(harness(), [first, receipt(first)])) is TOOLS


def test_config_and_focus_boundaries(monkeypatch):
    monkeypatch.setenv("MAIBOT_HOST_VERSION", "v1.4.4")
    first = proposal("wait", {"seconds": 600}, "wait-1")
    second = proposal("wait", {"seconds": 120}, "wait-2")
    history = [first, receipt(first)]
    assert asyncio.run(apply(harness(enabled=False), history)) is TOOLS
    assert asyncio.run(apply(harness(plugin_enabled=False), history)) is TOOLS
    assert asyncio.run(apply(harness(), history, "focus:shared")) is TOOLS
    assert asyncio.run(apply(harness(max_consecutive_waits=2), history)) is TOOLS
    assert asyncio.run(apply(harness(max_consecutive_waits=2), [*history, second, receipt(second)])) is not TOOLS


def stop_components(plugin):
    return [entry for entry in plugin._registered_components if entry["type"] == "TOOL" and entry["name"] == "stop"]


def test_defaults_create_compatibility_file_and_visible_stop(compatibility_file):
    plugin = harness()
    assert plugin.config.planner_wait.stop_enabled is True
    section = generate_plugin_config_schema(implementation.BetterPostProcessingConfig)["sections"]["planner_wait"]
    assert section["title"] == "planner行为调控"
    assert section["fields"]["enabled"]["label"] == "启用连续定时等待限制"
    assert section["fields"]["max_consecutive_waits"]["label"] == "连续定时等待上限"
    assert section["fields"]["stop_enabled"]["label"] == "启用旧版 stop 工具"
    assert json.loads(compatibility_file.read_text(encoding="utf-8")) == {
        "plugin_version": implementation.SUPPORTED_CONFIG_VERSION,
        "disabled_host_versions": ["1.4.0", "1.4.1", "1.4.2", "1.4.3"],
        "host_versions_with_stop": ["1.4.0", "1.4.1", "1.4.2", "1.4.3"],
    }
    stop, = stop_components(plugin)
    assert stop["metadata"]["visibility"] == "visible"
    assert stop["metadata"]["description"] == "不发送回复，结束本轮思考并等待新消息；无需继续行动时单独调用。"
    assert stop["metadata"]["parameters_raw"] == {"type": "object", "properties": {}, "required": []}


def test_upgrade_preserves_lists_and_does_not_downgrade_file(compatibility_file):
    compatibility_file.write_text(json.dumps({
        "plugin_version": "2.5.3",
        "disabled_host_versions": ["v1.4.41", "1.4.42"],
        "host_versions_with_stop": ["1.4.43", "1.4.44"],
    }), encoding="utf-8")
    harness()
    upgraded = compatibility_file.read_bytes()
    rules = json.loads(upgraded)
    assert rules["plugin_version"] == implementation.SUPPORTED_CONFIG_VERSION
    assert rules["disabled_host_versions"][-2:] == ["1.4.41", "1.4.42"]
    assert rules["host_versions_with_stop"][-2:] == ["1.4.43", "1.4.44"]
    assert "1.4.0" in rules["disabled_host_versions"]
    planner_wait.load_planner_host_rules(compatibility_file, "2.5.3")
    harness()
    assert compatibility_file.read_bytes() == upgraded


@pytest.mark.parametrize("disabled, native_stop", [(True, False), (False, True), (True, True)])
def test_host_rules_separate_module_and_stop_silence(compatibility_file, disabled, native_stop):
    compatibility_file.write_text(json.dumps({
        "plugin_version": implementation.SUPPORTED_CONFIG_VERSION,
        "disabled_host_versions": ["1.4.6"] if disabled else [],
        "host_versions_with_stop": ["1.4.6"] if native_stop else [],
    }), encoding="utf-8")
    plugin = harness()
    first = proposal("wait", {"seconds": 600}, "wait")
    assert (asyncio.run(apply(plugin, [first, receipt(first)])) is TOOLS) == disabled
    assert not stop_components(plugin)
    assert not asyncio.run(plugin.handle_legacy_planner_stop())["success"]
    rows = plugin._planner_behavior_status_rows()
    assert [row["state"] for row in rows] == (["可用", "静默"] if disabled else ["可用", "可用", "静默"])
    assert ("禁用名单" if disabled else "已有 stop") in rows[-1]["detail"]


def test_invalid_compatibility_file_fails_closed_without_overwriting(compatibility_file):
    compatibility_file.write_text("null", encoding="utf-8")
    plugin = harness()
    assert not stop_components(plugin)
    assert plugin._planner_behavior_status_rows()[-1]["state"] == "静默"
    assert compatibility_file.read_text(encoding="utf-8") == "null"


def test_legacy_host_cannot_be_made_to_execute_unsafe_wait(monkeypatch, compatibility_file):
    monkeypatch.setenv("MAIBOT_HOST_VERSION", "1.4.3")
    compatibility_file.write_text(json.dumps({
        "plugin_version": implementation.SUPPORTED_CONFIG_VERSION,
        "disabled_host_versions": [],
        "host_versions_with_stop": [],
    }), encoding="utf-8")
    plugin = harness()
    prior = proposal("wait", {"seconds": 60}, "wait")
    assert asyncio.run(apply(plugin, [prior, receipt(prior)])) is TOOLS
    assert not stop_components(plugin)


def test_stop_respects_switch_independent_of_wait():
    disabled = harness(stop_enabled=False)
    disabled_stop, = stop_components(disabled)
    assert disabled_stop["metadata"]["enabled"] is False
    assert not asyncio.run(disabled.handle_legacy_planner_stop())["success"]
    inactive_stop, = stop_components(harness(plugin_enabled=False))
    assert inactive_stop["metadata"]["enabled"] is False
    plugin = harness(enabled=False)
    assert stop_components(plugin)
    assert asyncio.run(plugin.handle_legacy_planner_stop()) == {
        "success": True, "content": "已结束本轮思考，等待新消息。", "stop_after_execution": True,
    }
    plugin.config.planner_wait.stop_enabled = False
    assert not asyncio.run(plugin.handle_legacy_planner_stop())["success"]
    assert plugin._planner_behavior_status_rows()[-1]["state"] == "异常"


def test_planner_config_is_second_section():
    schema = generate_plugin_config_schema(implementation.BetterPostProcessingConfig)
    sections = schema["sections"]
    assert sorted(sections, key=lambda key: sections[key]["order"])[:3] == ["plugin", "planner_wait", "quote_reply"]
    assert list(implementation.BetterPostProcessingConfig().model_dump())[:3] == ["plugin", "planner_wait", "quote_reply"]


@pytest.mark.parametrize("initial_enabled", [True, False])
def test_hot_config_update_syncs_stop_with_host(initial_enabled):
    plugin = harness(stop_enabled=initial_enabled)
    enable = AsyncMock(return_value={"success": True})
    disable = AsyncMock(return_value={"success": True})
    plugin.ctx.plugin_id = "github.cateye.better-post-processing"
    plugin.ctx.component = SimpleNamespace(enable_component=enable, disable_component=disable)
    plugin._cross_chat_recall_on_config_update = AsyncMock()
    plugin._self_reply_guard_on_config_update = lambda: None

    async def run():
        plugin.config.planner_wait.stop_enabled = not initial_enabled
        await plugin.on_config_update("self", {}, "")
        assert (await plugin.handle_legacy_planner_stop())["success"] is not initial_enabled
        assert plugin._planner_behavior_status_rows()[-1]["state"] == ("已关闭" if initial_enabled else "可用")
        await plugin.on_config_update("self", {}, "")

    asyncio.run(run())
    expected, unused = (disable, enable) if initial_enabled else (enable, disable)
    expected.assert_awaited_once_with("github.cateye.better-post-processing.stop", "TOOL")
    unused.assert_not_awaited()


def test_hot_config_does_not_enable_native_stop(monkeypatch):
    monkeypatch.setenv("MAIBOT_HOST_VERSION", "1.4.3")
    plugin = harness(stop_enabled=False)
    plugin.config.planner_wait.stop_enabled = True
    asyncio.run(plugin._sync_planner_stop())
    assert not stop_components(plugin)


def test_standalone_stop_keeps_its_name():
    hook = harness().handle_legacy_planner_stop_response
    items = [{"item_type": "AssistantMessageItem"}, proposal("stop", {}, "stop")]
    assert asyncio.run(hook(session_id="chat", output_items=items)) is None


@pytest.mark.parametrize("stop_first", [False, True])
def test_stop_drops_redundant_silent_wait(stop_first):
    hook = harness().handle_legacy_planner_stop_response
    thought = {"item_type": "ReasoningItem"}
    stop = proposal("stop", {}, "stop")
    silent_wait = proposal("wait", {}, "wait")
    items = [thought, stop, silent_wait] if stop_first else [silent_wait, thought, stop]
    original = deepcopy(items)
    payload = {"session_id": "chat", "output_items": items, "item_schema_version": 1}
    result = asyncio.run(hook(**payload))["modified_kwargs"]
    assert result == {**payload, "output_items": [thought, stop]}
    assert items == original


@pytest.mark.parametrize("name, args, include_silent_wait", [
    ("reply", {}, False),
    ("wait", {"seconds": 60}, False),
    ("wait", {"seconds": 0}, False),
    ("reply", {}, True),
])
def test_stop_reuses_silent_wait_when_batch_contains_other_actions(name, args, include_silent_wait):
    plugin = harness()
    stop = proposal("stop", {}, "stop")
    other = proposal(name, args, "other")
    items = [other, stop]
    if include_silent_wait:
        items.append(proposal("wait", {}, "redundant-wait"))
    original = deepcopy(items)
    hook = plugin.handle_legacy_planner_stop_response
    payload = {"session_id": "chat", "output_items": items, "prompt_tokens": 17, "selection_reason": "test"}
    result = asyncio.run(hook(**payload))["modified_kwargs"]
    assert result == {**payload, "output_items": [other, proposal("wait", {}, "stop"), *items[2:]]}
    assert items == original
    assert asyncio.run(hook(session_id="focus:scope", output_items=items)) is None
    assert asyncio.run(harness(stop_enabled=False).handle_legacy_planner_stop_response(
        session_id="chat", output_items=items,
    )) is None


@pytest.mark.parametrize("version, expected", [("1.4.3", "禁用名单"), ("1.4.6", "连续等待上限 1 次")])
def test_bpp_renders_planner_section_in_panel_and_text(monkeypatch, version, expected):
    monkeypatch.setenv("MAIBOT_HOST_VERSION", version)
    plugin = harness()
    plugin.ctx.render = SimpleNamespace(html2png=AsyncMock(return_value={"success": True, "image_base64": "png"}))
    plugin.ctx.send = SimpleNamespace(forward=AsyncMock(return_value=True))
    assert asyncio.run(plugin._bpp_send_status("chat", platform="qq"))
    rendered = plugin.ctx.render.html2png.call_args
    html = str(rendered)
    assert "planner行为调控" in html and expected in html
    node, = plugin.ctx.send.forward.call_args.args[0]
    assert node["segments"][0]["type"] == "image"
    status_text = plugin.ctx.send.forward.call_args.kwargs["processed_plain_text"]
    assert "〔06 Planner〕" in status_text and expected in status_text


def reply_output(**args):
    item = proposal("reply", {"reply_reference": "test reply", **args}, "reply-1")
    item["meta"].update(item_id="reply-item", timestamp="2026-12-02T12:00:00")
    return item


def mark_wait_available(plugin, stream):
    internal = {"type": "function", "function": {"name": planner_wait.REPLY_WAIT_TOOL}}
    result = asyncio.run(plugin.hide_bpp_reply_wait_tool(session_id=stream, tool_definitions=[*TOOLS, internal]))
    assert result["modified_kwargs"]["tool_definitions"] == TOOLS


def test_automatic_reply_wait_uses_defaults_and_keeps_original_items(monkeypatch):
    plugin = harness()
    mark_wait_available(plugin, "group")
    mark_wait_available(plugin, "private")
    stage = plugin._stage_reply_wait = Mock(return_value="ticket")
    monkeypatch.setattr(planner_wait.random, "random", lambda: 0.49)
    original = [reply_output()]
    result = asyncio.run(plugin.handle_automatic_reply_wait(session_id="group", output_items=original))
    first, wait = result["modified_kwargs"]["output_items"]
    assert first["tool_call"]["args"]["after_reply"] == "continue"
    assert wait["tool_call"]["func_name"] == planner_wait.REPLY_WAIT_TOOL
    assert wait["tool_call"]["args"] == {"ticket": "ticket"}
    assert wait["meta"]["logical_turn_id"] == first["meta"]["logical_turn_id"]
    assert wait["meta"]["item_id"] != first["meta"]["item_id"]
    assert "after_reply" not in original[0]["tool_call"]["args"]
    stage.assert_called_once_with("group", "reply-1", 15, logical_turn_id="turn", max_per_turn=3,
                                  stop_if_unverified=True)

    monkeypatch.setattr(planner_wait.random, "random", lambda: 0.5)
    assert asyncio.run(plugin.handle_automatic_reply_wait(session_id="private", output_items=original)) is None
    assert stage.call_count == 1


@pytest.mark.parametrize("policy,seconds,roll", [
    ({"mode": "companion", "seconds": 6, "probability": 1.0}, 6, 0.99),
    ({"mode": "dynamic", "seconds": 45, "probability": 0.75}, 30, 0.7),
    ({"mode": "disabled"}, None, 0.0),
])
def test_automatic_reply_wait_respects_linked_policy(monkeypatch, policy, seconds, roll):
    plugin = harness()
    mark_wait_available(plugin, "private")
    api = AsyncMock(return_value={"success": True, "result": policy})
    plugin.ctx.api = SimpleNamespace(call=api)
    stage = plugin._stage_reply_wait = Mock(return_value="ticket")
    monkeypatch.setattr(planner_wait.random, "random", lambda: roll)
    result = asyncio.run(plugin.handle_automatic_reply_wait(
        session_id="private", output_items=[reply_output()], selection_reason="history", selected_history_count=4,
    ))
    api.assert_awaited_once_with(
        "cateye.life_belonging_to_maimai.reply_wait_policy", version="1", session_id="private",
        logical_turn_id="turn", call_id="reply-1", selection_reason="history", selected_history_count=4,
        base_seconds=15, base_probability=0.5,
    )
    if seconds is None:
        assert result is None
        stage.assert_not_called()
    else:
        assert result["modified_kwargs"]["output_items"]
        stage.assert_called_once_with("private", "reply-1", seconds, logical_turn_id="turn", max_per_turn=3,
                                      stop_if_unverified=True)


def test_external_wait_api_uses_cap_and_preserves_explicit_or_following_tools():
    plugin = harness(auto_reply_wait_enabled=False, auto_reply_wait_max_seconds=21)
    mark_wait_available(plugin, "custom")
    stage = plugin._stage_reply_wait = Mock(return_value="ticket")
    result = asyncio.run(plugin.schedule_reply_wait("custom", [reply_output()], seconds=45))
    stage.assert_called_once_with("custom", "reply-1", 21, logical_turn_id="turn", max_per_turn=3,
                                  stop_if_unverified=True)
    assert result["applied"] is True
    for items in (
        result["output_items"],
        [reply_output(wait_seconds=40)],
        [reply_output(), proposal("lookup", {}, "lookup-1")],
        [proposal("wait", {}, "manual-wait"), reply_output()],
    ):
        assert not asyncio.run(plugin.schedule_reply_wait("custom", items))["applied"]
    assert not asyncio.run(plugin.schedule_reply_wait("focus:example", [reply_output()]))["applied"]
    assert not asyncio.run(plugin.schedule_reply_wait("unavailable", [reply_output()]))["applied"]
    assert stage.call_count == 1


def test_external_probability_is_not_rolled_again_by_auto_wait(monkeypatch):
    plugin = harness()
    mark_wait_available(plugin, "group")
    stage = plugin._stage_reply_wait = Mock(return_value="ticket")
    random_draw = Mock(side_effect=[0.4, 0.2])
    monkeypatch.setattr(planner_wait.random, "random", random_draw)
    items = [reply_output()]
    result = asyncio.run(plugin.schedule_reply_wait("group", items, probability=0.3))
    assert not result["applied"]
    assert asyncio.run(plugin.handle_automatic_reply_wait(session_id="group", output_items=items)) is None
    assert random_draw.call_count == 1
    stage.assert_not_called()


def reply_receipt(stream, call, success=True):
    return {
        "timestamp": datetime.now().isoformat(),
        "tool_data": json.dumps({"session_id": stream, "call_id": call, "success": success}),
    }


def test_reply_wait_timeout_uses_delivery_receipt_and_stops_batch():
    async def scenario():
        plugin = harness()
        ticket = plugin._stage_reply_wait("private", "reply-1", 0.025, logical_turn_id="turn")
        query = AsyncMock(return_value=reply_receipt("private", "reply-1"))
        plugin.ctx.db = SimpleNamespace(query=query)
        await plugin.wake_bpp_reply_wait(message={"session_id": "other", "message_id": "another-session"})
        await plugin.wake_bpp_reply_wait(message={"session_id": "private", "message_id": "notice", "is_notify": True})
        await plugin.wake_bpp_reply_wait(message={
            "session_id": "private", "message_id": "self", "account_id": "bot",
            "message_info": {"user_info": {"user_id": "bot"}},
        })
        assert not (await plugin.handle_bpp_reply_wait(ticket, "other"))["success"]
        result = await plugin.handle_bpp_reply_wait(ticket, "private")
        assert result == {"success": True, "content": "等待期间没有新消息，本轮结束。",
                          "stop_after_execution": True}
        query.assert_awaited_once_with("ToolRecord", filters={
            "tool_id": "reply-1", "tool_name": "reply", "session_id": "private",
        }, order_by=["-timestamp"], limit=1, single_result=True)
        assert not (await plugin.handle_bpp_reply_wait(ticket, "private"))["success"]

    asyncio.run(scenario())


def test_reply_wait_wakes_for_same_stream_and_preserves_host_message_scheduling():
    async def scenario():
        plugin = harness()
        receipt_requested = asyncio.Event()

        async def read(*args, **kwargs):
            receipt_requested.set()
            return reply_receipt("private", "reply-1")

        plugin.ctx.db = SimpleNamespace(query=read)
        ticket = plugin._stage_reply_wait("private", "reply-1", 30, logical_turn_id="turn")
        task = asyncio.create_task(plugin.handle_bpp_reply_wait(ticket, "private"))
        await receipt_requested.wait()
        await plugin.wake_bpp_reply_wait(message={"session_id": "private", "message_id": "new-user-message"})
        result = await asyncio.wait_for(task, timeout=0.3)
        assert result == {"success": True, "content": "收到同一会话的新消息，本次等待结束。",
                          "stop_after_execution": True}

    asyncio.run(scenario())


def test_reply_wait_failed_reply_can_continue_and_quota_resets_next_turn():
    async def scenario():
        plugin = harness()
        for index in range(1, 4):
            call_id = f"reply-{index}"
            ticket = plugin._stage_reply_wait("group", call_id, 30, logical_turn_id="old")
            assert ticket and plugin._stage_reply_wait("group", call_id, 1, logical_turn_id="old") == ticket
            plugin.ctx.db = SimpleNamespace(query=AsyncMock(return_value=reply_receipt("group", call_id, False)))
            result = await asyncio.wait_for(plugin.handle_bpp_reply_wait(ticket, "group"), timeout=0.3)
            assert result["success"] and not result.get("stop_after_execution")
        assert not plugin._stage_reply_wait("group", "reply-4", 30, logical_turn_id="old")
        assert plugin._stage_reply_wait("group", "reply-5", 30, logical_turn_id="new")

    asyncio.run(scenario())
