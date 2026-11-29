"""The shop's records: customers, API keys, subscriptions, runs, usage and access requests, in one SQLite file.

The file lives at ``$CAF_DATA_DIR/shop.db`` (default ``<home>/data/shop.db``). Every write is a short transaction, so
the API, the CLI and the admin console can share the file. Secrets never land here in clear: API keys are stored as
SHA-256 hashes (the full key is shown once, when issued) and a customer's model credential is stored encrypted
(see caf.shop.secrets) or as the name of an environment variable on the server.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

KEY_PREFIX = "cxn"                 # cxn_<8 id chars>_<40 secret chars>
CUSTOMER_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
RUN_MODES = {"coforge_cloud": 1, "coforge_cloud_customer_model": 2, "customer_cloud": 3}

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, run_mode TEXT NOT NULL DEFAULT 'coforge_cloud',
    status TEXT NOT NULL DEFAULT 'active', contact TEXT DEFAULT '', notes TEXT DEFAULT '',
    policy TEXT NOT NULL DEFAULT '{}', last_check TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id), prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE, label TEXT DEFAULT '', created_at TEXT NOT NULL, last_used_at TEXT, revoked_at TEXT);
CREATE INDEX IF NOT EXISTS api_keys_prefix ON api_keys(prefix);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT NOT NULL REFERENCES customers(id),
    kind TEXT NOT NULL, item_id TEXT NOT NULL, starts_at TEXT NOT NULL, ends_at TEXT, status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL, UNIQUE(customer_id, kind, item_id));
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, surface TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, customer_id TEXT NOT NULL, run_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, agent_version TEXT DEFAULT '', surface TEXT NOT NULL, run_mode TEXT NOT NULL,
    provider TEXT DEFAULT '', status TEXT NOT NULL, llm_calls INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0, duration_ms REAL DEFAULT 0, step_id TEXT NOT NULL DEFAULT '', cost_usd REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS usage_customer_ts ON usage(customer_id, ts);
CREATE TABLE IF NOT EXISTS access_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, name TEXT NOT NULL, company TEXT DEFAULT '',
    email TEXT NOT NULL, items TEXT DEFAULT '[]', run_mode TEXT DEFAULT '', message TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new');
CREATE TABLE IF NOT EXISTS flows (
    id TEXT PRIMARY KEY, data TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, customer_id TEXT NOT NULL, kind TEXT NOT NULL, period TEXT NOT NULL,
    level REAL NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '{}', UNIQUE(customer_id, kind, period, level));
CREATE INDEX IF NOT EXISTS alerts_customer ON alerts(customer_id, id);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, customer_id TEXT NOT NULL DEFAULT '', event TEXT NOT NULL, occasion TEXT NOT NULL,
    channel TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'sending', error TEXT NOT NULL DEFAULT '',
    UNIQUE(customer_id, event, occasion, channel, target));
CREATE INDEX IF NOT EXISTS notifications_customer ON notifications(customer_id, id);
CREATE TABLE IF NOT EXISTS triggers (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '', inputs TEXT NOT NULL DEFAULT '{}', cron TEXT NOT NULL DEFAULT '', timezone TEXT NOT NULL DEFAULT 'UTC',
    secret TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, next_run_at TEXT,
    last_run_at TEXT, last_run_id TEXT NOT NULL DEFAULT '', last_status TEXT NOT NULL DEFAULT '', runs INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS triggers_customer ON triggers(customer_id);
CREATE TABLE IF NOT EXISTS trigger_events (
    trigger_id TEXT NOT NULL, event_key TEXT NOT NULL, run_id TEXT NOT NULL, ts TEXT NOT NULL, PRIMARY KEY (trigger_id, event_key));
"""

SUBSCRIPTION_KINDS = ("agent", "playbook", "flow", "all")   # playbook and flow are the same thing: a flow id


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def todays_id(kind: str, item_id: str) -> str:
    """Today's id for a stored one of this kind (agent, flow). An agent or a flow that was renamed (a pack's `formerly`, caf.packs.model) stays in
    these records under the id it had when the record was written; whoever reads one gets the id it goes by now."""
    from ..packs.model import former_ids

    return former_ids().get(kind, {}).get(item_id, item_id)


