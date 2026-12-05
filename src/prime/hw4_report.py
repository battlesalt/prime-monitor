"""Утренний отчёт ПРАЙМ за неделю варианта.

Выручка по UTC из PostgreSQL, построчная сверка с ClickHouse, курс ЦБ
из локальной базы (догружаются только недостающие дни) и выручка в валюте.

    uv run python -m prime.hw4_report --variant 43
    uv run python -m prime.hw4_report --variant 43 --skip-ch     # без сверки, если ClickHouse лежит
    uv run python -m prime.hw4_report --variant 43 --rates-db data/rates_test.sqlite
"""
from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger("prime.hw4")

# ---------------------------------------------------------------- неделя варианта

def week_for(variant: int) -> dict:
    """Неделя и валюта варианта; границы по UTC: [полночь первого дня; полночь после последнего)."""
    first_day = date(2025, 4, 7) + timedelta(days=variant - 1)
    return {
        "variant": variant,
        "first_day": first_day,
        "last_day": first_day + timedelta(days=6),
        "days": [first_day + timedelta(days=i) for i in range(7)],
        "currency": ["USD", "CNY", "JPY"][(variant - 1) % 3],
        "start": datetime.combine(first_day, dtime.min, tzinfo=timezone.utc),
        "end": datetime.combine(first_day + timedelta(days=7), dtime.min, tzinfo=timezone.utc),
    }

# ---------------------------------------------------------------- выручка в базах

METRICS = ["attempts", "successful", "revenue_kopecks"]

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


def _fill_week(df: pd.DataFrame, week: dict) -> pd.DataFrame:
    """Ровно семь строк по порядку; за дни без платежей — нули."""
    df = df.copy()
    df["day"] = pd.to_datetime(df["day"]).dt.date if len(df) else pd.Series(dtype=object)
    out = pd.DataFrame({"day": week["days"]}).merge(df, on="day", how="left").fillna(0)
    return out.astype({m: "int64" for m in METRICS})


def revenue_pg(week: dict) -> pd.DataFrame:
    from sqlalchemy import text

    from prime.config import get_engine

    engine = get_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("set time zone 'UTC'"))
            df = pd.DataFrame(conn.execute(text(SQL_PG), {"start": week["start"], "end": week["end"]}).mappings().all())
    finally:
        engine.dispose()
    return _fill_week(df if len(df) else pd.DataFrame(columns=["day", *METRICS]), week)


def ch_client():
    import clickhouse_connect

    missing = [k for k in ("CH_HOST", "CH_PORT", "CH_USER", "CH_PASSWORD") if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"в .env нет переменных: {', '.join(missing)}")
    return clickhouse_connect.get_client(
        host=os.environ["CH_HOST"], port=int(os.environ["CH_PORT"]),
        username=os.environ["CH_USER"], password=os.environ["CH_PASSWORD"], secure=True,
    )


def revenue_ch(week: dict) -> pd.DataFrame:
    fmt = "%Y-%m-%d %H:%M:%S"
    client = ch_client()
    try:
        res = client.query(SQL_CH, parameters={"start": week["start"].strftime(fmt), "end": week["end"].strftime(fmt)})
        df = pd.DataFrame(res.result_rows, columns=res.column_names)
    finally:
        client.close()
    return _fill_week(df, week)


class MismatchError(Exception):
    """PostgreSQL и ClickHouse разошлись."""


def compare(pg_df: pd.DataFrame, ch_df: pd.DataFrame) -> None:
    """Сверить три показателя по каждой дате; на первом расхождении — показать дату и остановиться."""
    for (_, a), (_, b) in zip(pg_df.iterrows(), ch_df.iterrows()):
        if a["day"] != b["day"]:
            raise MismatchError(f"разный порядок дат: PostgreSQL {a['day']}, ClickHouse {b['day']}")
        diff = {m: (int(a[m]), int(b[m])) for m in METRICS if a[m] != b[m]}
        if diff:
            raise MismatchError(f"{a['day']}: расхождение (PostgreSQL, ClickHouse) {diff}")
        print(f"  {a['day']}  ✓  {a['attempts']} / {a['successful']} / {a['revenue_kopecks']}")
    print(f"  Все {len(pg_df)} дней совпали.")

