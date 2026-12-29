"""Real ansible-playbook behind the real executor in its own process; the block's own code around it."""
import json, os, signal, subprocess, sys, tempfile, threading, time
from pathlib import Path
from types import SimpleNamespace
from ferry.executor import ExecutorRunner
from ferry.inventory_blocks import InventoryBlocks
from ferry.runner import RunRequest
from ferry.state import SQLiteState
base = Path(tempfile.mkdtemp(prefix="ferry-check."))
repo = base / "repo"; repo.mkdir()
(repo / "inv").write_text("h1 ansible_connection=local ansible_python_interpreter=%s\n" % sys.executable)
(repo / "site.yml").write_text('''- hosts: all
  gather_facts: false
  tasks:
    - command: %s -c "import os,time; os.setsid(); time.sleep(6); open('%s/'+str(os.getppid() and 'module'),'a').write('ended\\n')"
''' % (sys.executable, base))
def children(pid):
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split(); return [int(x) for x in out]
def ex_start(sock):
    p = subprocess.Popen([sys.executable, "-c", f"from ferry.executor import Executor; Executor({str(sock)!r}, [{str(repo)!r}], reap_all=False).serve_forever()"],
                         stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    for _ in range(100):
        if sock.exists(): break
        time.sleep(.05)
    return p
def case(name, act, timeout=None):
    (base / "module").unlink(missing_ok=True)
    sock = base / f"{name}.sock"; ex = ex_start(sock)
    st = SQLiteState(base / f"{name}.db")
    svc = SimpleNamespace(state=st, clock=time.time, settings=SimpleNamespace(job_timeout_minutes=1), audit=None)
    m = InventoryBlocks(svc)
    r = ExecutorRunner(str(sock), repo, "X"); r.timeout = timeout; r.echo = lambda l: ""
    def later():
        time.sleep(2.5); act(ex)
    if act: threading.Thread(target=later, daemon=True).start()
    res = None
    try:
        with m.execution("homelab", "a" * 40, None, ["h1"]) as e:
            res = r.run(RunRequest("site.yml", "inv", None, check=False, diff=True)); e["result"] = res
    except Exception as x: res = f"{type(x).__name__}: {x}"
    ended = (base / "module").exists()
    b = [x["reason"] for x in st.blocks()]
    print(f"{name}: rc={getattr(res, 'rc', res)} timed_out={getattr(res, 'timed_out', '-')} module still works={not ended} blocks={b}", flush=True)
    time.sleep(5); print(f"   5 s later the module had ended: {(base / 'module').exists()}")
    if ex.poll() is None: ex.terminate(); ex.wait()
def main_kill(sig): return lambda ex: os.kill(children(ex.pid)[0], sig)
def worker_kill(ex): os.kill(children(children(ex.pid)[0])[0], signal.SIGKILL)
case("limit", None, timeout=2.5)
case("ansible-sigkill", main_kill(signal.SIGKILL))
case("ansible-sigterm", main_kill(signal.SIGTERM))
case("ansible-sigint", main_kill(signal.SIGINT))
case("worker-sigkill", worker_kill)
case("executor-sigkill", lambda ex: ex.kill())
