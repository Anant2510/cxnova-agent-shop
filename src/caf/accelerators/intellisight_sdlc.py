"""IntelliSight inside the SDLC Factory: the factory's analytics agent, served by IntelliSight's own engines.

The SDLC Factory has an agent called IntelliSight with six actions of the release process: the analytics baseline, the
analytics implementation review, event validation, the reporting build, analytics validation and the tracking review. The
factory's configuration gives it a skill and no code, so modelled on this layer it could only repeat the measurements it
was handed. IntelliSight's engines are on this layer (caf.accelerators.intellisight: the data interpreter, the analytics
engine, custom reports, the decision layer, conversational analytics). This module puts them under that agent.

Given an analytics export (`dataset`: the CSV; `dataset_name`: a bundled sample; an export handed over as `evidence`; or
the dataset an earlier step of the run kept), every action is computed in code, on every row:

    analytics_baseline               the profile and the dashboard: KPIs with year-over-year, series, breakdowns, the funnel, rates
    build_reporting                  the report: KPI definitions and chart-ready panels (the fields asked for, or the dashboard's)
    analytics_implementation_review  every event and variable of the export: whether it carries data, from when, until when
    event_validation                 what was received per event, against what was expected when `evidence` says it
    analytics_validation             the export's KPI totals against a second source's figures when `evidence` carries them
    tracking_review                  the events seen per page, against the events expected when `evidence` names them
    ask, recommend                   IntelliSight's own: a question answered from the data, recommendations from the computed facts

What an export does not say stays unsaid: the consent state, the environment, a dashboard's address (and the report suite,
unless the export has a column for it) are left empty, with a check that says why. Without an export `run` returns None
and the agent is served as the pack runtime serves an agent with no code: modelled from the request and the measurements
handed to it, and refusing where it would have to make them up. `ask` and `recommend` are the engines' own actions and
need the export.

Beside a `dataset`, `evidence` carries what to hold the export against, as records (JSON or CSV):

    event_validation, analytics_implementation_review   {event, expected}: a number (at least this many), or true / false
    analytics_validation                                {kpi, value}: the same KPI's figure in the second source
    tracking_review                                     {page, event}: an event expected on a page; {event} alone: somewhere on the site
"""
from __future__ import annotations

import re
from collections import OrderedDict, defaultdict
from dataclasses import replace
from typing import Any

from . import intellisight as E

OWN = ("ask", "recommend")   # the engines' own actions: there is nothing to model without the data
FACTORY = {"held_to": [], "knowledge_applied": [], "lessons_applied": []}   # the factory's knowledge base is not on this layer
NAMES = ("event", "name", "metric", "kpi", "column", "variable")
PAGES = ("page", "path", "url", "page name", "page_name", "page url", "page_url")
VALUES = ("value", "total", "other", "reported", "bi", "power_bi", "second_source")
PAGE_COLUMNS = ("page name", "page", "pagename", "page_name", "page url", "page_url", "url", "path")
SUITE_COLUMNS = ("report suite", "report_suite", "reportsuite", "report suite id", "rsid")
MONTH = re.compile(r"^\d{4}-\d{2}$")
ROUTE = re.compile(r"^[A-Z]{3}[- ][A-Z]{3}$")   # YYC-YVR
AIRPORT = re.compile(r"^[A-Z]{3}$")
TOLERANCE_PCT = 1.0
TOP_PAGES = 25


def present(value: Any) -> bool:
    return bool(value.strip()) if isinstance(value, str) else value not in (None, "", [], {})


# ------------------------------------------------------------------------------------------------ the export
def dataset_of(inputs: dict[str, Any], ctx: Any) -> tuple[E.Dataset | None, str]:
    """(the export to compute on, the input it came in), or (None, "") when the call carries none. An export that was
    given and cannot be read is a ValueError: the step fails with that sentence and nothing is modelled in its place."""
    if present(inputs.get("dataset")):   # the export itself: it wins over a sample's name left beside it, and is not called by that name
        ds = E.load_dataset({"dataset": inputs["dataset"]}, ctx)
        ds.name = "the export"
        return ds, "dataset"
    if present(inputs.get("dataset_name")):
        return E.load_dataset({"dataset_name": inputs["dataset_name"]}, ctx), "dataset_name"
    ds = export_in(inputs.get("evidence"))
    if ds is not None:
        return ds, "evidence"
    try:
        return E.load_dataset({}, ctx), "an earlier step"   # the dataset an earlier step of this run kept with its result
    except ValueError:
        return None, ""


def export_in(value: Any) -> E.Dataset | None:
    """Records that are an analytics export, as a dataset; None for anything else. An export is often handed to this agent
    as `evidence`, which is what it reports from, and so is much that is no export: a list of expected events, a second
    source's figures, a test report. It is taken for an export only when it is one by its shape: one row per period, a time
    column, and a measure an analytics tool would name (an eventN, eVarN or propN column, or one called visits, views,
    clicks, sessions, orders, revenue and the like). A table of anything else is not computed on: give it as `dataset`."""
    if not isinstance(value, list) or len(value) < 2 or not all(isinstance(r, dict) for r in value):
        return None
    columns: OrderedDict[str, None] = OrderedDict()
    for rec in value:
        for key in rec:
            columns[str(key)] = None
    keys = {c.strip().lower() for c in columns}
    if "expected" in keys or (keys & set(NAMES) and keys & set(VALUES)):   # what to hold an export against (one line per event or KPI), not one
        return None
    rows = [{c: "" if rec.get(c) is None else str(rec.get(c)) for c in columns} for rec in value[:E.MAX_ROWS]]
    ds = E.Dataset(list(columns), rows, name="the export given as evidence")
    analytics = ds.events or ds.evars or ds.props or [c for c in ds.metrics if E.METRIC_WORDS.search(c)]
    return ds if ds.date_cols and analytics and (ds.events or ds.metrics) else None


