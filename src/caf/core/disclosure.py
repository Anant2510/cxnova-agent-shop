"""What the layer says of what a model wrote.

Three things, each decided by the `disclosure` settings (the server's in config/settings.yaml, or an account's own in
its policy):

    mark    Every result says, for a machine to read, whether a model wrote any of it (`provenance.ai`), and every run
            keeps a list of the files it produced with the SHA-256 of each, time-stamped and signed with this layer's
            key (`runs/<run id>/provenance.json`). On unless switched off.
    label   A visible line, such as "Generated with AI". None unless one is set.
    show    Where that line is put: at the end of the text files a model wrote (`files`), and at the end of what an agent
            proposes to publish: an e-mail, a page, a press release (`published`).

A model "wrote" a result when the agent that produced it made at least one model call that answered, on a model that is
not this layer's offline stand-in. What an agent calculated, looked up or rendered without a model is marked as that.

The list is signed with the key that signs this layer's agent card (ES256; the public half is at
/.well-known/jwks.json), over its canonical JSON. A file can be checked against it by its hash: `find`.

This is a record and a label, not a watermark: nothing is hidden in the text itself, and a file that is edited no
longer matches its hash. See docs/GOVERNANCE.md for what that does and does not give under the EU AI Act's Article 50.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("caf.disclosure")

# IPTC's term for media "created using generative AI" (the digital source type vocabulary)
SOURCE_TYPE = "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
MANIFEST = "provenance.json"
PLACES = ("files", "published")
# what an agent proposes to publish, and where in it people read: the field, and the form its text is in
PUBLISHED: dict[str, dict[str, str]] = {
    "esp.export": {"html": "html", "text": "text", "mjml": "mjml"},
    "cms.publish": {"body": "@body_format"},
    "newswire.distribute": {"body": "text"},
}
TEXT_FILES = {".md": "markdown", ".markdown": "markdown", ".html": "html", ".htm": "html", ".txt": "text", ".mjml": "mjml"}
_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ settings
def normalise(raw: Any) -> dict[str, Any]:
    """The `disclosure` settings as this module reads them, whatever form they were written in."""
    raw = raw if isinstance(raw, dict) else {}
    mark = raw.get("mark", True)
    show = raw.get("show") or []
    if isinstance(show, str):
        show = [s.strip() for s in show.split(",")]
    return {"mark": str(mark).strip().lower() not in ("false", "0", "no", "off", "none") if not isinstance(mark, bool) else mark,
            "label": str(raw.get("label") or "").strip(),
            "show": [s for s in PLACES if s in {str(x).strip().lower() for x in show}],
            "responsible": str(raw.get("responsible") or "").strip()}


def settings_of(settings: Any) -> dict[str, Any]:
    """What applies to a run under these settings: the account's own when its policy says anything, else the server's."""
    own = (getattr(settings, "tenant", None) or {}).get("disclosure")
    return normalise(own if own else getattr(settings, "disclosure", None))


# ------------------------------------------------------------------------------------------------ the result
def wrote(ctx: Any) -> bool:
    """A model wrote some or all of what this agent produced in this run."""
    return bool(ctx.meter.calls) and not ctx.llm.offline


def stamp(ctx: Any) -> dict[str, Any]:
    """The `ai` block of a result's provenance: what a machine reads to know whether a model wrote any of it."""
    from .. import __version__
    from ..branding import PRODUCT

    out: dict[str, Any] = {"generated": wrote(ctx), "system": f"{PRODUCT.name} {__version__}"}
    if out["generated"]:
        out.update({"source_type": SOURCE_TYPE, "provider": ctx.llm.provider, "models": sorted(ctx.meter.models), "calls": int(ctx.meter.calls)})
    if {"tools", "agents"} & set(ctx.used_connectors):   # done by somebody else's tool or agent: what wrote it is theirs to say
        out["outside"] = True
    return out