def earlier_ids(kind: str, item_id: str) -> list[str]:
    """The ids `item_id` had before, if it was renamed."""
    from ..packs.model import former_ids

    return [old for old, now in former_ids().get(kind, {}).items() if now == item_id]


USAGE_SUMS = ("runs", "ok_runs", "llm_calls", "input_tokens", "output_tokens", "duration_ms", "cost_usd")


def under_todays_ids(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Usage lines per agent, with an agent that was renamed on one line: what ran under its earlier id and what has run
    since are the same agent's runs. The rows themselves are not changed."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for line in lines:
        line = {**line, "agent_id": todays_id("agent", line["agent_id"])}
        key = (line["customer_id"], line["agent_id"], line["run_mode"])
        if key in merged:
            for name in USAGE_SUMS:
                merged[key][name] = (merged[key][name] or 0) + (line[name] or 0)
        else:
            merged[key] = line
    return sorted(merged.values(), key=lambda r: (r["customer_id"], -r["runs"]))   # as the query orders them: by account, most runs first


def _next_month(month: str) -> str:
    """The first day of the month after YYYY-MM."""
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year + mon // 12:04d}-{mon % 12 + 1:02d}-01"


def data_dir(settings: Any = None) -> Path:
    from ..config import data_dir as _data_dir

    return _data_dir(settings)


def policy_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """What a saved policy changed, for the audit log: the parts that differ, by name and never by value (a policy holds
    credentials). `models.provider`, `limits.runs_per_day`, `connections.cms: connected contentful` ...

    Both are read as whole policies first, so a part that was never written and is now written out with its default is
    not reported as a change."""
    try:
        from .policy import CustomerPolicy

        before, after = (CustomerPolicy.model_validate(p or {}).model_dump(mode="json") for p in (before, after))
    except Exception:  # noqa: BLE001 - a stored policy this version cannot read is compared as it is
        pass
    out: list[str] = []
    for part in sorted(set(before) | set(after)):
        old, new = before.get(part), after.get(part)
        if old == new:
            continue
        if part == "connections":
            for kind in sorted(set(old or {}) | set(new or {})):
                a, b = (old or {}).get(kind), (new or {}).get(kind)
                if a != b:
                    out.append(f"connections.{kind}: " + ("disconnected" if b is None else f"connected {b.get('provider')}" if a is None
                                                         else f"changed ({b.get('provider')})"))
        elif isinstance(old, dict) and isinstance(new, dict):
            out += [f"{part}.{k}" for k in sorted(set(old) | set(new)) if old.get(k) != new.get(k)]
        else:
            out.append(part)
    return out


class ShopError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class ShopStore:
    def __init__(self, path: str | Path | None = None, settings: Any = None):
        self.path = Path(path) if path else data_dir(settings) / "shop.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.journal: Any = None   # the audit log's `record`, once the shop's identity is set up (caf.shop.identity)
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.executescript(SCHEMA)
            # earlier releases metered orchestrated runs per agent, not per step: add the step column to old files
            cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
            if "step_id" not in cols:
                con.execute("ALTER TABLE usage ADD COLUMN step_id TEXT NOT NULL DEFAULT ''")
            if "cost_usd" not in cols:   # what each metered step cost, at the price table of the time
                con.execute("ALTER TABLE usage ADD COLUMN cost_usd REAL DEFAULT 0")
            # one usage row per step of a run, however often the run is metered (each settle, each poll)
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS usage_run_step ON usage(run_id, step_id) WHERE step_id <> ''")
            # earlier releases called a rented flow a "playbook" subscription
            con.execute("UPDATE OR IGNORE subscriptions SET kind='flow' WHERE kind='playbook'")
            con.execute("DELETE FROM subscriptions WHERE kind='playbook'")
            con.commit()
        finally:
            con.close()

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """One short transaction. `write`: take the write lock before the first read, for a change that depends on what
        it reads (another process, the command line beside the server, then waits instead of reading the same thing)."""
        with self._lock:
            con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            con.row_factory = sqlite3.Row
            try:
                con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield con
                if con.in_transaction:
                    con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
            finally:
                con.close()

    def _note(self, action: str, *, target: str = "", customer_id: str = "", **detail: Any) -> None:
        """One line for the audit log: a change that was just made. Never a reason for the change itself to fail."""
        if self.journal is None:
            return
        try:
            self.journal(action, target=target, customer_id=customer_id, detail={k: v for k, v in detail.items() if v is not None})
        except Exception:  # noqa: BLE001 - the change is made; the gap in the log is said where the operator looks
            import logging

            logging.getLogger("caf.shop.audit").exception("audit log: could not record %s on %s", action, target or customer_id)

    # ------------------------------------------------------------------------------- customers
    @staticmethod
    def _customer(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["policy"] = json.loads(d.get("policy") or "{}")
        d["last_check"] = json.loads(d["last_check"]) if d.get("last_check") else None
        d["run_mode_number"] = RUN_MODES.get(d["run_mode"], 1)
        return d

    def add_customer(self, customer_id: str, name: str, *, run_mode: str = "coforge_cloud", contact: str = "",
                     notes: str = "", policy: dict[str, Any] | None = None) -> dict[str, Any]:
        customer_id = customer_id.strip().lower()
        if not CUSTOMER_ID.match(customer_id):
            raise ShopError("customer id: lowercase letters, digits and '-' (2 to 63 characters)")
        if run_mode not in RUN_MODES:
            raise ShopError(f"run_mode must be one of {sorted(RUN_MODES)}")
        ts = now_iso()
        with self._db() as db:
            if db.execute("SELECT 1 FROM customers WHERE id=?", (customer_id,)).fetchone():
                raise ShopError(f"customer '{customer_id}' already exists", 409)
            db.execute("INSERT INTO customers(id,name,run_mode,contact,notes,policy,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                       (customer_id, name.strip(), run_mode, contact, notes, json.dumps(policy or {}), ts, ts))
        self._note("customer.created", target=customer_id, customer_id=customer_id, name=name.strip(), run_mode=run_mode)
        return self.get_customer(customer_id)

    def get_customer(self, customer_id: str) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
        if row is None:
            raise ShopError(f"unknown customer '{customer_id}'", 404)
        return self._customer(row)

    def list_customers(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM customers ORDER BY created_at").fetchall()
        return [self._customer(r) for r in rows]

    def update_customer(self, customer_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"name", "run_mode", "status", "contact", "notes", "policy", "last_check"}
        bad = set(fields) - allowed
        if bad:
            raise ShopError(f"cannot update {sorted(bad)}")
        if "run_mode" in fields and fields["run_mode"] not in RUN_MODES:
            raise ShopError(f"run_mode must be one of {sorted(RUN_MODES)}")
        if "status" in fields and fields["status"] not in ("active", "suspended", "ended"):
            raise ShopError("status must be active, suspended or ended")
        values = {k: (json.dumps(v) if k in ("policy", "last_check") and v is not None else v) for k, v in fields.items()}
        values["updated_at"] = now_iso()
        before = self.get_customer(customer_id)
        with self._db() as db:
            db.execute(f"UPDATE customers SET {', '.join(f'{k}=?' for k in values)} WHERE id=?", (*values.values(), customer_id))
        def brief(value: Any) -> Any:
            return value[:197] + "..." if isinstance(value, str) and len(value) > 200 else value

        changed = {k: {"from": brief(before.get(k)), "to": brief(v)} for k, v in fields.items()
                   if k in ("name", "run_mode", "status", "contact", "notes") and before.get(k) != v}
        if changed:
            self._note("customer.updated", target=customer_id, customer_id=customer_id, **changed)
        parts = policy_changes(before.get("policy") or {}, fields["policy"] or {}) if "policy" in fields else []
        if parts:   # a policy saved as it was changed nothing: there is nothing to record
            self._note("policy.saved", target=customer_id, customer_id=customer_id, changed=parts)
        return self.get_customer(customer_id)

    # ------------------------------------------------------------------------------- API keys
    def issue_key(self, customer_id: str, label: str = "") -> tuple[str, dict[str, Any]]:
        """Create a key for a customer. Returns (the full key, its record); the full key is never stored."""
        self.get_customer(customer_id)
        key_id = secrets.token_hex(4)
        full = f"{KEY_PREFIX}_{key_id}_{secrets.token_urlsafe(30)}"
        ts = now_iso()
        with self._db() as db:
            db.execute("INSERT INTO api_keys(id,customer_id,prefix,key_hash,label,created_at) VALUES(?,?,?,?,?,?)",
                       (key_id, customer_id, f"{KEY_PREFIX}_{key_id}", hash_key(full), label, ts))
        self._note("key.issued", target=f"{KEY_PREFIX}_{key_id}", customer_id=customer_id, label=label or None)
        return full, {"id": key_id, "customer_id": customer_id, "prefix": f"{KEY_PREFIX}_{key_id}", "label": label, "created_at": ts}

    def list_keys(self, customer_id: str) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT id,customer_id,prefix,label,created_at,last_used_at,revoked_at FROM api_keys "
                              "WHERE customer_id=? ORDER BY created_at", (customer_id,)).fetchall()
        return [dict(r) for r in rows]

    def revoke_key(self, customer_id: str, key_id: str) -> None:
        with self._db() as db:
            cur = db.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND customer_id=? AND revoked_at IS NULL",
                             (now_iso(), key_id, customer_id))
            if cur.rowcount == 0:
                raise ShopError("unknown or already revoked key", 404)
        self._note("key.revoked", target=f"{KEY_PREFIX}_{key_id}", customer_id=customer_id)

    @staticmethod
    def looks_like_key(token: str) -> bool:
        return bool(token) and token.startswith(f"{KEY_PREFIX}_") and token.count("_") >= 2

    def customer_for_key(self, key: str) -> dict[str, Any] | None:
        """The active customer a key belongs to, or None. Comparison is on the SHA-256 hash."""
        if not self.looks_like_key(key):
            return None
        prefix = "_".join(key.split("_", 2)[:2])
        digest = hash_key(key)
        with self._db() as db:
            row = db.execute("SELECT customer_id, id FROM api_keys WHERE prefix=? AND key_hash=? AND revoked_at IS NULL",
                             (prefix, digest)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (now_iso(), row["id"]))
            cust = db.execute("SELECT * FROM customers WHERE id=?", (row["customer_id"],)).fetchone()
        if cust is None or cust["status"] != "active":
            return None
        return self._customer(cust)

    # ------------------------------------------------------------------------------- subscriptions
    def set_subscriptions(self, customer_id: str, items: list[dict[str, Any]], *, replace: bool = True) -> list[dict[str, Any]]:
        """items: [{kind: agent|flow|all, item_id, ends_at?}] ('all' covers every agent and flow; 'playbook' = 'flow')."""
        self.get_customer(customer_id)
        ts = now_iso()
        with self._db() as db:
            if replace:
                db.execute("DELETE FROM subscriptions WHERE customer_id=?", (customer_id,))
            for item in items:
                kind = str(item.get("kind") or "agent")
                if kind not in SUBSCRIPTION_KINDS:
                    raise ShopError("subscription kind must be agent, flow or all")
                if kind == "playbook":
                    kind = "flow"
                item_id = todays_id(kind, str(item.get("item_id") or ("*" if kind == "all" else "")))
                if not item_id:
                    raise ShopError("subscription needs item_id")
                for old in earlier_ids(kind, item_id):   # the same item, rented under the id it had: this entry takes its place
                    db.execute("DELETE FROM subscriptions WHERE customer_id=? AND kind=? AND item_id=?", (customer_id, kind, old))
                db.execute("INSERT OR REPLACE INTO subscriptions(customer_id,kind,item_id,starts_at,ends_at,status,created_at) "
                           "VALUES(?,?,?,?,?,?,?)", (customer_id, kind, item_id, item.get("starts_at") or ts, item.get("ends_at"),
                                                   item.get("status") or "active", ts))
        now = self.list_subscriptions(customer_id)
        self._note("subscriptions.set", target=customer_id, customer_id=customer_id, replaced=replace,
                   rents=sorted(f"{s['kind']}:{s['item_id']}" for s in now)[:200])
        return now

    def list_subscriptions(self, customer_id: str, *, active_only: bool = False) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM subscriptions WHERE customer_id=? ORDER BY kind, item_id", (customer_id,)).fetchall()
        out = []
        today = now_iso()
        for r in rows:
            d = dict(r)
            d["item_id"] = todays_id(d["kind"], d["item_id"])   # rented under an id that was renamed since: it is that item
            d["current"] = d["status"] == "active" and (not d["ends_at"] or d["ends_at"] >= today[:10])
            if not active_only or d["current"]:
                out.append(d)
        return out

    # ------------------------------------------------------------------------------- runs + usage
    def record_run(self, run_id: str, customer_id: str, surface: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO runs(run_id,customer_id,surface,created_at) VALUES(?,?,?,?)",
                       (run_id, customer_id, surface, now_iso()))

    def run_owner(self, run_id: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT customer_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return row["customer_id"] if row else None

    def run_ids(self, customer_id: str) -> list[str]:
        """Every run on record as this customer's."""
        with self._db() as db:
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs WHERE customer_id=? ORDER BY created_at", (customer_id,)).fetchall()]

    def forget_run(self, run_id: str) -> None:
        """Drop the record of whose run this was (its files are gone: caf.shop.lifecycle). Its lines on the meter stay."""
        with self._db() as db:
            db.execute("DELETE FROM runs WHERE run_id=?", (run_id,))

    # ------------------------------------------------------------------------------- an account's records as a whole
    @staticmethod
    def _tables(db: sqlite3.Connection) -> set[str]:
        return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def counts(self) -> dict[str, int]:
        """How many of each record there are (figures for the inventory; no content)."""
        names = {"customers": "customers", "keys": "api_keys", "run_records": "runs", "usage_rows": "usage", "alerts": "alerts",
                 "people": "users", "audit_entries": "audit"}
        with self._db() as db:
            have = self._tables(db)
            return {label: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) if table in have else 0 for label, table in names.items()}

    def account_rows(self, customer_id: str) -> dict[str, list[dict[str, Any]]]:
        """Everything the records hold on one account, as rows: for an export, and to say what an erasure will remove.
        A key is never in it (only its hash is kept), nor a session's token."""
        selects = {"runs": ("runs", "run_id,surface,created_at", "created_at"),
                   "usage": ("usage", "*", "id"), "alerts": ("alerts", "*", "id"),
                   "subscriptions": ("subscriptions", "kind,item_id,starts_at,ends_at,status,created_at", "id"),
                   "keys": ("api_keys", "id,prefix,label,created_at,last_used_at,revoked_at", "created_at"),
                   "people": ("users", "id,email,name,role,status,created_at,updated_at,last_login_at", "created_at"),
                   "notifications": ("notifications", "ts,event,channel,target,status,error", "id"),
                   "triggers": ("triggers", "id,kind,name,target_kind,target_id,goal,inputs,cron,timezone,status,created_at,last_run_at,runs", "created_at"),
                   "audit": ("audit", "id,ts,actor,action,target,detail,ip", "id")}
        out: dict[str, list[dict[str, Any]]] = {}
        with self._db() as db:
            have = self._tables(db)
            for name, (table, columns, order) in selects.items():
                out[name] = [dict(r) for r in db.execute(f"SELECT {columns} FROM {table} WHERE customer_id=? ORDER BY {order}",
                                                         (customer_id,))] if table in have else []
        return out

    def erase_account(self, customer_id: str, *, keep_usage: bool = False) -> None:
        """Remove an account's records in one step: its people and their sessions, keys, subscriptions, alerts, the
        records of its runs, its lines on the meter (unless kept) and the account itself. The audit log is not touched."""
        with self._db(write=True) as db:
            have = self._tables(db)
            if {"users", "sessions"} <= have:
                db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE customer_id=?)", (customer_id,))
            if "users" in have:
                db.execute("DELETE FROM users WHERE customer_id=?", (customer_id,))
            if "triggers" in have:
                db.execute("DELETE FROM trigger_events WHERE trigger_id IN (SELECT id FROM triggers WHERE customer_id=?)", (customer_id,))
            for table in ("api_keys", "subscriptions", "alerts", "runs", "notifications", "triggers") + (() if keep_usage else ("usage",)):
                db.execute(f"DELETE FROM {table} WHERE customer_id=?", (customer_id,))
            db.execute("DELETE FROM customers WHERE id=?", (customer_id,))

    def record_usage(self, *, customer_id: str, run_id: str, agent_id: str, surface: str, run_mode: str, status: str,
                     metrics: dict[str, Any] | None = None, agent_version: str = "", provider: str = "", step_id: str = "") -> bool:
        """One usage row. With a step_id (a step of an orchestrated run) the row is written once per (run, step): a
        second call for the same step is ignored and returns False."""
        m = metrics or {}
        with self._db() as db:
            cur = db.execute("INSERT OR IGNORE INTO usage(ts,customer_id,run_id,agent_id,agent_version,surface,run_mode,provider,status,"
                             "llm_calls,input_tokens,output_tokens,duration_ms,step_id,cost_usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (now_iso(), customer_id, run_id, agent_id, agent_version, surface, run_mode, provider, status,
                              int(m.get("llm_calls", 0) or 0), int(m.get("input_tokens", 0) or 0), int(m.get("output_tokens", 0) or 0),
                              float(m.get("duration_ms", 0) or 0), step_id or "", float(m.get("cost_usd", 0) or 0)))
        return cur.rowcount > 0

    def metered_steps(self, run_id: str) -> set[str]:
        """The steps of a run that are already on the meter."""
        with self._db() as db:
            rows = db.execute("SELECT step_id FROM usage WHERE run_id=? AND step_id<>''", (run_id,)).fetchall()
        return {r["step_id"] for r in rows}

    def runs_today(self, customer_id: str) -> int:
        """Runs the customer started today (UTC), counted when they start, so runs still going count against the daily
        limit too. The operator's agent checks and flow tests on the customer's model are not the customer's runs."""
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00")
        with self._db() as db:
            row = db.execute("SELECT COUNT(*) AS n FROM runs WHERE customer_id=? AND created_at>=? AND surface<>'check'",
                             (customer_id, since)).fetchone()
        return int(row["n"] or 0)

    def usage_summary(self, customer_id: str | None = None, month: str | None = None) -> dict[str, Any]:
        """Usage per agent for one month (YYYY-MM, default: this month), for one customer or all."""
        month = month or datetime.now(timezone.utc).strftime("%Y-%m")
        start = f"{month}-01"
        year, mon = int(month[:4]), int(month[5:7])
        end = (datetime(year + (mon // 12), (mon % 12) + 1, 1) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        where, params = ["ts>=? AND ts<=?"], [start, end]
        if customer_id:
            where.append("customer_id=?")
            params.append(customer_id)
        with self._db() as db:
            rows = db.execute(f"SELECT customer_id, agent_id, run_mode, COUNT(*) AS runs, "
                              f"SUM(CASE WHEN status IN ('ok','degraded','needs_approval') THEN 1 ELSE 0 END) AS ok_runs, "
                              f"SUM(llm_calls) AS llm_calls, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
                              f"SUM(duration_ms) AS duration_ms, SUM(cost_usd) AS cost_usd FROM usage WHERE {' AND '.join(where)} "
                              f"GROUP BY customer_id, agent_id, run_mode ORDER BY customer_id, runs DESC", params).fetchall()
        lines = under_todays_ids([dict(r) for r in rows])
        for r in lines:
            r["cost_usd"] = round(float(r.get("cost_usd") or 0), 6)
            # what a run that worked cost, the runs that did not included: the spend divided by the outcomes it bought
            r["cost_per_ok_run"] = round(r["cost_usd"] / r["ok_runs"], 6) if r.get("ok_runs") else None
        totals = {"runs": sum(r["runs"] for r in lines), "ok_runs": sum(r["ok_runs"] or 0 for r in lines),
                  "llm_calls": sum(r["llm_calls"] or 0 for r in lines),
                  "input_tokens": sum(r["input_tokens"] or 0 for r in lines), "output_tokens": sum(r["output_tokens"] or 0 for r in lines),
                  "cost_usd": round(sum(r["cost_usd"] for r in lines), 6)}
        totals["cost_per_ok_run"] = round(totals["cost_usd"] / totals["ok_runs"], 6) if totals["ok_runs"] else None
        return {"month": month, "customer_id": customer_id, "lines": lines, "totals": totals}

    def month_cost(self, customer_id: str, month: str | None = None) -> float:
        """What the customer's metered runs cost in a calendar month (UTC; default: this one). The agent checks the
        operator runs on the customer's model are on the meter too: they are billed like any other call."""
        month = month or datetime.now(timezone.utc).strftime("%Y-%m")
        with self._db() as db:
            row = db.execute("SELECT SUM(cost_usd) AS c FROM usage WHERE customer_id=? AND ts>=? AND ts<?",
                             (customer_id, f"{month}-01", _next_month(month))).fetchone()
        return round(float(row["c"] or 0), 6)

    def run_cost(self, run_id: str) -> float:
        """What a run has on the meter so far (the steps that finished)."""
        with self._db() as db:
            row = db.execute("SELECT SUM(cost_usd) AS c FROM usage WHERE run_id=?", (run_id,)).fetchone()
        return round(float(row["c"] or 0), 6)

    # ------------------------------------------------------------------------------- alerts
    def add_alert(self, customer_id: str, kind: str, period: str, level: float, detail: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Record that an account passed a mark (once per account, kind, period and level). The alert, or None when it
        was recorded before."""
        with self._db() as db:
            cur = db.execute("INSERT OR IGNORE INTO alerts(ts,customer_id,kind,period,level,detail) VALUES(?,?,?,?,?,?)",
                             (now_iso(), customer_id, kind, period, float(level), json.dumps(detail or {}, default=str)))
            if not cur.rowcount:
                return None
            row = db.execute("SELECT * FROM alerts WHERE id=?", (cur.lastrowid,)).fetchone()
        return self._alert(row)

    def alerts(self, customer_id: str | None = None, *, period: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Alerts, newest first: one account's or every account's."""
        where, params = [], []
        if customer_id:
            where.append("customer_id=?")
            params.append(customer_id)
        if period:
            where.append("period=?")
            params.append(period)
        with self._db() as db:
            rows = db.execute("SELECT * FROM alerts" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?",
                              (*params, int(limit))).fetchall()
        return [self._alert(r) for r in rows]

    # ------------------------------------------------------------------------------- notifications
    def add_notification(self, customer_id: str, event: str, occasion: str, channel: str, target: str) -> dict[str, Any] | None:
        """Write down that an occasion is being told on a channel. None when it was told there before."""
        with self._db() as db:
            cur = db.execute("INSERT OR IGNORE INTO notifications(ts,customer_id,event,occasion,channel,target) VALUES(?,?,?,?,?,?)",
                             (now_iso(), customer_id or "", event, occasion, channel, target))
            if not cur.rowcount:
                return None
            return dict(db.execute("SELECT * FROM notifications WHERE id=?", (cur.lastrowid,)).fetchone())

    def set_notification(self, row_id: int, status: str, error: str = "") -> None:
        with self._db() as db:
            db.execute("UPDATE notifications SET status=?, error=? WHERE id=?", (status, error, row_id))

    def notifications(self, customer_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """What was told, newest first: one account's ("" is the operator's own), or everything."""
        with self._db() as db:
            if customer_id is None:
                rows = db.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            else:
                rows = db.execute("SELECT * FROM notifications WHERE customer_id=? ORDER BY id DESC LIMIT ?", (customer_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _alert(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        try:
            out["detail"] = json.loads(out.get("detail") or "{}")
        except ValueError:
            out["detail"] = {}
        return out

    def recent_usage(self, customer_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._db() as db:
            if customer_id:
                rows = db.execute("SELECT * FROM usage WHERE customer_id=? ORDER BY id DESC LIMIT ?", (customer_id, limit)).fetchall()
            else:
                rows = db.execute("SELECT * FROM usage ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "agent_id": todays_id("agent", r["agent_id"])} for r in rows]

    # ------------------------------------------------------------------------------- access requests
    def add_request(self, *, name: str, email: str, company: str = "", items: list[str] | None = None, run_mode: str = "",
                    message: str = "") -> dict[str, Any]:
        if not name.strip() or "@" not in email:
            raise ShopError("name and a valid email are required")
        with self._db() as db:
            cur = db.execute("INSERT INTO access_requests(created_at,name,company,email,items,run_mode,message) VALUES(?,?,?,?,?,?,?)",
                             (now_iso(), name.strip()[:200], company.strip()[:200], email.strip()[:200],
                              json.dumps([str(i)[:80] for i in (items or [])][:50]), run_mode[:40], message.strip()[:2000]))
            row = db.execute("SELECT * FROM access_requests WHERE id=?", (cur.lastrowid,)).fetchone()
        return self._request(row)

    @staticmethod
    def _request(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["items"] = json.loads(d.get("items") or "[]")
        return d

    def list_requests(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._db() as db:
            if status:
                rows = db.execute("SELECT * FROM access_requests WHERE status=? ORDER BY id DESC", (status,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM access_requests ORDER BY id DESC").fetchall()
        return [self._request(r) for r in rows]

    def set_request_status(self, request_id: int, status: str) -> None:
        if status not in ("new", "contacted", "converted", "closed"):
            raise ShopError("status must be new, contacted, converted or closed")
        with self._db() as db:
            cur = db.execute("UPDATE access_requests SET status=? WHERE id=?", (status, request_id))
            if cur.rowcount == 0:
                raise ShopError("unknown request", 404)
        self._note("request.status", target=str(request_id), status=status)

    # ------------------------------------------------------------------------------- flows (custom orchestrations)
    @staticmethod
    def _flow(row: sqlite3.Row) -> dict[str, Any]:
        d = json.loads(row["data"])
        d.update(id=row["id"], status=row["status"], version=row["version"], created_at=row["created_at"], updated_at=row["updated_at"])
        return d

    def list_flows(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM flows ORDER BY created_at").fetchall()
        return [self._flow(r) for r in rows]

    def get_flow(self, flow_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM flows WHERE id=?", (flow_id,)).fetchone()
        return self._flow(row) if row else None

    def save_flow(self, flow: dict[str, Any]) -> dict[str, Any]:
        """Insert or update a custom flow (the dict is the Flow model dumped). The version goes up on every change."""
        flow_id = flow["id"]
        ts = now_iso()
        with self._db() as db:
            row = db.execute("SELECT version, created_at, status FROM flows WHERE id=?", (flow_id,)).fetchone()
            data = {k: v for k, v in flow.items() if k not in ("id", "status", "version", "created_at", "updated_at")}
            if row is None:
                db.execute("INSERT INTO flows(id,data,status,version,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           (flow_id, json.dumps(data), flow.get("status") or "draft", 1, ts, ts))
            else:
                db.execute("UPDATE flows SET data=?, status=?, version=?, updated_at=? WHERE id=?",
                           (json.dumps(data), flow.get("status") or row["status"], int(row["version"]) + 1, ts, flow_id))
        saved = self.get_flow(flow_id)
        self._note("flow.saved", target=flow_id, version=(saved or {}).get("version"), status=(saved or {}).get("status"))
        return saved  # type: ignore[return-value]

    def set_flow_status(self, flow_id: str, status: str, *, published_at: str | None = None) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute("SELECT data FROM flows WHERE id=?", (flow_id,)).fetchone()
            if row is None:
                raise ShopError(f"unknown flow '{flow_id}'", 404)
            data = json.loads(row["data"])
            if published_at is not None:
                data["published_at"] = published_at
            db.execute("UPDATE flows SET data=?, status=?, updated_at=? WHERE id=?", (json.dumps(data), status, now_iso(), flow_id))
        self._note("flow.published" if status == "published" else "flow.unpublished", target=flow_id)
        return self.get_flow(flow_id)  # type: ignore[return-value]

    def delete_flow(self, flow_id: str) -> None:
        with self._db() as db:
            cur = db.execute("DELETE FROM flows WHERE id=?", (flow_id,))
            if cur.rowcount == 0:
                raise ShopError(f"unknown flow '{flow_id}'", 404)
            db.execute("DELETE FROM subscriptions WHERE kind='flow' AND item_id=?", (flow_id,))
        self._note("flow.deleted", target=flow_id)

    def flow_subscribers(self, flow_id: str) -> list[str]:
        with self._db() as db:
            rows = db.execute("SELECT DISTINCT customer_id FROM subscriptions WHERE kind='flow' AND item_id=? AND status='active'",
                              (flow_id,)).fetchall()
        return [r["customer_id"] for r in rows]
