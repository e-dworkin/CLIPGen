# Run inside KLayout:  klayout -b -r lvsdb_check.py -rd lvsdb=<file.lvsdb> -rd out=<result.json>
# Reads an LVS database and writes the cross-reference status of every circuit
# pair as JSON, so the LVS result does not depend on a deck's log messages.
import json

import pya

NAMES = {}
for name in ("Match", "MatchWithWarning", "Mismatch", "NoMatch", "Skipped", "None"):
    value = getattr(pya.NetlistCrossReference, name, None)
    if value is not None:
        NAMES[str(value)] = name


def status_name(s):
    return NAMES.get(str(s), str(s))


result = {"ok": False}
try:
    lvs = pya.LayoutVsSchematic()
    lvs.read(lvsdb)  # noqa: F821 (set by -rd)
    xref = lvs.xref()
    if xref is None:
        result["error"] = "the LVS database holds no cross-reference (compare did not run)"
    else:
        pairs = []
        for cp in xref.each_circuit_pair():
            a, b = cp.first(), cp.second()
            # Pin pairs, so the adapter can check names: matching is by topology, and
            # pins that differ only by name (IN/OUT swapped) still give "Match".
            pins = []
            for pp in xref.each_pin_pair(cp):
                pa, pb = pp.first(), pp.second()
                pins.append({"layout": pa.expanded_name() if pa else None,
                             "schematic": pb.expanded_name() if pb else None,
                             "status": status_name(pp.status())})
            # Net pairs for the schematic's port nets: a deck may not turn layout labels
            # into pins (some do only with an option), but labels always name nets.
            port_nets = []
            for npair in xref.each_net_pair(cp):
                na, nb = npair.first(), npair.second()
                if nb is not None and nb.pin_count() > 0:
                    port_nets.append({"schematic": nb.expanded_name(),
                                      "layout": na.expanded_name() if na else None,
                                      "status": status_name(npair.status())})
            pairs.append({"layout": a.name if a else None, "schematic": b.name if b else None,
                          "status": status_name(cp.status()), "pins": pins, "port_nets": port_nets})
        result.update(ok=True, pairs=pairs)
        nl, sc = lvs.netlist(), lvs.reference
        result["layout_devices"] = sum(1 for c in nl.each_circuit() for _ in c.each_device()) if nl else None
        result["schematic_devices"] = sum(1 for c in sc.each_circuit() for _ in c.each_device()) if sc else None
except Exception as e:  # reported to the adapter as "could not read"
    result["error"] = f"{type(e).__name__}: {e}"

with open(out, "w") as f:  # noqa: F821 (set by -rd)
    json.dump(result, f, indent=2)
