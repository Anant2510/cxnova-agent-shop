# Governance: what the layer marks, what it reports, and what stays with you

Two things an organisation that governs its use of AI needs from a system like this one: that what a model wrote can be
told apart from what it did not, and evidence of how the system is set up and used. This page says what the layer does
for each, how that lines up with the EU AI Act's transparency article and with ISO/IEC 42001, and where its part ends.

**This is not legal advice.** Whether a use is in scope of a law, which role you hold under it and what you owe is for
you and your counsel. The layer gives you mechanisms and records; it decides nothing for you. The regulatory facts below
were checked in November 2026 and are dated where they are stated.

## What a model wrote

### Every result says it, for a machine to read

A result's `provenance.ai` says whether a model wrote any of it:

```json
"ai": {"generated": true, "system": "CX Nova Agent Orchestration Layer 1.1.0",
       "source_type": "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia",
       "provider": "anthropic_foundry", "models": ["claude-sonnet-4-5"], "calls": 3,
       "list": {"path": "c-acme-20261128-101500-ab12cd/provenance.json", "signed": true}}
```

`generated` is true when the agent that produced the result made at least one model call that answered. It is false
for what code calculated, looked up or rendered, and for the placeholder text of this layer's offline stand-in.
`source_type` is IPTC's term for media created with generative AI. A result that came from an outside tool or agent
([OUTSIDE.md](OUTSIDE.md)) carries `"outside": true`: what wrote it is for whoever runs that to say.

The portal shows the same as an **AI-generated** chip on the result.

### Every run keeps a signed list of its files

`runs/<run id>/provenance.json` (`GET /runs/{id}/provenance`) lists each file the run produced: its SHA-256, its size,
the agent that made it, whether a model wrote it and with which models, and when. The list is time-stamped and signed
with the key that signs this layer's agent card (ES256, over the list's canonical JSON). The public key is at
`/.well-known/jwks.json`, and with `CAF_PUBLIC_URL` set the signature's header says so. The answer's `check` says
whether the signature holds and whether each file is still what it was. Without `CAF_SECRET_KEY` there is no key: the
list is kept unsigned and says so.

### A file can be checked by its hash

```bash
caf governance check runs/c-acme-.../email_creation/email.html     # or a SHA-256
```

`POST /provenance/check` with `{"sha256": "..."}` answers the same: an account from its own runs, the operator from
every run kept here. It is an exact match. A file that was edited since, even by one character, has another hash and
is not found, and so is a file whose run's records retention has removed.

### A visible line, where you ask for one

Nothing visible is added unless a label is set. An account's policy (or the server's `.env`) sets it:

```yaml
disclosure:
  label: Generated with AI          # the line; none while unset
  show: [published, files]          # where it is put
  responsible: Dana Whitfield, Head of Content   # who holds editorial responsibility; recorded, not enforced
  # mark: false                     # switch the machine-readable marking off for this account (on by default)
```

| `show` | Where the line goes |
|---|---|
| `published` | At the end of what an agent proposes to publish: an e-mail (`esp.export`: its HTML, its text and its MJML), a page or a translation (`cms.publish`: its body), a press release (`newswire.distribute`: its body). It is put in **before** the action is held, so what a person approves is what goes out |
| `files` | At the end of the text files a model wrote (`.md`, `.html`, `.txt`, `.mjml`). Their hashes in the run's list are of the files with the line |

The line is put only on what a model wrote. Data files (CSV, JSON, spreadsheets), charts and what code calculated are
never labelled. The server's own default is `CAF_AI_LABEL` and `CAF_AI_LABEL_ON` (`published`, `files` or both);
`CAF_AI_MARK=false` switches the marking off for accounts that do not set their own.

## The report

```bash
caf governance report                                   # the whole installation, the last 30 days
caf governance report --account acme --since 2026-10-01 --until 2026-10-31 --out acme-october.md
caf governance report --json
```

