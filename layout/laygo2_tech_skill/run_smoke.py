"""Smoke-test a verifier config: DRC on a one-shape GDS (see verify/smoke.py).

    python run_smoke.py verifier.yaml [--out smoke.json]

Prints OK or NOT OK with the reasons and the run folder (it holds smoke.gds, top cell "smoke").
Exit status 0 when OK.
"""

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from verify.smoke import smoke  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("config", help="verifier config (verifier.yaml)")
    ap.add_argument("--out", default=None, help="write the result as JSON")
    a = ap.parse_args()
    s = smoke(a.config)
    print(f"Smoke {a.config}: {'OK' if s['ok'] else 'NOT OK'} (status {s['status']}, rulechecks {s['rulechecks']})")
    for e in s["errors"][:5]:
        print(f"    {e}")
    print(f"Run folder: {s['run']}")
    if a.out:
        Path(a.out).write_text(json.dumps(s, indent=2) + "\n")
    return 0 if s["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
