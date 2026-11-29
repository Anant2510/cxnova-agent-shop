"""Orchestrator service: start, follow, approve, resume and continue runs. Backed by a LangGraph checkpointer.

Run state is durable by default (orchestrator.run_store: sqlite, see caf.orchestrator.persistence): every run's
checkpoints, status and approval decisions are in $CAF_DATA_DIR/orchestrator.db, so a restart of the service keeps
finished runs viewable, held actions approvable and runs cut off mid-way resumable (``continue_run``). In memory, the
orchestrator holds only the runs in flight: a run's context and checkpoints are dropped as soon as it settles.

Runs can execute on the calling thread (``wait=None``: the CLI, tests, scripts) or on a bounded worker pool
(``wait=<seconds>``: REST, MCP and A2A). With a pool, ``start`` waits up to ``wait`` seconds and returns the run as it
stands; the caller follows it with ``view`` (GET /runs/{id}).

Held actions (publish, send, deploy ...) can be decided while the run is still going: ``resume`` on a running run
executes approved actions straight away and records every decision in the approvals ledger; the approval gate at the
end of the run holds only what is still undecided.
"""

from __future__ import annotations

import logging
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from ..config import Settings, data_dir, get_settings
from ..core import PendingAction, RunContext, current_agent_id, get_agent, new_run_id
from ..core.pricing import Pricing
from ..core.security import PolicyError, validate_run_id
from .graph import build_orchestrator_graph, release_run
from .persistence import SETTLED, MemoryRunStore, RunStore, SqliteSaver, age_s, shown_status
from .playbooks import current_flow_id
from .router import Plan, deterministic_route, validate_plan

log = logging.getLogger("caf.orchestrator")

OPEN = ("queued", "running")   # a run this process is executing (or about to)


class RunStateError(RuntimeError):
    """The run exists but is not in a state that allows the request (approve a finished run, continue a live one)."""


class RunApprovals:
    """What the approval gate and decisions taken mid-run share for one run: the ledger and a lock."""

    _locks: dict[str, threading.RLock] = {}
    _guard = threading.Lock()

    def __init__(self, store: Any, run_id: str):
        self.store = store
        self.run_id = run_id
        with self._guard:
            self.lock = self._locks.setdefault(run_id, threading.RLock())

    def decisions(self) -> dict[str, dict[str, Any]]:
        return self.store.decisions(self.run_id)

    def claim(self, key: str, decision: str, by: str = "") -> bool:
        """Take the decision on an action (atomic in the store: one taker, across processes)."""
        return self.store.claim(self.run_id, key, decision=decision, decided_by=by)

    def finish(self, key: str, status: str, result: dict[str, Any] | None = None) -> None:
        self.store.finish(self.run_id, key, status=status, result=result)

    @classmethod
    def forget(cls, run_id: str) -> None:
        with cls._guard:
            cls._locks.pop(run_id, None)


def _is_approve(decision: Any) -> bool:
    return str(decision or "").lower() in ("approve", "approved", "yes", "true")


