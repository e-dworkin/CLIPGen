"""Electrical check of a drawn chain. Never refuses a design.

Runs only with an operating point: a CLIPGen TX netlist (the params file's "source") inside a CLIPGen run folder
(its config.json gives the models, VDD and bit rate; the simulator is Spectre, or ngspice for older runs saved with
"backend": "charlib"). Otherwise the check is skipped and says why. Steps:
  1. e1_currents.py: the chain's currents (average, RMS, peak per stage) and stage delays, simulated with the drawn finger plan.
  2. e3_gatecap.py: switching input capacitance per um of gate width, for the drawn finger widths.
  3. e3_model.py, a model of the drawn chain's wiring:
     - wiring delay per signal net: the delay the wiring adds (Elmore) <= 10% of the delay of the driving stage
       alone (last stage: wiring resistance to OUT <= 10% of the driver's resistance). It counts the wiring's
       resistance with an assumed wire capacitance, not capacitance a layout change adds;
     - power: static IR (average currents, toggle pattern) <= 1% of VDD, dynamic (each stage at its peak) <= 5%;
     - EM: every power branch (average, RMS, peak) and every signal branch (RMS, peak) against the tech module's
       limits; the drain column inside the template is reported apart (it needs a template change).
Results: <out>/electrical/electrical.json; generate() puts a summary in its result and in verify/verify.json.
Status "pass" (every check passes), "caveat" (built, with the failing checks listed), or "skipped".
Limits: nets or power networks too large for the model's dense solve are listed as not modelled; the EM limits are
the tech module's, and its ELEC.SOURCE["EM"] says whether they come from the PDK or are assumed.
"""


import os as _os
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")   # numpy reserves memory per BLAS thread at import, which can fail on many-core machines with strict memory limits
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(1, HERE)   # techlib (the generator's folder), also when run standalone

LIMIT = 0.10
IR_STATIC_PCT, IR_DYNAMIC_PCT = 1.0, 5.0
MAX_SIGNAL_NODES, MAX_POWER_NODES = 9000, 8000


def _spawn(args, log_path):
    """Run `python args...` with output appended to log_path, by posix_spawn rather than fork: on a host with strict
    memory accounting (vm.overcommit_memory = 2) a fork must reserve as much memory as this process already holds,
    which can fail on a busy shared server; posix_spawn does not. Returns the exit code."""
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        pid = os.posix_spawn(sys.executable, [sys.executable] + args, dict(os.environ),
                             file_actions=[(os.POSIX_SPAWN_DUP2, fd, 1), (os.POSIX_SPAWN_DUP2, fd, 2)])
    finally:
        os.close(fd)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


def _skipped(reason):
    return {"status": "skipped", "reason": reason}


