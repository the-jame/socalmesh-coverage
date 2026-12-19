"""Terrain-aware RF propagation, ported from MeshMonitor's rf/propagation.ts.

Model: free-space loss + earth curvature + first-Fresnel-zone clearance +
single-knife-edge diffraction + ITU-R P.526 smooth-earth diffraction.

This is a prediction, not a measurement. It does not model buildings, foliage,
multipath, or interference.
"""

from __future__ import annotations

import math

EARTH_RADIUS_M = 6_371_000.0
SPEED_OF_LIGHT_MPS = 299_792_458.0
DEFAULT_K_FACTOR = 4.0 / 3.0


def wavelength_m(frequency_hz: float) -> float:
    return SPEED_OF_LIGHT_MPS / frequency_hz


def fresnel_radius_m(wavelength: float, d1: float, d2: float, total: float) -> float:
    if total <= 0 or d1 < 0 or d2 < 0:
        return 0.0
    return math.sqrt((wavelength * d1 * d2) / total)


def earth_bulge_m(d1: float, d2: float, k_factor: float = DEFAULT_K_FACTOR) -> float:
    if d1 <= 0 or d2 <= 0:
        return 0.0
    return (d1 * d2) / (2.0 * k_factor * EARTH_RADIUS_M)


def free_space_loss_db(distance_m: float, wavelength: float) -> float:
    if distance_m <= 0 or wavelength <= 0:
        return 0.0
    return max(0.0, 20.0 * math.log10((4.0 * math.pi * distance_m) / wavelength))


def knife_edge_loss_db(v: float) -> float:
    if not math.isfinite(v) or v <= -0.7:
        return 0.0
    return 6.9 + 20.0 * math.log10(math.sqrt((v - 0.1) ** 2 + 1.0) + v - 0.1)


def _max_edge(samples: list[dict], lo: int, hi: int, start_alt: float, end_alt: float, wavelength: float, k_factor: float):
    total = samples[hi]["distance"] - samples[lo]["distance"]
    best_v = -math.inf
    best_index = None
    for i in range(lo + 1, hi):
        elevation = samples[i].get("elevation")
        if elevation is None:
            continue
        d1 = samples[i]["distance"] - samples[lo]["distance"]
        d2 = total - d1
        if d1 <= 0 or d2 <= 0:
            continue
        los = start_alt + ((end_alt - start_alt) * d1) / total
        obstruction = elevation + earth_bulge_m(d1, d2, k_factor)
        h = obstruction - los
        r1 = fresnel_radius_m(wavelength, d1, d2, total)
        if r1 > 0:
            v = (h * math.sqrt(2.0)) / r1
        else:
            v = math.inf if h > 0 else -math.inf
        if v > best_v:
            best_v = v
            best_index = i
    return best_v, best_index


def deygout_loss_db(
    samples: list[dict],
    wavelength: float,
    tx_alt: float,
    rx_alt: float,
    k_factor: float = DEFAULT_K_FACTOR,
    depth: int = 2,
    guard_m: float = 1500.0,
) -> float:
    """Multi-edge diffraction (Deygout).

    A single worst-edge model charges one ridge. Real terrain across the Chino
    Hills has several ridges, so Deygout adds the dominant edges on the left and
    right sub-paths. A guard band near either endpoint avoids the known Deygout
    failure where a terminal ridge (for example Potato Mountain next to SPUD) is
    counted twice and over-penalized by 15-20 dB.
    """

    def recurse(lo: int, hi: int, start_alt: float, end_alt: float, level: int) -> float:
        v, index = _max_edge(samples, lo, hi, start_alt, end_alt, wavelength, k_factor)
        if index is None or v <= -0.7:
            return 0.0
        loss = knife_edge_loss_db(v)
        if level <= 0:
            return loss
        elevation = samples[index].get("elevation")
        if elevation is None:
            return loss
        left_len = samples[index]["distance"] - samples[lo]["distance"]
        right_len = samples[hi]["distance"] - samples[index]["distance"]
        if left_len < guard_m and right_len < guard_m:
            return loss
        added = loss
        # A terminal ridge should not suppress the ridges on the long side of
        # the path (the Chino Hills problem). Skip only the short side.
        if left_len >= guard_m:
            added += recurse(lo, index, start_alt, elevation, level - 1)
        if right_len >= guard_m:
            added += recurse(index, hi, elevation, end_alt, level - 1)
        return added

    return recurse(0, len(samples) - 1, tx_alt, rx_alt, depth)


def spherical_earth_diffraction_loss_db(
    distance_m: float,
    frequency_hz: float,
    tx_height_m: float,
    rx_height_m: float,
    k_factor: float = DEFAULT_K_FACTOR,
) -> float:
    """ITU-R P.526-14 section 3.1.1 smooth-earth diffraction loss (dB, >= 0)."""
    if distance_m <= 0 or frequency_hz <= 0:
        return 0.0

    min_effective_height_m = 0.5
    h1 = max(tx_height_m, min_effective_height_m)
    h2 = max(rx_height_m, min_effective_height_m)

    d_los_m = math.sqrt(2.0 * k_factor * EARTH_RADIUS_M) * (math.sqrt(h1) + math.sqrt(h2))
    if distance_m <= d_los_m:
        return 0.0

    ae_km = (k_factor * EARTH_RADIUS_M) / 1000.0
    f_mhz = frequency_hz / 1e6
    d_km = distance_m / 1000.0

    x = 2.188 * (f_mhz ** (1.0 / 3.0)) * (ae_km ** (-2.0 / 3.0)) * d_km

    def y_of(h: float) -> float:
        return 9.575e-3 * (f_mhz ** (2.0 / 3.0)) * (ae_km ** (-1.0 / 3.0)) * h

    if x >= 1.6:
        f_term = 11.0 + 10.0 * math.log10(x) - 17.6 * x
    else:
        f_term = -20.0 * math.log10(x) - 5.6488 * (x ** 1.425)

    def gain_g(h: float) -> float:
        y = y_of(h)
        if y > 2.0:
            return 17.6 * math.sqrt(y - 1.1) - 5.0 * math.log10(y - 1.1) - 8.0
        arg = y + 0.1 * (y ** 3)
        return 20.0 * math.log10(arg) if arg > 0 else -math.inf

    e_db = f_term + gain_g(h1) + gain_g(h2)
    return max(0.0, -e_db)


