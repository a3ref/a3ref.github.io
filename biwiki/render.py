"""Write the mirror: per-page Markdown + JSON + HTML, combined JSON dumps, and the entry points for agents."""
from __future__ import annotations

import html
import json
import re
import shutil
from collections import Counter, defaultdict
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path

from .fetch import CATEGORIES, TEMPLATES, TOPIC_TITLES, load_cache
from .indexnow import KEY as INDEXNOW_KEY
from .jsonrecord import branches, compact
from .ogimage import SUFFIX as OG_SUFFIX
from .ogimage import OgImages
from .parse import parse_page, parse_topic, script_name, wiki_url
from .report import Report
from .site import PLACEHOLDER, Site, _anchor, heading_id, plain_text, redirect_page

SITE_URL = "https://wiki.arma3.io/"
SCHEMA = Path(__file__).parent / "schema.json"
PAGES_DIR = Path(__file__).parent / "pages"  # the site's own pages, written by hand (Markdown)
KINDS = ["commands", "functions", "topics"]
KIND_LABEL = {"commands": "Scripting Commands", "functions": "Functions", "topics": "Topics"}
TYPE_OF = {"commands": "command", "functions": "function", "topics": "topic"}
KIND_OF = {v: k for k, v in TYPE_OF.items()}
DATA_TYPE_CATEGORIES = {"Data Types", "Magic Types", "Syntactical Helper Types"}
# Topic groups by words in the wiki categories, first match wins; anything else is "General".
# A group's title pattern catches pages that only have the broad "Arma 3: Editing" category, or none.
TOPIC_GROUPS = [
    ("GUI", ["Control Types", "GUI", "Dialog"], None),
    ("Scripting", ["Scripting", "Syntax", "Arrays", "Example Code"], r"Regular Expressions|SQF|Scripting Tags|Simple Expression|Extensions"),
    ("Multiplayer and Server", ["Multiplayer", "Startup Parameters", "Server", "MP Modes"], None),
    ("Mission Editing", ["Mission Editing", "Eden Editor", "2D Editor", "Briefing", "Editor Modules"], r"\bModules\b"),
    ("Tools and File Formats", ["Official Tools", "File Formats", "File extensions", "Terrain", "Modelling", "Texturing"], r"Viewer|Splendid|Utilities"),
    ("Reference Lists", ["Reference Lists", "CfgWeapons", "CfgVehicles", "Moves"], r"CfgVehicles (?!.*[Cc]onfig)|Airport IDs|inputAction|Input Actions"),
    ("Configuration", ["Configuration", "Config", "Assets", "Sound", "Particle", "AI"], r"\bCfg|[Cc]onfig|Named Properties|UserActions"),
    ("Change Logs", ["Change Logs"], r"Change Log"),
    ("Modding", [], r"Addon|\bMod\b|Mod (Handling|Presentation)|P3D|RVMAT|[Tt]exture|Terrain|Vegetation|Trees|UVAnimations|"
                    r"Firegeometry|Porting|Encoding|Lighting|Lights|Occluders|camo|destroyable|Tutorial|DevelopmentSetup"),
    ("Game and Troubleshooting", ["Troubleshooting", "Hints & Tips", "Easter Eggs", "Points of Interest"],
     r"Getting Started|Cheats|Play on|Steam|Crash|Unusual Process Exit|OneDrive|TrackIR|Performance|Difficulty|"
     r"Main Menu|Loading Screens|Soundtrack|Launcher|Experimental Ports|Main Updates|Alternate Reality|Artwork|"
     r"Invaders|Profile|userconfig|Objects\.sav|DLC"),
]
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}


def slug(title: str) -> str:
    """Filesystem- and URL-safe file stem: spaces -> '_', other unsafe bytes -> '~XX'."""
    out = []
    for ch in title.strip():
        if ch == " ":
            out.append("_")
        elif re.match(r"[A-Za-z0-9.\-]", ch):
            out.append(ch)
        else:
            out.append("".join(f"~{b:02X}" for b in ch.encode("utf-8")))
    s = "".join(out)
    return s + "_" if s.upper() in _RESERVED else s


def page_slug(title: str, kind: str, topics: Collection[str] = ()) -> str:
    # "Arma 3: Event Handlers" -> topics/Event_Handlers: shorter, and what an agent would guess; unless
    # ``topics`` (all topic titles) has a page with the shorter title too ("Publisher" and "Arma 3: Publisher")
    short = title.removeprefix("Arma 3: ")
    return slug(short) if kind == "topics" and (short == title or short not in topics) else slug(title)


_INFOBOX_FIELD = re.compile(r"\*\*(?:Authors?|Version|Compatibility|Download):?\*\*")


def summary(md: str, limit: int = 220) -> str:
    """First sentence(s) of a Markdown description as plain text. Blocks that only fill a slot are passed over:
    an infobox field ("**Author:** ..."), a placeholder ("*N/A*", the "/*" of a header comment), a bare version
    badge ("Arma 3 v1.68"); a leading badge or "Description:" label is dropped."""
    # code blocks go first, whole: one with a blank line in it would split into "paragraphs", and its tail
    # ("//--- comment\n```") would read as prose
    md = re.sub(r"(?ms)^[ \t]*(`{3,})[^\n]*\n.*?^[ \t]*\1`*[ \t]*$", "", md)
    blocks = [p for p in md.split("\n\n") if p.strip()]
    paragraphs = [p for p in blocks if not p.lstrip().startswith(("#", ">", "```", "|", "-"))]
    # without prose, the first block that reads as text (a heading or a list); never a table or code
    rest = [p for p in blocks if not p.lstrip().startswith(("|", "```")) and p not in paragraphs]
    text = ""
    for block in paragraphs + rest:
        if _INFOBOX_FIELD.match(block.lstrip()):
            continue
        block = re.sub(r"```.*?```", "", block, flags=re.S)
        block = re.sub(r"^>.*$", "", block, flags=re.M)
        block = re.sub(r"(?m)^(#+|[-*]|\d+\.)\s+", "", block)  # heading and list marks
        text = re.sub(r"^Description:\s*:?\s*", "", re.sub(r"^Arma 3 v\d+(?:\.\d+)*\b\s*", "", plain_text(block)))
        if text and not PLACEHOLDER.fullmatch(text):
            break
        text = ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 3 else cut.rsplit(" ", 1)[0] + "…"


