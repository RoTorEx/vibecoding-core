"""Continue a selected native chat with the provider's own saved identity."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import signal
import stat
import time
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, UnixConnector, web

from vibecoding_core.native_history import Account, NativeHistory, Provider, Transcript, native_uuid

_AUTH_OVERRIDES = {
    "codex": ("CODEX_HOME", "CODEX_SQLITE_HOME", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY"),
    "claude": (
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_PROFILE",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ),
    "antigravity": (
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "AGY_ADC_AUTH",
        "GEMINI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    "kimi": ("KIMI_CODE_HOME", "KIMI_SHARE_DIR", "KIMI_API_KEY", "KIMI_BASE_URL"),
    "qwen": ("QWEN_HOME", "QWEN_RUNTIME_DIR", "QWEN_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "gemini": (
        "GEMINI_CLI_HOME",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_GCA",
        "GEMINI_DEFAULT_AUTH_TYPE",
    ),
}


def environment(provider: Provider, account: Account, default_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in _AUTH_OVERRIDES[provider.id]:
        env.pop(key, None)
    if provider.home_variable and not (provider.id == "claude" and account.native):
        root = account.root
        if provider.id == "gemini" and root.name == ".gemini":
            root = root.parent
        env[provider.home_variable] = str(root)
    if provider.id == "codex" and not account.native:
        env["CODEX_SQLITE_HOME"] = str(default_root)
    if provider.id == "antigravity" and not account.native:
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    return env


def command(provider: Provider, account: Account, executable: str, sid: str, text: str):
    """Use stdin for prompts and never replace the vendor executable."""
    provider_id = provider.id
    if provider_id == "codex":
        options = ["--no-daemon", "-c", 'cli_auth_credentials_store="file"'] if not account.native else []
        if not account.native and (workspace := native_uuid(account.workspace)):
            options += ["-c", "forced_chatgpt_workspace_id=" + json.dumps(workspace)]
        return [
            executable,
            *options,
            "exec",
            "-c",
            "features.multi_agent=false",
            "resume",
            "--json",
            sid,
            "-",
        ], text
    if provider_id == "claude":
        return [executable, "--print", "--resume", sid, "--output-format", "stream-json", "--verbose"], text
    if provider_id == "antigravity":
        if not account.native and account.root.name != "antigravity-cli":
            raise ValueError("This Antigravity account has no isolated CLI data directory")
        options = antigravity_options(account)
        payload = json.dumps({"event": "user", "message": {"content": text}}, ensure_ascii=False) + "\n"
        return [
            executable,
            *options,
            "--conversation",
            sid,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ], payload
    acp = "acp" if provider_id == "kimi" else "--acp"
    return [executable, acp], None


def antigravity_options(account: Account) -> list[str]:
    return (
        []
        if account.native
        else ["--gemini_dir", str(account.root.parent), "--app_data_dir", "antigravity-cli"]
    )


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), 3)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


async def output(process: asyncio.subprocess.Process, provider: str, text: str) -> bool:
    assert process.stdin and process.stdout
    process.stdin.write(text.encode())
    await process.stdin.drain()
    process.stdin.close()
    completed = False
    while line := await process.stdout.readline():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        if provider == "codex":
            if value.get("type") == "turn.completed":
                completed = True
        elif provider == "claude":
            if value.get("type") == "result":
                completed = value.get("subtype") == "success" and not value.get("is_error")
        elif value.get("event") == "result":
            result = value.get("result")
            completed = isinstance(result, dict) and result.get("status") in ("SUCCESS", "OK", "COMPLETED")
    return await process.wait() == 0 and completed


async def acp_turn(process: asyncio.subprocess.Process, item: Transcript, cwd: str, text: str) -> bool:
    """Load or resume the exact session through the agent's advertised ACP capability."""
    writer, reader = process.stdin, process.stdout
    assert writer and reader

    async def write(value):
        writer.write((json.dumps(value, ensure_ascii=False) + "\n").encode())
        await writer.drain()

    async def request(number, method, params):
        await write({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        while line := await reader.readline():
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if not isinstance(reply, dict):
                continue
            if "method" in reply and "id" in reply:
                if reply["method"] == "session/request_permission":
                    await write(
                        {"jsonrpc": "2.0", "id": reply["id"], "result": {"outcome": {"outcome": "cancelled"}}}
                    )
                    raise ValueError("The vendor requested native approval")
                await write(
                    {
                        "jsonrpc": "2.0",
                        "id": reply["id"],
                        "error": {"code": -32601, "message": "Method not supported"},
                    }
                )
            elif reply.get("id") == number:
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise ValueError("The provider could not resume this chat")
                return reply["result"]
        raise ConnectionError("The provider closed its ACP session")

    initial = await asyncio.wait_for(
        request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}}), 20
    )
    capabilities = initial.get("agentCapabilities") or {}
    if "resume" in (capabilities.get("sessionCapabilities") or {}):
        method = "session/resume"
    elif capabilities.get("loadSession"):
        method = "session/load"
    else:
        raise ValueError("This provider version does not support resuming saved chats")
    await asyncio.wait_for(
        request(2, method, {"sessionId": item.native_id, "cwd": cwd, "mcpServers": []}), 30
    )
    done = await request(
        3,
        "session/prompt",
        {
            "sessionId": item.native_id,
            "prompt": [{"type": "text", "text": text}],
        },
    )
    return done.get("stopReason") == "end_turn"


