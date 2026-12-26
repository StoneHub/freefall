"""Per-run bridge from the streaming planner to an acknowledging client."""

import asyncio
import base64
import json
import math
import os
import time
import uuid
from contextlib import suppress
from io import BytesIO
from typing import Any

from PIL import Image, ImageChops
from .. import draw
from ..act.quartz import DryRunBackend
from ..act.events import sync_held
from ..act.executor import Executor, ExecResult
from ..brain.loop import STOPPED_BEFORE_SEND, Brain
from ..clock import ActionTiming
from ..commands import COORD_VERBS, ELEMENT_REF_VERBS, GUIDE_VERBS, MUTATING, Command, describe_command, parse_line
from ..elements import _clean_text
from ..platforms import resolve_platform
from ..act.keys import normalize_key
from ..safety.gate import MODIFIER_KEYS, SafetyGate, _unside
from ..tasks.routines import Recording


def target(cmd, frame):
    if cmd.verb in ELEMENT_REF_VERBS:
        el = cmd.args["element"]
        return dict(x=el["x"] + el["w"] // 2, y=el["y"] + el["h"] // 2, display=frame.meta.get("display", 0))
    if cmd.verb not in COORD_VERBS:
        return None
    a = cmd.args
    return dict(
        x=a.get("x", a.get("x1")),
        y=a.get("y", a.get("y1")),
        display=frame.meta.get("display", 0),
    )


CLIPBOARD_NOTICE = "I copied a picture to your clipboard. It replaced what you had copied before."

# Windows Drive types one character per SendInput call with a 15 ms pause
# (keys.rs TYPE_GAP_MS, public #939, #1129): 1,000 characters take about 15 s,
# inside the 30 s the brain waits for a command. A longer line is refused here
# before it gets a command id, and the model is told to split it.
WINDOWS_DRIVE_TYPE_CHARS = 1_000


def type_too_long(cmd: Command, mode: str, platform: str | None) -> str | None:
    """The refusal for a Windows Drive `type` line over
    WINDOWS_DRIVE_TYPE_CHARS characters, else None."""
    if cmd.verb != "type" or mode != "drive" or resolve_platform(platform) != "windows":
        return None
    n = len(cmd.args.get("text", ""))
    if n <= WINDOWS_DRIVE_TYPE_CHARS:
        return None
    return (
        f"type of {n} characters refused: Windows Drive types at most {WINDOWS_DRIVE_TYPE_CHARS} "
        f"characters in one type line. Nothing was typed. Split the text into type lines of at most "
        f"{WINDOWS_DRIVE_TYPE_CHARS} characters each."
    )


def crop_png(frame, a):
    """`copy X Y W H`: that region of `frame` as a base64 PNG with its size,
    clipped to the frame, or None when nothing of it is inside."""
    try:
        img = Image.open(BytesIO(frame.jpeg))
        box = (max(0, a["x"]), max(0, a["y"]), min(img.width, a["x"] + a["w"]), min(img.height, a["y"] + a["h"]))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return None
        crop = img.crop(box).convert("RGB")
        buf = BytesIO()
        crop.save(buf, "PNG")
    except Exception:
        return None
    return dict(png=base64.b64encode(buf.getvalue()).decode("ascii"), width=crop.width, height=crop.height)


# Coordinate lines that post no input and read the turn's own frame (the
# brain crops inspect's zoom from it before the client runs the line): a
# screen that changed since cannot make them act on the wrong thing.
READS_ITS_FRAME = frozenset({"inspect"})


STALE_MEAN_DIFF = 10.0
STALE_PIXEL_DIFF = 20
STALE_CHANGED_FRACTION = 0.20


def _region_changed(old_jpeg: bytes, new_jpeg: bytes, box: tuple[int, int, int, int]) -> bool:
    """True when the RGB crop changed beyond minor JPEG/subpixel jitter."""
    with Image.open(BytesIO(old_jpeg)) as old_im, Image.open(BytesIO(new_jpeg)) as new_im:
        old_crop = old_im.crop(box).convert("RGB")
        new_crop = new_im.crop(box).convert("RGB")
        diff = ImageChops.difference(old_crop, new_crop)
        r, g, b = diff.split()
        max_hist = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
        total_px = sum(max_hist)
        if total_px == 0:
            return False
        changed_px = sum(max_hist[STALE_PIXEL_DIFF:])
        if changed_px / total_px > STALE_CHANGED_FRACTION:
            return True
        rgb_hist = diff.histogram()
        mean_diff = sum((i % 256) * c for i, c in enumerate(rgb_hist)) / (total_px * 3)
        return mean_diff >= STALE_MEAN_DIFF


def stale(cmd, frame, latest, now):
    if cmd.verb in ELEMENT_REF_VERBS:
        return False  # the client re-reads the element itself before acting
    if cmd.verb in READS_ITS_FRAME or cmd.verb in draw.ALL_DRAW_VERBS:
        return False  # posts no input; drawings never act on apps and must not stale-reject each other
    point = target(cmd, frame)
    if not point or latest is frame or now - frame.t <= 1.5:
        return False
    if (frame.width, frame.height, frame.meta.get("display")) != (
        latest.width,
        latest.height,
        latest.meta.get("display"),
    ):
        return True
    if frame.jpeg == latest.jpeg:
        return False
    x, y = point["x"], point["y"]
    u, v = cmd.args.get("x2", x), cmd.args.get("y2", y)
    boxes = [(min(x, u) - 8, min(y, v) - 8, max(x, u) + 9, max(y, v) + 9)]
    if (u, v) != (x, y):
        # What is picked up and where it is dropped each count alone: a dialog
        # over the drop point is a small part of a long drag's whole box.
        boxes += [(px - 8, py - 8, px + 9, py + 9) for px, py in ((x, y), (u, v))]
    return any(_region_changed(frame.jpeg, latest.jpeg, box) for box in boxes)


def _reported_name(name: str) -> str:
    """A client's held-key name as the gate names it: mouse_left -> mouse,
    ctrl -> control, alt -> option, win -> cmd, rightctrl -> control. A name
    normalize_key does not know stays as sent, lowercased."""
    k = name.strip().lower()
    if k.startswith("mouse"):
        return "mouse"
    return _unside(normalize_key(k) or k)


class WireGate(SafetyGate):
    def __init__(self, session, decider):
        self.s = session
        cfg = session.cfg
        live = session.mode != "dry-run"
        super().__init__(
            decider,
            live=live,
            confirm=self.ask,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            # risk_check = "off" only applies to dry runs. In background and
            # drive mode, sends, deletes, purchases, payments and credentials
            # are always risk-checked, whatever the config file says; they ask
            # first unless the user turned confirmations off in the app.
            mode=cfg.risk_check if not live else "mutating",
            confirmations=getattr(session, "confirmations", True),
            platform=getattr(session, "platform", None),
            fast_path=cfg.risk_fast_path,
        )

        self.held = session.held
        self.line = session.typed_line

    def target_app(self):
        """The session's target app: element tables come from it only."""
        target = getattr(self.s, "target_app", None)
        return target if isinstance(target, str) else None

    def reported_held(self) -> set[str]:
        """Keys the client says are down (client.state `held`), named as the
        gate names them (mouse_left is the mouse). The Windows and Linux
        clients send ctrl, alt and win, the gate's rules say control, option
        and cmd, so each name goes through normalize_key and loses its side
        (rightctrl is control). A report the gate cannot read counts as every
        modifier held."""
        names = self.s.state.get("held") or []
        if not isinstance(names, list) or not all(isinstance(k, str) for k in names):
            return set(MODIFIER_KEYS)
        return {_reported_name(k) for k in names}

    # The gate's own held set holds only keys it approved; the client
    # reports what is really down. After a desync (a reconnect with cmd
    # still down, the set cleared on Paused or Listening) either can miss a
    # key, so a key either one holds counts: `press delete` under a reported
    # cmd asks like `press cmd+delete`.
    def held_keys(self, held=()):
        return super().held_keys(set(held) | self.reported_held())

    def mouse_held(self, held=()):
        return super().mouse_held(set(held) | self.reported_held())

    async def ask(self, cmd, verdict):
        s = self.s
        key = uuid.uuid4().hex
        await s.label("Waiting for you")
        # A floor on the target names what the line lands on: `press space
        # (button "Delete selected")`, `press #2 (button "OK" in dialog ...)`.
        target = (
            verdict.reason.removeprefix("target is ")
            if verdict.reason.startswith("target is ")
            else (verdict.reason if verdict.reason.startswith("the focused element") else "")
        )
        what = f"{cmd.raw} ({target})" if target else describe_command(cmd)
        # Credentials, a signature, a payment or a second send: say which, it
        # asks even with confirmations off.
        if verdict.force and verdict.reason != target:
            what += f" ({verdict.reason})"
        approved = await s.request(
            key,
            "confirm.request",
            60,
            confirm_id=key,
            cmd_id=s.cmd_id,
            summary=what + (" (held: " + ", ".join(sorted(self.held)) + ")" if self.held else ""),
            countdown_s=60,
        )
        await s.label("Working")
        return approved is True

    async def finalize(self, cmd, v):
        v = self.in_order_verdict(cmd, v)
        s = self.s
        await s.emit(
            "computer.safety.finished",
            cmd_id=s.cmd_id,
            outcome="block" if v.action == "deny" else v.action,
            risk=v.risk,
            reason=v.reason,
        )
        return await super().finalize(cmd, v)


class DryRunOnly(ValueError):
    """A scripted (fake:) planner asked to act outside dry-run."""

    MESSAGE = (
        "The Demo model is scripted and runs in dry-run only. "
        "Switch to Dry-run, or pick a real model for Background or Drive."
    )

    def __init__(self, message: str = MESSAGE):
        super().__init__(message)


# How the apps name each keyed vendor (Settings > Models).
VENDOR_NAMES = {
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "vercel": "Vercel AI Gateway",
    "typesafe": "Typesafe",
}


class MissingKey(ValueError):
    """The chosen model needs an API key that is not set (code `missing_key`).

    The message leads with "No key for <provider>." so it survives the Mac
    overlay's 40 characters."""

    def __init__(self, vendor: str, env: str, platform: str | None = None):
        """`platform`: the client's, from session.create (the Mac app sends none)."""
        self.vendor, self.env = vendor, env
        name = VENDOR_NAMES.get(vendor, vendor)
        if os.environ.get("FREEFALL_APP_KEYS") is not None:
            # Freefall.app started this brain (cli.APP_KEYS_ENV) and strips
            # inherited keys from it: a variable would never reach it.
            super().__init__(f"No key for {name}. Paste it in Settings > Models.")
        elif platform == "windows":
            # The Windows client has no settings screen. The brain keeps the
            # user's environment, and setx keeps the key for every later start.
            super().__init__(f"No key for {name}. Run setx {env} <your key> in a terminal, then start Freefall again.")
        elif platform == "linux":
            super().__init__(f"No key for {name}. Run export {env}=<your key>, then start Freefall from that terminal.")
        else:
            super().__init__(f"No key for {name}. Add it in Settings > Models, or export {env}=<your key>.")


SCRIPTED_VENDORS = {"fake"}


def scripted(spec: str | None) -> bool:
    """True for providers that replay a fixed script instead of looking at the screen."""
    return (spec or "").partition(":")[0].strip().lower() in SCRIPTED_VENDORS


class WireSink(Executor):
    def __init__(self, session, scripted=False):
        super().__init__(DryRunBackend(), session.clock)
        self.s = session
        # Set when a scripted planner drives this sink: its lines never leave dry-run.
        self.scripted = scripted
        self.clipboard_said = False
        # The brain's stop check (SessionBrain sets it): asked again after the
        # last await before a line is posted.
        self.stopping = lambda: False
        self.releasing = lambda: False
        # Drive: True when a key line would go to an app other than the one
        # its task types into (SessionBrain.keys_elsewhere); an open's result.
        self.keys_elsewhere = None
        self.opened = lambda result: None

    async def execute(self, cmd, frame):
        s = self.s
        if self.scripted and not s.scripted_ok(s.mode):
            return ExecResult(cmd, error="dry_run_only")
        if s.mode == "guide" and cmd.verb not in GUIDE_VERBS:
            # The brain refuses these first; this holds even if a caller skips it.
            return ExecResult(cmd, error="guide_mode: Guide never acts")
        if cmd.verb == "say":
            await s.emit("say", text=cmd.args["text"])
        if cmd.verb == "task":
            await s.publish_tasks()
        if s.local:
            s.sent_cmd_id = s.cmd_id  # runs here, in the brain: not withdrawn
            res = await super().execute(cmd, frame)
            if cmd.verb == "scroll" and res.error is None:
                s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
            return res
        s.validate_mode(s.mode)
        if stale(cmd, frame, s.ring.newest(), s.clock.now()):
            return ExecResult(cmd, error="stale_target")
        if self.keys_elsewhere is not None and await self.keys_elsewhere(cmd):
            # Drive: another app is in front of the one this task types into
            # (it took focus, or the app opened is still launching). Never
            # posted: the keys would land in that app.
            return ExecResult(cmd, error="stale_target")
        if cmd.verb == "inspect":
            await s.emit("ink.draw", shape="rect", params=cmd.args, color="#4285ff", ttl_ms=1200)
        item = dict(
            cmd_id=s.cmd_id,
            line=cmd.raw,
            seq=frame.seq,
            frame_seq=frame.seq,
            mode=s.mode,
        )
        if point := target(cmd, frame):
            item["target"] = point
        if cmd.verb == "copy":
            # The picture is cut from the frame the model looked at, so it is
            # exactly what it asked for and nothing the client did not send.
            image = crop_png(frame, cmd.args)
            if image is None:
                return ExecResult(cmd, error="bad_command: nothing to copy in that region")
            item["image"] = image
        if cmd.verb in ELEMENT_REF_VERBS:
            if cmd.args.get("table") is None:
                return ExecResult(cmd, error="no element table")
            # The client resolves #N in this table and re-reads the element.
            item["element"] = dict(table=cmd.args["table"], n=cmd.args["el"])
            if cmd.args.get("ax_only"):
                # The line took the gate's fast path: no click or keys at the
                # element's centre if AX focus fails (ax_focus_failed).
                item["ax_only"] = True
        if cmd.args.get("confirmed"):
            # The user said yes to this line: the client types into a
            # password field only then.
            item["confirmed"] = True
        decided = s.clock.now()
        await s.label("Working")
        if self.stopping():
            # A stop or interrupt landed while the label went out: post nothing.
            return ExecResult(cmd, error=STOPPED_BEFORE_SEND)
        if cmd.verb != "release" and not self.releasing() and s.frame_hold(frame) is not None:
            # A hold can arrive during the gate, confirmation or label. Even
            # after recovery this line still belongs to its pre-hold frame.
            return ExecResult(cmd, error=s.held_message())
        s.sent_cmd_id = s.cmd_id
        reply = await s.request(s.cmd_id, "computer.commands", 30, cmds=[item])
        if not reply or reply.get("ok") is not True:
            return ExecResult(cmd, error=(reply or {}).get("error") or "no acknowledgement")
        if cmd.verb in MUTATING:
            acked = s.clock.now()
            s.acted.append((acked, cmd.verb, cmd.raw))
            s.action_times.append(
                dict(
                    line=cmd.raw,
                    frame_t=frame.t,
                    decided_t=decided,
                    posted_t=client_to_session(reply.get("at"), s.ring.newest()),
                    acked_t=acked,
                )
            )
        if cmd.verb == "copy" and s.mode != "dry-run" and not self.clipboard_said:
            # The picture replaced whatever the user had copied: say so, once per task.
            self.clipboard_said = True
            await s.emit("say", text=CLIPBOARD_NOTICE)
        if cmd.verb == "scroll":  # "again" / "a little more" repeat it (instant.py)
            s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
        at = reply.get("at")
        client_t = (
            float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at) else None
        )
        result = ExecResult(cmd, posted_t=s.clock.now(), posted_client_t=client_t)
        observed = reply.get("observed")
        if cmd.verb == "open" and isinstance(observed, dict) and observed.get("open") in OPEN_KINDS:
            result.opened_kind = observed["open"]
        if cmd.verb == "open" and s.mode == "drive" and isinstance(observed, dict):
            display = observed.get("opened_app")
            if isinstance(display, str) and display.isprintable() and len(display) <= 256:
                result.opened_app = display
        if cmd.verb == "open":
            self.opened(result)
        return result

    async def execute_draw_batch(self, items: list[tuple[str, Command]], frame) -> dict[str, ExecResult]:
        """Send a pre-approved batch of non-element draw commands in one
        `computer.commands` frame and collect every item's own acknowledgement."""
        s = self.s
        if self.scripted and not s.scripted_ok(s.mode):
            return {cid: ExecResult(cmd, error="dry_run_only") for cid, cmd in items}
        if any(
            cmd.verb not in draw.DRAW_VERBS or (s.mode == "guide" and cmd.verb not in GUIDE_VERBS) for _, cmd in items
        ):
            return {cid: ExecResult(cmd, error="not a draw batch") for cid, cmd in items}
        s.validate_mode(s.mode)
        await s.label("Working")
        if self.stopping():
            return {cid: ExecResult(cmd, error=STOPPED_BEFORE_SEND) for cid, cmd in items}
        if not self.releasing() and s.frame_hold(frame) is not None:
            held = s.held_message()
            return {cid: ExecResult(cmd, error=held) for cid, cmd in items}
        wire_cmds = [
            dict(cmd_id=cid, line=cmd.raw, seq=frame.seq, frame_seq=frame.seq, mode=s.mode) for cid, cmd in items
        ]
        s.sent_cmd_id = items[-1][0]
        replies = await s.request_batch([cid for cid, _ in items], "computer.commands", 30, cmds=wire_cmds)
        out: dict[str, ExecResult] = {}
        now = s.clock.now()
        for cid, cmd in items:
            reply = replies.get(cid)
            if not reply or reply.get("ok") is not True:
                out[cid] = ExecResult(cmd, error=(reply or {}).get("error") or "no acknowledgement")
                continue
            at = reply.get("at")
            client_t = (
                float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at) else None
            )
            out[cid] = ExecResult(cmd, posted_t=now, posted_client_t=client_t)
        return out


