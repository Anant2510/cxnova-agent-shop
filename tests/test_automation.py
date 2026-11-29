"""Where people work (caf.notify, caf.shop.triggers): people are told in Teams, by e-mail and over a signed webhook
when an action waits, and runs start by themselves on a schedule or when another system calls.

Nothing here reaches a network or a mail server: a recorder stands where each would be. No live model is called.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from caf import notify  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-t0ken"}
TEAMS = "https://prod-12.westeurope.logic.azure.com/workflows/0f3c/triggers/manual/paths/invoke?sig=Zm9v-teams-credential"
HOOK = "https://hooks.acme.example/cxnova"
EMAIL_RUN = {"goal": "Write the launch e-mail", "agent": "email_creation", "inputs": {"overview": "Invite homeowners to the flood webinar, with a checklist."}}
LINKS = {"base_url": "https://www.meridian-mutual.example/webinar", "channels": ["email"]}
UTC = timezone.utc


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    from caf.config import reset_settings_cache
    from caf.shop import reset_shops

    monkeypatch.setenv("CAF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("CAF_LLM_PROVIDER", "offline")
    monkeypatch.setenv("CAF_API_TOKEN", "admin-t0ken")
    monkeypatch.setenv("CAF_SECRET_KEY", "a passphrase for the shop's vault")
    monkeypatch.setenv("CAF_PUBLIC_URL", "https://cxnova.example/agentshop")
    monkeypatch.setenv("CAF_SMTP_HOST", "smtp.cxnova.example")
    monkeypatch.setenv("CAF_MAIL_FROM", "layer@cxnova.example")
    # The developer's own .env is not this test's server: the settings loader would put back what is taken out here.
    monkeypatch.setenv("CAF_ENV_FILE", str(tmp_path / "no.env"))
    for name in ("CAF_NOTIFY_EMAIL", "CAF_TEAMS_WEBHOOK", "CAF_NOTIFY_WEBHOOK", "CAF_NOTIFY_WEBHOOK_SECRET", "CAF_NOTIFY_EVENTS", "CAF_SMTP_USER",
                 "CAF_SMTP_PASSWORD", "CAF_AUTO_APPROVE", "CAF_SPEND_PER_RUN", "CAF_KEEP_RUN_FILES_DAYS"):
        monkeypatch.delenv(name, raising=False)
    reset_settings_cache()
    reset_shops()
    yield tmp_path
    reset_settings_cache()
    reset_shops()


class Wire:
    """What would have left the server: every HTTP delivery and every e-mail, in order. `statuses` says how a host
    answers, call after call ({"logic.azure.com": [500, 500, 500]}; "" is every host); 202 once its list is used up.
    Each channel is delivered on a thread of its own, so an answer is a host's and never the next call's."""

    def __init__(self, shop, monkeypatch, *, statuses=None, guard=True):
        self.posts, self.mails, self.statuses = [], [], {k: list(v) for k, v in (statuses or {}).items()}
        wire = self

        class Mail:
            def __init__(self, host, port, timeout=0):
                self.host, self.port, self.secured, self.user = host, port, False, None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self, context=None):
                self.secured = True

            def login(self, user, password):
                self.user = user

            def send_message(self, message):
                wire.mails.append({"to": message["To"], "from": message["From"], "subject": message["Subject"], "body": message.get_content(),
                                   "host": self.host, "secured": self.secured})

        def post(url, content=b"", headers=None, **kw):
            wire.posts.append({"url": url, "headers": dict(headers or {}), "raw": content, "body": json.loads(content)})
            left = next((answers for host, answers in wire.statuses.items() if host in url and answers), None)
            return left.pop(0) if left else 202

        shop.notifier.post, shop.notifier.smtp, shop.notifier.pause = post, Mail, 0.0
        if guard:   # the stand-in addresses do not exist: the check that an address is a public one has its own test
            monkeypatch.setattr(notify.Notifier, "_guard", lambda self, url: None)

    def to(self, host: str) -> list[dict]:
        return [p for p in self.posts if host in p["url"]]


@pytest.fixture()
def client(env):
    from caf.api.server import create_app

    with TestClient(create_app()) as c:
        yield c


def shop_of():
    from caf.config import get_settings
    from caf.shop import get_shop

    return get_shop(get_settings())


def customer(client, cid: str = "acme", policy: dict | None = None, subs: list | None = None) -> dict:
    assert client.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
    assert client.put(f"/shop/admin/api/customers/{cid}/subscriptions", json=subs or [{"kind": "all"}], headers=ADMIN).status_code == 200
    if policy is not None:
        saved = client.put(f"/shop/admin/api/customers/{cid}/policy", json=policy, headers=ADMIN)
        assert saved.status_code == 200, saved.text
    key = client.post(f"/shop/admin/api/customers/{cid}/keys", json={"label": "test"}, headers=ADMIN).json()["key"]
    return {"Authorization": f"Bearer {key}"}


def settled(client, run_id: str, headers: dict, seconds: float = 60.0) -> dict:
    """The run once it is no longer queued or running (a triggered run starts on the worker pool and answers at once).
    A test that starts a run on an orchestrator of its own and follows it through the service's asks one process about
    another's run: until that run has written its first record there is nothing to read, which is "not yet" too."""
    until = time.time() + seconds
    while True:
        view = client.get(f"/runs/{run_id}", headers=headers).json()
        if view.get("status") not in (None, "queued", "running") or time.time() > until:
            return view
        time.sleep(0.05)


