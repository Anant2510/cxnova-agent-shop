"""What the layer keeps, for how long, and how it leaves.

Four things an operator has to be able to do with the data on this server, and a fifth to know what there is:

  where     what is kept and where: the records, the run files, each account's share
  prune     remove the files and records of runs past their retention (a customer's policy, or the server's setting)
  export    everything held about one account, as one archive: the account's right to a copy of its data
  erase     everything held about one account, gone: its right to have it deleted
  backup    a consistent copy of the records and the files, taken while the service runs

What is kept where:

  <data>/shop.db                 accounts, keys (as hashes), subscriptions, policies (credentials encrypted), people and
                                 their sessions, the usage meter, alerts, the audit log
  <data>/orchestrator.db         the run index, each run's checkpoints, the decisions on held actions
  <data>/workspaces/<id>.json    an account's own estate and skills
  <data>/docuinsights/c-<id>/    an account's cases, knowledge and ledger in the DocuInsights workbench
  <runs>/<run id>/               one run's trace and what its agents produced
  <runs>/_customers/<id>/        what an account's agents keep between runs, and what its connectors wrote locally

Nothing here reaches outside this server. What a model provider, a customer's own systems or a backup hold is theirs
to remove; docs/DATA.md says what that leaves an operator to do.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ..config import data_dir
from .store import ShopError, now_iso

_STAMP = re.compile(r"-(\d{8})-(\d{6})-[0-9a-f]{6}$")      # what new_run_id() puts at the end of a run id
OPEN = ("queued", "running", "awaiting_approval", "stalled")   # a run that has not said how it ends: never pruned
DATABASES = (".db", ".sqlite", ".sqlite3")
BESIDE_A_DATABASE = ("-wal", "-shm", "-journal")


class LifecycleError(ShopError):
    pass


# ------------------------------------------------------------------------------------------------ places
def places(settings: Any) -> dict[str, Path]:
    data, runs = data_dir(settings), Path(settings.runs_dir)
    return {"data": data, "runs": runs, "shop_db": data / "shop.db", "orchestrator_db": data / "orchestrator.db",
            "workspaces": data / "workspaces", "docuinsights": data / "docuinsights", "kept_between_runs": runs / "_customers"}


def account_places(settings: Any, customer_id: str) -> dict[str, Path]:
    """Where one account's own files are (its run folders are found through the record of whose run each is)."""
    from ..accelerators.docuinsights import tenant_of

    p = places(settings)
    return {"workspace": p["workspaces"] / f"{customer_id}.json", "kept_between_runs": p["kept_between_runs"] / customer_id,
            "docuinsights": p["docuinsights"] / tenant_of(customer_id)}


def size_of(path: Path) -> int:
    """Bytes under a path (a file or a folder); 0 when it is not there."""
    try:
        if path.is_file():
            return path.stat().st_size
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    except OSError:
        return 0


def run_folders(settings: Any) -> Iterator[Path]:
    """Every run's folder under <runs>. Names that start with `_` or `.` are the layer's own stores, not runs."""
    runs = Path(settings.runs_dir)
    if not runs.is_dir():
        return
    for folder in sorted(runs.iterdir()):
        if folder.is_dir() and not folder.name.startswith(("_", ".")):
            yield folder


def started(run_id: str, folder: Path | None = None) -> datetime | None:
    """When a run started: the time in its id, or else the time its folder was last written."""
    m = _STAMP.search(run_id)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(folder.stat().st_mtime, tz=timezone.utc) if folder is not None else None
    except OSError:
        return None


# ------------------------------------------------------------------------------------------------ retention
def server_days(settings: Any) -> int:
    """How long the server keeps a run's files when the account's policy does not say (0: for good).
    CAF_KEEP_RUN_FILES_DAYS overrides the settings file."""
    raw: Any = os.environ.get("CAF_KEEP_RUN_FILES_DAYS")
    if raw is None:
        raw = (settings.orchestrator or {}).get("keep_files_days")
    try:
        return max(0, int(float(raw or 0)))
    except (TypeError, ValueError):
        return 0


def retention(shop: Any, customer_id: str | None) -> dict[str, Any]:
    """How long an account's run files are kept and who said so: its policy (`data.keep_run_records_days`), else the
    server (`orchestrator.keep_files_days`), else for good (days: 0). The operator's own runs follow the server."""
    if customer_id:
        try:
            days = shop.policy_of(shop.store.get_customer(customer_id)).data.keep_run_records_days
        except ShopError:
            days = None   # the account is gone: its leftovers follow the server's setting
        if days:
            return {"days": int(days), "set_by": "policy"}
    days = server_days(shop.settings)
    return {"days": days, "set_by": "server" if days else None}


