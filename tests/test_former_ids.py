"""Ids that were renamed keep working (caf.packs.model: `formerly`).

The SDLC Factory's pack, its 51 agents and its 9 flows carried a customer's name in their ids (`arm_...`). They are
`sdlc_...` now. Whoever still calls an earlier id, and every record that was written under one (a subscription, a saved
flow's step, a trigger, a usage line), reaches the same agent or flow; and nothing this layer lists, answers or writes
carries an earlier id any more. The packs are switched on for these tests (conftest: `packs`).
"""

from __future__ import annotations

import json
import re
import runpy
from pathlib import Path

import pytest
import test_packs as base
import yaml
from test_api import MCP_HEADERS

ADMIN, client = base.ADMIN, base.client   # the service with the packs on, and the operator's token
ROOT = Path(__file__).resolve().parents[1]
EARLIER = re.compile(r"arm_|(?<![A-Za-z0-9])(?:ARM|Arm)(?![A-Za-z0-9])")   # an earlier id, or the name they carried
AUDIT = {"request": "Audit the events estate", "action": "estate_audit", "evidence": "crawl: 12 pages, 1 broken link on /events"}


def account(client, cid: str = "acme") -> dict[str, str]:
    assert client.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
    key = client.post(f"/shop/admin/api/customers/{cid}/keys", json={}, headers=ADMIN).json()["key"]
    return {"Authorization": f"Bearer {key}"}


def kept(client, sql: str, *params) -> list[dict]:
    """The shop's own file as it is kept, or a record written into it the way it was before the rename."""
    with client.app.state.shop.store._db(write=True) as db:
        return [dict(r) for r in db.execute(sql, params).fetchall()]


def rented_before(client, cid: str, kind: str, item_id: str) -> None:
    kept(client, "INSERT INTO subscriptions(customer_id,kind,item_id,starts_at,ends_at,status,created_at) VALUES(?,?,?,?,?,?,?)",
         cid, kind, item_id, "2026-10-01T00:00:00+00:00", None, "active", "2026-10-01T00:00:00+00:00")


def mcp(client, method: str, params: dict, headers: dict) -> dict:
    return client.post("/mcp/", json={"jsonrpc": "2.0", "id": 5, "method": method, "params": params}, headers={**MCP_HEADERS, **headers}).json()


# ------------------------------------------------------------------------------------------------ the ids themselves
def test_an_earlier_id_names_what_it_named_and_nothing_shows_one(packs):
    from caf.core import catalog, current_agent_id, get_agent
    from caf.orchestrator import current_flow_id, load_playbooks
    from caf.packs import list_packs, load_packs
    from caf.packs.generalise import dump
    from caf.packs.model import current_pack_id, former_ids

    pack, former = load_packs()["sdlc_factory"], former_ids()
    assert (pack.name, pack.product, pack.summary()["tag"], pack.formerly) == ("SDLC Factory", "SDLC Factory", "SDLC", ["arm_sdlc"])
    assert former["pack"] == {"arm_sdlc": "sdlc_factory"} and len(former["agent"]) == 51 and len(former["flow"]) == 9
    # the rule the generator writes them by: today's id is sdlc_<the factory's own id>, the earlier one arm_<the same>
    assert all(a.id == f"sdlc_{a.home_id}" and a.formerly == [f"arm_{a.home_id}"] for a in pack.agents) and len(pack.agents) == 51
    assert {f.formerly[0]: f.id for f in pack.flows}["arm_ai_to_z_release"] == "sdlc_release_end_to_end"
    assert all(f.id == "sdlc_" + f.formerly[0][4:] for f in pack.flows if f.id != "sdlc_release_end_to_end") and len(pack.flows) == 9
    assert all(s.agent.startswith("sdlc_") for f in pack.flows for s in f.steps)

    assert get_agent("arm_front_velocity") is get_agent("sdlc_front_velocity") and get_agent("arm_blueswan").spec.id == "sdlc_blueswan"
    assert [current_agent_id(a) for a in ("arm_blueswan", "sdlc_blueswan", "utm_generation", "arm_no_such", "", None)] == \
        ["sdlc_blueswan", "sdlc_blueswan", "utm_generation", "arm_no_such", "", None]
    with pytest.raises(KeyError, match="Unknown agent 'arm_no_such'"):
        get_agent("arm_no_such")
    assert [current_flow_id(f) for f in ("arm_ai_to_z_release", "arm_stage_4_qa", "sdlc_stage_4_qa", "campaign_launch", "arm_nothing", None)] == \
        ["sdlc_release_end_to_end", "sdlc_stage_4_qa", "sdlc_stage_4_qa", "campaign_launch", "arm_nothing", None]
    assert [current_pack_id(p) for p in ("arm_sdlc", "sdlc_factory", "campaign_studio", "blueprint", None)] == \
        ["sdlc_factory", "sdlc_factory", "campaign_studio", "blueprint", None]

    # what anybody is shown: the packs, the catalog in full, every flow, each agent's own page and input schema
    books = load_playbooks()
    assert "sdlc_release_end_to_end" in books and not [b for b in books if b.startswith("arm_")]
    shown = {"packs": [p for p in list_packs() if p["id"] == "sdlc_factory"],
             "catalog": [a for a in catalog(full=True) if a["pack"] == "sdlc_factory"],
             "flows": [b.model_dump() for b in books.values() if b.pack == "sdlc_factory"],
             "schemas": [get_agent(a.id).Input.model_json_schema() for a in pack.agents]}
    assert (len(shown["packs"]), len(shown["catalog"]), len(shown["flows"]), len(shown["schemas"])) == (1, 51, 9, 51)
    assert EARLIER.findall(json.dumps(shown, default=str)) == []
    assert EARLIER.findall(json.dumps([get_agent(a.id).describe() for a in pack.agents], default=str)) == []
    assert not [a["id"] for a in catalog() if a["id"].startswith("arm_")]

    # the shipped files are what the generator writes: its writer gives back the same bytes, and the contracts follow the ids
    path = ROOT / "config" / "packs" / "sdlc_factory.yaml"
    assert dump(yaml.safe_load(path.read_text(encoding="utf-8"))) == path.read_text(encoding="utf-8")
    contracts = json.loads(path.with_name("sdlc_factory.contracts.json").read_text(encoding="utf-8"))
    assert len(contracts) == 117 and {k.split(".")[0] for k in contracts} == {a.id for a in pack.agents}
    assert not (ROOT / "config" / "packs" / "arm_sdlc.yaml").exists() and not (ROOT / "config" / "quality" / "arm_sdlc.yaml").exists()


