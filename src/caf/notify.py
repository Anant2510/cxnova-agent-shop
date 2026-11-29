"""Telling people where they work: an action waits for a decision, a run failed, a spend mark was passed.

A run that waits for an approval waits in the portal. Nobody is looking at the portal. So the layer says so where
people are: in a Teams channel, by e-mail, and to any system that takes a signed webhook.

  what is told       approval.waiting, run.failed, run.completed, spend.alert (NOTIFY_EVENTS in caf.shop.policy)
  an account's       the `notify` block of its policy: addresses, a Teams workflow, a webhook; an action that waits also
                     goes to `actions.approvers`
  the operator's     the server's own channels (.env: CAF_NOTIFY_EMAIL, CAF_TEAMS_WEBHOOK, CAF_NOTIFY_WEBHOOK): the
                     operator's own runs, and every account's spend alerts
  once               each event is told once per channel (a run that settles twice in the same state says it once)

A message carries what somebody needs to decide whether to open it, and a link to the run in the portal. It never
carries a way to approve from the message: a link that approves when opened is approved by the first mail scanner that
opens it. The person signs in to the portal and decides there, under their own name.

Teams: the address is a workflow's ("When a Teams webhook request is received", made in the Workflows app). The older
incoming webhooks of Office 365 connectors were retired in May 2026. E-mail goes through the operator's mail server
(CAF_SMTP_HOST ...). A webhook delivery is signed: `X-CXNova-Signature: t=<unix time>,v1=<hex>` where v1 is
HMAC-SHA256 of "<t>.<body>" under the secret, so a receiver can tell it is ours and that it is fresh (`verify`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from typing import Any, Callable
from urllib.parse import urlparse

from .branding import PRODUCT
from .core.pricing import money

log = logging.getLogger("caf.notify")
DEFAULT_EVENTS = ("approval.waiting", "run.failed", "spend.alert")
SIGNATURE = "X-CXNova-Signature"
TOLERANCE_S = 300
TEAMS_LIMIT = 26_000      # Teams refuses a message over 28 KB: stay under it


class NotifyError(RuntimeError):
    pass


# ------------------------------------------------------------------------------------------------ signing
def sign(secret: str, body: bytes, ts: int | None = None) -> str:
    """The signature header for a delivery: t=<unix time>,v1=<HMAC-SHA256 of "<t>.<body>">."""
    ts = int(time.time()) if ts is None else int(ts)
    mac = hmac.new(secret.encode("utf-8"), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify(secret: str, header: str | None, body: bytes, *, tolerance_s: int = TOLERANCE_S, now: float | None = None) -> bool:
    """Whether a signature header is ours for this body and recent enough (a copied delivery sent again later is not)."""
    try:
        parts = dict(p.strip().split("=", 1) for p in str(header or "").split(","))
        ts = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs((time.time() if now is None else now) - ts) > tolerance_s:
        return False
    return hmac.compare_digest(sign(secret, body, ts).split("v1=", 1)[1], parts.get("v1", ""))


# ------------------------------------------------------------------------------------------------ what is said
def public_url() -> str:
    return (os.environ.get("CAF_PUBLIC_URL") or "http://localhost:8080").rstrip("/")


def message(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """An event as something a person reads: {title, text, facts, link, link_text}."""
    account = payload.get("customer_name") or payload.get("customer_id") or "the operator"
    run = str(payload.get("run_id") or "")
    link = f"{public_url()}/portal#/runs/{run}" if run else f"{public_url()}/portal"
    what = payload.get("label") or payload.get("goal") or run
    facts: list[list[str]] = [["Account", str(account)]]
    if run:
        facts += [["Run", run]] + ([["Goal", str(payload["goal"])[:200]]] if payload.get("goal") else [])
    if event == "approval.waiting":
        actions = payload.get("actions") or []
        title = f"{len(actions)} action{'s' if len(actions) != 1 else ''} wait{'' if len(actions) != 1 else 's'} for a decision: {str(what)[:80]}"
        text = "Nothing is published, sent or deployed until somebody decides. Open the run to approve or reject."
        facts += [[str(a.get("kind") or "action"), str(a.get("summary") or "")[:240] + (" (always held)" if a.get("mandatory") else "")] for a in actions[:8]]
        if len(actions) > 8:
            facts.append(["", f"and {len(actions) - 8} more"])
        return {"title": title, "text": text, "facts": facts, "link": link, "link_text": "Open the run"}
    if event in ("run.failed", "run.completed"):
        failed = event == "run.failed"
        title = f"A run {'failed' if failed else 'completed'}: {str(what)[:80]}"
        text = str(payload.get("error") or "")[:400] if failed else "Every step finished."
        if payload.get("cost_usd"):
            facts.append(["Spent", money(float(payload["cost_usd"]), str(payload.get("currency") or "USD"))])
        return {"title": title, "text": text, "facts": facts, "link": link, "link_text": "Open the run"}
    if event == "spend.alert":
        cur = str(payload.get("currency") or "USD")
        mark, spent, cap = str(payload.get("mark") or ""), float(payload.get("spent") or 0), float(payload.get("cap") or 0)
        reached = spent >= cap > 0
        title = f"{account} has {'reached' if reached else 'passed ' + mark + ' of'} its spend cap for {payload.get('month') or 'the month'}"
        text = ("No run starts until next month, or until the cap in the policy is raised." if reached else
                "Runs go on. At the cap no run starts.")
        facts += [["Spent on model calls", money(spent, cur)], ["Cap for the month", money(cap, cur)]]
        return {"title": title, "text": text, "facts": facts, "link": f"{public_url()}/portal", "link_text": "Open the portal"}
    return {"title": f"{PRODUCT.name}: {event}", "text": "This is a test: this channel is set up and reaches you." if event == "test" else "",
            "facts": facts, "link": link, "link_text": "Open the portal"}


def teams_card(msg: dict[str, Any]) -> dict[str, Any]:
    """The message as an Adaptive Card, in the shape a Teams workflow's webhook takes."""
    body: list[dict[str, Any]] = [{"type": "TextBlock", "text": msg["title"], "weight": "Bolder", "size": "Medium", "wrap": True}]
    if msg.get("text"):
        body.append({"type": "TextBlock", "text": msg["text"], "wrap": True})
    if msg.get("facts"):
        body.append({"type": "FactSet", "facts": [{"title": str(k), "value": str(v)} for k, v in msg["facts"] if v]})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4", "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": msg.get("link_text") or "Open", "url": msg["link"]}]}
    out = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}
    while len(json.dumps(out)) > TEAMS_LIMIT and len(body) > 1:   # too long for Teams: the title and the link are what matter
        body.pop()
    return out


