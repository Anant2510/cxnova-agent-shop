"""This layer's skills, written out in the Agent Skills format.

A skill here is a YAML file of rules or facts the agents work by (config/skills: the brand voice, the UTM convention,
the SEO rule pack, an industry's profile). Agent Skills (agentskills.io) is the open format other agents read: a folder
per skill with a `SKILL.md` (a name and a description up front, instructions below) and the files it refers to. Writing
one out as the other lets an assistant outside this layer work by the same rules:

    caf skills export ./skills                      # this layer's own
    caf skills export ./skills --account acme       # with the account's own versions laid over (its workspace's `skills`)

Each folder is `<name>/SKILL.md` and `<name>/assets/<skill>.yaml`. The data is the skill as an agent of this layer would
read it for that caller. A company skill the account has not made its own (its brand voice, its press boilerplate) is
still the bundled demo company's: the export says so in the skill itself instead of passing it off as theirs.

`problems()` checks a folder against the format's rules (the name, the description, the front matter), so what is
written can be verified without another tool.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

# what each skill is, and when an agent should reach for it (the format asks for both in the description)
ABOUT: dict[str, tuple[str, str]] = {
    "brand_voice": ("Brand voice", "The organisation's brand voice: tone, personality, what its writing always does and never does, banned phrases, "
                    "preferred terms, messaging pillars and how its calls to action read. Use when writing, editing or reviewing any copy in the organisation's name."),
    "campaign_brief": ("Campaign brief", "The sections a marketing campaign brief must have, in order, what each holds, and the kinds of deliverable and "
                       "campaign it knows. Use when writing a campaign brief or checking one for completeness."),
    "channel_registry": ("Channel registry", "Rules per destination channel for adapting content: length limits, structure, hashtag, emoji and link policy, "
                         "tone and a default posting slot. Use when repurposing a piece of content for a social, e-mail or web channel, or checking that a post fits its channel."),
    "cro_heuristics": ("Conversion heuristics", "A library of conversion-rate optimisation patterns, each tied to the evidence signals that call for it, with "
                       "scoring. Use when proposing A/B test ideas or reviewing a page for conversion problems, so that every idea names a pattern and its evidence."),
    "email_deliverability": ("E-mail deliverability rules", "Lint rules for marketing e-mail: subject and preheader limits, body rules, required elements and "
                             "spam-trigger terms. Use when writing or reviewing a marketing e-mail before it is sent."),
    "experiment_decision_rules": ("Experiment decision rules", "Rules that turn an experiment's computed statistics into ship, iterate or abandon: significance "
                                  "and sample-ratio thresholds, Bayesian thresholds and guardrail metrics. Use when summarising A/B test results or deciding what to do with a finished experiment."),
    "experiment_review_rules": ("Experiment review rules", "Pre-launch quality rules for an experiment's definition: statistics, defaults and the checks an "
                                "A/B test has to pass before it starts. Use when reviewing an experiment's set-up before launch."),
    "geo_rules": ("Generative engine optimisation rules", "Checks and scoring for a page's visibility in AI search and assistants: AI crawler access, structured "
                  "data, schema types, and the rules behind each pillar's score. Use when auditing or improving how a page is found and cited by AI systems."),
    "keyword_intent": ("Keyword intent and opportunity", "Rules for classifying search intent, scoring keyword opportunity and relevance, clustering, and matching "
                       "content formats to intent. Use when researching, clustering or prioritising keywords."),
    "locale_formats": ("Locale formats", "Number and date conventions and length budgets per locale. Use when localising or translating content, or checking a "
                       "translation's numbers, dates and length."),
    "platform_constraints": ("Platform constraints", "Character limits, required fields, merge fields and ad-specification rules per platform and message format. "
                             "Use when writing or validating copy for a platform with hard limits, such as a LinkedIn message ad."),
    "press_boilerplate": ("Press release record", "The organisation's approved press boilerplate, media contact, legal disclaimers, forward-looking terms and AP "
                          "style tables. Use when writing or checking a press release: the boilerplate, contact and disclaimers go in word for word and are never rewritten."),
    "semantic_layer": ("Semantic layer", "The analytics warehouse as a business reads it: entities, joins, metrics, synonyms and example questions, with the SQL "
                       "dialect. Use when turning a business question into SQL or explaining what a metric means."),
    "seo_rules": ("Technical SEO rules", "Technical SEO checks with thresholds, severity weights, wording and fix guidance. Use when auditing a page or a site for "
                  "technical SEO, or writing and prioritising recommendations."),
    "translation_glossary": ("Translation glossary", "Approved terms per locale, the terms that are never translated, and translation-memory settings. Use when "
                             "translating content or reviewing a translation."),
    "utm_taxonomy": ("UTM naming convention", "The organisation's convention for campaign tracking links: casing, the value and campaign patterns, channels, and "
                     "the allowed sources and mediums. Use when building or checking UTM-tagged links."),
    "wcag_criteria": ("WCAG criteria and fixes", "WCAG success criteria with their conformance levels, impact order, scoring and fix text per rule. Use when "
                      "evaluating a page's accessibility or writing remediation tasks."),
    "webinar_segments": ("Webinar follow-up segments", "Rules for segmenting webinar registrants by attendance and engagement, the hand-off to sales, and the "
                         "follow-up brief per segment. Use when planning or writing follow-up e-mails after a webinar."),
}
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
INLINE_LINES = 150   # a skill's data is shown in SKILL.md itself up to this many lines; a longer one is read from its file


def slug(name: str) -> str:
    """A skill's name as the format writes one: lowercase letters, digits and single hyphens (`industries/bfs` -> `industry-bfs`)."""
    text = re.sub(r"^industries/", "industry-", str(name).lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:64].rstrip("-")


