"""Resistor-capacitor model of a chain's wiring, built from the generator's own placement.

The generator places and routes the chain in-process (chain_gen.Chain: place, route_signals, route_power; nothing is
exported), and this module turns what it drew into networks:

Signal nets. For each stage output net: the driver's metal2 drain bars (DN, DP), the load's gate bar (metal1 and
metal2 in parallel), every metal3 wire and via2 of the net (outputs, jogs, row-to-row links, the IN stub), each finger's
drain strap + via1 and gate contact + via1. Drivers are the fingers themselves: each drain column connects to an ideal
step through the on-resistance of the fingers it serves; the falling edge uses the NMOS (DN bar), the rising edge the
PMOS (DP bar). Loads are the next stage's gates (measured input capacitance per um, e3_gatecap.py) plus wire
capacitance.

Criterion: the wiring's Elmore delay to the farthest gate, i.e. the first moment with the wiring minus the first
moment with ideal (zero-resistance) wiring, is at most 10% of the driver-only first moment (the same ratio as 10% of
the driving stage's schematic delay from e1_currents.py, in consistent units). The wiring includes the poly inside
each finger, which metal sizing cannot change. For the last stage, whose load is outside the cell, the criterion is
the equivalent lumped one: the wiring's effective resistance from the drains to the OUT pin is at most 10% of the
stage's driver resistance.

Units inside: ohm, fF, ps (ohm x fF = 1e-3 ps), nm.
"""


import os as _os
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")   # numpy reserves memory per BLAS thread at import, which can fail on many-core machines with strict memory limits
import json
import os
import sys
from collections import defaultdict

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import techlib  # noqa: E402

LIMIT = 0.10                # wiring-delay limit: the delay the wiring adds <= 10% of the driving stage's own delay
# Wire capacitance and the poly pad resistance come from the tech module (rules.ELEC.WIRE_C_FF_PER_UM, M4_C_FF_PER_UM,
# POLY_PAD_R).


# --------------------------------------------------------------------------------------------------------------
# Layout: the generator's placement and routing, in-process
# --------------------------------------------------------------------------------------------------------------

def build_layout(params_file=None, wn=None, wp=None, max_row_nm=None, power_pitch=None, strap_w=None,
                 power_style="dense", signal_taps=False, max_row_h=None, ladder=False):
    """Plan, place and route a chain like chain_gen.generate does, without exporting. Returns the Chain."""
    import chain_gen
    from sizing import plan_chain
    if params_file:
        p = json.load(open(params_file))
        wn = [s["nmos"]["w_req_nm"] for s in p["stages"]]
        wp = [s["pmos"]["w_req_nm"] for s in p["stages"]]
        nets = [p["stages"][0]["in"]] + [s["out"] for s in p["stages"]]
        ports = {"in": p["ports"]["in"], "out": p["ports"]["out"], "vdd": p["ports"]["vdd"], "vss": p["ports"]["vss"]}
        max_row_nm = max_row_nm or p.get("max_row_nm")
        name = p.get("cellname", "chain")
    else:
        nets, ports, name = None, {"in": "IN", "out": "OUT", "vdd": "VDD", "vss": "VSS"}, "chain"
    max_row_nm = max_row_nm or chain_gen.DEFAULT_MAX_ROW_NM
    stages, plan = plan_chain(wn, wp, nets=nets, max_row_nm=max_row_nm, max_row_h=max_row_h)
    ch = chain_gen.Chain(stages, plan, name, "e3", vdd=ports["vdd"], vss=ports["vss"], ladder=ladder)
    ch.place()
    ch.route_signals()
    if signal_taps:
        ch.route_signal_taps()
    if power_style == "dense":
        ch.power_pins, ch.straps = ch.route_power_dense()
    else:
        ch.power_pins, ch.straps = ch.route_power(strap_w, power_pitch or chain_gen.POWER_PITCH)
    ch.ports = ports
    return ch


def pieces(ch):
    return [pc for row in ch.rows for pc in row]


# --------------------------------------------------------------------------------------------------------------
# A small linear network: nodes, resistors, capacitors
# --------------------------------------------------------------------------------------------------------------

class Net:
    def __init__(self, name):
        self.name, self.ids, self.R, self.C = name, {}, [], defaultdict(float)

    def node(self, key):
        if key not in self.ids:
            self.ids[key] = len(self.ids)
        return self.ids[key]

    def res(self, a, b, r, kind):
        if r <= 0:
            r = 1e-6
        self.R.append((self.node(a), self.node(b), r, kind))

    def cap(self, a, c):
        self.C[self.node(a)] += c

    def conductance(self, extra=None):
        """G matrix over all nodes; extra: {node: conductance to the reference} (driver connections)."""
        n = len(self.ids)
        G = np.zeros((n, n))
        for a, b, r, _ in self.R:
            g = 1.0 / r
            G[a, a] += g
            G[b, b] += g
            G[a, b] -= g
            G[b, a] -= g
        for a, g in (extra or {}).items():
            G[a, a] += g
        return G