def eventually(what, seconds: float = 30.0):
    """What a run leaves behind (its line on the meter, the messages about it) is written just after its status says it
    ended. A run that was started and not waited for is followed by its status, so wait for the rest and do not race it."""
    until = time.time() + seconds
    while True:
        value = what()
        if value or time.time() > until:
            return value
        time.sleep(0.05)


TOLD = {"notify": {"email": ["ops@acme.example"], "teams_webhook": TEAMS, "webhook_url": HOOK, "webhook_secret": "s3cret-for-the-hook"},
        "actions": {"approvers": ["dana@acme.example"]}}


# ------------------------------------------------------------------------------------------------ signing
def test_a_signature_says_who_sent_a_delivery_and_that_it_is_fresh():
    body = b'{"event": "approval.waiting"}'
    header = notify.sign("s3cret", body, ts=1_800_000_000)
    assert header.startswith("t=1800000000,v1=") and len(header.split("v1=")[1]) == 64
    # what is signed is "<t>.<body>": a receiver can check it with nothing but HMAC-SHA256
    assert header.split("v1=")[1] == hmac.new(b"s3cret", b"1800000000." + body, hashlib.sha256).hexdigest()
    later = "t=1800009000,v1=" + header.split("v1=")[1]
    assert not notify.verify("s3cret", later, body, now=1_800_009_000)                        # the time is signed too: a copy cannot be given a new one
    assert notify.verify("s3cret", header, body, now=1_800_000_100)
    assert not notify.verify("another", header, body, now=1_800_000_100)                      # not ours
    assert not notify.verify("s3cret", header, body + b" ", now=1_800_000_100)                # not this body
    assert not notify.verify("s3cret", header, body, now=1_800_000_000 + 301)                 # a copy sent again later
    assert not notify.verify("s3cret", header, body, now=1_800_000_000 - 301)
    for broken in (None, "", "v1=abc", "t=soon,v1=abc", "t=1800000000", "nonsense"):
        assert not notify.verify("s3cret", broken, body, now=1_800_000_000)


# ------------------------------------------------------------------------------------------------ what is said
def test_a_message_says_what_waits_links_to_the_run_and_carries_no_way_to_approve(env):
    payload = {"customer_name": "Acme", "run_id": "c-acme-20261128-101500-abc123", "goal": "Write the launch e-mail",
               "actions": [{"kind": "esp.export", "summary": "Export 'Get flood-ready' to the ESP", "mandatory": False},
                           {"kind": "cms.publish", "summary": "Publish the landing page", "mandatory": True}]}
    msg = notify.message("approval.waiting", payload)
    assert msg["title"] == "2 actions wait for a decision: Write the launch e-mail"
    assert msg["link"] == "https://cxnova.example/agentshop/portal#/runs/c-acme-20261128-101500-abc123" and msg["link_text"] == "Open the run"
    assert ["cms.publish", "Publish the landing page (always held)"] in msg["facts"] and ["Account", "Acme"] in msg["facts"]
    assert notify.message("approval.waiting", {**payload, "actions": payload["actions"][:1]})["title"].startswith("1 action waits for a decision")

    card = notify.teams_card(msg)
    assert card["type"] == "message" and [a["contentType"] for a in card["attachments"]] == ["application/vnd.microsoft.card.adaptive"]
    content = card["attachments"][0]["content"]
    assert content["type"] == "AdaptiveCard" and content["$schema"] == "http://adaptivecards.io/schemas/adaptive-card.json"
    assert content["actions"] == [{"type": "Action.OpenUrl", "title": "Open the run", "url": msg["link"]}]      # it opens the portal; it decides nothing
    assert content["body"][0]["text"] == msg["title"] and any(b["type"] == "FactSet" for b in content["body"])
    huge = notify.teams_card({**msg, "facts": [["k", "x" * 5000] for _ in range(12)]})
    assert len(json.dumps(huge)) <= 28_000 and huge["attachments"][0]["content"]["actions"][0]["url"] == msg["link"]

    mail = notify.email_message(msg, "layer@cxnova.example", ["ops@acme.example", "dana@acme.example"])
    assert mail["To"] == "ops@acme.example, dana@acme.example" and mail["Subject"] == msg["title"]
    text = mail.get_content()
    assert msg["link"] in text and "esp.export: Export 'Get flood-ready' to the ESP" in text
    assert "approve" not in json.dumps(card).lower().replace("approve or reject", "") and "/approv" not in text       # no link that decides

    spent = notify.message("spend.alert", {"customer_name": "Acme", "month": "2026-11", "mark": "80%", "spent": 320.0, "cap": 400.0, "currency": "USD"})
    assert spent["title"] == "Acme has passed 80% of its spend cap for 2026-11" and ["Cap for the month", "$400.00"] in spent["facts"]
    over = notify.message("spend.alert", {"customer_name": "Acme", "month": "2026-11", "mark": "100%", "spent": 401.0, "cap": 400.0})
    assert over["title"] == "Acme has reached its spend cap for 2026-11" and "No run starts" in over["text"]
    failed = notify.message("run.failed", {"run_id": "r1", "goal": "Audit the site", "error": "the crawler could not reach the site", "cost_usd": 0.5})
    assert failed["title"] == "A run failed: Audit the site" and failed["text"] == "the crawler could not reach the site" and ["Spent", "$0.500"] in failed["facts"]