class Orchestrator:
    """Drives every registered agent through one LangGraph parent graph.

    ``checkpointer``: pass your own LangGraph saver (for example Postgres for several instances); the run index and
    the approvals ledger are then kept in memory. Otherwise ``orchestrator.run_store`` decides: ``sqlite`` (default) or
    ``memory``.
    """

    def __init__(self, settings: Settings | None = None, checkpointer: Any = None, *, store_path: str | Path | None = None):
        self.settings = settings or get_settings()
        cfg = self.settings.orchestrator or {}
        mode = str(cfg.get("run_store") or "sqlite").strip().lower()
        self.durable = checkpointer is None and mode == "sqlite"
        if self.durable:
            self.store_path = Path(store_path) if store_path else data_dir(self.settings) / "orchestrator.db"
            self.checkpointer = SqliteSaver(self.store_path)
            self.store: Any = RunStore(self.store_path)
        else:
            self.store_path = None
            self.checkpointer = checkpointer or InMemorySaver()
            self.store = MemoryRunStore()
        self.graph = build_orchestrator_graph().compile(checkpointer=self.checkpointer, name="caf_orchestrator")
        # builds the context of a run this process does not hold (after a restart): the API sets the shop's, which
        # puts a customer's run back on the customer's model and policy
        self.context_factory: Callable[[str], RunContext] | None = None
        self._active: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._pool: ThreadPoolExecutor | None = None
        self.max_concurrent_runs = max(1, int(float(cfg.get("max_concurrent_runs") or 4)))
        # a run nobody has touched for this long, and that this process is not executing, is stalled
        self.stall_after_s = max(0.5, float(cfg.get("stall_after_s") or 60))
        self._heartbeat: threading.Thread | None = None
        if self.durable:
            self.prune()

    # ---------------------------------------------------------------------------------- runs
    def start(self, goal: str, *, inputs: dict[str, Any] | None = None, agent: str | None = None,
              playbook: str | None = None, plan: dict[str, Any] | None = None, auto_approve: bool | None = None,
              use_planner: bool = True, run_id: str | None = None, ctx: RunContext | None = None, feasibility: dict[str, Any] | None = None,
              wait: float | None = None, on_settled: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Start a run. ``wait=None`` runs it on this thread and returns the settled run; a number runs it on the
        worker pool and returns after at most that many seconds (status queued/running when it is not done yet).
        ``on_settled(view)`` is called whenever the run settles (finished, or waiting for approval)."""
        ctx = ctx or RunContext.create(run_id or new_run_id("orch"), self.settings)
        agent, playbook = current_agent_id(agent), current_flow_id(playbook)   # a renamed id runs, and is recorded, under today's
        if not (agent or playbook or plan) and not (use_planner and not ctx.llm.offline):
            # no model planner: only run what the deterministic router matched with some confidence
            decision = deterministic_route(goal)
            floor = float(self.settings.orchestrator.get("min_route_confidence", 0.05))
            if decision.confidence < floor:
                return self._clarify(goal, inputs, decision, floor)
        self._prevalidate(agent, playbook, plan)  # a bad request fails here, not later on a worker thread
        request = {"agent": agent, "playbook": playbook, "plan": plan, "use_planner": use_planner, "feasibility": feasibility,
                   "auto_approve": bool(auto_approve if auto_approve is not None else self.settings.auto_approve),
                   "max_parallel": int(self.settings.orchestrator.get("max_parallel", 4)),
                   # the run's entitlement is part of its durable state, so a run continued after a restart keeps it
                   "allowed_agents": ctx.options.get("allowed_agents")}
        state = {"goal": goal, "inputs": dict(inputs or {}), "request": request, "results": {}, "warnings": [], "events": [],
                 "started": time.time()}
        label = ctx.options.get("flow_id") or playbook or agent or ("custom plan" if plan else "planned from the goal")
        self.store.record(ctx.run_id, "queued", customer_id=ctx.options.get("customer_id"), surface=ctx.options.get("surface"),
                          goal=goal, label=label)
        ctx.tracer.event("orchestrator.start", goal=goal, request={k: v for k, v in request.items() if k not in ("plan", "allowed_agents")})
        return self._launch(ctx, state, wait, on_settled)

    def view(self, run_id: str) -> dict[str, Any]:
        """The run as it stands: status, plan, each step's result so far, held actions and the final summary.

        status: queued | running | awaiting_approval | completed | completed_with_errors | failed | stalled
        (stalled: the process running it stopped, for example a restart; ``continue_run`` picks it up)."""
        try:
            validate_run_id(run_id)
        except PolicyError as exc:
            raise KeyError(str(exc)) from exc
        with self._lock:
            entry = self._active.get(run_id)
        index = self.store.get(run_id)
        snap = self.graph.get_state(self._config(run_id))
        values = dict(snap.values or {})
        if not values:
            if entry is not None:
                return self._empty_view(run_id, entry["state"], entry.get("goal"))
            if index and index.get("status") == "failed":
                return self._empty_view(run_id, "failed", None, error=index.get("error"))
            raise KeyError(f"Unknown run '{run_id}'")
        interrupts = [i.value for i in (snap.interrupts or ())]
        settled_status = values.get("status") if values.get("status") in SETTLED else None
        elsewhere = False
        if interrupts:
            status = "awaiting_approval"
        elif settled_status:
            status = settled_status
        elif entry is not None:
            status = "running" if entry["state"] == "running" else "queued"
        elif index and index.get("error"):
            status = "failed"
        elif index and index.get("status") in OPEN and age_s(index.get("updated_at")) < self.stall_after_s:
            status = "running"   # another process is executing it (its heartbeat is fresh)
            elsewhere = True
        else:
            status = "stalled"
        decided = self.store.decisions(run_id)
        results = values.get("results") or {}
        live = (entry or {}).get("live") or {}
        live_steps, activity = dict(live.get("steps") or {}), dict(live.get("activity") or {})
        steps = []
        for step in values.get("plan", []):
            r = results.get(step["id"])
            if r and decided:
                r = self._overlay(step["id"], r, decided)
            item = {**step, "status": (r or {}).get("status", "pending"), "result": r}
            if r is None and step["id"] in live_steps:  # executing right now, in this process
                item["status"] = "running"
                item["started_at"] = live_steps[step["id"]].get("started_at")
                if activity.get(step["agent"]):
                    item["activity"] = activity[step["agent"]]
            steps.append(item)
        if interrupts:
            pending = [{**p, "early": False} for p in interrupts[0]["pending"] if p["key"] not in decided]
        elif status in ("running", "queued", "stalled"):
            pending = self._early_pending(steps, decided)
        else:
            pending = []
        view = {"run_id": run_id, "status": status, "goal": values.get("goal"), "inputs": values.get("inputs"),
                "route": values.get("route"), "steps": steps, "warnings": values.get("warnings", []),
                "pending_approvals": pending, "final": values.get("final"), "events": values.get("events", []),
                "settled": status in SETTLED or status == "awaiting_approval",
                "resumable": entry is None and not interrupts and not settled_status and not elsewhere}
        if index and index.get("error"):
            view["error"] = index["error"]
        return view

    def resume(self, run_id: str, decisions: dict[str, str], *, ctx: RunContext | None = None, wait: float | None = None,
               on_settled: Callable[[dict[str, Any]], None] | None = None, actor: str = "") -> dict[str, Any]:
        """Decide held actions. A run still going gets them straight away (approved actions execute now, see ``decide``).
        At the approval gate, decisions that cover every held action (or '*') resume the run; decisions on some of them
        are taken at once and the run keeps waiting for the rest. An action is never rejected because it was left out."""
        view = self.view(run_id)  # KeyError for unknown or malformed run ids (never creates a run folder)
        if view["status"] in ("queued", "running", "stalled"):
            return self.decide(run_id, decisions, ctx=ctx, actor=actor)
        if view["status"] != "awaiting_approval":
            raise RunStateError(f"Run is '{view['status']}', not awaiting approval")
        held = view["pending_approvals"]
        named = lambda p: p["key"] in decisions or (p.get("id") or p["key"].split("/", 1)[-1]) in decisions  # noqa: E731
        if "*" not in decisions and not all(named(p) for p in held):
            # some of the held actions decided: those are taken now, the others stay held (never rejected by omission)
            view = self.decide(run_id, decisions, ctx=ctx, actor=actor)
            if view["pending_approvals"]:
                return view
            decisions = {}  # all decided now: the gate finishes the run from the ledger
        ctx = self._ctx_for(run_id, ctx)
        self.store.record(run_id, "queued")
        return self._launch(ctx, Command(resume={"decisions": decisions, "by": actor}), wait, on_settled)

    def decide(self, run_id: str, decisions: dict[str, str], *, ctx: RunContext | None = None, actor: str = "") -> dict[str, Any]:
        """Decide actions held by steps that already finished, while the rest of the run goes on.

        Keys are '<step>/<action_id>', an action id, or '*' (every action held right now). Approved actions are
        executed at once through their connector; every decision lands in the approvals ledger, which the approval
        gate at the end of the run honours (nothing is executed twice). Actions not named stay held."""
        view = self.view(run_id)
        if not view["pending_approvals"]:
            return view
        with self._lock:
            entry = self._active.get(run_id)
        base = (entry or {}).get("ctx") or self._ctx_for(run_id, ctx)
        approvals = RunApprovals(self.store, run_id)
        by_key = {s["id"]: s for s in view["steps"]}
        with approvals.lock:
            recorded = approvals.decisions()
            for p in view["pending_approvals"]:
                key = p["key"]
                if key in recorded:
                    continue
                aid = p.get("id") or key.split("/", 1)[-1]
                decision = decisions.get(key) or decisions.get(aid) or decisions.get("*")
                if not decision:
                    continue
                action = next((a for a in ((by_key.get(p["step"]) or {}).get("result") or {}).get("pending_actions", [])
                               if a.get("id") == aid), None)
                if action is None:
                    continue
                approve = _is_approve(decision)
                if not approvals.claim(key, "approve" if approve else "reject", by=actor or "early"):
                    continue  # decided meanwhile (the gate, or another process)
                if approve:
                    try:
                        done = get_agent(p["agent_id"]).execute_action(PendingAction.model_validate(action), base.for_agent(p["agent_id"]))
                        approvals.finish(key, done.status, done.result)
                    except Exception as exc:  # execute_action reports connector errors itself; this is anything else
                        approvals.finish(key, "failed", {"error": f"{type(exc).__name__}: {exc}"})
                base.tracer.event("orchestrator.decision", key=key, decision="approve" if _is_approve(decision) else "reject",
                                  early=True, by=actor)
        return self.view(run_id)

    def continue_run(self, run_id: str, *, ctx: RunContext | None = None, wait: float | None = None,
                     on_settled: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Pick up a run that stopped mid-way (a restart, a crash) from its last checkpoint. Steps that finished are
        not run again."""
        view = self.view(run_id)
        if not view.get("resumable"):
            raise RunStateError(f"Run is '{view['status']}': only a stalled run can be continued")
        ctx = self._ctx_for(run_id, ctx)
        self.store.record(run_id, "queued", error="")
        ctx.tracer.event("orchestrator.continue", run_id=run_id)
        return self._launch(ctx, None, wait, on_settled)

    def runs(self) -> list[str]:
        """Runs this process is executing right now."""
        with self._lock:
            return list(self._active)

    def list_runs(self, *, limit: int = 50, customer_id: str | None = None, status: str | None = None, agent: str | None = None,
                  label: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
        """The newest runs first, with the same status a view would give (without loading any run's state)."""
        filtered = bool(status or agent or label or query)
        rows = self.store.list(limit=max(limit, 1000) if filtered else limit, customer_id=customer_id)
        with self._lock:
            active = {rid: e["state"] for rid, e in self._active.items()}
        out = []
        for r in rows:
            st = r.get("status") or ""
            if r["run_id"] in active:
                st = "running" if active[r["run_id"]] == "running" else "queued"
            elif st in OPEN and age_s(r.get("updated_at")) >= self.stall_after_s:
                st = "stalled"
            if not r.get("goal"):  # runs indexed before goals were: read it once from the run itself
                try:
                    r["goal"] = self.view(r["run_id"]).get("goal") or ""
                    self.store.set_meta(r["run_id"], goal=r["goal"])
                except KeyError:
                    pass
            if status and st != status:
                continue
            agents = [a for a in (r.get("agents") or "").split(",") if a]
            if agent and agent not in agents:
                continue
            if label and (r.get("label") or "") != label:
                continue
            if query and query.lower() not in " ".join([r.get("goal") or "", r.get("label") or "", r["run_id"], r.get("customer_id") or ""]).lower():
                continue
            out.append({"run_id": r["run_id"], "status": st, "goal": r.get("goal") or "", "label": r.get("label") or "",
                        "created_at": r.get("created_at"), "updated_at": r.get("updated_at"), "customer_id": r.get("customer_id") or "",
                        "surface": r.get("surface") or "", "error": r.get("error") or "", "agents": agents,
                        "steps": int(r.get("steps") or 0), "steps_ok": int(r.get("steps_ok") or 0), "llm_calls": int(r.get("llm_calls") or 0),
                        "input_tokens": int(r.get("input_tokens") or 0), "output_tokens": int(r.get("output_tokens") or 0),
                        "duration_ms": float(r.get("duration_ms") or 0), "cost_usd": round(float(r.get("cost_usd") or 0), 6),
                        "unpriced_calls": int(r.get("unpriced_calls") or 0)})
            if len(out) >= limit:
                break
        return out

    def pending_approvals(self, *, customer_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Every action waiting for a decision, across the runs still open (newest run first)."""
        out = []
        for r in self.list_runs(limit=limit, customer_id=customer_id):
            if r["status"] not in ("running", "queued", "awaiting_approval", "stalled"):
                continue
            try:
                view = self.view(r["run_id"])
            except KeyError:
                continue
            for p in view.get("pending_approvals", []):
                out.append({**p, "run_id": r["run_id"], "goal": view.get("goal") or "", "run_status": view["status"],
                            "customer_id": r.get("customer_id") or "", "label": r.get("label") or ""})
        return out

    def stats(self, *, customer_id: str | None = None, days: int = 14) -> dict[str, Any]:
        """Runs per day by outcome for the last `days` days, today's totals, and the busiest agents and flows."""
        from collections import Counter
        from datetime import date, timedelta

        rows = self.list_runs(limit=2000, customer_id=customer_id)
        today = date.today()
        by_day = {(today - timedelta(days=i)).isoformat(): {"date": (today - timedelta(days=i)).isoformat(), "completed": 0, "failed": 0,
                                                             "open": 0, "runs": 0, "llm_calls": 0, "tokens": 0, "cost_usd": 0.0} for i in range(days)}
        agents: Counter = Counter()
        labels: Counter = Counter()
        label_done: Counter = Counter()   # the runs of a flow that completed: the outcomes its spend bought
        label_cost: dict[str, float] = {}
        label_settled: dict[str, float] = {}   # what its completed and failed runs cost; a run still open has not said how it ends
        settled = 0.0
        totals = {"runs": 0, "completed": 0, "failed": 0, "open": 0, "llm_calls": 0, "input_tokens": 0, "output_tokens": 0, "duration_ms": 0.0,
                  "cost_usd": 0.0, "unpriced_calls": 0}
        for r in rows:
            day = (r.get("created_at") or "")[:10]
            bucket = by_day.get(day)
            st = r["status"]
            kind = "completed" if st in ("completed", "completed_with_errors") else "failed" if st in ("failed", "stalled") else "open"
            if bucket is not None:
                bucket["runs"] += 1
                bucket[kind] += 1
                bucket["llm_calls"] += r["llm_calls"]
                bucket["tokens"] += r["input_tokens"] + r["output_tokens"]
                bucket["cost_usd"] = round(bucket["cost_usd"] + r["cost_usd"], 6)
            totals["runs"] += 1
            totals[kind] += 1
            totals["llm_calls"] += r["llm_calls"]
            totals["input_tokens"] += r["input_tokens"]
            totals["output_tokens"] += r["output_tokens"]
            totals["duration_ms"] += r["duration_ms"]
            totals["cost_usd"] = round(totals["cost_usd"] + r["cost_usd"], 6)
            totals["unpriced_calls"] += r["unpriced_calls"]
            agents.update(r["agents"])
            settled += r["cost_usd"] if kind != "open" else 0.0
            if r.get("label"):
                labels[r["label"]] += 1
                label_cost[r["label"]] = label_cost.get(r["label"], 0.0) + r["cost_usd"]
                label_done[r["label"]] += kind == "completed"
                label_settled[r["label"]] = label_settled.get(r["label"], 0.0) + (r["cost_usd"] if kind != "open" else 0.0)
        # what a completed run cost, the failed ones included: what the runs that ended spent, divided by those that got there
        totals["cost_per_completed_usd"] = round(settled / totals["completed"], 6) if totals["completed"] else None
        history = self.store.agent_costs() if customer_id is None else {}   # per-agent averages are the operator's view
        return {"days": [by_day[k] for k in sorted(by_day)], "today": by_day[today.isoformat()], "totals": totals,
                "top_agents": [{"agent_id": a, "runs": n, "avg_cost_usd": round(history[a]["total_usd"] / history[a]["runs"], 6) if history.get(a) else None}
                               for a, n in agents.most_common(8)],
                "top_flows": [{"label": a, "runs": n, "avg_cost_usd": round(label_cost.get(a, 0.0) / n, 6), "completed": label_done[a],
                               "cost_per_completed_usd": round(label_settled.get(a, 0.0) / label_done[a], 6) if label_done[a] else None}
                              for a, n in labels.most_common(8)],
                "agent_costs": {a: {"runs": int(h["runs"]), "avg_cost_usd": round(h["total_usd"] / h["runs"], 6)} for a, h in history.items() if h.get("runs")},
                "currency": Pricing(self.settings.llm.pricing).currency}

    def estimate(self, steps: list[dict[str, Any]]) -> dict[str, Any]:
        """A plan's likely cost from the agents' earlier runs (see estimate_plan)."""
        return estimate_plan(steps, self.store.agent_costs())

    def prune(self, keep_days: float | None = None) -> int:
        """Delete settled runs older than orchestrator.keep_runs_days from the store (their files under runs/ stay)."""
        days = float(keep_days if keep_days is not None else (self.settings.orchestrator or {}).get("keep_runs_days") or 30)
        if days <= 0:
            return 0
        removed = 0
        try:
            for run_id in self.store.expired(days):
                self.checkpointer.delete_thread(run_id)
                self.store.forget(run_id)
                removed += 1
        except Exception as exc:  # pruning is housekeeping: it never stops the service
            log.warning("run store pruning failed: %s", exc)
        return removed

    def shutdown(self, wait: bool = True) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=wait)
            self._pool = None

    # ---------------------------------------------------------------------------------- execution
    def _launch(self, ctx: RunContext, payload: Any, wait: float | None,
                on_settled: Callable[[dict[str, Any]], None] | None) -> dict[str, Any]:
        run_id = ctx.run_id
        ctx.approvals = RunApprovals(self.store, run_id)
        goal = payload.get("goal") if isinstance(payload, dict) else None
        live: dict[str, dict[str, Any]] = {"steps": {}, "activity": {}}

        def watch(evt: dict[str, Any]) -> None:  # which steps are executing, and which model call each is on
            kind = evt.get("kind")
            if kind == "orchestrator.step.start":
                live["steps"][evt.get("step")] = {"started_at": evt.get("ts"), "agent": evt.get("agent")}
            elif kind == "orchestrator.step.end":
                live["steps"].pop(evt.get("step"), None)
            elif kind == "model.route" and evt.get("agent"):
                live["activity"][evt["agent"]] = {"call": evt.get("step"), "model": evt.get("model"), "work": evt.get("work"),
                                                  "at": evt.get("ts")}

        ctx.tracer.subscribe(watch)
        with self._lock:
            if run_id in self._active:
                raise RunStateError(f"Run '{run_id}' is already in progress")
            self._active[run_id] = {"ctx": ctx, "state": "queued", "goal": goal, "future": None, "live": live}
        self._start_heartbeat()
        if wait is None:
            self._execute(run_id, payload, on_settled)
            return self.view(run_id)
        try:
            future: Future = self._executor().submit(self._execute, run_id, payload, on_settled)
        except Exception:
            with self._lock:
                self._active.pop(run_id, None)
            raise
        with self._lock:
            if run_id in self._active:
                self._active[run_id]["future"] = future
        try:
            future.result(timeout=max(0.0, float(wait)))
        except FutureTimeout:
            pass
        return self.view(run_id)

    def _execute(self, run_id: str, payload: Any, on_settled: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            entry = self._active[run_id]
            entry["state"] = "running"
        ctx: RunContext = entry["ctx"]
        self.store.record(run_id, "running")
        error = None
        try:
            self.graph.invoke(payload, self._config(run_id), context=ctx)
        except Exception as exc:  # a bug or an outage in the graph itself (agents never raise into it)
            error = f"{type(exc).__name__}: {exc}"
            log.exception("run %s failed", run_id)
            ctx.tracer.event("orchestrator.error", error=error)
        finally:
            release_run(run_id)
            view = self._settle(run_id, error)
            if view is not None and view["status"] not in SETTLED:   # it stopped without ending: what it holds waits for a person
                ctx.tracer.event("orchestrator.waiting", status=view["status"], held=len(view.get("pending_approvals") or []))
        if on_settled is not None and view is not None:
            try:
                on_settled(view)
            except Exception:  # metering and notifications never break a run
                log.exception("on_settled callback failed for run %s", run_id)

    def _settle(self, run_id: str, error: str | None) -> dict[str, Any] | None:
        """Record where the run ended and drop it from memory (it stays in the store)."""
        with self._lock:
            self._active.pop(run_id, None)
        if error:  # recorded first, so the view reports the failure (and offers continue_run)
            self.store.record(run_id, "failed", error=error)
        try:
            view: dict[str, Any] | None = self.view(run_id)
        except KeyError:
            view = None
        if view is not None and not error:
            self.store.record(run_id, view["status"] if view["status"] != "stalled" else "failed")
        if view is not None:
            try:
                self.store.set_metrics(run_id, run_metrics(view))
            except Exception as exc:  # statistics never stop a run from settling
                log.debug("run metrics not recorded for %s: %s", run_id, exc)
        if view is None or view["status"] in SETTLED:
            RunApprovals.forget(run_id)
        evict = getattr(self.checkpointer, "evict", None)
        if callable(evict):
            evict(run_id)
        return view

    def _start_heartbeat(self) -> None:
        """Touch the index rows of the runs this process is executing, so other processes see them as running."""
        with self._lock:
            if self._heartbeat is not None and self._heartbeat.is_alive():
                return
            me = weakref.ref(self)
            every = max(0.2, min(10.0, self.stall_after_s / 4))

            def beat() -> None:
                while True:
                    time.sleep(every)
                    orch = me()
                    if orch is None:
                        return
                    with orch._lock:
                        ids = list(orch._active)
                    try:
                        orch.store.touch(ids)
                    except Exception as exc:  # housekeeping: never stops a run
                        log.debug("heartbeat failed: %s", exc)
                    del orch

            self._heartbeat = threading.Thread(target=beat, name="caf-run-heartbeat", daemon=True)
            self._heartbeat.start()

    def _executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self.max_concurrent_runs, thread_name_prefix="caf-run")
            return self._pool

    def _ctx_for(self, run_id: str, ctx: RunContext | None) -> RunContext:
        if ctx is not None:
            return ctx
        if self.context_factory is not None:
            return self.context_factory(run_id)
        return RunContext.create(run_id, self.settings)

    def _prevalidate(self, agent: str | None, playbook: str | None, plan: dict[str, Any] | None) -> None:
        from .playbooks import load_playbooks

        if plan:
            validate_plan(Plan.model_validate(plan))
        elif playbook:
            books = load_playbooks()
            if playbook not in books:
                raise KeyError(f"Unknown playbook '{playbook}'. Known: {sorted(books)}")
        elif agent:
            get_agent(agent)

    # ---------------------------------------------------------------------------------- views
    @staticmethod
    def _empty_view(run_id: str, status: str, goal: str | None, error: str | None = None) -> dict[str, Any]:
        view = {"run_id": run_id, "status": status, "goal": goal, "inputs": None, "route": None, "steps": [], "warnings": [],
                "pending_approvals": [], "final": None, "events": [], "settled": status in SETTLED, "resumable": False}
        if error:
            view["error"] = error
        return view

    @staticmethod
    def _overlay(step_id: str, result: dict[str, Any], decided: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Show decisions taken mid-run on the step's actions (the graph state catches up at the approval gate), and on
        every decided action who decided it and when, as the approvals ledger has it."""
        actions = result.get("pending_actions") or []
        if not any(f"{step_id}/{a.get('id')}" in decided for a in actions):
            return result
        out = dict(result)
        merged = []
        for a in actions:
            rec = decided.get(f"{step_id}/{a.get('id')}")
            if rec and a.get("status") == "pending":
                a = {**a, "status": shown_status(rec["status"]), "result": rec.get("result") or a.get("result")}
            if rec and rec.get("decided_by"):
                a = {**a, "decided_by": rec["decided_by"], "decided_at": rec.get("decided_at")}
            merged.append(a)
        out["pending_actions"] = merged
        if out.get("status") == "needs_approval" and not any(a.get("status") == "pending" for a in merged):
            out["status"] = "degraded" if (out.get("provenance") or {}).get("degraded_reasons") else "ok"
        return out

    @staticmethod
    def _early_pending(steps: list[dict[str, Any]], decided: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for s in steps:
            r = s.get("result") or {}
            for a in r.get("pending_actions", []) or []:
                key = f"{s['id']}/{a.get('id')}"
                if a.get("status") == "pending" and key not in decided:
                    out.append({"key": key, "id": a.get("id"), "step": s["id"], "agent_id": r.get("agent_id"), "kind": a.get("kind"),
                                "summary": a.get("summary", ""), "mandatory": bool(a.get("mandatory")), "early": True})
        return out

    @staticmethod
    def _clarify(goal: str, inputs: dict[str, Any] | None, decision: Any, floor: float) -> dict[str, Any]:
        """A goal too vague for the deterministic router: nothing runs; the caller gets the closest matches."""
        from .playbooks import load_playbooks

        books = load_playbooks()
        names = []
        for alt in decision.alternatives:
            if alt.get("playbook") in books:
                names.append(f"playbook '{alt['playbook']}' ({books[alt['playbook']].name})")
            elif alt.get("agent"):
                try:
                    names.append(f"agent '{alt['agent']}' ({get_agent(alt['agent']).spec.name})")
                except KeyError:
                    continue
        message = (f"The goal is too vague to route without a model planner (best match confidence {decision.confidence:.2f} "
                   f"< {floor:.2f}). Say what you want produced, or choose a playbook or agent explicitly.")
        return {"run_id": None, "status": "needs_clarification", "goal": goal, "inputs": dict(inputs or {}),
                "route": decision.model_dump(), "steps": [], "warnings": [message], "pending_approvals": [],
                "final": {"headline": "Goal needs clarification", "summary_markdown": message,
                          "next_steps": [f"Try {n}" for n in names[:4]], "steps": [], "method": "router"},
                "events": [], "suggestions": decision.alternatives, "settled": True, "resumable": False}

    # ---------------------------------------------------------------------------------- utils
    def _config(self, run_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": run_id}, "recursion_limit": 200}


def run_wait_s(settings: Any, requested: Any = None) -> float:
    """Seconds a service call waits for a run to settle before answering with the run so far."""
    try:
        default = float((settings.orchestrator or {}).get("run_wait_s") or 60)
    except (TypeError, ValueError):
        default = 60.0
    if requested is None or requested == "":
        return max(0.0, default)
    try:
        return min(max(0.0, float(requested)), 3600.0)
    except (TypeError, ValueError):
        return max(0.0, default)


def run_metrics(view: dict[str, Any]) -> dict[str, Any]:
    """What a run's steps add up to (recorded in the run index when the run settles)."""
    agents, calls, tin, tout, ok, dur = [], 0, 0, 0, 0, 0.0
    cost, unpriced, per_agent = 0.0, 0, {}
    for s in view.get("steps", []):
        if s.get("agent") and s["agent"] not in agents:
            agents.append(s["agent"])
        r = s.get("result") or {}
        m = r.get("metrics") or {}
        calls += int(m.get("llm_calls") or 0)
        tin += int(m.get("input_tokens") or 0)
        tout += int(m.get("output_tokens") or 0)
        cost += float(m.get("cost_usd") or 0)
        unpriced += int(m.get("unpriced_calls") or 0)
        if r and s.get("agent"):   # what each agent cost in this run, for estimates of the next one
            per_agent[s["agent"]] = round(per_agent.get(s["agent"], 0.0) + float(m.get("cost_usd") or 0), 6)
        if r.get("status") in ("ok", "degraded", "needs_approval"):
            ok += 1
    final = view.get("final") or {}
    if final.get("duration_s"):
        dur = float(final["duration_s"]) * 1000
    else:  # not finished (held for approval, say): the span of the steps that did run
        starts, ends = [], []
        for s in view.get("steps", []):
            t = (s.get("result") or {}).get("timing") or {}
            for key, into in (("started_at", starts), ("finished_at", ends)):
                try:
                    into.append(datetime.fromisoformat(str(t[key]).replace("Z", "+00:00")).timestamp())
                except (KeyError, ValueError, TypeError):
                    pass
        if starts and ends:
            dur = max(0.0, (max(ends) - min(starts)) * 1000)
    final = view.get("final") or {}
    synth = final.get("metrics") or {}   # the orchestrator's own planning and summary calls, when the view carries them
    cost += float(synth.get("cost_usd") or 0)
    return {"agents": agents, "steps": len(view.get("steps", [])), "steps_ok": ok, "llm_calls": calls, "input_tokens": tin,
            "output_tokens": tout, "duration_ms": dur, "cost_usd": round(cost, 6), "unpriced_calls": unpriced, "agent_costs": per_agent}


def estimate_plan(steps: list[dict[str, Any]], history: dict[str, dict[str, float]]) -> dict[str, Any]:
    """What a plan is likely to cost, from what its agents cost in earlier runs (the mean per agent). Steps whose agent
    has not run yet carry no figure, and the estimate says how many steps it covers."""
    per_step, total, known = [], 0.0, 0
    for st in steps:
        h = history.get(st.get("agent") or "")
        if h and h.get("runs"):
            avg = round(h["total_usd"] / h["runs"], 6)
            per_step.append({"id": st.get("id"), "agent": st.get("agent"), "cost_usd": avg, "runs": int(h["runs"])})
            total += avg
            known += 1
        else:
            per_step.append({"id": st.get("id"), "agent": st.get("agent"), "cost_usd": None, "runs": 0})
    return {"cost_usd": round(total, 6) if known else None, "known_steps": known, "steps": len(steps), "per_step": per_step}


def follow_hint(view: dict[str, Any], surface: str = "api") -> dict[str, Any]:
    """Tell the caller how to follow a run that has not settled yet (added to the view in place)."""
    rid = view.get("run_id")
    if not rid or view.get("settled"):
        return view
    if view.get("status") == "stalled":
        view["next"] = (f"The run stopped mid-way (the service restarted). Continue it with POST /runs/{rid}/continue; "
                        "finished steps are not run again.")
    elif surface == "mcp":
        view["next"] = (f"The run is still going. Call get_run with run_id '{rid}' every few seconds to follow it; held actions "
                        "can be approved with approve_actions as soon as they appear in pending_approvals.")
    else:
        view["poll"] = f"/runs/{rid}"
    return view


__all__ = ["Orchestrator", "RunApprovals", "RunStateError", "follow_hint", "run_metrics", "run_wait_s"]