def first_moment(net, drivers, caps=None):
    """Elmore delay (ohm x fF) at every node, for an ideal step through {node: resistance} driver connections."""
    G = net.conductance(extra={a: 1.0 / r for a, r in drivers.items()})
    c = np.zeros(len(net.ids))
    for a, v in (caps if caps is not None else net.C).items():
        c[a] = v
    return np.linalg.solve(G, c)


# --------------------------------------------------------------------------------------------------------------
# Signal nets
# --------------------------------------------------------------------------------------------------------------

def _bar_at(pcs, x, y, tol=None):
    """(piece index, bar tag) of the metal2 bar that a via2 at (x, y) lands on. (x, y) is the cut's box midpoint, which
    for a cut size of an odd number of grid steps sits half a step off the bar track and column: match within one grid
    step."""
    tol = techlib.tech.rules.GRID if tol is None else tol
    for i, pc in enumerate(pcs):
        xs = sorted(pc["col_x"])
        for tag, yb in pc["y_bar"].items():
            if abs(yb - y) <= tol and xs[0] - tol <= x <= xs[-1] + tol:
                return i, tag
    return None


def ladder_cuts(pc, dev, w_f):
    """Cuts a drain via ladder can hold in one drain column of piece pc: along the metal1 drain strap from the drain
    bar (T_D) to the active's far edge, stopping short of the gate row."""
    t = techlib.tech
    yg = pc["yg"] if dev == "nmos" else pc["h"] - pc["yg"]      # gate row distance from this device's rail
    if hasattr(t, "cmos_ladder_cuts"):                          # the template's own ladder: exact cut count
        return len(t.cmos_ladder_cuts(w_f, yg))
    return 1                                                    # no ladders in this module: the single drain via1


