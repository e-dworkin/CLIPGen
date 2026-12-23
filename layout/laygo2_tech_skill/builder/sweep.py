"""DRC/LVS sweep of a generated technology module's cmos template, through the verifier layer.

    python builder/sweep.py --module-dir <folder> --module laygo2_tech_<pdk> --verifier verifier.yaml --out <dir>
        [--only case ...]

Uses only the module's public API (no generator). Cases are sized from the module's own rules, so the same
sweep proves any PDK's module:
- the narrowest piece; mixed finger widths; the gate row at both ends of its range; the tallest default row
  with the widest fingers that fit it;
- the finger width whose contacts exactly fill its active (the drain strap's lowest reach);
- a row of abutted pieces; a mirrored piece;
- two-row stacks whose upper row leaves the shared rail's taps out, as the generator does: sharing a VSS rail
  (any PDK), and sharing a VDD rail only where p-wells keep the two VSS rails apart (in a substrate-only PDK
  every p-tap is one net and separate VSS nets trip soft checks);
- the same pieces with drain via ladders (the chain generator's default) where the ladder's
  limits bite: one cut, many cuts, the gate row at both ends, mixed fingers, a row, a stack (lad_*);
- a piece with its taps left out (DRC only: its bodies would float).
Every case but the last is also LVS-checked against a CDL with each piece's gate and drains as separate nets
and the drawn widths.
Writes <out>/sweep.json; exit 0 only when every case gives its expected result.
"""

import argparse
import importlib
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import laygo2  # noqa: E402
import laygo2.interface.mpl  # noqa: E402
import laygo2.object.physical  # noqa: E402

from verify import verify  # noqa: E402


def snap(x, g):
    return int(round(x / g)) * g


def widest_fitting(t, h):
    """The widest finger width w (both devices) whose lowest legal height is <= h."""
    r = t.rules
    w = r.W_MIN
    while t.cmos_min_height(w + r.GRID, w + r.GRID) <= h:
        w += r.GRID
    return w


def tight_width(t):
    """The narrowest legal finger whose contacts exactly fill its active (n contacts, no centering slack): the
    finger whose lowest contact sits closest to the active edge, so its drain strap reaches lowest."""
    D = t.D
    n = 1
    while True:
        w = n * D["CO"] + (n - 1) * D["CO_SP"] + 2 * D["ACT_CO"]
        if w >= D["W_MIN"]:
            return w
        n += 1


def cases(t):
    """[(name, rows, check_lvs)]: rows = [{"pieces": [params...], "flip": bool, "mirror": [bool...]}]."""
    r = t.rules
    W, G = r.W_MIN, r.GRID
    w2, w3, w4 = snap(2 * W, G), snap(3 * W, G), snap(4 * W, G)
    out = [("min", [{"pieces": [dict(nf=1, wn=W, wp=W)]}], True),
           ("inv2", [{"pieces": [dict(nf=2, wn=w2, wp=w3)]}], True),
           ("wide_mix", [{"pieces": [dict(nf=3, wn=w3, n_wide_n=1, wp=w4, n_wide_p=2)]}], True)]
    h = t.cmos_min_height(w2, w3) + 20 * G
    lo, hi = t.cmos_gate_range(h, w2, w3)
    out += [("yg_lo", [{"pieces": [dict(nf=2, wn=w2, wp=w3, h=h, yg=lo)]}], True),
            ("yg_hi", [{"pieces": [dict(nf=2, wn=w2, wp=w3, h=h, yg=hi)]}], True)]
    wt = widest_fitting(t, r.H_MAX)
    out.append(("tall", [{"pieces": [dict(nf=2, wn=wt, wp=wt, h=r.H_MAX)]}], True))
    wf = tight_width(t)
    out.append(("tight", [{"pieces": [dict(nf=2, wn=wf, wp=wf)]}], True))
    row = [dict(nf=1, wn=W, wp=W), dict(nf=3, wn=w2, n_wide_n=2, wp=w3), dict(nf=2, wn=W, wp=w2)]
    out.append(("row", [{"pieces": row}], True))
    out.append(("mirror", [{"pieces": [dict(nf=2, wn=w2, wp=w3), dict(nf=1, wn=W, wp=w2)],
                            "mirror": [False, True]}], True))
    two = ([dict(nf=2, wn=w2, wp=w3), dict(nf=1, wn=W, wp=W)], [dict(nf=3, wn=w3, wp=w2), dict(nf=1, wn=w2, wp=W)])
    out.append(("stack_vss", [{"pieces": two[0], "flip": True}, {"pieces": two[1]}], True))
    if "pwell" in t.LAYERS:  # two VSS rails: separate nets only where p-wells keep them apart
        out.append(("stack_vdd", [{"pieces": two[0]}, {"pieces": two[1], "flip": True}], True))
    # Drain via ladders (the generator's default): the same pieces with ladder=True where the ladder's limits bite:
    # one cut (no strip), many cuts (tall), the gate row at either end of its range, mixed finger widths, a stack.
    lad = {"min", "wide_mix", "yg_lo", "yg_hi", "tall", "row", "stack_vss"}
    for name, rws, lvs in list(out):
        if name in lad:
            out.append(("lad_" + name, [dict(rw, pieces=[dict(p, ladder=True) for p in rw["pieces"]]) for rw in rws],
                        lvs))
    out.append(("taps_off", [{"pieces": [dict(nf=2, wn=w2, wp=w3, tap_vss=False, tap_vdd=False)]}], False))
    return out