# ------------------------------------------------------------------------------------------------ telling people
def test_people_are_told_once_where_the_policy_says(client, env, monkeypatch):
    hdr = customer(client, policy=TOLD)
    shop = shop_of()
    wire = Wire(shop, monkeypatch)
    run = client.post("/orchestrate", json=EMAIL_RUN, headers=hdr).json()
    assert run["status"] == "awaiting_approval"
    shop.notifier.wait()

    teams, hook = wire.to("logic.azure.com"), wire.to("hooks.acme.example")
    assert len(teams) == 1 and len(hook) == 1 and len(wire.mails) == 1
    assert teams[0]["url"] == TEAMS and teams[0]["body"]["attachments"][0]["content"]["actions"][0]["url"].endswith("/portal#/runs/" + run["run_id"])
    mail = wire.mails[0]
    assert mail["to"] == "ops@acme.example, dana@acme.example" and mail["from"] == "layer@cxnova.example" and mail["secured"]   # the approver is told too
    assert mail["subject"] == "1 action waits for a decision: Write the launch e-mail" and run["run_id"] in mail["body"]
    sent = hook[0]
    assert notify.verify("s3cret-for-the-hook", sent["headers"][notify.SIGNATURE], sent["raw"]) and not notify.verify("guess", sent["headers"][notify.SIGNATURE], sent["raw"])
    assert sent["body"]["event"] == "approval.waiting" and sent["body"]["data"]["run_id"] == run["run_id"] and sent["body"]["data"]["customer_id"] == "acme"
    assert [a["kind"] for a in sent["body"]["data"]["actions"]] == ["esp.export"]
    rows = shop.store.notifications("acme")
    assert sorted((r["event"], r["channel"], r["target"], r["status"]) for r in rows) == [
        ("approval.waiting", "email", "ops@acme.example, dana@acme.example", "sent"),
        ("approval.waiting", "teams", "prod-12.westeurope.logic.azure.com", "sent"),            # the host: the address is a credential
        ("approval.waiting", "webhook", "hooks.acme.example", "sent")]

    # the same occasion again (the run is looked at, it settles again in the same state): nobody is told twice
    view = client.get(f"/runs/{run['run_id']}", headers=hdr).json()
    shop.notifier.run_settled(shop.store.get_customer("acme"), view)
    shop.notifier.wait()
    assert len(wire.posts) == 2 and len(wire.mails) == 1
    # a run that completes is not among what this account asked to be told; one that fails is
    done = client.post(f"/runs/{run['run_id']}/approvals", json={"decisions": {"*": "reject"}}, headers=hdr)
    assert done.status_code == 200, done.text
    shop.notifier.wait()
    assert len(wire.posts) == 2
    shop.notifier.run_settled(shop.store.get_customer("acme"), {"run_id": "c-acme-x", "status": "failed", "goal": "Audit the site", "error": "boom", "steps": []})
    shop.notifier.wait()
    assert len(wire.posts) == 4 and wire.posts[-1]["body"].get("event", "run.failed") == "run.failed" and len(wire.mails) == 2
    assert wire.mails[-1]["to"] == "ops@acme.example"                                           # a failed run is not the approver's business

    # the credentials are stored encrypted and shown masked; saving the mask back keeps them
    shown = client.get("/shop/admin/api/customers/acme", headers=ADMIN).json()
    assert shown["policy"]["notify"]["teams_webhook"] == "***" and shown["policy"]["notify"]["webhook_secret"] == "***"
    assert [n["event"] for n in shown["notifications"]][:1] == ["run.failed"]
    raw = (env / "data" / "shop.db").read_bytes()
    assert b"Zm9v-teams-credential" not in raw and b"s3cret-for-the-hook" not in raw
    assert client.put("/shop/admin/api/customers/acme/policy", json=shown["policy"], headers=ADMIN).status_code == 200
    assert shop.policy_of(shop.store.get_customer("acme")).notify_channels()["teams_webhook"] == TEAMS
    # the account sees what it was told, never where the credentials point
    me = client.get("/shop/me", headers=hdr).json()
    assert me["policy"]["notify"]["teams_webhook"] == "***" and len(me["notifications"]) >= 3