def records(value: Any) -> list[dict[str, Any]]:
    """What `evidence` holds beside the export, as records with their keys in lower case."""
    items = value if isinstance(value, list) else [value] if isinstance(value, dict) else []
    return [{str(k).strip().lower(): v for k, v in r.items()} for r in items if isinstance(r, dict)]


def first(rec: dict[str, Any], names: tuple[str, ...]) -> Any:
    return next((rec[n] for n in names if present(rec.get(n))), None)


def number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value).replace(",", "").replace("$", "").replace("%", ""))
    except ValueError:
        return None


def tidy(n: float) -> float | int:
    return int(n) if float(n).is_integer() else round(n, 2)


def timed(ds: E.Dataset) -> bool:
    """Whether the export says when: its time column holds dates the engine reads (2025-03-01, or the month 2025-03). The
    engine takes the first column for the time column when none is named for one, so an export of anything else would be
    given a period and a trend made of whatever that column holds; here it is given neither."""
    dc = ds.date_col()
    values = [r.get(dc) for r in ds.rows[:500] if r.get(dc) not in (None, "")]
    return bool(values) and sum(1 for v in values if MONTH.match(E._period_key(v, "monthly"))) >= 0.8 * len(values)


def period_of(ds: E.Dataset) -> dict[str, Any]:
    lo, hi = ds.date_range() if timed(ds) else (None, None)
    return {"from": lo, "to": hi}


NO_DATES = "no column of dates the engine reads (Date, Week, Month, Quarter, Year or Timestamp, written 2025-03-01): totals only, with no period, no trend and no year-over-year"


def months_of(ds: E.Dataset) -> tuple[str | None, str | None]:
    """The first and the last month the export covers, when its time column holds dates."""
    if not ds.date_cols:
        return None, None
    dc = ds.date_col()
    keys = sorted({k for k in (E._period_key(r.get(dc), "monthly") for r in ds.rows) if MONTH.match(k)})
    return (keys[0], keys[-1]) if keys else (None, None)


def months_in(ds: E.Dataset, year: str | None) -> int:
    """How many months of a year the export has rows for."""
    dc = ds.date_col()
    return len({k for k in (E._period_key(r.get(dc), "monthly") for r in ds.rows) if MONTH.match(k) and k[:4] == year}) if year else 0


def measured(ds: E.Dataset) -> list[dict[str, Any]]:
    """Every event and metric of the export: its total, how many rows carry a value, the first and the last month with one."""
    dc = ds.date_col() if ds.date_cols else None
    out = []
    for c in ds.events + ds.metrics:
        total, rows, lo, hi = 0.0, 0, None, None
        for r in ds.rows:
            v = E._num(r.get(c))
            if not v:
                continue
            total += v
            rows += 1
            if dc:
                p = E._period_key(r.get(dc), "monthly")
                if MONTH.match(p):
                    lo, hi = (p if lo is None or p < lo else lo), (p if hi is None or p > hi else hi)
        out.append({"column": c, "label": ds.label(c), "total": tidy(round(total, 2)), "rows_with_data": rows, "first_month": lo, "last_month": hi})
    return out


def variables(ds: E.Dataset) -> list[dict[str, Any]]:
    """Every eVar, prop and other dimension of the export: the share of rows that carry a value, and how many values."""
    out = []
    n = len(ds.rows) or 1
    for c in ds.evars + ds.props + ds.dimensions:
        filled, uniq = 0, OrderedDict()
        for r in ds.rows:
            v = r.get(c)
            if v in (None, "", "N/A"):
                continue
            filled += 1
            if len(uniq) < 1000:
                uniq[v] = None
        out.append({"column": c, "label": ds.label(c), "type": ds.ctype.get(c, "dimension"), "filled_pct": round(filled / n * 100, 1),
                    "distinct": len(uniq), "distinct_capped": len(uniq) >= 1000, "examples": list(uniq)[:5]})
    return out


def report_suites(ds: E.Dataset) -> list[str]:
    """The report suites an export names, when it has a column for them (an Adobe Data Warehouse export can carry one)."""
    col = next((c for c in ds.columns if c.strip().lower() in SUITE_COLUMNS), None)
    seen: OrderedDict[str, None] = OrderedDict()
    for r in ds.rows if col else []:
        if r.get(col) not in (None, "", "N/A"):
            seen[r[col]] = None
    return list(seen)[:50]


def source(ds: E.Dataset, came_in: str) -> str:
    how = "" if came_in == "evidence" else f", given as {came_in}"   # (an export that came as evidence carries that in its name)
    return f"IntelliSight's engines on {ds.name} ({len(ds.rows):,} rows, {len(ds.columns)} columns{how}); every figure is computed on every row"


def unsaid(*what: str) -> dict[str, str]:
    return {"rule": "what an export does not say", "status": "info", "message": "An export does not name " + ", ".join(what)
            + ": left empty here, not guessed."}


