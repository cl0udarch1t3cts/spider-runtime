# Spider Platform Operations Runbook

This runbook covers routine operation of the complete production platform on `spider-01`:

- MongoDB
- Spider Executor API
- Spider Executor worker
- isolated deterministic runner
- Spider Doctor dispatcher
- stock-Hermes/Codex broker
- restricted Doctor egress proxy
- disposable Doctor task containers

Initial machine installation and credential setup remain in [`VM_SETUP.md`](VM_SETUP.md).

## Assumptions

```text
Host: spider-01
User: spider
Project root: /home/spider/projects
Executor: /home/spider/projects/spider-runtime/spider-executor
Doctor: /home/spider/projects/spider-runtime/spider-doctor
Scrapers: /home/spider/projects/spider-scripts
Operations: /home/spider/projects/spider-runtime/docs
```

Run Docker commands as `spider`, without `sudo`.

## Safety rules

1. Start Executor before Doctor. Doctor depends on MongoDB and the external `spider-executor_control` network.
2. Stop Doctor before maintenance that could disrupt MongoDB, Git publication, networking, or Executor handoff.
3. Never delete MongoDB volumes to fix a startup problem.
4. Never run `db.doctor_tasks.deleteMany({})`.
5. Never manually alter a task until its exact durable state has been inspected.
6. Never re-register a failed entry merely to manufacture a retry. Corrected registration details may be posted under the same `entry_id` only while its create task is queued.
7. Never reset, clean, or force-update a checkout containing unfamiliar changes.
8. Keep OAuth only in `spider-doctor/data/broker-hermes`.
9. Keep management ports on host loopback:
   - Executor API: `127.0.0.1:8000`
   - MongoDB: `127.0.0.1:27017`
10. `mongo-init` and `runtime-init` are one-shot services. `Exited (0)` is healthy for them.

---

# 1. Quick status of the complete platform

Use plain `docker ps` to see containers from every Compose project, regardless of the current directory:

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
```

Include stopped and one-shot containers:

```bash
docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
```

Executor status:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose ps -a
curl --fail-with-body http://127.0.0.1:8000/health/ready
```

Expected Executor state:

- `mongo`: `Up ... (healthy)`
- `mongo-init`: `Exited (0)`
- `runtime-init`: `Exited (0)`
- `runner`: `Up ... (healthy)`
- `api`: `Up`
- `worker`: `Up`
- readiness response: `{"status":"ok"}`

Doctor status:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose ps -a
```

Expected Doctor state:

- `egress-proxy`: `Up`
- `broker`: `Up ... (healthy)`
- `doctor`: `Up`

Check localhost listeners:

```bash
ss -ltn | grep -E '127\.0\.0\.1:(8000|27017)'
```

---

# 2. Start the full platform

## Normal full start

Start Executor first:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose up -d --wait --wait-timeout 180
curl --fail-with-body http://127.0.0.1:8000/health/ready
```

Then start Doctor through its reviewed launcher and preflight:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
./scripts/start.sh
```

Final verification:

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
```

## Start after a VM reboot

The long-running services use `restart: unless-stopped`, but verify them explicitly after every reboot:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose up -d --wait --wait-timeout 180
curl --fail-with-body http://127.0.0.1:8000/health/ready

cd /home/spider/projects/spider-runtime/spider-doctor
./scripts/start.sh
```

Do not assume Doctor is processing tasks merely because its broker and proxy are up; verify the `doctor` service itself.

## Start only Doctor after it was intentionally stopped

Use this only when Executor is already healthy and Doctor’s broker/proxy are already present:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose start doctor
docker compose ps doctor
```

If the Doctor container does not exist, dependencies changed, or preflight has not run, use:

```bash
./scripts/start.sh
```

---

# 3. Stop the platform

## Stop Doctor processing only

This preserves queued tasks and leaves broker/proxy available:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop doctor
docker compose ps doctor
```

Use this before diagnosing repeated Doctor failures or before maintenance.

## Stop the complete Doctor stack

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop
```

This stops Doctor, broker, and egress proxy without removing containers or data.

## Stop Executor application processing but leave MongoDB running

