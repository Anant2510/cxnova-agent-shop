"""A caller's workspace through the service and the portal, and the skills written out in the Agent Skills format
(caf.packs.workspace, caf.skills_export).

The workspace was the command line's alone; here it is read and saved through the service, by the account's key or one
of its owners. The skills (this layer's rules and facts) are written as one folder per skill with a SKILL.md, as the
Agent Skills format (agentskills.io) asks, with an account's own versions laid over.

It runs on the identity tests' server, so that people with roles can sign in. No model is called.
"""

from __future__ import annotations

import io
import zipfile

import pytest
import yaml

pytest.importorskip("fastapi")

import test_identity as people  # noqa: E402 - the identity tests' server, and people who can sign in to it

from caf import skills_export  # noqa: E402

env, client = people.env, people.client   # that server's fixtures, under their own names here
ADMIN, account, person, sign_in = people.ADMIN, people.account, people.person, people.sign_in

OWN = """
organisation: Acme Travel
sites:
  - {name: corporate, url: "https://www.acme.example", purpose: bookings, languages: [en]}
platforms: {cms: Contentful, analytics: GA4 with a data layer called acmeData}
skills:
  brand_voice:
    name: Acme Travel
    website: https://www.acme.example
    voice: {tone: Brisk and friendly, personality: [curious], do: [Say where and when], dont: [Promise the weather]}
    banned_phrases: [once in a lifetime]
"""
MAIL = {"overview": "Invite travellers to the autumn sale."}


def unzip(reply) -> dict[str, str]:
    assert reply.status_code == 200 and reply.headers["content-type"] == "application/zip", reply.text[:200]
    with zipfile.ZipFile(io.BytesIO(reply.content)) as z:
        return {name: z.read(name).decode("utf-8") for name in z.namelist()}


def front(skill_md: str) -> dict:
    assert skill_md.startswith("---\n")
    return yaml.safe_load(skill_md.split("---\n", 2)[1])


# ------------------------------------------------------------------------------------------------ the format
def test_the_skills_are_written_in_the_agent_skills_format(client, tmp_path, capsys):
    from caf.cli import main
    from caf.config import get_settings
    from caf.core.skills import SkillStore

    out = tmp_path / "skills"
    assert main(["skills", "export", str(out)]) == 0
    assert "23 skill(s) written" in capsys.readouterr().out
    store = SkillStore(get_settings().skills_dirs)
    names = store.list()
    assert sorted(p.name for p in out.iterdir()) == sorted(skills_export.slug(n) for n in names) and len(names) == 23
    assert skills_export.problems(out) == []                                                      # by the format's own rules
    for name in names:
        folder = out / skills_export.slug(name)
        text = (folder / "SKILL.md").read_text(encoding="utf-8")
        head = front(text)
        # a name an agent can list (lowercase, digits, single hyphens: the folder's own) and a description that says what and when
        assert head["name"] == folder.name and skills_export._NAME.match(head["name"]) and len(head["name"]) <= 64
        assert 40 <= len(head["description"]) <= 1024 and "Use when" in head["description"] and not head["description"].startswith("DEMO")
        assert head["metadata"]["skill"] == name and "account" not in head["metadata"] and all(isinstance(v, str) for v in head["metadata"].values())
        assert len(text.splitlines()) < 500 and "## How to use it" in text
        # the data it points at is the skill, whole
        asset = folder / "assets" / (name.split("/")[-1] + ".yaml")
        assert f"`assets/{asset.name}`" in text and yaml.safe_load(asset.read_text(encoding="utf-8")) == store.get(name), name
    short, long = (out / "utm-taxonomy" / "SKILL.md").read_text(), (out / "seo-rules" / "SKILL.md").read_text()
    assert yaml.safe_load(short.split("```yaml\n")[1].split("\n```")[0]) == store.get("utm_taxonomy")   # a short one is shown in full
    assert "```yaml" not in long and "it is not repeated here: read `assets/seo_rules.yaml`" in long and len(long.splitlines()) < 60
    industry = front((out / "industry-insurance" / "SKILL.md").read_text())
    assert industry["name"] == "industry-insurance" and "Insurance" in industry["description"] and "tailoring content" in industry["description"]
    # some of them, by either name; one that is not there
    assert main(["skills", "export", str(tmp_path / "two"), "--only", "utm_taxonomy,brand-voice"]) == 0
    assert sorted(p.name for p in (tmp_path / "two").iterdir()) == ["brand-voice", "utm-taxonomy"]
    capsys.readouterr()
    assert main(["skills", "export", str(tmp_path / "none"), "--only", "tone_of_voice"]) == 2 and "no skill called tone_of_voice" in capsys.readouterr().err
    assert main(["skills", "export", str(tmp_path / "none"), "--account", "nobody"]) == 2
    assert main(["skills", "list"]) == 0
    listed = capsys.readouterr().out
    assert "utm_taxonomy" in listed and "this layer's" in listed and "UTM naming convention" in listed and len(listed.splitlines()) == 23

    assert [skills_export.slug(n) for n in ("industries/bfs", "Brand__Voice", "a" * 80, "x_" * 40)] == ["industry-bfs", "brand-voice", "a" * 64, ("x-" * 32)[:63]]


