"""The macOS VM backend: Tart (Apple Virtualization), pinned in README.md.

Each case starts from a fresh APFS clone of the base image (instant, and
nothing a case does survives it), boots it headless, and talks to the test
user over ssh with a key of its own (no host ssh config, keys or agent):

  tart clone <base> <vm>; tart set <vm> --mac <the runner's own address>
  tart run <vm> --no-graphics --no-audio --no-clipboard; tart ip <vm> --wait 120
  ssh <user>@<ip> -- <start steps, the agent, the pass check>
  tart stop <vm>; tart delete <vm>

It stops and deletes only a VM it cloned itself: a file in that VM's own
folder says so (MARK), and a name some other VM has is an error, as is one
another runner uses at the moment.

Nothing is shared with the host: no folder, no sound and no clipboard (Tart
shares the clipboard by default, and cases copy and paste).

The agent runs inside the VM, on the VM's own screen, never the host's. A
case with one request runs Freefall's CLI there (`helpers/run_agent.sh`
hands it to the agent service in the test user's GUI session). A case with
followups sends every request the way a user does, typed into the app's
input, each at its own time while the earlier ones may still run: the CLI
cannot take a second request, and only a request sent while a task runs
shows whether the build queues it or refuses it as busy. `via_app` sends every
request that way: then each clone gets a brain and the app started in it
(helpers/start_app.sh), and the model's key reaches that brain through ssh's
stdin, never through a file, an argument or the image.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import vocab

try:
    import fcntl
except ImportError:  # not a Mac: only the tests load this module there
    fcntl = None

TART_VERSION = "2.43.0"
TART_SHA256 = "5816bc7d7c292bea1255a0f6a394d3765b07fe776ed899cf8e8de4459a2c1411"  # tart.tar.gz of that release
ROOT = Path(__file__).resolve().parents[2]
SSH_KEY = ROOT / ".scratch" / "e2e" / "vm" / "id_ed25519"
KNOWN_HOSTS = ROOT / ".scratch" / "e2e" / "vm" / "known_hosts"
HELPERS = '"$HOME/E2E/helpers"'
APP_RUNS = "$HOME/E2E/app-runs"  # where the app's brain writes its session logs (README)
# A file in a VM's folder: "clone" where the runner made it, "base" where
# tart_image.py did. Tart neither copies it to a clone nor keeps it when the VM
# is deleted, so it speaks for that very VM, not for its name.
MARK = "freefall-e2e"
WAIT_TIMED_OUT = 124  # helpers/wait_app.sh: not every run ended in time
SETTLE_S = 45
# Two readings in a row with the processors mostly idle, or SETTLE_S seconds.
SETTLED = (
    f"n=0; end=$((SECONDS+{SETTLE_S})); while [ $n -lt 2 ] && [ $SECONDS -lt $end ]; do "
    "idle=$(top -l 2 -n 0 -s 1 | awk '/CPU usage/ {v=$7} END {print int(v)}'); "
    'if [ "${idle:-0}" -ge 65 ]; then n=$((n+1)); else n=0; fi; done'
)
RUN_FLAGS = ("--no-graphics", "--no-audio", "--no-clipboard")  # nothing shared with the host
# The app's name for a provider spec's vendor (BrainLaunch.providers).
APP_PROVIDERS = {
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "ollama": "Local",
    "fake": "Demo",
}


@dataclass
class Completed:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def passed_or_unreadable(node: dict, res: Completed, reads: list | None = None) -> bool:
    """A check leaf's result: exit 0 passes. A page word (real_words.READS_PAGE)
    that exits real_words.UNREADABLE could not read the page: that raises a
    "harness: ..." error, so the case is a harness problem, not a fail. A page
    word that fails says what it read (its `read:` line), kept in `reads`."""
    from . import real_words

    name, _ = vocab.split(node, "check")
    page = name in getattr(real_words, "READS_PAGE", ())
    if res.returncode == getattr(real_words, "UNREADABLE", None) and page:
        why = (res.stderr or "").strip().splitlines()
        last = why[-1][:400] if why else ""
        raise RuntimeError(last if last.startswith("harness:") else f"harness: {name} could not read the page")
    if res.returncode != 0 and page and reads is not None:
        seen = [ln[:700] for ln in (res.stderr or "").splitlines() if ln.startswith("read: ")]
        reads.append({"check": node, "read": seen[-1] if seen else "read: nothing (no read line)"})
    return res.returncode == 0


# The automatic login's desktop is up: the ssh user's Dock and Finder run.
DESKTOP_UP = 'pgrep -u "$(id -u)" -x Dock >/dev/null && pgrep -u "$(id -u)" -x Finder >/dev/null'

# The seed's Calendar events sit at day offsets from the day it ran ("Team
# standup" tomorrow), so a base or image from another day starts those cases
# with the events on the wrong days: "move tomorrow's standup" finds none,
# while the oracle, which finds an event by its title, still passes. The day:
# the local base's save (~/E2E/base/saved_at, UTC), else the seed script's
# own record (~/E2E/seed_day, --print-seed). Then today, on the machine.
SEED_DAY = (
    'b="$HOME/E2E/base/saved_at"; '
    'if [ -f "$b" ]; then date -r "$(date -j -u -f %Y-%m-%dT%H:%M:%SZ "$(cat "$b")" +%s)" +%F; '
    'elif [ -f "$HOME/E2E/seed_day" ]; then cat "$HOME/E2E/seed_day"; fi; date +%F'
)


def uses_seed_dates(case: dict) -> bool:
    """A case that reads or changes the seeded Calendar events: its app is
    Calendar, or a step or check of it is an event word."""
    if case.get("app") == "Calendar":
        return True
    text = json.dumps([case.get(k) for k in ("start", "check", "oracle", "task_checks")])
    return '"event_' in text


def seed_day_problem(out: str) -> str | None:
    """SEED_DAY's output (the seed day, then today): a harness error when the
    base was seeded on another day or the day is unknown, None when it is today."""
    days = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if len(days) < 2:
        return (
            "harness: the base has no seed day (~/E2E/base/saved_at or ~/E2E/seed_day), so its Calendar "
            "events may be on the wrong days: seed it again (README, Building the base image)"
        )
    seeded, today = days[-2], days[-1]
    if seeded != today:
        return (
            f"harness: the base was seeded on {seeded} and today is {today}: its Calendar events are on "
            "the wrong days; seed and save the base again (README, Building the base image)"
        )
    return None


# Exit codes of a check command that never answered: run_process's timeout and
# missing program, and ssh's own failure.
CHECK_ERROR_CODES = (124, 127, 255)
# AppleScript errors where the check never got an answer from the app: not
# running (-600), connection gone (-609), AppleEvent timed out (-1712), not
# allowed to send it (-1743), could not launch (-10810).
APPLE_EVENT_ERRORS = (-600, -609, -1712, -1743, -10810)


def check_error(res: Completed) -> str | None:
    """Why a check command could not answer, None when it answered (passed or
    failed): it timed out, could not run, or its AppleScript could not reach
    the app (APPLE_EVENT_ERRORS). Such a leaf reads as failed, so a
    deliberate wrong run would look caught when the check only broke:
    runner.run_oracle_local counts it as not caught. An error that means the
    thing is not there (-1728 can't get, -1719 bad index) is an answer."""
    err = (res.stderr or "").strip()
    last = err.splitlines()[-1][:300] if err else ""
    if res.returncode in CHECK_ERROR_CODES:
        return last or f"exit {res.returncode}"
    if res.returncode != 0 and "execution error" in err:
        code = re.search(r"\((-?\d+)\)\s*$", last)
        if code and int(code.group(1)) in APPLE_EVENT_ERRORS:
            return last
    return None


def run_process(argv: list[str], timeout: float) -> Completed:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return Completed(127, "", f"{argv[0]} not found")
    except subprocess.TimeoutExpired:
        return Completed(124, "", f"{argv[0]} timed out after {timeout:g} s")
    return Completed(p.returncode, p.stdout, p.stderr)


def run_with_input(argv: list[str], timeout: float, data: bytes) -> Completed:
    """run_process with `data` on stdin: how a key reaches the VM (never in argv)."""
    try:
        p = subprocess.run(argv, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return Completed(124, "", f"{argv[0]} timed out after {timeout:g} s")
    return Completed(p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace"))


def fixed_mac(name: str) -> str:
    """One hardware address per VM name. A clone with a new address takes a new
    lease from macOS's DHCP server, which keeps each for a day and has about 250:
    a run of the suite would use them up, and then no VM gets an address."""
    d = hashlib.sha256(name.encode()).digest()
    return ":".join(f"{b:02x}" for b in ((d[0] & 0xFC) | 0x02, *d[1:6]))  # locally administered, unicast


def ssh_options(key: Path, known_hosts: Path) -> list[str]:
    return [
        "-F",
        "/dev/null",  # not the host's ssh config
        "-i",
        str(key),
        "-o",
        "IdentitiesOnly=yes",  # only this key, never the host's others
        "-o",
        "IdentityAgent=none",  # and never the host's ssh agent
        "-o",
        "ForwardAgent=no",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=15",  # a VM that went away (the host slept) ends the call
    ]


def ask_focus_of(text: str) -> dict:
    """One typed request's focus step (helpers/focus_ask.py's JSON, written by
    agent_service.sh): "already" when the ask field had keyboard focus after
    the hotkey, "moved" when the step had to focus it, "not focused" when it
    could not, "no field" or "no app" when there was nothing to focus. The
    gate report counts these per build (26 Dec: v0.3.1 opened on a button).
    A second line, read after the task was typed (focus_ask.py --expect),
    adds "landed": whether the field held the request before Return."""
    lines = []
    for line in text.strip().splitlines():
        try:
            lines.append(json.loads(line))
        except ValueError:
            continue
    lines = [x for x in lines if isinstance(x, dict) and x]
    d = lines[0] if lines else {}
    typed = next((x for x in reversed(lines[1:]) if "landed" in x), {})
    if not d:
        return {"focus": "unknown"}
    extra = {"landed": typed["landed"]} if typed else {}
    if not d.get("freefall"):
        focus = "no app"
    elif not d.get("field"):
        focus = "no field"
    elif d.get("focused_before"):
        focus = "already"
    else:
        focus = "moved" if d.get("focused_after") else "not focused"
    return {"focus": focus, **{k: d[k] for k in ("focused_before", "focused_after", "set_err") if k in d}, **extra}


def split_files(text: str) -> dict[str, str]:
    """`=== name` sections (fetch_command) back into {name: content}."""
    out: dict[str, str] = {}
    name = None
    for line in text.splitlines(keepends=True):
        if line.startswith("=== "):
            name = line[4:].strip()
            out[name] = ""
        elif name is not None:
            out[name] += line
    return out


@dataclass
class TartVM:
    base: str = "freefall-e2e-base"
    name: str = "freefall-e2e-case"
    user: str = "admin"  # the public images' own user
    key: Path = SSH_KEY
    known_hosts: Path = KNOWN_HOSTS
    tart: str = "tart"
    home: Path = field(default_factory=lambda: Path(os.environ.get("TART_HOME") or Path.home() / ".tart"))
    run: Callable[[list[str], float], Completed] = run_process
    feed: Callable[[list[str], float, bytes], Completed] = run_with_input
    spawn: Callable[[list[str]], object] = field(default=lambda argv: subprocess.Popen(argv, stdin=subprocess.DEVNULL))
    ip: str | None = None
    commands: list[list[str]] = field(default_factory=list)
    timed_out: bool = False  # the last run_agent: the app did not finish every request in time
    via_app: bool = False  # every request typed into the app, not only a case's followups
    page_reads: list = field(default_factory=list)  # what failed page words read (passed_or_unreadable)
    provider: str = "fake:scripted"  # via_app: the planner the VM's brain runs with
    # via_app: the brain's environment (the model's key, the decider). Goes
    # through ssh's stdin; never logged, never in `commands`, never a file.
    env: dict[str, str] = field(default_factory=dict, repr=False)
    trace: bool = False  # --trace-gate: the brain runs through helpers/brain_trace.py
    # Ports of the host's loopback the VM can reach on its own loopback: a
    # model server on this Mac (Ollama, LM Studio, oMLX), over ssh -R.
    forwards: tuple[int, ...] = ()
    dated_seed: list[dict] = field(default_factory=list)  # the seed's event_create steps
    process: object = None  # `tart run`
    tunnel: object = None  # `ssh -N -R`
    lock: object = None  # the open file that holds this VM name (_lock)
    ask_focus: list = field(default_factory=list)  # the last run_agent: the focus step per typed request
    check_errors: list = field(default_factory=list)  # check leaves that could not answer (check_error)

    def _do(self, argv: list[str], timeout: float = 120.0, check: bool = True) -> Completed:
        self.commands.append(argv)
        res = self.run(argv, timeout)
        if check and res.returncode != 0:
            raise RuntimeError(f"{' '.join(argv[:3])} failed ({res.returncode}): {res.stderr.strip()[:300]}")
        return res

    def reset(self) -> None:
        """A fresh clone of the base image, booted, with ssh answering (and,
        via_app, the brain and the app up)."""
        self._lock()
        self.stop()
        if self.name in self._names():
            raise RuntimeError(f"harness: a VM named {self.name} exists and this suite did not make it: use --vm-name")
        self._do([self.tart, "clone", self.base, self.name])
        self.mark.write_text("clone")
        self._do([self.tart, "set", self.name, "--mac", fixed_mac(self.name)])
        argv = [self.tart, "run", self.name, *RUN_FLAGS]
        self.commands.append(argv)
        self.process = self.spawn(argv)
        self.ip = self._do([self.tart, "ip", self.name, "--wait", "120"], timeout=150).stdout.strip()
        if not self.ip:
            raise RuntimeError("tart ip returned no address")
        self.wait_ready()
        self.refresh_dates()
        if self.via_app:
            self.start_app()

    def wait_ready(self) -> None:
        """ssh answers, the test user's desktop is up and the login has settled.
        ssh starts before the automatic login, an app opened then has no window
        server, and for some seconds after the Dock starts the screen still
        shows the boot logo while everything else launches."""
        for _ in range(60):
            if self.exec(DESKTOP_UP, timeout=10, check=False).returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError(
                "harness: ssh to the VM did not answer, or its desktop did not come up (no Dock and Finder)"
            )
        self.exec(SETTLED, timeout=SETTLE_S + 20, check=False)

    def refresh_dates(self) -> None:
        """The seed's events are on days counted from the day it ran ("tomorrow
        at 18:00"): in a base image made on another day, put them back."""
        if not self.dated_seed:
            return
        if seed_day_problem(self.exec(SEED_DAY, timeout=30, check=False).stdout) is None:
            return
        for step in self.dated_seed:
            title = vocab.split(step, "step")[1]["title"]
            self.exec(vocab.guest_step({"event_delete": {"title": title}}))
            self.exec(vocab.guest_step(step))
        self.exec('date +%F > "$HOME/E2E/seed_day"')

    def start_app(self) -> None:
        if self.forwards:
            argv = ["ssh", *ssh_options(self.key, self.known_hosts), "-N", "-o", "ExitOnForwardFailure=yes"]
            for port in self.forwards:
                argv += ["-R", f"127.0.0.1:{port}:127.0.0.1:{port}"]
            argv.append(f"{self.user}@{self.ip}")
            self.commands.append(argv)
            self.tunnel = self.spawn(argv)
        vendor, _, model = self.provider.partition(":")
        words = [APP_PROVIDERS[vendor], model] + (["trace"] if self.trace else [])
        argv = self.ssh_argv(f"{HELPERS}/start_app.sh " + " ".join(shlex.quote(w) for w in words))
        self.commands.append(argv)
        env = {**self.env, "FREEFALL_PROVIDER": self.provider}
        res = self.feed(argv, 150, "".join(f"{k}={v}\n" for k, v in env.items()).encode())
        if res.returncode != 0:
            raise RuntimeError(f"harness: the app did not start ({res.returncode}): {res.stderr.strip()[:300]}")

    @property
    def mark(self) -> Path:
        return self.home / "vms" / self.name / MARK

    def made_as(self, kind: str) -> bool:
        """The VM of this name is this suite's own "clone" (also one a killed
        run left behind) or its finished "base"."""
        return self.mark.is_file() and self.mark.read_text() == kind

    def _names(self) -> list[str]:
        return self._do([self.tart, "list", "--quiet"]).stdout.split()

    def _lock(self) -> None:
        """One runner per VM name, until this process ends: a clone that is
        there when it starts was left behind, not in use."""
        if self.lock is None and fcntl is not None:
            self.home.mkdir(parents=True, exist_ok=True)
            lock = open(self.home / f"{MARK}-{self.name}.lock", "w")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock.close()
                raise RuntimeError(f"harness: another run uses the VM name {self.name}: use --vm-name") from None
            self.lock = lock

    def stop(self) -> None:
        """Ends and deletes the clone; a VM the suite did not make is left
        alone, and so is one of another run."""
        if (self.lock is not None or fcntl is None) and self.made_as("clone"):
            self.halt()
            # Read again: that took a while, and the name may be another VM's now.
            if self.made_as("clone"):
                self._do([self.tart, "delete", self.name], check=False)

    def screenshot(self) -> bytes | None:
        """The VM's screen as a PNG, or None when it cannot be read. Never the host's."""
        if self.ip is None:
            return None
        grab = "screencapture -x /tmp/e2e.png && base64 -i /tmp/e2e.png"
        try:
            res = self.exec(grab, timeout=30, check=False)
            return base64.b64decode(res.stdout) if res.returncode == 0 and res.stdout.strip() else None
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            return None

    def halt(self) -> None:
        """End the VM and its processes; the VM's files stay."""
        if self.tunnel is not None:
            self._end(self.tunnel)
        self._do([self.tart, "stop", self.name], check=False)
        if self.process is not None:
            self._end(self.process)
        self.process = self.tunnel = None
        self.ip = None

    def wait_stopped(self, timeout: float = 120.0) -> None:
        wait = getattr(self.process, "wait", None)
        if wait is not None:
            wait(timeout=timeout)

    @staticmethod
    def _end(process) -> None:
        """Terminate and reap a child, so no `tart run` or tunnel is left."""
        if not hasattr(process, "terminate"):
            return
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=20)

    def ssh_argv(self, command: str) -> list[str]:
        if not self.ip:
            raise RuntimeError("the VM is not running")
        return [
            "ssh",
            *ssh_options(self.key, self.known_hosts),
            f"{self.user}@{self.ip}",
            "--",
            "/bin/bash -c " + shlex.quote(command),
        ]

    def exec(self, command: str, timeout: float = 120.0, check: bool = True) -> Completed:
        return self._do(self.ssh_argv(command), timeout=timeout, check=check)

    # ------------------------------------------------------------- a case
    def write_case(self, case: dict) -> None:
        """The case where the traced brain reads it (its expected_asks)."""
        if self.trace:
            self.exec(f'printf %s {shlex.quote(json.dumps(case))} > "$HOME/E2E/current-case.json"')

    def setup(self, case: dict) -> None:
        self.write_case(case)
        if uses_seed_dates(case):
            problem = seed_day_problem(self.exec(SEED_DAY, timeout=30, check=False).stdout)
            if problem:
                raise RuntimeError(problem)
        for step in case["start"]["steps"]:
            cmd = vocab.guest_step(step)
            if cmd:
                self.exec(cmd)
        problem = vocab.start_problem(case, self.check_leaf)
        if problem:
            raise RuntimeError(problem)

    @staticmethod
    def requests(case: dict) -> list[tuple[float, str]]:
        return [(0.0, case["goal"])] + [(float(f["after_s"]), f["text"]) for f in case.get("followups", [])]

    def agent_command(self, case: dict, provider: str, live: bool) -> str:
        """One guest command that sends every request at its own time, all in
        flight together, and waits for them: a followup is never held back
        until the task before it ends."""
        runs = f"$HOME/E2E/runs/{case['id']}"
        mode = "app" if case.get("followups") or self.via_app else ("live" if live else "dry-run")
        parts = []
        for i, (after, text) in enumerate(self.requests(case)):
            words = [str(i), str(case["timeout_s"]), provider, mode, f"{after:g}", text]
            parts.append(f'{HELPERS}/run_agent.sh "{runs}" ' + " ".join(shlex.quote(w) for w in words) + " &")
        n = len(parts)
        tail = "wait"
        if mode == "app":
            # The app runs them in its own session: wait for every run to end there.
            tail += f'; {HELPERS}/wait_app.sh "{APP_RUNS}" {n} {int(case["timeout_s"])}'
        return " ".join(parts) + " " + tail

    @staticmethod
    def fetch_command(case: dict) -> str:
        runs = f"$HOME/E2E/runs/{case['id']}"
        return (
            f'for f in "{runs}"/*.jsonl "{runs}"/*.wall "{runs}"/*.focus "{APP_RUNS}"/*.jsonl; do [ -e "$f" ] || continue; '
            'printf \'=== %s\\n\' "$(basename "$f")"; cat "$f"; printf \'\\n\'; done; true'
        )

    def run_agent(self, case: dict, provider: str, live: bool) -> list[tuple[float | None, str]]:
        """Run the case's requests; returns its run logs as (send time, JSONL)
        in request order, for record.join."""
        n = len(self.requests(case))
        res = self.exec(self.agent_command(case, provider, live), timeout=case["timeout_s"] * n + 120, check=False)
        # wait_app.sh's own code for "the app never finished every request".
        self.timed_out = res.returncode == WAIT_TIMED_OUT
        files = split_files(self.exec(self.fetch_command(case)).stdout)
        self.ask_focus = [ask_focus_of(files[k]) for k in sorted(k for k in files if k.endswith(".focus"))]
        logs = sorted(k for k in files if k.endswith(".jsonl"))
        walls = []
        for k in sorted(k for k in files if k.endswith(".wall")):
            try:
                walls.append(float(files[k].strip()))
            except ValueError:
                walls.append(None)
        if len(logs) == len(walls):
            return [(walls[i], files[k]) for i, k in enumerate(logs)]
        return [(None, files[k]) for k in logs]

    def check_leaf(self, node: dict) -> bool:
        """One VM word of a pass check: its guest command exits 0."""
        command = vocab.guest_check(node)
        if command is None:
            raise ValueError(f"{node} reads the agent's record, not the VM")
        res = self.exec(command, timeout=60, check=False)
        why = check_error(res)
        if why:
            self.check_errors.append({"check": node, "error": why})
        return passed_or_unreadable(node, res, self.page_reads)
