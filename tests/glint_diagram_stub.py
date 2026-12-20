#!/usr/bin/env python3
"""Dedicated Glint MCP stub for extended diagram schema v1, incremental edits,
`expectedRevision`, and selection retention (tests/test_live_glint.py).

Models the updated Glint contract without touching `tests/glint_stub.py`:
- Optional diagram root `diagramStyle` (flow | architecture | mindmap | sequence)
- Optional edge `label` (string, <= 80 UTF-8 bytes)
- Repeated ordered `(from, to)` edges allowed only when `diagramStyle == "sequence"`
- Optional `expectedRevision` on `scene_replace` (rejects stale revisions without
  mutating workspace state)
- Selection retention when `scene_replace` keeps the same `scene.id` and the
  selected element still exists; selection clears on a fresh `scene.id` or when
  the selected element is removed
- `GLINT_STUB_MODE=bump_after_get`: simulates a concurrent external change right
  after `workspace_get` returns, deterministically testing `expectedRevision`
"""

from __future__ import annotations

import json
import os
import sys

LOG = os.environ.get("GLINT_STUB_LOG", "")
MODE = os.environ.get("GLINT_STUB_MODE", "")
KINDS = {"diagram", "assembly", "image", "toolpath", "explanation", "chart"}
DIAGRAM_STYLES = {"flow", "architecture", "mindmap", "sequence"}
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


def validate_scene(scene: object) -> dict:
    if not isinstance(scene, dict):
        raise ValueError("Scene must be an object.")
    required = {"version", "id", "title", "kind", "nodes", "edges", "parts"}
    if not required <= set(scene) or scene["kind"] not in KINDS:
        raise ValueError("Scene contains an unknown field or a malformed object.")
    kind = scene["kind"]
    if kind == "diagram":
        allowed_root = required | {"diagramStyle"}
        if set(scene) - allowed_root:
            raise ValueError(f"Unknown scene field(s): {sorted(set(scene) - allowed_root)}")
        style = scene.get("diagramStyle")
        if style is not None:
            if not isinstance(style, str) or style not in DIAGRAM_STYLES:
                raise ValueError(f"Invalid diagramStyle: {style!r}")
        nodes = scene.get("nodes")
        edges = scene.get("edges")
        if not isinstance(nodes, list) or not (1 <= len(nodes) <= 40):
            raise ValueError("Diagram must have between 1 and 40 nodes.")
        if not isinstance(edges, list) or len(edges) > 100:
            raise ValueError("Diagram must have at most 100 edges.")
        node_ids: set[str] = set()
        for node in nodes:
            if not isinstance(node, dict) or set(node) != {"id", "label", "x", "y"}:
                raise ValueError("Malformed diagram node.")
            nid, label, x, y = node["id"], node["label"], node["x"], node["y"]
            if not isinstance(nid, str) or not nid or nid in node_ids:
                raise ValueError("Duplicate or empty node id.")
            if not isinstance(label, str) or not label or len(label.encode("utf-8")) > 80:
                raise ValueError("Invalid node label.")
            for coord in (x, y):
                if isinstance(coord, bool) or not isinstance(coord, (int, float)) or not (0.1 <= coord <= 0.9):
                    raise ValueError("Node position outside 0.1..0.9.")
            node_ids.add(nid)
        seen_pairs: set[tuple[str, str]] = set()
        for edge in edges:
            if not isinstance(edge, dict) or not ({"from", "to"} <= set(edge) <= {"from", "to", "label"}):
                raise ValueError("Malformed diagram edge.")
            src, dst = edge["from"], edge["to"]
            if src not in node_ids or dst not in node_ids or src == dst:
                raise ValueError("Edge endpoints must reference distinct nodes in the diagram.")
            if "label" in edge:
                elabel = edge["label"]
                if not isinstance(elabel, str) or not elabel or len(elabel.encode("utf-8")) > 80:
                    raise ValueError("Invalid edge label.")
            if style != "sequence":
                if (src, dst) in seen_pairs:
                    raise ValueError("Duplicate edge pair outside sequence mode.")
                seen_pairs.add((src, dst))
    return scene


class Workspace:
    def __init__(self, mode: str):
        self.mode = mode
        self.reset()
        self.revision = 0
        self._bumped = False

    def reset(self) -> None:
        self.scene = json.loads(json.dumps(DEMO))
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

    def ids(self, scene: dict | None = None) -> set[str]:
        s = self.scene if scene is None else scene
        layers = (s.get("toolpath") or {}).get("layers", [])
        return {e["id"] for e in [*s.get("nodes", []), *s.get("parts", []), *layers]}

    def execute(self, name: str, args: dict) -> tuple[dict, bool]:
        try:
            if name in ("instances_get", "instance_control"):
                raise ValueError("Instance management requires explicit native app attachment.")
            if name == "scene_replace":
                if "expectedRevision" in args:
                    exp = args["expectedRevision"]
                    if isinstance(exp, bool) or not isinstance(exp, int):
                        raise ValueError("expectedRevision must be an integer.")
                    if exp != self.revision:
                        raise ValueError(f"Revision conflict: expected {exp}, current is {self.revision}.")
                scene = validate_scene(args.get("scene"))
                same_scene = scene.get("id") == self.scene.get("id")
                next_ids = self.ids(scene)
                self.scene = json.loads(json.dumps(scene))
                if not (same_scene and self.selected in next_ids):
                    self.selected = None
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
                self.scene = json.loads(json.dumps(DEMO))
                self.selected = None
            elif name == "workspace_get":
                snap = self.snapshot()
                if MODE == "bump_after_get" and not self._bumped:
                    self._bumped = True
                    self.revision += 1
                    self.scene["title"] = "Concurrent external update"
                return snap, False
            self.revision += 1
            return self.snapshot(), False
        except (ValueError, KeyError, TypeError) as exc:
            return {"error": str(exc)}, True


def main() -> int:
    args = sys.argv[1:]
    workspace = Workspace("app" if args[:1] == ["--attach"] else "headless")
    log({"start": args, "env": sorted(os.environ)})
    ready = False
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
            continue
        if method == "initialize":
            reply = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "glint", "version": "0.2.0"},
            }
        elif not ready:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": "Initialize first"}})
            continue
        elif method == "tools/call":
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
        send({"jsonrpc": "2.0", "id": rid, "result": reply})
    log({"eof": True})
    return 0


if __name__ == "__main__":
    sys.exit(main())
