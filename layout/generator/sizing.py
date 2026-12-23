"""Inverter chain sizing and row planning: finger counts, exact finger widths, and the rows they are drawn in.

Run from the generator folder with the laygo2 environment active, to see a plan without drawing it:
    python sizing.py --wn 400,1600,6400,25600 --wp 600,2400,9600,38400
    python sizing.py --wn ... --wp ... --nf 1,4,16,64 --rows 1 --out sizes.json

Widths are totals in nm, each drawn at the nearest grid step; L is the tech module's gate length.
The layout is rows of cmos pieces (the tech module's cmos template). A row has one
height and one gate row, and each piece in it is nf NMOS fingers under nf PMOS
fingers. The row's tallest NMOS finger and tallest PMOS finger set its height, so
a stage's finger count follows from the rows it is drawn in: taller rows, fewer
fingers. Totals that do not divide evenly by nf get two finger widths one grid step apart.

Without --nf, the planner tries every row height up to max_row_h in grid steps,
and for each the gate row that needs the fewest columns. It fills rows in order,
serpentine (even rows left to right; odd rows right to left, flipped to share a
rail with the row below and with mirrored pieces, so each row starts above the
previous one's end), splitting a stage wherever a row is full. Each row then
shrinks to the height its own fingers need. The plan with the smallest bounding
area wins; ties go to fewer split stages, then fewer rows.

A stage keeps one finger split (narrow fingers first), so wherever it is cut,
each device has at most one grid step and its total stays exact. Each extra
piece costs one column (PITCH), and no piece of a split stage has fewer than
MIN_PIECE fingers, so it can be wired across rows.
"""

import argparse
import bisect
import json
import sys

import techlib

DEFAULT_MAX_ROW_NM = 58140      # CLIPGen's lane width at 100 um bump pitch; read per run from its area.csv
MIN_PIECE = 3       # fewest fingers in a piece of a split stage: smaller pieces leave no room to wire them across rows
MIN_ROW_COLS = 2 * MIN_PIECE + 1        # 7 columns (1.33 um): the shortest row a stage can be split in
DEVICES = ("nmos", "pmos")


def default_max_row_h():
    """The tallest row by default: the module's rules.H_MAX (FreePDK45: 4150)."""
    return techlib.tech.rules.H_MAX


def h_min():
    """The lowest row: the module's rules.H_MIN, the one the narrowest fingers need (FreePDK45: 890)."""
    return techlib.tech.rules.H_MIN