def _indexed(orchestrator: Any) -> dict[str, dict[str, str]]:
    """run id -> {status, customer_id} for the runs the orchestrator's index knows."""
    if orchestrator is None:
        return {}
    try:
        return {r["run_id"]: {"status": str(r.get("status") or ""), "customer_id": str(r.get("customer_id") or "")}
                for r in orchestrator.store.list(limit=1_000_000)}
    except Exception:  # noqa: BLE001 - an index that cannot be read: the shop's own record of whose run each is still holds
        return {}


def _owner(shop: Any, indexed: dict[str, dict[str, str]], run_id: str) -> str | None:
    """Whose run this is, by the shop's record or else by the run index (None: the operator's, or nobody's any more)."""
    return shop.store.run_owner(run_id) or (indexed.get(run_id) or {}).get("customer_id") or None


def prune(shop: Any, *, orchestrator: Any = None, older_than_days: int | None = None, customer_id: str | None = None,
          dry_run: bool = True, now: datetime | None = None) -> dict[str, Any]:
    """Remove the files and the records of runs past their retention.

    A run's retention is its account's (`retention`); `older_than_days` puts one number in its place for this call, for
    a one-off clean-up. A run that is still open (running, queued, waiting for an approval, cut off and continuable) is
    never removed, however old. What goes for a run: its folder, its place in the run index with its checkpoints and
    decisions, and the record of whose run it was. What stays: the lines it left on the usage meter (counts and cost,
    no content) and in the audit log. With `dry_run` nothing is removed and the answer says what would be."""
    now = now or datetime.now(timezone.utc)
    if older_than_days is not None and older_than_days < 1:
        raise LifecycleError("older_than_days is a number of days, 1 or more")
    if orchestrator is None and not dry_run:
        raise LifecycleError("removing runs needs the run index, to tell a run that is still open from one that has ended")
    indexed = _indexed(orchestrator)
    rules: dict[str | None, dict[str, Any]] = {}
    removed, kept_open, freed = [], 0, 0
    for folder in run_folders(shop.settings):
        run_id = folder.name
        owner = _owner(shop, indexed, run_id)
        if customer_id is not None and owner != customer_id:
            continue
        rule = rules.setdefault(owner, retention(shop, owner))
        days = older_than_days if older_than_days is not None else rule["days"]
        when = started(run_id, folder)
        if not days or when is None or now - when <= timedelta(days=days):
            continue
        if (indexed.get(run_id) or {}).get("status") in OPEN:
            kept_open += 1
            continue
        size = size_of(folder)
        if not dry_run:
            shutil.rmtree(folder, ignore_errors=True)
            if folder.exists():
                continue   # could not be removed (a file in use): it is tried again next time, and not reported as gone
            forget_run(shop, orchestrator, run_id)
        removed.append({"run_id": run_id, "customer_id": owner or "", "started": when.isoformat(timespec="seconds"), "bytes": size,
                        "kept_days": days})
        freed += size
    out = {"dry_run": dry_run, "runs": len(removed), "bytes": freed, "kept_open": kept_open, "removed": removed}
    if removed and not dry_run:
        by_owner: dict[str, int] = {}
        for r in removed:
            by_owner[r["customer_id"]] = by_owner.get(r["customer_id"], 0) + 1
        for owner, n in sorted(by_owner.items()):
            shop.identity.record("runs.pruned", target=owner or "operator", customer_id=owner, actor="retention" if older_than_days is None else None,
                                 detail={"runs": n, "older_than_days": older_than_days if older_than_days is not None else rules[owner or None]["days"]})
    return out


def forget_run(shop: Any, orchestrator: Any, run_id: str) -> None:
    """Take a run out of the records that point at its files: the index with its checkpoints and decisions, and whose it was."""
    if orchestrator is not None:
        try:
            orchestrator.checkpointer.delete_thread(run_id)
            orchestrator.store.forget(run_id)
        except Exception:  # noqa: BLE001 - housekeeping: a run that cannot be forgotten now is forgotten by the next prune
            pass
    shop.store.forget_run(run_id)


