"""The SDLC Factory's IntelliSight agent, served by IntelliSight's own engines (caf.accelerators.intellisight_sdlc).

  - given an analytics export, each of its actions is computed in code on every row (checked against an independent sum of
    the file); no model is called, and the report it builds is a report, not a dry run
  - what an export is held against comes in `evidence`: the events expected, a second source's figures, a tracking specification
  - an export comes as CSV text, as a bundled sample or as `evidence`; evidence that is no export is never computed on
  - without an export the agent is served as it was: it refuses a request alone, reports only what it was handed, dry-runs
  - `ask` and `recommend` are IntelliSight's own, on its own prompts and model routing; when their model step fails, or the
    engine does, the step fails and no model's reading of the file stands in
  - what an export does not say stays unsaid: without dates there is no period and no trend, an impossible rate is flagged
  - a pack's quality file can put an engine under a generated agent: its code, the actions it adds, what to ask it
  - a flow hands the export to its IntelliSight steps, and the portal draws the series a result carries
"""
from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from dataclasses import replace

import pytest

from test_runs import ADMIN, shop_client  # noqa: E402,F401  (the API fixture)

AGENT = "sdlc_intellisight"
SAMPLE = "sample_data/intellisight/xperion_adobe_analytics_sample.csv"
SIX = ("analytics_baseline", "build_reporting", "analytics_implementation_review", "event_validation", "analytics_validation", "tracking_review")
PLAN = {"metrics": ["Booking Revenue"], "dimension": "Device Type", "grain": "none", "filters": {}, "top": 5, "compare_years": False, "chart": "doughnut", "note": ""}
ANSWER = {"answer_markdown": "**Mobile** brought the most.\n\nDesktop was close behind.", "chart": None, "follow_ups": ["And by cabin?", "By channel?", "By month?", "A fourth"]}
RECS = {"recommendations": [{"title": "Fix the mobile checkout", "priority": "urgent", "insight": "Mobile carts are abandoned most.", "recommendation": "Shorten it.", "metric": "cart abandonment"}]}


class Model:
    """A model that answers each call with the next reply of its list (an exception is raised), in the shape asked for,
    and keeps what it was shown. With no replies, any call fails the test: the work was meant to be code's."""

    provider = "fake"
    offline = False
    tracer = None

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def model_for(self, tier: str) -> str:
        return f"fake-{tier}"

    def describe(self) -> dict:
        return {"provider": "fake", "offline": False, "models": {}}

    def _next(self, shown: dict):
        self.calls.append(shown)
        assert self.replies, f"the model was called and should not have been: {shown['system'][:80]}"
        reply = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def complete(self, prompt: str, *, system: str | None = None, tier: str = "balanced", images=None, meter=None, effort=None, **_) -> str:
        return json.dumps(self._next({"prompt": prompt, "system": system or "", "tier": tier, "schema": None}))

    def structured(self, prompt: str, schema, *, system: str | None = None, tier: str = "balanced", images=None, retries: int = 1, meter=None, effort=None, **_):
        return schema.model_validate(self._next({"prompt": prompt, "system": system or "", "tier": tier, "schema": schema.__name__}))


def run(inputs: dict, *, llm=None, flow_steps: int = 1, upstream: dict | None = None, customer: str | None = None):
    """(the result, its output as a dict) of one run of the agent."""
    from caf.core import RunContext, get_agent

    ctx = RunContext.create(llm=llm, options={"customer_id": customer} if customer else None)
    result = get_agent(AGENT).run(inputs, ctx, upstream=upstream, options={"flow_steps": flow_steps})
    out = result.output.model_dump() if hasattr(result.output, "model_dump") else (result.output or {})
    return result, out


def reasons(result) -> str:
    return " ".join((result.provenance or {}).get("degraded_reasons") or [])


@pytest.fixture()
def sample(packs):
    from caf.config import get_settings

    path = get_settings().home / SAMPLE
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return path.read_text(encoding="utf-8"), rows


def total(rows: list[dict], column: str, **where: str) -> float:
    return round(sum(float(r[column] or 0) for r in rows if all(r[k] == v for k, v in where.items())), 2)


# ------------------------------------------------------------------------------------------------ computed, on every row
def test_given_an_export_every_action_is_computed_in_code_and_no_model_is_called(packs):
    for action in SIX:
        model = Model()   # connected, and never to be called
        r, out = run({"action": action, "dataset_name": "xperion"}, llm=model)
        assert r.status == "ok" and out["runner"] == "code" and model.calls == [], (action, r.error)
        assert r.provenance["basis"] == "calculated" and r.provenance["evidence"] == ["dataset_name"] and not reasons(r), action
        assert out["dry_run"] is False and out["artifacts"] and "xperion sample" in r.summary, action
        assert all(out["result"][k] == [] for k in ("held_to", "knowledge_applied", "lessons_applied")), action   # the factory's own knowledge is not on this layer
    # the action that builds a report is declared as acting on a platform, and without an export it stays a dry run
    declared = {a["id"]: a["basis"] for a in __import__("caf.core", fromlist=["get_agent"]).get_agent(AGENT).spec.actions}
    assert declared["build_reporting"] == "executed" and [declared[a] for a in SIX if a != "build_reporting"] == ["measured"] * 5


