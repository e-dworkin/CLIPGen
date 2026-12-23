# Writing the facts file

The facts file is the only PDK knowledge the builder gets. Every value must be what the PDK's deck
CHECKS, cited so `facts/validate.py` can confirm it. Work from `facts/roles.yaml` (what each role means and
what reads it) and, if present, `examples/freepdk45.facts.yaml` (same structure, FreePDK45 values). `validate.py` reports every missing or
malformed entry.

## Files to cite

Declare them under `files:` with short names; paths may use `$root` (the PDK root):
- the DRC deck and the LVS deck (and any file they include that holds layer numbers, e.g. `layer.inc`);
- the stream layer map (Virtuoso `*.layermap`) if the PDK has one: GDS numbers and Virtuoso names;
- the Virtuoso tech file (`*.tf`) for the manufacturing grid if the deck is unclear;
- the extraction deck and the LEF for the electrical data (optional);
- the user's CLIPGen PDK config for the device model names and gate length; without one, the LVS deck's device
  definitions (model names), the poly width rule (gate length) and the device width rules (`w_min`).

## Finding the line to cite

Find the rule with `grep -n` (its name or words) and read its block: SVRF `Name { @text ... }`, PVL
`rule Name { caption ...; ... }`, KLayout Ruby. Cite the CHECK line, not the description: decks disagree with
themselves (FreePDK45 Via2.1: text 0.07, check 0.065). Put the description in `documented` when it differs.

A citation is `{file: drc, line: 148, quote: "INTERNAL contact < 0.065", rule: Contact.1}`; the quote must be
text on that line, on word/number boundaries, and must contain the value (in nm or um).

## Sources that are not a single line

- `derived: <how>` with the lines it comes from: grids from OFFGRID x precision, database units from
  PRECISION / input_scale, tolerances held in deck variables (FreePDK45 `trace_delta`).
- `{kind: absent, reason: ...}`: the deck has no such rule (value may be 0 or null). Harmless: nothing is
  checked, nothing can fail.
- `{kind: tool_run, file: <verify.json>, expect: pass}`: a run proves the value is accepted (e.g. a
  boundary layer the deck ignores, abutting wells). Add it to an assumption to settle it.
- `{kind: assumption, reason: ...}`: last resort; shows up for review unless a tool run backs it.
- `{file: clipgen, key: transistor.nmos_name, quote: <name>}` for values from a JSON/YAML config.

## Role groups and traps

- process: the drawing grid follows from `process.grid`; the GDS unit must match the deck.
- layers: GDS layer/datatype of DRAWN shapes; if the deck reads every datatype, use 0 and say so in a note.
  Add `virtuoso: <tech-file name>` when the layer map gives one (for the SKILL export).
- text: the layer/texttype the LVS deck reads labels from. It may differ from the pin purpose
  (a deck may read metal1 text on datatype 0 while Virtuoso's label purpose streams to another datatype,
  which the deck ignores).
- devices: the CLIPGen model name, the deck's device, layers that must cover the gate (`requires`, e.g.
  FreePDK45 vtg), gate length, and a device minimum width if the deck has one above the active minimum.
- rules / enclosures: enclosures are `{all, opposite}` (end-of-line style rules: "0.035 on two opposite
  sides" is `{all: 0, opposite: 35}`). Implant rules come in different forms per PDK (spacing to gate in
  FreePDK45; in other PDKs enclosures of the gate side and endcap): map each onto the role's meaning.
- Rules written backwards (FreePDK45 Metal4.3 `ENCLOSURE metal4 via3`): they check nothing; record the
  checked value (0) with a note. Only if no checked value exists and the choice matters, ask the user.
- wells: if the PDK has no drawn p-well, omit `layer.pwell`; every p-tap is then one substrate net.
- tables: every `table.metalN_wide_space` and `table.via_multi_cut` is required, because the chain generator
  sizes its wider wires and via arrays by them; `[]` with an `absent` source when the deck has no such rule.
  Look for spacing steps by width ("width > 0.1 ... space 0.15") and for rules asking for two or more cuts where
  metal is wide; in PVL these often test derived layers (`size ... -underover`, `downUp`) whose names you must
  trace back to the drawn layer and width.
- `device.finger_h_max` (optional): the tallest finger, from a device simulation the user has done (poly RC
  allowance). Do not simulate to get it and do not guess it: without it the tallest row is 5 x the lowest.
- electrical: see the next section.

## Electrical group (optional)

No geometry uses these facts. The chain generator's electrical check (wire and via resistance, IR drop,
electromigration) needs an operating point from the user's CLIPGen runs on this PDK and the PDK's simulator
models. If the user has no CLIPGen runs for this PDK, skip the group and say so in the report.

Otherwise: the check runs only if the module has `rules.ELEC`, which the builder writes only when ALL of these
are present: `poly`/`metal1-5.sheet_res`, `metal1-5.thickness` (and `poly.thickness`),
`contact`/`via1-4.resistance`, `process.em`, `process.wire_c`, `metal4.wire_c`, `poly.pad_res`. Where to look:
- sheet resistance and thickness: the extraction deck (SVRF `RESISTANCE SHEET`, `PEX THICKNESS ... NOMINAL`;
  QRC / StarRC tech files: `RPSQ`, `THICKNESS`);
- via resistance per cut: the extraction deck if it gives ohm per cut, else the LEF (`contactResistance`,
  `RESISTANCE RPERCUT`; FreePDK45: the OSU LEF in the PDK, cited);
- EM limits: the PDK's reliability or design-rule manual; open PDKs rarely have any;
- wire capacitance: the TOTAL per um, ground plus coupling to neighbours at minimum spacing (the check takes it
  as a wire's whole load; ground-only understates wiring delay several times): the extraction deck's area,
  fringe and coupling models at minimum width and spacing, or a typical value;
- the gate pad resistance: extraction of a drawn piece, or a typical value.

If the PDK's own sources disagree on a value (or on its units), leave it out and say why in the report. A value
the PDK does not give is an `assumption` with a reason (a typical value for the node, as in the FreePDK45
example). These assumptions do not affect the layout: list them in the report, do not stop for them. If the PDK
gives nothing usable, leave the group out: the module still works.

## Validate

```
python facts/validate.py <OUT>/<pdk>.facts.yaml [--all]
```
Fix every error. "Review" lists only items a person should see (assumptions without a tool run, concerns);
everything resolved automatically is "Info" (`--all`). Bring the user review items that are not harmless.
