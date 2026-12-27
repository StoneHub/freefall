"""One scripted Drive task in a throwaway Tart VM, recorded inside it.

    python demo.py <base image> <out dir> [a checkout whose brain to run instead]

Run it with the .venv of a checkout that has a working Tart backend (#3416) and
FREEFALL_REPO naming that checkout. The base image comes from scripts/e2e/tart_image.py."""
import base64, os, shlex, subprocess, sys, time
from pathlib import Path
W = Path(os.environ["FREEFALL_REPO"])
sys.path.insert(0, str(W / "scripts"))
from e2e.tart import TartVM, ssh_options
S = Path(__file__).resolve().parent
base, out = sys.argv[1], Path(sys.argv[2]); out.mkdir(parents=True, exist_ok=True)
overlay = Path(sys.argv[3]) if len(sys.argv) > 3 else None
port = int(os.environ.get("PORT", "19765"))
vm = TartVM(base=base, name=os.environ.get("VM", "freefall-e2e-demo"), trace=True, provider="ollama:scripted", forwards=(port,),
            env={"FREEFALL_DECIDER": "local", "FREEFALL_OLLAMA_BASE_URL": f"http://127.0.0.1:{port}/v1", "FREEFALL_CONFIRMATIONS": "false"})
def put(src, dst):
    r = subprocess.run(["scp", *ssh_options(vm.key, vm.known_hosts), str(src), f"{vm.user}@{vm.ip}:{dst}"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
srv = subprocess.Popen([sys.executable, str(S / "model.py"), str(port)], stdout=open(out / "server.log", "w"))
try:
    vm.reset()
    if overlay:
        for f in ("src/freefall/brain/loop.py", "src/freefall/server/dispatch.py", "src/freefall/server/session.py"):
            put(overlay / f, f"freefall/{f}")
    vm.via_app = True; vm.start_app()
    put(S / "page.html", "E2E/page.html")
    vm.exec('open -a Safari "$HOME/E2E/page.html"'); time.sleep(4)
    case = {"id": "stale-click", "goal": "Write a note on the prices page", "timeout_s": 40, "start": {"steps": []}}
    vm.write_case(case)
    rec = subprocess.Popen(vm.ssh_argv("rm -f /tmp/d.mov; screencapture -v -V 24 /tmp/d.mov"), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(out / "rec.err", "w"))
    time.sleep(2.5)
    for i, (_, log) in enumerate(vm.run_agent(case, "ollama:scripted", True)):
        (out / f"run-{i}.jsonl").write_text(log)
    (out / "end.png").write_bytes(vm.screenshot() or b"")
    rec.wait(60)
    b = vm.exec("base64 -i /tmp/d.mov", timeout=120).stdout
    (out / "demo.mov").write_bytes(base64.b64decode(b))
finally:
    srv.terminate(); vm.stop()
