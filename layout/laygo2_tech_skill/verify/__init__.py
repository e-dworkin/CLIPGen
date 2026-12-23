"""Backend-neutral DRC/LVS front end.

    from verify import verify
    res = verify("verifier.yaml", "inv.gds", "inv.cdl", top="inv")

Writes <out>/verify.json and returns the same dict. res["status"] is pass, fail
or error (see verify/common.py). The backend comes from the config, so callers
never depend on which tool is installed.
"""

import importlib
import json
import time
from pathlib import Path

from . import common

ADAPTERS = {"calibre": "calibre", "klayout": "klayout", "pegasus": "pvl", "pvs": "pvl"}


def adapter(cfg):
    return importlib.import_module(f".{ADAPTERS[cfg['backend']]}", __name__)


def verify(config, gds, netlist=None, top=None, subckt=None, only=None, out=None):
    """Run DRC and/or LVS on gds with the backend named in config.

    only: None (both; LVS needs netlist), "drc" or "lvs". out: output folder
    (default: next to the GDS, in verify_<backend>/<top>/).
    """
    t0 = time.time()
    res = {"config": str(config), "gds": str(gds), "netlist": str(netlist) if netlist else None}
    try:
        cfg = common.load_config(config)
    except common.ConfigError as e:
        res.update(status="error", errors=[str(e)])
        return _write(res, Path(out) if out else Path(gds).resolve().parent)
    mod = adapter(cfg)
    gds = Path(gds).expanduser().resolve()
    top = top or gds.stem
    subckt = subckt or top
    out = Path(out).expanduser().resolve() if out else gds.parent / f"verify_{cfg['backend']}" / top
    out.mkdir(parents=True, exist_ok=True)
    res.update(backend=cfg["backend"], config=cfg["_path"], top=top, subckt=subckt, gds=str(gds))

    checks = ["drc", "lvs"] if only is None else [only]
    for check in checks:
        rundir = common.fresh_dir(out / check)
        if not gds.exists():
            res[check] = common.error(None, f"layout {gds} not found")
            continue
        if check == "lvs":
            if not netlist:
                res[check] = common.error(None, "LVS needs a netlist")
                continue
            netlist_p = Path(netlist).expanduser().resolve()
            if not netlist_p.exists():
                res[check] = common.error(None, f"netlist {netlist_p} not found")
                continue
        job = {"gds": gds, "top": top, "subckt": subckt, "rundir": rundir,
               "netlist": Path(netlist).expanduser().resolve() if netlist else None}
        try:
            res[check] = getattr(mod, f"run_{check}")(cfg, job)
        except common.ConfigError as e:
            res[check] = common.error(None, str(e))
    res["status"] = common.overall([res[c] for c in checks])
    res["seconds"] = round(time.time() - t0, 1)
    return _write(res, out)


def _write(res, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    res["verify_json"] = str(out / "verify.json")
    (out / "verify.json").write_text(json.dumps(res, indent=2, default=str) + "\n")
    return res


def exit_code(res):
    return {"pass": 0, "fail": 1}.get(res.get("status"), 2)
