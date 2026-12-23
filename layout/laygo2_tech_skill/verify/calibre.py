"""Calibre (SVRF) backend.

Config section:
    backend: calibre
    calibre:
      exe: /path/to/calibre            # <calibre home>/bin/calibre
      hier: true                       # -hier (default true)
      extra_args: []                   # e.g. [-turbo, 4]
    drc: {deck: ..., defines: [NAME, ...], statements: ["..."]}
    lvs: {deck: ..., defines: [...], statements: ["..."], source_system: SPICE}

The adapter writes a small rule file in the run folder that sets the layout (and
source), the result files, any #DEFINE switches and extra statements, then
INCLUDEs the deck. A deck that sets one of those statements itself (FreePDK45's
LVS deck sets LVS REPORT) would make Calibre stop on a duplicate, so those lines
are commented out in a copy of the deck in the run folder. The original deck is
never changed. Only the top deck file is scanned; if an included file sets one
of these statements, Calibre reports the duplicate and the check is an error.
"""

import re
from pathlib import Path

from . import common

# Statements the wrapper sets. LVS REPORT OPTION / MAXIMUM are settings, not the report file.
OWNED = [
    r"LAYOUT\s+PATH\b", r"LAYOUT\s+PRIMARY\b", r"LAYOUT\s+SYSTEM\b",
    r"SOURCE\s+PATH\b", r"SOURCE\s+PRIMARY\b", r"SOURCE\s+SYSTEM\b",
    r"DRC\s+RESULTS\s+DATABASE\b", r"DRC\s+SUMMARY\s+REPORT\b",
    r"LVS\s+REPORT\s+(?!OPTION\b|MAXIMUM\b)",
]
OWNED_RX = re.compile(r"^\s*(" + "|".join(OWNED) + r")", re.I)


def _strip_block_comments(text):
    """Blank out /* ... */ comments, keeping line breaks so line numbers stay."""
    return re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)


def owned_lines(deck_text):
    """Line numbers (0-based) of statements in the deck that the wrapper sets itself."""
    lines = _strip_block_comments(deck_text).splitlines()
    return [i for i, l in enumerate(lines) if OWNED_RX.match(l.split("//", 1)[0])]


def prepare_deck(deck, rundir):
    """The deck to INCLUDE: the deck itself, or a copy with the owned statements commented out."""
    text = Path(deck).read_text(errors="replace")
    hits = owned_lines(text)
    if not hits:
        return Path(deck), []
    lines = text.splitlines()
    removed = []
    for i in hits:
        removed.append(lines[i].strip())
        lines[i] = "// [verify: set by the wrapper] " + lines[i]
    copy = Path(rundir) / ("deck_" + Path(deck).name)
    copy.write_text("\n".join(lines) + "\n")
    return copy, removed


def _q(path):
    return '"' + str(path) + '"'


def _wrapper(section, deck, layout_lines, check_lines):
    out = list(layout_lines) + list(check_lines)
    out += [f"#DEFINE {d}" for d in section.get("defines") or []]
    out += list(section.get("statements") or [])
    out.append(f"INCLUDE {_q(deck)}")
    return "\n".join(out) + "\n"


def _cmd(cfg, exe, mode, rule):
    c = cfg.get("calibre") or {}
    cmd = [exe, f"-{mode}"]
    if c.get("hier", True):
        cmd.append("-hier")
    cmd += [str(a) for a in c.get("extra_args") or []]
    return cmd + [rule]


def version(cfg):
    import subprocess
    try:
        env = common.tool_env(cfg)
        r = subprocess.run([str(common.tool_exe(cfg, env)), "-version"], env=env,
                           capture_output=True, text=True, timeout=60)
        return (r.stdout + r.stderr).strip().splitlines()[0] if (r.stdout + r.stderr).strip() else None
    except Exception:
        return None


def parse_drc_summary(text):
    """(results, rulechecks executed, {rule: count} of failing rules) from a DRC summary."""
    results = re.search(r"TOTAL DRC Results Generated:\s+(\d+)", text)
    rulechecks = re.search(r"TOTAL DRC RuleChecks Executed:\s+(\d+)", text)
    failing = {m.group(1): int(m.group(2))
               for m in re.finditer(r"^RULECHECK (\S+) \.+ TOTAL Result Count = (\d+)", text, re.M)
               if int(m.group(2))}
    return (int(results.group(1)) if results else None,
            int(rulechecks.group(1)) if rulechecks else None, failing)