def grain_of(inputs: dict[str, Any]) -> str:
    g = str(inputs.get("grain") or "monthly").lower()
    return g if g in ("weekly", "monthly", "yearly") else "monthly"


# ------------------------------------------------------------------------------------------------ the dashboard and the report
def texts(ds: E.Dataset, col: str, first: int = 100) -> list[str]:
    """The values of a column in the first rows that are text (not empty, not a number): how the dashboard samples a column."""
    return [v for v in (r.get(col) for r in ds.rows[:first]) if v not in (None, "") and not E._is_number(v) and str(v).lower() not in ("true", "false")]


def column_of(ds: E.Dataset, pattern: re.Pattern[str], share: float) -> str | None:
    """The first eVar, prop or other dimension most of whose sampled values have a shape (a route, an airport code)."""
    for c in ds.evars + ds.props + ds.dimensions:
        sample = texts(ds, c)
        if sample and sum(1 for v in sample if pattern.match(v.strip())) > share * len(sample):
            return c
    return None


def counted(ds: E.Dataset, col: str, top: int, only: re.Pattern[str] | None = None) -> list[tuple[str, int]]:
    count: dict[str, int] = defaultdict(int)
    for r in ds.rows:
        v = r.get(col)
        if v not in (None, "") and (only is None or only.match(v)):
            count[v] += 1
    return sorted(count.items(), key=lambda kv: kv[1], reverse=True)[:top]


def top_panels(ds: E.Dataset) -> list[dict[str, Any]]:
    """The dashboard's panels by number of rows, as IntelliSight draws them (renderCharts): the top values of its best
    dimension and, where the export has such columns, its top routes (AAA-BBB) and its top origin airports (AAA)."""
    charts = []
    dim = ds.best_dimension()
    top = E.breakdown(ds, dim, None, top=12) if dim else []
    if top:
        charts.append(E.chart("bar", f"Top {ds.label(dim)}", [x["value"] for x in top], [{"label": "rows", "data": [x["rows"] for x in top]}]))
    route = next((c for c in ds.columns if c.lower() == "route"), None) or column_of(ds, ROUTE, 0.3)
    if route:
        rows = counted(ds, route, 12)
        charts.append(E.chart("bar", "Top Routes", [v for v, _ in rows], [{"label": "rows", "data": [n for _, n in rows]}]))
    origin = column_of(ds, AIRPORT, 0.5)
    if origin:
        rows = counted(ds, origin, 10, AIRPORT)
        charts.append(E.chart("bar", f"Top Origin Airports ({origin})", [v for v, _ in rows], [{"label": "rows", "data": [n for _, n in rows]}]))
    return charts


