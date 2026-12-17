"""Vehicle-class multipliers for ERP rate display.

The LTA 1PCU base-rate table (parsed by :mod:`erpmap.pipeline.pdf_rates`)
publishes one base rate per gantry per PCU - 1 PCU being a car, taxi or light
goods vehicle - plus a multiplier for every other vehicle class::

    motorcycle                            x0.5
    passenger_car_light_good_taxi         x1.0   (the base rate itself)
    heavy_good_vehicle_small_bus          x1.5
    very_heavy_good_vehicle_big_bus       x2.0

This module is the single source of truth for those four classes: their
canonical factor keys (exactly the keys of the rates artefact's
``vehicle_factors`` block), display labels, short command-line aliases, and the
deterministic scaling of a base rate to a class rate. Renderers
(:mod:`erpmap.sync`, :mod:`erpmap.pipeline.preview_map`) import it so every
surface shows the same numbers for the same class.

Standard library only; deterministic; no I/O. Every lookup fails loudly with
:class:`VehicleClassError` on an unknown class or a factor missing from the
rates artefact: a future PDF that adds, renames or drops a class must surface
here instead of being silently dropped or guessed - the same hard-fail posture
as the rates parser's day-type gate.
"""

from __future__ import annotations

import math
import re

__all__ = [
    "CLASS_SLUGS",
    "LAYER_NAMES",
    "VEHICLE_CLASSES",
    "VehicleClassError",
    "label_for",
    "layer_name",
    "resolve_vehicle_class",
    "scaled_rate",
    "slug_for",
    "vehicle_class_names",
    "vehicle_factor",
]


class VehicleClassError(ValueError):
    """An unknown vehicle class, or a factor missing from the rates artefact."""


# Canonical factor keys, in the rates artefact's ``vehicle_factors`` block,
# ordered by multiplier ascending. The keys must match the artefact exactly -
# tests/test_vehicle_classes.py canaries them against the committed rates file.
VEHICLE_CLASSES: dict[str, str] = {
    "motorcycle": "Motorcycle",
    "passenger_car_light_good_taxi": "Passenger car / taxi / light goods vehicle",
    "heavy_good_vehicle_small_bus": "Heavy goods vehicle",
    "very_heavy_good_vehicle_big_bus": "Very heavy goods vehicle",
}

# Short, unambiguous slugs for file names (per-class preview outputs).
CLASS_SLUGS: dict[str, str] = {
    "motorcycle": "motorcycle",
    "passenger_car_light_good_taxi": "car",
    "heavy_good_vehicle_small_bus": "hgv",
    "very_heavy_good_vehicle_big_bus": "vhg",
}

# My Maps layer names for the per-class layers. create-if-missing matches on
# these, so they carry no effective date - a re-run finds the same layer instead
# of creating a duplicate when the rates revision changes.
LAYER_NAMES: dict[str, str] = {
    "motorcycle": "ERP · Motorcycles",
    "passenger_car_light_good_taxi": "ERP · Cars",
    "heavy_good_vehicle_small_bus": "ERP · Heavy goods",
    "very_heavy_good_vehicle_big_bus": "ERP · Very heavy",
}

# Friendly command-line aliases. Deliberately excludes ambiguous terms: a bare
# "bus" could mean the small-bus or the big-bus class, and "truck"/"lorry" fit
# either the heavy (x1.5) or the very heavy (x2.0) class. Guessing low would
# understate the charge, so those callers must use the unambiguous hgv / vhg.
_CLASS_ALIASES: dict[str, str] = {
    "moto": "motorcycle",
    "motorbike": "motorcycle",
    "car": "passenger_car_light_good_taxi",
    "pcu": "passenger_car_light_good_taxi",
    "taxi": "passenger_car_light_good_taxi",
    "lgv": "passenger_car_light_good_taxi",
    "hgv": "heavy_good_vehicle_small_bus",
    "vhg": "very_heavy_good_vehicle_big_bus",
    "bigbus": "very_heavy_good_vehicle_big_bus",
}


