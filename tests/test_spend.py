"""Spend: caps in money on a run and on an account's month, the marks an account is told at, and what a run that worked
cost (caf.core.budget, the shop's limits).

No test here calls a live model. Where money has to move, every model call is priced at a fixed amount: the offline
model answers, and the price table says each answer cost forty cents.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-t0ken"}
CALL = 0.40    # what one model call costs in these tests
BLOG = {"inputs": {"topic": "How to make a home insurance claim after storm damage"}}    # three model calls on the offline model


@pytest.fixture()
def env(monkeypatch, tmp_path):
    from caf.config import reset_settings_cache
    from caf.shop import reset_shops

    monkeypatch.setenv("CAF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("CAF_LLM_PROVIDER", "offline")
    monkeypatch.setenv("CAF_API_TOKEN", "admin-t0ken")
    monkeypatch.setenv("CAF_SECRET_KEY", "a passphrase for the shop's vault")
    # The developer's own .env is not this test's server: the settings loader would put back what is taken out here.
    monkeypatch.setenv("CAF_ENV_FILE", str(tmp_path / "no.env"))
    for name in ("CAF_SPEND_PER_RUN", "CAF_AUTO_APPROVE", "CAF_SHARED_CONNECTORS"):
        monkeypatch.delenv(name, raising=False)
    reset_settings_cache()
    reset_shops()
    yield tmp_path
    reset_settings_cache()
    reset_shops()


@pytest.fixture()
def priced(monkeypatch):
    """Every model call costs CALL, whatever the model: the offline model's answers move money."""
    from caf.core.pricing import Pricing

    monkeypatch.setattr(Pricing, "cost", lambda self, model, usage: CALL)


@pytest.fixture()
def client(env):
    from caf.api.server import create_app

    with TestClient(create_app()) as c:
        yield c


def customer(client, cid: str = "acme", limits: dict | None = None) -> dict:
    assert client.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
    assert client.put(f"/shop/admin/api/customers/{cid}/subscriptions", json=[{"kind": "all"}], headers=ADMIN).status_code == 200
    if limits is not None:
        assert client.put(f"/shop/admin/api/customers/{cid}/policy", json={"limits": limits}, headers=ADMIN).status_code == 200
    key = client.post(f"/shop/admin/api/customers/{cid}/keys", json={"label": "test"}, headers=ADMIN).json()["key"]
    return {"Authorization": f"Bearer {key}"}


# ------------------------------------------------------------------------------------------------ the cap itself
def test_a_cap_is_what_a_run_may_still_spend():
    from caf.core.budget import Budget, lowest
    from caf.core.llm import LLMError, SpendCapReached

    assert lowest(None, 0, 5, 2.5) == 2.5 and lowest(None, 0) is None
    open_ended = Budget()
    assert not open_ended.capped and open_ended.refusal(1_000_000) is None
    run = Budget(per_run=1.0)
    assert run.capped and run.refusal(0.99) is None
    assert "has spent $1.00 on model calls and its cap is $1.00 (spend_per_run)" in run.refusal(1.0)
    month = Budget(month_left=0.5, month_cap=400)
    assert month.refusal(0.49) is None and "spend cap for this month of $400.00 is reached (limits.spend_per_month)" in month.refusal(0.5)
    both = Budget(per_run=2.0, month_left=0.5, month_cap=400)
    assert "this month" in both.refusal(0.6) and "spend_per_run" in both.refusal(2.0)      # whichever is reached; the run's own is named first
    # a run taken up again: what it spent before counts towards its own cap, and not twice against the month
    resumed = Budget(per_run=1.0, month_left=0.9, spent_before=0.8)
    assert resumed.refusal(0.1) is None and "spend_per_run" in resumed.refusal(0.2)
    assert Budget(per_run=1.0, month_left=0.3, spent_before=0.5).refusal(0.29) is None
    assert Budget(per_run=0).per_run is None and Budget(month_left=-3).month_left == 0.0   # no cap; and a month already overspent leaves nothing
    with pytest.raises(SpendCapReached) as refused:
        run.check(1.2)
    assert isinstance(refused.value, LLMError) and "no further model call is made" in str(refused.value)   # a failed model call, like any other


def test_the_client_asks_before_every_call_and_makes_none_past_the_cap(env, priced):
    from pydantic import BaseModel

    from caf.config import get_settings
    from caf.core.budget import Budget
    from caf.core.context import Meter
    from caf.core.llm import LLM, SpendCapReached

    class Answer(BaseModel):
        text: str = ""

    llm = LLM(get_settings().llm, provider="offline")
    assert llm.budget is None
    llm.complete("One.")                                        # no cap: nothing is asked
    llm.budget = Budget(per_run=1.0)
    meter = Meter()
    llm.complete("Two.", meter=meter)                          # 0.40 spent before this call
    llm.structured("Three.", Answer, meter=meter)              # 0.80 before: still under; 1.20 after
    assert round(llm.cost_usd, 2) == 1.20 and llm.calls == 3
    for call in (lambda: llm.complete("Four.", meter=meter), lambda: llm.structured("Five.", Answer, meter=meter)):
        with pytest.raises(SpendCapReached):
            call()
    assert llm.calls == 3 and round(llm.cost_usd, 2) == 1.20     # the refused calls were not made, and cost nothing
    assert meter.errors == 2 and "spend_per_run" in meter.last_error and meter.calls == 2


