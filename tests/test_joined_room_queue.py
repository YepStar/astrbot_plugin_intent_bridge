import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.star import star_map

from test_bridge import event, harness

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest.importorskip("astrbot_plugin_electronic_heart.dialogue")
pytest.importorskip("astrbot_plugin_netease_browser.main")
from astrbot_plugin_electronic_heart.dialogue import budget, resolve
from astrbot_plugin_netease_browser import main as ncm


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["joined", "catalog", "followup", "invited", "stale", "other_room", "disabled"])
async def test_spoken_genre_request_reaches_queue_only_in_confirmed_room(state, monkeypatch, tmp_path):
    original = "我想听点日语流行歌"
    text = "你来选咯~" if state == "followup" else original
    message = event(text)
    bridge, context, _ = harness()
    monkeypatch.setattr(ncm.StarTools, "get_data_dir", lambda _: tmp_path / "ncm")
    music = ncm.NeteaseBrowser(context, {"owner_umo": message.unified_msg_origin, "owner_uid": "55"})
    music.store.save_cookie("test")
    music.store.data["room"] = {"id": "room"}
    music.service.room_snapshot = {
        "joined": state != "invited",
        "room_id": "old-room" if state == "other_room" else "room",
        "updated_at": time.time() - (3600 if state == "stale" else 0),
    }
    music.settings["room_control_enabled"] = state != "disabled"
    if state == "followup":
        music.pending_queue_request = {"room_id": "room", "request": original, "at": time.monotonic()}
    context.get_all_stars.return_value = [
        NS(name="astrbot_plugin_netease_browser", root_dir_name="astrbot_plugin_netease_browser",
           activated=True, reserved=False, star_cls=music)
    ]
    names = {"ncm_plan_queue", "ncm_search", "ncm_queue_add", "ncm_invite"}
    tools = [tool for tool in llm_tools.func_list if tool.name in names]
    assert {tool.name for tool in tools} == names
    for tool in tools:
        monkeypatch.setitem(star_map, tool.handler_module_path, context.get_all_stars.return_value[0])
    request = ProviderRequest(prompt=text, func_tool=ToolSet(tools=tools))
    turn = resolve(text, [], {})
    assert not turn.route
    message.set_extra("_private_dialogue", turn)
    bridge.speech_status = AsyncMock(return_value={"voice_reply": False, "speech_to_text": False})
    bridge.execute_native = AsyncMock()

    async def classify(**kwargs):
        assert "已核实当前用户与机器人同在" in kwargs["prompt"]
        assert text in kwargs["prompt"]
        if state == "followup":
            assert "当前回复是继续选曲" in kwargs["prompt"]
        return NS(completion_text=json.dumps({
            "mode": "auto", "music_actions": ["queue_add"],
            "calls": [{"name": "ncm_plan_queue", "arguments": {}}],
        }))

    context.llm_generate.side_effect = classify
    await bridge.route_speech(message, request)
    await bridge.on_request(message, request)
    bridge.execute_native.assert_not_awaited()
    if state not in {"joined", "catalog", "followup"}:
        context.llm_generate.assert_not_awaited()
        assert not turn.route
        return

    decision = message.get_extra("_intent_bridge_route")
    retained = message.get_extra("_intent_bridge_room_queue_tools")
    assert decision["music_actions"] == ["queue_add"]
    assert budget(request, turn, retained)["schema"] > 0
    assert set(retained) <= {tool.name for tool in request.func_tool.tools}
    assert request.prompt == text

    source = "https://example.org/jpop-fixture"
    tracks = (
        {"id": "101", "name": "Lemon", "artists": "米津玄師"},
        {"id": "202", "name": "夜に駆ける", "artists": "YOASOBI"},
    )
    web_search = AsyncMock(return_value=source)
    monkeypatch.setattr(ncm, "search_music_web", web_search)
    catalog = state in {"catalog", "followup"}
    music.generate = AsyncMock(side_effect=[
        {"criteria": "日语流行歌", "public_query": "J-pop Japanese singles"},
        {"tracks": [{"title": t["name"], "artist": t["artists"], "url": source, "reason": "测试发行资料"} for t in tracks]},
        {"song_ids": ["101", "202"]},
    ])
    if catalog:
        tracks = tuple({**track, "source_playlist": "日语流行精选"} for track in tracks)
        music.generate.side_effect = [
            {"criteria": "日语流行歌", "public_query": "J-pop", "playlist_query": "日语流行"},
            {"song_ids": ["101", "202"]},
        ]
    music.preferences.dialogue = AsyncMock(return_value=[])
    music.service.search = AsyncMock(side_effect=[{"status": "ok", "songs": [track]} for track in tracks])
    if catalog:
        music.service.search.side_effect = None
        music.service.search.return_value = {"status": "ok", "songs": list(tracks)}
    music.service.queue_add = AsyncMock(return_value={
        "status": "applied", "added_count": 2, "song_ids": ["101", "202"],
    })
    plan = json.loads(await music.ncm_plan_queue(message))
    assert plan["status"] == "ok"
    if catalog:
        assert plan["next_tools"] == ["ncm_queue_add"]
        assert music.generate.await_args.args[1]["request"] == original
        web_search.assert_not_awaited()
    else:
        for query in plan["song_queries"]:
            assert json.loads(await music.ncm_search(message, query))["status"] == "ok"
    result = json.loads(await music.ncm_queue_add(message, "101,202"))
    assert result["status"] == "applied" and result["added_count"] == 2
    assert music.service.queue_add.await_args.kwargs["song_ids"] == ["101", "202"]
    assert music.pending_queue_request is None
