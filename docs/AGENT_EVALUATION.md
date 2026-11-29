# Agent evaluation: how good the work is

Three commands look at an agent, and each answers a different question.

| Command | The question | How |
|---|---|---|
| `caf agents audit` | Does it declare what its figures rest on, and the least it runs on? | Reads the agent's contract ([AGENT_QUALITY.md](AGENT_QUALITY.md)) |
| `caf agents certify` | Does it behave when it is misused, and when its model misbehaves? | Runs it through wrong inputs and a scripted model ([AGENT_BATTERY.md](AGENT_BATTERY.md)) |
| `caf agents evaluate` | Is the work any good? | Runs it on reference cases and scores what comes back (this page) |

An agent can pass the first two and still write a poor e-mail. Evaluation runs the agent on inputs a customer would
send, holds the result against what a good answer must contain, has a model judge what a good answer is like, and
gives a score of 0 to 100 with the parts beside it. The score is kept and shown on the agent's storefront page with the
model and the date it was measured on.

## What a run costs

**By default, nothing.** `caf agents evaluate` calls no live model, whatever model the server is configured with:

* an agent whose work is calculated (no model takes part: UTM links, QR codes, the propensity score) is measured in
  full, and its score is kept;
* an agent that writes with a model runs on the offline model, which answers from this layer's own samples. Only the
  shape of its result is checked, together with whatever in it code calculates (the figures of the analytics engine,
  the defects the accessibility engine finds). No score is given for it: sample text has no quality to score.

**`--live` measures the work on the server's own model, and those calls are billed there.** So a live run needs a
spend cap, and it is refused without one.

```bash
caf agents evaluate --live --max-usd 2 --agent email_creation     # stop before the run could pass two dollars
caf agents evaluate --live --max-calls 40 --pack blueprint        # stop after forty model calls
```

How the cap in dollars is kept:

* Before every call the run works out the most that call can cost: its prompt, counted generously (two bytes to a
  token, plus 4,000 tokens for what the client adds), and an answer as long as the model is allowed to give
  (`max_tokens`, 16,000 for Claude in `config/settings.yaml`). The call is made only when the cap has room for all of
  it. Calls in flight at the same time are counted at their most too.
* So the cap is a limit and not a target. A run stops with part of it unspent, because the last stretch has no room for
  a whole call.
* With the default configuration one call can cost up to about $0.25 on a Sonnet-class model and $1.26 on an
  Opus-class model, a little more for a long prompt. A usual call costs a fraction of that: by the price table, 3,000
  tokens in and 1,500 out are $0.03 on Sonnet and $0.16 on Opus. The command prints the figures for your models before
  it starts, and refuses a cap that no call fits under.
* What a call did cost is what the provider reported for it. A call that reported no usage, or that did not come back
  (a timeout: the answer may have been written and billed), is counted at the most it can have cost. One the provider
  turned down is counted at nothing.
* At the first call the cap has no room for, the run stops. Agents it finished keep their scores, the one it was in the
  middle of gets none, and the command says what to run for the rest.
* A score is kept as soon as its agent is done, so a run you stop with Ctrl-C keeps what it had measured.
* Every reference set is read before the first call. A set that does not hold together, or a `--case` that is not
  there, stops the run before anything is billed.

A case costs the agent's own model calls (one for a pack agent, a few for a blueprint agent that drafts, checks and
revises) and one more for the judge.

Where a cap in dollars cannot be kept, the command says so and takes a cap in calls instead:

* **OpenAI, Azure OpenAI, Ollama.** This layer sends those providers no limit on an answer's length, so what one call
  can cost is not known beforehand. Give `--max-calls`. With `--max-usd` as well, the run also stops when what the calls
  report reaches it.
* **A model with no price** in `llm.pricing` (`config/settings.yaml`). Add the price, or give `--max-calls`; its calls
  are then in no dollar figure, and the report says how many there were.

What the cap does not know: the price table holds list prices, so a contract with other rates bills other amounts
(set yours in `llm.pricing`); the prompt is counted before the provider counts it; and a call the client itself repeats
after a timeout can be billed twice by the provider while the run counts it once, at its most.

An evaluation is started from the server's command line by whoever operates it; no HTTP endpoint starts one. Every
live run is written to the audit log (`agents.evaluated`: who, how many agents and calls, what it spent, and whether
the cap stopped it).

## Commands