def test_a_skill_the_operator_adds_is_exported_like_the_rest(env, tmp_path, monkeypatch):
    """A deployment's own skills folder (CAF_SKILLS_DIR): a skill this layer has no words for, and an industry with a very long name."""
    from caf.config import reset_settings_cache

    extra = tmp_path / "skills"
    (extra / "industries").mkdir(parents=True)
    (extra / "returns_policy.yaml").write_text("version: 1\nwindow_days: 30\nexclusions: [gift cards]\n")
    (extra / "industries" / "logistics.yaml").write_text("name: " + "Logistics " * 150 + "\nterminology: {}\n")
    monkeypatch.setenv("CAF_SKILLS_DIR", str(extra))
    reset_settings_cache()
    out = tmp_path / "out"
    written = skills_export.export(out)
    assert {"returns-policy", "industry-logistics", "brand-voice"} <= set(written) and len(written) == 25 and skills_export.problems(out) == []
    own = front((out / "returns-policy" / "SKILL.md").read_text())
    assert own["description"] == "Returns policy, as configured in this layer (version, window_days, exclusions). Use when the task concerns returns policy."
    assert "# Returns policy" in (out / "returns-policy" / "SKILL.md").read_text() and yaml.safe_load((out / "returns-policy" / "assets" / "returns_policy.yaml").read_text())["window_days"] == 30
    assert len(front((out / "industry-logistics" / "SKILL.md").read_text())["description"]) == 1024       # cut to what the format allows


