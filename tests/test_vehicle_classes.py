"""Vehicle-class multipliers: the registry, resolution, factor lookup, scaling.

The rates artefact's ``vehicle_factors`` block is the source of truth for the
multipliers; the registry in erpmap.vehicle_classes must match it exactly, so a
future PDF that adds, renames or drops a class fails here loudly instead of
being silently dropped or guessed - the same hard-fail posture as the rates
parser's day-type gate. Scaling is deterministic: the published base rates come
in $0.50 steps and the factors are 0.5 / 1.0 / 1.5 / 2.0, so every class rate is
exact to the cent.
"""

import json
import unittest

from erpmap.paths import REPO_ROOT
from erpmap.vehicle_classes import (
    CLASS_SLUGS,
    LAYER_NAMES,
    VEHICLE_CLASSES,
    VehicleClassError,
    label_for,
    layer_name,
    resolve_vehicle_class,
    scaled_rate,
    slug_for,
    vehicle_class_names,
    vehicle_factor,
)

RATES_PATH = REPO_ROOT / "data" / "erp" / "gantry-rates-2026-11-23.json"


def load_factors():
    data = json.loads(RATES_PATH.read_text(encoding="utf-8"))
    return data["vehicle_factors"]


class RegistryMatchesTheArtefactTests(unittest.TestCase):
    """The registry canaries the committed rates artefact's vehicle_factors."""

    def test_registry_keys_match_the_artefact_exactly(self):
        self.assertEqual(set(VEHICLE_CLASSES), set(load_factors()))

    def test_every_artefact_factor_is_a_positive_number(self):
        for key, factor in load_factors().items():
            with self.subTest(key=key):
                self.assertIsInstance(factor, (int, float))
                self.assertGreater(float(factor), 0.0)

    def test_registry_is_ordered_by_multiplier_ascending(self):
        factors = load_factors()
        ordered = [factors[key] for key in vehicle_class_names()]
        self.assertEqual(ordered, sorted(ordered))

    def test_every_class_has_a_label_and_slug(self):
        for key in vehicle_class_names():
            with self.subTest(key=key):
                self.assertTrue(label_for(key).strip())
                self.assertTrue(slug_for(key).strip())

    def test_slugs_are_unique_and_filesystem_safe(self):
        slugs = list(CLASS_SLUGS.values())
        self.assertEqual(len(slugs), len(set(slugs)))
        for slug in slugs:
            self.assertRegex(slug, r"^[a-z0-9_-]+$")


class ResolveVehicleClassTests(unittest.TestCase):
    def setUp(self):
        self.factors = load_factors()

    def test_canonical_keys_resolve(self):
        for key in vehicle_class_names():
            with self.subTest(key=key):
                self.assertEqual(resolve_vehicle_class(key, self.factors), key)

    def test_case_and_punctuation_insensitive(self):
        self.assertEqual(resolve_vehicle_class("Motorcycle"), "motorcycle")
        self.assertEqual(resolve_vehicle_class("MOTORCYCLE"), "motorcycle")
        self.assertEqual(resolve_vehicle_class("  heavy  goods  vehicle  "), "heavy_good_vehicle_small_bus")
        self.assertEqual(resolve_vehicle_class("Very-Heavy-Goods-Vehicle"), "very_heavy_good_vehicle_big_bus")

    def test_short_aliases_resolve(self):
        self.assertEqual(resolve_vehicle_class("car", self.factors), "passenger_car_light_good_taxi")
        self.assertEqual(resolve_vehicle_class("moto", self.factors), "motorcycle")
        self.assertEqual(resolve_vehicle_class("hgv", self.factors), "heavy_good_vehicle_small_bus")
        self.assertEqual(resolve_vehicle_class("vhg", self.factors), "very_heavy_good_vehicle_big_bus")

    def test_ambiguous_vehicle_aliases_are_rejected(self):
        # "truck"/"lorry" fit either the heavy (x1.5) or very heavy (x2.0)
        # class; mapping them low would understate the charge, so they are not
        # accepted - callers must use the unambiguous hgv / vhg.
        for ambiguous in ("truck", "lorry"):
            with self.subTest(alias=ambiguous), self.assertRaises(VehicleClassError):
                resolve_vehicle_class(ambiguous, self.factors)

    def test_display_label_resolves(self):
        self.assertEqual(resolve_vehicle_class("Very heavy goods vehicle"), "very_heavy_good_vehicle_big_bus")
        self.assertEqual(
            resolve_vehicle_class("Passenger car / taxi / light goods vehicle"), "passenger_car_light_good_taxi"
        )

    def test_unknown_class_fails_loudly_and_lists_options(self):
        with self.assertRaises(VehicleClassError) as ctx:
            resolve_vehicle_class("spacecraft", self.factors)
        message = str(ctx.exception)
        self.assertIn("spacecraft", message)
        for key in vehicle_class_names():
            self.assertIn(key, message)

    def test_empty_name_fails_loudly(self):
        for bad in ("", "   ", None, 42):
            with self.subTest(bad=bad), self.assertRaises(VehicleClassError):
                resolve_vehicle_class(bad, self.factors)

    def test_resolving_against_a_factor_less_artefact_fails(self):
        # The key is valid, but the artefact does not publish it: refuse rather
        # than invent a multiplier.
        with self.assertRaises(VehicleClassError):
            resolve_vehicle_class("motorcycle", {"car": 1.0})


