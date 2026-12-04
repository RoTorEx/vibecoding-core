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