def evaluate_link(
    samples: list[dict],
    frequency_hz: float,
    tx_height_m: float,
    rx_height_m: float,
    tx_power_dbm: float,
    tx_gain_dbi: float,
    rx_gain_dbi: float,
    losses_db: float,
    sensitivity_dbm: float,
    clutter_loss_db: float = 0.0,
    k_factor: float = DEFAULT_K_FACTOR,
    diffraction_depth: int = 2,
) -> dict:
    """Evaluate a point-to-point link over a terrain profile.

    ``samples`` must run from the transmitter to the receiver, each with
    ``distance`` (metres) and ``elevation`` (metres, or None for a DEM gap).
    """
    wavelength = wavelength_m(frequency_hz)
    total = samples[-1]["distance"] if samples else 0.0
    tx_ground = samples[0].get("elevation") or 0.0 if samples else 0.0
    rx_ground = samples[-1].get("elevation") or 0.0 if samples else 0.0
    tx_alt = tx_ground + tx_height_m
    rx_alt = rx_ground + rx_height_m

    has_data_gaps = any(s.get("elevation") is None for s in samples)
    worst_clearance_ratio = None
    worst_v = -math.inf

    for i in range(1, max(1, len(samples) - 1)):
        s = samples[i]
        elevation = s.get("elevation")
        if elevation is None:
            has_data_gaps = True
            continue
        d1 = s["distance"]
        d2 = total - d1
        if d1 <= 0 or d2 <= 0:
            continue

        los_alt = tx_alt + ((rx_alt - tx_alt) * d1) / total
        obstruction_alt = elevation + earth_bulge_m(d1, d2, k_factor)
        h = obstruction_alt - los_alt
        r1 = fresnel_radius_m(wavelength, d1, d2, total)

        if r1 > 0:
            clearance_ratio = -h / r1
        else:
            clearance_ratio = -math.inf if h > 0 else math.inf

        if worst_clearance_ratio is None or clearance_ratio < worst_clearance_ratio:
            worst_clearance_ratio = clearance_ratio

        if r1 > 0:
            v = (h * math.sqrt(2.0)) / r1
        else:
            v = math.inf if h > 0 else -math.inf
        if v > worst_v:
            worst_v = v

    deygout = deygout_loss_db(
        samples, wavelength, tx_alt, rx_alt, k_factor, depth=diffraction_depth
    )
    spherical = spherical_earth_diffraction_loss_db(total, frequency_hz, tx_alt, rx_alt, k_factor)
    diffraction_loss_db = max(deygout, spherical)

    # Knife-edge/Deygout loss is optimistic for broad ridges and the vegetation
    # on them. Once the obstruction is deeper than half a Fresnel zone, charge
    # extra loss so a hill cannot look like a usable path.
    blockage_penalty_db = 0.0
    if worst_clearance_ratio is not None and worst_clearance_ratio < -0.5:
        blockage_penalty_db = min(
            30.0, 8.0 * (-worst_clearance_ratio - 0.5)
        )

    fspl = free_space_loss_db(total, wavelength)
    received_power_dbm = (
        tx_power_dbm
        + tx_gain_dbi
        + rx_gain_dbi
        - losses_db
        - fspl
        - diffraction_loss_db
        - clutter_loss_db
        - blockage_penalty_db
    )
    margin_db = received_power_dbm - sensitivity_dbm

    return {
        "closes": margin_db >= 0,
        "distanceM": total,
        "freeSpaceLossDb": round(fspl, 2),
        "diffractionLossDb": round(diffraction_loss_db, 2),
        "blockagePenaltyDb": round(blockage_penalty_db, 2),
        "deygoutLossDb": round(deygout, 2),
        "clutterLossDb": round(clutter_loss_db, 2),
        "receivedPowerDbm": round(received_power_dbm, 2),
        "marginDb": round(margin_db, 2),
        "worstClearanceRatio": None
        if worst_clearance_ratio is None
        else round(worst_clearance_ratio, 3),
        "hasDataGaps": has_data_gaps,
    }


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = EARTH_RADIUS_M
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def destination_point(lat: float, lon: float, bearing_deg: float, distance_m: float) -> tuple[float, float]:
    """Great-circle destination point, metres."""
    r = EARTH_RADIUS_M
    bearing = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    angular = distance_m / r

    lat2 = math.asin(
        math.sin(lat1) * math.cos(angular)
        + math.cos(lat1) * math.sin(angular) * math.cos(bearing)
    )
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(angular) * math.cos(lat1),
        math.cos(angular) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0
