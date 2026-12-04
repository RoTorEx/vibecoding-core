"""Read the host's provider-owned chat records without importing their state."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from vibecoding_core.config import Settings
from vibecoding_core.store import EngineStore

_PAGE = 30
_MESSAGE_PAGE = 50
_MAX_LINE = 1024 * 1024
_NATIVE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    command: str
    home: str
    home_variable: str | None
    patterns: tuple[str, ...]


PROVIDERS = {
    item.id: item
    for item in (
        Provider(
            "codex",
            "Codex",
            "codex",
            ".codex",
            "CODEX_HOME",
            ("sessions/*/*/*/rollout-*.jsonl", "archived_sessions/rollout-*.jsonl"),
        ),
        Provider("claude", "Claude Code", "claude", ".claude", "CLAUDE_CONFIG_DIR", ("projects/*/*.jsonl",)),
        Provider(
            "antigravity",
            "Antigravity",
            "agy",
            ".gemini/antigravity-cli",
            None,
            ("brain/*/.system_generated/logs/transcript_full.jsonl",),
        ),
        Provider(
            "kimi",
            "Kimi Code",
            "kimi",
            ".kimi-code",
            "KIMI_CODE_HOME",
            (
                "sessions/*/*/agents/main/wire.jsonl",
                "sessions/*/*/context.jsonl",
                "sessions/*/*/agents/main/context.jsonl",
                "sessions/*/agents/main/context.jsonl",
            ),
        ),
        Provider(
            "qwen",
            "Qwen Code",
            "qwen",
            ".qwen",
            "QWEN_HOME",
            ("projects/*/chats/*.jsonl", "projects/*/chats/*.json"),
        ),
        Provider(
            "gemini",
            "Gemini CLI",
            "gemini",
            ".gemini",
            "GEMINI_CLI_HOME",
            ("tmp/*/chats/session-*.jsonl", "tmp/*/chats/session-*.json"),
        ),
    )
}


@dataclass(frozen=True)
class Account:
    id: str
    label: str
    root: Path
    native: bool
    workspace: str | None = None
    email: str | None = None


@dataclass(frozen=True)
class Transcript:
    native_id: str
    file: Path
    name: str
    cwd: str | None
    updated: float
    archived: bool


def native_uuid(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def read_object(path: Path, limit: int = 1024 * 1024) -> Any:
    try:
        with open_record(path) as stream:
            data = stream.read(limit + 1)
            return json.loads(data) if len(data) <= limit else None
    except (OSError, ValueError):
        return None


def open_record(path: Path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError("The provider record must be a regular file")
    return os.fdopen(descriptor, "rb")


def records(path: Path):
    if path.suffix == ".json":
        legacy = read_object(path, 16 * _MAX_LINE)
        if isinstance(legacy, dict):
            yield legacy
            rows = legacy.get("messages", [])
            if isinstance(rows, list):
                yield from (row for row in rows if isinstance(row, dict))
        return
    with open_record(path) as stream:
        while line := stream.readline(_MAX_LINE + 1):
            if len(line) > _MAX_LINE:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(_MAX_LINE + 1)
                continue
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def message_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            part["text"]
            for part in value
            if isinstance(part, dict)
            and part.get("type") in (None, "text", "Text", "input_text", "output_text")
            and not part.get("thought")
            and isinstance(part.get("text"), str)
        )
    return ""


def kimi_wire_message(row: dict) -> tuple[str | None, Any]:
    if row.get("agentId") != "main":
        return None, None
    if row.get("type") == "turn.prompt":
        origin = row.get("origin")
        if isinstance(origin, dict) and origin.get("kind") == "user":
            return "user", row.get("input")
    elif row.get("type") == "context.append_loop_event":
        event = row.get("event")
        if isinstance(event, dict) and event.get("type") == "content.part":
            part = event.get("part")
            if isinstance(part, dict) and part.get("type") == "text":
                return "assistant", part.get("text")
    return None, None


def visible_message(vendor: str, row: dict, native_id: str) -> tuple[str, str] | None:
    kind = row.get("type")
    if kind is not None and not isinstance(kind, str):
        return None
    role, content = None, None
    if vendor == "codex":
        payload = row.get("payload")
        if kind == "event_msg" and isinstance(payload, dict):
            subtype = payload.get("type")
            item = payload.get("item")
            if subtype == "item_completed" and isinstance(item, dict):
                item_type = item.get("type")
                if isinstance(item_type, str):
                    role = {"UserMessage": "user", "AgentMessage": "assistant"}.get(item_type)
                content = item.get("content")
            elif isinstance(subtype, str):
                role = {"user_message": "user", "agent_message": "assistant"}.get(subtype)
                content = payload.get("message")
    elif vendor == "antigravity":
        if row.get("status") == "DONE":
            role = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant"}.get(kind or "")
            content = row.get("content")
            if role == "user" and isinstance(content, str) and "<USER_REQUEST>" in content:
                content = content.partition("<USER_REQUEST>")[2].partition("</USER_REQUEST>")[0]
    elif vendor in ("claude", "qwen"):
        if (
            row.get("sessionId") in (None, native_id)
            and not row.get("isSidechain")
            and not row.get("isCompactSummary")
            and not row.get("isMeta")
        ):
            origin = row.get("origin")
            if kind != "user" or not isinstance(origin, dict) or origin.get("kind") == "human":
                role = kind
                message = row.get("message")
                if isinstance(message, dict):
                    content = message.get("content")
                    if vendor == "qwen" and content is None:
                        content = message.get("parts")
                else:
                    content = row.get("content")
    elif vendor == "kimi" and kind in ("turn.prompt", "context.append_loop_event"):
        role, content = kimi_wire_message(row)
    else:
        role = "assistant" if kind == "gemini" else row.get("role", kind)
        content = row.get("content")
    text = message_text(content).strip()
    if role in ("user", "assistant") and text:
        return role, text
    return None


def absolute_workspace(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("/") and "\0" not in value:
        return value
    return None


def kimi_state_file(provider: Provider, path: Path) -> Path | None:
    if provider.id == "kimi" and path.name == "wire.jsonl":
        return path.parents[2] / "state.json"
    return None


def metadata(provider: Provider, path: Path, updated: float, workspace: str | None) -> Transcript | None:
    native_id = {
        "codex": path.stem[-36:],
        "antigravity": path.parents[2].name,
        "kimi": path.parent.name if path.parent.name != "main" else path.parents[2].name,
    }.get(provider.id, path.stem)
    cwd, name, first_prompt = workspace, "", ""
    archived = "archived_sessions" in path.parts
    if state_file := kimi_state_file(provider, path):
        state = read_object(state_file)
        if not isinstance(state, dict) or state.get("id") != native_id:
            return None
        cwd = absolute_workspace(state.get("cwd"))
        title = state.get("title")
        name = title if isinstance(title, str) else ""
        archived = state.get("archived") is True
    for index, row in enumerate(records(path)):
        if index >= 48:
            break
        if provider.id == "codex" and row.get("type") == "session_meta":
            payload = row.get("payload")
            if isinstance(payload, dict):
                source = payload.get("source")
                if source == "subagent" or isinstance(source, dict) and "subagent" in source:
                    return None
                native_id = payload.get("id", native_id)
                cwd = absolute_workspace(payload.get("cwd")) or cwd
        elif provider.id == "gemini" and index == 0:
            if row.get("kind") == "subagent":
                return None
            native_id = row.get("sessionId")
        else:
            cwd = absolute_workspace(row.get("cwd")) or cwd
            if row.get("type") in ("custom-title", "agent-name"):
                name = str(row.get("customTitle") or row.get("agentName") or name)
        if not first_prompt and (message := visible_message(provider.id, row, str(native_id))):
            if message[0] == "user":
                first_prompt = " ".join(message[1].split())
    if not isinstance(native_id, str) or not _NATIVE_ID.fullmatch(native_id):
        return None
    if not (first_prompt or name or cwd):
        return None
    return Transcript(
        native_id,
        path,
        (name or first_prompt or Path(cwd or "").name or "Chat")[:150],
        cwd,
        updated,
        archived,
    )


class NativeHistory:
    def __init__(self, settings: Settings, store: EngineStore, *, home: Path | None = None):
        self.home = home or Path.home()
        self.store = store
        self.settings = settings
        self.enabled = home is not None or (
            sys.platform == "darwin" and settings.host_root == Path("/") and not settings.inspect_command
        )
        self.file_cache: dict[Path, tuple[tuple[int, ...], Transcript | None]] = {}
        self.catalog: dict[tuple[str, str], tuple[float, dict[str, Transcript]]] = {}
        self.scan_lock = asyncio.Lock()

    @property
    def support(self) -> Path:
        return self.home / "Library/Application Support/AI Fleet"

    def accounts(self, provider: Provider) -> list[Account]:
        native_root = self.home / provider.home
        native = Account("native", "Default login", native_root, True)
        accounts = [native]
        preferences = self.home / "Library/Preferences/dev.ai-fleet.plist"
        try:
            with preferences.open("rb") as stream:
                prefs = plistlib.load(stream)
            entries = json.loads(prefs.get("fleet.accounts", b"[]"))
            profiles = json.loads(prefs.get("terminal.providerProfiles", b"[]"))
            codex_profiles = json.loads(prefs.get("codex.monitoringProfiles", b"[]"))
        except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
            return accounts
        if not isinstance(entries, list):
            return accounts
        seen: set[Path] = set()
        alphabet = "αβγδεζηθικλμνξοπρστυφχψω"
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            account_id = native_uuid(entry.get("id"))
            if not account_id:
                continue
            label = str(entry.get("name") or provider.label).strip()[:80]
            badge = entry.get("badgeIndex")
            if isinstance(badge, int) and 0 <= badge < len(alphabet):
                label = f"{alphabet[badge]} · {label}"
            for connection in entry.get("connections") or []:
                if not isinstance(connection, dict) or connection.get("providerID") != provider.id:
                    continue
                directory, workspace = self.registered_profile(
                    provider, account_id, connection, profiles, codex_profiles
                )
                if not directory:
                    continue
                root = self.profile_root(provider, directory)
                if root and root not in seen:
                    email = entry.get("email")
                    accounts.append(
                        Account(
                            account_id,
                            label,
                            root,
                            False,
                            workspace,
                            email if isinstance(email, str) else None,
                        )
                    )
                    seen.add(root)
                    break
        return accounts

    def registered_profile(self, provider, account_id, connection, profiles, codex_profiles):
        if provider.id == "codex" and isinstance(codex_profiles, list):
            for profile in codex_profiles:
                if not isinstance(profile, dict) or native_uuid(profile.get("accountID")) != account_id:
                    continue
                profile_id = profile.get("id")
                if isinstance(profile_id, str) and native_uuid(profile_id):
                    return str(self.support / "CodexProfiles" / profile_id), profile.get("workspaceID")
        if isinstance(profiles, list):
            for profile in profiles:
                if (
                    not isinstance(profile, dict)
                    or profile.get("native") is not False
                    or profile.get("providerID") != provider.id
                    or native_uuid(profile.get("accountID")) != account_id
                ):
                    continue
                home_id = profile.get("credentialHomeID") or profile["accountID"]
                if native_uuid(home_id):
                    root = self.support / "ProviderProfiles" / provider.id / home_id
                    suffix = {"gemini": ".gemini", "antigravity": "antigravity-cli"}.get(provider.id, "")
                    return str(root / suffix), None
        return connection.get("configDirectory"), None

    def profile_root(self, provider: Provider, directory: Any) -> Path | None:
        if not isinstance(directory, str) or not directory.startswith("/"):
            return None
        path = Path(directory)
        base = self.support / (
            "CodexProfiles" if provider.id == "codex" else f"ProviderProfiles/{provider.id}"
        )
        try:
            partial = path.relative_to(base).parts
            prefix = path.resolve(strict=True)
        except (ValueError, OSError):
            return None
        tail = {"gemini": (".gemini",), "antigravity": ("antigravity-cli",)}.get(provider.id, ())
        if (
            not partial
            or not (native_uuid(partial[0]) or partial[0] == "default")
            or prefix != path
            or partial[1:] != tail
            or not path.is_dir()
        ):
            return None
        return path

    def executable(self, provider: Provider) -> str | None:
        if provider.id == "codex":
            return shutil.which(self.settings.codex_command)
        search = os.pathsep.join((os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin"))
        return shutil.which(provider.command, path=search)

    def vendors(self) -> list[dict]:
        return [
            {
                "id": provider.id,
                "label": provider.label,
                "installed": bool(self.executable(provider)),
                "accounts": [{"id": a.id, "label": a.label} for a in self.accounts(provider)],
            }
            for provider in PROVIDERS.values()
            if self.executable(provider) or (self.home / provider.home).is_dir()
        ]

    def selection(self, vendor: str, account_id: str) -> tuple[Provider, Account]:
        provider = PROVIDERS.get(vendor)
        if not provider:
            raise ValueError("Unknown provider")
        account = next((a for a in self.accounts(provider) if a.id == account_id), None)
        if not account:
            raise ValueError("This account is unavailable for the selected provider")
        return provider, account

    def _index(self, provider: Provider, account: Account) -> dict[str, Transcript]:
        workspaces = {}
        if provider.id == "antigravity":
            value = read_object(account.root / "cache/last_conversations.json")
            if isinstance(value, dict):
                workspaces = {
                    ident: cwd
                    for cwd, ident in value.items()
                    if isinstance(ident, str) and absolute_workspace(cwd)
                }
        result: dict[str, Transcript] = {}
        allowed = {account.root.resolve(), (self.home / provider.home).resolve()}
        for rule in provider.patterns:
            parent = account.root / rule.partition("/")[0]
            if not any(parent.resolve().is_relative_to(root) for root in allowed):
                continue
            for path in account.root.glob(rule):
                try:
                    if path.is_symlink() or not path.is_file() or path.name.startswith("agent-"):
                        continue
                    if not any(path.resolve().is_relative_to(root) for root in allowed):
                        continue
                    workspace = workspaces.get(path.parents[2].name)
                    if provider.id == "gemini":
                        try:
                            with open_record(path.parent.parent / ".project_root") as marker:
                                workspace = absolute_workspace(marker.read(4096).decode().strip())
                        except (OSError, ValueError):
                            pass
                    status = path.stat()
                    stamp: tuple[int, ...] = (status.st_mtime_ns, status.st_size)
                    if state_file := kimi_state_file(provider, path):
                        status_state = state_file.lstat()
                        stamp += (status_state.st_mtime_ns, status_state.st_size)
                    stored = self.file_cache.get(path)
                    if stored is None or stored[0] != stamp:
                        row = metadata(provider, path, status.st_mtime, workspace)
                        self.file_cache[path] = (stamp, row)
                    else:
                        row = stored[1]
                    if row and (row.native_id not in result or result[row.native_id].updated < row.updated):
                        result[row.native_id] = row
                except (FileNotFoundError, PermissionError, ValueError):
                    continue
        return result

    async def index(self, provider: Provider, account: Account) -> dict[str, Transcript]:
        key = (provider.id, account.id)
        async with self.scan_lock:
            previous = self.catalog.get(key)
            if previous and time.monotonic() - previous[0] < 8:
                return previous[1]
            data = await asyncio.to_thread(self._index, provider, account)
            if len(self.file_cache) > 4000:
                self.file_cache.clear()
            self.catalog[key] = (time.monotonic(), data)
            return data

    def active_claude(self) -> set[str]:
        active = set()
        for account in self.accounts(PROVIDERS["claude"]):
            for path in (account.root / "sessions").glob("[0-9]*.json"):
                row = read_object(path, 64 * 1024)
                if not isinstance(row, dict):
                    continue
                pid = row.get("pid")
                session = native_uuid(row.get("sessionId"))
                if not session or not isinstance(pid, int) or pid <= 1 or path.stem != str(pid):
                    continue
                try:
                    check = subprocess.run(
                        ["/bin/ps", "-p", str(pid), "-o", "comm="],
                        capture_output=True,
                        text=True,
                        timeout=1,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    continue
                if check.returncode == 0 and Path(check.stdout.strip()).name.split(" ")[0] == "claude":
                    active.add(session)
        return active

    def summary(self, provider: Provider, item: Transcript, live: set[str] | None = None) -> dict:
        managed = None
        if provider.id == "codex":
            managed = self.store.one("SELECT id, status FROM sessions WHERE thread_id=?", (item.native_id,))
        return {
            "id": item.native_id,
            "name": item.name,
            "cwd": item.cwd,
            "updated": item.updated,
            "archived": item.archived,
            "managed_id": managed["id"] if managed else None,
            "status": managed["status"] if managed else "active" if live and item.native_id in live else None,
        }

    async def list(self, provider: Provider, account: Account, search: str, offset: int) -> dict:
        if offset < 0:
            raise ValueError("Invalid history cursor")
        rows = (await self.index(provider, account)).values()
        query = search.casefold().strip()[:200]
        found = sorted(
            (row for row in rows if query in f"{row.name} {row.cwd or ''} {row.native_id}".casefold()),
            key=lambda row: (-row.updated, row.native_id),
        )
        live = await asyncio.to_thread(self.active_claude) if provider.id == "claude" else None
        return {
            "sessions": [self.summary(provider, row, live) for row in found[offset : offset + _PAGE]],
            "next_offset": offset + _PAGE if len(found) > offset + _PAGE else None,
        }

    async def get(self, provider: Provider, account: Account, sid: str) -> Transcript:
        row = (await self.index(provider, account)).get(sid)
        if not row:
            raise FileNotFoundError("This chat is no longer available for the selected account")
        return row

    async def conversation(self, provider: Provider, item: Transcript, before: int | None) -> dict:
        def read():
            latest: deque[dict] = deque(maxlen=_MESSAGE_PAGE + 1)
            for position, row in enumerate(records(item.file), 1):
                if before is not None and position >= before:
                    break
                if message := visible_message(provider.id, row, item.native_id):
                    role, text = message
                    latest.append({"id": position, "role": role, "text": text[:64_000]})
            more = len(latest) > _MESSAGE_PAGE
            if more:
                latest.popleft()
            return {"messages": list(latest), "before": latest[0]["id"] if more else None}

        live = await asyncio.to_thread(self.active_claude) if provider.id == "claude" else None
        return {**self.summary(provider, item, live), **await asyncio.to_thread(read)}
