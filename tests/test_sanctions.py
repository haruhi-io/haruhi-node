"""OFAC SDN address screening (gateway/sanctions.py)."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gateway import sanctions
from gateway.sanctions import SanctionsList, parse_sdn_csv

# Shaped like rows of OFAC's SDN.CSV: the addresses sit in the remarks field.
SAMPLE = (
    '36216,"EXAMPLE, Person","individual","CYBER2",-0- ,'
    '"DOB 1 Jan 1990; Digital Currency Address - XBT 1ExAmPLEbtcAddr9; '
    'Digital Currency Address - ETH 0xAbCdEf0123456789; alt. Digital Currency Address - XBT bc1qexample"\n'
    '36217,"OTHER CO","-0- ","SDGT",-0- ,"Website example.com."\n'
)


class ParseTests(unittest.TestCase):
    def test_finds_every_address_with_its_currency(self) -> None:
        self.assertEqual(parse_sdn_csv(SAMPLE), {
            "1examplebtcaddr9": "XBT", "0xabcdef0123456789": "ETH", "bc1qexample": "XBT",
        })

    def test_no_addresses_in_plain_rows(self) -> None:
        self.assertEqual(parse_sdn_csv('1,"A","-0-","SDGT",-0- ,"Website x."\n'), {})


class ListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sdn.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_lookup_ignores_case_and_empty(self) -> None:
        s = SanctionsList()
        s.replace({"0xAbCd": "ETH"})
        self.assertTrue(s.is_listed("0xabcd"))
        self.assertTrue(s.is_listed("0XABCD"))
        self.assertFalse(s.is_listed("0xabce"))
        self.assertFalse(s.is_listed(""))

    def test_saved_copy_survives_a_restart(self) -> None:
        SanctionsList(str(self.path)).replace({"bc1qx": "XBT"}, fetched_at=123.0)
        s = SanctionsList(str(self.path))
        self.assertTrue(s.is_listed("BC1QX"))
        self.assertEqual(s.stats()["fetched_at"], 123.0)

    def test_unreadable_saved_copy_starts_empty_and_says_so(self) -> None:
        self.path.write_text("{not json")
        s = SanctionsList(str(self.path), refresh_hours=24)
        self.assertEqual(s.stats()["addresses"], 0)
        self.assertTrue(s.stats()["stale"])
        self.assertIn("unreadable", s.stats()["last_error"])

    def _download(self, text: str):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = text.encode()
        return mock.patch.object(sanctions.urllib.request, "urlopen", return_value=resp)

    def test_refresh_installs_and_saves(self) -> None:
        s = SanctionsList(str(self.path), url="https://example.invalid/sdn.csv", refresh_hours=24)
        with self._download(SAMPLE), mock.patch.object(sanctions, "MIN_PLAUSIBLE", 2):
            self.assertTrue(s.refresh())
        self.assertTrue(s.is_listed("bc1qexample"))
        self.assertFalse(s.stats()["stale"])
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["addresses"]["bc1qexample"], "XBT")

    def test_truncated_or_failed_download_keeps_the_old_list(self) -> None:
        s = SanctionsList(str(self.path), refresh_hours=24)
        s.replace({"bc1qold": "XBT"}, fetched_at=time.time())
        with self._download(SAMPLE):  # 3 addresses: below MIN_PLAUSIBLE
            self.assertFalse(s.refresh())
        self.assertTrue(s.is_listed("bc1qold"))
        self.assertFalse(s.is_listed("bc1qexample"))
        self.assertIn("keeping the old list", s.stats()["last_error"])
        with mock.patch.object(sanctions.urllib.request, "urlopen", side_effect=OSError("down")):
            self.assertFalse(s.refresh())
        self.assertTrue(s.is_listed("bc1qold"))

    def test_stale_after_stale_hours(self) -> None:
        s = SanctionsList(refresh_hours=24, stale_hours=72)
        s.replace({"a": "XBT"}, fetched_at=time.time() - 73 * 3600)
        self.assertTrue(s.stats()["stale"])
        s.replace({"a": "XBT"})
        self.assertFalse(s.stats()["stale"])

    def test_refresh_off_is_never_stale(self) -> None:
        self.assertFalse(SanctionsList().stats()["stale"])
        SanctionsList().start()  # no thread, no download


if __name__ == "__main__":
    unittest.main()