def test_the_baseline_is_the_export_summed_row_by_row(sample):
    _, rows = sample
    r, out = run({"dataset_name": "xperion"})
    res = out["result"]
    kpis = {k["column"]: k for k in res["kpis"]}
    assert res["rows"] == len(rows) == 1800 and res["columns"] == 79 and res["report_suite"] == "xperion-prod" and res["industry"] == "Airlines & Travel"
    for column in ("event1", "event2", "event9"):
        assert kpis[column]["total"] == pytest.approx(total(rows, column), abs=0.01)
        assert sum(res["series"][column]["values"]) == pytest.approx(total(rows, column), abs=0.05) and len(res["series"][column]["labels"]) == 24
    y23, y24 = (sum(float(x["event9"] or 0) for x in rows if x["Date"].startswith(y)) for y in ("2023", "2024"))
    assert kpis["event9"]["yoy_pct"] == pytest.approx((y24 - y23) / y23 * 100, abs=0.05) and res["period"] == {"from": "2023-01-01", "to": "2024-12-31", "year1": "2023", "year2": "2024"}
    # one line per KPI, one ranked bar chart per key dimension: the dashboard IntelliSight opens with
    # what IntelliSight's own KPI card says: the average per month, the total it is of, the latest month against the one before
    monthly = defaultdict(float)
    for x in rows:
        monthly[x["Date"][:7]] += float(x["event1"] or 0)
    months = sorted(monthly)
    card = {k: kpis["event1"][k] for k in ("periods", "per_period", "last_period", "last_total", "previous_period", "previous_total", "period_change_pct")}
    assert card == {"periods": 24, "per_period": round(total(rows, "event1") / 24, 2), "last_period": "2024-12", "last_total": monthly["2024-12"], "previous_period": "2024-11",
                    "previous_total": monthly["2024-11"], "period_change_pct": round((monthly["2024-12"] - monthly["2024-11"]) / monthly["2024-11"] * 100, 1)} and months[-1] == "2024-12"
    # one line per KPI; the panels by rows IntelliSight's own dashboard has; one ranked bar chart per key dimension, by revenue
    lines, bars = [c for c in res["charts"] if c["type"] == "line"], [c for c in res["charts"] if c["type"] == "bar"]
    assert [c["title"] for c in lines][:2] == ["Page Views by month", "Visits by month"] and len(lines) == 6 and len(bars) == 8
    assert [c["title"] for c in bars[:3]] == ["Top Marketing Channel", "Top Routes", "Top Origin Airports (eVar15)"] and all(c["datasets"][0]["label"] == "rows" for c in bars[:3])

    def counts(column: str, top: int, shape: str = "") -> list[tuple[str, int]]:
        seen: dict[str, int] = {}
        for x in rows:
            if x[column] and (not shape or re.match(shape, x[column])):
                seen[x[column]] = seen.get(x[column], 0) + 1
        return sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:top]

    route = next(c for c in rows[0] if re.match(r"^[A-Z]{3}-[A-Z]{3}$", rows[0][c] or ""))
    assert list(zip(bars[0]["labels"], bars[0]["datasets"][0]["data"])) == counts("eVar4", 12) and list(zip(bars[1]["labels"], bars[1]["datasets"][0]["data"])) == counts(route, 12)
    assert list(zip(bars[2]["labels"], bars[2]["datasets"][0]["data"])) == counts("eVar15", 10, r"^[A-Z]{3}$") and len(bars[2]["labels"]) == 10
    assert lines[0]["datasets"][0]["data"] == res["series"]["event1"]["values"] and lines[0]["labels"][0] == "2023-01"
    device = next(c for c in bars if c["title"] == "Booking Revenue by Device Type (eVar5)")
    by_device = defaultdict(float)
    for x in rows:
        by_device[x["eVar5"]] += float(x["event9"] or 0)
    assert dict(zip(device["labels"], device["datasets"][0]["data"])) == pytest.approx({k: round(v, 2) for k, v in by_device.items()}, abs=0.01)
    assert device["datasets"][0]["data"] == sorted(device["datasets"][0]["data"], reverse=True)
    report = out["artifacts"][0]
    assert report["type"] == "research_report" and "every figure is computed on every row" in report["content"]["analytics_baseline"]["source"]
    assert report["content"]["insights"][0].startswith("Page Views: 389,202 from 2023-01-01 to 2024-12-31; 2023 ") and report["content"]["competitors"] == []
    assert {c.rule: c.status for c in r.checks} == {"time column found": "pass", "events carry data": "pass", "two years to compare": "pass"}
    assert "Page Views 389,202 (-12.5% 2023 to 2024)" in r.summary


def test_a_report_is_built_from_the_fields_asked_for_and_is_not_a_dry_run(sample):
    _, rows = sample
    r, out = run({"action": "build_reporting", "dataset_name": "xperion", "fields": ["Marketing Channel", "event9", "nope"], "filters": {"eVar5": "Mobile"}, "grain": "yearly"})
    res = out["result"]
    mobile = [x for x in rows if x["eVar5"] == "Mobile"]
    assert r.status == "ok" and out["dry_run"] is False and r.provenance["basis"] == "calculated"
    assert res["rows_in_scope"] == len(mobile) and res["rows_total"] == len(rows) and res["grain"] == "yearly" and res["dashboard_url"] is None
    assert [(p["field"], p.get("kind"), p.get("error")) for p in res["panels"]] == [("eVar4", "breakdown", None), ("event9", "series", None), ("nope", None, "no such column")]
    series = res["panels"][1]
    assert series["chart"]["labels"] == ["2023", "2024"] and series["total"] == pytest.approx(total(mobile, "event9"), abs=0.01)
    assert sum(series["chart"]["datasets"][0]["data"]) == pytest.approx(series["total"], abs=0.02) and res["panels"][0]["chart"]["datasets"][0]["label"] == "rows"
    assert res["kpi_definitions"] == [{"name": "Booking Revenue", "column": "event9", "definition": "the sum of event9 per year", "total": series["total"]}]
    assert [c["type"] for c in res["charts"]] == ["bar", "line"] and res["kpis"] == 1
    checks = {c.rule: (c.status, c.message) for c in r.checks}
    assert checks["fields asked for"] == ("warn", "not columns of the export: nope") and "Nothing was created or changed in a BI tool" in checks["built on this layer"][1]
    assert out["artifacts"][0]["type"] == "report" and out["artifacts"][0]["content"]["owners"] == [] and len(out["human_followups"]) == 2
    # with no fields: the dashboard's KPIs and breakdowns, each with its chart
    r, out = run({"action": "build_reporting", "dataset_name": "xperion"})
    assert out["result"]["kpis"] == 6 and len(out["result"]["charts"]) == 14 and [p["kind"] for p in out["result"]["panels"]].count("breakdown") == 8
    assert [p["label"] for p in out["result"]["panels"]][6:9] == ["Top Marketing Channel", "Top Routes", "Top Origin Airports (eVar15)"] and out["result"]["panels"][6]["rows"][0] == {"value": "Direct", "rows": 332}
    assert out["result"]["rows_in_scope"] == len(rows) and "6 KPI(s), 14 chart(s), on 1,800 of 1,800 rows" in r.summary