Stop Doctor first, then:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose stop worker api runner
```

MongoDB remains available for inspection and SSH forwarding.

## Stop the complete platform

Stop in reverse dependency order:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop

cd /home/spider/projects/spider-runtime/spider-executor
docker compose stop
```

`docker compose stop` preserves containers, networks, and named volumes.

## Remove application containers without deleting data

Only for a deliberate clean container recreation:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose down

cd /home/spider/projects/spider-runtime/spider-executor
docker compose down
```

Do **not** add `--volumes`. MongoDB and Executor artifacts are in named volumes.

---

# 4. Restart operations

## Restart Doctor only

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose restart doctor
docker compose ps doctor
```

Inspect logs afterward:

```bash
docker compose logs --no-color --since=5m doctor
```

## Restart Executor worker only

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose restart worker
docker compose ps worker
```

## Restart API only

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose restart api
curl --fail-with-body http://127.0.0.1:8000/health/ready
```

## Restart runner only

Pause the worker first so it cannot submit a run during the restart:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose stop worker
docker compose restart runner
docker compose up -d --wait --wait-timeout 180 runner
docker compose start worker
docker compose ps runner worker
```

## Restart MongoDB safely

Stop Doctor and Executor processing first:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop doctor

cd /home/spider/projects/spider-runtime/spider-executor
docker compose stop worker api
docker compose restart mongo
docker compose up -d --wait --wait-timeout 180 mongo mongo-init
docker compose start api worker
curl --fail-with-body http://127.0.0.1:8000/health/ready
```

Then restart Doctor:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
./scripts/start.sh
```

## Restart the complete platform

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop

cd /home/spider/projects/spider-runtime/spider-executor
docker compose stop
docker compose up -d --wait --wait-timeout 180
curl --fail-with-body http://127.0.0.1:8000/health/ready

cd /home/spider/projects/spider-runtime/spider-doctor
./scripts/start.sh
```

---

# 5. Update deployment from Git

## Pre-update checks

Confirm host, user, and repository state:

```bash
whoami
hostname
for repo in spider-scripts spider-runtime; do
  git -C "/home/spider/projects/$repo" status --short --branch
done
```

Do not proceed if a production checkout has unexpected modifications.

Check for active Doctor task containers:

```bash
docker ps \
  --filter 'label=spider-doctor.managed=true' \
  --format 'table {{.Names}}\t{{.Status}}'
```

Let a healthy task finish before routine maintenance.

## Update Executor

Stop Doctor first:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop doctor
```

Update and rebuild Executor:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
git pull --ff-only
docker compose config --quiet
docker compose up --build -d --wait --wait-timeout 180
curl --fail-with-body http://127.0.0.1:8000/health/ready
docker compose ps -a
```

Restart Doctor after Executor is healthy:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
./scripts/start.sh
```

## Update Doctor

Stop Doctor before updating its code:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop doctor
git pull --ff-only
docker compose config --quiet
./scripts/start.sh
```

Do not rerun `scripts/configure-hermes.sh` during a normal code update.

## Update operations documentation

```bash
cd /home/spider/projects/spider-runtime/docs
git pull --ff-only
```

## Update `spider-scripts`

The Executor worker provisions exact Doctor commits automatically. For manual synchronization, first ensure the checkout is clean:

```bash
cd /home/spider/projects/spider-scripts
git status --short --branch
git pull --ff-only
```

Never reset or clean unfamiliar changes.

---

# 6. Logs

## Executor logs

All recent Executor logs:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose logs --no-color --since=10m mongo mongo-init api worker runner
```

Follow worker logs:

```bash
docker compose logs --no-color -f worker
```

Follow runner logs:

```bash
docker compose logs --no-color -f runner
```

## Doctor logs

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose logs --no-color --since=10m doctor broker egress-proxy
```

Follow Doctor dispatcher:

```bash
docker compose logs --no-color -f doctor
```

Follow restricted proxy traffic:

```bash
docker compose logs --no-color -f egress-proxy
```

Press `Ctrl+C` to stop following logs. This does not stop a service.

## Disposable task logs

List active task containers:

