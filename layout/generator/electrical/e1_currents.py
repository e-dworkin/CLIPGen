"""Per-stage currents of a CLIPGen TX chain, from a schematic (pre-layout) transient.

For each stage it measures, over a window of whole bits after the chain settles:
  - the stage's VDD current and VSS current (each stage has its own 0 V ammeter from the supply);
  - the current in the stage's output wire (a 0 V ammeter between the stage's drains and its output net).
Each as average, RMS and peak (A). Output: <out>/currents.json and the netlists/logs used.

The chain and its load come from a CLIPGen netlist: the "tx" subckt (stages xnm<k>/xpm<k>, plus whatever else the
subckt holds, e.g. the equalizer) and the "channel" subckt with its .param values, so the load is exactly CLIPGen's.
CLIPGen is only read. Models: the FreePDK45-style VTG models CLIPGen uses (nom corner), from the run's
process.lib_path (model_includes).

Usage (from the generator folder, laygo2 environment active):
    python electrical/e1_currents.py --netlist <run>/pareto_NNN/tx/txip.scs --tag tx8 --out out/e1/tx8
Simulator: the one the CLIPGen run uses (Spectre; ngspice only for older runs whose config.json says "backend":
"charlib"), never both.
Stimulus: --pattern toggle (1010..., the most transitions, the EM worst case) or prbs7; bit rate in Gb/s; VDD in V.
"""


import os as _os
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")   # numpy reserves memory per BLAS thread at import, which can fail on many-core machines with strict memory limits
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys

# Model files under the CLIPGen run's process.lib_path (FreePDK45 hspice_ptm layout and device names).
MODELS = "models_{corner}/{dev}.inc"
MODEL_DEVICES = ("NMOS_VTG", "PMOS_VTG")


def run_config(netlist, key="backend"):
    """(path, dict) of the CLIPGen run's saved config.json: the nearest one above the netlist that has `key`."""
    d = os.path.dirname(os.path.abspath(netlist))
    while True:
        cfg = os.path.join(d, "config.json")
        if os.path.isfile(cfg):
            c = json.load(open(cfg))
            if key in c:
                return cfg, c
        if os.path.dirname(d) == d:
            raise ValueError(f"no CLIPGen config.json with a {key} key above {netlist}")
        d = os.path.dirname(d)


def pdk_config(cfg, c):
    """The PDK config a CLIPGen config names ("pdk"), or None. A run's saved config.json keeps the path as written
    (often relative to the CLIPGen checkout), and the run folder holds a copy under the same file name, so both are
    tried: the path relative to the config's folder, then the file name in that folder."""
    if not c.get("pdk"):
        return None
    here = os.path.dirname(cfg)
    for cand in (os.path.join(here, os.path.expanduser(c["pdk"])), os.path.join(here, os.path.basename(c["pdk"]))):
        if os.path.isfile(cand):
            return cand
    return None


def clipgen_value(netlist, section, key):
    """A value of the CLIPGen run's config, by CLIPGen's own rule: the run's config.json overrides its PDK config
    (the "pdk" file it names). None if neither has it."""
    try:
        cfg, c = run_config(netlist, "pdk")     # the run's saved config names its PDK config
    except ValueError:
        cfg, c = run_config(netlist, section)
    val = (c.get(section) or {}).get(key)
    pdk = pdk_config(cfg, c) if val is None else None
    if pdk:
        val = (json.load(open(pdk)).get(section) or {}).get(key)
    return val


def operating_point(netlist, vdd=None, l_nm=None):
    """(VDD in V, gate length in nm): the ones given, else the CLIPGen run's process.vdd and transistor.l_um."""
    if vdd is None:
        vdd = clipgen_value(netlist, "process", "vdd")
    if l_nm is None:
        l_um = clipgen_value(netlist, "transistor", "l_um")
        l_nm = None if l_um is None else round(l_um * 1000, 6)
    if vdd is None or l_nm is None:
        raise ValueError(f"no process.vdd / transistor.l_um in the CLIPGen config above {netlist}; give --vdd and --l-nm")
    return float(vdd), l_nm


def data_rate(netlist, rate_gbps=None):
    """The bit rate to simulate, Gb/s: the one given, else the CLIPGen run's link.data_rate_Gbps."""
    if rate_gbps is None:
        rate_gbps = clipgen_value(netlist, "link", "data_rate_Gbps")
    if rate_gbps is None:
        raise ValueError(f"no link.data_rate_Gbps in the CLIPGen config above {netlist}; give --rate-gbps")
    return float(rate_gbps)


