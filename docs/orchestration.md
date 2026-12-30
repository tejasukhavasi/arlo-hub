# arlomon — autonomous operation & self-healing

Design for running the arlo hub with a self-healing control loop and, ultimately,
no human in the routine path. Status: **Phase 1 (observe-only) shipped**; later
phases below are the plan, not yet built.

## Goal

Keep the hub (the `arlomon` app, the `arlo-cam-api` base-station emulator, and the
cameras) healthy on its own: detect failures, recover the ones software *can*
recover, prevent the ones it can, and escalate the rest to a human with a clear
report — while a durable fix gets authored, validated on real hardware, and
deployed back, all without a person driving each step.

## Core principle: Claude is the escalation tier, not the hot loop

A system that calls an LLM on every health check is slow, costly, and
non-deterministic. Routine healing must be boring, deterministic code. Claude
comes in only when the deterministic layer is stuck, or when a durable fix needs
judgment to author. So: **deterministic rails always-on; Claude on anomaly.**

## Two planes, not two machines

The useful split is **production plane vs build plane**, and both *can* physically
be the Pi:

- **Production plane** — the live services on the Pi. Never edited in place.
- **Build plane** — where fixes are authored, tested, and validated. Primary home
  is **Claude Code on the Pi** (it can reach the cameras, the app, and the LAN, and
  validate against real hardware — which an off-box Claude never can), working in a
  **separate git worktree/clone**, deploying to production only via `git pull`.

**Off-box Claude (this cloud session) is the break-glass plane**, not an excluded
tier: it reviews merges to `main`, and is the fixer-of-last-resort for when the Pi
itself is the casualty (overloaded, wedged, thermally throttled, offline) and can't
be trusted to repair itself. GitHub is the shared bus between the two.

## Tiers

- **Tier 0 — deterministic watchdog (no LLM, always on).** systemd supervision +
  `pi/healer.py`. Owns the common, well-understood failures: a service dies →
  systemd restarts it (with a restart rate-limit as a circuit breaker); a health
  probe fails repeatedly → escalate. This is ~90% of "self-healing".
- **Tier 1 — Pi-side Claude (triage + bounded recovery).** Invoked by Tier 0 *only
  on escalation* (repeated or unrecognized failure). Reads journald/logs, forms a
  hypothesis, takes **allowlisted** recovery actions, writes a structured incident
  report, pushes it to GitHub.
- **Tier 2 — durable fixes.** Reproduce in a test, write the code fix, push to a
  branch. **Primary: the Pi-side Claude** (closes the loop end to end, validates on
  real hardware). **Break-glass: off-box Claude.** Either way the fix lands on a
  branch, passes the validation gate, then merges.

## Control loop

`Observe → Decide → Act → Verify → Record`, run continuously by the healer:

- **Observe** — `GET /api/healthz` (added in Phase 1). Side-effect-free by design:
  it only reads already-recorded state (freshness, battery, disk, temp, service
  reachability). It must **never** trigger a snapshot or stream — an active probe is
  exactly what churns cameras toward the RTSP wedge.
- **Decide/Act** — the action ladder below, each rung gated.
- **Verify** — re-probe after any action; an action that doesn't restore health
  escalates rather than repeats.
- **Record** — append-only incident log (`data/incidents.jsonl`) + ntfy. Every
  autonomous action is visible to the human.

### Health signals (`/api/healthz`)

Per service (arlomon up; `arlo-cam-api` TCP-reachable on :5000), per camera
(last-seen age, online, battery, signal, keepalive reachability, snapshot age),
plus disk free, Pi CPU temp, live-subscriber count, and ntfy-configured. Rolls up
to `ok` + a `checks` map the healer edge-detects on.

## Self-healing action ladder (and the hard boundary)

1. **Pipeline-level** — restart one camera's GStreamer/ffmpeg (gentle SIGINT
   teardown already shipped). Fully autonomous.
