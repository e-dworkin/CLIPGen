"""DRC/LVS sweep of the cmos template at its limits.

Run from the generator folder with the laygo2 environment active:
    python test_inv_sweep.py

Each inverter case runs inv_gen.py in its own process (gdspy rejects duplicate
cell names within one) and then the verifier (verifier.py). Besides DRC and LVS, it adds up the
finger widths in the extracted netlist: LVS may accept a width within a tolerance
(FreePDK45: 4 nm), so only this shows that a total is exact. Stack cases place rows of different
heights, flipped against each other with shared rails, and several pieces of
different sizes side by side in a row; they have no wiring between pieces, so
they get DRC only. A metal1 strap left of the stack joins its VSS rails: a substrate-only
PDK (no drawn p-well) flags separate p-taps on one substrate (soft_check_4/5), and a real
layout joins them too. Bad inputs must be rejected.

Results go to out/inv_sweep/<case>/ and out/inv_sweep/results.csv.
Exit status: 0 when every case is as expected, 1 otherwise.
"""

import argparse
import csv
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import laygo2

import techlib
import verifier
from inv_gen import load_tech, export, place_piece, _rect
GRID = techlib.tech.rules.GRID
cmos_gate_range, cmos_min_height = techlib.tech.cmos_gate_range, techlib.tech.cmos_min_height
from sizing import split_width

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "inv_sweep"
# Heights and the narrowest finger come from the tech module, so the cases keep their intent on any PDK
# (FreePDK45: H 2580, H_LOW 890, W 90).
W = techlib.tech.rules.W_MIN                     # the narrowest finger
H = cmos_min_height(940, 940)                    # the main row: 940 nm balanced fingers just fit
H_LOW = techlib.tech.rules.H_MIN                 # the lowest row
H_LOW_MIX = cmos_min_height(W + GRID, W + GRID)  # the lowest row for fingers one grid step over the narrowest
                                                 # (H_LOW or higher, depending on which clearance sets H_MIN)


def widest_fit(h, w):
    """The widest finger that fits opposite a w nm finger in a column h tall (the exact budget limit)."""
    v = W
    while cmos_min_height(w, v + GRID) <= h:
        v += GRID
    return v


BAL = max(w for w in range(W, H, GRID) if cmos_min_height(w, w) <= H)    # 940: balanced fingers at the limit
N90 = widest_fit(H, W)                                                  # PMOS finger opposite the narrowest NMOS
P1110 = widest_fit(H, 1110)                                             # NMOS finger opposite a 1110 nm PMOS
YG_LO, YG_HI = cmos_gate_range(H, 400, 600)                             # gate row range for 400/600 nm fingers

# name, total Wn, total Wp, nf (nm), height, gate row (None: the template's default).
CASES = [
    # Smallest fingers, at the lowest height they allow and in a full-height row.
    ("w90_minh", W, W, 1, H_LOW, None),
    ("w90_h2470", W, W, 1, H, None),
    ("mix_90_95_minh", 2 * W + GRID, 2 * W + GRID, 2, H_LOW_MIX, None),
    # NMOS + PMOS fingers at the exact height limit, balanced and unbalanced.
    ("budget_bal", BAL, BAL, 1, H, None),
    ("budget_n90", W, N90, 1, H, None),
    ("budget_p90", N90, W, 1, H, None),
    ("budget_x_1110", P1110, 1110, 1, H, None),
    ("budget_nf2", 2 * BAL, 2 * BAL, 2, H, None),
    ("budget_nf3", 3 * P1110, 3330, 3, H, None),
    ("n90_p800_nf2", 360, 3200, 2, H, None),
    # Tall rows.
    ("tall_5000", 4380, 4380, 2, cmos_min_height(2190, 2190) + 4 * GRID, None),
    ("tall_3705_unbal", 400, 2685, 1, cmos_min_height(400, 2685) + 13 * GRID, None),
    # The gate row at both ends of its range for 400/600 nm fingers.
    ("yg_low", 800, 1200, 2, H, YG_LO),
    ("yg_high", 800, 1200, 2, H, YG_HI),
    # Mixed fingers: the 4-stage TX's stages 2 and 4 at the budget, and both devices at the budget.
    ("tx_s2_nf3", 1600, 2400, 3, H, None),
    ("tx_s4_nf35", 25600, 38400, 35, H, None),
    ("mix_both_budget", 1855, 1835, 2, H, None),
    ("mix_pmos_only", 2400, 1605, 4, H, None),
    # The step at a source and at a drain column.
    ("nf3_wide1", 1205, 1805, 3, H, None),
    ("nf4_wide3", 1615, 2410, 4, H, None),
    # A contact-count change across the step in tall fingers (1050 nm holds 7 contacts, 1055 nm 8).
    ("mix_contacts_tall", 2105, 1590, 2, H, None),
    # Large nf: the 8-stage TX's final stage at the budget (735/740 + 1105/1110), and a small one.
    ("tx8_s8_nf1759", 1301000, 1951500, 1759, H, None),
    ("mix_nf500", 200005, 300010, 500, H, None),
]

