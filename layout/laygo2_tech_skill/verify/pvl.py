"""PVL backend: Cadence Pegasus and PVS (same deck language, same options we use).

Config section:
    backend: pegasus            # or pvs
    pegasus: {exe: .../pegasus, extra_args: []}      # or pvs: {exe: .../pvs}
    drc: {deck: ..., defines: [NAME, ...], waive: []}
    lvs: {deck: ..., defines: [...], link_includes: true}

The decks' own layout_path / layout_primary / results_db statements are overridden
on the command line (-gds, -top_cell, -ascrdb; the tools print "Cmd-line override").
#define switches need a small wrapper deck that defines them and includes the deck.

The tools run with the run folder as the current directory, so a deck that
includes a file by a relative path (e.g. a control file next to the deck) would
not find it. With link_includes (default true), each
relative include of the top deck file is symlinked into the run folder.

A run is never a pass on its exit status or a zero count alone: Pegasus prints
"Total DRC Results : 0" after a license failure. DRC needs a fresh summary with
executed rulechecks and no "ABNORMAL EXIT" banner.
"""

import re
import subprocess
from pathlib import Path

from . import common

INCLUDE_RX = re.compile(r'^\s*include\s+"?([^";\s]+)"?\s*;?', re.I | re.M)
RULECHECK_RX = re.compile(r"^RULECHECK\s+(\S+)\s+\.+\s+Total Result\s+(\d+)\s*\(\s*(\d+)\s*\)", re.M)
ABNORMAL_RX = re.compile(r"ABNORMAL EXIT|finished abnormally|terminating run", re.I)


def version(cfg):
    try:
        env = common.tool_env(cfg)
        r = subprocess.run([str(common.tool_exe(cfg, env)), "-version"], env=env, capture_output=True,
                           text=True, timeout=120)
        lines = [l for l in (r.stdout + r.stderr).splitlines() if re.search(r"\d+\.\d+", l)]
        return lines[0].strip() if lines else None
    except Exception:
        return None


def _deck(cfg, check, env):
    section = cfg.get(check) or {}
    deck = common.resolve_path(cfg, section.get("deck"), env)
    if deck is None:
        raise common.ConfigError(f"{check}.deck is not set")
    if not deck.exists():
        raise common.ConfigError(f"{check} deck {deck} not found")
    return section, deck


def link_includes(deck, rundir):
    """Symlink the top deck's relative includes into rundir. Returns the linked names."""
    linked = []
    text = Path(deck).read_text(errors="replace")
    for m in INCLUDE_RX.finditer(text):
        rel = m.group(1)
        if rel.startswith(("/", "$", "~")):
            continue
        src = (Path(deck).parent / rel).resolve()
        dst = Path(rundir) / rel
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.symlink_to(src)
            linked.append(rel)
    return linked


def prepare_deck(section, deck, rundir, check):
    """The deck to run: the deck itself, or a wrapper that sets #define switches first."""
    linked = link_includes(deck, rundir) if section.get("link_includes", True) else []
    defines = section.get("defines") or []
    if not defines:
        return deck, linked
    wrapper = Path(rundir) / f"{check}_wrapper.rul"
    wrapper.write_text("".join(f"#define {d}\n" for d in defines) + f'include "{deck}";\n')
    return wrapper, linked


def parse_drc_summary(text):
    """(rulechecks, {rule: count} of rules with results) from a PVL DRC summary."""
    rules = [(m.group(1), int(m.group(2))) for m in RULECHECK_RX.finditer(text)]
    return len(rules), {r: n for r, n in rules if n}


