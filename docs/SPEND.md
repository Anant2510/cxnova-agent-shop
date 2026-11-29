# Spend: caps in money, alerts, and what a run that worked cost

Tokens are what a provider counts. Money is what somebody pays. The layer prices every model call as it happens (the
price table is `llm.pricing` in `config/settings.yaml`), so it can hold a limit people can reason about: an amount.

| Limit | Where it is set | What happens at the limit |
|---|---|---|
| One run, for a customer | `limits.spend_per_run` in the customer's policy | The run stops calling the model |
| One run, for every run on the server | `llm.spend_per_run` in `config/settings.yaml`, or `CAF_SPEND_PER_RUN` | The same. With both set, the lower one holds |
| A customer's month | `limits.spend_per_month` in the policy | No run starts (HTTP 429, with the amounts), and a run under way stops calling the model |
| Marks on the way | `limits.alert_at`, shares of the month's cap (default `[0.8, 1.0]`) | The account is told, once a month per mark |

The amounts are in the price table's currency (`llm.pricing.currency`, `USD` as shipped). A month is a calendar month
in UTC. Nothing is capped unless a cap is set: 0 or absent means none.

```yaml
# a customer's policy (admin console → customer → Policy, or caf shop policy <customer> --file file.yaml)
limits:
  runs_per_day: 500
  spend_per_month: 400
  spend_per_run: 5
  alert_at: [0.5, 0.8, 1.0]
```

```bash
CAF_SPEND_PER_RUN=5          # .env: no run on this server spends more than 5 on model calls
```

## What "stops calling the model" means

The model client asks before every call whether the run may still spend. Once the run has spent its cap, the call is
not made and nothing is billed for it.

* **The call that takes a run past its cap is its last.** A cap is kept to within one call and its repair attempt,
  plus the calls already under way in parallel steps. If a run must never pass an amount, set the cap one call below
  it.
* **A refused call is a failed model call like any other.** An agent with a method of its own falls back on it and
  says so (`degraded`, with the cap as the reason). A step that needs the model fails, and its error names the cap:
  `this run has spent $1.20 on model calls and its cap is $1.00 (spend_per_run): no further model call is made`.
* **The steps after it still run.** Each asks, is refused at once, and ends the same way. A calculating agent in the
  same flow (links, QR codes, a propensity score) is not affected: it spends nothing.
* **A run that is taken up again** after an approval or a restart counts what it had on the meter before.

## What the cap does not see

* **A model the price table does not know** has no cost to count, so a run on it is not capped. Its result says
  `unpriced`. Put the model in `llm.pricing.models` and it is.
* **The figures are this layer's arithmetic**, from the tokens a provider reports at the prices in the table. The
  shipped prices are each family's published list prices. Put your contract's rates there. The provider's invoice is
  the provider's.
* **A run counts against the month when its steps are metered**, which is when they settle. Several runs started in
  the same minute near the end of a month's cap can each start, and together pass it by what they spend before the
  first is metered. The cap per run bounds each of them.
* **`caf agents evaluate --live` has its own cap** (`--max-usd`), firmer than this one: it refuses a call that could
  pass the cap, before making it ([AGENT_EVALUATION.md](AGENT_EVALUATION.md)).

## Alerts

When a metered run takes an account past a mark of its month's cap, the layer records it once: on the account
(`budget.alerts` in `GET /shop/me` and `/shop/me/usage`), in the audit log (`spend.alert`, under the name "the
meter"), and across accounts for the operator (`alerts` in `GET /shop/admin/api/overview`).

People see it as one line, the same on three screens: the customer's account page, the portal's overview, and the
operator's console (customer → Usage). It turns amber at 80% of the cap and red once the cap is reached.

```
Budget. $312.40 of $400.00 spent on model calls this month (78%). One run stops calling the model at $5.00.
Passed 50% on Nov 12.
```

`caf shop usage <customer>` prints the same.

## What a run that worked cost

A total says what was spent. It does not say what the spend bought. Two figures do:

* **Per agent** (`cost_per_ok_run` on every line of `usage_summary`, the usage tab, `caf shop usage`): everything
  spent on the agent in the month, the runs that failed included, divided by the runs that worked. A run worked when
  it ended `ok`, `degraded` or `needs_approval`: an agent that wrote its post and now waits for a person to publish
  it has done its work.
* **Per flow** (`cost_per_completed_usd` in `/runs/stats`, on each of `top_flows` and in `totals`; the portal's
  overview): what the runs that ended cost, the failed ones included, divided by the runs that completed. A run still
  open (running, or waiting for an approval) has not said how it ends, so its spend waits with it.

An agent that fails one run in three costs half as much again per result as its average run suggests. That is the
number to compare two models on, or two versions of a prompt.

The code is `src/caf/core/budget.py` (the cap), `src/caf/core/llm.py` (`_afford`), `src/caf/shop/service.py`
(`check_limits`, `budget_for`, `budget_view`, `mark_spend`) and `src/caf/shop/store.py` (`month_cost`, `alerts`).
`tests/test_spend.py` covers it without a live call.
