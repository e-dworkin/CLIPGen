# Build the module and sweep it

## Build

```
python builder/build_module.py <OUT>/<pdk>.facts.yaml --name laygo2_tech_<pdk> --out <OUT>/modules
```
Writes the package (generic code + `tech_data.yaml` + `laygo2_tech.layermap` + `derivation.txt`). Each
value in `derivation.txt` is the smallest grid value meeting the terms listed under it; "set by" names the
binding one. Design choices (not rules), reported to the user:
- `rail_via_rows` (default 2): the metal1 rails are wide enough for two rows of via1 cuts, which the chain
  generator's power grid draws (for IR drop); 1 = narrower rails, one row.
- Tallest default row: two `device.finger_h_max` fingers when the facts give that cap; otherwise
  `row_h_max_factor` (default 5) x the lowest legal row. Override with `--choice name=value` only if the user asks.
- `ELEC` (electrical data) is written only when the facts carry the whole electrical group; `derivation.txt` ends
  with "ELEC: written" or the list of missing facts. Without it the generator skips its electrical check.
- Power strap width is the DRC floor from the facts (`STRAP_POLICY: drc_floor`); electrical facts do not
  change it.

## Sweep

```
python builder/sweep.py --module-dir <OUT>/modules --module laygo2_tech_<pdk> --verifier <OUT>/verifier.yaml --out <OUT>/runs/sweep
```
Cases are sized from the module's own rules: narrowest piece, mixed finger widths, gate row at both ends,
tallest row, the finger whose contacts fill its active, an abutted row, a mirrored piece, stacks sharing a
VSS rail (and a VDD rail where p-wells exist), the same with drain via ladders (`lad_*`, the generator's
default), taps off (DRC only). Each case also writes SKILL and PNG. About 20-60 s per case with Calibre or PVS.
The sweep draws through the module only; the chain generator's power grid and signal wiring are first tested by
the smoke test (step 6).

## When a case fails

Read the failing rule names in `sweep.json` and the DRC report, then:

| what failed | likely cause | action |
|---|---|---|
| a rule whose value is in the facts | wrong value, wrong line, or the description's value instead of the check's | fix the fact, rebuild, re-sweep |
| a rule about a layer the facts map | wrong GDS layer/datatype or text layer | fix the layer fact |
| LVS: device not found / wrong type | missing `requires` layer or wrong model name | fix the device fact |
| LVS: separate nets that should be one (substrate-only PDK) | expected for separately named VSS rails | (the sweep already handles it) |
| a rule kind the builder does not model (no role covers it) | the builder needs a new term | STOP and report: rule, case, geometry |
| the template cannot satisfy a rule at any size | outside the envelope | STOP and report |
| an export error (SKILL, PNG) | builder bug | STOP and report |

Do not edit the builder.