class VehicleFactorTests(unittest.TestCase):
    def setUp(self):
        self.factors = load_factors()

    def test_published_factors(self):
        self.assertEqual(vehicle_factor("motorcycle", self.factors), 0.5)
        self.assertEqual(vehicle_factor("passenger_car_light_good_taxi", self.factors), 1.0)
        self.assertEqual(vehicle_factor("heavy_good_vehicle_small_bus", self.factors), 1.5)
        self.assertEqual(vehicle_factor("very_heavy_good_vehicle_big_bus", self.factors), 2.0)

    def test_missing_block_fails(self):
        with self.assertRaises(VehicleClassError):
            vehicle_factor("motorcycle", None)

    def test_missing_key_fails(self):
        with self.assertRaises(VehicleClassError):
            vehicle_factor("motorcycle", {"passenger_car_light_good_taxi": 1.0})

    def test_non_numeric_factor_fails(self):
        with self.assertRaises(VehicleClassError):
            vehicle_factor("motorcycle", {"motorcycle": "half"})

    def test_non_positive_factor_fails(self):
        with self.assertRaises(VehicleClassError):
            vehicle_factor("motorcycle", {"motorcycle": 0})

    def test_non_finite_and_boolean_factors_fail(self):
        # NaN / infinity would render as "S$nan"/"S$inf" in outputs, and a bool
        # would sneak a silent x1.0 through float(); every one must fail loudly.
        for bad in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(bad=bad), self.assertRaises(VehicleClassError):
                vehicle_factor("motorcycle", {"motorcycle": bad})

    def test_unknown_key_fails(self):
        with self.assertRaises(VehicleClassError):
            vehicle_factor("spacecraft", self.factors)


class ScaledRateTests(unittest.TestCase):
    def test_published_factors_scale_exactly_to_the_cent(self):
        # $0.50-step base rates x 0.5 / 1.0 / 1.5 / 2.0 are all exact to cents.
        for base in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0):
            for factor in (0.5, 1.0, 1.5, 2.0):
                with self.subTest(base=base, factor=factor):
                    scaled = scaled_rate(base, factor)
                    self.assertEqual(scaled, round(scaled, 2))
                    self.assertAlmostEqual(scaled, base * factor, places=10)

    def test_specific_class_rates(self):
        self.assertEqual(scaled_rate(2.5, 0.5), 1.25)  # motorcycle
        self.assertEqual(scaled_rate(2.5, 1.0), 2.5)  # car base
        self.assertEqual(scaled_rate(2.5, 1.5), 3.75)  # HGV
        self.assertEqual(scaled_rate(2.5, 2.0), 5.0)  # VHG

    def test_zero_and_determinism(self):
        self.assertEqual(scaled_rate(0.0, 1.5), 0.0)
        self.assertEqual(scaled_rate(3.3, 1.5), scaled_rate(3.3, 1.5))  # same inputs, same cents


class LookupHelpersTests(unittest.TestCase):
    def test_label_for_known_and_unknown(self):
        self.assertEqual(label_for("motorcycle"), "Motorcycle")
        with self.assertRaises(VehicleClassError):
            label_for("spacecraft")

    def test_slug_for_known_and_unknown(self):
        self.assertEqual(slug_for("passenger_car_light_good_taxi"), "car")
        with self.assertRaises(VehicleClassError):
            slug_for("spacecraft")

    def test_vehicle_class_names_is_ordered(self):
        self.assertEqual(
            vehicle_class_names(),
            [
                "motorcycle",
                "passenger_car_light_good_taxi",
                "heavy_good_vehicle_small_bus",
                "very_heavy_good_vehicle_big_bus",
            ],
        )


class LayerNameTests(unittest.TestCase):
    """Per-class My Maps layer names — create-if-missing matches on these."""

    def test_layer_names_cover_every_class(self):
        self.assertEqual(set(LAYER_NAMES), set(VEHICLE_CLASSES))

    def test_layer_names_are_date_free_and_stable(self):
        # create-if-missing matches on the name, so it must not carry the
        # effective date - a new rates revision must not orphan the layer.
        for key, name in LAYER_NAMES.items():
            with self.subTest(key=key):
                self.assertEqual(layer_name(key), name)
                self.assertTrue(name.startswith("ERP · "))
                self.assertNotIn("202", name)  # no year in a layer name

    def test_layer_name_unknown_fails(self):
        with self.assertRaises(VehicleClassError):
            layer_name("spacecraft")


if __name__ == "__main__":
    unittest.main()
