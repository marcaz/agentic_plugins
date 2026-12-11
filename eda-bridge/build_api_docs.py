#!/usr/bin/env python3
"""Build a local, searchable EasyEDA Pro extension API reference from the
@jlceda/pro-api-types index.d.ts file.

Stdlib only. The parser is pragmatic: it relies on the layout of the published
.d.ts (one `declare global { ... }` block, top-level declarations indented by
one tab, members by two tabs, one member per line except multi-line
interface properties and type aliases). It is not a TypeScript parser.

Usage:
    python -I eda-bridge/build_api_docs.py --dts path/to/index.d.ts \
        [--out api_docs] [--gloss api_docs/gloss_en.json] \
        [--version 0.4.30] [--copy-raw] [--dump-untranslated file.json]

Writes ns/*.md, types/*.md, enums.md, api.json and INDEX.md under --out.
--copy-raw copies index.d.ts, LICENSE, README*.md and package.json (as .txt)
from the package directory into <out>/raw. INDEX.md embeds the hand-written
<out>/INDEX_notes.md (answers, guide facts); edit that file, not INDEX.md.

The English gloss file maps an exact Chinese doc line to a short English gloss.
Lines without an entry are written in the original language only. Use
--dump-untranslated after a package update to get the list of new lines.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CJK = re.compile(r"[\u3400-\u9fff\uff00-\uffef\u3000-\u303f]")

# --------------------------------------------------------------------------
# Low-level helpers
# --------------------------------------------------------------------------


def depth_delta(s: str) -> int:
    """Bracket balance of s, ignoring '=>' and string literals."""
    s = s.replace("=>", "")
    s = re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`", "", s)
    d = 0
    for ch in s:
        if ch in "([{<":
            d += 1
        elif ch in ")]}>":
            d -= 1
    return d


def split_top(s: str, sep: str = ",") -> list[str]:
    """Split s at sep characters that are not nested in brackets or strings."""
    out, cur, d, i, q = [], [], 0, 0, None
    while i < len(s):
        ch = s[i]
        if q:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 2
                continue
            if ch == q:
                q = None
        elif ch in "'\"`":
            q = ch
            cur.append(ch)
        elif s.startswith("=>", i):
            cur.append("=>")
            i += 2
            continue
        elif ch in "([{<":
            d += 1
            cur.append(ch)
        elif ch in ")]}>":
            d -= 1
            cur.append(ch)
        elif ch == sep and d == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def find_close(s: str, start: int) -> int:
    """Index of the bracket closing the one at s[start]."""
    d, i, q = 0, start, None
    while i < len(s):
        ch = s[i]
        if q:
            if ch == "\\":
                i += 2
                continue
            if ch == q:
                q = None
        elif ch in "'\"`":
            q = ch
        elif s.startswith("=>", i):
            i += 2
            continue
        elif ch in "([{<":
            d += 1
        elif ch in ")]}>":
            d -= 1
            if d == 0:
                return i
        i += 1
    return -1


# --------------------------------------------------------------------------
# TSDoc
# --------------------------------------------------------------------------

FLAG_TAGS = {"beta", "alpha", "public", "internal", "deprecated"}


def parse_tsdoc(raw: str) -> dict:
    """raw is the text between /** and */."""
    lines = raw.split("\n")
    if len(lines) == 1:
        return {"summary": raw.strip(), "params": {}, "returns": "", "remarks": "",
                "examples": [], "flags": [], "deprecated": None, "other": []}
    clean = []
    for ln in lines:
        ln = re.sub(r"^\s*\*? ?", "", ln, count=1) if ln.strip().startswith("*") else ln.strip()
        clean.append(ln.rstrip())
    doc = {"summary": "", "params": {}, "returns": "", "remarks": "", "examples": [],
           "flags": [], "deprecated": None, "other": []}
    tag, buf, in_code = None, [], False

    def flush():
        text = "\n".join(buf).strip("\n")
        if tag is None:
            doc["summary"] = text.strip()
        elif tag == "param":
            m = re.match(r"(\S+)\s*(?:-\s*)?(.*)", text, re.S)
            if m:
                doc["params"][m.group(1)] = m.group(2).strip()
        elif tag == "returns":
            doc["returns"] = text.strip()
        elif tag == "remarks":
            doc["remarks"] = (doc["remarks"] + "\n\n" + text.strip()).strip()
        elif tag == "example":
            doc["examples"].append(text.strip("\n"))
        elif tag == "deprecated":
            doc["deprecated"] = text.strip()
            doc["flags"].append("deprecated")
        elif tag in FLAG_TAGS:
            doc["flags"].append(tag)
            if text.strip():
                doc["other"].append((tag, text.strip()))
        else:
            doc["other"].append((tag, text.strip()))

    for ln in clean:
        if ln.lstrip().startswith("```"):
            in_code = not in_code
            buf.append(ln)
            continue
        m = None if in_code else re.match(r"@(\w+)\s?(.*)", ln.strip())
        if m:
            flush()
            tag, buf = m.group(1), [m.group(2)]
        else:
            buf.append(ln)
    flush()
    return doc


# --------------------------------------------------------------------------
# Declarations
# --------------------------------------------------------------------------

MEMBER_RE = re.compile(
    r"^(?P<mods>(?:(?:public|private|protected|static|readonly|abstract|async)\s+)*)"
    r"(?P<name>\[[^\]]+\]|[A-Za-z_$][\w$]*)(?P<opt>\?)?\s*(?P<rest>.*)$", re.S)


def parse_params(ps: str) -> list[dict]:
    out = []
    for p in split_top(ps):
        if not p:
            continue
        m = re.match(r"(\.\.\.)?([\w$]+)(\?)?\s*(?::\s*(.*))?$", p, re.S)
        if not m:
            out.append({"name": p, "type": "", "optional": False, "rest": False})
            continue
        typ = (m.group(4) or "any").strip()
        default = None
        if "=" in typ and not typ.startswith("("):
            parts = split_top(typ, "=")
            if len(parts) > 1:
                typ, default = parts[0], "=".join(parts[1:])
        out.append({"name": m.group(2), "type": typ, "optional": bool(m.group(3)),
                    "rest": bool(m.group(1)), "default": default})
    return out


def parse_member(decl: str) -> dict | None:
    decl = decl.strip().rstrip(";,").strip()
    m = MEMBER_RE.match(decl)
    if not m:
        return None
    mods = m.group("mods").split()
    name = m.group("name")
    rest = m.group("rest").strip()
    generics = ""
    if rest.startswith("<"):
        e = find_close(rest, 0)
        generics, rest = rest[: e + 1], rest[e + 1:].strip()
    info = {"name": name, "modifiers": mods, "optional": bool(m.group("opt")),
            "signature": decl}
    if rest.startswith("("):
        e = find_close(rest, 0)
        info["kind"] = "constructor" if name == "constructor" else "method"
        info["generics"] = generics
        info["params"] = parse_params(rest[1:e])
        after = rest[e + 1:].strip()
        info["returns"] = after[1:].strip() if after.startswith(":") else ""
    else:
        info["kind"] = "property"
        info["type"] = rest[1:].strip() if rest.startswith(":") else rest
    return info


def collect_decl(lines: list[str], i: int) -> tuple[str, int]:
    """Collect a possibly multi-line declaration starting at lines[i]; return
    (text, next index). Ends when brackets balance and the line ends with ; or ,
    (or has no terminator but balance is zero)."""
    buf, d = [], 0
    while i < len(lines):
        ln = lines[i]
        buf.append(ln.strip())
        d += depth_delta(ln)
        i += 1
        if d <= 0 and (ln.rstrip().endswith((";", ",")) or d == 0):
            break
    return " ".join(buf), i


def parse_dts(text: str) -> dict:
    lines = text.split("\n")
    result = {"classes": {}, "interfaces": {}, "enums": {}, "types": {}, "consts": {},
              "order": []}
    i, pending_doc, pending_line = 0, None, None
    n = len(lines)

    def take_doc(i):
        # returns (doc_raw, next_i)
        ln = lines[i]
        start = ln.index("/**")
        if "*/" in ln[start:]:
            e = ln.index("*/", start)
            return ln[start + 3: e], i + 1, ln[e + 2:]
        buf = [ln[start + 3:]]
        i += 1
        while i < n and "*/" not in lines[i]:
            buf.append(lines[i])
            i += 1
        e = lines[i].index("*/")
        buf.append(lines[i][:e])
        return "\n".join(buf), i + 1, lines[i][e + 2:]

    while i < n:
        ln = lines[i]
        s = ln.strip()
        if s.startswith("/**"):
            raw, i, tail = take_doc(i)
            pending_doc, pending_line = raw, i
            if tail.strip():
                lines[i - 1] = tail  # inline doc followed by code on the same line
                i -= 1
            continue
        if not s or s.startswith("//") or s in ("declare global {", "export {};", "}"):
            i += 1
            continue
        m = re.match(r"^(?:export\s+)?(?:declare\s+)?(?:abstract\s+)?(class|interface|enum|type|const)\s+([\w$]+)(.*)$", s)
        if not m:
            i += 1
            pending_doc = None
            continue
        kind, name, tail = m.groups()
        doc = parse_tsdoc(pending_doc) if pending_doc is not None else parse_tsdoc("")
        pending_doc = None
        line_no = i + 1
        if kind in ("type", "const"):
            decl, i = collect_decl(lines, i)
            body = decl.split("=", 1)[1].strip().rstrip(";") if kind == "type" else decl
            if kind == "type":
                gm = re.match(r"type\s+[\w$]+\s*(<[^=]*>)?\s*=", decl)
                result["types"][name] = {"name": name, "definition": body, "doc": doc,
                                         "line": line_no, "generics": (gm.group(1) or "") if gm else ""}
            else:
                result["consts"][name] = {"name": name, "decl": decl.rstrip(";"), "doc": doc, "line": line_no}
            result["order"].append((kind, name))
            continue
        header = s
        # header may span lines until '{'
        while not header.rstrip().endswith("{") and i + 1 < n:
            i += 1
            header += " " + lines[i].strip()
        i += 1
        members = []
        mdoc = None
        while i < n:
            ml = lines[i]
            ms = ml.strip()
            if re.match(r"^\t\}\s*;?\s*$", ml) or (ms == "}" and not ml.startswith("\t\t")):
                i += 1
                break
            if ms.startswith("/**"):
                raw, i, tail = take_doc(i)
                mdoc = raw
                if tail.strip():
                    lines[i - 1] = "\t\t" + tail.strip()
                    i -= 1
                continue
            if not ms or ms.startswith("//"):
                i += 1
                continue
            decl, i = collect_decl(lines, i)
            members.append((decl, parse_tsdoc(mdoc) if mdoc is not None else parse_tsdoc(""), i))
            mdoc = None
        entry = {"name": name, "kind": kind, "header": header.rstrip("{ ").strip(), "doc": doc,
                 "line": line_no}
        if kind == "enum":
            vals = []
            for decl, mdoc_, _ in members:
                for part in split_top(decl.rstrip(",")):
                    em = re.match(r"([\w$]+|'[^']*'|\"[^\"]*\")\s*(?:=\s*(.+))?$", part.strip())
                    if em:
                        vals.append({"name": em.group(1).strip("'\""), "value": em.group(2),
                                     "doc": mdoc_})
            # implicit numeric values
            nxt = 0
            for v in vals:
                if v["value"] is None:
                    v["value"] = str(nxt)
                    v["implicit"] = True
                try:
                    nxt = int(v["value"], 0) + 1
                except ValueError:
                    pass
            entry["members"] = vals
            result["enums"][name] = entry
        else:
            hm = re.search(r"(?:extends\s+([^{]+?))?\s*(?:implements\s+([^{]+?))?\s*\{?\s*$", tail)
            entry["generics"] = ""
            gm = re.match(r"\s*(<.*?>)\s*(?:extends|implements|\{)", tail)
            if gm:
                entry["generics"] = gm.group(1)
            ext = re.search(r"extends\s+(.+?)(?:\s+implements|\s*\{)", tail)
            imp = re.search(r"implements\s+(.+?)\s*\{", tail)
            entry["extends"] = [x.strip() for x in split_top(ext.group(1))] if ext else []
            entry["implements"] = [x.strip() for x in split_top(imp.group(1))] if imp else []
            mem = []
            for decl, mdoc_, _ in members:
                pm = parse_member(decl)
                if pm is None:
                    pm = {"name": decl, "kind": "unparsed", "signature": decl, "modifiers": []}
                pm["doc"] = mdoc_
                mem.append(pm)
            entry["members"] = mem
            (result["classes"] if kind == "class" else result["interfaces"])[name] = entry
        result["order"].append((kind, name))
    return result


# --------------------------------------------------------------------------
# Gloss
# --------------------------------------------------------------------------


class Gloss:
    def __init__(self, table: dict[str, str]):
        self.t = table
        self.missing: set[str] = set()

    def line(self, s: str) -> str:
        st = s.strip()
        if not st or not CJK.search(st):
            return s
        g = self.t.get(st)
        if g:
            return f"{s} [{g}]"
        self.missing.add(st)
        return s

    def text(self, s: str) -> str:
        """Gloss every line outside code fences."""
        if not s:
            return s
        out, code = [], False
        for ln in s.split("\n"):
            if ln.strip().startswith("```"):
                code = not code
                out.append(ln)
                continue
            out.append(ln if code else self.line(ln))
        return "\n".join(out)

    def plain(self, s: str) -> str:
        st = (s or "").strip()
        return self.t.get(st, "") if CJK.search(st) else st


def doc_lines_for_gloss(doc: dict) -> list[str]:
    out = []
    for key in ("summary", "returns", "remarks"):
        out += [x.strip() for x in (doc.get(key) or "").split("\n")]
    for v in doc.get("params", {}).values():
        out += [x.strip() for x in v.split("\n")]
    if doc.get("deprecated"):
        out.append(doc["deprecated"].strip())
    for _, v in doc.get("other", []):
        out += [x.strip() for x in v.split("\n")]
    return [x for x in out if x and CJK.search(x) and not x.startswith("```")]


# --------------------------------------------------------------------------
# Markdown output
# --------------------------------------------------------------------------


def md_escape_cell(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ")


def flags_str(doc: dict) -> str:
    fl = [f for f in doc.get("flags", []) if f != "public"]
    return " ".join(f"`@{f}`" for f in dict.fromkeys(fl))


def render_doc_block(doc: dict, g: Gloss, params: list[dict] | None = None,
                     returns_type: str | None = None) -> list[str]:
    out = []
    fl = flags_str(doc)
    if fl:
        out.append(f"Flags: {fl}")
        out.append("")
    if doc.get("deprecated"):
        out.append(f"**Deprecated:** {g.text(doc['deprecated'])}")
        out.append("")
    if doc.get("summary"):
        out.append(g.text(doc["summary"]))
        out.append("")
    for tag, v in doc.get("other", []):
        out.append(f"*@{tag}* {g.text(v)}")
        out.append("")
    if params:
        out.append("| Parameter | Type | Optional | Description |")
        out.append("|---|---|---|---|")
        for p in params:
            d = doc.get("params", {}).get(p["name"], "")
            nm = ("..." if p.get("rest") else "") + p["name"]
            opt = "yes" if p.get("optional") or p.get("default") is not None else ""
            if p.get("default") is not None:
                opt += f" (default `{p['default']}`)"
            out.append(f"| `{nm}` | `{md_escape_cell(p['type'])}` | {opt} | {md_escape_cell(g.text(d))} |")
        # params documented but not in signature
        extra = [k for k in doc.get("params", {}) if k not in {p["name"] for p in params}]
        for k in extra:
            label = "field of " + k.split(".")[0] if "." in k else "doc only"
            out.append(f"| `{k}` ({label}) | | | {md_escape_cell(g.text(doc['params'][k]))} |")
        out.append("")
    if returns_type is not None:
        r = f"**Returns:** `{returns_type}`" if returns_type else "**Returns:**"
        if doc.get("returns"):
            r += " — " + g.text(doc["returns"]).replace("\n", " ")
        out.append(r)
        out.append("")
    if doc.get("remarks"):
        out.append("**Remarks:**")
        out.append("")
        for ln in g.text(doc["remarks"]).split("\n"):
            out.append("> " + ln if ln.strip() else ">")
        out.append("")
    for ex in doc.get("examples", []):
        out.append("**Example:**")
        out.append("")
        out.append(ex)
        out.append("")
    return out


def render_members(entry: dict, g: Gloss, include_private: bool = False) -> list[str]:
    out = []
    props = [m for m in entry["members"] if m["kind"] == "property"]
    methods = [m for m in entry["members"] if m["kind"] in ("method", "constructor", "unparsed")]

    def hidden(m):
        return not include_private and ("private" in m.get("modifiers", [])
                                        or "internal" in m["doc"].get("flags", []))

    vis_props = [m for m in props if not hidden(m)]
    if vis_props:
        out.append("## Properties")
        out.append("")
        out.append("| Name | Type | Description |")
        out.append("|---|---|---|")
        for m in vis_props:
            nm = m["name"] + ("?" if m.get("optional") else "")
            mods = " ".join(x for x in m.get("modifiers", []) if x != "public")
            if mods:
                nm = f"{mods} {nm}"
            d = g.text(m["doc"].get("summary", ""))
            fl = flags_str(m["doc"])
            if m["doc"].get("remarks"):
                d += " — " + g.text(m["doc"]["remarks"])
            out.append(f"| `{md_escape_cell(nm)}` | `{md_escape_cell(m['type'])}` | {md_escape_cell((fl + ' ' + d).strip())} |")
        out.append("")
    vis = [m for m in methods if not hidden(m)]
    if vis:
        out.append("## Methods")
        out.append("")
        names = list(dict.fromkeys(m["name"] for m in vis))
        out.append("Index: " + ", ".join(f"[{n}](#{anchor(n)})" for n in names))
        out.append("")
        seen = {}
        for m in vis:
            k = seen.get(m["name"], 0)
            seen[m["name"]] = k + 1
            title = m["name"] + (f" (overload {k + 1})" if k else "")
            out.append(f"### {title}")
            out.append("")
            out.append("```ts")
            out.append(m["signature"] + ";")
            out.append("```")
            out.append("")
            out += render_doc_block(m["doc"], g, m.get("params", []),
                                    m.get("returns", "") if m["kind"] == "method" else None)
    hid = [m for m in entry["members"] if hidden(m)]
    if hid:
        out.append("## Private / internal members (not for extension use)")
        out.append("")
        for m in hid:
            out.append(f"- `{md_escape_cell(m['signature'])}`")
        out.append("")
    return out


def anchor(name: str) -> str:
    return re.sub(r"[^\w\- ]", "", name.lower()).replace(" ", "-")


# --------------------------------------------------------------------------
# Main build
# --------------------------------------------------------------------------


def build(dts: Path, out: Path, gloss_path: Path | None, version: str, dump: Path | None) -> dict:
    text = dts.read_text(encoding="utf-8")
    api = parse_dts(text)
    table = {}
    if gloss_path and gloss_path.exists():
        table = json.loads(gloss_path.read_text(encoding="utf-8"))
    g = Gloss(table)

    # namespaces = properties of class EDA
    eda = api["classes"].get("EDA")
    ns = {}
    if eda:
        for m in eda["members"]:
            if m["kind"] == "property" and "public" in m["modifiers"]:
                ns[m["name"]] = m["type"].strip()
    ns_classes = set(ns.values())

    (out / "ns").mkdir(parents=True, exist_ok=True)
    (out / "types").mkdir(parents=True, exist_ok=True)
    for d in ("ns", "types"):
        for f in (out / d).glob("*.md"):
            f.unlink()

    hdr = f"<!-- Generated by eda-bridge/build_api_docs.py from @jlceda/pro-api-types {version}. Do not edit by hand. -->"

    # ---------------- namespace files
    for prop, cls in ns.items():
        c = api["classes"].get(cls)
        lines = [hdr, f"# eda.{prop} — class {cls}", ""]
        if not c:
            lines.append("Class definition not found in the .d.ts.")
        else:
            lines.append(f"Source: `raw/index.d.ts` line {c['line']}. Declaration: `{c['header']}`")
            lines.append("")
            lines += render_doc_block(c["doc"], g)
            lines += render_members(c, g)
        (out / "ns" / f"{cls}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---------------- interfaces and non-namespace classes -> types/
    for name, e in list(api["interfaces"].items()) + [(k, v) for k, v in api["classes"].items() if k not in ns_classes]:
        lines = [hdr, f"# {e['kind']} {name}", ""]
        lines.append(f"Source: `raw/index.d.ts` line {e['line']}. Declaration: `{e['header']}`")
        lines.append("")
        lines += render_doc_block(e["doc"], g)
        lines += render_members(e, g)
        (out / "types" / f"{name}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---------------- enums.md
    L = [hdr, "# Enums and type aliases", "",
         f"From @jlceda/pro-api-types {version}. Each enum lists member, value and description. "
         "Implicit numeric values (no initializer in the source) are marked *(implicit)*.", "",
         "## Enums", ""]
    for name in sorted(api["enums"]):
        e = api["enums"][name]
        L.append(f"### {name}")
        L.append("")
        L.append(f"Source line {e['line']}. " + (g.text(e['doc'].get('summary', '')).replace("\n", " ")))
        fl = flags_str(e["doc"])
        if fl:
            L.append("")
            L.append(f"Flags: {fl}")
        if e["doc"].get("remarks"):
            L.append("")
            L += ["> " + x for x in g.text(e["doc"]["remarks"]).split("\n")]
        L.append("")
        L.append("| Member | Value | Description |")
        L.append("|---|---|---|")
        for v in e["members"]:
            val = v["value"] + (" *(implicit)*" if v.get("implicit") else "")
            d = g.text(v["doc"].get("summary", ""))
            fl = flags_str(v["doc"])
            L.append(f"| `{v['name']}` | `{md_escape_cell(val)}` | {md_escape_cell((fl + ' ' + d).strip())} |")
        L.append("")
    L += ["## Type aliases", ""]
    for name in sorted(api["types"]):
        t = api["types"][name]
        L.append(f"### {name}")
        L.append("")
        L.append(f"Source line {t['line']}. " + g.text(t["doc"].get("summary", "")).replace("\n", " "))
        fl = flags_str(t["doc"])
        if fl:
            L.append(f"Flags: {fl}")
        L.append("")
        L.append("```ts")
        L.append(f"type {name}{t['generics']} = {t['definition']};")
        L.append("```")
        L.append("")
        if t["doc"].get("remarks"):
            L += ["> " + x for x in g.text(t["doc"]["remarks"]).split("\n")]
            L.append("")
    (out / "enums.md").write_text("\n".join(L) + "\n", encoding="utf-8")

    # ---------------- api.json
    def jdoc(d):
        return {"summary": d.get("summary", ""), "summary_en": g.plain(d.get("summary", "")),
                "remarks": d.get("remarks", ""), "returns": d.get("returns", ""),
                "deprecated": d.get("deprecated"), "flags": list(dict.fromkeys(d.get("flags", []))),
                "examples": d.get("examples", [])}

    def jmembers(e):
        meths, props = [], []
        for m in e["members"]:
            if m["kind"] in ("method", "constructor"):
                meths.append({
                    "name": m["name"], "signature": m["signature"], "modifiers": m["modifiers"],
                    "generics": m.get("generics", ""),
                    "params": [{"name": p["name"], "type": p["type"], "optional": p["optional"] or p.get("default") is not None,
                                "rest": p["rest"], "doc": m["doc"]["params"].get(p["name"], ""),
                                "doc_en": g.plain(m["doc"]["params"].get(p["name"], ""))}
                               for p in m["params"]],
                    "returns": m.get("returns", ""), "returns_doc": m["doc"].get("returns", ""),
                    "doc": m["doc"].get("summary", ""), "doc_en": g.plain(m["doc"].get("summary", "")),
                    "remarks": m["doc"].get("remarks", ""),
                    "beta": "beta" in m["doc"]["flags"], "alpha": "alpha" in m["doc"]["flags"],
                    "deprecated": m["doc"].get("deprecated"),
                    "internal": "internal" in m["doc"]["flags"] or "private" in m["modifiers"],
                    "examples": m["doc"].get("examples", []),
                })
            else:
                props.append({"name": m["name"], "type": m.get("type", ""), "optional": m.get("optional", False),
                              "modifiers": m.get("modifiers", []), "doc": m["doc"].get("summary", ""),
                              "doc_en": g.plain(m["doc"].get("summary", "")),
                              "unparsed": m["kind"] == "unparsed"})
        return meths, props

    J = {"package": "@jlceda/pro-api-types", "version": version, "namespaces": {}, "interfaces": {},
         "enums": {}, "enum_docs": {}, "types": {}}
    for prop, cls in ns.items():
        c = api["classes"].get(cls)
        if not c:
            continue
        meths, props = jmembers(c)
        J["namespaces"][prop] = {"class": cls, "doc": jdoc(c["doc"]), "implements": c["implements"],
                                 "methods": meths, "properties": props, "line": c["line"]}
    for name, e in api["interfaces"].items():
        meths, props = jmembers(e)
        J["interfaces"][name] = {"kind": "interface", "extends": e["extends"], "generics": e["generics"], "doc": jdoc(e["doc"]),
                                 "methods": meths, "properties": props, "line": e["line"]}
    for name, e in api["classes"].items():
        if name in ns_classes:
            continue
        meths, props = jmembers(e)
        # Primitive object types (IPCB_PrimitiveLine, ...) are declared as classes in the .d.ts;
        # they are listed with the interfaces, marked kind "class".
        J["interfaces"][name] = {"kind": "class", "extends": e["extends"], "implements": e["implements"],
                                 "generics": e["generics"], "doc": jdoc(e["doc"]),
                                 "methods": meths, "properties": props, "line": e["line"]}
    for name, e in api["enums"].items():
        vals = {}
        for v in e["members"]:
            raw = v["value"]
            try:
                val = int(raw, 0)
            except (ValueError, TypeError):
                val = raw.strip("'\"") if raw and raw[0] in "'\"" else raw
            vals[v["name"]] = val
        J["enums"][name] = vals
        J["enum_docs"][name] = {"doc": jdoc(e["doc"]),
                                "members": {v["name"]: {"doc": v["doc"].get("summary", ""),
                                                        "doc_en": g.plain(v["doc"].get("summary", ""))}
                                            for v in e["members"]}}
    for name, t in api["types"].items():
        J["types"][name] = t["generics"] and f"{t['generics']} {t['definition']}" or t["definition"]
    J["type_docs"] = {n: jdoc(t["doc"]) for n, t in api["types"].items()}
    (out / "api.json").write_text(json.dumps(J, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---------------- untranslated dump
    allstrings = set()
    for coll in ("classes", "interfaces", "enums", "types"):
        for e in api[coll].values():
            allstrings.update(doc_lines_for_gloss(e["doc"]))
            for m in e.get("members", []):
                allstrings.update(doc_lines_for_gloss(m["doc"]))
    missing = sorted(s for s in allstrings if s not in table)
    if dump:
        dump.write_text(json.dumps(missing, ensure_ascii=False, indent=0), encoding="utf-8")

    stats = {
        "namespaces": len(ns),
        "namespace_methods": sum(len(v["methods"]) for v in J["namespaces"].values()),
        "classes_total": len(api["classes"]),
        "interfaces": len(api["interfaces"]),
        "enums": len(api["enums"]),
        "types": len(api["types"]),
        "consts": len(api["consts"]),
        "unparsed_members": sum(1 for coll in ("classes", "interfaces") for e in api[coll].values()
                                for m in e["members"] if m["kind"] == "unparsed"),
        "doc_lines_cjk": len(allstrings),
        "doc_lines_without_gloss": len(missing),
    }
    return {"api": api, "ns": ns, "stats": stats, "json": J}


# --------------------------------------------------------------------------
# INDEX.md and raw/
# --------------------------------------------------------------------------

RAW_FILES = ("index.d.ts", "LICENSE", "README.md", "README.en.md", "package.json")


def copy_raw(dts: Path, out: Path, version: str) -> None:
    """Copy the package's text files (never anything executable) to out/raw."""
    import datetime
    import shutil
    raw = out / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    src = dts.parent
    if src.resolve() == raw.resolve():
        return
    copied = []
    for name in RAW_FILES:
        f = src / name
        if f.is_file():
            dst = raw / name
            if name == "package.json":
                dst = raw / "package.json.txt"  # metadata only; renamed so nothing treats raw/ as a package
            shutil.copyfile(f, dst)
            copied.append(dst.name)
    (raw / "SOURCE.md").write_text(
        f"# Source\n\nnpm package `@jlceda/pro-api-types` version {version}, "
        f"tarball https://registry.npmjs.org/@jlceda/pro-api-types/-/pro-api-types-{version}.tgz\n\n"
        f"Copied {datetime.date.today().isoformat()} by build_api_docs.py: {', '.join(copied)}.\n"
        "License: Apache-2.0 (see LICENSE). Files are verbatim; package.json is stored as package.json.txt.\n",
        encoding="utf-8")


