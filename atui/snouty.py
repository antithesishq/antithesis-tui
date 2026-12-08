"""Thin async wrappers around the `snouty` CLI.

Everything goes through snouty so the TUI inherits its auth, profiles,
settings, response cache and stream-reconnect behaviour.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

SNOUTY = os.environ.get("ATUI_SNOUTY", "snouty")
GLOBAL_ARGS: list[str] = []  # e.g. ["--profile", "foo"], set from the CLI
_LIVE: set[asyncio.subprocess.Process] = set()  # children to reap on shutdown


async def shutdown() -> None:
    """Terminate and reap every snouty child, so none outlives the event loop."""
    procs = [p for p in _LIVE if p.returncode is None]
    for p in procs:
        try:
            p.terminate()
        except ProcessLookupError:
            pass
    for p in procs:
        try:
            await asyncio.wait_for(p.wait(), 3)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
    _LIVE.clear()


class SnoutyError(RuntimeError):
    pass


def _cmd(args: list[str], json_out: bool) -> list[str]:
    return [SNOUTY, *GLOBAL_ARGS, *(["--json"] if json_out else []), *args]


def command_line(args: list[str]) -> str:
    """The shell command a user could paste to reproduce a call."""
    import shlex

    return " ".join(shlex.quote(a) for a in [SNOUTY, *GLOBAL_ARGS, *args])


async def run_json(args: list[str], ndjson: bool = False) -> Any:
    proc = await asyncio.create_subprocess_exec(
        *_cmd(args, True),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _LIVE.add(proc)
    try:
        out, err = await proc.communicate()
    finally:
        _LIVE.discard(proc)
        if proc.returncode is None:  # cancelled, e.g. its screen closed
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        raise SnoutyError(err.decode(errors="replace").strip() or f"snouty exited {proc.returncode}")
    text = out.decode(errors="replace")
    if ndjson:
        return [json.loads(l) for l in text.splitlines() if l.strip()]
    return json.loads(text) if text.strip() else None


async def stream_lines(
    args: list[str],
    json_out: bool,
    on_stderr: Callable[[str], Awaitable[None] | None] | None = None,
) -> AsyncIterator[str]:
    """Yield stdout lines of a long-running snouty command as they arrive.

    Raises SnoutyError if the command exits non-zero.
    """
    proc = await asyncio.create_subprocess_exec(
        *_cmd(args, json_out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024,
    )
    _LIVE.add(proc)
    err_tail: list[str] = []

    async def pump_stderr() -> None:
        assert proc.stderr
        buf = b""
        while chunk := await proc.stderr.read(4096):
            # spinners use \r; treat it as a line break
            buf += chunk.replace(b"\r", b"\n")
            *lines, buf = buf.split(b"\n")
            for raw in lines:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                err_tail.append(line)
                del err_tail[:-20]
                if on_stderr:
                    r = on_stderr(line)
                    if asyncio.iscoroutine(r):
                        await r

    err_task = asyncio.create_task(pump_stderr())
    try:
        assert proc.stdout
        while raw := await proc.stdout.readline():
            yield raw.decode(errors="replace").rstrip("\n")
        await proc.wait()
        await err_task
        if proc.returncode != 0:
            raise SnoutyError("\n".join(err_tail[-5:]) or f"snouty exited {proc.returncode}")
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
        err_task.cancel()
        _LIVE.discard(proc)


# ---- typed-ish helpers -------------------------------------------------


async def show(run_id: str) -> dict:
    return await run_json(["runs", "show", run_id])


async def properties(run_id: str) -> list[dict]:
    return await run_json(["runs", "properties", run_id], ndjson=True)


async def property_detail(run_id: str, prop_id: str) -> dict:
    return await run_json(["runs", "property", run_id, prop_id])


async def usage(run_id: str) -> dict | None:
    rows = await run_json(["runs", "usage", run_id], ndjson=True)
    return rows[0] if rows else None


async def recent_usage() -> list[dict]:
    return await run_json(["runs", "usage", "--after", "3 weeks ago"], ndjson=True)


async def search(run_id: str, query: str, limit: int = 5) -> list[dict]:
    return await run_json(["runs", "search", run_id, query, "-n", str(limit)], ndjson=True)


async def web_url(run_id: str) -> str | None:
    data = await run_json(["runs", "show", run_id, "--web"])
    return (data or {}).get("url")


async def ready_runs(exclude: str | None = None) -> list[dict]:
    """Runs that can execute commands right now (in progress and ready), newest first."""
    rows = await run_json(["runs", "list", "--status", "in_progress", "-n", "50"], ndjson=True)
    rows = [r for r in rows if r.get("run_id") != exclude]
    infos = await asyncio.gather(*(show(r["run_id"]) for r in rows), return_exceptions=True)
    out = []
    for r, info in zip(rows, infos):
        if isinstance(info, BaseException) or not info:
            continue
        ss = info.get("sub_status")
        if info.get("status") == "in_progress" and (ss is None or ss.lower() == "ready"):
            out.append(info)
    return out


async def warm_in(run_id: str, input_hash: str) -> bool:
    """Whether a run has already loaded this branch (every moment of it is then warm)."""
    q = f'filter(ev => ev.moment.input_hash == "{input_hash}")'
    res = await run_json(["runs", "search", run_id, "--count", q])
    return bool((res or {}).get("count"))


async def first_build_time(run_id: str) -> str | None:
    """Timestamp of a run's first build-log line (when billable time starts), or None if no logs yet."""
    try:
        async for line in stream_lines(["runs", "build-logs", run_id], json_out=True):
            try:
                return json.loads(line).get("timestamp")
            except json.JSONDecodeError:
                continue
    except SnoutyError:
        return None
    return None