def test_a_delivery_that_fails_is_written_down_and_never_stops_a_run(client, env, monkeypatch):
    hdr = customer(client, policy={"notify": {"teams_webhook": TEAMS, "webhook_url": HOOK, "email": ["ops@acme.example"]}})
    shop = shop_of()
    monkeypatch.delenv("CAF_SMTP_HOST")                                # no mail server on this one
    acme = shop.store.get_customer("acme")

    def tell(statuses: dict[str, list[int]]) -> tuple[Wire, dict]:
        wire = Wire(shop, monkeypatch, statuses=statuses)
        shop.notifier.tell("run.failed", acme, {"run_id": "r", "goal": "g"}, key=f"k{time.time_ns()}", wait=True)
        return wire, {r["channel"]: r for r in shop.store.notifications("acme", 3)}

    wire, rows = tell({"logic.azure.com": [500, 500, 500]})            # Teams is down for all three tries; the webhook answers
    assert len(wire.to("logic.azure.com")) == 3 and (rows["teams"]["status"], rows["teams"]["error"]) == ("failed", "HTTP 500")
    assert rows["webhook"]["status"] == "sent"
    assert rows["email"]["status"] == "failed" and "no mail server is set" in rows["email"]["error"]
    wire, rows = tell({"logic.azure.com": [429]})                      # busy once, then taken
    assert len(wire.to("logic.azure.com")) == 2 and rows["teams"]["status"] == "sent"
    wire, rows = tell({"logic.azure.com": [403]})                      # refused: asking again changes nothing
    assert len(wire.to("logic.azure.com")) == 1 and rows["teams"]["error"] == "HTTP 403"
    # a webhook with no secret is delivered unsigned; and a run goes on whatever becomes of its messages
    assert notify.SIGNATURE not in wire.to("hooks.acme.example")[0]["headers"]
    Wire(shop, monkeypatch, statuses={"": [500] * 20})
    assert client.post("/orchestrate", json=EMAIL_RUN, headers=hdr).json()["status"] == "awaiting_approval"
    shop.notifier.wait()


def test_an_address_somebody_configured_is_called_only_when_it_is_public(client, env, monkeypatch):
    customer(client)
    url = "/shop/admin/api/customers/acme/policy"
    for name, bad in (("teams_webhook", "https://localhost/workflows/x"), ("webhook_url", "https://10.0.0.5/hook"), ("teams_webhook", "https://metadata.internal/x")):
        refused = client.put(url, json={"notify": {name: bad}}, headers=ADMIN)
        assert refused.status_code in (400, 422) and f"notify.{name}" in refused.text, (name, bad, refused.text)
    for bad in ({"teams_webhook": "http://prod.logic.azure.com/x"}, {"email": ["not-an-address"]}, {"events": ["run.exploded"]}):
        assert client.put(url, json={"notify": bad}, headers=ADMIN).status_code in (400, 422), bad
    alone = client.put(url, json={"notify": {"webhook_secret": "alone"}}, headers=ADMIN)
    assert alone.status_code in (400, 422) and "no notify.webhook_url for it to sign" in alone.text
    # and again when it is called: a name that was public when it was saved can point somewhere else later
    shop = shop_of()
    wire = Wire(shop, monkeypatch, guard=False)
    row = shop.store.add_notification("acme", "test", "k1", "webhook", "10.0.0.5")
    shop.notifier._send(row["id"], {"channel": "webhook", "url": "https://10.0.0.5/hook", "target": "10.0.0.5"}, "test", {}, notify.message("test", {}))
    plain = shop.store.add_notification("acme", "test", "k2", "teams", "example.com")
    shop.notifier._send(plain["id"], {"channel": "teams", "url": "http://example.com/x", "target": "example.com"}, "test", {}, notify.message("test", {}))
    kept = {r["occasion"]: r for r in shop.store.notifications("acme")}
    assert kept["k1"]["status"] == "failed" and kept["k2"]["status"] == "failed" and "https" in kept["k2"]["error"] and wire.posts == []


def test_the_operator_is_told_of_its_own_runs_and_of_every_accounts_spend_marks(client, env, monkeypatch):
    from caf.core.pricing import Pricing

    monkeypatch.setenv("CAF_NOTIFY_EMAIL", "platform@coforge.example, oncall@coforge.example")
    monkeypatch.setenv("CAF_TEAMS_WEBHOOK", "https://prod-99.westeurope.logic.azure.com/workflows/operator?sig=op")
    hdr = customer(client, policy={"limits": {"spend_per_month": 1.0, "alert_at": [0.5]}})        # an account that asked to be told nothing itself
    shop = shop_of()
    wire = Wire(shop, monkeypatch)
    assert client.post("/orchestrate", json=EMAIL_RUN, headers=ADMIN).json()["status"] == "awaiting_approval"     # the operator's own run
    shop.notifier.wait()
    assert [m["to"] for m in wire.mails] == ["platform@coforge.example, oncall@coforge.example"] and len(wire.to("prod-99")) == 1
    assert [(r["customer_id"], r["event"]) for r in shop.store.notifications("")] == [("", "approval.waiting")] * 2
    # an account's waiting action is the account's business, not the operator's
    assert client.post("/orchestrate", json=EMAIL_RUN, headers=hdr).json()["status"] == "awaiting_approval"
    shop.notifier.wait()
    assert len(wire.mails) == 1 and len(wire.posts) == 1
    # its spend passing a mark is both's: the account has no channel, the operator has two
    monkeypatch.setattr(Pricing, "cost", lambda self, model, usage: 0.40)
    assert client.post("/agents/blog_post_creation/run", json={"inputs": {"topic": "How to claim after storm damage"}}, headers=hdr).status_code == 200
    shop.notifier.wait()
    assert len(wire.mails) == 2 and wire.mails[-1]["subject"] == "Acme has reached its spend cap for " + datetime.now(UTC).strftime("%Y-%m")
    assert [(r["event"], r["channel"]) for r in shop.store.notifications("acme")] == [("spend.alert", "teams"), ("spend.alert", "email")]


