"""Optional Live tools that show a floating diagram, 3D model or 3D-print
toolpath through Glint (`glint-mcp`, a separate macOS program the user builds
and runs themselves).

    Live model ── scene / scene_view ──> GlintTools ──> McpStdio ──> glint-mcp
                                          (this file)   (stdio, JSON-RPC lines)

Off unless `glint_mcp_bin` names the program. Nothing here sends input: these
tools never reach Session.live_act, the safety gate or the client's command
path, so they work the same in dry-run, Guide, Background and Drive. Glint
draws in its own window; Freefall only hands it bounded scene data.

What Freefall does and does not do here:

- It runs the one program the user named (an absolute path that only root,
  admins or the user can replace), with a trimmed environment (no API keys)
  and the home folder as working folder. It never installs, downloads or
  builds Glint, and never starts the Glint app.
- The program starts on the first scene call of a Live session, not when
  Live starts, and ends with the session: stdin is closed (it exits on end of
  input), then it is terminated if it has not gone.
- Every request has a time limit. A program that does not answer is killed,
  the tool call fails in plain words, and the next call starts a fresh one.
- Only seven Glint tools are ever called (`ALLOWED`): no window or instance
  management, and nothing that Glint adds later, unless it is listed here.
- With `glint_control_dir` it attaches to a Glint app the user started with
  `--enable-control`; without it Glint runs headless: scenes are checked and
  kept, nothing is drawn, and every result says so.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import Any, Sequence

from ..types import ToolSpec

PROTOCOL = "2025-06-18"
# Glint refuses a line above 1 MiB and a scene file above 384 KiB.
MAX_LINE_BYTES = 1024 * 1024
MAX_SCENE_BYTES = 384 * 1024
START_TIMEOUT_S = 5.0
CALL_TIMEOUT_S = 4.0
OP_TIMEOUT_S = 10.0  # one tool call from the model: at most four Glint requests
EXIT_WAIT_S = 1.0
# The Glint tools this bridge may call. Not here: instances_get and
# instance_control (window and display management) and scene_demo.
ALLOWED = frozenset(
    {"workspace_get", "scene_replace", "selection_set", "overlay_set", "camera_reset", "view_set", "workspace_reset"}
)

MAX_NODES = MAX_PARTS = 40
MAX_EDGES = 100
MAX_LISTED = 40
SHAPES = ("box", "sphere", "cylinder")
OPS = ("diagram", "model", "note", "open", "list", "show", "hide", "clear", "status")
_NOT_ID = re.compile(r"[^A-Za-z0-9_-]+")

PROMPT = """Extra tools (Glint, a floating overlay beside the user's work; it never clicks or types):
- scene(op, ...): op "diagram" (title, nodes [{id, label}], edges [{from, to}]; laid out for you), "model" (title, parts [{id, label, shape box|sphere|cylinder, at [x, y, z], size [w, h, d]}]; y is up, keep within about -3..3), "note" (title, text), "open" (name of a prepared scene such as a 3D-print toolpath; "list" names them), "show", "hide", "clear", "status".
- scene_view(...): look closer at what is shown: select (an element or toolpath layer by id, label or layer number; "none" clears), yaw, pitch, zoom, isolate (only the selected layer), priming, controls, reset (camera).
Use draw to mark things on the user's own screen; use scene for a standalone picture, model or toolpath."""

_XYZ = {"type": "array", "items": {"type": "number"}, "description": "[x, y, z]"}
TOOLS = [
    ToolSpec(
        "scene",
        "Show a floating diagram, 3D model, note or prepared 3D-print toolpath beside the user's work (Glint). "
        "Never clicks or types. op: diagram, model, note, open, list, show, hide, clear, status.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": list(OPS)},
                "title": {"type": "string"},
                "nodes": {
                    "type": "array",
                    "description": "diagram: boxes, placed for you.",
                    "items": {
                        "type": "object",
                        "properties": {"id": {"type": "string"}, "label": {"type": "string"}},
                        "required": ["label"],
                    },
                },
                "edges": {
                    "type": "array",
                    "description": "diagram: arrows between node ids.",
                    "items": {
                        "type": "object",
                        "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
                        "required": ["from", "to"],
                    },
                },
                "parts": {
                    "type": "array",
                    "description": "model: primitive solids; y is up.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "label": {"type": "string"},
                            "shape": {"type": "string", "enum": list(SHAPES)},
                            "at": _XYZ,
                            "size": {
                                "type": "array",
                                "items": {"type": "number"},
                                "description": "[w, h, d], 0.05 to 5",
                            },
                        },
                        "required": ["label", "shape"],
                    },
                },
                "text": {"type": "string", "description": "note: plain text."},
                "name": {"type": "string", "description": "open: a name from list."},
            },
            "required": ["op"],
        },
    ),
    ToolSpec(
        "scene_view",
        "Inspect the scene Glint shows: select an element or toolpath layer, orbit, zoom, isolate a layer. "
        "Never clicks or types.",
        {
            "type": "object",
            "properties": {
                "select": {"type": "string", "description": 'An id, a label, a layer number, or "none".'},
                "yaw": {"type": "number", "description": "-180 to 180 degrees"},
                "pitch": {"type": "number", "description": "5 to 85 degrees"},
                "zoom": {"type": "number", "description": "0.3 to 5"},
                "isolate": {"type": "boolean", "description": "Show only the selected layer."},
                "priming": {"type": "boolean", "description": "Show the priming lines of a toolpath."},
                "controls": {"type": "boolean", "description": "Show Glint's own view controls."},
                "reset": {"type": "boolean", "description": "Reset the camera."},
            },
        },
    ),
]