def _indent_continuation(text: str, pad: str = "  ") -> str:
    lines = text.split("\n")
    return "\n".join([lines[0]] + [(pad + l) if l.strip() else "" for l in lines[1:]])


def _yaml_str(v) -> str:
    return json.dumps(v, ensure_ascii=False)


# ---- page Markdown ---------------------------------------------------------------------------------


def page_markdown(rec: dict, resolve) -> str:
    fm = ["---", f"name: {_yaml_str(rec['name'])}", f"type: {rec['type']}"]
    if rec.get("operator"):
        fm.append(f"operator: {_yaml_str(rec['operator'])}")
    fm += [
        f"status: {rec['status']}",
        *([f"replaced_by: {_yaml_str(rec['replaced_by'])}"] if rec["replaced_by"] else []),
        f"groups: {_yaml_str(rec['groups'])}",
        f"arma3_since: {_yaml_str(rec['arma3_since'])}",
        *([f"branch: {_yaml_str(rec['branch'])}"] if rec["branch"] else []),
        f"locality: {_yaml_str(rec['locality'])}",
        f"source: {rec['url']}",
        f"revid: {rec['revid']}",
        f"updated: {rec['updated']}",
        "---",
        "",
        f"# {rec['name']}",
        "",
    ]
    out = fm

    meta = [rec["type"].capitalize()]
    if rec["groups"]:
        meta.append(", ".join(rec["groups"]))
    if rec["arma3_since"]:
        meta.append(f"Arma 3 v{rec['arma3_since']}")
    if rec["since"] and rec["since"]["game"] != "arma3":
        meta.append(f"introduced in {rec['since']['name']} v{rec['since']['version']}")
    if rec["branch"]:
        meta.append(f"branch: {rec['branch']}")
    out.append("*" + " · ".join(meta) + "*")
    warning = status_note(rec, resolve)
    if warning:
        out += ["", warning]
    loc = rec["locality"]
    loc_parts = []
    if loc["argument"]:
        loc_parts.append(f"arguments **{loc['argument']}**")
    if loc["effect"]:
        loc_parts.append(f"effect **{loc['effect']}**")
    if loc["server_exec"]:
        loc_parts.append("**server execution only**")
    if rec["exec"]:
        loc_parts.append(f"executed with **{rec['exec']}**")
    if loc_parts:
        out += ["", "Locality: " + " · ".join(loc_parts)]
    if rec["aliases"]:
        out += ["", "Alias: " + ", ".join(_link(a, resolve) for a in rec["aliases"])]
    out += ["", body_markdown(rec, resolve), ""]

    if rec["notes"]:
        out += ["## Community notes", ""]
        for n in rec["notes"]:
            head = f"**{n['user'] or 'Anonymous'}**" + (f" — {n['date'][:10]}" if n["date"] else "")
            out += [head, "", n["text"], "", "---", ""]
        out.pop(); out.pop()
        out.append("")

    out += ["", f"<sub>Source: [BI Community Wiki — {rec['title']}]({rec['url']}) (revision {rec['revid']}).</sub>", ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out))


def status_note(rec: dict, resolve) -> str:
    """A warning box at the top of deprecated and broken pages, so an agent sees it before the syntax."""
    if rec["status"] == "ok":
        return ""
    what = "deprecated" if rec["status"] == "deprecated" else "listed as broken on the wiki"
    text = f"> [!WARNING]\n> This {rec['type']} is {what}."
    if rec["replaced_by"]:
        text += " Use " + " or ".join(_link(n, resolve) for n in rec["replaced_by"]) + " instead."
    return text


def body_markdown(rec: dict, resolve) -> str:
    """Description, syntax, examples, MP notes and see-also: shared by the .md and .html pages."""
    out: list[str] = []
    if rec["description"]:
        out += ["## Description", "", rec["description"], ""]

    if rec["syntaxes"]:
        out += ["## Syntax", ""]
        many = len(rec["syntaxes"]) > 1
        for i, s in enumerate(rec["syntaxes"], 1):
            if many:
                out += [f"### Syntax {i}", ""]
            notes = [x for x in (s["since"] and f"since {s['since']}", s["effect"] and f"effect: {s['effect']}",
                                 s["exec"] and f"execution: {s['exec']}",
                                 s.get("inferred") and "syntax inferred from the function header") if x]
            if notes:
                out += ["*" + " · ".join(notes) + "*", ""]
            if s["syntax"]:
                out += ["```sqf", s["syntax"], "```", ""]
            if s.get("note"):
                out += [s["note"], ""]
            if s["params"]:
                out += ["**Parameters:**", ""]
                for p in s["params"]:
                    text = p["text"]
                    if p.get("source") == "docblock":
                        text = f"`{p['name']}` — {text}" if p["name"] else text
                    elif p["name"] and text.startswith(p["name"]):
                        text = f"`{p['name']}`" + text[len(p["name"]):]
                    if p["since"]:
                        text += f" *(since {p['since']})*"
                    out.append("- " + _indent_continuation(text))
                out.append("")
            if s["returns"]:
                text = s["returns"]["text"]
                if text.startswith((">", "|", "```")):  # a note, table or code block cannot continue the label's line
                    out += ["**Returns:**", "", text, ""]
                else:
                    out += ["**Returns:** " + _indent_continuation(text, ""), ""]

    if rec["examples"]:
        out += ["## Examples", ""]
        for i, x in enumerate(rec["examples"], 1):
            out += [f"### Example {i}", "", x["text"], ""]

    if rec.get("docblock"):
        out += ["## Function header", "",
                "The comment at the top of the function's file in the game"
                + (f"; this page's {', '.join(rec['filled_from_docblock'])} come from it." if rec["filled_from_docblock"] else "."),
                "", "```sqf", "/*", rec["docblock"]["text"], "*/", "```", ""]

    if rec["multiplayer"]:
        out += ["## Multiplayer", "", rec["multiplayer"], ""]
    if rec["problems"]:
        out += ["## Problems", "", rec["problems"], ""]
    if rec["see_also"]:
        out += ["## See also", "", " · ".join(_link(t, resolve) for t in rec["see_also"]), ""]
    return "\n".join(out).strip()