def parse_lvs_report(text):
    """The overall LVS result: CORRECT, INCORRECT, NOT COMPARED, or None."""
    section = text.split("OVERALL COMPARISON RESULTS", 1)
    if len(section) < 2:
        return None
    m = re.search(r"#\s+(CORRECT|INCORRECT|NOT COMPARED)\s+#", section[1])
    return m.group(1) if m else None


def _deck(cfg, check, env):
    section = cfg.get(check) or {}
    deck = common.resolve_path(cfg, section.get("deck"), env)
    if deck is None:
        raise common.ConfigError(f"{check}.deck is not set")
    if not deck.exists():
        raise common.ConfigError(f"{check} deck {deck} not found")
    return section, deck


def run_drc(cfg, job):
    rundir, log = job["rundir"], job["rundir"] / "drc.log"
    try:
        env = common.tool_env(cfg)
        exe = common.tool_exe(cfg, env)
        section, deck = _deck(cfg, "drc", env)
    except common.ConfigError as e:
        return common.error(None, str(e))
    deck, removed = prepare_deck(deck, rundir)
    summary, results = rundir / f"{job['top']}.drc.summary", rundir / f"{job['top']}.drc.results"
    rule = rundir / "drc.rul"
    rule.write_text(_wrapper(
        section, deck,
        [f"LAYOUT PATH {_q(job['gds'])}", "LAYOUT SYSTEM GDSII", f"LAYOUT PRIMARY {_q(job['top'])}"],
        [f"DRC RESULTS DATABASE {_q(results.name)} ASCII", f"DRC SUMMARY REPORT {_q(summary.name)} REPLACE HIER",
         f"DRC MAXIMUM RESULTS {int(section.get('max_results', 1000))}"]))
    code, note = common.run_tool(_cmd(cfg, exe, "drc", rule.name), rundir, env, log, common.timeout_s(cfg))
    if code != 0 or not summary.exists():
        return common.error(log, note or f"calibre exit status {code}" + ("" if summary.exists() else ", no summary"))
    count, rulechecks, failing = parse_drc_summary(summary.read_text(errors="replace"))
    if count is None or not rulechecks:
        return common.error(log, "the summary does not report executed rulechecks")
    return {"status": "pass" if count == 0 else "fail", "violations": count, "rulechecks": rulechecks,
            "failing": failing, "report": str(summary), "log": str(log), "deck_lines_replaced": removed}


def run_lvs(cfg, job):
    rundir, log = job["rundir"], job["rundir"] / "lvs.log"
    try:
        env = common.tool_env(cfg)
        exe = common.tool_exe(cfg, env)
        section, deck = _deck(cfg, "lvs", env)
    except common.ConfigError as e:
        return common.error(None, str(e))
    deck, removed = prepare_deck(deck, rundir)
    report = rundir / "lvs.rep"
    rule = rundir / "lvs.rul"
    rule.write_text(_wrapper(
        section, deck,
        [f"LAYOUT PATH {_q(job['gds'])}", "LAYOUT SYSTEM GDSII", f"LAYOUT PRIMARY {_q(job['top'])}",
         f"SOURCE PATH {_q(job['netlist'])}", f"SOURCE SYSTEM {section.get('source_system', 'SPICE')}",
         f"SOURCE PRIMARY {_q(job['subckt'])}"],
        [f"LVS REPORT {_q(report.name)}"]))
    code, note = common.run_tool(_cmd(cfg, exe, "lvs", rule.name), rundir, env, log, common.timeout_s(cfg))
    result = parse_lvs_report(report.read_text(errors="replace")) if report.exists() else None
    if code != 0 or result in (None, "NOT COMPARED"):
        return common.error(log, note or f"calibre exit status {code}, overall result {result}")
    return {"status": "pass" if result == "CORRECT" else "fail", "result": result,
            "report": str(report), "log": str(log), "deck_lines_replaced": removed}
