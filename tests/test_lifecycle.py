"""What the layer keeps, for how long, and how it leaves (caf.shop.lifecycle): the inventory, retention, an account's
export and its erasure, and a backup that can be opened.

The tests build a small server: two accounts with runs of their own, one of them with a run that still waits for an
approval, and the operator's own run beside them. No live model is called.
"""

from __future__ import annotations

import json
import sqlite3
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"Authorization": "Bearer admin-t0ken"}
LINKS = {"inputs": {"base_url": "https://www.meridian-mutual.example/webinar", "channels": ["email"]}}
SECRET = "sk-live-0123456789abcdef"       # a credential in a policy: it must never leave in an export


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
    for name in ("CAF_KEEP_RUN_FILES_DAYS", "CAF_KEEP_RUNS_DAYS", "CAF_SPEND_PER_RUN", "CAF_AUTO_APPROVE", "CAF_RUN_STORE"):
        monkeypatch.delenv(name, raising=False)
    reset_settings_cache()
    reset_shops()
    yield tmp_path
    reset_settings_cache()
    reset_shops()


def serve(env) -> dict:
    """Two accounts and the operator, each with runs. Returns the keys and the run ids."""
    from caf.api.server import create_app

    made: dict = {"keys": {}, "runs": {}}
    with TestClient(create_app()) as c:
        for cid in ("acme", "other-co"):
            assert c.post("/shop/admin/api/customers", json={"id": cid, "name": cid.title()}, headers=ADMIN).status_code == 201
            assert c.put(f"/shop/admin/api/customers/{cid}/subscriptions", json=[{"kind": "all"}], headers=ADMIN).status_code == 200
            key = c.post(f"/shop/admin/api/customers/{cid}/keys", json={"label": "test"}, headers=ADMIN).json()["key"]
            made["keys"][cid] = key
            hdr = {"Authorization": f"Bearer {key}"}
            done = c.post("/agents/utm_generation/run", json=LINKS, headers=hdr).json()
            waiting = c.post("/orchestrate", json={"goal": "Write the launch e-mail", "agent": "email_creation",
                                                   "inputs": {"overview": "Invite homeowners to the flood webinar, with a checklist."}}, headers=hdr).json()
            assert done["status"] == "ok" and waiting["status"] == "awaiting_approval"
            made["runs"][cid] = {"done": done["run_id"], "waiting": waiting["run_id"]}
        made["runs"]["operator"] = c.post("/agents/utm_generation/run", json=LINKS, headers=ADMIN).json()["run_id"]
    return made


def parts():
    from caf.config import get_settings
    from caf.orchestrator import Orchestrator
    from caf.shop import get_shop

    settings = get_settings()
    return settings, get_shop(settings), Orchestrator(settings)


def in_days(n: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=n)


# ------------------------------------------------------------------------------------------------ what is kept
def test_the_inventory_says_what_is_kept_for_whom_and_for_how_long(env, monkeypatch):
    from caf.config import reset_settings_cache
    from caf.shop import lifecycle

    serve(env)
    settings, shop, orch = parts()
    shop.set_policy("acme", {"data": {"keep_run_records_days": 30}})
    inv = lifecycle.inventory(shop, orch)
    assert inv["runs"]["folders"] == 5 and inv["runs"]["bytes"] > 0 and inv["runs"]["oldest"][:4] == str(datetime.now(timezone.utc).year)
    assert inv["records"]["customers"] == 2 and inv["records"]["keys"] == 2 and inv["records"]["run_records"] == 4 and inv["records"]["usage_rows"] == 4
    assert inv["records"]["shop_db_bytes"] > 0 and inv["server_keep_files_days"] == 0 and inv["store_keep_runs_days"] == 30
    accounts = {a["customer_id"]: a for a in inv["accounts"]}
    assert (accounts["acme"]["runs"], accounts["acme"]["keep_days"], accounts["acme"]["keep_set_by"]) == (2, 30, "policy")
    assert (accounts["other-co"]["runs"], accounts["other-co"]["keep_days"], accounts["other-co"]["keep_set_by"]) == (2, 0, None)
    assert inv["operator"]["runs"] == 1 and inv["no_account"] == []
    # the server's own setting is what an account without one follows; an account's own still holds
    monkeypatch.setenv("CAF_KEEP_RUN_FILES_DAYS", "90")
    reset_settings_cache()
    settings, shop, orch = parts()
    assert lifecycle.retention(shop, "other-co") == {"days": 90, "set_by": "server"} and lifecycle.retention(shop, "acme") == {"days": 30, "set_by": "policy"}
    assert lifecycle.retention(shop, None) == {"days": 90, "set_by": "server"} and lifecycle.retention(shop, "gone-co") == {"days": 90, "set_by": "server"}
    # a policy cannot say zero days: unset means the server's setting
    from caf.shop import ShopError

    with pytest.raises((ShopError, ValueError)):
        shop.set_policy("acme", {"data": {"keep_run_records_days": 0}})


