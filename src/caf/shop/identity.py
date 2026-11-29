"""People, and what was done by whom.

* **Users.** A person is known by e-mail and belongs to one account: the operator's staff (`admin`, `viewer`) or one
  customer (`owner`, `approver`, `member`, `viewer`). There are no passwords here: a person proves who they are to the
  organisation's identity provider (OpenID Connect, see `caf.shop.oidc`) and this layer keeps a session for them.
  Customer keys (`cxn_...`) and the operator token stay what they were: credentials of a system, not of a person.
* **Sessions.** A sign-in yields a session token (`cxs_...`), stored as a hash, valid for a working day, ended on sign-out
  and whenever the person's role or status changes.
* **The audit log.** Every administrative change and every decision on a held action is written down with who made it,
  from where and when. Each entry carries the hash of the one before it, so an entry that was altered or removed shows
  when the chain is checked (`verify`).
* **The layer's signing key.** One ES256 key, generated on first use and kept sealed with CAF_SECRET_KEY, signs the A2A
  agent card; its public half is published as a JSON Web Key Set.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core import jose, vault
from . import context as shop_context
from .store import ShopError, ShopStore, now_iso

OPERATOR_ROLES = ("admin", "viewer")
CUSTOMER_ROLES = ("owner", "approver", "member", "viewer")
# what each role may do: view (read), run (start runs), approve (decide held actions), manage (the people of the account),
# operate (everything the operator token can)
CAN = {"admin": ("view", "run", "approve", "manage", "operate"), "owner": ("view", "run", "approve", "manage"),
       "approver": ("view", "run", "approve"), "member": ("view", "run"), "viewer": ("view",)}
ROLE_SAYS = {"operator": {"admin": "Everything the operator token can do, on every account", "viewer": "Sees everything, changes nothing"},
             "customer": {"owner": "Runs agents, decides held actions, and manages the account's people",
                          "approver": "Runs agents and decides held actions", "member": "Runs agents; cannot decide held actions",
                          "viewer": "Sees the account's runs and results; starts nothing"}}
SESSION_PREFIX = "cxs"
EMAIL = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")
GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, customer_id TEXT NOT NULL DEFAULT '', email TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', issuer TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_login_at TEXT);
CREATE INDEX IF NOT EXISTS users_customer ON users(customer_id);
CREATE INDEX IF NOT EXISTS users_identity ON users(issuer, subject);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    last_seen_at TEXT, revoked_at TEXT, ip TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS auth_states (
    state TEXT PRIMARY KEY, nonce TEXT NOT NULL, verifier TEXT NOT NULL, next TEXT NOT NULL DEFAULT '', binding TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT NOT NULL, customer_id TEXT NOT NULL DEFAULT '', action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}', ip TEXT NOT NULL DEFAULT '', prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_customer ON audit(customer_id, id);
CREATE TABLE IF NOT EXISTS sealed (name TEXT PRIMARY KEY, value TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def role_can(role: str, what: str) -> bool:
    return what in CAN.get(role, ())


def default_actor() -> str:
    """Who is acting when no request says so: the person at this machine's command line."""
    try:
        return f"cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001 - no user database entry (a container): still the command line
        return "cli"