def email_message(msg: dict[str, Any], sender: str, to: list[str]) -> EmailMessage:
    mail = EmailMessage()
    mail["Subject"] = msg["title"][:200].replace("\n", " ").replace("\r", " ")
    mail["From"] = sender
    mail["To"] = ", ".join(to)
    lines = [msg["title"], "", msg.get("text") or "", ""] + [f"{k}: {v}" if k else str(v) for k, v in msg.get("facts") or []]
    mail.set_content("\n".join(lines + ["", f"{msg.get('link_text') or 'Open'}: {msg['link']}", "", f"Sent by {PRODUCT.name}."]))
    return mail


# ------------------------------------------------------------------------------------------------ sending
def _post(url: str, *, content: bytes, headers: dict[str, str], timeout: float = 15.0) -> int:
    import httpx

    return httpx.post(url, content=content, headers=headers, timeout=timeout, follow_redirects=False).status_code


def _deliver(url: str, body: bytes, headers: dict[str, str], *, post: Callable[..., int] | None = None, attempts: int = 3, pause: float = 1.0) -> None:
    """POST with a few tries: a busy receiver (429, 5xx) is asked again, a refusal (4xx) is final."""
    post = post or _post
    last = ""
    for attempt in range(attempts):
        try:
            status = post(url, content=body, headers=headers)
        except Exception as exc:  # noqa: BLE001 - the network's errors are a failed try like a 5xx
            last = f"{type(exc).__name__}: {exc}"
        else:
            if 200 <= status < 300:
                return
            last = f"HTTP {status}"
            if status != 429 and status < 500:
                break
        if attempt + 1 < attempts:
            time.sleep(pause * (2 ** attempt))
    raise NotifyError(last or "not delivered")


def send_teams(url: str, msg: dict[str, Any], *, post: Callable[..., int] | None = None, pause: float = 1.0) -> None:
    _deliver(url, json.dumps(teams_card(msg)).encode("utf-8"), {"Content-Type": "application/json"}, post=post, pause=pause)


def send_webhook(url: str, secret: str | None, event: str, payload: dict[str, Any], *, post: Callable[..., int] | None = None, pause: float = 1.0) -> None:
    body = json.dumps({"event": event, "sent_at": int(time.time()), "data": payload}, default=str, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "cxnova-orchestration"}
    if secret:
        headers[SIGNATURE] = sign(secret, body)
    _deliver(url, body, headers, post=post, pause=pause)


