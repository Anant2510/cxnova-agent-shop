"""caf - command line for the Coforge Agentic Framework.

  caf agents                         list the 28 agents
  caf describe <agent_id>            spec, input/output schema, graph
  caf run <agent_id> [--input JSON|@file] [--set key=value ...] [--selftest]
  caf orchestrate "<goal>" [--playbook ID] [--agent ID] [--input JSON|@file] [--auto-approve]
  caf playbooks                      list playbooks
  caf health [--live] [--json]       liveness probe of every agent
  caf serve [--host 127.0.0.1] [--port 8080]
  caf mcp                            MCP server over stdio
  caf export-catalog <out.json>      catalog for the browser console
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any


def _load_json(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    if value.startswith("@"):
        return json.loads(Path(value[1:]).read_text(encoding="utf-8"))
    return json.loads(value)


def _apply_sets(data: dict[str, Any], sets: list[str]) -> dict[str, Any]:
    for item in sets or []:
        key, _, raw = item.partition("=")
        if raw.startswith("@") and Path(raw[1:]).is_file():   # --set profile=@passengers.csv: the file's text, as an upload would send it
            data[key] = Path(raw[1:]).read_text(encoding="utf-8")
            continue
        try:
            data[key] = json.loads(raw)
        except json.JSONDecodeError:
            data[key] = raw
    return data


def _print(obj: Any, as_json: bool = True) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str) if as_json else obj)


def cmd_agents(args: argparse.Namespace) -> int:
    from .config import get_settings
    from .core import catalog, current_agent_id
    from .packs.model import current_pack_id

    if getattr(args, "pack", None) or getattr(args, "agent", None):   # a pack or an agent that was renamed is still found by the id it had
        args.pack, args.agent = current_pack_id(args.pack), [current_agent_id(a) for a in args.agent or []]

    if getattr(args, "what", None) == "certify":   # caf agents certify: every agent through the battery (caf.certify)
        from .certify import certify, render

        def tick(row: dict) -> None:
            if not args.json:
                print(f"  {'pass' if row['passed'] else 'FAIL'}  {row['id']:<38} {len(row['trials']):>2} trials  {row['ms'] / 1000:>6.1f}s"
                      + ("" if row["passed"] else "   " + ", ".join(row["failed"])), file=sys.stderr, flush=True)

        if not args.json:
            print("--live: each agent's self-test runs on the server's own model, and those calls are billed there." if args.live else
                  "No live model is called (--live runs each agent's self-test on the server's own model).", file=sys.stderr, flush=True)
        report = certify(pack=args.pack, agents=args.agent or None, fast=args.fast, live=args.live, progress=tick)
        if args.report:
            Path(args.report).write_text(render(report, markdown=True), encoding="utf-8")
        _print(report) if args.json else print(render(report))
        return 0 if report["ok"] else 1
    if getattr(args, "what", None) == "evaluate":   # caf agents evaluate: the work itself, on reference cases (caf.evaluate)
        from . import evaluate as evaluation
        from .evaluate import BASIS_SAYS, EvaluationError, evaluate, reference_sets, render

        if args.list:   # what each agent would be measured on; runs nothing
            rows = [r for r in reference_sets() if (not args.agent or r["id"] in args.agent) and (not args.pack or r["pack"] == args.pack)]
            if args.json:
                _print(rows)
                return 0
            for r in rows:
                print(f"  {r['id']:<36} {r['kind']:<13} " + (f"! {r['problem']}" if r["problem"] else
                      f"{r['cases']} case{'s' if r['cases'] != 1 else ''}, {r['expectations']} expectations, {r['criteria']} criteria   {r['source']}"))
            own = sum(1 for r in rows if r["own_sample"])
            print(f"\n{len(rows) - own} of {len(rows)} agents have a reference set under config/evals; the other {own} are measured on their own sample.")
            return 2 if any(r["problem"] for r in rows) else 0

        def tick(row: dict) -> None:
            if not args.json:
                said = (str(row["score"]) if row["score"] is not None else "not finished" if not row["complete"] else "BROKEN" if not row["holds"]
                        else "shape holds" if row["basis"] == "offline" else "ran, no cases")
                print(f"  {said:>13}  {row['id']:<38} {BASIS_SAYS[row['basis']].split(',')[0].split(':')[0]}", file=sys.stderr, flush=True)

        try:
            model = evaluation.live_model(args.max_usd, args.max_calls) if args.live else None   # refused here when the cap could not be kept
            if not args.json:
                print((f"--live: the cases run on the server's own model ({model.provider}) and those calls are billed there. {model.says()}")
                      if model is not None else
                      "No live model is called (--live --max-usd N measures the work on the server's own model).", file=sys.stderr, flush=True)
            report = evaluate(agents=args.agent or None, pack=args.pack, live=args.live, max_usd=args.max_usd, max_calls=args.max_calls, llm=model,
                              judged=not args.no_judge, judge_tier=args.judge_tier, cases=args.case or None, save=not args.no_save, progress=tick)
        except EvaluationError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.live:   # who spent what on the server's model is an administrative fact: it goes in the audit log
            try:
                from .shop import get_shop

                get_shop(get_settings()).identity.record("agents.evaluated", detail={
                    "agents": len(report["agents"]), "cases": report["totals"]["cases"], "cost_usd": report["spend"]["usd"], "model_calls": report["spend"]["calls"],
                    "provider": report["model"]["provider"], **({"stopped": report["stopped"]} if report["stopped"] else {})})
            except Exception:  # noqa: BLE001 - the evaluation is done; the log is best effort here
                pass
        if args.report:
            Path(args.report).write_text(render(report, markdown=True), encoding="utf-8")
        _print(report) if args.json else print(render(report))
        low = [r["id"] for r in report["agents"] if args.min_score is not None and r["score"] is not None and r["score"] < args.min_score]
        if low and not args.json:
            print(f"below {args.min_score}: {', '.join(low)}", file=sys.stderr)
        rest = [r["id"] for r in report["agents"] if not r["complete"]] + report["not_reached"]
        if args.live and rest and not args.json:   # the finished agents' scores are kept: say how to go on from there
            print("To measure the rest, with a cap that has room for them: caf agents evaluate --live --max-usd N "
                  + (" ".join(f"--agent {a}" for a in rest) if len(rest) <= 12 else f"--agent ... ({len(rest)} agents, listed above as not reached)"),
                  file=sys.stderr)
        return 0 if report["ok"] and not low else 1
    if getattr(args, "what", None) == "audit":   # caf agents audit: every pack agent against the quality standard
        from .quality import audit, render

        report = audit(args.pack)
        _print(report) if args.json else print(render(report, verbose=args.verbose))
        return 0 if report["ok"] else 1
    rows = catalog()
    if args.json:
        _print(rows)
        return 0
    current = None
    for r in rows:
        if r["category_label"] != current:
            current = r["category_label"]
            print(f"\n{current}")
        print(f"  {r['id']:<34} {r['kind']:<13} {r['summary'][:90]}")
    print(f"\n{len(rows)} agents")
    return 0


def cmd_describe(args: argparse.Namespace) -> int:
    from .core import get_agent

    _print(get_agent(args.agent_id).describe())
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from .core import RunContext, get_agent

    agent = get_agent(args.agent_id)
    inputs = agent.selftest_input() if args.selftest else _apply_sets(_load_json(args.input), args.set)
    result = agent.run(inputs, RunContext.create(), options={"auto_approve": args.auto_approve})
    if args.json:
        _print(result.model_dump(mode="json"))
    else:
        print(f"[{result.status}] {result.summary}")
        if result.error:
            print(f"error: {result.error}")
        for c in result.checks:
            if c.status in ("fail", "warn"):
                print(f"  {c.status.upper():<4} {c.rule}: {c.message}")
        for a in result.artifacts:
            print(f"  artifact: runs/{a.path}")
        for p in result.pending_actions:
            print(f"  action [{p.status}] {p.kind}: {p.summary}")
    return 0 if result.status != "error" else 1


def cmd_orchestrate(args: argparse.Namespace) -> int:
    from .orchestrator import Orchestrator

    orch = Orchestrator()
    view = orch.start(args.goal, inputs=_load_json(args.input), playbook=args.playbook, agent=args.agent,
                      auto_approve=args.auto_approve)
    if view["status"] == "awaiting_approval" and not args.json and sys.stdin.isatty():
        for p in view["pending_approvals"]:
            print(f"Approval needed - {p['agent_id']}: {p['summary']}")
        ans = input("Approve all? [y/N] ").strip().lower()
        view = orch.resume(view["run_id"], {"*": "approve" if ans in ("y", "yes") else "reject"})
    if args.json:
        _print(view)
        return 0
    if view["status"] == "needs_clarification":
        print(view["warnings"][0])
        for step in (view.get("final") or {}).get("next_steps", []):
            print(f"  - {step}")
        return 2
    route = view.get("route") or {}
    print(f"run {view['run_id']} | {route.get('mode')} via {route.get('method')}: {route.get('reason')}")
    for s in view["steps"]:
        r = s.get("result") or {}
        print(f"  {s['id']:<12} {s['agent']:<32} {s['status']:<15} {r.get('summary', '')[:80]}")
    final = view.get("final") or {}
    took = f" ({final['duration_s']:.0f} s)" if final.get("duration_s") is not None else ""
    print(f"\n{final.get('headline', view['status'])}{took}")
    if final.get("method") == "model" and final.get("summary_markdown"):
        print(f"\n{final['summary_markdown'].strip()}")
    if final.get("next_steps"):
        print("\nNext steps:")
        for step in final["next_steps"]:
            print(f"  - {step}")
    if final.get("report"):
        print(f"\nSummary: runs/{final['report']}")
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    """Which model does each model step use, and why (config/model_routing.yaml + the provider's tiers)."""
    from .config import get_settings
    from .core import all_agents
    from .core.model_router import get_router

    settings = get_settings()
    provider = args.provider or settings.llm.resolved_provider()
    router = get_router(settings)
    rows = router.table(all_agents())
    for r in rows:
        r["model"] = "offline" if provider == "offline" else settings.llm.model_for(r["tier"], provider)
    if args.json:
        _print({"provider": provider, "profile": router.profile, "steps": rows})
        return 0
    if args.markdown:
        lines = [f"# Model routing", "",
                 f"Provider **{provider}**, profile **{router.profile}**. Generated by `caf models --markdown`; edit "
                 "`config/model_routing.yaml` to change a decision (set `tier:` on a step to pin it).", "",
                 "Tiers per provider come from `config/settings.yaml`. At run time the router can still step a call up a tier "
                 "for a very large input, a large strict output schema, image input, or a retry after an invalid answer; "
                 "each agent result lists the model used per step under `provenance.model_routes`.", "",
                 "| Agent | Step | Kind of work | Tier | Effort | Model | Why |", "|---|---|---|---|---|---|---|"]
        lines += [f"| {r['agent']} | {r['step']} | {r['work']} | {r['tier']} | {r.get('effort', '-')} | {r['model']} | {r['why']} |" for r in rows]
        lines += ["", "## Kinds of work", "", "| Work | Default tier | Effort | What it covers |", "|---|---|---|---|"]
        lines += [f"| {k} | {v.get('tier')} | {v.get('effort', '-')} | {v.get('description', '')} |" for k, v in router.work_types.items()]
        Path(args.markdown).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"wrote {args.markdown}")
        return 0
    print(f"provider {provider} | profile {router.profile}\n")
    print(f"  {'agent':<30} {'step':<17} {'work':<14} {'tier':<9} {'effort':<7} model")
    for r in rows:
        print(f"  {r['agent']:<30} {r['step']:<17} {r['work']:<14} {r['tier']:<9} {r.get('effort', '-'):<7} {r['model']}")
    return 0