class NativeTurns:
    def __init__(self, history: NativeHistory):
        self.history = history
        self.store = history.store
        self.tasks: set[asyncio.Task] = set()
        if not history.enabled:
            return
        with self.store.db:
            self.store.db.execute("""
                CREATE TABLE IF NOT EXISTS native_requests(
                    id TEXT PRIMARY KEY, target TEXT NOT NULL, account TEXT NOT NULL,
                    input_hash TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL);
            """)
            self.store.db.execute("UPDATE native_requests SET state='uncertain' WHERE state='working'")

    @staticmethod
    def target(provider: Provider, item: Transcript) -> str:
        return f"{provider.id}/{item.native_id}"

    def latest(self, provider: Provider, item: Transcript) -> dict | None:
        return self.store.one(
            "SELECT id,account,state FROM native_requests WHERE target=? ORDER BY created DESC LIMIT 1",
            (self.target(provider, item),),
        )

    def available(self, provider: Provider, account: Account, item: Transcript) -> bool:
        if item.archived or not self.history.executable(provider):
            return False
        if provider.id in ("codex", "claude", "antigravity") and not native_uuid(item.native_id):
            return False
        if provider.id == "codex" and not account.native:
            path = account.root / "auth.json"
            if path.is_symlink() or not path.is_file():
                return False
        if provider.id == "antigravity":
            if account.native:
                return True
            token = account.root / "antigravity-oauth-token"
            return account.root.name == "antigravity-cli" and token.is_file() and not token.is_symlink()
        return item.cwd is not None and Path(item.cwd).is_dir()

    async def submit(self, provider: Provider, account: Account, item: Transcript, body: dict) -> dict:
        if set(body) != {"request_id", "text"}:
            raise ValueError("A request ID and text are required")
        rid = native_uuid(body["request_id"])
        text = body["text"]
        if rid is None or not isinstance(text, str) or not text.strip() or len(text) > 16000:
            raise ValueError("Enter text of up to 16,000 characters")
        target = self.target(provider, item)
        digest = hashlib.sha256(text.encode()).hexdigest()
        existing = self.store.one("SELECT * FROM native_requests WHERE id=?", (rid,))
        if existing:
            if (existing["target"], existing["account"], existing["input_hash"]) != (
                target,
                account.id,
                digest,
            ):
                raise web.HTTPConflict(text="This request already has a different target or text")
            return {"id": rid, "state": existing["state"]}
        if not self.available(provider, account, item):
            raise ValueError("This saved chat cannot be continued through its provider")
        if self.history.summary(provider, item)["managed_id"]:
            raise web.HTTPConflict(text="Open the existing Vibecoding chat to send to its running session")
        if self.store.one("SELECT id FROM native_requests WHERE target=? AND state='working'", (target,)):
            raise web.HTTPConflict(text="This chat is already working")
        command_path = self.history.executable(provider)
        assert command_path
        cwd = item.cwd or str(self.history.home)
        args, stdin = command(provider, account, command_path, item.native_id, text)
        env = environment(provider, account, self.history.home / provider.home)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO native_requests VALUES(?,?,?,?,?,?)",
                (rid, target, account.id, digest, "working", time.time()),
            )
        task = asyncio.create_task(self.run(rid, args, stdin, env, cwd, provider, account, item, text))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return {"id": rid, "state": "working"}

    async def run(self, rid, args, stdin, env, cwd, provider, account, item, text) -> None:
        child = None
        state = "failed"
        try:
            if provider.id == "codex":
                result = await self.queue_live_codex(provider, account, item, rid, text)
                if result:
                    state = result
                    return
            if provider.id == "claude" and item.native_id in await asyncio.to_thread(
                self.history.active_claude
            ):
                state = "active"
                return
            if provider.id == "antigravity":
                observed = await self.antigravity_activity(args[0], account, env, cwd, item.native_id)
                if observed != "idle":
                    state = "active" if observed == "active" else "unverified"
                    return
            if provider.id == "claude" and not account.native:
                following = await self.verify_claude(args[0], account, env)
                if not following:
                    state = "account"
                    return
            child = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=4 * 1024 * 1024,
                start_new_session=True,
            )
            state = "uncertain"
            finished = (
                await acp_turn(child, item, cwd, text)
                if stdin is None
                else await output(child, provider.id, stdin)
            )
            state = "done" if finished else "failed"
        except asyncio.CancelledError:
            state = "uncertain"
            raise
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            if child is not None:
                await stop_process(child)
            with self.store.db:
                self.store.db.execute("UPDATE native_requests SET state=? WHERE id=?", (state, rid))

    async def queue_live_codex(self, provider, selected, item, rid, text):
        # A daemon exists independently of Core and owns the account already executing its turn.
        for account in self.history.accounts(provider):
            path = account.root / "app-server-control/app-server-control.sock"
            try:
                path = path.resolve(strict=True)
                status = path.stat()
            except OSError:
                continue
            if not stat.S_ISSOCK(status.st_mode) or status.st_uid != os.getuid():
                continue
            sending = False
            try:
                async with (
                    ClientSession(
                        connector=UnixConnector(path=str(path)), timeout=ClientTimeout(total=5)
                    ) as client,
                    client.ws_connect("http://localhost/", max_msg_size=4 * 1024 * 1024) as socket,
                ):

                    async def call(n, method, params):
                        await socket.send_json({"id": n, "method": method, "params": params})
                        async with asyncio.timeout(5):
                            while True:
                                response = await socket.receive_json()
                                if isinstance(response, dict) and response.get("id") == n:
                                    return response.get("result")

                    await call(
                        1,
                        "initialize",
                        {
                            "clientInfo": {"name": "vibecoding_history", "version": "0.1"},
                            "capabilities": {"experimentalApi": True},
                        },
                    )
                    await socket.send_json({"method": "initialized", "params": {}})
                    data = await call(2, "thread/read", {"threadId": item.native_id, "includeTurns": False})
                    thread = (data or {}).get("thread") or {}
                    if (
                        thread.get("id") != item.native_id
                        or (thread.get("status") or {}).get("type") != "active"
                    ):
                        continue
                    if account.id != selected.id:
                        return "account_active"
                    # The durable client ID also lets the native queue deduplicate this delivery.
                    sending = True
                    result = await call(
                        3,
                        "thread/queue/add",
                        {
                            "threadId": item.native_id,
                            "clientUserMessageId": rid,
                            "input": [{"type": "text", "text": text, "text_elements": []}],
                        },
                    )
                    return "queued" if result else "failed"
            except (ClientError, OSError, ValueError, TimeoutError):
                if sending:
                    return "uncertain"
        return None

    @staticmethod
    async def verify_claude(executable, account, env):
        process = await asyncio.create_subprocess_exec(
            executable,
            "auth",
            "status",
            "--json",
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            out, _ = await asyncio.wait_for(process.communicate(), 8)
            info = json.loads(out)
            if not isinstance(info, dict) or process.returncode != 0 or info.get("loggedIn") is not True:
                return False
            email = info.get("email")
            return bool(
                isinstance(email, str) and account.email and email.casefold() == account.email.casefold()
            )
        finally:
            await stop_process(process)

    @staticmethod
    async def antigravity_activity(executable, account, env, cwd, sid):
        process = await asyncio.create_subprocess_exec(
            executable,
            *antigravity_options(account),
            "conversations",
            "list",
            "--limit",
            "0",
            "--sort",
            "age",
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            out, _ = await asyncio.wait_for(process.communicate(), 8)
            if process.returncode == 0:
                for line in out.decode(errors="replace").splitlines():
                    columns = line.split(maxsplit=6)
                    if len(columns) >= 6 and columns[0] == sid and columns[5] in ("active", "idle"):
                        return columns[5]
        finally:
            await stop_process(process)
        return None

    async def close(self) -> None:
        active = tuple(self.tasks)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
