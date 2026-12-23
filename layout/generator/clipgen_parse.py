"""Reads inverter chains from CLIPGen netlists (txip.scs, rxip.scs).

read_subckt() takes the lines of one .subckt. parse_devices() splits them into
MOS devices and everything else (Req/Ceq, RT/R_bias), which layout does not draw.
merge_parallel() joins CLIPGen's parallel pieces of one device, and trace_chain()
orders the devices into inverter stages by following gate -> drain from the input.
"""

import re
from collections import OrderedDict
from pathlib import Path

MODELS = {"nmos_vtg": "n", "pmos_vtg": "p"}   # default: FreePDK45's; callers pass the tech module's
SUFFIX = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}


def spice_number(s):
    """A SPICE number with an optional scale suffix, such as 0.4u or 1e-9."""
    m = re.fullmatch(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|[tgkmunpf])?[a-z]*", s.strip().lower())
    if not m:
        raise ValueError(f"not a number: {s!r}")
    return float(m.group(1)) * SUFFIX.get(m.group(2) or "", 1.0)


def read_subckt(path, name):
    """Return (ports, element lines) of `.subckt name`, with + continuations joined and comments dropped."""
    lines, cur = [], ""
    for raw in Path(path).read_text().splitlines():
        line = raw.split("//")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("*"):
            continue
        if line.lstrip().startswith("+"):
            cur += " " + line.lstrip()[1:]
            continue
        if cur:
            lines.append(cur)
        cur = line.strip()
    if cur:
        lines.append(cur)
    body, ports, inside = [], None, False
    for line in lines:
        tok = line.split()
        if tok[0].lower() == ".subckt" and tok[1] == name:
            ports, inside = tok[2:], True
        elif inside and tok[0].lower() == ".ends":
            break
        elif inside:
            body.append(line)
    if ports is None:
        raise SystemExit(f"{path}: no .subckt {name}")
    return ports, body


def parse_devices(body, models=None):
    """Split element lines into (MOS devices, other lines). Device w and l are in meters; w includes m.

    models maps the netlist's MOS model names to "n" or "p" (default MODELS)."""
    models = {k.lower(): v for k, v in (models or MODELS).items()}
    devs, dropped = [], []
    for line in body:
        tok = line.split()
        inst = tok[0]
        if inst[0].lower() in "xm" and len(tok) >= 6 and tok[5].lower() in models:
            d, g, s, b, model = tok[1:6]
            p = {k.lower(): v for k, v in (t.split("=", 1) for t in tok[6:] if "=" in t)}
            nf_in = int(spice_number(p.get("nf", "1")))
            m_in = int(spice_number(p.get("m", "1")))
            devs.append({"inst": inst, "type": models[model.lower()], "model": model.lower(),
                         "d": d, "g": g, "s": s, "b": b,
                         "w": spice_number(p["w"]) * m_in, "l": spice_number(p["l"]), "nf_in": nf_in})
        else:
            dropped.append(line)
    return devs, dropped


def merge_parallel(devs):
    """Join devices with the same type, model, nets and L, adding their widths; "insts" lists the originals."""
    groups = OrderedDict()
    for d in devs:
        key = (d["type"], d["model"], d["d"], d["g"], d["s"], d["b"], round(d["l"] * 1e12))
        if key in groups:
            groups[key]["w"] += d["w"]
            groups[key]["insts"].append(d["inst"])
        else:
            groups[key] = dict(d, insts=[d["inst"]])
    return list(groups.values())


def trace_chain(devs, inp, rails):
    """Order devices into inverter stages by following gate -> drain from the input net.

    rails maps "n" and "p" to the VSS and VDD nets. Returns stages as dicts with "in", "out", "n" and "p".
    """
    stages, net, seen = [], inp, set()
    while True:
        st = [d for d in devs if d["g"] == net]
        if not st:
            break
        outs = {d["d"] for d in st}
        if len(outs) != 1 or net in seen:
            raise SystemExit(f"not a simple inverter chain at net {net}: drains {outs}")
        seen.add(net)
        types = sorted(d["type"] for d in st)
        if types != ["n", "p"]:
            raise SystemExit(f"stage driven by {net} is not one nmos + one pmos: {[d['inst'] for d in st]}")
        for d in st:
            rail = rails["n"] if d["type"] == "n" else rails["p"]
            if d["s"] != rail or d["b"] != rail:
                raise SystemExit(f"{d['inst']}: source/body {d['s']}/{d['b']} is not {rail}")
        stages.append({"in": net, "out": outs.pop(), "n": next(d for d in st if d["type"] == "n"),
                       "p": next(d for d in st if d["type"] == "p")})
        net = stages[-1]["out"]
    if len(stages) != len(devs) // 2 or len(devs) % 2:
        raise SystemExit(f"traced {len(stages)} stages but found {len(devs)} devices")
    return stages


def read_chain(path, subckt, models=None):
    """Parse one CLIPGen chain. Ports follow CLIPGen: input, VDD and VSS are ports 1-3.

    models: as for parse_devices. Returns (ports, stages, dropped lines).
    """
    ports, body = read_subckt(path, subckt)
    devs, dropped = parse_devices(body, models)
    stages = trace_chain(merge_parallel(devs), ports[0], {"n": ports[2], "p": ports[1]})
    return ports, stages, dropped
