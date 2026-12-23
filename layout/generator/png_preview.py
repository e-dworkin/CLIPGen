"""Fast PNG preview of a written GDS cell. Replaces laygo2.interface.mpl.export for the generator's
previews: that one builds a matplotlib patch, with hover labels, per shape, and took about 70% of the time to draw a
large chain, and the most memory.

Reads the GDS just written (so the preview shows exactly what was streamed out) and fills each layer's shapes into
a pixel array, in the tech module's layer order with its colors and transparency (tech_params["mpl"]: colormap
layer -> [edge, face, alpha], order). A layer with face "none" (wells, implants, boundary) is drawn as outlines. Pin
shapes get an outline in their edge color, and pin labels are written in black. Overlapping shapes of one layer are
merged before blending, so overlaps don't darken. Rotated or non-rectangular polygons are filled as polygons.

Size: 0.5 pixel per nm (what matplotlib gave at 100 dpi), reduced so that a side stays under max_side pixels and the
image under max_pixels.
"""

import numpy as np
from matplotlib.colors import to_rgb
from PIL import Image, ImageDraw, ImageFont

PX_PER_NM = 0.5
MARGIN_PX = 40      # room for the scale bar under the layout


def _layer_names(layermap):
    """(gds layer, datatype) -> (layer name, purpose) from laygo2's layermap dict."""
    inv = {}
    for name, purposes in layermap.items():
        for purpose, ld in purposes.items():
            inv.setdefault((ld["layer"], ld["datatype"]), (name, purpose))
    return inv


def export(gds_path, png_path, colormap, order, layermap, cellname=None, max_side=32000, max_pixels=100e6,
           glib=None):
    """Write png_path from cell cellname (default: the top cell) of gds_path (or the gdspy library glib). Returns
    (width, height) in pixels."""
    import gdspy
    if glib is None or not isinstance(glib, gdspy.GdsLibrary):
        glib = gdspy.GdsLibrary(infile=gds_path)
    cell = glib.cells[cellname] if cellname else glib.top_level()[0]
    unit_nm = glib.unit * 1e9                     # GDS user units -> nm
    names = _layer_names(layermap)
    by_spec = cell.get_polygons(by_spec=True)
    labels = cell.get_labels()
    polys = [p for ps in by_spec.values() for p in ps]
    if not polys:
        raise ValueError(f"{gds_path}: no shapes")
    lo = np.min([p.min(axis=0) for p in polys], axis=0) * unit_nm
    hi = np.max([p.max(axis=0) for p in polys], axis=0) * unit_nm
    w_nm, h_nm = max(hi[0] - lo[0], 1), max(hi[1] - lo[1], 1)
    s = min(PX_PER_NM, (max_side - 2 * MARGIN_PX) / max(w_nm, h_nm),
            (max_pixels / (w_nm * h_nm)) ** 0.5)  # pixels per nm
    W, H = int(np.ceil(w_nm * s)) + 2 * MARGIN_PX, int(np.ceil(h_nm * s)) + 2 * MARGIN_PX

    def px(pts):
        q = (np.asarray(pts) * unit_nm - lo) * s
        return [(MARGIN_PX + x, H - 1 - MARGIN_PX - y) for x, y in q]

    # shapes per (layer name, purpose)
    shapes = {}
    for spec, ps in by_spec.items():
        if spec in names:
            shapes.setdefault(names[spec], []).extend(ps)
    out = Image.new("RGB", (W, H), (255, 255, 255))
    edge_w = max(1, int(round(min(s * 10, 3))))   # outline width, pixels
    for layer in order:
        if layer not in colormap:
            continue
        edge, face, alpha = colormap[layer]
        a = int(round(255 * float(alpha)))
        for purpose in ("drawing", "pin"):
            ps = shapes.get((layer, purpose))
            if not ps:
                continue
            fill = face != "none"
            outline_w = edge_w * (2 if purpose == "pin" else 1)
            # the layer's mask holds its alpha: drawing sets the value, so overlapping shapes blend once
            mask = Image.new("L", (W, H), 0)
            d = ImageDraw.Draw(mask)
            boxes = []
            for p in ps:
                q = px(p)
                xs, ys = [x for x, _ in q], [y for _, y in q]
                box = (min(xs), min(ys), max(max(xs) - 1, min(xs)), max(max(ys) - 1, min(ys)))
                boxes.append(box)
                rect = len(p) == 4 and len({round(x, 3) for x in xs}) == 2 and len({round(y, 3) for y in ys}) == 2
                if rect:
                    d.rectangle(box, fill=a if fill else None, outline=None if fill else a, width=0 if fill else outline_w)
                else:
                    d.polygon(q, fill=a if fill else None, outline=None if fill else a, width=0 if fill else outline_w)
            _paste(out, _rgb(face if fill else edge), mask)
            if purpose == "pin" and fill:   # pins: an outline on top of the fill, as matplotlib drew them (lw=2)
                mask = Image.new("L", (W, H), 0)
                d = ImageDraw.Draw(mask)
                for box in boxes:
                    d.rectangle(box, outline=255, width=outline_w)
                _paste(out, _rgb(edge), mask)
    if labels and "text" in order:
        d = ImageDraw.Draw(out)
        size = int(min(max(10, 100 * s), 48))     # 100 nm text, readable at small scales
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            font = ImageFont.load_default()
        for lb in labels:
            x, y = px([lb.position])[0]
            d.text((x, y), lb.text, fill=(0, 0, 0), font=font, anchor="mm")
    _scale_bar(out, s, w_nm, H)
    out.save(png_path, optimize=False)
    return W, H


def _rgb(color):
    return tuple(int(round(255 * v)) for v in to_rgb(color))


def _paste(out, rgb, mask):
    """Blend rgb into out through mask (alpha per pixel), only inside the mask's bounding box."""
    bb = mask.getbbox()
    if bb:
        out.paste(rgb, bb, mask.crop(bb))


def _scale_bar(out, s, w_nm, H):
    """A scale bar (about a fifth of the width or less, 1-2-5 steps) in the bottom margin, labelled in um."""
    steps = [b * m for m in (1, 10, 100, 1000, 10000) for b in (100, 200, 500)]
    nm = max([v for v in steps if v <= w_nm / 5] or [steps[0]])
    d = ImageDraw.Draw(out)
    x0, y = MARGIN_PX, H - MARGIN_PX // 2
    d.rectangle((x0, y - 2, x0 + nm * s, y + 2), fill=(0, 0, 0))
    try:
        font = ImageFont.load_default(size=14)
    except TypeError:
        font = ImageFont.load_default()
    d.text((x0 + nm * s + 8, y), f"{nm / 1000:g} um", fill=(0, 0, 0), font=font, anchor="lm")
