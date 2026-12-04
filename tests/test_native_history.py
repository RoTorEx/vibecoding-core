import asyncio
import json
import plistlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from aiohttp import web

from vibecoding_core.config import Settings
from vibecoding_core.native_history import Account, NativeHistory
from vibecoding_core.native_turn import NativeTurns
from vibecoding_core.store import EngineStore


@pytest.fixture
def local_history(tmp_path):
    root = tmp_path.resolve()
    data = root / "state"
    data.mkdir()
    store = EngineStore(data / "engine.db")
    settings = Settings(data, root / "run", root, codex_command="/bin/false")
    reader = NativeHistory(settings, store, home=root)
    yield reader
    store.close()


def save_rows(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def claude_fixture(history):
    workspace = history.home / "project"
    workspace.mkdir()
    sid = str(uuid4())
    path = history.home / ".claude/projects/project" / (sid + ".jsonl")
    save_rows(
        path,
        [
            {"type": "user", "sessionId": sid, "cwd": str(workspace), "message": {"content": "Fix the form"}},
            {
                "type": "assistant",
                "sessionId": sid,
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "private reasoning"},
                        {"type": "tool_use", "input": {"value": "raw argument"}},
                        {"type": "text", "text": "The form is fixed."},
                    ]
                },
            },
            {
                "type": "user",
                "sessionId": sid,
                "isCompactSummary": True,
                "message": {"content": "internal summary"},
            },
        ],
    )
    return sid, workspace


async def test_history_and_accounts_keep_the_native_id_without_exposing_other_data(local_history):
    history = local_history
    sid, workspace = claude_fixture(history)
    account_id, profile_id = str(uuid4()), str(uuid4())
    profile = history.support / "ProviderProfiles/claude" / profile_id
    profile.mkdir(parents=True)
    (profile / "projects").symlink_to(history.home / ".claude/projects", target_is_directory=True)
    prefs = history.home / "Library/Preferences/dev.ai-fleet.plist"
    prefs.parent.mkdir()
    prefs.write_bytes(
        plistlib.dumps(
            {
                "fleet.accounts": json.dumps(
                    [
                        {
                            "id": account_id,
                            "name": "Work",
                            "email": "work@example.invalid",
                            "badgeIndex": 0,
                            "connections": [
                                {"id": "association", "providerID": "claude", "globalAssociation": True}
                            ],
                        }
                    ]
                ).encode(),
                "terminal.providerProfiles": json.dumps(
                    [
                        {
                            "providerID": "claude",
                            "accountID": account_id,
                            "credentialHomeID": profile_id,
                            "native": False,
                        }
                    ]
                ).encode(),
            }
        )
    )
    provider, selected = history.selection("claude", account_id)
    assert selected.root == profile
    assert selected.label == "α · Work"
    records = await history.list(provider, selected, "form", 0)
    assert records["sessions"][0]["id"] == sid
    item = await history.get(provider, selected, sid)
    assert item.cwd == str(workspace)
    conversation = await history.conversation(provider, item, None)
    assert [(row["role"], row["text"]) for row in conversation["messages"]] == [
        ("user", "Fix the form"),
        ("assistant", "The form is fixed."),
    ]
    assert "private reasoning" not in json.dumps(conversation)
    assert "raw argument" not in json.dumps(conversation)
    with pytest.raises(ValueError):
        history.selection("codex", account_id)


async def test_codex_history_renders_paginated_and_legacy_events(local_history):
    history = local_history
    provider, account = history.selection("codex", "native")
    sid = str(uuid4())
    transcript = account.root / f"sessions/2026/12/04/rollout-{sid}.jsonl"

    def completed(kind, content):
        return {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {"type": kind, "content": content},
            },
        }

    save_rows(
        transcript,
        [
            {"type": "session_meta", "payload": {"id": sid, "cwd": str(history.home), "source": "cli"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Earlier question"}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "Earlier answer"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Hidden context"}],
                },
            },
            completed("UserMessage", [{"type": "text", "text": "Check the form"}]),
            completed("Reasoning", [{"type": "Text", "text": "Private reasoning"}]),
            completed("AgentMessage", [{"type": "Text", "text": "The form works."}]),
        ],
    )
    item = await history.get(provider, account, sid)
    conversation = await history.conversation(provider, item, None)
    assert [(row["role"], row["text"]) for row in conversation["messages"]] == [
        ("user", "Earlier question"),
        ("assistant", "Earlier answer"),
        ("user", "Check the form"),
        ("assistant", "The form works."),
    ]


