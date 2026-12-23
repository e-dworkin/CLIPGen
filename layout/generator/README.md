# laygo2 inverter chain generator

Draws CMOS inverter chains (CLIPGen's TX and RX drivers) with [laygo2](https://github.com/niftylab/laygo2).
You give it the stage sizes; it gives back a DRC-clean, LVS-correct layout (GDS, PNG, SKILL `.il`) and the
matching CDL netlist.

"Clean" means: DRC passes, LVS matches the generated netlist, and the extracted transistor widths equal the
requested widths rounded to the tech module's grid.

The generator is technology-independent. Everything about the PDK comes from a laygo2 technology module,
`laygo2_tech_<pdk>`, which the `laygo2_tech_skill` (next to this folder) builds from your PDK's rules and
DRC/LVS decks. Numbers below quoted for FreePDK45 are examples.

## Setup

- Python with the packages in `requirements.txt` (`pip install -r requirements.txt`; it installs laygo2 from
  its GitHub repository at the tested commit).
- A tech module for your PDK, on `PYTHONPATH` (its parent folder), chosen with `--tech laygo2_tech_<pdk>` or
  the `LAYGO2_TECH` environment variable. There is no default. For FreePDK45, `../tech_modules` holds a ready
  one, `laygo2_tech_freepdk45`.
- A verifier config (`verifier.yaml`: DRC/LVS tool, decks, license variables) written by the skill's setup
  step, passed with `--verifier-config` or `LAYGO2_VERIFIER_CONFIG` (required unless `--no-verify`).
  Verification runs through the skill's verifier layer (`verifier.py` loads it from `../laygo2_tech_skill`, or
  from `LAYGO2_TECH_SKILL`).
  License values belong in a local env file the config names, never in a committed file.
- `--no-verify` skips DRC/LVS (no tool or license needed).

Run the commands below from this folder:

```sh
export PYTHONPATH=<folder with laygo2_tech_<pdk>>
export LAYGO2_TECH=laygo2_tech_<pdk>
export LAYGO2_VERIFIER_CONFIG=<path>/verifier.yaml
```

## Quick start

```sh
# A chain from stage sizes (total W per stage, nm; any number of stages)
python chain_gen.py --wn 400,1600,6400,25600 --wp 600,2400,9600,38400 --cellname tx4

# The same, forced into one row, or into shorter rows
python chain_gen.py --wn ... --wp ... --rows 1
python chain_gen.py --wn ... --wp ... --max-row-um 20

# A chain from a CLIPGen run: export the parameters of one design point, then draw them
# (recommended_point.txt in the run folder names the recommended pareto_NNN; runs from older CLIPGen versions
#  keep the netlists in <run>/link_library/ instead)
python clipgen_export.py <CLIPGen>/results/<run>/pareto_NNN/tx/txip.scs            # -> out/params/tx_chain_<pdk>.json
python clipgen_export.py <CLIPGen>/results/<run>/pareto_NNN/rx/rxip.scs --subckt rx  # -> out/params/rx_chain_<pdk>.json
python chain_gen.py --params out/params/tx_chain_<pdk>.json

# A single inverter, or just the plan (no drawing)
python inv_gen.py --wn 1200 --wp 1800 --cellname inv_big --out out/inv_big
python sizing.py --wn 400,1600,6400,25600 --wp 600,2400,9600,38400
```

Output goes to `out/<cellname>/` (or `--out`):

| File | What it is |
|---|---|
| `<cell>.gds` | the layout (flat, one cell) |
| `<cell>.png` | a picture of it, drawn from the GDS (pin labels and a scale bar) |
| `<cell>.il` | the same layout as SKILL, for Virtuoso |
| `<cell>.cdl` | LVS source netlist, as drawn (total W per device) |
| `<cell>_templates.yaml` | outline and pins, for placing the cell in a larger laygo2 design |
| `sizes.json` | requested and drawn widths, fingers, and the row plan |
| `verify/verify.json` | DRC and LVS results (unless `--no-verify`) |
| `electrical/` | the electrical check, when it runs (see "Electrical check") |

### chain_gen.py options