# name, rows bottom first: (height, [(Wn, Wp, nf), ...]). Odd rows (from 0) are flipped. Pieces in a row share
# its gate row, so the row must fit the widest NMOS finger plus the widest PMOS finger of any piece in it.
STACKS = [
    ("stack_heights", [(H_LOW_MIX, [(W, W, 1), (2 * W + GRID, 2 * W + GRID, 2)]), (H, [(925, 925, 1)]),
                       (cmos_min_height(400, 400) + 26 * GRID, [(400, 400, 1)]),
                       (cmos_min_height(2190, 2190) + 4 * GRID, [(4380, 4380, 2)])]),
    ("stack_row_mixed", [(H, [(400, 600, 1), (1600, 2400, 3), (25600, 38400, 35)]),
                         (cmos_min_height(400, 700) + 28 * GRID, [(4000, 4000, 10), (W, 700, 1)]), (H, [(740, 1110, 1), (360, 2220, 2)])]),
    ("stack_long", [(H, [(225400, 338200, 305)])] * 3),
]

# Inputs the generator must refuse: wn, wp, nf, height, gate row, reason.
REJECTS = [
    (BAL + GRID, BAL, 1, H, None, "fingers 5 nm over the height limit"),
    (W, N90 + GRID, 1, H, None, "narrowest NMOS, PMOS one grid step over the limit"),
    (400, 600, 1, H, YG_LO - GRID, "gate row below its range"),
    (400, 600, 1, H, YG_HI + GRID, "gate row above its range"),
    (400, 600, 1, H + 2, None, "height off the 5 nm grid"),
    (W, W, 1, H_LOW - GRID, None, "height under the minimum"),
    (W - GRID, 600, 1, H, None, "finger under the minimum width"),
    (400, 600, 0, H, None, "no fingers"),
]


def extracted_totals(sp):
    """Sum W by model, and count the fingers per W, from the extracted netlist sp."""
    totals, fingers = Counter(), Counter()
    for line in Path(sp).read_text().splitlines():
        m = re.match(r"M\S+ \S+ \S+ \S+ \S+ (\S+) L=\S+ W=(\S+)", line)
        if m:
            w = round(float(m.group(2)) * 1e9, 3)
            totals[m.group(1).lower()] += w
            fingers[(m.group(1).lower(), w)] += 1
    return totals, fingers


def expected_fingers(wn, wp, nf):
    want = Counter()
    mn, mp = (techlib.tech.devices[d]["model"].lower() for d in ("nmos", "pmos"))
    for model, total in ((mn, wn), (mp, wp)):
        w, n_wide = split_width(total, nf)
        want[(model, float(w))] += nf - n_wide
        if n_wide:
            want[(model, float(w + 5))] += n_wide
    return want


def generate_args(name, wn, wp, nf, h, yg, folder):
    args = [sys.executable, str(HERE / "inv_gen.py"), "--wn", str(wn), "--wp", str(wp), "--nf", str(nf),
            "--height", str(h), "--cellname", name, "--libname", "inv_sweep", "--out", str(folder)]
    return args + (["--yg", str(yg)] if yg is not None else [])


def run_case(name, wn, wp, nf, h, yg):
    """Generate one inverter and check it. Returns a result row."""
    folder = OUT / name
    gen = subprocess.run(generate_args(name, wn, wp, nf, h, yg, folder), capture_output=True, text=True)
    row = dict(case=name, wn=wn, wp=wp, nf=nf, h=h, drc="", lvs="", width="", ok=False)
    if gen.returncode:
        row["drc"] = "generator failed: " + gen.stderr.strip().splitlines()[-1]
        return row
    res = verifier.verify(folder / f"{name}.gds", folder / f"{name}.cdl", out=folder / "verify")
    row["drc"], row["lvs"] = res["drc"]["status"], res["lvs"]["status"]
    if res["drc"].get("failing"):
        row["drc"] += " " + " ".join(f"{k}:{v}" for k, v in res["drc"]["failing"].items())
    if res["lvs"]["status"] != "error":
        totals, fingers = extracted_totals(verifier.extracted(res))
        mn, mp = (techlib.tech.devices[d]["model"].lower() for d in ("nmos", "pmos"))
        exact = totals[mn] == wn and totals[mp] == wp and fingers == expected_fingers(wn, wp, nf)
        row["width"] = "exact" if exact else f"n {totals[mn]:g} p {totals[mp]:g}"
    row["ok"] = res["status"] == "pass" and row["width"] == "exact"
    return row