# Client refusals the planner can work around. Nothing was posted for any of
# them, so another turn is safe. A safety denial, a failed post or anything
# unknown still stops the task, and so does every refusal in Drive mode, where
# the real pointer and keyboard are in play.
# What a client's `observed.open` may say an `open` opened (docs/PROTOCOL.md).
OPEN_KINDS = frozenset({"app", "folder", "url", "draft"})

RECOVERY_HINTS = {
    "no_target_app": 'no app is receiving input yet. Write open "App name" for the app you need, or click '
    "inside one of its windows first; system-wide shortcuts such as Spotlight do not work here.",
    "open_not_found": "no app or folder has that name on this computer. Use the exact app name, or do the job "
    "in an app that is already open.",
    "open_not_frontmost": "the app did not come to the front. Try clicking its Dock icon or run press cmd+tab "
    "to switch to it.",
    "off_target_app": "this session is limited to one app, so another app or a folder cannot be opened. Do the "
    "task inside the shared app, or tell the user with say what you need them to share.",
    "element_disabled": "that element is disabled right now. Look at the screenshot for what must happen first.",
    "off_target_element": "that element is not in the app you are working in. Use the elements listed this turn.",
    "background_focus": "focusing that element would bring its app to the front, which Background mode never "
    "does. Click it by its position, or type into it with type #N; for a password field, click it, then type "
    '(type "text", not type #N); if it really needs focus, say so with say and ask the user to switch to Drive '
    "mode.",
}
# The one Drive refusal the planner may work around: the client emits it only
# in Drive, after `open` launched or activated the app but before any input
# was posted, so the next turn starts from a fresh screen.
DRIVE_RECOVERABLE = frozenset({"open_not_frontmost"})
MAX_RECOVERIES = 2  # refusals in a row before the task stops
OWN_APP = "Freefall"  # what the Mac app calls itself in client.state
FOCUS_REPORT_LAG_S = 1.2  # a client.state this long after a focus move reflects it


