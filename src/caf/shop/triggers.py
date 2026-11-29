"""Runs that start by themselves: on a schedule, or when another system calls.

A flow that somebody has to remember to start is a flow that stops being run. A trigger starts it:

  schedule   at the times a cron line names ("0 8 * * 1-5": at 08:00 on weekdays), in a time zone
  webhook    when a system posts to the trigger's own address, with the trigger's secret: a CMS that published a page,
             a form that was submitted, a pipeline that finished

A triggered run is the account's run like any other: its subscription, policy, daily limit and spend caps apply, its
steps are metered, and what it proposes waits for a person (a trigger never approves anything; the people concerned
are told: caf.notify). What a webhook sends as `inputs` becomes inputs of the run; for a flow the whole body is also
the shared input `event`. Either way it is content from outside, and the agents treat it as material
(caf.core.untrusted).

One process runs the schedules: the service. A schedule that came due while the service was down runs once when it is
back, if it was due within the last day; older ones are skipped, and the next time is worked out from now.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core import vault
from ..notify import SIGNATURE, verify
from .store import ShopError, now_iso, todays_id

KINDS = ("schedule", "webhook")
TARGETS = ("flow", "agent")
CATCH_UP = timedelta(hours=24)      # a schedule missed for longer than this is skipped, not run late
MAX_BODY = 256_000                  # a webhook's body: an event, not a file
ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *"}
_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of the month", 1, 31), ("month", 1, 12), ("day of the week", 0, 7))
_NAMES = {3: dict(zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13))),
          4: dict(zip("sun mon tue wed thu fri sat".split(), range(0, 7)))}


class Cron:
    """A five-field cron line: minute, hour, day of the month, month, day of the week. Each field takes `*`, numbers,
    lists (1,15), ranges (1-5), steps (*/15, 8-18/2) and, for months and weekdays, three-letter names. When both day
    fields are restricted a day matches either, as in cron. `@hourly`, `@daily`, `@weekly` and `@monthly` are accepted."""

    def __init__(self, line: str):
        self.line = " ".join(str(line or "").split())
        fields = ALIASES.get(self.line.lower(), self.line).split()
        if len(fields) != 5:
            raise ValueError("a schedule is five fields: minute hour day-of-month month day-of-week (for example '0 8 * * 1-5')")
        self.sets = [self._field(text, i) for i, text in enumerate(fields)]
        self.sets[4] = {d % 7 for d in self.sets[4]}                    # 7 is Sunday too
        self.any_day = (fields[2] == "*", fields[4] == "*")
        if not any(self._days_in(m) >= min(self.sets[2]) for m in self.sets[3]) and self.any_day[1]:
            raise ValueError("that day of the month never comes in the months named")

    @staticmethod
    def _days_in(month: int) -> int:
        return 29 if month == 2 else 30 if month in (4, 6, 9, 11) else 31

    @staticmethod
    def _field(text: str, i: int) -> set[int]:
        name, low, high = _FIELDS[i]
        out: set[int] = set()
        for part in text.split(","):
            part, _, step = part.partition("/")
            if step and (not step.isdigit() or int(step) < 1):
                raise ValueError(f"{name}: '/{step}' is not a step")
            if part == "*":
                first, last = low, high if i != 4 else 6
            else:
                a, dash, b = part.partition("-")
                try:
                    first = Cron._number(a, i)
                    last = Cron._number(b, i) if dash else (high if step and i != 4 else first)
                except ValueError:
                    raise ValueError(f"{name}: '{part}' is not a value") from None
            if not (low <= first <= high and low <= last <= high and first <= last):
                raise ValueError(f"{name}: '{part}' is outside {low}-{high}")
            out.update(range(first, last + 1, int(step) if step else 1))
        return out

    @staticmethod
    def _number(text: str, i: int) -> int:
        return _NAMES.get(i, {}).get(text.lower()[:3], None) if text.isalpha() and text.lower()[:3] in _NAMES.get(i, {}) else int(text)

    def _day(self, d: datetime) -> bool:
        dom, dow = d.day in self.sets[2], (d.weekday() + 1) % 7 in self.sets[4]
        if self.any_day[0] and self.any_day[1]:
            return True
        if self.any_day[0]:
            return dow
        if self.any_day[1]:
            return dom
        return dom or dow

    def next_after(self, moment: datetime, tz: str = "UTC") -> datetime:
        """The first time strictly after `moment` that the line names, as an aware UTC time. The line is read in the
        time zone `tz`: a time a clock skips in spring does not happen that day, and one it repeats in autumn happens
        once."""
        zone = zone_of(tz)
        local = moment.astimezone(zone).replace(second=0, microsecond=0, tzinfo=None) + timedelta(minutes=1)
        for _ in range(200_000):   # each turn skips at least to the next matching month, day, hour or minute
            if local.month not in self.sets[3]:
                local = (local.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
            elif not self._day(local):
                local = local.replace(hour=0, minute=0) + timedelta(days=1)
            elif local.hour not in self.sets[1]:
                local = local.replace(minute=0) + timedelta(hours=1)
            elif local.minute not in self.sets[0]:
                local += timedelta(minutes=1)
            else:
                aware = local.replace(tzinfo=zone)
                back = aware.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
                if back == local and aware.astimezone(timezone.utc) > moment.astimezone(timezone.utc):   # a time that exists on that day's clock
                    return aware.astimezone(timezone.utc)
                local += timedelta(minutes=1)
        raise ValueError("the schedule names no time in the years ahead")


def zone_of(name: str) -> Any:
    """The time zone of that IANA name. UTC needs no time zone data; every other name needs the system's, or the
    `tzdata` package (Windows has none of its own)."""
    name = (name or "UTC").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        if name.upper() in ("UTC", "ETC/UTC"):
            return timezone.utc
        if not _zones_known():
            raise ValueError(f"this server has no time zone data, so only UTC can be used (install it: pip install tzdata), "
                             f"and '{name}' cannot be read") from None
        raise ValueError(f"'{name}' is not a time zone this server knows (use an IANA name such as Asia/Kolkata or Europe/London)") from None


def _zones_known() -> bool:
    try:
        ZoneInfo("Europe/London")
        return True
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class Triggers:
    def __init__(self, shop: Any):
        self.shop = shop
        self._lock = threading.Lock()

    # ---- records -------------------------------------------------------------------------------
    def _row(self, row: Any) -> dict[str, Any]:
        out = dict(row)
        out.pop("secret", None)
        out["target_id"] = todays_id(out["target_kind"], out["target_id"])   # made before its flow or agent was renamed: it starts that one
        try:
            out["inputs"] = json.loads(out.get("inputs") or "{}")
        except ValueError:
            out["inputs"] = {}
        return out

    def list(self, customer_id: str | None = None) -> list[dict[str, Any]]:
        with self.shop.store._db() as db:
            if customer_id is None:
                rows = db.execute("SELECT * FROM triggers ORDER BY created_at").fetchall()
            else:
                rows = db.execute("SELECT * FROM triggers WHERE customer_id=? ORDER BY created_at", (customer_id,)).fetchall()
        return [self._row(r) for r in rows]

    def get(self, trigger_id: str, customer_id: str | None = None) -> dict[str, Any]:
        with self.shop.store._db() as db:
            row = db.execute("SELECT * FROM triggers WHERE id=?", (trigger_id,)).fetchone()
        if row is None or (customer_id is not None and row["customer_id"] != customer_id):
            raise ShopError(f"there is no trigger '{trigger_id}'", 404)
        return self._row(row)

    def add(self, customer_id: str, *, kind: str, name: str, target_kind: str, target_id: str, goal: str = "", inputs: dict[str, Any] | None = None,
            cron: str = "", tz: str = "UTC", now: datetime | None = None) -> dict[str, Any]:
        """Make a trigger. A webhook's answer carries its `secret`, once: it is kept encrypted and never shown again."""
        customer = self.shop.store.get_customer(customer_id)
        name = " ".join(str(name or "").split())[:80]
        if kind not in KINDS or target_kind not in TARGETS or not name:
            raise ShopError("a trigger has a name, a kind (schedule or webhook) and a target (a flow or an agent)")
        target_id = todays_id(target_kind, target_id)   # kept under today's id, whichever the caller used
        if target_kind == "flow":
            self.shop.require_entitled_flow(customer, target_id)
        elif target_id not in self.shop.entitled_agents(customer):
            raise ShopError(f"agent '{target_id}' is not in this account's subscription", 403)
        if not isinstance(inputs or {}, dict) or len(json.dumps(inputs or {}, default=str)) > 20_000:
            raise ShopError("a trigger's inputs are a set of named values, of modest size")
        secret, sealed, next_run = "", "", None
        if kind == "schedule":
            try:
                line = Cron(cron)
                next_run = _stamp(line.next_after(now or datetime.now(timezone.utc), tz))
            except ValueError as exc:
                raise ShopError(str(exc)) from exc
        else:
            if not vault.available():
                raise ShopError("a webhook trigger keeps a secret: set CAF_SECRET_KEY on the server first", 503)
            secret = "whk_" + secrets.token_urlsafe(32)
            sealed = vault.encrypt(secret)
        trigger_id = "trg_" + secrets.token_hex(8)
        with self.shop.store._db() as db:
            db.execute("INSERT INTO triggers(id,customer_id,kind,name,target_kind,target_id,goal,inputs,cron,timezone,secret,created_at,next_run_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (trigger_id, customer_id, kind, name, target_kind, target_id, str(goal or "")[:400], json.dumps(inputs or {}, default=str),
                        Cron(cron).line if kind == "schedule" else "", tz if kind == "schedule" else "UTC", sealed, now_iso(), next_run))
        self.shop.identity.record("trigger.added", target=trigger_id, customer_id=customer_id,
                                  detail={"kind": kind, "name": name, target_kind: target_id, **({"cron": cron, "timezone": tz} if kind == "schedule" else {})})
        return {**self.get(trigger_id), **({"secret": secret} if secret else {})}

    def set_status(self, trigger_id: str, status: str, customer_id: str | None = None, now: datetime | None = None) -> dict[str, Any]:
        trigger = self.get(trigger_id, customer_id)
        if status not in ("active", "paused"):
            raise ShopError("a trigger is active or paused")
        next_run = None
        if status == "active" and trigger["kind"] == "schedule":   # resumed: from now on, nothing it missed while paused
            next_run = _stamp(Cron(trigger["cron"]).next_after(now or datetime.now(timezone.utc), trigger["timezone"]))
        with self.shop.store._db() as db:
            db.execute("UPDATE triggers SET status=?, next_run_at=? WHERE id=?", (status, next_run, trigger_id))
        self.shop.identity.record("trigger.paused" if status == "paused" else "trigger.resumed", target=trigger_id, customer_id=trigger["customer_id"])
        return self.get(trigger_id)

    def delete(self, trigger_id: str, customer_id: str | None = None) -> None:
        trigger = self.get(trigger_id, customer_id)
        with self.shop.store._db() as db:
            db.execute("DELETE FROM trigger_events WHERE trigger_id=?", (trigger_id,))
            db.execute("DELETE FROM triggers WHERE id=?", (trigger_id,))
        self.shop.identity.record("trigger.removed", target=trigger_id, customer_id=trigger["customer_id"], detail={"name": trigger["name"]})

    # ---- starting a run ----------------------------------------------------------------------------
    def fire(self, trigger: dict[str, Any], *, orchestrator: Any, surface: str, event: Any = None, inputs: dict[str, Any] | None = None,
             wait: float | None = 0.0) -> dict[str, Any]:
        """Start the trigger's run for its account. Never approves anything. Raises ShopError when the account may not
        run it now (suspended, over a limit, no longer subscribed)."""
        customer = self.shop.store.get_customer(trigger["customer_id"])
        given = {**(trigger.get("inputs") or {}), **(inputs or {})}
        if event is not None and trigger["target_kind"] == "flow":   # a flow's steps bind what they need of it (${input.event...});
            given["event"] = event                                      # an agent takes its own named inputs and nothing else
        goal = trigger.get("goal") or trigger["name"]
        if trigger["target_kind"] == "flow":
            view = self.shop.run_flow(customer, trigger["target_id"], given, orchestrator=orchestrator, goal=goal, auto_approve=False,
                                      surface=surface, wait=wait)
        else:
            if trigger["target_id"] not in self.shop.entitled_agents(customer):
                raise ShopError(f"agent '{trigger['target_id']}' is no longer in this account's subscription", 403)
            ctx = self.shop.context_for(customer, surface=surface)
            view = orchestrator.start(goal, inputs=given, agent=trigger["target_id"], auto_approve=False, ctx=ctx, wait=wait,
                                      on_settled=self.shop.meter(customer, surface=surface, provider=ctx.llm.provider))
            self.shop.record_view(customer, view, surface=surface, provider=ctx.llm.provider)
        self._ran(trigger["id"], view.get("run_id") or "", "started")
        return view

    def _ran(self, trigger_id: str, run_id: str, status: str) -> None:
        with self.shop.store._db() as db:
            db.execute("UPDATE triggers SET last_run_at=?, last_run_id=?, last_status=?, runs=runs+? WHERE id=?",
                       (now_iso(), run_id, status[:200], 1 if run_id else 0, trigger_id))

    # ---- webhooks ----------------------------------------------------------------------------------
    def authentic(self, trigger_id: str, *, authorization: str | None, signature: str | None, body: bytes) -> dict[str, Any]:
        """The trigger a call is for, when the call proves it knows the trigger's secret: as a bearer token, or by
        signing the body (X-CXNova-Signature, the scheme of caf.notify.sign). Anything else is one answer: 404."""
        nothing = ShopError("no such webhook", 404)
        with self.shop.store._db() as db:
            row = db.execute("SELECT * FROM triggers WHERE id=? AND kind='webhook'", (trigger_id,)).fetchone()
        if row is None or not row["secret"]:
            raise nothing
        try:
            secret = vault.decrypt(row["secret"])
        except Exception:  # noqa: BLE001 - a secret that cannot be read here authenticates nobody
            raise nothing from None
        bearer = (authorization or "").partition(" ")[2].strip() if (authorization or "").lower().startswith("bearer ") else ""
        if not ((bearer and hmac.compare_digest(bearer, secret)) or (signature and verify(secret, signature, body))):
            raise nothing
        if row["status"] != "active":
            raise ShopError("this webhook is paused", 409)
        return self._row(row)

    def receive(self, trigger: dict[str, Any], body: bytes, *, orchestrator: Any, idempotency_key: str | None = None) -> dict[str, Any]:
        """A webhook call that proved itself: start the run, once per event. The same event sent again (the sender's
        retry) answers with the run it started the first time."""
        if len(body) > MAX_BODY:
            raise ShopError("the event is too large for a webhook: send a reference to the content, not the content", 413)
        try:
            event = json.loads(body.decode("utf-8")) if body.strip() else {}
        except (ValueError, UnicodeDecodeError):
            raise ShopError("the body is not JSON", 400) from None
        key = (idempotency_key or (str(event.get("id")) if isinstance(event, dict) and event.get("id") not in (None, "") else "")
               or hashlib.sha256(body).hexdigest())[:200]
        with self._lock:
            with self.shop.store._db() as db:
                db.execute("DELETE FROM trigger_events WHERE ts<?", (_stamp(datetime.now(timezone.utc) - timedelta(days=2)),))
                seen = db.execute("SELECT run_id FROM trigger_events WHERE trigger_id=? AND event_key=?", (trigger["id"], key)).fetchone()
            if seen is not None:
                return {"run_id": seen["run_id"], "status": "already_received", "repeat": True}
            own = event.get("inputs") if isinstance(event, dict) and isinstance(event.get("inputs"), dict) else None
            try:
                view = self.fire(trigger, orchestrator=orchestrator, surface="webhook", event=event, inputs=own)
            except ShopError as exc:
                self._ran(trigger["id"], "", f"refused: {exc}")
                raise
            with self.shop.store._db() as db:
                db.execute("INSERT OR IGNORE INTO trigger_events(trigger_id,event_key,run_id,ts) VALUES(?,?,?,?)",
                           (trigger["id"], key, view.get("run_id") or "", now_iso()))
        return {"run_id": view.get("run_id"), "status": view.get("status"), "repeat": False}

    # ---- schedules ---------------------------------------------------------------------------------
    def run_due(self, orchestrator: Any, now: datetime | None = None) -> list[dict[str, Any]]:
        """Start every schedule that is due, and set each one's next time. Returns what was done with each."""
        now = now or datetime.now(timezone.utc)
        done = []
        with self.shop.store._db() as db:
            due = [self._row(r) for r in db.execute("SELECT * FROM triggers WHERE kind='schedule' AND status='active' AND next_run_at IS NOT NULL "
                                                    "AND next_run_at<=? ORDER BY next_run_at", (_stamp(now),))]
        for trigger in due:
            was = trigger["next_run_at"]
            try:
                following = _stamp(Cron(trigger["cron"]).next_after(now, trigger["timezone"]))
            except ValueError:
                following = None
            with self.shop.store._db(write=True) as db:   # claimed by whoever moves its time on first: one run per due time
                claimed = db.execute("UPDATE triggers SET next_run_at=? WHERE id=? AND next_run_at=?", (following, trigger["id"], was)).rowcount
            if not claimed:
                continue
            late = now - datetime.fromisoformat(was)
            if late > CATCH_UP:
                self._ran(trigger["id"], "", f"skipped: it was due {was} and the service was not running")
                done.append({"id": trigger["id"], "skipped": True, "due": was})
                continue
            try:
                view = self.fire(trigger, orchestrator=orchestrator, surface="schedule")
                done.append({"id": trigger["id"], "run_id": view.get("run_id"), "due": was})
            except Exception as exc:  # noqa: BLE001 - one schedule that cannot run (a limit, a missing input) never stops the others
                self._ran(trigger["id"], "", f"not started: {exc}")
                done.append({"id": trigger["id"], "error": str(exc), "due": was})
        return done


def hook_path(trigger_id: str) -> str:
    return f"/hooks/{trigger_id}"


__all__ = ["Cron", "Triggers", "KINDS", "TARGETS", "SIGNATURE", "hook_path", "zone_of", "CATCH_UP"]