def signal_net(ch, stage, c_in_ff_per_um, r_finger, wire_c=None, template=None):
    """The output net of `stage`: (Net, drivers_fall, drivers_rise, gate nodes, pin node or None).

    template: {"ladder": True} gives every drain column a via1 ladder (as many cuts as fit, ladder_cuts) and lets each
    tap's via2 on a drain bar use the same number of cuts (through a metal2 strip over the column); "strap_w" widens
    the metal1 drain strap (nm). Default: as the chain was drawn."""
    t = techlib.tech
    r = t.rules
    E = r.ELEC
    wire_c = E.WIRE_C_FF_PER_UM if wire_c is None else wire_c
    if template is None and getattr(ch, "ladder", False):   # drawn with drain via ladders
        template = {"ladder": True, "strap_w": r.MW}
    st = ch.by_stage[stage]
    netname = st["out"]
    pcs = pieces(ch)
    net = Net(netname)
    drv_fall, drv_rise, gates = {}, {}, []
    ladder_v2 = {}

    def bar_nodes(i, tag, xs, rsheet, layer):
        xs = sorted(set(xs))
        for a, b in zip(xs, xs[1:]):
            net.res((i, tag, a), (i, tag, b), rsheet * (b - a) / r.MW, (layer, r.MW))
            net.cap((i, tag, a), wire_c * (b - a) / 1000 / 2)
            net.cap((i, tag, b), wire_c * (b - a) / 1000 / 2)
        return xs

    for i, pc in enumerate(pcs):
        nf = pc["nf"]
        cx = pc["col_x"]
        if pc["stage"] == stage:                     # driver: drain bars, drain straps, finger resistance
            sp = next(p for row in ch.plan["rows"] for p in row["pieces"]
                      if p["stage"] == stage and p["piece"] == pc["piece"])
            for tag, dev, store in (("DN", "nmos", drv_fall), ("DP", "pmos", drv_rise)):
                w_f = sp[dev]["w_finger_nm"]
                xs = [cx[k] for k in range(nf + 1)]
                bar_nodes(i, tag, [x for k, x in enumerate(xs) if 1 <= k <= max(1, nf if nf % 2 else nf - 1)] or xs[1:2],
                          E.SHEET_R["metal2"], "metal2")
                for k in range(1, nf + 1, 2):        # drain columns
                    n_f = 2 if k < nf else 1         # fingers on each side of the drain column
                    sw = (template or {}).get("strap_w", r.MW)
                    nv1 = ladder_cuts(pc, dev, w_f) if (template or {}).get("ladder") else 1
                    # one via1 at the bar: the strap's resistance up to it (half, on average); with a ladder the cuts
                    # sit along the strap, so the current crosses about a quarter of it
                    strap = E.SHEET_R["metal1"] * (w_f / 2 + abs(r.T_D - 0)) / sw / (2 if nv1 == 1 else 4)
                    term = (i, tag, "d", k)
                    net.res((i, tag, cx[k]), term, E.via_r("via1", nv1) + strap, ("drain", nv1))
                    ladder_v2[(i, tag)] = nv1
                    store[net.node(term)] = r_finger[dev] / n_f
        if pc["stage"] == stage + 1:                 # load: gate bar, gate contacts, gate capacitance
            sp = next(p for row in ch.plan["rows"] for p in row["pieces"]
                      if p["stage"] == stage + 1 and p["piece"] == pc["piece"])
            gx = [(cx[k] + cx[k + 1]) / 2 for k in range(nf)]
            # As drawn: a metal2 bar (G, where via2 lands) and a metal1 bar (G1) over the gates, joined by one via1 per
            # gate; each gate's contact lands on the metal1 bar. Modelled as two bars, as drawn: one parallel conductor
            # underestimates the extracted delay spread along the row.
            bar_nodes(i, "G", list(cx) + gx, E.SHEET_R["metal2"], "metal2")
            bar_nodes(i, "G1", gx, E.SHEET_R["metal1"], "metal1")
            # Poly inside each finger (fixed by the template, not by metal sizing): poly sheet resistance x the distance
            # from the gate row to the device's center, after the poly pad resistance, as extraction models it.
            y_act, yg, l_g = r.Y_ACT, pc["yg"], t.devices["nmos"]["l_nm"]
            wn_f, wp_f = sp["nmos"]["w_finger_nm"], sp["pmos"]["w_finger_nm"]
            r_pn = E.SHEET_R["poly"] * abs(yg - (y_act + wn_f / 2)) / l_g
            r_pp = E.SHEET_R["poly"] * abs((pc["h"] - y_act - wp_f / 2) - yg) / l_g
            for k, x in enumerate(gx):
                c = (i, "G", "c", k)
                net.res((i, "G", x), (i, "G1", x), E.via_r("via1"), "via1")
                net.res((i, "G1", x), c, E.via_r("contact"), "contact")
                for dev, rp, w in (("n", r_pn, wn_f), ("p", r_pp, wp_f)):
                    term = (i, "G", "g", k, dev)
                    net.res(c, term, E.POLY_PAD_R + rp, "poly")
                    net.cap(term, c_in_ff_per_um * w / 1000.0)
                    gates.append(net.node(term))

    # metal3 and via2 of this net, as the router drew them
    m3 = [(tuple(b), n) for b, n in ch.wires.m3 if n == netname]
    v2 = [(tuple(b), n) for b, n in ch.wires.v2 if n == netname]
    pts = defaultdict(set)   # metal3 shape index -> coordinates along it where something connects
    def inside(b, x, y):
        return b[0] - 1 <= x <= b[2] + 1 and b[1] - 1 <= y <= b[3] + 1
    for s, (b, _) in enumerate(m3):
        vert = (b[3] - b[1]) >= (b[2] - b[0])
        pts[s].add(((b[0] + b[2]) / 2, b[1]) if vert else (b[0], (b[1] + b[3]) / 2))
        pts[s].add(((b[0] + b[2]) / 2, b[3]) if vert else (b[2], (b[1] + b[3]) / 2))
        for vb, _ in v2:
            vx, vy = (vb[0] + vb[2]) / 2, (vb[1] + vb[3]) / 2
            if inside(b, vx, vy):
                pts[s].add(((b[0] + b[2]) / 2, vy) if vert else (vx, (b[1] + b[3]) / 2))
    # metal3 to metal3 overlaps (corners, jogs): join at the overlap's center
    for s, (b, _) in enumerate(m3):
        for u, (c, _) in enumerate(m3[s + 1:], s + 1):
            ox0, oy0, ox1, oy1 = max(b[0], c[0]), max(b[1], c[1]), min(b[2], c[2]), min(b[3], c[3])
            if ox0 <= ox1 and oy0 <= oy1:
                x, y = (ox0 + ox1) / 2, (oy0 + oy1) / 2
                for sh, bb in ((s, b), (u, c)):
                    vert = (bb[3] - bb[1]) >= (bb[2] - bb[0])
                    pts[sh].add(((bb[0] + bb[2]) / 2, y) if vert else (x, (bb[1] + bb[3]) / 2))
                net.res(("m3", s, "ov", x, y), ("m3", u, "ov", x, y), 1e-6, "metal3")
                for sh, bb in ((s, b), (u, c)):
                    vert = (bb[3] - bb[1]) >= (bb[2] - bb[0])
                    p = ((bb[0] + bb[2]) / 2, y) if vert else (x, (bb[1] + bb[3]) / 2)
                    net.res(("m3", sh, "ov", x, y), ("m3", sh) + p, 1e-6, "metal3")
    # signal taps as drawn: metal4 buses with via3 down to the taps' and feeds' metal3
    bus_nodes = {}
    for bi, bus in enumerate(getattr(ch, "signal_buses", [])):
        if bus["net"] != netname:
            continue
        xs = sorted(x for x, _ in bus["via3"])
        for a, b_ in zip(xs, xs[1:]):
            net.res(("bus", bi, a), ("bus", bi, b_), E.wire_r("metal4", b_ - a, bus["w"]), ("metal4", bus["w"]))
            c = (E.M4_C_FF_PER_UM[0] + E.M4_C_FF_PER_UM[1] * bus["w"] / 1000.0) * (b_ - a) / 1000.0
            net.cap(("bus", bi, a), c / 2)
            net.cap(("bus", bi, b_), c / 2)
        for x, n3 in bus["via3"]:
            for s, (b, _) in enumerate(m3):
                if inside(b, x, bus["y"]):
                    pts[s].add(((b[0] + b[2]) / 2, bus["y"]))
                    net.res(("m3", s, (b[0] + b[2]) / 2, bus["y"]), ("bus", bi, x), E.via_r("via3", n3), ("via3", n3))
                    break
        bus_nodes[bi] = bus
    for s, (b, _) in enumerate(m3):
        vert = (b[3] - b[1]) >= (b[2] - b[0])
        w = (b[2] - b[0]) if vert else (b[3] - b[1])
        line = sorted(pts[s], key=lambda p: p[1] if vert else p[0])
        for p, q in zip(line, line[1:]):
            L = abs((q[1] - p[1]) if vert else (q[0] - p[0]))
            net.res(("m3", s) + p, ("m3", s) + q, E.SHEET_R["metal3"] * max(L, 1) / w, ("metal3", w))
            net.cap(("m3", s) + p, wire_c * L / 1000 / 2)
            net.cap(("m3", s) + q, wire_c * L / 1000 / 2)
    # via2: metal3 point to the bar below
    for vb, _ in v2:
        vx, vy = (vb[0] + vb[2]) / 2, (vb[1] + vb[3]) / 2
        hit = _bar_at(pcs, vx, vy)
        if hit is None:
            continue
        i, tag = hit
        # the nearest existing bar node
        cands = [k for k in net.ids if isinstance(k, tuple) and len(k) == 3 and k[0] == i and k[1] == tag]
        if not cands:
            continue
        bn = min(cands, key=lambda k: abs(k[2] - vx))
        for s, (b, _) in enumerate(m3):
            if inside(b, vx, vy):
                vert = (b[3] - b[1]) >= (b[2] - b[0])
                p = ((b[0] + b[2]) / 2, vy) if vert else (vx, (b[1] + b[3]) / 2)
                n2 = ladder_v2.get((i, tag), 1) if tag in ("DN", "DP") else 1
                net.res(("m3", s) + p, bn, E.via_r("via2", n2), ("via2", n2))
                if abs(bn[2] - vx) > 1:   # bar continues to the via's x
                    pass
                break
    pin = None
    if stage == max(ch.by_stage) and bus_nodes:
        last = max(pcs, key=lambda p: (p["stage"], p["piece"]))
        ob = next((bi for bi, b in bus_nodes.items() if b["row"] == last["row"]), None)
        if ob is not None:                  # OUT pin on the bus (chain_gen.add_pins): the bus node nearest its middle
            b = bus_nodes[ob]
            xm = (b["x0"] + b["x1"]) / 2
            pin = net.node(("bus", ob, min((x for x, _ in b["via3"]), key=lambda x: abs(x - xm))))
            return net, drv_fall, drv_rise, gates, pin
    if stage == max(ch.by_stage):           # the OUT pin: the last piece's OUT wire
        last = max(pcs, key=lambda p: (p["stage"], p["piece"]))
        ob = tuple(np.array(last["out"].xy).ravel())
        ob = (min(ob[0], ob[2]), min(ob[1], ob[3]), max(ob[0], ob[2]), max(ob[1], ob[3]))
        s = next((s for s, (b, _) in enumerate(m3) if tuple(b) == ob), None)
        if s is not None:
            pin = net.node(("m3", s) + max(pts[s], key=lambda p: p[1]))
    return net, drv_fall, drv_rise, gates, pin


