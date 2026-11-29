"""What the layer says of what a model wrote, and the report an auditor asks for (caf.core.disclosure, caf.governance).

A result says, for a machine to read, whether a model wrote any of it; a run keeps a signed list of its files; a visible
line goes where an account asked for one and nowhere else; a file can be checked by its hash; and the governance report
reads the agents, the settings and what happened from the layer's own records.

No live model is called. Where a test needs a result a model wrote, the real model client runs on a provider that is not
there (the one the evaluation tests use).
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from caf.core import disclosure  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-t0ken"}
LINKS = {"base_url": "https://www.meridian-mutual.example/webinar", "campaign": "2026q4_uk_flood_webinar", "channels": ["email"]}
MAIL = {"overview": "Invite homeowners to the flood webinar, with a checklist."}
LABEL = "Generated with AI"
SAID = {"label": LABEL, "show": ["published", "files"], "responsible": "Dana Whitfield, Head of Content"}
CLEARED = ("CAF_AI_MARK", "CAF_AI_LABEL", "CAF_AI_LABEL_ON", "CAF_PUBLIC_URL", "CAF_AUTO_APPROVE", "CAF_ALLOW_REQUEST_AUTO_APPROVE", "CAF_KEEP_RUN_FILES_DAYS",
           "CAF_SPEND_PER_RUN", "CAF_CARD_SIGNING_KEY", "CAF_OIDC_ISSUER", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    from caf.config import reset_settings_cache
    from caf.shop import reset_shops

    monkeypatch.setenv("CAF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("CAF_LLM_PROVIDER", "offline")
    monkeypatch.setenv("CAF_API_TOKEN", "admin-t0ken")
    monkeypatch.setenv("CAF_SECRET_KEY", "a passphrase for the shop's vault")
    monkeypatch.setenv("CAF_ENV_FILE", str(tmp_path / "no.env"))   # the developer's own .env is not this test's server
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    reset_settings_cache()
    reset_shops()
    yield tmp_path
    reset_settings_cache()
    reset_shops()


@pytest.fixture()
def client(env):
    from caf.api.server import create_app

    with TestClient(create_app()) as c:
        yield c


def service(monkeypatch, **environment):
    """A service started under these settings (they are read when it starts)."""
    from caf.api.server import create_app
    from caf.config import reset_settings_cache
    from caf.shop import reset_shops

    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    reset_shops()
    return TestClient(create_app())


def live(tracer=None):
    """The real model client on a provider that is not there: it answers, and reports its tokens the way a provider does."""
    from test_evaluation import Provider

    from caf.config import get_settings
    from caf.core import LLM

    llm = LLM(get_settings().llm, tracer=tracer, provider="anthropic")
    llm.chat_model = lambda tier, effort=None: Provider()   # type: ignore[method-assign]
    llm.structured_method = lambda: None                    # type: ignore[method-assign]
    return llm


@pytest.fixture()
def a_model(monkeypatch):
    """Every account's runs are on a model that answers (not this layer's offline stand-in)."""
    from caf.shop.service import ShopService

    monkeypatch.setattr(ShopService, "llm_for", lambda self, customer, tracer=None: live(tracer))


def customer(client, cid: str = "acme", policy: dict | None = None) -> dict:
    assert client.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
    assert client.put(f"/shop/admin/api/customers/{cid}/subscriptions", json=[{"kind": "all"}], headers=ADMIN).status_code == 200
    if policy is not None:
        saved = client.put(f"/shop/admin/api/customers/{cid}/policy", json=policy, headers=ADMIN)
        assert saved.status_code == 200, saved.text
    return {"Authorization": "Bearer " + client.post(f"/shop/admin/api/customers/{cid}/keys", json={"label": "t"}, headers=ADMIN).json()["key"]}


def run(client, agent: str, inputs: dict, headers: dict) -> dict:
    reply = client.post(f"/agents/{agent}/run", json={"inputs": inputs}, headers=headers)
    assert reply.status_code == 200, reply.text
    return reply.json()


def settled(client, view: dict, headers: dict) -> dict:
    for _ in range(300):
        if view.get("status") not in ("queued", "running"):
            return view
        time.sleep(0.1)
        view = client.get(f"/runs/{view['run_id']}", headers=headers).json()
    raise AssertionError("the run did not settle")


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------------------------------------ the result, and the list
def test_a_result_says_whether_a_model_wrote_it(client, env, a_model, monkeypatch):
    from caf import __version__
    from caf.shop.service import ShopService

    acme = customer(client)
    # code built these links: no model wrote them
    links = run(client, "utm_generation", LINKS, acme)
    assert links["provenance"]["ai"] == {"generated": False, "system": f"CX Nova Agent Orchestration Layer {__version__}",
                                         "list": {"path": f"{links['run_id']}/provenance.json", "signed": True}}
    # a model wrote this e-mail: which, how often, and by the vocabulary others read (IPTC's digital source type)
    mail = run(client, "email_creation", MAIL, acme)
    ai = mail["provenance"]["ai"]
    assert ai["generated"] is True and ai["source_type"] == "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
    assert ai["provider"] == "anthropic" and ai["calls"] >= 1 and ai["models"] and all(isinstance(m, str) and m for m in ai["models"])
    assert "label" not in ai and "outside" not in ai and ai["list"]["signed"] is True
    # this layer's offline stand-in is not a model: its placeholder text is not passed off as one's work
    monkeypatch.setattr(ShopService, "llm_for", lambda self, customer, tracer=None: None)
    stood_in = run(client, "email_creation", MAIL, acme)
    assert stood_in["provenance"]["ai"]["generated"] is False and "source_type" not in stood_in["provenance"]["ai"]
    assert any("offline model" in r for r in stood_in["provenance"]["degraded_reasons"])


def test_a_run_keeps_a_signed_list_of_its_files(client, env, a_model):
    from caf.core import jose

    acme, other = customer(client), customer(client, "globex")
    mail = run(client, "email_creation", MAIL, acme)
    listed = client.get(f"/runs/{mail['run_id']}/provenance", headers=acme).json()
    assert listed["version"] == 1 and listed["run_id"] == mail["run_id"] and listed["system"]["name"] == "CX Nova Agent Orchestration Layer"
    assert "issuer" not in listed and listed["signed_at"].endswith("Z")
    by_path = {i["path"]: i for i in listed["items"]}
    assert set(by_path) == {a["path"] for a in mail["artifacts"]} and len(by_path) >= 3
    for path, item in by_path.items():   # each file by its hash, its size, who made it and whether a model wrote it
        assert item["sha256"] == sha(env / "runs" / path) and item["bytes"] == (env / "runs" / path).stat().st_size
        assert (item["agent"], item["ai_generated"], item["source_type"]) == ("email_creation", True, disclosure.SOURCE_TYPE) and item["models"] and item["at"].endswith("Z")
    assert listed["check"] == {"signed": True, "signature": "valid", "files": {"same": len(by_path), "changed": [], "gone": []}}
    # anybody can check it with the key this layer publishes
    jwk = client.get("/.well-known/jwks.json").json()["keys"][0]
    sig = listed["signatures"][0]
    body = {k: v for k, v in listed.items() if k not in ("signatures", "check")}
    header = jose.verify_detached(jwk, sig["protected"], jose.canonical(body).encode(), sig["signature"])
    assert (header["alg"], header["kid"]) == ("ES256", jwk["kid"]) and "jku" not in header
    for tampered in ({**body, "items": [{**body["items"][0], "ai_generated": False}, *body["items"][1:]]}, {**body, "run_id": "another-run"}):
        with pytest.raises(jose.TokenError):
            jose.verify_detached(jwk, sig["protected"], jose.canonical(tampered).encode(), sig["signature"])
    assert disclosure.verify(SimpleNamespace(runs_dir=env / "runs"), {**body, "items": [], "signatures": listed["signatures"]}, jwk)["signature"].startswith("not valid")
    # a file that was changed or removed since shows as that
    changed, gone = sorted(by_path)[0], sorted(by_path)[1]
    (env / "runs" / changed).write_text("edited", encoding="utf-8")
    (env / "runs" / gone).unlink()
    assert client.get(f"/runs/{mail['run_id']}/provenance", headers=acme).json()["check"]["files"] == {"same": len(by_path) - 2, "changed": [changed], "gone": [gone]}
    # it is the account's own; a run that produced no file keeps none
    assert client.get(f"/runs/{mail['run_id']}/provenance", headers=other).status_code == 404
    assert client.get("/runs/../provenance", headers=acme).status_code == 404
    none = client.post("/plan", json={"goal": "Launch a flood webinar campaign"}, headers=acme)
    assert none.status_code == 200 and not list((env / "runs").glob("plan-*"))
    # a flow's steps add to one list, each under its own agent
    plan = {"mode": "custom", "steps": [{"id": "links", "agent": "utm_generation", "inputs": LINKS}, {"id": "mail", "agent": "email_creation", "inputs": {**MAIL, "export": False}}]}
    view = settled(client, client.post("/orchestrate", json={"goal": "Launch kit", "plan": plan, "wait_s": 90}, headers=acme).json(), acme)
    both = client.get(f"/runs/{view['run_id']}/provenance", headers=acme).json()
    assert {(i["agent"], i["ai_generated"]) for i in both["items"]} == {("utm_generation", False), ("email_creation", True)} and both["check"]["signature"] == "valid"
    assert both["check"]["files"]["same"] == len(both["items"]) == sum(len(s["result"]["artifacts"]) for s in view["steps"])


def test_the_list_says_where_its_key_is_and_is_kept_unsigned_without_one(env, monkeypatch):
    from caf.core import RunContext, get_agent, jose

    with service(monkeypatch, CAF_PUBLIC_URL="https://cxnova.example/agentshop/") as c:
        ctx = RunContext.create()
        assert get_agent("utm_generation").run(LINKS, ctx).provenance["ai"]["list"]["signed"] is True
        doc = disclosure.read(ctx.settings, ctx.run_id)
        header = json.loads(jose.b64url_decode(doc["signatures"][0]["protected"]))
        assert doc["issuer"] == "https://cxnova.example/agentshop" and header["jku"] == "https://cxnova.example/agentshop/.well-known/jwks.json"
        assert disclosure.verify(ctx.settings, doc)["signature"] == "valid" and c.get("/.well-known/jwks.json").json()["keys"][0]["kid"] == header["kid"]
    monkeypatch.delenv("CAF_SECRET_KEY")
    with service(monkeypatch):
        ctx = RunContext.create()
        result = get_agent("utm_generation").run(LINKS, ctx)
        doc = disclosure.read(ctx.settings, ctx.run_id)
        files = len(result.artifacts)   # the links as CSV, and as a workbook too where openpyxl is installed
        assert result.provenance["ai"]["list"] == {"path": f"{ctx.run_id}/provenance.json", "signed": False} and doc["signatures"] == [] and len(doc["items"]) == files >= 1
        assert disclosure.verify(ctx.settings, doc) == {"signed": False, "signature": None, "files": {"same": files, "changed": [], "gone": []}}


def test_marking_is_the_servers_setting_unless_the_account_says(env, monkeypatch):
    with service(monkeypatch, CAF_AI_MARK="false") as c:
        quiet, loud = customer(c), customer(c, "globex", {"disclosure": {"mark": True}})
        off = run(c, "utm_generation", LINKS, quiet)
        assert "ai" not in off["provenance"] and not (env / "runs" / off["run_id"] / "provenance.json").exists()
        assert c.get(f"/runs/{off['run_id']}/provenance", headers=quiet).status_code == 404
        on = run(c, "utm_generation", LINKS, loud)
        assert on["provenance"]["ai"]["generated"] is False and (env / "runs" / on["run_id"] / "provenance.json").is_file()
        # an account that says something else about disclosure, and nothing about marking, keeps the server's marking
        partly = customer(c, "umbrella", {"disclosure": {"responsible": "Dana Whitfield"}})
        assert "ai" not in run(c, "utm_generation", LINKS, partly)["provenance"]
    with service(monkeypatch, CAF_AI_MARK="true") as c:
        unmarked = customer(c, "initech", {"disclosure": {"mark": False}})
        assert "ai" not in run(c, "utm_generation", LINKS, unmarked)["provenance"]
        assert "ai" in run(c, "utm_generation", LINKS, customer(c, "hooli"))["provenance"]


# ------------------------------------------------------------------------------------------------ the visible line
def test_the_visible_line_goes_where_it_was_asked_for(client, env, a_model, monkeypatch):
    from caf.shop.service import ShopService

    acme = customer(client, policy={"disclosure": SAID})
    held = settled(client, client.post("/orchestrate", json={"goal": "Write the launch e-mail", "agent": "email_creation", "inputs": MAIL, "wait_s": 60}, headers=acme).json(), acme)
    assert held["status"] == "awaiting_approval"
    result = held["steps"][0]["result"]
    payload = result["pending_actions"][0]["payload"]
    line = f'<p data-ai-disclosure="true" style="font-size:12px;color:#666666">{LABEL}</p>'
    # in what a person is shown to approve: where an e-mail's reader reads, in each form it goes out in
    assert payload["html"].count(line) == 1 and payload["html"].index(line) < payload["html"].lower().rindex("</body>")
    assert payload["text"].endswith(f"\n\n{LABEL}\n") and payload["mjml"].count(LABEL) == 1 and payload["mjml"].index(LABEL) < payload["mjml"].rindex("</mj-body>")
    assert LABEL not in payload["subject"] and LABEL not in payload["name"]
    # and in the text files it wrote, whose hashes in the run's list are of the files as they now are
    files = {a["path"].rsplit(".", 1)[-1]: env / "runs" / a["path"] for a in result["artifacts"]}
    assert files["html"].read_text().count(line) == 1 and files["txt"].read_text().endswith(f"\n\n{LABEL}\n") and LABEL in files["mjml"].read_text()
    assert all(a["size"] == (env / "runs" / a["path"]).stat().st_size for a in result["artifacts"])
    assert result["provenance"]["ai"]["label"] == {"text": LABEL, "files": 3, "actions": 1}
    assert client.get(f"/runs/{held['run_id']}/provenance", headers=acme).json()["check"]["files"]["changed"] == []
    # what was approved is what went out
    done = settled(client, client.post(f"/runs/{held['run_id']}/approvals", json={"decisions": {"*": "approve"}, "wait_s": 60}, headers=acme).json(), acme)
    sent = done["steps"][0]["result"]["pending_actions"][0]
    assert sent["status"] == "done" and sent["payload"]["html"].count(line) == 1

    # only where it was asked for
    only_published = customer(client, "globex", {"disclosure": {"label": LABEL, "show": ["published"]}})
    mail = run(client, "email_creation", MAIL, only_published)
    assert LABEL in mail["pending_actions"][0]["payload"]["text"] and mail["provenance"]["ai"]["label"] == {"text": LABEL, "files": 0, "actions": 1}
    assert not any(LABEL in (env / "runs" / a["path"]).read_text(errors="ignore") for a in mail["artifacts"])
    only_files = customer(client, "initech", {"disclosure": {"label": LABEL, "show": ["files"]}})
    mail = run(client, "email_creation", MAIL, only_files)
    assert LABEL not in json.dumps(mail["pending_actions"]) and mail["provenance"]["ai"]["label"] == {"text": LABEL, "files": 3, "actions": 0}
    nowhere = customer(client, "hooli", {"disclosure": {"label": LABEL}})
    mail = run(client, "email_creation", MAIL, nowhere)
    assert LABEL not in json.dumps(mail) and "label" not in mail["provenance"]["ai"]
    # never on what no model wrote: what code calculated, and this layer's own stand-in
    links = run(client, "utm_generation", LINKS, acme)
    assert "label" not in links["provenance"]["ai"] and not any(LABEL in (env / "runs" / a["path"]).read_text(errors="ignore") for a in links["artifacts"])
    monkeypatch.setattr(ShopService, "llm_for", lambda self, customer, tracer=None: None)
    stood_in = run(client, "email_creation", MAIL, acme)
    assert LABEL not in json.dumps(stood_in["pending_actions"]) and "label" not in stood_in["provenance"]["ai"]


def test_how_the_line_is_written_in_each_form():
    put = disclosure.with_label
    assert put("Hello.\n", LABEL, "text") == f"Hello.\n\n{LABEL}\n" and put("# Title\n\nBody", LABEL, "markdown") == f"# Title\n\nBody\n\n*{LABEL}*\n"
    page = put("<html><body><p>Hi</p></body></html>", "Made with <AI> & care", "html")
    assert page == '<html><body><p>Hi</p><p data-ai-disclosure="true" style="font-size:12px;color:#666666">Made with &lt;AI&gt; &amp; care</p>\n</body></html>'
    assert put("<p>a fragment</p>", LABEL, "html").endswith(f'<p data-ai-disclosure="true" style="font-size:12px;color:#666666">{LABEL}</p>\n')
    mjml = put("<mjml><mj-body><mj-section></mj-section></mj-body></mjml>", "A & B", "mjml")
    assert mjml.count("A &amp; B") == 1 and mjml.index("A &amp; B") < mjml.index("</mj-body>") and "<mj-text" in mjml
    assert put("<mj-section>part of a template</mj-section>", LABEL, "mjml") == "<mj-section>part of a template</mj-section>"   # no place in it that is surely shown
    for text, form in (("Hello.", "text"), ("Body", "markdown"), ("<body>x</body>", "html"), ("<mj-body></mj-body>", "mjml")):
        once = put(text, LABEL, form)
        assert put(once, LABEL, form) == once and once != text, form                                    # put once
    assert put("", LABEL, "text") == "" and put("   ", LABEL, "html") == "   " and put(None, LABEL, "text") is None and put("Hello.", "", "text") == "Hello."

    # which actions carry it, and in which of their fields
    wrote = SimpleNamespace(settings=SimpleNamespace(tenant={"disclosure": {"label": LABEL, "show": ["published"]}}, disclosure={}),
                            meter=SimpleNamespace(calls=2), llm=SimpleNamespace(offline=False))
    act = lambda kind, payload, status="pending": SimpleNamespace(kind=kind, payload=payload, status=status)  # noqa: E731
    page = act("cms.publish", {"title": "T", "body": "# T\n\nBody", "body_format": "markdown", "slug": "t", "fields": {"k": "v"}})
    plain = act("cms.publish", {"title": "T", "body": "Body", "body_format": "text"})
    wire = act("newswire.distribute", {"headline": "H", "body": "LONDON - Body", "metadata": {"subheadline": "S"}})
    task = act("tasks.create", {"title": "T", "description": "Do it"})
    refused = act("cms.publish", {"title": "T", "body": "Body", "body_format": "text"}, status="rejected")
    assert disclosure.label_actions(wrote, [page, plain, wire, task, refused]) == 3
    assert page.payload == {"title": "T", "body": f"# T\n\nBody\n\n*{LABEL}*\n", "body_format": "markdown", "slug": "t", "fields": {"k": "v"}}
    assert plain.payload["body"] == f"Body\n\n{LABEL}\n" and wire.payload == {"headline": "H", "body": f"LONDON - Body\n\n{LABEL}\n", "metadata": {"subheadline": "S"}}
    assert task.payload == {"title": "T", "description": "Do it"} and refused.payload["body"] == "Body"
    for none in (SimpleNamespace(**{**vars(wrote), "meter": SimpleNamespace(calls=0)}), SimpleNamespace(**{**vars(wrote), "llm": SimpleNamespace(offline=True)}),
                 SimpleNamespace(**{**vars(wrote), "settings": SimpleNamespace(tenant={"disclosure": {"label": LABEL, "show": ["files"]}}, disclosure={})}),
                 SimpleNamespace(**{**vars(wrote), "settings": SimpleNamespace(tenant={}, disclosure={"label": "", "show": "published"})})):
        again = act("newswire.distribute", {"headline": "H", "body": "Body"})
        assert disclosure.label_actions(none, [again]) == 0 and again.payload["body"] == "Body"
    # the server's own setting, as the environment writes it, serves a run that is nobody's account
    servers = SimpleNamespace(**{**vars(wrote), "settings": SimpleNamespace(tenant={}, disclosure={"mark": "true", "label": LABEL, "show": "files, published"})})
    assert disclosure.settings_of(servers.settings) == {"mark": True, "label": LABEL, "show": ["files", "published"], "responsible": ""}
    assert disclosure.label_actions(servers, [act("newswire.distribute", {"headline": "H", "body": "Body"})]) == 1
    assert disclosure.normalise({"mark": "false", "show": ["everywhere", "FILES"]}) == {"mark": False, "label": "", "show": ["files"], "responsible": ""}
    assert disclosure.normalise(None)["mark"] is True and disclosure.normalise({"mark": "off"})["mark"] is False
    # what an outside tool or agent did is marked as that: whether a model wrote it is theirs to say
    outside = SimpleNamespace(meter=SimpleNamespace(calls=0, models={}), llm=SimpleNamespace(offline=True, provider="offline"), used_connectors={"agents"})
    assert disclosure.stamp(outside)["outside"] is True and disclosure.stamp(outside)["generated"] is False
    assert "outside" not in disclosure.stamp(SimpleNamespace(**{**vars(outside), "used_connectors": {"esp", "cms"}}))


def test_a_policy_says_it_and_its_shape_is_checked(client):
    acme = customer(client, policy={"disclosure": SAID})
    kept = client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["policy"]["disclosure"]
    assert kept == {"mark": None, "label": LABEL, "show": ["published", "files"], "responsible": "Dana Whitfield, Head of Content"}
    for bad in ({"show": ["everywhere"]}, {"label": "x" * 201}, {"mark": "sometimes"}, {"show": "published"}):
        refused = client.put("/shop/admin/api/customers/acme/policy", json={"disclosure": bad}, headers=ADMIN)
        assert refused.status_code in (400, 422), (bad, refused.text)
    assert client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["policy"]["disclosure"]["label"] == LABEL   # the refused ones changed nothing
    assert acme


# ------------------------------------------------------------------------------------------------ a file, by its hash
def test_a_file_can_be_checked_by_its_hash(client, env, capsys):
    from caf.cli import main

    acme, other = customer(client), customer(client, "globex")
    mine, theirs = run(client, "utm_generation", LINKS, acme), run(client, "utm_generation", {**LINKS, "campaign": "2026q4_uk_storm_webinar"}, other)
    path = next(a["path"] for a in mine["artifacts"] if a["path"].endswith(".csv"))
    digest, foreign = sha(env / "runs" / path), sha(env / "runs" / next(a["path"] for a in theirs["artifacts"] if a["path"].endswith(".csv")))
    found = client.post("/provenance/check", json={"sha256": digest.upper()}, headers=acme).json()
    assert found["known"] is True and found["sha256"] == digest and len(found["matches"]) == 1
    match = found["matches"][0]
    assert {k: match[k] for k in ("run_id", "path", "agent", "ai_generated", "signed")} == {"run_id": mine["run_id"], "path": path, "agent": "utm_generation", "ai_generated": False, "signed": True}
    # an account is answered from its own runs; the operator from every run kept here
    assert client.post("/provenance/check", json={"sha256": foreign}, headers=acme).json() == {"sha256": foreign, "known": False, "matches": []}
    assert client.post("/provenance/check", json={"sha256": foreign}, headers=ADMIN).json()["matches"][0]["run_id"] == theirs["run_id"]
    assert client.post("/provenance/check", json={"sha256": "0" * 64}, headers=ADMIN).json()["known"] is False
    for bad in ("abc", "g" * 64, digest + "00"):
        assert client.post("/provenance/check", json={"sha256": bad}, headers=acme).status_code == 422, bad
    assert client.post("/provenance/check", json={"sha256": digest}).status_code == 401                # somebody with no key is not answered
    # from the command line, by the file itself or by its hash; a file edited since is not found
    assert main(["governance", "check", str(env / "runs" / path)]) == 0
    said = capsys.readouterr().out
    assert digest in said and mine["run_id"] in said and "no model wrote it" in said and "signed" in said
    assert main(["governance", "check", digest, "--json"]) == 0 and json.loads(capsys.readouterr().out)["matches"][0]["path"] == path
    (env / "runs" / path).write_text("edited since", encoding="utf-8")
    assert main(["governance", "check", str(env / "runs" / path)]) == 1 and "No run kept here" in capsys.readouterr().out
    assert main(["governance", "check", "not-a-hash"]) == 2 and "64 hexadecimal" in capsys.readouterr().err
    with pytest.raises(ValueError):
        disclosure.find(SimpleNamespace(runs_dir=env / "runs"), "../../etc/passwd")


# ------------------------------------------------------------------------------------------------ the report
def test_the_report_reads_the_agents_the_settings_and_what_happened(client, env, capsys):
    from caf import governance
    from caf.cli import main
    from caf.core import agents_in_registration_order

    acme = customer(client, policy={"disclosure": SAID, "actions": {"approvers": ["dana@acme.example"]}, "data": {"keep_run_records_days": 45, "mask_before_model": ["email"]}})
    other = customer(client, "globex")
    run(client, "utm_generation", LINKS, acme)
    assert client.post("/agents/utm_generation/run", json={"inputs": {"campaign": 5}}, headers=acme).json()["status"] == "error"   # nothing to build a link from
    plan = {"mode": "custom", "steps": [{"id": "a", "agent": "email_creation", "inputs": MAIL}, {"id": "b", "agent": "email_creation", "inputs": {"overview": "Invite landlords."}}]}
    held = settled(client, client.post("/orchestrate", json={"goal": "Two mails", "plan": plan, "wait_s": 90}, headers=acme).json(), acme)
    done = settled(client, client.post(f"/runs/{held['run_id']}/approvals", json={"decisions": {"a/esp-1": "approve", "b/esp-1": "reject"}, "wait_s": 60}, headers=acme).json(), acme)
    assert done["status"] == "completed"
    run(client, "utm_generation", LINKS, other)

    whole = client.get("/shop/admin/api/governance", headers=ADMIN).json()
    assert whole["system"]["name"] == "CX Nova Agent Orchestration Layer" and "account" not in whole
    # the agents, as an inventory: what each is for, whether a model writes it, what it reaches, what it can propose
    rows = {r["id"]: r for r in whole["register"]}
    assert list(rows) == [a.spec.id for a in agents_in_registration_order()]
    mail = rows["email_creation"]
    assert (mail["uses_model"], mail["systems"], mail["actions"], mail["model_tier"]) == (True, ["esp"], ["esp.export"], "balanced") and "waits for a person" in mail["oversight"]
    links = rows["utm_generation"]
    assert (links["uses_model"], links["actions"], links["model_tier"], links["how"]) == (False, [], None, "no model: calculated by code") and "proposes no action" in links["oversight"]
    assert all(r["purpose"] and r["version"] and r["name"] for r in rows.values())
    # how this installation is set
    state = {p["item"]: p["state"] for p in whole["posture"]}
    assert state == {"Callers are identified": "yes", "People sign in as themselves": "no", "Actions wait for a person": "yes", "A caller cannot skip the wait": "yes",
                     "The audit log is whole": "yes", "Run records have an end date": "no", "One run's model spend is capped": "no",
                     "Results say what a model wrote": "yes", "That list is signed": "yes", "A visible line on AI-written content": "no",
                     "Runs are sent to an observability tool": "no", "Model provider": "n/a"}
    assert next(p for p in whole["posture"] if p["item"] == "Model provider")["detail"] == "offline"
    # what happened: both accounts' runs, and each decision by who took it
    act = whole["activity"]
    assert act["runs"]["total"] == 5 and act["runs"]["failed"] == 1 and act["account"] is None
    assert {(d["decision"], d["by"], d["actions"]) for d in act["decisions"]["by_who"]} == {("approve", "an account's key", 1), ("reject", "an account's key", 1)}
    assert act["decisions"]["total"] == 2 and act["actions"] == {"carried_out": 1, "failed": 0, "after_a_decision": 1, "without_a_person": 0}
    assert {a["agent_id"]: (a["runs"], a["failed"]) for a in act["agents"]} == {"utm_generation": (3, 1), "email_creation": (2, 0)}

    # one account: its agents, its policy, its activity, and nobody else's
    one = client.get("/shop/admin/api/governance?account=acme", headers=ADMIN).json()
    assert one["account"] == {"id": "acme", "name": "Acme", "policy_version": one["account"]["policy_version"], "approvers": ["dana@acme.example"], "approvers_only": False,
                              "disclosure": {"mark": True, "label": LABEL, "show": ["files", "published"], "responsible": "Dana Whitfield, Head of Content"},
                              "editorial_responsibility": "Dana Whitfield, Head of Content", "keep_run_records_days": 45, "mask_before_model": ["email"]}
    assert one["activity"]["runs"]["total"] == 4 and one["activity"]["decisions"]["total"] == 2 and one["activity"]["account"] == "acme"
    assert one["activity"]["actions"]["carried_out"] == 1
    theirs = client.get("/shop/admin/api/governance?account=globex", headers=ADMIN).json()["activity"]
    assert theirs["decisions"]["total"] == 0 and theirs["actions"]["carried_out"] == 0 and theirs["runs"]["total"] == 1
    limited = client.put("/shop/admin/api/customers/globex/subscriptions", json=[{"kind": "agent", "item_id": "utm_generation"}], headers=ADMIN)
    assert limited.status_code == 200 and [r["id"] for r in client.get("/shop/admin/api/governance?account=globex", headers=ADMIN).json()["register"]] == ["utm_generation"]
    # a period; a date that is not one; an account that is not there; somebody who is not the operator
    assert client.get("/shop/admin/api/governance?since=2099-01-01", headers=ADMIN).json()["activity"]["runs"]["total"] == 0
    past = client.get("/shop/admin/api/governance?until=2020-01-01", headers=ADMIN).json()["activity"]
    assert past["runs"]["total"] == 0 and past["decisions"]["total"] == 0 and past["actions"]["carried_out"] == 0
    assert (past["since"], past["until"]) == ("2019-12-02", "2020-01-01")
    today = time.strftime("%Y-%m-%d", time.gmtime())
    assert client.get(f"/shop/admin/api/governance?since={today}&until={today}", headers=ADMIN).json()["activity"]["runs"]["total"] == 5   # a day is the whole day
    assert client.get("/shop/admin/api/governance?since=yesterday", headers=ADMIN).status_code == 422
    assert client.get("/shop/admin/api/governance?account=nobody", headers=ADMIN).status_code == 404
    assert client.get("/shop/admin/api/governance", headers=acme).status_code == 403

    # for a person to read and to file
    text = client.get("/shop/admin/api/governance?account=acme&format=markdown", headers=ADMIN)
    assert text.headers["content-type"].startswith("text/markdown") and text.text.startswith("# AI governance report: CX Nova Agent Orchestration Layer")
    for said in ("Account **Acme** (`acme`)", "Editorial responsibility for what is published: Dana Whitfield, Head of Content", '"Generated with AI" on files, published',
                 "| Actions wait for a person | yes |", "| Email Creation (`email_creation`, 1.0.0) |", "esp.export (held for a person)", "| approve | an account's key | 1 | 0 |",
                 "- Agent runs: 4, of which 1 failed", "- Actions carried out: 1 (0 failed), of which 1 after somebody's decision and 0 with nobody deciding",
                 "## What this report cannot say"):
        assert said in text.text, said
    assert main(["governance", "report", "--account", "acme", "--out", str(env / "acme.md")]) == 0 and "4 run(s)" in capsys.readouterr().out
    assert (env / "acme.md").read_text(encoding="utf-8").startswith("# AI governance report")
    assert main(["governance", "report", "--json"]) == 0 and json.loads(capsys.readouterr().out)["activity"]["runs"]["total"] == 5
    assert main(["governance", "report", "--account", "nobody"]) == 2 and main(["governance", "report", "--since", "soon"]) == 2
    assert governance._who("user:dana@acme.example") == "a person, signed in" and governance._who("cli:anant") == "the operator, at the command line"
    assert governance._who("operator-token") == "the operator's token" and governance._who("") == "not recorded" and governance._who("early") == "not recorded"
    assert governance._who("auto") == "nobody: carried out by the server's setting" and governance._who("key:cxn_ab12 (acme)") == "an account's key"


def test_the_report_says_how_a_server_that_acts_by_itself_is_set(env, monkeypatch):
    with service(monkeypatch, CAF_AUTO_APPROVE="true", CAF_ALLOW_REQUEST_AUTO_APPROVE="true", CAF_KEEP_RUN_FILES_DAYS="90", CAF_SPEND_PER_RUN="5", CAF_AI_LABEL=LABEL,
                 CAF_AI_LABEL_ON="published", OTEL_EXPORTER_OTLP_ENDPOINT="https://otel.cxnova.example:4318") as c:
        from caf.core import telemetry

        monkeypatch.setattr(telemetry, "post", lambda *a, **k: 200)
        acme = customer(c)
        done = settled(c, c.post("/orchestrate", json={"goal": "Write the launch e-mail", "agent": "email_creation", "inputs": MAIL, "wait_s": 60}, headers=acme).json(), acme)
        assert done["status"] == "completed"
        doc = c.get("/shop/admin/api/governance", headers=ADMIN).json()
        lines = {p["item"]: p for p in doc["posture"]}
        assert {k: v["state"] for k, v in lines.items() if v["state"] != "yes"} == {"People sign in as themselves": "no", "Actions wait for a person": "no",
                                                                                    "A caller cannot skip the wait": "no", "Model provider": "n/a"}
        assert "90 days" in lines["Run records have an end date"]["detail"] and "5" in lines["One run's model spend is capped"]["detail"]
        assert lines["A visible line on AI-written content"]["detail"] == f'"{LABEL}" on: published' and "https://otel.cxnova.example:4318" in lines["Runs are sent to an observability tool"]["detail"]
        # what was carried out without a person is counted as that
        assert doc["activity"]["actions"] == {"carried_out": 1, "failed": 0, "after_a_decision": 0, "without_a_person": 1} and doc["activity"]["decisions"]["total"] == 0
        # a flow's test run is a check of the layer: what it carries out on the bundled data is not counted as work
        tried = c.post("/shop/admin/api/flows/campaign_launch/test", json={"wait_s": 120}, headers=ADMIN)
        assert tried.status_code == 200 and any('"action.done"' in p.read_text(encoding="utf-8") for p in (env / "runs").glob("flowtest-*/trace.jsonl"))
        after = c.get("/shop/admin/api/governance", headers=ADMIN).json()["activity"]
        assert after["actions"]["carried_out"] == 1 and after["decisions"]["total"] == 0
        # what the ledger records as taken by the server's setting is nobody's decision
        import sqlite3

        with sqlite3.connect(env / "data" / "orchestrator.db") as db:
            db.execute("INSERT INTO run_actions(run_id, action_key, decision, status, decided_by, decided_at) VALUES(?,?,?,?,?,?)",
                       (done["run_id"], "email_creation/esp-9", "approve", "failed", "auto", time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())))
        by_setting = c.get("/shop/admin/api/governance", headers=ADMIN).json()["activity"]
        assert by_setting["decisions"]["by_who"] == [{"decision": "approve", "by": "nobody: carried out by the server's setting", "actions": 1, "failed": 1}]
        assert by_setting["actions"] == {"carried_out": 1, "failed": 0, "after_a_decision": 0, "without_a_person": 1}
        # a rejection carries nothing out, a decision on a flow's test run is not work, and an action that failed was still carried out
        now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        with sqlite3.connect(env / "data" / "orchestrator.db") as db:
            db.executemany("INSERT INTO run_actions(run_id, action_key, decision, status, decided_by, decided_at) VALUES(?,?,?,?,?,?)", [
                (done["run_id"], "email_creation/esp-8", "reject", "rejected", "key:cxn_ab12 (acme)", now),
                ("flowtest-campaign_lau-20261128-101500-ab12cd", "mail/esp-1", "approve", "done", "user:dana@acme.example", now)])
        with (env / "runs" / done["run_id"] / "trace.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now, "run_id": done["run_id"], "kind": "action.failed", "agent": "email_creation", "action": "esp.export", "error": "x"}) + "\n")
        more = c.get("/shop/admin/api/governance", headers=ADMIN).json()["activity"]
        assert {(d["decision"], d["by"]) for d in more["decisions"]["by_who"]} == {("approve", "nobody: carried out by the server's setting"), ("reject", "an account's key")}
        assert more["actions"] == {"carried_out": 2, "failed": 1, "after_a_decision": 0, "without_a_person": 2}
    monkeypatch.delenv("CAF_SECRET_KEY")
    monkeypatch.delenv("CAF_API_TOKEN")
    with service(monkeypatch, CAF_AI_MARK="false"):
        from caf import governance

        state = {p["item"]: p["state"] for p in governance.posture()}
        assert (state["Callers are identified"], state["Results say what a model wrote"], state["That list is signed"]) == ("no", "no", "n/a")
    monkeypatch.delenv("CAF_AI_LABEL_ON")   # a line with nowhere to go is not shown anywhere
    with service(monkeypatch, CAF_AI_MARK="true"):
        state = {p["item"]: p["state"] for p in governance.posture()}
        assert (state["That list is signed"], state["A visible line on AI-written content"]) == ("no", "no")


def test_the_portal_shows_it(client):
    portal = client.get("/shop/static/portal.js").text
    assert '"AI-generated"' in portal and "prov.ai && prov.ai.generated" in portal