# ------------------------------------------------------------------------------------------------ held against what was expected
def test_events_are_held_against_what_was_expected_of_them(sample):
    _, rows = sample
    expected = [{"event": "event7", "expected": 1000}, {"event": "Booking Revenue", "expected": True}, {"event": "event13", "expected": 10 ** 9},
                {"event": "form_submit", "expected": True}, {"event": "event99", "expected": False}, {"event": "EVENT7", "expected": 1}]   # (a second line for one event is dropped)
    r, out = run({"action": "event_validation", "dataset_name": "xperion", "evidence": expected})
    doc = out["artifacts"][0]["content"]
    got = {e["name"]: (e["column"], e["received"], e["status"], e["notes"]) for e in doc["events"]}
    assert got == {"event7": ("event7", total(rows, "event7"), "warn", "fewer than expected"),
                   "Booking Revenue": ("event9", total(rows, "event9"), "pass", "received"),
                   "event13": ("event13", total(rows, "event13"), "warn", "fewer than expected"),
                   "form_submit": (None, None, "fail", "not a column of the export"),
                   "event99": (None, None, "pass", "none expected, and it is not a column of the export")}
    assert out["result"] | {"held_to": []} == {"events": 5, "pass": 2, "warn": 2, "fail": 1, "held_to": [], "knowledge_applied": [], "lessons_applied": []}
    assert doc["simulated"] is False and doc["environment"] is None and all(e["consent_gated"] is None for e in doc["events"])   # an export does not say
    assert {c.rule: c.status for c in r.checks} == {"expected against received": "fail", "what an export does not say": "info"}
    assert r.provenance["evidence"] == ["dataset_name", "evidence"] and "2 pass, 2 warn, 1 fail" in r.summary
    # the review of the implementation marks what is expected and missing; with nothing expected, nothing is called missing
    r, out = run({"action": "analytics_implementation_review", "dataset_name": "xperion", "evidence": expected})
    assert out["result"]["by_kind"] == {"missing": 1} and out["artifacts"][0]["content"]["anomalies"][0]["item"] == "form_submit"
    r, out = run({"action": "analytics_implementation_review", "dataset_name": "xperion"})
    review = out["artifacts"][0]["content"]
    assert out["result"] | {"held_to": []} == {"events": 50, "variables": 23, "anomalies": 0, "by_kind": {}, "held_to": [], "knowledge_applied": [], "lessons_applied": []}
    assert review["events_reviewed"][0] == {"name": "event1", "label": "Page Views", "status": "implemented", "total": 389202, "rows_with_data": 1800,
                                            "first_month": "2023-01", "last_month": "2024-12", "notes": ""}
    assert review["evars"][0]["label"] == "Page Name" and review["evars"][0]["filled_pct"] == 100.0 and review["report_suites"] == ["xperion-prod"]
    assert "specification" in {c.rule for c in r.checks}
    # no expectation given: what was received, and no verdict on any of it
    r, out = run({"action": "event_validation", "dataset_name": "xperion"})
    assert {e["status"] for e in out["artifacts"][0]["content"]["events"]} == {"info"} and out["result"]["pass"] == out["result"]["fail"] == 0


def test_an_event_that_stops_or_never_carries_a_value_is_found():
    from caf.accelerators import intellisight as E
    from caf.accelerators import intellisight_sdlc as S

    lines = ["Date,event1,event2,event3,eVar1,eVar2,prop1"] + [f"2025-{m:02d}-01,{10 * m},{5 if m <= 4 else ''},,/home,{'a' if m > 2 else ''}," for m in range(1, 9)]
    out = S.implementation(E.parse_csv("\n".join(lines) + "\n", name="the export"), "dataset", {})
    review = out["artifacts"][0]["content"]
    assert {(a["kind"], a["item"]) for a in review["anomalies"]} == {("stopped", "event2"), ("no_data", "event3"), ("single_value", "eVar1"), ("single_value", "eVar2"), ("empty_variable", "prop1")}
    by = {e["name"]: e for e in review["events_reviewed"]}
    assert by["event2"]["status"] == "stopped" and by["event2"]["notes"] == "no value after 2025-04; the export runs to 2025-08" and by["event3"]["status"] == "no_data"
    assert by["event1"] == {"name": "event1", "label": "Page Views", "status": "implemented", "total": 360, "rows_with_data": 8, "first_month": "2025-01", "last_month": "2025-08", "notes": ""}
    assert out["result"]["by_kind"] == {"empty_variable": 1, "no_data": 1, "single_value": 2, "stopped": 1} and len(review["recommendations"]) == 5
    assert {c["rule"]: c["status"] for c in out["checks"]}["events carry data"] == "warn"


def test_kpi_totals_are_reconciled_against_a_second_source(sample):
    _, rows = sample
    pv, visits, revenue = (total(rows, c) for c in ("event1", "event2", "event9"))
    second = [{"kpi": "Page Views", "value": pv}, {"KPI": "Visits", "Value": f"{round(visits * 1.004):,}"}, {"metric": "Booking Revenue", "total": round(revenue * 0.9, 2)}, {"kpi": "Registrations", "value": 12}]
    r, out = run({"action": "analytics_validation", "dataset_name": "xperion", "evidence": second})
    doc = out["artifacts"][0]["content"]
    assert [(k["name"], k["status"]) for k in doc["kpis"]] == [("Page Views", "pass"), ("Visits", "pass"), ("Booking Revenue", "warn"), ("Registrations", "fail")]
    assert doc["kpis"][0]["delta_pct"] == 0.0 and doc["kpis"][1]["delta_pct"] == pytest.approx(-0.4, abs=0.05) and doc["kpis"][2]["delta_pct"] == pytest.approx(11.11, abs=0.01)
    assert doc["verdict"] == "validated_with_issues" and len(doc["issues"]) == 2 and doc["issues"][1] == "Registrations: not a column of the export, so it cannot be reconciled"
    assert doc["reconciliation"] == {"tolerance_pct": 1.0, "compared": 4, "within": 2, "outside": 2} and doc["simulated"] is False and doc["reconciled_suites"] == ["xperion-prod"]
    assert "2 of 4 KPIs within 1.0% of the second source" in r.summary and out["result"]["verdict"] == "validated_with_issues"
    # a wider tolerance is the caller's to give; a figure that matches needs none
    r, out = run({"action": "analytics_validation", "dataset_name": "xperion", "evidence": second[:3], "tolerance_pct": 15})
    assert out["artifacts"][0]["content"]["verdict"] == "validated" and out["result"]["issues"] == 0
    # no second source: the export's totals, and no claim that anything was reconciled
    r, out = run({"action": "analytics_validation", "dataset_name": "xperion"})
    doc = out["artifacts"][0]["content"]
    assert doc["verdict"] == "not_reconciled" and {k["status"] for k in doc["kpis"]} == {"info"} and doc["inputs"]["second_source"] is None and out["result"]["compared"] == 0
    assert r.summary.startswith("not reconciled: 6 KPI totals") and {c.status for c in r.checks} == {"info"}