def test_an_earlier_id_that_is_somebodys_id_today_stops_the_start(packs, monkeypatch, tmp_path):
    from caf.core import load_agents, reload_agents
    from caf.orchestrator.playbooks import builtin_playbooks
    from caf.packs import model, reset_packs
    from caf.packs.model import Pack, PackAgent, PackFlow, _renamed

    def agent(aid: str, *earlier: str) -> dict:
        return {"id": aid, "formerly": list(earlier), "name": aid, "summary": "s", "actions": [{"id": "do"}]}

    def flow(fid: str, *earlier: str) -> dict:
        return {"id": fid, "formerly": list(earlier), "name": fid, "steps": [{"id": "a", "agent": "one"}]}

    def pack(pid: str, *earlier: str, agents: list[dict] | None = None, flows: list[dict] | None = None) -> Pack:
        return Pack(id=pid, formerly=list(earlier), name=pid, agents=agents or [], flows=flows or [])

    fine = {"pa": pack("pa", "pa_old", agents=[agent("one", "one_old", "one_older"), agent("two")], flows=[flow("fa", "fa_old")]), "pb": pack("pb")}
    assert _renamed(fine) == {"pack": {"pa_old": "pa"}, "agent": {"one_old": "one", "one_older": "one"}, "flow": {"fa_old": "fa"}}
    assert _renamed({}) == {"pack": {}, "agent": {}, "flow": {}}
    for clash in ({"pa": pack("pa", agents=[agent("one", "two"), agent("two")])},                       # another agent's id today
                  {"pa": pack("pa", agents=[agent("one", "was")]), "pb": pack("pb", agents=[agent("two", "was")])},   # claimed twice
                  {"pa": pack("pa", flows=[flow("fa", "fb"), flow("fb")])},
                  {"pa": pack("pa", flows=[flow("fa", "was"), flow("fb", "was")])},
                  {"pa": pack("pa", "pb"), "pb": pack("pb")},
                  {"pa": pack("pa", "was"), "pb": pack("pb", "was")}):
        with pytest.raises(ValueError, match="is also the id, or an earlier id, of another"):
            _renamed(clash)
    assert _renamed({"pa": pack("pa", agents=[agent("same", "was")], flows=[flow("same", "was")])})["flow"] == {"was": "same"}   # an agent and a flow are two kinds
    for bad in (lambda: PackAgent(**agent("one", "Not An Id")), lambda: PackFlow(**flow("fa", "9lives")), lambda: pack("pa", "pa-old")):
        with pytest.raises(ValueError, match="an earlier id is lowercase letters, digits and '_'"):
            bad()

    # a pack that gives one of its agents the id of a coded agent as its earlier id: the catalog does not load
    (tmp_path / "packs").mkdir()
    (tmp_path / "packs" / "mine.yaml").write_text(yaml.safe_dump({"pack": {"id": "mine", "name": "Mine"}, "agents": [agent("mine_links", "utm_generation")]}), encoding="utf-8")
    monkeypatch.setattr(model, "packs_dir", lambda settings=None: tmp_path / "packs")
    try:
        reset_packs(), builtin_playbooks.cache_clear(), reload_agents()
        with pytest.raises(ValueError, match="'utm_generation' is an agent's id and, in config/packs, the earlier id"):
            load_agents()
    finally:
        monkeypatch.undo()
        monkeypatch.setenv("CAF_PACKS_DISABLED", "")
        reset_packs(), builtin_playbooks.cache_clear(), reload_agents()
    assert model.former_ids()["pack"] == {"arm_sdlc": "sdlc_factory"}