def connected(net, start_nodes):
    adj = defaultdict(list)
    for a, b, _, _ in net.R:
        adj[a].append(b)
        adj[b].append(a)
    seen, todo = set(start_nodes), list(start_nodes)
    while todo:
        u = todo.pop()
        for v in adj[u]:
            if v not in seen:
                seen.add(v)
                todo.append(v)
    return seen


def analyse_signal(ch, stage, c_in, r_finger, budget_ps):
    """Criterion A for the output net of `stage`. Returns a dict (times in ps, resistances in ohm)."""
    net, dfall, drise, gates, pin = signal_net(ch, stage, c_in, r_finger)
    reach = connected(net, list(dfall) + list(drise))
    unreached = [g for g in gates if g not in reach]
    out = {"stage": stage, "net": net.name, "nodes": len(net.ids), "resistors": len(net.R),
           "gates": len(gates), "unconnected_gates": len(unreached), "budget_ps": budget_ps}
    if unreached:
        return out
    if gates:
        c_tot = sum(net.C.values())
        res = {}
        for edge, drv in (("fall", dfall), ("rise", drise)):
            m = first_moment(net, drv)
            r_par = 1.0 / sum(1.0 / v for v in drv.values())
            ideal = r_par * c_tot
            tw = (max(m[g] for g in gates) - ideal) * 1e-3
            res[edge] = {"wire_ps": round(tw, 3), "ideal_ps": round(ideal * 1e-3, 3),
                         "farthest_gate_ps": round(max(m[g] for g in gates) * 1e-3, 3)}
        out.update(res)
        out["wire_ps"] = max(res["fall"]["wire_ps"], res["rise"]["wire_ps"])
        out["wire_ratio"] = round(max(res[e]["wire_ps"] / res[e]["ideal_ps"] for e in ("fall", "rise")), 4)
        out["c_load_ff"] = round(c_tot, 1)
        out["pass"] = bool(out["wire_ratio"] <= LIMIT)
    elif pin is not None:                        # last stage: effective R to the pin vs the driver resistance
        res = {}
        for edge, drv in (("fall", dfall), ("rise", drise)):
            caps = {pin: 1.0}
            m = first_moment(net, drv, caps)
            r_par = 1.0 / sum(1.0 / v for v in drv.values())
            res[edge] = {"r_wire_ohm": round(m[pin] - r_par, 4), "r_driver_ohm": round(r_par, 4)}
        out.update(res)
        out["r_wire_ohm"] = max(res["fall"]["r_wire_ohm"], res["rise"]["r_wire_ohm"])
        out["r_budget_ohm"] = round(LIMIT * max(res["fall"]["r_driver_ohm"], res["rise"]["r_driver_ohm"]), 4)
        out["pass"] = bool(out["r_wire_ohm"] <= out["r_budget_ohm"])
    return out


