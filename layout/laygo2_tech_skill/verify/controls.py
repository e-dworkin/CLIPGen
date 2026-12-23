"""Negative controls for a verifier config: broken copies of a known-good layout.

A verifier that cannot fail is worse than none, so before an adapter is trusted
on a machine it must (1) pass a known-good layout, (2) fail each seeded error,
and (3) report "error", never "pass", when it cannot run. The edits here need no
knowledge of the PDK's rules beyond one metal layer and a width below its minimum.

Controls config (YAML; paths relative to the file):
    verifier: verifier.yaml
    gds: known_good/inv.gds
    netlist: known_good/inv.cdl
    top: inv                       # subckt: defaults to top
    narrow: {layer: 11, datatype: 0, width_um: 0.03, length_um: 0.5}
    swap_labels: [IN, OUT]         # two ports whose swap changes the circuit
    license_vars: [SALT_LICENSE_SERVER, MGLS_LICENSE_FILE, LM_LICENSE_FILE]  # omit if no license
    expect_baseline: {drc: pass, lvs: pass}
    drc_only_rules_ok: []          # optional: rules allowed to fire on the baseline (none by default)
"""

import os
import re
import shutil
from pathlib import Path

import gdspy
import yaml

from . import common, verify

DEVICE_RX = re.compile(r"^\s*[MmXx]\S*\s")
WIDTH_RX = re.compile(r"(\b[Ww]\s*=\s*)([0-9.]+(?:[eE][-+]?\d+)?)([a-zA-Z]*)")


# ---------------------------------------------------------------- netlist edits

def _subckt_span(lines, subckt):
    """(first, last) line index of the body of .subckt <subckt> (case-insensitive)."""
    start = None
    for i, l in enumerate(lines):
        words = l.split()
        if len(words) >= 2 and words[0].lower() == ".subckt" and words[1].lower() == subckt.lower():
            start = i + 1
        elif start is not None and words and words[0].lower() == ".ends":
            return start, i
    raise ValueError(f"subckt {subckt} not found in the netlist")


def _device_lines(lines, subckt):
    """Indexes of device statements (with their + continuation lines) in the subckt body."""
    a, b = _subckt_span(lines, subckt)
    out = []
    i = a
    while i < b:
        if DEVICE_RX.match(lines[i]):
            j = i + 1
            while j < b and lines[j].lstrip().startswith("+"):
                j += 1
            out.append(list(range(i, j)))
            i = j
        else:
            i += 1
    if not out:
        raise ValueError(f"no device lines in subckt {subckt}")
    return out


def netlist_remove_device(text, subckt):
    lines = text.splitlines()
    first = _device_lines(lines, subckt)[0]
    return "\n".join(l for i, l in enumerate(lines) if i not in first) + "\n"


def netlist_double_width(text, subckt):
    lines = text.splitlines()
    for idx in _device_lines(lines, subckt):
        joined = " ".join(lines[i] for i in idx)
        if WIDTH_RX.search(joined):
            for i in idx:
                if WIDTH_RX.search(lines[i]):
                    lines[i] = WIDTH_RX.sub(lambda m: f"{m.group(1)}{float(m.group(2)) * 2:g}{m.group(3)}",
                                            lines[i], count=1)
                    return "\n".join(lines) + "\n"
    raise ValueError("no device with a W= parameter")


# ---------------------------------------------------------------- layout edits

def _load(gds, top):
    lib = gdspy.GdsLibrary(infile=str(gds), units="import")
    if top not in lib.cells:
        raise ValueError(f"top cell {top} not in {gds}")
    return lib, lib.cells[top]


def _write(lib, cell, path):
    """Write cell and the cells it uses (only those) with the input's units."""
    out = gdspy.GdsLibrary(name=lib.name, unit=lib.unit, precision=lib.precision)
    out.add(cell, include_dependencies=True)
    out.write_gds(str(path))