HEADLESS = "Glint is running headless: the scene is checked and kept, but nothing is drawn on screen"
NO_FOLDER = "no folder of prepared scenes is set (glint_scenes_dir)"


class GlintError(Exception):
    """Glint could not be started, did not answer, or refused the request.
    The message is short, in plain words, and safe to say to the user."""


# ------------------------------------------------------------------ stdio MCP
class McpStdio:
    """A small MCP client for one stdio server: newline-delimited JSON-RPC,
    `initialize`, then `tools/call`. The process starts on the first call."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        start_timeout_s: float = START_TIMEOUT_S,
        call_timeout_s: float = CALL_TIMEOUT_S,
        exit_wait_s: float = EXIT_WAIT_S,
    ):
        self.argv = list(argv)
        self.env = env
        self.cwd = cwd
        self.start_timeout_s = start_timeout_s
        self.call_timeout_s = call_timeout_s
        self.exit_wait_s = exit_wait_s
        self.proc: asyncio.subprocess.Process | None = None
        self.starts = 0
        self.closed = False
        self.stderr_tail: deque[str] = deque(maxlen=4)
        self._ready = False
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._pumps: list[asyncio.Task] = []
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """One `tools/call`. Returns the tool's structured result; raises
        GlintError when it fails, times out or the program is gone."""
        async with self._lock:
            await self._ensure()
            result = await self._request(
                "tools/call", {"name": tool, "arguments": arguments or {}}, self.call_timeout_s
            )
        value = result.get("structuredContent")
        if not isinstance(value, dict):
            value = _text_content(result)
        if result.get("isError") is True:
            raise GlintError(_plain(value.get("error") or "the request was refused"))
        return value

    async def _ensure(self) -> None:
        if self.closed:
            raise GlintError("it is closed for this session")
        if self.running and self._ready:
            return
        await self._kill()
        self._ready = False
        self.stderr_tail.clear()
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.env,
                cwd=self.cwd,
                limit=MAX_LINE_BYTES + 1024,
            )
        except (OSError, ValueError) as exc:
            self.proc = None
            raise GlintError(f"it could not be started ({type(exc).__name__})") from None
        self.starts += 1
        self._pumps = [asyncio.create_task(self._read(self.proc)), asyncio.create_task(self._drain(self.proc))]
        if self.closed:  # the session ended while the program was starting
            await self._kill()
            raise GlintError("it is closed for this session")
        try:
            hello = await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "freefall-live", "version": "1"},
                },
                self.start_timeout_s,
            )
        except GlintError as exc:
            await self._kill()
            raise GlintError(f"it could not be started: {exc}") from None
        if not isinstance(hello.get("protocolVersion"), str):
            await self._kill()
            raise GlintError("it could not be started: it did not answer like an MCP server")
        await self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._ready = True

    async def _write(self, message: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise GlintError(self._gone())
        try:
            text = json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        except (ValueError, RecursionError):  # NaN or Infinity, or nesting no parser takes
            raise GlintError("the scene has a value Glint cannot read") from None
        data = text.encode("utf-8", "replace") + b"\n"
        if len(data) > MAX_LINE_BYTES:
            raise GlintError("the scene is too large")
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (OSError, RuntimeError):  # a broken pipe, or a transport already closed
            raise GlintError(self._gone()) from None

    async def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._next_id += 1
        rid = self._next_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        try:
            # The limit covers the write too: a program that stopped reading
            # its input fills the pipe, and the write would wait for good.
            async with asyncio.timeout(timeout):
                await self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                reply = await future
        except TimeoutError:
            # What it did with the request is unknown: never reuse it.
            self._pending.pop(rid, None)
            await self._kill()
            raise GlintError("it did not answer in time") from None
        finally:
            self._pending.pop(rid, None)
        if isinstance(reply.get("error"), dict):
            raise GlintError(_plain(reply["error"].get("message") or "the request was refused"))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        """Replies by id. Anything else on stdout (a notification, a request,
        a line that is not JSON) is dropped: tool state is data."""
        assert proc.stdout is not None
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:  # a line above the limit: the stream is no longer in step
                    break
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict) or isinstance(message.get("id"), bool) or "method" in message:
                    continue
                if not (isinstance(message.get("result"), dict) or isinstance(message.get("error"), dict)):
                    continue
                future = self._pending.get(message.get("id")) if isinstance(message.get("id"), int) else None
                if future is not None and not future.done():
                    future.set_result(message)
        finally:
            if proc is self.proc:
                self._ready = False
            self._fail_pending(GlintError(self._gone()))

    async def _drain(self, proc: asyncio.subprocess.Process) -> None:
        """Keep stderr from filling its pipe; keep the last lines for nobody
        but a debugger (they are never sent to the model)."""
        assert proc.stderr is not None
        while True:
            try:
                line = await proc.stderr.readline()
            except ValueError:
                continue
            if not line:
                return
            self.stderr_tail.append(line.decode("utf-8", "replace").strip()[:200])

    def _gone(self) -> str:
        return "its program exited"

    def _fail_pending(self, exc: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(exc)
                future.exception()  # read here: a caller that was cancelled never reads it

    async def _kill(self) -> None:
        """End the process now and collect it."""
        proc, self.proc = self.proc, None
        self._ready = False
        try:
            if proc is not None:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                with suppress(Exception):
                    async with asyncio.timeout(self.exit_wait_s):
                        await proc.wait()
        finally:  # also when the caller is cancelled while waiting
            await self._stop_pumps()

    async def _stop_pumps(self) -> None:
        pumps, self._pumps = self._pumps, []
        for task in pumps:
            task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)

    async def close(self) -> None:
        """End of the session: close stdin (the server exits on end of input),
        wait a moment, then terminate, then kill. Safe to call twice, and
        while a call is still waiting (that call fails)."""
        self.closed = True
        proc, self.proc = self.proc, None
        self._ready = False
        self._fail_pending(GlintError("it is closed for this session"))
        try:
            if proc is not None:
                if proc.stdin is not None:
                    with suppress(Exception):
                        proc.stdin.close()
                for stop in (None, proc.terminate, proc.kill):
                    if proc.returncode is not None:
                        break
                    if stop is not None:
                        with suppress(ProcessLookupError):
                            stop()
                    with suppress(Exception):
                        async with asyncio.timeout(self.exit_wait_s):
                            await proc.wait()
        finally:
            # A caller cancelled during the waits must not leave a program
            # that ignores end of input running: the reference is gone.
            if proc is not None and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            await self._stop_pumps()


def _text_content(result: dict[str, Any]) -> dict[str, Any]:
    """The first text block as JSON, for a server that sends no structuredContent."""
    for block in result.get("content") or ():
        if isinstance(block, dict) and block.get("type") == "text":
            try:
                value = json.loads(block.get("text") or "")
            except ValueError:
                return {"error": str(block.get("text") or "")}
            return value if isinstance(value, dict) else {}
    return {}


_PATH = re.compile(r"(?<![\w.~])~?/[^\s'\"]+")


def _plain(text: Any) -> str:
    """Text from Glint for the model: one line, short, and no file paths."""
    return _PATH.sub("(a path)", " ".join(_printable(text, " \n\t").split()))[:200]


def _printable(text: Any, keep: str = "") -> str:
    """Without control, zero-width and unpaired surrogate characters."""
    return "".join(ch for ch in str(text if text is not None else "") if ch.isprintable() or ch in keep)


# ------------------------------------------------------------------ scene data
def _fit(text: Any, max_bytes: int, default: str) -> str:
    """One line of text within Glint's UTF-8 byte limit, never blank."""
    s = " ".join(_printable(text, " \t\n").split()) or default
    return s.encode()[:max_bytes].decode("utf-8", "ignore").strip() or default


