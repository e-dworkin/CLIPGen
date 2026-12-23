"""CLIPGen TX/RX inverter chain -> laygo2 chain parameters (exact widths).

Reads one CLIPGen subckt (`tx` in txip.scs or `rx` in rxip.scs) with clipgen_parse:
non-MOS elements (Req/Ceq, RT/R_bias) are dropped, CLIPGen's parallel pieces of one
device are merged, and the chain is traced from the first port. Ports follow CLIPGen:
.subckt tx in VDD VSS txpad and .subckt rx PAD VDD VSS out, so the input, VDD and VSS
are ports 1-3. Sizes and the row plan follow sizing.py, and the row length limit is the
run's lane width from CLIPGen's area.csv when there is one.

Writes to --out (default out/params/ in the generator folder; params/ holds the shipped examples):
  <name>.json      chain parameters for chain_gen.py (per stage: requested and drawn widths,
                   planned nf and fingers, nets; max_row_nm; the lane height budget). The row
                   height cap is not stored: chain_gen takes it from the tech module (rules.H_MAX)
                   unless --max-row-height is given here or there.
  <name>.map.json  CLIPGen instance(s) -> device, requested vs drawn W
  <name>.cdl       as-drawn LVS source netlist (total W per device)

Usage (laygo2 environment active):
  python clipgen_export.py <run>/pareto_NNN/tx/txip.scs
  python clipgen_export.py <run>/pareto_NNN/rx/rxip.scs --subckt rx
  (runs from older CLIPGen versions: <run>/link_library/txip.scs, rxip.scs)
"""

import argparse
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

from cdl import write_cdl  # noqa: E402
from clipgen_parse import read_chain  # noqa: E402
import techlib  # noqa: E402
from sizing import DEFAULT_MAX_ROW_NM, default_max_row_h, plan_chain, print_plan  # noqa: E402

AREA_BLOCK = {"tx": "txip", "rx": "rxip"}


def lane_width(src, subckt):
    """The run's lane width from area.csv in the nearest folder above src: (nm, path), or (None, None)."""
    for folder in Path(src).resolve().parents:
        area = folder / "area.csv"
        if area.exists():
            with open(area) as f:
                for row in csv.DictReader(f):
                    if row["block"] == AREA_BLOCK[subckt]:
                        return int(round(float(row["lane_width_um"]) * 1000)), str(area)
    return None, None


def height_budget(src, subckt):
    """The height the run's lane leaves for the chain, um, from area.csv: {"pad_band", "pitch"}, or None.

    pad_band: what the rest of the lane leaves under the pad band (the lane stays pad-limited); pitch: up to the bump
    pitch, past which CLIPGen warns. Both are approximate for co_opt designs, whose equalization area differs.
    """
    for folder in Path(src).resolve().parents:
        area = folder / "area.csv"
        if area.exists():
            with open(area) as f:
                for row in csv.DictReader(f):
                    if row["block"] == AREA_BLOCK[subckt]:
                        lane = float(row["lane_width_um"])
                        other = (float(row["total_component_um2"]) - float(row["active_um2"])) / lane
                        return {"pad_band": round(float(row["pad_band_h_um"]) - other, 2),
                                "pitch": round(float(row["bump_pitch_um"]) - float(row["active_overhead_um"]) - other, 2)}
    return None


def lane_fit(height_um, budget):
    """'pad band', 'pitch' or 'NO' for a chain this tall in this lane budget; None without a budget."""
    if not budget:
        return None
    return "pad band" if height_um <= budget["pad_band"] else ("pitch" if height_um <= budget["pitch"] else "NO")


def report_fit(height_um, budget, out=print):
    """Report (never refuse) how the chain's height compares with the lane's budget. Returns the lane_fit value."""
    fit = lane_fit(height_um, budget)
    if fit == "pitch":
        out(f"  note: the chain is {height_um:g} um tall, over the {budget['pad_band']:g} um the pad band leaves; "
            f"the lane grows past the pad band but stays within the bump pitch ({budget['pitch']:g} um)")
    elif fit == "NO" and budget["pitch"] <= 0:
        out(f"  WARNING: the rest of CLIPGen's lane is already {-budget['pitch']:g} um taller than its bump pitch, before "
            f"this {height_um:g} um chain (CLIPGen warns about it in its run log); drawn anyway (the link needs a larger "
            "bump pitch or a multi-row bump map)")
    elif fit == "NO":
        out(f"  WARNING: the chain is {height_um:g} um tall, over the lane's bump-pitch budget of {budget['pitch']:g} um; "
            "drawn anyway (the lane must grow, or the run needs a longer lane width)")
    return fit


def default_name(subckt):
    """<subckt>_chain_<pdk>, <pdk> from the tech module's name laygo2_tech_<pdk> (e.g. tx_chain_mypdk)."""
    pdk = techlib.tech.__name__.split(".")[-1]
    pdk = pdk[len("laygo2_tech_"):] if pdk.startswith("laygo2_tech_") else pdk
    return f"{subckt}_chain_{pdk}"