# ------------------------------------------------------------------------------------------------ inventory
def inventory(shop: Any, orchestrator: Any = None) -> dict[str, Any]:
    """What is kept and where, in figures: no content."""
    settings, p = shop.settings, places(shop.settings)
    owners: dict[str, dict[str, Any]] = {}
    oldest, total_runs, total_bytes = None, 0, 0
    indexed = _indexed(orchestrator)
    for folder in run_folders(settings):
        owner = _owner(shop, indexed, folder.name) or ""
        row = owners.setdefault(owner, {"customer_id": owner, "runs": 0, "bytes": 0, "oldest": None})
        size, when = size_of(folder), started(folder.name, folder)
        row["runs"] += 1
        row["bytes"] += size
        total_runs += 1
        total_bytes += size
        stamp = when.isoformat(timespec="seconds") if when else None
        if stamp and (row["oldest"] is None or stamp < row["oldest"]):
            row["oldest"] = stamp
        if stamp and (oldest is None or stamp < oldest):
            oldest = stamp
    accounts = []
    for c in shop.store.list_customers():
        mine = account_places(settings, c["id"])
        kept = retention(shop, c["id"])
        row = owners.pop(c["id"], {"customer_id": c["id"], "runs": 0, "bytes": 0, "oldest": None})
        accounts.append({**row, "name": c["name"], "status": c["status"], "keep_days": kept["days"], "keep_set_by": kept["set_by"],
                         "kept_between_runs_bytes": size_of(mine["kept_between_runs"]), "workspace_bytes": size_of(mine["workspace"]),
                         "docuinsights_bytes": size_of(mine["docuinsights"])})
    operator = owners.pop("", {"customer_id": "", "runs": 0, "bytes": 0, "oldest": None})
    counts = shop.store.counts()
    return {"data_dir": str(p["data"]), "runs_dir": str(p["runs"]),
            "records": {"shop_db_bytes": size_of(p["shop_db"]), "orchestrator_db_bytes": size_of(p["orchestrator_db"]), **counts},
            "runs": {"folders": total_runs, "bytes": total_bytes, "oldest": oldest},
            "server_keep_files_days": server_days(settings),
            "store_keep_runs_days": float((settings.orchestrator or {}).get("keep_runs_days") or 0),
            "operator": {**operator, "keep_days": server_days(settings)},
            "accounts": accounts,
            "no_account": sorted(owners.values(), key=lambda r: r["customer_id"])}   # runs of accounts that are gone


def account_runs(shop: Any, orchestrator: Any, customer_id: str, rows: dict[str, list[dict[str, Any]]]) -> tuple[list[str], list[dict[str, Any]]]:
    """The runs of an account, by either record of them: (their ids, the run index's rows). The shop writes down whose
    run each is and the orchestrator's index says so too; a run named by one and not the other is still the account's."""
    index: list[dict[str, Any]] = []
    if orchestrator is not None:
        try:
            index = list(orchestrator.store.list(limit=1_000_000, customer_id=customer_id))
        except Exception:  # noqa: BLE001 - an index that cannot be read leaves the shop's own record to go by
            index = []
    return sorted({r["run_id"] for r in rows["runs"]} | {r["run_id"] for r in index}), index


# ------------------------------------------------------------------------------------------------ export
def _add_tree(archive: zipfile.ZipFile, root: Path, under: str) -> int:
    n = 0
    if root.is_file():
        archive.write(root, under)
        return 1
    if not root.is_dir():
        return 0
    for f in sorted(root.rglob("*")):
        if f.is_file() and not f.name.endswith(BESIDE_A_DATABASE):
            archive.write(f, f"{under}/{f.relative_to(root).as_posix()}")
            n += 1
    return n