def model_includes(netlist, corner="nom"):
    """The model files to .include, from the CLIPGen run's process.lib_path (else its PDK config's, CLIPGen's own
    rule: a null lib_path inherits the PDK config's). Raises ValueError if there is none or a file is missing."""
    cfg, c = run_config(netlist, "process")
    lib = (c.get("process") or {}).get("lib_path")
    pdk = pdk_config(cfg, c) if not lib else None
    if pdk:
        lib = (json.load(open(pdk)).get("process") or {}).get("lib_path")
        lib = lib and os.path.join(os.path.dirname(pdk), lib)
    if not lib:
        raise ValueError(f"no process.lib_path in {cfg} or its PDK config")
    lib = os.path.join(os.path.dirname(cfg), os.path.expanduser(lib))
    files = [os.path.join(lib, MODELS.format(corner=corner, dev=d)) for d in MODEL_DEVICES]
    missing = [f for f in files if not os.path.isfile(f)]
    if missing:
        raise ValueError(f"model files not found under process.lib_path {lib}: {', '.join(missing)}")
    return files


def run_folder_config(netlist):
    """(path, dict) of the config.json in the CLIPGen run folder holding the netlist: the nearest folder above it with
    both config.json and run.log (CLIPGen writes both into every run); None if the netlist is not inside a run."""
    d = os.path.dirname(os.path.abspath(netlist))
    while True:
        cfg = os.path.join(d, "config.json")
        if os.path.isfile(cfg) and os.path.isfile(os.path.join(d, "run.log")):
            return cfg, json.load(open(cfg))
        if os.path.dirname(d) == d:
            return None
        d = os.path.dirname(d)


def clipgen_simulator(netlist):
    """The simulator the CLIPGen run uses. Current CLIPGen always simulates with Spectre and saves no "backend";
    older versions saved one, and "charlib" meant ngspice.

    Reads the run folder's config.json (run_folder_config); outside a run folder, the nearest config.json above the
    netlist that has "backend". Returns (simulator, executable, config path, backend); ngspice comes from
    charlib.ngspice_executable, Spectre from PATH (CLIPGen requires spectre on PATH).
    """
    found = run_folder_config(netlist)
    cfg, c = found if found else run_config(netlist, "backend")
    backend = c.get("backend", "none (Spectre)")
    if backend == "charlib":
        exe = c.get("charlib", {}).get("ngspice_executable")
        if not exe or not os.path.isfile(exe):
            exe = shutil.which("ngspice")
        return "ngspice", exe, cfg, backend
    return "spectre", shutil.which("spectre"), cfg, backend