def smtp_settings() -> dict[str, Any] | None:
    """The operator's mail server, from the environment; None when none is set."""
    host = (os.environ.get("CAF_SMTP_HOST") or "").strip()
    if not host:
        return None
    return {"host": host, "port": int(os.environ.get("CAF_SMTP_PORT") or 587), "user": os.environ.get("CAF_SMTP_USER") or "",
            "password": os.environ.get("CAF_SMTP_PASSWORD") or "", "sender": os.environ.get("CAF_MAIL_FROM") or os.environ.get("CAF_SMTP_USER") or "",
            "starttls": (os.environ.get("CAF_SMTP_STARTTLS") or "true").strip().lower() not in ("0", "false", "no")}


def send_email(cfg: dict[str, Any], to: list[str], msg: dict[str, Any], *, smtp: Callable[..., Any] | None = None) -> None:
    if not cfg.get("sender"):
        raise NotifyError("no sender address: set CAF_MAIL_FROM")
    try:
        with (smtp or smtplib.SMTP)(cfg["host"], cfg["port"], timeout=20) as server:
            if cfg.get("starttls"):
                server.starttls(context=ssl.create_default_context())
            if cfg.get("user"):
                server.login(cfg["user"], cfg["password"])
            server.send_message(email_message(msg, cfg["sender"], to))
    except (OSError, smtplib.SMTPException) as exc:
        raise NotifyError(f"{type(exc).__name__}: {exc}") from exc


# ------------------------------------------------------------------------------------------------ who is told
def operator_channels() -> dict[str, Any]:
    """The server's own channels, from the environment."""
    events = [e.strip() for e in (os.environ.get("CAF_NOTIFY_EVENTS") or ",".join(DEFAULT_EVENTS)).split(",") if e.strip()]
    return {"events": events, "email": [a.strip() for a in (os.environ.get("CAF_NOTIFY_EMAIL") or "").split(",") if a.strip()],
            "teams_webhook": (os.environ.get("CAF_TEAMS_WEBHOOK") or "").strip() or None,
            "webhook_url": (os.environ.get("CAF_NOTIFY_WEBHOOK") or "").strip() or None,
            "webhook_secret": (os.environ.get("CAF_NOTIFY_WEBHOOK_SECRET") or "").strip() or None}


def _host(url: str) -> str:
    return urlparse(url).hostname or "?"


def targets(channels: dict[str, Any], event: str, extra_email: list[str] | None = None) -> list[dict[str, Any]]:
    """The deliveries an event makes on a set of channels: [{channel, target (what is shown: an address, a host), ...}].
    A test goes to every channel, whatever events are chosen."""
    if event != "test" and event not in (channels.get("events") or []):
        return []
    out: list[dict[str, Any]] = []
    to = list(dict.fromkeys([*(channels.get("email") or []), *(extra_email or [])]))
    if to:
        out.append({"channel": "email", "target": ", ".join(to), "to": to})
    if channels.get("teams_webhook"):
        out.append({"channel": "teams", "target": _host(channels["teams_webhook"]), "url": channels["teams_webhook"]})
    if channels.get("webhook_url"):
        out.append({"channel": "webhook", "target": _host(channels["webhook_url"]), "url": channels["webhook_url"], "secret": channels.get("webhook_secret")})
    return out