def check(chain, params, out, vdd=None, quiet=False):
    """Electrical check of an in-process chain (chain_gen.Chain after routing). params: the clipgen_export params dict
    (None for a chain without an operating point). out: the chain's output folder (with sizes.json)."""
    say = (lambda *a: None) if quiet else (lambda *a: print("  electrical:", *a))
    if not params or not params.get("source"):
        return _skipped("no operating point (not a CLIPGen netlist): give --params from clipgen_export")
    if params.get("subckt") != "tx":
        return _skipped(f"subckt {params.get('subckt')!r}: the check models the TX load only")
    import techlib
    for name in ("ELEC", "Y_ACT"):
        if not hasattr(techlib.tech.rules, name):
            return _skipped(f"tech module {techlib.tech.__name__} has no rules.{name} (electrical data the check needs)")
    import e1_currents as e1mod
    try:
        sim, exe, cfg, backend = e1mod.clipgen_simulator(params["source"])
    except ValueError as e:
        return _skipped(f"no simulator: {e}")
    if not exe:
        return _skipped(f"simulator {sim} (CLIPGen backend {backend!r}) not found")
    try:
        e1mod.model_includes(params["source"])
    except ValueError as e:
        return _skipped(f"no device models: {e}")
    try:   # VDD from the CLIPGen run unless given; L as the tech module draws it
        vdd, l_nm = e1mod.operating_point(params["source"], vdd, techlib.tech.devices["nmos"]["l_nm"])
        rate = e1mod.data_rate(params["source"])
    except ValueError as e:
        return _skipped(f"no operating point: {e}")
    d = os.path.join(out, "electrical")
    os.makedirs(d, exist_ok=True)
    d = os.path.abspath(d)
    logp = os.path.join(d, "electrical.log")
    open(logp, "w").close()
    rc = _spawn([os.path.join(HERE, "electrical", "e1_currents.py"), "--netlist", os.path.abspath(params["source"]),
                 "--tag", "chain", "--out", d, "--sizes", os.path.abspath(os.path.join(out, "sizes.json")),
                 "--vdd", str(vdd), "--l-nm", str(l_nm), "--rate-gbps", str(rate)], logp)
    if rc:
        return {"status": "error", "reason": f"current simulation failed (see {logp})"}
    e1 = json.load(open(os.path.join(d, "currents_toggle.json")))
    sizes = json.load(open(os.path.join(out, "sizes.json")))
    big = max(sizes["stages"], key=lambda s_: s_["nf"])
    rc = _spawn([os.path.join(HERE, "electrical", "e3_gatecap.py"), "--clipgen", os.path.abspath(params["source"]),
                 "--wn-finger", str(big["nmos"]["w_finger_nm"]), "--wp-finger", str(big["pmos"]["w_finger_nm"]),
                 "--vdd", str(vdd), "--l-nm", str(l_nm), "--out", os.path.join(d, "gatecap")], logp)
    if rc:
        return {"status": "error", "reason": f"gate capacitance simulation failed (see {logp})"}
    c_in = json.load(open(os.path.join(d, "gatecap", "gatecap.json")))["c_in_ff_per_um"]

    import e3_model as m
    r_f, rw = m.driver_resistance(chain.stages, e1, c_in)
    nets, caveats, not_modelled = [], [], []
    for st in chain.stages:
        k = st["stage"]
        n_est = 4 * sum(pc["nf"] for pc in m.pieces(chain) if pc["stage"] in (k, k + 1))
        if n_est > MAX_SIGNAL_NODES:
            nets.append({"stage": k, "net": st["out"], "nf": st["nf"], "pass": None, "not_modelled": True})
            not_modelled.append(k)
            continue
        net, dfall, drise, gates, pin = m.signal_net(chain, k, c_in, r_f[k])
        row = {"stage": k, "net": st["out"], "nf": st["nf"]}
        if gates:
            c_tot = sum(net.C.values())
            ratio = 0.0
            for drv in (dfall, drise):
                mm = m.first_moment(net, drv)
                r_par = 1.0 / sum(1.0 / v for v in drv.values())
                ratio = max(ratio, (max(mm[g] for g in gates) - r_par * c_tot) / (r_par * c_tot))
            row.update(wiring_delay_fraction=round(float(ratio), 4), wiring_delay_ok=bool(ratio <= LIMIT))
            sinks = gates
        elif pin is not None:
            rw_, rd = 0.0, 0.0
            for drv in (dfall, drise):
                mm = m.first_moment(net, drv, {pin: 1.0})
                r_par = 1.0 / sum(1.0 / v for v in drv.values())
                rw_, rd = max(rw_, mm[pin] - r_par), max(rd, r_par)
            row.update(out_wiring_ohm=round(float(rw_), 4), out_wiring_limit_ohm=round(LIMIT * rd, 4),
                       wiring_delay_ok=bool(rw_ <= LIMIT * rd))
            sinks = [pin]
            net.C[pin] = 1.0
        else:
            continue
        cur = e1["stages"][k - 1]
        i_rms, i_pk = cur["out"]["rms_a"] / math.sqrt(2), cur["out"]["peak_a"]
        em_fix, em_tpl = 0.0, 0.0
        for drv in (dfall, drise):
            for a, b, iu, kind in m.signal_em(net, drv, sinks, 1.0):
                rr = m.em_ratio(kind, iu * i_rms, iu * i_pk)
                if rr is None:
                    continue
                if kind[0] == "drain":
                    em_tpl = max(em_tpl, rr)
                else:
                    em_fix = max(em_fix, rr)
        row.update(em_wiring_ratio=round(em_fix, 2), em_template_ratio=round(em_tpl, 2))
        nets.append(row)
    n_power = (chain.plan["n_rows"] + 1) * chain.plan["capacity_cols"] * 3
    if n_power > MAX_POWER_NODES:
        power = None
        not_modelled.append("power")
    else:
        pw = m.analyse_power(chain, e1, vdd=vdd, sized="drawn" if hasattr(chain, "power_info") else None)
        power = {k: {f: (float(v[f]) if isinstance(v[f], (int, float)) or hasattr(v[f], "item") else v[f])
                     for f in ("static_pct", "dynamic_pct", "em_worst_ratio", "em_worst_where")} for k, v in pw.items()}

    slow = [n for n in nets if n.get("wiring_delay_ok") is False]
    if slow:
        worst = max(slow, key=lambda n: n.get("wiring_delay_fraction", 0)
                    or n.get("out_wiring_ohm", 0) / max(n.get("out_wiring_limit_ohm", 1e-9), 1e-9))
        caveats.append(f"wiring delay over its limit in stage(s) {[n['stage'] for n in slow]}"
                       + (f"; worst: stage {worst['stage']}, wiring adds {worst['wiring_delay_fraction']:.0%} to the driver's "
                          f"delay (limit {LIMIT:.0%})" if "wiring_delay_fraction" in worst else
                          f"; output wiring {worst['out_wiring_ohm']} ohm (limit {worst['out_wiring_limit_ohm']} ohm)"))
    if power:
        for k, v in power.items():
            if v["static_pct"] > IR_STATIC_PCT:
                caveats.append(f"{k.upper()} static IR drop {v['static_pct']:.3f}% > {IR_STATIC_PCT}%")
            if v["dynamic_pct"] > IR_DYNAMIC_PCT:
                caveats.append(f"{k.upper()} dynamic IR drop {v['dynamic_pct']:.3f}% > {IR_DYNAMIC_PCT}%")
        em_p = max(v["em_worst_ratio"] for v in power.values())
        if em_p > 1:
            caveats.append(f"power EM {em_p:.1f}x the assumed limit (worst in {max(power.values(), key=lambda v: v['em_worst_ratio'])['em_worst_where']})")
    em_w = max([n.get("em_wiring_ratio", 0) for n in nets] or [0])
    em_t = max([n.get("em_template_ratio", 0) for n in nets] or [0])
    if em_w > 1:
        caveats.append(f"signal wiring EM {em_w:.1f}x the assumed limit")
    if em_t > 1:
        caveats.append(f"drain-column EM {em_t:.1f}x its limit (template: "
                       + ("drain via ladders)" if getattr(chain, "ladder", False) else "one via1 per drain column)"))
    if not_modelled:
        caveats.append(f"not modelled (too large for the model): {not_modelled}")
    res = {"status": "pass" if not caveats else "caveat", "caveats": caveats, "simulator": sim,
           "clipgen_backend": backend, "operating_point": {"vdd_v": e1["vdd_v"], "rate_gbps": e1["rate_gbps"],
                                                           "pattern": e1["pattern"], "temp_c_em": 105},
           "em_limits": (getattr(techlib.tech.rules.ELEC, "SOURCE", None) or {}).get("EM", "source not given"), "c_in_ff_per_um": c_in, "nets": nets, "power": power}
    json.dump(res, open(os.path.join(d, "electrical.json"), "w"), indent=1)
    say(res["status"], "; ".join(caveats) if caveats else "all checks pass")
    return res


def main():
    """Standalone: python electrical/quality.py --params <params.json> --out <the chain's output folder>
    (re-places the chain in-process as generate() does, without drawing files, then checks it)."""
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--params", required=True)
    ap.add_argument("--out", required=True, help="the chain's output folder (with sizes.json)")
    a = ap.parse_args()
    import e3_model as m
    params = json.load(open(a.params))
    ch = m.build_layout(a.params, signal_taps=os.environ.get("CHAIN_SIGNAL_TAPS", "1") != "0",
                        ladder=os.environ.get("CHAIN_LADDERS", "1") != "0")   # same defaults/switches as chain_gen
    res = check(ch, params, a.out)
    vj = os.path.join(a.out, "verify", "verify.json")
    if os.path.exists(vj):
        v = json.load(open(vj))
        v["electrical"] = {k: res.get(k) for k in ("status", "reason", "caveats")}
        json.dump(v, open(vj, "w"), indent=1)
    print(json.dumps({k: res.get(k) for k in ("status", "reason", "caveats")}, indent=1))


if __name__ == "__main__":
    main()