def test_tracking_is_reviewed_page_by_page_against_a_specification(sample):
    _, rows = sample
    busiest = max({x["eVar1"] for x in rows}, key=lambda p: (sum(1 for x in rows if x["eVar1"] == p), p))
    seen_there = {c for c in rows[0] if c.startswith("event") and any(float(x[c] or 0) for x in rows if x["eVar1"] == busiest)}
    absent = next(c for c in sorted(rows[0]) if c.startswith("event") and c not in seen_there)
    spec = [{"page": busiest, "event": "event1"}, {"page": busiest, "event": absent}, {"page": busiest, "event": "form_submit"}, {"page": "/not/a/page", "event": "event1"},
            {"event": "event2"}, {"event": "video_play"}, {"page": busiest, "event": "event3", "expected": False}]
    r, out = run({"action": "tracking_review", "dataset_name": "xperion", "evidence": spec})
    doc = out["artifacts"][0]["content"]
    first = doc["pages"][0]
    assert doc["page_column"] == "eVar1" and doc["pages_in_export"] == len({x["eVar1"] for x in rows}) and doc["consent_status"] is None
    assert first["path"] == busiest and first["status"] == "fail" and first["missing"] == [absent, "form_submit"] and set(first["events_seen"]) == seen_there
    assert first["rows"] == sum(1 for x in rows if x["eVar1"] == busiest) and doc["pages"][1]["path"] == "/not/a/page" and doc["pages"][1]["rows"] == 0
    assert out["result"] | {"held_to": []} == {"coverage_pct": 33.3, "gaps": 4, "pages": 25, "held_to": [], "knowledge_applied": [], "lessons_applied": []}
    assert [a["detail"] for a in doc["anomalies"]] == [f"expected and not seen: {absent}, form_submit", "expected in the specification and not a page of the export",
                                                       "video_play is expected on the site and is seen on no row of the export"]
    assert {c.rule: c.status for c in r.checks}["coverage of the specification"] == "fail" and "2 of 6 expected events seen (33.3%)" in r.summary
    r, out = run({"action": "tracking_review", "dataset_name": "xperion"})   # nothing to hold it against: no coverage figure
    assert out["result"]["coverage_pct"] is None and out["result"]["gaps"] == 0 and {p["status"] for p in out["artifacts"][0]["content"]["pages"]} == {"info"}


# ------------------------------------------------------------------------------------------------ how the export comes in
def test_an_export_comes_as_text_as_a_sample_or_as_evidence(sample):
    text, _ = sample
    named = run({"dataset_name": "xperion"})[1]["result"]
    r, out = run({"dataset": text})
    assert r.status == "ok" and out["runner"] == "code" and r.provenance["evidence"] == ["dataset"] and r.summary.startswith("Baseline from the export: 6 KPIs")
    assert all(out["result"][k] == named[k] for k in ("kpis", "series", "breakdowns", "funnel", "rates", "rows", "report_suites"))
    # the export itself wins over a sample's name left beside it (the form starts with one), and is not called by that name
    r, out = run({"dataset": "Date,Visits\n2025-01-01,3\n2025-02-01,4\n", "dataset_name": "xperion"})
    assert r.summary.startswith("Baseline from the export: 1 KPIs over 2025-01-01 to 2025-02-01; Visits 7") and out["result"]["rows"] == 2 and out["result"]["dataset"] == "the export"
    # handed over as evidence (the portal reads a CSV there into records): recognised for what it is, and said so
    r, out = run({"evidence": text})
    assert r.status == "ok" and out["runner"] == "code" and r.provenance["evidence"] == ["evidence"] and r.provenance["basis"] == "calculated"
    assert r.summary.startswith("Baseline from the export given as evidence: 6 KPIs") and all(out["result"][k] == named[k] for k in ("kpis", "series", "breakdowns", "rows"))
    assert out["artifacts"][0]["content"]["analytics_baseline"]["source"].startswith("IntelliSight's engines on the export given as evidence (1,800 rows, 79 columns);")
    # an export that cannot be read fails with the reason, and nothing is modelled in its place
    for bad, why in (({"dataset_name": "nope"}, "no bundled dataset called 'nope'; the samples are: xperion"), ({"dataset": "just one line, with a comma"}, "the export has a header but no rows")):
        model = Model()
        r, out = run({**bad, "request": "Baseline it."}, llm=model)
        assert r.status == "error" and r.error == why and model.calls == []


def test_evidence_that_is_not_an_export_is_never_computed_on(packs):
    from caf.accelerators import intellisight_sdlc as S

    not_exports = {"the events expected": [{"event": "event1", "expected": True, "date": "2025-01-01"}, {"event": "event2", "expected": 5, "date": "2025-01-02"}],
                   "a second source, one line per KPI": [{"kpi": "Visits", "value": 10, "date": "2025-01-01"}, {"kpi": "Orders", "value": 2, "date": "2025-01-01"}],
                   "the events expected, with what was seen of each": [{"date": "2025-01-01", "event": "page_view", "expected": True, "page views": 18420},
                                                                       {"date": "2025-01-02", "event": "form_submit", "expected": True, "page views": 0}],
                   "a second source, with its sessions": [{"date": "2025-01-01", "kpi": "Visits", "value": 10, "sessions": 9}, {"date": "2025-01-01", "kpi": "Orders", "value": 2, "sessions": 9}],
                   "a test report": [{"date": "2025-01-01", "passed": 10, "failed": 1}, {"date": "2025-01-02", "passed": 11, "failed": 0}],
                   "a crawl": [{"url": "/a", "status": 200, "fetched_at": "2025-01-01"}, {"url": "/b", "status": 404, "fetched_at": "2025-01-01"}],
                   "one record": [{"Date": "2025-01-01", "Visits": 3}], "text": "Date,Visits\n2025-01-01,3\n2025-01-02,4", "nothing": None, "a list of words": ["Date", "Visits"]}
    for name, value in not_exports.items():
        assert S.export_in(value) is None, name
    plain = S.export_in([{"Date": "2025-01-01", "Visits": 3, "Page": "/a"}, {"Date": "2025-02-01", "Visits": None, "Page": "/b"}])
    adobe = S.export_in([{"Date": "2025-01-01", "event1": 3, "eVar4": "x"}, {"Date": "2025-02-01", "event1": 5, "eVar4": "y"}])
    assert (plain.name, len(plain.rows), plain.metrics, plain.rows[1]["Visits"]) == ("the export given as evidence", 2, ["Visits"], "") and adobe.events == ["event1"]
    # so a test report handed to a release flow's IntelliSight step is the model's to report from, as it was: not a baseline of test counts
    model = Model({"summary": "Reported from the evidence.", "result": {"note": "what the report says"}, "artifacts": []})
    r, out = run({"request": "Baseline the analytics.", "evidence": not_exports["a test report"]}, llm=model)
    assert out["runner"] == "model" and r.provenance["basis"] == "measured" and len(model.calls) == 1 and model.calls[0]["schema"] is None
    assert '"passed": 10' in model.calls[0]["prompt"] and out["result"] == {"note": "what the report says"}