def export_account(shop: Any, customer_id: str, out: str | Path, *, orchestrator: Any = None) -> dict[str, Any]:
    """Everything held about one account, as one zip: its record and policy (credentials masked), keys (never the
    keys themselves: they are kept as hashes), subscriptions, people, usage, alerts, the audit entries on it, its
    workspace, its runs with their files, and what its agents kept between runs."""
    customer = shop.store.get_customer(customer_id)
    out = Path(out)
    if out.is_dir() or out.suffix.lower() != ".zip":   # a folder to write it in (made if it is not there), not a file name
        out = out / f"{customer_id}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    mine = account_places(shop.settings, customer_id)
    rows = shop.store.account_rows(customer_id)
    run_ids, index = account_runs(shop, orchestrator, customer_id, rows)
    account = {"exported_at": now_iso(), "customer": {k: customer.get(k) for k in ("id", "name", "run_mode", "status", "contact", "notes",
                                                                                   "created_at", "updated_at", "last_check")},
               "policy": shop.policy_of(customer).redacted(), "subscriptions": rows["subscriptions"], "keys": rows["keys"],
               "people": rows["people"], "retention": retention(shop, customer_id)}
    counts = {"runs": 0, "run_files": 0, "kept_files": 0, "usage": len(rows["usage"]), "audit": len(rows["audit"]), "people": len(rows["people"])}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", f"Export of the account '{customer_id}' ({customer['name']}), made {account['exported_at']}.\n"
                                 "account.json   the account, its policy (credentials masked), subscriptions, keys (no key itself) and people\n"
                                 "usage.jsonl    every metered run: agent, outcome, tokens, cost\n"
                                 "alerts.jsonl   the marks of the monthly spend cap the account passed\n"
                                 "audit.jsonl    what was changed on the account and decided on its runs, and by whom\n"
                                 "runs.jsonl     the run index: goal, status, steps, cost\n"
                                 "runs/<id>/     each run's trace and what its agents produced\n"
                                 "kept/          what the account's agents kept between runs, and what its connectors wrote locally\n"
                                 "workspace.json the account's own estate and skills\n"
                                 "docuinsights/  its cases, knowledge and ledger in the DocuInsights workbench\n")
        z.writestr("account.json", json.dumps(account, indent=2, default=str, ensure_ascii=False))
        for name in ("usage", "alerts", "audit"):
            z.writestr(f"{name}.jsonl", "".join(json.dumps(r, default=str, ensure_ascii=False) + "\n" for r in rows[name]))
        z.writestr("runs.jsonl", "".join(json.dumps(r, default=str, ensure_ascii=False) + "\n" for r in (index or rows["runs"])))
        for run_id in run_ids:
            folder = Path(shop.settings.runs_dir) / run_id
            if folder.is_dir():
                counts["runs"] += 1
                counts["run_files"] += _add_tree(z, folder, f"runs/{run_id}")
        counts["kept_files"] = _add_tree(z, mine["kept_between_runs"], "kept")
        _add_tree(z, mine["workspace"], "workspace.json")
        counts["docuinsights_files"] = _add_tree(z, mine["docuinsights"], "docuinsights")
    shop.identity.record("account.exported", target=customer_id, customer_id=customer_id, detail={k: v for k, v in counts.items() if v})
    return {"file": str(out), "bytes": out.stat().st_size, **counts}


# ------------------------------------------------------------------------------------------------ erasure
def erase_account(shop: Any, customer_id: str, *, orchestrator: Any = None, keep_usage: bool = False, dry_run: bool = True) -> dict[str, Any]:
    """Remove everything held about one account: its run files, what its agents kept between runs, its workspace, its
    cases in DocuInsights, its runs in the index, its people and their sessions, its keys, subscriptions, alerts and
    its record. With `keep_usage` the lines on the usage meter stay (counts and cost by agent, under the account's id:
    what an invoice rests on). The audit log keeps its entries on the account and gains one that says it was erased:
    the log shows tampering, so an entry cannot leave it. With `dry_run` nothing is removed.

    Not reached from here: copies in backups, what a model provider or the account's own systems hold, and a key that
    was handed out (it stops working; the person who has it still has the text)."""
    customer = shop.store.get_customer(customer_id)
    mine = account_places(shop.settings, customer_id)
    rows = shop.store.account_rows(customer_id)
    run_ids, _ = account_runs(shop, orchestrator, customer_id, rows)
    folders = [f for f in (Path(shop.settings.runs_dir) / run_id for run_id in run_ids) if f.is_dir()]
    report = {"dry_run": dry_run, "customer_id": customer_id, "name": customer["name"],
              "run_folders": len(folders), "bytes": sum(size_of(f) for f in folders) + sum(size_of(p) for p in mine.values()),
              "runs": len(run_ids), "usage": 0 if keep_usage else len(rows["usage"]), "usage_kept": len(rows["usage"]) if keep_usage else 0,
              "people": len(rows["people"]), "keys": len(rows["keys"]), "subscriptions": len(rows["subscriptions"]), "alerts": len(rows["alerts"]),
              "workspace": mine["workspace"].exists(), "kept_between_runs": mine["kept_between_runs"].exists(),
              "docuinsights": mine["docuinsights"].exists(), "audit_entries_kept": len(rows["audit"])}
    if dry_run:
        return report
    left = []
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            left.append(str(folder))
    for name in ("kept_between_runs", "docuinsights"):
        shutil.rmtree(mine[name], ignore_errors=True)
        if mine[name].exists():
            left.append(str(mine[name]))
    try:
        mine["workspace"].unlink(missing_ok=True)
    except OSError:
        left.append(str(mine["workspace"]))
    for run_id in run_ids if orchestrator is not None else []:
        try:
            orchestrator.checkpointer.delete_thread(run_id)
            orchestrator.store.forget(run_id)
        except Exception:  # noqa: BLE001 - reported below as left, never a reason to keep the rest
            left.append(f"run index: {run_id}")
    shop.store.erase_account(customer_id, keep_usage=keep_usage)
    report["left_behind"] = left
    shop.identity.record("account.erased", target=customer_id, customer_id=customer_id,
                         detail={k: report[k] for k in ("run_folders", "runs", "usage", "usage_kept", "people", "keys") if report[k]}
                                | ({"left_behind": len(left)} if left else {}))
    return report


