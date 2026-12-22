# B Replay Data

`rack5-recorded.jsonl` is an unchanged copy of
`examples/rack5-recorded.jsonl` from the Assessment branch, commit
`f3c2468b3529e714244c1977ea2b6336aa4f4ed7`. It contains 20 frames.

The teammate labeled it as a live Controller recording (`source=recorded`).
It is not an official Siemens test dataset. The recording was not independently
repeated during integration. Confirm the recording's tick frequency with the
teammate and set it with `--tick-hz` when replaying.

Each line contains the run ID, rack, relative time, sensor readings and quality,
and device feedback.

Replay proposals come from command-line arguments. They are test inputs, not
evidence of the original Agent's proposals or execution results.

See the [B README](../../b_risk/README.md) for replay commands.

## Agent proposal fixture

[agent_proposals.json](agent_proposals.json) contains 112 proposals from a
nine-scenario run with seed 43 and 120 ticks per scenario. Each row gives the
elapsed second, actuator name and proposed value. The
[extractor](../../scripts/replay_proposals.py) retains only these replay inputs.
A fixed proposal trace cannot model how the live agent would adapt to new
feedback. See the [experiment guide](../../docs/README.md).