# ------------------------------------------------------------------------------------------------ without an export: as it was
def test_without_an_export_it_is_served_as_it_was(packs):
    request = "An events hub release: the event pages on a CMS-driven site; go-live in six weeks."
    handed = [{"page": "/events/", "event": "page_view", "expected": True, "fired": True, "hits_7d": 18420}, {"page": "/events/register", "event": "form_submit", "expected": True, "fired": False, "hits_7d": 0}]
    r, out = run({"action": "analytics_baseline"})
    assert r.status == "error" and r.error.startswith("IntelliSight was given nothing to work on.") and "dataset, dataset_name, question" in r.error
    # a request alone: it reports what a system observed, and makes no measurement up; a connected model changes nothing
    for llm in (None, Model()):
        for action in ("analytics_baseline", "event_validation", "tracking_review"):
            r, out = run({"action": action, "request": request}, llm=llm)
            assert r.status == "error" and "on a request alone" in r.error and "Pass that output in `dataset` or `dataset_name` or `evidence`" in r.error, action
    # the report it would build on a platform is a plan, and says so
    r, out = run({"action": "build_reporting", "request": request})
    assert r.status == "degraded" and out["runner"] == "twin" and out["dry_run"] is True and r.provenance["basis"] == "executed" and "dry run: Build reporting" in reasons(r)
    reply = {"summary": "Reported from what was handed over.", "result": {"note": "from the evidence"}, "artifacts": []}
    model = Model(reply)
    r, out = run({"action": "build_reporting", "request": request, "evidence": handed}, llm=model)
    assert out["runner"] == "model" and out["dry_run"] is True and len(model.calls) == 1
    # measurements handed to it: the model reports from them, and the result says what it rests on
    model = Model(reply)
    r, out = run({"action": "event_validation", "request": request, "evidence": handed}, llm=model)
    assert r.status == "ok" and out["runner"] == "model" and r.provenance["basis"] == "measured" and r.provenance["evidence"] == ["evidence"]
    assert "/events/register" in model.calls[0]["prompt"] and "IntelliSight" in model.calls[0]["system"]
    # inside a flow a step is not refused for want of data; what it writes is marked as not measured
    model = Model(reply)
    r, out = run({"action": "analytics_baseline", "request": request}, llm=model, flow_steps=5)
    assert r.status == "degraded" and out["runner"] == "model" and "not measured: Analytics baseline" in reasons(r) and "pass dataset or dataset_name or evidence" in reasons(r)
    # the engines' own two actions have nothing to model without the data, alone or in a flow
    for action in ("ask", "recommend"):
        for steps in (1, 5):
            model = Model()
            r, out = run({"action": action, "request": request}, llm=model, flow_steps=steps)
            assert r.status == "error" and r.error.startswith("IntelliSight answers from an analytics export: attach it as `dataset`") and model.calls == []


def test_an_earlier_step_of_the_run_can_have_kept_the_dataset(packs):
    from caf.core import RunContext, get_agent

    ctx = RunContext.create()
    first = get_agent("is_data_interpreter").run({"dataset_name": "xperion"}, ctx)
    kept = first.output.model_dump() if hasattr(first.output, "model_dump") else first.output
    assert kept["result"]["dataset_file"]
    result = get_agent(AGENT).run({"action": "analytics_validation", "request": "Validate the figures."}, ctx, upstream={"interpret": {"agent_id": "is_data_interpreter", "output": kept}},
                                  options={"flow_steps": 2})
    out = result.output.model_dump() if hasattr(result.output, "model_dump") else result.output
    assert result.status == "ok" and out["runner"] == "code" and "given as an earlier step" in out["artifacts"][0]["content"]["inputs"]["export"]
    assert [k["export"] for k in out["artifacts"][0]["content"]["kpis"]][:2] == [389202, 163001]


# ------------------------------------------------------------------------------------------------ ask and recommend
def test_ask_plans_with_the_model_computes_in_code_and_answers_from_the_figures(sample):
    _, rows = sample
    model = Model(PLAN, ANSWER)
    r, out = run({"action": "ask", "dataset_name": "xperion", "question": "Which device brought the most booking revenue?"}, llm=model)
    res = out["result"]
    assert r.status == "ok" and out["runner"] == "code" and r.provenance["basis"] == "calculated" and r.summary == "**Mobile** brought the most."
    # IntelliSight's own two prompts, routed as IntelliSight's own steps are (config/model_routing.yaml), on this run's meter
    assert [c["schema"] for c in model.calls] == ["QueryPlan", "Answer"] and model.calls[0]["system"].startswith("You are IntelliSight's data analyst.")
    assert [(x["step"], x["work"]) for x in r.provenance["model_routes"]] == [("is_analytics_chat.plan", "query"), ("is_analytics_chat.answer", "narrate")]
    assert "eVar5" in model.calls[0]["prompt"] and "Which device brought the most booking revenue?" in model.calls[0]["prompt"]
    # the figures are the engine's, on every row: the model is shown them, it does not make them
    by_device = defaultdict(float)
    for x in rows:
        by_device[x["eVar5"]] += float(x["event9"] or 0)
    chart = res["chart"]
    assert chart["type"] == "doughnut" and dict(zip(chart["labels"], chart["datasets"][0]["data"])) == pytest.approx({k: round(v, 2) for k, v in by_device.items()}, abs=0.01)
    assert res["method"] == "model" and res["computed"]["rows_in_scope"] == len(rows) and res["charts"] == [chart] and res["follow_ups"] == ANSWER["follow_ups"][:3]
    assert f"{round(by_device['Mobile'], 2)}" in model.calls[1]["prompt"] and out["artifacts"][0]["type"] == "chart"
    # a chart the model writes into its answer is kept as its answer's; what is drawn and filed is the engine's chart of what it computed
    own = {"type": "bar", "title": "The model's own", "labels": ["Mobile"], "datasets": [{"label": "revenue", "data": [1]}]}
    r, out = run({"action": "ask", "dataset_name": "xperion", "question": "Which device?"}, llm=Model(PLAN, {**ANSWER, "chart": own}))
    assert out["result"]["chart"] == own and out["result"]["charts"] == [chart] and out["artifacts"][0]["content"] == chart
    # with no model the plan is by keyword and the answer is the data, said as such; the request stands in for a question
    r, out = run({"action": "ask", "dataset_name": "xperion", "request": "Which marketing channel brought the most booking revenue?"})
    assert r.status == "ok" and out["result"]["method"] == "offline" and "no model is connected" in r.summary and out["result"]["chart"]["title"] == "Booking Revenue by Marketing Channel"
    assert out["result"]["chart"]["datasets"][0]["data"][0] == pytest.approx(max(total(rows, "event9", eVar4=c) for c in {x["eVar4"] for x in rows}), abs=0.01)


