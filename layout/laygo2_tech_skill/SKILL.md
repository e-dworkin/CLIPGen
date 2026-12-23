---
name: build-laygo2-tech
description: Build the laygo2 technology module CLIPGen's layout generation needs, from the user's PDK and verification tools. Use when a CLIPGen user asks to set up layout generation for their PDK ("execute the skill"). Planar bulk CMOS PDKs only.
---

# Build a laygo2 technology module for a new PDK

Paths are relative to this skill's folder (`<SKILL>`). The chain generator lives in `<GENERATOR>`: the
folder with `chain_gen.py` and `regress.sh`. `<OUT>` is where this run writes everything: by default
`<SKILL>/local/<pdk>/`, which git ignores. Use another folder only if the user asks, and keep it out of git.

## What this produces

A Python package `laygo2_tech_<pdk>` for CLIPGen's chain generator, built from the user's PDK, plus the
evidence that it works on the user's machine:

- `<OUT>/verifier.yaml`: how this machine runs DRC/LVS for this PDK (tool, decks, license).
- `<OUT>/<pdk>.facts.yaml`: every rule value the builder needs, each cited to the deck line that checks it.
- `<OUT>/modules/laygo2_tech_<pdk>/`: the module (with `derivation.txt` explaining every value).
- `<OUT>/runs/`: the sweep and the chain-generator smoke test, all DRC clean and LVS correct.
- A report to the user (template at the end).

Success means: the facts validate, the module's sweep is clean, and a chain drawn by the chain generator
with the module is DRC clean and LVS correct with exact widths, on the user's own DRC/LVS tool.

FreePDK45: a ready module ships in `<SKILL>/../tech_modules/laygo2_tech_freepdk45` (built from the example
facts). Tell the user and ask whether to use it or build a new one. To use it, do steps 1, 3, 6 and 7 only,
with `<SKILL>/../tech_modules` wherever the steps say `<OUT>/modules`.

## Rules for the whole run

- Never edit PDK files, the builder, the verifier code or the chain generator. If a step needs code
  changed, stop and report (see "When to stop").
- A check passed only if its `verify.json` says `"status": "pass"`. Never report a pass from a tool's exit
  status, its log, or a zero count alone (see `references/pitfalls.md`).
- Use the value the deck CHECKS when its description says something else; record the description as
  `documented`. Do not bring such harmless differences to the user.
- Waive a DRC rule only if it is whole-die (density / coverage) and say so in the report.
- Every number in the facts file must come from a cited line, a tool run, or an explicit `absent` /
  `assumption` source. Never type a rule value from memory.
- Write all output under `<OUT>`; keep license values out of any file that is not local (`env_file`).
- Keep every helper script you write (for example one that writes the facts file) in `<OUT>/work/`, not in a
  temporary folder, so the facts file and the module can be audited and regenerated later.
- Never commit or publish anything under `<OUT>`: the facts file, the module and `verifier.yaml` hold the PDK's
  design rules and paths, and for most PDKs those are under a license or NDA. If `<OUT>` is inside a git checkout,
  check that git ignores it (`git check-ignore <OUT>`) before writing to it; in a copy without `.git`, check that
  the nearest `.gitignore` lists it.

## Steps

Do them in order; each ends with a check. Do not start a step before the previous check passes.

### 1. Environment

Python 3.9 or newer with the generator's pinned packages: `pip install -r <GENERATOR>/requirements.txt`
(it installs laygo2 from GitHub at the tested commit; do not use the PyPI laygo2, which differs; on newer
Pythons pip compiles gdspy, which needs a C compiler). Check with `python -c "import laygo2, gdspy, yaml"`.
Find the PDK root(s) and the user's CLIPGen PDK config (`configs/<node>.json`: `transistor.nmos_name`,
`pmos_name`, `l_um`). If CLIPGen has no config for this PDK, take the core devices from the LVS deck's device
definitions (standard Vt, thin oxide unless the user says otherwise) and tell the user which you chose. Ask the
user for anything else you cannot find.
Check: the import works; the PDK root and the device names and gate length are known.

### 2. Is the PDK inside the supported envelope?

Read `references/envelope.md` and check the PDK's decks and layer list for every feature in its
"Not supported" table.
Check: none found. If one is found, stop and report it; the builder cannot handle it.

### 3. Verifier

Follow `references/verifier_setup.md`:
1. Find out which DRC/LVS tools the user has and how they load them (PATH, environment modules, a setup
   script; ask if unsure), and where the PDK's DRC and LVS decks are.
2. Choose the branch: a tool that runs, has a license, AND for which the PDK ships a deck (sign-off deck
   first). If the PDK ships several decks (process options, metal stacks), ask the user which one.