# ------------------------------------------------------------------------------------------------ schedules
def test_a_cron_line_names_times_in_a_time_zone():
    from caf.shop.triggers import Cron

    def nxt(line: str, after: str, tz: str = "UTC") -> str:
        return Cron(line).next_after(at(after), tz).isoformat(timespec="minutes")

    assert nxt("0 8 * * 1-5", "2026-11-28T10:00+00:00", "Asia/Kolkata") == "2026-11-30T02:30+00:00"     # Saturday: the next weekday's 08:00 in India
    assert nxt("0 8 * * 1-5", "2026-11-30T02:30+00:00", "Asia/Kolkata") == "2026-12-01T02:30+00:00"     # strictly after
    assert nxt("*/15 9-17 * * mon-fri", "2026-11-27T17:50+00:00") == "2026-11-30T09:00+00:00"
    assert nxt("*/15 9-17 * * mon-fri", "2026-11-30T09:00+00:00") == "2026-11-30T09:15+00:00"
    assert nxt("30 2 29 2 *", "2026-11-28T00:00+00:00") == "2028-02-29T02:30+00:00"                      # the next leap day
    assert nxt("0 0 1 jan,jul *", "2026-11-28T00:00+00:00") == "2027-01-01T00:00+00:00"
    assert nxt("0 9 * * 0", "2026-11-28T00:00+00:00") == nxt("0 9 * * 7", "2026-11-28T00:00+00:00") == "2026-11-29T09:00+00:00"   # Sunday, both ways
    assert nxt("0 0 13 * fri", "2026-11-28T00:00+00:00") == "2026-12-04T00:00+00:00"                     # the 13th or a Friday, as in cron
    assert nxt("@daily", "2026-12-31T23:59+00:00") == "2027-01-01T00:00+00:00" and nxt("@hourly", "2026-11-28T10:00+00:00") == "2026-11-28T11:00+00:00"
    assert nxt("10-20/5 * * * *", "2026-11-28T10:12+00:00") == "2026-11-28T10:15+00:00"
    # clocks: a time the clock skips in spring does not happen that day; one it repeats in autumn happens once
    assert nxt("30 2 * * *", "2027-03-27T12:00+00:00", "Europe/London") == "2027-03-28T01:30+00:00"       # 02:30 exists (BST)
    assert nxt("30 1 * * *", "2027-03-27T12:00+00:00", "Europe/London") == "2027-03-29T00:30+00:00"       # 01:30 does not on the 28th
    assert nxt("30 1 * * *", "2026-10-24T12:00+00:00", "Europe/London") == "2026-10-25T00:30+00:00"
    assert nxt("30 1 * * *", "2026-10-25T00:30+00:00", "Europe/London") == "2026-10-26T01:30+00:00"       # not the second 01:30 of the 25th
    for bad, why in (("0 8 * *", "five fields"), ("61 8 * * *", "outside 0-59"), ("0 24 * * *", "outside 0-23"), ("0 8 31 2 *", "never comes"),
                     ("a b c d e", "not a value"), ("0 8 * * 1-9", "outside 0-7"), ("*/0 * * * *", "not a step"), ("5-1 * * * *", "outside"), ("", "five fields")):
        with pytest.raises(ValueError, match=why):
            Cron(bad)
    with pytest.raises(ValueError, match="not a time zone this server knows"):
        Cron("0 8 * * *").next_after(at("2026-11-28T10:00+00:00"), "Mars/Olympus")


def test_a_server_without_time_zone_data_still_keeps_utc_and_says_what_is_missing(monkeypatch):
    from zoneinfo import ZoneInfoNotFoundError

    from caf.shop import triggers

    def none(name):   # Windows without the tzdata package
        raise ZoneInfoNotFoundError(name)

    monkeypatch.setattr(triggers, "ZoneInfo", none)
    assert triggers.Cron("0 8 * * *").next_after(at("2026-11-28T10:00+00:00"), "UTC").isoformat(timespec="minutes") == "2026-11-29T08:00+00:00"
    with pytest.raises(ValueError, match="pip install tzdata"):
        triggers.zone_of("Asia/Kolkata")