def test_what_does_not_follow_the_format_is_said(tmp_path):
    def skill(folder: str, head: str | None, body: str = "Read `assets/data.yaml`.\n", asset: bool = True) -> None:
        path = tmp_path / folder
        (path / "assets").mkdir(parents=True)
        if asset:
            (path / "assets" / "data.yaml").write_text("a: 1\n")
        if head is not None:
            (path / "SKILL.md").write_text(f"---\n{head}---\n\n{body}")

    skill("good-one", "name: good-one\ndescription: Does a thing. Use when the thing is needed.\nmetadata: {version: '1'}\n")
    skill("Shouting", "name: Shouting\ndescription: x\n")
    skill("double--hyphen", "name: double--hyphen\ndescription: x\n")
    skill("other-folder", "name: not-this-folder\ndescription: x\n")
    skill("no-description", "name: no-description\n")
    skill("long-description", "name: long-description\ndescription: " + "x" * 1025 + "\n")
    skill("number-in-metadata", "name: number-in-metadata\ndescription: x\nmetadata: {version: 1}\n")
    skill("points-nowhere", "name: points-nowhere\ndescription: x\n", asset=False)
    skill("too-long", "name: too-long\ndescription: x\n", body="line\n" * 501)
    skill("no-skill-md", None)
    (tmp_path / "no-front-matter").mkdir()
    (tmp_path / "no-front-matter" / "SKILL.md").write_text("# Just a page\n")
    (tmp_path / "late-front-matter").mkdir()
    (tmp_path / "late-front-matter" / "SKILL.md").write_text("# A title first\n\n---\nname: late-front-matter\ndescription: x\n---\n\nbody\n")
    (tmp_path / "bad-yaml").mkdir()
    (tmp_path / "bad-yaml" / "SKILL.md").write_text("---\nname: [unclosed\n---\n\nbody\n")
    said = skills_export.problems(tmp_path)
    assert not any(line.startswith("good-one") for line in said)
    for folder, words in (("Shouting", "lowercase letters, digits and single hyphens"), ("double--hyphen", "single hyphens"), ("other-folder", "is not the folder's name"),
                          ("no-description", "description is missing"), ("long-description", "longer than 1024"), ("number-in-metadata", "map of text to text"),
                          ("points-nowhere", "points at assets/data.yaml, which is not there"), ("too-long", "over 500 lines"), ("no-skill-md", "no SKILL.md"),
                          ("no-front-matter", "does not start with YAML front matter"), ("late-front-matter", "does not start with YAML front matter"),
                          ("bad-yaml", "not valid YAML")):
        assert any(line.startswith(folder + ":") and words in line for line in said), (folder, said)
    assert len(said) == 12 and skills_export.problems(tmp_path / "nowhere") == []


# ------------------------------------------------------------------------------------------------ the workspace, through the service
def test_a_workspace_is_read_and_saved_by_the_account(client):
    acme, other = account(client, "acme"), account(client, "globex")
    empty = client.get("/shop/workspace", headers=acme).json()
    assert (empty["owner"], empty["saved"], empty["workspace"], empty["yaml"]) == ("acme", False, {}, "") and "organisation:" in empty["template"]
    whose = {s["name"]: s["whose"] for s in empty["skills"]}
    assert len(whose) == 23 and {n for n, w in whose.items() if w == "demo"} == {"brand_voice", "press_boilerplate", "translation_glossary", "semantic_layer"}
    assert set(empty["skills"][0]) == {"name", "slug", "title", "description", "whose", "lines"}       # what a skill holds is not in the list
    before = client.post("/agents/email_creation/run", json={"inputs": MAIL}, headers=acme).json()
    assert "brand_voice" in before["provenance"]["demo_profile"]

    saved = client.put("/shop/workspace", json={"text": OWN}, headers=acme)
    assert saved.status_code == 200, saved.text
    view = saved.json()
    assert view["saved"] is True and view["workspace"]["organisation"] == "Acme Travel" and yaml.safe_load(view["yaml"]) == view["workspace"]
    assert {s["name"]: s["whose"] for s in view["skills"]}["brand_voice"] == "yours"
    assert client.get("/shop/workspace", headers=acme).json()["workspace"] == view["workspace"]
    # the next run reads it: the brand voice is theirs now, and the result no longer says it leaned on the demo company's
    after = client.post("/agents/email_creation/run", json={"inputs": MAIL}, headers=acme).json()
    assert "brand_voice" not in (after["provenance"].get("demo_profile") or [])
    # it is theirs alone, and the change is on record against who made it
    assert client.get("/shop/workspace", headers=other).json()["saved"] is False
    log = client.get("/shop/admin/api/audit", params={"action": "workspace.saved"}, headers=ADMIN).json()
    entries = log["entries"] if isinstance(log, dict) else log
    assert [(e["target"], e["customer_id"], e["actor"].startswith("key:")) for e in entries] == [("acme", "acme", True)]

    # what is not a workspace is refused in words, and what was saved stays
    for text, words in (("- just\n- a list\n", "a set of named facts"), ("skills: {tone_of_voice: {a: 1}}", "this layer has no skill of that name"),
                        ("skills: {brand_voice: {voice: just a sentence}}", "brand_voice"), ("organisation: [unclosed", "not valid YAML or JSON"),
                        ("organisation: " + "x" * 70_000, "at most 64 KB")):
        refused = client.put("/shop/workspace", json={"text": text}, headers=acme)
        assert refused.status_code == 422 and words in refused.json()["detail"], (text[:40], refused.text[:200])
    assert client.put("/shop/workspace", json={}, headers=acme).status_code == 422
    assert client.get("/shop/workspace", headers=acme).json()["workspace"]["organisation"] == "Acme Travel"

    removed = client.delete("/shop/workspace", headers=acme).json()
    assert removed["saved"] is False and {s["name"]: s["whose"] for s in removed["skills"]}["brand_voice"] == "demo"
    assert client.delete("/shop/workspace", headers=acme).json()["saved"] is False                    # removing nothing is not an error
    cleared = client.get("/shop/admin/api/audit", params={"action": "workspace.cleared"}, headers=ADMIN).json()
    assert len(cleared["entries"] if isinstance(cleared, dict) else cleared) == 1                     # and is not written down as something done
    assert client.get("/shop/workspace").status_code == 401