# ------------------------------------------------------------------------------------------------ every way in
def test_a_caller_that_kept_the_earlier_ids_goes_on_working(client):
    # REST: the agent, its run, the pack's filter, the storefront's page
    page = client.get("/agents/arm_blueswan", headers=ADMIN).json()
    assert page["id"] == "sdlc_blueswan" and page == client.get("/agents/sdlc_blueswan", headers=ADMIN).json()
    ran = client.post("/agents/arm_site_auditor/run", headers=ADMIN, json={"inputs": AUDIT}).json()
    assert ran["agent_id"] == "sdlc_site_auditor" and ran["status"] in ("ok", "degraded")
    assert client.get("/agents/arm_no_such", headers=ADMIN).status_code == 404
    assert client.post("/agents/arm_no_such/run", headers=ADMIN, json={}).status_code == 404
    assert len(client.get("/agents?pack=arm_sdlc", headers=ADMIN).json()) == 51 == len(client.get("/agents?pack=sdlc_factory", headers=ADMIN).json())
    listing = client.get("/shop/catalog/arm_blueswan").json()
    assert listing == client.get("/shop/catalog/sdlc_blueswan").json() and listing["id"] == "sdlc_blueswan"
    assert len(listing["model_steps"]) == 8 and {s["agent"] for s in listing["model_steps"]} == {"sdlc_blueswan"}

    # flows: read, run, the public page; a run is recorded under today's id
    assert client.get("/flows/arm_stage_2_requirements", headers=ADMIN).json()["id"] == "sdlc_stage_2_requirements"
    assert client.get("/shop/catalog/flows/arm_stage_2_requirements").json()["id"] == "sdlc_stage_2_requirements"
    assert client.get("/flows/arm_stage_0", headers=ADMIN).status_code == 404
    run = client.post("/flows/arm_stage_2_requirements/run", headers=ADMIN, json={"inputs": {"request": "Event hub pages"}}).json()
    assert run["flow"]["id"] == "sdlc_stage_2_requirements" and len(run["steps"]) == 4 and {s["agent"][:5] for s in run["steps"]} == {"sdlc_"}
    assert next(r for r in client.get("/runs", headers=ADMIN).json() if r["run_id"] == run["run_id"])["label"] == "sdlc_stage_2_requirements"
    assert "arm_" not in json.dumps(client.get(f"/runs/{run['run_id']}", headers=ADMIN).json())
    tried = client.post("/shop/admin/api/flows/arm_stage_2_requirements/test", json={}, headers=ADMIN).json()
    assert tried["run_id"].startswith("flowtest-sdlc_stage_2") and tried["flow"]["id"] == "sdlc_stage_2_requirements"   # its run is named for today's id

    # the orchestrator: an agent, a flow or a plan of the caller's own that names them the old way
    one = client.post("/orchestrate", headers=ADMIN, json={"goal": "Audit", "agent": "arm_site_auditor", "inputs": AUDIT}).json()
    assert (one["route"]["agent"], [(s["id"], s["agent"]) for s in one["steps"]]) == ("sdlc_site_auditor", [("sdlc_site_auditor", "sdlc_site_auditor")])
    assert next(r for r in client.get("/runs", headers=ADMIN).json() if r["run_id"] == one["run_id"])["label"] == "sdlc_site_auditor" and "arm_" not in json.dumps(one)
    whole = client.post("/orchestrate", headers=ADMIN, json={"goal": "Requirements", "playbook": "arm_stage_2_requirements", "inputs": {"request": "Event hub"}}).json()
    assert whole["route"]["playbook"] == "sdlc_stage_2_requirements" and len(whole["steps"]) == 4
    own = client.post("/orchestrate", headers=ADMIN, json={"goal": "Audit", "inputs": AUDIT, "plan": {"mode": "custom", "steps": [
        {"id": "audit", "agent": "arm_site_auditor", "inputs": {"action": "estate_audit"}}]}}).json()
    assert [(s["id"], s["agent"], s["result"]["agent_id"]) for s in own["steps"]] == [("audit", "sdlc_site_auditor", "sdlc_site_auditor")]
    plan = client.post("/plan", headers=ADMIN, json={"goal": "", "agent": "arm_site_auditor"}).json()
    assert plan["route"]["agent"] == "sdlc_site_auditor" and [s["agent"] for s in plan["plan"]["steps"]] == ["sdlc_site_auditor"]
    assert client.post("/plan", headers=ADMIN, json={"goal": "", "playbook": "arm_stage_4_qa"}).json()["plan"]["playbook"] == "sdlc_stage_4_qa"
    assert client.post("/orchestrate", headers=ADMIN, json={"goal": "x", "playbook": "arm_stage_0"}).status_code == 400

    # MCP: only today's tools are listed; a client that kept an old tool name still reaches the tool
    names = {t["name"] for t in mcp(client, "tools/list", {}, ADMIN)["result"]["tools"]}
    assert {"run_sdlc_site_auditor", "run_flow_sdlc_release_end_to_end"} <= names and not [n for n in names if "arm_" in n]
    called = mcp(client, "tools/call", {"name": "run_arm_site_auditor", "arguments": {"inputs": AUDIT}}, ADMIN)["result"]
    assert not called.get("isError") and called["structuredContent"]["agent_id"] == "sdlc_site_auditor"
    flowed = mcp(client, "tools/call", {"name": "run_flow_arm_stage_2_requirements", "arguments": {"args": {"request": "Event hub pages"}}}, ADMIN)["result"]
    assert not flowed.get("isError") and flowed["structuredContent"]["flow"]["id"] == "sdlc_stage_2_requirements"
    by_arg = mcp(client, "tools/call", {"name": "run_flow", "arguments": {"args": {"flow_id": "arm_stage_2_requirements", "inputs": {"request": "Event hub"}}}}, ADMIN)["result"]
    assert not by_arg.get("isError") and by_arg["structuredContent"]["flow"]["id"] == "sdlc_stage_2_requirements"
    assert mcp(client, "tools/call", {"name": "run_arm_no_such", "arguments": {"inputs": {}}}, ADMIN)["result"]["isError"] is True

    # A2A: the agent's own card, asked for the old way, gives today's address; a message that names the agent runs it
    card = client.get("/a2a/agents/arm_site_auditor/agent-card.json", headers=ADMIN)
    assert card.status_code == 200 and "arm_" not in card.text and "/a2a/agents/sdlc_site_auditor" in card.text
    sent = client.post("/a2a", headers={**ADMIN, "A2A-Version": "1.0"}, json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {
        "message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "Audit the events estate"}, {"data": {"agent": "arm_site_auditor", "inputs": AUDIT}}]}}}).json()
    task = sent["result"]["task"]
    assert [s["agent"] for s in client.get(f"/runs/{task['id']}", headers=ADMIN).json()["steps"]] == ["sdlc_site_auditor"]

    # the console the layer hosts and the storefront's catalog carry today's ids only
    for path in ("/console", "/shop/catalog"):
        text = client.get(path).text   # ("smallest_arm_share" is an experiment's arm: an id starts the word)
        assert "sdlc_stage_4_qa" in text and not re.search(r"(?<![A-Za-z0-9_])arm_", text), path


# ------------------------------------------------------------------------------------------------ what was stored before
def test_what_an_account_rented_under_an_earlier_id_is_still_its_own(client):
    from caf.api.mcp_server import GENERIC_TOOLS

    hdr, other_account = account(client), account(client, "zeta")
    rented_before(client, "acme", "agent", "arm_site_auditor")
    rented_before(client, "acme", "flow", "arm_stage_2_requirements")
    rented_before(client, "zeta", "agent", "arm_site_auditor")
    rented_before(client, "zeta", "agent", "arm_blueswan")
    rented_before(client, "zeta", "flow", "arm_site_auditor")   # (a flow id that happens to read like the agent's: another kind, another row)
    assert [a["id"] for a in client.get("/agents", headers=hdr).json()] == ["sdlc_site_auditor"]
    for called in ("sdlc_site_auditor", "arm_site_auditor"):
        assert client.post(f"/agents/{called}/run", headers=hdr, json={"inputs": AUDIT}).json()["agent_id"] == "sdlc_site_auditor"
    for called in ("sdlc_blueswan", "arm_blueswan"):
        refused = client.post(f"/agents/{called}/run", headers=hdr, json={})
        assert refused.status_code == 403 and refused.json()["detail"] == f"'{called}' is not in your subscription. Subscribed agents: sdlc_site_auditor"
    assert [f["id"] for f in client.get("/flows", headers=hdr).json()] == ["sdlc_stage_2_requirements"]
    for called in ("sdlc_stage_2_requirements", "arm_stage_2_requirements"):
        ran = client.post(f"/flows/{called}/run", headers=hdr, json={"inputs": {"request": "Event hub pages"}})
        assert ran.status_code == 200 and ran.json()["flow"]["id"] == "sdlc_stage_2_requirements"
    assert client.post("/flows/arm_stage_4_qa/run", headers=hdr, json={"inputs": {"request": "x"}}).status_code == 403
    # MCP: its tool list is its subscription under today's names, and an old name is checked like the new one
    assert {t["name"] for t in mcp(client, "tools/list", {}, hdr)["result"]["tools"]} == {"run_sdlc_site_auditor", "run_flow_sdlc_stage_2_requirements", *GENERIC_TOOLS}
    assert mcp(client, "tools/call", {"name": "run_arm_site_auditor", "arguments": {"inputs": AUDIT}}, hdr)["result"]["structuredContent"]["agent_id"] == "sdlc_site_auditor"
    other = mcp(client, "tools/call", {"name": "run_arm_blueswan", "arguments": {"inputs": {"request": "x"}}}, hdr)["result"]
    assert other["isError"] is True and "is not in your subscription" in other["content"][0]["text"]
    # what the account and the operator read: today's ids. The stored rows are as they were
    me = client.get("/shop/me", headers=hdr).json()
    assert [(s["kind"], s["item_id"]) for s in me["subscriptions"]] == [("agent", "sdlc_site_auditor"), ("flow", "sdlc_stage_2_requirements")]
    assert (me["entitled_agents"], me["entitled_flows"]) == (["sdlc_site_auditor"], ["sdlc_stage_2_requirements"])
    seen = client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()
    assert [s["item_id"] for s in seen["subscriptions"]] == ["sdlc_site_auditor", "sdlc_stage_2_requirements"] and seen["entitled_agents"] == ["sdlc_site_auditor"]
    rows = "SELECT kind, item_id, ends_at FROM subscriptions WHERE customer_id='acme' ORDER BY kind, item_id"
    assert [(r["kind"], r["item_id"]) for r in kept(client, rows)] == [("agent", "arm_site_auditor"), ("flow", "arm_stage_2_requirements")]

    # a change to the same item takes the old row's place, whichever id it is made with: here, the rental is ended
    store = client.app.state.shop.store
    store.set_subscriptions("acme", [{"kind": "agent", "item_id": "arm_site_auditor", "ends_at": "2020-01-01"}], replace=False)
    assert [(r["kind"], r["item_id"], r["ends_at"]) for r in kept(client, rows)] == [("agent", "sdlc_site_auditor", "2020-01-01"), ("flow", "arm_stage_2_requirements", None)]
    assert client.get("/agents", headers=hdr).json() == [] and client.post("/agents/arm_site_auditor/run", headers=hdr, json={"inputs": AUDIT}).status_code == 403
    assert sorted(a["id"] for a in client.get("/agents", headers=other_account).json()) == ["sdlc_blueswan", "sdlc_site_auditor"]   # the other account's rentals are its own
    theirs = rows.replace("acme", "zeta")
    assert [(r["kind"], r["item_id"]) for r in kept(client, theirs)] == [("agent", "arm_blueswan"), ("agent", "arm_site_auditor"), ("flow", "arm_site_auditor")]
    store.set_subscriptions("zeta", [{"kind": "agent", "item_id": "sdlc_site_auditor"}], replace=False)   # by today's id: that agent's old row goes, and no other row
    assert [(r["kind"], r["item_id"]) for r in kept(client, theirs)] == [("agent", "arm_blueswan"), ("agent", "sdlc_site_auditor"), ("flow", "arm_site_auditor")]
    assert client.post("/flows/arm_stage_2_requirements/run", headers=hdr, json={"inputs": {"request": "x"}}).status_code == 200   # the flow's row was not touched
    put = client.put("/shop/admin/api/customers/acme/subscriptions", json=[{"kind": "flow", "item_id": "arm_stage_4_qa"}, {"kind": "all"}], headers=ADMIN)
    assert put.status_code == 200 and [(r["kind"], r["item_id"]) for r in kept(client, rows)] == [("all", "*"), ("flow", "sdlc_stage_4_qa")]


def test_usage_recorded_under_an_earlier_id_counts_for_the_agent(client):
    from caf import governance
    from caf.shop.store import now_iso, under_todays_ids

    hdr, shop, n = account(client), client.app.state.shop, iter(range(1000))
    account(client, "zeta")

    def ran(agent_id: str, status: str, cost: float, calls: int, mode: str = "coforge_cloud", cid: str = "acme") -> None:
        kept(client, "INSERT INTO usage(ts,customer_id,run_id,agent_id,agent_version,surface,run_mode,provider,status,llm_calls,input_tokens,output_tokens,"
                     "duration_ms,step_id,cost_usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             now_iso(), cid, f"run-{next(n)}", agent_id, "1.0", "api", mode, "anthropic", status, calls, 100 * calls, 10 * calls, 50.0, "", cost)

    ran("arm_site_auditor", "ok", 0.5, 2), ran("arm_site_auditor", "error", 0.25, 1)                                   # before the rename
    ran("sdlc_site_auditor", "ok", 0.25, 1), ran("sdlc_site_auditor", "ok", 0.5, 1), ran("sdlc_site_auditor", "error", 0.5, 2)   # since
    for status, cost in (("ok", 0.1), ("degraded", 0.3), ("ok", 0.1), ("ok", 0.3)):
        ran("utm_generation", status, cost, 1)
    ran("arm_site_auditor", "ok", 2.0, 4, "customer_cloud")                                                             # another run mode is another line
    ran("arm_site_auditor", "ok", 1.0, 1, cid="zeta"), ran("sdlc_site_auditor", "ok", 1.0, 1, cid="zeta")              # another account's are its own
    summary = shop.store.usage_summary("acme")
    lines = [(l["agent_id"], l["run_mode"], l["runs"], l["ok_runs"], l["llm_calls"], l["input_tokens"], l["output_tokens"], l["duration_ms"], l["cost_usd"], l["cost_per_ok_run"])
             for l in summary["lines"]]
    # one agent, one line, and the lines in the order of their runs once they are added up (4 runs of the other agent come second to 2 + 3)
    assert lines == [("sdlc_site_auditor", "coforge_cloud", 5, 3, 7, 700, 70, 250.0, 2.0, 0.666667),
                     ("utm_generation", "coforge_cloud", 4, 4, 4, 400, 40, 200.0, 0.8, 0.2),
                     ("sdlc_site_auditor", "customer_cloud", 1, 1, 4, 400, 40, 50.0, 2.0, 2.0)]
    assert summary["totals"] == {"runs": 10, "ok_runs": 8, "llm_calls": 15, "input_tokens": 1500, "output_tokens": 150, "cost_usd": 4.8, "cost_per_ok_run": 0.6}
    assert client.get("/shop/me/usage", headers=hdr).json()["lines"] == summary["lines"]
    assert [(l["customer_id"], l["agent_id"], l["runs"]) for l in shop.store.usage_summary()["lines"]] == [
        ("acme", "sdlc_site_auditor", 5), ("acme", "utm_generation", 4), ("acme", "sdlc_site_auditor", 1), ("zeta", "sdlc_site_auditor", 2)]   # account by account
    assert sorted({r["agent_id"] for r in shop.store.recent_usage("acme", 20)}) == ["sdlc_site_auditor", "utm_generation"]
    assert sorted({(r["customer_id"], r["agent_id"]) for r in shop.store.recent_usage(None, 20)}) == [("acme", "sdlc_site_auditor"), ("acme", "utm_generation"), ("zeta", "sdlc_site_auditor")]
    by_agent = governance.activity(shop.settings, shop, account="acme")["agents"]
    assert by_agent == [{"agent_id": "sdlc_site_auditor", "runs": 6, "failed": 2, "llm_calls": 11, "cost": 4.0},
                        {"agent_id": "utm_generation", "runs": 4, "failed": 0, "llm_calls": 4, "cost": 0.8}]
    # the meter's rows are a record: reading them changed none
    assert [r["n"] for r in kept(client, "SELECT COUNT(*) AS n FROM usage WHERE agent_id='arm_site_auditor'")] == [4]
    # lines that share nothing stay as they are, in the order they came; a line with nothing counted yet adds as nothing
    ones = dict.fromkeys(("runs", "ok_runs", "llm_calls", "input_tokens", "output_tokens", "duration_ms", "cost_usd"), 1)
    apart = [{"customer_id": "a", "agent_id": "utm_generation", "run_mode": "m", **ones}, {"customer_id": "a", "agent_id": "email_creation", "run_mode": "m", **ones}]
    assert under_todays_ids(apart) == apart
    empty = [{"customer_id": "a", "agent_id": a, "run_mode": "m", "runs": 1, "ok_runs": None, "llm_calls": None, "input_tokens": 5, "output_tokens": None, "duration_ms": 1.5, "cost_usd": None}
             for a in ("arm_blueswan", "sdlc_blueswan")]
    assert under_todays_ids(empty) == [{"customer_id": "a", "agent_id": "sdlc_blueswan", "run_mode": "m", "runs": 2, "ok_runs": 0, "llm_calls": 0, "input_tokens": 10,
                                        "output_tokens": 0, "duration_ms": 3.0, "cost_usd": 0}]

def test_a_saved_flow_and_a_trigger_made_before_the_rename_still_run(client):
    hdr, shop, orch = account(client), client.app.state.shop, client.app.state.orchestrator
    # a flow the operator composed while the agent had its earlier id, as the shop's file still holds it
    shop.store.save_flow({"id": "old_audit", "name": "Old audit", "description": "", "inputs": [{"name": "request"}, {"name": "evidence"}], "status": "published", "source": "custom",
                          "steps": [{"id": "audit", "agent": "arm_site_auditor", "inputs": {"action": "estate_audit"}}]})
    held = "SELECT data FROM flows WHERE id='old_audit'"
    assert '"agent": "arm_site_auditor"' in kept(client, held)[0]["data"]
    shown = client.get("/shop/admin/api/flows/old_audit", headers=ADMIN).json()
    assert [s["agent"] for s in shown["steps"]] == ["sdlc_site_auditor"] and shown["agents"] == ["sdlc_site_auditor"] and shown["agent_names"] == ["Site Auditor (SiteAudit)"]
    assert client.post("/shop/admin/api/flows/old_audit/test", json={"inputs": AUDIT}, headers=ADMIN).json()["steps"][0]["result"]["agent_id"] == "sdlc_site_auditor"
    client.put("/shop/admin/api/customers/acme/subscriptions", json=[{"kind": "flow", "item_id": "old_audit"}], headers=ADMIN)
    run = client.post("/flows/old_audit/run", headers=hdr, json={"inputs": AUDIT}).json()
    assert [(s["agent"], s["result"]["agent_id"]) for s in run["steps"]] == [("sdlc_site_auditor", "sdlc_site_auditor")]
    assert [r["agent_id"] for r in kept(client, "SELECT agent_id FROM usage WHERE customer_id='acme'")] == ["sdlc_site_auditor"]   # metered under today's id
    # saved again, by whichever id its steps are sent with, it is kept under today's
    again = {"id": "old_audit", "name": "Old audit", "inputs": [{"name": "request"}], "steps": [{"id": "audit", "agent": "arm_site_auditor", "inputs": {"action": "estate_audit"}}]}
    assert client.put("/shop/admin/api/flows/old_audit", json=again, headers=ADMIN).json()["steps"][0]["agent"] == "sdlc_site_auditor"
    assert '"agent": "sdlc_site_auditor"' in kept(client, held)[0]["data"] and "arm_" not in kept(client, held)[0]["data"]

    # a built-in flow's earlier id is not free for a flow of the operator's own: whoever still calls it means the built-in flow
    taken = client.put("/shop/admin/api/flows/arm_stage_4_qa", json={**again, "id": "arm_stage_4_qa"}, headers=ADMIN)
    assert taken.status_code == 409 and "is the earlier id of the built-in flow 'sdlc_stage_4_qa', and still runs it; choose another id" in taken.json()["detail"]
    clone = client.post("/shop/admin/api/flows/arm_ai_to_z_release/clone", json={"new_id": "my_release"}, headers=ADMIN)
    assert clone.status_code == 201 and len(clone.json()["steps"]) == 50 and {s["agent"][:5] for s in clone.json()["steps"]} == {"sdlc_"}
    assert client.post("/shop/admin/api/flows/sdlc_stage_4_qa/clone", json={"new_id": "arm_stage_4_qa"}, headers=ADMIN).status_code == 409
    assert client.post("/shop/admin/api/flows/arm_stage_4_qa/unpublish", headers=ADMIN).status_code == 409   # it is the built-in flow
    assert client.delete("/shop/admin/api/flows/arm_stage_4_qa", headers=ADMIN).status_code == 409

    # triggers: made today by an earlier id, they are kept under today's; made before the rename, they start what they were made for
    rented_before(client, "acme", "agent", "arm_site_auditor")
    rented_before(client, "acme", "flow", "arm_stage_2_requirements")
    made = client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={"kind": "schedule", "name": "Weekly audit", "agent": "arm_site_auditor",
                                                                                       "cron": "0 8 * * 1", "inputs": AUDIT})
    assert made.status_code == 201 and made.json()["target_id"] == "sdlc_site_auditor"
    flowing = client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={"kind": "schedule", "name": "Weekly requirements", "flow": "arm_stage_2_requirements",
                                                                                          "cron": "0 9 * * 1", "inputs": {"request": "Event hub pages"}})
    assert flowing.status_code == 201 and flowing.json()["target_id"] == "sdlc_stage_2_requirements"
    targets = "SELECT name, target_id FROM triggers WHERE customer_id='acme' ORDER BY name"
    assert [(r["name"], r["target_id"]) for r in kept(client, targets)] == [("Weekly audit", "sdlc_site_auditor"), ("Weekly requirements", "sdlc_stage_2_requirements")]
    kept(client, "UPDATE triggers SET target_id='arm_site_auditor' WHERE id=?", made.json()["id"])               # as they were written before
    kept(client, "UPDATE triggers SET target_id='arm_stage_2_requirements' WHERE id=?", flowing.json()["id"])
    assert [(t["name"], t["target_id"]) for t in shop.triggers.list("acme")] == [("Weekly audit", "sdlc_site_auditor"), ("Weekly requirements", "sdlc_stage_2_requirements")]
    for trigger_id, agents in ((made.json()["id"], ["sdlc_site_auditor"]), (flowing.json()["id"], None)):
        trigger = shop.triggers.get(trigger_id)
        view = shop.triggers.fire(trigger, orchestrator=orch, surface="schedule", wait=None)
        assert view["status"] in ("completed", "awaiting_approval") and (agents is None or [s["agent"] for s in view["steps"]] == agents), view.get("error")
        assert shop.triggers.get(trigger_id)["last_status"] == "started"
    assert client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={"kind": "schedule", "name": "Not rented", "agent": "arm_blueswan",
                                                                                       "cron": "0 8 * * 1"}).status_code == 403