def driver_resistance(stages, e1, c_in_ff_per_um):
    """Per-finger on-resistance of each stage (ohm), from the simulated stage delays (e1_currents.py): R_drv = t / (0.69 C_load), taken as
    R x W constant across stages 1..n-1 (their loads are known), split NMOS / PMOS by the drawn widths."""
    rw = []
    for k, st in enumerate(stages[:-1]):
        nxt = stages[k + 1]
        c_load = c_in_ff_per_um * (nxt["nmos"]["w_nm"] + nxt["pmos"]["w_nm"]) / 1000.0
        d = e1["stages"][k]["delay_ps"]
        for edge, dev in (("hl", "nmos"), ("lh", "pmos")):
            r = d[edge] / (0.69 * c_load * 1e-3)                    # ohm
            rw.append((dev, r * st[dev]["w_nm"] / 1000.0))          # ohm x um
    rw_dev = {dev: float(np.median([v for d_, v in rw if d_ == dev])) for dev in ("nmos", "pmos")}
    out = {}
    for st in stages:
        out[st["stage"]] = {dev: rw_dev[dev] / (st[dev]["w_finger_nm"] / 1000.0) for dev in ("nmos", "pmos")}
    return out, rw_dev


def signal_em(net, drivers, gates, i_side_a):
    """Branch currents (A) when the driver side delivers i_side_a in total, shared by the driver connections'
    conductances, into the gates in proportion to their capacitance (a DC picture of one switching edge)."""
    n = len(net.ids)
    G = net.conductance()
    gsum = sum(1.0 / r for r in drivers.values())
    I = np.zeros(n)
    for a, r in drivers.items():
        I[a] += i_side_a * (1.0 / r) / gsum
    csum = sum(net.C[g] for g in gates)
    for g in gates:
        I[g] -= i_side_a * net.C[g] / csum
    ref = gates[0]
    keep = [k for k in range(n) if k != ref]
    V = np.zeros(n)
    V[keep] = np.linalg.solve(G[np.ix_(keep, keep)] + 1e-12 * np.eye(len(keep)), I[keep])
    return [(a, b, (V[a] - V[b]) / rr, kind) for a, b, rr, kind in net.R]


