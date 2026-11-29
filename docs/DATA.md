# Data: what is kept, for how long, and how it leaves

The layer runs on one server and keeps what it knows in two SQLite files and two folders. This page says what is in
them, how long it stays, and how an operator gets it out or removes it.

```bash
caf data where                                  # what is kept, where, how much, and for how long
caf data prune                                  # what retention would remove now (add --yes to remove it)
caf data export acme acme.zip                   # everything held about one account, as one archive
caf data erase acme                             # what erasing the account would remove (add --yes to erase it)
caf data backup D:\backups                      # a consistent copy, safe to take while the service runs
```

## What is kept where

`<data>` is `CAF_DATA_DIR` (default `data/`), `<runs>` is `CAF_RUNS_DIR` (default `runs/`).

| What | Where | Can hold personal data | Kept | Removed by |
|---|---|---|---|---|
| Accounts, their policies, subscriptions, keys | `<data>/shop.db` | A contact's name and address. A policy's credentials are encrypted with `CAF_SECRET_KEY`; a key is kept as a hash, never as itself | Until the account is erased | `caf data erase` |
| People who sign in, and their sessions | `<data>/shop.db` | Name, e-mail, role, last sign-in, the address a session came from | Until the person is removed | Removing the person (People), or erasing the account |
| The usage meter | `<data>/shop.db` | No content: account, agent, outcome, tokens, cost, time | Kept | Erasing the account (`--keep-usage` leaves it) |
| The audit log | `<data>/shop.db` | Who did what, from which address | Kept | Not removable: see below |
| The run index, each run's state, decisions on held actions | `<data>/orchestrator.db` | Whatever a run was given and produced; who decided | `keep_runs_days` (30) after a run ends, or sooner by retention | Retention, erasure |
| A run's files: its trace, what its agents produced, and the signed list of those files ([GOVERNANCE.md](GOVERNANCE.md)) | `<runs>/<run id>/` | Whatever the agents wrote | **For good, unless a retention is set** | Retention, erasure |
| What an account's agents keep between runs (a quote bank, cached evidence, locally written exports and tasks) | `<runs>/_customers/<id>/` | Whatever they kept | Until the account is erased | Erasure |
| An account's workspace (estate, brand voice, skills) | `<data>/workspaces/<id>.json` | What the account wrote there | Until replaced or erased | `caf shop workspace <id> --clear`, erasure |
| An account's cases in DocuInsights | `<data>/docuinsights/c-<id>/` | The documents of each case | Until erased | Erasure |
| Evaluation results | `<data>/evaluations/` | None: reference cases | Kept | By hand |

Not on this server, and so not reached by anything here: what a **model provider** keeps of the prompts it was sent
(its contract decides: ask for zero retention), what an agent wrote into a **customer's own systems** after an
approval, a **backup** taken earlier, and an **export** that was handed to somebody. When runs are sent as
OpenTelemetry traces ([TELEMETRY.md](TELEMETRY.md)), your **observability tool** holds each run's names, counts and
timings under the account's id, with no content: erasing an account here does not remove them there.

## Retention

A run's files are kept for good unless somebody says otherwise. Two places can say:

| | Setting | Applies to |
|---|---|---|
| The account | `data.keep_run_records_days` in its policy | That account's runs |
| The server | `orchestrator.keep_files_days` in `config/settings.yaml`, or `CAF_KEEP_RUN_FILES_DAYS` | Every run of an account whose policy does not say, and the operator's own runs |

When a run is past its days, three things go together: its folder, its place in the run index (with its state and
the decisions on it), and the record of whose run it was. Its lines on the usage meter and in the audit log stay.

* It happens **when the service starts, and once a day while it is up**. `caf data prune` shows what would go now and
  removes nothing; `caf data prune --yes` removes it; `--older-than 60` uses one number this once, whatever the
  settings say; `--customer acme` keeps to one account.
* **A run that is still open is never removed**, however old: one that is running, queued, waiting for an approval,
  or cut off and continuable. Decide its held action and its days start to matter.
* Each removal is in the audit log (`runs.pruned`, by `retention`), with how many runs and after how many days.
* The account sees its own number on its account page ("Runs kept").

`keep_run_records_days` was in the policy before this was built, and nothing acted on it. It is acted on now. If a
policy on your server names a number of days, runs older than that go at the next start. `caf data prune` (without
`--yes`) shows them first.

## Export

`caf data export <account> <file.zip or folder>` writes everything held about one account:

```
README.txt       what is in the archive
account.json     the account, its policy (credentials masked), subscriptions, keys (id, label, dates), people, retention
usage.jsonl      every metered run
alerts.jsonl     the marks of the monthly spend cap it passed
audit.jsonl      what was changed on the account and decided on its runs, and by whom
runs.jsonl       the run index: goal, status, steps, cost
runs/<id>/       each run's trace and what its agents produced
kept/            what its agents kept between runs, and what its connectors wrote locally
workspace.json   its own estate and skills
docuinsights/    its cases, knowledge and ledger in the DocuInsights workbench
```

No key and no credential is in it: a key exists here only as a hash, and a policy's credentials are masked. The
archive holds the account's content, so treat it as you treat that content. The export is in the audit log
(`account.exported`).