```bash
docker ps \
  --filter 'label=spider-doctor.managed=true' \
  --format 'table {{.Names}}\t{{.Status}}'
```

Find one task by its MongoDB task ID:

```bash
docker ps -a \
  --filter 'label=spider-doctor.task-id=TASK_ID' \
  --format 'table {{.Names}}\t{{.Status}}'
```

Follow it if still present:

```bash
container_id=$(docker ps -q --filter 'label=spider-doctor.task-id=TASK_ID')
if [ -n "$container_id" ]; then
  docker logs -f "$container_id"
else
  echo 'No active container; inspect the durable MongoDB task.'
fi
```

Replace `TASK_ID` exactly.

---

# 7. Register and monitor work

## Register an entry

```bash
curl --fail-with-body -sS \
  -X POST http://127.0.0.1:8000/api/v1/register \
  -H 'content-type: application/json' \
  --data-binary @- <<'JSON'
{
  "entry_id": "EXACT_ENTRY_ID",
  "businessname": "Exact business name",
  "address": "Exact address"
}
JSON
```

Registration returns `202 Accepted` after persisting the entry and create task. Doctor work is asynchronous.

## Correct a queued registration

Posting the same `entry_id` with a changed name or address updates the existing registration and resets its queued create task. Stop Doctor first so the task cannot be running:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop doctor
```

Then post the corrected identity using the same `entry_id`. Identical data is idempotent and does not reset attempts. A correction while the create task is running fails closed.

Restart Doctor only after verifying the corrected entry and task.

## Inspect one Doctor task

```bash
docker exec spider-executor-mongo-1 mongosh --quiet spider --eval '
d=db.doctor_tasks.findOne({_id:"TASK_ID"});
if(!d){print("NOT_FOUND");quit(1)};
print("entry_id="+d.entry_id);
print("type="+d.type);
print("status="+d.status);
print("attempts="+d.attempts);
print("max_attempts="+d.max_attempts);
print("lease="+JSON.stringify(d.lease));
print("candidate_sha="+(d.candidate_sha||"NONE"));
print("commit_sha="+((d.result&&d.result.commit_sha)||"NONE"));
print("last_error="+(d.last_error||"NONE"));
'
```

## List recent Doctor tasks

```bash
docker exec spider-executor-mongo-1 mongosh --quiet spider --eval '
db.doctor_tasks.find(
  {},
  {_id:1,entry_id:1,type:1,status:1,attempts:1,max_attempts:1,candidate_sha:1,last_error:1,updated_at:1}
).sort({updated_at:-1}).limit(20).forEach(printjson)
'
```

Do not infer the exact error from the generic Doctor log summary. Use `last_error` in the durable task.

`Hermes returned invalid JSON from ...` means the agent finished without a
parseable Doctor result. The error names the source (`/result/result.json`, or
`stdout` when the result file was never written), says when the agent ran out
of turns, and quotes a sanitized excerpt of the output. The full Hermes
transcript of the last attempt is kept next to the result file as
`hermes-stdout.log` / `hermes-stderr.log` in the task's directory under the
Doctor task root (`spider-doctor/data/tasks/<task id>/result/` on the VM). The parser already
tolerates banners, code fences, and commentary around the JSON; a task that
still fails this way usually hit the turn limit (`SPIDER_DOCTOR_AGENT_MAX_TURNS`)
or gave up without writing the file.

`Hermes Doctor container exited 1: ...` with an attempt of only a few
seconds usually means the model request itself was refused. The error starts
with the end of Hermes' stdout, where the refusal is, followed by `stderr:`
and stderr's tail (mostly bootstrap warnings); both streams are kept whole
in `hermes-stdout.log` / `hermes-stderr.log`. Seen 2026-09-05: the Codex
backend answering `The 'gpt-5.4' model is not supported when using Codex with
a ChatGPT account.` for every subscription-routed attempt, which exhausted
each task on its second attempt. Recovery: `make requeue-codex-rejected`
(dry run) then `make requeue-codex-rejected ARGS="--apply"` on the VM. It
moves the affected `model_policy` rule to the fallback model and requeues the
tasks exhausted by that refusal (see `spider-doctor/scripts/requeue_codex_rejected.py`);
`ARGS="--first <entry_id> --apply"` puts one entry ahead of the rest.

`publish gate rejected the scraper: ...` means the Doctor ran the candidate
scraper itself (in the `spider-doctor-verifier` sandbox image, built by
`scripts/start.sh`) and the live run failed the deterministic publish rules:
an error-free record whose non-null values all carry provenance from the
verified website. The rest of the message names the broken rule (a fetch
failure, a foreign provenance host, no extracted values). The live run's
output is kept as `verify-stdout.log` / `verify-stderr.log` next to the Hermes
transcript. The attempt is retried with that reason in its evidence.

## Retry Doctor tasks

Once the cause of a failure is fixed (for example after `make reauth` for a
`usage probe returned HTTP 401` broker), send the affected tasks back to the
Doctor from the console's **Tasks** page:

- **One task:** the `requeue` button on a row whose status is `exhausted`,
  `failed`, `no_website` or `human_review_required`. The task is queued again
  with a fresh attempt budget at priority 60, ahead of the normal queue.
- **All tasks of a status:** filter the list to `exhausted` or `failed` (and
  optionally to one entry), click `requeue all …` to preview, then `confirm`.
  Nothing changes until you confirm.

The Executor API behind it (`POST /api/v1/doctor-tasks/{id}/retry`, and
`POST /api/v1/doctor-tasks/retry` with a selection that previews unless
`"apply": true`) also accepts `error_contains` and `since` filters, e.g. on
the VM:

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/doctor-tasks/retry \
  -H 'Content-Type: application/json' \
  -d '{"error_contains": "container exited 1", "since": "2026-12-07T06:00:00Z"}'
# add "apply": true to the JSON once the preview lists the right tasks
```