def about(name: str, value: Any) -> tuple[str, str]:
    """A skill's title and description. An industry's come from its own file; a skill this module has no words for says what it holds."""
    if name in ABOUT:
        return ABOUT[name]
    if name.startswith("industries/") and isinstance(value, dict):
        label = str(value.get("name") or name.split("/", 1)[1]).strip()
        return (f"Industry profile: {label}", f"The {label} sector as this layer's content agents read it: its terminology, personas, buyer priorities, "
                f"compliance notes, proof points and tone. Use when tailoring content to an audience in {label}.")
    title = name.replace("/", ": ").replace("_", " ").capitalize()
    holds = ", ".join(list(value)[:8]) if isinstance(value, dict) else "a list of entries"
    return title, f"{title}, as configured in this layer ({holds}). Use when the task concerns {title.lower()}."


def skills_for(settings: Any = None, account: str | None = None) -> list[dict[str, Any]]:
    """Every skill as the caller's agents would read it: the account's own version laid over the server's where it has
    one. `whose` is 'yours', 'layer' or, for a company skill still describing the bundled demo company, 'demo'."""
    from .config import get_settings
    from .core.context import COMPANY_SKILLS, DEMO_COMPANY, own_skill
    from .core.skills import SkillStore
    from .packs import workspace

    settings = settings or get_settings()
    store = SkillStore(settings.skills_dirs)
    own = (workspace.load(account, settings).get("skills") or {}) if account else {}
    out = []
    for name in store.list():
        value = store.get(name)
        mine = own.get(name) if isinstance(own, dict) else None
        if isinstance(mine, (dict, list)) and mine:
            value, whose = own_skill(name, value, mine), "yours"
        else:
            whose = "demo" if account and name in COMPANY_SKILLS and DEMO_COMPANY in json.dumps(value, default=str) else "layer"
        title, description = about(name, value)
        text = yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=110)
        out.append({"name": name, "slug": slug(name), "title": title, "description": description, "whose": whose, "value": value,
                    "lines": text.count("\n"), "parts": list(value) if isinstance(value, dict) else [], "yaml": text})
    return out


def skill_md(skill: dict[str, Any], *, account: str | None = None) -> str:
    """One skill's SKILL.md: the front matter the format asks for, then how to use it and what it holds."""
    from . import __version__
    from .branding import PRODUCT

    file = f"assets/{skill['name'].split('/')[-1]}.yaml"
    meta = {"source": f"{PRODUCT.name} {__version__}", "skill": skill["name"], "exported": datetime.now(timezone.utc).date().isoformat()}
    if account:
        meta["account"] = account
    demo = skill["whose"] == "demo"
    description = (("DEMO DATA, not yours: " if demo else "") + skill["description"])[:1024]
    front = yaml.safe_dump({"name": skill["slug"], "description": description, "metadata": meta}, sort_keys=False, allow_unicode=True, width=1000)
    body = [f"# {skill['title']}", ""]
    if demo:
        body += ["> **This is the demo company's, not yours.** It describes the fictional company that ships with the layer. Save your own under `skills` in "
                 "your workspace and export again before you rely on it.", ""]
    body += [skill["description"], "", "## How to use it", "",
             f"1. Read `{file}` before you start. It is the whole of this skill: every rule and every value in it applies.",
             "2. Follow it as written. Where the request in front of you and a rule here disagree, keep to the rule and say which one you kept to.",
             "3. Do not add to it from memory. A value that is not in the file is not known: say so instead of supplying one.",
             "4. When you check somebody's work against it, name the part of the file each finding rests on.", ""]
    if skill["parts"]:
        held = [f"- `{part}`: {_shape(skill['value'][part])}" for part in skill["parts"] if skill["value"][part] not in (None, "", [], {})]
        body += ["## What it holds", ""] + held + [""] if held else []
    if skill["lines"] <= INLINE_LINES:
        body += ["## The skill in full", "", "```yaml", skill["yaml"].rstrip("\n"), "```", ""]
    else:
        body += [f"The file has {skill['lines']} lines, so it is not repeated here: read `{file}`.", ""]
    return "---\n" + front + "---\n\n" + "\n".join(body)