def topic_markdown(rec: dict) -> str:
    fm = ["---", f"name: {_yaml_str(rec['name'])}", "type: topic"]
    if rec["aliases"]:
        fm.append(f"aliases: {_yaml_str(rec['aliases'])}")
    fm += [f"source: {rec['url']}", f"revid: {rec['revid']}", f"updated: {rec['updated']}", "---", "", f"# {rec['name']}", ""]
    out = fm + [rec["markdown"], "",
                f"<sub>Source: [BI Community Wiki — {rec['title']}]({rec['url']}) (revision {rec['revid']}).</sub>", ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out))


def _link(name: str, resolve) -> str:
    url = resolve(name.replace("_", " "), "")
    return f"[{name}]({url})" if url else name


# ---- build ------------------------------------------------------------------------------------------


class Pages:
    """Every mirrored page by wiki title, plus the redirects that point at topics."""

    def __init__(self, raws: dict[str, dict[int, dict]]):
        self.where: dict[str, tuple[str, str]] = {}  # title -> (kind, slug)
        self.names: dict[str, str] = {}  # title -> name as written in scripts
        self.topics = {v["title"] for v in raws.get("topics", {}).values()}
        for kind, pages in raws.items():
            for v in pages.values():
                self.where[v["title"]] = (kind, self.slug(v["title"], kind))
                self.names[v["title"]] = script_name(v["title"], kind, v["wikitext"])
        for v in raws.get("topics", {}).values():
            for alias in v.get("redirects", []):
                self.where.setdefault(alias, ("topics", self.slug(v["title"], "topics")))

    def slug(self, title: str, kind: str) -> str:
        return page_slug(title, kind, self.topics)

    def resolver(self, ext: str):
        """Links to mirrored pages stay local; others go to the wiki (HTML) or become plain text (Markdown:
        agents cannot open the wiki, so a link there only costs tokens)."""

        def resolve(title: str, anchor: str):
            hit = self.where.get(title)
            if hit:
                return f"../{hit[0]}/{hit[1]}.{ext}" + (f"#{heading_id(anchor)}" if anchor else "")
            return wiki_url(title, anchor) if ext == "html" else None

        return resolve

    def name(self, title: str) -> str:
        return self.names.get(title.replace("_", " "), title)

    def script_names(self) -> dict[str, tuple[str, str]]:
        """lower-case script name -> page, for linking identifiers in code (SQF is case-insensitive)."""
        out = {}
        for title, (kind, s) in self.where.items():
            name = self.names.get(title)
            if kind != "topics" and name and re.fullmatch(r"[A-Za-z_]\w*", name):
                out.setdefault(name.lower(), (kind, s))
        return out


class Writer:
    """Writes a page file and, where the name has capitals, a lower-case alias next to it, because agents
    often guess `setpos.md` while GitHub Pages is case-sensitive. Skipped on case-insensitive filesystems
    (local Windows/macOS builds), where both names are the same file."""

    def __init__(self, out_dir: Path, base_url: str = SITE_URL):
        probe = out_dir / ".CaseProbe"
        out_dir.mkdir(parents=True, exist_ok=True)
        probe.write_text("")
        self.aliases = not (out_dir / ".caseprobe").exists()
        probe.unlink()
        self.base = base_url

    def write(self, target: Path, s: str, ext: str, content: str, title: str = "", alias: str | None = None) -> None:
        """``alias``: the lower-case HTML page when it should not be a redirect to this one (a redirect stub, whose
        alias points at the same target)."""
        (target / f"{s}.{ext}").write_text(content, encoding="utf-8")
        if not self.aliases or s.lower() == s:
            return
        if ext == "html":
            # people get a redirect, search engines an absolute canonical link to the page (indexable: a canonical
            # under noindex is a mixed signal)
            content = alias if alias is not None else redirect_page(
                title=title, text="This page is at", href=f"{s}.html", link=title,
                description=f"{title}: the address with the wiki's capitals.", canonical=f"{self.base}{target.name}/{s}.html")
        (target / f"{s.lower()}.{ext}").write_text(content, encoding="utf-8")


_REDIRECT = re.compile(r"\s*#REDIRECT\s*:?\s*\[\[\s*([^\]|#]*?)\s*(?:#([^\]|]*?)\s*)?(?:\|[^\]]*)?\]\]", re.I)


def redirect_target(wikitext: str) -> tuple[str, str] | None:
    """(title, anchor) a wiki redirect page points at; None for a page with content."""
    m = _REDIRECT.match(wikitext)
    return (re.sub(r"[\s_]+", " ", m.group(1)).strip(), (m.group(2) or "").replace("_", " ").strip()) if m else None


def _redirect_stub(rec: dict, target: tuple[str, str], pages: Pages, base: str) -> str:
    """A wiki redirect that the topic categories pick up (CFG, EXT, ...): a stub that sends people on to the target
    page and gives search engines its address, or, when the target is not mirrored, links to it on the wiki."""
    title, anchor = target
    key = title if title in pages.where else title[:1].upper() + title[1:]
    if key in pages.where:
        kind, s = pages.where[key]
        page = f"../{kind}/{s}.html"
        name = pages.name(key)
        return redirect_page(title=rec["name"], text=f"{rec['name']} is the wiki's redirect to", link=name,
                             href=page + (f"#{heading_id(anchor)}" if anchor else ""), canonical=f"{base}{kind}/{s}.html",
                             description=f"{rec['name']}: the Bohemia Interactive Community Wiki's redirect to {name}.")
    label = f"{title} § {anchor}" if anchor else title
    return redirect_page(title=rec["name"], link=label, href=wiki_url(title, anchor),
                         text=f"{rec['name']} redirects on the Bohemia Interactive Community Wiki to a page this mirror "
                              "does not include:",
                         description=f"{rec['name']}: the Bohemia Interactive Community Wiki's redirect to {label}, "
                                     "a page this mirror does not include.")