2. **Service-level** — `systemctl restart arlomon` / `arlo-cam-api`. Fully
   autonomous.
3. **Host-level** — network/IP-drift recovery, disk cleanup, last-resort reboot.
   Autonomous with guards.
4. **Camera RTSP wedge — software cannot fix this.** Recovery needs a power cycle,
   and Arlo Pro 3 are **battery** cameras, so that means a human pulling the battery.
   The loop's realistic job here is **detect + prevent + escalate-to-human**, not
   auto-recover. The gentle-streaming tuning is where the leverage is: feed wedge
   incidents back into those parameters. (Exception: a camera on continuous
   *plugged* power could be power-cycled by a smart plug — the only path to true
   auto-recovery of a wedge, and only for plugged cameras.)

Being explicit: full autonomy is achievable for the **service** layer, partial for
**plugged** cameras, and impossible for **battery** cameras without a human.

## GitHub as the control plane

- This chat and the Pi both push to `github.com/tejasukhavasi/arlo-hub`.
- The Pi is a git checkout; deploy = `git pull --ff-only` + restart
  (`deploy/update.sh`).
- Incident reports in → commits (fixes) out. Status returns via a committed
  `ops/status.json` + ntfy (planned), because the cloud workspace can't reach the Pi
  directly — GitHub is the only shared channel.

## Safety rails (non-negotiable before any autonomy)

- **Allowlisted actions.** The agent may restart services/pipelines, pull from git,
  run pytest, send ntfy. It may **not** force-push, delete recordings, rewrite
  config, or touch AP/base-station/system/network config.
- **Circuit breaker.** Max N restarts/hour, then stop acting and page — a restart
  loop can itself churn cameras into wedging. (systemd `StartLimitBurst` provides
  the first layer; the healer will add a cross-service breaker.)
- **Validation gate + last-known-good.** Tag the running commit. On pulling a fix:
  pytest → a real-hardware smoke test (service up + gentle live/snapshot + log scan)
  → keep only if green, else `git reset` to the tagged good commit and alert.
- **Human gate on merges.** Fixes land on a branch; a person (or a rule) approves the
  merge to `main`. Keeps a human on the one step that changes durable behavior.
- **Kill switch.** `AUTOPILOT_OFF` file in the repo root, checked at the top of every
  loop; disables all autonomous *actions* (observing/notifying continue).
- **Observability.** Append-only incident log + ntfy on every transition and action.

## Phased rollout

1. **Observe-only — SHIPPED.** `/api/healthz`, `pi/healer.py` (logs + ntfy +
   incidents, no actions), systemd supervision + restart rate-limit, `healer.service`.
   Build trust in detection — especially the wedge/stale detector (false positives
   here are expensive).
2. **Assisted recovery.** Tier-0 deterministic actions (restart on health-fail) with
   notification; Pi-Claude triages but only *proposes*.
3. **Closed loop with gates.** Pi-Claude takes allowlisted actions autonomously;
   validation gate + rollback live; fixes authored from incident reports; human
   reviews merges.
4. **Self-improving.** Incident patterns auto-feed prevention (streaming tuning,
   keepalive); the human role drops to spot-checks.

## Component map

- `arlomon/service.py::Monitor.health_snapshot` — the health model (side-effect-free).
- `arlomon/api.py` — `/api/healthz` route (open, so the local healer can poll even
  when the UI is token-locked).
- `pi/healer.py` — the observe-only watchdog (stdlib-only, so it survives arlomon
  dependency breakage); edge-triggered conditions, ntfy, `data/incidents.jsonl`.
- `deploy/arlomon.service` — supervision + restart circuit breaker.
- `deploy/healer.service` — runs the healer; installed/enabled by
  `deploy/install-services.sh`.
- `CLAUDE.md` — the on-Pi operator playbook (standing brief + action allowlist;
  triage-and-propose by default).
- *(planned)* `ops/validate.py` (smoke suite), `ops/status.json` (status contract).
