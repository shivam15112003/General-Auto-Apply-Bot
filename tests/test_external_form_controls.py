import unittest

from external_form_controls import _location_option_matches, _us_country_option_matches


class ScopedLocationTests(unittest.TestCase):
    def test_country_aliases_are_limited_to_country_fields(self):
        self.assertTrue(_us_country_option_matches("Country", "U.S.A.", "United States"))
        self.assertFalse(_us_country_option_matches("Location", "U.S.A.", "United States"))
        self.assertFalse(_us_country_option_matches("Country", "United States Minor Outlying Islands", "USA"))

    def test_us_city_requires_a_matching_region_and_country(self):
        self.assertTrue(_location_option_matches("Tempe, AZ, USA", "Tempe, Arizona, United States"))
        self.assertFalse(_location_option_matches("Tempe, TX, USA", "Tempe, Arizona"))
        self.assertFalse(_location_option_matches("Tempe, AZ, CAN", "Tempe, Arizona"))

import external_form_controls as efc


class DisciplineFallbackTests(unittest.TestCase):
    def test_robotics_maps_to_engineering(self):
        # Live run 2026-11-02: Greenhouse "Discipline" rejected
        # "Robotics and Autonomous Systems" and the required field stayed
        # empty, stalling the whole Cadence form.
        options = [
            "Accounting",
            "Computer Science",
            "Engineering",
            "Mathematics",
            "Other",
        ]
        self.assertEqual(
            efc._closest_discipline_option("Robotics and Autonomous Systems", options),
            "Engineering",
        )

    def test_software_maps_to_computer_science(self):
        options = ["Engineering", "Computer Science", "Physics"]
        self.assertEqual(
            efc._closest_discipline_option("Software Engineering", options),
            "Computer Science",
        )

    def test_applied_math_maps_to_mathematics(self):
        options = ["Mathematics", "Statistics", "Other"]
        self.assertEqual(
            efc._closest_discipline_option("Applied Mathematics", options),
            "Mathematics",
        )

    def test_unrelated_value_has_no_fallback(self):
        options = ["Accounting", "Engineering", "Other"]
        self.assertEqual(
            efc._closest_discipline_option("Underwater Basket Weaving", options), ""
        )

    def test_missing_target_option_has_no_fallback(self):
        options = ["Accounting", "Other"]
        self.assertEqual(
            efc._closest_discipline_option("Robotics and Autonomous Systems", options),
            "",
        )


if __name__ == "__main__":
    unittest.main()
