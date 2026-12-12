"""Exercise the actual Compose probe against a disposable Unix socket."""

import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from textwrap import dedent


def test_compose_probe_reads_only_health_and_recovers():
    manifest = (Path(__file__).parents[1] / "deployment/workspace/compose.yaml").read_text()
    probe = manifest.split("    healthcheck:\n", 1)[1].split("      interval:", 1)[0]
    command, script = probe.split("        - |\n")
    args = [line.strip()[2:] for line in command.splitlines() if line.strip().startswith("- ")]
    assert args == ["CMD", "/app/.venv/bin/python", "-I", "-B", "-c"]
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, socket.socket(socket.AF_UNIX) as server:
        config = Path(directory) / "core.toml"
        config.write_text(f'runtime_dir = "{directory}"\n')
        env = {**os.environ, "VIBECODING_CORE_CONFIG": str(config)}
        cmd = [sys.executable, *args[2:], dedent(script)]
        missing = subprocess.run(cmd, env=env, capture_output=True, timeout=6)
        assert missing.returncode == 1 and not missing.stdout and not missing.stderr
        server.bind(str(Path(directory) / "engine.sock"))
        server.settimeout(6)
        server.listen()
        healthy = b'{"ok":true,"protocol_version":1,"busy":true,"accepting":false}'
        for status, body, expected in [
            (200, healthy, 0),
            (503, healthy, 1),
            (200, b"broken", 1),
            (200, b'{"ok":false,"protocol_version":1}', 1),
            (200, b'{"ok":true,"protocol_version":2}', 1),
            (200, b" " * 8192 + healthy, 1),
            (200, healthy, 0),
        ]:
            with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                channel, _ = server.accept()
                with channel:
                    channel.settimeout(5)
                    request = b""
                    while b"\r\n\r\n" not in request:
                        block = channel.recv(1024)
                        assert block
                        request += block
                    assert request.startswith(b"GET /health HTTP/1.1\r\n")
                    header = f"HTTP/1.1 {status} Result\r\nContent-Length: {len(body)}\r\n\r\n"
                    channel.sendall(header.encode() + body)
                assert process.communicate(timeout=6) == (b"", b"")
                assert process.returncode == expected
