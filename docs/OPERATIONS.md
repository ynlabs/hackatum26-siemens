# Operating AEGIS with the Siemens simulator

[Project overview](../README.md) · [Evaluation](README.md#evaluation) · [Audit guide](TRACEABLE_LOGS_ZH.md)

## Start the proxy

Use Python 3.12 on macOS or Linux. Complete the [environment setup](../README.md#try-a-failure-offline)
and use the Siemens packages next to the repository. This profile runs the
Controller and Proxy on the same host. Start with the Controller and Agent
`local-deploy/.env` files already initialized. Stop the Agent and Proxy before
changing credentials. From the repository root:

```bash
test -f .env || cp .env.example .env
python scripts/setup_local_roles.py
```

The helper reuses the Controller key and generates missing Agent and operator
keys locally. It updates only the three local configuration files, preserves
other settings and writes with mode 0600. It refuses to overwrite an unrelated
credential. A second run keeps the same keys. Each replacement is atomic and
the helper attempts to roll back earlier replacements on a write failure.
Keep credentials outside Git. Remove stale environment overrides before startup.
Match `SIMULATION_TICK_HZ` to the Controller clock. Restart the Proxy following
a Controller reset, restart or clock change.

| Connection | Default | Access |
|---|---|---|
| Proxy → Controller | `http://127.0.0.1:6060` | `CONTROLLER_AUTH_TOKEN` |
| Agent → proxy | `http://127.0.0.1:8081` | Set `AGENT_BASE_URL` to the proxy and `AGENT_TOKEN` to `PROXY_AGENT_TOKEN` for proposals and forwarded reads. |
| Operator → proxy | `/aegis/decisions` and `/proxy/response` | `PROXY_OPERATOR_TOKEN` for decisions and diagnostics. |

All three credentials must be distinct and nonempty. The public probes are
`/proxy/live` and a minimal `/proxy/health`. Include the operator credential for
full health details. The Agent can propose actuator changes and read discovery,
sensor readings, sensor history, actuator state, simulation events and upstream
health. Experiment management and scores stay with the trusted suite runner.
The runner passes a limited environment to Hermes. It retains the Controller
credential in the parent for episode management.

**Retire a previously shared Controller key.** Replacing the Agent key alone
cannot invalidate an older copy of the Controller key. Save any finished
episode first. Stop Hermes, the Proxy (including its supervisor), the Siemens
dashboard and Controller using their original launchers. With both ports idle,
run `python scripts/setup_local_roles.py --rotate-controller`. This updates the
Controller and Proxy files together. Update any separately managed trusted
clients. Restart the Siemens services with `--controller-host 127.0.0.1`, then
the Proxy. Verify both checks below before starting Hermes.

**Network boundary.** The Controller and Proxy use 127.0.0.1 on separate ports.
The helper pins the Siemens dashboard to a loopback address in its local
configuration (default `127.0.0.1:8000`). This separate read-only display
can show plant data to local processes without Proxy authentication.
The Proxy rejects wildcard binds and remote upstream origins. Loopback still
allows local connections. Mode 0600 cannot isolate two programs running as
the same OS user. For an untrusted Agent, use a separate account or VM with
no access to the other two role files. Expose only the Proxy through an
authenticated encrypted tunnel, keeping the Controller private. Do not expose
the development servers on a public interface.

### Launch options

Choose one command. Both can issue simulated writes. Use one worker per
Controller and disable the Flask reloader. The proxy schedules sampling
after it binds its port. Importing the module or calling `create_app()`
alone does not start sampling.

| Command | Behavior |
|---|---|
| `python proxy_app.py` | Run the proxy in the foreground and restart manually. |
| `python -B scripts/supervise_proxy.py` | Run a parent watchdog and one proxy child. Ctrl+C stops both. |

In a second terminal, run `python scripts/check_health.py` and
`python scripts/check_isolation.py` before starting the Agent. The second check
requires `lsof`, verifies actual listener addresses and uses only GET requests.
Direct Agent and operator access to protected Controller data must return 401.
The Agent read through the Proxy and the operator diagnostics must return 200.
Missing required listeners, unexpected responses and unavailable tools fail
the check. The optional Siemens dashboard is checked on its configured port.
If no listener is detected there the check reports SKIP. A wildcard or
unexpected address on that port fails the check.
The watchdog monitors sampling, automatic response when enabled, and time
held by the writer. Set `--timeout` above the expected polling and review
cycle including I/O. The default is 30 seconds. A failed sample still counts
as progress. HTTP 503 alone does not trigger a restart. The parent waits for
the old child to exit and allows three restarts per rolling minute with
1, 2 and 4 second delays during a burst.

### Recovery and operator checks

1. Keep `PROXY_RECOVERY_DB` (default `logs/proxy/recovery.sqlite3`) on a stable
   local volume, one path per Controller. A local file lock prevents concurrent
   owners of that path. The proxy binds its port before starting the workers.
2. Before POST, the proxy commits a target and request ID to SQLite, releases
   no command on a failed commit, and rechecks the run and decision deadlines
   after the commit. It also checkpoints the outcome and per-route cooldowns.
   Credentials, prior approvals and sensor evidence stay out of this database.
3. On startup, inspect `/proxy/health` for `awaiting_reconciliation` and
   `recovered_pending`. Current feedback in the same episode can confirm a target
   or its effect. A different confirmed episode drops old targets. An unresolved
   device stays blocked even if the request may have died before reaching the
   network. Inspect `/proxy/response`, the audit and the simulator before acting.
4. An audit or storage write failure stops new dispatches and reports 503 until
   restart. Check free space, permissions and paths, restore a trustworthy
   checkpoint if necessary, then restart and verify fresh readings.
   Preserve the database, lock file and raw audit for investigation. An invalid
   checkpoint or a different Controller identity fails startup. A missing
   database beside an initialized lock file also fails startup. Losing both
   files or choosing a fresh path looks like a first launch and loses history.

This is single-host recovery. The watchdog cannot cover its own failure, host
loss, or a Controller that stops responding. A/B/C histories and in-memory
diagnostics start fresh. The proxy cannot reconstruct writes from before
checkpointing was enabled or guarantee exactly-once execution. Tests that
construct `ProxyRuntime` directly use memory unless given a `RecoveryStore`.

## Live Decision Monitor

Open the [monitor](http://127.0.0.1:8081/aegis/ui) and enter the operator token.
The browser keeps it in tab memory until reload.
The page polls `/aegis/decisions` about once per second. Clicking a row pins
its details. **Pause updates** only pauses the display.

The monitor shows up to 60 requests per source from the current process
and episode, including requests with an unknown episode. Select **Agent
proposals** or **Automatic response**. Follow the request ID through the
review, replacement actions and **Execution feedback**. Acceptance confirms
receipt. Check device feedback for the actual effect. For earlier processes
or incomplete events, consult the [audit log](TRACEABLE_LOGS_ZH.md).

## Feedback and availability

- `/proxy/live` only checks whether the HTTP process responds. `/proxy/health`
  checks freshness, worker exits and prolonged use of the sole writer.
  If a single operation holds the slot for `PROXY_WRITER_ALERT_SECONDS` (default 5),
  readiness degrades with `writer_overdue`. This is a reporting threshold. It
  never cancels a request, releases the slot or triggers a replay. Brief contention
  can still reject new proposals while readiness is 200.
  A stopped worker gives 503 even if cached data is recent. Stale or failed observations
  stop writes immediately. A continuous outage raises `observation_alert` after
  `PROXY_OBSERVATION_ALERT_SECONDS` (default 5 seconds).
- `/proxy/response` lists outstanding writes in `deliveries`. Unknown outcomes
  and unavailable feedback need attention immediately. A healthy matching target
  with a delayed effect escalates at `PROXY_DELIVERY_TIMEOUT_SECONDS` (default 10).
  Override individual alert delays with `PROXY_DELIVERY_TIMEOUT_BY_TYPE={"alarm":3}`.
  This setting changes alerts only. Invalid device types or delays fail startup.
  Repeated proposals do not reset this timer. A verified effect removes the
  entry. A new confirmed episode clears the old targets. Pending targets
  survive a restart using the same local database.
- The monitor shows current alerts above the historical result. An audit row
  records what was known at request time. A partial response like 0.98 may
  remain pending under the generic 0.99 full-on criterion.
- `PROXY_FORWARDED_READS_PER_MINUTE` (default 120) limits all forwarded reads
  together over a rolling 60-second window. Excess reads get HTTP 429. Internal
  sampling, proposals and automatic actions do not consume this local allowance.
  Upstream capacity is still shared. The defaults are lab parameters.
- For a write, only the bundled Controller's exact 429 response identifying a
  pre-handler rate limit starts a cooldown. `write_cooldowns` shows the remaining
  wait by route. The quota applies across episodes, even if a run changes.
  No action is queued. Other unexpected replies remain unresolved.
- The state mutex is released for Controller HTTP and proxy audit calls.
  A single writer reserves the decision path. Separate sampler and automatic
  response threads allow collection during Agent or automatic POSTs. A sample
  overlapping a POST cannot confirm its outcome. While reviewing before dispatch,
  the writer reserves the evidence generation, so slow audits can still delay collection. The file sink
  serializes its own writes.

## Automatic response

With `PROXY_AUTO_RESPONSE=1` the proxy can propose evacuation, gas or HVAC
shutdown, local power isolation, sprinklers and simulator exhaust. It can
withdraw its own warnings after sustained clean observations and room-wide
review. Restarting clears that permission. Gas activation, locking doors and
restoring power remain blocked.

Run `python scripts/check_response.py` to inspect `incident`, `asset_plan`,
predictions, control and feedback per rack. Insufficient isolation raises an
alert after 10 seconds by default. Evacuation takes priority. B and C verify
whether requested sprinklers can stay on without another start command.
Switching history uses actual attempts and excludes rejected proposals.

For Agent-only experiments, set `PROXY_AUTO_RESPONSE=0` and restart.
Use the integrated proxy alone. The older B-only writer bypasses this review path.

## How the components work together

| Stage | Responsibility |
|---|---|
| [Observation](../a_continuous_observation/observation_service.py) | Check the episode before and after each sample. Clean 200 sensor and 80 device slots across 10 racks. Repeated ticks retain the original receipt time. Incomplete actuator reads block dispatch. |
| [Assessment](../b_risk/README.md) | `_publish()` shares a cleaned frame with B and C. B converts upstream ages from ticks internally. C receives a separate copy in seconds. `PROXY_MAX_AGE_SECONDS` bounds local freshness. |
| [Decision](../c_safety_decision/reviewer.py) | C applies [device rules](../c_safety_decision/kernel.py) and cannot override B's veto. The proxy uses its own reviewer and shares no cache with the legacy adapter. |
| [Dispatch](../proxy_app.py) | `_deliver()` records intent. `_dispatch()` checks the current episode, C's decision and the deadline before the only device POST. `_delivery_result()` attempts a fresh readback. |
| [Automatic actions](../b_risk/incident.py) | The responder coalesces wakeups, recalculates after each attempt and uses the same `_logged_command()` path as Agent proposals. |

An original command can remain `blocked` even when a reviewed replacement
succeeds. Inspect `replacement_results`. A timeout produces `delivery_unknown`
and prevents automatic retries. Matching target feedback and actual effect
are tracked separately.

## Limits and assumptions

- A new episode clears histories. Samples crossing an episode boundary are
  discarded. External resets within the same episode can go undetected.
  The proxy blocks administrative writes such as reset or manual ticks.
- Fresh observations cannot establish the age of an Agent proposal. When the
  source tick is unavailable, B records `UNKNOWN_PROPOSAL_SOURCE_TICK`.
- Local review and remote execution cannot be atomic. The [HTTP load test](DYNAMIC_TEST_GUIDE_ZH.md#http-并发压测)
  separates busy responses, duplicate commands and actual Controller writes.

### Contention before review

Only one proposal may hold the writer slot. Up to 32 unreviewed Agent requests
may wait in arrival order for up to `PROXY_ADMISSION_WAIT_SECONDS` (default
0.1, range 0–0.2). Set 0 and restart the Proxy to restore immediate BUSY
responses. This budget covers admission, not the subsequent review or HTTP
round trip. Monitoring shows the current count as `waiting_proposals` in
`/proxy/response`. A timeout, shutdown, lost observation, change of episode or
conflicting target change cancels the waiter. The client must reassess the
scene before proposing again. The Proxy never stores an approval in the queue.

Background sampling and automatic response take priority over waiting Agent
requests. A scheduled sample gives a writer up to 25 ms to complete a fresh
readback. Longer POSTs still allow sampling. A capture crossing the end of a
POST is discarded and the sampler can fetch another frame immediately. An
unknown delivery stays pending until reconciled. The same B/C checks, audit,
checkpoint and final evidence deadlines apply to every newly admitted write.

## Run checks

For [local drills and benchmarks](README.md), use the repository root with the
Python environment active. A single offline run with the official physics engine
uses the following command.

```bash
python -B scripts/score_integrated_fire.py \
  --vendor-code ../HackaTUM11-Datacenter-VM-Package/datacenter/code \
  --scenario early_fire --seed 42 --ticks 600
```

This does not connect to a running Controller or start the Agent. Add `--baseline`
for the same scenario without an Agent or automatic response. Controller
guardrails are off by default, matching challenge mode.

Results record the mode and configuration. Each simulation step runs the full
action batch, without HTTP or model inference delays. These results are not live
scores or a full Agent comparison with and without the proxy.

For live integration use the [dynamic test guide](DYNAMIC_TEST_GUIDE_ZH.md).
Use `scripts/summarize_request_latency.py` on saved audit logs to measure
proxy processing time by source.

For isolated HTTP load tests, install the Siemens simulator dependencies and
place the Datacenter package at the path above. Run from the repository root.

```bash
mkdir -p logs/http-load
python -B scripts/benchmark_http.py --quick > logs/http-load/smoke.json
python -B scripts/benchmark_http.py > logs/http-load/repeat.json
python -B scripts/compare_http.py docs/results/HTTP_LOAD.json logs/http-load/repeat.json
```

Each trial launches its own loopback Controller and Proxy with disposable
credentials and local storage. No live Agent or running service is required.
Use `--profile quota` or `--profile paced` to test the default limits. The
other profiles raise the limits in the test processes only. Check each run's
`checks`, `health` and `outcomes` before quoting throughput. A nonzero exit
signals a failed check or an interrupted run. Keep failed runs separate.
Run `python -B scripts/compare_http.py` without arguments for the two recorded
matrices. It checks matching workloads, driver hashes, limits and host metadata.

## Check expired observations

With the simulator and proxy running, use `python scripts/check_stale_observation.py`.
It samples once in a separate proxy instance, waits for local expiry and
attempts a command through a read-only transport. Expect `OBSERVATION_EXPIRED`,
zero Controller write attempts and `PASS`. The running proxy stays active.
This checks local expiry only. Duplicate and upstream stale samples have
separate test coverage.

## Integration sources

- A comes from PR #7, `observation_cleaning_service`, and is connected to the main entry point.
- B comes from [Assessment commit 0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3).
  Automatic evacuation and local fire response are integrated.
- C includes independent HVAC fire checks, threshold constants, and joint tests
  from [jiaqi_Cpart commit 3937493](https://github.com/ynlabs/hackatum26-siemens/commit/3937493199c6d8d5d1c4c1871eeb10ecfde2b1ac).
  It keeps the integrated prediction and sprinkler-stop protections. See the
  [C/B alignment notes](archive/integration/C_B_PROXY_ALIGNMENT.md).
- The entry point follows the Flask forwarding structure in Siemens'
  `participant_architecture_examples/proxy_example.py`. It preserves sensor quality
  and original receive times, while A cleans invalid values. It does not use the
  example's default-allow behavior or unrestricted POST forwarding.

See the [integration archive](archive/README.md#competition-integration) for the team handoffs.
