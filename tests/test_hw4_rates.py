"""Четыре проверки курсов ЦБ из ДЗ-4 (раздел 3) + разбор XML.
Сеть не нужна: ответы ЦБ подменены requests-mock, база курсов — временная.

    uv run pytest tests/test_hw4_rates.py -v
"""
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

import pandas as pd
import requests_mock

from prime.hw4_report import CBR_URL, build_report, ensure_rates, parse_rate, week_for

W = week_for(43)                                  # 19–25 мая 2025, USD
CHECK_DAY = date(2025, 5, 21)                     # выбранный день — среда
CHECK_URL = f"{CBR_URL}?date_req={CHECK_DAY:%d/%m/%Y}"
no_sleep = lambda s: None                         # паузы между повторами в тестах не ждём

# Рублёвые показатели недели (из PostgreSQL, сверены с ClickHouse) — чтобы тесты не ходили в базы
RUB = pd.DataFrame({
    "day": W["days"],
    "attempts": [4432, 4399, 4417, 4424, 4350, 4335, 4396],
    "successful": [4244, 4196, 4226, 4224, 4117, 4140, 4205],
    "revenue_kopecks": [116495600, 115200400, 115837400, 117877600, 112868300, 112986000, 115019500],
})


def cbr_xml(rate_date: date, usd: str = "80,0000") -> bytes:
    """Минимальный ответ ЦБ: USD с Nominal=1 и JPY с Nominal=100."""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<ValCurs Date="{rate_date:%d.%m.%Y}" name="Foreign Currency Market">
  <Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode><Nominal>1</Nominal>
    <Name>Доллар США</Name><Value>{usd}</Value><VunitRate>{usd}</VunitRate></Valute>
  <Valute ID="R01820"><NumCode>392</NumCode><CharCode>JPY</CharCode><Nominal>100</Nominal>
    <Name>Японских иен</Name><Value>55,0000</Value><VunitRate>0,55</VunitRate></Valute>
</ValCurs>""".encode()


def cbr_ok(request, context):
    """Обычный ответ ЦБ: курс с датой запрошенного дня."""
    day = datetime.strptime(request.qs["date_req"][0], "%d/%m/%Y").date()
    return cbr_xml(day)


@contextmanager
def fake_cbr(fail_status: int | None = None):
    """Подменённый ЦБ. Если задан fail_status — за CHECK_DAY он отвечает этой ошибкой."""
    with requests_mock.Mocker() as api:          # real_http=False: настоящий ЦБ не вызывается
        api.get(CBR_URL, content=cbr_ok)
        failed = api.get(CHECK_URL, status_code=fail_status) if fail_status else None
        yield api, failed


def usd_on(report: pd.DataFrame, day: date):
    return report.loc[report["day"] == day, "revenue_usd"].iloc[0]


def test_503_then_only_missing_day_then_no_requests(tmp_path):
    db = tmp_path / "rates.sqlite"

    # 1. Пустая база, за выбранный день — 503
    with fake_cbr(503) as (api, failed):
        s1 = ensure_rates(W["days"], "USD", db, sleep=no_sleep)
    r1 = build_report(RUB, W, db, s1["failures"])
    assert failed.call_count == 3                          # до трёх попыток, включая первую
    assert api.call_count == 6 + 3                         # 6 дней с первого раза + 3 попытки за среду
    assert list(s1["failures"]) == [CHECK_DAY] and s1["stored"] == 6
    assert len(r1) == 7 and (r1["revenue_kopecks"] > 0).all()   # рубли за все семь дней
    assert usd_on(r1, CHECK_DAY) is None
    assert "503" in r1.loc[r1["day"] == CHECK_DAY, "note"].iloc[0]

    # 2. Та же база, ЦБ отвечает обычно — запрашивается только среда
    with fake_cbr() as (api, _):
        s2 = ensure_rates(W["days"], "USD", db, sleep=no_sleep)
    r2 = build_report(RUB, W, db, s2["failures"])
    assert api.call_count == 1
    assert api.request_history[0].qs["date_req"] == [f"{CHECK_DAY:%d/%m/%Y}"]
    assert s2["stored"] == 7 and usd_on(r2, CHECK_DAY) == Decimal("14479.68")   # 1 158 374 ₽ / 80 = 14 479,675

    # 3. Ещё раз — ни одного запроса, отчёт и число записей прежние
    with fake_cbr() as (api, _):
        s3 = ensure_rates(W["days"], "USD", db, sleep=no_sleep)
    assert api.call_count == 0 and s3["stored"] == 7
    pd.testing.assert_frame_equal(r2, build_report(RUB, W, db, s3["failures"]))


def test_403_single_request_rubles_kept(tmp_path):
    db = tmp_path / "rates.sqlite"
    with fake_cbr(403) as (api, failed):
        s = ensure_rates(W["days"], "USD", db, sleep=no_sleep)
    r = build_report(RUB, W, db, s["failures"])
    assert failed.call_count == 1                          # 403 — без повторов
    assert api.call_count == 7
    assert s["failures"] == {CHECK_DAY: "HTTP 403"}
    assert r.loc[r["day"] == CHECK_DAY, "revenue_kopecks"].iloc[0] == 115837400
    assert usd_on(r, CHECK_DAY) is None


def test_sunday_keeps_both_dates(tmp_path):
    """В воскресенье ЦБ отдаёт субботний курс: храним и день запроса, и Date из XML."""
    db = tmp_path / "rates.sqlite"
    sunday, saturday = date(2025, 5, 25), date(2025, 5, 24)
    with requests_mock.Mocker() as api:
        api.get(f"{CBR_URL}?date_req={sunday:%d/%m/%Y}", content=cbr_xml(saturday))
        ensure_rates([sunday], "USD", db, sleep=no_sleep)
    with sqlite3.connect(db) as con:
        rows = con.execute("SELECT request_date, rate_date FROM rates").fetchall()
    assert rows == [("2025-05-25", "2025-05-24")]


def test_rate_per_one_unit_with_nominal():
    """JPY котируется за 100 иен: берём курс за одну единицу."""
    xml = cbr_xml(date(2025, 4, 9))
    assert parse_rate(xml, "JPY") == (date(2025, 4, 9), Decimal("0.55"))
    no_unit = xml.replace(b"<VunitRate>0,55</VunitRate>", b"")
    assert parse_rate(no_unit, "JPY")[1] == Decimal("0.55")     # Value / Nominal = 55 / 100