def export(src, subckt, name, libname, max_row_h=None):
    """Parse, size and plan one CLIPGen chain. Returns (params, map, cdl devices, ports, plan).

    max_row_h: a row height cap to store in the params file; None (the default) leaves it to the tech module.
    """
    devices = techlib.tech.devices
    ports, stages, dropped = read_chain(src, subckt, {devices["nmos"]["model"]: "n", devices["pmos"]["model"]: "p"})
    inp, vdd, vss = ports[0], ports[1], ports[2]
    out_net = stages[-1]["out"]
    for st in stages:
        for d in (st["n"], st["p"]):
            l_nm = devices["nmos" if d["type"] == "n" else "pmos"]["l_nm"]
            if round(d["l"] * 1e9, 6) != l_nm:
                raise SystemExit(f"{d['inst']}: L = {d['l'] * 1e9:g} nm, but the templates draw {l_nm} nm")

    src = str(Path(src).resolve())
    max_row, area = lane_width(src, subckt)
    max_row = max_row or DEFAULT_MAX_ROW_NM
    sized, plan = plan_chain([st["n"]["w"] * 1e9 for st in stages], [st["p"]["w"] * 1e9 for st in stages],
                             nets=[stages[0]["in"]] + [st["out"] for st in stages], max_row_nm=max_row,
                             max_row_h=max_row_h or default_max_row_h())
    rows, cdl_devs = [], []
    for i, (st, s) in enumerate(zip(stages, sized), 1):
        for t, device in (("n", "nmos"), ("p", "pmos")):
            d, drawn = st[t], s[device]
            dev = f"m{t}{i}"
            w_req = d["w"] * 1e9
            rows.append({"laygo2": dev, "clipgen": d["insts"], "stage": i, "type": t,
                         "w_clipgen_nm": round(w_req, 4), "nf": s["nf"], "w_finger_nm": drawn["w_finger_nm"],
                         "n_wide": drawn["n_wide"], "w_drawn_nm": drawn["w_nm"],
                         "error_pct": round(100 * (drawn["w_nm"] - w_req) / w_req, 4), "l_nm": d["l"] * 1e9})
            cdl_devs.append(dict(name=dev, d=d["d"], g=d["g"], s=d["s"], b=d["b"], model=d["model"],
                                 w_nm=drawn["w_nm"], l_nm=d["l"] * 1e9))

    params = {"cellname": name, "libname": libname, "source": src, "subckt": subckt,
              "ports": {"in": inp, "out": out_net, "vdd": vdd, "vss": vss}, "l_nm": devices["nmos"]["l_nm"],
              "max_row_nm": max_row, "max_row_source": area or "default", "max_row_h": max_row_h,
              "lane_height_um": height_budget(src, subckt), "stages": sized}
    mapping = {"source": src, "subckt": subckt, "dropped": dropped, "devices": rows}
    return params, mapping, cdl_devs, [inp, out_net, vdd, vss], plan


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("scs", help="CLIPGen txip.scs or rxip.scs")
    ap.add_argument("--subckt", default="tx", choices=["tx", "rx"])
    ap.add_argument("--name", default=None, help="cell name (default <subckt>_chain_<pdk>, <pdk> from the tech module name)")
    ap.add_argument("--libname", default="clipgen_layout")
    ap.add_argument("--out", default=str(HERE / "out" / "params"),
                    help="output folder (default out/params; params/ holds the shipped examples)")
    ap.add_argument("--tech", default=None, help="tech module laygo2_tech_<pdk> (default: LAYGO2_TECH)")
    ap.add_argument("--max-row-height", type=int, default=None,
                    help="store this row height cap, nm (default: none stored; chain_gen uses the module's H_MAX)")
    a = ap.parse_args()
    try:
        techlib.use(a.tech)
    except ModuleNotFoundError as e:
        raise SystemExit(f"error: {e}")
    name = a.name or default_name(a.subckt)

    params, mapping, cdl_devs, ports, plan = export(a.scs, a.subckt, name, a.libname, a.max_row_height)
    odir = Path(a.out)
    odir.mkdir(parents=True, exist_ok=True)
    (odir / f"{name}.json").write_text(json.dumps(params, indent=2) + "\n")
    (odir / f"{name}.map.json").write_text(json.dumps(mapping, indent=2) + "\n")
    write_cdl(odir / f"{name}.cdl", name, ports, cdl_devs,
              header=[f"Generated by clipgen_export.py from {params['source']}",
                      f"subckt {a.subckt}; non-MOS elements dropped; {len(params['stages'])} stages; exact widths.",
                      "As-drawn devices (total W, the sum over the fingers) for an LVS source netlist."])

    pt = params["ports"]
    print(f"{a.scs}: {len(params['stages'])} stages, ports {pt['in']} -> {pt['out']}, rails {pt['vdd']}/{pt['vss']}")
    print(f"  dropped: {', '.join(l.split()[0] for l in mapping['dropped']) or 'nothing'}")
    print(f"  {'dev':5s} {'CLIPGen':22s} {'W CLIPGen nm':>13s} {'nf':>5s} {'W/finger':>9s} {'wide':>5s} {'W drawn':>9s} {'error %':>8s}")
    for r in mapping["devices"]:
        print(f"  {r['laygo2']:5s} {'+'.join(r['clipgen'])[:22]:22s} {r['w_clipgen_nm']:13.1f} {r['nf']:5d} "
              f"{r['w_finger_nm']:9d} {r['n_wide']:5d} {r['w_drawn_nm']:9d} {r['error_pct']:8.3f}")
    print_plan(params["stages"], plan)
    report_fit(plan["height_nm"] / 1000, params["lane_height_um"])
    print(f"  wrote {odir}/{name}.json, .map.json, .cdl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