A retry never touches `running`, `queued` or `succeeded` tasks, never creates
a second active task for an entry, and skips repair tasks whose failure class
the Doctor does not claim (they would wait forever). Each retry is recorded on
the task in `retries` (time, previous status, attempts, error and result) and
clears the task's `last_error` and `result`, so a requeued task never shows
the previous attempt's outcome as its own. `make requeue-codex-rejected`
does the same.

### Repair budget

Automatic repairs stop after two per entry (`entries.repair_attempts`): the
third becomes `human_review_required` instead of `queued`. Operator requests
are that human review and bypass the cap: the `doctor` button (Overview
entries panel, Runs page) always queues a repair, and on an entry whose task
is parked as `human_review_required` it requeues that task. Each request
still increments `repair_attempts`, and tasks record `requested_by`
(`operator` or `executor`).

## Staged scraper rebuild

Since 2026-12-08 a record carries only `OPENING_HOURS` (with exceptional
days), `MENU` (current menu, week plans, PDFs with text) and `JOBS`
(including job portals the site links to). Scrapers stay pinned at their
release, so old ones keep running: the Executor ignores and strips their
retired fields and only warns about legacy value shapes. Each is rebuilt
once, in batches, by re-registration (a `create` task at the current
spider-scripts HEAD; the agent rewrites the existing scraper):

```bash
make rebuild-batch                  # dry run: remaining count + next batch
make rebuild-batch ARGS="--apply"   # register it
```

A run tops the Doctor queue up to 20 queued tasks (`--limit`), picking the
oldest provisioned entries without a `create` task since the cutover
(`--since`, default 2026-12-08), without an active task and not
quarantined. Run it once a day while the subscription budget gate paces
the queue; it is idempotent, so a second run on the same day adds nothing
while the batch is still queued. Watch the first batch's failures before
running the next.

Until an entry is rebuilt, do not send it to **repair**: a repair works at
the failing run's pinned release, which has none of the new `core`
modules, so the publish gate (offline test, canonical shapes) refuses it
and the attempt budget is spent for nothing. Rebuild it instead by
re-registering it (`POST /api/v1/register` with its unchanged name and
address, see "Register an entry").

Deploy order for the cutover: spider-scripts first (the new `core`
modules), then the Executor (OCR in the runner image), then the Doctor
(gate, verifier image with Tesseract and pytest).

## Doctor halt and entry quarantine

