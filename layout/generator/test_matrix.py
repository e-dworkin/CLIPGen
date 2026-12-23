"""Regression matrix for chain_gen.py: arbitrary chains, DRC/LVS clean with exact widths.

Run from the generator folder with the laygo2 environment active:
    python test_matrix.py                    # every named case and 40 random chains
    python test_matrix.py --random 0         # named cases only
    python test_matrix.py --only tx8_rows1   # some named cases

Each "clean" case generates a chain and must pass DRC and LVS with every stage's extracted
width summing exactly to its drawn total (see test_chain.py). Cases marked "requested" also
run LVS against a netlist of the requested, unrounded widths, which must pass within the
module's LVS width tolerance (rules.LVS_W_TOL). "refuse" cases must be refused by the planner with a ValueError (a
routing failure is a test failure). Random chains are seeded, so a run can be repeated; a
random chain the planner refuses is reported, and counts as expected only if the refusal
is the planner's (ValueError).
Results go to out/matrix/<case>/ and out/matrix/results.csv.
Exit status: 0 when every case is as expected, 1 otherwise.
"""

import argparse
import csv
import json
import random
import shutil
import sys
import time
from pathlib import Path

import chain_gen
import techlib
import verifier
from cdl import write_cdl
from test_chain import extracted, models

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "matrix"
PITCH = techlib.tech.rules.PITCH   # the module's column pitch (FreePDK45 190)
TX8 = ([400, 1270, 4032.3, 12802.5, 40648.2, 129058.5, 409762.3, 1301000.1],
       [600, 1905, 6048.4, 19203.8, 60972.3, 193587.8, 614643.4, 1951500.1])


def taper(n, first=400.0, last=25600.0, beta=1.5):
    """n stages tapering geometrically from first to last (NMOS), PMOS beta times wider; unrounded."""
    if n == 1:
        return [first], [first * beta]
    r = (last / first) ** (1 / (n - 1))
    wn = [first * r ** i for i in range(n)]
    return wn, [w * beta for w in wn]


def by_nf(nfs, wn_finger=400, wp_finger=600, extra=0):
    """Stages with the given finger counts (passed as --nf), totals nf x finger (+ extra nm, for mixed fingers)."""
    return dict(wn=[k * wn_finger + extra for k in nfs], wp=[k * wp_finger + extra for k in nfs], nf=list(nfs))


def lane(cols):
    return cols * PITCH


def opposite_finger():
    """The widest single finger that fits opposite a W_MIN finger in the module's tallest row (rules.H_MAX).

    A stage W_MIN/this (or this/W_MIN) fits alone, but both in one row would need this finger on both sides.
    """
    t, r = techlib.tech, techlib.tech.rules
    w = r.W_MIN
    while t.cmos_min_height(r.W_MIN, w + r.GRID) <= r.H_MAX:
        w += r.GRID
    return w


W = techlib.tech.rules.W_MIN   # the narrowest device (FreePDK45 90)

def lowest_row_cap(wn, wp):
    """The lowest row height cap (from rules.H_MIN, in grid steps) at which the planner finds fingers for every stage."""
    from sizing import plan_chain
    r = techlib.tech.rules
    for h in range(r.H_MIN, r.H_MAX + r.GRID, r.GRID):
        try:
            plan_chain(wn, wp, max_row_h=h)
            return h
        except ValueError:
            continue
    return r.H_MAX


CASES = {}
# Stage counts 1 to 12 (odd counts invert), tapering from 400/600 to 25600/38400, unrounded widths.
for n in range(1, 13):
    wn, wp = taper(n)
    CASES[f"stages_{n:02d}"] = dict(kw=dict(wn=wn, wp=wp), expect="clean", requested=True)
