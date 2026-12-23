# Tech modules

`laygo2_tech_freepdk45/` is a ready laygo2 technology module for FreePDK45, for the chain generator in
`../generator`. The skill's builder made it from `../laygo2_tech_skill/examples/freepdk45.facts.yaml`, and it
passes the generator's full regression with Calibre (DRC clean, LVS correct, exact widths). `derivation.txt`
explains each value.

Every geometry value comes from the FreePDK45 decks. These values do not come from the PDK:
- the finger cap `FINGER_H_MAX` (1750 nm): our own device simulation;
- the electromigration limits and the wire capacitances in `ELEC`: typical values for the node (FreePDK45 has
  none);
- the gate-pad resistance in `ELEC`: estimated from our own extraction of a drawn chain;
- the boundary layer (GDS 63): FreePDK45 defines none; DRC and LVS ignore it.

None of them affects DRC or LVS results: the finger cap sets the planner's tallest finger (and so the row
heights), and the electrical values feed only the electrical check's estimates. `tech_data.yaml`
(`elec.SOURCE`) gives the source of each electrical value.

To use it:
```sh
export PYTHONPATH=<checkout>/layout/tech_modules${PYTHONPATH:+:$PYTHONPATH}
export LAYGO2_TECH=laygo2_tech_freepdk45
export LAYGO2_VERIFIER_CONFIG=<path>/verifier.yaml
```
The verifier config is still yours to write: it names your DRC/LVS tool, your FreePDK45 decks and your license
settings (`../laygo2_tech_skill/references/verifier_setup.md`). Keep it out of git, for example in
`laygo2_tech_skill/local/freepdk45/`.

To rebuild the module (the builder reads only the values in the example, not its placeholder paths):
```sh
cd layout/laygo2_tech_skill
python builder/build_module.py examples/freepdk45.facts.yaml --name laygo2_tech_freepdk45 --out ../tech_modules
```
