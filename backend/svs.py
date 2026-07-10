"""Sound Velocity in water calculators.

- Mackenzie (1981): seawater, valid 2-30 degC, 25-40 PSU, 0-8000 m.
- Marczak (1997): pure/fresh water, valid 0-95 degC (atmospheric pressure).

The tool blends: salinity > 5 PSU -> Mackenzie, otherwise Marczak
(Mackenzie is not calibrated for near-zero salinity).
"""

WATER_PRESETS = {
    "sea":      {"salinity_psu": 35.0, "label": "Sea water"},
    "brackish": {"salinity_psu": 15.0, "label": "Brackish / estuary"},
    "river":    {"salinity_psu": 0.0,  "label": "River"},
    "lake":     {"salinity_psu": 0.0,  "label": "Lake"},
    "pool":     {"salinity_psu": 0.3,  "label": "Pool (chlorinated)"},
    "custom":   {"salinity_psu": None, "label": "Custom"},
}


def mackenzie_1981(temp_c: float, salinity_psu: float, depth_m: float) -> float:
    """Speed of sound in seawater [m/s]."""
    T, S, D = temp_c, salinity_psu, depth_m
    return (1448.96
            + 4.591 * T
            - 5.304e-2 * T ** 2
            + 2.374e-4 * T ** 3
            + 1.340 * (S - 35.0)
            + 1.630e-2 * D
            + 1.675e-7 * D ** 2
            - 1.025e-2 * T * (S - 35.0)
            - 7.139e-13 * T * D ** 3)


def marczak_1997(temp_c: float) -> float:
    """Speed of sound in pure water [m/s]."""
    T = temp_c
    return (1.402385e3
            + 5.038813 * T
            - 5.799136e-2 * T ** 2
            + 3.287156e-4 * T ** 3
            - 1.398845e-6 * T ** 4
            + 2.787860e-9 * T ** 5)


def sound_speed(temp_c: float, salinity_psu: float = 0.0, depth_m: float = 0.0,
                water_type: str | None = None) -> dict:
    """Compute speed of sound. Returns dict with m/s, mm/s and formula used."""
    if water_type and water_type in WATER_PRESETS:
        preset = WATER_PRESETS[water_type]["salinity_psu"]
        if preset is not None:
            salinity_psu = preset
    salinity_psu = max(0.0, float(salinity_psu))
    temp_c = float(temp_c)
    depth_m = max(0.0, float(depth_m))

    if salinity_psu > 5.0:
        c = mackenzie_1981(temp_c, salinity_psu, depth_m)
        formula = "Mackenzie 1981"
    else:
        c = marczak_1997(temp_c)
        # first-order salinity correction (~1.34 m/s per PSU) + depth term
        c += 1.340 * salinity_psu + 1.630e-2 * depth_m
        formula = "Marczak 1997 (+S,D correction)"
    return {
        "speed_ms": round(c, 2),
        "speed_mms": int(round(c * 1000)),
        "formula": formula,
        "temp_c": temp_c,
        "salinity_psu": salinity_psu,
        "depth_m": depth_m,
    }