**Halt (breaker).** A Hermes run that the broker or provider refuses
(`"error":"model not allowed"`, `model is not supported when using Codex`,
`HTTP 401: `, `HTTP 403: {"error"…`) is not the task's fault: its attempt is
refunded and the task goes straight back to the queue. After 3 such refusals
in a row the Doctor halts: it claims nothing, logs `Doctor halted`, and the
console header shows `⛔ Doctor halted — resume` (hover for the reason and
the last error). Fix the cause (`make reauth`, the model in `.env` /
`models.json`, the broker), then click it. API:
`PUT /api/v1/doctor-control {"resume": true}`. State:
`runtime_state.doctor_control.breaker`.

**Quarantine.** An entry whose Doctor tasks end `failed` or `exhausted` 3
times in a row is quarantined automatically (a published scraper resets the
count); an operator can also quarantine one from the Overview entries panel.
While quarantined the Doctor claims none of its tasks (a verified candidate
still publishes), automatic repairs and `scrape all` / `scrape failed` skip
it, and `doctor` is refused (409) until it is released. The entries panel
shows a `quarantined` badge with who and why, a `release` button, and an
`errors → quarantined` filter. API: `POST` / `DELETE
/api/v1/entries/{entry_id}/quarantine`. State:
`runtime_state {_id: "quarantine:<entry_id>"}`.

## Choose the Doctor's model

Every Doctor attempt uses the ChatGPT subscription model `SPIDER_DOCTOR_MODEL`
(`spider-doctor/.env`, default `gpt-6.2-sol`) through the Codex route of the
broker. To change it, edit `.env`, run `make reauth` (re-seeds the task
config) and `make update`. If `data/broker-hermes/models.json` exists, its
`codex` entry must carry the same name: once that file exists it replaces the
broker's default model list.

Per-attempt model routing (ADR-008: attempt rules, weighted split, budget
fallback to OpenRouter) is switched off for now: the Doctor no longer reads
`runtime_state.model_policy`, and the console's Models page was removed. When
the subscription budget is used up, tasks wait instead of falling back. The
Executor's `/api/v1/model-policy` endpoints and the Doctor's
`model_policy.py` remain; re-enabling is a one-line change in
`spider_doctor/main.py`.

## Manually enqueue an activated scraper

```bash
curl --fail-with-body -sS \
  -X POST http://127.0.0.1:8000/api/v1/execution-jobs \
  -H 'content-type: application/json' \
  --data-binary @- <<'JSON'
{
  "entry_id": "EXACT_ENTRY_ID",
  "trigger": "manual",
  "idempotency_key": "manual:EXACT_ENTRY_ID:UNIQUE_VALUE"
}
JSON
```

Use a unique, meaningful idempotency key for a new run. Reusing a key returns/deduplicates the existing job.

---

# 8. MongoDB access and SSH forwarding

MongoDB is published only on VM loopback:

```text
127.0.0.1:27017
```

Verify on the VM:

```bash
ss -ltn | grep '127.0.0.1:27017'
docker exec spider-executor-mongo-1 mongosh --quiet spider --eval 'printjson(db.adminCommand("ping"))'
```

From a local computer, open an SSH tunnel:

```bash
ssh -N -L 27017:127.0.0.1:27017 spider@spider-01
```

Then connect the local MongoDB client to:

```text
mongodb://127.0.0.1:27017/spider?replicaSet=rs0&directConnection=true
```

Keep the SSH session open. Never change the Compose binding to `0.0.0.0` merely for remote access.

---

# 9. Health and preflight checks

## Executor readiness

```bash
curl --fail-with-body http://127.0.0.1:8000/health/ready
```

## MongoDB replica-set primary

```bash
docker exec spider-executor-mongo-1 mongosh --quiet --eval 'printjson(db.hello())'
```

Look for:

```text
isWritablePrimary: true
```

