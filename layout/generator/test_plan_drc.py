"""DRC checks of planned rows: real sizing.py plans drawn with place_piece().

Run from the generator folder with the laygo2 environment active:
    python test_plan_drc.py

Each plan is drawn piece by piece at its planned rows, heights, gate rows,
flips and mirrors, with each piece's own IN and OUT wiring but nothing between
pieces yet (that is chain_gen.py), so the plans get DRC only. Single mirrored
and flipped inverters get DRC and LVS, because right-to-left rows depend on them.
Results go to out/plan_drc/<case>/.
Exit status: 0 when every case is as expected, 1 otherwise.
"""

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

import laygo2

import techlib
import verifier
from inv_gen import export, load_tech, place_piece
GRID, PITCH = techlib.tech.rules.GRID, techlib.tech.rules.PITCH
from sizing import plan_chain

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "plan_drc"

PLANS = [
    ("tx4", [400, 1600, 6400, 25600], [600, 2400, 9600, 38400]),
    ("rx2", [400, 1200], [600, 1800]),
    ("tx8", [400, 1270, 4032.3, 12802.5, 40648.2, 129058.5, 409762.3, 1301000.1],
     [600, 1905, 6048.4, 19203.8, 60972.3, 193587.8, 614643.4, 1951500.1]),
]
# name, Wn, Wp, nf, flip, mirror: each orientation a planned row uses.
ORIENTED = [("inv_mx", 1600, 2400, 3, True, False), ("inv_my", 1600, 2400, 3, False, True),
            ("inv_r180", 1605, 2410, 4, True, True)]


def draw_plan(dsn, templates, plan):
    """Place every planned piece at its row, height, gate row and orientation."""
    for row in plan["rows"]:
        for p in row["pieces"]:
            f = {d: p[d]["w_finger_nm"] * p["nf"] + GRID * p[d]["n_wide"] for d in ("nmos", "pmos")}
            place_piece(dsn, templates, f["nmos"], f["pmos"], p["nf"], h=row["h"], yg=row["yg"], x0=p["col"] * PITCH,
                        y0=row["y0"], flip=row["flip"], mirror=p["mirror"], bottom_tap=row["bottom_tap"],
                        name=f"R{row['row']}S{p['stage']}P{p['piece']}")


def run_plan(name, wn, wp):
    folder = OUT / name
    t0 = time.time()
    stages, plan = plan_chain(wn, wp)
    templates = load_tech()
    lib = laygo2.Library(name="plan_drc")
    dsn = laygo2.Design(name=name, libname="plan_drc")
    lib.append(dsn)
    draw_plan(dsn, templates, plan)
    export(lib, dsn, str(folder))
    t_draw = time.time() - t0
    res = verifier.verify(folder / f"{name}.gds", only="drc", out=folder / "verify")
    drc = res["drc"]["status"] + "".join(f" {k}:{v}" for k, v in res["drc"].get("failing", {}).items())
    print(f"{name:10s} {plan['n_rows']:2d} rows {plan['width_nm'] / 1000:6.2f} x {plan['height_nm'] / 1000:6.2f} um, "
          f"{sum(len(r['pieces']) for r in plan['rows'])} pieces: DRC {drc}  (drawn in {t_draw:.0f} s)")
    return res["status"] == "pass"


def run_oriented(name, wn, wp, nf, flip, mirror):
    folder = OUT / name
    args = [sys.executable, str(HERE / "inv_gen.py"), "--wn", str(wn), "--wp", str(wp), "--nf", str(nf),
            "--cellname", name, "--out", str(folder)] + (["--flip"] if flip else []) + (["--mirror"] if mirror else [])
    gen = subprocess.run(args, capture_output=True, text=True)
    if gen.returncode:
        print(f"{name:10s} generator failed: {gen.stderr.strip().splitlines()[-1]}")
        return False
    res = verifier.verify(folder / f"{name}.gds", folder / f"{name}.cdl", out=folder / "verify")
    print(f"{name:10s} flip {flip!s:5s} mirror {mirror!s:5s}: DRC {res['drc']['status']}, LVS {res['lvs'].get('result')}")
    return res["status"] == "pass"


def main():
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()   # --help; no options
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    ok = [run_oriented(*c) for c in ORIENTED] + [run_plan(*p) for p in PLANS]
    print("all cases as expected" if all(ok) else f"{ok.count(False)} case(s) NOT as expected")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