def test_recommendations_are_the_models_words_on_the_engines_figures(packs):
    model = Model(RECS)
    r, out = run({"action": "recommend", "dataset_name": "xperion"}, llm=model)
    assert r.status == "ok" and out["runner"] == "code" and r.provenance["basis"] == "authored" and out["human_followups"] == []
    assert [(x["step"], x["work"]) for x in r.provenance["model_routes"]] == [("is_recommendations.recommend", "analyze")] and model.calls[0]["schema"] == "Recommendations"
    assert '"cart_abandonment_pct": 98.02' in model.calls[0]["prompt"] and "monthly series omitted" in model.calls[0]["prompt"]
    assert '"yoy_pct": -12.5' in model.calls[0]["prompt"] and "per_period" not in model.calls[0]["prompt"]   # the facts IntelliSight's own prompt is given, no others
    assert out["result"]["recommendations"] == [{**RECS["recommendations"][0], "priority": "medium"}] and out["result"]["method"] == "model"   # a priority outside high, medium, low is not kept
    assert r.summary == "1 recommendation(s) written from the computed facts of 2023-01-01 to 2024-12-31" and out["artifacts"][0]["type"] == "recommendations"
    # with no model there is no advice: the computed facts stand as facts, calculated, and the result says what is missing
    r, out = run({"action": "recommend", "dataset_name": "xperion"})
    assert r.status == "ok" and r.provenance["basis"] == "calculated" and out["result"]["method"] == "offline" and len(out["result"]["recommendations"]) == 7
    assert "no model is connected, so none carries advice yet" in r.summary and out["human_followups"] == ["Connect a model: without one the items carry the computed facts, not advice"]
    assert all(x["recommendation"].startswith("Connect a model") for x in out["result"]["recommendations"])


def test_when_a_step_fails_with_an_export_given_nothing_stands_in(packs, monkeypatch):
    from caf.accelerators import intellisight as E
    from caf.core.llm import LLMError, LLMOutputError

    cases = [("ask", [LLMOutputError("Model output did not match QueryPlan")], "ask", "LLMOutputError: Model output did not match QueryPlan"),
             ("ask", [PLAN, LLMError("429 rate limit exceeded")], "ask", "LLMError: 429 rate limit exceeded"),
             ("recommend", [TimeoutError("the model did not answer in 120 s")], "recommend", "TimeoutError: the model did not answer in 120 s")]
    for action, replies, said, why in cases:
        model = Model(*replies)
        r, out = run({"action": action, "dataset_name": "xperion", "question": "Which device?"}, llm=model, customer="acme")
        assert r.status == "error" and r.error == (f"IntelliSight could not finish {said} on xperion sample (xperion_adobe_analytics_sample.csv) ({why}). "
                                                   "Nothing was modelled in its place: with an export, a figure is computed or it is not given."), action
        assert not out and all(c["schema"] in ("QueryPlan", "Answer", "Recommendations") for c in model.calls)   # no call with the agent's own skill: nothing was modelled
    # the engine itself breaking on an export is the same: a calculation is not replaced by a model's reading of the file
    monkeypatch.setattr(E, "analyse", lambda *a, **k: (_ for _ in ()).throw(KeyError("Date")))
    model = Model()
    r, out = run({"dataset_name": "xperion"}, llm=model)
    assert r.status == "error" and r.error.startswith("IntelliSight could not finish analytics baseline on xperion sample") and "(KeyError: 'Date')" in r.error and model.calls == []


def test_what_the_code_says_its_figures_rest_on_is_kept_only_if_it_is_a_basis(packs, monkeypatch):
    from caf.accelerators import intellisight_sdlc as S

    def says(basis: str):
        return lambda ds, inputs, ctx: {"summary": "s", "result": {}, "artifacts": [], "basis": basis}

    monkeypatch.setattr(S, "recommended", says("certified"))
    r, _ = run({"action": "recommend", "dataset_name": "xperion"})
    assert r.status == "ok" and r.provenance["basis"] == "calculated"   # declared authored, served by code, and "certified" is no basis
    monkeypatch.setattr(S, "recommended", says("judgement"))
    assert run({"action": "recommend", "dataset_name": "xperion"})[0].provenance["basis"] == "judgement"


# ------------------------------------------------------------------------------------------------ what an export does not say
def test_an_export_without_dates_gets_totals_and_no_period_no_trend(packs):
    for name, text in (("no dates at all", "product,units,price\nA,3,9.5\nB,5,12\nC,1,3\n"), ("dates the engine does not read", "Date,Visits,Orders\n1/15/2025,10,1\n2/15/2025,12,2\n3/15/2025,14,3\n")):
        r, out = run({"dataset": text})
        res = out["result"]
        assert r.status == "ok" and res["period"] == {"from": None, "to": None, "year1": None, "year2": None} and res["series"] == {}, name
        assert [c["title"] for c in res["charts"]] == (["Top product"] if "product" in text else []) and "per_period" not in res["kpis"][0] and "periods" not in res["kpis"][0], name
        assert "(totals only: the export has no column of dates)" in r.summary and {c.rule: c.status for c in r.checks}["time column found"] == "warn", name
        assert [k["total"] for k in res["kpis"]] in ([9.0, 24.5], [36.0, 6.0]) and all(" from " not in line for line in out["artifacts"][0]["content"]["insights"]), name
        r, out = run({"dataset": text, "action": "build_reporting"})
        assert out["result"]["grain"] is None and out["result"]["period"] == {"from": None, "to": None} and {p["kind"] for p in out["result"]["panels"]} <= {"total", "breakdown"}, name
        assert all(d["definition"].endswith("over the export") for d in out["result"]["kpi_definitions"]) and not [c for c in out["result"]["charts"] if c["type"] == "line"], name
        r, out = run({"dataset": text, "action": "recommend"})
        assert "of the export to act on" in r.summary, name
    r, out = run({"dataset": "product,units,price\nA,3,9.5\nB,5,12\nC,1,3\n", "action": "build_reporting", "fields": ["units", "product"]})
    assert [(p["field"], p["kind"], "chart" in p, "grain" in p) for p in out["result"]["panels"]] == [("units", "total", False, False), ("product", "breakdown", True, False)]
    # dates under a name the engine does not know, in the first column, are read; so is a column of months
    r, out = run({"dataset": "Day,Visits,Orders\n2025-01-15,10,1\n2025-02-15,12,2\n2025-03-15,14,3\n"})
    assert out["result"]["period"]["from"] == "2025-01-15" and out["result"]["charts"][0]["labels"] == ["2025-01", "2025-02", "2025-03"]
    r, out = run({"dataset": "Month,Page Views,Visits\n2024-11,100,40\n2024-12,120,50\n2025-01,90,45\n"})
    assert out["result"]["period"] == {"from": "2024-11", "to": "2025-01", "year1": "2024", "year2": "2025"} and out["result"]["kpis"][0]["yoy_pct"] == -59.1
    alike = {c.rule: c for c in r.checks}["the years compared are alike"]   # IntelliSight compares the years' totals: said when the years are not alike
    assert alike.status == "warn" and alike.message.startswith("2024 has 2 month(s) of data and 2025 has 1:")


