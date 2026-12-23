# Chain generator smoke test and use

## Smoke test

The chain generator (`<GENERATOR>`, the folder with `chain_gen.py`) picks its tech module by name
(`--tech`) and verifies through this skill's verifier layer (`--verifier-config`). Make the module importable
by putting `<OUT>/modules` on `PYTHONPATH`, then draw the 4-stage reference chain:

```
cd <GENERATOR>
PYTHONPATH=<OUT>/modules python chain_gen.py --tech laygo2_tech_<pdk> \
    --wn 400,1600,6400,25600 --wp 600,2400,9600,38400 --cellname tx4_<pdk> \
    --verifier-config <OUT>/verifier.yaml --out <OUT>/runs/smoke/tx4
```
Then the same chain in three rows (add `--max-row-um 2.5 --cellname tx4_rows_<pdk>` and `--out
<OUT>/runs/smoke/tx4_rows`), which adds row-to-row links, shared rails and a split stage.
Widths are rounded to the module's grid and must be at least its `W_MIN`; for a PDK whose narrowest
finger is wider than 400 nm, scale all widths up. Expected for both: `DRC pass, LVS match`. The chain generator's
own suites (`test_matrix.py`, `test_chain.py`) can be run on the module the same way for more coverage;
some of their cases are sized for FreePDK45 and are correctly refused by the planner on other PDKs.

A failure here that the sweep did not show is in the chain generator's wiring (its power grid and signal
taps are not in the sweep): STOP and report the rule, the case and the shapes involved. You may try the
generator's documented options (for example `--power-style legacy`) to narrow it down and offer a working
setting, but report the default's failure; never edit the generator.

## Use the module

CLIPGen does not call the chain generator itself yet. Tell the user how to draw with the new module: these
three settings, then the generator's commands (its README, "Quick start"):

```
export PYTHONPATH=<OUT>/modules${PYTHONPATH:+:$PYTHONPATH}
export LAYGO2_TECH=laygo2_tech_<pdk>
export LAYGO2_VERIFIER_CONFIG=<OUT>/verifier.yaml
```
Put the real paths in the report, and remind the user that `<OUT>` holds PDK data and stays out of git.