def run_drc(cfg, job):
    rundir, log = job["rundir"], job["rundir"] / "drc.log"
    try:
        env = common.tool_env(cfg)
        exe = common.tool_exe(cfg, env)
        section, deck = _deck(cfg, "drc", env)
    except common.ConfigError as e:
        return common.error(None, str(e))
    deck, linked = prepare_deck(section, deck, rundir, "drc")
    db = rundir / f"{job['top']}.drc.db"
    extra = [str(a) for a in (cfg.get(cfg["backend"]) or {}).get("extra_args") or []]
    cmd = [exe, "-drc", "-gds", job["gds"], "-top_cell", job["top"], "-run_dir", rundir,
           "-ascrdb", db.name] + extra + [deck]
    code, note = common.run_tool(cmd, rundir, env, log, common.timeout_s(cfg))
    summary = rundir / "result.sum"
    if note:
        return common.error(log, note)
    if not summary.exists():
        return common.error(log, f"{cfg['backend']} exit status {code}, no summary written")
    text = summary.read_text(errors="replace")
    if code != 0 or ABNORMAL_RX.search(text) or ABNORMAL_RX.search(log.read_text(errors="replace")):
        return common.error(log, f"{cfg['backend']} exit status {code}; run ended abnormally")
    rulechecks, counts = parse_drc_summary(text)
    if not rulechecks:
        return common.error(log, "the summary lists no executed rulechecks")
    waive = set(section.get("waive") or [])
    failing = {k: v for k, v in counts.items() if k not in waive}
    out = {"status": "pass" if not failing else "fail", "violations": sum(failing.values()),
           "rulechecks": rulechecks, "failing": failing, "report": str(summary), "log": str(log)}
    waived = {k: v for k, v in counts.items() if k in waive}
    if waived:
        out["waived"] = waived
    if linked:
        out["linked_includes"] = linked
    return out


RUN_RESULT_RX = re.compile(r"Run Result\s*:\s*([A-Za-z][A-Za-z _()-]*)")


def find_lvs_report(rundir):
    """The comparison report: the file in rundir with a "Run Result" line.

    PVS 25.1 writes it to <top>.lvsrpt.cls (the extraction report is <top>.lvsrpt);
    names depend on the tool and deck, so every report-like file is searched.
    """
    cands = [p for p in Path(rundir).iterdir() if p.is_file()
             and (p.suffix in (".cls", ".rep") or ".lvsrpt" in p.name or p.name.endswith(".lvs.rep"))]
    for p in sorted(cands, key=lambda p: (p.suffix != ".cls", p.name)):
        if RUN_RESULT_RX.search(p.read_text(errors="replace")):
            return p
    return None


def parse_lvs_report(text):
    """(match | mismatch | None, raw run result) from a PVL comparison report.

    Anything other than MATCH (possibly "with warnings") or MISMATCH, such as
    "NOT COMPARED", returns None and is reported as an error, never as a pass.
    """
    m = RUN_RESULT_RX.search(text)
    if not m:
        return None, None
    raw = m.group(1).strip()
    word = raw.upper()
    if word.startswith("MISMATCH"):
        return "mismatch", raw
    if word.startswith("MATCH"):
        return "match", raw
    return None, raw


def run_lvs(cfg, job):
    rundir, log = job["rundir"], job["rundir"] / "lvs.log"
    try:
        env = common.tool_env(cfg)
        exe = common.tool_exe(cfg, env)
        section, deck = _deck(cfg, "lvs", env)
    except common.ConfigError as e:
        return common.error(None, str(e))
    deck, linked = prepare_deck(section, deck, rundir, "lvs")
    extracted = rundir / f"{job['top']}_extracted.spi"
    extra = [str(a) for a in (cfg.get(cfg["backend"]) or {}).get("extra_args") or []]
    cmd = [exe, "-lvs", "-gds", job["gds"], "-layout_top_cell", job["top"], "-source_cdl", job["netlist"],
           "-source_top_cell", job["subckt"], "-run_dir", rundir, "-spice", extracted.name] + extra + [deck]
    code, note = common.run_tool(cmd, rundir, env, log, common.timeout_s(cfg))
    if note:
        return common.error(log, note)
    report = find_lvs_report(rundir)
    logtext = log.read_text(errors="replace")
    if code != 0 or ABNORMAL_RX.search(logtext):
        return common.error(log, f"{cfg['backend']} exit status {code}; run ended abnormally")
    if report is None:
        return common.error(log, "no comparison report with a 'Run Result' line was written")
    result, raw = parse_lvs_report(report.read_text(errors="replace"))
    if result is None:
        return common.error(log, f"run result {raw!r} in {report.name} is neither MATCH nor MISMATCH")
    out = {"status": "pass" if result == "match" else "fail", "result": result, "run_result": raw,
           "report": str(report), "log": str(log)}
    if linked:
        out["linked_includes"] = linked
    return out
