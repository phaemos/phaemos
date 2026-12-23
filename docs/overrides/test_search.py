import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from check_site import check_search_index


class SearchIndexTests(unittest.TestCase):
    def check_locations(self, *locations):
        with TemporaryDirectory() as folder:
            site = Path(folder)
            (site / "index.html").touch()
            (site / "reference").mkdir()
            (site / "reference" / "index.html").touch()
            (site / "search").mkdir()
            entries = [{"location": location, "title": "Telemetry"} for location in locations]
            (site / "search" / "search_index.json").write_text(json.dumps({"docs": entries}), encoding="utf-8")
            return check_search_index(folder)[1]

    def test_accepts_links_to_the_home_page_and_sections(self):
        self.assertEqual(self.check_locations("", "#overview", "reference/#readings"), [])

    def test_rejects_an_index_with_a_missing_destination_even_when_search_finds_hits(self):
        failures = self.check_locations("", "reference/", "removed/#readings")
        self.assertTrue(any("removed/" in message for message in failures))

    def test_rejects_a_result_without_a_location(self):
        self.assertTrue(self.check_locations(None))
