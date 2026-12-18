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
    pass


VEHICLE_CLASSES: dict[str, str] = {
    "motorcycle": "Motorcycle",
    "passenger_car_light_good_taxi": "Passenger car / taxi / light goods vehicle",
    "heavy_good_vehicle_small_bus": "Heavy goods vehicle",
    "very_heavy_good_vehicle_big_bus": "Very heavy goods vehicle",
}

CLASS_SLUGS: dict[str, str] = {
    "motorcycle": "motorcycle",
    "passenger_car_light_good_taxi": "car",
    "heavy_good_vehicle_small_bus": "hgv",
    "very_heavy_good_vehicle_big_bus": "vhg",
}

LAYER_NAMES: dict[str, str] = {
    "motorcycle": "ERP · Motorcycles",
    "passenger_car_light_good_taxi": "ERP · Cars",
    "heavy_good_vehicle_small_bus": "ERP · Heavy goods",
    "very_heavy_good_vehicle_big_bus": "ERP · Very heavy",
}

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
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def vehicle_class_names() -> list[str]:
    return list(VEHICLE_CLASSES)


def label_for(key: str) -> str:
    try:
        return VEHICLE_CLASSES[key]
    except KeyError:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(VEHICLE_CLASSES)}") from None


def slug_for(key: str) -> str:
    try:
        return CLASS_SLUGS[key]
    except KeyError:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(CLASS_SLUGS)}") from None


def layer_name(key: str) -> str:
    try:
        return LAYER_NAMES[key]
    except KeyError:
        raise VehicleClassError(f"unknown vehicle class {key!r}; valid: {', '.join(VEHICLE_CLASSES)}") from None


def resolve_vehicle_class(name: str, factors: dict | None = None) -> str:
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
        vehicle_factor(key, factors)
    return key


def vehicle_factor(key: str, factors: dict | None) -> float:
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
    return round(base_rate * factor, 2)