# ------------------------------------------------------------------------------------------------ backup
def _databases(root: Path) -> Iterator[Path]:
    if root.is_dir():
        for f in sorted(root.rglob("*")):
            if f.is_file() and f.suffix in DATABASES:
                yield f


def _copy_database(src: Path, dst: Path) -> str:
    """A consistent copy of a SQLite file that may be in use (SQLite's online backup), and what its own check says of the copy."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    source, target = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30), sqlite3.connect(dst)
    try:
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")   # the copy is one file: nothing beside it that has to travel with it
        verdict = target.execute("PRAGMA integrity_check").fetchone()
    finally:
        target.close()
        source.close()
    return str(verdict[0]) if verdict else "no answer"


def backup(settings: Any, out: str | Path, *, runs: bool = True) -> dict[str, Any]:
    """A copy of the records and the files in a new folder under `out`, safe to take while the service runs: every
    SQLite file is copied through SQLite's own backup (a consistent state, not a file caught mid-write) and checked;
    everything else is copied as it is. `runs=False` leaves the run files out. `.env` is not in it: the keys the layer
    runs on belong in a secret store, and `CAF_SECRET_KEY` in particular is what reads the credentials a restored
    policy holds."""
    p = places(settings)
    data_root, runs_root = p["data"].resolve(), p["runs"].resolve()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = Path(out) / f"cxnova-backup-{stamp}"
    if target.exists():
        raise LifecycleError(f"{target} exists already")
    for root in (data_root, runs_root):   # checked before anything is made: a copy inside what it copies would copy itself
        if _within(target, root):
            raise LifecycleError(f"the backup folder {target} would be inside {root}: choose a folder outside the data it copies")
    target.mkdir(parents=True)
    manifest: dict[str, Any] = {"made_at": now_iso(), "data_dir": str(data_root), "runs_dir": str(runs_root), "run_files": bool(runs),
                                "databases": [], "files": 0, "bytes": 0}
    nested = _within(runs_root, data_root)   # the run files live inside the data folder: one tree, copied once
    roots = [("data", data_root)] + ([("runs", runs_root)] if runs and not nested else [])

    def left_out(f: Path) -> bool:
        return not runs and nested and runs_root in f.parents

    for label, root in roots:
        if not root.is_dir():
            continue
        for db in _databases(root):
            if left_out(db):
                continue
            rel = db.relative_to(root).as_posix()
            try:
                verdict = _copy_database(db, target / label / rel)
            except sqlite3.Error as exc:
                verdict = f"not copied: {exc}"
            manifest["databases"].append({"file": f"{label}/{rel}", "check": verdict, "bytes": size_of(target / label / rel)})
        for f in sorted(root.rglob("*")):
            if not f.is_file() or f.suffix in DATABASES or f.name.endswith(BESIDE_A_DATABASE) or left_out(f):
                continue
            dst = target / label / f.relative_to(root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(f, dst)
                manifest["files"] += 1
            except OSError:
                manifest.setdefault("not_copied", []).append(f"{label}/{f.relative_to(root).as_posix()}")
    manifest["bytes"] = size_of(target)
    manifest["ok"] = all(d["check"] == "ok" for d in manifest["databases"]) and not manifest.get("not_copied")
    (target / "backup.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"folder": str(target), **manifest}


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


__all__ = ["places", "account_places", "inventory", "retention", "prune", "export_account", "erase_account", "backup", "started",
           "run_folders", "LifecycleError", "OPEN"]
