"""Tests for clipgen_parse.py and the sizing.py planner. Arithmetic only: no layout and no DRC/LVS.

Run from the generator folder with the laygo2 environment active:
    python test_sizing.py

test_data/clipgen_parsed.json holds what the parser must produce for every CLIPGen
test netlist. The netlists are bundled in test_data/clipgen/ (copies of CLIPGen run files under their
CLIPGen-relative paths; LAYGO2_CLIPGEN_DESIGNS points at another folder laid out the same way).
Every plan is checked against the cmos template's own parameter validation, so a
piece the template would refuse fails here. The area table compares each plan with
a fixed reference packing (separate NMOS and PMOS fingers up to 800 nm each, 2470 nm
rows), packed the same way.
Exit status: 0 when every check passes, 1 otherwise.
"""

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

from clipgen_parse import read_chain, spice_number
import techlib
from sizing import default_max_row_h, DEFAULT_MAX_ROW_NM, DEVICES, MIN_PIECE, pack, plan_chain, round_width, split_width

HERE = Path(__file__).resolve().parent
CLIPGEN = Path(os.environ.get("LAYGO2_CLIPGEN_DESIGNS", HERE / "test_data" / "clipgen"))   # bundled copies
SNAPSHOT = json.loads((HERE / "test_data" / "clipgen_parsed.json").read_text())
KEYS = ("insts", "type", "model", "d", "g", "s", "b", "w", "l", "nf_in")
GRID, PITCH = techlib.tech.rules.GRID, techlib.tech.rules.PITCH
LIMIT = DEFAULT_MAX_ROW_NM // PITCH
failures = []


def check(cond, text):
    if not cond:
        failures.append(text)


