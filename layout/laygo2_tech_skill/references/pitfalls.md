# Pitfalls

Each of these has happened on a real PDK setup; most are handled in code. Keep them in mind when a run
behaves unexpectedly.

## Verifier results

- Exit codes lie. A KLayout DRC deck has exited 0 with violations, and 0 with no report on a bad option;
  Pegasus printed "Total DRC Results : 0" after a license failure. A pass needs a fresh report showing
  executed rules (the adapters check this; never shortcut it).
- KLayout LVS pairs nets by topology: an inverter with IN/OUT labels swapped is still "Match" in the
  cross-reference. The adapter compares port names itself; do not remove that.
- Tools that try several license features in turn log harmless errors first; the real error is usually the
  last one.

## Tools and environment

- Cadence `bin/pvs`, `bin/pegasus` are symlinks to one wrapper that picks the tool by its name: never
  resolve them.
- `/usr/sbin/pvs` on Linux is LVM, not Cadence.
- License versions: a FlexLM feature older than the tool's version cannot serve it. An older tool version, or a
  sibling tool licensed by the same features (PVS for Pegasus, with the same PVL decks), may still run.
- Calibre from a plain shell may lack the license variables a Virtuoso session has; copy them into a local
  `env_file`. A site-wide `MGC_FDI_OA_VERSION` can make Calibre stop ("Invalid OA version"): `unset_env`.
- A KLayout install may lack Ruby libraries a deck needs (for example `json`). Add their folder to `RUBYLIB`
  in `verifier.yaml`'s `env`.
- KLayout picks the interpreter from the file extension (`.drc`/`.lvs` = Ruby DSL).

## Decks

- Calibre decks may set statements the wrapper sets (FreePDK45 LVS sets `LVS REPORT`); the adapter
  comments them out in a run-folder copy of the deck.
- PVL decks include files by relative path (e.g. a control file next to the deck); the adapter links them
  into the run folder.
- The GDS database unit must match the deck (PVS rejects a 1 nm GDS against `input_scale 2000`).
- Rule descriptions and checks disagree; some rules are written backwards and check nothing (FreePDK45
  Metal4.3/5.3). Use what the deck checks.
- Whole-die density rules can never pass on a block; waive them by name (KLayout `waive`).

## Layouts and LVS

- A lone standard cell is not LVS-clean (no taps): add the library's tie cell.
- In a substrate-only PDK (no drawn p-well) every p-tap is one net; separately named VSS rails trip
  "multiple stamped connections" soft checks; strap them together.
- LVS reads labels only on its text layers (e.g. metal text on datatype 0, not the Virtuoso label purpose).
- Source and drain are interchangeable for LVS: a label-swap control must swap nets topology can tell
  apart (e.g. the NMOS and PMOS drains).
- The LVS W tolerance may be zero: unrounded requested widths never match; the drawn widths do.

## Virtuoso pcells (making a known-good cell, if Virtuoso batch is available)

- Pass the pcell's own parameters (e.g. finger width, length and finger count as floats in meters); CDF strings such as
  `w` are ignored in batch because CDF callbacks do not run.
- `t` is a protected name in SKILL; do not use it as a loop variable.
- Flatten the instance (`dbFlattenInst`) before streaming out, and add labels on the deck's text layers.