def test_a_rate_that_cannot_be_is_flagged_and_kept_out_of_the_sentences(packs):
    # this export numbers its events its own way: more "purchases" (event13) than "cart additions" (event10)
    lines = ["Date,event1,event9,event10,event12,event13"] + [f"2025-{m:02d}-01,100,500,10,40,20" for m in range(1, 7)]
    r, out = run({"dataset": "\n".join(lines) + "\n"})
    rates = out["result"]["rates"]["overall"]
    assert rates["cart_abandonment_pct"] == -100.0 and rates["checkout_completion_pct"] == 50.0 and rates["average_order_value"] == 25.0
    insights = out["artifacts"][0]["content"]["insights"]
    assert not any("Cart abandonment" in line for line in insights) and "Checkout completion: 50.0% over the whole period" in insights
    flag = {c.rule: c for c in r.checks}["funnel rates"]
    assert flag.status == "warn" and flag.message.startswith("Cart abandonment comes out at -100.0%: outside 0 to 100") and "left out of the insights" in flag.message
    assert "funnel rates" not in {c.rule for c in run({"dataset_name": "xperion"})[0].checks}


# ------------------------------------------------------------------------------------------------ how the agent is declared
def test_the_quality_file_puts_the_engine_under_the_generated_agent(packs):
    from caf.core import get_agent
    from caf.packs.model import load_packs

    agent = get_agent(AGENT)
    spec = agent.spec
    assert spec.runners == ["code", "model", "twin"] and spec.kind.value == "hybrid" and spec.pack == "sdlc_factory"
    assert [(a["id"], a["basis"]) for a in spec.actions] == [("analytics_baseline", "measured"), ("analytics_implementation_review", "measured"), ("event_validation", "measured"),
                                                           ("build_reporting", "executed"), ("analytics_validation", "measured"), ("tracking_review", "measured"),
                                                           ("ask", "calculated"), ("recommend", "authored")]
    assert spec.use_cases[0].startswith("Baseline the site's analytics from this export") and len(spec.use_cases) > 3
    assert spec.independence.startswith("Declared in the SDLC Factory pack. Given an analytics export, IntelliSight's own engines compute its work in code")
    assert agent.selftest_input() == {"request": "Baseline the site's analytics before the release: the KPIs, their trend and the conversion funnel.", "dataset_name": "xperion"}
    props = agent.Input.model_json_schema()["properties"]
    assert list(props)[:9] == ["action", "request", "dataset", "dataset_name", "question", "fields", "filters", "grain", "tolerance_pct"]   # its own inputs before the pack's
    assert props["question"]["x-actions"] == ["ask"] and props["tolerance_pct"]["x-actions"] == ["analytics_validation"] and "x-actions" not in props["dataset"]
    assert "ask (Ask the data); recommend (Recommendations). Default: analytics_baseline" in props["action"]["description"]
    declared = next(a for a in load_packs()["sdlc_factory"].agents if a.id == AGENT)
    assert declared.code == "caf.accelerators.intellisight_sdlc:run" and not declared.code_only
    assert {a.id: a.evidence for a in declared.actions if a.id in SIX} == {a: ["dataset", "dataset_name", "evidence"] for a in SIX}
    # the other fifty agents of the pack are as they were: no code, the pack's own evidence line
    others = [a for a in load_packs()["sdlc_factory"].agents if a.id != AGENT]
    assert len(others) == 50 and not any(a.code for a in others) and {tuple(x.evidence) for a in others for x in a.actions if x.basis == "measured"} == {("evidence",)}


def test_a_quality_file_can_bind_code_actions_and_asks_and_must_name_agents_the_pack_has(tmp_path, monkeypatch):
    import yaml

    from caf.packs import model

    pack = {"pack": {"id": "made_here", "name": "Made here"}, "agents": [
        {"id": "mh_reader", "name": "Reader", "summary": "Reads.", "use_cases": ["Read it", "Sum it"], "actions": [{"id": "read", "title": "Read"}, "review"],
         "inputs": [{"name": "evidence", "type": "json"}]},
        {"id": "mh_other", "name": "Other", "summary": "Other.", "actions": [{"id": "measure", "title": "Measure"}]}]}
    quality = {"basis": {"measured": ["mh_reader.read", "mh_other.measure"], "authored": ["mh_reader.review"]},
               "evidence": {"*": ["evidence"], "mh_reader.*": ["dataset", "evidence"], "mh_reader.review": ["notes"]},
               "inputs": {"*": [{"name": "evidence", "type": "json"}, {"name": "material", "type": "text"}], "mh_reader": [{"name": "dataset", "type": "text"}]},
               "code": {"mh_reader": "some.module:run"}, "independence": {"mh_reader": "Its  own engine\n does the work."},
               "actions": {"mh_reader": [{"id": "ask", "title": "Ask", "basis": "calculated"}, {"id": "read", "title": "Not added twice"}]},
               "use_cases": {"mh_reader": ["Ask it this", "Sum it"]}}
    (tmp_path / "packs").mkdir()
    (tmp_path / "quality").mkdir()
    (tmp_path / "packs" / "made_here.yaml").write_text(yaml.safe_dump(pack), encoding="utf-8")
    monkeypatch.setattr(model, "quality_dir", lambda settings=None: tmp_path / "quality")

    def load(q: dict):
        (tmp_path / "quality" / "made_here.yaml").write_text(yaml.safe_dump(q), encoding="utf-8")
        return model._load_pack(tmp_path / "packs" / "made_here.yaml")

    reader, other = load(quality).agents
    assert reader.code == "some.module:run" and not other.code and reader.independence == "Its  own engine\n does the work."
    assert [(a.id, a.title, a.basis, a.evidence) for a in reader.actions] == [("read", "Read", "measured", ["dataset", "evidence"]), ("review", "", "authored", ["notes"]),
                                                                             ("ask", "Ask", "calculated", ["dataset", "evidence"])]
    assert [a.evidence for a in other.actions] == [["evidence"]]                                 # the pack's line for a measured action
    assert reader.use_cases == ["Ask it this", "Sum it", "Read it"]                               # the engine's asks first, none twice
    assert [i.name for i in reader.inputs] == ["evidence", "dataset", "material"] and [i.name for i in other.inputs] == ["evidence", "material"]
    for key, value in (("code", "x:y"), ("actions", [{"id": "ask"}]), ("use_cases", ["Ask"]), ("independence", "Its own.")):
        with pytest.raises(ValueError, match="names agents the pack does not have: mh_gone"):
            load({**quality, key: {**quality[key], "mh_gone": value}})