def dashboard_charts(ds: E.Dataset, analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """The dashboard: one line per KPI over time; the panels by rows that IntelliSight's own dashboard has (its best
    dimension, routes, origin airports); then one bar chart per key dimension, its top values by revenue (or by rows)."""
    charts = [E.chart("line", f"{ds.label(k)} by {analysis['grain'][:-2]}", s["labels"], [{"label": ds.label(k), "data": s["values"]}])
              for k, s in (analysis.get("series") or {}).items() if s["labels"]]
    charts += top_panels(ds)
    rev = analysis.get("revenue_column")
    for title, rows in analysis["breakdowns"].items():
        if not rows:
            continue
        key, label = (rev, ds.label(rev)) if rev else ("rows", "rows")
        charts.append(E.chart("bar", f"{label} by {title}", [r["value"] for r in rows], [{"label": label, "data": [r.get(key, 0) for r in rows]}]))
    return charts


def insights(analysis: dict[str, Any]) -> list[str]:
    """The computed facts as sentences: what a baseline says before anybody interprets it."""
    p = analysis.get("period") or {}
    out = []
    for k in analysis.get("kpis") or []:
        line = f"{k['label']}: {k['total']:,.0f}" + (f" from {p.get('from')} to {p.get('to')}" if p.get("from") else "")
        if k.get("yoy_pct") is not None:
            line += f"; {k['year1']} {k['year1_total']:,.0f}, {k['year2']} {k['year2_total']:,.0f} ({k['yoy_pct']:+}%)"
        out.append(line)
    rates = (analysis.get("rates") or {}).get("overall") or {}
    for key, name in RATES.items():
        if rates.get(key) is not None and key not in beyond(analysis):
            out.append(f"{name}: {rates[key]:,}{'%' if key.endswith('_pct') else ''} over the whole period")
    return out


RATES = {"cart_abandonment_pct": "Cart abandonment", "checkout_completion_pct": "Checkout completion", "average_order_value": "Average order value"}


def beyond(analysis: dict[str, Any]) -> dict[str, float]:
    """The engine's funnel rates that come out below 0% or above 100%. Its formulas take event10 for cart additions, event12
    for checkouts and event13 for purchases, as IntelliSight does; in an export that numbers its events otherwise, a share
    comes out impossible. It stays in `rates` as computed and is kept out of the sentences, with a check that says so."""
    rates = (analysis.get("rates") or {}).get("overall") or {}
    return {k: v for k, v in rates.items() if k.endswith("_pct") and isinstance(v, (int, float)) and not 0 <= v <= 100}


def analysed(ds: E.Dataset, grain: str) -> dict[str, Any]:
    """The engine's analysis, with nothing said about time when the export has no dates (see `timed`)."""
    a = E.analyse(ds, grain=grain)
    if not timed(ds):
        a = {**a, "period": {"from": None, "to": None, "year1": None, "year2": None}, "series": {},
             "kpis": [{k: v for k, v in row.items() if k not in E.PER_PERIOD} for row in a["kpis"]]}
    return a


def baseline(ds: E.Dataset, came_in: str, inputs: dict[str, Any]) -> dict[str, Any]:
    prof = E.profile(ds)
    a = analysed(ds, grain_of(inputs))
    dated = bool(a["period"]["from"])
    charts = dashboard_charts(ds, a)
    suites = report_suites(ds)
    suite = suites[0] if len(suites) == 1 else None
    kp = a["kpis"][0] if a["kpis"] else None
    head = f"; {kp['label']} {kp['total']:,.0f}" + (f" ({kp['yoy_pct']:+}% {a['period']['year1']} to {a['period']['year2']})" if kp.get("yoy_pct") is not None else "") if kp else ""
    report = {"analytics_baseline": {"source": source(ds, came_in), "report_suite": suite, "report_suites": suites, "period": a["period"], "kpis": a["kpis"],
                                     "funnel": a["funnel"], "rates": a["rates"], "breakdowns": a["breakdowns"]},
              "insights": insights(a), "competitors": [], "personas": [], "ux_patterns": []}
    checks = [{"rule": "time column found", "status": "pass" if dated else "warn", "message": f"time column: {ds.date_col()}" if dated else NO_DATES},
              {"rule": "events carry data", "status": "pass" if ds.key_events or ds.metrics else "warn", "message": f"{len(ds.key_events)} of {len(ds.events)} events and {len(ds.metrics)} other metrics have values"},
              {"rule": "two years to compare", "status": "pass" if a["period"]["year1"] else "info",
               "message": f"{a['period']['year1']} against {a['period']['year2']}" if a["period"]["year1"] else "fewer than two years of data: no year-over-year"}]
    y1, y2 = a["period"]["year1"], a["period"]["year2"]
    if y1 and months_in(ds, y1) != months_in(ds, y2):   # the engine compares the years' totals as IntelliSight does: say when the years are not alike
        checks.append({"rule": "the years compared are alike", "status": "warn", "message": f"{y1} has {months_in(ds, y1)} month(s) of data and {y2} has {months_in(ds, y2)}: "
                                                                                              f"the year-over-year figures compare the two totals as they are, so read them with that in mind"})
    odd = beyond(a)
    if odd:
        checks.append({"rule": "funnel rates", "status": "warn", "message": "; ".join(f"{RATES.get(k, k.replace('_pct', '').replace('_', ' '))} comes out at {v}%" for k, v in odd.items())
                       + ": outside 0 to 100, so event10, event12 and event13 are probably not cart additions, checkouts and purchases in this export. "
                         "The figures are in `rates` as computed and are left out of the insights."})
    if not suites:
        checks.append(unsaid("its report suite (it has no column for one)"))
    over = f" over {a['period']['from']} to {a['period']['to']}" if dated else " (totals only: the export has no column of dates)"
    return {"summary": f"Baseline from {ds.name}: {len(a['kpis'])} KPIs{over}{head}",
            "result": {"report_suite": suite, "report_suites": suites, "dataset": ds.name, "industry": ds.industry, "rows": len(ds.rows), "columns": len(ds.columns), "period": a["period"],
                       "grain": a["grain"], "counts": prof["counts"], "kpis": a["kpis"], "series": a["series"], "breakdowns": a["breakdowns"], "funnel": a["funnel"],
                       "rates": a["rates"], "revenue_column": a["revenue_column"], "charts": charts, **FACTORY},
            "artifacts": [{"type": "research_report", "name": f"Analytics baseline: {ds.name}", "content": report}], "checks": checks}


def reporting(ds: E.Dataset, came_in: str, inputs: dict[str, Any]) -> dict[str, Any]:
    grain = grain_of(inputs)
    fields = E._list(inputs.get("fields"))
    dated = timed(ds)
    if fields:   # the report builder: one panel per field asked for
        rep = E.custom_report(ds, fields, grain=grain, filters=E._dict(inputs.get("filters")))
        panels = rep["panels"] if dated else [{k: v for k, v in p.items() if k not in ("chart", "grain")} | {"kind": "total"} if p.get("kind") == "series" else p
                                              for p in rep["panels"]]   # a metric with no dates to run over: its total, and no line
        charts = [p["chart"] for p in panels if p.get("chart")]
        scope = rep["rows_in_scope"]
        kpis = [(p["field"], p["total"]) for p in panels if p.get("kind") in ("series", "total")]
    else:        # the dashboard IntelliSight opens with
        a = analysed(ds, grain)
        charts = dashboard_charts(ds, a)
        panels = [{"field": k["column"], "label": k["label"], "kind": "series" if dated else "total", "grain": grain if dated else None, "total": k["total"]} for k in a["kpis"]] \
            + [{"field": c["title"], "label": c["title"], "kind": "breakdown", "rows": [{"value": v, "rows": n} for v, n in zip(c["labels"], c["datasets"][0]["data"])]}
               for c in top_panels(ds)] \
            + [{"field": title, "label": title, "kind": "breakdown", "rows": rows} for title, rows in a["breakdowns"].items() if rows]
        scope = len(ds.rows)
        kpis = [(k["column"], k["total"]) for k in a["kpis"]]
    definitions = [{"name": ds.label(c), "column": c, "definition": f"the sum of {c} per {grain[:-2]}" if dated else f"the sum of {c} over the export", "total": tidy(total)}
                   for c, total in kpis]
    wrong = [p["field"] for p in panels if p.get("error")]
    report = {"title": f"Reporting: {ds.name}", "source": source(ds, came_in), "period": period_of(ds), "grain": grain if dated else None, "kpis": definitions,
              "panels": panels, "data_sources": [ds.name], "refresh_schedule": None, "owners": [], "dashboard_url": None}
    checks = [{"rule": "built on this layer", "status": "info", "message": "The report is built here from the export. Nothing was created or changed in a BI tool, so it has no address there."}]
    if wrong:
        checks.append({"rule": "fields asked for", "status": "warn", "message": f"not columns of the export: {', '.join(wrong)}"})
    if not dated:
        checks.append({"rule": "time column found", "status": "warn", "message": NO_DATES})
    return {"summary": f"Report on {ds.name}: {len(definitions)} KPI(s), {len(charts)} chart(s), on {scope:,} of {len(ds.rows):,} rows",
            "result": {"dashboard_url": None, "kpis": len(definitions), "kpi_definitions": definitions, "panels": panels, "charts": charts, "period": report["period"],
                       "grain": report["grain"], "rows_in_scope": scope, "rows_total": len(ds.rows), **FACTORY},
            "artifacts": [{"type": "report", "name": report["title"], "content": report}], "checks": checks,
            "human_followups": ["Agree each KPI's definition and its owner: that is a business decision, and the export cannot make it",
                                "Decide where the report is published and how often its data is refreshed"]}


# ------------------------------------------------------------------------------------------------ what is implemented
def expected_events(ds: E.Dataset, evidence: Any) -> list[dict[str, Any]]:
    """What `evidence` expects of events and variables: [{name, column (None when the export has no such column), expected}]."""
    out, seen = [], set()
    for rec in records(evidence):
        name = first(rec, NAMES)
        if name is None or present(first(rec, PAGES)):   # a line about a page belongs to the tracking review
            continue
        name = str(name).strip()
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "column": ds.column_for(name), "expected": rec.get("expected", True)})
    return out