async def test_qwen_history_uses_text_parts_without_thoughts_or_tool_data(local_history):
    history = local_history
    provider, account = history.selection("qwen", "native")
    sid = str(uuid4())
    transcript = account.root / f"projects/project/chats/{sid}.jsonl"
    save_rows(
        transcript,
        [
            {
                "type": "user",
                "sessionId": sid,
                "cwd": str(history.home),
                "message": {"role": "user", "parts": [{"text": "Check Qwen history"}]},
            },
            {
                "type": "assistant",
                "sessionId": sid,
                "message": {
                    "role": "model",
                    "parts": [
                        {"text": "Hidden thought", "thought": True},
                        {"functionCall": {"args": {"value": "Private argument"}}},
                        {"text": "The Qwen chat reopened."},
                    ],
                },
            },
            {
                "type": "tool_result",
                "sessionId": sid,
                "message": {"role": "user", "parts": [{"text": "Private tool result"}]},
            },
        ],
    )
    item = await history.get(provider, account, sid)
    assert item.name == "Check Qwen history"
    conversation = await history.conversation(provider, item, None)
    assert [row["text"] for row in conversation["messages"]] == [
        "Check Qwen history",
        "The Qwen chat reopened.",
    ]


async def test_kimi_wire_history_uses_the_primary_agent_and_current_session_state(local_history):
    history = local_history
    provider, account = history.selection("kimi", "native")
    sid = "session_" + uuid4().hex
    directory = account.root / "sessions/project" / sid
    transcript = directory / "agents/main/wire.jsonl"

    def loop_message(kind, contents, agent="main"):
        return {
            "agentId": agent,
            "type": "context.append_loop_event",
            "event": {
                "type": "content.part",
                "part": {"type": kind, kind: contents},
            },
        }

    save_rows(
        transcript,
        [
            {
                "agentId": "main",
                "type": "turn.prompt",
                "origin": {"kind": "user"},
                "input": [{"type": "text", "text": "Check Kimi history"}],
            },
            {
                "agentId": "main",
                "type": "turn.prompt",
                "origin": {"kind": "task"},
                "input": [{"type": "text", "text": "Internal task callback"}],
            },
            loop_message("think", "Private reasoning"),
            loop_message("text", "Child agent output", agent="worker"),
            loop_message("text", "The Kimi chat reopened."),
        ],
    )
    state_file = directory / "state.json"
    state = {"id": sid, "cwd": str(history.home), "title": "The Kimi session", "archived": False}
    state_file.write_text(json.dumps(state))
    item = await history.get(provider, account, sid)
    assert item.name == state["title"] and item.cwd == str(history.home)
    conversation = await history.conversation(provider, item, None)
    assert [(row["role"], row["text"]) for row in conversation["messages"]] == [
        ("user", "Check Kimi history"),
        ("assistant", "The Kimi chat reopened."),
    ]
    state_file.write_text(json.dumps({**state, "archived": True}))
    history.catalog.clear()
    assert (await history.get(provider, account, sid)).archived


async def test_resume_uses_provider_stdin_and_a_durable_request_id(local_history, monkeypatch):
    history = local_history
    sid, workspace = claude_fixture(history)
    provider, account = history.selection("claude", "native")
    item = await history.get(provider, account, sid)
    turns = NativeTurns(history)
    calls = []

    async def record(rid, args, stdin, env, cwd, provider, account, item, text):
        calls.append((rid, args, stdin, cwd))
        await asyncio.sleep(0)
        with history.store.db:
            history.store.db.execute("UPDATE native_requests SET state='done' WHERE id=?", (rid,))

    monkeypatch.setattr(history, "executable", lambda provider: "/bin/false")
    monkeypatch.setattr(turns, "run", record)
    payload = {"request_id": str(uuid4()), "text": "Check the validation."}
    first = await turns.submit(provider, account, item, payload)
    assert await turns.submit(provider, account, item, payload) == first
    with pytest.raises(web.HTTPConflict):
        await turns.submit(provider, account, item, {**payload, "text": "Different"})
    with pytest.raises(web.HTTPConflict):
        await turns.submit(provider, account, item, {**payload, "request_id": str(uuid4())})
    await asyncio.gather(*turns.tasks)
    assert len(calls) == 1
    _, args, stdin, cwd = calls[0]
    assert args[1:4] == ["--print", "--resume", sid]
    assert payload["text"] not in args and stdin == payload["text"] and cwd == str(workspace)
    restarted = NativeTurns(history)
    assert (await restarted.submit(provider, account, item, payload))["state"] == "done"