## Doctor fail-closed preflight

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
python3 scripts/preflight.py
```

Preflight must pass before Doctor processes untrusted task work.

## Subscription budget gate

Before every fresh Hermes launch the Doctor checks current subscription usage
against a paced budget: the weekly contingent is allotted at
`SPIDER_DOCTOR_BUDGET_DAILY_PERCENT` (default 10%) per day for jobs, hard-capped
so `SPIDER_DOCTOR_BUDGET_RESERVE_PERCENT` (default 30%) always stays free for
interactive development. Usage comes from the broker's `/usage` endpoint, which
live-probes the provider usage API and falls back to the rate-limit headers of
the most recent proxied response. If usage cannot be determined the gate fails
open (a broker outage must not stall repairs).

Every decision is logged by the Doctor:

```text
Doctor budget decision: proceed (usage 23.4% of 30.0% allowed via api; day 3/7 ...)
Doctor budget defer task=... retry_in=0:30:00 released=True: usage 41.0% of 40.0% allowed ...
```

A deferred task is returned to the queue without consuming an attempt and
becomes available again after `SPIDER_DOCTOR_BUDGET_RETRY_MINUTES` (default 30).
Publishing an already-persisted candidate spends no subscription budget and is
never gated.

Inspect current usage manually (the broker is not published on the host):

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose exec doctor python3 -c '
import os, urllib.request
token = open(os.environ["SPIDER_DOCTOR_PROXY_TOKEN_FILE"]).read().strip()
req = urllib.request.Request("http://broker:8645/usage", headers={"Authorization": "Bearer " + token})
print(urllib.request.urlopen(req, timeout=60).read().decode())
'
```

After a subscription upgrade, raise the budget in the Doctor `.env`
(`SPIDER_DOCTOR_BUDGET_DAILY_PERCENT`, `SPIDER_DOCTOR_BUDGET_RESERVE_PERCENT`)
and restart the Doctor service.

## Spider console

`make console` builds and starts the read-only dashboard (`spider-console/`,
Next.js) showing live Doctor tasks, execution runs, entries, and the
subscription budget. It consumes only HTTP APIs: the Executor's read-only
listing endpoints (`/api/v1/stats`, `/api/v1/doctor-tasks`, `/api/v1/runs`,
`/api/v1/entries`) and the broker `/usage` endpoint. It has no auth and binds
to `127.0.0.1:8646` on the VM only; access it through a tunnel:

```bash
ssh -N -L 8646:127.0.0.1:8646 spider-01   # then open http://localhost:8646
```

## Pausing all LLM calls

The console's pause button (top right) — or a direct API call — flips the
durable `runtime_state` flag `{_id: "doctor_control", paused: true}`. While
paused, the Doctor claims no tasks and launches no Hermes containers; a run
already in flight finishes normally (at most the agent timeout). The flag
survives restarts; unpause resumes claiming immediately.

```bash
curl -sS -X PUT http://127.0.0.1:8000/api/v1/doctor-control \
  -H 'content-type: application/json' -d '{"paused": true}'   # or false
```

## Doctor parallelism

The Doctor processes up to `SPIDER_DOCTOR_MAX_PARALLEL_TASKS` (default 2) tasks
concurrently: claims are atomic leases, every task gets its own workspace and
Hermes container, publication is serialized in-process, and concurrent
publications from elsewhere are rebased onto the branch tip. Each task
container is capped at 2 CPUs/4g — size the setting against the VM (4 CPUs/8g
supports at most 2). The broker concurrency limit follows the same variable.
Every fresh launch still passes the subscription budget gate individually.

## Task egress network

```bash
docker network inspect spider-doctor-egress \
  --format 'name={{.Name}} internal={{.Internal}} policy={{index .Labels "spider-doctor.egress-policy"}}'
```

Expected:

```text
internal=true
policy=restricted-v1
```

---

# 10. Common incidents

## Registration returns queued but nothing happens

1. Confirm Doctor is running.
2. Query the exact task by returned task ID.
3. If `queued`, check `available_at` and Doctor logs.
4. If `running`, find the disposable task container.
5. If `failed`, `exhausted`, or requeued, inspect `last_error`.
6. Do not submit a duplicate registration unless correcting the stored identity.

## Repeated `Doctor attempt status=failed`

