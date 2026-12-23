"""Smoke test of a verifier config: does its tool + license + deck run at all?

    smoke("verifier.yaml")    # DRC on a one-shape GDS: {"ok", "status", "rulechecks", "errors", "run"}
"""

import tempfile
from pathlib import Path


def smoke(config, layer=(255, 0)):
    """Run DRC on a one-rectangle GDS on an unused layer: does tool + license + deck run?

    Returns {"ok": bool, "status": ..., "rulechecks": n, "errors": [...], "run": folder}. "fail"
    (violations) still means the tool ran, so ok is True for pass and fail. The run folder holds
    smoke.gds (top cell "smoke"), which the error controls can reuse.
    The GDS uses the config's gds_precision_m (database unit the deck expects):
    PVS rejects a 1 nm GDS against a deck's input_scale 2000 ("Incorrect GDS file").
    """
    import gdspy

    from . import common, verify
    precision = float(common.load_config(config).get("gds_precision_m") or 1e-9)
    tmp = Path(tempfile.mkdtemp(prefix="verify_smoke_"))
    lib = gdspy.GdsLibrary(unit=1e-6, precision=precision)
    cell = gdspy.Cell("smoke", exclude_from_current=True)
    cell.add(gdspy.Rectangle((0, 0), (1, 1), layer=layer[0], datatype=layer[1]))
    lib.add(cell)
    lib.write_gds(str(tmp / "smoke.gds"))
    res = verify(config, tmp / "smoke.gds", top="smoke", only="drc", out=tmp / "run")
    d = res.get("drc") or {}
    return {"ok": d.get("status") in ("pass", "fail"), "status": d.get("status") or res.get("status"),
            "rulechecks": d.get("rulechecks"), "errors": d.get("errors") or res.get("errors") or [],
            "run": str(tmp)}