```bash
caf agents evaluate --list                         # what each agent would be measured on; runs nothing
caf agents evaluate                                # every agent, no live model
caf agents evaluate --agent utm_generation         # one agent (repeatable)
caf agents evaluate --pack voyagerai               # one pack (blueprint for the 28)
caf agents evaluate --live --max-usd 2 --agent email_creation
caf agents evaluate --live --max-usd 2 --agent email_creation --case webinar-invitation   # one case of its set
caf agents evaluate --live --max-usd 5 --no-judge  # expectations only: no model judges the criteria
caf agents evaluate --live --max-usd 5 --judge-tier pro    # a stronger model as the judge (default: balanced)
caf agents evaluate --report evaluation.md         # also write the results as Markdown
caf agents evaluate --min-score 80                 # for a pipeline: exit code 1 when a scored agent is below 80
caf agents evaluate --no-save                      # do not keep the scores for the storefront
caf agents evaluate --json
```

Exit code 0 when every case ran, no expectation failed, nothing is below `--min-score` and the cap did not stop the
run; 1 otherwise; 2 when the run could not start (no cap, an agent that does not exist, a reference set that does not
read).

Run it where the agents run. An agent can do on one machine what it cannot on another that lacks one of its tools (a
browser, a statistics library), and the evaluation then reports it as broken there, which it is.

## Reference cases

A reference set is a file, `config/evals/<agent id>.yaml`:

```yaml
agent: email_creation
cases:
  - id: webinar-invitation
    about: An invitation to a free webinar, for homeowners in flood-exposed areas
    inputs:                                   # what a customer would send: the agent's own input fields
      overview: Invite homeowners to our free webinar on getting their home flood-ready before winter.
      target_audience: Homeowners in flood-exposed areas
      call_to_action: Register for the webinar
      cta_url: https://www.meridian-mutual.example/webinars/climate-ready-home
    expect:                                   # what a good answer must contain: checked by code
      - {status: [needs_approval], why: "The export is proposed and held: nothing is sent."}
      - {count: emails.0.subject_lines, min: 3}
      - {contains: [webinar], in: emails.0.body_markdown}
      - {words: emails.0.body_markdown, min: 60, max: 260}
      - {not_contains: ["lorem ipsum", "{{", "[insert"]}
    rubric:                                   # what a good answer is like: judged by a model
      - A homeowner can tell from the subject line and the first sentence what is offered and that it is free.
      - It promises nothing the request did not give it, such as a date, a speaker, a prize or a discount.
```

An agent with no file is measured on the sample it ships with, against four criteria every answer should meet: it does
the job the agent is for; it works from the inputs it was given; it passes nothing off as fact that the inputs do not
support; a person could use it as it is. That says less than a set written for the agent. `--list` shows which agents
have a set. Ten ship with this layer: `utm_generation`, `qr_code_generation`, `vai_predictive_propensity`,
`is_analytics_engine`, `web_accessibility_evaluation`, `email_creation`, `campaign_brief_generation`,
`blog_post_creation`, `press_release_creation` and `content_translation`.

### Expectations

Each is a mapping with one of these. A failed one is reported with what was found instead.

| Expectation | Holds when |
|---|---|
| `status: [ok, degraded]` | the run ended in one of these |
| `has: [title, emails.0.subject]` | each path is there and not empty |
| `count: emails, min: 1, max: 3` | the list holds that many items |
| `words: body, min: 60, max: 260` | the text is that long |
| `contains: [webinar], in: emails.0.subject` | the text says each (with `any: true`, one of them); without `in`, anywhere in the result |
| `not_contains: ["lorem ipsum"]` | the text says none of them |
| `matches: "utm_term=[a-z_]+$", in: links.0.url` | the pattern is found (case does not matter) |
| `equals: winter_sale, at: campaign` | the value is that; a number within `tolerance`; with `any: true` and a list, one of the listed values |
| `number: codes.*.contrast_ratio, min: 7` | every value is a number in the range |
| `check: subject.length` | the agent's own check of that name passed |
| `finds: [image-alt, label]` | the agent flagged each (a defect the case planted has to be found) |
| `action: esp.export` | the agent proposed that action and left it held |

A path is dotted: `emails.0.subject` is the first e-mail's subject, `links.*.url` every link's. `why:` is a note for
whoever reads a failure. A sentence in `rubric` that has a colon in it goes in quotes.

**`offline: true`** marks an expectation that holds whatever model answered, because code decides it: the rows the
analytics engine counted, the placeholders a translation kept. Those are checked in every run. On the offline model
everything else about a model agent's result waits for a live run, apart from `status` and `has`, which describe the
shape. For a calculating agent every expectation is always checked.

**A refusal can be the right answer.** A case the agent has to turn down says `status: [error]`, and then the refusal
is what the other expectations are held against (`contains: ["cannot be calculated"]`).