def test_who_may_change_a_workspace(client):
    acme = account(client, "acme")
    for email, role in (("owner@acme.example", "owner"), ("member@acme.example", "member"), ("viewer@acme.example", "viewer")):
        person(client, "acme", email, role)
    owner, member, viewer = (sign_in(client, e) for e in ("owner@acme.example", "member@acme.example", "viewer@acme.example"))
    # everybody of the account reads it; an owner, or the key, changes it
    for who in (owner, member, viewer, acme):
        assert client.get("/shop/workspace", headers=who).json()["owner"] == "acme"
    for who in (member, viewer):
        refused = client.put("/shop/workspace", json={"text": OWN}, headers=who)
        assert refused.status_code == 403, refused.text
        assert client.delete("/shop/workspace", headers=who).status_code == 403
    assert client.get("/shop/workspace", headers=acme).json()["saved"] is False
    assert client.put("/shop/workspace", json={"text": OWN}, headers=owner).status_code == 200
    assert client.delete("/shop/workspace", headers=owner).json()["saved"] is False
    assert client.put("/shop/workspace", json={"text": OWN}, headers=acme).status_code == 200

    # the operator has a workspace of its own, and reads or saves an account's by naming it
    mine = client.get("/shop/workspace", headers=ADMIN).json()
    assert (mine["owner"], mine["saved"]) == ("_operator", False) and all(s["whose"] == "layer" for s in mine["skills"])
    assert client.put("/shop/workspace", json={"text": "organisation: Coforge"}, headers=ADMIN).json()["workspace"] == {"organisation": "Coforge"}
    assert client.get("/shop/workspace", headers=acme).json()["workspace"]["organisation"] == "Acme Travel"     # one does not touch the other
    theirs = client.get("/shop/admin/api/customers/acme/workspace", headers=ADMIN).json()
    assert theirs["owner"] == "acme" and theirs["workspace"]["organisation"] == "Acme Travel"
    changed = client.put("/shop/admin/api/customers/acme/workspace", json={"text": "organisation: Acme Travel Group"}, headers=ADMIN)
    assert changed.status_code == 200 and client.get("/shop/workspace", headers=acme).json()["workspace"] == {"organisation": "Acme Travel Group"}
    assert client.delete("/shop/admin/api/customers/acme/workspace", headers=ADMIN).json()["saved"] is False
    for method in ("get", "put", "delete"):
        kw = {"json": {"text": "organisation: X"}} if method == "put" else {}
        assert getattr(client, method)("/shop/admin/api/customers/nobody/workspace", headers=ADMIN, **kw).status_code == 404
        assert getattr(client, method)("/shop/admin/api/customers/acme/workspace", headers=acme, **kw).status_code == 403
    viewer_of_all = sign_in(client, "ops.lead@coforge.example")   # an operator admin by the provider's word: reads and changes
    assert client.get("/shop/workspace", headers=viewer_of_all).json()["owner"] == "_operator"