def widest(total, nf):
    w, n_wide = split_width(total, nf)
    return w + (GRID if n_wide else 0)


def row_gate(h, pieces):
    """A gate row every piece in the row accepts: the middle of the overlap of their ranges."""
    ranges = [cmos_gate_range(h, widest(wn, nf), widest(wp, nf)) for wn, wp, nf in pieces]
    lo, hi = max(r[0] for r in ranges), min(r[1] for r in ranges)
    if lo > hi:
        raise ValueError(f"no gate row fits every piece of a {h} nm row")
    return (lo + hi) // 2 // GRID * GRID


def strap_vss(dsn, ys):
    """Join the VSS rails centred at ys (all starting at x = 0) with a vertical metal1 strap left of the stack.

    The strap is as wide as a rail and passes the ends of the VDD rails between them at metal1 spacing; each VSS
    rail is extended on metal1 to it.
    """
    if len(ys) < 2:
        return
    r = techlib.tech.rules
    w = 2 * r.RAIL_HW
    xb = -r.m1_space(w)
    xa = xb - w
    _rect(dsn, "VSS_STRAP", "metal1", xa, ys[0] - r.RAIL_HW, xb, ys[-1] + r.RAIL_HW)
    for k, y in enumerate(ys):
        _rect(dsn, f"VSS_STRAP_EXT{k}", "metal1", xa, y - r.RAIL_HW, 0, y + r.RAIL_HW)


def run_stack(name, rows):
    """Place rows of different heights, alternately flipped and sharing rails, and run DRC on them."""
    folder = OUT / name
    folder.mkdir(parents=True)
    templates = load_tech()
    lib = laygo2.Library(name="inv_sweep")
    dsn = laygo2.Design(name=name, libname="inv_sweep")
    lib.append(dsn)
    y0, vss = 0, set()
    for r, (h, pieces) in enumerate(rows):
        yg, x0 = row_gate(h, pieces), 0
        for i, (wn, wp, nf) in enumerate(pieces):
            st = place_piece(dsn, templates, wn, wp, nf, h=h, yg=yg, x0=x0, y0=y0, flip=bool(r % 2), bottom_tap=r == 0,
                             name=f"R{r}P{i}")
            x0 += techlib.tech.rules.PITCH * st["ncols"]
            vss.add(int(round(st["rails"]["VSS"][:, 1].mean())))
        y0 += h
    strap_vss(dsn, sorted(vss))
    export(lib, dsn, str(folder))
    res = verifier.verify(folder / f"{name}.gds", only="drc", out=folder / "verify")
    drc = res["drc"]["status"]
    if res["drc"].get("failing"):
        drc += " " + " ".join(f"{k}:{v}" for k, v in res["drc"]["failing"].items())
    return dict(case=name, wn="", wp="", nf="/".join(str(p[2]) for _, ps in rows for p in ps),
                h="/".join(str(h) for h, _ in rows), drc=drc, lvs="not run", width="", ok=res["status"] == "pass")


def run_reject(wn, wp, nf, h, yg):
    gen = subprocess.run(generate_args("reject", wn, wp, nf, h, yg, OUT / "rejects"), capture_output=True, text=True)
    last = gen.stderr.strip().splitlines()[-1] if gen.stderr.strip() else ""
    return gen.returncode != 0 and "Traceback" in gen.stderr, last


def main():
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()   # --help; no options
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    for _, stack_rows in STACKS:  # fail fast on a stack no gate row can serve, before the slow cases
        for h, pieces in stack_rows:
            row_gate(h, pieces)
    rows = [run_case(*c) for c in CASES] + [run_stack(*s) for s in STACKS]
    print(f"{'case':18s} {'wn':>7s} {'wp':>7s} {'nf':>10s} {'h':>14s}  {'DRC':8s} {'LVS':8s} {'width':8s} ok")
    for r in rows:
        print(f"{r['case']:18s} {r['wn']!s:>7s} {r['wp']!s:>7s} {r['nf']!s:>10s} {r['h']!s:>14s}  {r['drc']:8s} "
              f"{r['lvs']:8s} {r['width']:8s} {'yes' if r['ok'] else 'NO'}")
    with open(OUT / "results.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    wrong = sum(not r["ok"] for r in rows)
    for wn, wp, nf, h, yg, reason in REJECTS:
        refused, last = run_reject(wn, wp, nf, h, yg)
        wrong += not refused
        print(f"reject ({reason}): {'refused' if refused else 'NOT REFUSED'}: {last[:100]}")
    print("all cases as expected" if not wrong else f"{wrong} case(s) NOT as expected")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