| Option | Default | Meaning |
|---|---|---|
| `--wn`, `--wp` | | total NMOS/PMOS width per stage, nm, comma-separated |
| `--params` | | a `clipgen_export.py` parameters file instead of `--wn/--wp` |
| `--nf` | planned | fingers per stage |
| `--rows` | planned | at most this many rows; `1` draws a single row |
| `--max-row-um` | params file, else 58.14 | row length limit (the lane width) |
| `--max-row-height` | tech module `rules.H_MAX` | tallest row, nm |
| `--no-ladders` | ladders on | leave out the drain via ladders |
| `--no-signal-taps` | taps on | leave out the output taps, gate feeds and output buses |
| `--power-style` | `dense` | `dense`: the power grid described below; `legacy`: one metal4 strap per rail and minimum-width metal5 straps (for tech modules without via spacing rules) |
| `--strap-width`, `--power-pitch-um` | `rules.STRAP_W`, 10 | metal5 strap width and spacing per net, `legacy` power style only |
| `--no-electrical` | | skip the electrical check |
| `--tech` | `LAYGO2_TECH` (required) | tech module to draw with |
| `--verifier-config` | `LAYGO2_VERIFIER_CONFIG` (required unless `--no-verify`) | verifier config (tool, decks, license) |
| `--cellname`, `--libname`, `--out` | `chain`, `clipgen_layout`, `out/<cell>` | names and output folder |
| `--no-verify` | | skip DRC/LVS |

The same switches work as environment variables, for scripts and the test suites: `CHAIN_LADDERS=0`,
`CHAIN_SIGNAL_TAPS=0`, `CHAIN_POWER_STYLE=legacy`, `LAYGO2_TECH=<module>`, `LAYGO2_VERIFIER_CONFIG=<yaml>`.
`CHAIN_PNG=mpl` draws the PNG preview with laygo2's own matplotlib export instead of the fast one (slow on
large chains).

Ports: with `--wn/--wp` the ports are `IN`, `OUT`, `VDD`, `VSS` and the internal nets `out1`, `out2`, ...
With `--params` the CLIPGen net and port names are kept.

## How the layout is built

- **Sizing (exact widths).** Each stage's total width is drawn at the nearest grid step. When it does not
  divide evenly by the finger count, the last fingers are one grid step wider than the rest, so the total
  stays exact. L is the tech module's drawn gate length.
- **Template.** One `cmos` template: nf NMOS fingers under nf PMOS fingers, sharing one poly per gate and
  one gate row. Its height and gate-row position are parameters, so an NMOS and a PMOS finger share one
  height budget. The rails are wide enough for two rows of vias to the power grid where the rules allow.
