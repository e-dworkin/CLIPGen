"""Electrical data of a generated laygo2 technology module: resistance, thickness, EM limits, wire capacitance.

Written by the laygo2 tech skill's builder from the PDK facts (tech_data.yaml "elec"); every value's source is in
SOURCE ("pdk: <file>:<line>" or "assumed: <reason>"). Units: nm for lengths and widths, ohm, mA, degrees C, fF.

The chain generator calls the functions, never the tables directly:
  wire_r(layer, length_nm, width_nm)          -> ohm
  via_r(via, n_cuts=1)                         -> ohm
  em_limit(layer, width_nm, kind, temp_c)      -> mA a wire may carry ("avg", "rms" or "peak")
  via_em_limit(via, n_cuts, kind, temp_c)      -> mA a via of n_cuts cuts may carry
"""

import math

from . import tech_data

_E = tech_data.get("elec") or {}
SHEET_R = _E.get("SHEET_R", {})
THICKNESS = _E.get("THICKNESS", {})
CUT = _E.get("CUT", {})
VIA_LAYERS = {k: tuple(v) for k, v in _E.get("VIA_LAYERS", {}).items()}
VIA_R = _E.get("VIA_R", {})
EM = _E.get("EM", {})
WIRE_C_FF_PER_UM = _E.get("WIRE_C_FF_PER_UM")
M4_C_FF_PER_UM = tuple(_E.get("M4_C_FF_PER_UM") or ())
POLY_PAD_R = _E.get("POLY_PAD_R")
SOURCE = _E.get("SOURCE", {})

_K_EV = 8.617333e-5


def _temp_factor(temp_c):
    """Black's-equation derating of the average limit at temp_c relative to t_ref_c (never above 1)."""
    t, t0 = temp_c + 273.15, EM["t_ref_c"] + 273.15
    return min(1.0, math.exp(EM["ea_ev"] / (EM["n"] * _K_EV) * (1.0 / t - 1.0 / t0)))


def _j_limit(kind, temp_c):
    if kind == "avg":
        return EM["j_avg_ma_per_um2"] * _temp_factor(temp_c)
    if kind == "rms":
        return EM["j_avg_ma_per_um2"] * EM["rms_factor"]
    if kind == "peak":
        return EM["j_avg_ma_per_um2"] * EM["peak_factor"]
    raise ValueError(f"kind {kind!r}: use avg, rms or peak")


def wire_r(layer, length_nm, width_nm):
    """Resistance of a straight wire, ohm (sheet resistance x squares)."""
    return SHEET_R[layer] * length_nm / width_nm


def via_r(via, n_cuts=1):
    """Resistance of a via of n_cuts identical cuts in parallel, ohm."""
    return VIA_R[via] / n_cuts


def em_limit(layer, width_nm, kind="avg", temp_c=None):
    """Largest current a wire of this drawn width may carry, mA (kind "avg", "rms" or "peak")."""
    temp_c = EM["t_ref_c"] if temp_c is None else temp_c
    return _j_limit(kind, temp_c) * (width_nm / 1000.0) * (THICKNESS[layer] / 1000.0)


def via_em_limit(via, n_cuts=1, kind="avg", temp_c=None):
    """Largest current a via of n_cuts cuts may carry, mA."""
    temp_c = EM["t_ref_c"] if temp_c is None else temp_c
    return _j_limit(kind, temp_c) * n_cuts * (CUT[via] / 1000.0) ** 2
