"""Inverter layout generator (laygo2, standalone).

Run from the generator folder with the laygo2 environment active:
    python inv_gen.py                        # Wn 400 nm, Wp 600 nm, laid out by the planner -> out/
    python inv_gen.py --wn 1200 --wp 1800 --cellname inv_big --out out/big
    python inv_gen.py --wn 1200 --wp 1800 --nf 3 --height 2470    # fixed fingers and row height

By default the finger count, row height and gate row come from the chain planner
(sizing.plan_chain, as one row), so the inverter is laid out as compactly as in a
chain. --nf, --height and --yg override them. Widths are drawn at the nearest grid step.

Writes <cellname>.gds, .png, .il (SKILL for Virtuoso, not loaded),
<cellname>_templates.yaml (outline and pins for placing the cell in a larger
generator) and <cellname>.cdl (as-drawn LVS source netlist) to the output folder.

Layout: one cmos column set (template "cmos"): nf NMOS fingers under nf PMOS
fingers, sharing one poly per gate and one gate row between them, --height tall.
An NMOS plus a PMOS finger fit in height - CMOS_OVERHEAD (FreePDK45: 730 nm), or a
little more depending on where their contacts fall. Fingers are equal when W
divides evenly by nf on the module's grid; otherwise the last fingers are one grid
step wider, so the total is exact. Sources tie to the metal1 rails (VSS bottom, VDD
top). The gate bar reaches a metal3 stub (IN) over the first source column, and
a metal3 wire (OUT) over the last drain column joins the drains. L is the tech
module's gate length.

place_piece() draws one such column set anywhere, flipped or not, at any height;
chain_gen.py places one or more per stage of a tapered chain.
"""


import os as _os
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")   # numpy reserves memory per BLAS thread at import, which can fail on many-core machines with strict memory limits
import argparse
import os

import matplotlib
import numpy as np

import laygo2
import laygo2.interface

import techlib
import png_preview
from cdl import write_cdl
from sizing import default_max_row_h, plan_chain, round_width, split_width

PNG_DPI = 100             # matplotlib's default
PNG_MAX_SIDE = 32000      # pixels: matplotlib's Agg renderer drops small shapes past 2^15 = 32768 px
PNG_MAX_PIXELS = 100e6    # keeps the memory for one preview image reasonable


def cdl_devices(wn, wp):
    """The inverter as drawn, for the CDL: totals in nm, model names and L from the tech module, pin names as nets."""
    dev = techlib.tech.devices
    return [dict(name="MN0", d="OUT", g="IN", s="VSS", b="VSS", model=dev["nmos"]["model"], w_nm=wn,
                 l_nm=dev["nmos"]["l_nm"]),
            dict(name="MP0", d="OUT", g="IN", s="VDD", b="VDD", model=dev["pmos"]["model"], w_nm=wp,
                 l_nm=dev["pmos"]["l_nm"])]


def load_tech():
    """Load the tech module's templates once."""
    return techlib.tech.load_templates()


def _rect(dsn, name, layer, xa, ya, xb, yb):
    """A drawing rectangle with sorted corners, appended to dsn."""
    r = laygo2.object.physical.Rect(xy=np.array([[min(xa, xb), min(ya, yb)], [max(xa, xb), max(ya, yb)]]),
                                    layer=[layer, "drawing"], name=name)
    dsn.append(r)
    return r