def test_the_server_can_cap_every_run(env, priced, monkeypatch):
    from caf.config import get_settings, reset_settings_cache
    from caf.core import RunContext, get_agent

    assert get_settings().llm.run_cap() is None and RunContext.create().llm.budget is None      # off unless set
    monkeypatch.setenv("CAF_SPEND_PER_RUN", "0.5")
    reset_settings_cache()
    assert get_settings().llm.run_cap() == 0.5
    ctx = RunContext.create()
    assert ctx.llm.budget.per_run == 0.5 and ctx.llm.budget.month_left is None
    result = get_agent("blog_post_creation").run(BLOG["inputs"], ctx)
    assert result.metrics["llm_calls"] == 2 and round(result.metrics["cost_usd"], 2) == 0.80     # the call that passes the cap is the last
    assert result.status == "error" and "spend_per_run" in result.error and "$0.50" in result.error
    # a model somebody hands in is theirs: the server's cap is put on the client a run makes for itself, and an
    # evaluation's client is under its own firm cap (one exception class says "a cap", whichever it was)
    from caf.core.llm import LLM
    from caf.core.llm import SpendCapReached as Core
    from caf.evaluate import CappedLLM, SpendCapReached

    assert SpendCapReached is Core and CappedLLM(get_settings().llm, max_usd=2, provider="offline").budget is None
    own = LLM(get_settings().llm, provider="offline")
    assert RunContext.create(llm=own).llm is own and own.budget is None
    for off in ("0", "", "none"):
        monkeypatch.setenv("CAF_SPEND_PER_RUN", off)
        assert get_settings().llm.run_cap() is None


# ------------------------------------------------------------------------------------------------ an account
def test_a_customers_run_stops_at_its_cap_and_no_run_starts_once_the_month_is_spent(client, priced):
    hdr = customer(client, limits={"spend_per_run": 1.0, "spend_per_month": 3.0, "alert_at": [1.0, 0.5]})
    other = customer(client, "other-co")
    me = client.get("/shop/me", headers=hdr).json()
    assert me["policy"]["limits"]["alert_at"] == [0.5, 1.0]
    assert me["budget"] == {"currency": "USD", "month": me["budget"]["month"], "spent": 0, "spend_per_month": 3.0, "left": 3.0, "share": 0.0,
                            "spend_per_run": 1.0, "alert_at": [0.5, 1.0], "alerts": []}

    def run(headers=hdr):
        return client.post("/agents/blog_post_creation/run", json=BLOG, headers=headers)

    first = run().json()
    assert first["status"] == "needs_approval" and first["metrics"]["llm_calls"] == 3 and round(first["metrics"]["cost_usd"], 2) == 1.20
    assert client.get("/shop/me", headers=hdr).json()["budget"]["alerts"] == []                        # 40% of the month: no mark yet
    second = run().json()
    assert second["status"] == "needs_approval"
    marks = client.get("/shop/me", headers=hdr).json()["budget"]
    assert round(marks["spent"], 2) == 2.40 and marks["share"] == 0.8 and [a["level"] for a in marks["alerts"]] == [0.5]
    third = run().json()                                           # 60 cents of the month are left: two calls, and the third is refused
    assert third["status"] == "error" and third["metrics"]["llm_calls"] == 2 and "limits.spend_per_month" in third["error"]
    fourth = run()
    assert fourth.status_code == 429 and fourth.json()["detail"] == ("monthly spend cap reached ($3.20 spent on model calls this month; "
                                                                      "the cap in your policy is $3.00)")
    budget = client.get("/shop/me/usage", headers=hdr).json()["budget"]
    assert budget["left"] == 0.0 and budget["share"] > 1 and sorted(a["level"] for a in budget["alerts"]) == [0.5, 1.0]
    assert budget["alerts"][0]["detail"] == {"spent": 3.2, "cap": 3.0, "currency": "USD"}
    # told once: metering more runs adds no second alert for the same mark (a calculating agent still runs: it spends nothing)
    assert client.post("/orchestrate", json={"goal": "x", "agent": "utm_generation"}, headers=hdr).status_code in (200, 429)
    assert len(client.get("/shop/me", headers=hdr).json()["budget"]["alerts"]) == 2
    # the operator sees it on the account and across accounts, and the audit log has it under the meter's name
    seen = client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["budget"]
    assert seen["share"] > 1 and len(seen["alerts"]) == 2
    overview = client.get("/shop/admin/api/overview", headers=ADMIN).json()
    assert [a["customer_id"] for a in overview["alerts"]] == ["acme", "acme"] and overview["currency"] == "USD"
    audit = [e for e in client.get("/shop/admin/api/audit", headers=ADMIN).json()["entries"] if e["action"] == "spend.alert"]
    assert [(e["actor"], e["detail"]["mark"]) for e in audit] == [("the meter", "100%"), ("the meter", "50%")]
    # another account is another budget
    assert run(other).status_code == 200 and client.get("/shop/me", headers=other).json()["budget"]["spend_per_month"] is None
    # and raising the cap opens the month again
    assert client.put("/shop/admin/api/customers/acme/policy", json={"limits": {"spend_per_month": 10}}, headers=ADMIN).status_code == 200
    assert run().status_code == 200


