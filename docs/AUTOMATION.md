# Where people work: telling them, and runs that start by themselves

A run that waits for an approval waits in the portal, and nobody is looking at the portal. A flow somebody has to
remember to start stops being run. This page covers both: the layer **tells people** where they are (a Teams channel,
e-mail, any system that takes a webhook), and it **starts runs by itself** on a schedule or when another system calls.

## Telling people

| What is told | When |
|---|---|
| `approval.waiting` | A run stops with actions that wait for a decision |
| `run.failed` | A run fails |
| `run.completed` | A run completes (off unless asked for) |
| `spend.alert` | An account's spend passes a mark of its monthly cap ([SPEND.md](SPEND.md)) |

**An account's channels** are the `notify` block of its policy (admin console → customer → Policy):

```yaml
notify:
  events: [approval.waiting, run.failed, spend.alert]      # the default
  email: [marketing-ops@customer.example]
  teams_webhook: https://prod-12.westeurope.logic.azure.com/workflows/...   # a Teams workflow's address
  webhook_url: https://hooks.customer.example/cxnova
  webhook_secret: a-long-random-string
actions:
  approvers: [dana@customer.example]       # an action that waits is also sent to them
```

`teams_webhook` and `webhook_secret` are credentials: they are stored encrypted and shown as `***`. An address has to
be `https` and public; one that points at this server or its network is refused when the policy is saved, and again
when it is called.

**The operator's channels** are in `.env`: `CAF_NOTIFY_EMAIL`, `CAF_TEAMS_WEBHOOK`, `CAF_NOTIFY_WEBHOOK` (with
`CAF_NOTIFY_WEBHOOK_SECRET`), and `CAF_NOTIFY_EVENTS` to choose what is told. They get the operator's own runs and every
account's spend alerts. An account's waiting action is the account's business and goes to the account only.

Each occasion is told once per channel. A message says what waits and links to the run in the portal
(`CAF_PUBLIC_URL` is where the link points, so set it to the address people use). **A message never carries a way to
approve.** A link that approves when it is opened is approved by the first mail scanner that opens it. The person
opens the portal, signs in, and decides under their own name.

```bash
caf shop notify acme --test         # a test message to every channel of the account, and what became of each
caf shop notify acme                # what the account was told lately, and whether it arrived
```

The admin console's **Automation** tab has the same: who is told, a "Send a test" button, and the last deliveries.
A delivery that fails is written down with the reason and never stops or fails a run.

### Teams

Make a workflow in the channel: **Workflows → "Post to a channel when a webhook request is received"**, and copy the
address it gives. That address is the credential. The older incoming webhooks (Office 365 connectors) were retired in
May 2026, so an address that starts with `https://<tenant>.webhook.office.com/` no longer works.

The message is an Adaptive Card with one button, which opens the run. Teams takes at most 28 KB per message and about
four a second; the layer keeps messages small and tries again when Teams says it is busy.

### E-mail

