"""DRC and LVS through the laygo2_tech_skill verifier layer (any backend: Calibre, KLayout, PVS/Pegasus).

    import verifier
    res = verifier.verify("out/inv/inv.gds", "out/inv/inv.cdl", top="inv")

The backend, decks and license come from a verifier config (verifier.yaml) written per
machine by the skill's setup step, given as config= or by LAYGO2_VERIFIER_CONFIG; there
is no default. res["status"] is pass, fail or error: use it, not res["lvs"]["result"], which
is the tool's own word (Calibre CORRECT, PVS/Pegasus and KLayout match). res["drc"]["failing"]
maps failing rules to counts. extracted(res) is the extracted SPICE netlist of the LVS run.
"""

import importlib.util
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = Path(os.environ.get("LAYGO2_TECH_SKILL", HERE.parent / "laygo2_tech_skill"))
# LAYGO2_VERIFIER_CONFIG sets the verifier config for every run (regress.sh --verifier-config sets it); no default.
DEFAULT_CONFIG = Path(os.environ["LAYGO2_VERIFIER_CONFIG"]) if os.environ.get("LAYGO2_VERIFIER_CONFIG") else None
NO_CONFIG = ("no verifier config: pass --verifier-config <verifier.yaml>, set LAYGO2_VERIFIER_CONFIG, or use --no-verify "
             "(the laygo2_tech_skill setup step writes verifier.yaml)")


class NoConfigError(ValueError):
    """No verifier config was given and LAYGO2_VERIFIER_CONFIG is not set."""


def config_path(config=None):
    """The verifier config to use: config, else LAYGO2_VERIFIER_CONFIG; NoConfigError if neither is given."""
    cfg = config or DEFAULT_CONFIG
    if not cfg:
        raise NoConfigError(NO_CONFIG)
    return Path(cfg)


def _load():
    """The skill's verify package, imported as skill_verify so it cannot clash with any other module named verify."""
    if "skill_verify" not in sys.modules:
        spec = importlib.util.spec_from_file_location("skill_verify", SKILL / "verify" / "__init__.py",
                                                      submodule_search_locations=[str(SKILL / "verify")])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["skill_verify"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["skill_verify"]


def verify(gds, netlist=None, top=None, subckt=None, only=None, out=None, config=None):
    """Run DRC and/or LVS (only="drc" or "lvs") and return the result; writes <out>/verify.json."""
    return _load().verify(str(config_path(config)), gds, netlist, top=top, subckt=subckt, only=only, out=out)


def exit_code(res):
    return _load().exit_code(res)


def extracted(res):
    """The extracted netlist of the LVS run in res, whichever backend wrote it.

    The skill's verifier does not report its path, so it is looked up in the LVS run folder: Calibre writes
    <report>.sp, PVS/Pegasus <top>_extracted.spi, KLayout <top>_extracted.cir.
    """
    lvs = res["lvs"]
    if lvs.get("extracted"):
        return Path(lvs["extracted"])
    report = Path(lvs["report"])
    top = res.get("top") or report.name.split(".")[0]
    for cand in (Path(str(report) + ".sp"), report.parent / f"{top}_extracted.spi", report.parent / f"{top}_extracted.cir"):
        if cand.exists():
            return cand
    raise FileNotFoundError(f"no extracted netlist next to {report}")