def split_width(total, nf, grid=None):
    """Split a total width over nf fingers on the grid: (finger width, count of fingers one grid step wider)."""
    grid = grid or techlib.tech.rules.GRID
    if nf < 1:
        raise ValueError(f"nf={nf} must be a positive integer")
    if total % grid:
        raise ValueError(f"width {total} nm is not a multiple of {grid} nm")
    w, n_wide = divmod(total // grid, nf)
    return w * grid, n_wide


def round_width(w_nm, grid=None):
    """The drawn total for a requested width: the nearest multiple of the grid."""
    grid = grid or techlib.tech.rules.GRID
    return int(round(w_nm / grid)) * grid


def widest(device):
    """The widest finger of a device or piece: its finger width, or 5 nm more if it has wider fingers."""
    return device["w_finger_nm"] + (techlib.tech.rules.GRID if device["n_wide"] else 0)


def size_device(w_req, nf):
    """One device of a stage: drawn total, finger width, count of wider fingers, and the error against the request."""
    drawn = round_width(w_req)
    w, n_wide = split_width(drawn, nf)
    w_min = techlib.tech.rules.W_MIN
    if w < w_min:
        raise ValueError(f"{w_req:g} nm over {nf} fingers gives a {w} nm finger (minimum {w_min})")
    return {"w_req_nm": round(w_req, 4), "w_nm": drawn, "w_finger_nm": w, "n_wide": n_wide, "error_nm": round(drawn - w_req, 4)}


def default_nets(n):
    """Net names for an n-stage chain: IN, out1, out2, ..., OUT."""
    return ["IN"] + [f"out{i}" for i in range(1, n)] + ["OUT"]


class Caps:
    """The widest NMOS and PMOS fingers that fit a gate row, from the template's own limits."""

    def __init__(self, max_row_h):
        t = techlib.tech
        w_min, grid = t.rules.W_MIN, t.rules.GRID
        self.grid = grid
        self.widths = list(range(w_min, max_row_h + grid, grid))
        # Clearance each finger width needs between its rail and the gate row: NMOS from VSS, PMOS from VDD.
        self.need_n = [t.cmos_gate_range(0, w, w_min)[0] for w in self.widths]
        self.need_p = [-t.cmos_gate_range(0, w_min, w)[1] for w in self.widths]

    def _cap(self, need, clearance):
        i = bisect.bisect_right(need, clearance) - 1
        return self.widths[i] if i >= 0 else None

    def at(self, h, yg):
        """(widest NMOS finger, widest PMOS finger) for a row h tall with its gate row at yg, or None. Both are capped
        at the module's finger cap, rules.FINGER_H_MAX, where it has one."""
        cn, cp = self._cap(self.need_n, yg), self._cap(self.need_p, h - yg)
        f_max = getattr(techlib.tech.rules, "FINGER_H_MAX", None)
        if f_max:
            cn, cp = cn and min(cn, f_max), cp and min(cp, f_max)
        return (cn, cp) if cn and cp else None

    def gate_rows(self, h):
        return range(self.need_n[0], h - self.need_p[0] + self.grid, self.grid)


def fit_nf(wn, wp, cn, cp):
    """The fewest fingers that keep both devices' fingers within cn and cp and at least W_MIN wide, or None."""
    nf = max(1, -(-wn // cn), -(-wp // cp))
    w_min = techlib.tech.rules.W_MIN
    if split_width(wn, nf)[0] < w_min or split_width(wp, nf)[0] < w_min:
        return None
    return nf


def piece_fingers(device, nf, start, count):
    """Fingers start..start + count of a device, narrow ones first, as template parameters (width, n_wide)."""
    w, n_wide = device["w_finger_nm"], device["n_wide"]
    narrow = max(0, min(start + count, nf - n_wide) - start)
    return {"w_finger_nm": w, "n_wide": count - narrow} if narrow else {"w_finger_nm": w + techlib.tech.rules.GRID,
                                                                         "n_wide": 0}


def pack(stages, capacity):
    """Fill rows of capacity columns with the stages in order, splitting a stage wherever a row is full.

    A split leaves at least MIN_PIECE fingers on each side; where the row's leftover space is smaller, the stage
    starts on the next row. Returns a list of rows, each a list of pieces (stage, piece index, nf, and both
    devices' fingers).
    """
    rows, used, pieces = [], 0, []
    for st in stages:
        start, left, piece = 0, st["nf"], 0
        while left:
            free = capacity - used
            count = left
            if left + 1 > free:   # the rest of the stage does not fit: split it, or start it on the next row
                if capacity < MIN_ROW_COLS:
                    raise ValueError(f"a row of {capacity} columns is too short to split stages in "
                                     f"(minimum {MIN_ROW_COLS})")
                count = free - 1
                if left - count < MIN_PIECE:
                    count = left - MIN_PIECE
                if count < MIN_PIECE:
                    rows.append(pieces)
                    used, pieces = 0, []
                    continue
            pieces.append({"stage": st["stage"], "piece": piece, "nf": count,
                           **{d: piece_fingers(st[d], st["nf"], start, count) for d in DEVICES}})
            used += count + 1
            start, left, piece = start + count, left - count, piece + 1
    rows.append(pieces)
    return rows


def layout_rows(packed, capacity):
    """Each packed row's height, gate row, orientation and piece columns, bottom row first.

    A row is as tall as its widest NMOS and PMOS fingers need. Odd rows run right to left from the right edge,
    flipped (VDD at the bottom, shared with the row below) and with mirrored pieces. yg is from the row's VSS rail.
    Every row but the first shares its bottom rail with the row below, which draws that rail's tap contacts.
    """
    rows, y0 = [], 0
    for r, pieces in enumerate(packed):
        cn, cp = max(widest(p["nmos"]) for p in pieces), max(widest(p["pmos"]) for p in pieces)
        t = techlib.tech
        h = t.cmos_min_height(cn, cp)
        lo, hi = t.cmos_gate_range(h, cn, cp)
        grid, pitch = t.rules.GRID, t.rules.PITCH
        left_to_right, col = r % 2 == 0, 0
        for p in pieces:
            p["col"] = col if left_to_right else capacity - col - (p["nf"] + 1)
            p["mirror"] = not left_to_right
            col += p["nf"] + 1
        rows.append({"row": r, "y0": y0, "h": h, "yg": (lo + hi) // 2 // grid * grid, "flip": r % 2 == 1,
                     "bottom_tap": r == 0,
                     "direction": "right" if left_to_right else "left", "cols": col, "width_nm": col * pitch,
                     "pieces": pieces})
        y0 += h
    return rows


def _build_stages(req_n, req_p, nfs, nets):
    stages = []
    for i, k in enumerate(nfs):
        stages.append({"stage": i + 1, "in": nets[i], "out": nets[i + 1], "nf": k,
                       "nmos": size_device(req_n[i], k), "pmos": size_device(req_p[i], k)})
    return stages


def _plan(stages, capacity, limit, max_row_nm, max_row_h, rows):
    """Pack and lay out the stages; with rows=N, at the shortest capacity that gives at most N rows."""
    if rows is not None:
        hi = sum(st["nf"] + 1 for st in stages)   # one row of every column always fits
        lo = min(MIN_ROW_COLS, hi)
        while lo < hi:
            mid = (lo + hi) // 2
            if mid >= MIN_ROW_COLS and len(pack(stages, mid)) <= rows:
                hi = mid
            else:
                lo = mid + 1
        capacity = hi
    pitch = techlib.tech.rules.PITCH
    laid = layout_rows(pack(stages, capacity), capacity)
    width_cols = capacity if len(laid) > 1 else laid[0]["cols"]
    height = sum(r["h"] for r in laid)
    splits = sum(1 for st in stages if any(p["stage"] == st["stage"] and p["piece"] for r in laid for p in r["pieces"]))
    plan = {"max_row_nm": max_row_nm, "max_row_h": max_row_h, "rows_requested": rows, "capacity_cols": capacity,
            "n_rows": len(laid), "width_nm": width_cols * pitch, "height_nm": height,
            "area_um2": round(width_cols * pitch * height / 1e6, 4), "split_stages": splits,
            "over_limit": width_cols > limit, "rows": laid, "warnings": []}
    if plan["over_limit"]:
        plan["warnings"].append(f"layout is {plan['width_nm'] / 1000:g} um wide, over the {max_row_nm / 1000:g} um limit")
    return plan


def plan_chain(wn, wp, nf=None, nets=None, max_row_nm=DEFAULT_MAX_ROW_NM, max_row_h=None, rows=None):
    """Size a chain from per-stage total widths in nm and plan its rows. Returns (stages, plan).

    max_row_h defaults to default_max_row_h().
    nf (per stage) fixes the finger counts; otherwise they come from the search described at the top. nets are
    n + 1 names (default IN, out1, ..., OUT). rows=N gives at most N rows; rows=1 draws one row, over the
    max_row_nm limit with a warning if need be.
    """
    n = len(wn)
    if n < 1:
        raise ValueError("a chain needs at least one stage")
    if len(wp) != n:
        raise ValueError(f"{n} NMOS widths but {len(wp)} PMOS widths")
    if nf is not None and len(nf) != n:
        raise ValueError(f"{n} stages but {len(nf)} finger counts")
    nets = nets or default_nets(n)
    if len(nets) != n + 1:
        raise ValueError(f"{n} stages need {n + 1} net names, got {len(nets)}")
    for i in range(n):
        if not (wn[i] > 0 and wp[i] > 0):
            raise ValueError(f"stage {i + 1}: widths {wn[i]} and {wp[i]} nm must be positive")
    t = techlib.tech
    pitch, grid, low = t.rules.PITCH, t.rules.GRID, h_min()
    max_row_h = max_row_h or default_max_row_h()
    limit = max_row_nm // pitch
    if limit < MIN_ROW_COLS:
        raise ValueError(f"a row of {max_row_nm} nm is under {MIN_ROW_COLS} columns ({MIN_ROW_COLS * pitch} nm), "
                         f"too short to split stages in")
    if rows is not None and not (isinstance(rows, int) and rows >= 1):
        raise ValueError(f"rows={rows} must be a positive integer")
    if max_row_h % grid or max_row_h < low:
        raise ValueError(f"max_row_h={max_row_h} must be a multiple of {grid} and at least {low}")
    dn, dp = [round_width(w) for w in wn], [round_width(w) for w in wp]

    if nf is not None:
        for i, k in enumerate(nf):
            if not (isinstance(k, int) and k >= 1):
                raise ValueError(f"stage {i + 1}: nf={k} must be a positive integer")
        try:
            stages = _build_stages(wn, wp, nf, nets)
        except ValueError as e:
            raise ValueError(f"with the given nf: {e}") from e
        for st in stages:
            if t.cmos_min_height(widest(st["nmos"]), widest(st["pmos"])) > max_row_h:
                raise ValueError(f"stage {st['stage']}: {widest(st['nmos'])} + {widest(st['pmos'])} nm fingers need a row "
                                 f"taller than {max_row_h} nm; use more fingers")
        return stages, _plan(stages, limit, limit, max_row_nm, max_row_h, rows)

    # Candidate finger counts: for each row height, those of the gate row that needs the fewest columns.
    caps = Caps(max_row_h)
    candidates = {}
    for h in range(low, max_row_h + grid, grid):
        best = None
        for yg in caps.gate_rows(h):
            c = caps.at(h, yg)
            if c is None:
                continue
            nfs = [fit_nf(a, b, *c) for a, b in zip(dn, dp)]
            if None in nfs:
                continue
            cols = sum(k + 1 for k in nfs)
            if best is None or cols < best[0]:
                best = (cols, tuple(nfs))
        if best:
            candidates[best[1]] = h
    if not candidates:
        bad = [i + 1 for i in range(n) if not any(
            caps.at(max_row_h, yg) and fit_nf(dn[i], dp[i], *caps.at(max_row_h, yg)) for yg in caps.gate_rows(max_row_h))]
        if bad:
            raise ValueError(f"stage(s) {bad}: no finger count fits rows up to {max_row_h} nm; the NMOS/PMOS ratio is too "
                             f"large (the narrower device's fingers fall under {t.rules.W_MIN} nm)")
        raise ValueError(f"each stage fits on its own, but no row height and gate row up to {max_row_h} nm fits all of "
                         f"them: their NMOS/PMOS ratios are too far apart to share one gate row height")
    best = None
    for nfs in candidates:
        stages = _build_stages(wn, wp, nfs, nets)
        plan = _plan(stages, limit, limit, max_row_nm, max_row_h, rows)
        key = (plan["area_um2"], plan["split_stages"], plan["n_rows"])
        if best is None or key < best[0]:
            best = (key, stages, plan)
    best[2]["candidates"] = len(candidates)
    return best[1], best[2]


def sizes_report(stages, plan, cellname=None):
    """The contents of sizes.json: the requested and drawn sizes, and the row plan."""
    return {"cellname": cellname, "n_stages": len(stages), "inverting": len(stages) % 2 == 1,
            "max_error_nm": max(abs(st[d]["error_nm"]) for st in stages for d in DEVICES), "stages": stages, "plan": plan}


def write_sizes(path, stages, plan, cellname=None):
    with open(path, "w") as f:
        json.dump(sizes_report(stages, plan, cellname), f, indent=2)
        f.write("\n")
    return path


def print_plan(stages, plan):
    print(f"{'stage':>5s} {'in':>8s} {'out':>8s} {'nf':>6s} {'Wn drawn':>10s} {'NMOS fingers':>22s} {'Wp drawn':>10s} {'PMOS fingers':>22s}")
    for st in stages:
        text = {}
        for d in DEVICES:
            dev = st[d]
            narrow = st["nf"] - dev["n_wide"]
            text[d] = f"{narrow} x {dev['w_finger_nm']}" + (f" + {dev['n_wide']} x {widest(dev)}" if dev["n_wide"] else "")
        print(f"{st['stage']:5d} {st['in']:>8s} {st['out']:>8s} {st['nf']:6d} {st['nmos']['w_nm']:10d} {text['nmos']:>22s} "
              f"{st['pmos']['w_nm']:10d} {text['pmos']:>22s}")
    print(f"{plan['n_rows']} row(s), {plan['width_nm'] / 1000:g} x {plan['height_nm'] / 1000:g} um = {plan['area_um2']:g} um2, "
          f"{plan['split_stages']} split stage(s) (limit {plan['max_row_nm'] / 1000:g} um per row, rows up to "
          f"{plan['max_row_h']} nm)")
    for row in plan["rows"]:
        parts = [f"S{p['stage']}" + (f".{p['piece']}" if p["piece"] else "") + f":{p['nf']}" for p in row["pieces"]]
        arrow = "->" if row["direction"] == "right" else "<-"
        print(f"  row {row['row']:3d} {arrow} h {row['h']:4d} yg {row['yg']:4d}{' flip' if row['flip'] else '     '} "
              f"{row['width_nm'] / 1000:8.2f} um  {' '.join(parts)}")
    for w in plan["warnings"]:
        print("WARNING:", w)


def numbers(text, kind=float):
    """A comma-separated list of numbers from the command line."""
    return [kind(v) for v in text.split(",")]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wn", required=True, type=numbers, help="total NMOS width per stage, nm, comma-separated")
    ap.add_argument("--wp", required=True, type=numbers, help="total PMOS width per stage, nm, comma-separated")
    ap.add_argument("--stages", type=int, default=None, help="optional check on the number of stages")
    ap.add_argument("--nf", type=lambda s: numbers(s, int), default=None, help="fingers per stage (default: planned)")
    ap.add_argument("--rows", type=int, default=None, help="at most this many rows; 1 draws one row (default: from --max-row-um)")
    ap.add_argument("--max-row-um", type=float, default=DEFAULT_MAX_ROW_NM / 1000, help="row length limit, um (default %(default)g)")
    ap.add_argument("--max-row-height", type=int, default=None, help="tallest row, nm (default: the module's H_MAX)")
    ap.add_argument("--tech", default=None, help="tech module laygo2_tech_<pdk> (default: LAYGO2_TECH)")
    ap.add_argument("--out", default=None, help="write the report as JSON to this path")
    a = ap.parse_args()
    techlib.use(a.tech)
    if a.stages is not None and a.stages != len(a.wn):
        raise SystemExit(f"--stages {a.stages} but {len(a.wn)} widths given")
    try:
        stages, plan = plan_chain(a.wn, a.wp, a.nf, max_row_nm=int(round(a.max_row_um * 1000)),
                                  max_row_h=a.max_row_height, rows=a.rows)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    print_plan(stages, plan)
    if a.out:
        print("wrote", write_sizes(a.out, stages, plan))
    return 0


if __name__ == "__main__":
    sys.exit(main())