# ------------------------------------------------------------------------------------------------ retention
def test_runs_past_their_days_go_and_a_run_that_is_still_open_stays(env):
    from caf.shop import ShopError, lifecycle

    made = serve(env)
    settings, shop, orch = parts()
    shop.set_policy("acme", {"data": {"keep_run_records_days": 30}})
    runs = Path(settings.runs_dir)
    acme, other = made["runs"]["acme"], made["runs"]["other-co"]

    assert lifecycle.prune(shop, orchestrator=orch, dry_run=False)["runs"] == 0                          # nothing is old yet
    assert lifecycle.prune(shop, orchestrator=orch, now=in_days(29), dry_run=False)["runs"] == 0
    looked = lifecycle.prune(shop, orchestrator=orch, now=in_days(45))                                   # a dry run says what would go
    assert looked["dry_run"] and [(r["run_id"], r["customer_id"], r["kept_days"]) for r in looked["removed"]] == [(acme["done"], "acme", 30)]
    assert looked["kept_open"] == 1 and looked["bytes"] > 0 and (runs / acme["done"]).is_dir()            # and removes nothing
    with pytest.raises(ShopError):
        lifecycle.prune(shop, now=in_days(45), dry_run=False)                                             # not without the run index
    with pytest.raises(ShopError):
        lifecycle.prune(shop, orchestrator=orch, older_than_days=0)

    done = lifecycle.prune(shop, orchestrator=orch, now=in_days(45), dry_run=False)
    assert done["runs"] == 1 and not (runs / acme["done"]).exists() and shop.store.run_owner(acme["done"]) is None
    assert (runs / acme["waiting"]).is_dir() and shop.store.run_owner(acme["waiting"]) == "acme"          # it still waits for a person
    assert {r["run_id"] for r in orch.store.list(limit=100)} >= {acme["waiting"], other["waiting"]}
    assert (runs / other["done"]).is_dir() and (runs / made["runs"]["operator"]).is_dir()                 # no retention says otherwise
    assert len(shop.store.account_rows("acme")["usage"]) == 2                                              # the meter keeps its lines
    entry = shop.identity.audit(customer_id="acme", action="runs.pruned")[0]
    assert entry["actor"] == "retention" and entry["detail"] == {"older_than_days": 30, "runs": 1}
    assert lifecycle.prune(shop, orchestrator=orch, now=in_days(45), dry_run=False)["runs"] == 0          # gone is gone

    # a one-off clean-up by one number, for one account; the open run still stays
    assert lifecycle.prune(shop, orchestrator=orch, older_than_days=7, customer_id="other-co", now=in_days(8), dry_run=False)["runs"] == 1
    assert not (runs / other["done"]).exists() and (runs / other["waiting"]).is_dir() and (runs / made["runs"]["operator"]).is_dir()
    # once its action is decided the run has ended, and then its days count
    orch.resume(acme["waiting"], {"*": "reject"})
    done = lifecycle.prune(shop, orchestrator=orch, now=in_days(45), dry_run=False)
    assert [r["run_id"] for r in done["removed"]] == [acme["waiting"]] and acme["waiting"] not in {r["run_id"] for r in orch.store.list(limit=100)}


