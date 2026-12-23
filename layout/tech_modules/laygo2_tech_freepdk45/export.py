"""GDS and SKILL export for a generated laygo2 technology module.

export_gds works around two bugs in laygo2.interface.gdspy.export (at the pinned laygo2 commit): its `scale` is
never applied (1 laygo2 unit becomes 1 um), and it writes pin labels on layer 0. Here 1 laygo2 unit is 1 nm,
the database unit is the PDK's (GDS_DB_UNIT), and each pin's label goes on the LVS text layer of its metal.
export_skill renames logical layers to the PDK's Virtuoso tech-file names before laygo2's SKILL export.
Only flat designs are supported: rectangles, pins and VirtualInstances (everything the templates produce).
"""

import copy

import numpy as np

import laygo2
from laygo2.interface.gdspy import _load_layermap, _translate_obj

from . import D, LAYERMAP, TEXT, VIRTUOSO

GDS_UNIT = 1e-6     # GDS user unit: 1 um
NM = 1e-3           # one laygo2 unit (1 nm) in GDS user units
LABEL_MAG = 0.1     # pin label text height, um, after Virtuoso stream-in (the default 1 is unreadably large)


def _flatten(item):
    if item is None:
        return
    if isinstance(item, (list, tuple)):
        for i in item:
            yield from _flatten(i)
    else:
        yield item


def export_gds(lib, filename, cellname=None, layermapfile=LAYERMAP):
    """Write cells of a laygo2 Library to a GDS file (all cells when cellname is None)."""
    import gdspy  # imported here like laygo2 does, so other exports don't need it

    layermap = _load_layermap(layermapfile)
    cellnames = list(lib.keys()) if cellname is None else ([cellname] if isinstance(cellname, str) else cellname)
    glib = gdspy.GdsLibrary(unit=GDS_UNIT, precision=D["GDS_DB_UNIT"])
    for cn in cellnames:
        cell = glib.new_cell(cn)
        for objname, obj in lib[cn].items():
            if type(obj) is laygo2.object.physical.Instance:
                raise NotImplementedError(f"{cn}/{objname}: hierarchical instances are not supported")
            if isinstance(obj, laygo2.object.physical.Pin):
                lay = layermap[obj.layer[0]][obj.layer[1]]
                xy = np.sort(np.asarray(obj.xy), axis=0) * NM
                cell.add(gdspy.Rectangle(tuple(xy[0]), tuple(xy[1]), **lay))
                text = TEXT.get(obj.layer[0])
                if text is None:
                    raise ValueError(f"{cn}/{objname}: no LVS text layer for {obj.layer[0]} in the facts")
                cell.add(gdspy.Label(obj.netname or obj.name, tuple(xy.mean(axis=0)), "o", magnification=LABEL_MAG,
                                     layer=text[0], texttype=text[1]))
                continue
            for shape in _flatten(_translate_obj(objname, obj, layermap=layermap)):
                cell.add(shape.scale(NM))
    glib.write_gds(filename)
    return glib


def _rename(obj):
    if getattr(obj, "layer", None) is not None and obj.layer[0] in VIRTUOSO:
        obj.layer = [VIRTUOSO[obj.layer[0]], obj.layer[1]]
    for sub in (getattr(obj, "native_elements", None) or {}).values():
        _rename(sub)
    for sub in (getattr(obj, "pins", None) or {}).values():
        _rename(sub)


def export_skill(lib, filename, cellname=None):
    """laygo2's SKILL export with logical layer names renamed to the PDK's Virtuoso tech-file names."""
    import laygo2.interface.skill
    lib2 = copy.deepcopy(lib)
    for cn in lib2.keys():
        for _, obj in lib2[cn].items():
            _rename(obj)
    return laygo2.interface.skill.export(lib2, filename=filename, cellname=cellname, scale=1e-3)