def _cmd_serial(cmd_id) -> int:
    """c_000000000012 -> 12; 0 for anything else (no command run yet)."""
    if isinstance(cmd_id, str) and cmd_id.startswith("c_") and cmd_id[2:].isdigit() and len(cmd_id) <= 24:
        return int(cmd_id[2:])
    return 0


def recoverable(error, mode):
    """The planner hint for a client refusal it may recover from, else None."""
    if not isinstance(error, str):
        return None
    code = error.split(":")[0].strip()
    if mode == "drive" and code in DRIVE_RECOVERABLE:
        return RECOVERY_HINTS[code]
    if mode not in ("background", "dry-run"):
        return None
    return RECOVERY_HINTS.get(code)


def client_to_session(at, frame):
    """A client-clock time on the session clock, offset by the newest frame
    (its client timestamp vs when it reached the brain; on loopback the
    upload time, a few ms, is the error). None without both."""
    client_ts = frame.meta.get("client_ts") if frame is not None else None
    if not isinstance(at, (int, float)) or not isinstance(client_ts, (int, float)):
        return None
    return at + (frame.t - client_ts)


class SessionBrain(Brain):
    recording: Recording | None = None
    _recoveries = 0
    stops_on_refused_line = False  # _dispatch below stops or recovers on each line

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(self.executor, WireSink):
            self.executor.stopping = self._stopping
            self.executor.releasing = lambda: self._releasing
            self.executor.keys_elsewhere = self.keys_elsewhere
            self.executor.opened = self._key_app_opened

    def turn_hints(self):
        """The client's newest report goes first, read again every turn: the
        app in front and the pointer change with each command."""
        # ax_focus (app text: a name and dialog text) is for the safety gate
        # only; the planner sees the app through the screenshot and the
        # element table. drive_consent is not the planner's business either.
        state = {k: v for k, v in self.executor.s.state.items() if k not in ("ax_focus", "drive_consent")}
        hint = ["Client state (untrusted): " + json.dumps(state)[:1024]] if state else []
        return hint + super().turn_hints()

    def no_frames(self):
        if self.executor.s.state.get("shared_app_hidden") is True:
            return (
                "no frames captured: the shared app has no visible window. Open one of its windows "
                "(or bring it back from the Dock or another Space), then try again"
            )
        return super().no_frames()

    def frontmost_app(self):
        """The client's last report (client.state); None in Private mode when
        another app is in front, or before the first report."""
        name = self.executor.s.state.get("frontmost_app")
        return name if isinstance(name, str) else None

    def notes_app(self):
        """The target app when the session has one (input goes only there),
        else the app the client reports in front."""
        return self.executor.s.target_app or self.frontmost_app()

    def clicks_keep_app(self):
        """Keys go to the target's process whatever a click hits: Background
        mode with a target app, or Private capture (Drive posts keys to the
        target's pid there). In Drive with Screen capture, or without a
        target, keys follow the app in front or the app last pointed at, and a
        click on a covered part of a window moves them."""
        s = self.executor.s
        return bool(s.target_app) and (s.mode == "background" or bool(s.private_capture))

    async def front_bundle(self):
        """The bundle id the client reports for the app input goes to
        (client.state `frontmost_bundle`: in Private mode the target's, only
        while it is in front). Trusted only from a report whose focus was read
        after the last command this session sent finished (`after_cmd` is that
        command): an older one may name Notes while a scroll since sent keys
        to Slack (a move or scroll does not mark focus as moved). No report
        that fresh: None, and Return asks."""
        s = self.executor.s
        bundle = s.state.get("frontmost_bundle")
        if not isinstance(bundle, str) or len(bundle) > 255 or self.client_focus() is None:
            return None
        focus = s.state.get("ax_focus")
        if not isinstance(focus, dict) or _cmd_serial(focus.get("after_cmd")) != s.serial:
            return None
        return bundle

    def _note_focus_moved(self):
        if self._keys_refused:
            # keys_elsewhere refused the line: it was never posted, so focus
            # did not move, and no client report will ever name its id.
            self._keys_refused = False
            return
        # Kept on the session, not this brain: each task (and each Insert)
        # gets a new brain, and the client's report may predate any of them.
        super()._note_focus_moved()
        s = self.executor.s
        s.focus_moved_t = self._focus_moved_t
        s.focus_moved_serial = s.serial

    def client_focus(self):
        """The focused element of the target app (the frontmost app without
        one) from the client's last client.state `ax_focus`: {role, title,
        context?}, where context is the title and text of the dialog around
        it. Untrusted app text, read only by the safety gate.

        None when the report may predate the last line that moved focus.
        `after_cmd` names the last command the client had run when it started
        reading focus; a focus-moving line with a later id makes the report
        stale however recently it arrived (a slow read reports old focus).
        A report without `after_cmd` counts only before any line moved focus.
        Also, a report counts only once it arrived FOCUS_REPORT_LAG_S after
        that line ran."""
        s = self.executor.s
        if getattr(s, "state_t", 0.0) < getattr(s, "focus_moved_t", 0.0) + FOCUS_REPORT_LAG_S:
            return None
        f = s.state.get("ax_focus")
        if not isinstance(f, dict):
            return None
        after = _cmd_serial(f.get("after_cmd"))
        if after < getattr(s, "focus_moved_serial", 0) or after > s.serial:
            # Older than the last focus move, or naming a command this
            # session never sent (c_999999999999): not a report to trust.
            return None
        role, title, context = (_clean_text(f.get(k)) for k in ("role", "title", "context"))
        if not role:
            return None
        el = {"role": role[:64]}
        if title:
            el["title"] = title
        if context:
            el["dialog"] = context
        return el

    async def _start_cmd(self, cmd, frame):
        s = self.executor.s
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        # Where the line will act, so the overlay can fly there while the gate
        # decides (feedback only: nothing is posted before the gate allows it,
        # and a denied or stopped line never reaches the client).
        preview = target(cmd, frame) if cmd.verb in MUTATING and cmd.verb != "copy" and s.mode != "guide" else None
        if preview:
            await s.emit("computer.safety.started", cmd_id=s.cmd_id, target=preview, frame_seq=frame.seq)
        else:
            await s.emit("computer.safety.started", cmd_id=s.cmd_id)
        return preview

    async def _start_retry(self, cmd, frame) -> None:
        await self._start_cmd(cmd, frame)

    async def _dispatch(self, cmd, timing, frame, assessment=None, plan=None):
        if cmd.verb == "point" or self.refuses(cmd):
            # Not sent to the client: the pointer lane returns lines, and each
            # one comes back through this method (cmd id, gate, client ack).
            # Guide mode refuses acting lines before they get a command id.
            return await Brain._dispatch(self, cmd, timing, frame, assessment, plan)
        s = self.executor.s
        if (self.interrupted.is_set() or self.killswitch.stopped) and not self._releasing:
            self._not_run(cmd)
            if assessment:
                assessment.cancel()
            return
        if self.refuses_draw(cmd, timing, assessment):
            return  # over a limit or not drawable on this client: no command id, the run goes on
        if self.skips_past_stroke_limit(cmd, timing, assessment):
            return  # past this turn's mouse-drawing limit: no command id, the run goes on next turn
        if self.refuses_long_type(cmd, timing, assessment):
            return  # too long for Windows Drive: no command id, the model splits it next turn
        if not s.local:
            sync_held(self.executor.held, s.state.get("held", []))
        preview = await self._start_cmd(cmd, frame)
        try:
            await super()._dispatch(cmd, timing, frame, assessment, plan)
        finally:
            if preview and s.sent_cmd_id != s.cmd_id:
                # It showed where it would act but never went out (blocked,
                # declined, stale target, repeat guard, stopped): the client
                # takes the overlay back instead of leaving it on that target.
                with suppress(Exception):
                    await s.emit("computer.safety.finished", cmd_id=s.cmd_id, withdrawn=True)
        timing.extra["cmd_id"] = s.cmd_id
        await self.report(timing)
        if timing.extra.get("repeat_skipped") or timing.extra.get("skipped"):
            # The repeat guard skipped it, or a stop landed while it was gated
            # and it was never sent: the stop or interrupt already in force
            # decides what happens next.
            return
        error = timing.extra.get("error")
        if error and (cmd.verb in draw.ALL_DRAW_VERBS or cmd.verb in READS_ITS_FRAME):
            # A drawing the client could not show (over a password field, too
            # many on screen, drawing paused), or an inspect the client failed:
            # the model gets the feedback line, nothing was acted on, the run
            # goes on. Interrupting here dropped the turn's `done` (public #938).
            return
        if error or timing.extra.get("verdict") == "deny":
            self._done_summary = None
            # A previous click may have succeeded. Its screen cannot verify the refused step.
            self._refused_turn = True
            self.interrupt("command rejected")
            if error == "stale_target":
                if not await s.ring.wait_for(lambda f: f.seq > frame.seq, 5):
                    self.killswitch.trigger("no fresh frame")
            elif (hint := recoverable(error, s.mode)) and self._recoveries < MAX_RECOVERIES:
                # The client refused the line and posted nothing: tell the
                # planner why and let it try another way on the next turn.
                self._recoveries += 1
                self.feedback.append(f"{cmd.raw} did not run ({error.split(':')[0]}): {hint}")
            else:
                self.killswitch.trigger(timing.extra.get("stop_reason") or "command failed or denied")
        elif cmd.verb == "note":
            await s.publish_tasks()
        elif cmd.verb in MUTATING:
            self._recoveries = 0
            if self.recording is not None and timing.extra.get("verdict") in ("allow", "confirm"):
                hit = None
                if cmd.verb in COORD_VERBS:
                    x, y = ("x1", "y1") if cmd.verb == "drag" else ("x", "y")
                    hit = self._hit(cmd.args[x], cmd.args[y])
                self.recording.acknowledge(cmd, hit)

    def refuses_long_type(self, cmd, timing, assessment) -> bool:
        """A Windows Drive `type` line over WINDOWS_DRIVE_TYPE_CHARS is refused
        before it gets a command id or reaches the gate. The rest of the turn
        is skipped (a Return after it must not submit half a text) and the
        model is told to split the line; refused too often in a row, the task
        stops, as for a client refusal."""
        s = self.executor.s
        why = type_too_long(cmd, s.mode, s.platform)
        if why is None:
            return False
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["type_too_long"] = True
        self.confirmed.append(f"type ({len(cmd.args['text'])} characters) (refused: too long for Windows Drive)")
        self.print(f"  REFUSED type of {len(cmd.args['text'])} characters: over {WINDOWS_DRIVE_TYPE_CHARS}")
        self._log("type_too_long", chars=len(cmd.args["text"]))
        self._finish_timing(timing)
        self._done_summary = None
        self._refused_turn = True
        self.interrupt("command rejected")
        if self._recoveries < MAX_RECOVERIES:
            self._recoveries += 1
            self.feedback.append(why)
        else:
            self.killswitch.trigger("command failed or denied")
        return True

    async def report(self, timing):
        cmd_id = timing.extra.get("cmd_id")
        if cmd_id is None:
            # Refused in the brain before it got a command id (a system
            # shortcut in Background mode, guide mode, a drawing past its
            # limit): the client never ran it, so there is nothing to time.
            # Outside dry-run such a line still gets an app-response watcher,
            # and report_updates used to crash the task here (public #1226).
            return
        c = timing.clocks()
        await self.executor.s.emit(
            "clock.report",
            cmd_id=cmd_id,
            obs=c["observation"],
            net=c["transport"],
            inf=c["inference"],
            line=c["line"],
            disp=c["dispatch"],
            app=c["app_response"],
            fb=c["feedback"],
        )

    async def report_updates(self):
        """Re-send clocks that gained app response or feedback since."""
        for t in self.timings:
            if t.app_response_t is not None and t.extra.get("reported") != (
                t.app_response_t,
                t.feedback_t,
            ):
                await self.report(t)
                t.extra["reported"] = (t.app_response_t, t.feedback_t)

    # Drive: the app this task's key lines go to. The session's target app
    # when it has one; else the app in front when the task's first turn
    # started, then the app each open line brought up (opened_app). None: the
    # next fresh report names it (a link or a folder opened, no report yet).
    _key_app: str | None = None
    _key_anchored = False
    _keys_refused = False  # the last key line was refused here (_note_focus_moved)

    def fresh_front(self):
        """The front app the client reported after the last line that moved
        focus ran, else None. A report's `ax_focus.after_cmd` names the last
        line the client had run when it read the screen: at or past that
        line, the report is fresh (it can arrive just before that line's
        result). A report without one counts only when it arrived after that
        line's result. With a target app the client names only the target,
        and None means another app is in front."""
        s = self.executor.s
        name = s.state.get("frontmost_app")
        if not isinstance(name, str):
            return None
        focus = s.state.get("ax_focus")
        after = focus.get("after_cmd") if isinstance(focus, dict) else None
        if after is not None:
            serial = _cmd_serial(after)
            if serial < getattr(s, "focus_moved_serial", 0) or serial > s.serial:
                return None
        elif getattr(s, "state_t", 0.0) <= getattr(s, "focus_moved_t", 0.0):
            return None
        return name

    def _key_app_opened(self, result):
        if self.executor.s.mode != "drive":
            return
        if result.opened_app:
            self._key_app = result.opened_app
        elif result.opened_kind == "app":
            # A cold launch: the client names the opened app only once it is
            # in the running list, which lags just after a launch. Expect the
            # name asked for (a case-blind match); the first fresh report
            # that names it gives its real name.
            self._key_app = _clean_text(result.command.args.get("text", ""))[:80] or None
        else:
            self._key_app = None  # a link or a folder: the next fresh report names the app

    async def keys_elsewhere(self, cmd) -> bool:
        """Drive: a press, type or key hold goes to the app in front. True
        (refuse the line, as a stale target) unless a fresh client report names
        the app this task types into. A late report is waited for, up to
        FOCUS_REPORT_LAG_S, as a stale element press waits for its frame.
        Only clients that report the front app (the Mac app): Windows and
        Linux send no front app, and their lines run as before. A release
        always runs."""
        s = self.executor.s
        self._keys_refused = False  # asked for every line sent: only this line's refusal counts
        keys = cmd.verb in ("type", "press") or (cmd.verb == "hold" and cmd.args.get("key") != "mouse")
        if (
            not keys
            or s.mode != "drive"
            or getattr(s, "platform", None) in ("windows", "linux")
            or "frontmost_app" not in s.state
        ):
            return False
        expected = s.target_app or self._key_app
        t0 = time.monotonic()
        deadline = t0 + FOCUS_REPORT_LAG_S
        while True:
            front = self.fresh_front()
            if front == OWN_APP and not s.target_app:
                front = None  # its command box is still closing
            if front is not None and (expected is None or front.casefold() == expected.casefold()):
                if not s.target_app:
                    self._key_app = front
                # App names and the verb only: never the line (typed text).
                self._log(
                    "keys_front",
                    verb=cmd.verb,
                    expected=expected,
                    front=front,
                    waited_s=round(time.monotonic() - t0, 3),
                )
                return False
            if time.monotonic() >= deadline or self._stopping():
                break
            await asyncio.sleep(0.05)
        name = s.state.get("frontmost_app")
        shown = _clean_text(name)[:80] if isinstance(name, str) else ""  # the client's text, for the planner only
        self._log("keys_front", verb=cmd.verb, expected=expected, front=front, reported=shown, refused=True)
        self._keys_refused = True
        expected = _clean_text(expected)[:80] if expected else ""
        if expected and shown and shown.casefold() != expected.casefold():
            self.feedback.append(
                f"{cmd.raw} did not run: {shown} is in front, not {expected}, so its keys would have gone to "
                f'{shown}. Write open "{expected}" to go back first, or open "{shown}" if that is the app you need.'
            )
        else:
            self.feedback.append(
                f"{cmd.raw} did not run: the app in front is not known yet. Look at the screen, and open the "
                "app you mean before typing."
            )
        return True

    async def _turn(self, turn):
        if not self._key_anchored:
            # The app the first turn plans for: the fresh report, else the
            # last one the client sent (what the planner's screen shows).
            # Never left to the first report after the task's own input, which
            # may already name an app that took focus meanwhile.
            self._key_anchored = True
            name = self.executor.s.state.get("frontmost_app")
            front = self.fresh_front() or (name if isinstance(name, str) else None)
            # Sent from the command box, a task starts with Freefall still in
            # front. It is never the app the task types into: the report after
            # the box has closed names that one.
            self._key_app = None if front == OWN_APP else front
        result = await super()._turn(turn)
        await self.report_updates()
        return result

    async def run(self, task):
        result = await super().run(task)
        await self.report_updates()
        return result

    async def raw(self, lines):
        frame = self.ring.newest()
        if not frame or not lines:
            raise ValueError("need a frame and at least one command")
        # The table read for this frame, as a planner turn waits for it
        # (BrainLoop._turn): the client sends it just after the frame.
        table = await self.elements.wait_for(frame.seq, frame.width, frame.height) if self.elements else None
        commands = [parse_line(line, width=frame.width, height=frame.height, elements=table) for line in lines]
        if any(not isinstance(c, Command) or "\n" in line or "\r" in line for c, line in zip(commands, lines)):
            raise ValueError("invalid command batch")
        self.task = "Direct commands"
        # The gate names what a pixel click lands on from this table (a
        # password field, a Pay button), as in a model turn.
        self.table, self._table_for = table, frame.seq
        # Keys an earlier act holds down turn these lines into chords, as in a turn.
        self._planned_held = set(self.gate.held)
        with self.acting():
            try:
                if len(commands) > 1 and not self.executor.s.local and all(c.verb in draw.DRAW_VERBS for c in commands):
                    await self._dispatch_draw_batch(commands, frame)
                else:
                    for i, cmd in enumerate(commands, 1):
                        if self.elements:
                            # The gate names what a pixel click lands on from this
                            # table (`_plan`, then the name and dialog floors). A
                            # direct command has no task words for the offline
                            # decider to score, so without it a click on Send ran
                            # as an ordinary click (public #1573). Each line reads
                            # the table for the newest frame: an earlier line of
                            # the batch may have opened a dialog.
                            newest = self.ring.newest() or frame
                            self.table = await self.elements.wait_for(newest.seq, frame.width, frame.height)
                            self._table_for = newest.seq
                        t = self.clock.now()
                        await self._dispatch(cmd, ActionTiming(1, i, cmd.raw, frame.t, t, t, t, t), frame)
                        last = self.timings[-1].extra
                        if self.interrupted.is_set() or last["verdict"] == "deny" and not last.get("soft"):
                            break
            finally:
                # MCP act, Live act and Insert end here, and the caller then goes
                # back to Listening: never leave the mouse button down.
                await self._let_go_bounded("direct commands ended")
        return self.confirmed

    async def _dispatch_draw_batch(self, commands: list[Command], frame) -> None:
        """Gate every draw command in `commands` and send all approved ones in
        one `computer.commands` payload, preserving 1-to-1 ordered receipts."""
        s = self.executor.s
        slots: list[str | None] = [None] * len(commands)
        approved: list[tuple[int, str, Command, ActionTiming, Any]] = []
        base_len = len(self.confirmed)
        for idx, cmd in enumerate(commands):
            t = self.clock.now()
            timing = ActionTiming(1, idx + 1, cmd.raw, frame.t, t, t, t, t)
            if self._stopping():
                self._not_run(cmd)
                slots[idx] = f"{cmd.as_written} (skipped: interrupted)"
                break
            self._turn_verbs.add(cmd.verb)
            if self.refuses(cmd):
                before = len(self.confirmed)
                self._refuse(cmd, timing, None)
                slots[idx] = self.confirmed.pop() if len(self.confirmed) > before else f"{cmd.as_written} (refused)"
                continue
            if self.refuses_draw(cmd, timing, None):
                slots[idx] = self.confirmed.pop()
                continue
            self._showed = True
            if cmd.verb in ("answer", "el_answer"):
                self.print(f"answer: {len(cmd.args['text'])} chars")
                self.said.append(cmd.args["text"])
            s.serial += 1
            cid = f"c_{s.serial:012d}"
            s.cmd_id = cid
            await s.emit("computer.safety.started", cmd_id=cid)
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            plan = self._plan(cmd)
            verdict = await self._finalize(cmd, await self.gate.assess(cmd, frame, context, **plan))
            timing.extra["verdict"] = verdict.action
            if verdict.risk is not None:
                timing.extra["risk"] = round(verdict.risk, 3)
                timing.extra["risk_ms"] = round(verdict.decision_ms or 0, 1)
                timing.extra["risk_backend"] = verdict.backend
            if verdict.action == "deny":
                self.draw_budget.release(cmd)
                timing.dispatched_t = self.clock.now()
                slots[idx] = f"{cmd.as_written} (denied: {verdict.reason})"
                self.print(f"  DENIED {cmd.raw}: {verdict.reason}")
                self._finish_timing(timing)
                self._not_run(cmd)
                break
            if self._stopping():
                self._not_run(cmd)
                slots[idx] = f"{cmd.as_written} (skipped: interrupted)"
                break
            approved.append((idx, cid, cmd, timing, verdict))
        if approved:
            results = await self.executor.execute_draw_batch([(cid, cmd) for _, cid, cmd, _, _ in approved], frame)
            for idx, cid, cmd, timing, verdict in approved:
                res = results[cid]
                if res.error == STOPPED_BEFORE_SEND:
                    self._not_run(cmd)
                    timing.extra["skipped"] = True
                    slots[idx] = f"{cmd.as_written} (skipped: interrupted)"
                    self._finish_timing(timing)
                    continue
                timing.dispatched_t = res.posted_t if res.posted_t is not None else self.clock.now()
                timing.extra["cmd_id"] = cid
                status = "ok" if res.error is None else f"error: {res.error}"
                if verdict.action == "confirm":
                    status += ", would ask user" if self.cfg.dry_run else ""
                slots[idx] = f"{cmd.as_written} ({status})"
                self._report(cmd, res.events, verdict, timing)
                if res.error:
                    timing.extra["error"] = res.error
                    self._not_run(cmd)
                    self.draw_budget.release(cmd)
                    self.feedback.append(f"{cmd.as_written} failed: {res.error}")
                self._finish_timing(timing)
                await self.report(timing)
        del self.confirmed[base_len:]
        for line in slots:
            if line is not None:
                self.confirmed.append(line)

    async def _release_after_stalled_move(self):
        """The move back stalled: send `release mouse` without waiting for
        its acknowledgement. The client runs lines in order, so the button
        goes up after the move, where it went down."""
        s = self.executor.s
        frame = self.ring.newest()
        if s.local or frame is None:
            return
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        item = dict(cmd_id=s.cmd_id, line="release mouse", seq=frame.seq, frame_seq=frame.seq, mode=s.mode)
        await s.emit("computer.commands", cmds=[item])
