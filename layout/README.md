# Layout generation (laygo2)

Draws the TX/RX inverter chains CLIPGen sizes as DRC-clean, LVS-correct layout (GDS, CDL) with
[laygo2](https://github.com/niftylab/laygo2).

- `generator/`: the chain generator (`chain_gen.py`) and its tests. It needs a laygo2 technology module for
  your PDK.
- `laygo2_tech_skill/`: builds that technology module from your PDK's design rules and DRC/LVS decks.
  It is written for an AI coding agent.
- `tech_modules/`: a ready module for FreePDK45, `laygo2_tech_freepdk45`.

Supported in this release: planar bulk CMOS PDKs with Calibre, Pegasus/PVS or KLayout DRC and LVS decks.

## First time on a new PDK

For FreePDK45 you can skip this and use `tech_modules/laygo2_tech_freepdk45` (see `tech_modules/README.md`);
you still need a verifier config for your DRC/LVS tool.

Ask your agent to follow `layout/laygo2_tech_skill/SKILL.md`. It checks the PDK and tools, writes a verifier
config, extracts the rules, builds `laygo2_tech_<pdk>`, sweeps it through DRC/LVS and draws a reference chain.

The skill writes everything for your PDK under `layout/laygo2_tech_skill/local/<pdk>/`, which git ignores: the
facts file, the module and `verifier.yaml` hold your PDK's design rules and paths, so keep them out of the
repository.

## From a CLIPGen run to a layout

CLIPGen does not call the layout step itself yet; run it by hand after a CLIPGen run.

1. Setup, once: CLIPGen itself needs no packages, but the layout step does. Make a Python environment (Python
   3.9 to 3.12; a venv is simplest) and install them into it. On newer Pythons pip builds gdspy from source,
   which needs a C compiler:
   ```sh
   python3 -m venv <venv> && source <venv>/bin/activate
   pip install -r layout/generator/requirements.txt
   ```
   Activate this environment (the "laygo2 environment" in the generator's docs) before every step below. Then
   build the tech module for your PDK, or use the FreePDK45 one (above).
2. Point the generator at the module and the verifier config the skill wrote:
   ```sh
   export PYTHONPATH=<module folder>${PYTHONPATH:+:$PYTHONPATH}   # the folder that contains laygo2_tech_<pdk>
   export LAYGO2_TECH=laygo2_tech_<pdk>
   export LAYGO2_VERIFIER_CONFIG=<path>/verifier.yaml
   cd layout/generator
   ```
3. Export the TX (or RX) chain of one design point of a run, then draw it. Each Pareto point has its own
   folder, `pareto_NNN`; the run's `recommended_point.txt` names the recommended one.
   ```sh
   python clipgen_export.py ../../results/<run>/pareto_NNN/tx/txip.scs     # -> out/params/tx_chain_<pdk>.json
   python chain_gen.py --params out/params/tx_chain_<pdk>.json
   ```
   The layout, its netlist and the DRC/LVS results go to `out/tx_chain_<pdk>/`. For the RX chain, use
   `pareto_NNN/rx/rxip.scs` with `--subckt rx`. Runs from older CLIPGen versions keep both netlists in
   `<run>/link_library/`.

`generator/README.md` has the options, what the layout looks like, the electrical check and the tests.