def rejects(func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except ValueError:
        return True
    return False


def test_parser():
    """The parser gives exactly the saved result for all test netlists, with floats compared exactly."""
    for rel, want in SNAPSHOT.items():
        ports, stages, dropped = read_chain(CLIPGEN / rel, want["subckt"])
        check(ports == want["ports"], f"{rel}: ports")
        check(dropped == want["dropped"], f"{rel}: dropped lines")
        got = [{"in": s["in"], "out": s["out"], "n": {k: s["n"][k] for k in KEYS}, "p": {k: s["p"][k] for k in KEYS}}
               for s in stages]
        check(got == want["stages"], f"{rel}: stages")
    check(abs(spice_number("0.4u") - 0.4e-6) < 1e-18 and spice_number("2meg") == 2e6, "spice_number")


def check_plan(stages, plan, name, wn, wp, max_row_h=None):
    """Every piece is legal for the template, every finger is placed once, and totals stay exact."""
    max_row_h = max_row_h or default_max_row_h()
    capacity = plan["capacity_cols"]
    fingers = {st["stage"]: {d: 0 for d in DEVICES} for st in stages}
    count = {st["stage"]: 0 for st in stages}
    steps = {st["stage"]: {d: 0 for d in DEVICES} for st in stages}
    last, y0 = 0, 0
    for st, a, b in zip(stages, wn, wp):
        check(st["nmos"]["w_nm"] == round_width(a) and st["pmos"]["w_nm"] == round_width(b), f"{name}: drawn totals")
        check(abs(st["nmos"]["w_nm"] - a) <= GRID / 2 + 1e-6 and abs(st["pmos"]["w_nm"] - b) <= GRID / 2 + 1e-6,
              f"{name}: error over 2.5 nm")
    for r, row in enumerate(plan["rows"]):
        check(row["row"] == r and row["flip"] == bool(r % 2), f"{name}: row {r} numbering or flip")
        check(row["direction"] == ("right" if r % 2 == 0 else "left"), f"{name}: row {r} not serpentine")
        check(row["y0"] == y0 and row["h"] <= max_row_h, f"{name}: row {r} position or height")
        y0 += row["h"]
        used = []
        for p in row["pieces"]:
            n = p["nf"] + 1
            check(p["mirror"] == (r % 2 == 1), f"{name}: row {r} mirror")
            check(0 <= p["col"] and p["col"] + n <= capacity, f"{name}: row {r} piece outside the row")
            used.append((p["col"], p["col"] + n))
            check(p["stage"] >= last, f"{name}: stages out of order")
            last = p["stage"]
            count[p["stage"]] += p["nf"]
            # The template validates the piece at this row's height and gate row: exact DRC limits.
            techlib.tech.cmos_check_params({"nf": p["nf"], "h": row["h"], "yg": row["yg"], "wn": p["nmos"]["w_finger_nm"],
                                 "n_wide_n": p["nmos"]["n_wide"], "wp": p["pmos"]["w_finger_nm"],
                                 "n_wide_p": p["pmos"]["n_wide"]})
            for d in DEVICES:
                fingers[p["stage"]][d] += p[d]["w_finger_nm"] * p["nf"] + GRID * p[d]["n_wide"]
                steps[p["stage"]][d] += bool(p[d]["n_wide"])
        used.sort()
        check(all(a[1] == b[0] for a, b in zip(used, used[1:])), f"{name}: row {r} pieces overlap or leave a gap")
        check(sum(b - a for a, b in used) == row["cols"], f"{name}: row {r} column count")
        if r % 2 and used:
            check(used[-1][1] == capacity, f"{name}: right-to-left row {r} not at the right edge")
        elif used:
            check(used[0][0] == 0, f"{name}: left-to-right row {r} not at the left edge")
    check(plan["height_nm"] == y0, f"{name}: total height")
    pieces = [p for row in plan["rows"] for p in row["pieces"]]
    for st in stages:
        mine = [p for p in pieces if p["stage"] == st["stage"]]
        check(len(mine) == 1 or all(p["nf"] >= MIN_PIECE for p in mine), f"{name}: stage {st['stage']} split into a "
              f"piece under {MIN_PIECE} fingers")
    for st in stages:
        check(count[st["stage"]] == st["nf"], f"{name}: stage {st['stage']} finger count")
        for d in DEVICES:
            check(fingers[st["stage"]][d] == st[d]["w_nm"], f"{name}: stage {st['stage']} {d} total")
            check(steps[st["stage"]][d] <= 1, f"{name}: stage {st['stage']} {d} has more than one step")


def test_known():
    wn, wp = [400, 1600, 6400, 25600], [600, 2400, 9600, 38400]
    st, plan = plan_chain(wn, wp)
    check_plan(st, plan, "4-stage", wn, wp)
    check(plan["n_rows"] == 1 and not plan["over_limit"], "4-stage: one row within the limit")
    check([s["in"] for s in st] == ["IN", "out1", "out2", "out3"] and st[-1]["out"] == "OUT", "default nets")
    st, plan = plan_chain([1600, 3200], [2400, 4800], nf=[4, 8])
    check([s["nf"] for s in st] == [4, 8] and all(s[d]["n_wide"] == 0 for s in st for d in DEVICES), "--nf is kept")
    check_plan(st, plan, "nf override", [1600, 3200], [2400, 4800])
    off = plan_chain([1602.4], [2402.6])[0][0]
    check(off["nmos"]["w_nm"] == 1600 and off["pmos"]["w_nm"] == 2405, "totals round to the nearest 5 nm")
    one = plan_chain(wn, wp, max_row_h=1555)[1]
    check(all(r["h"] <= 1555 for r in one["rows"]), "max_row_h is respected")


def test_rejects():
    for args, kwargs, text in (
        (([], []), {}, "no stages"),
        (([400], [600, 800]), {}, "length mismatch"),
        (([400, 800], [600, 900]), {"nf": [1]}, "nf length mismatch"),
        (([0], [600]), {}, "zero width"),
        (([-400], [600]), {}, "negative width"),
        (([85], [600]), {}, "a 85 nm device"),
        (([400], [600]), {"nf": [0]}, "nf 0"),
        (([400], [600]), {"nf": [10]}, "fingers under 90 nm"),
        (([400], [6000]), {"nf": [1]}, "a 6000 nm finger over max_row_h"),
        (([90], [100000]), {}, "a ratio no finger count fits"),
        (([400, 400], [600, 600]), {"nets": ["a", "b"]}, "too few nets"),
        (([400], [600]), {"max_row_nm": 1300}, "row under 7 columns"),
        (([400], [600]), {"rows": 0}, "rows=0"),
        (([400], [600]), {"max_row_h": 835}, "max_row_h under 840"),
    ):
        check(rejects(plan_chain, *args, **kwargs), f"not refused: {text}")
    check(rejects(split_width, 403, 1), "total off the grid not refused")


def reference_packing(wn, wp):
    """A fixed reference: separate NMOS and PMOS fingers up to 800 nm each in 2470 nm rows, packed the same way."""
    stages = []
    for i, (a, b) in enumerate(zip(wn, wp)):
        a, b = round_width(a), round_width(b)
        nf = max(1, math.ceil(max(a, b) / 800))
        stages.append({"stage": i + 1, "nf": nf, **{d: dict(zip(("w_finger_nm", "n_wide"), split_width(w, nf)))
                                                       for d, w in (("nmos", a), ("pmos", b))}})
    rows = pack(stages, LIMIT)
    width = LIMIT if len(rows) > 1 else sum(p["nf"] + 1 for p in rows[0])
    return len(rows), 2470 * len(rows), width * PITCH * 2470 * len(rows) / 1e6


def test_test_set():
    """Every test design, in every row mode; area against the reference packing."""
    designs = {}
    for rel, want in SNAPSHOT.items():
        key = tuple((s["n"]["w"], s["p"]["w"]) for s in want["stages"])
        designs.setdefault(key, rel)
    table, slowest = [], 0
    for key, rel in designs.items():
        wn, wp = [a * 1e9 for a, _ in key], [b * 1e9 for _, b in key]
        t0 = time.time()
        stages, plan = plan_chain(wn, wp)
        slowest = max(slowest, time.time() - t0)
        check_plan(stages, plan, f"{rel} auto", wn, wp)
        check(not plan["over_limit"], f"{rel}: auto plan over the limit")
        one_st, one = plan_chain(wn, wp, rows=1)
        check(one["n_rows"] == 1, f"{rel}: rows=1 gave {one['n_rows']}")
        check(one["over_limit"] == (one["width_nm"] > DEFAULT_MAX_ROW_NM), f"{rel}: rows=1 warning")
        check_plan(one_st, one, f"{rel} rows=1", wn, wp)
        for n in (2, 3, 7):
            st_n, some = plan_chain(wn, wp, rows=n)
            check(some["n_rows"] <= n, f"{rel}: rows={n} gave {some['n_rows']}")
            check_plan(st_n, some, f"{rel} rows={n}", wn, wp)
        name = ("rx " if SNAPSHOT[rel]["subckt"] == "rx" else "tx ") + (
            rel.split("/")[-3] if "co_opt" in rel else rel.split("/")[-2])
        table.append((name, len(key), reference_packing(wn, wp), plan))
    table.sort(key=lambda t: (t[0][:2], t[3]["area_um2"]))
    print(f"  {'design':22s} {'stages':>6s} {'ref rows':>8s} {'ref h um':>8s} {'ref um2':>9s} {'rows':>5s} {'h um':>7s} "
          f"{'um2':>9s} {'area':>6s} {'splits':>6s}")
    for name, n, (orows, oh, oarea), plan in table:
        print(f"  {name:22s} {n:6d} {orows:8d} {oh / 1000:8.2f} {oarea:9.1f} {plan['n_rows']:5d} {plan['height_nm'] / 1000:7.2f} "
              f"{plan['area_um2']:9.1f} {plan['area_um2'] / oarea - 1:+6.0%} {plan['split_stages']:6d}")
    tx = [t for t in table if t[0].startswith("tx")]
    total_ref, total_new = sum(t[2][2] for t in tx), sum(t[3]["area_um2"] for t in tx)
    print(f"  TX total area {total_ref:.0f} -> {total_new:.0f} um2 ({total_new / total_ref - 1:+.0%}); "
          f"TX designs within 13 rows of 2470 nm (32.1 um): {sum(t[3]['height_nm'] <= 13 * 2470 for t in tx)} "
          f"(ref {sum(t[2][1] <= 13 * 2470 for t in tx)}) of {len(tx)}; slowest plan {slowest:.1f} s")


def main():
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()   # --help; no options
    for test in (test_parser, test_known, test_rejects, test_test_set):
        before = len(failures)
        test()
        print(f"{test.__name__}: {'ok' if len(failures) == before else 'FAILED'}")
    for f in failures[:30]:
        print("  FAIL", f)
    print("all checks passed" if not failures else f"{len(failures)} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
