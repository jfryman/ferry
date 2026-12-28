# Model of the S3 state design

A small search over crashes, pauses, clock steps and lost answers, for the design of ferry's lock and state in S3.
It is a sketch for the review, not part of ferry, and this branch is not meant to be merged.

- `model.py`: the first design. `model2.py`: the design with takeover, late results and blocks; `MENDS` lists the rules that hold it together.
- `python run_model2.py design` (without the rules), `all` (with all of them), `each` (each rule left out once, shows the shortest failure), `walk 1 20000` (random long runs).
- `out2-all.txt`: the result of `all`. Most searches stop at 1.5 million states, so "nothing broken" there means "not found", not "proved".
- `table.md`: what ferry does outwardly and which state write belongs to it, at commit f8b2e3f, before #199.

Left out: lease renewals, clock differences, parallel writes of one copy, operator runs, how long a plan is valid.