def _entry_hash(prev: str, row: dict[str, Any]) -> str:
    body = json.dumps({k: row[k] for k in ("ts", "actor", "customer_id", "action", "target", "detail", "ip")}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{prev}\n{body}".encode()).hexdigest()


class Identity:
    def __init__(self, store: ShopStore, settings: Any = None):
        self.store = store
        self.settings = settings
        self._signer: tuple[tuple[str, str], tuple[Any, dict[str, str]]] | None = None   # the signing key as last read, and what it was read from
        with store._db() as db:
            db.executescript(SCHEMA)   # executescript commits what is open first: the tables are there for the code below
        store.journal = self.record

    # ------------------------------------------------------------------------------- users
    @staticmethod
    def _user(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["customer_id"] = d["customer_id"] or None
        d["can"] = list(CAN.get(d["role"], ()))
        return d

    @staticmethod
    def shown(user: dict[str, Any]) -> dict[str, Any]:
        """A person as an API or a page shows them: not their identifier at the identity provider, only whether a
        sign-in has tied them to one."""
        out = {k: user.get(k) for k in ("id", "customer_id", "email", "name", "role", "status", "created_at", "updated_at", "last_login_at", "can")}
        out["linked"] = bool(user.get("subject"))
        return out

    def users(self, customer_id: str | None = None, *, everyone: bool = False) -> list[dict[str, Any]]:
        """The people of one customer account, or (customer_id None) the operator's staff."""
        with self.store._db() as db:
            rows = db.execute("SELECT * FROM users ORDER BY customer_id, email").fetchall() if everyone else \
                db.execute("SELECT * FROM users WHERE customer_id=? ORDER BY email", (customer_id or "",)).fetchall()
        return [self._user(r) for r in rows]

    def get_user(self, user_id: str) -> dict[str, Any]:
        with self.store._db() as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise ShopError(f"no such person '{user_id}'", 404)
        return self._user(row)

    def user_by_email(self, email: str) -> dict[str, Any] | None:
        with self.store._db() as db:
            row = db.execute("SELECT * FROM users WHERE email=?", (str(email).strip().lower(),)).fetchone()
        return self._user(row) if row else None

    @staticmethod
    def _check_role(role: str, customer_id: str | None) -> None:
        allowed = CUSTOMER_ROLES if customer_id else OPERATOR_ROLES
        if role not in allowed:
            raise ShopError(f"role must be one of {', '.join(allowed)}" + ("" if customer_id else " (for the operator's own staff)"))

    def add_user(self, email: str, *, role: str, customer_id: str | None = None, name: str = "", actor: str | None = None) -> dict[str, Any]:
        """Let a person in: their e-mail as the identity provider gives it, the account they belong to and what they may
        do there. They sign in through the identity provider; nothing is sent to them from here. `actor`: who let them
        in, when it is not the caller of the request (the server's own configuration)."""
        email = str(email or "").strip().lower()
        if not EMAIL.match(email) or len(email) > 254:
            raise ShopError("give the person's e-mail address, as their sign-in has it")
        self._check_role(role, customer_id)
        if customer_id:
            self.store.get_customer(customer_id)
        known = self.user_by_email(email)
        if known is not None:
            where = f"the account '{known['customer_id']}'" if known["customer_id"] else "the operator's staff"
            raise ShopError(f"{email} already belongs to {where}: a person is in one account", 409)
        user_id, ts = "u_" + secrets.token_hex(6), now_iso()
        with self.store._db() as db:
            db.execute("INSERT INTO users(id,customer_id,email,name,role,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                       (user_id, customer_id or "", email, str(name or "").strip()[:120], role, ts, ts))
        self.record("user.added", target=email, customer_id=customer_id or "", detail={"role": role}, actor=actor)
        return self.get_user(user_id)

    def _owners(self, customer_id: str) -> list[dict[str, Any]]:
        return [u for u in self.users(customer_id) if u["role"] == "owner" and u["status"] == "active"]

    def update_user(self, user_id: str, *, role: str | None = None, status: str | None = None, name: str | None = None,
                    within: str | None = None, keep_an_owner: bool = False) -> dict[str, Any]:
        """Change a person's role, suspend or restore them. `within`: the account the caller manages, "" for the
        operator's staff (a person of another account is not found). `keep_an_owner`: an account's own owner cannot
        leave it without one (the operator can)."""
        user = self.get_user(user_id)
        if within is not None and (user["customer_id"] or "") != within:   # "" is the operator's own staff
            raise ShopError(f"no such person '{user_id}'", 404)
        changes: dict[str, Any] = {}
        if role is not None and role != user["role"]:
            self._check_role(role, user["customer_id"])
            changes["role"] = role
        if status is not None and status != user["status"]:
            if status not in ("active", "suspended"):
                raise ShopError("status must be active or suspended")
            changes["status"] = status
        if name is not None and name.strip() != user["name"]:
            changes["name"] = name.strip()[:120]
        if not changes:
            return user
        loses_owner = user["role"] == "owner" and user["status"] == "active" and (changes.get("role", "owner") != "owner" or changes.get("status") == "suspended")
        if keep_an_owner and user["customer_id"] and loses_owner and len(self._owners(user["customer_id"])) <= 1:
            raise ShopError("this is the account's only owner: make someone else an owner first", 409)
        with self.store._db() as db:
            db.execute(f"UPDATE users SET {', '.join(f'{k}=?' for k in changes)}, updated_at=? WHERE id=?", (*changes.values(), now_iso(), user_id))
        if "role" in changes or "status" in changes:   # what they could do has changed: they sign in again
            self.end_sessions_of(user_id)
        self.record("user.updated", target=user["email"], customer_id=user["customer_id"] or "",
                    detail={k: {"from": user[k], "to": v} for k, v in changes.items()})
        return self.get_user(user_id)

    def remove_user(self, user_id: str, *, within: str | None = None, keep_an_owner: bool = False) -> None:
        user = self.get_user(user_id)
        if within is not None and (user["customer_id"] or "") != within:   # "" is the operator's own staff
            raise ShopError(f"no such person '{user_id}'", 404)
        if keep_an_owner and user["customer_id"] and user["role"] == "owner" and user["status"] == "active" and len(self._owners(user["customer_id"])) <= 1:
            raise ShopError("this is the account's only owner: make someone else an owner first", 409)
        self.end_sessions_of(user_id)
        with self.store._db() as db:
            db.execute("DELETE FROM users WHERE id=?", (user_id,))
        self.record("user.removed", target=user["email"], customer_id=user["customer_id"] or "", detail={"role": user["role"]})

    # ------------------------------------------------------------------------------- sessions
    @staticmethod
    def looks_like_session(token: str) -> bool:
        return bool(token) and token.startswith(SESSION_PREFIX + "_") and len(token) > 30

    def session_hours(self) -> float:
        try:
            return max(0.25, float(((getattr(self.settings, "security", None) or {}).get("session_hours")) or 12))
        except (TypeError, ValueError):
            return 12.0

    def start_session(self, user: dict[str, Any], *, ip: str = "", agent: str = "") -> str:
        token = f"{SESSION_PREFIX}_{secrets.token_urlsafe(36)}"
        now = datetime.now(timezone.utc)
        with self.store._db() as db:
            db.execute("INSERT INTO sessions(id,user_id,token_hash,created_at,expires_at,ip,agent) VALUES(?,?,?,?,?,?,?)",
                       ("s_" + secrets.token_hex(6), user["id"], hashlib.sha256(token.encode()).hexdigest(), now.isoformat(timespec="seconds"),
                        (now + timedelta(hours=self.session_hours())).isoformat(timespec="seconds"), ip[:64], agent[:200]))
            db.execute("UPDATE users SET last_login_at=? WHERE id=?", (now.isoformat(timespec="seconds"), user["id"]))
            db.execute("DELETE FROM sessions WHERE expires_at < ?", ((now - timedelta(days=30)).isoformat(timespec="seconds"),))
        return token

    def session_user(self, token: str) -> dict[str, Any] | None:
        """The active person a session token belongs to, or None (unknown, ended, expired, or the person is suspended)."""
        if not self.looks_like_session(token):
            return None
        digest, now = hashlib.sha256(token.encode()).hexdigest(), datetime.now(timezone.utc)
        with self.store._db() as db:
            row = db.execute("SELECT u.*, s.id AS session_id, s.last_seen_at AS seen FROM sessions s JOIN users u ON u.id = s.user_id "
                             "WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.status='active'",
                             (digest, now.isoformat(timespec="seconds"))).fetchone()
            if row is None:
                return None
            if not row["seen"] or row["seen"] < (now - timedelta(minutes=1)).isoformat(timespec="seconds"):   # noted once a minute, not on every call
                db.execute("UPDATE sessions SET last_seen_at=? WHERE id=?", (now.isoformat(timespec="seconds"), row["session_id"]))
        user = self._user(row)
        user.pop("seen", None)
        return user

    def end_session(self, token: str) -> bool:
        with self.store._db() as db:
            cur = db.execute("UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                             (now_iso(), hashlib.sha256(str(token).encode()).hexdigest()))
        return cur.rowcount > 0

    def end_sessions_of(self, user_id: str) -> None:
        with self.store._db() as db:
            db.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (now_iso(), user_id))

    # ------------------------------------------------------------------------------- a sign-in under way
    def new_state(self, next_path: str = "") -> dict[str, str]:
        """What one trip to the identity provider needs: a state it must bring back, a nonce the token must carry, the
        PKCE verifier whose challenge goes with the request, and a `binding` the browser keeps as a cookie, so the
        answer is accepted only in the browser that asked. Kept for ten minutes, usable once."""
        verifier, binding = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
        row = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": verifier, "next": next_path, "binding": binding,
               "challenge": jose.b64url(hashlib.sha256(verifier.encode("ascii")).digest())}
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.store._db() as db:
            db.execute("DELETE FROM auth_states WHERE created_at < ?", (cutoff,))
            db.execute("INSERT INTO auth_states(state,nonce,verifier,next,binding,created_at) VALUES(?,?,?,?,?,?)",
                       (row["state"], row["nonce"], verifier, next_path, hashlib.sha256(binding.encode()).hexdigest(), now_iso()))
        return row

    def take_state(self, state: str, binding: str | None = None) -> dict[str, Any] | None:
        """The sign-in a state belongs to, taken out so it cannot be used twice. `bound` says whether `binding` is the
        one this sign-in was started with (the cookie of the browser that started it)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
        with self.store._db() as db:
            row = db.execute("SELECT * FROM auth_states WHERE state=? AND created_at >= ?", (str(state), cutoff)).fetchone()
            db.execute("DELETE FROM auth_states WHERE state=?", (str(state),))
        if row is None:
            return None
        out = dict(row)
        stored = out.pop("binding")
        out["bound"] = bool(binding) and secrets.compare_digest(hashlib.sha256(str(binding).encode()).hexdigest(), stored)
        return out

    def signed_in(self, *, email: str, issuer: str, subject: str, name: str = "", admins: tuple[str, ...] = ()) -> dict[str, Any]:
        """The person an identity provider has just vouched for. They have to be someone this layer was told about: an
        e-mail on an account, or one of the operator's named admins (who are let in on their first sign-in).

        The e-mail address finds them the first time only. That sign-in ties the person to their identifier at the
        provider (`sub`, which a provider never reassigns), and from then on it is the identifier that is them: an
        address that changes at the provider does not lock them out, and the same address arriving from another identity
        is refused."""
        email = str(email or "").strip().lower()
        with self.store._db() as db:
            row = db.execute("SELECT * FROM users WHERE issuer=? AND subject=? AND subject<>''", (issuer, subject)).fetchone()
        user = self._user(row) if row else self.user_by_email(email)
        if user is None and email in admins:   # named by the operator in the server's settings: nobody at a keyboard added them
            user = self.add_user(email, role="admin", name=name, actor="config:CAF_OIDC_ADMINS")
        if user is None:
            self.record("signin.refused", target=email, detail={"reason": "no account"}, actor=f"user:{email}")
            raise ShopError("There is no account for this e-mail address here. Ask the owner of your organisation's account, or the "
                            "operator, to add you.", 403)
        if user["status"] != "active":
            self.record("signin.refused", target=user["email"], customer_id=user["customer_id"] or "", detail={"reason": "suspended"}, actor=f"user:{email}")
            raise ShopError("This person's access is suspended.", 403)
        if user["subject"] and (user["subject"], user["issuer"]) != (subject, issuer):
            self.record("signin.refused", target=user["email"], customer_id=user["customer_id"] or "", detail={"reason": "another identity"}, actor=f"user:{email}")
            raise ShopError("This e-mail address is tied to another identity at the provider. The operator can remove and re-add the person.", 403)
        with self.store._db() as db:
            db.execute("UPDATE users SET issuer=?, subject=?, name=CASE WHEN name='' THEN ? ELSE name END WHERE id=?",
                       (issuer, subject, str(name or "")[:120], user["id"]))
        return self.get_user(user["id"])

    # ------------------------------------------------------------------------------- the audit log
    def record(self, action: str, *, target: str = "", customer_id: str = "", detail: dict[str, Any] | None = None,
               actor: str | None = None, ip: str | None = None) -> None:
        """Write down that something was done. Who did it and from where come from the request being served (or are
        the person at the command line); nothing that is a credential belongs in `detail`."""
        who = shop_context.current_actor.get() or {}
        row = {"ts": now_iso(), "actor": actor or who.get("actor") or default_actor(), "customer_id": customer_id or "", "action": action,
               "target": str(target or ""), "detail": json.dumps(detail or {}, sort_keys=True, default=str, ensure_ascii=False),
               "ip": ip if ip is not None else str(who.get("ip") or "")}
        with self.store._db(write=True) as db:   # the last hash is read under the write lock: two writers cannot both follow it
            last = db.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else GENESIS
            db.execute("INSERT INTO audit(ts,actor,customer_id,action,target,detail,ip,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
                       (row["ts"], row["actor"], row["customer_id"], row["action"], row["target"], row["detail"], row["ip"], prev, _entry_hash(prev, row)))

    def audit(self, *, customer_id: str | None = None, action: str | None = None, actor: str | None = None, since: str | None = None,
              limit: int = 200, before: int | None = None) -> list[dict[str, Any]]:
        """Entries, newest first. `action` and `actor` match from the start (`policy`, `user:`); `before`: an entry id to page from."""
        where, args = [], []
        for clause, value in (("customer_id=?", customer_id), ("action LIKE ?", f"{action}%" if action else None),
                              ("actor LIKE ?", f"{actor}%" if actor else None), ("ts >= ?", since), ("id < ?", before)):
            if value is not None:
                where.append(clause)
                args.append(value)
        sql = "SELECT id, ts, actor, customer_id, action, target, detail, ip FROM audit" + (" WHERE " + " AND ".join(where) if where else "")
        with self.store._db() as db:
            rows = db.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, max(1, min(int(limit), 1000)))).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"] or "{}")} for r in rows]

    def verify(self) -> dict[str, Any]:
        """Walk the chain: every entry's hash has to follow from the one before it and from what the entry says."""
        prev, count = GENESIS, 0
        with self.store._db() as db:
            rows = db.execute("SELECT * FROM audit ORDER BY id").fetchall()
        for r in rows:
            row = dict(r)
            if row["prev_hash"] != prev or row["hash"] != _entry_hash(prev, row):
                return {"ok": False, "entries": len(rows), "checked": count, "broken_at": row["id"],
                        "problem": "an entry before this one was removed" if row["prev_hash"] != prev else "this entry was changed"}
            prev, count = row["hash"], count + 1
        return {"ok": True, "entries": count, "checked": count, "broken_at": None, "problem": None}

    def status(self) -> dict[str, Any]:
        """What is switched on, for the health report and the start-up lines: single sign-on (and under what name) and
        the signing of the agent card."""
        from .oidc import provider_for

        provider, signer = provider_for(self.settings), self.signing_key()
        return {"sso": provider.enabled, "provider": provider.name if provider.enabled else None,
                "card_signing": "ES256" if signer else None, "card_key_id": signer[1]["kid"] if signer else None}

    # ------------------------------------------------------------------------------- the layer's signing key
    def signing_key(self, *, create: bool = True) -> tuple[Any, dict[str, str]] | None:
        """The key that signs this layer's A2A agent card, and its public half as a JSON Web Key. `CAF_CARD_SIGNING_KEY`
        (an EC P-256 key in PEM) when the operator supplies one; else a key generated on first use and kept sealed with
        CAF_SECRET_KEY. None when there is neither: cards then go out unsigned."""
        import os

        source = os.environ.get("CAF_CARD_SIGNING_KEY", "").replace("\\n", "\n").strip()
        sealed = not source
        if sealed:
            if not vault.available():
                return None
            with self.store._db() as db:
                row = db.execute("SELECT value FROM sealed WHERE name='card_signing_key'").fetchone()
            if row is None:
                if not create:
                    return None
                with self.store._db() as db:
                    db.execute("INSERT OR IGNORE INTO sealed(name,value,created_at) VALUES('card_signing_key',?,?)",
                               (vault.encrypt(jose.generate_signing_key()), now_iso()))
                    row = db.execute("SELECT value FROM sealed WHERE name='card_signing_key'").fetchone()
            source = row["value"]
        read_with = (source, os.environ.get("CAF_SECRET_KEY", "") if sealed else "")
        if self._signer is not None and self._signer[0] == read_with:   # the same key as last time: it is not unsealed and read again
            return self._signer[1]
        try:
            key = jose.load_signing_key(vault.decrypt(source) if sealed else source)
        except Exception:  # noqa: BLE001 - sealed with another CAF_SECRET_KEY, or not a key this layer signs with: no signature is better than a wrong one
            return None
        self._signer = (read_with, (key, jose.public_jwk(key)))
        return self._signer[1]