def build(raw_dir: Path, out_dir: Path, kinds: list[str] | None = None, dataset: Path | None = None,
          base_url: str = SITE_URL, templates: Path | None = None, og_images: bool = True) -> None:
    """Generate the mirror in ``out_dir``; with ``dataset``, also write the parsed JSON bundles there.

    The wikitext is rendered with the MediaWiki parser port and htmlmd (portrender.PortRenderer), which needs the
    wiki's templates: ``templates``, a JSON file; default ``<raw_dir>/templates.json``, written by the sync.

    ``og_images``: draw each page's preview image (ogimage.py) next to it, in worker processes while the pages
    are parsed; images already in ``out_dir`` with the same inputs are kept. Without them the pages point at the
    site-wide image."""
    kinds = [k for k in (kinds or KINDS) if (raw_dir / f"{k}.json").exists()]
    raws = {k: load_cache(raw_dir / f"{k}.json") for k in kinds}
    make = _renderer_factory(templates, raw_dir, raws)
    pages = Pages(raws)
    resolve_md, resolve_html = pages.resolver("md"), pages.resolver("html")
    site = Site(out_dir, pages.script_names(), KIND_LABEL, base_url, og_images=og_images)
    og = OgImages() if og_images else None
    pending: list[tuple] = []  # HTML is rendered once every record is known (the side navigation lists group siblings)
    writer = Writer(out_dir, base_url)
    redirects: dict[str, tuple[str, str]] = {}  # topic title -> (title, anchor) of the page a wiki redirect points at
    if (out_dir / "groups").exists():
        shutil.rmtree(out_dir / "groups")
    report = Report()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    records: dict[str, list[dict]] = {}
    bundles: dict[str, list[dict]] = {}  # the same records as written to JSON
    slugs: dict[str, str] = {}
    summaries: dict[str, str] = {}
    search: list[list] = []
    index: list[dict] = []
    events: dict[str, list[dict]] = {}  # topic title -> its event handlers (EVENT_PAGES)
    variables: list[dict] = []  # the magic variables (MAGIC_VARIABLES_PAGE)

    for kind in kinds:
        target = out_dir / kind
        if target.exists():
            if og:  # the preview images stay: unchanged ones are not drawn again, the others are overwritten
                for f in target.iterdir():
                    if f.is_dir():
                        shutil.rmtree(f)
                    elif not f.name.endswith(OG_SUFFIX):
                        f.unlink()
            else:
                shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)
        records[kind], bundles[kind] = [], []
        for raw in sorted(raws[kind].values(), key=lambda v: v["title"].lower()):
            s = pages.slug(raw["title"], kind)
            # One broken page must not take the whole site down: record it and move on.
            try:
                md_r = make(resolve_md)
                if kind == "topics":
                    rec, page_md, render_html, short = _topic(raw, md_r, make, resolve_html, site, s)
                else:
                    rec, page_md, render_html, short = _reference(raw, kind, md_r, make, pages, resolve_md, resolve_html, site, s)
                if rec is None:
                    report.add("skipped", raw["title"], kind)
                    continue
            except Exception as e:  # noqa: BLE001 - reported, the build goes on
                report.add("error", raw["title"], kind, note=f"{type(e).__name__}: {e}"[:300])
                continue
            report.check_page(raw["title"], kind, rec, page_md, md_r.unknown, raw["wikitext"])
            writer.write(target, s, "md", page_md)
            # the JSON leaves out what follows from the rest (jsonrecord.py); md, HTML and indexes use the full record
            bundles[kind].append(json_rec := compact(rec))
            writer.write(target, s, "json", json.dumps(json_rec, ensure_ascii=False, separators=(",", ":")))
            pending.append((target, s, rec, render_html))
            if kind == "topics" and (to := redirect_target(raw["wikitext"])):
                redirects[rec["title"]] = to
            elif og:  # drawn by the pool while the next pages are parsed
                syntax = next((x["syntax"] for x in rec.get("syntaxes", []) if x["syntax"]), "")
                og.submit(target / f"{s}{OG_SUFFIX}", rec["name"], "topic" if kind == "topics" else rec["type"],
                          syntax, short)
            slugs[rec["title"]] = s
            summaries[rec["title"]] = short
            search.append([rec["name"], rec["type"][0], f"{kind}/{s}", _short(short, 110), rec.get("operator") or ""])
            records[kind].append(rec)
            index.append(_index_entry(rec, kind, s, short))
            if kind == "topics" and rec["title"] in EVENT_PAGES:
                events[rec["title"]] = event_entries(rec, s)
            if kind == "topics" and rec["title"] == MAGIC_VARIABLES_PAGE:
                variables = variable_entries(rec, s)

        (target / "index.md").write_text(_kind_index(kind, records[kind], slugs), encoding="utf-8")
        site.kind_index(kind, records[kind], slugs, summaries)
        print(f"{kind}: {len(records[kind])} pages written")

    members: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for kind, recs in records.items():
        for r in sorted(recs, key=lambda r: r["name"].lower()):
            for g in r["groups"]:
                members[(kind, g)].append((r["name"], f"{slugs[r['title']]}.html"))
    for target, s, rec, render_html in pending:
        kind = target.name
        group = rec["groups"][0] if rec["groups"] else None
        if rec["title"] in redirects:  # its .md and .json stay as they are: topics.json is a contract
            stub = _redirect_stub(rec, redirects[rec["title"]], pages, base_url)
            writer.write(target, s, "html", stub, rec["name"], alias=stub)
            continue
        doc = render_html(members.get((kind, group)))
        writer.write(target, s, "html", doc, rec["name"])
        if rec["title"] in events:
            # a short anchor the page lacks (a duplicate dropped by _place_anchors): the heading's own id
            ids = set(re.findall(r'\sid="([^"]*)"', doc))
            for e in events[rec["title"]]:
                if e["anchor"] not in ids:
                    e["anchor"] = heading_id(e["section"])
        if rec["title"] == MAGIC_VARIABLES_PAGE:
            for v in variables:
                v["anchor"] = section_anchor(doc, v["section"]) or heading_id(v["section"])
    for v in sorted(variables, key=lambda v: v["name"].lower()):
        search.append([v["name"], "v", v["html"].removesuffix(".html"), _short(v["summary"], 110), "", v["anchor"]])
    event_list = sorted((e for found in events.values() for e in found),
                        key=lambda e: (e["name"].lower(), e["page"], e["section"]))
    for title, name in unlisted_events(event_list, [r for r in records.get("topics", []) if r["title"] in events]):
        report.add("unlisted-event", title, "topics", name)
    for e in event_list:
        search.append([e["name"], "e", e["html"].removesuffix(".html"), _short(e["summary"], 110), "",
                       e["anchor"], e["kind"]])

    # Stamp the data with its newest wiki edit, not the build time, so unchanged data stays byte-identical.
    updated = max((r["updated"] for recs in records.values() for r in recs if r["updated"]), default=None)
    files = {
        f"{k}.json": {"updated": updated, "source": wiki_url(CATEGORIES[k]) if k != "topics" else wiki_url("Main Page"),
                      "count": len(recs), "items": recs}
        for k, recs in bundles.items()
    }
    files["index.json"] = {"updated": updated, "count": len(index), "items": index}
    for name, payload in files.items():
        (out_dir / name).write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        if dataset:
            # one record per line keeps git diffs in the data repository readable
            _write_lines(dataset / name, payload)
    # site only: every event comes from a topic record the data repository already has
    (out_dir / "events.json").write_text(
        json.dumps({"updated": updated, "count": len(event_list), "items": event_list}, ensure_ascii=False,
                   separators=(",", ":")), encoding="utf-8")
    lint = _syntax_index(records, updated)
    (out_dir / "syntax.json").write_text(json.dumps(lint, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    shutil.copyfile(SCHEMA, out_dir / "schema.json")
    if dataset:
        (dataset / "syntax.json").write_text(json.dumps(lint, ensure_ascii=False, indent=0) + "\n", encoding="utf-8",
                                             newline="\n")
        shutil.copyfile(SCHEMA, dataset / "schema.json")

    groups = _group_lists(out_dir, records, slugs, summaries)
    (out_dir / "llms.txt").write_text(_llms_txt(base_url, index, groups, records), encoding="utf-8")
    (out_dir / "llms-full.txt").write_text(_llms_full(base_url, index), encoding="utf-8")
    (out_dir / "names.txt").write_text(_names_txt(base_url, index), encoding="utf-8")
    # Everything is allowed, the .md and .json next to each page too, though they duplicate its HTML: AI crawlers
    # and agents are who they are for, and the HTML carries the canonical link. Revisit if Search Console shows the
    # .md pages indexed in place of the HTML.
    (out_dir / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {base_url}sitemap.xml\n", encoding="utf-8")
    (out_dir / "sitemap.xml").write_text(_sitemap(base_url, records, slugs, groups, set(redirects)), encoding="utf-8")
    (out_dir / f"{INDEXNOW_KEY}.txt").write_text(INDEXNOW_KEY, encoding="utf-8")
    (out_dir / "index.md").write_text(_root_index(kinds, index, now), encoding="utf-8")
    site.home(kinds, records, slugs, now)
    mcp_md = (PAGES_DIR / "mcp.md").read_text(encoding="utf-8")
    (out_dir / "mcp.md").write_text(mcp_md, encoding="utf-8")
    site.mcp(mcp_md)
    site.not_found(base_url)
    site.assets(search)
    health = report.to_json(updated)
    (out_dir / "report.json").write_text(json.dumps(health, ensure_ascii=False, indent=1), encoding="utf-8")
    print("problems:", {k: n for k, n in health["counts"].items() if n} or "none")
    if og:
        drawn, kept = og.close([out_dir / k for k in kinds])
        print(f"preview images: {drawn} drawn, {kept} unchanged")


class MissingTemplates(FileNotFoundError):
    """The build has no templates file to render the pages with."""


def _renderer_factory(templates: Path | None, raw_dir: Path, raws: dict):
    """A callable (resolve, **options) -> portrender.PortRenderer."""
    if templates is None:
        templates = raw_dir / TEMPLATES
    if not Path(templates).is_file():
        raise MissingTemplates(
            f"no templates file {templates}: the pages are rendered with the wiki's templates, which "
            f"`python -m biwiki sync --walk` downloads (a clone of a3ref/data has them in raw/{TEMPLATES}); "
            "or pass --templates <file>")
    from .portrender import PortContext

    return PortContext.load(templates, raw_dir, raws).renderer


def _reference(raw, kind, md_r, make, pages: Pages, resolve_md, resolve_html, site: Site, s: str):
    """A command or function page: (JSON record, Markdown, HTML, summary)."""
    rec_md = parse_page(raw, kind, md_r)
    if rec_md is None:
        return None, "", "", ""
    rec = parse_page(raw, kind, make(None, hard_breaks=False))  # JSON: plain newlines
    rec_html = parse_page(raw, kind, make(resolve_html, code_links=True, anchors=True))
    for r in (rec, rec_md, rec_html):
        _fix_references(r, pages)
    short = summary(rec["description"])
    body, note = body_markdown(rec_html, resolve_html), status_note(rec_html, resolve_html)
    render_html = lambda siblings: site.page(kind, s, rec_html, body, short, note, siblings)  # noqa: E731
    return rec, page_markdown(rec_md, resolve_md), render_html, short


def topic_group(raw: dict) -> str:
    """The first group whose words occur in one of the page's wiki categories or whose pattern matches its title;
    the concept pages picked by hand (TOPIC_TITLES) stay under Scripting."""
    categories = raw.get("categories", [])
    if DATA_TYPE_CATEGORIES & set(categories):
        return "Data Types"
    if "Event Handlers" in raw["title"]:
        return "Event Handlers"
    if raw["title"] in TOPIC_TITLES:
        return "Scripting"
    for group, words, title in TOPIC_GROUPS:
        if any(w in c for c in categories for w in words) or (title and re.search(title, raw["title"])):
            return group
    return "General"


def _topic(raw, md_r, make, resolve_html, site: Site, s: str):
    rec_md = parse_topic(raw, md_r)
    rec = parse_topic(raw, make(None, hard_breaks=False))  # JSON: plain newlines
    rec_html = parse_topic(raw, make(resolve_html, code_links=True, anchors=True))
    group = topic_group(raw)
    for r in (rec, rec_md, rec_html):
        r["groups"] = [group]
    short = summary(rec["markdown"])
    return rec, topic_markdown(rec_md), (lambda siblings: site.topic(s, rec_html, short, siblings)), short


# Topic pages whose leaf sections are event handlers, one per heading ("=== AnimDone ===" or
# "{{ArgTitle|3|Assembled|{{GVI|arma3|2.18}}}}"), and the kind of event; None: the level-3 section names it.
EVENT_PAGES = {
    "Arma 3: Event Handlers": None,
    "Arma 3: Mission Event Handlers": "mission",
    "User Interface Event Handlers": "UI",
    "Arma 3: Eden Editor Event Handlers": None,
}
# level-3 sections of the object and Eden pages, by their first word
EVENT_KIND_OF_SECTION = {"basic": "object", "multiplayer": "multiplayer", "curator": "curator",
                         "useraction": "user action", "projectile": "projectile", "group": "group", "music": "music",
                         "editor": "Eden Editor", "object": "Eden object"}
NOT_EVENTS = {"Config"}  # Eden: how to define handlers in config, a leaf section with a one-word heading
# "AnimDone", "Deleted (Entity) (Arma 3 v1.68)", "onVideoStopped (Arma 2: Operation Arrowhead v1.56)"
_EVENT_HEADING = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)((?: \([^()]*\))*)")
_GAME_VERSION = re.compile(r" \([^()]* v\d[^()]*\)")  # also "(Arma 3 v1.58 Server execution)"
_ICON_LINE = re.compile(r"^(?:(?:Global|Local) (?:argument|effect)|Server execution)+(?:\n|$)")


def event_entries(rec: dict, s: str) -> list[dict]:
    """The event handlers of an event handler page (EVENT_PAGES), for search: name, kind, section and anchor.

    ``anchor`` is the short id the wiki gives an ArgTitle heading ("assembled" for "Assembled (Arma 3 v2.18)"),
    which equals a plain heading's id; ``build`` checks it against the page's HTML."""
    if rec["title"] not in EVENT_PAGES:
        return []
    page_kind, kind, out = EVENT_PAGES[rec["title"]], "event", []
    titled = [x for x in rec["sections"] if x["heading"]]
    for i, sec in enumerate(titled):
        heading, level = sec["heading"], sec["level"]
        if level <= 3:
            kind = page_kind or EVENT_KIND_OF_SECTION.get(heading.split()[0].lower(), "event")
            continue
        leaf = i + 1 == len(titled) or titled[i + 1]["level"] <= level
        m = _EVENT_HEADING.fullmatch(heading)
        if not leaf or not m or m.group(1) in NOT_EVENTS:
            continue
        since = re.search(r" \(Arma 3 v(\d[\d.]*\d)\b", heading)
        out.append({
            "name": m.group(1), "kind": kind, "page": rec["title"], "section": heading,
            "html": f"topics/{s}.html", "anchor": heading_id(_GAME_VERSION.sub("", heading)),
            "md": f"topics/{s}.md", "json": f"topics/{s}.json",
            "summary": event_summary(sec["markdown"]), "arma3_since": since.group(1) if since else None,
        })
    return out


_EVENT_IN_CODE = re.compile(r'\b(?:add(?:Mission|3DEN|MP)?|ctrlAdd|displayAdd)EventHandler\s*\[\s*"(\w+)"', re.I)


def unlisted_events(events: list[dict], pages: list[dict]) -> list[tuple[str, str]]:
    """(page title, name) of events the code on an event handler page adds but no section names: one added to the
    wiki under a heading event_entries does not read ("Fired - new", bold text, a table row) would otherwise be
    missing from search unnoticed. Checked against the events of every page: the mission page's notes add object
    events ("Local"); UI scripts add events without the "on" of their config attribute."""
    known = {n.lower() for e in events for n in (e["name"], re.sub(r"^on(?=[A-Z])", "", e["name"]))}
    return sorted({(p["title"], name) for p in pages for name in _EVENT_IN_CODE.findall(p["markdown"])
                   if name.lower() not in known})


def event_summary(md: str) -> str:
    """First sentence(s) of an event's section: after the locality icons ("Global argument"); for a UI event
    what fires it ("- **Fired on:** ..."), not which controls take it."""
    fired = re.search(r"^- \*\*Fired on:\*\*\s*(.+)$", md, flags=re.M)
    if fired:
        return summary(fired.group(1))
    # an event without prose has only its params list ("- projectile: Object"): no summary rather than that
    md = re.sub(r"(?ms)^[ \t]*(`{3,})[^\n]*\n.*?^[ \t]*\1`*[ \t]*$", "", _ICON_LINE.sub("", md.lstrip()))  # as summary
    prose = [b for b in md.split("\n\n") if not b.lstrip().startswith(("-", "|"))]
    return summary("\n\n".join(prose))


MAGIC_VARIABLES_PAGE = "Magic Variables"  # one variable per heading: "_x", "_y (Arma 3 v2.02)", "thisList"
_VARIABLE_HEADING = re.compile(r"(_?[A-Za-z][A-Za-z0-9_]*)((?: \([^()]*\))*)")


def variable_entries(rec: dict, s: str) -> list[dict]:
    """The magic variables of MAGIC_VARIABLES_PAGE, for search: name, section heading and summary. ``anchor`` is
    filled in by ``build`` from the page's HTML (section_anchor): the wiki's short anchors ("x" for "_x") are not
    derivable from the heading alone."""
    out = []
    for sec in rec["sections"]:
        m = _VARIABLE_HEADING.fullmatch(sec["heading"] or "")
        if m:
            out.append({"name": m.group(1), "section": sec["heading"], "html": f"topics/{s}.html", "anchor": "",
                        "summary": summary(sec["markdown"])})
    return out


_HEADING = re.compile(r'<h[2-6] id="([^"]*)"[^>]*>(?:<span id="([^"]*)"></span>)?(.*?)</h[2-6]>', re.S)


def section_anchor(doc: str, section: str) -> str:
    """The #anchor of the heading reading ``section`` in an HTML page: the wiki's short anchor right inside it
    ("x" for "_x (Arma 3 v2.02)") or else the heading's own id; "" if no heading reads so. A short anchor the wiki
    numbered ("this-2", as "_this" took "this") is passed over for the heading's id."""
    for m in _HEADING.finditer(doc):
        if html.unescape(re.sub(r"<[^>]+>", "", m.group(3))).strip() == section:
            short = m.group(2)
            return short if short and not re.search(r"-\d+$", short) else m.group(1)
    return ""


def _fix_references(rec: dict, pages: Pages) -> None:
    """Wiki links give page titles ("diag fps"); records should name things as scripts do (diag_fps)."""
    rec["see_also"] = [pages.name(t) for t in rec["see_also"]]
    rec["aliases"] = [pages.name(t) for t in rec["aliases"]]
    rec["replaced_by"] = [pages.name(t) for t in rec["replaced_by"]
                          if pages.where.get(t, ("",))[0] in ("commands", "functions") and t != rec["title"]]


def _index_entry(rec: dict, kind: str, s: str, short: str) -> dict:
    if kind == "topics":
        return {"name": rec["name"], "type": "topic", "md": f"{kind}/{s}.md", "json": f"{kind}/{s}.json",
                "groups": rec["groups"], "syntax": [], "summary": short, "arma3_since": None, "locality": None,
                "status": "ok", "operator": None, "aliases": rec["aliases"]}
    return {
        "name": rec["name"],
        "type": rec["type"],
        "md": f"{kind}/{s}.md",
        "json": f"{kind}/{s}.json",
        "groups": rec["groups"],
        "syntax": [x["syntax"] for x in rec["syntaxes"] if x["syntax"]],
        "summary": short,
        "arma3_since": rec["arma3_since"],
        "locality": rec["locality"],
        "status": rec["status"],
        "operator": rec["operator"],
        "aliases": rec["aliases"],
    }


def _syntax_index(records: dict[str, list[dict]], updated) -> dict:
    """Compact lookup for linters and the MCP server: forms, status and replacements of every name."""
    commands, functions = {}, {}
    for r in records.get("commands", []):
        forms = sorted({s["form"] for s in r["syntaxes"] if s["form"]})
        entry = {"name": r["name"], "forms": forms, "status": r["status"],
                 "syntax": [s["syntax"] for s in r["syntaxes"] if s["syntax"]]}
        if r["replaced_by"]:
            entry["replaced_by"] = r["replaced_by"]
        if r["branch"]:
            entry["branch"] = branches(r["branch"])  # ["diag", "prof"]: the wiki writes "diag prof"
        if r["operator"]:
            entry["operator"] = r["operator"]
        commands[(r["operator"] or r["name"]).lower()] = entry
    for r in records.get("functions", []):
        entry = {"name": r["name"], "status": r["status"]}
        if r["replaced_by"]:
            entry["replaced_by"] = r["replaced_by"]
        functions[r["name"].lower()] = entry
    return {"updated": updated, "commands": dict(sorted(commands.items())), "functions": dict(sorted(functions.items()))}


# ---- entry points for agents ---------------------------------------------------------------------------


def _group_lists(out_dir: Path, records, slugs, summaries) -> dict[str, list[tuple[str, str, int]]]:
    """groups/<kind>/<group>.md: small per-group lists an agent can fetch instead of the whole index."""
    root = out_dir / "groups"  # emptied at the start of build(); the HTML group pages live here too
    result: dict[str, list[tuple[str, str, int]]] = {}
    for kind, recs in records.items():
        by_group: dict[str, list[dict]] = defaultdict(list)
        for r in recs:
            for g in r["groups"] or ["Uncategorised"]:
                by_group[g].append(r)
        (root / kind).mkdir(parents=True, exist_ok=True)
        result[kind] = []
        for g in sorted(by_group, key=str.lower):
            gs = slug(g)
            lines = [f"# {g} ({KIND_LABEL[kind].lower()})", ""]
            for r in sorted(by_group[g], key=lambda r: r["name"].lower()):
                flag = "" if r.get("status", "ok") == "ok" else f" **[{r['status']}]**"
                lines.append(f"- [{r['name']}](../../{kind}/{slugs[r['title']]}.md){flag}: {summaries[r['title']]}")
            (root / kind / f"{gs}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            result[kind].append((g, f"groups/{kind}/{gs}.md", len(by_group[g])))
    return result


def _llms_txt(base: str, index: list[dict], groups, records) -> str:
    """https://llmstxt.org/ entry point, kept small enough to read in full (a few thousand tokens)."""
    counts = Counter(e["type"] for e in index)
    out = [
        "# Arma 3 Scripting Reference (a3ref)",
        "",
        f"> Every Arma 3 scripting command ({counts['command']}), function ({counts['function']}) and the core "
        f"topic pages ({counts['topic']}: data types, locality, event handlers, mission editing, configs, GUI, "
        "multiplayer and server, tools, ...) from the Bohemia Interactive "
        "Community Wiki, updated daily and published for AI agents, bots and tools as Markdown and JSON at stable URLs.",
        "",
        "## How to use",
        "",
        f"- One page: `{base}commands/<name>.md`, `{base}functions/<name>.md`, `{base}topics/<name>.md`; "
        "`.json` for structured data. Lower-case paths work too (`commands/setpos.md`).",
        "- Spaces in names become `_`; characters outside `A-Za-z0-9.-` become `~XX` per UTF-8 byte "
        "(the operator page `a != b` is `commands/a_~21~3D_b.md`). Operators are also findable by symbol in index.json.",
        f"- Every name on one line each: {base}names.txt",
        f"- Search by meaning: {base}index.json (name, syntax, one-line summary, groups, locality, status, paths), "
        "or the per-group lists below.",
        f"- Event handlers by name (AnimStateChanged, Draw3D, onLoad, OnCopy): {base}events.json gives each one's kind, "
        "summary, topic page and section heading.",
        "- Check `status` before using a command: `deprecated` and `broken` pages say what to use instead.",
        f"- Everything at once: {base}commands.json, {base}functions.json, {base}topics.json; "
        f"record format {base}schema.json; forms and status of every name for linters: {base}syntax.json",
        f"- Full list of every page with a summary (large): {base}llms-full.txt",
        f"- What changed on the wiki recently: {base}changes.md (also changes.json, Atom feed {base}feed.xml)",
        "- The same data with daily git history: https://github.com/a3ref/data",
        f"- MCP server and Claude Code plugin (search, read pages, lint SQF), with install steps for Claude Code, "
        f"Codex, Antigravity, OpenCode, Cursor and other clients: {base}mcp.md",
        "",
        "## Core topics",
        "",
    ]
    # the scripting concepts in full; the other Arma 3 pages (editing, configs, tools, ...) through their groups
    core = {"Data Types", "Event Handlers"}
    out += [f"- [{e['name']}]({base}{e['md']}): {e['summary']}" for e in index
            if e["type"] == "topic" and (core & set(e["groups"]) or e["name"] in TOPIC_TITLES)]
    for kind in ("topics", "commands", "functions"):
        if kind not in groups:
            continue
        out += ["", f"## {KIND_LABEL[kind]} by group", ""]
        out += [f"- [{g}]({base}{path}) ({n})" for g, path, n in groups[kind]]
    return "\n".join(out) + "\n"


def _llms_full(base: str, index: list[dict]) -> str:
    out = ["# Arma 3 Scripting Reference (a3ref): every page", "",
           f"> The complete list behind {base}llms.txt: every command, function and topic with a one-line summary.", ""]
    for kind in KINDS:
        t = TYPE_OF[kind]
        entries = [e for e in index if e["type"] == t]
        if not entries:
            continue
        out += [f"## {KIND_LABEL[kind]}", ""]
        for e in entries:
            flag = "" if e["status"] == "ok" else f" [{e['status']}]"
            out.append(f"- [{e['name']}]({base}{e['md']}){flag}: {e['summary']}")
        out.append("")
    return "\n".join(out)


def _names_txt(base: str, index: list[dict]) -> str:
    """Every name, one per line; only names whose path does not follow the simple rule carry a path."""
    out = [f"# Arma 3 scripting names. Page: {base}<kind>/<name>.md (or .json). Lines with -> give the exact path.", ""]
    for kind in KINDS:
        t = TYPE_OF[kind]
        out.append(f"## {kind}")
        for e in index:
            if e["type"] != t:
                continue
            simple = e["md"] == f"{kind}/{e['name']}.md"
            label = e["name"] + (f" ({e['operator']})" if e.get("operator") else "")
            out.append(label if simple else f"{label} -> {e['md']}")
        out.append("")
    return "\n".join(out)


def _sitemap(base: str, records: dict[str, list[dict]], slugs: dict[str, str], groups,
             redirects: Collection[str] = ()) -> str:
    """Every indexable page; ``redirects`` (titles) are stubs whose target is listed, or that are noindex."""
    urls = [f"<url><loc>{base}</loc></url>", f"<url><loc>{base}mcp.html</loc></url>"]
    for kind, recs in records.items():
        urls.append(f"<url><loc>{base}{kind}/index.html</loc></url>")
        if kind != "topics":  # topics have no group pages
            urls += [f"<url><loc>{base}{path[:-3]}.html</loc></url>" for _, path, _ in groups.get(kind, [])]
        for r in recs:
            if r["title"] in redirects:
                continue
            # the full time, not the day: IndexNow (indexnow.py) sends a page again when its lastmod changes
            lastmod = f"<lastmod>{r['updated']}</lastmod>" if r["updated"] else ""
            urls.append(f"<url><loc>{base}{kind}/{slugs[r['title']]}.html</loc>{lastmod}</url>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "\n".join(urls) + "\n</urlset>\n")


def _write_lines(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = {k: v for k, v in payload.items() if k != "items"}
    lines = [json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in payload["items"]]
    text = json.dumps(head, ensure_ascii=False)[:-1] + ', "items": [\n' + ",\n".join(lines) + "\n]}\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def _kind_index(kind: str, records: list[dict], slugs: dict[str, str]) -> str:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        for g in r["groups"] or ["Uncategorised"]:
            groups[g].append(r)
    out = [f"# Arma 3 {KIND_LABEL[kind]}", "", f"{len(records)} entries in {len(groups)} groups.", ""]
    out += ["## Groups", ""] + [f"- [{g}](#{_anchor(g)}) ({len(groups[g])})" for g in sorted(groups)] + [""]
    for g in sorted(groups):
        out += [f"## {g}", "", "| Name | Summary |", "|---|---|"]
        for r in groups[g]:
            text = summary(r.get("description") or r.get("markdown", ""), 140).replace("|", "\\|")
            out.append(f"| [{r['name'].replace('|', chr(92) + '|')}]({slugs[r['title']]}.md) | {text} |")
        out.append("")
    return "\n".join(out)


def _root_index(kinds: list[str], index: list[dict], now: str) -> str:
    counts = Counter(e["type"] for e in index)
    out = ["# Arma 3 Scripting Reference (mirror)", "",
           "Generated from the [Bohemia Interactive Community Wiki](https://community.bistudio.com/wiki) "
           f"on {now}.", ""]
    for kind in kinds:
        out.append(f"- [{KIND_LABEL[kind]}]({kind}/index.md) — {counts[TYPE_OF[kind]]} pages")
    out += [
        "",
        "## Machine-readable",
        "",
        "- [`llms.txt`](llms.txt) — start here: how to use the mirror",
        "- [`index.json`](index.json) — every entry: name, syntax, summary, groups, locality, status, paths",
        "- [`names.txt`](names.txt) — every name, one per line",
        *[f"- [`{k}.json`]({k}.json) — all {KIND_LABEL[k].lower()} with full details" for k in kinds],
        "- [`syntax.json`](syntax.json) — forms and status of every name, for linters",
        "- [`schema.json`](schema.json) — JSON Schema of the records",
        "- each page: `<kind>/<name>.md` and `<kind>/<name>.json`",
        "",
    ]
    return "\n".join(out)
