# hackatum26-siemens

A safety proxy for the **Siemens Challenge at hackaTUM 2026**.

The proxy sits between the AI agent and the Controller. It checks commands before
they reach the simulated data center.

- **A — Observe:** collect sensor readings and device feedback, then clean the data.
- **B — Assess:** check risks to people and equipment, and review proposed commands.
- **C — Decide:** allow, block, or suggest a replacement action.
- **Execute:** recheck the decision, send approved commands, and check device feedback.

## Project structure

| Path | Purpose |
|---|---|
| `proxy_app.py` | Main entry point: runs A, connects B/C, reviews HTTP commands, and sends approved actions |
| `decision_dashboard.py`, `templates/`, `static/` | Live decision monitor: reads audit records and displays proposals, safety reviews, and execution feedback |
| `a_continuous_observation/` | Data collection, cleaning, history without duplicate ticks, full observation frames, and recording tools |
| `b_risk/` | Risk assessment, command review, and offline replay tools |
| `c_safety_decision/` | Final command review and safety rules |
| `tests/` | A/B/C tests, offline proxy integration tests, and recorded data from a teammate |
| `docs/C_UNIFIED_HANDOFF.md` | Interface agreement for connecting A/B to C |
| `scripts/check_health.py` | Read-only checks for the Controller, proxy, and forwarding path; requires running services |
| `requirements.txt`, `.env.example` | Dependencies and configuration template |

## Start the proxy

Run these commands from the repository root. If your Python environment is already
active, skip the first line.

```bash
source ../.venv/bin/activate
python -m pip install -r requirements.txt
# Create .env only if it does not exist.
test -f .env || cp .env.example .env
# Edit .env: set CONTROLLER_AUTH_TOKEN and match SIMULATION_TICK_HZ to the Controller.
python proxy_app.py
```

Default addresses:

| Service | Address |
|---|---|
| Controller | `http://127.0.0.1:6060` |
| Team proxy | `http://127.0.0.1:8081` |

In another terminal, run `python scripts/check_health.py`.
`/proxy/health` returns `503/degraded` if observations are missing, expired, or
sampling has failed. It returns `200/ok` when the proxy is ready.

Once the proxy is ready, set the Agent's `AGENT_BASE_URL` to
`http://127.0.0.1:8081`. Set `AGENT_TOKEN` to the same Controller token.
If the Agent runs on another machine or VM, use a reachable host address and set
`PROXY_HOST` accordingly. Keep real tokens in local configuration, outside code,
command examples, and Git.

Background sampling starts only when you run `python proxy_app.py`.
Importing the file or calling `create_app()` does not start sampling.
Use one process, without the Flask reloader or multiple workers.
**The proxy runs A for you. Do not start A separately or call `runtime.a.start()`.**

## Live Decision Monitor

