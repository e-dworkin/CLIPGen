"""DRC/LVS on a layout with whichever backend a verifier config names.

    python run_verify.py --config verifier.yaml --gds inv.gds --netlist inv.cdl
    python run_verify.py --config ... --gds inv.gds --only drc

Writes verify.json in the output folder. Exit status: 0 every check passed,
1 a check found errors, 2 a check could not run (never reported as a pass).
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from verify import exit_code, verify  # noqa: E402


def summary_lines(res):
    lines = []
    for check in ("drc", "lvs"):
        r = res.get(check)
        if not r:
            continue
        if check == "drc" and "violations" in r:
            lines.append(f"DRC {r['status']}: {r['violations']} results, {r['rulechecks']} rulechecks")
            lines += [f"  {rule}: {n}" for rule, n in list(r.get("failing", {}).items())[:20]]
        elif check == "lvs" and "result" in r:
            lines.append(f"LVS {r['status']}: {r['result']}")
        else:
            lines.append(f"{check.upper()} {r['status']}: did not run")
        lines += [f"  {check}: {e}" for e in r.get("errors", [])]
    lines += [f"  {e}" for e in res.get("errors", [])]
    lines.append(f"overall {res['status']}  ({res.get('verify_json')})")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True, help="verifier config (YAML)")
    ap.add_argument("--gds", required=True)
    ap.add_argument("--netlist", default=None, help="CDL/SPICE source netlist (needed for LVS)")
    ap.add_argument("--top", default=None, help="top cell (default: GDS file name)")
    ap.add_argument("--subckt", default=None, help="top subckt in the netlist (default: top cell)")
    ap.add_argument("--only", choices=["drc", "lvs"], default=None)
    ap.add_argument("--out", default=None, help="output folder")
    a = ap.parse_args()
    only = a.only or (None if a.netlist else "drc")
    res = verify(a.config, a.gds, a.netlist, a.top, a.subckt, only, a.out)
    print("\n".join(summary_lines(res)))
    return exit_code(res)


if __name__ == "__main__":
    sys.exit(main())