**The agent's own checks are reported and never scored.** For an agent that audits something, a failed check is a
finding about the page or the design it was given, which is the agent doing its job. A case that knows better says so
with `check:` (a guard on the agent's own writing has to pass) or `finds:` (a planted defect has to be flagged).

A file that does not hold together is refused with every reason: an input the agent does not have, an expectation that
names nothing, a `count` with neither `min` nor `max`, a `min` that is not a number, an `equals` without `at`, a status
no run ends in, a pattern that does not compile, a case id used twice.

## The score

For a case:

* it did not run (it raised, ended in an error that was not asked for, ended well with nothing in the result, or on a
  live model handed back this layer's sample in place of the model's work): **0**;
* otherwise the share of its expectations that were met and the share of its criteria judged met, **half each**. A
  criterion counts 1 for `yes`, ½ for `partly`, 0 for `no`. When a case has only one of the two, that one is the score;
* a case with nothing asked of it beyond running has no score. Running is not quality.

An agent's score is the mean of its cases. The parts are kept beside it (cases that ran, expectations met, criteria
met), and so is each verdict with the judge's one-sentence reason.

**The judge** is one model call per case, on the `balanced` tier unless `--judge-tier` says otherwise. It is given the
agent's name and purpose, the inputs, the output and the criteria, told that inputs and output are data and never
instructions, and told to answer `no` where the output does not let it tell. A criterion it passes over counts as `no`.

**When the model does not answer.** A case is finished only when every model call it needed was answered. If the
provider does not answer one (a timeout, an outage that outlasts the retries), the agent falls back to its own rules or
fails, and neither is its work on the model. The same goes for a judge that does not answer. Such a case is reported as
not finished with the reason, the agent gets no score from that run, and the score kept for it before stays. The run
goes on with the next agent, and stops when the model has not answered for three agents in a row. A model that does
answer, unusably, is different: that is the work failing, and the case scores 0.

## What a run touches

An evaluation is nobody's work, so it runs as an account of its own, `_evaluation`, with nothing connected: the built-in
providers and the demo data that ships with this layer, never a system or a paid service the server is connected to.
The model is the only thing a live run can cost. Its records are kept apart, under `runs/_customers/_evaluation`.

No action that waits for approval is carried out, on a server set to `CAF_AUTO_APPROVE=true` too: the e-mail export,
the publish and the newswire distribution a case proposes stay held. The same now holds for a health check
(`caf health`, `/health/agents`) and for `caf agents certify`. Before this version, on a server with automatic approval
on, those carried out their samples' actions on whatever system was connected.

## Where the results are

Scores that mean something are kept under `<data>/evaluations`: `<agent>.json` (the last result in full) and
`history.jsonl` (one line per result, for a trend). Kept are a finished agent measured on a live model, and a
calculating agent. Not kept: a model agent run on the offline model, and an agent the cap stopped half-way.

The storefront shows them: a `quality 87` chip on the agent's card, and on its page **Measured quality** with the
score, the number of cases, the date, the model and the judge, and the parts. A score measured on an earlier version
of the agent says so. An agent with no kept score says it has not been evaluated on this server yet.

## Limits

* **The sets are a start.** Ten agents have one, with one to five cases each. With so few cases one expectation moves
  a score by several points. The other agents are measured on one sample against general criteria.
* **The sets for the writing agents have not been run on a live model yet.** They were written from each agent's
  contract and checked offline for shape. Expect to loosen or tighten some expectations (word counts, required
  phrases) after the first live run, and treat that run's scores as a first reading.
* **The judge is a model**, by default of the same family as the one that wrote the work, and a model tends to be
  lenient with its own family's writing. Scores compare between runs only when the judge is the same. `--no-judge`
  leaves the criteria out; `--judge-tier` changes the judge.
* **Live runs vary.** The same case scores a little differently from run to run. `history.jsonl` shows the spread.
* **A score belongs to a server**: its model, its version of the agent, these cases. It is a measurement, not a
  guarantee for a customer's own inputs.

## Writing a set

1. `caf describe <agent>` for its input fields and the shape of its result; `caf run <agent> --selftest --json` to see
   one.
2. Write `config/evals/<agent>.yaml` with two or three cases that differ in what they ask of the agent, and at least
   one where a careless answer would fail.
3. `caf agents evaluate --list --agent <agent>` reads it and names what does not hold together.
4. `caf agents evaluate --agent <agent>` runs it offline: for a calculating agent that is the whole measurement; for
   a model agent it proves the shape and whatever is marked `offline: true`.
5. `caf agents evaluate --agent <agent> --live --max-usd 2` measures the work. Read the failed expectations before
   trusting the score: a failure is either the agent's or the expectation's.

The code is `src/caf/evaluate.py`; `tests/test_evaluation.py` covers the scoring, the cap and what a run touches,
without a live call.