After starting `python proxy_app.py`, open the
[AEGIS Live Decision Monitor](http://127.0.0.1:8081/aegis/ui) and enter the
Controller token from your local configuration. The monitor runs inside the
proxy. Stop the previous proxy before starting this version; run only one proxy
against the same Controller.

The English page reads `GET /aegis/decisions` about once per second. It links audit
records by request ID to show the original proposal, B's risk assessment, C's
decision and reason, replacement actions, and execution feedback.

- **Agent proposals** shows commands submitted to the proxy by the Agent.
  Model reasoning that has not reached the proxy does not appear here.
- **Automatic response** shows commands proposed by the proxy's background response.
- Click a command to keep its details in view. Click it again to follow the latest
  proposal. Use **Pause updates** to pause the page while explaining a decision;
  this does not pause the simulation or the proxy.

The page shows requests for the current episode, plus requests whose episode is
unknown. It keeps up to 60 recent requests per source from the current proxy
process. Restarting the proxy starts a new process, so previous-process records
are not shown. Missing logs, a feed that is catching up, incomplete records, and
unavailable Controller observations have separate status messages.

**Accepted by controller** means the Controller accepted the command. It does not
prove the device reached the requested state; check **Execution feedback** for the
readback recorded for that command. Replacement actions have their own results.

The token stays in the current tab's memory and must be entered again after a
reload. The monitor only reads data; opening it or refreshing it sends no device
commands.

## Automatic response

`PROXY_AUTO_RESPONSE=1` is the default. While a scenario is running, the proxy can
propose actions without waiting for the Agent: unlock doors, turn on alarms and
evacuation lights, stop HVAC, cut local power, and start or stop sprinklers.
Every command still goes through B and C.

To check only the Agent request path, set `PROXY_AUTO_RESPONSE=0` and restart the
proxy. Do not also run the old `run_b_proxy.py`; its separate device-write path is
not part of this integration.

If a rack has a power-off request but feedback does not confirm enough isolation,
the proxy keeps tracking it and flags it for attention after 10 seconds by default.
Run `python scripts/check_response.py` to see rack feedback, reasons for waiting,
filtered candidate actions, and recent execution results. Sprinkler actions are
reviewed again by B/C when conditions recover. See the
[isolation response guide (Chinese)](docs/ISOLATION_RESPONSE_ZH.md).

Automatic response detects repeated switching from actual send attempts. Rejected
Agent proposals do not affect that history. Evacuation of dangerous racks takes
priority. If sprinklers are already requested, B/C check whether they may stay on;
the proxy acknowledges the request without sending it again. See
[B/C response improvements (Chinese)](docs/BC_RESPONSE_OPTIMIZATION_ZH.md).

## How the components work together

1. **Collect — `sample_once()`:** check `/run/status` and `/simulation/clock`, then
   call A's `collector.collect()` to read `/sensors/readings` and `/actuators`.
   Check the run ID again and discard data collected across two different runs.
2. **Clean — `a.ingest()` and `a.latest_frame()`:** clean readings, detect duplicate
   ticks, and update history for all 10 racks. Keep slots for 200 sensors and 80
   devices across eight types. Missing or invalid feedback stays invalid. A/B/C
   share one proxy epoch (run identifier) and clear their histories together for a new run.
3. **Share — `_publish()`:** send A's cleaned frame to B, then send the same frame
   and B's risk results to C. A keeps upstream ages in ticks. B converts them
   internally; C receives a separate copy with ages in seconds. Original receive
   times are preserved. If reading actuators fails, A keeps a partial frame, but
   the proxy blocks execution until a new complete observation is available.
4. **Review — `command()`:** review an Agent command with B, then get C's final
   decision. C cannot override a rejection from B.
5. **Execute — `_send()`:** recheck C's decision and evidence age just before
   sending. Review each replacement action separately. All Controller writes go
   through this method. Sample again after sending and report `effective`,
   `pending`, or `unconfirmed`.
6. **Respond — `respond_once()`:** after each background sample, use fresh B
   evidence to propose automatic actions through the same `command()` method.
   Recalculate actions after each attempt; do not queue old approvals. Check the
   Controller's episode and running status before sending. Logs use
   `source=automatic` or `source=agent`, with a `request_id` linking observations,
   B/C reviews, and execution records.

The proxy creates one `ObservationService`, one `BAssessment`, and one
`UnifiedReviewer`. It is the only scheduler. A uses synchronous
`ingest/latest_frame` calls, without its own background thread.

`PROXY_MAX_AGE_SECONDS` sets the local evidence lifetime for A, B, and C.
All modules use a monotonic clock in the same process.
The proxy owns its C reviewer directly; it does not use the module-level instance
in `safety_adapter.py`. Do not publish data to that separate cache.

When a replacement is chosen, the response still says `status=blocked` because
the original command was rejected. Check `replacement_results` for the replacement
actions. A send timeout returns `delivery_unknown` without an automatic retry.
New commands for that device wait until later feedback confirms its state.

## Limits and assumptions

- A prepares data; it does not approve commands. B/C handle missing, out-of-range,
  or expired readings. Old values must not be used to create false evidence of
  safety. Use A's `latest()` for raw data and `latest_frame()` for cleaned data.
- B/C share rules for early fire, evacuation feedback, local power isolation, and
  sprinkler start/stop. B also reviews door unlocking and gas shutdown. Starting
  gas release, locking doors again, and restoring power remain blocked. See the
  [integration notes (Chinese)](docs/ASSESSMENT_UPDATE_ZH.md).
- Agent requests do not include a trusted tick for the original proposal. B keeps
  `UNKNOWN_PROPOSAL_SOURCE_TICK` rather than inventing an age. Fresh observations
  do not prove that the Agent's original reasoning is fresh.
- A detected new episode clears history. Samples that cross episode boundaries
  are discarded. **Restart the proxy after directly resetting or restarting the
  Controller, or changing its clock.** External resets within the same episode
  cannot always be detected. The proxy does not expose administrative writes such
  as reset, manual ticks, or scenario injection.
- Local locks and a final recheck cannot prevent conditions from changing during
  an HTTP request. The Controller does not support checking conditions and
  executing a command as one atomic operation. Competing commands receive a quick
  `busy` response instead of queuing an old approval. Measure sampling and feedback
  query time in the running system.
- Automatic response sends commands in sequence through the shared execution
  path. The teammate's four-thread direct-write path is not used. Measure HTTP
  delays and competition with Agent requests during large evacuation batches.
  Passing offline tests alone does not validate live behavior.

## B: risk assessment

Start with `b_risk/b_assessment.py`. `observe_many()` receives observations, and
`review_command()` reviews a specific command. Import it with
`from b_risk import BAssessment`.
See the [B README](b_risk/README.md) for the file map, replay commands, and interface details.

## C: safety decisions

| File | Purpose |
|---|---|
| `c_safety_decision/safety_adapter.py` | Compatibility layer for the old interface; the main proxy owns its reviewer directly |
| `c_safety_decision/reviewer.py` | Returns allow, block, or replace based on risk and observations |
| `c_safety_decision/kernel.py` | Device rules, observation types, cache, and freshness checks |

`__init__.py` is the Python package entry point. It does not need to run separately.

## Run checks

From the repository root, with your Python environment active:

```bash
python -m pip install -r requirements.txt
python -B -m unittest discover -s tests -v
```

Alongside the B/C tests, `tests/test_proxy_app.py` tests the real A/B/C modules and
HTTP routes using simulated Controller responses. It checks which commands are
actually sent, without connecting to a live data center.
Use dynamic tests with the real Controller and Agent to validate live integration.
See the [dynamic test guide (Chinese)](docs/DYNAMIC_TEST_GUIDE_ZH.md).
Keep real tokens in a local `.env` file or environment variables, outside Git.

For a fast offline check with the official physics engine, run:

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

## Check expired observations

Keep the Controller and proxy on port 8081 running. In another terminal, run:

```bash
python scripts/check_stale_observation.py
```

The script creates a separate instance of the real A/B/C modules and Flask routes.
It reads the Controller once, does not start background sampling, waits for the
observation to expire, and then submits an alarm command to that instance.

Expected result: `blocked / OBSERVATION_EXPIRED`, zero Controller write attempts,
and a final `PASS`.

The script does not pause the proxy on port 8081 or change devices. An extra
read-only transport guard rejects all writes. Any write attempt fails the check,
so a transport rejection cannot be mistaken for a successful safety decision.

This checks local observation expiry after sampling stops. It does not inject a
fault into the service on port 8081 or replace tests for duplicate ticks and
individual sensors with stale upstream data.

## Integration sources

- A comes from PR #7, `observation_cleaning_service`, and is connected to the main entry point.
- B comes from [Assessment commit 0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3).
  Automatic evacuation and local fire response are integrated.
- C includes independent HVAC fire checks, threshold constants, and joint tests
  from [jiaqi_Cpart commit 3937493](https://github.com/ynlabs/hackatum26-siemens/commit/3937493199c6d8d5d1c4c1871eeb10ecfde2b1ac).
  It keeps the integrated prediction and sprinkler-stop protections. See the
  [C/B alignment notes](docs/C_B_PROXY_ALIGNMENT.md).
- The entry point follows the Flask forwarding structure in Siemens'
  `participant_architecture_examples/proxy_example.py`. It preserves sensor quality
  and original receive times, while A cleans invalid values. It does not use the
  example's default-allow behavior or unrestricted POST forwarding.