def row_params(t, pieces, flip, shared_bottom=False):
    """Common h and yg for a row (the intersection of the pieces' gate ranges). A row whose bottom rail it shares
    with the row below leaves that rail's tap contacts to the row below, as the generator does."""
    G = t.rules.GRID
    widest = [(p["wn"] + (G if p.get("n_wide_n") else 0), p["wp"] + (G if p.get("n_wide_p") else 0)) for p in pieces]
    h = pieces[0].get("h") or max(t.cmos_min_height(a, b) for a, b in widest)
    ranges = [t.cmos_gate_range(h, a, b) for a, b in widest]
    lo, hi = max(r[0] for r in ranges), min(r[1] for r in ranges)
    while lo > hi:  # pieces with different finger splits: grow the row until one gate row suits all
        h += G
        ranges = [t.cmos_gate_range(h, a, b) for a, b in widest]
        lo, hi = max(r[0] for r in ranges), min(r[1] for r in ranges)
    yg = pieces[0].get("yg", (lo + hi) // 2 // G * G)
    out = []
    for p in pieces:
        q = dict(p, h=h, yg=yg)
        if shared_bottom:  # the bottom rail is VDD for a flipped row, VSS otherwise
            q.setdefault("tap_vdd" if flip else "tap_vss", False)
        out.append(q)
    return out, h


def build(t, name, rows, outdir):
    """Place the rows; return (gds path, cdl path)."""
    templates = t.load_templates()
    lib = laygo2.Library(name="sweep")
    dsn = laygo2.Design(name=name, libname="sweep")
    lib.append(dsn)
    G = t.rules.GRID
    devs, y0, i = [], 0, 0
    seen = {}

    def rail(k, kind):
        """Net of rail k (from the bottom): adjacent rows share a rail; a second, separate rail of the same kind
        gets its own name (the sweep does not wire rails together; the generator's straps do)."""
        seen.setdefault(kind, k)
        return kind if seen[kind] == k else f"{kind}_{k}"

    for r_i, row in enumerate(rows):
        flip = row.get("flip", False)
        bottom, top = ("VDD", "VSS") if flip else ("VSS", "VDD")
        if r_i and rows[r_i - 1].get("flip", False) == flip:
            raise ValueError("stacked rows must alternate flip so they share a rail")
        nets = {bottom: rail(r_i, bottom), top: rail(r_i + 1, top)}
        params, h = row_params(t, row["pieces"], flip, shared_bottom=r_i > 0)
        x0 = 0
        for k, p in enumerate(params):
            mirror = (row.get("mirror") or [False] * len(params))[k]
            width = t.rules.PITCH * (p["nf"] + 1)
            transform = {(False, False): "R0", (True, False): "MX", (False, True): "MY", (True, True): "R180"}[
                (flip, mirror)]
            inst = templates["cmos"].generate(name=f"P{i}", transform=transform, params=p)
            inst.xy = np.array([x0 + width if mirror else x0, y0 + h if flip else y0])
            dsn.append(inst)
            for pname, net, layer in (("G", f"G{i}", "metal2"), ("DN", f"DN{i}", "metal2"),
                                      ("DP", f"DP{i}", "metal2"), ("VSS", nets["VSS"], "metal1"),
                                      ("VDD", nets["VDD"], "metal1")):
                xy = np.sort(np.asarray(inst.pins[pname].xy), axis=0)
                dsn.append(laygo2.object.physical.Pin(xy=xy, layer=[layer, "pin"], name=f"{net}_{i}", netname=net))
            for dev, d, b, key in (("MN", f"DN{i}", nets["VSS"], "n"), ("MP", f"DP{i}", nets["VDD"], "p")):
                w = p["nf"] * p[f"w{key}"] + p.get(f"n_wide_{key}", 0) * G
                devs.append(f"{dev}{i} {d} G{i} {b} {b} {t.devices[key + 'mos']['model']} "
                            f"w={w}e-9 l={t.devices[key + 'mos']['l_nm']}e-9")
            x0 += width
            i += 1
        y0 += h
    gds, cdl = outdir / f"{name}.gds", outdir / f"{name}.cdl"
    t.export_gds(lib, str(gds), cellname=name)
    # The generator also writes SKILL and a PNG preview through the module: exercise those too.
    t.export_skill(lib, str(outdir / f"{name}.il"), cellname=name)
    mpl = t.tech_params["mpl"]
    laygo2.interface.mpl.export(lib, cellname=name, colormap=mpl["colormap"], order=mpl["order"],
                                filename=str(outdir / f"{name}.png"), show=False)
    rails = sorted({ln.split()[3] for ln in devs})
    ports = [f"G{k}" for k in range(i)] + [f"DN{k}" for k in range(i)] + [f"DP{k}" for k in range(i)] + rails
    cdl.write_text(f"* sweep case {name}, module {t.LIBNAME}\n.subckt {name} {' '.join(ports)}\n"
                   + "\n".join(devs) + f"\n.ends {name}\n")
    return gds, cdl


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--module-dir", required=True, help="folder that contains the module package")
    ap.add_argument("--module", required=True)
    ap.add_argument("--verifier", required=True, help="verifier config (YAML)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", nargs="*", default=None)
    a = ap.parse_args()
    sys.path.insert(0, str(Path(a.module_dir).resolve()))
    t = importlib.import_module(a.module)
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    rows, bad = [], 0
    print(f"{'case':10s} {'DRC':6s} {'LVS':6s} ok   detail")
    for name, rws, lvs in cases(t):
        if a.only and name not in a.only:
            continue
        folder = out / name
        folder.mkdir(exist_ok=True)
        try:
            gds, cdl = build(t, name, rws, folder)
            res = verify(a.verifier, gds, cdl, top=name, subckt=name, only=None if lvs else "drc", out=folder / "run")
            drc = res.get("drc", {}).get("status", "-")
            lv = res.get("lvs", {}).get("status", "-") if lvs else "-"
            ok = drc == "pass" and (lv == "pass" or not lvs)
            detail = res.get("drc", {}).get("failing") or res.get("drc", {}).get("errors") or ""
            if lvs and lv != "pass":
                detail = f"{detail} LVS: {res.get('lvs', {}).get('result') or res.get('lvs', {}).get('errors')}"
        except Exception as e:  # a case that cannot be built is a failure, with its reason
            drc, lv, ok, detail = "-", "-", False, f"{type(e).__name__}: {e}"
        bad += not ok
        rows.append({"case": name, "drc": drc, "lvs": lv, "ok": ok, "detail": str(detail)})
        print(f"{name:10s} {drc:6s} {lv:6s} {'yes' if ok else 'NO ':4s} {str(detail)[:150]}")
    (out / "sweep.json").write_text(json.dumps(rows, indent=2) + "\n")
    print("all cases clean" if not bad else f"{bad} case(s) NOT clean")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