GROUPS = [("IPCB_", "PCB"), ("ISCH_", "Schematic"), ("IPNL_", "Panel"), ("ILIB_", "Library"),
          ("IDMT_", "Document tree / project"), ("ISYS_", "System"), ("", "Other")]


def build_index(r: dict, out: Path, g: Gloss, version: str, notes: Path | None) -> None:
    api, ns, J = r["api"], r["ns"], r["json"]
    L = [f"<!-- Generated by eda-bridge/build_api_docs.py. Hand-written sections come from {notes.name if notes else 'notes'}; edit that file, not this one. -->",
         f"# EasyEDA Pro extension API reference (local copy, @jlceda/pro-api-types {version})", "",
         "Generated from the TSDoc comments in `raw/index.d.ts`, the same source as "
         "prodocs.easyeda.com/en/api/reference. Original comments are Chinese; each Chinese line is followed by an "
         "English gloss in [brackets] (machine-assisted, from `gloss_en.json`). Code in examples is verbatim.", "",
         "## How to search", "",
         "| Job | Where |", "|---|---|",
         "| What can `eda.xxx` do? | table below, then `ns/<Class>.md` |",
         "| Methods of a primitive object (getState_*, setState_*, toAsync, done, rebuild*) | `types/IPCB_Primitive*.md`, `types/ISCH_Primitive*.md` |",
         "| Enum values, layer ids, type alias definitions | `enums.md` |",
         "| Exact text of the declaration | `raw/index.d.ts` (line numbers are given in every file) |",
         "| Load from Python | `api.json` |", "",
         "Grep patterns (run from `eda-bridge/api_docs`):", "",
         "```sh",
         "grep -rn \"public create(\" ns/PCB_PrimitiveVia.md      # one method",
         "grep -rln \"rebuildCopperRegion\" ns types             # which files mention a name",
         "grep -n \"^### EPCB_LayerId\" -A 80 enums.md            # one enum with values",
         "grep -rn -i \"teardrop\\|via\" --include=*.md .          # English glosses are searchable",
         "grep -n \"public \\w*(\" raw/index.d.ts | grep PrimitivePour   # raw declarations",
         "python -I -c \"import json;a=json.load(open('api.json',encoding='utf-8'));print([m['signature'] for m in a['namespaces']['pcb_PrimitiveVia']['methods']])\"",
         "```", "",
         "Flags: `@beta` / `@alpha` APIs may change; `@deprecated` gives the EDA version it goes away. "
         "Private and `@internal` members are listed at the end of each file only.", ""]
    if notes and notes.exists():
        L.append(notes.read_text(encoding="utf-8").rstrip())
        L.append("")
    L += ["## Namespaces on the global `eda` object", "",
          "| Namespace | Class | Purpose | Methods |", "|---|---|---|---|"]
    for prop, cls in ns.items():
        c = api["classes"].get(cls)
        summ = (c["doc"].get("summary", "") if c else "").split("\n")[0]
        en = g.plain(summ)
        purpose = summ + (f" [{en}]" if en and en != summ else "")
        fl = flags_str(c["doc"]) if c else ""
        nm = len([m for m in J["namespaces"].get(prop, {}).get("methods", []) if not m["internal"]])
        L.append(f"| `eda.{prop}` | [{cls}](ns/{cls}.md) | {md_escape_cell((fl + ' ' + purpose).strip())} | {nm} |")
    L.append("")
    L += ["## Interfaces and object classes", "",
          "Primitive objects such as `IPCB_PrimitiveLine` are declared as classes in the .d.ts; they are listed here with the interfaces.", ""]
    ns_classes = set(ns.values())
    names = sorted(list(api["interfaces"]) + [k for k in api["classes"] if k not in ns_classes])
    used = set()
    for pre, title in GROUPS:
        items = [n for n in names if n not in used and (n.startswith(pre) if pre else True)]
        if not items:
            continue
        used.update(items)
        L += [f"### {title}" + (f" (`{pre}*`)" if pre else ""), "", "| Name | Kind | Description |", "|---|---|---|"]
        for n in items:
            e = api["interfaces"].get(n) or api["classes"].get(n)
            summ = e["doc"].get("summary", "").split("\n")[0]
            en = g.plain(summ)
            L.append(f"| [{n}](types/{n}.md) | {e['kind']} | {md_escape_cell(summ + (f' [{en}]' if en and en != summ else ''))} |")
        L.append("")
    L += ["## Enums", "", "All in [enums.md](enums.md).", "", "| Enum | Members | Description |", "|---|---|---|"]
    for n in sorted(api["enums"]):
        e = api["enums"][n]
        summ = e["doc"].get("summary", "").split("\n")[0]
        en = g.plain(summ)
        L.append(f"| [{n}](enums.md#{anchor(n)}) | {len(e['members'])} | {md_escape_cell(summ + (f' [{en}]' if en and en != summ else ''))} |")
    L += ["", "## Type aliases", "", "| Type | Description |", "|---|---|"]
    for n in sorted(api["types"]):
        t = api["types"][n]
        summ = t["doc"].get("summary", "").split("\n")[0]
        en = g.plain(summ)
        L.append(f"| [{n}](enums.md#{anchor(n)}) | {md_escape_cell(summ + (f' [{en}]' if en and en != summ else ''))} |")
    L += ["", "## Counts", ""]
    for k, v in r["stats"].items():
        L.append(f"- {k}: {v}")
    (out / "INDEX.md").write_text("\n".join(L) + "\n", encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dts", required=True, type=Path)
    here = Path(__file__).resolve().parent
    ap.add_argument("--out", type=Path, default=here / "api_docs")
    ap.add_argument("--gloss", type=Path, default=None, help="default: <out>/gloss_en.json")
    ap.add_argument("--version", default="unknown")
    ap.add_argument("--dump-untranslated", type=Path, default=None)
    ap.add_argument("--copy-raw", action="store_true",
                    help="copy index.d.ts, LICENSE, README*.md, package.json (as .txt) from the package dir to <out>/raw")
    ap.add_argument("--notes", type=Path, default=None,
                    help="hand-written markdown inserted into INDEX.md (default <out>/INDEX_notes.md)")
    a = ap.parse_args(argv)
    gloss = a.gloss or (a.out / "gloss_en.json")
    if a.copy_raw:
        copy_raw(a.dts, a.out, a.version)
    r = build(a.dts, a.out, gloss, a.version, a.dump_untranslated)
    build_index(r, a.out, Gloss(json.loads(gloss.read_text(encoding="utf-8")) if gloss.exists() else {}),
                a.version, a.notes or (a.out / "INDEX_notes.md"))
    print(json.dumps(r["stats"], indent=1))
    return r


if __name__ == "__main__":
    main()
