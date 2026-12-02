"""Проверки ДЗ-4 на временной SQLite и управляемых ответах ЦБ."""

import io
import sqlite3
import ssl
import tempfile
import unittest
from collections import Counter
from contextlib import closing, redirect_stdout
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from prime.hw4 import refresh_rate, report_rows, variant_week
from prime.hw4_db import compare_rows, normalize

FIRST, CURRENCY = variant_week(50)
SUNDAY = date(2025, 6, 1)
DAYS = [FIRST + timedelta(days=i) for i in range(7)]
PAYMENTS = [(day.isoformat(), 3, 2, 200_00) for day in DAYS]


def xml_for(day, value="50,0000", unit="0,5000"):
    effective = day - timedelta(days=1) if day == SUNDAY else day
    return f"""<?xml version="1.0" encoding="windows-1251"?>
    <ValCurs Date="{effective:%d.%m.%Y}" name="Курсы валют">
      <Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>80</Value></Valute>
      <Valute><CharCode>CNY</CharCode><Nominal>100</Nominal><Value>{value}</Value>
        <VunitRate>{unit}</VunitRate></Valute>
    </ValCurs>""".encode("cp1251")


class HomeworkTests(unittest.TestCase):
    def setUp(self):
        cache = sqlite3.connect(":memory:")
        self.addCleanup(cache.close)
        self.db = cache
        self.calls = Counter()
        self.status = None
        self.transport_error = None
        self.bad_encoding = False

    def fake_open(self, url, *, timeout, context):
        self.assertEqual(timeout, 5)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        value = parse_qs(urlsplit(url).query)["date_req"][0]
        d, m, y = map(int, value.split("/"))
        day = date(y, m, d)
        self.calls[day] += 1
        if day == SUNDAY:
            if self.transport_error and self.calls[day] == 1:
                raise self.transport_error
            if self.status:
                raise HTTPError(url, self.status, "fixture", {}, io.BytesIO())
        xml = xml_for(day)
        if day == SUNDAY and self.bad_encoding:
            xml = xml.replace(b"windows-1251", b"unknown-xml-encoding")
        return io.BytesIO(xml)

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM rates").fetchone()[0]

    def render(self):
        return report_rows(PAYMENTS, self.db, CURRENCY)

    def test_503_recovery_and_cached_repeat(self):
        self.assertEqual((FIRST, CURRENCY), (date(2025, 5, 26), "CNY"))
        self.status = 503
        with patch("prime.hw4_rates.urlopen", self.fake_open), patch("prime.hw4_rates.time.sleep") as sleep:
            with self.assertLogs(level="WARNING") as logs:
                failed = self.render()
            self.assertEqual(self.calls, Counter({day: 3 if day == SUNDAY else 1 for day in DAYS}))
            self.assertEqual([call.args for call in sleep.call_args_list], [(0.5,), (1.0,)])
            self.assertTrue(all(f"{SUNDAY} CNY" in line for line in logs.output))
            self.assertEqual(self.count(), 6)
            self.assertEqual([row[:4] for row in failed], PAYMENTS)
            self.assertEqual(failed[-1][5:], (None, None, None, "HTTP 503"))
            self.assertTrue(all(row[7] == Decimal("400.00") for row in failed[:-1]))

            self.calls.clear()
            self.status = None
            recovered = self.render()
            self.assertEqual(self.calls, Counter({SUNDAY: 1}))
            self.assertEqual(self.count(), 7)
            self.assertEqual(recovered[-1][5:], (date(2025, 5, 31), Decimal("0.5"),
                                                Decimal("400.00"), None))

            self.calls.clear()
            self.assertEqual(self.render(), recovered)
            self.assertEqual(sum(self.calls.values()), 0)
            self.assertEqual(self.count(), 7)

    def test_403_one_attempt_and_rubles_remain(self):
        self.status = 403
        with patch("prime.hw4_rates.urlopen", self.fake_open), patch("prime.hw4_rates.time.sleep") as sleep:
            with self.assertLogs(level="WARNING") as logs:
                failed = self.render()
        sleep.assert_not_called()
        self.assertEqual(self.calls, Counter({day: 1 for day in DAYS}))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.count(), 6)
        self.assertEqual([row[:4] for row in failed], PAYMENTS)
        self.assertEqual(failed[-1][5:], (None, None, None, "HTTP 403"))

    def test_certificate_failure_keeps_rubles_without_retry(self):
        self.transport_error = URLError(ssl.SSLCertVerificationError("fixture"))
        with patch("prime.hw4_rates.urlopen", self.fake_open), patch("prime.hw4_rates.time.sleep") as sleep:
            with self.assertLogs(level="WARNING"):
                rows = self.render()
        sleep.assert_not_called()
        self.assertEqual(self.calls[SUNDAY], 1)
        self.assertEqual(self.count(), 6)
        self.assertEqual([row[:4] for row in rows], PAYMENTS)
        self.assertEqual(rows[-1][5:], (None, None, None,
                                        "ошибка связи с ЦБ (SSLCertVerificationError)"))

    def test_unknown_xml_encoding_preserves_rubles(self):
        self.bad_encoding = True
        with patch("prime.hw4_rates.urlopen", self.fake_open), patch("prime.hw4_rates.time.sleep") as sleep:
            with self.assertLogs(level="WARNING"):
                rows = self.render()
        sleep.assert_not_called()
        self.assertEqual(self.calls[SUNDAY], 1)
        self.assertEqual(self.count(), 6)
        self.assertEqual([row[:4] for row in rows], PAYMENTS)
        self.assertEqual(rows[-1][5:], (None, None, None, "некорректный ответ ЦБ"))

    def test_retry_429_and_transport(self):
        for error in (TimeoutError(), URLError("connection reset")):
            with self.subTest(error=type(error).__name__):
                self.calls.clear()
                self.transport_error = error
                self.status = 429
                with patch("prime.hw4_rates.urlopen", self.fake_open), patch("prime.hw4_rates.time.sleep"):
                    with self.assertLogs(level="WARNING"):
                        failed = self.render()
                self.assertEqual(self.calls[SUNDAY], 3)
                self.assertEqual(failed[-1][-1], "HTTP 429")

    def test_refresh_only_one_key(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "rates.sqlite3"
            fixture = Path(folder) / "corrected.xml"
            fixture.write_bytes(xml_for(SUNDAY, "62,5000", "0,6250"))
            with closing(sqlite3.connect(cache)) as db:
                with patch("prime.hw4_rates.urlopen", self.fake_open):
                    before = report_rows(PAYMENTS, db, CURRENCY)

                args = SimpleNamespace(cache=cache, xml=fixture, day=SUNDAY, currency=CURRENCY)
                with redirect_stdout(io.StringIO()) as output:
                    refresh_rate(args)
                self.assertIn("0.5000 → 0.6250", output.getvalue())

                with patch("prime.hw4_rates.urlopen") as network:
                    after = report_rows(PAYMENTS, db, CURRENCY)
                network.assert_not_called()
                self.assertEqual(after[:-1], before[:-1])
                self.assertEqual(after[-1][:6], before[-1][:6])
                self.assertEqual((before[-1][7], after[-1][7]), (Decimal("400.00"), Decimal("320.00")))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM rates").fetchone()[0], 7)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM rates WHERE request_day = ? AND currency = ?",
                    (SUNDAY.isoformat(), CURRENCY),
                ).fetchone()[0], 1)

    def test_variant_zero_days_and_mismatch(self):
        self.assertEqual(variant_week(3), (date(2025, 4, 9), "JPY"))
        rows = normalize([(FIRST, 3, 2, Decimal("20000.00"))], FIRST, 7)
        self.assertEqual(rows[1], ("2025-05-27", 0, 0, 0))
        other = rows.copy()
        other[1] = ("2025-05-27", 1, 0, 0)
        with self.assertRaisesRegex(ValueError, "2025-05-27"):
            compare_rows(rows, other)
