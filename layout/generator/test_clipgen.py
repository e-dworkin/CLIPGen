"""Every distinct CLIPGen test design through chain_gen.py.

Run from the generator folder with the laygo2 environment active:
    python test_clipgen.py                 # all distinct TX and RX designs, smallest first
    python test_clipgen.py --only tx_co_opt_003

The designs are the CLIPGen netlists in test_data/clipgen_parsed.json, bundled in test_data/clipgen/
(LAYGO2_CLIPGEN_DESIGNS points at another folder laid out the same way); netlists with the same stage sizes count once.
Each is read with clipgen_parse, drawn with CLIPGen's net names and its run's lane width
(area.csv), and checked: DRC, LVS, exact extracted widths, and LVS against the requested
(unrounded) CLIPGen widths. The height is compared with the lane height budget of the run
in area.csv: the chain alone may use what the rest of the lane leaves under the pad band
(the lane stays pad-limited), or up to the bump pitch (where CLIPGen warns). Both are
approximate for the co_opt designs, whose equalization area differs from the run's.
Results go to out/clipgen/<design>/, out/clipgen/results.csv and out/clipgen/results.md.
The bundled designs are FreePDK45 netlists: with a tech module whose device models differ
(module_matches()), the suite is skipped and says so.
Exit status: 0 when every design is clean (or the suite is skipped), 1 otherwise.
"""

import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

import chain_gen
import techlib
import verifier
from clipgen_export import height_budget, lane_width
from clipgen_parse import read_chain
from test_chain import extracted, models
from test_matrix import requested_lvs

HERE = Path(__file__).resolve().parent
CLIPGEN = Path(os.environ.get("LAYGO2_CLIPGEN_DESIGNS", HERE / "test_data" / "clipgen"))   # bundled copies
OUT = HERE / "out" / "clipgen"
SNAPSHOT = json.loads((HERE / "test_data" / "clipgen_parsed.json").read_text())


def module_matches():
    """(True, "") if the tech module's device models are the ones the test designs use, else (False, reason)."""
    want = sorted({st[t]["model"].lower() for d in SNAPSHOT.values() for st in d["stages"] for t in ("n", "p")})
    have = sorted(m for _, m in models())
    if want == have:
        return True, ""
    return False, (f"test_clipgen skipped: the CLIPGen test designs use models {', '.join(want)}; "
                   f"tech module {techlib.tech.__name__} draws {', '.join(have)}")


def design_name(rel, subckt):
    """A short name: tx_co_opt_003, tx_link_library, tx_channel, rx_template, ..."""
    parts = Path(rel).parts
    if "co_opt" in parts:
        return f"{subckt}_co_opt_{parts[parts.index('co_opt') + 1].split('_')[-1]}"
    if parts[0] == "templates":
        return f"{subckt}_template"
    return f"{subckt}_{parts[-2]}"


def designs():
    """One CLIPGen netlist per distinct set of stage sizes, smallest total width first."""
    seen = {}
    for rel, want in SNAPSHOT.items():
        key = (want["subckt"], tuple((s["n"]["w"], s["p"]["w"]) for s in want["stages"]))
        if key not in seen:
            seen[key] = rel
    out = [(design_name(rel, key[0]), rel, key[0], sum(a + b for a, b in key[1])) for key, rel in seen.items()]
    return sorted(out, key=lambda d: (d[3], d[0]))


def run(name, rel, subckt):
    src = CLIPGEN / rel
    folder = OUT / name
    dev = techlib.tech.devices
    ports, stages, _ = read_chain(src, subckt, {dev["nmos"]["model"]: "n", dev["pmos"]["model"]: "p"})
    kw = dict(wn=[st["n"]["w"] * 1e9 for st in stages], wp=[st["p"]["w"] * 1e9 for st in stages],
              nets=[stages[0]["in"]] + [st["out"] for st in stages],
              ports={"in": ports[0], "out": stages[-1]["out"], "vdd": ports[1], "vss": ports[2]})
    max_row, _ = lane_width(src, subckt)
    if max_row:
        kw["max_row_nm"] = max_row
    budget = height_budget(src, subckt)
    pad_h, pitch_h = (budget["pad_band"], budget["pitch"]) if budget else (None, None)
    row = dict(design=name, source=rel, stages=len(stages), rows="", width_um="", height_um="", area_um2="",
               pad_budget_um=pad_h, pitch_budget_um=pitch_h, fits="", draw_s="", verify_s="", gds_mb="",
               drc="", lvs="", widths="", requested="", ok=False, note="")
    t0 = time.time()
    try:
        s = chain_gen.generate(cellname=name, out=str(folder), quiet=True, lane_height=budget, **kw)
    except Exception as e:
        row.update(note=f"FAILED {type(e).__name__}: {e}", draw_s=round(time.time() - t0, 1))
        return row
    sizes = json.loads((folder / "sizes.json").read_text())
    want = sorted((m, float(st[d]["w_nm"])) for st in sizes["stages"] for d, m in models())
    got = sorted((m, w) for (m, _), w in extracted(verifier.extracted(s["verify"])).items()) \
        if s["lvs"]["status"] != "error" else []
    h = s["height_nm"] / 1000
    fits = s["lane_fit"] or "-"
    row.update(rows=s["rows"], width_um=s["width_nm"] / 1000, height_um=h, area_um2=s["area_um2"], fits=fits,
               draw_s=s["seconds_to_draw"], verify_s=s["verify"].get("seconds"),
               gds_mb=round(os.path.getsize(folder / f"{name}.gds") / 1e6, 2),
               drc=s["drc"]["status"] + "".join(f" {k}:{v}" for k, v in s["drc"].get("failing", {}).items()),
               lvs=s["lvs"].get("result", s["lvs"]["status"]), widths="exact" if got == want else "NOT EXACT")
    row["requested"] = requested_lvs(name, folder, kw, [kw["nets"][0], kw["nets"][-1], ports[1], ports[2]])
    row["ok"] = s["status"] == "pass" and got == want and row["requested"] in ("pass", "n/a")
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--check-models", action="store_true",
                    help="only report whether the tech module's device models match the designs (exit 0 if they do)")
    a = ap.parse_args()
    ok, why = module_matches()
    if a.check_models or not ok:
        print(why or f"tech module {techlib.tech.__name__} matches the CLIPGen test designs")
        return 0 if (ok or not a.check_models) else 1
    OUT.mkdir(parents=True, exist_ok=True)
    todo = [d for d in designs() if not a.only or d[0] in a.only]
    rows = []
    for name, rel, subckt, _ in todo:
        r = run(name, rel, subckt)
        rows.append(r)
        print(f"{name:18s} {r['stages']:2d} st {str(r['rows']):>4s} rows {str(r['width_um']):>6s} x {str(r['height_um']):>7s} um "
              f"fits {r['fits']:8s} draw {str(r['draw_s']):>6s} s verify {str(r['verify_s']):>6s} s {str(r['gds_mb']):>6s} MB  "
              f"DRC {r['drc']:5s} LVS {r['lvs']:8s} {r['widths']:9s} req {r['requested'] or '-':8s} "
              f"{'ok' if r['ok'] else 'NOT OK'} {r['note']}", flush=True)
        with open(OUT / "results.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    bad = [r["design"] for r in rows if not r["ok"]]
    print(f"{len(rows) - len(bad)} of {len(rows)} designs clean" + (f"; NOT clean: {', '.join(bad)}" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