def sim_version(sim, exe):
    try:
        out = subprocess.run([exe, "-v"] if sim == "ngspice" else [exe, "-W"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(sub-version\s+\S+|ngspice-\S+)", out)
    return m.group(1) if m else None


def read_subckt(text, name):
    m = re.search(rf"^\.subckt\s+{name}\b.*?^\.ends\b[^\n]*", text, re.M | re.S | re.I)
    if not m:
        raise ValueError(f"no .subckt {name}")
    return m.group(0)


def join_continuations(text):
    return re.sub(r"\n\+", " ", text)


def build_chain(tx_sub, fingers="planned", sizes_file=None, l_nm=50):
    """Rewrite the tx subckt so every stage has its own VDD/VSS ammeters and an output-wire ammeter.

    fingers="planned": each stage's devices are replaced by the fingers the generator draws (sizing.plan_chain: nf
    fingers of the planned widths, as BSIM4 multiplier m), because the FreePDK45 models have gate resistance on
    (rgatemod=1) and a single 100 um finger, as CLIPGen writes it, is far slower than the drawn layout.
    fingers="netlist": the devices as CLIPGen wrote them.
    Returns (subckt text, stage numbers, {stage: (in, out)}, ports, finger plan or None).
    """
    lines = join_continuations(tx_sub).splitlines()
    head = lines[0].split()
    ports = head[2:]
    devs = {}
    keep = []
    for ln in lines[1:-1]:
        t = ln.split()
        m = re.match(r"x([np])m(\d+)(_\d+)?$", t[0], re.I) if t else None
        if not m or len(t) < 6:
            keep.append(ln)
            continue
        k = int(m.group(2))
        w = float(re.search(r"\bw=([0-9.eE+-]+)u", ln).group(1))
        devs.setdefault(k, []).append((m.group(1).lower(), t, w))
    stages = sorted(devs)
    nets = {k: (devs[k][0][1][2], devs[k][0][1][1]) for k in stages}
    plan = None
    body = []
    if fingers == "planned":
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import sizing
        wn = [round(sum(w for d, _, w in devs[k] if d == "n") * 1000) for k in stages]
        wp = [round(sum(w for d, _, w in devs[k] if d == "p") * 1000) for k in stages]
        if sizes_file:      # the drawn chain's own finger plan (sizes.json), so the simulation matches the layout
            sized = json.load(open(sizes_file))["stages"]
            plan = json.load(open(sizes_file))["plan"]
        else:
            sized, plan = sizing.plan_chain(wn, wp)
        plan = {"stages": [{"stage": k, "nf": st["nf"],
                            **{d: {"w_nm": st[d]["w_nm"], "w_finger_nm": st[d]["w_finger_nm"], "n_wide": st[d]["n_wide"]}
                               for d in ("nmos", "pmos")}} for k, st in zip(stages, sized)],
                "n_rows": plan["n_rows"], "width_nm": plan["width_nm"], "height_nm": plan["height_nm"]}
        for k, st in zip(stages, plan["stages"]):
            g, d = nets[k]
            for dev, sup, model in (("nmos", "VSS", "NMOS_VTG"), ("pmos", "VDD", "PMOS_VTG")):
                f = st[dev]
                narrow = st["nf"] - f["n_wide"]
                wide = (f["w_nm"] - narrow * f["w_finger_nm"]) / f["n_wide"] if f["n_wide"] else 0   # one grid step wider
                for i, (cnt, w) in enumerate(((narrow, f["w_finger_nm"]), (f["n_wide"], wide))):
                    if cnt:
                        w = int(w) if float(w).is_integer() else w
                        body.append(f"M{dev[0]}{k}_{i} {d}__d{k} {g} {sup}__s{k} {sup}__s{k} {model} w={w}n l={l_nm:g}n m={cnt}")
    else:
        for k in stages:
            for dev, t, _ in devs[k]:
                sup = "VDD" if dev == "p" else "VSS"
                d, s, b = t[1], t[3], t[4]
                t = list(t)
                t[1] = f"{d}__d{k}"
                t[3] = f"{sup}__s{k}" if s == sup else s
                t[4] = f"{sup}__s{k}" if b == sup else b
                body.append(" ".join(t))
    extra = []
    for k in stages:
        g, d = nets[k]
        extra += [f"vdd_s{k} VDD VDD__s{k} 0", f"vss_s{k} VSS__s{k} VSS 0", f"vout_s{k} {d}__d{k} {d} 0"]
    sub = "\n".join([lines[0]] + keep + body + extra + [lines[-1]])
    return sub, stages, nets, ports, plan


def prbs7(n):
    s, out = 0x7F, []
    for _ in range(n):
        b = ((s >> 6) ^ (s >> 5)) & 1
        s = ((s << 1) | b) & 0x7F
        out.append(b)
    return out


def pwl(bits, ui, tr, vdd):
    pts, v = [(0.0, 0.0)], 0.0
    for i, b in enumerate(bits):
        t = i * ui
        nv = vdd if b else 0.0
        if nv != v:
            pts += [(t, v), (t + tr, nv)]
            v = nv
    return " ".join(f"{t:.4e} {x:g}" for t, x in pts)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--netlist", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--rate-gbps", type=float, default=None, help="Gb/s (default: the CLIPGen run's link.data_rate_Gbps)")
    ap.add_argument("--vdd", type=float, default=None, help="V (default: the CLIPGen run's process.vdd)")
    ap.add_argument("--l-nm", type=float, default=None, help="gate length, nm (default: the CLIPGen run's transistor.l_um)")
    ap.add_argument("--temp", type=float, default=25.0)
    ap.add_argument("--corner", default="nom")
    ap.add_argument("--pattern", choices=("toggle", "prbs7"), default="toggle")
    ap.add_argument("--bits", type=int, default=48)
    ap.add_argument("--settle-bits", type=int, default=16)
    ap.add_argument("--simulator", choices=("auto", "spectre", "ngspice"), default="auto",
                    help="auto (default): the one the CLIPGen run uses, from its config.json backend key")
    ap.add_argument("--sizes", default=None, help="sizes.json of the drawn chain: use its finger plan")
    ap.add_argument("--fingers", choices=("planned", "netlist"), default="planned",
                    help="planned: the fingers the generator draws (default); netlist: devices as CLIPGen wrote them")
    ap.add_argument("--edge-ui", type=float, default=0.35, help="input 0-100%% edge, fraction of a UI (CLIPGen rise_fall_pct_ui)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    text = open(a.netlist).read()
    if a.simulator == "auto":
        sim, exe, cfg, backend = clipgen_simulator(a.netlist)
    else:
        sim, exe, cfg, backend = a.simulator, shutil.which(a.simulator), None, None
    if not exe:
        raise SystemExit(f"{sim} not found (CLIPGen backend {backend!r}, config {cfg})")
    text = re.sub(r"^\s*simulator\s+lang\s*=.*$", "", text, flags=re.M | re.I)
    if sim == "ngspice":
        text = re.sub(r"'([^'\n]*)'", r"{\1}", text)   # ngspice takes expressions in braces
    params = [ln for ln in join_continuations(text).splitlines() if ln.strip().lower().startswith(".param")]
    a.vdd, a.l_nm = operating_point(a.netlist, a.vdd, a.l_nm)
    a.rate_gbps = data_rate(a.netlist, a.rate_gbps)
    tx_sub, stages, nets, ports, fplan = build_chain(read_subckt(text, "tx"), a.fingers, a.sizes, a.l_nm)
    try:
        ch_sub = read_subckt(text, "channel")
    except ValueError:
        ch_sub = None

    ui = 1e-9 / a.rate_gbps
    tr = a.edge_ui * ui
    n = a.settle_bits + a.bits
    bits = [i % 2 for i in range(n)] if a.pattern == "toggle" else prbs7(n)
    t0, t1 = a.settle_bits * ui, n * ui

    inc = "\n".join(f".include {f}" for f in model_includes(a.netlist, a.corner))
    wrap = (".subckt nmos_vtg d g s b w=0.1u l=0.05u nf=1\nM0 d g s b NMOS_VTG w=w l=l m=nf\n.ends nmos_vtg\n"
            ".subckt pmos_vtg d g s b w=0.1u l=0.05u nf=1\nM0 d g s b PMOS_VTG w=w l=l m=nf\n.ends pmos_vtg\n")
    # tx ports: in VDD VSS [txpad]; the channel subckt's first port is txpad, PAD is its far end.
    txpad = ports[3] if len(ports) > 3 else None
    inst = f"xtx in VDD VSS {txpad and 'txpad'} tx" if txpad else "xtx in VDD VSS tx"
    load = ""
    if txpad and ch_sub:
        chp = ch_sub.splitlines()[0].split()[2:]
        load = "xch " + " ".join("txpad" if p == chp[0] else ("VSS" if p == "VSS" else f"ch_{p}") for p in chp) + " channel"
    meas = []
    for k in stages:
        for src in (f"vdd_s{k}", f"vss_s{k}", f"vout_s{k}"):
            node = f"i(v.xtx.{src})" if sim == "ngspice" else f"i(xtx.{src})"
            meas += [f"meas tran {src}_avg avg {node} from={t0:.4e} to={t1:.4e}",
                     f"meas tran {src}_rms rms {node} from={t0:.4e} to={t1:.4e}",
                     f"meas tran {src}_max max {node} from={t0:.4e} to={t1:.4e}",
                     f"meas tran {src}_min min {node} from={t0:.4e} to={t1:.4e}"]
    meas += [f"meas tran vtop_avg avg i(vtop) from={t0:.4e} to={t1:.4e}"]
    # IN -> chain output delay (50% crossings), at the first bit after settling
    rise, last = a.settle_bits // 2 + 1, nets[stages[-1]][1]
    meas += [f"meas tran tpd_r trig v(in) val={a.vdd / 2} rise={rise} targ v(xtx.{last}) val={a.vdd / 2} rise={rise}",
             f"meas tran tpd_f trig v(in) val={a.vdd / 2} fall={rise} targ v(xtx.{last}) val={a.vdd / 2} fall={rise}"]
    # Per-stage delay (50% crossings): stage k inverts, so input rise r <-> output fall r and fall r <-> rise r.
    for k in stages:
        si, so = nets[k]
        si = "in" if si == ports[0] else f"xtx.{si}"
        meas += [f"meas tran d{k}_hl trig v({si}) val={a.vdd / 2} rise={rise} targ v(xtx.{so}) val={a.vdd / 2} fall={rise}",
                 f"meas tran d{k}_lh trig v({si}) val={a.vdd / 2} fall={rise} targ v(xtx.{so}) val={a.vdd / 2} rise={rise}"]
    if sim == "ngspice":
        tail = f".options method=gear reltol=1e-4\n.tran {ui / 100:.3e} {t1:.4e}\n.control\nrun\n" + "\n".join(meas) + "\n.endc"
    else:
        tail = f".tran {ui / 100:.3e} {t1:.4e}\n" + "\n".join("." + m for m in meas)
    head = "simulator lang=spice\n" if sim == "spectre" else ""
    net = f"""{head}* Stage currents: {a.tag} from {a.netlist} ({sim})
.temp {a.temp}
{inc}
{wrap}
{chr(10).join(params)}
{tx_sub}
{ch_sub or ''}
vtop VDD 0 {a.vdd}
vgnd VSS 0 0
vin in 0 PWL({pwl(bits, ui, tr, a.vdd)})
{inst}
{load}
{tail}
.end
"""
    sp = os.path.join(a.out, f"{a.tag}_{a.pattern}.sp")
    open(sp, "w").write(net)
    log = sp[:-3] + ".log"
    cmd = [exe, "-b", sp] if sim == "ngspice" else [exe, "-64", os.path.basename(sp), "-format", "psfascii", "+log",
                                                     os.path.basename(log)]
    r = subprocess.run(cmd, cwd=os.path.dirname(os.path.abspath(sp)), stdout=subprocess.DEVNULL if sim == "spectre"
                       else open(log, "w"), stderr=subprocess.STDOUT)
    result_file = log if sim == "ngspice" else sp[:-3] + ".measure"
    vals = {}
    for ln in (open(result_file) if os.path.isfile(result_file) else []):
        m = re.match(r"^\s*(\w+)\s*=\s*([-+0-9.eE]+)", ln)
        if m:
            vals[m.group(1).lower()] = float(m.group(2))
    res = {"tag": a.tag, "netlist": a.netlist, "simulator": sim, "simulator_exe": exe,
           "simulator_version": sim_version(sim, exe), "clipgen_backend": backend, "clipgen_config": cfg, "models": f"FreePDK45 VTG {a.corner}",
           "vdd_v": a.vdd, "temp_c": a.temp, "rate_gbps": a.rate_gbps, "pattern": a.pattern,
           "edge_ps": tr * 1e12, "window_ps": [t0 * 1e12, t1 * 1e12], "exit": r.returncode,
           "total_vdd_avg_a": -vals.get("vtop_avg", math.nan),
           "tpd_rise_ps": vals.get("tpd_r", math.nan) * 1e12, "tpd_fall_ps": vals.get("tpd_f", math.nan) * 1e12, "fingers": a.fingers, "finger_plan": fplan,
           "stages": []}
    for k in stages:
        row = {"stage": k, "in": nets[k][0], "out": nets[k][1]}
        for src, key in ((f"vdd_s{k}", "vdd"), (f"vss_s{k}", "vss"), (f"vout_s{k}", "out")):
            row[key] = {"avg_a": vals.get(f"{src}_avg"), "rms_a": vals.get(f"{src}_rms"),
                        "peak_a": max(abs(vals.get(f"{src}_max", math.nan)), abs(vals.get(f"{src}_min", math.nan)))}
        row["delay_ps"] = {"hl": vals.get(f"d{k}_hl", math.nan) * 1e12, "lh": vals.get(f"d{k}_lh", math.nan) * 1e12}
        res["stages"].append(row)
    json.dump(res, open(os.path.join(a.out, f"currents_{a.pattern}.json"), "w"), indent=1)
    print(f"{a.tag} {a.pattern} [{sim} {res['simulator_version']}, CLIPGen backend {backend}]: exit {r.returncode}, {len(stages)} stages, total VDD avg {res['total_vdd_avg_a']:.4g} A, "
          f"tpd rise/fall {res['tpd_rise_ps']:.1f}/{res['tpd_fall_ps']:.1f} ps")
    for row in res["stages"]:
        print(f"  stage {row['stage']}: VDD avg {row['vdd']['avg_a']} rms {row['vdd']['rms_a']} peak {row['vdd']['peak_a']}"
              f" | out rms {row['out']['rms_a']} peak {row['out']['peak_a']} | delay hl/lh "
              f"{row['delay_ps']['hl']:.1f}/{row['delay_ps']['lh']:.1f} ps")
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