def test_a_policy_takes_marks_that_are_shares_and_caps_that_are_amounts(client):
    customer(client)
    url = "/shop/admin/api/customers/acme/policy"
    for bad in ({"alert_at": [1.5]}, {"alert_at": [0]}, {"spend_per_month": -1}, {"spend_per_run": -0.5}):
        refused = client.put(url, json={"limits": bad}, headers=ADMIN)
        assert refused.status_code in (400, 422), (bad, refused.status_code)
    assert client.put(url, json={"limits": {"spend_per_month": 400, "alert_at": [0.8, 0.5, 0.8]}}, headers=ADMIN).status_code == 200
    limits = client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["policy"]["limits"]
    assert limits["alert_at"] == [0.5, 0.8] and limits["spend_per_run"] is None and limits["spend_per_month"] == 400
    # the default marks, and no mark at all without a cap for the month
    assert client.put(url, json={"limits": {"spend_per_month": 400}}, headers=ADMIN).status_code == 200
    assert client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["budget"]["alert_at"] == [0.8, 1.0]
    assert client.put(url, json={"limits": {"spend_per_run": 2}}, headers=ADMIN).status_code == 200
    budget = client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["budget"]
    assert budget["alert_at"] == [] and budget["spend_per_run"] == 2 and budget["share"] is None and budget["left"] is None


def test_the_lower_of_the_servers_cap_and_the_accounts_holds_and_a_resumed_run_counts_what_it_spent(client, priced, monkeypatch):
    from caf.config import get_settings, reset_settings_cache
    from caf.shop import get_shop

    customer(client, limits={"spend_per_run": 2.0, "spend_per_month": 10})
    shop = get_shop(get_settings())
    acme = shop.store.get_customer("acme")
    assert shop.budget_for(acme).per_run == 2.0 and shop.budget_for(acme).month_left == 10
    monkeypatch.setenv("CAF_SPEND_PER_RUN", "0.5")
    reset_settings_cache()
    assert shop.budget_for(acme).per_run == 0.5 and shop.budget_view(acme)["spend_per_run"] == 0.5     # the server's is lower
    monkeypatch.setenv("CAF_SPEND_PER_RUN", "50")
    assert shop.budget_for(acme).per_run == 2.0                                                         # the account's is lower
    # a run on the meter for 1.60 is taken up again after a restart: 40 cents of its own cap are left, and 8.40 of the month
    shop.store.record_usage(customer_id="acme", run_id="c-acme-1", agent_id="blog_post_creation", surface="api", run_mode="coforge_cloud",
                            status="needs_approval", metrics={"cost_usd": 1.6, "llm_calls": 4}, step_id="write")
    again = shop.budget_for(acme, run_id="c-acme-1")
    assert again.spent_before == 1.6 and round(again.month_left, 2) == 8.40
    assert again.refusal(0.39) is None and "spend_per_run" in again.refusal(0.4)
    assert shop.budget_for(acme).spent_before == 0.0                                                    # a new run starts at nothing
    # the contexts carry it: a run's own, and the one a run is taken up again with; a plan preview is no run to resume
    assert shop.customer_context(acme, "c-acme-1", surface="resume").llm.budget.spent_before == 1.6
    assert shop.customer_context(acme, "c-acme-1", surface="plan").llm.budget.spent_before == 0.0
    fresh = shop.context_for(acme, surface="api").llm.budget
    assert (fresh.per_run, fresh.spent_before, round(fresh.month_left, 2)) == (2.0, 0.0, 8.40)
    assert shop.store.month_cost("acme", "2025-01") == 0.0 and shop.store.run_cost("no-such-run") == 0.0
    # an account with no cap, on a server with none, is not capped
    monkeypatch.delenv("CAF_SPEND_PER_RUN")
    customer(client, "open-co")
    assert shop.budget_for(shop.store.get_customer("open-co")) is None


