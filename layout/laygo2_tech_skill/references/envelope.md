# Supported PDK envelope

The builder's cmos template is one shape with PDK-specific numbers. It fits PDKs that share that
shape; it cannot fit PDKs whose geometry must differ in kind. Check this before writing any facts.

## Supported

- Planar bulk CMOS: diffusion (active), one gate poly layer, N+ and P+ implants, an n-well (a drawn
  p-well is optional; substrate-only PDKs are fine).
- Contacts go from active and poly straight to metal1.
- At least three routing metals with vias between them (five for the generator's power straps).
- Manhattan geometry on a manufacturing grid.
- One NMOS and one PMOS device type whose recognition is layers over the gate (threshold-voltage
  layers such as FreePDK45's vtg are fine).
- A DRC and an LVS deck for a tool the user has (Calibre SVRF, Pegasus/PVS PVL, KLayout).

Shown to work, including the chain generator's defaults (dense power grid, signal taps, several rows):
FreePDK45 (Calibre); a commercial 45 nm PDK (PVS, PVL decks, wide-metal spacing and multi-cut via rules).

## Not supported: stop and report if any of these is true

| feature | how to recognize it in the PDK | why it breaks the template |
|---|---|---|
| Local interconnect between contacts and metal1 | a layer such as `li`/`li1` with its own contacts (e.g. `licon`, `mcon`); contacts land on it, not on metal1 | the template puts contacts directly under metal1 straps |
| FinFET | fin layers, rules in fin pitches, quantized widths (`fin`, `FIN`, ASAP7) | widths are fin counts, not continuous |
| Fixed / restricted poly pitch | rules requiring all poly on one pitch or one direction, gate-cut layers (`CPO`, `PC_CUT`) | the template's pitch is derived, not fixed |
| Coloured (multi-patterned) layers | layer pairs or colour datatypes (`M1A/M1B`, colour checks in the deck) | the template draws uncoloured shapes |
| Mandatory dummy poly / diffusion edges | rules requiring dummy gates at active ends | the template has none |
| No contact on poly (gate contact only through a special layer) | no rule allows contact on poly over field | the gate contact pad would not exist |

Also stop if the NMOS and PMOS gate lengths differ (the template shares one poly per gate).

## Borderline: proceed, but say so in the report

- Several metal-stack or process options with separate decks (e.g. lettered metal-stack variants): ask the user
  which option the design uses.
- High-voltage devices only (all core devices thick-oxide): pick the device the CLIPGen config names.
- Rules with context the facts cannot express (spacing by run length beyond the wide-metal tables, voltage
  domains): the sweep will show whether they matter.