def test_a_schedule_starts_its_run_when_it_is_due_and_once(client, env, monkeypatch):
    from caf.orchestrator import Orchestrator
    from caf.config import get_settings

    hdr = customer(client, policy={"limits": {"runs_per_day": 3}})
    shop, orch = shop_of(), Orchestrator(get_settings())
    made = client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={
        "kind": "schedule", "name": "Morning links", "agent": "utm_generation", "cron": "0 8 * * *", "timezone": "Asia/Kolkata", "inputs": LINKS})
    assert made.status_code == 201, made.text
    trigger = made.json()
    due = at(trigger["next_run_at"])
    assert due.astimezone(UTC).strftime("%H:%M") == "02:30" and "secret" not in trigger and "url" not in trigger
    assert shop.triggers.run_due(orch, now=due - timedelta(seconds=1)) == []                       # not yet
    done = shop.triggers.run_due(orch, now=due + timedelta(seconds=5))
    assert [d["id"] for d in done] == [trigger["id"]] and done[0]["run_id"].startswith("c-acme-")
    assert shop.triggers.run_due(orch, now=due + timedelta(seconds=30)) == []                      # once per due time
    after = shop.triggers.get(trigger["id"])
    assert at(after["next_run_at"]) == due + timedelta(days=1) and (after["runs"], after["last_status"], after["last_run_id"]) == (1, "started", done[0]["run_id"])
    run = settled(client, done[0]["run_id"], hdr)                                                 # it runs on the worker pool: follow it
    assert run["status"] == "completed" and shop.store.run_owner(done[0]["run_id"]) == "acme"
    assert eventually(lambda: [u["surface"] for u in shop.store.recent_usage("acme")]) == ["schedule"]   # metered as the account's, by how it started

    # the service was down for two days: what it missed is skipped and said, never run late
    late = shop.triggers.run_due(orch, now=due + timedelta(days=3, minutes=1))
    assert late == [{"id": trigger["id"], "skipped": True, "due": after["next_run_at"]}]
    after = shop.triggers.get(trigger["id"])
    assert after["runs"] == 1 and after["last_status"].startswith("skipped: it was due") and at(after["next_run_at"]) == due + timedelta(days=4)
    # down for an hour: it runs once when the service is back
    back = shop.triggers.run_due(orch, now=at(after["next_run_at"]) + timedelta(hours=1))
    assert len(back) == 1 and back[0].get("run_id")
    # paused: not run; resumed: from now on, with nothing it missed
    paused = client.patch(f"/shop/admin/api/customers/acme/triggers/{trigger['id']}", json={"status": "paused"}, headers=ADMIN).json()
    assert paused["status"] == "paused" and paused["next_run_at"] is None
    assert shop.triggers.run_due(orch, now=due + timedelta(days=30)) == []
    resumed = shop.triggers.set_status(trigger["id"], "active", "acme", now=due + timedelta(days=30, hours=1))
    assert at(resumed["next_run_at"]) == due + timedelta(days=31)
    # the account's limits hold for a run nobody started by hand: the third run today was the last, and the schedule says why it did not start
    assert client.post("/agents/utm_generation/run", json={"inputs": LINKS}, headers=hdr).status_code == 200
    refused = shop.triggers.run_due(orch, now=at(resumed["next_run_at"]) + timedelta(seconds=1))
    assert "daily limit reached" in refused[0]["error"] and shop.triggers.get(trigger["id"])["last_status"].startswith("not started: daily limit reached")


def test_the_service_runs_what_is_due(env, monkeypatch):
    from caf.api import server

    monkeypatch.setattr(server, "SCHEDULE_TICK_S", 0.05)
    with TestClient(server.create_app()) as c:
        customer(c)
        shop = shop_of()
        trigger = c.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={
            "kind": "schedule", "name": "Links", "agent": "utm_generation", "cron": "@hourly", "inputs": LINKS}).json()
        with sqlite3.connect(env / "data" / "shop.db") as db:                                       # as if its time had come a minute ago
            db.execute("UPDATE triggers SET next_run_at=? WHERE id=?", ((datetime.now(UTC) - timedelta(minutes=1)).isoformat(timespec="seconds"), trigger["id"]))
        until = time.time() + 60
        while not shop.triggers.get(trigger["id"])["runs"] and time.time() < until:
            time.sleep(0.05)
        after = shop.triggers.get(trigger["id"])
        assert after["runs"] == 1 and at(after["next_run_at"]) > datetime.now(UTC)


