"""Команды отчета, замеров и обновления курса для ДЗ-4."""

import argparse
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from statistics import median
from time import gmtime, perf_counter_ns

from prime.hw4_db import DatabaseError, compare_rows, normalize, payment_query
from prime.hw4_rates import CURRENCIES, RateError, fetch_rate, init_cache, load_rates, save_rate

BACKENDS = ("postgresql", "clickhouse")


def variant_week(variant):
    return date(2025, 4, 7) + timedelta(days=variant - 1), CURRENCIES[(variant - 1) % 3]


def report_rows(payments, db, currency):
    init_cache(db)
    cached = load_rates(db, date.fromisoformat(payments[0][0]),
                        date.fromisoformat(payments[-1][0]), currency)
    result = []
    for day_text, attempts, successful, kopecks in payments:
        day = date.fromisoformat(day_text)
        rate_day, rate, converted, reason = None, None, None, None
        try:
            if day in cached:
                rate_day, rate = cached[day]
            else:
                fetched_day, fetched_rate = fetch_rate(day, currency)
                rate_day, rate = save_rate(db, day, currency, fetched_day, fetched_rate)
            converted = (Decimal(kopecks).scaleb(-2) / rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        except RateError as exc:
            reason = str(exc)
        result.append((day_text, attempts, successful, kopecks, currency,
                       rate_day, rate, converted, reason))
    return result


def print_table(headers, rows):
    def line(values):
        return "| " + " | ".join("" if value is None else str(value) for value in values) + " |"

    print(line(headers))
    print(line(["---"] * len(headers)))
    for row in rows:
        print(line(row))


def open_cache(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return closing(sqlite3.connect(path))


def report(args):
    first, currency = variant_week(args.variant)
    with payment_query(args.backend, first, 7) as query:
        raw = query()
    with open_cache(args.cache) as db:
        rows = report_rows(normalize(raw, first, 7), db, currency)
    print(f"Вариант {args.variant}. Платежи по UTC, источник {args.backend}.")
    print()
    print_table(
        ("day", "attempts", "successful", "revenue_kopecks", "currency",
         "Дата курса", "₽ за единицу", "Выручка в валюте", "Причина пропуска"),
        rows,
    )


def peak_mib() -> float:
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def benchmark_worker(backend, first, days, repeats):
    times = []
    with payment_query(backend, first, days) as query:
        raw = query()
        baseline = normalize(raw, first, days)
        for _ in range(repeats):
            start = perf_counter_ns()
            raw = query()
            times.append((perf_counter_ns() - start) / 1e6)
            compare_rows(baseline, normalize(raw, first, days), "прогрев", "повтор")
        peak = peak_mib()
    return {"rows": baseline, "times": times, "peak": peak}


def worker_process(backend, first, days, repeats):
    process = subprocess.run(
        [sys.executable, "-m", "prime.hw4", "_worker",
         backend, first.isoformat(), str(days), str(repeats)],
        stdout=subprocess.PIPE,
        text=True,
    )
    if process.returncode:
        raise DatabaseError(f"Замер {backend} завершился с кодом {process.returncode}")
    return json.loads(process.stdout)


def benchmark(args):
    first, _ = variant_week(args.variant)
    first = args.start or first
    for days in args.days:
        pg = worker_process("postgresql", first, days, args.repeats)
        ch = worker_process("clickhouse", first, days, args.repeats)
        compare_rows(pg["rows"], ch["rows"])
        last = first + timedelta(days=days - 1)
        attempts = sum(row[1] for row in pg["rows"])
        print(f"**{first} — {last} UTC**, {days} дн., {attempts} попыток оплаты.")
        print()
        print_table(
            ("Хранилище", "Повторы, мс", "Медиана, мс", "Пик RSS клиента, МиБ"),
            [
                (backend, ", ".join(f"{value:.2f}" for value in stats["times"]),
                 f"{median(stats['times']):.2f}", f"{stats['peak']:.2f}")
                for backend, stats in zip(BACKENDS, (pg, ch), strict=True)
            ],
        )
        print()


def refresh_rate(args):
    if args.xml is None:
        rate_day, rate = fetch_rate(args.day, args.currency)
    else:
        from prime.hw4_rates import parse_rate

        rate_day, rate = parse_rate(args.xml.read_bytes(), args.day, args.currency)
    with open_cache(args.cache) as db:
        init_cache(db)
        previous = save_rate(db, args.day, args.currency, rate_day, rate, refresh=True)
    print(f"{args.day} {args.currency} — {previous or 'пусто'} → {rate} ₽, курс от {rate_day}")


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("ожидается положительное число")
    return number


def main():
    logging.Formatter.converter = gmtime
    logging.basicConfig(format="%(asctime)s UTC %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report_cmd = commands.add_parser("report", help="недельный отчет")
    report_cmd.add_argument("--variant", type=positive_int, required=True)
    report_cmd.add_argument("--backend", choices=BACKENDS, default="postgresql")
    report_cmd.add_argument("--cache", type=Path, default=Path("data/hw4-rates.sqlite3"))
    bench_cmd = commands.add_parser("benchmark", help="сверка и замеры в двух хранилищах")
    bench_cmd.add_argument("--variant", type=positive_int, required=True)
    bench_cmd.add_argument("--start", type=date.fromisoformat, help="начало альтернативного периода")
    bench_cmd.add_argument("--days", nargs="+", type=positive_int, default=[7])
    bench_cmd.add_argument("--repeats", type=positive_int, default=5)
    refresh_cmd = commands.add_parser("refresh-rate", help="перезагрузить курс за один день")
    refresh_cmd.add_argument("--day", type=date.fromisoformat, required=True)
    refresh_cmd.add_argument("--currency", choices=CURRENCIES, required=True)
    refresh_cmd.add_argument("--cache", type=Path, default=Path("data/hw4-rates.sqlite3"))
    refresh_cmd.add_argument("--xml", type=Path, help="тестовая копия ответа ЦБ")

    if len(sys.argv) > 1 and sys.argv[1] == "_worker":
        _, _, backend, first, days, repeats = sys.argv
        try:
            stats = benchmark_worker(backend, date.fromisoformat(first), int(days), int(repeats))
        except (DatabaseError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        print(json.dumps(stats))
        return

    args = parser.parse_args()
    if args.command == "benchmark" and args.repeats < 3:
        parser.error("--repeats должен быть не меньше 3")
    try:
        {"report": report, "benchmark": benchmark, "refresh-rate": refresh_rate}[args.command](args)
    except (DatabaseError, RateError, ValueError, OverflowError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
