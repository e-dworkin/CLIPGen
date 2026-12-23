"""Effective input capacitance of the chain's inverters per um of gate width (NMOS + PMOS), by simulation.

A strong driver switches a load inverter of nf fingers (the planner's finger widths) that drives an equal inverter;
the charge into the load's input over a full rising (falling) transition, divided by VDD, is its switching input
capacitance (gate, overlap and Miller effects included). Uses the simulator the CLIPGen run uses.

    python electrical/e3_gatecap.py --clipgen <run>/pareto_NNN/tx/txip.scs --wn-finger 1255 --wp-finger 1880
"""

import os as _os
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")   # numpy reserves memory per BLAS thread at import, which can fail on many-core machines with strict memory limits
import argparse, json, os, re, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e1_currents as e1  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clipgen", required=True)
    ap.add_argument("--wn-finger", type=int, default=1255)
    ap.add_argument("--wp-finger", type=int, default=1880)
    ap.add_argument("--nf", type=int, default=10)
    ap.add_argument("--vdd", type=float, default=None, help="V (default: the CLIPGen run's process.vdd)")
    ap.add_argument("--l-nm", type=float, default=None, help="gate length, nm (default: the CLIPGen run's transistor.l_um)")
    ap.add_argument("--temp", type=float, default=25.0)
    ap.add_argument("--corner", default="nom")
    ap.add_argument("--edge-ps", type=float, default=20.0)
    ap.add_argument("--out", default="out/e3/gatecap")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    sim, exe, cfg, backend = e1.clipgen_simulator(a.clipgen)
    a.vdd, l_nm = e1.operating_point(a.clipgen, a.vdd, a.l_nm)
    L = f"{l_nm:g}n"
    inc = "\n".join(f".include {f}" for f in e1.model_includes(a.clipgen, a.corner))
    nf, wn, wp = a.nf, a.wn_finger, a.wp_finger
    tr = a.edge_ps * 1e-12
    # driver 4x the load; load nf fingers; its load another nf-finger inverter
    body = f"""{'simulator lang=spice' if sim == 'spectre' else ''}
* Gate capacitance: nf={nf}, fingers {wn}/{wp} nm ({sim})
.temp {a.temp}
{inc}
vdd VDD 0 {a.vdd}
vin in 0 PULSE(0 {a.vdd} 100p {tr:.3e} {tr:.3e} 400p 1n)
Mdn drv in 0 0 NMOS_VTG w={wn}n l={L} m={4 * nf}
Mdp drv in VDD VDD PMOS_VTG w={wp}n l={L} m={4 * nf}
vsense drv g 0
Mln o g 0 0 NMOS_VTG w={wn}n l={L} m={nf}
Mlp o g VDD VDD PMOS_VTG w={wp}n l={L} m={nf}
Mfn o2 o 0 0 NMOS_VTG w={wn}n l={L} m={nf}
Mfp o2 o VDD VDD PMOS_VTG w={wp}n l={L} m={nf}
.tran 0.1p 1.1n
"""
    # driver output falls when in rises (100 ps): the load gate discharges; rises at 520 ps: the gate charges.
    meas = [".meas tran q_dis integ i(vsense) from=90p to=500p", ".meas tran q_chg integ i(vsense) from=500p to=1.05n"]
    if sim == "ngspice":
        body += ".control\nrun\n" + "\n".join(m[1:] for m in meas) + "\n.endc\n.end\n"
    else:
        body += "\n".join(meas) + "\n.end\n"
    sp = os.path.join(a.out, "gatecap.sp")
    open(sp, "w").write(body)
    log = sp[:-3] + ".log"
    cmd = [exe, "-b", sp] if sim == "ngspice" else [exe, "-64", "gatecap.sp", "-format", "psfascii", "+log", "gatecap.log"]
    r = subprocess.run(cmd, cwd=a.out, stdout=subprocess.DEVNULL if sim == "spectre" else open(log, "w"),
                       stderr=subprocess.STDOUT)
    res_file = log if sim == "ngspice" else sp[:-3] + ".measure"
    vals = {m.group(1).lower(): float(m.group(2)) for m in
            (re.match(r"^\s*(\w+)\s*=\s*([-+0-9.eE]+)", ln) for ln in open(res_file)) if m}
    w_um = nf * (wn + wp) / 1000.0
    c_chg, c_dis = abs(vals["q_chg"]) / a.vdd, abs(vals["q_dis"]) / a.vdd
    res = {"simulator": sim, "exit": r.returncode, "nf": nf, "wn_finger_nm": wn, "wp_finger_nm": wp, "vdd_v": a.vdd,
           "c_in_charge_ff": c_chg * 1e15, "c_in_discharge_ff": c_dis * 1e15,
           "c_in_ff_per_um": (c_chg + c_dis) / 2 * 1e15 / w_um, "width_um_n_plus_p": w_um}
    json.dump(res, open(os.path.join(a.out, "gatecap.json"), "w"), indent=1)
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
