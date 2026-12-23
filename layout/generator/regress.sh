#!/bin/bash
# Regression runner. Runs the suites on a FROZEN COPY of the code, so edits made while it runs do not leak into it,
# and each run keeps its own outputs.
#
#   ./regress.sh quick [label] [options]   ~5 min: template sweep, test_chain, 12 matrix cases, 7 CLIPGen designs
#   ./regress.sh full  [label] [options]   ~35 min: template sweep, test_chain, all 75 matrix cases, all 35 CLIPGen
#   add --detach to run detached (survives a closed session); it prints where to look
#
# Options (each falls back to its environment variable; the tech module and verifier config are required):
#   --tech laygo2_tech_<pdk>          (LAYGO2_TECH)
#   --module-path <folder>            the folder that contains the module (prepended to PYTHONPATH)
#   --verifier-config <verifier.yaml> (LAYGO2_VERIFIER_CONFIG)
# Python: LAYGO2_VENV (a venv folder) if set, else the python on PATH (activate your environment first).
# test_clipgen runs only when the module's device models are the CLIPGen test designs' (FreePDK45 netlists);
# otherwise it is skipped and the summary says so.
# Extra environment for every suite can be given too, e.g. CHAIN_LADDERS=0 ./regress.sh quick ...
#
# Each run: out/runs/<date>_<time>_<tier>[_label]/ with code/ (the snapshot; the suites write their outputs under
# code/out/), SUMMARY.txt (one line per suite, then "RESULT: CLEAN" or "RESULT: NOT CLEAN") and the suite logs.
# out/runs/latest_quick and out/runs/latest_full point at the newest run of each tier.
# Use quick while iterating; full once per milestone, before a change becomes the default.

set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ALL_ARGS=("$@")
tier="${1:-}"; shift || true
label=""; detach=""; tech=""; modpath=""; vcfg=""
while [ $# -gt 0 ]; do
  case "$1" in
    --detach) detach="--detach" ;;
    --tech) tech="$2"; shift ;;
    --module-path) modpath="$(cd "$2" && pwd)"; shift ;;
    --verifier-config) vcfg="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"; shift ;;
    -*) echo "unknown option $1"; exit 2 ;;
    *) label="$1" ;;
  esac
  shift
done
case "$tier" in quick|full) ;; *) sed -n '2,18p' "$0"; exit 2 ;; esac
tech="${tech:-${LAYGO2_TECH:-}}"; vcfg="${vcfg:-${LAYGO2_VERIFIER_CONFIG:-}}"
[ -n "$tech" ] || { echo "error: no tech module: pass --tech laygo2_tech_<pdk> or set LAYGO2_TECH" >&2; exit 2; }
[ -n "$vcfg" ] || { echo "error: no verifier config: pass --verifier-config <verifier.yaml> or set LAYGO2_VERIFIER_CONFIG" >&2; exit 2; }
[ -f "$vcfg" ] || { echo "error: verifier config $vcfg not found" >&2; exit 2; }
vcfg="$(cd "$(dirname "$vcfg")" && pwd)/$(basename "$vcfg")"   # absolute: the suites run inside the snapshot

if [ "$detach" = "--detach" ]; then
  log="$HERE/out/runs/detached_$(date +%Y%m%d_%H%M%S).log"
  mkdir -p "$HERE/out/runs"
  args=(); for a in "${ALL_ARGS[@]}"; do [ "$a" != "--detach" ] && args+=("$a"); done
  setsid nohup "$0" "${args[@]}" > "$log" 2>&1 < /dev/null &
  sleep 2
  echo "started detached ($tier): run folder named in $log; summary in out/runs/latest_$tier/SUMMARY.txt"
  exit 0
fi

# Representative cases for the quick tier.
QUICK_MATRIX="tx4_h840 tx4_h1555 w90_stages tx4_nf_mixed ratio_high row_one_too_long three_plus_pieces mixed_split
              tx4_min_lane tx8_lane_20um ratio_impossible row_under_7"
QUICK_CLIPGEN="rx_co_opt_000 rx_co_opt_002 tx_link_library tx_co_opt_011 tx_co_opt_004 tx_co_opt_009 tx_co_opt_014"

run="$HERE/out/runs/$(date +%Y%m%d_%H%M%S)_${tier}${label:+_$label}"
mkdir -p "$run/code"
echo "run folder: $run"
# The snapshot: generator, electrical check, suites and their inputs, and any laygo2_tech_* module kept in this
# folder (not out/).
cp "$HERE"/*.py "$run/code/"
for d in "$HERE"/laygo2_tech_* "$HERE"/electrical "$HERE"/test_data "$HERE"/params; do
  [ -d "$d" ] || continue
  rsync -a --exclude '__pycache__' --exclude 'out' "$d" "$run/code/"
done

# The Python environment: LAYGO2_VENV if set, else the python on PATH.
if [ -n "${LAYGO2_VENV:-}" ]; then
  [ -f "$LAYGO2_VENV/bin/activate" ] || { echo "error: LAYGO2_VENV=$LAYGO2_VENV has no bin/activate" >&2; exit 2; }
  source "$LAYGO2_VENV/bin/activate"
fi
export OPENBLAS_NUM_THREADS=4
export LAYGO2_TECH="$tech" LAYGO2_VERIFIER_CONFIG="$vcfg"
[ -n "$modpath" ] && export PYTHONPATH="$modpath${PYTHONPATH:+:$PYTHONPATH}"
export LAYGO2_TECH_SKILL="${LAYGO2_TECH_SKILL:-$(cd "$HERE/.." && pwd)/laygo2_tech_skill}"   # verifier configs (the
                                       # verifier looks next to its own folder by default, which is inside the snapshot)
cd "$run/code"
S="$run/SUMMARY.txt"
echo "start $(date +%H:%M:%S) ($tier${label:+, $label}, $(hostname -s)); code snapshot of $HERE" > "$S"
echo "tech $LAYGO2_TECH${modpath:+ from $modpath}; verifier $LAYGO2_VERIFIER_CONFIG$(env | grep -E '^CHAIN_' | tr '\n' ' ' | sed 's/^/; /')" >> "$S"
fail=0
suite() {   # name, then the command
  local name=$1; shift
  local s=$(date +%s)
  "$@" > "$run/$name.log" 2>&1
  local rc=$?
  [ $rc -ne 0 ] && fail=1
  echo "$name exit $rc in $(( ($(date +%s) - s) / 60 )) min; $(tail -1 "$run/$name.log")" >> "$S"
}
suite test_inv_sweep python test_inv_sweep.py
suite test_chain python test_chain.py
clipgen=1
python test_clipgen.py --check-models > "$run/test_clipgen_models.log" 2>&1 || clipgen=0
if [ "$tier" = quick ]; then
  suite test_matrix python test_matrix.py --random 0 --only $QUICK_MATRIX
  [ $clipgen = 1 ] && suite test_clipgen python test_clipgen.py --only $QUICK_CLIPGEN
else
  suite test_matrix python test_matrix.py
  [ $clipgen = 1 ] && suite test_clipgen python test_clipgen.py
fi
[ $clipgen = 0 ] && tail -1 "$run/test_clipgen_models.log" >> "$S"
echo "done $(date +%H:%M:%S)" >> "$S"
[ $fail -eq 0 ] && echo "RESULT: CLEAN" >> "$S" || echo "RESULT: NOT CLEAN" >> "$S"
ln -sfn "$run" "$HERE/out/runs/latest_$tier"
cat "$S"
exit $fail