def em_ratio(kind, i_rms_a, i_peak_a, temp_c=105.0):
    """Worst of rms and peak ratio for one branch (signal currents reverse, so the average is about 0)."""
    E = techlib.tech.rules.ELEC
    if not isinstance(kind, tuple):
        return None
    layer, size = kind
    if layer in ("via1", "via2", "via3", "via4"):
        lim = {k: E.via_em_limit(layer, size, k, temp_c) for k in ("rms", "peak")}
    elif layer == "drain":
        lim = {k: E.via_em_limit("via1", size, k, temp_c) for k in ("rms", "peak")}
    elif layer.startswith("metal"):
        lim = {k: E.em_limit(layer, size, k, temp_c) for k in ("rms", "peak")}
    else:
        return None
    return max(abs(i_rms_a) * 1e3 / lim["rms"], abs(i_peak_a) * 1e3 / lim["peak"])


# --------------------------------------------------------------------------------------------------------------
# Power network
# --------------------------------------------------------------------------------------------------------------

def power_net(ch, netname, rail_w=None, m4_w=None, m5_w=None, stack_cuts=None, via4_cuts=None):
    """VDD or VSS network as drawn: metal1 rails, metal4 over each rail (joined to it only at via stacks), via stacks
    (via1+via2+via3 to metal4, via4 to metal5), metal5 straps; pins at both ends of every strap. Optional widths and
    cut counts override what is drawn (for sizing). Returns (Net, pins, source columns {node: (stage, dev, n_fingers)},
    branch info)."""
    t = techlib.tech
    r = t.rules
    E = r.ELEC
    rail_w = rail_w or 2 * r.RAIL_HW
    m4_w = m4_w or r.STRAP_W
    m5_w = m5_w or r.STRAP_W
    sc = stack_cuts or 1
    v4c = via4_cuts or 1
    net = Net(netname)
    rails = [(i, y, n, x0, x1) for i, (y, n, x0, x1) in enumerate(ch.rails()) if n == netname]
    # strap rectangles (metal5) of this net, from the pins' source: ch.power_pins[net] lists them
    strap_rects = ch.power_pins.get(netname, [])
    stacks = [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b, n in ch.wires.v2 if n == netname]
    pcs = pieces(ch)
    xs_by_rail = defaultdict(set)
    sources = {}
    dev = "nmos" if netname == ch.vss else "pmos"
    for pc in pcs:
        y = (pc["rails"][netname][0][1] + pc["rails"][netname][1][1]) / 2
        ri = min(rails, key=lambda q: abs(q[1] - y))[0]
        nf = pc["nf"]
        for k in range(0, nf + 1, 2):
            n_f = (1 if k == 0 else 2) if k < nf else 1
            if nf == 1 and k == 0:
                n_f = 1
            x = pc["col_x"][k]
            xs_by_rail[ri].add(x)
            node = net.node(("rail", ri, x))
            prev = sources.get(node)
            sources[node] = (pc["stage"], dev, (prev[2] if prev else 0) + n_f)
    for x, y in stacks:
        ri = min(rails, key=lambda q: abs(q[1] - y))[0]
        xs_by_rail[ri].add(x)
    stack_x = defaultdict(set)
    for x, y in stacks:
        stack_x[min(rails, key=lambda q: abs(q[1] - y))[0]].add(x)
    for ri, y, n, x0, x1 in rails:
        xs = sorted(xs_by_rail[ri])
        for a, b in zip(xs, xs[1:]):
            net.res(("rail", ri, a), ("rail", ri, b), E.wire_r("metal1", b - a, rail_w), ("metal1", rail_w))
        sx = sorted(stack_x[ri])
        for a, b in zip(sx, sx[1:]):
            net.res(("m4", ri, a), ("m4", ri, b), E.wire_r("metal4", b - a, m4_w), ("metal4", m4_w))
        for x in sx:
            net.res(("rail", ri, x), ("m4", ri, x), (E.via_r("via1") + E.via_r("via2") + E.via_r("via3")) / sc,
                    ("stack", sc))
            net.res(("m4", ri, x), ("m5", x, ri), E.via_r("via4") / v4c, ("via4", v4c))
    pins = []
    for rect in strap_rects:
        (x0, y0), (x1, y1) = np.sort(np.array(rect.xy), axis=0)
        x = (x0 + x1) / 2
        ris = sorted([ri for ri, y, *_ in rails if any(abs(sx - x) < 1 for sx in stack_x[ri])],
                     key=lambda ri: [q[1] for q in rails if q[0] == ri][0])
        ys = {ri: [q[1] for q in rails if q[0] == ri][0] for ri in ris}
        for a, b in zip(ris, ris[1:]):
            net.res(("m5", x, a), ("m5", x, b), E.wire_r("metal5", abs(ys[b] - ys[a]), m5_w), ("metal5", m5_w))
        if ris:
            pins += [net.node(("m5", x, ris[0])), net.node(("m5", x, ris[-1]))]
    return net, sorted(set(pins)), sources