# ------------------------------------------------------------------------------------------------ the visible line
def with_label(text: str, label: str, form: str) -> str:
    """`text` with the line at its end, in the way its form shows a line. Put once: text that ends with it is left alone."""
    if not label or not isinstance(text, str) or not text.strip():
        return text
    if form == "html":
        if 'data-ai-disclosure="true"' in text:
            return text
        line = f'<p data-ai-disclosure="true" style="font-size:12px;color:#666666">{html.escape(label)}</p>'
        found = list(re.finditer(r"</body\s*>", text, re.I))
        return text[:found[-1].start()] + line + "\n" + text[found[-1].start():] if found else text.rstrip() + "\n" + line + "\n"
    if form == "mjml":
        if "<!-- ai-disclosure -->" in text:
            return text
        found = list(re.finditer(r"</mj-body\s*>", text, re.I))
        if not found:   # not a whole MJML document: there is no place in it that is surely shown
            return text
        line = (f'<!-- ai-disclosure --><mj-section><mj-column><mj-text font-size="12px" color="#666666">{html.escape(label)}</mj-text>'
                f"</mj-column></mj-section>")
        return text[:found[-1].start()] + line + "\n" + text[found[-1].start():]
    line = f"*{label}*" if form == "markdown" else label
    return text if text.rstrip().endswith(line) else text.rstrip() + "\n\n" + line + "\n"


def label_actions(ctx: Any, actions: list[Any]) -> int:
    """Put the visible line into what these actions would publish, before anybody is asked to approve them (so what a
    person approves is what goes out). Returns how many actions it was put into."""
    cfg = settings_of(ctx.settings)
    if not (cfg["label"] and "published" in cfg["show"] and wrote(ctx)):
        return 0
    done = 0
    for action in actions:
        fields = PUBLISHED.get(getattr(action, "kind", ""))
        payload = getattr(action, "payload", None)
        if not fields or not isinstance(payload, dict) or getattr(action, "status", "pending") != "pending":
            continue
        changed = False
        for field, form in fields.items():
            form = str(payload.get("body_format") or "text") if form == "@body_format" else form
            new = with_label(payload.get(field), cfg["label"], form)
            if new != payload.get(field):
                payload[field], changed = new, True
        done += int(changed)
    return done


def _label_files(ctx: Any, artifacts: list[Any], label: str) -> int:
    done = 0
    for ref in artifacts:
        rel = ref.get("path") if isinstance(ref, dict) else getattr(ref, "path", None)
        form = TEXT_FILES.get(Path(str(rel or "")).suffix.lower())
        if not rel or not form:
            continue
        path = Path(ctx.settings.runs_dir) / rel
        try:
            text = path.read_text(encoding="utf-8")
            new = with_label(text, label, form)
            if new != text:
                path.write_text(new, encoding="utf-8")
                done += 1
                size = path.stat().st_size
                if isinstance(ref, dict):
                    ref["size"] = size
                else:
                    ref.size = size
        except (OSError, UnicodeDecodeError):   # a file that is not there or is not text is not labelled; the list still has its hash
            continue
    return done


# ------------------------------------------------------------------------------------------------ the signed list
def _signer(settings: Any) -> tuple[Any, dict[str, str]] | None:
    try:
        from ..shop import get_shop

        return get_shop(settings).identity.signing_key()
    except Exception:  # noqa: BLE001 - no key, or no shop on this machine: the list is kept unsigned and says so
        return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _signed(doc: dict[str, Any], settings: Any) -> dict[str, Any]:
    from . import jose

    body = {k: v for k, v in doc.items() if k != "signatures"}
    signer = _signer(settings)
    if signer is None:
        return {**body, "signatures": []}
    key, jwk = signer
    header = {"alg": "ES256", "typ": "JOSE", "kid": jwk["kid"]}
    if os.environ.get("CAF_PUBLIC_URL"):   # where the key that checks this is published
        header["jku"] = os.environ["CAF_PUBLIC_URL"].rstrip("/") + "/.well-known/jwks.json"
    protected, signature = jose.sign_detached(key, header, jose.canonical(body).encode("utf-8"))
    return {**body, "signatures": [{"protected": protected, "signature": signature}]}


def record(ctx: Any, agent_id: str, artifacts: list[Any], ai: dict[str, Any]) -> dict[str, Any] | None:
    """Add this agent's files to the run's list (`runs/<run id>/provenance.json`) and sign the list again. A run that
    produced no file keeps no list."""
    from .. import __version__
    from ..branding import PRODUCT

    runs_dir = Path(ctx.settings.runs_dir)
    items = []
    for ref in artifacts:
        rel = ref.get("path") if isinstance(ref, dict) else getattr(ref, "path", None)
        path = runs_dir / str(rel or "")
        if not rel or not path.is_file():
            continue
        item = {"path": str(rel), "sha256": _sha256(path), "bytes": path.stat().st_size,
                "mime": str((ref.get("mime") if isinstance(ref, dict) else getattr(ref, "mime", "")) or ""),
                "agent": agent_id, "ai_generated": bool(ai.get("generated")), "at": _now()}
        if ai.get("generated"):
            item.update({"source_type": SOURCE_TYPE, "models": list(ai.get("models") or [])})
        items.append(item)
    if not items:
        return None
    target = runs_dir / ctx.run_id / MANIFEST
    with _lock:   # steps of one run finish side by side
        try:
            doc = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
        except (OSError, ValueError):
            doc = {}
        kept = [i for i in doc.get("items") or [] if isinstance(i, dict) and i.get("path") not in {n["path"] for n in items}]
        issuer = os.environ.get("CAF_PUBLIC_URL", "").rstrip("/")   # the address this layer is known by, when it has one
        doc = _signed({"version": 1, "run_id": ctx.run_id, "system": {"name": PRODUCT.name, "version": __version__},
                       **({"issuer": issuer} if issuer else {}), "signed_at": _now(),
                       "items": sorted(kept + items, key=lambda i: i["path"])}, ctx.settings)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
    return doc