def judged(expected: Any, received: float | None) -> tuple[str, str]:
    """(status, why) of one event: a number expected means at least that many; true means some; false means none."""
    if received is None:
        return ("pass", "none expected, and it is not a column of the export") if expected is False else ("fail", "not a column of the export")
    want = number(expected)
    if isinstance(expected, bool) or want is None:
        if expected is False:
            return ("pass", "none expected, none received") if received == 0 else ("warn", "received though none was expected")
        return ("pass", "received") if received > 0 else ("fail", "expected, and nothing was received")
    if received >= want:
        return "pass", "at least what was expected"
    return ("warn", "fewer than expected") if received > 0 else ("fail", "expected, and nothing was received")


def implementation(ds: E.Dataset, came_in: str, inputs: dict[str, Any]) -> dict[str, Any]:
    events, dims = measured(ds), variables(ds)
    lo, hi = months_of(ds)
    reviewed, anomalies = [], []
    for e in events:
        status, notes = "implemented", ""
        if not e["rows_with_data"]:
            status, notes = "no_data", "a column of the export that carries no value"
            anomalies.append({"kind": "no_data", "item": e["column"], "label": e["label"], "detail": f"{e['column']} ({e['label']}) is in the export and carries no value in any row"})
        elif hi and e["last_month"] and e["last_month"] < hi:
            status, notes = "stopped", f"no value after {e['last_month']}; the export runs to {hi}"
            anomalies.append({"kind": "stopped", "item": e["column"], "label": e["label"], "detail": f"{e['column']} ({e['label']}) carries no value after {e['last_month']}; the export runs to {hi}"})
        elif lo and e["first_month"] and e["first_month"] > lo:
            notes = f"first value in {e['first_month']}; the export starts in {lo}"
        reviewed.append({"name": e["column"], "label": e["label"], "status": status, "total": e["total"], "rows_with_data": e["rows_with_data"],
                         "first_month": e["first_month"], "last_month": e["last_month"], "notes": notes})
    evars = []
    for d in dims:
        status = "populated" if d["filled_pct"] > 0 else "empty"
        if status == "empty":
            anomalies.append({"kind": "empty_variable", "item": d["column"], "label": d["label"], "detail": f"{d['column']} ({d['label']}) is in the export and is filled in no row"})
        elif d["distinct"] == 1 and d["type"] in ("evar", "prop"):   # (a report suite or a server column holds one value by its nature)
            anomalies.append({"kind": "single_value", "item": d["column"], "label": d["label"], "detail": f"{d['column']} ({d['label']}) holds one value in every row it is filled in: {d['examples'][0]}"})
        evars.append({"evar": d["column"], "label": d["label"], "type": d["type"], "status": status, "filled_pct": d["filled_pct"], "distinct": d["distinct"], "examples": d["examples"]})
    wanted = expected_events(ds, inputs.get("evidence")) if came_in != "evidence" else []
    for w in wanted:
        if w["column"] is None and w["expected"] is not False:
            anomalies.append({"kind": "missing", "item": w["name"], "label": w["name"], "detail": f"{w['name']} is expected and is not a column of the export"})
    advice = {"no_data": "Check the rule that sets it, or take it out of the export if it is retired.", "stopped": "Find what changed when it stopped: a release, a tag rule, a consent setting.",
              "empty_variable": "Check where it is set; a variable never filled cannot be reported on.", "single_value": "Check that it is set from the page and not hard-coded.",
              "missing": "Implement it, or correct the specification if it goes by another name in the export."}
    recommendations = [f"{a['item']}: {advice[a['kind']]}" for a in anomalies]
    suites = report_suites(ds)
    review = {"source": source(ds, came_in), "report_suites": suites, "period": {"first_month": lo, "last_month": hi}, "events_reviewed": reviewed, "evars": evars,
              "anomalies": anomalies, "recommendations": recommendations, "expected": wanted}
    checks = [{"rule": "events carry data", "status": "pass" if not any(a["kind"] in ("no_data", "stopped") for a in anomalies) else "warn",
               "message": f"{sum(1 for r in reviewed if r['status'] == 'implemented')} of {len(reviewed)} events and metrics carry data to the end of the export"},
              {"rule": "variables are filled", "status": "pass" if not any(a["kind"] == "empty_variable" for a in anomalies) else "warn",
               "message": f"{sum(1 for v in evars if v['status'] == 'populated')} of {len(evars)} variables are filled in at least one row"},
              unsaid("how a variable is mapped in another report suite" + ("" if suites else ", or its own report suite"))]
    if not wanted:
        checks.append({"rule": "specification", "status": "info", "message": "No list of expected events was given, so nothing is marked missing: pass it in `evidence` beside "
                                                                               "the `dataset`, as records with `event` (and `expected`)."})
    return {"summary": f"{len(reviewed)} events and metrics and {len(evars)} variables reviewed in {ds.name}: {len(anomalies)} to look at",
            "result": {"events": len(reviewed), "variables": len(evars), "anomalies": len(anomalies), "by_kind": dict(sorted(_count(a["kind"] for a in anomalies).items())), **FACTORY},
            "artifacts": [{"type": "analytics_review", "name": f"Analytics implementation review: {ds.name}", "content": review}], "checks": checks,
            "human_followups": ["Whether the analytics schema is correct for the business is a person's decision: this review says what the export carries"]}