- **Finger height.** If the tech module has `rules.FINGER_H_MAX`, no finger is taller, which keeps the
  resistance of the poly inside each finger small next to a stage's delay, and the tallest default row
  (`rules.H_MAX`) is the height two such fingers need. Without it there is no finger cap, and `rules.H_MAX` is
  5 x the lowest row (the builder's default). The FreePDK45 example's 1750 nm comes from our own device
  simulation; it is not a PDK rule.
- **Drain via ladders.** Each drain column has a column of via1 cuts along its metal1 strap (as many as the
  finger height allows) and a metal2 strip joining them to the drain bar, instead of a single via. This
  lowers the drain resistance and spreads the current over many cuts.
- **Row planning** (`sizing.plan_chain`). Rows are packed compactly, serpentine: even rows run left to
  right, odd rows right to left and flipped, sharing a rail with the row below. A stage may be split across
  rows (each piece at least 3 fingers). The planner tries every row height up to `rules.H_MAX` and every
  gate row, and keeps the plan with the smallest area. Each row then shrinks to the height its own fingers
  need.
- **Signals.** Metal3: within a row, a short jog at the gate row joins each stage's output to the next
  input; between rows, metal3 links at the lane edge join split stages and stage boundaries. For a stage
  whose load has more than 2 fingers, every drain column also gets an output tap (metal3) and every load
  gets gate feeds, joined by a metal4 bus per row (over the NMOS side for odd stages, the PMOS side for
  even ones). The OUT pin sits on the last stage's bus.
- **Power (dense, the default).** Along every metal1 rail: a metal2 strip, a metal3 strip (where no signal
  crosses) and a metal4 strip, joined to the rail by two rows of via1-via3 cuts. Metal5 straps every 2 um
  per net tie all rails of a net together; where a strap and a metal4 strip cross, a via4 array joins
  them (as many cuts as the PDK's multi-cut via rule asks for in wide metal). Each strap carries a VDD or VSS pin
  at both ends. Metal6 and up are free.
- **Dimensions** of the power grid, taps and buses come from the tech module's via sizes, via spacings,
  wide-metal spacing tables and multi-cut via rule, not from numbers in the generator.
- **Cells are flat** (one cell per chain).

### Limits and what is reported

- **Refused** (with a message saying why): a finger narrower than the module's minimum, a stage that cannot
  fit any row up to `H_MAX`, stages whose NMOS/PMOS ratios are too far apart to share one row, or a lane too
  short to split stages (under 7 columns).
- **Refused before drawing**, if the tech module lacks what a chosen feature needs: one message lists every
  missing item and the option that draws without it (`--no-ladders`, `--no-signal-taps`,
  `--power-style legacy`).
- **Reported, not refused:** a chain taller than its CLIPGen lane. `clipgen_export.py` records the lane's
  height budget from the run's `area.csv`; `chain_gen.py --params` prints a note when the chain goes past
  the pad band but stays within the bump pitch, and a WARNING when it goes past the bump pitch. The result
  is `lane_fit` in the summary.
- The row height cap is never stored in a params file: it comes from whichever tech module draws the chain,
  unless you pass `--max-row-height`.
- **Large stages.** The layout is aimed at final stages up to about 60 um of NMOS width (see `LIMITS.md`).
  Larger stages are drawn clean, but their wiring delay and current density grow beyond what this layout
  style is sized for; chains over several rows pass all of a large stage's current through the links
  between rows.

## Electrical check

With `--params` from a CLIPGen TX netlist, `chain_gen.py` also runs `electrical/quality.py`, unless
`--no-electrical`. It simulates the chain at CLIPGen's operating point (with Spectre, as CLIPGen does; ngspice
only for runs from older CLIPGen versions saved with `"backend": "charlib"`; the device models under its
`process.lib_path`; VDD and the bit rate from its `process.vdd` and `link.data_rate_Gbps`; the gate length the
tech module draws) and checks a resistor model of the drawn wiring:

- **wiring delay** per signal net: the delay the wiring adds must stay within 10% of the driving stage's own
  delay (last stage: the wiring resistance to OUT within 10% of the driver's);
- **IR drop** on VDD and VSS: static within 1% of VDD, dynamic within 5%;
- **electromigration** of every power and signal branch, against the tech module's limits (`rules.ELEC`;
  their source says whether they come from the PDK or are assumed).

It never refuses a design. Results: `electrical/electrical.json` and a one-line summary with any limits
exceeded. It is skipped, with the reason, without a CLIPGen operating point (a netlist inside a CLIPGen run
folder, which holds the run's `config.json` and `run.log`), without the tech module's electrical data, or
without the device models. The simulation uses FreePDK45-style model files and device names
(`models_<corner>/NMOS_VTG.inc`), so today it runs for FreePDK45 only. It is an estimate: check a real design with your own extraction and simulation.

## Viewing in Virtuoso

Stream a GDS in with XStream In (CIW: **File > Import > Stream**, or `strmin`):

```sh
strmin -library <lib> -strmFile out/tx4/tx4.gds -topCell tx4 -view layout \
    -attachTechFileOfLib <your PDK's tech library> -layerMap <your PDK's stream layer map> -logFile strmIn_tx4.log
```

Pin names are text labels, 0.1 um tall: `IN` on metal3, `OUT` on metal4 (on the last stage's bus; metal3
with `--no-signal-taps`), `VDD`/`VSS` on metal5.

## Tests

All take the tech module and verifier config from `LAYGO2_TECH` and `LAYGO2_VERIFIER_CONFIG`. Their heights
and widths are written against the tech module (`H_MIN`, `W_MIN`, `PITCH`, ...), so they keep their intent
with any module; a few matrix cases are sized for FreePDK45 and are correctly refused on other PDKs.

| Script | What it checks |
|---|---|
| `test_sizing.py` | planner rules on the CLIPGen test designs (no drawing) |
| `test_inv_sweep.py` | the cmos template: finger budgets, gate-row range, tall rows, stacked rows, refusals |
| `test_plan_drc.py` | planned single rows, DRC |
| `test_chain.py` | 13 chains (1 to many rows, params files), DRC/LVS, exact widths |
| `test_matrix.py` | 75 arbitrary chains (35 named + 40 random), incl. expected refusals |
| `test_clipgen.py` | every distinct CLIPGen TX/RX test design (35), DRC/LVS, widths, lane fit (FreePDK45 netlists: skipped, with a note, when the module's device models differ) |

Each suite prints one line per case and exits non-zero if any case is not as expected. Results go to
`out/<suite>/`. `test_sizing.py` and `test_clipgen.py` read the bundled designs in `test_data/clipgen/`;
`LAYGO2_CLIPGEN_DESIGNS=<folder>` points them at another folder laid out the same way.

`regress.sh` runs the suites on a frozen copy of the code, so edits made while it runs do not affect it:

```sh
# the tech module and verifier config come from --tech/--module-path/--verifier-config or the environment
./regress.sh quick mylabel --tech laygo2_tech_<pdk> --module-path <folder with the module> \
  --verifier-config <verifier.yaml>     # template sweep, test_chain, 12 matrix cases, 7 CLIPGen designs
./regress.sh full mylabel --detach      # all suites in full, detached (LAYGO2_TECH etc. set in the environment)
# a module that lacks some features, with them switched off:
CHAIN_LADDERS=0 CHAIN_POWER_STYLE=legacy CHAIN_SIGNAL_TAPS=0 ./regress.sh quick mylabel --tech ...
```
Set `LAYGO2_VENV` to a virtual environment folder to have the runner activate it; otherwise it uses the
`python` on `PATH`.

Each run gets a folder `out/runs/<date>_<time>_<tier>[_<label>]/` with the code snapshot, the logs and
`SUMMARY.txt`, which names the tech module and switches and ends with `RESULT: CLEAN` or `RESULT: NOT CLEAN`.
Use quick while changing things, and full before a change becomes the default.

## Files

| File | Role |
|---|---|
| `chain_gen.py` | the chain generator: placement, signal routing, taps and buses, power grid |
| `inv_gen.py` | one inverter; `place_piece()` places a cmos piece for the chain; the export step |
| `sizing.py` | finger counts, exact finger widths, row planning |
| `png_preview.py` | the PNG picture, rasterized from the written GDS |
| `clipgen_export.py`, `clipgen_parse.py` | CLIPGen netlist to chain parameters (CLIPGen's files are only read) |
| `cdl.py` | CDL netlist writer |
| `techlib.py` | selects the tech module (imported on first use) |
| `verifier.py` | DRC/LVS through the `laygo2_tech_skill` verifier layer |
| `electrical/` | the electrical check: its simulations (`e1_currents.py`, `e3_gatecap.py`) and wiring model (`e3_model.py`) |
| `regress.sh` | quick and full regression runs on a frozen code copy |
| `params/` | example chain parameters exported from a FreePDK45 CLIPGen run (your exports go to `out/params/`) |
| `requirements.txt` | the Python packages, with the versions the generator was tested with |
| `test_data/` | the CLIPGen test designs the tests use |
| `LIMITS.md` | the generator's current limits: hard limits, verified layout envelope, electrical envelope |

## Tech module interface

The generator uses only the module's public API: `load_templates`, `export_gds`, `export_skill`,
`tech_params`, `rules` (grid, pitch, heights, via sizes and spacings, wide-metal tables, and the optional
`MULTI_CUT`, `ELEC` and `FINGER_H_MAX`), `devices`, `cmos_gate_range`, `cmos_min_height`, `cmos_check_params`,
`cmos_ladder_cuts`, `via_box` and `LAYERMAP`. The skill's builder writes modules that provide all of it.

## Not done yet

- The electrical check's simulation uses FreePDK45-style model files and device names.
- Electromigration: with assumed limits, some parts stay above them even on small chains (`LIMITS.md`,
  section 3). Real limits for the PDK would settle this.
- Pin positions for placement in a larger layout are open.