def test_an_agent_served_by_anothers_engine_renders_and_routes_as_that_agent(packs):
    from caf.core import RunContext
    from caf.core.model_router import get_router

    ctx = RunContext.create().for_agent(AGENT)
    assert ctx.prompts_of is None
    with pytest.raises(LookupError, match="sdlc_intellisight/plan.j2"):   # the SDLC agent has no template of that name of its own
        ctx.render("plan", question="q", schema="s", history=[])
    lent = replace(ctx, prompts_of="is_analytics_chat")
    system, user = lent.render("plan", question="How many visits?", schema="the schema", history=[])
    assert system.startswith("You are IntelliSight's data analyst.") and 'QUESTION: "How many visits?"' in user and lent.agent_id == AGENT   # the run, its meter and its usage stay this agent's
    assert get_router(ctx.settings).decide("is_analytics_chat", "plan", agent_tier=ctx.tier).work == "query"
    assert lent.for_agent("blog_post_creation").prompts_of is None   # the next agent of a run renders its own


def test_the_audit_and_the_battery_hold_for_it(packs):
    from caf import certify, quality
    from caf.core import get_agent

    audit = quality.audit("sdlc_factory")
    mine = next(a for a in audit["agents"] if a["id"] == AGENT)
    assert mine["standing"] == "calculates_given_data" and mine["findings"] == [] and mine["standing_text"].startswith("Calculates in code on the data it is given.")
    assert [a["standing"] for a in audit["agents"]].count("calculates_given_data") == 1
    report = certify.certify_agent(get_agent(AGENT))
    assert report["passed"] and report["failed"] == [], report["failed"]
    honest = next(t for t in report["trials"] if t["trial"] == "honest: build_reporting")   # asked without the data, it does not claim to have built anything
    assert honest["pass"] and honest["detail"] == "degraded"


# ------------------------------------------------------------------------------------------------ in a flow, and on the portal
def test_a_release_flow_hands_the_export_to_its_intellisight_steps(packs, shop_client):
    steps = {"s33": "analytics_implementation_review", "s35_intellisight": "event_validation", "s37": "build_reporting", "s40": "analytics_validation"}

    def intellisight(inputs: dict) -> dict:
        view = shop_client.post("/flows/sdlc_stage_6_reporting/run", headers=ADMIN, json={"inputs": inputs, "wait_s": 120}).json()
        assert view["status"].startswith("completed"), view.get("error")
        return {s["id"]: s["result"] for s in view["steps"] if s["agent"] == AGENT}

    with_export = intellisight({"request": "Reporting for the booking funnel release.", "dataset_name": "xperion"})
    assert set(with_export) == set(steps)
    for sid, action in steps.items():
        r = with_export[sid]
        assert r["status"] == "ok" and r["output"]["action"] == action and r["output"]["runner"] == "code" and r["provenance"]["basis"] == "calculated", sid
        assert r["output"]["dry_run"] is False and "xperion sample" in r["summary"], sid
    assert len(with_export["s37"]["output"]["result"]["charts"]) == 14
    # the flow as it was run before: a request and nothing else
    alone = intellisight({"request": "Reporting for the booking funnel release."})
    assert {r["output"]["runner"] for r in alone.values()} == {"twin"} and alone["s37"]["output"]["dry_run"] is True and alone["s33"]["provenance"]["basis"] == "measured"


def test_the_portal_draws_the_series_a_result_carries(packs, shop_client):
    portal = shop_client.get("/shop/static/portal.js").text
    page = shop_client.get("/portal").text
    css = shop_client.get("/shop/static/shop.css").text
    # drawn above a result's data on the agent's page and on a run's step, from the chart specifications the engines emit
    assert portal.count("vizOf(r.output),") == 2 and all(f"function {name}(" in portal for name in ("chartsIn", "lineChart", "barChart", "kpiTiles", "figuresOf", "apart", "scaleOf"))
    assert 'h("details", { class: "viz-figures" }, h("summary", null, "Figures")' in portal                      # every chart has its figures as a table
    assert "innerHTML" not in portal[portal.index("// ------------------------------------------------------------------------------------------------ charts"):portal.index("function vizOf(")]
    assert 'c.type === "pie" || c.type === "doughnut"' in portal and "UNLIKE = 5" in portal                      # parts of a whole as ranked bars; unlike measures never share an axis
    assert "Array.isArray(res.charts) && res.charts.some(asChart) ? res.charts : asChart(res.chart) ? [res.chart] : null" in portal   # the charts a result lists, before any it merely carries
    assert "[res.kpis, res.kpi_definitions, output && output.kpis].find(Array.isArray)" in portal                  # the headline figures of a dashboard or of a report
    assert "function tileNum(v)" in portal and 'per ? " (per " + unit + ")" : null' in portal and 'k.last_period + " vs " + k.previous_period' in portal   # read as IntelliSight's own card
    assert ".viz-plot" in page and "@container (max-width: 330px)" in page and "var(--viz-1)" in page
    light, dark = css.split(':root[data-theme="dark"]', 1)
    assert "--viz-1: #257de0; --viz-2: #f47230; --viz-3: #00b894;" in light and "--viz-1: #338ced; --viz-2: #e76624; --viz-3: #00a888;" in dark
    # a field's description is no longer cut inside a word, and a run made on an agent's page offers no link to a run page it does not have
    assert "function brief(text, limit, choices)" in portal and ".slice(0, 140)" not in portal and ".slice(0, choices ? 320 : 140)" not in portal
    assert "Open as a run" not in portal
    # what a result's checks found that did not simply pass (what an export leaves unsaid, what else to give it) is said on the agent's page too
    assert "function findingsOf(r)" in portal and portal.count("findingsOf(r),") == 1 and ".findings {" in page
    described = shop_client.get(f"/agents/{AGENT}", headers=ADMIN).json()
    assert described["selftest_input"]["dataset_name"] == "xperion" and {"type": "string"} in described["input_schema"]["properties"]["dataset"]["anyOf"]   # text: the portal gives it a file picker
