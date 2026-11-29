# Deploying the CX Nova Agent Orchestration Layer on the CX Nova VM

The layer runs as one Windows service on the CX Nova VM (`cxnova2.centralindia.cloudapp.azure.com`), next to
Campaign Studio and Foresight Studio, from a clone of this repository, the same way Campaign Studio got there.
Forty minutes the first time, five for an update.

| Step | Where | What |
| --- | --- | --- |
| 1 | Your Mac | Push the repository to GitHub |
| 2 | VM | Clone it to `C:\cxnova\cxnova-agent-shop` and run `install.ps1` |
| 3 | VM | Put the Foundry key and the public address in `.env` |
| 4 | VM | `check.ps1`: all 28 agents live on Foundry |
| 5 | VM | `service.ps1`: the Windows service, the firewall port |
| 6 | VM | Reverse proxy (HTTPS, path prefix) — `deploy/proxy/README.md` |
| 7 | Anywhere | First customer: account, subscription, key, policy, agent check |
| 8 | Anywhere | Design a flow on the canvas, publish it, rent it |
| 9 | VM | Agent packs: Campaign Studio and SDLC Factory agents |

## 1. Push to GitHub (Mac)

```bash
cd ~/CXNova-Agentic-Factory
git init -b main                         # skip if it is already a repository
git add -A
git status | grep -E "\.env$|data/|runs/" && echo "STOP: secrets or run data staged" || true
git commit -m "CX Nova Agent Orchestration Layer"
git remote add origin https://github.com/<org>/cxnova-agent-shop.git
git push -u origin main
```

`.gitignore` keeps `.env`, `data/`, `runs/`, `.venv/` and the zip snapshots out. `console/dist/` (the built
console) is committed on purpose, so the VM needs no Node.js: install and update use it as committed and never
rebuild it on their own (`-RebuildConsole` does, when Node.js is there). Flows published in the admin console
reach the console's playbook list without a rebuild.

## 2. Install on the VM

In an elevated PowerShell on the VM:

```powershell
cd C:\cxnova
git clone https://github.com/<org>/cxnova-agent-shop.git
cd cxnova-agent-shop
Set-ExecutionPolicy -Scope Process Bypass -Force
.\deploy\windows\install.ps1
```

The script finds Python 3.11+ (or installs 3.12 with winget), creates `.venv`, installs the framework with the
Claude, MCP and browser extras, installs Chromium for Playwright, creates `.env` with a generated operator token
and vault key, and finishes with the offline health check: `28/28 agents live`.

## 3. Configure `.env`

Open `C:\cxnova\cxnova-agent-shop\.env` and set:

```
CAF_LLM_PROVIDER=anthropic_foundry
ANTHROPIC_FOUNDRY_API_KEY=<the Foundry key, the one Campaign Studio uses>
ANTHROPIC_FOUNDRY_BASE_URL=https://dxp-ai-6530-resource.services.ai.azure.com/anthropic/
CAF_PUBLIC_URL=https://cxnova2.centralindia.cloudapp.azure.com/agentshop
CAF_ROOT_PATH=/agentshop                 # only when served under that prefix (step 6); empty for http://host:8080
CAF_HOST=0.0.0.0
CAF_PORT=8080
```

`CAF_API_TOKEN` (already generated) is the operator token: it opens the admin console, the designer and the full
API. Keep it with the other VM secrets; customers never get it.

Optional: let people sign in as themselves through your identity provider (Microsoft Entra ID, Okta, Google ...), with
roles, and keep the token for scripts. Register `https://cxnova2.centralindia.cloudapp.azure.com/agentshop/auth/callback`
as the application's redirect URI, then add:

```
CAF_OIDC_ISSUER=https://login.microsoftonline.com/<tenant id>/v2.0
CAF_OIDC_CLIENT_ID=<application (client) id>
CAF_OIDC_CLIENT_SECRET=<client secret>
CAF_OIDC_NAME=Coforge
CAF_OIDC_ADMINS=you@coforge.com          # operator admins on their first sign-in
```

The steps, the roles and the audit log are in [IDENTITY.md](IDENTITY.md).

## 4. Prove every agent on Foundry

```powershell
.\deploy\windows\check.ps1
```

This runs `caf health --live`: the key check first, then all 28 agents from their self-tests on their routed
models (Sonnet 5.5 for fast and balanced work, Opus 5 for analysis, experiments and code). Expect `28/28 agents
live` in a few minutes. `-Fast` runs everything on Sonnet, cheaper and quicker, when you only want to confirm the
key and the wiring.

