"""Validate a <pdk>.facts.yaml against the role catalog (roles.yaml).

    python facts/validate.py <pdk>.facts.yaml [--json out.json] [--all]

Errors (exit 1): a required role missing; a citation that does not check out (the
cited line must exist, contain the quote, and the quote must contain the value);
a length off the process grid; two drawn layers on one GDS layer/datatype; a
device that requires an undefined layer.
Review items (printed, exit 0): only what needs a person - assumptions (no deck line
backs the value) and concerns (the deck cannot settle it, e.g. a rule that checks nothing).
Info items (in the JSON, printed with --all): resolved automatically - a rule text that
differs from its check (the CHECKED value is used), derived
values, tool-run evidence, extra layer facts.

Facts file format:
    pdk: {name: <PDK>, root: <pdk folder>}
    files: {drc: <path>, lvs: <path>, ...}          # short names; paths may use $root, ~
    facts:
      contact.size:
        value: 65                                    # nm (enforced value)
        source: {file: drc, line: 148, quote: "INTERNAL contact < 0.065", rule: Contact.1}
        documented: {value: 65, source: {...}}       # optional: the rule's text, if it differs
        note: "..."
Sources: {file, line, quote} (checked); {file, key, quote} for JSON/YAML configs
(the key's value must equal quote); {kind: tool_run, file: verify.json, expect: pass};
{kind: absent, reason} (the deck has no such rule; info); {kind: assumption, reason}
(review, unless the same entry has a passing tool_run). A list of sources is allowed. "derived: <how>" marks a
value computed from its sources: the quotes are checked, the arithmetic is reviewed.
"""

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
NUM_RX = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def load_catalog(path=HERE / "roles.yaml"):
    cat = {}
    for group in yaml.safe_load(Path(path).read_text()).values():
        for role, spec in (group or {}).items():
            cat[role] = spec
    return cat


def _norm(s):
    return re.sub(r"\s+", " ", str(s)).strip()


def _quote_in(quote, line):
    """Is quote in line on token boundaries? "< 0.06" must not match inside "< 0.065"."""
    q, l = _norm(quote), _norm(line)
    pat = (r"(?<![\w.])" if re.match(r"[\w.]", q) else "") + re.escape(q) + \
          (r"(?![\w.]*\d)" if re.search(r"[\w.]$", q) else "")
    return re.search(pat, l) is not None