def _shape(value: Any) -> str:
    if isinstance(value, dict):
        return f"{len(value)} named entr{'y' if len(value) == 1 else 'ies'}" + (" (" + ", ".join(str(k) for k in list(value)[:6]) + (", ..." if len(value) > 6 else "") + ")" if value else "")
    if isinstance(value, list):
        return f"a list of {len(value)}"
    text = str(value)
    return text if len(text) <= 80 else text[:77] + "..."


def files(settings: Any = None, account: str | None = None, only: list[str] | None = None) -> dict[str, str]:
    """The export as {path: text}: `<name>/SKILL.md` and `<name>/assets/<skill>.yaml` for every skill (or those in `only`)."""
    chosen = skills_for(settings, account)
    if only:
        wanted = {o.strip() for o in only if o.strip()}
        unknown = wanted - {s["name"] for s in chosen} - {s["slug"] for s in chosen}
        if unknown:
            raise ValueError(f"no skill called {', '.join(sorted(unknown))}. The skills: {', '.join(s['name'] for s in chosen)}")
        chosen = [s for s in chosen if s["name"] in wanted or s["slug"] in wanted]
    out: dict[str, str] = {}
    for s in chosen:
        out[f"{s['slug']}/SKILL.md"] = skill_md(s, account=account)
        out[f"{s['slug']}/assets/{s['name'].split('/')[-1]}.yaml"] = s["yaml"]
    return out


def export(folder: str | Path, settings: Any = None, account: str | None = None, only: list[str] | None = None) -> list[str]:
    """Write the export under `folder`; returns the skill folders written."""
    root = Path(folder)
    written = files(settings, account, only)
    for rel, text in written.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return sorted({rel.split("/", 1)[0] for rel in written})


def archive(settings: Any = None, account: str | None = None, only: list[str] | None = None) -> bytes:
    """The same as one zip, for a download."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, text in files(settings, account, only).items():
            z.writestr(rel, text)
    return buffer.getvalue()


def problems(folder: str | Path) -> list[str]:
    """What in a folder of skills does not follow the Agent Skills format: each skill folder's SKILL.md, its front matter,
    the name (1 to 64 characters; lowercase letters, digits and single hyphens; the folder's own name), the description
    (1 to 1024 characters) and the files SKILL.md points at."""
    found: list[str] = []
    root = Path(folder)
    for path in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        md = path / "SKILL.md"
        if not md.is_file():
            found.append(f"{path.name}: no SKILL.md")
            continue
        text = md.read_text(encoding="utf-8")
        parts = text.split("---\n", 2)
        if not text.startswith("---\n") or len(parts) < 3:
            found.append(f"{path.name}: SKILL.md does not start with YAML front matter between --- lines")
            continue
        try:
            front = yaml.safe_load(parts[1]) or {}
        except yaml.YAMLError as exc:
            found.append(f"{path.name}: the front matter is not valid YAML ({str(exc)[:80]})")
            continue
        name, description = front.get("name"), front.get("description")
        if not isinstance(name, str) or not (1 <= len(name) <= 64) or not _NAME.match(name):
            found.append(f"{path.name}: the name {name!r} is not 1 to 64 lowercase letters, digits and single hyphens")
        elif name != path.name:
            found.append(f"{path.name}: the name {name!r} is not the folder's name")
        if not isinstance(description, str) or not (1 <= len(description) <= 1024):
            found.append(f"{path.name}: the description is missing or longer than 1024 characters")
        meta = front.get("metadata")
        if meta is not None and not (isinstance(meta, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in meta.items())):
            found.append(f"{path.name}: metadata is not a map of text to text")
        if len(parts[2].splitlines()) > 500:
            found.append(f"{path.name}: SKILL.md is over 500 lines; move detail into a file it refers to")
        for ref in set(re.findall(r"`((?:assets|references|scripts)/[^`]+)`", parts[2])):
            if not (path / ref).is_file():
                found.append(f"{path.name}: SKILL.md points at {ref}, which is not there")
    return found
