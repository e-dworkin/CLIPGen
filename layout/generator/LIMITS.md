# Generator limits

What the inverter chain generator can take while keeping its output sound. Figures are for FreePDK45 with the
default settings (drain ladders, output taps and buses, dense power grid). Hard limits (section 1) are those of
the example module `layout/tech_modules/laygo2_tech_freepdk45`. Sections 2 and 3 were measured on an earlier
FreePDK45 module with the same rules but rows up to 70 nm taller; the example module passes the same full
regression. Other PDKs move the numbers but not the kinds of limit.

Two kinds of soundness, kept apart below:
- **Layout integrity**: DRC clean, LVS matches, drawn widths exact. Checked by the regression suites.
- **Electrical soundness**: the drawn wiring adds little delay, the supplies hold up, currents stay within
  limits. Estimated by the electrical check (`electrical/`) and spot-checked by extraction. Check a real
  design with your own extraction and simulation.

## 1. Hard limits (the generator refuses outside these, with a message)

| Parameter | Limit (FreePDK45) | Set by |
|---|---|---|
| Finger width | >= 90 nm | `rules.W_MIN` |
| Finger height chosen by the planner | <= 1750 nm | `rules.FINGER_H_MAX`: an assumption from our own device simulation (poly resistance within ~3% of a stage's delay), not a PDK rule; a module without it has no finger cap |
| Row height | 890 nm minimum; 4150 nm tallest by default (`--max-row-height` can raise it) | `rules.H_MIN`, `rules.H_MAX` (two `FINGER_H_MAX` fingers; without that rule, 5 x `H_MIN`) |
| Row length (lane) | >= 7 columns = 1.33 um; default 58.14 um | `sizing.MIN_ROW_COLS`, CLIPGen lane |
| NMOS/PMOS ratio across stages | every stage in a row must fit one shared gate row; very different ratios in one chain are refused | template gate-row range |
| Stage split across rows | each piece >= 3 fingers | `sizing.MIN_PIECE` |
| Tech module features | ladders, taps and the dense grid need `cmos_ladder_cuts`, `rules.VIA_SPACE`, `rules.m3_space`; refused with the option to draw without them | `chain_gen.check_features` |

## 2. Layout integrity: verified envelope

Everything below is DRC clean, LVS correct and width-exact in the full regression.

| Parameter | Largest verified | Case |
|---|---|---|
| Stages | 12 | `test_matrix` stages_12; CLIPGen tx_co_opt_007 |
| Width of one stage | 23.5 mm NMOS (8 stages, 84 rows) | CLIPGen tx_co_opt_003: 58.1 x 299 um, 97 MB GDS, 9.8 min to draw |
| Fingers in one piece | 1759 | `test_inv_sweep` tx8_s8_nf1759 |
| Rows | 84 | tx_co_opt_003 |
| Single row length (`--rows 1`) | ~270 um | `test_matrix` tx8_rows1 |
| Row height | 5120 nm (explicit height) | `test_inv_sweep` tall_5000 |
| Random chains | 40 seeded cases, 1-9 stages, any taper and ratio | `test_matrix` random_* |

No size limit has been found for layout integrity. The practical limit is time and memory: the largest design
takes ~10 min and ~4 GB to draw.

## 3. Electrical soundness: where it ends

FreePDK45 gives no electromigration limits, wire capacitance or gate-pad resistance. The figures below use the
example's assumed values (typical values for the node, and a pad resistance from our own extraction), so they
are estimates of the layout style, not sign-off numbers.

| Quantity | Sound up to | Beyond | Source |
|---|---|---|---|
| Wiring delay (<= 10% of the driving stage's own delay) | final stage ~60-65 um NMOS (6 stages, taper 3.2, one row): 40 um 7.5%, 50 um 8.0%, 60 um 9.3% | 70 um 10.9%, 84 um 12.8%, 100 um 15.7% | electrical check |
| Output wiring resistance (<= 10% of the driver's) | passes up to 100 um at least | not measured above | electrical check |
| Stages split across rows | small stages | a large stage whose load sits in another row pushes its whole current through one minimum-width link: a 410 um / 1.3 mm pair failed badly (wiring delay 35x its budget) | electrical check, 8-stage chain |
| IR drop (static <= 1% of VDD, dynamic <= 5%), single-row chains | set by the supply current, not the stage size: within budget up to ~48 mA average supply current (60-430 um final stages driving 1.38 pF at 16 Gb/s: static 0.50-0.69%, dynamic 2.7-3.7%; 350 um on a 10 mm organic link, 47 mA: 0.64-0.66% / 2.9%) | 430 um at 32 Gb/s (91 mA): static 1.19-1.21% (dynamic 3.0% still fine). A short row with a heavy load is also over: 26.5 um driving 1.38 pF at 16 Gb/s, 9 um row: 1.01-1.17% (few metal5 straps to share the current) | electrical check: CLIPGen netlists resized, Spectre currents, toggle pattern |
| Electromigration (limits ASSUMED: FreePDK45 has none) | not met even on tx4: power-grid via1 ~1.6x, the single via2 where a stage output joins the next gates ~2.7x; drain straps not checked | larger stages worse | electrical check |
| Speed vs schematic | tx4 extracted: 54.0 ps vs 42 ps schematic delay, output swing 97% of schematic | | Calibre extraction |

## 4. What real links need, for comparison (estimates)

From CLIPGen's own slew data, a TX whose output edge fits 35% of a bit needs a final stage of roughly 40-90 um
(2 mm, 45 um pitch, 16 Gb/s), ~110 um (2 mm, 100 um, 8 Gb/s), ~215 um (100 um, 16 Gb/s), ~430 um (100 um, 32 Gb/s)
and ~350 um (10 mm organic, 16 Gb/s). Only the first sits inside the electrical envelope above; the others need
a layout style for large drivers, which this generator does not have yet. (CLIPGen's Pareto points can be smaller
because it does not enforce that edge limit.)

## 5. Other technologies

Tech modules built by the `laygo2_tech_skill`: the FreePDK45 module passes the full regression with all defaults;
a commercial 45 nm PDK passes the quick tier. The electrical check's simulation works with FreePDK45-style model
files only.