def power_net_drawn(ch, netname):
    """The dense power grid as chain_gen.route_power_dense drew it (ch.power_info): along each rail the metal1 rail,
    metal2 strip and metal4 strip (and the metal3 strip where drawn) in parallel, joined by the via1 row and the
    via2/via3 rows at their drawn positions; metal5 straps with their via4 arrays; pins at both ends of every strap."""
    t = techlib.tech
    r = t.rules
    E = r.ELEC
    info = ch.power_info
    net = Net(netname)
    rails = {q["i"]: q for q in info["rails"] if q["net"] == netname}
    dev = "nmos" if netname == ch.vss else "pmos"
    pts, sources = defaultdict(set), {}
    for pc in pieces(ch):
        y = (pc["rails"][netname][0][1] + pc["rails"][netname][1][1]) / 2
        ri = min(rails.values(), key=lambda q: abs(q["y"] - y))["i"]
        nf = pc["nf"]
        for k in range(0, nf + 1, 2):
            n_f = 1 if (k == 0 or k == nf) else 2
            x = pc["col_x"][k]
            pts[ri].add(x)
            node = net.node(("m1", ri, x))
            prev = sources.get(node)
            sources[node] = (pc["stage"], dev, (prev[2] if prev else 0) + n_f)
    for ri, q in rails.items():
        x0, x1 = q["x0"], q["x1"]
        v1 = q["v1_x"]   # the via1 positions the router drew (chain_gen.route_power_dense)
        v23 = q["via23"]
        straps = [s_ for s_ in info["straps"] if s_["net"] == netname and ri in s_["rails"]]
        allx = sorted(pts[ri] | set(v1) | set(v23) | {s_["x"] for s_ in straps} | {x0, x1})
        w2 = q.get("m2_h", 2 * r.MW)   # metal2 strip height as drawn (one via row: about 2 wire widths)
        rows = q.get("rows", 1)          # via rows along the rail (1 or 2); cuts in parallel
        for a, b in zip(allx, allx[1:]):
            net.res(("m1", ri, a), ("m1", ri, b), E.wire_r("metal1", b - a, 2 * r.RAIL_HW), ("metal1", 2 * r.RAIL_HW))
            net.res(("m2", ri, a), ("m2", ri, b), E.wire_r("metal2", b - a, w2), ("metal2", w2))
            w4 = q.get("m4_w", info["m4_w"])   # per rail (wider next to tall rows)
            net.res(("m4", ri, a), ("m4", ri, b), E.wire_r("metal4", b - a, w4), ("metal4", w4))
        for x in v1:
            net.res(("m1", ri, x), ("m2", ri, x), E.via_r("via1", rows), ("via1", rows))
        for x in v23:
            net.res(("m2", ri, x), ("m4", ri, x), E.via_r("via2", rows) + E.via_r("via3", rows), ("stack23", rows))
    pins = []
    for s_ in info["straps"]:
        if s_["net"] != netname:
            continue
        x = s_["x"]
        ris = sorted(s_["rails"], key=lambda i: rails[i]["y"])
        for ri in ris:
            n4 = s_.get("via4_by_rail", {}).get(ri, s_["via4"])   # cuts at this crossing (1, 4 or 9)
            net.res(("m4", ri, x), ("m5", x, ri), E.via_r("via4", n4), ("via4", n4))
        for a, b in zip(ris, ris[1:]):
            net.res(("m5", x, a), ("m5", x, b), E.wire_r("metal5", abs(rails[b]["y"] - rails[a]["y"]), s_.get("w", info["m5_w"])),
                    ("metal5", s_.get("w", info["m5_w"])))
        pins += [net.node(("m5", x, ris[0])), net.node(("m5", x, ris[-1]))]
    return net, sorted(set(pins)), sources


def solve_drop(net, pins, inject):
    """Drop (V, relative to the pins) at every node and branch currents (A) for injected currents {node: A}."""
    n = len(net.ids)
    G = net.conductance()
    I = np.zeros(n)
    for a, v in inject.items():
        I[a] = v
    free = [i for i in range(n) if i not in set(pins)]
    Gf = G[np.ix_(free, free)]
    V = np.zeros(n)
    V[free] = np.linalg.solve(Gf, I[free])
    branch = [(a, b, (V[a] - V[b]) / rr, kind) for a, b, rr, kind in net.R]
    return V, branch