def _count(items: Any) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for i in items:
        out[i] += 1
    return dict(out)


def validation(ds: E.Dataset, came_in: str, inputs: dict[str, Any]) -> dict[str, Any]:
    totals = {e["column"]: e for e in measured(ds)}
    wanted = expected_events(ds, inputs.get("evidence")) if came_in != "evidence" else []
    rows = []
    if wanted:
        for w in wanted:
            got = totals.get(w["column"]) if w["column"] else None
            received = got["total"] if got else None
            status, why = judged(w["expected"], received)
            rows.append({"name": w["name"], "column": w["column"], "label": got["label"] if got else w["name"], "expected": w["expected"], "received": received,
                         "status": status, "consent_gated": None, "dims_present": None, "evar": None, "notes": why})
    else:   # nothing to hold it against: what was received, and no verdict
        rows = [{"name": e["column"], "column": e["column"], "label": e["label"], "expected": None, "received": e["total"], "status": "info",
                 "consent_gated": None, "dims_present": None, "evar": None, "notes": "received; nothing expected was given"} for e in totals.values()]
    tally = _count(r["status"] for r in rows)
    doc = {"source": source(ds, came_in), "environment": None, "simulated": False, "period": period_of(ds), "events": rows,
           "rule": "a number expected: at least that many received; true: some received; false: none received",
           "summary": {"events": len(rows), "pass": tally.get("pass", 0), "warn": tally.get("warn", 0), "fail": tally.get("fail", 0), "info": tally.get("info", 0)}}
    checks = [{"rule": "expected against received", "status": "fail" if tally.get("fail") else "warn" if tally.get("warn") else "pass" if wanted else "info",
               "message": (f"{tally.get('pass', 0)} as expected, {tally.get('warn', 0)} short or unexpected, {tally.get('fail', 0)} not received" if wanted else
                           "No expected events were given: this lists what the export received. Pass them in `evidence` beside the `dataset`, as records with `event` and `expected`.")},
              unsaid("the consent state of a hit", "the environment it was collected in")]
    return {"summary": (f"{len(rows)} events checked against {ds.name}: {tally.get('pass', 0)} pass, {tally.get('warn', 0)} warn, {tally.get('fail', 0)} fail" if wanted else
                        f"{len(rows)} events and metrics received in {ds.name}; nothing expected was given to hold them against"),
            "result": {"events": len(rows), "pass": tally.get("pass", 0), "warn": tally.get("warn", 0), "fail": tally.get("fail", 0), **FACTORY},
            "artifacts": [{"type": "tracking_validation", "name": f"Event validation: {ds.name}", "content": doc}], "checks": checks,
            "human_followups": ["Consent gating is not in an export: have it tested on the pages before sign-off"]}