`GET /shop/admin/api/governance` (the operator's; `?account=`, `?since=`, `?until=`, `?format=markdown`) gives the same.
It reads the layer's records and settings, calls no model and estimates nothing:

| Part | What it holds |
|---|---|
| The agents | Every agent as an inventory line: what it is for, what its result rests on (code, a model, both), the systems it reaches, the actions it can propose, and that those wait for a person. For an account: the agents it can use |
| How the installation is set | Who can get in, whether held actions wait, whether a caller can skip the wait, whether the audit log's chain is whole, how long run records are kept, the cap on one run's spend, what is said of AI-written content, where traces go, the model provider |
| The account | Its policy version, who is expected to decide held actions, who holds editorial responsibility, its disclosure settings, its retention, what is masked before a model sees it |
| What happened | Agent runs and how they ended, model calls, tokens and metered cost, every decision on a held action by who took it (a person signed in, an account's key, the operator), and how many actions were carried out with nobody deciding |

What it cannot say is at its end, in the report itself: it does not know what a person looked at before approving, what
a model provider or an outside agent did with what it was sent, or anything about runs that retention has removed.

## The EU AI Act's transparency article (Article 50)

Article 50 has applied since 2 August 2026. The Digital Omnibus on AI (Regulation (EU) 2026/1744, in force since
27 July 2026) left it in place and gave providers of generative systems that were already on the market before that
date until 2 December 2026 for the marking in paragraph 2. The Commission adopted guidelines on the article on
20 July 2026 and published a voluntary Code of Practice on marking and labelling of AI-generated content on
10 June 2026. Breaches can be fined up to EUR 15 million or 3% of worldwide turnover (Article 99(4)).

In the Act's words a **provider** places a system on the market or puts it into service under its own name, and a
**deployer** uses it. Which of these you are for this layer depends on how you offer and use it.

| Paragraph | Who | What it asks | What the layer gives you | What stays with you |
|---|---|---|---|---|
| 50(1) | Provider | People who interact directly with an AI system are told so, unless it is obvious | The portal calls its agents agents and marks a model-written result as AI-generated. The agent card and the MCP tool list describe agents to the systems that call them | Any surface of your own that puts these agents in front of people: a chat widget, a customer-facing page |
| 50(2) | Provider | Synthetic text, audio, image or video is marked in a machine-readable format and can be detected as artificially generated. Not for assistive editing that does not substantially alter the input | `provenance.ai` on every result, the signed list of every run's files, and the check by hash. This layer generates text only; its charts are drawn by code from data | **Marking inside the text itself.** Nothing is hidden in the words: the layer does not control how a model picks them. The Code of Practice treats a watermark as the mark for free-form text above 200 tokens; that is the model provider's layer, so ask yours what its models mark. A copy of the text that leaves without its result or its list carries no mark |
| 50(3) | Deployer | People exposed to emotion recognition or biometric categorisation are told | Nothing: no agent here does either | |
| 50(4) | Deployer | Deepfakes are disclosed. Text published to inform the public on matters of public interest is disclosed as AI-generated, unless it went through human review or editorial control and somebody holds editorial responsibility | The visible line (`disclosure.label`, `show: [published]`). Publishing actions wait for a person, and the approvals ledger records who decided and when. `disclosure.responsible` records who holds editorial responsibility, and the report shows it | Deciding whether a text is of that kind, and whether your review is one. The layer records that somebody approved, not what they read. The EU's icons are not built in: the line is text |
| 50(5) | Both | The information is given clearly, at the latest at the first interaction or exposure | The line is put at the end of the content | Where your channel shows it. A line at the end of an e-mail is not at first exposure if your template puts a hero image first |

What the Code of Practice asks of providers beyond this, and the layer does not do: a second layer of marking where one
is not enough, a detection service others can query (the check here is by exact hash, for the operator and the
account), and interoperability of detection (due 2 February 2027 under the Code).

## ISO/IEC 42001

ISO/IEC 42001:2023 is a management system standard: most of it is about your organisation (a policy, roles, impact
assessments, reviews), which no software provides. Its Annex A has 38 controls in nine areas. This is where the layer
has something to show for one. Control titles are abbreviated; check them against the standard.

| Area | Controls | What the layer gives you as evidence |
|---|---|---|
| A.2 Policies | A.2.2 to A.2.4 | Nothing: the policy is yours. An account's policy file is where its rules for agents are written down and versioned ([CUSTOMER_INTEGRATION.md](CUSTOMER_INTEGRATION.md)) |
| A.3 Organisation | A.3.2 roles, A.3.3 reporting of concerns | Roles on the layer (operator admin and viewer; an account's owner, approver, member, viewer) and who holds each ([IDENTITY.md](IDENTITY.md)). Reporting concerns is a process of yours |
| A.4 Resources | A.4.2 to A.4.6 | The inventory in the governance report (A.4.2); which models serve which step ([MODEL_ROUTING.md](MODEL_ROUTING.md)); which systems each agent reaches ([CONNECTORS.md](CONNECTORS.md)) |
| A.5 Impact assessment | A.5.2 to A.5.5 | Nothing: the assessments are yours. The inventory says, per agent, what it does, what it reaches and what it can propose, which is what an assessment starts from |
| A.6 Life cycle | A.6.2.4 verification and validation | The certification battery and the evaluation on reference cases ([AGENT_QUALITY.md](AGENT_QUALITY.md), [AGENT_EVALUATION.md](AGENT_EVALUATION.md)) |
| | A.6.2.5 deployment, A.6.2.6 operation and monitoring | Flows are published and versioned; health probes ([LIVENESS.md](LIVENESS.md)); spend marks ([SPEND.md](SPEND.md)); telling people ([AUTOMATION.md](AUTOMATION.md)); traces ([TELEMETRY.md](TELEMETRY.md)) |
| | A.6.2.7 technical documentation | Each agent's page: its contract, inputs, what it rests on, its checks |
| | A.6.2.8 event logs | Each run's record; the audit log, chained so that a change shows; the approvals ledger |
| A.7 Data | A.7.2 to A.7.6 | No model is trained here. What is kept, where and for how long, export and erasure ([DATA.md](DATA.md)); masking before a model sees text; a result says when it rests on demo data and whose system each figure came from |
| A.8 Information for interested parties | A.8.2 information for users | What a result rests on, its checks, its degraded reasons, and whether a model wrote it |
| | A.8.3 to A.8.5 | Incidents and external reporting are yours. Failed runs and spend marks reach the people you name ([AUTOMATION.md](AUTOMATION.md)) |
| A.9 Use | A.9.2 to A.9.4 | Held actions and who may decide them; untrusted content is kept apart from instructions ([AGENT_SAFETY.md](AGENT_SAFETY.md)); an agent proposes only the actions it declares |
| A.10 Third parties | A.10.2 to A.10.4 | Which model provider serves an account and what the account agreed with it (`data.provider_training`); outside tools and agents and what is sent to them ([OUTSIDE.md](OUTSIDE.md)); per-account separation ([CUSTOMER_INTEGRATION.md](CUSTOMER_INTEGRATION.md)) |

The standard's clauses 4 to 10 (context, leadership, planning, support, operation, performance evaluation, improvement)
are your management system. The report is input to two of them: monitoring (9.1) and the management review (9.3).

## Not built

* **A watermark in text.** See 50(2) above.
* **Content credentials (C2PA) and marks inside file formats.** The list sits beside the files, not inside them.
* **The EU's icons.** The visible line is text you choose.
* **A public detection service.** The check by hash is for the operator and for an account's own runs.
* **A record of what an approver read.** The ledger says who decided what and when.
* **An account's own view of the report.** The operator produces it: `caf governance report --account ...`.
* **Classification.** Nothing here says whether a use is high-risk or prohibited.

The code is `src/caf/core/disclosure.py` (the marking, the list, the line) and `src/caf/governance.py` (the report).
`tests/test_governance.py` holds them to the above.