async def test_core_drain_rejects_a_native_request_after_waiting_for_its_body(host, monkeypatch):
    settings, engine, _, client = host
    history = NativeHistory(settings, engine.store, home=settings.data_dir)
    monkeypatch.setattr(history, "executable", lambda provider: "/bin/false")
    engine.native_history = history
    engine.native_turns = NativeTurns(history)
    sid, _ = claude_fixture(history)
    path = f"/native/claude/sessions/{sid}/messages"
    started, release_body = asyncio.Event(), asyncio.Event()
    request_json = web.Request.json

    async def delayed_json(request, *args, **kwargs):
        if request.path == path:
            started.set()
            await release_body.wait()
        return await request_json(request, *args, **kwargs)

    monkeypatch.setattr(web.Request, "json", delayed_json)
    submission = asyncio.create_task(client.call(path, {"request_id": str(uuid4()), "text": "Test input"}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert await client.call("/drain", {"enabled": True}) == {"accepting": False}
        assert not (await client.call("/health"))["busy"]
    finally:
        release_body.set()
        (result,) = await asyncio.wait_for(asyncio.gather(submission, return_exceptions=True), 3)
    assert isinstance(result, ConnectionError)
    assert "temporarily in maintenance" in str(result)
    assert not engine.store.rows("SELECT id FROM native_requests")


async def test_live_codex_delivery_reaches_only_the_verified_account(local_history):
    history = local_history
    provider, account = history.selection("codex", "native")
    sid = str(uuid4())
    path = account.root / "sessions/2026/12/04" / ("rollout-" + sid + ".jsonl")
    save_rows(
        path, [{"type": "session_meta", "payload": {"id": sid, "cwd": str(history.home), "source": "cli"}}]
    )
    item = await history.get(provider, account, sid)
    turns = NativeTurns(history)
    seen = []

    async def socket_handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if "id" not in data:
                continue
            if data["method"] == "thread/read":
                assert data["params"]["threadId"] == sid
                result = {"thread": {"id": sid, "status": {"type": "active"}}}
            elif data["method"] == "thread/queue/add":
                seen.append(data["params"])
                result = {"queuedSubmission": {"id": "queued"}}
            else:
                result = {}
            await socket.send_json({"id": data["id"], "result": result})
        return socket

    daemon = web.Application()
    daemon.router.add_get("/", socket_handler)
    runner = web.AppRunner(daemon)
    await runner.setup()
    try:
        with TemporaryDirectory(prefix="vibe-test-", dir="/tmp") as directory:
            root = Path(directory)
            (root / "app-server-control").mkdir()
            endpoint = root / "app-server-control/app-server-control.sock"
            site = web.UnixSite(runner, endpoint)
            await site.start()
            (account.root / "app-server-control").symlink_to(
                root / "app-server-control", target_is_directory=True
            )
            rid = str(uuid4())
            alternate = Account(str(uuid4()), "Another account", root, False)
            assert (
                await turns.queue_live_codex(provider, alternate, item, rid, "Add a check")
                == "account_active"
            )
            assert seen == []
            assert await turns.queue_live_codex(provider, account, item, rid, "Add a check") == "queued"
            assert seen == [
                {
                    "threadId": sid,
                    "clientUserMessageId": rid,
                    "input": [{"type": "text", "text": "Add a check", "text_elements": []}],
                }
            ]
    finally:
        await runner.cleanup()
