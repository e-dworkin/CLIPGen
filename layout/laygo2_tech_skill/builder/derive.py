"""Derive the cmos template's geometry from a PDK facts file.

    from builder.derive import derive
    d = derive(facts_dict)      # d["q"]: quantities (nm), d["why"]: which terms set each one

Every quantity is the smallest grid value that meets all the terms listed for it;
each term names the fact roles it comes from, so the result explains itself. The
geometry is one cmos template (one piece of nf NMOS under nf PMOS fingers, shared
poly, one gate row, taps under the rails), written for any planar bulk PDK. The DRC
sweep is the final judge: a rule that no term models shows up there and becomes a
new term.

Frame: the NMOS half, y from the VSS rail center (the PMOS half is mirrored at h).
Columns: source/drain at x = PITCH/2 + PITCH*k, gates at x = PITCH*(k+1).
"""

import math

# Design choices that are not rules (documented, overridable by the builder's caller).
CHOICES = {
    "rail_via_rows": 2,          # via1 rows along each metal1 rail (the chain generator's dense power grid draws
                                 # two rows, for IR drop, when every cut keeps M_EXT inside the rail; 1 = one row)
    "row_h_max_factor": 5,       # default tallest row = 5 x the lowest legal row, used when the facts give no
                                 # device.finger_h_max
}


def ceil_to(x, g):
    """Smallest multiple of g that is >= x (g an int)."""
    return int(math.ceil(x / g - 1e-9)) * g


def halves(size, g):
    """(lo, hi) of a size drawn on grid g around a center: lo + hi == size, lo rounded down.

    A 65 nm cut on a 5 nm grid is 30 below and 35 above its center; 70 is 35/35.
    """
    lo = int(math.floor(size / 2 / g + 1e-9)) * g
    return lo, size - lo


def drawing_grid(process_grid):
    """The smallest integer nm multiple of the process grid (laygo2 coordinates are integer nm): 2.5 -> 5."""
    k = 1
    while abs(k * process_grid - round(k * process_grid)) > 1e-9:
        k += 1
    return int(round(k * process_grid))