class Checker:
    def __init__(self, facts_path):
        self.path = Path(facts_path).resolve()
        self.doc = yaml.safe_load(self.path.read_text())
        self.root = os.path.expanduser(str((self.doc.get("pdk") or {}).get("root", "")))
        self.files = {k: self._expand(v) for k, v in (self.doc.get("files") or {}).items()}
        self.facts = self.doc.get("facts") or {}
        self.cat = load_catalog()
        self.errors, self.review, self.info = [], [], []
        self._lines = {}

    def _expand(self, p):
        p = str(p).replace("$root", self.root).replace("${root}", self.root)
        p = Path(os.path.expanduser(os.path.expandvars(p)))
        return p if p.is_absolute() else (self.path.parent / p)

    def _file_lines(self, name):
        path = self.files.get(name) or self._expand(name)
        if path not in self._lines:
            # lines end at "\n" only, as grep -n counts them (str.splitlines also splits at form feeds, which
            # pdftotext output is full of, and would shift every later line number)
            self._lines[path] = ([ln.rstrip("\r") for ln in Path(path).read_text(errors="replace").split("\n")]
                                 if Path(path).exists() else None)
        return path, self._lines[path]

    # ---------------------------------------------------------------- sources

    def check_source(self, role, src):
        """Check one source. Returns the quote text it vouches for ('' for non-text sources)."""
        if not isinstance(src, dict):
            self.errors.append(f"{role}: source must be a mapping, got {src!r}")
            return ""
        kind = src.get("kind", "cite")
        if kind == "absent":  # the deck has no such rule: nothing is checked, so nothing can fail
            self.info.append(f"{role}: NO RULE - {src.get('reason', 'searched the deck')}")
            return ""
        if kind == "assumption":
            self.pending_assumptions.append(f"{role}: ASSUMPTION - {src.get('reason', 'no reason given')}")
            return ""
        if kind == "tool_run":
            p = self.files.get(src.get("file")) or self._expand(src.get("file", ""))
            if not p.exists():
                self.errors.append(f"{role}: tool_run evidence {p} not found")
                return ""
            got = json.loads(p.read_text()).get("status")
            if got != src.get("expect", "pass"):
                self.errors.append(f"{role}: tool_run {p} has status {got}, expected {src.get('expect', 'pass')}")
            self.info.append(f"{role}: evidence from a tool run ({p.name}: {got}) - {src.get('reason', '')}")
            return ""
        if "key" in src:  # a value in a JSON/YAML config
            path = self.files.get(src.get("file")) or self._expand(src.get("file", ""))
            if not Path(path).exists():
                self.errors.append(f"{role}: config {path} not found")
                return ""
            data = json.loads(Path(path).read_text()) if str(path).endswith(".json") else \
                yaml.safe_load(Path(path).read_text())
            for part in str(src["key"]).split("."):
                data = data.get(part) if isinstance(data, dict) else None
            if str(data) != str(src.get("quote")):
                self.errors.append(f"{role}: {Path(path).name}:{src['key']} is {data!r}, not {src.get('quote')!r}")
            return str(data)
        path, lines = self._file_lines(src.get("file", ""))
        if lines is None:
            self.errors.append(f"{role}: cited file {path} not found")
            return ""
        line, quote = src.get("line"), src.get("quote")
        if not isinstance(line, int) or not quote:
            self.errors.append(f"{role}: a citation needs an integer line and a quote")
            return ""
        if not 1 <= line <= len(lines):
            self.errors.append(f"{role}: {Path(path).name} has {len(lines)} lines, cited line {line}")
            return ""
        if not _quote_in(quote, lines[line - 1]):
            self.errors.append(f"{role}: {Path(path).name}:{line} does not contain {quote!r} "
                               f"(line is {lines[line - 1].strip()[:100]!r})")
            return ""
        return quote

    def sources(self, role, entry):
        srcs = entry.get("source")
        if srcs is None:
            self.errors.append(f"{role}: no source")
            return []
        srcs = srcs if isinstance(srcs, list) else [srcs]
        self.pending_assumptions = []
        n_err = len(self.errors)
        quotes = [self.check_source(role, s) for s in srcs]
        # An assumption backed by a passing tool run in the same entry is settled: info, not review.
        backed = any(s.get("kind") == "tool_run" for s in srcs if isinstance(s, dict)) and len(self.errors) == n_err
        (self.info if backed else self.review).extend(self.pending_assumptions)
        return quotes

    # ---------------------------------------------------------------- values

    @staticmethod
    def _numbers(text):
        return [float(n) for n in NUM_RX.findall(text)]

    def _in_quotes(self, x, quotes, lengths=True):
        """Is number x (nm, or a plain number) in a quote, as nm or as um (x / 1000)?"""
        cands = [x, x / 1000.0] if lengths else [x]
        for q in quotes:
            for n in self._numbers(q):
                if any(math.isclose(n, c, rel_tol=1e-9, abs_tol=1e-12) for c in cands):
                    return True
        return False

    def _leaf_numbers(self, v):
        if isinstance(v, bool):
            return []
        if isinstance(v, (int, float)):
            return [v]
        if isinstance(v, dict):
            return [n for x in v.values() for n in self._leaf_numbers(x)]
        if isinstance(v, list):
            return [n for x in v for n in self._leaf_numbers(x)]
        return []

    def check_value(self, role, entry, quotes, spec):
        v = entry.get("value")
        if v is None:
            srcs = entry.get("source")
            srcs = srcs if isinstance(srcs, list) else [srcs]
            if not any(isinstance(s, dict) and s.get("kind") == "absent" for s in srcs):
                self.errors.append(f"{role}: no value (null is allowed only with an 'absent' source)")
            return
        kind = (spec or {}).get("kind") or ("layer" if role.startswith(("layer.", "text.")) else "rule")
        if entry.get("derived"):
            self.info.append(f"{role}: DERIVED {v!r} - {entry['derived']}")
            return
        if not any(quotes):
            return  # assumption / tool_run only: already listed for review
        text_quotes = [q for q in quotes if q]
        if kind == "layer":
            if not (isinstance(v, list) and len(v) == 2 and all(isinstance(i, int) for i in v)):
                self.errors.append(f"{role}: layer value must be [layer, datatype], got {v!r}")
                return
            if not self._in_quotes(v[0], text_quotes, lengths=False):
                self.errors.append(f"{role}: GDS layer {v[0]} not in the cited text {text_quotes}")
            if not self._in_quotes(v[1], text_quotes, lengths=False) and not entry.get("note"):
                self.errors.append(f"{role}: datatype {v[1]} not in the cited text; add a note saying why")
        elif kind == "device":
            strings = [s for k, s in v.items() if k in ("model", "lvs_name")] if isinstance(v, dict) else []
            for s in strings:
                if isinstance(s, str) and not any(s.lower() in q.lower() for q in text_quotes):
                    self.errors.append(f"{role}: {s!r} not in the cited text")
            for n in self._leaf_numbers(v):
                if not self._in_quotes(n, text_quotes):
                    self.errors.append(f"{role}: {n} not in the cited text")
        else:
            lengths = not role.startswith("process.gds_db_unit")
            for n in self._leaf_numbers(v):
                if role.endswith("area_min") and self._in_quotes(n / 1e6, text_quotes, lengths=False):
                    continue
                if not self._in_quotes(n, text_quotes, lengths=lengths):
                    self.errors.append(f"{role}: {n} not in the cited text {text_quotes}")

    def check_grid(self, role, entry, spec):
        grid = (self.facts.get("process.grid") or {}).get("value")
        kind = (spec or {}).get("kind")
        if not grid or kind not in ("rule", "enclosure", "table") or role.endswith("area_min"):
            return
        v = entry.get("value")
        if isinstance(v, list):   # table rows: a cut count is not a length
            v = [{k: x for k, x in row.items() if k != "cuts"} if isinstance(row, dict) else row for row in v]
        for n in self._leaf_numbers(v):
            r = n / grid
            if abs(r - round(r)) > 1e-6:
                self.errors.append(f"{role}: {n} nm is off the {grid} nm grid")

    def check_documented(self, role, entry):
        doc = entry.get("documented")
        if not doc:
            return
        quotes = self.sources(role + " (documented)", doc)
        dv = doc.get("value")
        if dv is not None and any(quotes):
            for n in self._leaf_numbers(dv):
                if not self._in_quotes(n, [q for q in quotes if q]):
                    self.errors.append(f"{role} (documented): {n} not in the cited text")
        if dv != entry.get("value"):
            self.info.append(f"{role}: TEXT DIFFERS - using the checked {entry.get('value')!r}; the text says {dv!r}"
                               + (f" ({entry['note']})" if entry.get("note") else ""))

    # ---------------------------------------------------------------- whole file

    def run(self):
        for role, spec in self.cat.items():
            if spec.get("required") and role not in self.facts:
                self.errors.append(f"{role}: required, missing")
        drawn = {}
        for role, entry in self.facts.items():
            spec = self.cat.get(role)
            if spec is None:
                self.info.append(f"{role}: not in the catalog (extra fact)")
            if not isinstance(entry, dict):
                self.errors.append(f"{role}: entry must be a mapping")
                continue
            quotes = self.sources(role, entry)
            self.check_value(role, entry, quotes, spec)
            self.check_grid(role, entry, spec)
            self.check_documented(role, entry)
            if entry.get("concern"):
                self.review.append(f"{role}: CONCERN - {entry['concern']}")
            if role.startswith("layer.") and isinstance(entry.get("value"), list):
                key = tuple(entry["value"])
                if key in drawn:
                    self.errors.append(f"{role}: GDS {list(key)} also used by {drawn[key]}")
                drawn[key] = role
        for d in ("device.nmos", "device.pmos"):
            v = (self.facts.get(d) or {}).get("value") or {}
            for lay in v.get("requires") or []:
                if lay not in self.facts:
                    self.errors.append(f"{d}: refers to {lay}, which is not defined")
        return self


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("facts")
    ap.add_argument("--json", default=None)
    ap.add_argument("--all", action="store_true", help="also list the info items")
    a = ap.parse_args()
    c = Checker(a.facts).run()
    req = [r for r, s in c.cat.items() if s.get("required")]
    have = [r for r in req if r in c.facts]
    print(f"{c.path.name}: {len(c.facts)} facts, {len(have)}/{len(req)} required roles")
    if c.review:
        print(f"Review ({len(c.review)}):")
        for r in c.review:
            print(f"  - {r}")
    print(f"Info: {len(c.info)} items resolved automatically" + (":" if a.all and c.info else
                                                                  " (--all to list)" if c.info else ""))
    if a.all:
        for r in c.info:
            print(f"  - {r}")
    if c.errors:
        print(f"ERRORS ({len(c.errors)}):")
        for e in c.errors:
            print(f"  - {e}")
    else:
        print("No errors.")
    if a.json:
        Path(a.json).write_text(json.dumps({"errors": c.errors, "review": c.review, "info": c.info}, indent=2) + "\n")
    return 1 if c.errors else 0


if __name__ == "__main__":
    sys.exit(main())