def test_the_service_removes_runs_past_their_days_when_it_starts(env, monkeypatch):
    from caf.api.server import create_app
    from caf.config import reset_settings_cache

    made = serve(env)
    settings, shop, _ = parts()
    runs = Path(settings.runs_dir)
    old = "c-acme-20200102-030405-abcdef"                         # a run of acme's from 2020, and one of the operator's
    for run_id, owner in ((old, "acme"), ("run-20200102-030405-abcdef", None)):
        (runs / run_id).mkdir()
        (runs / run_id / "trace.jsonl").write_text("{}\n")
        if owner:
            shop.store.record_run(run_id, owner, "api")
    for own in ("_tasks", "_kept-20200102-030405-abcdef"):          # a store of the layer's own is no run, whatever its age or its name
        (runs / own).mkdir(exist_ok=True)

    def wait_gone(path: Path) -> bool:
        for _ in range(100):
            if not path.exists():
                return True
            time.sleep(0.05)
        return False

    with TestClient(create_app()):
        time.sleep(0.4)
    assert (runs / old).is_dir()                                   # nothing says how long to keep: kept
    shop.set_policy("acme", {"data": {"keep_run_records_days": 365}})
    with TestClient(create_app()):
        assert wait_gone(runs / old)
    assert (runs / "run-20200102-030405-abcdef").is_dir() and (runs / made["runs"]["acme"]["done"]).is_dir() and (runs / "_tasks").is_dir()
    monkeypatch.setenv("CAF_KEEP_RUN_FILES_DAYS", "400")
    reset_settings_cache()
    with TestClient(create_app()):
        assert wait_gone(runs / "run-20200102-030405-abcdef")
    assert (runs / made["runs"]["operator"]).is_dir() and (runs / "_tasks").is_dir() and (runs / "_kept-20200102-030405-abcdef").is_dir()


# ------------------------------------------------------------------------------------------------ export
def seed_extras(settings, shop, key_text: str) -> None:
    """What else an account can have: a model credential in its policy, a person, a workspace, files its agents kept."""
    from caf.packs import workspace
    from caf.shop import lifecycle

    shop.set_policy("acme", {"models": {"provider": "openai", "api_key": SECRET, "tiers": {"balanced": "gpt-5-mini"}},
                             "data": {"keep_run_records_days": 30}})
    shop.identity.add_user("dana@acme.example", role="owner", customer_id="acme", name="Dana Reyes")
    mine = lifecycle.account_places(settings, "acme")
    mine["workspace"].parent.mkdir(parents=True, exist_ok=True)
    mine["workspace"].write_text(json.dumps({"organisation": "Acme Mutual", "sites": ["acme.example"]}), encoding="utf-8")
    assert workspace.load("acme", settings)["organisation"] == "Acme Mutual"
    (mine["kept_between_runs"] / "_store").mkdir(parents=True)
    with sqlite3.connect(mine["kept_between_runs"] / "_store" / "caf.sqlite") as db:
        db.execute("CREATE TABLE kept (k TEXT, v TEXT)")
        db.execute("INSERT INTO kept VALUES ('quote', 'Flood cover is not a luxury.')")
    (mine["kept_between_runs"] / "_esp").mkdir()
    (mine["kept_between_runs"] / "_esp" / "export.json").write_text('{"subject": "Get flood-ready"}')
    (mine["docuinsights"] / "cases" / "CLAIM-1").mkdir(parents=True)
    (mine["docuinsights"] / "cases" / "CLAIM-1" / "case.json").write_text('{"reference": "CLAIM-1"}')


def test_an_export_holds_what_is_kept_on_the_account_and_no_secret(env):
    from caf.shop import ShopError, lifecycle

    made = serve(env)
    settings, shop, orch = parts()
    seed_extras(settings, shop, made["keys"]["acme"])
    out = lifecycle.export_account(shop, "acme", env / "out", orchestrator=orch)
    assert Path(out["file"]).parent == env / "out" and Path(out["file"]).name.startswith("acme-") and out["bytes"] > 0
    assert (out["runs"], out["usage"], out["people"], out["kept_files"], out["docuinsights_files"]) == (2, 2, 1, 2, 1) and out["run_files"] >= 3
    with zipfile.ZipFile(out["file"]) as z:
        names = set(z.namelist())
        text = {n: z.read(n).decode("utf-8", "replace") for n in names}
    acme = made["runs"]["acme"]
    assert {"README.txt", "account.json", "usage.jsonl", "alerts.jsonl", "audit.jsonl", "runs.jsonl", "workspace.json", "kept/_esp/export.json",
            "kept/_store/caf.sqlite", "docuinsights/cases/CLAIM-1/case.json", f"runs/{acme['done']}/trace.jsonl", f"runs/{acme['waiting']}/trace.jsonl"} <= names
    assert not any(made["runs"]["other-co"]["done"] in n or made["runs"]["operator"] in n for n in names)        # nobody else's
    account = json.loads(text["account.json"])
    assert account["customer"]["id"] == "acme" and account["retention"] == {"days": 30, "set_by": "policy"}
    assert [p["email"] for p in account["people"]] == ["dana@acme.example"] and account["keys"][0]["prefix"] and "key_hash" not in account["keys"][0]
    assert account["policy"]["models"]["api_key"] == "***"
    everything = "\n".join(text.values())
    assert SECRET not in everything and made["keys"]["acme"] not in everything and made["keys"]["other-co"] not in everything
    assert "other-co" not in text["usage.jsonl"] and len(text["usage.jsonl"].splitlines()) == 2
    assert {json.loads(line)["run_id"] for line in text["runs.jsonl"].splitlines()} >= {acme["waiting"]}
    assert shop.identity.audit(customer_id="acme", action="account.exported")[0]["detail"]["runs"] == 2
    # to a named file; and an account that is not there
    named = lifecycle.export_account(shop, "other-co", env / "out" / "other.zip", orchestrator=orch)
    assert named["file"].endswith("other.zip") and named["people"] == 0
    with pytest.raises(ShopError):
        lifecycle.export_account(shop, "nobody", env / "out")