`check.ps1` proves the 28 blueprint agents. The 69 pack agents (step 9) are probed separately, because a live probe
is one model call per agent:

```powershell
.venv\Scripts\caf health --packs                 # all 97 registered and answering, no model call
.venv\Scripts\caf health --packs --live --only cs_xtender_variants,sdlc_front_velocity   # a few on the real model
.venv\Scripts\caf health --packs --live          # every pack agent on the real model (69 calls)
```

## 5. Run it as a service

```powershell
.\deploy\windows\service.ps1
```

With [NSSM](https://nssm.cc) on the machine (`nssm.exe` on PATH or in `C:\nssm`) this creates the Windows service
`CXNovaAgentShop` with rotating logs in `logs\service.log`; without it, a scheduled task of the same name that
starts at boot under SYSTEM and restarts if it stops. The script also opens TCP 8080 in Windows Firewall. Open the
same port in the VM's Azure network security group only if people will connect without the proxy of step 6.

Then, on the VM: <http://127.0.0.1:8080/shop>. Other commands: `service.ps1 -Status`, `-Restart`, `-Uninstall`.

## 6. HTTPS through the VM's web server

Follow `deploy/proxy/README.md` for the server the VM uses (IIS with ARR, nginx or Caddy). The pattern is one
rule: `https://cxnova2.centralindia.cloudapp.azure.com/agentshop/*` → `http://127.0.0.1:8080/agentshop/*`, with
`CAF_ROOT_PATH=/agentshop` in `.env`. Orchestrated runs no longer hold the HTTP request: a call answers within
`CAF_RUN_WAIT_S` (60 s by default) and a longer run answers 202 and is followed with `GET /runs/{id}`, so keep the proxy
time-out above `CAF_RUN_WAIT_S` (the 600 s in the proxy examples leaves plenty of room).

Public addresses once that is in place:

| What | Address |
| --- | --- |
| Portal (launch, runs, approvals, agents, flows, health, customers) | `https://cxnova2.centralindia.cloudapp.azure.com/agentshop/portal` (operator token: everything; customer key: its own); `.../agentshop` lands here |
| Storefront | `.../agentshop/shop` |
| Agent console | `.../agentshop/console` |
| Customer account | `.../agentshop/shop/account` |
| Orchestration designer | `.../agentshop/shop/designer` (operator token) |
| Runs (live, step by step) | `.../agentshop/portal#/runs` (the earlier `.../agentshop/shop/runs` still opens it) |
| DocuInsights workbench (cases, evidence, graph, what-if, decisions) | `.../agentshop/docuinsights/` (signs in with the portal's token or key) |
| Admin | `.../agentshop/shop/admin` (operator token) |
| API docs | `.../agentshop/docs` |
| MCP | `.../agentshop/mcp` |
| A2A card | `.../agentshop/.well-known/agent-card.json` |

## 7. The first customer

From the VM (the CLI needs no token) or from the admin console:

```powershell
.venv\Scripts\caf shop add meridian-mutual "Meridian Mutual" --contact marketing-ops@meridian-mutual.example
.venv\Scripts\caf shop subscribe meridian-mutual --flows website_audit,campaign_launch --agents utm_generation
.venv\Scripts\caf shop key meridian-mutual --label "marketing ops"      # the key is shown once
.venv\Scripts\caf shop policy meridian-mutual --file config\policies\example-customer.yaml   # optional: its own model
.venv\Scripts\caf shop check meridian-mutual                             # every subscribed agent on its model
.venv\Scripts\caf shop usage meridian-mutual
.venv\Scripts\caf shop systems meridian-mutual                           # what its agents reach: demo data until its own systems are connected
.venv\Scripts\caf shop users meridian-mutual --add rina@meridian-mutual.example --as owner   # with single sign-on set up: its first owner
```

A customer's own analytics, CMS, e-mail platform and the rest are connected per customer, on the admin console's
**Systems** tab or with `caf shop systems <customer> --set systems.yaml`. Its runs use those and no other customer's, and
never a system this server is connected to in `.env` (those are the operator's): see
[CONNECTORS.md](CONNECTORS.md#a-customers-own-connections). The credentials are encrypted with `CAF_SECRET_KEY`, which
`install.ps1` generated: keep that key with the `.env` backups, since a stored credential cannot be read with another.

## 8. Designing and renting a flow

Open the **Designer** (`.../agentshop/shop/designer`, or Admin → Flows → **New flow in the designer**); it asks
for the operator token once per browser.

1. **Add agents.** The palette on the left lists all 131 agents by pack. Click one to add it after the selected
   step (clicking down a list builds a chain), or drag it onto the canvas to place it unconnected.
2. **Connect.** Drag from the port on a node's right edge to another node: the second runs after the first and
   sees its output. Steps with no wire between them run in parallel. Click a wire to remove it.
3. **Set each step.** Select a node: the inspector has its name, the action (for pack agents), its purpose,
   "Runs after", and the inputs, with suggestions for `$goal`, `${input.<name>}` and `${steps.<step>.output...}`.
4. **Flow settings** (nothing selected): name, description, the shared inputs a customer sends, price.
5. **Check**, then **Test run** (sample inputs, on this server's model; each node shows its result), then
   **Publish**.

The flow is now a storefront card with its own page (`.../agentshop/shop/flows/<id>`), a playbook in the console,
the MCP tool `run_flow_<id>`, the endpoint `POST /flows/<id>/run` and the A2A skill `flow:<id>`. Rent it to a
customer on its Subscriptions tab; renting the flow covers every agent in it for runs of the flow. Built-in flows
(the 8 playbooks, the Campaign Studio stages, the SDLC Factory stages) open read-only: **Clone** makes a copy you can
change. A plan made in the console opens here through "Save plan as flow". The same from the CLI:

```powershell
.venv\Scripts\caf shop flows list
.venv\Scripts\caf shop flows clone website_audit audit_lite      # a built-in flow as an editable draft (YAML via "flows show")
.venv\Scripts\caf shop flows save my_flow.yaml --publish
.venv\Scripts\caf shop flows test my_flow
.venv\Scripts\caf shop subscribe meridian-mutual --flows my_flow --add
```

Send the customer its key and the address of `/shop/account`: the page shows its agents, the REST, MCP and A2A
connection details, its policy, its usage and the last agent check. With the key as a bearer token the customer
sees and runs only what it rents, on REST, MCP and A2A alike.

## 9. Agent packs: Campaign Studio and the SDLC Factory

Two packs ship in `config\packs\` and load with the service: Campaign Studio (18 agents, ids `cs_...`) and the
SDLC Factory (51 agents, ids `sdlc_...`). They need no installation. What each agent run does is decided per
run and reported as `runner` in the result:

| Runner | When | What happens |
| --- | --- | --- |
| `home` | Campaign Studio agents, operator runs, studio connected, `campaign_id` given | The studio runs its own agent on that campaign and the result comes back |
| `model` | Otherwise, with a model configured | This layer's model does the work from the pack's skill prompt and standards |
| `twin` | No model (offline) | The contract's sample output, marked as a sample |

To let Campaign Studio's agents run in the studio itself, add its local address and passcode to `.env` and
restart (`service.ps1 -Restart`). Campaign Studio listens on port 8787 unless its own `.env` sets another `PORT`:

```
CAF_PACK_CAMPAIGN_STUDIO_URL=http://127.0.0.1:8787
CAF_PACK_CAMPAIGN_STUDIO_PASSCODE=<the studio passcode>
```

Admin → Flows ("Where the agents come from") shows for each pack whether its home product is connected or its
agents are modelled here. A customer's run never uses the home
runner: customers get the modelled agent on the model their policy names. Actions that write to another system
(publish, send, platform changes) come back as a dry run with the step a person has to take, unless the home
product served them. The SDLC Factory has no run-one-agent API, so its agents are always modelled here.

The SDLC Factory's pack is generated from the factory's own configuration. After the factory's agents, skills or process
change, regenerate it on a machine that has the factory's repository, commit the two files and update the VM:

```
python3 scripts/build_pack_sdlc.py --from <the factory's repository>/config
```

`CAF_PACKS_DISABLED=sdlc_factory` (ids separated by commas, or `*`) in `.env` leaves a pack out.

The pack's instructions and samples name no customer ([AGENT_QUALITY.md](AGENT_QUALITY.md)). The repository still does,
in two places: the rules that write that customer's estate out of the pack (`src/caf/packs/generalise.py`) and the ids
the pack had before (`formerly`, below). Keep the GitHub repository private.

### Ids that were renamed

The SDLC Factory's pack, agents and flows carried a customer's name in their ids (`arm_sdlc`, `arm_...`). They are
`sdlc_factory` and `sdlc_...` now, and the catalog, the tool list and every answer show only those. Each one lists the
id it had under `formerly` in `config\packs\sdlc_factory.yaml`, and that id keeps working, so nothing has to be changed
on the day of the update:

| What still names an earlier id | What happens |
| --- | --- |
| A caller: a REST path, `agent` or `playbook` in a request, an MCP tool name (`run_arm_...`), an A2A message | It reaches the same agent or flow. The answer, the run's record and the meter carry today's id |
| A page address somebody kept: the storefront's page for an agent or a flow, the portal's | It opens the same agent's or flow's page, at today's address in the portal |
| An account's subscription | Read as today's id. The row is written under today's id the next time that subscription is saved |
| A step of a flow saved in the designer | Read as today's id. The flow is written with today's ids the next time it is saved |
| A trigger (a schedule, a webhook) | It starts today's flow or agent |
| `CAF_PACKS_DISABLED=arm_sdlc`, `--pack arm_sdlc`, `?pack=arm_sdlc` | Taken as `sdlc_factory` |
| Usage lines on the meter | Counted on the agent's one line, under today's id. The rows are not changed |
| A run's own record: its trace, its line in the run history, what its agents cost (the source of a plan's estimate) | Stays as it was recorded. Estimates for the renamed agents start afresh |

What changes for callers is what they are shown: the ids, and the MCP tool names made from them (`run_sdlc_...`,
`run_flow_sdlc_...`). A client that keeps its own list of allowed tool names needs the new names added. The 50-step
release is `sdlc_release_end_to_end`. In each group of the catalog the SDLC Factory's agents now come after Campaign
Studio's, DocuInsights' and IntelliSight's and before VoyagerAI's, because packs load in file-name order.

An earlier id cannot be given to anything else: a flow or a made agent that asks for one is refused, and a pack that
gives one the id of another agent does not load.

Going back to the release before this one makes the new ids unknown again: whatever was saved under them in between
(a subscription, a flow's step, a trigger) names agents that release does not have.

When no caller and no stored record uses the earlier ids any more, set `FORMER = ""` in `scripts/build_pack_sdlc.py`
and regenerate, or delete the `formerly` lines from the pack. From then on an earlier id is unknown, and
`tests/test_former_ids.py`, which holds the earlier ids to working, goes with them.

## DocuInsights on the VM

DocuInsights ships inside this repository (`src/docuinsights`, `config/packs/docuinsights.yaml`), so there is nothing
to install: once the commit that carries it is on GitHub, `update.ps1` (below) puts it on the VM with everything else.

| | |
| --- | --- |
| Address | `https://cxnova2.centralindia.cloudapp.azure.com/agentshop/docuinsights/` |
| Sign-in | The portal's: open `.../agentshop/portal` in the same browser and enter the operator token (everything) or a customer key (that customer's own cases) |
| Model | The layer's (`CAF_LLM_PROVIDER` and the Foundry key in `.env`, step 3). Nothing more to set |
| Data | `data\docuinsights\<tenant>\`: cases, the knowledge base (`knowledge\`), the ledger. `operator`, or `c-<customer id>`. Back it up with the VM |
| PDF and scans | Text PDFs are read with `pdfplumber` (a dependency). A scanned image is transcribed by the connected model. A scanned PDF with no text layer is kept and flagged as unreadable; it is never guessed at |

Check it after the update, on the VM:

```powershell
.venv\Scripts\caf health --packs                                              # every pack agent registered and answering, the 15 `di_` agents among them
curl.exe -s https://cxnova2.centralindia.cloudapp.azure.com/agentshop/health     # "docuinsights": "mounted" (if not, the reason is in logs\service.log)
```

Then open the address, pick a use case on the home page and press a sample: the case opens on **Agent orchestration**
and plays the assessment back. **Knowledge** shows the graph by level.

To give a customer its own workspace (its cases and its knowledge are never visible to another customer):

```powershell
.venv\Scripts\caf shop add acme "Acme Ltd" --contact ops@acme.example
.venv\Scripts\caf shop subscribe acme --flows di_case_assessment,di_what_if,di_ask,di_assess_and_file --agents di_verifier
.venv\Scripts\caf shop key acme --label "case team"           # shown once: the customer signs in to the portal with it
```

**As a site of its own.** The standalone DocuInsights (its own repository, written by
`scripts/export_docuinsights.py`) can run on the same VM next to the layer, at `.../docuinsights/` behind its own API
key: clone it to `C:\cxnova`, run its `deploy\windows\install.ps1` (it copies the model settings from this layer's
`.env`) and `service.ps1` (port 8090), and add one more proxy rule. Its `DEPLOY.md` has the steps. The two do not
share cases: the layer keeps one workspace per customer, the standalone one workspace behind one key.

Optional settings in `.env` (restart with `service.ps1 -Restart`): `DOCUINSIGHTS_WORKSPACE_NAME` (the name of the
customer level in the knowledge graph), `DOCUINSIGHTS_MODEL_RPM` and `DOCUINSIGHTS_MODEL_CONCURRENCY` (throttling),
`DOCUINSIGHTS_MAX_ASSESSMENTS`. `CAF_PACKS_DISABLED=docuinsights` takes it off the VM.

## Updating

```powershell
cd C:\cxnova\cxnova-agent-shop
.\deploy\windows\update.ps1         # restores the committed console build, git pull, dependencies, service restart
```

After a restart (an update, a reboot, the service recovering), finished runs and runs waiting for approval are as
they were. A run that was cut off mid-way reports `running` for up to a minute (until the stopped process's heartbeat
is stale), then `stalled` in `GET /runs/{id}`; `POST /runs/{id}/continue` picks it up from its last checkpoint and does
not run its finished steps again.

The status the update ends with names the protocol versions the service answers, for example
`protocols: A2A 1.0 + 0.3, MCP 2026-07-28 (SDK 2.3.0)` (`/health` carries the same under `protocols`), and under it how
people get in and whether the agent card is signed (`sign-in: customer keys and the operator token (single sign-on is
not set up); agent card signed (ES256)`). A2A's versions are
this layer's own. MCP's is the newest revision the installed MCP SDK speaks, and the update does not replace an SDK that
is already installed. If the line shows a revision before 2026-07-28, upgrade the SDK and restart:

```powershell
Stop-Service CXNovaAgentShop        # the service holds the files pip replaces
.\.venv\Scripts\python.exe -m pip install -U "mcp>=2.3"
.\deploy\windows\service.ps1 -Restart
```

## Backups and how long runs are kept

```powershell
.venv\Scripts\caf data where                       # what is kept, where, how much, and for how long
.venv\Scripts\caf data backup D:\backups           # a consistent copy, safe to take while the service runs
.venv\Scripts\caf data prune                       # what retention would remove now; --yes removes it
```

A backup folder holds `data\` and `runs\` as they were, each database copied through SQLite's own backup and
checked. Schedule it in Task Scheduler (daily, under the service account) and keep the folder off the VM's disk.
`.env` is not in it: without `CAF_SECRET_KEY` the credentials in a restored policy cannot be read.

Run files are kept for good unless `CAF_KEEP_RUN_FILES_DAYS` is set in `.env`, or an account's policy sets
`data.keep_run_records_days`. Runs past their days go when the service starts and once a day while it is up, so an
update is also a clean-up. Exporting and erasing an account, restoring a backup, and what the layer does and does not
do for GDPR and the DPDP Act: [DATA.md](DATA.md).

## Runs in your observability tool

With `OTEL_EXPORTER_OTLP_ENDPOINT` in `.env` (an OpenTelemetry Collector's HTTP address, port 4318), every run is also
sent as an OpenTelemetry trace: names, ids, counts, durations and outcomes, never what a run was asked or produced.
Nothing has to be installed on the VM for it; the Collector is yours to run or to point at, and it has to be
reachable from the VM (an outbound rule for its port if it is not on the VM itself). After a restart the status
the update ends with says `traces: sent to http://...:4318 as service ...`, and `/health` carries the same under
`telemetry`. What a trace holds, the variables that are read, and what happens when the Collector is down:
[TELEMETRY.md](TELEMETRY.md).

## Where things are

| | |
| --- | --- |
| Settings and secrets | `.env` (never committed) |
| Customers, keys, subscriptions, usage, people, sessions, the audit log | `data\shop.db` (SQLite; `caf data backup` copies it safely) |
| Run state: checkpoints, status, approval decisions | `data\orchestrator.db` (SQLite; runs survive a service restart, see below) |
| Run artifacts and traces | `runs\<run-id>\` |
| Service logs | `logs\service.log` |
| Model routing (which model does what) | `config\model_routing.yaml`, `caf models` |
| Prices and bundle names on the storefront | `config\shop_catalog.yaml` |
| Customer policy template | `config\policies\example-customer.yaml` |
| Agent packs | `config\packs\<pack>.yaml` (+ `<pack>.contracts.json`) |

## Docker instead

The same image runs anywhere with Docker: `docker compose up -d` with `.env` beside it (see `docker-compose.yml`,
which mounts `runs/` and `data/`). Azure Container Apps or App Service take the image as is; set the same
variables as in `.env`.
