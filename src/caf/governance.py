"""What an auditor asks for, from what the layer already records.

`report()` puts three things side by side, for one account or for the whole installation, over a period:

    register   every agent as an AI system inventory line: what it is for, whether a model writes any of its result, which
               systems it reaches, which actions it can propose, and that those wait for a person
    posture    how this installation is set: who can get in, whether held actions wait, whether the audit log is whole,
               how long records are kept, what is said of AI-written content, where traces go
    activity   what happened in the period: runs and how they ended, model use and cost, every decision on a held action
               by who took it (a person signed in, a key, the operator's token), and how many actions were carried out
               with nobody deciding

It reads; it changes nothing and calls no model. What it cannot know is left out and said so, not estimated: see
docs/GOVERNANCE.md for how the lines map to ISO/IEC 42001's Annex A and to the EU AI Act, and for what stays with you.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASIS = {"calculated": "calculated by code", "authored": "written by a model", "judgement": "a model's judgement",
         "measured": "measured from data", "executed": "done by the system it drives", "outside": "done outside this layer"}
KIND = {"deterministic": "no model: calculated by code", "llm": "a model writes the result", "hybrid": "code and a model"}


def _day(value: str | None, default: datetime, *, whole: bool = False) -> datetime:
    """A date (or a date and time) as given, in UTC. `whole`: a bare date means up to the end of that day."""
    if not value:
        return default
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"'{value}' is not a date: write it as YYYY-MM-DD") from exc
    if whole and len(str(value).strip()) == 10:
        parsed += timedelta(days=1) - timedelta(seconds=1)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------------------------------------ the register
def register(only: set[str] | None = None) -> list[dict[str, Any]]:
    """One line per agent this installation has (or per agent in `only`): the inventory of AI systems."""
    from .core import agents_in_registration_order

    rows = []
    for agent in agents_in_registration_order():
        s = agent.spec
        if only is not None and s.id not in only:
            continue
        bases = sorted({str(a.get("basis") or "") for a in s.actions if a.get("basis")})
        uses_model = s.kind.value != "deterministic"
        rows.append({
            "id": s.id, "name": s.name, "version": s.version, "pack": s.pack, "pack_name": s.pack_name, "category": s.category.value,
            "purpose": s.summary, "uses_model": uses_model, "how": KIND.get(s.kind.value, s.kind.value),
            "basis": bases,
            "model_tier": s.tier.value if uses_model else None,
            "systems": list(s.connectors), "actions": list(s.side_effects),
            "oversight": ("What it proposes waits for a person's approval" if s.side_effects else "It proposes no action: it changes nothing outside its own result"),
            "picked_by_itself": bool(s.auto_route)})
    return rows


# ------------------------------------------------------------------------------------------------ the posture
def posture(settings: Any = None, shop: Any = None) -> list[dict[str, Any]]:
    """How this installation is set, as lines of {item, state, detail}. `state` is 'yes', 'no' or 'n/a'; nothing here is
    a judgement, each line says what a setting is."""
    from .config import get_settings
    from .core import disclosure, telemetry
    from .shop import get_shop
    from .shop.lifecycle import server_days

    settings = settings or get_settings()
    shop = shop or get_shop(settings)
    people, chain = shop.identity.status(), shop.identity.verify()
    token = bool(os.environ.get("CAF_API_TOKEN") or (settings.security or {}).get("api_token"))
    said, traces = disclosure.normalise(settings.disclosure), telemetry.describe()
    days, cap = server_days(settings), settings.llm.run_cap()
    per_request = str((settings.approvals or {}).get("allow_request_auto_approve", "")).strip().lower() in ("1", "true", "yes", "on")

    def line(item: str, on: bool | None, detail: str) -> dict[str, Any]:
        return {"item": item, "state": "n/a" if on is None else ("yes" if on else "no"), "detail": detail}

    return [
        line("Callers are identified", token, "An operator token is set: every call presents it, a customer key, or a signed-in session"
             if token else "No operator token is set: calls from this machine are taken as the operator's (set CAF_API_TOKEN on a server)"),
        line("People sign in as themselves", bool(people["sso"]), f"Single sign-on with {people['provider']}" if people["sso"]
             else "Single sign-on is not set up: people use an account's key, so a decision is recorded against the key, not a person"),
        line("Actions wait for a person", not settings.auto_approve, "What an agent proposes (a publish, an export, a task) is held until somebody approves it"
             if not settings.auto_approve else "CAF_AUTO_APPROVE is on: what agents propose is carried out without a person, except what a safety check holds"),
        line("A caller cannot skip the wait", not per_request, "A request cannot ask for its own actions to be approved" if not per_request
             else "CAF_ALLOW_REQUEST_AUTO_APPROVE is on: a request can ask for its actions to be carried out without a person"),
        line("The audit log is whole", bool(chain["ok"]), f"{chain['entries']} entr{'y' if chain['entries'] == 1 else 'ies'}, each chained to the one before; "
             + ("the chain checks out" if chain["ok"] else f"broken at entry {chain['broken_at']}: {chain['problem']}")),
        line("Run records have an end date", bool(days), f"A run's files and records are removed after {days} days (accounts can set their own)" if days
             else "Kept for good unless an account's policy sets a retention (CAF_KEEP_RUN_FILES_DAYS)"),
        line("One run's model spend is capped", cap is not None, f"No run spends more than {cap:g} on model calls" if cap is not None
             else "No server-wide cap on one run (CAF_SPEND_PER_RUN); an account's policy can set one"),
        line("Results say what a model wrote", bool(said["mark"]), "Each result carries it for a machine to read, and each run keeps a list of its files with their hashes"
             if said["mark"] else "Marking is switched off (CAF_AI_MARK)"),
        line("That list is signed", bool(people["card_signing"]) if said["mark"] else None, f"Signed with this layer's key ({people['card_signing']}), public at /.well-known/jwks.json"
             if people["card_signing"] else "No signing key: set CAF_SECRET_KEY and the lists, like the agent card, are signed"),
        line("A visible line on AI-written content", bool(said["label"] and said["show"]), f"\"{said['label']}\" on: {', '.join(said['show'])}"
             if said["label"] and said["show"] else "None set for the server (CAF_AI_LABEL, CAF_AI_LABEL_ON); an account's policy can set its own"),
        line("Runs are sent to an observability tool", bool(traces["traces"]), f"As OpenTelemetry traces to {traces['to']}: names and counts, no content"
             if traces["traces"] else "Not sent (OTEL_EXPORTER_OTLP_ENDPOINT)"),
        line("Model provider", None, settings.llm.resolved_provider()),
    ]


# ------------------------------------------------------------------------------------------------ the activity
def _who(decided_by: str) -> str:
    by = str(decided_by or "").strip()
    if by in ("auto", ""):
        return "nobody: carried out by the server's setting" if by == "auto" else "not recorded"
    if by.startswith("user:"):
        return "a person, signed in"
    if by.startswith("key:"):
        return "an account's key"
    if by.startswith("cli"):
        return "the operator, at the command line"
    if by in ("operator-token", "admin", "local"):
        return "the operator's token"
    return "not recorded"


def _carried_out(settings: Any, shop: Any, a: str, b: str, account: str | None) -> tuple[int, int]:
    """The actions carried out in the period and how many of them failed, counted from the runs' own records (the
    `action.done` and `action.failed` lines of each run's trace). Checks of the layer (a health probe, a flow's test run)
    are not work and are not counted; a run whose records retention has removed cannot be."""
    from .core import telemetry

    runs_dir = Path(settings.runs_dir)
    if account:
        ids = shop.store.run_ids(account)
    else:
        ids = sorted(p.name for p in runs_dir.iterdir() if p.is_dir() and not p.name.startswith("_")) if runs_dir.is_dir() else []
    done = failed = 0
    for run_id in ids:
        if run_id.startswith(telemetry.CHECKS):
            continue
        try:
            lines = (runs_dir / run_id / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"action.' not in line:
                continue
            try:
                evt = json.loads(line)
            except ValueError:
                continue
            if a <= str(evt.get("ts") or "") <= b:
                done += int(evt.get("kind") == "action.done")
                failed += int(evt.get("kind") == "action.failed")
    return done, failed


def activity(settings: Any = None, shop: Any = None, *, since: str | None = None, until: str | None = None, account: str | None = None) -> dict[str, Any]:
    """What happened from `since` up to `until` (dates; the last 30 days when not given), for one account or all."""
    from .config import data_dir, get_settings
    from .shop import get_shop

    settings = settings or get_settings()
    shop = shop or get_shop(settings)
    end = _day(until, datetime.now(timezone.utc), whole=True)
    start = _day(since, end - timedelta(days=30))
    a, b = start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S") + "~"   # '~' sorts after every character a timestamp continues with
    where, params = "ts>=? AND ts<=?" + (" AND customer_id=?" if account else ""), [a, b] + ([account] if account else [])
    with shop.store._db() as db:
        runs = [dict(r) for r in db.execute(
            f"SELECT surface, status, COUNT(*) AS runs, SUM(llm_calls) AS llm_calls, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
            f"SUM(cost_usd) AS cost FROM usage WHERE {where} GROUP BY surface, status ORDER BY surface, status", params).fetchall()]
        agents = [dict(r) for r in db.execute(
            f"SELECT agent_id, COUNT(*) AS runs, SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS failed, SUM(llm_calls) AS llm_calls, "
            f"SUM(cost_usd) AS cost FROM usage WHERE {where} GROUP BY agent_id ORDER BY runs DESC, agent_id", params).fetchall()]
    from .shop.store import todays_id

    by_agent: dict[str, dict[str, Any]] = {}
    for r in agents:   # an agent that was renamed in the period is one line, under the id it has today
        now = todays_id("agent", r["agent_id"])
        if now in by_agent:
            for name in ("runs", "failed", "llm_calls", "cost"):
                by_agent[now][name] = (by_agent[now][name] or 0) + (r[name] or 0)
        else:
            by_agent[now] = {**r, "agent_id": now}
    agents = sorted(by_agent.values(), key=lambda r: (-r["runs"], r["agent_id"]))
    from .core import telemetry

    decisions: list[dict[str, Any]] = []
    path = data_dir(settings) / "orchestrator.db"
    if path.exists():
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT a.run_id, a.decision, a.status, a.decided_by FROM run_actions a LEFT JOIN run_index r ON r.run_id = a.run_id "
                "WHERE a.decided_at>=? AND a.decided_at<=?" + (" AND r.customer_id=?" if account else ""), params).fetchall()
        except sqlite3.OperationalError:   # an installation that has held nothing yet has no such table
            rows = []
        finally:
            con.close()
        tally: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            if str(r["run_id"]).startswith(telemetry.CHECKS):   # a flow's test run is a check of the layer, not work
                continue
            key = (str(r["decision"]), _who(r["decided_by"]))
            entry = tally.setdefault(key, {"decision": key[0], "by": key[1], "actions": 0, "failed": 0})
            entry["actions"] += 1
            entry["failed"] += int(str(r["status"]) == "failed")
        decisions = sorted(tally.values(), key=lambda d: (d["decision"], d["by"]))
    total = lambda key: sum(int(r[key] or 0) for r in runs)  # noqa: E731
    done, failed = _carried_out(settings, shop, a, b, account)
    after = sum(d["actions"] for d in decisions if d["decision"] == "approve" and not d["by"].startswith("nobody"))
    return {"since": start.date().isoformat(), "until": end.date().isoformat(), "account": account,
            "runs": {"total": total("runs"), "failed": sum(int(r["runs"]) for r in runs if r["status"] == "error"), "by_surface_and_status": runs},
            "models": {"calls": total("llm_calls"), "input_tokens": total("input_tokens"), "output_tokens": total("output_tokens"),
                       "cost": round(sum(float(r["cost"] or 0) for r in runs), 6)},
            "agents": [{**r, "cost": round(float(r["cost"] or 0), 6)} for r in agents],
            "decisions": {"total": sum(d["actions"] for d in decisions), "by_who": decisions},
            # every action that was carried out, and how many of those followed somebody's decision. The rest were carried
            # out by the server's setting (CAF_AUTO_APPROVE), or are of a kind that needs no approval
            "actions": {"carried_out": done + failed, "failed": failed, "after_a_decision": min(after, done + failed),
                        "without_a_person": max(0, done + failed - after)}}


# ------------------------------------------------------------------------------------------------ the report
def report(settings: Any = None, *, since: str | None = None, until: str | None = None, account: str | None = None) -> dict[str, Any]:
    from . import __version__
    from .branding import PRODUCT
    from .config import get_settings
    from .core import disclosure
    from .shop import get_shop

    settings = settings or get_settings()
    shop = get_shop(settings)
    out: dict[str, Any] = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "system": {"name": PRODUCT.name, "version": __version__}}
    only = None
    if account:
        customer = shop.store.get_customer(account)   # ShopError (404) for an account that is not there
        policy = shop.policy_of(customer)
        only = set(shop.entitled_agents(customer))
        said = disclosure.normalise(policy.disclosure.over(settings.disclosure or {}))
        out["account"] = {"id": customer["id"], "name": customer.get("name") or customer["id"], "policy_version": policy.version,
                          "disclosure": said, "approvers": list(policy.actions.approvers), "approvers_only": bool(policy.actions.approvers_only),
                          "editorial_responsibility": said["responsible"] or None,
                          "keep_run_records_days": policy.data.keep_run_records_days, "mask_before_model": list(policy.data.mask_before_model)}
    out["register"] = register(only)
    out["posture"] = posture(settings, shop)
    out["activity"] = activity(settings, shop, since=since, until=until, account=account)
    return out


def render(doc: dict[str, Any]) -> str:
    """The report as Markdown, for a person to read and to file."""
    act, acct = doc["activity"], doc.get("account")
    lines = [f"# AI governance report: {doc['system']['name']}", "",
             f"Version {doc['system']['version']}. Written {doc['generated_at']}. " + (f"Account **{acct['name']}** (`{acct['id']}`). " if acct else "The whole installation. ")
             + f"Activity from {act['since']} to {act['until']}.", "",
             "Every line is read from the layer's own records and settings. Nothing is estimated, and no model was called to write this.", ""]
    if acct:
        d = acct["disclosure"]
        lines += ["## The account", "",
                  f"- Policy version {acct['policy_version']}",
                  "- Who is expected to decide held actions: " + (", ".join(acct["approvers"]) or "nobody named")
                  + (" (only they can, signed in)" if acct["approvers_only"] else ""),
                  "- Editorial responsibility for what is published: " + (acct["editorial_responsibility"] or "nobody named in the policy"),
                  f"- Results say what a model wrote: {'yes' if d['mark'] else 'no'}. Visible line: "
                  + (f"\"{d['label']}\" on {', '.join(d['show'])}" if d["label"] and d["show"] else "none"),
                  "- Run records kept: " + (f"{acct['keep_run_records_days']} days" if acct["keep_run_records_days"] else "as the server is set"),
                  "- Masked before a model sees it: " + (", ".join(acct["mask_before_model"]) or "nothing"), ""]
    lines += ["## How this installation is set", "", "| | | |", "|---|---|---|"]
    lines += [f"| {p['item']} | {p['state']} | {p['detail']} |" for p in doc["posture"]]
    lines += ["", f"## The agents ({len(doc['register'])})" + (" this account can use" if acct else ""), "",
              "| Agent | What it is for | What its result rests on | Systems it reaches | Actions it can propose |", "|---|---|---|---|---|"]
    for r in doc["register"]:
        wrote = ", ".join(BASIS.get(b, b) for b in r["basis"]) or r["how"]
        lines.append(f"| {r['name']} (`{r['id']}`, {r['version']}) | {str(r['purpose']).replace('|', '/')} | {wrote} | {', '.join(r['systems']) or 'none'} | "
                     f"{', '.join(r['actions']) + ' (held for a person)' if r['actions'] else 'none'} |")
    runs, models, dec, did = act["runs"], act["models"], act["decisions"], act["actions"]
    lines += ["", "## What happened", "",
              f"- Agent runs: {runs['total']}, of which {runs['failed']} failed",
              f"- Model calls: {models['calls']} ({models['input_tokens']} tokens in, {models['output_tokens']} out), metered cost {models['cost']:g}",
              f"- Decisions on held actions: {dec['total']}",
              f"- Actions carried out: {did['carried_out']} ({did['failed']} failed), of which {did['after_a_decision']} after somebody's decision and "
              f"{did['without_a_person']} with nobody deciding (by the server's setting, or of a kind that needs no approval)", ""]
    if dec["by_who"]:
        lines += ["| Decision | Taken by | Actions | Failed when carried out |", "|---|---|---|---|"]
        lines += [f"| {d['decision']} | {d['by']} | {d['actions']} | {d['failed']} |" for d in dec["by_who"]] + [""]
    if runs["by_surface_and_status"]:
        lines += ["| Came in by | Ended as | Runs |", "|---|---|---|"]
        lines += [f"| {r['surface'] or 'local'} | {r['status']} | {r['runs']} |" for r in runs["by_surface_and_status"]] + [""]
    lines += ["## What this report cannot say", "",
              "- Whether a use is high-risk, what your obligations are, or whether a label is required: those are yours and your counsel's to decide.",
              "- What a person looked at before approving. It says who decided and when, from the approvals ledger.",
              "- What a model provider or an outside agent did with what it was sent.",
              "- Runs whose records were removed by retention before the period ended.", ""]
    return "\n".join(lines)
