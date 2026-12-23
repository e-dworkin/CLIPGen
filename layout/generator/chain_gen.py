"""Inverter chain generator (laygo2): stage sizes in, a DRC/LVS-clean layout and netlist out.

Run from the generator folder with the laygo2 environment active:
    python chain_gen.py --wn 400,1600,6400,25600 --wp 600,2400,9600,38400 --cellname tx4
    python chain_gen.py --params params/tx_chain_fp45.json
    python chain_gen.py --wn ... --wp ... --rows 1            # one row
    python chain_gen.py --wn ... --wp ... --max-row-um 20     # shorter rows, so more of them

Writes to --out (default out/<cellname>): <cellname>.gds, .png, .il, _templates.yaml,
.cdl (LVS source netlist, drawn widths), sizes.json (requested and drawn sizes, the
row plan) and verify/verify.json (DRC and LVS through the laygo2_tech_skill verifier layer, with
the machine's verifier config, unless --no-verify).

Layout: sizing.plan_chain() plans the rows; each piece is a cmos template placed by
inv_gen.place_piece(). Layers: metal1 rails and device straps, metal2 bars within a
row, metal3 signals (vertical, with short horizontal jogs), metal4 power straps over
the rails, metal5 vertical power straps tying the rails of each net together.
Metal6 and up are left free.

Signals: in a row, a stage's OUT wire joins the next stage's IN stub with a metal3
jog at the row's gate row. Where a stage is split between rows, its pieces' gate
bars are joined, and their drain bars, by metal3 at the lane edge the rows share;
where a row ends a stage, its drain bar is joined to the next stage's gate bar
the same way. A small router keeps every new metal3 wire the module's M3_SPACE from
other nets and every via2 its VIA2_SPACE from the others (FreePDK45: 70 and 75 nm).

Power (--power-style dense, the default): along every metal1 rail a metal2, metal3 and
metal4 strip joined to it by rows of via1-via3 cuts, and metal5 straps of each net with
via4 arrays where they cross the metal4 strips (route_power_dense). --power-style legacy:
one metal4 strap over every rail and metal5 straps about --power-pitch-um apart per net,
with via stacks down to the rails of their own net (route_power).
"""


import os as _os
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")   # numpy reserves memory per BLAS thread at import, which can fail on many-core machines with strict memory limits
import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

import numpy as np

import laygo2

import techlib
import verifier
from cdl import write_cdl
from clipgen_export import report_fit
from inv_gen import _rect, add_in_stub, export, ladder_via2, load_tech, min_area, place_piece, stub_box, via_enclosure
from sizing import DEFAULT_MAX_ROW_NM, numbers, plan_chain, print_plan, write_sizes

HERE = Path(__file__).resolve().parent
POWER_PITCH = 10000  # legacy power style: spacing between metal5 straps of one net, nm (a design choice, not a rule)
# Dense power style (the default): the densest grid that fits, for low IR drop.
# Its dimensions come from the tech module's via sizes and spacings (FreePDK45 values in brackets):
# power_m4_w() [490] and power_m4_wide() [770] metal4 strips over rails (2 x 2 / 3 x 3 via4), power_m5_w() [770] widest
# metal5 strap, power_row_dy() [70] the two via rows either side of a rail's center.
POWER_DENSE_PITCH = 2000  # metal5 straps of one net, nm (a design choice)
# Signal taps (on by default; --no-signal-taps turns them off): output taps, gate feeds and a metal4 net bus per row.
# bus_widths() [500, 280, 140] metal4 net bus candidates and tap_w() [130] output tap metal3 width also come from the module.
SIGNAL_TAP_MIN_LOAD = 2   # nets whose load has at most this many fingers get no taps (a larger threshold lets a
                          # load's whole current cross the link's single via2, over its EM limit)
TRIES = 60           # wiring options tried per link


def _box(xy):
    (x0, y0), (x1, y1) = np.sort(np.asarray(xy), axis=0)
    return float(x0), float(y0), float(x1), float(y1)


def _gap(a, b):
    """Distance between two boxes (0 if they touch or overlap): edge to edge, or corner to corner."""
    dx = max(b[0] - a[2], a[0] - b[2], 0)
    dy = max(b[1] - a[3], a[1] - b[3], 0)
    return math.hypot(dx, dy) if dx and dy else max(dx, dy)


def _pair_space(layer, a, b):
    """Spacing two shapes a and b nm wide need on layer: the stricter of the two single-width spacings."""
    space = getattr(techlib.tech.rules, f"{layer}_space")
    return max(space(a), space(b))


def _need(what, names, hint):
    """Raise a clear error if the tech module lacks any of names ("rules.X" for a rule, else a module attribute)."""
    t = techlib.tech
    missing = [n for n in names if not (hasattr(t.rules, n[6:]) if n.startswith("rules.") else hasattr(t, n))]
    if missing:
        raise ValueError(f"tech module {t.__name__} has no {', '.join(missing)}, needed for {what}; {hint}")


def check_features(ladders, signal_taps, power_style):
    """Before drawing: everything the chosen features need from the tech module, reported together.
    The generator does not fall back on its own; each missing item names the option that draws without it."""
    t = techlib.tech
    needs = [(ladders, "drain via ladders", ["cmos_ladder_cuts"], "--no-ladders or CHAIN_LADDERS=0"),
             (signal_taps, "signal taps", ["rules.VIA_SPACE", "rules.m3_space"], "--no-signal-taps or CHAIN_SIGNAL_TAPS=0"),
             (power_style == "dense", "the dense power grid", ["rules.VIA_SPACE"],
              "--power-style legacy or CHAIN_POWER_STYLE=legacy")]
    problems = []
    for on, what, names, hint in needs:
        missing = [n for n in names if not (hasattr(t.rules, n[6:]) if n.startswith("rules.") else hasattr(t, n))]
        if on and missing:
            problems.append(f"{what}: needs {', '.join(missing)} (draw without: {hint})")
    if problems:
        raise ValueError(f"tech module {t.__name__} lacks what these features need:\n  " + "\n  ".join(problems))


