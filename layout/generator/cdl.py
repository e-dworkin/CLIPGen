"""CDL (LVS source netlist) writer for the generator's layouts.

Writes the devices as drawn: one line per transistor with its total width
(the sum over its fingers). LVS decks reduce parallel fingers (FreePDK45: LVS REDUCE
PARALLEL MOS yes), so the total width is what they compare against.

Each device is a dict with keys name, d, g, s, b, model, w_nm (total), l_nm.
"""


def device_line(dev):
    """One MOS line: name d g s b model w=<nm>e-9 l=<nm>e-9.

    12 significant digits: :g alone gives 6, so 1951500 would print as 1.9515e+06 and make w= unreadable.
    """
    return (f"{dev['name']} {dev['d']} {dev['g']} {dev['s']} {dev['b']} {dev['model']} "
            f"w={dev['w_nm']:.12g}e-9 l={dev['l_nm']:.12g}e-9")


def write_cdl(path, subckt, ports, devices, header=()):
    """Write `.subckt subckt ports...` with the devices to path. header lines are written as comments."""
    lines = [f"* {h}" for h in header]
    lines.append(f".subckt {subckt} {' '.join(ports)}")
    lines += [device_line(d) for d in devices]
    lines.append(f".ends {subckt}")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path