def reconciliation(ds: E.Dataset, came_in: str, inputs: dict[str, Any]) -> dict[str, Any]:
    tolerance = number(inputs.get("tolerance_pct"))
    tolerance = TOLERANCE_PCT if tolerance is None or tolerance < 0 else tolerance
    other = []
    for rec in records(inputs.get("evidence")) if came_in != "evidence" else []:
        name, value = first(rec, NAMES), number(first(rec, VALUES))
        if name is not None and value is not None:
            other.append((str(name).strip(), value))
    rows, issues = [], []
    if other:
        for name, value in other:
            col = ds.column_for(name)
            if col is None:
                rows.append({"name": name, "column": None, "definition": None, "source": ds.name, "export": None, "other": tidy(value), "delta_pct": None, "status": "fail"})
                issues.append(f"{name}: not a column of the export, so it cannot be reconciled")
                continue
            mine = round(sum(ds.numbers(col)), 2)
            delta = round((mine - value) / value * 100, 2) if value else None
            status = "pass" if (delta is not None and abs(delta) <= tolerance) or (not value and not mine) else "warn"
            rows.append({"name": ds.label(col), "column": col, "definition": f"the sum of {col} over the export", "source": ds.name, "export": tidy(mine), "other": tidy(value),
                         "delta_pct": delta, "status": status})
            if status != "pass":
                issues.append(f"{ds.label(col)}: the export has {tidy(mine):,}, the second source {tidy(value):,}" + (f" ({delta:+}%)" if delta is not None else ""))
        verdict = "validated" if not issues else "validated_with_issues"
    else:
        rows = [{"name": ds.label(c), "column": c, "definition": f"the sum of {c} over the export", "source": ds.name, "export": tidy(round(sum(ds.numbers(c)), 2)),
                 "other": None, "delta_pct": None, "status": "info"} for c in ds.best_kpis()]
        verdict = "not_reconciled"
        issues.append("No second source was given, so nothing is reconciled: pass its figures in `evidence` beside the `dataset`, as records with `kpi` and `value`")
    doc = {"verdict": verdict, "kpis": rows, "issues": issues, "simulated": False, "reconciled_suites": report_suites(ds),
           "reconciliation": {"tolerance_pct": tolerance, "compared": len(other), "within": sum(1 for r in rows if r["status"] == "pass"),
                              "outside": sum(1 for r in rows if r["status"] in ("warn", "fail"))},
           "inputs": {"export": source(ds, came_in), "period": period_of(ds), "second_source": "the figures given as evidence" if other else None}}
    checks = [{"rule": "reconciliation", "status": "info" if not other else "pass" if not issues else "warn",
               "message": issues[0] if not other else f"{doc['reconciliation']['within']} of {len(other)} KPIs within {tolerance}% of the second source"}]
    return {"summary": f"{verdict.replace('_', ' ')}: " + (f"{doc['reconciliation']['within']} of {len(other)} KPIs within {tolerance}% of the second source" if other else
                                                         f"{len(rows)} KPI totals from {ds.name}, and no second source to hold them against"),
            "result": {"verdict": verdict, "issues": len(issues) if other else 0, "compared": len(other), "tolerance_pct": tolerance, **FACTORY},
            "artifacts": [{"type": "analytics_validation", "name": f"Analytics validation: {ds.name}", "content": doc}], "checks": checks,
            "human_followups": ["Business sign-off of the validated figures is a person's decision"]}


def page_column(ds: E.Dataset) -> str | None:
    for c in ds.columns:
        if c.lower() in PAGE_COLUMNS or ds.label(c).lower() in PAGE_COLUMNS:
            return c
    return None


def tracking(ds: E.Dataset, came_in: str, inputs: dict[str, Any]) -> dict[str, Any]:
    col = page_column(ds)
    live = ds.events + ds.metrics
    seen_on: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    hits: dict[str, int] = defaultdict(int)
    anywhere: dict[str, float] = defaultdict(float)
    for r in ds.rows:
        page = r.get(col) if col else None
        for c in live:
            v = E._num(r.get(c))
            if v:
                anywhere[c] += v
                if page not in (None, "", "N/A"):
                    seen_on[page][c] += v
        if page not in (None, "", "N/A"):
            hits[page] += 1
    want_page: dict[str, list[str]] = defaultdict(list)
    want_site: list[str] = []
    for rec in records(inputs.get("evidence")) if came_in != "evidence" else []:
        name, page = first(rec, NAMES), first(rec, PAGES)
        if name is None or rec.get("expected") is False:
            continue
        (want_page[str(page).strip()] if page is not None else want_site).append(str(name).strip())
    expected_pairs = found_pairs = 0
    pages, anomalies = [], []
    listed = list(want_page) + [p for p in sorted(hits, key=lambda p: -hits[p]) if p not in want_page][:max(0, TOP_PAGES - len(want_page))]
    for page in listed:
        seen = sorted(seen_on.get(page, {}))
        wanted = want_page.get(page, [])
        missing = [w for w in wanted if (ds.column_for(w) or w) not in seen]
        expected_pairs += len(wanted)
        found_pairs += len(wanted) - len(missing)
        status = "info" if not wanted else "pass" if not missing else "fail"
        if page not in hits and wanted:
            anomalies.append({"page": page, "detail": "expected in the specification and not a page of the export"})
        elif missing:
            anomalies.append({"page": page, "detail": f"expected and not seen: {', '.join(missing)}"})
        pages.append({"path": page, "locale": None, "rows": hits.get(page, 0), "events_expected": wanted, "events_seen": seen, "status": status, "missing": missing})
    site_missing = [w for w in want_site if not anywhere.get(ds.column_for(w) or w)]
    expected_pairs += len(want_site)
    found_pairs += len(want_site) - len(site_missing)
    for w in site_missing:
        anomalies.append({"page": None, "detail": f"{w} is expected on the site and is seen on no row of the export"})
    coverage = round(found_pairs / expected_pairs * 100, 1) if expected_pairs else None
    doc = {"source": source(ds, came_in), "page_column": col, "pages": pages, "pages_in_export": len(hits), "events_in_spec": expected_pairs, "coverage_pct": coverage,
           "anomalies": anomalies, "consent_status": None}
    checks = [{"rule": "coverage of the specification", "status": "info" if coverage is None else "pass" if coverage == 100 else "fail",
               "message": ("No expected events were given, so there is no coverage figure: pass them in `evidence` beside the `dataset`, as records with `page` and `event`."
                           if coverage is None else f"{found_pairs} of {expected_pairs} expected events seen ({coverage}%)")},
              unsaid("whether a hit was sent with consent")]
    if not col:
        checks.append({"rule": "page column", "status": "warn", "message": "The export has no page column (Page Name, page, url, path), so events are reviewed for the "
                                                                          "site as a whole and not page by page."})
    return {"summary": (f"Tracking reviewed in {ds.name}: {found_pairs} of {expected_pairs} expected events seen ({coverage}%)" if coverage is not None else
                        f"Tracking reviewed in {ds.name}: {len(pages)} page(s) with the events seen on each; no specification to hold them against"),
            "result": {"coverage_pct": coverage, "gaps": expected_pairs - found_pairs, "pages": len(pages), **FACTORY},
            "artifacts": [{"type": "tracking_review", "name": f"Tracking review: {ds.name}", "content": doc}], "checks": checks,
            "human_followups": ["Go-live sign-off of tracking is a person's decision; consent is tested on the pages, not read from an export"]}