# ------------------------------------------------------------------------------------------------ webhooks
def test_a_webhook_starts_a_run_once_per_event_for_a_caller_that_knows_its_secret(client, env, monkeypatch):
    hdr = customer(client, policy=TOLD)
    other = customer(client, "other-co")
    shop = shop_of()
    wire = Wire(shop, monkeypatch)
    made = client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json={
        "kind": "webhook", "name": "CMS published a page", "agent": "email_creation", "inputs": {"overview": "Tell customers the new page is live."}})
    assert made.status_code == 201, made.text
    trigger = made.json()
    secret, path = trigger["secret"], "/hooks/" + trigger["id"]
    assert secret.startswith("whk_") and trigger["url"] == "https://cxnova.example/agentshop" + path and trigger["next_run_at"] is None
    # the secret is in that one answer: not in the lists, not in the records
    listed = client.get("/shop/admin/api/customers/acme/triggers", headers=ADMIN).json()
    assert [t["id"] for t in listed] == [trigger["id"]] and "secret" not in listed[0] and listed[0]["url"].endswith(path)
    assert secret.encode() not in (env / "data" / "shop.db").read_bytes()
    assert "secret" not in client.get("/shop/me", headers=hdr).json()["triggers"][0]

    for refused in (client.post(path, json={"id": "evt-0"}), client.post(path, json={}, headers={"Authorization": "Bearer whk_guess"}),
                    client.post(path, json={}, headers={notify.SIGNATURE: notify.sign("whk_guess", b"{}")}),
                    client.post(path, json={}, headers=hdr), client.post("/hooks/trg_0000000000000000", json={}, headers={"Authorization": f"Bearer {secret}"})):
        assert refused.status_code == 404 and refused.json()["detail"] == "no such webhook"          # one answer, whatever was wrong
    first = client.post(path, json={"id": "evt-1", "page": "/home-insurance"}, headers={"Authorization": f"Bearer {secret}"})
    assert first.status_code == 202 and first.json()["repeat"] is False and first.json()["run_id"].startswith("c-acme-")
    again = client.post(path, json={"id": "evt-1", "page": "/home-insurance"}, headers={"Authorization": f"Bearer {secret}"})
    assert again.json() == {"run_id": first.json()["run_id"], "status": "already_received", "repeat": True}      # the sender's retry
    body = json.dumps({"page": "/flood-cover", "inputs": {"overview": "Tell customers flood cover is live."}}).encode()
    signed = client.post(path, content=body, headers={notify.SIGNATURE: notify.sign(secret, body), "Content-Type": "application/json", "Idempotency-Key": "pub-77"})
    assert signed.status_code == 202 and signed.json()["run_id"] != first.json()["run_id"]
    assert client.post(path, content=body, headers={notify.SIGNATURE: notify.sign(secret, body), "Idempotency-Key": "pub-77"}).json()["repeat"] is True
    stale = notify.sign(secret, body, ts=int(time.time()) - 3600)
    assert client.post(path, content=body, headers={notify.SIGNATURE: stale}).status_code == 404                # a recorded call, played back later
    assert client.post(path, content=b"not json", headers={"Authorization": f"Bearer {secret}"}).status_code == 400
    assert client.post(path, content=b"x" * 300_000, headers={"Authorization": f"Bearer {secret}"}).status_code == 413

    # each is the account's run: owned, metered by how it started, and what it proposes waits and is told
    runs = []
    for run_id in (first.json()["run_id"], signed.json()["run_id"]):
        view = settled(client, run_id, hdr)
        runs.append(view)
        assert view["status"] == "awaiting_approval" and client.get(f"/runs/{run_id}", headers=other).status_code == 404
    assert "flood cover is live" in json.dumps(runs[1]["inputs"]) and "event" not in runs[1]["inputs"]          # an agent takes its own inputs
    assert eventually(lambda: len(shop.store.recent_usage("acme")) == 2) and eventually(lambda: len(wire.mails) == 2)
    shop.notifier.wait()
    assert len(wire.mails) == 2 and {u["surface"] for u in shop.store.recent_usage("acme")} == {"webhook"}
    assert shop.triggers.get(trigger["id"])["runs"] == 2

    paused = client.patch(f"/shop/admin/api/customers/acme/triggers/{trigger['id']}", json={"status": "paused"}, headers=ADMIN)
    assert paused.status_code == 200 and client.post(path, json={"id": "evt-9"}, headers={"Authorization": f"Bearer {secret}"}).status_code == 409
    assert client.patch(f"/shop/admin/api/customers/other-co/triggers/{trigger['id']}", json={"status": "active"}, headers=ADMIN).status_code == 404   # not that account's
    assert client.delete(f"/shop/admin/api/customers/acme/triggers/{trigger['id']}", headers=ADMIN).status_code == 200
    assert client.post(path, json={"id": "evt-10"}, headers={"Authorization": f"Bearer {secret}"}).status_code == 404
    actions = [e["action"] for e in client.get("/shop/admin/api/audit", headers=ADMIN).json()["entries"] if e["action"].startswith("trigger.")]
    assert actions == ["trigger.removed", "trigger.paused", "trigger.added"]