# ------------------------------------------------------------------------------------------------ erasure
def test_erasing_an_account_removes_it_everywhere_but_the_audit_log(env):
    from caf.api.server import create_app
    from caf.shop import ShopError, lifecycle

    made = serve(env)
    settings, shop, orch = parts()
    seed_extras(settings, shop, made["keys"]["acme"])
    session = shop.identity.start_session(shop.identity.user_by_email("dana@acme.example"))
    runs, mine = Path(settings.runs_dir), lifecycle.account_places(settings, "acme")
    acme, other = made["runs"]["acme"], made["runs"]["other-co"]
    before = len(shop.identity.audit(customer_id="acme"))

    def in_db(name: str, sql: str, *args) -> int:
        with sqlite3.connect(env / "data" / name) as db:
            return int(db.execute(sql, args).fetchone()[0])

    # two ways a run's records can be out of step, and both are still cleaned up: a run the index has lost but whose
    # state is still kept (acme's), and a run the shop no longer names but the index still lists (the other account's)
    assert in_db("orchestrator.db", "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", acme["waiting"]) > 0
    orch.store.forget(acme["waiting"])
    shop.store.forget_run(other["waiting"])
    assert in_db("shop.db", "SELECT COUNT(*) FROM sessions") == 1

    looked = lifecycle.erase_account(shop, "acme", orchestrator=orch)                 # a dry run says what would go
    assert looked["dry_run"] and (looked["run_folders"], looked["runs"], looked["usage"], looked["people"], looked["keys"]) == (2, 2, 2, 1, 1)
    assert looked["workspace"] and looked["kept_between_runs"] and looked["docuinsights"] and looked["audit_entries_kept"] == before
    assert (runs / acme["done"]).is_dir() and shop.store.get_customer("acme")["id"] == "acme" and mine["workspace"].exists()

    done = lifecycle.erase_account(shop, "acme", orchestrator=orch, dry_run=False)
    assert done["left_behind"] == [] and not done["dry_run"]
    assert not (runs / acme["done"]).exists() and not (runs / acme["waiting"]).exists()
    assert not mine["workspace"].exists() and not mine["kept_between_runs"].exists() and not mine["docuinsights"].exists()
    with pytest.raises(ShopError):
        shop.store.get_customer("acme")
    rows = shop.store.account_rows("acme")
    assert {k: len(v) for k, v in rows.items() if k != "audit"} == {"runs": 0, "usage": 0, "alerts": 0, "subscriptions": 0, "keys": 0, "people": 0,
                                                                      "notifications": 0, "triggers": 0}
    assert shop.identity.user_by_email("dana@acme.example") is None and shop.identity.session_user(session) is None
    assert in_db("shop.db", "SELECT COUNT(*) FROM sessions") == 0 and in_db("shop.db", "SELECT COUNT(*) FROM users") == 0
    assert not {acme["done"], acme["waiting"]} & {r["run_id"] for r in orch.store.list(limit=100)}
    assert in_db("orchestrator.db", "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", acme["waiting"]) == 0
    # the log keeps what happened on the account, says that it was erased, and still proves itself
    log = shop.identity.audit(customer_id="acme")
    assert len(log) == before + 1 and log[0]["action"] == "account.erased" and log[0]["detail"]["run_folders"] == 2
    assert shop.identity.verify()["ok"] is True
    # its key opens nothing, and the other account is as it was
    with TestClient(create_app()) as c:
        assert c.get("/shop/me", headers={"Authorization": f"Bearer {made['keys']['acme']}"}).status_code in (401, 403)
        still = c.get("/shop/me", headers={"Authorization": f"Bearer {made['keys']['other-co']}"})
        assert still.status_code == 200 and still.json()["usage"]["totals"]["runs"] == 2
    assert (runs / other["done"]).is_dir() and (runs / other["waiting"]).is_dir() and (runs / made["runs"]["operator"]).is_dir()
    with pytest.raises(ShopError):
        lifecycle.erase_account(shop, "acme", orchestrator=orch, dry_run=False)        # there is nothing left to erase
    # the lines on the meter can stay: what an invoice rests on, with nothing else of the account
    kept = lifecycle.erase_account(shop, "other-co", orchestrator=orch, keep_usage=True, dry_run=False)
    assert kept["usage"] == 0 and kept["usage_kept"] == 2 and len(shop.store.account_rows("other-co")["usage"]) == 2
    assert shop.store.list_customers() == [] and not (runs / other["done"]).exists()
    assert orch.store.list(limit=100) == [] and in_db("orchestrator.db", "SELECT COUNT(*) FROM checkpoints") == 0
    assert lifecycle.inventory(shop, orch)["runs"]["folders"] == 1                      # the operator's own run is all that is left


