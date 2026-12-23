"""Run the negative controls for a verifier config (see verify/controls.py).

    python run_controls.py verifier.controls.yaml
    python run_controls.py <controls.yaml> --only baseline drc_narrow

Writes runs/controls/<controls name>/controls.json. Exit status 0 only when every
control gives its expected result.
"""

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from verify.controls import run_controls  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("controls")
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    name = Path(a.controls).name.replace(".controls.yaml", "").replace(".yaml", "")
    out = Path(a.out) if a.out else HERE / "runs" / "controls" / name
    rows, wrong = run_controls(a.controls, out, a.only)
    print(f"{'control':20s} {'DRC':6s} {'LVS':6s} {'ok':4s} description")
    for r in rows:
        print(f"{r['control']:20s} {r['got']['drc']:6s} {r['got']['lvs']:6s} {'yes' if r['ok'] else 'NO':4s} "
              f"{r['description']}" + (f"  [{r['note']}]" if r["note"] else ""))
        if not r["ok"]:
            for k, errs in r["errors"].items():
                for e in errs[:4]:
                    print(f"      {k}: {e}")
    (out / "controls.json").write_text(json.dumps(rows, indent=2, default=str) + "\n")
    print("all controls as expected" if not wrong else f"{wrong} control(s) NOT as expected")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