E-mail goes through your mail server: `CAF_SMTP_HOST`, `CAF_SMTP_PORT` (587), `CAF_SMTP_USER`, `CAF_SMTP_PASSWORD`,
`CAF_MAIL_FROM`, over STARTTLS. Exchange Online is retiring passwords for SMTP submission, so check
[Microsoft's timeline](https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835)
before pointing this at `smtp.office365.com`. Your organisation's relay, Azure Communication Services Email, Amazon
SES or SendGrid all give a host, a user and a password that work here.

### A webhook, and how to check it is ours

Each event is posted as JSON:

```json
{"event": "approval.waiting", "sent_at": 1795872767,
 "data": {"customer_id": "acme", "run_id": "c-acme-20261128-101500-abc123", "goal": "Write the launch e-mail",
          "actions": [{"kind": "esp.export", "summary": "Export 'Get flood-ready' to the ESP", "step": "email", "mandatory": false}]}}
```

With a `webhook_secret` the delivery carries `X-CXNova-Signature: t=<unix time>,v1=<hex>`, where `v1` is the
HMAC-SHA256 of `<t>.<body>` under the secret. Check it before you trust the body, and refuse one older than five
minutes:

```python
import hashlib, hmac, time

def ours(secret: str, header: str, body: bytes) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    fresh = abs(time.time() - int(parts["t"])) <= 300
    mac = hmac.new(secret.encode(), parts["t"].encode() + b"." + body, hashlib.sha256).hexdigest()
    return fresh and hmac.compare_digest(mac, parts["v1"])
```

## Runs that start by themselves

A trigger starts a flow or an agent for one account. The run is the account's like any other: its subscription,
policy, daily limit and spend caps apply, its steps are metered (surface `schedule` or `webhook`), and **what it
proposes still waits for a person**. A trigger never approves anything; the people concerned are told as above.

```bash
caf shop triggers acme                                   # the account's triggers, when each runs next, how the last one went
caf shop triggers acme --schedule "0 8 * * 1-5" --tz Asia/Kolkata --flow website_audit \
    --name "Morning audit" --input url=https://www.customer.example
caf shop triggers acme --webhook --flow campaign_launch --name "CMS published a page"
caf shop triggers acme --pause trg_0123456789abcdef      # --resume, --delete
```

The admin console's **Automation** tab does the same, and an account sees its own triggers on its account page.

### On a schedule

A schedule is a cron line of five fields, read in a time zone:

```
minute  hour  day-of-month  month  day-of-week
0       8     *             *      1-5            at 08:00, Monday to Friday
*/15    9-17  *             *      mon-fri        every quarter of an hour in working hours
0       7     1             *      *              at 07:00 on the first of each month
```

Lists (`1,15`), ranges (`1-5`), steps (`*/15`), month and weekday names, and `@hourly`, `@daily`, `@weekly`,
`@monthly` are accepted. When both day fields are restricted, a day that matches either one counts, as in cron. A
time the clock skips in spring does not happen that day; one it repeats in autumn happens once.

The time zone is an IANA name (`Asia/Kolkata`, `Europe/London`); without one a schedule is read in UTC. Windows has
no time zone data of its own: the `tzdata` package supplies it and is installed with the layer. On a server without
it, only UTC schedules can be made, and the refusal says so.

**The service runs the schedules**, looking about every twenty seconds, so a run starts within that of its time. A
schedule that came due while the service was down runs once when it is back, if it was due within the last day. An
older one is skipped, and the trigger says so. A paused schedule that is resumed starts from now, with nothing it
missed. A schedule that cannot start (the account is over its daily limit, the flow needs an input it was not given)
says why on the trigger and is tried again at its next time.

### When another system calls

A webhook trigger has an address and a secret. The secret is shown once, when the trigger is made:

```
POST https://<your address>/hooks/trg_0123456789abcdef
Authorization: Bearer whk_...
Content-Type: application/json

{"id": "evt-8841", "page": "/home-insurance", "inputs": {"url": "https://www.customer.example/home-insurance"}}
```

* The caller proves itself with the secret as a bearer token, or by signing the body with it
  (`X-CXNova-Signature`, the same scheme as above; a signed call older than five minutes is refused). Anything else
  gets one answer, 404, whatever was wrong.
* **What `inputs` holds becomes inputs of the run**, over the ones the trigger was made with. For a flow, the whole
  body is also the shared input `event`, which a step can bind (`${input.event.page}`). It is content from outside,
  and the agents treat it as material ([AGENT_SAFETY.md](AGENT_SAFETY.md)).
* **The same event sent twice starts one run.** The event's `id`, or an `Idempotency-Key` header, or else the body
  itself identifies it for two days; a repeat answers with the run the first one started.
* The answer is `202` with the run's id. Follow it with `GET /runs/{id}` under the account's key.
* A body over 256 kB is refused: send a reference to the content, not the content.

## What this does not do

* **Schedules run on one machine.** There is one service, and it runs them. If it is down for more than a day, what
  it missed is skipped.
* **No approval from a message.** It is a link to the portal on purpose (above).
* **Slack is not built in.** Slack's incoming webhooks take a different message; the signed webhook reaches Slack
  through a small relay, or ask for a Slack channel to be added.
* **A trigger passes inputs through as they come.** There is no mapping language between an event's fields and a
  flow's inputs beyond `inputs` and `${input.event...}`.

The code is `src/caf/notify.py` and `src/caf/shop/triggers.py`; `tests/test_automation.py` covers both without a
network or a mail server.