Stop Doctor immediately:

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose stop doctor
```

Query the exact durable task. Do not consume another attempt until the failure is classified as identity, scraper-generation, publication, or infrastructure.

## Repeated `awaiting_review` for an already published candidate

Keep Doctor stopped and verify:

- task `candidate_sha`
- task `result.commit_sha`
- remote commit ancestry
- current Doctor version includes published-candidate reconciliation

Matching candidate and commit SHAs should reconcile to `succeeded` with `lease=null`; the task must not replay.

## Worker cannot write `/srv/spider/locks/scripts.lock`

Confirm `runtime-init` exited zero:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose ps -a runtime-init
docker compose logs --no-color runtime-init
```

Do not delete the runtime volume. Recreate the reviewed one-shot initializer:

```bash
docker compose up --force-recreate runtime-init
docker compose up -d worker runner
```

## Executor cannot fetch private `spider-scripts`

Check the trusted worker only:

```bash
docker exec spider-executor-worker-1 sh -lc '
  command -v ssh
  test -r /app/.ssh/id_ed25519
  git ls-remote git@github.com:cl0udarch1t3cts/spider-scripts.git HEAD
'
```

Do not mount SSH credentials into API, runner, MongoDB, or disposable Doctor task containers.

## Executor API is unavailable

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose ps -a api mongo mongo-init
docker compose logs --no-color --tail=200 api mongo mongo-init
curl -v http://127.0.0.1:8000/health/ready
```

## Doctor broker is unhealthy

```bash
cd /home/spider/projects/spider-runtime/spider-doctor
docker compose ps -a broker
docker compose logs --no-color --tail=200 broker
```

Do not copy OAuth out of `data/broker-hermes` and do not place OAuth into `data/hermes`.

## MongoDB fails after host/kernel changes

The production override pins both `mongo` and `mongo-init` to `7.0.40`. Verify the effective configuration:

```bash
cd /home/spider/projects/spider-runtime/spider-executor
docker compose config --images
```

Do not bypass MongoDB compatibility guards or change only one of the two MongoDB services.

## A Compose command shows the wrong services

Compose is directory-specific. Confirm location:

```bash
pwd
```

Use plain `docker ps` for the whole host, or `cd` into the intended repository before `docker compose` commands.

---

# 11. Backup and recovery priorities

Authoritative data boundaries:

1. MongoDB contains registrations, Doctor tasks, execution jobs/runs, and production records.
2. GitHub `spider-scripts` contains published scraper source history.
3. `spider-doctor/data/broker-hermes` contains OAuth state and must be backed up securely outside Git.
4. Doctor task/workspace data can be required to resume a persisted candidate.

## MongoDB logical backup

Create a host backup directory and run `mongodump` inside the MongoDB container:

```bash
mkdir -p /home/spider/backups/mongodb
stamp=$(date -u +%Y%m%dT%H%M%SZ)
docker exec spider-executor-mongo-1 \
  mongodump --quiet --db spider --archive \
  > "/home/spider/backups/mongodb/spider-${stamp}.archive"
chmod 600 "/home/spider/backups/mongodb/spider-${stamp}.archive"
```

Verify the file exists and is non-empty:

```bash
test -s "/home/spider/backups/mongodb/spider-${stamp}.archive" && echo BACKUP_OK
```

A restore is destructive and must be planned separately. Do not run `mongorestore --drop` during routine operations.

---

# 12. Routine operator checklist

## Daily

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
curl --fail-with-body http://127.0.0.1:8000/health/ready
```

Review recent failures:

```bash
docker exec spider-executor-mongo-1 mongosh --quiet spider --eval '
db.doctor_tasks.find(
  {status:{$in:["queued","running","failed","exhausted","human_review_required"]}},
  {_id:1,entry_id:1,type:1,status:1,attempts:1,max_attempts:1,last_error:1,updated_at:1}
).sort({updated_at:-1}).limit(20).forEach(printjson)
'
```

## Before maintenance

- confirm host/user/path;
- confirm Git trees are clean;
- check active disposable task containers;
- stop Doctor;
- make a MongoDB backup for risky database changes.

## After maintenance

- Executor readiness passes;
- MongoDB is primary;
- runner and broker are healthy;
- Doctor preflight passes;
- Doctor dispatcher is up;
- localhost ports remain loopback-only;
- no unexpected task replay or retry loop appears in logs.