def apply(ctx: Any, agent_id: str, artifacts: list[Any], labelled_actions: int = 0) -> dict[str, Any] | None:
    """At the end of an agent's run: label the text files when asked to, record the files, and hand back the `ai` block
    for the result (None when marking is switched off). Never fails a run."""
    try:
        cfg = settings_of(ctx.settings)
        ai = stamp(ctx)
        files = _label_files(ctx, artifacts, cfg["label"]) if (cfg["label"] and "files" in cfg["show"] and ai["generated"]) else 0
        if files or labelled_actions:
            ai["label"] = {"text": cfg["label"], "files": files, "actions": labelled_actions}
        if not cfg["mark"]:
            return None
        doc = record(ctx, agent_id, artifacts, ai)
        if doc is not None:
            ai["list"] = {"path": f"{ctx.run_id}/{MANIFEST}", "signed": bool(doc.get("signatures"))}
        return ai
    except Exception:  # noqa: BLE001 - a result is never lost to its own label
        log.warning("disclosure: a result could not be marked", exc_info=True)
        return None


# ------------------------------------------------------------------------------------------------ reading it back
def read(settings: Any, run_id: str) -> dict[str, Any] | None:
    target = Path(settings.runs_dir) / run_id / MANIFEST
    try:
        return json.loads(target.read_text(encoding="utf-8")) if target.is_file() else None
    except (OSError, ValueError):
        return None


def verify(settings: Any, doc: dict[str, Any], jwk: dict[str, Any] | None = None) -> dict[str, Any]:
    """Whether a list is this layer's (its signature, against this layer's key or the one given) and whether the files
    it names are still what it says (their hashes, for the files that are here)."""
    from . import jose

    out: dict[str, Any] = {"signed": bool(doc.get("signatures")), "signature": None, "files": {"same": 0, "changed": [], "gone": []}}
    if out["signed"]:
        key = jwk or ((_signer(settings) or (None, None))[1])
        try:
            sig = doc["signatures"][0]
            jose.verify_detached(key, sig["protected"], jose.canonical({k: v for k, v in doc.items() if k != "signatures"}).encode("utf-8"), sig["signature"])
            out["signature"] = "valid"
        except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, it does not check out
            out["signature"] = f"not valid: {exc}" if key else "cannot be checked: this layer has no key"
    for item in doc.get("items") or []:
        path = Path(settings.runs_dir) / str(item.get("path") or "")
        if not path.is_file():
            out["files"]["gone"].append(item.get("path"))
        elif _sha256(path) != item.get("sha256"):
            out["files"]["changed"].append(item.get("path"))
        else:
            out["files"]["same"] += 1
    return out


def find(settings: Any, sha256: str, run_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """The runs of this layer that produced a file with this SHA-256: the entries of their lists that name it. Looks in
    the runs named, or in every run kept here."""
    wanted = str(sha256 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", wanted):
        raise ValueError("a SHA-256 is 64 hexadecimal characters")
    runs_dir = Path(settings.runs_dir)
    lists = [runs_dir / r / MANIFEST for r in run_ids] if run_ids is not None else sorted(runs_dir.glob(f"*/{MANIFEST}"))
    found = []
    for target in lists:
        try:
            doc = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for item in doc.get("items") or []:
            if isinstance(item, dict) and item.get("sha256") == wanted:
                found.append({"run_id": doc.get("run_id") or target.parent.name, **{k: item.get(k) for k in ("path", "agent", "ai_generated", "models", "at")},
                              "signed": bool(doc.get("signatures")), "signed_at": doc.get("signed_at")})
    return found


def sha256_of(path: str | Path) -> str:
    return _sha256(Path(path))