# ------------------------------------------------------------------------------------------------ the operator's side
def test_the_pack_is_switched_off_by_either_id_and_the_command_line_takes_both(packs, monkeypatch, capsys):
    from caf.cli import main
    from caf.core import get_agent, reload_agents
    from caf.health import liveness
    from caf.orchestrator import current_flow_id
    from caf.orchestrator.playbooks import builtin_playbooks
    from caf.packs import load_packs, reset_packs
    from caf.packs.model import former_ids
    from caf.workshop import Feasibility, Gap, _clean, register_made

    def reload() -> None:
        reset_packs(), builtin_playbooks.cache_clear(), reload_agents()

    for off in ("arm_sdlc", "sdlc_factory", " campaign_studio , arm_sdlc"):
        monkeypatch.setenv("CAF_PACKS_DISABLED", off)
        reload()
        assert "sdlc_factory" not in load_packs() and "voyagerai" in load_packs() and former_ids() == {"pack": {}, "agent": {}, "flow": {}}, off
        with pytest.raises(KeyError):
            get_agent("arm_front_velocity")
        assert current_flow_id("arm_stage_4_qa") == "arm_stage_4_qa"   # a flow of a pack that is off is nobody's
    monkeypatch.setenv("CAF_PACKS_DISABLED", "")
    reload()
    assert current_flow_id("arm_stage_4_qa") == "sdlc_stage_4_qa"   # the first question after the packs changed gets the new answer
    capsys.readouterr()

    assert main(["agents", "audit", "--pack", "arm_sdlc", "--json"]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert [(p["id"], p["agents"]) for p in audit["packs"]] == [("sdlc_factory", 51)] and {a["id"][:5] for a in audit["agents"]} == {"sdlc_"}
    assert main(["agents", "evaluate", "--list", "--json", "--agent", "arm_site_auditor", "--agent", "utm_generation"]) == 0
    assert sorted(r["id"] for r in json.loads(capsys.readouterr().out)) == ["sdlc_site_auditor", "utm_generation"]
    assert main(["agents", "evaluate", "--list", "--json", "--pack", "arm_sdlc"]) == 0 and len(json.loads(capsys.readouterr().out)) == 51
    assert main(["agents", "--json"]) == 0 and len(json.loads(capsys.readouterr().out)) == 131   # no --pack, no --agent: nothing to translate
    assert main(["health", "--packs", "--json", "--only", "arm_front_velocity,utm_generation"]) == 0
    assert [(r["agent_id"], r["live"]) for r in json.loads(capsys.readouterr().out)["agents"]] == [("sdlc_front_velocity", True), ("utm_generation", True)]
    assert [r["agent_id"] for r in liveness(offline=True, packs=True, only=["arm_blueswan"])["agents"]] == ["sdlc_blueswan"]
    assert main(["describe", "arm_blueswan"]) == 0 and json.loads(capsys.readouterr().out)["id"] == "sdlc_blueswan"

    # the workshop: an id an agent had before is taken, for a proposal and for a made agent
    gap = Gap(requirement="r1", agent_id="arm_front_velocity", agent_name="Front", purpose="Write stories")
    assert _clean(Feasibility(verdict="partial", gaps=[gap]), []).gaps[0].agent_id == "arm_front_velocity_2"
    with pytest.raises(ValueError, match="an agent called 'arm_front_velocity' already exists"):
        register_made({"id": "arm_front_velocity", "name": "Front", "summary": "Writes stories", "system_prompt": "Write the stories."})


def test_the_generator_writes_todays_ids_and_keeps_the_earlier_ones(tmp_path, monkeypatch):
    """scripts/build_pack_sdlc.py on a made-up factory configuration of two agents and two teams (the real one is the
    factory's own, in its repository)."""
    import sys

    from caf.packs import model
    from caf.packs.generalise import leaks
    from caf.packs.model import _load_pack, _renamed

    cfg, out = tmp_path / "config", tmp_path / "out"
    (cfg / "skills").mkdir(parents=True)
    (cfg / "process").mkdir()
    (cfg / "agents.yaml").write_text(yaml.safe_dump({"agents": [
        {"id": "front_velocity", "name": "FrontVelocity AI", "family": "coforge", "model": "smart", "summary": "Requirements to stories for Arm's web estate.",
         "actions": ["draft_stories"], "guardrails": ["secrets_scan"]},
        {"id": "sitecore_forms", "name": "Sitecore Forms", "family": "sitecore", "runner": "api", "summary": "Builds forms in SitecoreAI.", "actions": ["build_form"]}]}), encoding="utf-8")
    (cfg / "skills" / "front_velocity.yaml").write_text(yaml.safe_dump({
        "purpose": "Turn requirements into stories.", "checklist": ["Use Marketo forms"], "standards": ["SonarQube gate 'Arm Web Way'"],
        "system_prompt": "You are FrontVelocity, Coforge's front-end acceleration agent working inside the ARM SDLC Factory for\nArm's Sitecore (XM Cloud) + Next.js "
                         "estate built on the ADS v5 design system. Map every UI element to an existing ADS v5 component."}), encoding="utf-8")
    (cfg / "skills" / "sitecore_forms.yaml").write_text(yaml.safe_dump({"system_prompt": "Operate SitecoreAI (XM Cloud) capabilities for Arm's web estate."}), encoding="utf-8")
    (cfg / "agent-contracts.json").write_text(json.dumps({"contracts": {
        "front_velocity.draft_stories": {"output_keys": ["stories"], "output_example": {"stories": 3},
                                         "artifacts": [{"type": "story", "required": True, "keys": ["title"], "name_examples": ["story.md"], "example": {"title": "Arm Tech Symposia 2027 Tokyo"}}]},
        "sitecore_forms.build_form": {"output_keys": ["form"], "output_example": {"form": "registration"}, "artifacts": []}}}), encoding="utf-8")
    (cfg / "process" / "arm-ai-to-z.yaml").write_text(yaml.safe_dump({"process": {
        "teams": [{"id": "design_ux", "order": 1, "name": "Design / UX", "objective": "Design the pages."}, {"id": "qa", "order": 2, "name": "QA"}],
        "steps": [{"id": "st1", "number": 1, "team": "design_ux", "title": "Draft stories", "playbook": [{"kind": "agent", "id": "front_velocity", "action": "draft_stories"}]},
                  {"id": "st2", "number": 2, "team": "qa", "title": "Build the form", "depends_on": ["st1"],
                   "playbook": [{"kind": "agent", "id": "sitecore_forms", "action": "build_form"}, {"kind": "agent", "id": "front_velocity", "action": "draft_stories"}]}]}}), encoding="utf-8")
    script = runpy.run_path(str(ROOT / "scripts" / "build_pack_sdlc.py"), run_name="generator")
    monkeypatch.setattr(sys, "argv", ["build_pack_sdlc.py", "--from", str(cfg), "--out", str(out)])
    script["main"]()

    text = (out / "sdlc_factory.yaml").read_text(encoding="utf-8")
    made, contracts = yaml.safe_load(text), json.loads((out / "sdlc_factory.contracts.json").read_text(encoding="utf-8"))
    assert text.startswith("# GENERATED by scripts/build_pack_sdlc.py from the SDLC Factory's configuration") and sorted(p.name for p in out.iterdir()) == ["sdlc_factory.contracts.json", "sdlc_factory.yaml"]
    head = made["pack"]
    assert (head["id"], head["formerly"], head["name"], head["product"], head["tag"]) == ("sdlc_factory", ["arm_sdlc"], "SDLC Factory", "SDLC Factory", "SDLC")
    assert list(head)[:2] == ["id", "formerly"] and "scripts/build_pack_sdlc.py" in head["source"] and head["description"].startswith("The 2 agents of the SDLC Factory")
    assert [(a["id"], a["formerly"], a["home_id"]) for a in made["agents"]] == [("sdlc_front_velocity", ["arm_front_velocity"], "front_velocity"),
                                                                                ("sdlc_sitecore_forms", ["arm_sitecore_forms"], "sitecore_forms")]
    assert [(f["id"], f["formerly"], f["name"]) for f in made["flows"]] == [("sdlc_stage_1_design_ux", ["arm_stage_1_design_ux"], "Web release · 1. Design / UX"),
                                                                            ("sdlc_stage_2_qa", ["arm_stage_2_qa"], "Web release · 2. QA"),
                                                                            ("sdlc_release_end_to_end", ["arm_ai_to_z_release"], "Web release · end to end")]
    assert {s["agent"] for f in made["flows"] for s in f["steps"]} == {"sdlc_front_velocity", "sdlc_sitecore_forms"}
    assert sorted(contracts) == ["sdlc_front_velocity.draft_stories", "sdlc_sitecore_forms.build_form"] and leaks(made, contracts) == []
    without = json.loads(json.dumps(made))   # everything but the earlier ids: no customer's name is left anywhere in it
    for item in [without["pack"], *without["agents"], *without["flows"]]:
        assert item.pop("formerly")
    assert EARLIER.findall(json.dumps([without, contracts])) == []
    monkeypatch.setattr(model, "quality_dir", lambda settings=None: tmp_path / "none")   # (the shipped pack's classification is for its 51 agents)
    loaded = _load_pack(out / "sdlc_factory.yaml")   # the layer reads what the generator wrote, earlier ids and all
    assert loaded.agents[0].actions[0].example["artifacts"][0]["content"] == {"title": "Solvane Tech Summit 2027 Tokyo"}   # its contracts, by today's ids
    assert _renamed({loaded.id: loaded}) == {"pack": {"arm_sdlc": "sdlc_factory"},
                                             "agent": {"arm_front_velocity": "sdlc_front_velocity", "arm_sitecore_forms": "sdlc_sitecore_forms"},
                                             "flow": {"arm_stage_1_design_ux": "sdlc_stage_1_design_ux", "arm_stage_2_qa": "sdlc_stage_2_qa", "arm_ai_to_z_release": "sdlc_release_end_to_end"}}
    # once nobody uses the earlier ids, the generator is told so (FORMER = "") and writes none
    script["main"].__globals__["FORMER"] = ""
    script["main"]()
    bare = yaml.safe_load((out / "sdlc_factory.yaml").read_text(encoding="utf-8"))
    assert not any("formerly" in item for item in [bare["pack"], *bare["agents"], *bare["flows"]]) and [a["id"] for a in bare["agents"]] == ["sdlc_front_velocity", "sdlc_sitecore_forms"]
    assert EARLIER.findall(json.dumps(bare)) == []
