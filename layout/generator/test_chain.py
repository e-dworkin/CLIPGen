"""Tests of chain_gen.py: whole chains, DRC/LVS clean with exact widths.

Run from the generator folder with the laygo2 environment active:
    python test_chain.py            # every case
    python test_chain.py tx4 rx2    # only these

Each case generates a chain and runs the verifier (verifier.py). Besides DRC and LVS, it adds up
the finger widths in the extracted netlist per gate net and model: LVS may accept a
width within a tolerance (FreePDK45: 4 nm), so only this shows each stage's total is exact.
Results go to out/chain_test/<case>/.
Exit status: 0 when every case passes, 1 otherwise.
"""

import argparse
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

import chain_gen
import techlib
import verifier

HERE = Path(__file__).resolve().parent
OUT = HERE / "out" / "chain_test"
TX4 = ([400, 1600, 6400, 25600], [600, 2400, 9600, 38400])
TX8 = ([400, 1270, 4032.3, 12802.5, 40648.2, 129058.5, 409762.3, 1301000.1],
       [600, 1905, 6048.4, 19203.8, 60972.3, 193587.8, 614643.4, 1951500.1])


def params_case(path):
    p = json.loads((HERE / path).read_text())
    return dict(wn=[s["nmos"]["w_req_nm"] for s in p["stages"]], wp=[s["pmos"]["w_req_nm"] for s in p["stages"]],
                nets=[p["stages"][0]["in"]] + [s["out"] for s in p["stages"]], ports=p["ports"],
                max_row_nm=p["max_row_nm"], max_row_h=p["max_row_h"])


# name: generate() arguments. The four milestones first.
CASES = {
    "two_stage": dict(wn=[400, 1600], wp=[600, 2400]),
    "tx4": dict(wn=TX4[0], wp=TX4[1]),
    "tx4_rows_5um": dict(wn=TX4[0], wp=TX4[1], max_row_nm=5000),
    "tx4_rows_3um": dict(wn=TX4[0], wp=TX4[1], max_row_nm=3000),
    "tx4_rows_2um": dict(wn=TX4[0], wp=TX4[1], max_row_nm=2000),
    "tx4_rows_1p52um": dict(wn=TX4[0], wp=TX4[1], max_row_nm=8 * techlib.tech.rules.PITCH),   # 8 columns (FreePDK45 1520)
    "tx4_rows_1p33um": dict(wn=TX4[0], wp=TX4[1], max_row_nm=7 * techlib.tech.rules.PITCH),   # 7, the shortest (1330)
    "tx8": dict(wn=TX8[0], wp=TX8[1]),
    # CLIPGen inputs through params files (CLIPGen's net names), and other options.
    "tx_params": params_case("params/tx_chain_fp45.json"),
    "rx_params": params_case("params/rx_chain_fp45.json"),
    "three_stage": dict(wn=[400, 1200, 3600], wp=[600, 1800, 5400]),
    "tx4_nf": dict(wn=TX4[0], wp=TX4[1], nf=[1, 4, 16, 64]),
    "tx4_two_rows": dict(wn=TX4[0], wp=TX4[1], rows=2),
}


def models():
    """(device, model name as the extracted netlist writes it, lower case) from the tech module."""
    return [(d, techlib.tech.devices[d]["model"].lower()) for d in ("nmos", "pmos")]


def extracted(sp):
    """Summed W per (model, gate net of the top cell) from the extracted netlist sp.

    Calibre's hierarchical LVS may group repeated geometry of a large flat layout into its own subcircuits
    (ICV_1, ...), whose net names are local. Devices are therefore flattened: each instance's ports are mapped to
    the nets it connects in its parent, and nets inside a subcircuit get the instance path as a prefix.
    """
    cells, top, cur = {}, None, None
    for line in Path(sp).read_text().splitlines():
        tok = line.split()
        if not tok:
            continue
        if tok[0].upper() == ".SUBCKT":
            cur = cells.setdefault(tok[1], {"ports": tok[2:], "devs": [], "insts": []})
            top = tok[1]   # the top cell is the last one defined
        elif tok[0].upper() == ".ENDS":
            cur = None
        elif cur is not None and tok[0][0] in "Mm":
            m = re.match(r"M\S+ \S+ (\S+) \S+ \S+ (\S+) L=\S+ W=(\S+)", line)
            if m:
                cur["devs"].append((m.group(2).lower(), m.group(1), round(float(m.group(3)) * 1e9, 3)))
        elif cur is not None and tok[0][0] in "Xx":
            args = tok[1:next((i for i, t in enumerate(tok) if t.startswith("$")), len(tok))]   # nets, then cell
            cur["insts"].append((tok[0], args[-1], args[:-1]))
    sums = Counter()

    def walk(cell, nets, path):
        c = cells[cell]
        name = lambda n: nets.get(n, f"{path}/{n}")
        for model, gate, w in c["devs"]:
            sums[(model, name(gate))] += w
        for inst, sub, conn in c["insts"]:
            walk(sub, dict(zip(cells[sub]["ports"], (name(n) for n in conn))), f"{path}/{inst}")
    walk(top, {p: p for p in cells[top]["ports"]}, "")
    return sums


def run(name, kwargs):
    folder = OUT / name
    t0 = time.time()
    try:
        s = chain_gen.generate(cellname=name, out=str(folder), quiet=True, **kwargs)
    except Exception as e:   # a routing or planning failure is a test failure, not a crash
        print(f"{name:16s} FAILED: {type(e).__name__}: {e}")
        return False
    sizes = json.loads((folder / "sizes.json").read_text())
    want = sorted((m, st[d]["w_nm"]) for st in sizes["stages"] for d, m in models())
    got = sorted((m, w) for (m, _), w in extracted(verifier.extracted(s["verify"])).items()) if s["lvs"]["status"] != "error" else []
    exact = got == sorted((m, float(w)) for m, w in want)
    ok = s["status"] == "pass" and exact
    drc = s["drc"]["status"] + (f" {s['drc']['failing']}" if s["drc"].get("failing") else "")
    print(f"{name:16s} {s['stages']:2d} stages {s['rows']:2d} rows {s['width_nm'] / 1000:7.2f} x {s['height_nm'] / 1000:6.2f} um "
          f"{s['power_straps']:3d} straps  DRC {drc:5s} LVS {s['lvs'].get('result', s['lvs']['status']):9s} "
          f"widths {'exact' if exact else 'NOT EXACT'}  ({time.time() - t0:.0f} s)")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cases", nargs="*", metavar="case", help=f"cases to run (default: all): {', '.join(CASES)}")
    names = ap.parse_args().cases or list(CASES)
    unknown = [n for n in names if n not in CASES]
    if unknown:
        ap.error(f"unknown case(s) {', '.join(unknown)}; known: {', '.join(CASES)}")
    results = [run(n, CASES[n]) for n in names]
    print("all cases pass" if all(results) else f"{results.count(False)} case(s) FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