def analyse_power(ch, e1, vdd=1.1, temp_c=105.0, sized=None, **sizes):
    """IR drop (static: average currents; dynamic: each stage at its peak, the others at their average; worst stage)
    and EM (each branch against its average / RMS / peak limit) for VDD and VSS. Currents in A, limits in mA."""
    E = techlib.tech.rules.ELEC
    st_cur = {row["stage"]: row for row in e1["stages"]}
    nfs = {st["stage"]: st["nf"] for st in ch.stages}
    out = {}
    for netname, key in ((ch.vdd, "vdd"), (ch.vss, "vss")):
        if sized == "drawn":
            net, pins, sources = power_net_drawn(ch, netname)
        else:
            net, pins, sources = power_net(ch, netname, **sizes)
        def inject(kind, peak_stage=None):
            d = {}
            for node, (stage, dev, n_f) in sources.items():
                c = st_cur[stage][key]
                k2 = "peak_a" if (kind == "peak" and stage == peak_stage) else ("rms_a" if kind == "rms" else "avg_a")
                d[node] = abs(c[k2]) * n_f / nfs[stage]
            return d
        V, br_avg = solve_drop(net, pins, inject("avg"))
        static = max(V[list(sources)]) if sources else 0.0
        dyn, dyn_stage = 0.0, None
        br_peak_worst = {}
        for s in nfs:
            Vp, brp = solve_drop(net, pins, inject("peak", s))
            m = max(Vp[list(sources)])
            if m > dyn:
                dyn, dyn_stage = m, s
            for a, b, i_, kind in brp:
                br_peak_worst[(a, b)] = max(br_peak_worst.get((a, b), 0.0), abs(i_))
        _, br_rms = solve_drop(net, pins, inject("rms"))
        em = []
        for (a, b, ia, kind), (_, _, ir, _) in zip(br_avg, br_rms):
            ip = br_peak_worst[(a, b)]
            layer, size = kind
            if layer == "stack":
                lim = {k: min(E.via_em_limit(v, size, k, temp_c) for v in ("via1", "via2", "via3")) for k in ("avg", "rms", "peak")}
            elif layer == "stack23":
                lim = {k: min(E.via_em_limit(v, size, k, temp_c) for v in ("via2", "via3")) for k in ("avg", "rms", "peak")}
            elif layer in ("via1", "via2", "via3"):
                lim = {k: E.via_em_limit(layer, size, k, temp_c) for k in ("avg", "rms", "peak")}
            elif layer == "via4":
                lim = {k: E.via_em_limit("via4", size, k, temp_c) for k in ("avg", "rms", "peak")}
            else:
                lim = {k: E.em_limit(layer, size, k, temp_c) for k in ("avg", "rms", "peak")}
            ratio = max(abs(ia) * 1e3 / lim["avg"], abs(ir) * 1e3 / lim["rms"], ip * 1e3 / lim["peak"])
            em.append((ratio, layer, size, abs(ia), abs(ir), ip))
        em.sort(reverse=True)
        worst = em[0] if em else None
        by_layer = {}
        for ratio, layer, size, *_ in em:
            by_layer[layer] = max(by_layer.get(layer, 0.0), ratio)
        out[key] = {"nodes": len(net.ids), "pins": len(pins), "static_mv": round(static * 1e3, 2),
                    "static_pct": round(100 * static / vdd, 3), "dynamic_mv": round(dyn * 1e3, 2),
                    "dynamic_pct": round(100 * dyn / vdd, 3), "dynamic_stage": dyn_stage,
                    "em_worst_ratio": round(worst[0], 2) if worst else None,
                    "em_worst_where": worst[1] if worst else None,
                    "em_worst_by_layer": {k: round(v, 2) for k, v in by_layer.items()},
                    "em_branches_over": sum(1 for e in em if e[0] > 1.0), "branches": len(em)}
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--params", required=True, help="clipgen_export params file of the chain")
    ap.add_argument("--e1", required=True, help="currents_toggle.json from e1_currents.py (stage delays)")
    ap.add_argument("--gatecap", required=True, help="gatecap.json from e3_gatecap.py")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    e1 = json.load(open(a.e1))
    c_in = json.load(open(a.gatecap))["c_in_ff_per_um"]
    ch = build_layout(a.params)
    r_f, rw = driver_resistance(ch.stages, e1, c_in)
    rows = []
    for st in ch.stages:
        k = st["stage"]
        d = e1["stages"][k - 1]["delay_ps"]
        budget = 0.1 * (d["hl"] + d["lh"]) / 2
        res = analyse_signal(ch, k, c_in, r_f[k], budget)
        rows.append(res)
        print(json.dumps(res))
    pw = analyse_power(ch, e1)
    for k, v in pw.items():
        print(k, json.dumps(v))
    json.dump({"r_x_w_ohm_um": rw, "c_in_ff_per_um": c_in, "nets": rows, "power": pw},
              open(os.path.join(a.out, "e3.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
