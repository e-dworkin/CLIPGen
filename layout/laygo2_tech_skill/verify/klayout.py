"""KLayout backend (Ruby/Python DSL decks run with klayout -b -r).

Config section:
    backend: klayout
    klayout: {exe: /path/to/klayout}
    drc:
      deck: .../<pdk>.drc
      vars: {input: "{gds}", report: "{report}", topcell: "{top}", ...}   # passed as -rd name=value
      waive: []                     # rule categories not counted (document why in the config)
    lvs:
      deck: .../<pdk>.lvs
      vars: {input: "{gds}", topcell: "{top}", schematic: "{netlist}", report: "{report}",
             target_netlist: "{extracted}", ...}
      fail_patterns: ["Netlists don't match"]   # optional log lines that mean a mismatch

Placeholders: {gds} {top} {netlist} {subckt} {report} {extracted} {rundir}.
Each deck names its own -rd variables, so the config maps them, from the deck's header
or README.

KLayout decks often exit 0 whatever they find (some open-PDK decks do, by design), and
may exit 0 without a report on a bad option. So the exit status is not trusted:
DRC needs a fresh .lyrdb with at least one rule category; LVS needs a fresh
.lvsdb whose cross-reference is read by lvsdb_check.py inside KLayout.
"""

import json
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from . import common

HERE = Path(__file__).resolve().parent
OK_PAIR = ("Match", "MatchWithWarning")


def version(cfg):
    try:
        env = common.tool_env(cfg)
        r = subprocess.run([str(common.tool_exe(cfg, env)), "-b", "-v"], env=env, capture_output=True,
                           text=True, timeout=60)
        return r.stdout.strip() or None
    except Exception:
        return None


def _cmd(exe, deck, vars_, values):
    cmd = [exe, "-b", "-r", deck]
    for k, v in (vars_ or {}).items():
        cmd += ["-rd", f"{k}={common.fill(v, values)}"]
    return cmd


def _values(job, report, extracted=None):
    return {"gds": job["gds"], "top": job["top"], "netlist": job.get("netlist") or "",
            "subckt": job["subckt"], "report": report, "extracted": extracted or "", "rundir": job["rundir"]}


def _deck(cfg, check, env):
    section = cfg.get(check) or {}
    deck = common.resolve_path(cfg, section.get("deck"), env)
    if deck is None:
        raise common.ConfigError(f"{check}.deck is not set")
    if not deck.exists():
        raise common.ConfigError(f"{check} deck {deck} not found")
    return section, deck


def parse_lyrdb(path):
    """(categories, {category: item count}) from a KLayout report database.

    Category names are the full paths ("parent.child") of the leaf categories.
    """
    root = ET.parse(path).getroot()
    cats = []

    def walk(node, prefix):
        for cat in node.findall("category"):
            name = (cat.findtext("name") or "").strip("'")
            full = f"{prefix}.{name}" if prefix else name
            sub = cat.find("categories")
            if sub is not None and sub.findall("category"):
                walk(sub, full)
            else:
                cats.append(full)
    top = root.find("categories")
    if top is not None:
        walk(top, "")
    counts = Counter()
    items = root.find("items")
    for item in (items.findall("item") if items is not None else []):
        counts[(item.findtext("category") or "").strip("'").replace("'.'", ".")] += 1
    return cats, dict(counts)