def test_a_flow_gets_the_whole_event_and_a_trigger_is_only_for_what_the_account_rents(client, env, monkeypatch):
    from caf.shop import lifecycle

    customer(client, subs=[{"kind": "flow", "item_id": "campaign_launch"}, {"kind": "agent", "item_id": "utm_generation"}])
    shop = shop_of()
    add = lambda body: client.post("/shop/admin/api/customers/acme/triggers", headers=ADMIN, json=body)   # noqa: E731
    assert add({"kind": "webhook", "name": "x", "flow": "website_audit"}).status_code == 403              # not rented
    assert add({"kind": "webhook", "name": "x", "agent": "email_creation"}).status_code == 403
    assert add({"kind": "webhook", "name": "x"}).status_code == 400 and add({"kind": "webhook", "name": "x", "flow": "campaign_launch", "agent": "utm_generation"}).status_code == 400
    assert add({"kind": "sometimes", "name": "x", "agent": "utm_generation"}).status_code == 400
    assert "five fields" in add({"kind": "schedule", "name": "x", "agent": "utm_generation", "cron": "tomorrow"}).text
    assert "time zone" in add({"kind": "schedule", "name": "x", "agent": "utm_generation", "cron": "0 8 * * *", "timezone": "Mars/Olympus"}).text
    assert client.post("/shop/admin/api/customers/nobody/triggers", headers=ADMIN, json={"kind": "webhook", "name": "x", "agent": "utm_generation"}).status_code == 404
    made = add({"kind": "webhook", "name": "Launch on publish", "flow": "campaign_launch", "inputs": {"url": "https://www.meridian-mutual.example/"}}).json()
    seen = {}

    def run_flow(customer, flow_id, inputs, **kw):
        seen.update(flow=flow_id, inputs=inputs, auto_approve=kw.get("auto_approve"), surface=kw.get("surface"), wait=kw.get("wait"))
        return {"run_id": "c-acme-flow-1", "status": "running"}

    with monkeypatch.context() as only_here:
        only_here.setattr(shop, "run_flow", run_flow)
        sent = client.post("/hooks/" + made["id"], json={"id": "evt-1", "page": "/flood", "inputs": {"audience": "Homeowners"}}, headers={"Authorization": f"Bearer {made['secret']}"})
    assert sent.status_code == 202 and sent.json()["run_id"] == "c-acme-flow-1"
    assert seen == {"flow": "campaign_launch", "surface": "webhook", "auto_approve": False, "wait": 0.0,                 # a trigger never approves
                    "inputs": {"url": "https://www.meridian-mutual.example/", "audience": "Homeowners",
                               "event": {"id": "evt-1", "page": "/flood", "inputs": {"audience": "Homeowners"}}}}
    # the subscription ends: the trigger stays and says why it does not start
    assert client.put("/shop/admin/api/customers/acme/subscriptions", json=[{"kind": "agent", "item_id": "utm_generation"}], headers=ADMIN).status_code == 200
    gone = client.post("/hooks/" + made["id"], json={"id": "evt-2"}, headers={"Authorization": f"Bearer {made['secret']}"})
    assert gone.status_code == 403 and shop_of().triggers.get(made["id"])["last_status"].startswith("refused:")
    # erasing the account takes its triggers and what it was told with it
    assert len(shop_of().store.account_rows("acme")["triggers"]) == 1
    lifecycle.erase_account(shop_of(), "acme", dry_run=False)
    assert shop_of().triggers.list("acme") == [] and client.post("/hooks/" + made["id"], json={}, headers={"Authorization": f"Bearer {made['secret']}"}).status_code == 404


# ------------------------------------------------------------------------------------------------ the command line, the screens
def test_the_trigger_and_notify_commands(client, env, monkeypatch, capsys):
    from caf.cli import main

    customer(client, policy=TOLD)
    shop = shop_of()
    wire = Wire(shop, monkeypatch)
    capsys.readouterr()
    assert main(["shop", "triggers", "acme"]) == 0 and "acme has no triggers" in capsys.readouterr().out
    assert main(["shop", "triggers", "acme", "--schedule", "0 8 * * 1-5", "--tz", "Asia/Kolkata", "--agent", "utm_generation", "--name", "Morning links",
                 "--input", "base_url=https://www.meridian-mutual.example/webinar", "--input", 'channels=["email"]']) == 0
    out = capsys.readouterr().out
    assert "'Morning links' runs agent utm_generation at '0 8 * * 1-5' (Asia/Kolkata); next " in out
    made = shop.triggers.list("acme")[0]
    assert made["inputs"] == {"base_url": "https://www.meridian-mutual.example/webinar", "channels": ["email"]}
    assert main(["shop", "triggers", "acme", "--webhook", "--agent", "utm_generation", "--name", "On publish"]) == 0
    out = capsys.readouterr().out
    assert "POST https://cxnova.example/agentshop/hooks/trg_" in out and "Authorization: Bearer whk_" in out and "shown this once" in out
    assert main(["shop", "triggers", "acme", "--webhook", "--name", "nothing to start"]) == 2
    assert main(["shop", "triggers", "acme", "--schedule", "nonsense", "--agent", "utm_generation"]) == 2 and "five fields" in capsys.readouterr().err
    assert main(["shop", "triggers", "acme"]) == 0
    out = capsys.readouterr().out
    assert "Morning links" in out and "On publish" in out and "whk_" not in out
    assert main(["shop", "triggers", "acme", "--pause", made["id"]]) == 0 and shop.triggers.get(made["id"])["status"] == "paused"
    assert main(["shop", "triggers", "acme", "--resume", made["id"]]) == 0 and shop.triggers.get(made["id"])["status"] == "active"
    assert main(["shop", "triggers", "acme", "--delete", made["id"]]) == 0 and len(shop.triggers.list("acme")) == 1
    capsys.readouterr()
    assert main(["shop", "notify", "acme", "--test"]) == 0
    out = capsys.readouterr().out
    assert out.count(" sent") == 3 and "hooks.acme.example" in out and len(wire.posts) == 2 and len(wire.mails) == 1
    assert wire.mails[0]["subject"].endswith(": test") and "This is a test" in wire.mails[0]["body"]
    Wire(shop, monkeypatch, statuses={"": [500] * 9})
    assert main(["shop", "notify", "acme", "--test"]) == 1 and "failed: HTTP 500" in capsys.readouterr().out
    customer(client, "quiet-co")
    assert main(["shop", "notify", "quiet-co", "--test"]) == 1 and "has no channel" in capsys.readouterr().out


def test_the_screens_carry_the_automation(client):
    admin, account, shop_js = client.get("/shop/admin").text, client.get("/shop/account").text, client.get("/shop/static/shop.js").text
    assert '["automation", "Automation"]' in admin and "function automationTab(c)" in admin and "Copy this now: the secret is not shown again" in admin
    assert "Runs that start by themselves" in account and '"trigger.added": "Trigger added"' in shop_js