CASES.update({
    # Odd and even finger counts side by side, equal fingers and mixed fingers.
    "parity_equal": dict(kw=by_nf([1, 2, 3, 4, 5, 6, 5, 4, 3, 2, 1]), expect="clean"),
    "parity_mixed": dict(kw=by_nf([1, 2, 3, 4, 5, 6, 7, 8], extra=10), expect="clean"),
    # Small stages between big ones, and narrowest (W_MIN) devices.
    "small_between_big": dict(kw=dict(wn=[25600, 400, 25600, W, 6400], wp=[38400, 600, 38400, W, 9600]), expect="clean"),
    "w90_stages": dict(kw=dict(wn=[W, W, 400, W], wp=[W, 200, 600, 1000]), expect="clean"),
    # NMOS/PMOS ratios the shared gate row must hold: very different, and opposite in one chain (refused).
    "ratio_high": dict(kw=dict(wn=[400, W, 3000], wp=[600, 1600, 4500]), expect="clean"),
    "ratio_low": dict(kw=dict(wn=[400, 1600, 3000], wp=[600, W, 4500]), expect="clean"),
    "ratio_opposite": dict(kw=dict(wn=[techlib.tech.rules.W_MIN, opposite_finger()],
                                   wp=[opposite_finger(), techlib.tech.rules.W_MIN]), expect="refuse"),
    "ratio_impossible": dict(kw=dict(wn=[W], wp=[100000]), expect="refuse"),
    # Row splitting, with 20-column (3.8 um) or 10-column (1.9 um) lanes:
    "row_end_exact": dict(kw=dict(**by_nf([19, 5]), max_row_nm=lane(20)), expect="clean"),          # stage fills row 0
    "row_one_too_long": dict(kw=dict(**by_nf([20, 5]), max_row_nm=lane(20)), expect="clean"),       # 21 columns in 20
    "three_plus_pieces": dict(kw=dict(**by_nf([60, 2]), max_row_nm=lane(20)), expect="clean"),      # 4 pieces
    "split_after_small": dict(kw=dict(**by_nf([1, 40, 1]), max_row_nm=lane(10)), expect="clean"),
    "tiny_after_row_end": dict(kw=dict(**by_nf([9, 1, 9]), max_row_nm=lane(10)), expect="clean"),
    "mixed_split": dict(kw=dict(**by_nf([3, 45, 7], extra=15), max_row_nm=lane(12)), expect="clean"),
    "tx4_min_lane": dict(kw=dict(wn=[400, 1600, 6400, 25600], wp=[600, 2400, 9600, 38400], max_row_nm=lane(7)),
                         expect="clean"),
    "tx8_lane_20um": dict(kw=dict(wn=TX8[0], wp=TX8[1], max_row_nm=20000), expect="clean", requested=True),
    "row_under_7": dict(kw=dict(wn=[400, 1600], wp=[600, 2400], max_row_nm=lane(6)), expect="refuse"),
    # Options.
    "tx8_rows1": dict(kw=dict(wn=TX8[0], wp=TX8[1], rows=1), expect="clean", requested=True),
    "tx8_rows3": dict(kw=dict(wn=TX8[0], wp=TX8[1], rows=3), expect="clean"),
    "tx4_h840": dict(kw=dict(wn=[400, 1600, 6400, 25600], wp=[600, 2400, 9600, 38400], max_row_h=lowest_row_cap([400, 1600, 6400, 25600], [600, 2400, 9600, 38400])),
                     expect="clean"),   # the lowest row cap the planner can use for tx4 (FreePDK45 890 = H_MIN)
    "tx4_h1555": dict(kw=dict(wn=[400, 1600, 6400, 25600], wp=[600, 2400, 9600, 38400], max_row_h=techlib.tech.rules.H_MIN + 143 * techlib.tech.rules.GRID),
                      expect="clean"),   # a mid row (FreePDK45 1605)
    "tx4_nf_mixed": dict(kw=dict(wn=[400, 1605, 6410, 25615], wp=[600, 2405, 9615, 38420], nf=[1, 3, 11, 37]),
                         expect="clean"),
    "nf_too_few": dict(kw=dict(wn=[400, 25600], wp=[600, 38400], nf=[1, 2]), expect="refuse"),
})


def random_cases(count, seed):
    """Seeded random chains: stage count, starting size, taper, NMOS/PMOS ratio, lane and row height limit."""
    rng = random.Random(seed)
    out = {}
    for i in range(count):
        n = rng.randint(1, 9)
        w0, r, beta = rng.uniform(W, 1500), rng.uniform(1.5, 5.0), rng.uniform(0.4, 4.0)
        wn, wp = [], []
        for k in range(n):
            w = min(w0 * r ** k, 150000.0)
            b = beta * rng.uniform(0.85, 1.15)
            wn.append(round(w, 3))
            wp.append(round(max(w * b, float(W)), 3))
        kw = dict(wn=wn, wp=wp, max_row_nm=int(rng.choice([58140, 25000, 10000, 4000, 2000])))
        if rng.random() < 0.3:
            g = techlib.tech.rules.GRID
            lo = max(1200, techlib.tech.rules.H_MIN)
            kw["max_row_h"] = rng.randrange(lo, max(2475, lo + g), g)
        out[f"random_{seed}_{i:02d}"] = dict(kw=kw, expect="clean or refuse", requested=True)
    return out


