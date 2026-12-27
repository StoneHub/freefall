"""Build the e2e suite's base image from a public macOS VM (tests/e2e_macos/README.md).

    python3 scripts/e2e/tart_image.py --app app/build/Freefall.app

Clones `--source` (a cirruslabs `macos-<version>-base` image: automatic login,
System Integrity Protection off, the Tart guest agent) into `--base`, boots it
without a window, copies the helpers, the test site, this checkout's committed
files and the built app into it, and runs helpers/image_setup.sh there. Then it
shuts the VM down: the runner clones it for every case.

Nothing of the host goes in: `git archive` takes committed files only, the VM
gets an ssh key made for it, and no API key is read or copied.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from e2e import cases as suite  # noqa: E402
from e2e import vocab  # noqa: E402
from e2e.tart import ROOT, RUN_FLAGS, SSH_KEY, TartVM, ssh_options  # noqa: E402

SOURCE = "ghcr.io/cirruslabs/macos-golden-gate-base:latest"
HELPERS = ROOT / "tests" / "e2e_macos"


def sh(argv: list[str], **kw) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True, **kw).stdout


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S"), text, flush=True)


def make_key(key: Path) -> str:
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        sh(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "freefall-e2e-vm", "-f", str(key)])
    return key.with_suffix(".pub").read_text().strip()


def seed_script() -> str:
    """The seed's steps, stopping at the first that fails. Each is a group, so
    its last command decides, as when the runner sends a step on its own."""
    out = ["#!/bin/bash"]
    for i, step in enumerate(suite.load_seed()["steps"], 1):
        out.append(
            f"{{\n{vocab.guest_step(step)}\n}} || {{ echo 'seed step {i} ({next(iter(step))}) failed' >&2; exit 1; }}"
        )
    return "\n".join(out) + "\n"


def boot(vm: TartVM, public_key: str) -> None:
    argv = [vm.tart, "run", vm.name, *RUN_FLAGS]
    vm.process = vm.spawn(argv)
    vm.ip = sh([vm.tart, "ip", vm.name, "--wait", "180"]).strip()
    # The guest agent, not a password: only the key made for this VM gets in.
    # The marker too: image_setup.sh changes nothing on a machine without it.
    line = f'mkdir -p ~/.ssh && chmod 700 ~/.ssh && grep -qF "{public_key}" ~/.ssh/authorized_keys 2>/dev/null'
    line += f' || echo "{public_key}" >> ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys'
    line += " && echo freefall-e2e-vm | sudo -n tee /etc/freefall-e2e-vm >/dev/null"
    for _ in range(60):
        if subprocess.run([vm.tart, "exec", vm.name, "/bin/bash", "-c", line], capture_output=True).returncode == 0:
            break
        time.sleep(2)
    else:
        raise RuntimeError("the guest agent did not answer")
    vm.wait_ready()


def copy_in(vm: TartVM, app: Path) -> None:
    dest = f"{vm.user}@{vm.ip}"
    rsh = " ".join(["ssh", *ssh_options(vm.key, vm.known_hosts)])
    vm.exec("mkdir -p ~/E2E ~/freefall ~/Applications")
    for src, to in (
        (HELPERS / "helpers", "E2E/helpers"),
        (HELPERS / "site", "E2E/site"),
        (app, "Applications/Freefall.app"),
    ):
        sh(["rsync", "-a", "--delete", "-e", rsh, f"{src}/", f"{dest}:{to}/"])
    tree = subprocess.run(["git", "-C", str(ROOT), "archive", "HEAD"], check=True, capture_output=True).stdout
    for command, data in (("tar -x -C ~/freefall", tree), ("cat > ~/E2E/seed.sh", seed_script().encode())):
        res = vm.feed(vm.ssh_argv(command), 300, data)
        if res.returncode != 0:
            raise RuntimeError(f"{command} failed in the VM: {res.stderr.strip()[:300]}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--source", default=SOURCE)
    p.add_argument("--base", default="freefall-e2e-base")
    p.add_argument("--app", type=Path, required=True, help="the built Freefall.app to install in the VM")
    p.add_argument("--vm-user", default="admin", help="the VM's own user (the public images' is admin)")
    p.add_argument("--ssh-key", type=Path, default=SSH_KEY)
    p.add_argument("--tart", default="tart")
    p.add_argument("--display", default="1440x900")
    p.add_argument("--cpu", type=int, default=6)
    p.add_argument("--update", action="store_true", help="an existing base: copy the files again, keep its data")
    args = p.parse_args(argv)
    vm = TartVM(
        name=args.base,
        user=args.vm_user,
        key=args.ssh_key,
        known_hosts=args.ssh_key.parent / "known_hosts",
        tart=args.tart,
    )
    # Only a base this script finished is ever changed: another VM of that name
    # would get its settings, permissions and data overwritten.
    exists = args.base in sh([args.tart, "list", "--quiet"]).split()
    if exists and not vm.made_as("base"):
        p.error(f"{args.base} is not a base image this script finished: pass another --base, or `tart delete` it")
    if exists != args.update:
        p.error(f"{args.base} exists: use --update" if exists else f"there is no {args.base} to --update")
    if not exists:
        say(f"cloning {args.source}")
        sh([args.tart, "clone", args.source, args.base])
        sh([args.tart, "set", args.base, "--display", args.display, "--cpu", str(args.cpu)])
    public_key = make_key(args.ssh_key)
    try:
        say("booting")
        boot(vm, public_key)
        say(f"copying files to {vm.ip}")
        copy_in(vm, args.app)
        for stage in ("system",) if args.update else ("system", "seed"):
            say(f"image_setup.sh {stage}")
            print(vm.exec(f"bash ~/E2E/helpers/image_setup.sh {stage}", timeout=1800).stdout)
        vm.exec("bash ~/E2E/helpers/image_setup.sh finish")
        vm.wait_stopped()
        vm.mark.write_text("base")
        say(f"{args.base} is ready")
    finally:
        vm.halt()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