# ---------------------------------------------------------------- курсы ЦБ

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
TIMEOUT = (3.05, 10)          # (подключение, чтение), секунды
MAX_ATTEMPTS = 3              # включая первую
RETRY_STATUSES = {429, 500, 502, 503, 504}
RATES_DB = Path("data/rates.sqlite")


class RateUnavailable(Exception):
    """Курс за день получить не удалось. reason — для отчёта, attempts — сколько было запросов."""

    def __init__(self, reason: str, attempts: int):
        super().__init__(reason)
        self.reason, self.attempts = reason, attempts


def fetch_xml(day: date, sleep=time.sleep) -> tuple[bytes, int]:
    """XML ЦБ за день. До 3 попыток при тайм-ауте, обрыве, 429 и 5xx; при 403 и прочих 4xx — одна."""
    params = {"date_req": day.strftime("%d/%m/%Y")}
    reason = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = requests.get(CBR_URL, params=params, timeout=TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as e:
            reason = type(e).__name__
        else:
            if r.status_code == 200:
                return r.content, attempt
            reason = f"HTTP {r.status_code}"
            if r.status_code not in RETRY_STATUSES:
                log.warning("%s: %s, попытка %d — без повтора", day, reason, attempt)
                raise RateUnavailable(reason, attempt)
        log.warning("%s: %s, попытка %d из %d", day, reason, attempt, MAX_ATTEMPTS)
        if attempt < MAX_ATTEMPTS:
            sleep(2 ** (attempt - 1))                    # 1 с, затем 2 с
    raise RateUnavailable(f"{reason} после {MAX_ATTEMPTS} попыток", MAX_ATTEMPTS)


def parse_rate(xml: bytes, currency: str) -> tuple[date, Decimal]:
    """Дата курса из атрибута Date и рубли за ОДНУ единицу валюты."""
    root = ET.fromstring(xml)
    if root.tag != "ValCurs" or "Date" not in root.attrib:
        raise ValueError("ответ ЦБ без ValCurs/Date")
    rate_date = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    for v in root.iter("Valute"):
        if v.findtext("CharCode") == currency:
            unit = v.findtext("VunitRate")
            if unit:
                return rate_date, Decimal(unit.replace(",", "."))
            return rate_date, Decimal(v.findtext("Value").replace(",", ".")) / Decimal(v.findtext("Nominal"))
    raise ValueError(f"в ответе нет валюты {currency}")


def open_rates(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("""
        CREATE TABLE IF NOT EXISTS rates (
            request_date TEXT NOT NULL,     -- день, за который спрашивали
            currency     TEXT NOT NULL,
            rate_date    TEXT NOT NULL,     -- дата курса из атрибута Date
            rub_per_unit TEXT NOT NULL,     -- Decimal строкой, без потерь
            fetched_at   TEXT NOT NULL,
            PRIMARY KEY (request_date, currency)
        )""")
    return con


def ensure_rates(days, currency: str, db_path: Path = RATES_DB, sleep=time.sleep) -> dict:
    """Загрузить курсы только за дни, которых нет в базе. Сбой в базу не пишем — его догрузит следующий запуск."""
    con = open_rates(db_path)
    have = {d for (d,) in con.execute("SELECT request_date FROM rates WHERE currency = ?", (currency,))}
    missing = [d for d in days if d.isoformat() not in have]
    failures, requests_made = {}, 0
    for day in missing:
        try:
            xml, attempts = fetch_xml(day, sleep=sleep)
            requests_made += attempts
            rate_date, rate = parse_rate(xml, currency)
        except RateUnavailable as e:
            requests_made += e.attempts
            failures[day] = e.reason
            continue
        except (ValueError, ET.ParseError) as e:
            log.warning("%s: некорректный ответ ЦБ: %s", day, e)
            failures[day] = f"некорректный ответ: {e}"
            continue
        con.execute("INSERT OR IGNORE INTO rates VALUES (?, ?, ?, ?, ?)",
                    (day.isoformat(), currency, rate_date.isoformat(), str(rate),
                     datetime.now(timezone.utc).isoformat(timespec="seconds")))
        con.commit()
    stored = con.execute("SELECT count(*) FROM rates WHERE currency = ?", (currency,)).fetchone()[0]
    con.close()
    log.info("курсы %s: не хватало %d дн., запросов к ЦБ %d, сбоев %d, записей в базе %d",
             currency, len(missing), requests_made, len(failures), stored)
    return {"missing": missing, "requests": requests_made, "failures": failures, "stored": stored}

# ---------------------------------------------------------------- отчёт

def build_report(rub: pd.DataFrame, week: dict, db_path: Path = RATES_DB, failures=None) -> pd.DataFrame:
    """Рублёвые показатели всегда; рядом — валютная сумма или причина, почему её нет."""
    failures = failures or {}
    con = open_rates(db_path)
    rates = {r[0]: (r[1], Decimal(r[2])) for r in con.execute(
        "SELECT request_date, rate_date, rub_per_unit FROM rates WHERE currency = ?", (week["currency"],))}
    con.close()
    cur_col = f"revenue_{week['currency'].lower()}"
    rows = []
    for _, r in rub.iterrows():
        rate_date, rate = rates.get(r["day"].isoformat(), (None, None))
        revenue_cur = None
        if rate is not None:
            revenue_cur = (Decimal(int(r["revenue_kopecks"])) / 100 / rate).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
        rows.append({
            **r.to_dict(),
            "currency": week["currency"],
            "rate_date": rate_date,
            "rub_per_unit": rate,
            cur_col: revenue_cur,
            "note": "" if rate is not None else f"курс недоступен: {failures.get(r['day'], 'нет в базе')}",
        })
    return pd.DataFrame(rows)


def to_markdown(report: pd.DataFrame, week: dict) -> str:
    """Таблица для HW4.md: даты и единицы прямо в заголовках."""
    cur = week["currency"]
    head = ["day (UTC)", "attempts, шт.", "successful, шт.", "revenue_kopecks, коп.",
            "currency", "rate_date (Date ЦБ)", f"rub_per_unit, ₽ за 1 {cur}", f"revenue_{cur.lower()}, {cur}", "note"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for _, r in report.iterrows():
        cells = [r["day"], r["attempts"], r["successful"], r["revenue_kopecks"], r["currency"],
                 r["rate_date"] or "—", r["rub_per_unit"] if r["rub_per_unit"] is not None else "—",
                 r[f"revenue_{cur.lower()}"] if r[f"revenue_{cur.lower()}"] is not None else "—", r["note"]]
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
    return "\n".join(lines)

# ---------------------------------------------------------------- запуск

def setup_logging(log_path: Path = Path("logs/hw4.log")) -> None:
    """Журнал в файл и в консоль. Повторный вызов (например, в ноутбуке) обработчики не дублирует."""
    if log.handlers:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


def mask(message: str) -> str:
    """Убрать пароли из текста ошибки."""
    secrets = [os.environ.get("CH_PASSWORD")]
    if os.environ.get("PRIME_DSN"):
        from sqlalchemy.engine import make_url

        secrets.append(make_url(os.environ["PRIME_DSN"]).password)
    for s in filter(None, secrets):
        message = message.replace(s, "***")
    return message


def main(argv=None) -> int:
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", type=int, required=True, help="номер варианта (неделя и валюта)")
    ap.add_argument("--rates-db", type=Path, default=RATES_DB, help="локальная база курсов SQLite")
    ap.add_argument("--skip-ch", action="store_true", help="не сверять с ClickHouse")
    args = ap.parse_args(argv)
    setup_logging()

    week = week_for(args.variant)
    print(f"Вариант {week['variant']}: {week['first_day']} — {week['last_day']} (UTC), валюта {week['currency']}\n")

    try:
        rub = revenue_pg(week)
    except Exception as e:
        log.error("PostgreSQL: %s: %s", type(e).__name__, mask(str(e)))
        return 1

    if args.skip_ch:
        print("Сверка с ClickHouse пропущена (--skip-ch).\n")
    else:
        print("Сверка PostgreSQL и ClickHouse (attempts / successful / revenue_kopecks):")
        try:
            ch = revenue_ch(week)
        except Exception as e:
            log.error("ClickHouse: %s: %s — сверка не выполнена", type(e).__name__, mask(str(e)))
        else:
            try:
                compare(rub, ch)
            except MismatchError as e:
                log.error("сверка остановлена: %s", e)
                return 2
        print()

    stats = ensure_rates(week["days"], week["currency"], args.rates_db)
    report = build_report(rub, week, args.rates_db, stats["failures"])
    print()
    print(to_markdown(report, week))
    return 0


if __name__ == "__main__":
    sys.exit(main())