# Checks of the block after a cut-off apply

From the review of #208 at 811b137. Not meant to be merged as they are; take what is useful into `tests/`.

- `lab.py`: real Ansible against a local host. Ansible is stopped by ferry's limit, SIGKILL, SIGTERM, SIGINT, by killing one worker and by killing the executor. For each it prints the exit code, whether the module still works, and the blocks. Run: `PYTHONPATH=src python checks/block/lab.py` with `ansible-playbook` on PATH.
- `lab_orphan.py`: ferry itself is killed, no executor: who keeps the job limit?
- `test_r208*.py`: the kill matrix, releases, late results and the operator's CLI, against the fixtures in `tests/`. Run: `PYTHONPATH=src:tests python -m pytest -p conftest --confcutdir=tests checks/block/test_r208_kill.py`. Some assert the behaviour that the review asks for, so they fail at 811b137.