3. Write `<OUT>/verifier.yaml` from `references/verifier_templates/<tool>.yaml`.
4. `python run_smoke.py <OUT>/verifier.yaml` must say OK.
5. Look for a known-good layout the PDK ships (standard cells with GDS and CDL, device pcells, example
   cells; see the guide). If you find one, write `<OUT>/verifier.controls.yaml` from the template and run
   `python run_controls.py <OUT>/verifier.controls.yaml --out <OUT>/runs/controls`. If you find none, run
   only the error controls on the smoke test's one-shape GDS (`--only err_truncated_gds err_missing_deck
   err_garbage_deck err_no_license`; see the guide) and say "verifier not baseline-proven" in the report.
Check: smoke OK; every control run gives its expected result.

### 4. Facts

Follow `references/facts_guide.md`, starting from `examples/freepdk45.facts.yaml` if present (otherwise from
`facts/roles.yaml` alone):
1. Find each rule in the deck (`grep -n` its name or words, then read its block).
2. Fill every required role of `facts/roles.yaml` (and the optional ones the PDK has; the electrical group only
   if the user has CLIPGen runs for this PDK, see the guide) in `<OUT>/<pdk>.facts.yaml`, citing the line that
   CHECKS each value.
3. `python facts/validate.py <OUT>/<pdk>.facts.yaml` until it reports no errors.
4. Resolve the "Review" items: an assumption you can back with a tool run, or a concern the user must
   decide. Bring the user only items that are not harmless.
Check: no errors; every remaining review item is in the report.

### 5. Build and sweep

Follow `references/build_and_sweep.md`:
1. `python builder/build_module.py <OUT>/<pdk>.facts.yaml --name laygo2_tech_<pdk> --out <OUT>/modules`
2. Read `<OUT>/modules/laygo2_tech_<pdk>/derivation.txt`; note the design choices it lists, the tallest-row
   policy, and whether ELEC (electrical data) was written or which facts it lacks.
3. `python builder/sweep.py --module-dir <OUT>/modules --module laygo2_tech_<pdk> --verifier <OUT>/verifier.yaml --out <OUT>/runs/sweep`
Check: "all cases clean". If a case fails, diagnose it with the guide's table; a missing or wrong fact is
fixed in the facts file and the build repeated; anything else is a stop.

### 6. Chain generator smoke test

Follow `references/integrate.md`: draw the 4-stage reference chain, in one row and in three rows, with the
chain generator's defaults, the new module and the new verifier config. The sweep checks the module's templates
only; this is the first test of the generator's power grid and signal wiring. Then give the user the settings
that use the module (same file).
Check: "DRC pass, LVS match" for both chains, with exact widths.

### 7. Report

Use the template below. Include every assumption, choice, waiver and open item.

## When to stop and ask the user

- No verifier branch is usable (no tool + license + deck combination), or the license fails. Before asking
  for a license setting, ask how the user starts these tools (a `module load`, a setup script) and read that.
- The PDK is outside the envelope (step 2).
- Several decks or process options exist and the choice is the user's.
- A review item is not harmless (step 4), e.g. a rule that checks nothing where no checked value exists.
- The sweep or the smoke test fails for a reason that is not a fact in the facts file: an unmodeled rule
  kind, a template that cannot satisfy a rule, or a failure in the chain generator's own wiring. Report the
  failing rule, the case, and your diagnosis; do not change code.
- Anything would require editing the PDK, the builder, the verifier or the chain generator.

## Report template

```
PDK: <name>, root <path>, deck(s) <paths>
Verifier: <tool> <version>, config <OUT>/verifier.yaml, smoke OK
Baseline: <known-good layout used, or "verifier not baseline-proven"> ; controls <n>/<n> as expected
Facts: <n> facts, <n>/<n> required roles; review items: <list or none>; assumptions: <list>
Module: laygo2_tech_<pdk>: PITCH <> nm, W_MIN <>, rows <H_MIN>..<H_MAX>, STRAP_W <> (<policy>)
Design choices: rails for <n> via1 rows; tallest row = <two finger_h_max fingers | k x lowest>; others from derivation.txt
Electrical: ELEC <written | not written: missing facts>; assumed values: <list>
Waivers: <rules and why, or none>
Sweep: <n>/<n> clean ; smoke chain: DRC <>, LVS <>, widths <>
Use it: PYTHONPATH=<OUT>/modules, LAYGO2_TECH=laygo2_tech_<pdk>, LAYGO2_VERIFIER_CONFIG=<OUT>/verifier.yaml (keep <OUT> out of git)
Open items for the user: <list>
```
