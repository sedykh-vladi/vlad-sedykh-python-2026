"""Дневные курсы ЦБ и их локальный кэш."""

import logging
import sqlite3
import ssl
import time
from datetime import date, datetime
from decimal import Decimal, DecimalException
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
from xml.etree import ElementTree

import certifi

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CURRENCIES = ("USD", "CNY", "JPY")


class RateError(RuntimeError):
    """Курс за запрошенный день недоступен."""


def parse_rate(xml: bytes, day: date, currency: str) -> tuple[date, Decimal]:
    try:
        # Ответ ЦБ может использовать windows-1251.
        root = ElementTree.fromstring(xml)
        rate_day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        if root.tag != "ValCurs" or rate_day > day:
            raise ValueError
        for item in root.findall("Valute"):
            if item.findtext("CharCode") != currency:
                continue
            unit = item.findtext("VunitRate")
            if unit and unit.strip():
                rate = Decimal(unit.replace(",", "."))
            else:
                value = Decimal(item.findtext("Value", "").replace(",", "."))
                nominal = int(item.findtext("Nominal", ""))
                if nominal <= 0:
                    raise ValueError
                rate = value / nominal
            if not rate.is_finite() or rate <= 0:
                raise ValueError
            return rate_day, rate
    except (ElementTree.ParseError, LookupError, ValueError, DecimalException):
        raise RateError("некорректный ответ ЦБ") from None
    raise RateError(f"в ответе ЦБ нет {currency}")


def fetch_rate(day: date, currency: str) -> tuple[date, Decimal]:
    url = f"{CBR_URL}?{urlencode({'date_req': day.strftime('%d/%m/%Y')})}"
    tls = ssl.create_default_context()
    tls.load_verify_locations(cafile=certifi.where())
    for attempt in range(1, 4):
        try:
            with urlopen(url, timeout=5, context=tls) as response:
                return parse_rate(response.read(), day, currency)
        except HTTPError as exc:
            with exc:
                reason = f"HTTP {exc.code}"
                retry = exc.code == 429 or 500 <= exc.code < 600
        except (URLError, OSError, HTTPException) as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            # Строка причины может содержать адрес прокси. В журнал пишем только тип.
            kind = type(cause).__name__ if isinstance(cause, BaseException) else type(exc).__name__
            reason = f"ошибка связи с ЦБ ({kind})"
            retry = not isinstance(cause, ssl.SSLCertVerificationError)
        except RateError as exc:
            reason = str(exc)
            retry = False

        logging.warning("ЦБ %s %s, попытка %d/3 — %s", day, currency, attempt, reason)
        if not retry or attempt == 3:
            raise RateError(reason)
        time.sleep(0.5 * 2 ** (attempt - 1))


def init_cache(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS rates (
            request_day TEXT NOT NULL,
            currency TEXT NOT NULL,
            rate_day TEXT NOT NULL,
            rate TEXT NOT NULL,
            PRIMARY KEY (request_day, currency)
        )
    """)


def load_rates(db: sqlite3.Connection, first: date, last: date, currency: str):
    return {
        date.fromisoformat(day): (date.fromisoformat(rate_day), Decimal(rate))
        for day, rate_day, rate in db.execute(
            """SELECT request_day, rate_day, rate FROM rates
               WHERE currency = ? AND request_day BETWEEN ? AND ?""",
            (currency, first.isoformat(), last.isoformat()),
        )
    }


def save_rate(db, day, currency, rate_day, rate, *, refresh=False):
    key = (day.isoformat(), currency)
    with db:
        if refresh:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT rate FROM rates WHERE request_day = ? AND currency = ?", key
            ).fetchone()
            db.execute("""
                INSERT INTO rates VALUES (?, ?, ?, ?)
                ON CONFLICT(request_day, currency) DO UPDATE
                SET rate_day = excluded.rate_day, rate = excluded.rate
            """, (*key, rate_day.isoformat(), str(rate)))
            return previous[0] if previous else None

        db.execute("""
            INSERT INTO rates VALUES (?, ?, ?, ?)
            ON CONFLICT(request_day, currency) DO NOTHING
        """, (*key, rate_day.isoformat(), str(rate)))
        stored = db.execute(
            "SELECT rate_day, rate FROM rates WHERE request_day = ? AND currency = ?", key
        ).fetchone()
        return date.fromisoformat(stored[0]), Decimal(stored[1])