## Erasure

`caf data erase <account>` says what would be removed. `caf data erase <account> --yes` removes it: the account's run
folders, what its agents kept between runs, its workspace, its cases in DocuInsights, its runs in the index, its
people and their sessions, its keys, subscriptions and alerts, its lines on the usage meter, and the account itself.
Its key stops working at once. **It cannot be undone.** Export first if anything in it may be needed.

* `--keep-usage` leaves the lines on the usage meter: counts and cost by agent under the account's id, with no
  content. That is what an invoice rests on.
* **The audit log keeps its entries on the account** and gains one that says it was erased. The log proves that it
  was not tampered with by chaining each entry to the one before, so an entry cannot leave it. Those entries name the
  people who acted (by e-mail) and where from. If that has to go too, the whole log has to, by removing the `audit`
  table with the service stopped; `caf shop audit --verify` then starts a new chain.
* **Erase with the service stopped, or restart it afterwards.** A running service can still hold an erased account's
  DocuInsights knowledge in memory.
* Anything that could not be removed (a file in use) is listed as left behind, and the command exits with 1.

To remove **one person** rather than an account: remove them under People. Their sign-in record and sessions go;
their name stays in the audit entries of what they did.

## Backup and restore

`caf data backup <folder>` makes `cxnova-backup-<time>/` there, while the service runs. Every SQLite file is copied
through SQLite's own backup, which gives a consistent state and not a file caught mid-write, and each copy is checked
(`check: ok`). Everything else is copied as it is. `backup.json` lists what was copied. `--no-runs` copies the
records without the run files.

**The keys in `.env` are not in a backup.** Keep them in a secret store. Without `CAF_SECRET_KEY`, the credentials in
a restored policy cannot be read and have to be entered again.

To restore: stop the service, put `data/` and `runs/` from the backup in place of the ones on the server, start the
service. Try this once on another machine before you need it.

A backup holds what was there when it was taken, erased accounts included. Keep backups no longer than the longest
retention you promised, and say so in what you tell customers.

## What this gives you under GDPR and India's DPDP Act, and what it does not

This is a description of the tool, not legal advice. Who is the controller and who the processor (in the DPDP Act:
the Data Fiduciary and the Data Processor) depends on the deployment. In the usual one, a customer decides what its
agents process and Coforge runs the layer for it.

| Duty | What the layer gives you | What is left to you |
|---|---|---|
| A copy of the data (GDPR Art. 15 and 20; DPDP Act s. 11) | `caf data export` for an account | **A named person inside the content.** The layer has no index of the people who appear in what agents read or wrote. To answer one person's request, search the account's export |
| Erasure (GDPR Art. 17; DPDP Act s. 12 and s. 8(7)) | `caf data erase` for an account; removing a person who signs in | The audit log's entries; backups; what the model provider and the account's own systems hold |
| Keeping data no longer than needed (GDPR Art. 5(1)(e); DPDP Act s. 8(7)) | Retention per account and per server, applied daily | Choosing the numbers, and the age of your backups |
| Security (GDPR Art. 32; DPDP Act s. 8(5)) | Credentials encrypted, keys hashed, sign-on with roles, an audit log that shows tampering, masking before the model (`data.mask_before_model`), each account's files apart | **Encryption of the disk.** Run files and the databases are not encrypted by the layer: turn on BitLocker or Azure Disk Encryption on the VM. TLS in front of the service |
| Knowing where data goes (GDPR Art. 28 and Chapter V) | The policy names the model provider and region; run modes 2 and 3 keep the model, or the whole layer, in the customer's own cloud | The contracts with the model provider and with each customer |
| A breach (GDPR Art. 33; DPDP Act s. 8(6)) | The audit log and the run records say what was accessed and changed | Noticing it, and telling the authority and the people concerned in time |
| A record of processing (GDPR Art. 30) | This page describes the processing the layer does | Writing the record for your deployment |

On dates: the DPDP Rules, 2025 were notified on 13 November 2025. The duties of a Data Fiduciary and the rights of a
Data Principal (sections 3 to 17 of the Act, for the most part) come into force eighteen months after that, in May
2027. Confirm the dates and what applies to you with counsel.

`provider_training: forbidden` in a policy is a statement of what the account agreed with its model provider.
Nothing in the layer can enforce it: the provider's contract does.

## The footing this stands on

One server, SQLite, files on its disk. That is enough for a team's use and for demonstrations with real data, and it
is what the commands above are built for. It is not enough for a service many customers depend on at once:

* **One machine.** If it is down, the layer is down. There is no second node to take over, and SQLite is not shared
  between machines.
* **One writer at a time.** SQLite serialises writes. It holds for tens of concurrent runs; it is not the store for
  thousands.
* **Files on a local disk.** Run files are not in object storage, so they do not survive the loss of the disk except
  through a backup.

Moving the records to PostgreSQL and the files to object storage is the step that changes this. It is not built.

The code is `src/caf/shop/lifecycle.py`; `tests/test_lifecycle.py` covers retention, export, erasure and backup.
`.github/workflows/tests.yml` runs the whole suite on a clean machine when somebody starts it.
