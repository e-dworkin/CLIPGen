# Verifier setup

The verifier layer runs DRC and LVS with whatever tool the machine has; everything after this step only
calls `run_verify.py` / `verify()` with `verifier.yaml`, so it never depends on the tool.

## 1. Find the tools and decks

- Tools: the user's shell may already have them on PATH, or they come from an environment module or a site
  setup script; ask the user if it is not clear. Confirm each one with its version output, which must name
  the tool (`calibre -version`, `pegasus -version`, `pvs -version`, `klayout -b -v`): on Linux, `pvs` can
  also be LVM's command.
- Decks: look in the PDK folder (and ask the user which deck is the sign-off one). Classify each by language
  (SVRF, PVL, KLayout Ruby/Python, Assura) and purpose (DRC, LVS, antenna, fill, density); ignore files
  that only other decks include.

## 2. Choose the branch

A branch is usable only if all three hold:
1. the tool runs (step 1 confirmed it);
2. a license is available (the smoke test, step 4, proves it);
3. the PDK ships DRC and LVS decks in that tool's language (svrf = Calibre, pvl = Pegasus or PVS,
   klayout = KLayout). Assura decks are not supported.

Preference: the PDK's sign-off deck; then Calibre, Pegasus, PVS, KLayout. If Pegasus fails its license,
try PVS with the same PVL decks (`pitfalls.md`, license versions).

## 3. Write `verifier.yaml`

Copy `references/verifier_templates/<tool>.yaml` to `<OUT>/verifier.yaml` and fill the placeholders:
- `exe`: the path the user's environment gives (keep symlinks; do not resolve them).
- `gds_precision_m`: the deck's database unit (SVRF `PRECISION`, PVL `input_scale`; 2000 per um =
  5.0e-10). PVS rejects a coarser GDS ("Incorrect GDS file").
- decks and any `#DEFINE` switches the deck needs (read its header).
- license: variables the tool needs that the shell does not set go in an `env_file` (KEY=VALUE lines, mode
  600), named by `env_file:` in `verifier.yaml`, never in `verifier.yaml` itself. Sites usually set them in a
  `module load` file or a setup script that users source before starting Virtuoso: if the shell has none, ask
  the user how they start the tools and read that file. Do not print license values in your messages.
- KLayout: map the deck's `-rd` variables (read the deck header or its runner script, e.g. a
  `run_lvs.py` next to the deck); waive only whole-die density rules, by name, with a comment.

## 4. Smoke test

```
python run_smoke.py <OUT>/verifier.yaml
```
Run it in the shell the user works in, after their usual `module load` or setup script: site modules can set
variables that break the tool (see `pitfalls.md`, `unset_env`), and the generator will run in that shell too.
Must print `OK` (a DRC "fail" on the one-shape test layout still counts: the tool ran). `NOT OK` shows
the reason (license, deck syntax, GDS unit, missing file).

## 5. Known-good layout and controls

Look for a layout the PDK itself ships, with its netlist:
- standard-cell libraries: `libs.ref/*/gds/*.gds` with `cdl/` or `spice/` (open_pdks layout), or a
  vendor stdcell kit;
- device or example cells in GDS;
- pcells in a Virtuoso library (only if Virtuoso batch is available; see "Reference cell from pcells" below).
A lone standard cell may not be LVS-clean by itself (no well taps); add the library's tie/tap cell.

If you find one, copy `references/verifier_templates/controls.yaml` to `<OUT>/verifier.controls.yaml`,
fill it (a metal1 layer with a width below its minimum; two ports that topology can tell apart, not
source/drain of one device), and run `python run_controls.py <OUT>/verifier.controls.yaml --out
<OUT>/runs/controls`. Every control must give its expected result.

Layout the chain generator drew is never a baseline, even after it passes: the controls exist to prove the
verifier can judge that output, so using it would be circular. If the PDK's own layout fails for a reason you
cannot fix (another GDS precision or layer map), treat it as none found.

If you find none, run only the error controls. They need some GDS and netlist, but not a clean one: use the
smoke test's layout.
1. `python run_smoke.py <OUT>/verifier.yaml`; the run folder it prints holds `smoke.gds` (top cell `smoke`).
2. Write a stub netlist `<OUT>/smoke.cdl`: `.subckt smoke` / `.ends`.
3. Fill the controls template with that GDS, netlist and `top: smoke`, then
   `python run_controls.py <OUT>/verifier.controls.yaml --out <OUT>/runs/controls --only err_truncated_gds
   err_missing_deck err_garbage_deck err_no_license` (each must report `error`).
Report "verifier not baseline-proven", in those words, in the report's Baseline line and in your summary to the user.

### Reference cell from pcells

When the PDK ships no layout but has device pcells and Virtuoso runs in batch (`virtuoso -nograph -replay`):
- Make a scratch library in `<OUT>/work/` (its own `cds.lib` defining the PDK library and the scratch one) and
  bind it to the PDK's tech library (`techBindTechFile`).
- Place one NMOS and one PMOS pcell with their tap option on (pass the pcell's own parameters; see
  `pitfalls.md`), strap each gate, flatten, and put a label on every terminal's metal, on the layer and
  texttype the LVS deck reads text from. Write the matching CDL.
- Stream out with the deck's database unit (`strmout -dbuPerUU 2000` for `input_scale 2000`). Check the unit in
  the GDS UNITS record, not with gdspy, which always reports 1e-9.
- If the cell fails a rule the pcell does not meet alone (e.g. minimum metal area on a one-finger gate pad), add
  the smallest shape that fixes it and say so in the report.
Use it as the baseline only once it is DRC clean and LVS correct.
