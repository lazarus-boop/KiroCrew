"""Reproduce kirodotdev/KiroCrew#47736 on a GitHub macOS runner.

The issue is not the model path.  It is the OS sandbox Codex builds for a
``read-only`` session.  This script proves three things without credentials:

1. the reported codex-acp release does not offer ``external-sandbox``;
2. Codex's own ``read-only`` sandbox works outside Kiro Crew's Seatbelt wrap;
3. the same Codex sandbox fails inside that wrap with the reported EPERM.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import selectors
import shutil
import subprocess
import sys
import tempfile
import time

from kiro_crew.agent_sdk.backends import ACP_BACKEND_CODEX
from kiro_crew.agent_sdk.backends_routing import permission_value_for
from kiro_crew.sandbox import sandbox_exec_argv

CODEX = "codex"
EPERM_TEXT = "sandbox_apply: Operation not permitted"


def _run(argv: list[str], *, env: dict[str, str], cwd: Path, timeout: int = 60) -> dict:
    started = time.monotonic()
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return {
            "argv": argv,
            "exit": result.returncode,
            "stdout": result.stdout[-4000:],
            "stderr": result.stderr[-4000:],
            "seconds": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "argv": argv,
            "exit": None,
            "stdout": (exc.stdout or "")[-4000:],
            "stderr": (exc.stderr or "")[-4000:],
            "seconds": round(time.monotonic() - started, 3),
            "timeout": True,
        }


def _adapter_modes(entry: str, codex: str, root: Path, env: dict[str, str]) -> dict:
    """Start codex-acp and read its session/new config options over stdio."""
    adapter_env = dict(env)
    adapter_env.update(
        {
            "CODEX_ACP_EXTERNAL_SANDBOX": "true",
            "CODEX_PATH": codex,
            "NO_BROWSER": "1",
            "CI": "1",
        }
    )
    process = subprocess.Popen(
        [shutil.which("node") or "node", entry],
        cwd=root,
        env=adapter_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)

    def request(request_id: int, method: str, params: dict) -> dict:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + 45
        seen: list[dict] = []
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            events = selector.select(remaining)
            if not events:
                break
            line = process.stdout.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            seen.append(message)
            if message.get("id") == request_id:
                return {"response": message, "notifications": seen[:-1]}
        return {"response": None, "notifications": seen, "timeout": True}

    try:
        initialized = request(
            1,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            },
        )
        created = request(2, "session/new", {"cwd": str(root), "mcpServers": []})
        result = (created.get("response") or {}).get("result") or {}
        options = result.get("configOptions")
        modes = result.get("modes") or {}
        return {
            "initialize": initialized,
            "session_new": created,
            "config_options": options,
            "available_modes": modes.get("availableModes") if isinstance(modes, dict) else None,
            "stderr": "",
        }
    finally:
        selector.close()
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--codex", default=os.environ.get("CODEX_BIN", ""))
    parser.add_argument("--codex-acp", default=os.environ.get("CODEX_ACP_ENTRY", ""))
    args = parser.parse_args()

    if sys.platform != "darwin":
        print("This reproducer needs macOS Seatbelt", file=sys.stderr)
        return 2
    codex = args.codex or shutil.which(CODEX)
    if not codex:
        print("codex CLI not found", file=sys.stderr)
        return 2
    if not args.codex_acp:
        print("codex-acp entry not supplied", file=sys.stderr)
        return 2

    base = Path(tempfile.mkdtemp(prefix="kc-47736-"))
    home = base / "home"
    crew_home = base / "crew"
    codex_home = base / "codex-home"
    work = base / "work"
    for path in (home, crew_home, codex_home, work):
        path.mkdir(parents=True)
    # codex-acp refuses session/new without a login.  A fabricated key is enough
    # to read the session config; no model request is made.
    (codex_home / "auth.json").write_text(
        json.dumps({"OPENAI_API_KEY": "sk-not-a-real-key-" + "0" * 24}),
        encoding="utf-8",
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "USER": "runner",
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "CI": "1",
        "KIROCREW_HOME": str(crew_home),
        "CODEX_HOME": str(codex_home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(base),
    }

    version = _run([codex, "--version"], env=env, cwd=work)
    control = _run(
        [codex, "sandbox", "-c", "sandbox_mode=read-only", "--", "/usr/bin/true"],
        env=env,
        cwd=work,
    )
    wrapped_argv, cleanup = sandbox_exec_argv(
        [codex, "sandbox", "-c", "sandbox_mode=read-only", "--", "/usr/bin/true"],
        sandbox_level="standard",
    )
    try:
        wrapped = _run(wrapped_argv, env=env, cwd=work)
    finally:
        if cleanup:
            try:
                os.unlink(cleanup)
            except OSError:
                pass

    adapter = _adapter_modes(args.codex_acp, codex, work, env)
    options = adapter.get("config_options")
    adapter_answered = (
        (adapter.get("session_new", {}).get("response") or {}).get("result") is not None
        and isinstance(options, list)
    )
    mode = permission_value_for(ACP_BACKEND_CODEX, options)
    available = adapter.get("available_modes") or []
    offered = any(
        isinstance(option, dict) and option.get("value") == "external-sandbox"
        for option in available
    ) or any(
        isinstance(group, dict)
        and group.get("id") == "mode"
        and any(
            isinstance(option, dict) and option.get("value") == "external-sandbox"
            for option in group.get("options") or []
        )
        for group in (options or [])
    )
    nested_error = EPERM_TEXT in (wrapped.get("stderr") or "")
    reproduced = (
        adapter_answered
        and control.get("exit") == 0
        and wrapped.get("exit") not in (0, None)
        and nested_error
        and not offered
        and mode == "read-only"
    )
    report = {
        "issue": "https://github.com/kirodotdev/KiroCrew/issues/47736",
        "platform": platform.platform(),
        "codex_version": version,
        "codex_acp_version": "2.13.0",
        "adapter_answered": adapter_answered,
        "external_sandbox_offered": offered,
        "kirocrew_mode": mode,
        "control": control,
        "wrapped": wrapped,
        "adapter": adapter,
        "reproduced": reproduced,
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    if control.get("exit") != 0:
        print("Control failed: Codex's own sandbox does not run here", file=sys.stderr)
        return 2
    if not reproduced:
        print("The reported failure was not reproduced", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())