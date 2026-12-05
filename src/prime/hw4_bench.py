"""Замер недельного запроса: время каждого повтора и пик памяти клиента.

Каждую базу — отдельным процессом, иначе первый драйвер исказит пик памяти второго:
    uv run python -m prime.hw4_bench --db pg --variant 43 --repeats 10
    uv run python -m prime.hw4_bench --db ch --variant 43 --repeats 10
"""
import argparse
import os
import platform
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone

SQL_PG = """
    SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
           count(*) AS attempts,
           count(*) FILTER (WHERE status = 'success') AS successful,
           coalesce(round(sum(amount) FILTER (WHERE status = 'success') * 100), 0)::bigint AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= :start AND paid_at < :end
    GROUP BY 1 ORDER BY 1
"""

SQL_CH = """
    SELECT toDate(paid_at, 'UTC') AS day,
           count() AS attempts,
           countIf(status = 'success') AS successful,
           toInt64(round(sumIf(amount, status = 'success') * 100)) AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= {start:DateTime('UTC')} AND paid_at < {end:DateTime('UTC')}
    GROUP BY day ORDER BY day
"""


def week_bounds(variant: int) -> tuple[datetime, datetime]:
    """[полночь первого дня; полночь дня после последнего) по UTC."""
    first = date(2025, 4, 7) + timedelta(days=variant - 1)
    start = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=7)


def peak_mib() -> float:
    """Пик резидентной памяти текущего процесса за всё время его работы, МиБ (функция с С10)."""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def run_pg(start, end, repeats):
    from sqlalchemy import text

    from prime.config import get_engine

    engine = get_engine()
    params = {"start": start, "end": end}
    times = []
    try:
        with engine.connect() as conn:                       # одно соединение на весь замер
            conn.execute(text("set time zone 'UTC'"))
            conn.execute(text(SQL_PG), params).fetchall()    # прогрев
            for _ in range(repeats):
                t0 = time.perf_counter()
                rows = conn.execute(text(SQL_PG), params).fetchall()   # до получения всех строк
                times.append((time.perf_counter() - t0) * 1000)
    finally:
        engine.dispose()
    return times, rows


def run_ch(start, end, repeats):
    import clickhouse_connect

    client = clickhouse_connect.get_client(
        host=os.environ["CH_HOST"], port=int(os.environ["CH_PORT"]),
        username=os.environ["CH_USER"], password=os.environ["CH_PASSWORD"], secure=True,
    )
    fmt = "%Y-%m-%d %H:%M:%S"
    params = {"start": start.strftime(fmt), "end": end.strftime(fmt)}
    times = []
    try:
        client.query(SQL_CH, parameters=params)              # прогрев
        for _ in range(repeats):
            t0 = time.perf_counter()
            rows = client.query(SQL_CH, parameters=params).result_rows
            times.append((time.perf_counter() - t0) * 1000)
    finally:
        client.close()
    return times, rows


def mask(message: str) -> str:
    """Убрать пароли из текста ошибки."""
    secrets = [os.environ.get("CH_PASSWORD")]
    dsn = os.environ.get("PRIME_DSN")
    if dsn:
        from sqlalchemy.engine import make_url

        secrets.append(make_url(dsn).password)
    for s in filter(None, secrets):
        message = message.replace(s, "***")
    return message


def main() -> None:
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", choices=["pg", "ch"], required=True)
    ap.add_argument("--variant", type=int, required=True)
    ap.add_argument("--repeats", type=int, default=10)
    args = ap.parse_args()
    if args.repeats < 3:
        ap.error("нужно минимум 3 повтора")

    start, end = week_bounds(args.variant)
    started = datetime.now(timezone.utc)
    try:
        times, rows = (run_pg if args.db == "pg" else run_ch)(start, end, args.repeats)
    except Exception as e:
        print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC  сбой {args.db}: "
              f"{type(e).__name__}: {mask(str(e))}", file=sys.stderr)
        sys.exit(1)

    name = {"pg": "PostgreSQL", "ch": "ClickHouse"}[args.db]
    print(f"база:          {name}")
    print(f"период:        {start:%Y-%m-%d} — {end - timedelta(days=1):%Y-%m-%d} (UTC), вариант {args.variant}")
    print(f"запуск:        {started:%Y-%m-%d %H:%M} UTC, Python {platform.python_version()}, {platform.platform()}")
    print(f"строк / сумма: {len(rows)} / {sum(int(r[3]) for r in rows)} коп.")   # для сверки двух процессов
    print(f"повторы, мс:   {'; '.join(f'{t:.1f}' for t in times)}")
    print(f"медиана, мс:   {statistics.median(times):.1f}")
    print(f"пик RSS, МиБ:  {peak_mib():.1f}")


if __name__ == "__main__":
    main()