class Derivation:
    def __init__(self, facts, choices=None):
        self.f = facts
        self.c = dict(CHOICES, **(choices or {}))
        self.q, self.why = {}, {}

    def v(self, role, key=None, default=None):
        """A fact value (nm), or default when the role is absent or null."""
        val = (self.f.get(role) or {}).get("value")
        if key is not None and isinstance(val, dict):
            val = val.get(key)
        return default if val is None else val

    def pick(self, name, terms, grid=None, even=False):
        """Set q[name] to the grid-rounded max of the terms [(value, label)]. even: a multiple of 2*grid."""
        g = grid or self.q.get("GRID", 1)
        terms = [(t, lab) for t, lab in terms if t is not None]
        best = max(t for t, _ in terms)
        val = ceil_to(best, 2 * g if even else g)
        self.q[name] = val
        self.why[name] = {"value": val, "terms": [(t, lab) for t, lab in terms],
                          "set_by": [lab for t, lab in terms if t == best]}
        return val

    def run(self):
        v, q, pick = self.v, self.q, self.pick
        # ---- grid, gate, cuts
        q["GRID"] = drawing_grid(v("process.grid"))
        self.why["GRID"] = {"value": q["GRID"], "terms": [(v("process.grid"), "process.grid")],
                            "set_by": ["integer nm multiple of process.grid"]}
        G = q["GRID"]
        ln, lp = v("device.nmos", "gate_length"), v("device.pmos", "gate_length")
        if ln != lp:
            raise ValueError(f"NMOS and PMOS gate lengths differ ({ln}, {lp}); the cmos template shares one poly")
        if ln % G:
            raise ValueError(f"gate length {ln} nm is not on the {G} nm drawing grid")
        q["POLY_W"] = ln
        q["L_LO"], q["L_HI"] = halves(ln, G)
        for name, role in (("CO", "contact.size"), ("V1", "via1.size"), ("V2", "via2.size"),
                           ("V3", "via3.size"), ("V4", "via4.size")):
            if v(role) is not None:
                pick(name, [(v(role), role)])
                q[name + "_LO"], q[name + "_HI"] = halves(q[name], G)
        CO, COLO, COHI = q["CO"], q["CO_LO"], q["CO_HI"]
        CO_H = max(COLO, COHI)
        V1H, V2H = max(q["V1_LO"], q["V1_HI"]), max(q["V2_LO"], q["V2_HI"])
        pick("CO_SP", [(v("contact.space_min"), "contact.space_min")])
        pick("ACT_CO", [(v("enc.active_contact", "all"), "enc.active_contact.all")])

        # ---- routing metal width (one width for metal1-3 bars and wires) and end extension
        pick("MW", [
            (v("metal1.width_min"), "metal1.width_min"), (v("metal2.width_min"), "metal2.width_min"),
            (v("metal3.width_min"), "metal3.width_min"),
            (2 * (CO_H + v("enc.metal1_contact", "all", 0)), "contact + enc.metal1_contact.all"),
            (2 * (V1H + v("enc.metal1_via1", "all", 0)), "via1 + enc.metal1_via1.all"),
            (2 * (V1H + v("enc.metal2_via1", "all", 0)), "via1 + enc.metal2_via1.all"),
            (2 * (V2H + v("enc.metal2_via2", "all", 0)), "via2 + enc.metal2_via2.all"),
            (2 * (V2H + v("enc.metal3_via2", "all", 0)), "via2 + enc.metal3_via2.all"),
        ], even=True)
        ext_terms = []
        # Every metal-past-cut enclosure, including the power straps' via3/via4 (the chain generator ends straps
        # at the via edge + M_EXT).
        for role in ("enc.metal1_contact", "enc.metal1_via1", "enc.metal2_via1", "enc.metal2_via2", "enc.metal3_via2",
                     "enc.metal3_via3", "enc.metal4_via3", "enc.metal4_via4", "enc.metal5_via4"):
            ext_terms += [(v(role, "opposite", 0), role + ".opposite"), (v(role, "all", 0), role + ".all")]
        pick("M_EXT", ext_terms)
        MW, M_EXT = q["MW"], q["M_EXT"]

        # ---- gate contact pad: x enclosure "all", y enclosure "opposite" (the pad's ends; the gate line is narrower)
        pick("PAD_EX", [(v("enc.poly_contact", "all"), "enc.poly_contact.all")])
        pick("PAD_EY", [(v("enc.poly_contact", "all"), "enc.poly_contact.all"),
                        (v("enc.poly_contact", "opposite"), "enc.poly_contact.opposite")])
        PADW = CO + 2 * q["PAD_EX"]

        # ---- column pitch (PITCH/2 on the grid), device active past the outer contacts
        pick("ACT_X", [(CO_H + q["ACT_CO"], "contact half + enc.active_contact.all")])
        half_terms = [
            (v("contact.space_to_gate_min") + max(q["L_LO"] + COHI, q["L_HI"] + COLO),
             "contact.space_to_gate_min + gate half + contact half"),
            ((ln + v("poly.gate_space_min")) / 2, "poly.gate_space_min"),
            ((MW + v("metal1.space_min")) / 2, "metal1.space_min between column straps"),
            ((MW + v("metal3.space_min")) / 2, "metal3.space_min between column wires"),
            ((CO + q["CO_SP"]) / 2, "contact.space_min across columns"),
            ((q["V1"] + v("via1.space_min")) / 2, "via1.space_min across columns"),
            ((q["V2"] + v("via2.space_min")) / 2, "via2.space_min across columns"),
            ((PADW + v("poly.field_space_min")) / 2, "poly.field_space_min between gate pads"),
            (q["ACT_X"] + v("active.space_min") / 2, "active.space_min between abutted pieces"),
        ]
        half = pick("PITCH_HALF", half_terms)
        # The active must also reach poly.active_ext_min past the outer gates.
        need_x = v("poly.active_ext_min") - half + q["L_LO"]
        if need_x > q["ACT_X"]:
            pick("ACT_X", [(CO_H + q["ACT_CO"], "contact half + enc.active_contact.all"),
                           (need_x, "poly.active_ext_min past the outer gate")])
            half = pick("PITCH_HALF", half_terms + [(q["ACT_X"] + v("active.space_min") / 2, "active.space_min")])
        q["PITCH"] = 2 * half
        # Mixed fingers: the wider fingers' extra GRID of active starts STEP_X left of their first source/drain
        # column, so it reaches poly.active_ext_min past that first wide gate; it must stay right of the narrow
        # gate before it.
        pick("STEP_X", [(0, "no shift needed"),
                        (v("poly.active_ext_min") - (half - q["L_LO"]), "poly.active_ext_min past the first wide gate")])
        if q["STEP_X"] >= half - q["L_HI"]:
            raise ValueError(f"STEP_X {q['STEP_X']} would reach the narrow gate; the pitch is too small for the step")
        self.why["PITCH"] = {"value": q["PITCH"], "terms": [], "set_by": ["2 x PITCH_HALF"]}

        # ---- via spacing as the deck checks it, and the pitches built on it
        q["VIA_SPACE"] = {}
        for via in ("via1", "via2", "via3", "via4"):
            if v(via + ".space_min") is not None and via.replace("via", "V") in q:
                q["VIA_SPACE"][via] = ceil_to(v(via + ".space_min"), G)
        self.why["VIA_SPACE"] = {"value": q["VIA_SPACE"], "terms": [], "set_by": ["viaN.space_min on the grid"]}
        pitches = [(q[via.replace("via", "V")] + q["VIA_SPACE"][via], via) for via in ("via1", "via2", "via3")
                   if via in q["VIA_SPACE"]]
        # The chain generator puts the two via rows of a rail at +- POWER_ROW_DY: half the largest via1-via3 pitch,
        # rounded up to the grid (its chain_gen.power_row_dy(), recomputed here with the same rounding).
        q["POWER_ROW_DY"] = int(math.ceil(max(p for p, _ in pitches) / (2 * G) - 1e-9)) * G
        self.why["POWER_ROW_DY"] = {"value": q["POWER_ROW_DY"], "terms": pitches,
                                    "set_by": ["half the largest via1-via3 cut + space, on the grid"]}
        # Drain via ladder: via1 cuts along the drain strap, via2 stacked on the same centres by the generator.
        pick("LADDER_PITCH", [(q["V1"] + q["VIA_SPACE"]["via1"], "via1.size + via1.space_min"),
                              (q["V2"] + q["VIA_SPACE"]["via2"], "via2.size + via2.space_min (stacked via2)")])

        # ---- rails and taps
        rows = int(self.c["rail_via_rows"])
        if rows not in (1, 2):
            raise ValueError(f"rail_via_rows {rows}: 1 or 2")
        pick("RAIL_HW", [
            (v("metal1.width_min") / 2, "metal1.width_min"),
            (CO_H + v("enc.metal1_contact", "all", 0), "tap contact + enc.metal1_contact.all"),
            ((q["POWER_ROW_DY"] if rows == 2 else 0) + V1H + M_EXT,
             f"choice: {rows} via1 row(s) at +-POWER_ROW_DY, each cut M_EXT inside the rail"),
        ])
        pick("TAP_HW", [(v("active.width_min") / 2, "active.width_min"),
                        (CO / 2 + q["ACT_CO"], "contact + enc.active_contact.all")])
        TAP_HW, RAIL_HW = q["TAP_HW"], q["RAIL_HW"]
        pick("WELL_EXT", [(TAP_HW + v("active.enc_by_well_min"), "tap + active.enc_by_well_min")])
        tap_imp = v("implant.enc_active_min", default=0)
        pick("IMP_X", [(tap_imp, "implant.enc_active_min (tap active reaches the template edge)")])
        pick("IMP_BOT", [(RAIL_HW, "rail edge"), (TAP_HW + tap_imp, "tap + implant.enc_active_min")])
        dev_imp = max(v("implant.gate_endcap_enc_min"), v("implant.enc_active_min", default=0),
                      v("implant.space_to_opposite_active_min", default=0))
        y_imp_min = pick("Y_IMP_MIN", [
            (TAP_HW + tap_imp, "tap + implant.enc_active_min"),
            (TAP_HW + v("implant.space_to_opposite_active_min", default=0), "implant.space_to_opposite_active_min"),
            (COHI + v("implant.space_to_contact_min", default=0), "tap contact + implant.space_to_contact_min"),
            (-q["IMP_BOT"] + v("implant.width_min"), "implant.width_min (tap implant band)"),
        ])
        pick("POLY_EXT", [(v("poly.endcap_min"), "poly.endcap_min")])
        pick("Y_ACT", [
            (TAP_HW + v("active.space_min"), "tap + active.space_min"),
            (TAP_HW + v("active.space_np_min", default=0), "tap + active.space_np_min"),
            (y_imp_min + dev_imp, "implant boundary + max(implant.gate_endcap_enc, enc_active, space_to_opposite)"),
            (TAP_HW + v("poly.space_to_active_min") + q["POLY_EXT"], "tap + poly.space_to_active + endcap"),
            (RAIL_HW + v("metal1.space_min") + M_EXT - q["ACT_CO"], "rail + metal1.space_min to drain straps"),
            (y_imp_min + v("implant.space_to_contact_min", default=0) - q["ACT_CO"],
             "implant.space_to_contact_min to device contacts"),
        ])
        q["Y_IMP"] = q["Y_ACT"] - ceil_to(dev_imp, G)
        self.why["Y_IMP"] = {"value": q["Y_IMP"], "terms": [], "set_by": ["Y_ACT - device implant enclosure"]}

        # ---- drain track and gate-row clearances
        # The chain generator's dense power grid runs a metal2 strip along every rail over its via1/via2 rows
        # (+- POWER_ROW_DY): 2 x m2_hw tall, so it may count as wide metal2 (table.metal2_wide_space).
        m2_hw = (q["POWER_ROW_DY"] if rows == 2 else 0) + max(V1H, V2H, MW / 2)
        m2_strip_space = max([v("metal2.space_min")] + [t["space"] for t in (v("table.metal2_wide_space") or [])
                                                        if 2 * m2_hw > t["width"]])
        pick("T_D", [
            (RAIL_HW + v("metal1.space_min") + M_EXT + q["V1_LO"], "drain strap end (via1 + M_EXT) clears the rail"),
            (MW + v("metal2.space_min"), "metal2.space_min to a metal2 pad on the rail (power stacks)"),
            (m2_hw + m2_strip_space + MW / 2,
             f"dense power grid's rail metal2 strip ({2 * m2_hw:g} nm tall) + its metal2 spacing (wide-metal table) "
             "to the drain bar"),
        ])
        pick("GATE_CLEAR", [(MW / 2 + v("metal1.space_min"), "gate metal1 bar half + metal1.space_min")])
        q["T_G_MIN"] = q["T_D"] + MW + ceil_to(v("metal2.space_min"), G)
        self.why["T_G_MIN"] = {"value": q["T_G_MIN"], "terms": [], "set_by": ["T_D + MW + metal2.space_min"]}
        q["PAD_BELOW"], q["PAD_ABOVE"] = COLO + q["PAD_EY"], COHI + q["PAD_EY"]
        pick("POLY_ACT_SP", [(v("poly.space_to_active_min"), "poly.space_to_active_min")])
        pick("GATE_ACT_SP", [  # gate row center to the nearest active edge, beyond the poly pad
            (v("nwell.space_to_nactive_min", default=0), "nwell.space_to_nactive_min (wells change at the gate row)"),
            (v("active.enc_by_well_min"), "active.enc_by_well_min"),
            (v("implant.gate_endcap_enc_min"), "implant.gate_endcap_enc_min (implants change at the gate row)"),
            (v("implant.enc_active_min", default=0), "implant.enc_active_min"),
        ])
        q["STRAP_PAST_ACT"] = M_EXT - q["ACT_CO"]
        q["CMOS_OVERHEAD"] = 2 * (q["Y_ACT"] + q["STRAP_PAST_ACT"] + q["GATE_CLEAR"])

        # ---- device widths
        pick("W_MIN", [(v("active.width_min"), "active.width_min"),
                       (v("device.nmos", "w_min", 0), "device.nmos.w_min"),
                       (v("device.pmos", "w_min", 0), "device.pmos.w_min")])

        # ---- routing for the generator (rules.*)
        pick("M3_SPACE", [(v("metal3.space_min"), "metal3.space_min")])
        pick("VIA2_SPACE", [(v("via2.space_min"), "via2.space_min")])
        pick("M5_SPACE", [(v("metal5.space_min", default=0), "metal5.space_min")])
        strap_terms = [(v("metal4.width_min", default=0), "metal4.width_min"),
                       (v("metal5.width_min", default=0), "metal5.width_min")]
        for via, encs in (("V3", ("enc.metal4_via3",)), ("V4", ("enc.metal4_via4", "enc.metal5_via4"))):
            if via in q:
                for e in encs:
                    strap_terms.append((q[via] + 2 * v(e, "all", 0), f"{via} + 2 x {e}.all"))
        pick("STRAP_W", strap_terms, even=True)
        caps = [v(r) for r in ("metal4.width_max", "metal5.width_max") if v(r) is not None]
        if caps and q["STRAP_W"] > min(caps):
            raise ValueError(f"STRAP_W {q['STRAP_W']} exceeds the metal width maximum {min(caps)}")
        # ---- values the template code reads directly
        q["M1_SPACE"] = ceil_to(v("metal1.space_min"), G)
        q["M2_SPACE"] = ceil_to(v("metal2.space_min"), G)
        q["AREA_M1"] = v("metal1.area_min", default=0)
        q["AREA_M2"] = v("metal2.area_min", default=0)
        q["GDS_DB_UNIT"] = v("process.gds_db_unit")
        q["STRAP_POLICY"] = "drc_floor"
        self.why["STRAP_POLICY"] = {"value": "drc_floor", "terms": [],
                                    "set_by": ["STRAP_W is the DRC floor; electrical facts do not change it"]}
        return self


def derive(facts, choices=None):
    """facts: {role: {"value": ...}} (the "facts" mapping of a facts file)."""
    d = Derivation(facts, choices).run()
    return {"q": d.q, "why": d.why, "choices": d.c}
