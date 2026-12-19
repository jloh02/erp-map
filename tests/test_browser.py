import unittest

from erpmap.browser import (
    _card_check_js,
    _is_dashboard,
    apple_script_string,
    new_editor_mids,
    parse_editor_url,
)


class ParseEditorUrlTests(unittest.TestCase):
    def test_extracts_mid_from_editor_url(self):
        mid = "1AbCdEf0123456789AbCdEf0123456789"
        url = f"https://www.google.com/maps/d/u/0/edit?mid={mid}"
        self.assertEqual(parse_editor_url(url), mid)

    def test_stops_mid_at_extra_parameters(self):
        mid = "1AbCdEf0123456789AbCdEf0123456789"
        url = f"https://www.google.com/maps/d/u/0/edit?mid={mid}&usp=sharing"
        self.assertEqual(parse_editor_url(url), mid)

    def test_accepts_editor_url_without_u_segment(self):
        mid = "1AbCdEf0123456789AbCdEf0123456789"
        url = f"https://www.google.com/maps/d/edit?mid={mid}"
        self.assertEqual(parse_editor_url(url), mid)

    def test_dashboard_url_has_no_mid(self):
        self.assertIsNone(parse_editor_url("https://www.google.com/maps/d/u/0/"))

    def test_other_hosts_are_ignored(self):
        self.assertIsNone(parse_editor_url("https://example.com/maps/d/u/0/edit?mid=x"))


class NewEditorMidsTests(unittest.TestCase):
    def test_detects_mid_absent_from_known_set(self):
        known = {"1Known000000000000000000000000aa"}
        known_url = "https://www.google.com/maps/d/u/0/edit?mid=1Known000000000000000000000000aa"
        new_url = "https://www.google.com/maps/d/u/0/edit?mid=1New00000000000000000000000000bb"
        self.assertEqual(new_editor_mids(known, [known_url, new_url]), {new_url.split("mid=")[1]: new_url})

    def test_no_new_mids_returns_empty(self):
        known = {"1Known000000000000000000000000aa"}
        known_url = "https://www.google.com/maps/d/u/0/edit?mid=1Known000000000000000000000000aa"
        self.assertEqual(new_editor_mids(known, [known_url]), {})


class EditorUrlAndMatcherTests(unittest.TestCase):
    def test_mid_not_first_parameter_matches(self):
        mid = "1AbCdEf0123456789AbCdEf0123456789"
        url = f"https://www.google.com/maps/d/u/0/edit?hl=en&mid={mid}"
        self.assertEqual(parse_editor_url(url), mid)

    def test_dashboard_match_requires_u0_and_excludes_views(self):
        self.assertTrue(_is_dashboard("https://www.google.com/maps/d/u/0/"))
        self.assertFalse(_is_dashboard("https://www.google.com/maps/d/u/1/"))
        self.assertFalse(_is_dashboard("https://www.google.com/maps/d/u/0/edit?mid=x"))
        self.assertFalse(_is_dashboard("https://www.google.com/maps/d/u/0/viewer?mid=x"))
        self.assertFalse(_is_dashboard("https://example.com/maps/d/u/0/"))

    def test_card_check_uses_exact_attribute_match(self):
        mid = "1AbCdEf0123456789AbCdEf0123456789"
        js = _card_check_js(mid)
        self.assertIn(f'div[data-mid="{mid}"]', js)
        self.assertNotIn("*=", js)

    def test_apple_script_escaping_round_trip(self):
        self.assertEqual(apple_script_string('a"b\\c\rd\ne'), 'a\\"b\\\\cd\\ne')


if __name__ == "__main__":
    unittest.main()