# ------------------------------------------------------------------------------------------------ backup
def test_a_backup_is_a_copy_that_can_be_opened(env):
    from caf.shop import ShopError, lifecycle

    made = serve(env)
    settings, shop, _ = parts()
    seed_extras(settings, shop, made["keys"]["acme"])
    done = lifecycle.backup(settings, env / "backups")
    folder = Path(done["folder"])
    assert done["ok"] and folder.parent == env / "backups" and folder.name.startswith("cxnova-backup-") and done["bytes"] > 0
    checked = {d["file"]: d["check"] for d in done["databases"]}
    assert checked == {"data/shop.db": "ok", "data/orchestrator.db": "ok", "runs/_customers/acme/_store/caf.sqlite": "ok"}
    with sqlite3.connect(folder / "data" / "shop.db") as db:                                # the copy is a database, with the accounts in it
        assert {r[0] for r in db.execute("SELECT id FROM customers")} == {"acme", "other-co"}
        assert db.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 4
    with sqlite3.connect(folder / "runs" / "_customers" / "acme" / "_store" / "caf.sqlite") as db:
        assert db.execute("SELECT v FROM kept").fetchone()[0] == "Flood cover is not a luxury."
    with sqlite3.connect(env / "data" / "orchestrator.db") as live, sqlite3.connect(folder / "data" / "orchestrator.db") as copy:
        # the live file writes ahead into a second file; the copy is one plain file, with nothing beside it to carry along
        assert live.execute("PRAGMA journal_mode").fetchone()[0] == "wal" and copy.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert (folder / "data" / "workspaces" / "acme.json").is_file() and (folder / "runs" / made["runs"]["acme"]["done"] / "trace.jsonl").is_file()
    assert (folder / "runs" / "_customers" / "acme" / "_esp" / "export.json").read_text() == '{"subject": "Get flood-ready"}'
    assert not list(folder.rglob("*-wal")) and not list(folder.rglob("*-shm")) and not list(folder.rglob(".env"))
    manifest = json.loads((folder / "backup.json").read_text())
    assert manifest["ok"] is True and manifest["files"] == done["files"] > 5 and manifest["run_files"] is True
    plain = [f for f in folder.rglob("*") if f.is_file() and f.suffix not in (".db", ".sqlite") and f.name != "backup.json"]
    assert len(plain) == done["files"]                                                      # a database is copied one way only
    # the records alone
    small = lifecycle.backup(settings, env / "records-only", runs=False)
    assert small["ok"] and not (Path(small["folder"]) / "runs").exists() and [d["file"] for d in small["databases"]] == ["data/orchestrator.db", "data/shop.db"]
    # never inside what it copies, and nothing is left behind by the refusal
    for inside in (Path(settings.runs_dir) / "bk", env / "data" / "bk"):
        with pytest.raises(ShopError):
            lifecycle.backup(settings, inside)
        assert not inside.exists()