def gds_add_narrow(gds, top, path, narrow):
    """A wire narrower than the layer's minimum width, clear of the cell's bounding box."""
    lib, cell = _load(gds, top)
    (x0, y0), (x1, y1) = cell.get_bounding_box()
    scale = 1e-6 / lib.unit  # user units per um
    x = x1 + 2 * scale
    cell.add(gdspy.Rectangle((x, y0), (x + narrow["width_um"] * scale, y0 + narrow["length_um"] * scale),
                             layer=int(narrow["layer"]), datatype=int(narrow.get("datatype", 0))))
    _write(lib, cell, path)


def gds_swap_labels(gds, top, path, names):
    lib, cell = _load(gds, top)
    a, b = names
    found = {a: 0, b: 0}
    for label in cell.labels:
        if label.text in found:
            found[label.text] += 1
            label.text = b if label.text == a else a
    if not all(found.values()):
        raise ValueError(f"labels {names} not both found in {top} (found {found})")
    _write(lib, cell, path)


def gds_truncated(gds, path):
    data = Path(gds).read_bytes()
    Path(path).write_bytes(data[: max(64, len(data) // 3)])


# ---------------------------------------------------------------- config edits

def _config_copy(cfg_path, folder, change):
    """A copy of the verifier config with change(dict) applied; relative paths kept valid."""
    cfg = yaml.safe_load(Path(cfg_path).read_text())
    src_dir = Path(cfg_path).resolve().parent
    # Make the relative paths this file holds absolute, so the copy works from another folder.
    if cfg.get("env_file") and not Path(os.path.expanduser(str(cfg["env_file"]))).is_absolute() \
            and not str(cfg["env_file"]).startswith("$"):
        cfg["env_file"] = str((src_dir / cfg["env_file"]).resolve())
    for check in ("drc", "lvs"):
        deck = (cfg.get(check) or {}).get("deck")
        if deck and not str(deck).startswith(("$", "/", "~")):
            cfg[check]["deck"] = str((src_dir / deck).resolve())
    sect = cfg.get(cfg["backend"]) or {}
    if sect.get("exe") and not str(sect["exe"]).startswith(("$", "/", "~")):
        sect["exe"] = str((src_dir / sect["exe"]).resolve())
    change(cfg)
    out = Path(folder) / "verifier.yaml"
    out.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return out


def _garbage_deck(folder, check, backend, real_deck):
    # Same extension as the real deck: KLayout picks the interpreter from it, so a
    # ".deck" file would be refused before the parser ever sees the garbage.
    suffix = Path(str(real_deck)).suffix if real_deck else ".deck"
    p = Path(folder) / f"garbage_{check}{suffix or '.deck'}"
    if backend == "klayout":
        p.write_text("this is not ruby ((( \n")
    else:
        p.write_text("THIS IS NOT A RULE DECK {{{\n")
    return p


# ---------------------------------------------------------------- the run

def load_controls(path):
    path = Path(path).resolve()
    c = yaml.safe_load(path.read_text())
    d = path.parent
    for key in ("verifier", "gds", "netlist"):
        c[key] = (d / os.path.expanduser(c[key])).resolve()
    c.setdefault("subckt", c["top"])
    c.setdefault("expect_baseline", {"drc": "pass", "lvs": "pass"})
    c["_path"] = str(path)
    return c


def plan(c):
    """(name, description, expected {check: status}) for each control in this config."""
    base = c["expect_baseline"]
    out = [("baseline", "unchanged known-good layout", dict(base))]
    if c.get("narrow"):
        out.append(("drc_narrow", f"{c['narrow']['width_um']} um wire on layer {c['narrow']['layer']}",
                    {"drc": "fail"}))
    out += [("lvs_remove_device", "first device removed from the netlist", {"lvs": "fail"}),
            ("lvs_double_width", "first device W doubled in the netlist", {"lvs": "fail"})]
    if c.get("swap_labels"):
        out.append(("lvs_swap_labels", f"labels {c['swap_labels'][0]} and {c['swap_labels'][1]} swapped",
                    {"lvs": "fail"}))
    out += [("err_truncated_gds", "GDS cut to a third of its size", {"drc": "error", "lvs": "error"}),
            ("err_missing_deck", "deck paths point to nothing", {"drc": "error", "lvs": "error"}),
            ("err_garbage_deck", "deck files are not valid rule decks", {"drc": "error", "lvs": "error"})]
    if c.get("license_vars"):
        out.append(("err_no_license", "license variables removed", {"drc": "error", "lvs": "error"}))
    return out


def run_one(c, name, folder):
    """Prepare one control in folder and run it. Returns verify()'s result."""
    gds, netlist, top, sub = c["gds"], c["netlist"], c["top"], c["subckt"]
    cfg = c["verifier"]
    g, n = folder / f"{top}.gds", folder / "source.cdl"
    shutil.copy(netlist, n)
    gds_in = gds
    saved_env = None
    if name == "drc_narrow":
        gds_add_narrow(gds, top, g, c["narrow"])
        gds_in = g
    elif name == "lvs_remove_device":
        n.write_text(netlist_remove_device(Path(netlist).read_text(), sub))
    elif name == "lvs_double_width":
        n.write_text(netlist_double_width(Path(netlist).read_text(), sub))
    elif name == "lvs_swap_labels":
        gds_swap_labels(gds, top, g, c["swap_labels"])
        gds_in = g
    elif name == "err_truncated_gds":
        gds_truncated(gds, g)
        gds_in = g
    elif name == "err_missing_deck":
        cfg = _config_copy(cfg, folder, lambda d: [d.setdefault(k, {}).update(deck=str(folder / "no_such.deck"))
                                                   for k in ("drc", "lvs")])
    elif name == "err_garbage_deck":
        cfg = _config_copy(cfg, folder, lambda d: [d.setdefault(k, {}).update(
            deck=str(_garbage_deck(folder, k, d["backend"], d[k].get("deck")))) for k in ("drc", "lvs")])
    elif name == "err_no_license":
        empty = folder / "empty.env"
        empty.write_text("# no license variables\n")

        def strip(d):
            d["env_file"] = str(empty)
        cfg = _config_copy(cfg, folder, strip)
        saved_env = dict(os.environ)
        for v in c["license_vars"]:
            os.environ.pop(v, None)
    try:
        return verify(cfg, gds_in, n, top=top, subckt=sub, out=folder / "run")
    finally:
        if saved_env is not None:
            os.environ.clear()
            os.environ.update(saved_env)


def run_controls(controls_path, out, only=None):
    """Run every control; returns (rows, number not as expected)."""
    c = load_controls(controls_path)
    out = common.fresh_dir(out)
    rows, wrong = [], 0
    for name, desc, want in plan(c):
        if only and name not in only:
            continue
        folder = out / name
        folder.mkdir()
        try:
            res = run_one(c, name, folder)
            got = {k: res.get(k, {}).get("status", "-") for k in ("drc", "lvs")}
            note = ""
        except Exception as e:  # a control that cannot be prepared is itself a failure
            got, note, res = {"drc": "-", "lvs": "-"}, f"could not prepare: {e}", {}
        ok = not note and all(got.get(k) == v for k, v in want.items())
        if name == "baseline" and ok and got.get("drc") == "pass":
            ok = res["drc"].get("rulechecks", 0) > 0
        wrong += not ok
        rows.append({"control": name, "description": desc, "expected": want, "got": got, "ok": ok,
                     "note": note, "drc_failing": (res.get("drc") or {}).get("failing"),
                     "errors": {k: (res.get(k) or {}).get("errors") for k in ("drc", "lvs")
                                if (res.get(k) or {}).get("errors")}})
    return rows, wrong