def test_an_accounts_skills_are_its_own_laid_over_the_layers(client, tmp_path, capsys):
    from caf.cli import main

    acme = account(client, "acme")
    assert client.put("/shop/workspace", json={"text": OWN}, headers=acme).status_code == 200
    files = unzip(client.get("/shop/skills/export.zip", headers=acme))
    assert len(files) == 46 and client.get("/shop/skills/export.zip", headers=acme).headers["content-disposition"] == 'attachment; filename="skills-acme.zip"'
    voice, head = yaml.safe_load(files["brand-voice/assets/brand_voice.yaml"]), front(files["brand-voice/SKILL.md"])
    assert (voice["name"], voice["voice"]["tone"], voice["banned_phrases"]) == ("Acme Travel", "Brisk and friendly", ["once in a lifetime"])
    assert "Meridian" not in files["brand-voice/assets/brand_voice.yaml"] and "Meridian" not in files["brand-voice/SKILL.md"]   # nothing of the demo company's shows through
    assert head["metadata"]["account"] == "acme" and not head["description"].startswith("DEMO") and "the demo company's" not in files["brand-voice/SKILL.md"]
    assert "- `name`: Acme Travel" in files["brand-voice/SKILL.md"] and "- `descriptor`" not in files["brand-voice/SKILL.md"]       # what is empty is not listed
    # a company skill they have not made their own is still the demo company's, and says so where an agent reads it first
    press = files["press-boilerplate/SKILL.md"]
    assert front(press)["description"].startswith("DEMO DATA, not yours: ") and len(front(press)["description"]) <= 1024
    assert "**This is the demo company's, not yours.**" in press and "Meridian" in files["press-boilerplate/assets/press_boilerplate.yaml"]
    assert not front(files["utm-taxonomy/SKILL.md"])["description"].startswith("DEMO")                # a rule pack is nobody's company
    # the operator: this layer's own, or as an account reads them
    layer = unzip(client.get("/shop/skills/export.zip", headers=ADMIN))
    assert "Meridian" in layer["brand-voice/assets/brand_voice.yaml"] and not front(layer["press-boilerplate/SKILL.md"])["description"].startswith("DEMO")
    assert "account" not in front(layer["brand-voice/SKILL.md"])["metadata"]
    as_acme = unzip(client.get("/shop/skills/export.zip?account=acme", headers=ADMIN))
    assert as_acme["brand-voice/assets/brand_voice.yaml"] == files["brand-voice/assets/brand_voice.yaml"]
    assert sorted(unzip(client.get("/shop/skills/export.zip?only=utm_taxonomy", headers=acme))) == ["utm-taxonomy/SKILL.md", "utm-taxonomy/assets/utm_taxonomy.yaml"]
    assert unzip(client.get("/shop/skills/export.zip?account=globex", headers=acme)) == files         # an account names nobody else
    assert client.get("/shop/skills/export.zip?only=tone_of_voice", headers=acme).status_code == 422
    assert client.get("/shop/skills/export.zip?account=nobody", headers=ADMIN).status_code == 404
    assert client.get("/shop/skills/export.zip").status_code == 401
    # from the command line, the same
    out = tmp_path / "acme"
    assert main(["skills", "export", str(out), "--account", "acme"]) == 0 and "as acme reads them" in capsys.readouterr().out
    assert (out / "brand-voice" / "assets" / "brand_voice.yaml").read_text(encoding="utf-8") == files["brand-voice/assets/brand_voice.yaml"]
    assert skills_export.problems(out) == []
    assert main(["skills", "list", "--account", "acme"]) == 0
    listed = capsys.readouterr().out
    assert "the account's own" in listed and "the demo company's" in listed


def test_the_portal_has_the_screen(client):
    portal = client.get("/shop/static/portal.js").text
    assert "VIEWS.workspace = function" in portal and '"Download as Agent Skills"' in portal
    assert portal.count('["workspace", "Workspace", "workspace"]') == 4   # in the navigation and in the search box, for the operator and for an account