def requested_lvs(name, folder, kw, ports):
    """LVS of the layout against the requested (unrounded) widths: "pass", "fail", or "n/a".

    Widths are drawn at the nearest grid step, up to half a step from the request, so this passes only where the
    deck accepts that difference: the module must declare its LVS width tolerance (rules.LVS_W_TOL, nm) and it
    must cover half a grid step. Otherwise (a deck that checks W exactly) the check does not apply.
    """
    r = techlib.tech.rules
    tol = getattr(r, "LVS_W_TOL", None)
    if tol is None or tol < r.GRID / 2:
        return "n/a"
    sizes = json.loads((folder / "sizes.json").read_text())
    devices = techlib.tech.devices
    devs = []
    for st, a, b in zip(sizes["stages"], kw["wn"], kw["wp"]):
        dev_models = dict(models())
        for dev, model, w, rail in (("mn", dev_models["nmos"], a, "VSS"), ("mp", dev_models["pmos"], b, "VDD")):
            devs.append(dict(name=f"{dev}{st['stage']}", d=st["out"], g=st["in"], s=rail, b=rail, model=model,
                             w_nm=float(w), l_nm=devices["nmos" if rail == "VSS" else "pmos"]["l_nm"]))
    cdl = write_cdl(folder / "requested.cdl", name, ports, devs, header=["Requested (unrounded) widths"])
    res = verifier.verify(folder / f"{name}.gds", cdl, top=name, subckt=name, only="lvs", out=folder / "requested")
    # The verifier's status, not the tool's own word for a match (Calibre CORRECT, PVS match, ...).
    return res["lvs"]["status"]


def run(name, case):
    folder = OUT / name
    if folder.exists():
        shutil.rmtree(folder)
    kw, expect = case["kw"], case["expect"]
    row = dict(case=name, expect=expect, stages=len(kw["wn"]), rows="", area_um2="", drc="", lvs="", widths="",
               requested="", seconds="", outcome="", ok=False)
    t0 = time.time()
    try:
        s = chain_gen.generate(cellname=name, out=str(folder), quiet=True, **kw)
    except ValueError as e:     # the planner refused the input
        row.update(outcome=f"refused: {e}", seconds=round(time.time() - t0, 1), ok="refuse" in expect)
        return row
    except Exception as e:      # anything else (a routing failure) is a failure
        row.update(outcome=f"FAILED {type(e).__name__}: {e}", seconds=round(time.time() - t0, 1))
        return row
    sizes = json.loads((folder / "sizes.json").read_text())
    want = sorted((m, float(st[d]["w_nm"])) for st in sizes["stages"] for d, m in models())
    got = sorted((m, w) for (m, _), w in extracted(verifier.extracted(s["verify"])).items()) if s["lvs"]["status"] != "error" else []
    row.update(rows=s["rows"], area_um2=s["area_um2"], drc=s["drc"]["status"] + "".join(
        f" {k}:{v}" for k, v in s["drc"].get("failing", {}).items()), lvs=s["lvs"].get("result", s["lvs"]["status"]),
        widths="exact" if got == want else "NOT EXACT")
    ok = s["status"] == "pass" and got == want
    if case.get("requested"):
        ports = [sizes["stages"][0]["in"], sizes["stages"][-1]["out"], "VDD", "VSS"]
        row["requested"] = requested_lvs(name, folder, kw, ports)
        ok = ok and row["requested"] in ("pass", "n/a")
    row.update(seconds=round(time.time() - t0, 1), outcome="clean" if ok else "NOT CLEAN", ok=ok and "clean" in expect)
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--random", type=int, default=40, help="random chains (default %(default)s)")
    ap.add_argument("--seed", type=int, default=2026)
    a = ap.parse_args()
    cases = {k: v for k, v in CASES.items() if not a.only or k in a.only}
    if not a.only:
        cases.update(random_cases(a.random, a.seed))
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, case in cases.items():
        r = run(name, case)
        rows.append(r)
        print(f"{name:20s} {str(r['stages']):>2s} st {str(r['rows']):>3s} rows {str(r['area_um2']):>9s} um2  "
              f"DRC {r['drc']:6s} LVS {r['lvs']:9s} {r['widths']:9s} req {r['requested'] or '-':8s} "
              f"{r['seconds']:>6} s  {'ok' if r['ok'] else 'NOT OK'}  {r['outcome'] if r['outcome'] not in ('clean',) else ''}",
              flush=True)
    with open(OUT / "results.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    bad = [r["case"] for r in rows if not r["ok"]]
    refused = sum(1 for r in rows if r["outcome"].startswith("refused"))
    print(f"{len(rows) - len(bad)} of {len(rows)} as expected ({refused} refused by the planner)"
          + (f"; NOT as expected: {', '.join(bad)}" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