def _ident(raw: Any, used: set[str], prefix: str) -> str:
    """An id Glint accepts (letters, digits, _ and -), unique in the scene."""
    base = _NOT_ID.sub("-", str(raw or "").strip()).strip("-")[:56]
    base = base or f"{prefix}{len(used) + 1}"
    out, n = base, 2
    while out in used:
        out, n = f"{base}-{n}", n + 1
    used.add(out)
    return out


def _is_number(value: Any) -> bool:
    """A JSON number: not true or false, and not NaN, which no clamp can place.
    Only a float is asked whether it is NaN: an integer too large for a float
    is still a number, and the clamp brings it into range."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not (isinstance(value, float) and math.isnan(value))


def _number(value: Any, low: float, high: float, default: float) -> float:
    if not _is_number(value):
        return default
    return float(min(high, max(low, value)))


def _triple(value: Any, low: float, high: float, default: float) -> dict[str, float]:
    """[x, y, z], {x, y, z} or one number for all three, clamped."""
    if isinstance(value, dict):
        items = [value.get(k) for k in "xyz"]
    elif isinstance(value, (list, tuple)):
        items = [*value, None, None, None][:3]
    else:
        items = [value, value, value]
    return {k: _number(v, low, high, default) for k, v in zip("xyz", items)}


def _objects(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def layout(ids: list[str], edges: list[tuple[str, str]]) -> dict[str, tuple[float, float]]:
    """Left to right by depth (the longest path of arrows that reaches a
    node), top to bottom within one depth. Glint keeps positions in 0.1..0.9."""
    depth = dict.fromkeys(ids, 0)
    for _ in ids:  # at most len(ids) passes: a cycle stops moving instead of looping
        moved = False
        for a, b in edges:
            if depth[b] < depth[a] + 1 <= len(ids) - 1:
                depth[b], moved = depth[a] + 1, True
        if not moved:
            break
    columns = sorted(set(depth.values()))
    out = {}
    for c, d in enumerate(columns):
        members = [i for i in ids if depth[i] == d]
        x = 0.5 if len(columns) == 1 else 0.12 + 0.76 * c / (len(columns) - 1)
        for r, i in enumerate(members):
            y = 0.5 if len(members) == 1 else 0.14 + 0.72 * r / (len(members) - 1)
            out[i] = (round(x, 3), round(y, 3))
    return out


def _name(raw: Any) -> str:
    """An id or label as the model wrote it (a number too), trimmed."""
    return "" if raw is None or isinstance(raw, (bool, dict, list)) else str(raw).strip()


def _scene(kind: str, title: Any, default_title: str) -> dict[str, Any]:
    return {
        "version": 1,
        "id": f"freefall-{kind}",
        "title": _fit(title, 160, default_title),
        "kind": kind,
        "nodes": [],
        "edges": [],
        "parts": [],
    }


def diagram_scene(title: Any, nodes: Any, edges: Any) -> dict[str, Any]:
    rows = _objects(nodes)
    if not rows:
        raise GlintError("a diagram needs at least one node")
    if len(rows) > MAX_NODES:
        raise GlintError(f"a diagram has at most {MAX_NODES} nodes")
    used: set[str] = set()
    # What the model may call a node in an edge, most exact first: the id it
    # gave, that id in any case, then the label. An id always beats a label.
    by_id: dict[str, str] = {}
    by_id_low: dict[str, str] = {}
    by_label: dict[str, str] = {}
    placed: dict[str, tuple[float, float]] = {}
    out_nodes = []
    for row in rows:
        label = _fit(row.get("label") or row.get("id"), 80, "Node")
        nid = _ident(row.get("id") or label, used, "n")
        given = _name(row.get("id"))
        if given:
            by_id.setdefault(given, nid)
            by_id_low.setdefault(given.lower(), nid)
        by_id.setdefault(nid, nid)
        if _name(row.get("label")):
            by_label.setdefault(_name(row.get("label")).lower(), nid)
        if all(isinstance(row.get(k), (int, float)) and not isinstance(row.get(k), bool) for k in "xy"):
            placed[nid] = (_number(row["x"], 0.1, 0.9, 0.5), _number(row["y"], 0.1, 0.9, 0.5))
        out_nodes.append({"id": nid, "label": label})
    pairs: list[tuple[str, str]] = []
    for row in _objects(edges):
        a, b = (
            by_id.get(name) or by_id_low.get(name.lower()) or by_label.get(name.lower())
            for name in (_name(row.get("from")), _name(row.get("to")))
        )
        if a is None or b is None:
            raise GlintError(f"edge {row.get('from')!r} to {row.get('to')!r} names a node that is not in nodes")
        if a != b and (a, b) not in pairs:
            pairs.append((a, b))
    if len(pairs) > MAX_EDGES:
        raise GlintError(f"a diagram has at most {MAX_EDGES} edges")
    auto = layout([n["id"] for n in out_nodes], pairs)
    where = placed if len(placed) == len(out_nodes) else auto
    scene = _scene("diagram", title, "Diagram")
    scene["nodes"] = [{**n, "x": where[n["id"]][0], "y": where[n["id"]][1]} for n in out_nodes]
    scene["edges"] = [{"from": a, "to": b} for a, b in pairs]
    return scene


def model_scene(title: Any, parts: Any) -> dict[str, Any]:
    rows = _objects(parts)
    if not rows:
        raise GlintError("a model needs at least one part")
    if len(rows) > MAX_PARTS:
        raise GlintError(f"a model has at most {MAX_PARTS} parts")
    used: set[str] = set()
    scene = _scene("assembly", title, "3D model")
    for row in rows:
        shape = str(row.get("shape") or "box").strip().lower()
        if shape not in SHAPES:
            raise GlintError(f"shape {shape!r} is not one of {', '.join(SHAPES)}")
        label = _fit(row.get("label") or row.get("id"), 80, shape.capitalize())
        scene["parts"].append(
            {
                "id": _ident(row.get("id") or label, used, "p"),
                "label": label,
                "shape": shape,
                "position": _triple(row.get("at", row.get("position")), -10.0, 10.0, 0.0),
                "size": _triple(row.get("size"), 0.05, 5.0, 1.0),
            }
        )
    return scene


def note_scene(title: Any, text: Any) -> dict[str, Any]:
    body = _printable(text, "\n\t").strip().encode()[:2048].decode("utf-8", "ignore").strip()
    if not body:
        raise GlintError("a note needs text")
    scene = _scene("explanation", title, "Note")
    scene["text"] = body
    return scene


# ------------------------------------------------------------------ live tools
class GlintTools:
    """The `scene` and `scene_view` Live tools (a LiveAgent extra)."""

    prompt = PROMPT
    tools = TOOLS

    def __init__(self, mcp: McpStdio | None, *, scenes_dir: str | Path | None = None, problem: str = ""):
        self.mcp = mcp
        try:
            self.scenes_dir = Path(scenes_dir).expanduser() if scenes_dir else None
        except (RuntimeError, ValueError):  # "~nobody/scenes": no such home
            self.scenes_dir = None
        # Why Glint cannot run at all (a path that is not a trusted program):
        # every call answers this, in words the model can pass on.
        self.problem = problem

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = {"scene": self.scene, "scene_view": self.view}.get(name)
        if handler is None:
            return {"ok": False, "error": f"unknown tool {name}"}
        if self.problem or self.mcp is None:
            return {"ok": False, "error": self.problem or "Glint is not set up"}
        try:
            async with asyncio.timeout(OP_TIMEOUT_S):
                return await handler(**args)
        except GlintError as exc:
            return {"ok": False, "error": f"Glint: {exc}"}
        except TimeoutError:
            return {"ok": False, "error": "Glint: it did not answer in time"}
        except TypeError as exc:  # an argument the tool does not have
            return {"ok": False, "error": f"bad arguments: {_plain(exc)}"}
        except Exception as exc:  # never the reason a Live tool call goes unanswered
            return {"ok": False, "error": f"Glint: the request could not be handled ({type(exc).__name__})"}

    async def glint(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """The one way out to Glint: a tool on the list, or nothing."""
        if tool not in ALLOWED or self.mcp is None:
            raise GlintError(f"{tool} is not a Glint tool Freefall uses")
        return await self.mcp.call(tool, arguments)

    async def close(self) -> None:
        if self.mcp is not None:
            await self.mcp.close()

    # ------------------------------------------------------------- scene
    async def scene(
        self,
        op: str = "status",
        title: str = "",
        nodes: Any = None,
        edges: Any = None,
        parts: Any = None,
        text: str = "",
        name: str = "",
    ) -> dict[str, Any]:
        assert self.mcp is not None
        op = str(op or "status").strip().lower()
        if op == "list":
            return {"ok": True, "scenes": self.saved()[:MAX_LISTED], **({} if self.scenes_dir else {"note": NO_FOLDER})}
        if op == "status":
            return self.report(await self.glint("workspace_get"), camera=True)
        if op in ("show", "hide"):
            return self.report(await self.glint("overlay_set", {"visible": op == "show"}))
        if op == "clear":
            # Glint goes back to its own sample scene, hidden: not worth describing.
            state = await self.glint("workspace_reset")
            overlay = state.get("overlay") if isinstance(state.get("overlay"), dict) else {}
            return {"ok": True, "cleared": True, "on_screen": overlay.get("rendered") is True}
        if op == "diagram":
            data = diagram_scene(title, nodes, edges)
        elif op == "model":
            data = model_scene(title, parts)
        elif op == "note":
            data = note_scene(title, text)
        elif op == "open":
            data = self.load(name)
        else:
            return {"ok": False, "error": f"unknown op {op!r}; use one of {', '.join(OPS)}"}
        await self.glint("scene_replace", {"scene": data})
        return self.report(await self.glint("overlay_set", {"visible": True}))

    # ------------------------------------------------------------- scene_view
    async def view(
        self,
        select: Any = None,
        yaw: Any = None,
        pitch: Any = None,
        zoom: Any = None,
        isolate: Any = None,
        priming: Any = None,
        controls: Any = None,
        reset: Any = None,
    ) -> dict[str, Any]:
        assert self.mcp is not None
        settings: dict[str, Any] = {}
        for key, value, low, high in (
            ("yawDegrees", yaw, -180.0, 180.0),
            ("pitchDegrees", pitch, 5.0, 85.0),
            ("zoom", zoom, 0.3, 5.0),
        ):
            if value is not None:
                if not _is_number(value):
                    return {"ok": False, "error": f"{key.removesuffix('Degrees')} must be a number"}
                settings[key] = float(min(high, max(low, value)))
        for name, key, value in (
            ("isolate", "isolateSelection", isolate),
            ("priming", "showPriming", priming),
            ("controls", "controlsVisible", controls),
        ):
            if value is not None:
                if not isinstance(value, bool):
                    return {"ok": False, "error": f"{name} must be true or false"}
                settings[key] = value
        chosen = select is not None and str(select).strip() != ""
        if not (chosen or settings or reset is True):
            return {
                "ok": False,
                "error": "scene_view needs select, yaw, pitch, zoom, isolate, priming, controls or reset",
            }
        state: dict[str, Any] | None = None
        if chosen:
            wanted = str(select).strip()
            target = None
            if wanted.lower() not in ("none", "null", "nothing", "clear"):
                target = pick(wanted, await self.glint("workspace_get"))
            state = await self.glint("selection_set", {"id": target})
        if reset is True:
            state = await self.glint("camera_reset")
        if settings:
            state = await self.glint("view_set", settings)
        return self.report(state or {}, camera=True)

    # ------------------------------------------------------------- helpers
    def report(self, state: dict[str, Any], *, camera: bool = False) -> dict[str, Any]:
        """What the model needs from Glint's state, in few words: never the
        packed geometry, never Glint's window metadata. `camera` adds the
        view settings (status and scene_view; a new scene has the defaults)."""
        scene = state.get("scene") if isinstance(state.get("scene"), dict) else {}
        overlay = state.get("overlay") if isinstance(state.get("overlay"), dict) else {}
        view = state.get("view") if isinstance(state.get("view"), dict) else {}
        out: dict[str, Any] = {
            "ok": True,
            "kind": {"assembly": "model", "explanation": "note"}.get(scene.get("kind"), scene.get("kind")),
            "title": _plain(scene.get("title") or "")[:80],
            "on_screen": overlay.get("rendered") is True,
            "selected": state.get("selectedID"),
        }
        ids = [str(e.get("id")) for key in ("nodes", "parts") for e in _objects(scene.get(key))]
        if ids:
            out["ids"] = ids[:MAX_LISTED]
        layers = (
            _objects((scene.get("toolpath") or {}).get("layers")) if isinstance(scene.get("toolpath"), dict) else []
        )
        if layers:
            out["layers"] = len(layers)
            out["material"] = _plain(scene["toolpath"].get("material") or "")[:40]
        if view and camera:
            out["view"] = {
                "yaw": view.get("yawDegrees"),
                "pitch": view.get("pitchDegrees"),
                "zoom": view.get("zoom"),
                "isolate": view.get("isolateSelection"),
                "priming": view.get("showPriming"),
                "controls": view.get("controlsVisible"),
            }
        if state.get("mode") == "headless":
            out["note"] = HEADLESS
        elif overlay.get("requestedVisible") is True and overlay.get("rendered") is not True:
            out["note"] = "Glint has the scene but its window is not showing"
        return out

    def saved(self) -> list[str]:
        """Names of the prepared scenes in the scenes folder (no reading)."""
        folder = self.scenes_dir
        if folder is None:
            return []
        try:
            return sorted(p.stem for p in folder.iterdir() if p.suffix.lower() == ".json" and p.is_file())
        except OSError:
            return []

    def load(self, name: Any) -> dict[str, Any]:
        """One prepared scene by name: a regular .json file directly inside
        the scenes folder, never a path. Glint checks the scene itself."""
        if self.scenes_dir is None:
            raise GlintError(NO_FOLDER)
        wanted = str(name or "").strip().lower().removesuffix(".json")
        if not wanted:
            raise GlintError('open needs a name; scene(op "list") names the prepared scenes')
        names = self.saved()
        match = [n for n in names if n.lower() == wanted] or [n for n in names if wanted in n.lower()]
        if len(match) != 1:
            hint = f"more than one matches: {', '.join(match[:6])}" if match else "use list to see the names"
            raise GlintError(f"no prepared scene named {wanted!r}; {hint}")
        try:
            folder = self.scenes_dir.resolve(strict=True)
            path = (folder / f"{match[0]}.json").resolve(strict=True)
            inside = path.parent == folder and path.suffix.lower() == ".json" and path.is_file()
            if not inside or path.stat().st_size > MAX_SCENE_BYTES:
                raise GlintError(f"{match[0]!r} is not a scene file Glint accepts (384 KiB at most)")
            data = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            raise GlintError(f"{match[0]!r} could not be read as a scene") from None
        if not isinstance(data, dict):
            raise GlintError(f"{match[0]!r} is not a scene")
        return data


def pick(wanted: str, state: dict[str, Any]) -> str:
    """The id of the element or toolpath layer the model means: an id, a
    label (any case, or its start when only one starts so), or a layer number
    counted from 1."""
    scene = state.get("scene") if isinstance(state.get("scene"), dict) else {}
    layers = _objects((scene.get("toolpath") or {}).get("layers")) if isinstance(scene.get("toolpath"), dict) else []
    rows = [*_objects(scene.get("nodes")), *_objects(scene.get("parts")), *layers]
    ids = [str(r.get("id")) for r in rows]
    if wanted in ids:
        return wanted
    low = wanted.lower()
    for test in (
        lambda r: str(r.get("id")).lower() == low,
        lambda r: str(r.get("label") or "").lower() == low,
        lambda r: str(r.get("label") or "").lower().startswith(low),
    ):
        hits = [str(r.get("id")) for r in rows if test(r)]
        if len(hits) == 1:
            return hits[0]
    number = re.fullmatch(r"(?:layer\s*)?(\d+)", low)
    if number and layers and 1 <= int(number.group(1)) <= len(layers):
        return str(layers[int(number.group(1)) - 1].get("id"))
    some = ", ".join(ids[:8]) or "nothing to select"
    raise GlintError(f"nothing in the scene matches {wanted!r} ({some}{'...' if len(ids) > 8 else ''})")


# ------------------------------------------------------------------ setup
# What glint-mcp gets from the brain's environment: enough to run, never the
# brain's API keys or anything else.
_ENV_KEEP = {"HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "__CF_USER_TEXT_ENCODING"}
_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ) if env is None else env
    out = {k: v for k, v in env.items() if k in _ENV_KEEP or k.startswith("LC_")}
    out["PATH"] = _SYSTEM_PATH
    return out


def from_config(config: Any) -> GlintTools | None:
    """The Live extra for this config, or None when `glint_mcp_bin` is not
    set (the default: Live is then exactly as without this file).

    A path that is set but cannot be trusted still gives the tools, and every
    call says why it cannot run: the user asked for Glint, so the model can
    tell them what is wrong instead of not knowing the tools exist."""
    raw = str(getattr(config, "glint_mcp_bin", "") or "").strip()
    if not raw:
        return None
    scenes = str(getattr(config, "glint_scenes_dir", "") or "").strip() or None
    control = str(getattr(config, "glint_control_dir", "") or "").strip()
    from ..providers.chatgpt import trusted_executable

    path = os.path.expanduser(raw)
    program = trusted_executable(path) if os.path.isabs(path) else None
    if program is None:
        why = "Glint is not available: glint_mcp_bin must be an absolute path to a program only you can replace"
        print(f"Live: {why}", file=sys.stderr, flush=True)
        return GlintTools(None, scenes_dir=scenes, problem=why)
    if control:
        folder = os.path.expanduser(control)
        if not os.path.isabs(folder):
            why = "Glint is not available: glint_control_dir must be an absolute path"
            print(f"Live: {why}", file=sys.stderr, flush=True)
            return GlintTools(None, scenes_dir=scenes, problem=why)
        argv = [program, "--attach", folder]
    else:
        argv = [program, "--headless"]
    try:
        home: str | None = str(Path.home())
    except RuntimeError:
        home = None
    return GlintTools(McpStdio(argv, env=child_env(), cwd=home), scenes_dir=scenes)
