"""Агрегирование платежей в учебных хранилищах."""

import logging
import os
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone

PG_SQL = """
    SELECT CAST(paid_at AS date) AS day,
           count(*) AS attempts,
           count(*) FILTER (WHERE status = 'success') AS successful,
           coalesce(sum(CAST(amount AS numeric)) FILTER (WHERE status = 'success'), 0) * 100
               AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= :start_at AND paid_at < :stop_at
    GROUP BY 1
    ORDER BY 1
"""

CH_SQL = """
    SELECT toDate(paid_at, 'UTC') AS day,
           count() AS attempts,
           countIf(status = 'success') AS successful,
           sumIf(toDecimal128(toString(amount), 8), status = 'success') * 100 AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= toDateTime({start_at:String}, 'UTC')
      AND paid_at < toDateTime({stop_at:String}, 'UTC')
    GROUP BY day
    ORDER BY day
"""


class MismatchError(ValueError):
    """Результаты запросов различаются."""


class DatabaseError(RuntimeError):
    """Ошибка хранилища без строки подключения и пароля."""


@contextmanager
def payment_query(backend: str, first: date, days: int):
    start = datetime.combine(first, time.min, timezone.utc)
    stop = start + timedelta(days=days)
    try:
        if backend == "postgresql":
            from sqlalchemy import text
            from prime.config import get_engine

            engine = get_engine()
            try:
                with engine.connect() as con:
                    con.execute(text("SET TIME ZONE 'UTC'"))
                    statement = text(PG_SQL)
                    params = {"start_at": start, "stop_at": stop}
                    yield lambda: con.execute(statement, params).fetchall()
            finally:
                engine.dispose()
        else:
            from dotenv import find_dotenv, load_dotenv

            load_dotenv(find_dotenv(usecwd=True))
            required = ("CH_HOST", "CH_PORT", "CH_USER", "CH_PASSWORD")
            missing = [key for key in required if not os.environ.get(key)]
            if missing:
                raise DatabaseError("отсутствуют настройки " + ", ".join(missing))
            import clickhouse_connect

            with closing(clickhouse_connect.get_client(
                host=os.environ["CH_HOST"],
                port=int(os.environ["CH_PORT"]),
                username=os.environ["CH_USER"],
                password=os.environ["CH_PASSWORD"],
                database=os.getenv("CH_DATABASE") or "prime",
                secure=True,
                connect_timeout=5,
                send_receive_timeout=30,
                query_retries=0,
            )) as client:
                params = {
                    "start_at": start.strftime("%Y-%m-%d %H:%M:%S"),
                    "stop_at": stop.strftime("%Y-%m-%d %H:%M:%S"),
                }
                yield lambda: client.query(CH_SQL, parameters=params).result_rows
    except MismatchError:
        raise
    except Exception as exc:
        # Драйверы могут включить параметры соединения в текст исключения.
        reason = str(exc) if isinstance(exc, DatabaseError) else type(exc).__name__
        original = getattr(exc, "orig", exc)
        sqlstate = getattr(original, "sqlstate", None)
        if sqlstate:
            reason += f" (SQLSTATE {sqlstate})"
        elif "operation not permitted" in str(original).lower():
            reason += " (среда запретила операцию)"
        logging.error("%s — %s", backend, reason)
        raise DatabaseError(f"{backend} — {reason}") from None


def normalize(rows, first, days):
    indexed = {}
    for day, attempts, successful, kopecks in rows:
        integer_kopecks = int(kopecks)
        if kopecks != integer_kopecks:
            raise ValueError(f"{day}: выручка содержит доли копейки")
        indexed[day] = (attempts, successful, integer_kopecks)
    return [
        (day.isoformat(), *indexed.get(day, (0, 0, 0)))
        for day in (first + timedelta(days=i) for i in range(days))
    ]


def compare_rows(left, right, left_name="PostgreSQL", right_name="ClickHouse"):
    for a, b in zip(left, right, strict=True):
        if a != b:
            raise MismatchError(f"Расхождение за {a[0]} — {left_name} {a[1:]}, {right_name} {b[1:]}")
