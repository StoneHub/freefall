#!/usr/bin/env python3
"""A stand-in for `glint-mcp` (tests/test_live_glint.py): the same stdio
framing (one JSON-RPC object per line), the same lifecycle (initialize, then
notifications/initialized, then tools) and a small copy of its workspace, so
the Live bridge is tested without Glint, a window or the network.

    glint_stub.py [--headless | --attach DIR]

GLINT_STUB_LOG   a file that gets one JSON line per thing that happened:
                 {"start": argv, "env": [names]}, every frame received, and
                 {"eof": true} when stdin closes.
GLINT_STUB_MODE  how to misbehave (default: answer everything):
                 hang_init   never answer initialize
                 hang_once   never answer tools/call, the first time only
                             (a marker file next to the log remembers)
                 die         exit without answering the first tools/call
                 ignore_eof  stay alive after stdin closes
                 noise       write junk around every reply
                 slow        answer tools/call after 0.3 s
                 deaf        stop reading stdin once initialized
                 echo_request  before each reply, a request and an empty
                             message that carry the same id
"""

from __future__ import annotations

import json
import os
import sys
import time

LOG = os.environ.get("GLINT_STUB_LOG", "")
MODE = os.environ.get("GLINT_STUB_MODE", "")
KINDS = {"diagram", "assembly", "image", "toolpath", "explanation"}
TOOLS = {
    "instances_get",
    "instance_control",
    "workspace_get",
    "scene_replace",
    "scene_demo",
    "selection_set",
    "overlay_set",
    "camera_reset",
    "view_set",
    "workspace_reset",
}
DEMO = {
    "version": 1,
    "id": "demo",
    "title": "Demo",
    "kind": "diagram",
    "nodes": [{"id": "a", "label": "A", "x": 0.5, "y": 0.5}],
    "edges": [],
    "parts": [],
}


def log(entry: dict) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


class Workspace:
    def __init__(self, mode: str):
        self.mode = mode
        self.reset()
        self.revision = 0

    def reset(self) -> None:
        self.scene = dict(DEMO)
        self.selected = None
        self.visible = False
        self.view = {
            "yawDegrees": 45.0,
            "pitchDegrees": 35.0,
            "zoom": 1.0,
            "isolateSelection": False,
            "showPriming": False,
            "controlsVisible": False,
        }

    def snapshot(self) -> dict:
        scene = json.loads(json.dumps(self.scene))
        omitted = isinstance(scene.get("toolpath"), dict)
        if omitted:
            scene["toolpath"].pop("dataBase64", None)
        return {
            "mode": self.mode,
            "instanceID": "primary",
            "revision": self.revision,
            "scene": scene,
            "geometryPayloadOmitted": omitted,
            "view": dict(self.view),
            "selectedID": self.selected,
            "overlay": {
                "requestedVisible": self.visible,
                "rendered": self.mode == "app" and self.visible,
                "clickThrough": False,
            },
        }

    def ids(self) -> set[str]:
        s = self.scene
        layers = (s.get("toolpath") or {}).get("layers", [])
        return {e["id"] for e in [*s.get("nodes", []), *s.get("parts", []), *layers]}

    def execute(self, name: str, args: dict) -> tuple[dict, bool]:
        try:
            if name in ("instances_get", "instance_control"):
                raise ValueError("Instance management requires explicit native app attachment.")
            if name == "scene_replace":
                scene = args.get("scene")
                required = {"version", "id", "title", "kind", "nodes", "edges", "parts"}
                if not isinstance(scene, dict) or not required <= set(scene) or scene["kind"] not in KINDS:
                    raise ValueError("Scene contains an unknown field or a malformed object.")
                self.scene, self.selected = scene, None
            elif name == "selection_set":
                if args.get("id") is not None and args["id"] not in self.ids():
                    raise ValueError("Selection does not exist in this scene.")
                self.selected = args.get("id")
            elif name == "overlay_set":
                self.visible = bool(args["visible"])
            elif name == "view_set":
                if not args:
                    raise ValueError("view_set needs a display setting.")
                if not 0.3 <= args.get("zoom", 1.0) <= 5.0:
                    raise ValueError("View value outside bounded range.")
                self.view.update(args)
            elif name == "camera_reset":
                self.view.update(yawDegrees=45.0, pitchDegrees=35.0, zoom=1.0)
            elif name == "workspace_reset":
                self.reset()
            elif name == "scene_demo":
                self.scene = dict(DEMO)
            elif name == "workspace_get":
                return self.snapshot(), False
            self.revision += 1
            return self.snapshot(), False
        except (ValueError, KeyError, TypeError) as exc:
            return {"error": str(exc)}, True


def main() -> int:
    args = sys.argv[1:]
    workspace = Workspace("app" if args[:1] == ["--attach"] else "headless")
    log({"start": args, "env": sorted(os.environ)})
    marker = LOG + ".hung" if LOG else ""
    ready = False
    # Bytes, not text: glint-mcp takes UTF-8 whatever the locale says, and on
    # Windows a text-mode stdin would read a request as cp1252.
    for raw in sys.stdin.buffer:
        try:
            message = json.loads(raw)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        log({"frame": message})
        method, rid = message.get("method"), message.get("id")
        if rid is None:
            ready = ready or method == "notifications/initialized"
            if ready and MODE == "deaf":
                time.sleep(60)
            continue
        if method == "initialize":
            if MODE == "hang_init":
                continue
            reply = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "glint", "version": "0.1.0"},
            }
        elif not ready:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": "Initialize first"}})
            continue
        elif method == "tools/call":
            if MODE == "die":
                return 3
            if MODE == "hang_once" and marker and not os.path.exists(marker):
                open(marker, "w").close()
                continue
            if MODE == "slow":
                time.sleep(0.3)
            params = message.get("params") or {}
            if params.get("name") not in TOOLS:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32602, "message": "Unknown tool or invalid arguments"},
                    }
                )
                continue
            value, failed = workspace.execute(params["name"], params.get("arguments") or {})
            reply = {
                "content": [{"type": "text", "text": json.dumps(value)}],
                "structuredContent": value,
                "isError": failed,
            }
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
            continue
        if MODE == "echo_request":
            send({"jsonrpc": "2.0", "id": rid, "method": "ping"})
            send({"jsonrpc": "2.0", "id": rid})
        if MODE == "noise":
            sys.stdout.write("this line is not JSON\n")
            send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "ignore me"}})
            send({"jsonrpc": "2.0", "id": 99999, "result": {"structuredContent": {"wrong": "id"}}})
            send(["not", "an", "object"])
        send({"jsonrpc": "2.0", "id": rid, "result": reply})
    log({"eof": True})
    if MODE == "ignore_eof":
        time.sleep(60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