def cmd_playbooks(args: argparse.Namespace) -> int:
    from .orchestrator import load_playbooks

    for p in load_playbooks().values():
        print(f"{p.id:<22} {p.name}: {' -> '.join(s.agent for s in p.steps)}")
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    from .config import get_settings
    from .health import liveness

    only = [a.strip() for a in args.only.split(",") if a.strip()] if getattr(args, "only", None) else None
    if args.live:
        provider = get_settings().llm.resolved_provider()
        if provider == "offline":
            print("No model provider is configured, so a live probe would only repeat the offline one.\n"
                  "Put your key in .env (ANTHROPIC_API_KEY=sk-ant-..., or another provider from .env.example) "
                  "and run `caf health --live` again.", file=sys.stderr)
            return 2
        tier = "fast" if args.fast else None
        from .core.llm import LLM

        try:
            ping = LLM(get_settings().llm).ping()
        except Exception as exc:  # one clear message instead of a page of DOWN lines
            msg = str(exc)
            hint = ""
            if "401" in msg or "authentication" in msg.lower() or "invalid x-api-key" in msg.lower():
                hint = "\nThe key was not accepted."
                key = os.environ.get("ANTHROPIC_API_KEY", "")
                if provider == "anthropic" and key and not key.startswith("sk-ant-"):
                    hint += (" ANTHROPIC_API_KEY does not start with 'sk-ant-', so it is not an Anthropic API key "
                             "(create one at console.anthropic.com > API keys). For a Claude deployment on Microsoft "
                             "Foundry, set ANTHROPIC_FOUNDRY_API_KEY and ANTHROPIC_FOUNDRY_BASE_URL instead.")
                if provider == "anthropic_foundry":
                    hint += " Check ANTHROPIC_FOUNDRY_API_KEY (Foundry portal > your deployment > Keys and Endpoint)."
            elif "404" in msg or "not_found" in msg.lower() or "deploymentnotfound" in msg.lower():
                hint = ("\nThe endpoint answered but has no such model. Check the deployment names: FOUNDRY_DEPLOYMENT_FAST, "
                        "_BALANCED, _PRO, _COMPLEX in .env (or the tiers in config/settings.yaml).")
            print(f"The {provider} model did not answer a one-line test call: {msg[:300]}{hint}", file=sys.stderr)
            return 2
        print(f"Key accepted: {ping['model']} answered in {ping['ms']} ms.", file=sys.stderr)
        print(f"Live probe on {provider}" + (" (every model step on the fast tier)" if tier else " (each agent on its own tier)")
              + ": real model calls, so this uses API credit and takes a few minutes.", file=sys.stderr)
        report = liveness(offline=False, tier=tier, packs=args.packs, only=only)
    else:
        report = liveness(offline=True, packs=args.packs, only=only)
    if args.json:
        _print(report)
    else:
        for r in report["agents"]:
            mark = "LIVE" if r["live"] else "DOWN"
            status = r["status"] + (f" [{r['runner']}]" if r.get("runner") else "")   # pack agents: who served the probe
            # on a live probe a degraded agent did not get its model answer: say why, not what the fallback produced
            why = (r.get("degraded_reasons") or [""])[0] if report["mode"] != "offline" and r["status"] == "degraded" else ""
            print(f"  {mark}  {r['agent_id']:<34} {status:<16} {r['duration_ms']:>8.0f} ms  {(r.get('error') or why or r.get('summary') or '')[:90]}")
        print(f"\n{report['live']}/{report['total']} agents live ({report['mode']} probe, {report['duration_ms'] / 1000:.1f}s)")
    return 0 if report["all_live"] else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .config import get_settings

    token = os.environ.get("CAF_API_TOKEN") or str(get_settings().security.get("api_token") or "")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not token:
        print(f"warning: serving on {args.host} without CAF_API_TOKEN - only loopback clients will be answered. "
              "Set CAF_API_TOKEN to serve other machines.", file=sys.stderr)
    settings = get_settings()
    from .branding import PRODUCT
    from .core import telemetry
    from .health import protocols_line

    from .shop import get_shop

    root_path = (os.environ.get("CAF_ROOT_PATH") or "").rstrip("/")  # e.g. /agentshop behind a reverse proxy prefix
    host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    base = f"http://{host}:{args.port}{root_path}"
    people = get_shop(settings).identity.status()
    print(f"\n  {PRODUCT.name}\n"
          f"  Storefront:      {base}/shop\n"
          f"  Agent console:   {base}/console\n"
          f"  Admin:           {base}/shop/admin\n"
          f"  API docs:        {base}/docs\n"
          f"  Model provider:  {settings.llm.resolved_provider()}\n"
          f"  Protocols:       {protocols_line()}\n"
          f"  Sign-in:         {'single sign-on with ' + people['provider'] + ', ' if people['sso'] else ''}customer keys and the operator token"
          f"{'' if people['sso'] else ' (single sign-on is not set up: CAF_OIDC_ISSUER, CAF_OIDC_CLIENT_ID)'}\n"
          f"  Agent card:      {'signed (' + people['card_signing'] + ')' if people['card_signing'] else 'not signed (set CAF_SECRET_KEY)'}\n"
          f"  Traces:          {telemetry.line()}\n",
          file=sys.stderr, flush=True)
    uvicorn.run("caf.api.server:app", host=args.host, port=args.port, reload=False, root_path=root_path, proxy_headers=True,
                forwarded_allow_ips=os.environ.get("CAF_FORWARDED_ALLOW_IPS", "127.0.0.1"))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .api.mcp_server import main

    main()
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from .core import catalog

    Path(args.out).write_text(json.dumps(catalog(full=True), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


def _cmd_shop_flows(shop: Any, args: argparse.Namespace) -> int:
    """caf shop flows [list|show|save|publish|unpublish|clone|delete|test]: the orchestration flows the shop rents out."""
    import yaml

    from .orchestrator import Orchestrator

    act = args.flow_cmd or "list"
    if act == "list":
        for f in shop.flows():
            stages = " -> ".join("+".join(st) for st in f.stages())
            print(f"  {f.id:<28} {f.status:<10} {f.source:<8} v{f.version:<3} {f.name:<34} {stages}")
        return 0
    if act == "show":
        flow = shop.flow(args.flow_id)
        if flow is None:
            print(f"error: unknown flow '{args.flow_id}'", file=sys.stderr)
            return 2
        print(yaml.safe_dump(flow.model_dump(exclude_none=True), sort_keys=False, allow_unicode=True))
        return 0
    if act == "save":
        data = yaml.safe_load(Path(args.file).read_text(encoding="utf-8")) or {}
        if args.flow_id:
            data["id"] = args.flow_id
        flow = shop.save_flow(data, publish=True if args.publish else None)
        print(f"saved {flow.id} v{flow.version} ({flow.status}); stages: {' -> '.join('+'.join(st) for st in flow.stages())}")
        return 0
    if act in ("publish", "unpublish"):
        flow = shop.publish_flow(args.flow_id, act == "publish")
        print(f"{flow.id} is now {flow.status}" + (f" (MCP tool run_flow_{flow.id})" if flow.published else ""))
        return 0
    if act == "clone":
        flow = shop.clone_flow(args.flow_id, args.new_id, args.name)
        print(f"cloned {args.flow_id} -> {flow.id} (draft); edit with: caf shop flows show {flow.id} > f.yaml, then caf shop flows save f.yaml")
        return 0
    if act == "delete":
        shop.delete_flow(args.flow_id)
        print(f"deleted {args.flow_id}")
        return 0
    if act == "test":
        cust = shop.store.get_customer(args.customer) if args.customer else None
        view = shop.test_flow(args.flow_id, orchestrator=Orchestrator(shop.settings), customer=cust)
        for st in view["steps"]:
            r = st.get("result") or {}
            mark = "ok  " if st["status"] in ("ok", "degraded") else "FAIL"
            print(f"  {mark} {st['id']:<20} {st['agent']:<32} {st['status']:<14} {(r.get('error') or r.get('summary') or '')[:70]}")
        print(f"\n{view['passed']}/{view['total']} steps passed for flow {args.flow_id} (run {view['run_id']})")
        return 0 if view["passed"] == view["total"] else 1
    return 2


def cmd_shop(args: argparse.Namespace) -> int:
    """caf shop ...: customers, keys, subscriptions, policies, checks and usage of the Agent Shop."""
    import yaml

    from .config import get_settings
    from .shop import ShopError, get_shop

    shop = get_shop(get_settings())
    store = shop.store
    what = args.shop_cmd
    try:
        if what == "customers":
            rows = store.list_customers()
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
                return 0
            if not rows:
                print("no customers yet: caf shop add <id> \"<name>\"")
            for c in rows:
                n, nf = len(shop.entitled_agents(c)), len(shop.entitled_flows(c))
                print(f"  {c['id']:<24} {c['name']:<28} mode {c['run_mode_number']}  {c['status']:<9} {n:>2} agents {nf:>2} flows  "
                      f"keys {len([k for k in store.list_keys(c['id']) if not k['revoked_at']])}")
                if shop.model_warning(c):
                    print(f"  {'':<24} ! {shop.model_warning(c)}")
            return 0
        if what == "add":
            shop.check_run_mode(args.mode, None)   # mode 2 follows from a policy naming the customer's model (caf shop policy --file)
            c = store.add_customer(args.customer_id, args.name, run_mode=args.mode, contact=args.contact or "")
            print(f"created {c['id']} ({c['name']}), run mode {c['run_mode']}")
            return 0
        if what == "workspace":   # the customer's own estate, given to every pack agent they call (caf.packs.workspace)
            from .packs import workspace

            if args.template:
                print(yaml.safe_dump(workspace.TEMPLATE, sort_keys=False, allow_unicode=True, width=110), end="")
                return 0
            if args.customer_id != workspace.OPERATOR and not store.get_customer(args.customer_id):
                raise ShopError(f"no customer {args.customer_id!r} (the operator's own workspace is `{workspace.OPERATOR}`)")
            account = "" if args.customer_id == workspace.OPERATOR else args.customer_id
            if args.clear:
                cleared = workspace.clear(args.customer_id)
                if cleared:
                    shop.identity.record("workspace.cleared", target=args.customer_id, customer_id=account)
                print("cleared" if cleared else "nothing was saved")
                return 0
            if args.set:
                facts = workspace.save(args.customer_id, Path(args.set).read_text(encoding="utf-8"))
                shop.identity.record("workspace.saved", target=args.customer_id, customer_id=account, detail={"parts": sorted(facts)})
                print(f"saved the workspace of {args.customer_id}: {', '.join(sorted(facts))}")
                return 0
            facts = workspace.load(args.customer_id)
            print(yaml.safe_dump(facts, sort_keys=False, allow_unicode=True, width=110), end="") if facts else print(
                f"{args.customer_id} has no workspace yet: caf shop workspace {args.customer_id} --template > estate.yaml, fill it in, then --set estate.yaml")
            return 0
        if what == "key":
            full, rec = store.issue_key(args.customer_id, args.label or "")
            print(f"key for {args.customer_id} (shown once, store it safely):\n\n  {full}\n\nprefix {rec['prefix']}, id {rec['id']}")
            return 0
        if what == "revoke":
            store.revoke_key(args.customer_id, args.key_id)
            print("revoked")
            return 0
        if what == "subscribe":
            items = [{"kind": "agent", "item_id": a, "ends_at": args.until} for a in (args.agents.split(",") if args.agents else []) if a.strip()]
            flows = (args.flows or "") + ("," + args.playbooks if args.playbooks else "")
            items += [{"kind": "flow", "item_id": f, "ends_at": args.until} for f in flows.split(",") if f.strip()]
            if args.all:
                items.append({"kind": "all", "item_id": "*", "ends_at": args.until})
            if not items:
                print("nothing to subscribe: use --agents a,b --flows f --all", file=sys.stderr)
                return 2
            store.set_subscriptions(args.customer_id, items, replace=not args.add)
            c = store.get_customer(args.customer_id)
            ef = shop.entitled_flows(c)
            print(f"{args.customer_id}: {len(shop.entitled_agents(c))} agents, {len(ef)} flow{'s' if len(ef) != 1 else ''} ({', '.join(ef) or '-'})")
            return 0
        if what == "demo":
            from .shop.demo import render_text, seed_demo

            base = args.base_url or os.environ.get("CAF_PUBLIC_URL") or "http://localhost:8080"
            result = seed_demo(shop, base_url=base, rotate_keys=args.rotate_keys)
            print(json.dumps(result, indent=2, default=str) if args.json else render_text(result))
            return 0
        if what == "flows":
            return _cmd_shop_flows(shop, args)
        if what == "policy":
            if args.file:
                data = yaml.safe_load(Path(args.file).read_text(encoding="utf-8")) or {}
                c = shop.set_policy(args.customer_id, data)
                print(f"policy saved for {c['id']} (run mode {c['run_mode']})")
            print(yaml.safe_dump(shop.policy_of(store.get_customer(args.customer_id)).redacted(), sort_keys=False))
            return 0
        if what == "systems":   # the customer's own systems (their policy's connections) and what agents may do with each kind
            c = store.get_customer(args.customer_id)
            if args.set:
                data = yaml.safe_load(Path(args.set).read_text(encoding="utf-8")) or {}
                if not isinstance(data, dict) or not data or not all(isinstance(v, dict) for v in data.values()):
                    raise ShopError("the file names each kind and its connection, e.g.  cms: {provider: contentful, space_id: ..., management_token: ...}")
                policy = json.loads(json.dumps(c.get("policy") or {}))   # as stored; the kinds in the file replace theirs, the rest stay
                policy.setdefault("connections", {}).update(data)
                shop.set_policy(args.customer_id, policy)
                print(f"connected for {args.customer_id}: {', '.join(sorted(data))}")
            if args.disconnect:
                shop.set_system(args.customer_id, args.disconnect, disconnect=True)
                print(f"disconnected {args.disconnect} for {args.customer_id}; its stored credentials are deleted")
            if args.access:
                kind, sep, level = args.access.partition("=")
                if not sep:
                    raise ShopError("--access takes KIND=LEVEL, e.g. --access cms=read (none | read | read_write)")
                shop.set_system(args.customer_id, kind.strip(), access=level.strip())
            rows = shop.systems_view(store.get_customer(args.customer_id))
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
                return 0
            serves = {"customer": "their own", "layer": "this layer's", "demo": "demo data", "local": "not connected", "closed": "closed by policy"}
            may = {"read_write": "read and write", "read": "read only", "none": "nothing"}
            print(f"  {'kind':<13} {'in a run of theirs':<34} {'agents may':<15} can connect")   # the kind's id: what --set, --access and the policy name
            for r in rows:
                state = f"{serves.get(r['serves'], r['serves'])}: {r['provider']}" if r["serves"] != "closed" else serves["closed"]
                note = f"  needs {', '.join(r['needs'])}" if r["connected"] and r["needs"] else f"  ! {r['error']}" if r.get("error") else ""
                print(f"  {r['kind']:<13} {state:<34} {may.get(r['access'], r['access']):<15} {', '.join(p['provider'] for p in r['can_connect']) or '-'}{note}")
            return 0
        if what == "users":   # the people who sign in: a customer account's, or (no customer) the operator's own staff
            people = shop.identity
            account = args.customer_id or None
            if account:
                store.get_customer(account)

            def named(email: str) -> dict[str, Any]:
                user = people.user_by_email(email)
                if user is None or (user["customer_id"] or None) != account:
                    raise ShopError(f"{email} is not one of " + (f"the people of {account}" if account else "the operator's staff"))
                return user

            if args.add:
                if not args.role:
                    raise ShopError("--add needs --as ROLE: " + ("owner | approver | member | viewer" if account else "admin | viewer"))
                user = people.add_user(args.add, role=args.role, customer_id=account, name=args.name or "")
                print(f"added {user['email']} as {user['role']} of {account or 'the operator staff'}; they sign in through the identity provider")
            if args.change:
                if not args.role:
                    raise ShopError("--change needs --as ROLE")
                user = people.update_user(named(args.change)["id"], role=args.role)
                print(f"{user['email']} is now {user['role']}; their sessions were ended")
            for email, status in ((args.suspend, "suspended"), (args.restore, "active")):
                if email:
                    user = people.update_user(named(email)["id"], status=status)
                    print(f"{user['email']} is {user['status']}")
            if args.remove:
                people.remove_user(named(args.remove)["id"])
                print(f"removed {args.remove}")
            rows = [people.shown(u) for u in people.users(account)]
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
                return 0
            from .shop.oidc import provider_for

            provider = provider_for(shop.settings)
            if not rows:
                print(f"nobody yet: caf shop users {account + ' ' if account else ''}--add person@example.com --as {'owner' if account else 'admin'}")
            for u in rows:
                print(f"  {u['email']:<38} {u['role']:<9} {u['status']:<10} {u['name'] or '-':<24} last sign-in {u['last_login_at'] or 'never'}")
            if not provider.enabled:
                print("\n  ! single sign-on is not set up on this server (CAF_OIDC_ISSUER, CAF_OIDC_CLIENT_ID): nobody can sign in yet")
            return 0
        if what == "audit":   # who changed what: accounts, keys, subscriptions, policies, systems, people, flows, sign-ins, decisions
            people = shop.identity
            if args.verify:
                check = people.verify()
                if args.json:
                    print(json.dumps(check, indent=2))
                elif check["ok"]:
                    print(f"the audit log is intact: {check['entries']} entries, each following from the one before it")
                else:
                    print(f"the audit log does not hold together at entry {check['broken_at']}: {check['problem']} "
                          f"({check['checked']} of {check['entries']} entries before it check out)")
                return 0 if check["ok"] else 1
            entries = people.audit(customer_id=args.customer, action=args.action, actor=args.actor, since=args.since, limit=args.limit)
            if args.json:
                print(json.dumps(entries, indent=2, default=str))
                return 0
            if not entries:
                print("nothing recorded" + (" for that filter" if args.customer or args.action or args.actor or args.since else " yet"))
            for e in reversed(entries):   # oldest first, as a log reads
                detail = json.dumps(e["detail"], ensure_ascii=False, sort_keys=True) if e["detail"] else ""
                print(f"  {e['id']:>5}  {e['ts'][:19].replace('T', ' ')}  {e['actor']:<34} {e['action']:<20} {(e['customer_id'] or '-'):<16} {e['target']:<28} {detail}")
            return 0
        if what == "check":
            c = store.get_customer(args.customer_id)
            only = [a.strip() for a in args.only.split(",")] if args.only else None
            report = shop.check_agents(c, only, tier="fast" if args.fast else None)
            for row in report["agents"]:
                mark = "ok  " if row["live"] else "FAIL"
                print(f"  {mark} {row['agent_id']:<32} {row['status']:<14} {row['duration_ms'] / 1000:6.1f}s  {row.get('error') or ''}")
            print(f"\n{report['passed']}/{report['total']} agents passed on {report['provider']} for {c['id']}")
            return 0 if report["passed"] == report["total"] else 1
        if what == "triggers":   # runs that start by themselves: on a schedule, or when another system calls (caf.shop.triggers)
            from .notify import public_url
            from .shop.triggers import hook_path

            for trigger_id, status in ((args.pause, "paused"), (args.resume, "active")):
                if trigger_id:
                    shop.triggers.set_status(trigger_id, status, args.customer_id)
                    print(f"{trigger_id} is {status}")
            if args.delete:
                shop.triggers.delete(args.delete, args.customer_id)
                print(f"removed {args.delete}")
            if args.schedule or args.webhook:
                if bool(args.flow) == bool(args.agent):
                    print("error: name what the trigger starts: --flow ID or --agent ID, one of them", file=sys.stderr)
                    return 2
                made = shop.triggers.add(args.customer_id, kind="schedule" if args.schedule else "webhook", name=args.name or (args.flow or args.agent),
                                         target_kind="flow" if args.flow else "agent", target_id=args.flow or args.agent, goal=args.goal or "",
                                         inputs=_apply_sets({}, args.input or []), cron=args.schedule or "", tz=args.tz)
                if made["kind"] == "schedule":
                    print(f"{made['id']}: '{made['name']}' runs {made['target_kind']} {made['target_id']} at '{made['cron']}' ({made['timezone']}); next {made['next_run_at']}")
                else:
                    print(f"{made['id']}: '{made['name']}' runs {made['target_kind']} {made['target_id']} when this address is called:")
                    print(f"  POST {public_url()}{hook_path(made['id'])}")
                    print(f"  Authorization: Bearer {made['secret']}")
                    print("The secret is shown this once. A caller can sign the body with it instead (X-CXNova-Signature): docs/AUTOMATION.md")
                return 0
            rows = shop.triggers.list(args.customer_id)
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
                return 0
            for t in rows:
                when = f"'{t['cron']}' {t['timezone']}, next {t['next_run_at'] or '-'}" if t["kind"] == "schedule" else f"POST {hook_path(t['id'])}"
                print(f"  {t['id']}  {t['status']:<7} {t['kind']:<9} {t['name']:<28} {t['target_kind']} {t['target_id']:<28} {when}  "
                      f"runs {t['runs']}" + (f", last {t['last_status']}" if t["last_status"] else ""))
            if not rows and not (args.pause or args.resume or args.delete):
                print(f"{args.customer_id} has no triggers. --schedule '0 8 * * 1-5' --tz Asia/Kolkata --flow ID, or --webhook --flow ID")
            return 0
        if what == "notify":   # who is told, and what became of what was sent (caf.notify)
            customer = store.get_customer(args.customer_id)
            if args.test:
                started = shop.notifier.tell("test", customer, {}, wait=True)
                if not started:
                    print(f"{args.customer_id} has no channel in its policy's notify block (email, teams_webhook, webhook_url)")
                    return 1
            rows = store.notifications(args.customer_id, 20 if not args.test else len(started))
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
                return 0
            for n in rows:
                print(f"  {n['ts'][:19]}  {n['event']:<17} {n['channel']:<8} {n['target']:<44} {n['status']}" + (f": {n['error']}" if n["error"] else ""))
            if not rows:
                print("nothing was told yet")
            return 0 if all(n["status"] != "failed" for n in rows) or not args.test else 1
        if what == "usage":
            summary = store.usage_summary(args.customer_id, args.month)
            budget = shop.budget_view(store.get_customer(args.customer_id)) if args.customer_id and not args.month else None
            if args.json:
                print(json.dumps({**summary, **({"budget": budget} if budget else {})}, indent=2, default=str))
                return 0
            from .core.pricing import money

            cur = shop.currency
            each = summary["totals"].get("cost_per_ok_run")
            print(f"usage {summary['month']}" + (f" for {args.customer_id}" if args.customer_id else "") + f": {summary['totals']['runs']} runs, "
                  f"{summary['totals']['llm_calls']} model calls, {summary['totals']['input_tokens']} in / {summary['totals']['output_tokens']} out tokens, "
                  f"{money(summary['totals'].get('cost_usd'), cur)}" + (f", {money(each, cur)} for each run that worked" if each else ""))
            for line in summary["lines"]:
                per = line.get("cost_per_ok_run")
                print(f"  {line['customer_id']:<20} {line['agent_id']:<32} {line['runs']:>4} runs  {line['ok_runs']:>4} worked  "
                      f"{line['input_tokens'] or 0:>8} in {line['output_tokens'] or 0:>8} out  {money(line.get('cost_usd'), cur):>10}"
                      + (f"  {money(per, cur):>9} each" if per else ""))
            if budget and (budget["spend_per_month"] or budget["spend_per_run"]):
                if budget["spend_per_month"]:
                    print(f"budget: {money(budget['spent'], cur)} of {money(budget['spend_per_month'], cur)} spent this month ({budget['share']:.0%})"
                          + ("; the cap is reached: no run starts" if budget["share"] >= 1 else ""))
                if budget["spend_per_run"]:
                    print(f"budget: one run stops calling the model at {money(budget['spend_per_run'], cur)}")
                for alert in reversed(budget["alerts"]):
                    print(f"  passed {alert['level']:.0%} of the month's cap on {alert['ts'][:10]}")
            return 0
    except ShopError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def _size(n: int) -> str:
    for unit, step in (("GB", 1 << 30), ("MB", 1 << 20), ("kB", 1 << 10)):
        if n >= step:
            return f"{n / step:.1f} {unit}"
    return f"{n} B"


def cmd_skills(args: argparse.Namespace) -> int:
    """caf skills ...: this layer's skills, listed, or written out in the Agent Skills format (caf.skills_export)."""
    from . import skills_export
    from .config import get_settings
    from .shop import ShopError, get_shop

    settings = get_settings()
    try:
        if args.account:
            get_shop(settings).store.get_customer(args.account)   # an account that is not there is said so, not exported as nobody's
        if args.skills_cmd == "list":
            rows = skills_export.skills_for(settings, args.account)
            if args.json:
                print(json.dumps([{k: s[k] for k in ("name", "slug", "title", "description", "whose", "lines")} for s in rows], indent=2))
            else:
                said = {"yours": "the account's own", "layer": "this layer's", "demo": "the demo company's"}
                for s in rows:
                    print(f"{s['name']:<28} {said[s['whose']]:<20} {s['lines']:>4} lines  {s['title']}")
            return 0
        written = skills_export.export(args.folder, settings, args.account, args.only.split(",") if args.only else None)
        wrong = skills_export.problems(args.folder)
        print(f"{len(written)} skill(s) written to {args.folder} in the Agent Skills format" + (f", as {args.account} reads them" if args.account else ""))
        for line in wrong:
            print(f"  NOT VALID {line}", file=sys.stderr)
        return 1 if wrong else 0
    except (ShopError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


def cmd_governance(args: argparse.Namespace) -> int:
    """caf governance ...: the report an auditor asks for, and whether a file is one this layer produced."""
    from pathlib import Path

    from . import governance
    from .config import get_settings
    from .core import disclosure
    from .shop import ShopError

    settings = get_settings()
    try:
        if args.gov_cmd == "report":
            doc = governance.report(settings, since=args.since, until=args.until, account=args.account)
            text = json.dumps(doc, indent=2, default=str) if args.json else governance.render(doc)
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                print(f"written to {args.out}: {len(doc['register'])} agent(s), {doc['activity']['runs']['total']} run(s) "
                      f"from {doc['activity']['since']} to {doc['activity']['until']}")
            else:
                print(text)
            return 0
        given = args.file
        sha = disclosure.sha256_of(given) if Path(given).is_file() else given
        found = disclosure.find(settings, sha)
        if args.json:
            print(json.dumps({"sha256": sha.lower(), "known": bool(found), "matches": found}, indent=2))
        elif not found:
            print(f"{sha.lower()}\nNo run kept here produced a file with this hash. A file that was edited since, or whose run's records were "
                  "removed, is not found.")
        else:
            print(sha.lower())
            for m in found:
                wrote = ("a model wrote it" + (f" ({', '.join(m['models'])})" if m.get("models") else "")) if m["ai_generated"] else "no model wrote it"
                print(f"  run {m['run_id']}  {m['path']}  by {m['agent']} at {m['at']}: {wrote}; the run's list is "
                      f"{'signed' if m['signed'] else 'not signed'}")
        return 0 if found else 1
    except (ShopError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


def cmd_data(args: argparse.Namespace) -> int:
    """caf data ...: what is kept and where, retention, an account's export and erasure, backup (caf.shop.lifecycle)."""
    from .config import get_settings
    from .orchestrator import Orchestrator
    from .shop import ShopError, get_shop, lifecycle

    settings = get_settings()
    shop = get_shop(settings)
    what = args.data_cmd
    try:
        if what == "backup":   # copies files and asks SQLite for consistent copies: it needs no run index
            done = lifecycle.backup(settings, args.folder, runs=not args.no_runs)
            if args.json:
                print(json.dumps(done, indent=2, default=str))
            else:
                print(f"backup in {done['folder']}: {len(done['databases'])} database(s), {done['files']} file(s), {_size(done['bytes'])}")
                for db in done["databases"]:
                    print(f"  {db['file']:<50} {_size(db['bytes']):>10}  check: {db['check']}")
                for missed in done.get("not_copied", []):
                    print(f"  NOT COPIED {missed}")
                print("The keys in .env are not in it. Without CAF_SECRET_KEY the credentials in a restored policy cannot be read.")
            return 0 if done["ok"] else 1
        orch = Orchestrator(settings)
        if what == "where":
            inv = lifecycle.inventory(shop, orch)
            if args.json:
                print(json.dumps(inv, indent=2, default=str))
                return 0
            rec, runs = inv["records"], inv["runs"]
            keep = f"{inv['server_keep_files_days']} days" if inv["server_keep_files_days"] else "for good"
            print(f"records   {inv['data_dir']}")
            print(f"  shop.db {_size(rec['shop_db_bytes'])}: {rec['customers']} accounts, {rec['keys']} keys, {rec['people']} people, "
                  f"{rec['usage_rows']} usage lines, {rec['audit_entries']} audit entries, {rec['alerts']} alerts")
            print(f"  orchestrator.db {_size(rec['orchestrator_db_bytes'])}: runs leave the index after {inv['store_keep_runs_days']:g} days")
            print(f"run files {inv['runs_dir']}")
            print(f"  {runs['folders']} runs, {_size(runs['bytes'])}" + (f", the oldest from {runs['oldest'][:10]}" if runs["oldest"] else "")
                  + f"; kept {keep} unless an account's policy says otherwise")
            rows = [{**inv["operator"], "name": "(the operator's own runs)", "keep_set_by": "server" if inv["server_keep_files_days"] else None}] + inv["accounts"] \
                + [{**r, "name": "(an account that is gone)", "keep_days": inv["server_keep_files_days"], "keep_set_by": None} for r in inv["no_account"]]
            for r in rows:
                kept = f"{r['keep_days']} days ({r['keep_set_by']})" if r.get("keep_days") else "for good"
                extra = sum(r.get(k, 0) for k in ("kept_between_runs_bytes", "workspace_bytes", "docuinsights_bytes"))
                print(f"  {r['customer_id'] or '-':<24} {r['runs']:>5} runs {_size(r['bytes']):>10}  kept {kept:<22}"
                      + (f" oldest {r['oldest'][:10]}" if r.get("oldest") else "") + (f"  + {_size(extra)} of its own files" if extra else "")
                      + f"  {r['name']}")
            return 0
        if what == "prune":
            done = lifecycle.prune(shop, orchestrator=orch, older_than_days=args.older_than, customer_id=args.customer, dry_run=not args.yes)
            if args.json:
                print(json.dumps(done, indent=2, default=str))
                return 0
            verb = "removed" if args.yes else "would remove"
            for r in done["removed"][:50]:
                print(f"  {r['run_id']:<44} {r['customer_id'] or '-':<20} from {r['started'][:10]}  {_size(r['bytes']):>10}  (kept {r['kept_days']} days)")
            if len(done["removed"]) > 50:
                print(f"  ... and {len(done['removed']) - 50} more")
            print(f"{verb} {done['runs']} run(s), {_size(done['bytes'])}"
                  + (f"; {done['kept_open']} past their days are still open and stay" if done["kept_open"] else "")
                  + ("" if args.yes or not done["runs"] else ". Nothing was removed: add --yes to remove them."))
            if not done["runs"] and not args.older_than and not lifecycle.server_days(settings):
                print("No retention is set on the server (orchestrator.keep_files_days), so only accounts whose policy sets "
                      "data.keep_run_records_days are pruned. --older-than DAYS prunes by one number, this once.")
            return 0
        if what == "export":
            done = lifecycle.export_account(shop, args.customer_id, args.out, orchestrator=orch)
            if args.json:
                print(json.dumps(done, indent=2, default=str))
            else:
                print(f"exported {args.customer_id} to {done['file']} ({_size(done['bytes'])}): {done['runs']} run(s) with {done['run_files']} file(s), "
                      f"{done['usage']} usage line(s), {done['audit']} audit entr{'y' if done['audit'] == 1 else 'ies'}, {done['people']} "
                      f"{'person' if done['people'] == 1 else 'people'}. It holds the account's content: treat it as you treat that.")
            return 0
        if what == "erase":
            done = lifecycle.erase_account(shop, args.customer_id, orchestrator=orch, keep_usage=args.keep_usage, dry_run=not args.yes)
            if args.json:
                print(json.dumps(done, indent=2, default=str))
                return 0
            print(f"{'erased' if args.yes else 'would erase'} {done['customer_id']} ({done['name']}): {done['run_folders']} run folder(s) and its own "
                  f"files ({_size(done['bytes'])}), {done['runs']} run record(s), {done['people']} "
                  f"{'person' if done['people'] == 1 else 'people'}, {done['keys']} key(s), {done['subscriptions']} subscription(s), "
                  + (f"{done['usage']} usage line(s)" if not args.keep_usage else f"no usage line ({done['usage_kept']} kept)"))
            print(f"The audit log keeps its {done['audit_entries_kept']} entr{'y' if done['audit_entries_kept'] == 1 else 'ies'} on the account"
                  + (" and now says that it was erased." if args.yes else "."))
            for left in done.get("left_behind", []):
                print(f"  LEFT BEHIND (remove by hand): {left}")
            if not args.yes:
                print("Nothing was removed. This cannot be undone: export the account first (caf data export), then add --yes.")
            return 1 if done.get("left_behind") else 0
    except ShopError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def main(argv: list[str] | None = None) -> int:
    if sys.stderr.isatty():  # live progress lines (which model is working on what) for interactive runs
        os.environ.setdefault("CAF_PROGRESS", "1")
    from .branding import PRODUCT

    parser = argparse.ArgumentParser(prog="caf", description=f"{PRODUCT.name} ({PRODUCT.engine})")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("agents", help="list the agents; `audit` checks what each declares, `certify` runs each through the battery, "
                                      "`evaluate` measures the work on reference cases")
    p.add_argument("what", nargs="?", choices=["audit", "certify", "evaluate"]); p.add_argument("--pack", help="audit, certify, evaluate: one pack only (blueprint for the 28)")
    p.add_argument("--agent", action="append", help="certify, evaluate: only this agent (repeatable)")
    p.add_argument("--fast", action="store_true", help="certify: skip the large-input trial")
    p.add_argument("--live", action="store_true", help="certify: run each agent's self-test on the server's own model. evaluate: run the cases and the "
                                                       "judge on it, under --max-usd or --max-calls. Billed there; by default no live model is called")
    p.add_argument("--max-usd", type=float, help="evaluate --live: stop before the model call that could take the run past this many dollars")
    p.add_argument("--max-calls", type=int, help="evaluate --live: stop after this many model calls")
    p.add_argument("--no-judge", action="store_true", help="evaluate --live: do not have a model judge the criteria (the expectations alone are scored)")
    p.add_argument("--judge-tier", default="balanced", choices=["fast", "balanced", "pro", "complex"], help="evaluate --live: the model tier that judges (default balanced)")
    p.add_argument("--case", action="append", help="evaluate: only this case of the reference set (repeatable)")
    p.add_argument("--min-score", type=int, help="evaluate: exit with 1 when a scored agent is below this")
    p.add_argument("--list", action="store_true", help="evaluate: show what each agent would be measured on, and run nothing")
    p.add_argument("--no-save", action="store_true", help="evaluate: do not keep the scores for the storefront")
    p.add_argument("--report", help="certify, evaluate: also write the results as Markdown to this file")
    p.add_argument("--verbose", action="store_true", help="audit: list the info findings too")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_agents)
    p = sub.add_parser("describe"); p.add_argument("agent_id"); p.set_defaults(fn=cmd_describe)
    p = sub.add_parser("run"); p.add_argument("agent_id"); p.add_argument("--input"); p.add_argument("--set", action="append", default=[])
    p.add_argument("--selftest", action="store_true"); p.add_argument("--auto-approve", action="store_true"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("orchestrate"); p.add_argument("goal"); p.add_argument("--playbook"); p.add_argument("--agent"); p.add_argument("--input")
    p.add_argument("--auto-approve", action="store_true"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_orchestrate)
    p = sub.add_parser("playbooks"); p.set_defaults(fn=cmd_playbooks)
    p = sub.add_parser("models", help="which model each model step uses, and why")
    p.add_argument("--provider", help="show the mapping for another provider (e.g. anthropic_foundry)")
    p.add_argument("--markdown", help="write the routing table as Markdown to this path"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_models)
    p = sub.add_parser("health"); p.add_argument("--live", action="store_true", help="probe with the configured model provider")
    p.add_argument("--fast", action="store_true", help="with --live: run every model step on the fast tier (cheaper, quicker)")
    p.add_argument("--packs", action="store_true", help="probe the pack agents too (Campaign Studio, SDLC Factory ...): one model call each when live")
    p.add_argument("--only", help="comma-separated agent ids to probe")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_health)
    p = sub.add_parser("serve", help="REST + MCP + A2A service")
    p.add_argument("--host", default=os.environ.get("CAF_HOST", "127.0.0.1"), help="bind address (0.0.0.0 to serve other machines; set CAF_API_TOKEN)")
    p.add_argument("--port", type=int, default=int(os.environ.get("CAF_PORT", "8080"))); p.set_defaults(fn=cmd_serve)
    p = sub.add_parser("mcp"); p.set_defaults(fn=cmd_mcp)
    p = sub.add_parser("export-catalog"); p.add_argument("out"); p.set_defaults(fn=cmd_export)
    p = sub.add_parser("shop", help="the Agent Shop: customers, keys, subscriptions, policies, systems, people, the audit log, checks, usage")
    ss = p.add_subparsers(dest="shop_cmd", required=True)
    q = ss.add_parser("customers", help="list customers"); q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("add", help="add a customer"); q.add_argument("customer_id"); q.add_argument("name")
    q.add_argument("--mode", default="coforge_cloud", choices=["coforge_cloud", "coforge_cloud_customer_model", "customer_cloud"]); q.add_argument("--contact"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("key", help="issue an API key (shown once)"); q.add_argument("customer_id"); q.add_argument("--label"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("workspace", help="a customer's own estate (sites, platforms, standards) and their own skills (brand voice, boilerplate, rules), given to the agents they call")
    q.add_argument("customer_id", nargs="?", default="_operator"); q.add_argument("--set", help="YAML or JSON file to save")
    q.add_argument("--clear", action="store_true"); q.add_argument("--template", action="store_true", help="print the roles to fill in"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("revoke", help="revoke a key"); q.add_argument("customer_id"); q.add_argument("key_id"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("subscribe", help="set what a customer rents"); q.add_argument("customer_id"); q.add_argument("--agents", help="comma-separated agent ids")
    q.add_argument("--flows", help="comma-separated flow ids (a flow is rented as a whole)"); q.add_argument("--playbooks", help=argparse.SUPPRESS)
    q.add_argument("--all", action="store_true", help="every agent and flow")
    q.add_argument("--until", help="YYYY-MM-DD"); q.add_argument("--add", action="store_true", help="add to the existing subscriptions instead of replacing them"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("policy", help="show or set a customer's policy"); q.add_argument("customer_id"); q.add_argument("--file", help="YAML or JSON policy to apply"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("systems", help="a customer's own systems (analytics, CMS, e-mail platform ...): what serves each kind in their runs, connect one, set what agents may do")
    q.add_argument("customer_id"); q.add_argument("--set", metavar="FILE", help="YAML or JSON naming each kind and its connection: {cms: {provider: contentful, ...}}; credentials are stored encrypted")
    q.add_argument("--disconnect", metavar="KIND", help="remove the customer's connection for this kind and its stored credentials")
    q.add_argument("--access", metavar="KIND=LEVEL", help="what the agents may do with a kind: none | read | read_write")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("users", help="the people who sign in (single sign-on): a customer account's, or with no customer the operator's own staff")
    q.add_argument("customer_id", nargs="?", help="a customer account; leave out for the operator's staff")
    q.add_argument("--add", metavar="EMAIL", help="let this person in, with --as ROLE (their e-mail as the identity provider has it)")
    q.add_argument("--as", dest="role", metavar="ROLE", help="owner | approver | member | viewer in a customer account; admin | viewer for the operator's staff")
    q.add_argument("--name", help="with --add: the person's name"); q.add_argument("--change", metavar="EMAIL", help="give this person another role, with --as ROLE")
    q.add_argument("--suspend", metavar="EMAIL"); q.add_argument("--restore", metavar="EMAIL"); q.add_argument("--remove", metavar="EMAIL")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("audit", help="the audit log: who changed what (accounts, keys, policies, systems, people, flows), sign-ins and decisions on held actions")
    q.add_argument("--customer", help="one customer account"); q.add_argument("--action", help="starts with, e.g. policy, user, key, approval, signin")
    q.add_argument("--actor", help="starts with, e.g. user:rina@ or key: or cli:"); q.add_argument("--since", help="from this date or time (ISO, e.g. 2026-11-01)")
    q.add_argument("--limit", type=int, default=50, help="how many entries, newest (default 50)")
    q.add_argument("--verify", action="store_true", help="check the log's hash chain: exit code 1 when an entry was changed or removed")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("demo", help="create (or reset) the two demo customers, Harbor Bank over MCP and Xperion Airways over A2A, and print how each connects")
    q.add_argument("--base-url", help="the address customers use (default: CAF_PUBLIC_URL)"); q.add_argument("--rotate-keys", action="store_true", help="revoke their keys and issue new ones")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("check", help="run the subscribed agents' self-tests on the customer's model"); q.add_argument("customer_id")
    q.add_argument("--only", help="comma-separated agent ids"); q.add_argument("--fast", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("triggers", help="runs that start by themselves for an account: on a schedule, or when another system calls a webhook")
    q.add_argument("customer_id"); q.add_argument("--schedule", metavar="CRON", help="add a schedule: 'minute hour day-of-month month day-of-week', e.g. '0 8 * * 1-5'")
    q.add_argument("--tz", default="UTC", help="the schedule's time zone, e.g. Asia/Kolkata"); q.add_argument("--webhook", action="store_true", help="add a webhook")
    q.add_argument("--flow"); q.add_argument("--agent"); q.add_argument("--name"); q.add_argument("--goal")
    q.add_argument("--input", action="append", metavar="KEY=VALUE", help="an input of the run (repeatable)")
    q.add_argument("--pause", metavar="ID"); q.add_argument("--resume", metavar="ID"); q.add_argument("--delete", metavar="ID")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("notify", help="what an account was told (Teams, e-mail, webhook) and whether it arrived; --test sends a test to every channel")
    q.add_argument("customer_id"); q.add_argument("--test", action="store_true"); q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("usage", help="metered usage per customer and agent"); q.add_argument("customer_id", nargs="?"); q.add_argument("--month", help="YYYY-MM")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_shop)
    q = ss.add_parser("flows", help="orchestration flows: list, show, save, publish, unpublish, clone, delete, test"); q.set_defaults(fn=cmd_shop)
    fs = q.add_subparsers(dest="flow_cmd")
    fs.add_parser("list", help="every flow (built-in and custom)")
    r = fs.add_parser("show", help="a flow as YAML (edit it and save it under a new id)"); r.add_argument("flow_id")
    r = fs.add_parser("save", help="create or update a custom flow from a YAML/JSON file"); r.add_argument("file"); r.add_argument("--id", dest="flow_id")
    r.add_argument("--publish", action="store_true")
    r = fs.add_parser("publish", help="publish: storefront listing, run_flow_<id> MCP tool, REST and A2A"); r.add_argument("flow_id")
    r = fs.add_parser("unpublish"); r.add_argument("flow_id")
    r = fs.add_parser("clone", help="copy a flow (built-in ones too) into an editable draft"); r.add_argument("flow_id"); r.add_argument("new_id"); r.add_argument("--name")
    r = fs.add_parser("delete"); r.add_argument("flow_id")
    r = fs.add_parser("test", help="run the flow once with sample inputs"); r.add_argument("flow_id"); r.add_argument("--customer", help="on this customer's model")
    p = sub.add_parser("skills", help="this layer's skills (its rules and facts), listed or written out in the Agent Skills format")
    ks = p.add_subparsers(dest="skills_cmd", required=True)
    q = ks.add_parser("list", help="every skill, and whose version an account's agents read"); q.add_argument("--account"); q.add_argument("--json", action="store_true")
    q.set_defaults(fn=cmd_skills)
    q = ks.add_parser("export", help="one folder per skill (SKILL.md and its data), for any agent that reads Agent Skills"); q.add_argument("folder")
    q.add_argument("--account", help="with this account's own versions laid over"); q.add_argument("--only", help="comma-separated skill names")
    q.set_defaults(fn=cmd_skills)
    p = sub.add_parser("governance", help="the report an auditor asks for, and whether a file is one this layer produced")
    gs = p.add_subparsers(dest="gov_cmd", required=True)
    q = gs.add_parser("report", help="the agents as an inventory, how this installation is set, and what happened in a period")
    q.add_argument("--account", help="one account: its agents, its policy and its activity"); q.add_argument("--since", metavar="YYYY-MM-DD", help="default: 30 days back")
    q.add_argument("--until", metavar="YYYY-MM-DD", help="default: now"); q.add_argument("--out", metavar="FILE", help="write it there instead of printing it")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_governance)
    q = gs.add_parser("check", help="did a run kept here produce this file? (by its SHA-256)"); q.add_argument("file", help="a file, or a SHA-256")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_governance)
    p = sub.add_parser("data", help="what is kept and where, retention, an account's export and erasure, backup")
    ds = p.add_subparsers(dest="data_cmd", required=True)
    q = ds.add_parser("where", help="what is kept, where, how much, and for how long"); q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_data)
    q = ds.add_parser("prune", help="remove runs past their retention; shows what would go unless --yes")
    q.add_argument("--older-than", type=int, metavar="DAYS", help="this once, remove runs older than DAYS whatever the retention says")
    q.add_argument("--customer", help="only this account's runs"); q.add_argument("--yes", action="store_true", help="remove them")
    q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_data)
    q = ds.add_parser("export", help="everything held about one account, as one zip"); q.add_argument("customer_id")
    q.add_argument("out", help="a .zip file, or a folder to write it in"); q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_data)
    q = ds.add_parser("erase", help="remove everything held about one account; shows what would go unless --yes"); q.add_argument("customer_id")
    q.add_argument("--keep-usage", action="store_true", help="leave the account's lines on the usage meter (what an invoice rests on)")
    q.add_argument("--yes", action="store_true", help="erase it: this cannot be undone"); q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_data)
    q = ds.add_parser("backup", help="a consistent copy of the records and the files, safe to take while the service runs")
    q.add_argument("folder", help="where to make the backup folder (outside the data it copies)")
    q.add_argument("--no-runs", action="store_true", help="the records only, without the run files"); q.add_argument("--json", action="store_true"); q.set_defaults(fn=cmd_data)
    args = parser.parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except BrokenPipeError:  # output piped into head/less
        return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