class Notifier:
    """Sends an event to the channels it belongs on, each once, and keeps what became of each delivery."""

    def __init__(self, shop: Any):
        self.shop = shop
        self._threads: list[threading.Thread] = []
        self.post: Callable[..., int] | None = None      # stand-ins for tests: the HTTP call and the mail server
        self.smtp: Callable[..., Any] | None = None
        self.pause = 1.0

    def channels(self, customer: dict[str, Any] | None, event: str) -> list[dict[str, Any]]:
        """Every delivery this event makes: the account's own channels, and the operator's for the operator's runs
        and for every account's spend alerts."""
        out: list[dict[str, Any]] = []
        if customer is not None:
            pol = self.shop.policy_of(customer)
            try:
                mine = pol.notify_channels()
            except RuntimeError as exc:   # a credential that cannot be read here: said once in the log, the rest still goes
                log.warning("notify: %s's channels cannot be read: %s", customer["id"], exc)
                mine = {"events": list(pol.notify.events), "email": list(pol.notify.email)}
            approvers = list(pol.actions.approvers) if event == "approval.waiting" else []
            out += [{**t, "of": "account"} for t in targets(mine, event, approvers)]
        if customer is None or event == "spend.alert":
            out += [{**t, "of": "operator"} for t in targets(operator_channels(), event)]
        return out

    def tell(self, event: str, customer: dict[str, Any] | None, payload: dict[str, Any], *, key: str = "", wait: bool = False) -> list[dict[str, Any]]:
        """Send `event` to its channels. `key` names the occasion (a run and what waits on it, a month and a mark): the
        same occasion is told once per channel. Deliveries go out on a thread of their own unless `wait`. Returns the
        deliveries that were started (not those told before)."""
        cid = customer["id"] if customer else ""
        data = {**payload, "customer_id": cid, **({"customer_name": customer.get("name")} if customer else {})}
        msg = message(event, data)
        started = []
        for target in self.channels(customer, event):
            row = self.shop.store.add_notification(cid, event, key or f"{event}:{time.time_ns()}", target["channel"], target["target"])
            if row is None:
                continue   # told before
            started.append({"id": row["id"], "channel": target["channel"], "target": target["target"], "of": target["of"]})
            job = threading.Thread(target=self._send, args=(row["id"], target, event, data, msg), daemon=True, name="caf-notify")
            job.start()
            self._threads.append(job)
        if wait:
            self.wait()
        return started

    def wait(self, timeout: float = 30.0) -> None:
        """Until the deliveries under way are done (a test, the command line)."""
        jobs, self._threads = self._threads, []
        for job in jobs:
            job.join(timeout)

    def _send(self, row_id: int, target: dict[str, Any], event: str, data: dict[str, Any], msg: dict[str, Any]) -> None:
        try:
            if target["channel"] == "email":
                cfg = smtp_settings()
                if cfg is None:
                    raise NotifyError("no mail server is set on this server (CAF_SMTP_HOST)")
                send_email(cfg, target["to"], msg, smtp=self.smtp)
            else:
                self._guard(target["url"])
                if target["channel"] == "teams":
                    send_teams(target["url"], msg, post=self.post, pause=self.pause)
                else:
                    send_webhook(target["url"], target.get("secret"), event, data, post=self.post, pause=self.pause)
            self.shop.store.set_notification(row_id, "sent")
        except Exception as exc:  # noqa: BLE001 - a delivery that fails is written down, never raised into a run
            self.shop.store.set_notification(row_id, "failed", str(exc)[:300])
            log.warning("notify: %s to %s (%s) failed: %s", event, target["channel"], target["target"], exc)

    def _guard(self, url: str) -> None:
        """An address somebody configured is called only when it is a public one (never this server or its network)."""
        from .core.security import Policy, PolicyError, service_settings

        if not str(url).lower().startswith("https://"):
            raise NotifyError("not an https address")
        try:
            Policy(service_settings(self.shop.settings)).check_endpoint(url)
        except PolicyError as exc:
            raise NotifyError(str(exc)) from exc

    # ---- what the shop calls -------------------------------------------------------------------
    def run_settled(self, customer: dict[str, Any] | None, view: dict[str, Any]) -> None:
        """A run settled: say that actions wait on it, or how it ended."""
        run_id, status = view.get("run_id"), view.get("status")
        if not run_id:
            return
        base = {"run_id": run_id, "goal": view.get("goal") or "", "label": (view.get("flow") or {}).get("name") or view.get("label") or ""}
        if status == "awaiting_approval":
            waiting = view.get("pending_approvals") or []
            if waiting:
                occasion = hashlib.sha256("|".join(sorted(f"{p.get('step')}:{p.get('kind')}:{p.get('id') or p.get('key') or ''}" for p in waiting)).encode()).hexdigest()[:16]
                self.tell("approval.waiting", customer, {**base, "actions": [{"kind": p.get("kind"), "summary": p.get("summary"), "step": p.get("step"),
                                                                              "mandatory": bool(p.get("mandatory"))} for p in waiting]},
                          key=f"{run_id}:{occasion}")
        elif status == "failed":
            self.tell("run.failed", customer, {**base, "error": view.get("error") or "", **_cost(view)}, key=str(run_id))
        elif status in ("completed", "completed_with_errors"):
            self.tell("run.completed", customer, {**base, **_cost(view)}, key=str(run_id))

    def spend_alert(self, customer: dict[str, Any], alert: dict[str, Any]) -> None:
        d = alert.get("detail") or {}
        self.tell("spend.alert", customer, {"month": alert.get("period"), "mark": f"{float(alert.get('level') or 0):.0%}", "spent": d.get("spent"),
                                            "cap": d.get("cap"), "currency": d.get("currency")}, key=f"{alert.get('period')}:{alert.get('level')}")


def _cost(view: dict[str, Any]) -> dict[str, Any]:
    total = sum(float(((s.get("result") or {}).get("metrics") or {}).get("cost_usd") or 0) for s in view.get("steps") or [])
    return {"cost_usd": round(total, 6)} if total else {}


__all__ = ["Notifier", "NotifyError", "sign", "verify", "message", "teams_card", "email_message", "send_teams", "send_webhook", "send_email",
           "smtp_settings", "operator_channels", "targets", "public_url", "SIGNATURE", "DEFAULT_EVENTS"]