# ------------------------------------------------------------------------------------------------ cost per outcome
def test_what_a_run_that_worked_cost(env):
    from caf.config import get_settings
    from caf.shop import get_shop

    shop = get_shop(get_settings())
    shop.store.add_customer("acme", "Acme")

    def metered(run: str, agent: str, status: str, cost: float) -> None:
        shop.store.record_usage(customer_id="acme", run_id=run, agent_id=agent, surface="api", run_mode="coforge_cloud", status=status,
                                metrics={"cost_usd": cost, "llm_calls": 1})

    metered("r1", "email_creation", "ok", 0.10)
    metered("r2", "email_creation", "error", 0.30)                # a failed run's spend is part of what the working ones cost
    metered("r3", "email_creation", "needs_approval", 0.20)       # it did its work: what it proposes waits for a person
    metered("r4", "press_release_creation", "error", 0.50)
    summary = shop.store.usage_summary("acme")
    by_agent = {line["agent_id"]: line for line in summary["lines"]}
    assert by_agent["email_creation"]["ok_runs"] == 2 and by_agent["email_creation"]["cost_per_ok_run"] == 0.30
    assert by_agent["press_release_creation"]["ok_runs"] == 0 and by_agent["press_release_creation"]["cost_per_ok_run"] is None
    assert summary["totals"]["ok_runs"] == 2 and summary["totals"]["cost_per_ok_run"] == 0.55 and summary["totals"]["cost_usd"] == 1.10


def test_a_flows_spend_is_divided_by_the_runs_that_completed(env, monkeypatch):
    from caf.orchestrator import Orchestrator

    orch = Orchestrator()

    def row(label: str, status: str, cost: float) -> dict:
        return {"run_id": f"{label}-{status}-{cost}", "status": status, "label": label, "created_at": "2026-01-01T00:00:00", "agents": [],
                "llm_calls": 1, "input_tokens": 0, "output_tokens": 0, "duration_ms": 0.0, "cost_usd": cost, "unpriced_calls": 0}

    rows = [row("campaign_launch", "completed", 1.0), row("campaign_launch", "failed", 0.5), row("campaign_launch", "completed_with_errors", 1.5),
            row("campaign_launch", "awaiting_approval", 0.6),   # still open: it has not said how it ends, so its spend waits with it
            row("website_audit", "failed", 0.4), row("website_audit", "running", 0.2)]
    monkeypatch.setattr(orch, "list_runs", lambda **kw: rows)
    stats = orch.stats()
    flows = {f["label"]: f for f in stats["top_flows"]}
    assert flows["campaign_launch"] == {"label": "campaign_launch", "runs": 4, "avg_cost_usd": 0.9, "completed": 2, "cost_per_completed_usd": 1.5}
    assert flows["website_audit"]["completed"] == 0 and flows["website_audit"]["cost_per_completed_usd"] is None
    assert stats["totals"]["completed"] == 2 and stats["totals"]["cost_per_completed_usd"] == 1.7 and stats["totals"]["cost_usd"] == 4.2


# ------------------------------------------------------------------------------------------------ the command line and the screens
def test_the_usage_command_shows_the_budget(client, priced, capsys):
    from caf.cli import main

    hdr = customer(client, limits={"spend_per_run": 5, "spend_per_month": 2.0, "alert_at": [0.5]})
    assert client.post("/agents/blog_post_creation/run", json=BLOG, headers=hdr).status_code == 200
    capsys.readouterr()
    assert main(["shop", "usage", "acme"]) == 0
    out = capsys.readouterr().out
    assert "$1.20 for each run that worked" in out and "1 worked" in out
    assert "budget: $1.20 of $2.00 spent this month (60%)" in out and "budget: one run stops calling the model at $5.00" in out
    assert "passed 50% of the month's cap on" in out
    assert main(["shop", "usage", "acme", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["budget"]["spend_per_month"] == 2.0


def test_the_screens_show_the_budget(client):
    """The account page, the admin console and the portal share one line for it (Shop.budgetNote)."""
    pages = {name: client.get(f"/shop/static/{name}").text for name in ("shop.js", "portal.js")}
    account, admin = client.get("/shop/account").text, client.get("/shop/admin").text
    assert "function budgetNote(b)" in pages["shop.js"] and "budgetNote" in pages["shop.js"].split("window.Shop = {")[1]
    assert '"spend.alert": "Spend passed a mark of the monthly cap"' in pages["shop.js"]
    assert "Shop.budgetNote(me.budget)" in account and "Shop.budgetNote(b)" in admin and "Per run that worked" in admin
    assert "Shop.budgetNote(D.me.budget)" in pages["portal.js"] and "cost_per_completed_usd" in pages["portal.js"]