def test_a_backup_of_run_files_kept_inside_the_data_folder_copies_them_once(env, monkeypatch):
    from caf.config import reset_settings_cache
    from caf.shop import lifecycle, reset_shops

    monkeypatch.setenv("CAF_RUNS_DIR", str(env / "data" / "runs"))
    reset_settings_cache()
    reset_shops()
    made = serve(env)
    settings, _, _ = parts()
    done = lifecycle.backup(settings, env / "backups")
    folder = Path(done["folder"])
    assert done["ok"] and (folder / "data" / "runs" / made["runs"]["acme"]["done"] / "trace.jsonl").is_file() and not (folder / "runs").exists()
    small = lifecycle.backup(settings, env / "records-only", runs=False)
    assert small["ok"] and not (Path(small["folder"]) / "data" / "runs").exists() and (Path(small["folder"]) / "data" / "shop.db").is_file()


# ------------------------------------------------------------------------------------------------ the command line, the screens
def test_the_data_commands(env, capsys):
    from caf.cli import main

    made = serve(env)
    settings, shop, _ = parts()
    shop.set_policy("acme", {"data": {"keep_run_records_days": 30}})
    capsys.readouterr()
    assert main(["data", "where"]) == 0
    out = capsys.readouterr().out
    assert "2 accounts, 2 keys" in out and "5 runs" in out and "kept for good unless an account's policy says otherwise" in out
    assert "kept 30 days (policy)" in out and "(the operator's own runs)" in out
    assert main(["data", "where", "--json"]) == 0 and json.loads(capsys.readouterr().out)["runs"]["folders"] == 5

    assert main(["data", "prune"]) == 0
    out = capsys.readouterr().out
    assert "would remove 0 run(s)" in out and "No retention is set on the server" in out
    assert main(["data", "prune", "--older-than", "0"]) == 2 and "1 or more" in capsys.readouterr().err
    old = Path(settings.runs_dir) / "run-20200102-030405-abcdef"
    old.mkdir()
    (old / "trace.jsonl").write_text("{}\n")
    assert main(["data", "prune", "--older-than", "30"]) == 0
    out = capsys.readouterr().out
    assert "would remove 1 run(s)" in out and "Nothing was removed: add --yes" in out and old.is_dir()
    assert main(["data", "prune", "--older-than", "30", "--customer", "acme", "--yes"]) == 0 and old.is_dir()       # not acme's
    assert main(["data", "prune", "--older-than", "30", "--yes"]) == 0
    assert "removed 1 run(s)" in capsys.readouterr().out and not old.exists()

    assert main(["data", "export", "acme", str(env / "acme.zip")]) == 0
    assert "exported acme to" in capsys.readouterr().out and zipfile.is_zipfile(env / "acme.zip")
    assert main(["data", "export", "nobody", str(env / "x.zip")]) == 2

    assert main(["data", "erase", "acme"]) == 0
    out = capsys.readouterr().out
    assert "would erase acme (Acme): 2 run folder(s)" in out and "Nothing was removed. This cannot be undone" in out
    assert shop.store.get_customer("acme")["id"] == "acme" and (Path(settings.runs_dir) / made["runs"]["acme"]["done"]).is_dir()
    assert main(["data", "erase", "acme", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "erased acme (Acme)" in out and "now says that it was erased" in out and not (Path(settings.runs_dir) / made["runs"]["acme"]["done"]).exists()
    assert main(["data", "erase", "acme", "--yes"]) == 2

    assert main(["data", "backup", str(env / "bk")]) == 0
    out = capsys.readouterr().out
    assert "data/shop.db" in out and "check: ok" in out and "The keys in .env are not in it" in out
    assert main(["data", "backup", str(Path(settings.runs_dir) / "bk")]) == 2


def test_an_account_is_told_how_long_its_runs_are_kept(env):
    from caf.api.server import create_app

    made = serve(env)
    _, shop, _ = parts()
    shop.set_policy("acme", {"data": {"keep_run_records_days": 30}})
    with TestClient(create_app()) as c:
        assert c.get("/shop/me", headers={"Authorization": f"Bearer {made['keys']['acme']}"}).json()["retention"] == {"days": 30, "set_by": "policy"}
        assert c.get("/shop/me", headers={"Authorization": f"Bearer {made['keys']['other-co']}"}).json()["retention"] == {"days": 0, "set_by": None}
        assert c.get("/shop/admin/api/customers/acme", headers=ADMIN).json()["retention"]["days"] == 30
        page = c.get("/shop/account").text
    assert '"Runs kept"' in page and "then their files and records are removed" in page and "until removed by hand" in page