def _normalize(name: str) -> str:
    """Lower-case, collapse runs of non-alphanumerics to single underscores."""
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def vehicle_class_names() -> list[str]:
    """The canonical factor keys, ordered by multiplier ascending."""
    return list(VEHICLE_CLASSES)


def label_for(key: str) -> str:
    """The human-readable class name for a canonical factor key."""
    try:
        return VEHICLE_CLASSES[key]
    except KeyError:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(VEHICLE_CLASSES)}") from None


def slug_for(key: str) -> str:
    """The short file-name slug for a canonical factor key."""
    try:
        return CLASS_SLUGS[key]
    except KeyError:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(CLASS_SLUGS)}") from None


def layer_name(key: str) -> str:
    """The My Maps layer name for a vehicle class (create-if-missing matches on this)."""
    try:
        return LAYER_NAMES[key]
    except KeyError:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(VEHICLE_CLASSES)}") from None


def resolve_vehicle_class(name: str, factors: dict | None = None) -> str:
    """Map a user-supplied class name to its canonical factor key.

    Accepts the factor key, a short alias, or the display label (case and
    punctuation insensitive). When ``factors`` - the rates artefact's
    ``vehicle_factors`` - is given, the resolved key must also carry a usable
    factor there. Unknown classes fail loudly with the valid options listed.
    """
    if not isinstance(name, str) or not name.strip():
        raise VehicleClassError("vehicle class name is empty")
    norm = _normalize(name)
    key = _CLASS_ALIASES.get(norm)
    if key is None:
        for candidate, label in VEHICLE_CLASSES.items():
            if norm in (_normalize(candidate), _normalize(label)):
                key = candidate
                break
    if key is None:
        raise VehicleClassError(
            f"unknown vehicle class {name!r}. Valid classes: {', '.join(VEHICLE_CLASSES)}. "
            f"Short aliases: {', '.join(sorted(_CLASS_ALIASES))}."
        )
    if factors is not None:
        vehicle_factor(key, factors)  # validate against the artefact before trusting the name
    return key


def vehicle_factor(key: str, factors: dict | None) -> float:
    """The multiplier for a canonical class key, read from the rates artefact.

    ``factors`` is the artefact's ``vehicle_factors`` block. A missing block, a
    missing key, a non-numeric value, a non-finite value (NaN / infinity) or a
    non-positive factor all fail loudly: a class rate is only ever published as
    base x a real, finite, positive multiplier. Booleans are rejected too -
    ``float(True)`` would otherwise sneak a silent x1.0 through.
    """
    if key not in VEHICLE_CLASSES:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(VEHICLE_CLASSES)}")
    if not isinstance(factors, dict):
        raise VehicleClassError("rates artefact has no vehicle_factors block; cannot scale rates to a vehicle class")
    if key not in factors:
        raise VehicleClassError(
            f"vehicle factor {key!r} is missing from the rates artefact's vehicle_factors "
            f"(published: {', '.join(sorted(factors))})"
        )
    raw = factors[key]
    if isinstance(raw, bool):
        raise VehicleClassError(f"vehicle factor for {key!r} is not a number: {raw!r}")
    try:
        factor = float(raw)
    except (TypeError, ValueError):
        raise VehicleClassError(f"vehicle factor for {key!r} is not a number: {raw!r}") from None
    if not math.isfinite(factor):
        raise VehicleClassError(f"vehicle factor for {key!r} is not a finite number: {raw!r}")
    if factor <= 0:
        raise VehicleClassError(f"vehicle factor for {key!r} must be positive, got {factor!r}")
    return factor


def scaled_rate(base_rate: float, factor: float) -> float:
    """``base_rate`` x ``factor``, rounded to whole cents.

    The published base rates come in $0.50 steps and the published factors are
    0.5 / 1.0 / 1.5 / 2.0, so every product is already exact to the cent; the
    round only guards a future revision that publishes finer base rates. Rounding
    is deterministic (same inputs -> same cents), which is what the byte-reproducible
    pipeline outputs require.
    """
    return round(base_rate * factor, 2)
