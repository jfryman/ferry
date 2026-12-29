"""No executor: ferry is killed with SIGKILL, who keeps the job limit of the ansible-playbook it leaves?"""
import os, signal, subprocess, sys, tempfile, time
from pathlib import Path
b = Path(tempfile.mkdtemp(prefix="ferry-check."))
(b / "inv").write_text("h1 ansible_connection=local ansible_python_interpreter=%s\n" % sys.executable)
(b / "site.yml").write_text(f"- hosts: all\n  gather_facts: false\n  tasks:\n    - command: sleep 9\n    - command: touch {b}/second-task\n    - command: touch {b}/third-task\n")
code = f"from ferry.runner import AnsibleRunner, RunRequest\nr=AnsibleRunner({str(b)!r},'X',timeout=4)\nr.run(RunRequest('site.yml','inv',None,check=False,diff=True))"
p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL)
time.sleep(3); p.kill(); p.wait(); t = time.time()
alive = lambda: subprocess.run(["pgrep", "-f", "ansible-playbook.*site.yml"], capture_output=True).returncode == 0
time.sleep(4); print("limit of 4 s passed 3 s ago, ansible-playbook still runs:", alive())
time.sleep(8); print("in the end: second task ran:", (b / "second-task").exists(), "third:", (b / "third-task").exists(), "still runs:", alive())