def run_drc(cfg, job):
    rundir, log = job["rundir"], job["rundir"] / "drc.log"
    try:
        env = common.tool_env(cfg)
        exe = common.tool_exe(cfg, env)
        section, deck = _deck(cfg, "drc", env)
        report = rundir / f"{job['top']}.lyrdb"
        cmd = _cmd(exe, deck, section.get("vars"), _values(job, report))
    except common.ConfigError as e:
        return common.error(None, str(e))
    code, note = common.run_tool(cmd, rundir, env, log, common.timeout_s(cfg))
    if note or not report.exists():
        return common.error(log, note or f"klayout exit status {code}, no report written")
    try:
        cats, counts = parse_lyrdb(report)
    except ET.ParseError as e:
        return common.error(log, f"report {report} is not valid XML: {e}")
    if not cats:
        return common.error(log, "the report has no rule categories, so no rules ran")
    waive = set(section.get("waive") or [])
    failing = {k: v for k, v in sorted(counts.items()) if k not in waive}
    waived = {k: v for k, v in counts.items() if k in waive}
    total = sum(failing.values())
    out = {"status": "pass" if total == 0 else "fail", "violations": total, "rulechecks": len(cats),
           "failing": failing, "report": str(report), "log": str(log), "exit": code}
    if waived:
        out["waived"] = waived
    if code not in (0, None):
        out["note"] = f"klayout exit status {code}"
    return out


def top_pin_errors(top_pairs):
    """Schematic ports whose paired layout net carries a different name (or none).

    KLayout pairs nets by topology, so labels that are swapped between nets the
    topology can't tell apart (an inverter's IN and OUT) still give "Match". Every
    schematic port net must pair with a layout net of the same name (case-insensitive);
    layout names come from labels, which every deck reads, whether or not it makes pins.
    """
    errs = []
    for p in top_pairs:
        for net in p.get("port_nets", []):
            s, l = net["schematic"], net["layout"]
            if l is None or l.lower() != s.lower():
                errs.append(f"schematic port {s} paired with layout net {l}")
    return errs


def run_lvs(cfg, job):
    rundir, log = job["rundir"], job["rundir"] / "lvs.log"
    try:
        env = common.tool_env(cfg)
        exe = common.tool_exe(cfg, env)
        section, deck = _deck(cfg, "lvs", env)
        report, extracted = rundir / f"{job['top']}.lvsdb", rundir / f"{job['top']}_extracted.cir"
        cmd = _cmd(exe, deck, section.get("vars"), _values(job, report, extracted))
    except common.ConfigError as e:
        return common.error(None, str(e))
    code, note = common.run_tool(cmd, rundir, env, log, common.timeout_s(cfg))
    if note or not report.exists():
        return common.error(log, note or f"klayout exit status {code}, no LVS database written")
    check_json = rundir / "lvsdb_check.json"
    ccode, cnote = common.run_tool([exe, "-b", "-r", HERE / "lvsdb_check.py", "-rd", f"lvsdb={report}",
                                    "-rd", f"out={check_json}"], rundir, env, rundir / "lvsdb_check.log", 600)
    if cnote or not check_json.exists():
        return common.error(rundir / "lvsdb_check.log", cnote or "could not read the LVS database")
    chk = json.loads(check_json.read_text())
    if not chk.get("ok"):
        return common.error(log, chk.get("error"))
    pairs = chk["pairs"]
    top_pairs = [p for p in pairs if (p["layout"] or "").lower() == job["top"].lower()
                 or (p["schematic"] or "").lower() == job["subckt"].lower()]
    if not top_pairs:
        return common.error(log, f"no circuit pair for {job['top']}/{job['subckt']} in the LVS database",
                            f"pairs: {pairs[:5]}")
    bad = [p for p in pairs if p["status"] not in OK_PAIR]
    pin_errors = top_pin_errors(top_pairs)
    text = log.read_text(errors="replace")
    hits = [p for p in section.get("fail_patterns") or [] if re.search(re.escape(p), text)]
    result = "match" if not bad and not hits and not pin_errors else "mismatch"
    out = {"status": "pass" if result == "match" else "fail", "result": result, "pairs": pairs,
           "pin_errors": pin_errors,
           "layout_devices": chk.get("layout_devices"), "schematic_devices": chk.get("schematic_devices"),
           "report": str(report), "log": str(log), "exit": code}
    if hits:
        out["fail_patterns_found"] = hits
    return out