def min_area(layer, box, along):
    """box grown symmetrically along "x" or "y" until it meets the module's minimum area for layer (rules.AREA).

    The length is rounded up to an even number of grid steps so the box stays centered on the grid.
    """
    r = techlib.tech.rules
    area = getattr(r, "AREA", {}).get(layer, 0)
    x0, y0, x1, y1 = box
    if (x1 - x0) * (y1 - y0) >= area:
        return box
    step = 2 * r.GRID
    if along == "x":
        grow = -(-(-(-area // (y1 - y0)) - (x1 - x0)) // step) * step // 2
        return (x0 - grow, y0, x1 + grow, y1)
    grow = -(-(-(-area // (x1 - x0)) - (y1 - y0)) // step) * step // 2
    return (x0, y0 - grow, x1, y1 + grow)


def via_enclosure(names, x, y, along):
    """Metal over the cuts `names` (e.g. ["via2"], or ["via1", "via2"] stacked) centered at (x, y).

    Along "x" or "y" the metal runs M_EXT past the cuts' outer edges; across, it is a wire width wide (and at
    least as wide as the cuts). The edges come from via_box, so a cut whose size is an odd multiple of the grid,
    which sits half a step off center, still gets M_EXT of metal on both sides.
    """
    t = techlib.tech
    r = t.rules
    boxes = [t.via_box(n, x, y) for n in names]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    if along == "y":
        return (min(x0, x - r.MW // 2), y0 - r.M_EXT, max(x1, x + r.MW // 2), y1 + r.M_EXT)
    return (x0 - r.M_EXT, min(y0, y - r.MW // 2), x1 + r.M_EXT, max(y1, y + r.MW // 2))


def stub_box(x, y):
    """The metal3 of an IN stub on a via2 at (x, y): M_EXT of metal past the via above and below, grown to the
    minimum metal3 area."""
    return min_area("metal3", via_enclosure(["via2"], x, y, "y"), "y")


def add_in_stub(dsn, piece, name):
    """IN for a placed piece: its gate bar extended on metal2 to the first source column, via2, and a metal3 stub.

    Returns the metal3 stub. place_piece() draws it unless told not to; the chain generator adds it where a
    piece needs it.
    """
    t = techlib.tech
    r = t.rules
    x, xi, yi = piece["x"], piece["col_x"][0], piece["y_bar"]["G"]
    # Metal2 from the gate bar to M_EXT past the via2's outer edge (its left edge, or its right one when mirrored).
    vx0, vy0, vx1, vy1 = via_enclosure(["via2"], xi, yi, "x")
    outer = vx1 if x(1) < x(0) else vx0
    _rect(dsn, f"{name}_IN_M2", "metal2", outer, vy0, x(r.PITCH), vy1)
    _rect(dsn, f"{name}_IN_V2", "via2", *t.via_box("via2", xi, yi))
    piece["in"] = _rect(dsn, f"{name}_IN_M3", "metal3", *stub_box(xi, yi))
    return piece["in"]


def place_piece(dsn, templates, wn, wp, nf, h=None, yg=None, x0=0, y0=0, flip=False, mirror=False,
                bottom_tap=True, in_stub=True, out_k=None, name="X0", ladder=None):
    """Place one cmos column set (nf NMOS and nf PMOS fingers) and route its IN and OUT on metal3.

    Widths are totals in nm, split over the fingers by split_width. The piece's lower left corner is at
    (x0, y0) and it is h tall (default the module's H_MAX); flip mirrors it so VDD is at the bottom and VSS at the top, for a row that
    shares its rails with the rows around it, and mirror puts IN on the right and OUT on the left, for a row
    that runs right to left. yg is the gate row, from the VSS rail (default: the template's). bottom_tap=False
    leaves out the tap contacts on the bottom rail, for a row whose bottom rail the row below already contacts.
    IN is a metal3 stub over the first source column, joined to the gate bar on metal2 (in_stub=False leaves
    it out); OUT is a metal3 wire over the last drain column, joining both drain bars (out_k picks another
    drain column, counted from IN's side, to keep the ends free for other wiring). Returns a dict:
    "inst", "in" (or None) and "out" (metal3 rects), "rails" ({"VSS": xy, "VDD": xy}, metal1), "ncols",
    "width", "h", "yg", "nf", "out_k" (index of the OUT column), "x" (the piece frame's x in design
    coordinates), "col_x" (source/drain column centers, index 0 at IN's side) and "y_bar" (heights of the
    "G", "DN" and "DP" metal2 bars).
    """
    t = techlib.tech
    r = t.rules
    if ladder is None:   # drain via ladders: on by default; CHAIN_LADDERS=0 turns them off
        ladder = os.environ.get("CHAIN_LADDERS", "1") != "0"
    if ladder and not hasattr(t, "cmos_ladder_cuts"):
        raise ValueError(f"tech module {t.__name__} has no cmos_ladder_cuts (and cmos template parameter 'ladder'), "
                         f"needed for drain via ladders; draw without them with --no-ladders or CHAIN_LADDERS=0")
    h = h or r.H_MAX
    fn, wide_n = split_width(wn, nf)
    fp, wide_p = split_width(wp, nf)
    params = t.cmos_check_params({"nf": nf, "h": h, "yg": yg, "wn": fn, "n_wide_n": wide_n, "wp": fp,
                                  "n_wide_p": wide_p, "tap_vss": bottom_tap or flip, "tap_vdd": bottom_tap or not flip,
                                  "ladder": ladder})
    yg = params["yg"]
    width = r.PITCH * (nf + 1)
    transform = {(False, False): "R0", (True, False): "MX", (False, True): "MY", (True, True): "R180"}[(flip, mirror)]
    inst = templates["cmos"].generate(name=name, transform=transform, params=params)
    inst.xy = np.array([x0 + width if mirror else x0, y0 + h if flip else y0])
    dsn.append(inst)

    def x(v):
        """A position in the piece's own frame (from its left edge as drawn unmirrored) in design coordinates."""
        return x0 + width - v if mirror else x0 + v

    def y(v):
        """A height in the piece's own frame (from its VSS rail) in design coordinates."""
        return y0 + h - v if flip else y0 + v

    last_d = nf if nf % 2 else nf - 1
    out_k = last_d if out_k is None else out_k
    if not (1 <= out_k <= last_d and out_k % 2):
        raise ValueError(f"out_k={out_k} is not a drain column of a {nf}-finger piece")
    piece = {"inst": inst, "in": None, "ncols": nf + 1, "width": width, "h": h, "yg": yg, "nf": nf, "out_k": out_k,
             "x": x, "col_x": [x(r.PITCH // 2 + r.PITCH * k) for k in range(nf + 1)],
             "y_bar": {"G": y(yg), "DN": y(r.T_D), "DP": y(h - r.T_D)},
             "rails": {net: np.array([[x0, y(v) - r.RAIL_HW], [x0 + width, y(v) + r.RAIL_HW]])
                       for net, v in (("VSS", 0), ("VDD", h))}}
    piece["ladder"], piece["w_finger"] = ladder, {"nmos": fn, "pmos": fp}
    if in_stub:
        add_in_stub(dsn, piece, name)
    # OUT: metal3 over the last drain column, with via2 on both drain bars.
    xo = piece["col_x"][out_k]
    for tag in ("DN", "DP"):
        yd = piece["y_bar"][tag]
        _rect(dsn, f"{name}_OUT_V2{tag}", "via2", *t.via_box("via2", xo, yd))
    ya, yb = sorted((piece["y_bar"]["DN"], piece["y_bar"]["DP"]))
    lo, hi = via_enclosure(["via2"], xo, ya, "y"), via_enclosure(["via2"], xo, yb, "y")
    piece["out"] = _rect(dsn, f"{name}_OUT_M3", "metal3", lo[0], lo[1], hi[2], hi[3])
    piece["out_v2"] = []
    for j, (yd, _) in enumerate(ladder_via2(piece) if ladder else []):   # via2 stacked on the drain ladder's via1 cuts
        _rect(dsn, f"{name}_OUT_V2L{j}", "via2", *t.via_box("via2", xo, yd))
        piece["out_v2"].append(t.via_box("via2", xo, yd))
    return piece


def ladder_via2(piece):
    """(y, side) of the via2 cuts an output tap or OUT wire stacks on a piece's drain ladders, in design coordinates,
    leaving out the drain-bar track (its via2 is already there). The ladder's cuts come from the tech module."""
    t = techlib.tech
    r = t.rules
    out = []
    for side, dev, yg_dist in (("DN", "nmos", piece["yg"]), ("DP", "pmos", piece["h"] - piece["yg"])):
        yb = piece["y_bar"][side]
        sgn = 1 if piece["y_bar"]["G"] > yb else -1
        for v in t.cmos_ladder_cuts(piece["w_finger"][dev], yg_dist)[1:]:
            out.append((yb + sgn * (v - r.T_D), side))
    return out


def add_rail_pin(dsn, name, rails):
    """One metal1 pin covering the given rails (pins or xy arrays; abutting rails form one continuous rail).

    The corners are sorted: the mirrored PMOS gives its rail top-left/bottom-right order,
    which the YAML and SKILL exports would otherwise copy as is.
    """
    xy = np.array([np.sort(getattr(r, "xy", r), axis=0) for r in rails])
    xy = np.array([xy[:, 0].min(axis=0), xy[:, 1].max(axis=0)])
    dsn.append(laygo2.object.physical.Pin(xy=xy, layer=["metal1", "pin"], name=name, netname=name))


def generate(wn, wp, nf, cellname, libname, h=None, yg=None, flip=False, mirror=False):
    """Build the inverter and return (library, design). Widths are totals in nm; h, yg, flip, mirror as for place_piece."""
    templates = load_tech()
    lib = laygo2.Library(name=libname)
    dsn = laygo2.Design(name=cellname, libname=libname)
    lib.append(dsn)

    st = place_piece(dsn, templates, wn, wp, nf, h=h, yg=yg, flip=flip, mirror=mirror)

    # Pins. IN and OUT sit on their metal3 wires; VSS and VDD cover the metal1 rails.
    # The names match the LVS deck's power and ground nets.
    for pname in ("IN", "OUT"):
        dsn.append(laygo2.object.physical.Pin(xy=st[pname.lower()].xy, layer=["metal3", "pin"], name=pname, netname=pname))
    for pname in ("VSS", "VDD"):
        add_rail_pin(dsn, pname, [st["rails"][pname]])
    return lib, dsn


def png_dpi(bbox):
    """The PNG resolution for a layout: matplotlib's default, reduced only where the image would be too large.

    laygo2.interface.mpl.export sizes the figure from the layout (6 inches per 1200 nm), so a long row would
    exceed matplotlib's 2^16 pixel limit per side. This reproduces that sizing to choose the dpi.
    """
    w, h = (max(6, int(6 * v / 1200)) for v in bbox[1])
    return min(PNG_DPI, PNG_MAX_SIDE / max(w, h), (PNG_MAX_PIXELS / (w * h)) ** 0.5)


def export(lib, dsn, out):
    """Write GDS, PNG, SKILL and the template YAML for the design."""
    os.makedirs(out, exist_ok=True)
    cn = dsn.cellname
    path = lambda ext: os.path.join(out, cn + ext)
    tech = techlib.tech
    glib = tech.export_gds(lib, path(".gds"), cellname=cn)
    mpl = tech.tech_params["mpl"]
    if os.environ.get("CHAIN_PNG") == "mpl":   # laygo2's own matplotlib preview (slow on large chains)
        with matplotlib.rc_context({"figure.dpi": png_dpi(dsn.bbox)}):
            laygo2.interface.mpl.export(lib, cellname=cn, colormap=mpl["colormap"], order=mpl["order"],
                                        filename=path(".png"), show=False)
    else:   # rasterized from the GDS just written (png_preview.py)
        from laygo2.interface.gdspy import _load_layermap
        png_preview.export(path(".gds"), path(".png"), mpl["colormap"], mpl["order"], _load_layermap(tech.LAYERMAP),
                           cellname=cn, max_side=PNG_MAX_SIDE, max_pixels=PNG_MAX_PIXELS, glib=glib)
    tech.export_skill(lib, path(".il"), cellname=cn)
    # mode="overwrite" (anything but "append") writes only this cell, without
    # laygo2's placeholder "dummy" entry.
    laygo2.interface.yaml.export_template(dsn.export_to_template(), filename=path("_templates.yaml"),
                                          mode="overwrite")
    return [path(ext) for ext in (".gds", ".png", ".il", "_templates.yaml")]


def planned_layout(wn, wp, nf=None, h=None):
    """(nf, height, gate row, warnings) for a single inverter: the planner's, as one row, for whatever is not given.

    With an explicit height, the planner chooses nf for rows up to that height, and the inverter is drawn at
    exactly that height with the template's gate row (None).
    """
    stages, plan = plan_chain([wn], [wp], nf=None if nf is None else [nf], max_row_h=h or default_max_row_h(),
                                rows=1)
    row = plan["rows"][0]
    return stages[0]["nf"], h or row["h"], None if h else row["yg"], plan["warnings"]


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wn", type=float, default=400, help="total NMOS width, nm (default 400)")
    ap.add_argument("--wp", type=float, default=600, help="total PMOS width, nm (default 600)")
    ap.add_argument("--nf", type=int, default=None,
                    help="fingers per device (default: planned); an NMOS plus a PMOS finger fit in height - "
                         "CMOS_OVERHEAD (FreePDK45: 730 nm) or a little more")
    ap.add_argument("--height", type=int, default=None,
                    help="height, VSS rail to VDD rail, nm (default: planned, at most the module's H_MAX)")
    ap.add_argument("--yg", type=int, default=None,
                    help="gate row height from the VSS rail, nm (default: planned, or the middle of its range with --height)")
    ap.add_argument("--flip", action="store_true", help="VDD at the bottom (as in an odd row of a chain)")
    ap.add_argument("--mirror", action="store_true", help="IN on the right, OUT on the left (as in a right-to-left row)")
    ap.add_argument("--cellname", default="inv")
    ap.add_argument("--libname", default="clipgen_layout")
    ap.add_argument("--out", default=os.path.join(here, "out"), help="output folder (default out/ in the generator folder)")
    ap.add_argument("--tech", default=None, help="tech module laygo2_tech_<pdk> (default: LAYGO2_TECH)")
    args = ap.parse_args()
    techlib.use(args.tech)

    nf, h, yg, warnings = planned_layout(args.wn, args.wp, args.nf, args.height)
    yg = args.yg if args.yg is not None else yg
    wn, wp = round_width(args.wn), round_width(args.wp)
    print(f"wn {wn} wp {wp} nm: nf {nf}, height {h}, gate row {yg if yg is not None else 'template default'}")
    for w in warnings:
        print("WARNING:", w)
    lib, dsn = generate(wn, wp, nf, args.cellname, args.libname, h, yg, args.flip, args.mirror)
    files = export(lib, dsn, args.out)
    files.append(write_cdl(os.path.join(args.out, args.cellname + ".cdl"), args.cellname, ["IN", "OUT", "VDD", "VSS"],
                           cdl_devices(wn, wp),
                           header=[f"Generated by inv_gen.py: wn {args.wn:g} wp {args.wp:g} (drawn {wn} {wp}) "
                                   f"nf {nf} height {h} yg {yg}",
                                   "As-drawn devices (total W, the sum over the fingers) for an LVS source netlist."]))
    for f in files:
        print("wrote", f)


if __name__ == "__main__":
    main()