def _even(v):
    """v rounded up to an even number of grid steps, so half of it stays on the grid."""
    g2 = 2 * techlib.tech.rules.GRID
    return -(-int(math.ceil(v)) // g2) * g2


def _cut(name):
    """Cut size of via `name`, from the module's via_box."""
    b = techlib.tech.via_box(name, 0, 0)
    return b[2] - b[0]


def _via_pitch(name):
    """Centre-to-centre pitch of adjacent cuts of via `name`: cut plus the module's VIA_SPACE."""
    return _cut(name) + techlib.tech.rules.VIA_SPACE[name]


def _array_w(name, n):
    """Metal width that holds n cuts of via `name` side by side, M_EXT past the outer cuts."""
    return n * _cut(name) + (n - 1) * techlib.tech.rules.VIA_SPACE[name] + 2 * techlib.tech.rules.M_EXT


def power_m4_w():
    """Metal4 strip over a rail next to a short row: holds a 2 x 2 via4 array (FreePDK45 490)."""
    return _even(_array_w("via4", 2))


def power_m4_wide():
    """Metal4 strip over a rail where every row it borders is tall enough: holds 3 x 3 via4 (FreePDK45 770)."""
    return _even(_array_w("via4", 3))


def power_m5_w():
    """Widest metal5 strap: as wide as the wide metal4 strip, so 3 x 3 via4 fit where they cross (FreePDK45 770)."""
    return power_m4_wide()


def power_row_dy():
    """The two via rows along a rail sit this far either side of its centre: half the largest via1-via3 pitch, so cuts
    of every one of those layers keep their spacing on the same two lines (FreePDK45 70)."""
    g = techlib.tech.rules.GRID
    return -(-max(_via_pitch(v) for v in ("via1", "via2", "via3")) // (2 * g)) * g


def bus_widths():
    """Metal4 net bus widths to try, widest first (FreePDK45 500, 280, 140): the widest whose wide-metal spacing is
    still the first step of the module's metal4 table, twice the minimum, and the minimum (rules.STRAP_W)."""
    r = techlib.tech.rules
    steps = sorted(r.M4_WIDE)
    w_max = steps[1][0] if len(steps) > 1 else (steps[0][0] if steps else 2 * r.STRAP_W)
    return sorted({w for w in (w_max, 2 * r.STRAP_W, r.STRAP_W) if w <= w_max}, reverse=True)


def tap_w():
    """Output tap metal3 width: the widest (on even grid steps) that keeps its spacing, by the module's metal3
    wide-spacing rule, from a minimum-width gate feed one column (PITCH) away (FreePDK45 130)."""
    r = techlib.tech.rules
    w = r.MW
    while (w + 2 * r.GRID) / 2 + r.MW / 2 + _pair_space("m3", w + 2 * r.GRID, r.MW) <= r.PITCH:
        w += 2 * r.GRID
    return w


def _via4_n(w_a, w_b):
    """Via4 cuts per side of a square array where metal4 w_a and metal5 w_b cross: the most (1 to 3) whose array
    fits the narrower of the two."""
    w = min(w_a, w_b)
    return max([1] + [n for n in (2, 3) if _array_w("via4", n) <= w])


def _cuts_needed(via, *widths):
    """Fewest cuts the module's MULTI_CUT rule ([[wider than, cuts, within], ...]) asks for where a via joins metals
    this wide; 1 without the rule. Cuts at the minimum spacing must count as near each other, or the rule cannot be
    met by the arrays the generator draws."""
    r = techlib.tech.rules
    table = getattr(r, "MULTI_CUT", None)
    if not isinstance(table, (list, tuple)):   # no table: nothing to apply
        return 1
    rows = [(wider, n, within) for wider, n, within in table if max(widths) > wider]
    for wider, n, within in rows:
        if r.VIA_SPACE[via] >= within:
            raise ValueError(f"{via} cuts at the minimum spacing ({r.VIA_SPACE[via]} nm) are not within {within} nm of "
                             f"each other, as the module's multi-cut rule for metal wider than {wider} nm needs")
    return max([1] + [n for _, n, _ in rows])


def _via4_grid(w_m4, w_m5):
    """(cuts along x, cuts along y) of the via4 array where a horizontal metal4 strip w_m4 wide crosses a vertical
    metal5 strap w_m5 wide: the square array _via4_n gives, grown across the metal4 strip (then across the strap)
    until it has the cuts the module's multi-cut rule needs there."""
    nx = ny = _via4_n(w_m4, w_m5)
    need = _cuts_needed("via4", w_m4, w_m5)
    while nx * ny < need:
        if _array_w("via4", ny + 1) <= w_m4:
            ny += 1
        elif _array_w("via4", nx + 1) <= w_m5:
            nx += 1
        else:
            raise ValueError(f"no room for the {need} via4 cuts the module's multi-cut rule needs where a {w_m4} nm "
                             f"metal4 strip crosses a {w_m5} nm metal5 strap")
    return nx, ny


class Wires:
    """Metal3 shapes and via2 cuts with their nets, so new wiring keeps clear of other nets."""

    BIN = 2000   # spatial index cell, nm: free() looks only at shapes in the cells near a candidate

    def __init__(self, dsn):
        self.dsn, self.m3, self.v2, self.count = dsn, [], [], 0
        self._bins = {"metal3": {}, "via2": {}}

    def _cells(self, box, margin=0):
        b = self.BIN
        for i in range(int((box[0] - margin) // b), int((box[2] + margin) // b) + 1):
            for j in range(int((box[1] - margin) // b), int((box[3] + margin) // b) + 1):
                yield i, j

    def _near(self, layer, box, margin):
        """Shapes of layer (box, net) that may lie within margin of box, each once."""
        lst, bins, seen = self.m3 if layer == "metal3" else self.v2, self._bins[layer], set()
        for c in self._cells(box, margin):
            for k in bins.get(c, ()):
                if k not in seen:
                    seen.add(k)
                    yield lst[k]

    def note(self, layer, xy, net):
        layer = "metal3" if layer == "metal3" else "via2"
        lst, box = self.m3 if layer == "metal3" else self.v2, _box(xy)
        lst.append((box, net))
        for c in self._cells(box):
            self._bins[layer].setdefault(c, []).append(len(lst) - 1)

    def draw(self, layer, box, net):
        self.count += 1
        r = _rect(self.dsn, f"W{self.count}", layer, *box)
        if layer in ("metal3", "via2"):
            self.note(layer, r.xy, net)
        return r

    def free(self, m3, vias, net):
        """True if the metal3 boxes and via2 boxes for net keep their spacing to everything already drawn."""
        r = techlib.tech.rules
        for a in m3:
            if any(n != net and _gap(a, b) < r.M3_SPACE for b, n in self._near("metal3", a, r.M3_SPACE)):
                return False
        for a in vias:
            if any(_gap(a, b) < r.VIA2_SPACE and a != b for b, _ in self._near("via2", a, r.VIA2_SPACE)):
                return False
        return True


def _via(x, y, name="via2"):
    """The cut of via `name` centered (as nearly as the grid allows) on (x, y)."""
    return techlib.tech.via_box(name, x, y)


def _segment(p, q, kind_p="via", kind_q="via"):
    """Metal3 from p to q (a vertical or horizontal run). At an end of kind "via" (a via2 there) it runs M_EXT past
    the via's real edge (via_enclosure); at any other end (metal3 already there, or a corner) half a wire width."""
    mw = techlib.tech.rules.MW
    (xa, ya), (xb, yb) = p, q
    along = "y" if xa == xb else "x"
    box = [min(xa, xb) - mw // 2, min(ya, yb) - mw // 2, max(xa, xb) + mw // 2, max(ya, yb) + mw // 2]
    if along == "y":
        box[0], box[2] = xa - mw // 2, xa + mw // 2
    else:
        box[1], box[3] = ya - mw // 2, ya + mw // 2
    for (x, y), kind in ((p, kind_p), (q, kind_q)):
        if kind == "via":
            v = via_enclosure(["via2"], x, y, along)
            box = [min(box[0], v[0]), min(box[1], v[1]), max(box[2], v[2]), max(box[3], v[3])]
    return tuple(box)


def bar_ends(piece, bar):
    """Where metal3 can reach a piece's bar: (x, y, kind), kind "via" (add a via2), "on" (metal3 already there),
    or "stub" (add the piece's IN stub). Gate bar: its inner source/drain columns, or the IN stub's column.
    Drain bars: every column from the first drain to the OUT column, whose metal3 is already there."""
    y, cx = piece["y_bar"][bar], piece["col_x"]
    if bar == "G":
        ends = [(cx[k], y, "via") for k in range(1, piece["nf"])]
        return ends + [(cx[0], y, "on" if piece["in"] is not None else "stub")]
    return [(cx[k], y, "on" if k == piece["out_k"] else "via") for k in range(1, piece["out_k"] + 1)]


def link_options(a, b, hint):
    """Ways to join end lists a and b on metal3: straight where they share a column, else an L.

    Each option is (metal3 boxes, via2 boxes, ends needing a stub). Shortest first, then nearest to hint (an x).
    """
    options = []
    for xa, ya, ka in a:
        for xb, yb, kb in b:
            ea, eb = ("via" if k == "via" else "plain" for k in (ka, kb))
            if xa == xb or ya == yb:
                paths = [[_segment((xa, ya), (xb, yb), ea, eb)]]
            else:
                paths = [[_segment((xa, ya), c, ea, "plain"), _segment(c, (xb, yb), "plain", eb)]
                         for c in ((xa, yb), (xb, ya))]
            for m3 in paths:
                vias, stubs = [], []
                for x, y, k in ((xa, ya, ka), (xb, yb, kb)):
                    if k == "via":
                        vias.append(_via(x, y))
                    elif k == "stub":
                        stubs.append((x, y))
                options.append((abs(xa - xb) + abs(ya - yb), abs((xa + xb) / 2 - hint), m3, vias, stubs))
    options.sort(key=lambda o: (o[0], o[1]))
    return [o[2:] for o in options]


class Chain:
    """Draws one planned chain: pieces, signal wiring, power, pins."""

    def __init__(self, stages, plan, cellname, libname, vdd="VDD", vss="VSS", ladder=False):
        self.stages, self.plan = stages, plan
        self.vdd, self.vss = vdd, vss
        self.templates = load_tech()
        self.lib = laygo2.Library(name=libname)
        self.dsn = laygo2.Design(name=cellname, libname=libname)
        self.lib.append(self.dsn)
        self.wires = Wires(self.dsn)
        self.by_stage = {st["stage"]: st for st in stages}
        self.rows = []   # per row: list of placed pieces (dicts from place_piece plus plan fields)
        self.ladder = ladder   # drain via ladders in every piece

    def net(self, piece, bar):
        st = self.by_stage[piece["stage"]]
        return st["in"] if bar == "G" else st["out"]

    def place(self):
        first = (self.stages[0]["stage"], 0)
        last_piece = {}
        for row in self.plan["rows"]:
            for p in row["pieces"]:
                last_piece[p["stage"]] = max(last_piece.get(p["stage"], 0), p["piece"])
        for row in self.plan["rows"]:
            placed = []
            for i, p in enumerate(row["pieces"]):
                # OUT goes on the side away from the piece's links to other rows: those use the columns at the
                # lane edge. A piece with a successor in its row keeps OUT at its last drain, for the jog.
                last_d = p["nf"] if p["nf"] % 2 else p["nf"] - 1
                start_link = i == 0 and row["row"] > 0
                end_link = i == len(row["pieces"]) - 1 and row["row"] < len(self.plan["rows"]) - 1
                out_k = None
                if end_link and start_link:
                    out_k = min(p["nf"] // 2 | 1, last_d)
                elif end_link and p["piece"] < last_piece[p["stage"]]:
                    out_k = 1   # the stage goes on in the next row: keep the end free for both of its links
                grid, pitch = techlib.tech.rules.GRID, techlib.tech.rules.PITCH
                f = {d: p[d]["w_finger_nm"] * p["nf"] + grid * p[d]["n_wide"] for d in ("nmos", "pmos")}
                name = f"R{row['row']}S{p['stage']}P{p['piece']}"
                pc = place_piece(self.dsn, self.templates, f["nmos"], f["pmos"], p["nf"], h=row["h"], yg=row["yg"],
                                 x0=p["col"] * pitch, y0=row["y0"], flip=row["flip"], mirror=p["mirror"],
                                 bottom_tap=row["bottom_tap"], in_stub=(p["stage"], p["piece"]) == first,
                                 out_k=out_k, name=name, ladder=self.ladder)
                pc.update(stage=p["stage"], piece=p["piece"], name=name, row=row["row"])
                self.wires.note("metal3", pc["out"].xy, self.net(pc, "DN"))
                for bar in ("DN", "DP"):
                    self.wires.note("via2", np.array(_via(pc["col_x"][pc["out_k"]], pc["y_bar"][bar])).reshape(2, 2),
                                    self.net(pc, "DN"))
                for vb in pc.get("out_v2", []):
                    self.wires.note("via2", np.array(vb).reshape(2, 2), self.net(pc, "DN"))
                if pc["in"] is not None:
                    self.wires.note("metal3", pc["in"].xy, self.net(pc, "G"))
                    self.wires.note("via2", np.array(_via(pc["col_x"][0], pc["y_bar"]["G"])).reshape(2, 2),
                                    self.net(pc, "G"))
                placed.append(pc)
            self.rows.append(placed)

    def _fits(self, option, net, others=()):
        m3, vias, stubs = option
        m3_all = list(m3)
        vias_all = list(vias)
        for (x, y) in stubs:
            sm, sv = [stub_box(x, y)], [_via(x, y)]
            m3_all += sm
            vias_all += sv
        if not self.wires.free(m3_all, vias_all, net):
            return False
        for o_m3, o_vias, o_net in others:   # options chosen alongside this one but not drawn yet
            r = techlib.tech.rules
            if o_net != net and any(_gap(a, b) < r.M3_SPACE for a in m3_all for b in o_m3):
                return False
            if any(_gap(a, b) < r.VIA2_SPACE and a != b for a in vias_all for b in o_vias):
                return False
        return m3_all, vias_all

    def _draw(self, option, net, ends):
        m3, vias, stubs = option
        for (x, y) in stubs:
            pc = next(p for p in ends if p["col_x"][0] == x and p["y_bar"]["G"] == y and p["in"] is None)
            add_in_stub(self.dsn, pc, pc["name"])
            self.wires.note("metal3", pc["in"].xy, net)
            self.wires.note("via2", np.array(_via(x, y)).reshape(2, 2), net)
        for box in m3:
            self.wires.draw("metal3", box, net)
        for box in vias:
            self.wires.draw("via2", box, net)

    def join(self, links, hint, what):
        """Draw one or two links together. links: [(ends a, ends b, net, pieces)]. Raises if no options fit."""
        opts = [link_options(a, b, hint)[:TRIES] for a, b, _, _ in links]
        if len(links) == 1:
            for o in opts[0]:
                if self._fits(o, links[0][2]):
                    self._draw(o, links[0][2], links[0][3])
                    return
        else:
            for o1 in opts[0]:
                f1 = self._fits(o1, links[0][2])
                if not f1:
                    continue
                for o2 in opts[1]:
                    if self._fits(o2, links[1][2], others=[(f1[0], f1[1], links[0][2])]):
                        self._draw(o1, links[0][2], links[0][3])
                        self._draw(o2, links[1][2], links[1][3])
                        return
        raise RuntimeError(f"no metal3 route found for {what}")

    def route_signals(self):
        width = self.plan["capacity_cols"] * techlib.tech.rules.PITCH
        for r, placed in enumerate(self.rows):
            # In the row: each stage's OUT wire to the next stage's IN stub, at the gate row.
            for prev, nxt in zip(placed, placed[1:]):
                yg = prev["y_bar"]["G"]
                a = [(prev["col_x"][prev["out_k"]], yg, "on")]
                b = [e for e in bar_ends(nxt, "G") if e[2] in ("on", "stub")]
                self.join([(a, b, self.net(prev, "DN"), [prev, nxt])], a[0][0],
                          f"stage {prev['stage']} to {nxt['stage']} in row {r}")
            if r + 1 == len(self.rows):
                continue
            # Between this row and the next, at the lane edge they share.
            a, b = placed[-1], self.rows[r + 1][0]
            hint = width if r % 2 == 0 else 0
            shared_vdd = not self.plan["rows"][r]["flip"]   # the top rail of an unflipped row is VDD
            dbar = "DP" if shared_vdd else "DN"
            if a["stage"] == b["stage"]:
                self.join([(bar_ends(a, dbar), bar_ends(b, dbar), self.net(a, "DN"), [a, b]),
                           (bar_ends(a, "G"), bar_ends(b, "G"), self.net(a, "G"), [a, b])], hint,
                          f"stage {a['stage']} between rows {r} and {r + 1}")
            else:
                self.join([(bar_ends(a, dbar), bar_ends(b, "G"), self.net(a, "DN"), [a, b])], hint,
                          f"stage {a['stage']} to {b['stage']} between rows {r} and {r + 1}")

    def rails(self):
        """Every rail: (y, net, x0, x1). Rail k is the bottom of row k; the last is the top of the last row."""
        rows, out = self.plan["rows"], []
        pitch = techlib.tech.rules.PITCH
        extent = [(min(p["col"] for p in r["pieces"]) * pitch, max(p["col"] + p["nf"] + 1 for p in r["pieces"]) * pitch)
                  for r in rows]
        for k in range(len(rows) + 1):
            touching = [extent[i] for i in (k - 1, k) if 0 <= i < len(rows)]
            if k < len(rows):
                y, net = rows[k]["y0"], self.vdd if rows[k]["flip"] else self.vss
            else:
                y, net = rows[-1]["y0"] + rows[-1]["h"], self.vss if rows[-1]["flip"] else self.vdd
            out.append((y, net, min(e[0] for e in touching), max(e[1] for e in touching)))
        return out

    def _stack(self, x, y):
        """Metal3 and via2 boxes of a via stack from a rail at (x, y) up to metal4 (metal3 pad grown to the minimum
        metal3 area)."""
        return [min_area("metal3", via_enclosure(["via2", "via3"], x, y, "y"), "y")], [_via(x, y)]

    def route_power(self, strap_w=None, pitch=POWER_PITCH):
        """Metal4 over every rail; metal5 straps with via stacks to the rails of their net. Returns (pins, straps).

        A strap stacks on every rail of its net where the stack fits (the rail runs under it and the metal3 and
        via2 of the stack keep clear of signal wiring). Straps go first at the pitch, alternating nets, then
        wherever they join rails of one net that are not yet connected, until each net's rails are one group.
        strap_w defaults to the module's rules.STRAP_W.
        """
        t = techlib.tech
        r = t.rules
        strap_w = strap_w or r.STRAP_W
        if _cuts_needed("via4", strap_w) > 1:
            raise ValueError(f"the legacy power grid draws one via4 per stack, but the module's multi-cut rule needs "
                             f"more in {strap_w} nm straps: use a narrower --strap-width or the dense grid")
        space = r.m5_space(strap_w)   # metal5 spacing for straps this wide (wide-metal table)
        PITCH = r.PITCH
        rails = self.rails()
        width = self.plan["capacity_cols"] * PITCH if self.plan["n_rows"] > 1 else self.plan["width_nm"]
        cols = [PITCH // 2 + PITCH * m for m in range(width // PITCH)]
        straps = []   # (x, net, indices of the rails it stacks on)
        half = strap_w // 2

        def stacks_at(x, net):
            out = []
            for i, (y, n, x0, x1) in enumerate(rails):
                if n == net and x0 + PITCH // 2 <= x <= x1 - PITCH // 2 and self.wires.free(*self._stack(x, y), net):
                    out.append(i)
            return out

        def strap_box(x, idx):
            """The metal5 strap at x over rails idx: M_EXT past the outer edges of its end via4 cuts (via_box), grown
            to the minimum metal5 area."""
            ys = [rails[i][0] for i in idx]
            lo, hi = t.via_box("via4", x, min(ys))[1] - r.M_EXT, t.via_box("via4", x, max(ys))[3] + r.M_EXT
            return min_area("metal5", (x - half, lo, x + half, hi), "y")

        def spaced(x, idx):
            """A strap at x over rails idx keeps the metal5 spacing from every other strap."""
            return all(_gap(strap_box(x, idx), strap_box(sx, sidx)) >= space for sx, _, sidx in straps)

        def groups(net):
            """Rails of net joined by its straps, as sets; a rail with no strap is a group of its own."""
            parent = {i: i for i, r in enumerate(rails) if r[1] == net}

            def find(i):
                while parent[i] != i:
                    i = parent[i]
                return i
            for _, n, idx in straps:
                if n == net:
                    for i in idx[1:]:
                        parent[find(i)] = find(idx[0])
            out = {}
            for i in parent:
                out.setdefault(find(i), set()).add(i)
            return list(out.values())

        for k, target in enumerate(range(pitch // 4, max(width, pitch // 4 + 1), pitch // 2)):
            net = self.vdd if k % 2 == 0 else self.vss
            for x in sorted(cols, key=lambda c: abs(c - target)):
                idx = stacks_at(x, net)
                if idx and spaced(x, idx):
                    straps.append((x, net, idx))
                    break
        for net in (self.vdd, self.vss):
            while len(groups(net)) > 1:
                gs = groups(net)
                best = None
                for x in cols:
                    idx = stacks_at(x, net)
                    if not idx or not spaced(x, idx):
                        continue
                    joined = sum(1 for g in gs if g & set(idx))
                    if joined > 1 and (best is None or joined > best[0]):
                        best = (joined, x, idx)
                if best is None:
                    loose = [rails[i][0] for g in gs[1:] for i in g]
                    raise RuntimeError(f"no free power column joins the {net} rails at y = {loose} to the others")
                straps.append((best[1], net, best[2]))
            if not any(n == net for _, n, _ in straps):   # a single rail: one strap on it
                x = next((x for x in cols if stacks_at(x, net) and spaced(x, stacks_at(x, net))), None)
                if x is None:
                    raise RuntimeError(f"no free power column on the {net} rail")
                straps.append((x, net, stacks_at(x, net)))

        # Metal4 over each rail: at least M_EXT past the outer edges of the via3/via4 cuts on it (a stack at the
        # rail's first or last column may reach past the rail when the vias are wide), grown to the minimum area.
        for i, (y, net, x0, x1) in enumerate(rails):
            xs = [x for x, _, idx in straps if i in idx]
            cuts = [t.via_box(v, x, y) for x in xs for v in ("via3", "via4")]
            lo = min([x0] + [c[0] - r.M_EXT for c in cuts])
            hi = max([x1] + [c[2] + r.M_EXT for c in cuts])
            self.wires.draw("metal4", min_area("metal4", (lo, y - half, hi, y + half), "x"), net)
        pins = {}
        for x, net, idx in straps:
            ys = [rails[i][0] for i in idx]
            for y in ys:
                self.wires.draw("via1", _via(x, y, "via1"), net)
                self.wires.draw("metal2", min_area("metal2", via_enclosure(["via1", "via2"], x, y, "x"), "x"), net)
                for box in self._stack(x, y)[0]:
                    self.wires.draw("metal3", box, net)
                self.wires.draw("via2", _via(x, y), net)
                self.wires.draw("via3", _via(x, y, "via3"), net)
                self.wires.draw("via4", _via(x, y, "via4"), net)
            strap = self.wires.draw("metal5", strap_box(x, idx), net)
            pins.setdefault(net, []).append(strap)
        return pins, [(x, net) for x, net, _ in straps]

    def rail_m4_widths(self, m4_w=None, m4_wide=None):
        """Metal4 strip width over each rail (index as rails()): m4_wide where every row the rail borders is tall enough
        for two such strips facing each other (m4_wide + their pair spacing), m4_w otherwise. Signal buses and the power
        grid both use it, so they agree. Defaults: power_m4_w() and power_m4_wide()."""
        m4_w, m4_wide = m4_w or power_m4_w(), m4_wide or power_m4_wide()
        rows = self.plan["rows"]
        tall = m4_wide + _pair_space("m4", m4_wide, m4_wide)
        out = []
        for k in range(len(rows) + 1):
            border = [rows[i]["h"] for i in (k - 1, k) if 0 <= i < len(rows)]
            out.append(m4_wide if m4_wide > m4_w and all(h >= tall for h in border) else m4_w)
        return out

    def route_power_dense(self, m4_w=None, m5_w=None, pitch=POWER_DENSE_PITCH, m4_wide=None):
        """The dense power grid (the default power style). Returns (pins, straps) like route_power.

        Over every metal1 rail: a metal2 strip and a metal4 strip (m4_w wide) along the whole rail, and a metal3 strip
        wherever no signal metal3 crosses the rail; via1, via2 and via3 cuts in rows along them (one pitch for all three,
        so they stack). Metal5 straps m5_w wide every `pitch` per net (the nets offset by half a pitch) over every rail
        of their net, with 2 x 2 via4 cuts where metal4 and metal5 are both wide enough, 1 otherwise (more where the
        module's multi-cut rule asks: _via4_grid); at least one strap
        on every rail. Power metal sits over the rails and above the devices, so the densest grid costs no area.
        self.power_info records what was drawn, for the electrical check.
        """
        _need("the dense power grid", ["rules.VIA_SPACE"], "draw with --power-style legacy")
        t = techlib.tech
        r = t.rules
        m4_w, m5_w, m4_wide = m4_w or power_m4_w(), m5_w or power_m5_w(), m4_wide or power_m4_wide()
        PITCH = r.PITCH
        rails = self.rails()
        width = self.plan["capacity_cols"] * PITCH if self.plan["n_rows"] > 1 else self.plan["width_nm"]
        cols = [PITCH // 2 + PITCH * m for m in range(width // PITCH)]
        cp = max(t.via_box(v, 0, 0)[2] - t.via_box(v, 0, 0)[0] + sp
                 for v, sp in (("via1", r.VIA_SPACE["via1"]), ("via2", r.VIA_SPACE["via2"]), ("via3", r.VIA_SPACE["via3"])))
        cp = -(-cp // r.GRID) * r.GRID
        rail_w = self.rail_m4_widths(m4_w, m4_wide)
        info = {"m4_w": max(rail_w), "m5_w": None, "rails": [], "straps": []}
        # Via rows along each rail: two, POWER_ROW_DY either side of its center, where every via1 cut keeps M_EXT of
        # metal1 inside the rail (the tech module's rails are sized for that); one, on the center line, otherwise.
        def fits_rail(dy):
            return all(t.via_box("via1", 0, d)[1] - r.M_EXT >= -r.RAIL_HW and t.via_box("via1", 0, d)[3] + r.M_EXT <= r.RAIL_HW
                       for d in (-dy, dy))
        dy = power_row_dy()
        row_dy = [-dy, dy] if fits_rail(dy) else [0]

        def union(boxes):
            return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
        for i, (y, net, x0, x1) in enumerate(rails):
            # (the metal4 strip over the rail is drawn after the straps: it must also enclose their via4 cuts)
            # metal2 strip and via1 rows along the whole rail
            e12 = union([via_enclosure(["via1", "via2"], x0, y + dy, "x") for dy in row_dy])
            self.wires.draw("metal2", (x0, e12[1], x1, e12[3]), net)
            g = r.GRID
            snap = lambda v: -(-v // g) * g      # noqa: E731 - the first cut's center, on the grid
            v1 = list(range(snap(x0 + r.M_EXT + cp // 2), x1 - r.M_EXT - cp // 2 + 1, cp))
            for x in v1:
                for dy in row_dy:
                    self.wires.draw("via1", _via(x, y + dy, "via1"), net)
            # metal3 strip where free of other nets' metal3 (and via2), with via2 + via3 rows
            e23 = union([via_enclosure(["via2", "via3"], x0, y + dy, "x") for dy in row_dy])
            band = (e23[1] - r.M3_SPACE, e23[3] + r.M3_SPACE)
            blocked = sorted((int(math.floor(b[0])) - r.M3_SPACE, int(math.ceil(b[2])) + r.M3_SPACE) for b, n in self.wires.m3
                             if n != net and b[1] < band[1] and b[3] > band[0])
            free, cur = [], x0
            for a, b in blocked:
                if a > cur:
                    free.append((cur, min(a, x1)))
                cur = max(cur, b)
            if cur < x1:
                free.append((cur, x1))
            v23 = []
            for a, b in free:
                a, b = -(-a // r.GRID) * r.GRID, b // r.GRID * r.GRID
                xs = list(range(snap(a + r.M_EXT + cp // 2), b - r.M_EXT - cp // 2 + 1, cp))
                if not xs:
                    continue
                # ends M_EXT past the outer via2 AND via3 cuts (they may differ in size)
                lo = min(t.via_box(v, xs[0], y)[0] for v in ("via2", "via3")) - r.M_EXT
                hi = max(t.via_box(v, xs[-1], y)[2] for v in ("via2", "via3")) + r.M_EXT
                self.wires.draw("metal3", min_area("metal3", (lo, e23[1], hi, e23[3]), "x"), net)
                for x in xs:
                    for dy in row_dy:
                        self.wires.draw("via2", _via(x, y + dy), net)
                        self.wires.draw("via3", _via(x, y + dy, "via3"), net)
                v23 += xs
            info["rails"].append({"i": i, "y": y, "net": net, "x0": x0, "x1": x1, "via1": len(v1), "v1_x": v1, "via23": v23,
                                  "rows": len(row_dy), "m2_h": e12[3] - e12[1], "m4_w": rail_w[i]})
        # metal5 straps: at the pitch, as wide as fits (down to the minimum); then every rail of a net gets one and
        # every net's rails are joined into one group (a short row's rail may not reach the pitch positions)
        widths = sorted({w for w in range(r.STRAP_W, m5_w + 1, 2 * r.GRID)}, reverse=True)
        straps = []   # (x, net, rail indices, width)

        c4, p4 = _cut("via4"), _via_pitch("via4")

        def n_v4(i, w):   # via4 cuts (along x, along y) where the strap (w wide) crosses rail i
            return _via4_grid(rail_w[i], w)

        def rails_at(x, net):
            return [i for i, (y, n, x0, x1) in enumerate(rails)
                    if n == net and x0 + PITCH // 2 <= x <= x1 - PITCH // 2]

        def box(x, idx, w):
            ys = [rails[i][0] for i in idx]
            half_v = max((n_v4(i, w)[1] - 1) * p4 // 2 + c4 // 2 for i in idx)
            return min_area("metal5", (x - w // 2, min(ys) - half_v - r.M_EXT, x + w // 2, max(ys) + half_v + r.M_EXT), "y")

        def spaced(x, idx, w):
            b0 = box(x, idx, w)
            return all(_gap(b0, box(sx, sidx, sw)) >= _pair_space("m5", w, sw) for sx, _, sidx, sw in straps)

        def place(net, xs, need=None, ws=None):
            """The widest strap (of ws, default all widths) at the first column of xs (in order) that fits; need(idx)
            filters the rails it covers."""
            for w in (ws or widths):
                for x in xs:
                    idx = rails_at(x, net)
                    if idx and (need is None or need(idx)) and spaced(x, idx, w):
                        straps.append((x, net, idx, w))
                        return True
            return False

        def groups(net):
            parent = {i: i for i, q in enumerate(rails) if q[1] == net}

            def find(i):
                while parent[i] != i:
                    i = parent[i]
                return i
            for _, n, idx, _ in straps:
                if n == net:
                    for i in idx[1:]:
                        parent[find(i)] = find(idx[0])
            out = {}
            for i in parent:
                out.setdefault(find(i), set()).add(i)
            return list(out.values())

        # 1. required, at the minimum width so narrow lanes keep room for both nets: a strap on every rail, and
        #    joining straps until each net's rails are one group
        for net in (self.vdd, self.vss):
            for i, (y, n, x0, x1) in enumerate(rails):
                if n == net and not any(i in idx for _, nn, idx, _ in straps if nn == net):
                    if not place(net, sorted(cols, key=lambda c: abs(c - (x0 + x1) / 2)), need=lambda idx: i in idx,
                                 ws=widths[-1:]):
                        raise RuntimeError(f"no room for a metal5 strap on the {net} rail at y = {y}")
            while len(groups(net)) > 1:
                gs = groups(net)
                joins = lambda idx: sum(1 for g in gs if g & set(idx)) > 1  # noqa: E731
                order = sorted(cols, key=lambda c: -sum(1 for g in gs if g & set(rails_at(c, net))))
                if not place(net, order, need=joins, ws=widths[-1:]):
                    loose = [rails[i][0] for g in gs[1:] for i in g]
                    raise RuntimeError(f"no free power column joins the {net} rails at y = {loose} to the others")
        # 2. the regular straps at the pitch, as wide as the room left allows
        for net, off in ((self.vdd, pitch // 4), (self.vss, 3 * pitch // 4)):
            for target in range(off, max(width, off + 1), pitch):
                place(net, sorted(cols, key=lambda c: abs(c - target))[:8])
        info["m5_w"] = max((w for *_, w in straps), default=None)
        # metal4 strip over every rail: the whole rail, extended where needed to enclose its via4 cuts (M_EXT past
        # them), as the legacy grid does at a narrow chain's ends
        for i, (y, net, x0, x1) in enumerate(rails):
            lo, hi = x0, x1
            for x, n, idx, w in straps:
                if i in idx:
                    reach = (n_v4(i, w)[0] - 1) * p4 // 2 + c4 // 2 + r.M_EXT
                    lo, hi = min(lo, x - reach), max(hi, x + reach)
            self.wires.draw("metal4", (lo, y - rail_w[i] // 2, hi, y + rail_w[i] // 2), net)
        pins = {}
        for x, net, idx, w in straps:
            by_rail = {}
            for i in idx:
                y, (nx, ny) = rails[i][0], n_v4(i, w)
                for dx in [(j - (nx - 1) / 2) * p4 for j in range(nx)]:
                    for dy in [(j - (ny - 1) / 2) * p4 for j in range(ny)]:
                        self.wires.draw("via4", _via(int(x + dx), int(y + dy), "via4"), net)
                by_rail[i] = nx * ny
            strap = self.wires.draw("metal5", box(x, idx, w), net)
            pins.setdefault(net, []).append(strap)
            info["straps"].append({"x": x, "net": net, "rails": idx, "via4": max(by_rail.values()), "via4_by_rail": by_rail,
                                   "w": w})
        self.power_info = info
        return pins, [(x, net) for x, net, _, _ in straps]

    def route_signal_taps(self, m4_rail_w=None, bus_max_w=None, min_load=SIGNAL_TAP_MIN_LOAD):
        """Signal taps: for each stage output net whose load has more than min_load fingers
        (the last stage: by its own size), in every row that holds its driver or load pieces, a metal4 bus joining
        output taps at the driver's drain columns (metal3 from the NMOS to the PMOS drain bar, one via2 on each) and gate
        feeds at the load's source columns (metal3 from the gate bar to the bus). Odd stages' outputs run over the NMOS
        side of the row, even stages' over the PMOS side, so a piece's input and output buses never share a track. The
        bus is the widest of 500/280/140 nm that fits its band (clear of the rails' metal4 with wide-metal spacing), with
        as many via3 cuts (up to 3, stacked across the bus) as fit at each tap and feed. Taps and feeds that would come
        too close to other nets' metal3 (row-to-row links, jogs, the IN stub) are left out. via2 stays one cut: the
        minimum-width bars leave no room for a second. self.signal_buses records what was drawn."""
        t = techlib.tech
        r = t.rules
        n_st = len(self.stages)
        self.signal_buses = []
        buses_m4 = []      # (box, net) of buses drawn so far, for metal4 spacing between nets on one track
        _need("signal taps", ["rules.VIA_SPACE", "rules.m3_space"], "draw with --no-signal-taps")
        # via3 cut, and the pitch of cuts stacked across the bus on even grid steps so they centre on the grid (FreePDK45 65, 140)
        cut, cp = _cut("via3"), _even(_via_pitch("via3"))
        widths = [w for w in bus_widths() if w <= (bus_max_w or float("inf"))]
        tap = tap_w()
        # the power grid's metal4 strip width over each rail (by y), unless one width is given for all
        strip_w = {y: (m4_rail_w or w_) for (y, *_), w_ in zip(self.rails(), self.rail_m4_widths())}

        def band(pc, k, w):
            """(lo, hi) of the bus centre range for net of stage k, width w, in piece pc's row (design coordinates)."""
            yg, ydn, ydp = pc["y_bar"]["G"], pc["y_bar"]["DN"], pc["y_bar"]["DP"]
            up = ydn < ydp                                  # NMOS below the gate row in this row
            yvss = ydn - r.T_D if up else ydn + r.T_D
            yvdd = ydp + r.T_D if up else ydp - r.T_D
            rail = yvss if k % 2 else yvdd
            sgn = 1 if yg > rail else -1                    # from the rail toward the gate row
            rw = strip_w[min(strip_w, key=lambda y_: abs(y_ - rail))]
            s_rail = _pair_space("m4", w, rw)
            s_mid = r.m4_space(w)
            a = rail + sgn * (rw / 2 + s_rail + w / 2)
            b = yg - sgn * (s_mid / 2 + w / 2)
            return (a, b) if sgn > 0 else (b, a)

        for st in self.stages:
            k, net = st["stage"], st["out"]
            size = st["nf"] if k == n_st else self.by_stage[k + 1]["nf"]
            if size <= min_load:
                continue
            for row in self.rows:
                drv = [pc for pc in row if pc["stage"] == k]
                lod = [pc for pc in row if pc["stage"] == k + 1]
                if not drv and not lod:
                    continue
                pc0 = (drv + lod)[0]
                w = None
                for cand in widths:
                    lo, hi = band(pc0, k, cand)
                    if hi - lo >= 0:
                        w = cand
                        break
                if w is None:
                    continue
                lo, hi = band(pc0, k, w)
                yb = (lo + hi) / 2 // r.GRID * r.GRID
                n3 = max(1, min(3, int((w - 2 * r.M_EXT - cut) // cp) + 1))
                if n3 < _cuts_needed("via3", w):   # the module's multi-cut rule: this bus cannot hold enough via3
                    continue
                ys3 = [yb + (i - (n3 - 1) / 2) * cp for i in range(n3)]
                ys3 = [int(round(v / r.GRID)) * r.GRID for v in ys3]
                points = []     # (x, kind, pc)
                for pc in drv:
                    last_d = pc["nf"] if pc["nf"] % 2 else pc["nf"] - 1
                    points += [(pc["col_x"][j], "tap" if j != pc["out_k"] else "out", pc) for j in range(1, last_d + 1, 2)]
                for pc in lod:
                    points += [(pc["col_x"][j], "feed", pc) for j in range(2, pc["nf"], 2)]
                drawn = []
                for x, kind, pc in sorted(points, key=lambda p: p[0]):
                    v3 = [t.via_box("via3", x, y3) for y3 in ys3]
                    if kind == "out":
                        drawn.append((x, v3))        # the OUT wire is already there: only via3 to the bus
                        continue
                    if kind == "tap":   # tap_w(): the widest that keeps its spacing from a feed one column away
                        ya, yz = sorted((pc["y_bar"]["DN"], pc["y_bar"]["DP"]))
                        e0, e1 = via_enclosure(["via2"], x, ya, "y"), via_enclosure(["via2"], x, yz, "y")
                        m3 = (x - tap // 2, e0[1], x + tap // 2, e1[3])
                        v2 = [_via(x, ya), _via(x, yz)] + ([_via(x, yl) for yl, _ in ladder_via2(pc)] if pc["ladder"] else [])
                    else:
                        yg = pc["y_bar"]["G"]
                        ends = [via_enclosure(["via2"], x, yg, "y")] + [via_enclosure(["via3"], x, y3, "y") for y3 in ys3]
                        m3 = min_area("metal3", (min(e[0] for e in ends), min(e[1] for e in ends),
                                                 max(e[2] for e in ends), max(e[3] for e in ends)), "y")
                        v2 = [_via(x, yg)]
                    if not self.wires.free([m3], v2, net):
                        continue
                    self.wires.draw("metal3", m3, net)
                    for v in v2:
                        self.wires.draw("via2", v, net)
                    drawn.append((x, v3))
                if len(drawn) < 2:
                    continue
                # ends M_EXT past the outer via3 cuts' real edges (a cut size that is an odd number of grid steps sits
                # half a step off its centre, so `cut // 2` would go off the grid and short of M_EXT)
                x0 = min(v[0] for _, v3 in drawn for v in v3) - r.M_EXT
                x1 = max(v[2] for _, v3 in drawn for v in v3) + r.M_EXT
                box = (x0, yb - w // 2, x1, yb + w // 2)
                # keep metal4 spacing from other nets' buses on this track: trim this bus's ends if needed
                for ob, on in buses_m4:
                    if on == net or ob[1] >= box[3] or ob[3] <= box[1]:
                        continue
                    sp = max(r.m4_space(w), r.m4_space(ob[3] - ob[1]))
                    if ob[0] >= box[0] and box[2] > ob[0] - sp:
                        box = (box[0], box[1], ob[0] - sp, box[3])
                    if ob[2] <= box[2] and box[0] < ob[2] + sp:
                        box = (ob[2] + sp, box[1], box[2], box[3])
                kept = [(x, v3) for x, v3 in drawn
                        if box[0] + r.M_EXT <= min(v[0] for v in v3) and max(v[2] for v in v3) + r.M_EXT <= box[2]]
                if len(kept) < 2:
                    continue
                self.wires.draw("metal4", box, net)
                buses_m4.append((box, net))
                for x, v3 in kept:
                    for v in v3:
                        self.wires.draw("via3", v, net)
                self.signal_buses.append({"net": net, "stage": k, "row": pc0["row"], "y": yb, "w": w, "x0": box[0],
                                          "x1": box[2], "via3": [(x, len(v3)) for x, v3 in kept]})

    def add_pins(self, power_pins, in_name, out_name):
        """IN/OUT: one metal3 pin each. VDD/VSS: a metal5 pin at both ends of EVERY strap, so the
        supply lands on each strap's two ends, as from a chip power grid, in extraction and
        placement alike. Pin names are unique (VDD, VDD_1, ...); every label carries the net name."""
        first, last = self.rows[0][0], max((p for r in self.rows for p in r),
                                           key=lambda p: (p["stage"], p["piece"]))
        out_bus = next((b for b in getattr(self, "signal_buses", []) if b["net"] == out_name and b["row"] == last["row"]),
                       None)
        for name, rect in ((in_name, first["in"]), (out_name, last["out"])):
            if name == out_name and out_bus:   # signal taps: OUT on the last stage's metal4 bus (low resistance to every tap)
                b = out_bus
                self.dsn.append(laygo2.object.physical.Pin(xy=[[b["x0"], b["y"] - b["w"] // 2], [b["x1"], b["y"] + b["w"] // 2]],
                                                           layer=["metal4", "pin"], name=name, netname=name))
                continue
            self.dsn.append(laygo2.object.physical.Pin(xy=rect.xy, layer=["metal3", "pin"], name=name, netname=name))
        for net, straps in power_pins.items():
            k = 0
            for strap in straps:
                (x0, y0), (x1, y1) = strap.xy
                w = x1 - x0
                # a square at each end, clipped to the strap: a strap over one rail can be shorter than it is wide, and
                # a pin past its end would be metal5 the router never spaced (a metal5 spacing error next to wide straps)
                for end in ((x0, y0, x1, min(y1, y0 + w)), (x0, max(y0, y1 - w), x1, y1)):
                    name = net if k == 0 else f"{net}_{k}"
                    self.dsn.append(laygo2.object.physical.Pin(xy=[[end[0], end[1]], [end[2], end[3]]],
                                                               layer=["metal5", "pin"], name=name, netname=net))
                    k += 1


def cdl_devices(stages, vdd="VDD", vss="VSS"):
    """One NMOS and one PMOS per stage at its drawn total width, whatever its fingers and pieces.

    Model names and L come from the tech module's devices."""
    dev = techlib.tech.devices
    out = []
    for st in stages:
        i = st["stage"]
        out.append(dict(name=f"mn{i}", d=st["out"], g=st["in"], s=vss, b=vss, model=dev["nmos"]["model"],
                        w_nm=st["nmos"]["w_nm"], l_nm=dev["nmos"]["l_nm"]))
        out.append(dict(name=f"mp{i}", d=st["out"], g=st["in"], s=vdd, b=vdd, model=dev["pmos"]["model"],
                        w_nm=st["pmos"]["w_nm"], l_nm=dev["pmos"]["l_nm"]))
    return out


def generate(wn, wp, cellname, out, nf=None, nets=None, ports=None, libname="clipgen_layout", max_row_nm=DEFAULT_MAX_ROW_NM,
             max_row_h=None, rows=None, strap_w=None, power_pitch=POWER_PITCH, run_verify=True, verifier_config=None,
             quiet=False, lane_height=None, power_style=None, params=None, electrical=True, signal_taps=None,
             ladders=None):
    """Plan, draw, export and (unless run_verify is False) verify one chain. Returns a summary dict.

    ports: {"in", "out", "vdd", "vss"} net names (default IN, OUT, VDD, VSS); nets: n + 1 signal net names.
    lane_height: the lane's height budget, um ({"pad_band", "pitch"}, from clipgen_export). A chain taller than it is
    reported (summary["lane_fit"] "pitch" or "NO"), never refused.
    """
    t0 = time.time()
    ports = ports or {"in": "IN", "out": "OUT", "vdd": "VDD", "vss": "VSS"}
    nets = nets or None
    if nets is None and (ports["in"], ports["out"]) != ("IN", "OUT"):
        nets = [ports["in"]] + [f"out{i}" for i in range(1, len(wn))] + [ports["out"]]
    stages, plan = plan_chain(wn, wp, nf=nf, nets=nets, max_row_nm=max_row_nm, max_row_h=max_row_h, rows=rows)
    if not quiet:
        print_plan(stages, plan)
    if ladders is None:      # drain via ladders: on by default; CHAIN_LADDERS=0 turns them off
        ladders = os.environ.get("CHAIN_LADDERS", "1") != "0"
    if power_style is None:   # dense by default; CHAIN_POWER_STYLE=legacy for modules without its rules
        power_style = os.environ.get("CHAIN_POWER_STYLE", "dense")
    if signal_taps is None:   # on by default; CHAIN_SIGNAL_TAPS=0 turns the signal taps off
        signal_taps = os.environ.get("CHAIN_SIGNAL_TAPS", "1") != "0"
    check_features(ladders, signal_taps, power_style)
    chain = Chain(stages, plan, cellname, libname, vdd=ports["vdd"], vss=ports["vss"], ladder=ladders)
    chain.place()
    chain.route_signals()
    if signal_taps:
        chain.route_signal_taps()
    if power_style == "dense":
        power_pins, straps = chain.route_power_dense()
    else:
        power_pins, straps = chain.route_power(strap_w, power_pitch)
    chain.add_pins(power_pins, stages[0]["in"], stages[-1]["out"])
    os.makedirs(out, exist_ok=True)
    files = export(chain.lib, chain.dsn, out)
    cdl = write_cdl(os.path.join(out, cellname + ".cdl"), cellname,
                    [stages[0]["in"], stages[-1]["out"], ports["vdd"], ports["vss"]],
                    cdl_devices(stages, ports["vdd"], ports["vss"]),
                    header=[f"Generated by chain_gen.py: {len(stages)} stages",
                            "As-drawn devices (total W, the sum over the fingers) for an LVS source netlist."])
    sizes = write_sizes(os.path.join(out, "sizes.json"), stages, plan, cellname)
    summary = {"cellname": cellname, "stages": len(stages), "rows": plan["n_rows"], "width_nm": plan["width_nm"],
               "height_nm": plan["height_nm"], "area_um2": plan["area_um2"], "power_straps": len(straps),
               "files": files + [cdl, sizes], "seconds_to_draw": round(time.time() - t0, 1),
               "lane_height_um": lane_height,
               "lane_fit": report_fit(plan["height_nm"] / 1000, lane_height, out=(lambda m: None) if quiet else print)}
    if run_verify:
        res = verifier.verify(os.path.join(out, cellname + ".gds"), cdl, top=cellname, subckt=cellname,
                              out=os.path.join(out, "verify"), config=verifier_config)
        summary["verify"] = res
        missing = {"status": "error", "errors": res.get("errors", ["not run"])}
        summary["drc"], summary["lvs"] = res.get("drc", missing), res.get("lvs", missing)
        summary["status"] = res["status"]
    if electrical:   # electrical check (skipped without an operating point); never refuses a design
        sys.path.insert(0, str(HERE / "electrical"))
        import quality
        el = quality.check(chain, params, out, quiet=quiet)
        summary["electrical"] = {k: el.get(k) for k in ("status", "reason", "caveats")}
        vj = os.path.join(out, "verify", "verify.json")
        if os.path.exists(vj):
            v = json.load(open(vj))
            v["electrical"] = summary["electrical"]
            json.dump(v, open(vj, "w"), indent=1)
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wn", type=numbers, default=None, help="total NMOS width per stage, nm, comma-separated")
    ap.add_argument("--wp", type=numbers, default=None, help="total PMOS width per stage, nm, comma-separated")
    ap.add_argument("--params", default=None, help="chain parameters from clipgen_export.py (instead of --wn/--wp)")
    ap.add_argument("--stages", type=int, default=None, help="optional check on the number of stages")
    ap.add_argument("--nf", type=lambda s: numbers(s, int), default=None, help="fingers per stage (default: planned)")
    ap.add_argument("--rows", type=int, default=None, help="at most this many rows; 1 draws one row")
    ap.add_argument("--max-row-um", type=float, default=None,
                    help=f"row length limit, um (default: the params file's, else {DEFAULT_MAX_ROW_NM / 1000:g})")
    ap.add_argument("--max-row-height", type=int, default=None, help="tallest row, nm (default: the module's H_MAX)")
    ap.add_argument("--strap-width", type=int, default=None,
                    help="metal4/metal5 power strap width, nm (default: the tech module's STRAP_W; FreePDK45 140)")
    ap.add_argument("--power-pitch-um", type=float, default=POWER_PITCH / 1000,
                    help="metal5 strap spacing per net, um (default %(default)g)")
    ap.add_argument("--power-style", choices=("dense", "legacy"), default=None,
                    help="dense (default, or CHAIN_POWER_STYLE): metal2/3/4 strips and two via rows along every rail, metal5 "
                         "straps every 2 um per net as wide as 3 x 3 via4 allow; legacy: one metal4 strap per rail and "
                         "minimum-width metal5 straps at --power-pitch-um with single-cut stacks")
    ap.add_argument("--no-signal-taps", action="store_true",
                    help="leave out the signal taps (output taps, gate feeds and the metal4 net bus, drawn by default for "
                         f"nets whose load has more than {SIGNAL_TAP_MIN_LOAD} fingers)")
    ap.add_argument("--no-ladders", action="store_true",
                    help="leave out the drain via ladders in the cmos template (drawn by default: a "
                         "via1 column per drain column and matching via2 cuts on the output taps)")
    ap.add_argument("--no-electrical", action="store_true",
                    help="skip the electrical check (it runs only with --params from a CLIPGen TX netlist)")
    ap.add_argument("--cellname", default=None)
    ap.add_argument("--libname", default="clipgen_layout")
    ap.add_argument("--out", default=None, help="output folder (default out/<cellname>)")
    ap.add_argument("--no-verify", action="store_true", help="skip DRC and LVS")
    ap.add_argument("--tech", default=None, help="tech module laygo2_tech_<pdk> (default: LAYGO2_TECH)")
    ap.add_argument("--verifier-config", default=None,
                    help="verifier config written by the laygo2_tech_skill setup (default: LAYGO2_VERIFIER_CONFIG)")
    a = ap.parse_args()
    try:
        techlib.use(a.tech)
    except ModuleNotFoundError as e:
        raise SystemExit(f"error: {e}")
    if not a.no_verify:   # before drawing, so a missing config does not cost a long draw
        try:
            cfg = verifier.config_path(a.verifier_config)
        except verifier.NoConfigError as e:
            raise SystemExit(f"error: {e}")
        if not cfg.is_file():
            raise SystemExit(f"error: verifier config {cfg} not found")

    nets = ports = p = None
    max_row_nm, max_row_h, lane_height = DEFAULT_MAX_ROW_NM, None, None
    if a.params:
        p = json.loads(Path(a.params).read_text())
        wn = [st["nmos"]["w_req_nm"] for st in p["stages"]]
        wp = [st["pmos"]["w_req_nm"] for st in p["stages"]]
        nets = [p["stages"][0]["in"]] + [st["out"] for st in p["stages"]]
        ports = p["ports"]
        max_row_nm, max_row_h = p.get("max_row_nm", max_row_nm), p.get("max_row_h") or max_row_h
        lane_height = p.get("lane_height_um")
        cellname = a.cellname or p["cellname"]
    elif a.wn and a.wp:
        wn, wp, cellname = a.wn, a.wp, a.cellname or "chain"
    else:
        raise SystemExit("give --wn and --wp, or --params")
    if a.stages is not None and a.stages != len(wn):
        raise SystemExit(f"--stages {a.stages} but {len(wn)} stages given")
    if a.max_row_um is not None:
        max_row_nm = int(round(a.max_row_um * 1000))
    if a.max_row_height is not None:
        max_row_h = a.max_row_height
    out = a.out or str(HERE / "out" / cellname)
    try:
        s = generate(wn, wp, cellname, out, nf=a.nf, nets=nets, ports=ports, libname=a.libname, max_row_nm=max_row_nm,
                     max_row_h=max_row_h, rows=a.rows, strap_w=a.strap_width,
                     power_pitch=int(round(a.power_pitch_um * 1000)), run_verify=not a.no_verify,
                     verifier_config=a.verifier_config, lane_height=lane_height, power_style=a.power_style,
                     params=p if a.params else None, electrical=not a.no_electrical, signal_taps=False if a.no_signal_taps else None,
                     ladders=False if a.no_ladders else None)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    for f in s["files"]:
        print("wrote", f)
    print(f"{s['stages']} stages, {s['rows']} row(s), {s['width_nm'] / 1000:g} x {s['height_nm'] / 1000:g} um, "
          f"{s['power_straps']} metal5 power straps, drawn in {s['seconds_to_draw']} s")
    if s.get("electrical"):
        el = s["electrical"]
        print(f"electrical check: {el['status']}" + (f" ({el['reason']})" if el.get("reason") else "")
              + "".join(f"\n  caveat: {c}" for c in el.get("caveats") or []))
    if "status" in s:
        print(f"DRC {s['drc']['status']}" + (f" ({s['drc'].get('failing')})" if s["drc"].get("failing") else "") +
              f", LVS {s['lvs'].get('result', s['lvs']['status'])}")
        if s["status"] == "error":   # say why: a missing config, license or deck shows here, not only in verify.json
            errs = s["verify"].get("errors") or s["drc"].get("errors") or s["lvs"].get("errors") or []
            print("verification error: " + (str(errs[0]) if errs else f"see {os.path.join(out, 'verify', 'verify.json')}"))
        return {"pass": 0, "fail": 1}.get(s["status"], 2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