# ------------------------------------------------------------------------------------------------ the engines' own
def asked(ds: E.Dataset, inputs: dict[str, Any], ctx: Any) -> dict[str, Any]:
    q = str(inputs.get("question") or inputs.get("request") or "").strip()
    if not q:
        raise ValueError("ask a question in `question`")
    out = E.ask(ds, q, replace(ctx, prompts_of="is_analytics_chat"))   # IntelliSight's own two prompts, on this run's meter
    drawn = (out.get("computed") or {}).get("chart") or out.get("chart")   # the engine's own chart of what it computed; the model's only where there is none
    return {"summary": out["answer_markdown"].split("\n")[0][:300], "result": {**out, "charts": [drawn] if drawn else []},
            "artifacts": [{"type": "chart", "name": drawn.get("title") or "chart", "content": drawn}] if drawn else []}


def recommended(ds: E.Dataset, inputs: dict[str, Any], ctx: Any) -> dict[str, Any]:
    analysis = analysed(ds, grain_of(inputs))
    rec = E.recommend(analysis, replace(ctx, prompts_of="is_recommendations"))
    n, wrote = len(rec["recommendations"]), rec["method"] == "model"
    span = f"{analysis['period']['from']} to {analysis['period']['to']}" if analysis["period"]["from"] else "the export"
    return {"summary": f"{n} recommendation(s) written from the computed facts of {span}" if wrote else
                       f"{n} computed fact(s) of {span} to act on; no model is connected, so none carries advice yet",
            "result": {"recommendations": rec["recommendations"], "method": rec["method"],
                       "based_on": {"period": analysis["period"], "rows": analysis["rows"], "kpis": [k["label"] for k in analysis["kpis"]]}},
            "artifacts": [{"type": "recommendations", "name": "Prioritised recommendations", "content": rec["recommendations"]}],
            "human_followups": [] if wrote else ["Connect a model: without one the items carry the computed facts, not advice"],
            "basis": "authored" if wrote else "calculated"}   # the model words the advice; without one, the items are the engine's own figures


SERVED = {"analytics_baseline": baseline, "build_reporting": reporting, "analytics_implementation_review": implementation,
          "event_validation": validation, "analytics_validation": reconciliation, "tracking_review": tracking}


def run(action: str, inputs: dict[str, Any], ctx: Any) -> dict[str, Any] | None:
    """The coded runner of the SDLC Factory's IntelliSight agent (config/quality/sdlc_factory.yaml: `code`). None when the
    call carries no export: the pack runtime then serves the action as it serves an agent with no code.

    With an export, a figure is computed or it is not given. The pack runtime lets a model stand in for an agent's code that
    breaks; here that would be a model's reading of the file in place of a calculation on it, so anything that goes wrong
    past this point (the engine on an export it cannot read, the model step of `ask` or `recommend` not coming back) is
    raised as a ValueError: the step fails with that sentence and nothing is modelled in its place."""
    ds, came_in = dataset_of(inputs, ctx)
    if ds is None:
        if action in OWN:
            raise ValueError("IntelliSight answers from an analytics export: attach it as `dataset` (CSV), or name a bundled sample in `dataset_name` (xperion)")
        return None
    if action not in OWN and action not in SERVED:
        return None
    try:
        if action == "ask":
            return {"basis": "calculated", **asked(ds, inputs, ctx)}
        if action == "recommend":
            return recommended(ds, inputs, ctx)
        return {"basis": "calculated", **SERVED[action](ds, came_in, inputs)}
    except ValueError:
        raise
    except Exception as exc:
        why = " ".join(str(exc).split())[:200]
        raise ValueError(f"IntelliSight could not finish {action.replace('_', ' ')} on {ds.name} ({type(exc).__name__}{': ' + why if why else ''}). "
                         f"Nothing was modelled in its place: with an export, a figure is computed or it is not given.") from exc
