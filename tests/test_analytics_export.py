"""Business analytics: the report Excel file (app/analytics_export.py)."""
import io
from decimal import Decimal

from openpyxl import load_workbook

from app.analytics_export import build_workbook, file_name

REP = {
    "period": {"from": "2026-11-21", "to": "2026-11-23", "bucket": "day"},
    "labels": ["2026-11-21", "2026-11-22", "2026-11-23"],
    "generated_at": "2026-11-23T10:00:00Z",
    "now": {"online": 2, "online_connections": 3, "users_total": 10, "active_1d": 4, "active_7d": 6, "active_30d": 9,
            "open_deals": 3, "in_escrow": "50.5", "open_disputes": 1, "operator_balance": "1.769741119",
            "operator_per_day": None, "operator_days_left": None},
    "users": {"new": [1, 0, 2], "active": [2, 1, 4], "new_total": 3, "total_end": 10, "active_total": 5},
    "online": {"max": [1, 0, 3], "avg": [0.5, 0, 1.2], "last24h": [{"at": "2026-11-23T09:55:00Z", "users": 2, "peak": 3}]},
    "deals": {"created": [1, 0, 1], "created_total": 2, "by_kind": {"customer": 1, "invoice": 0, "addressed": 0, "service": 1},
              "accepted": [1, 0, 0], "funded": [0, 1, 0], "completed": [0, 0, 1], "refunded": [0, 0, 0], "cancelled": [0, 0, 0],
              "totals": {"accepted": 1, "funded": 1, "completed": 1, "refunded": 0, "cancelled": 0},
              "funnel": {"created": 2, "accepted": 1, "funded": 1, "completed": 1, "refunded": 0, "cancelled": 0},
              "status_now": {"completed": 1}},
    "money": {"deposits": ["0", "50.5", "0"], "payouts": ["0", "0", "50"], "refunds": ["0", "0", "0"],
              "revenue": ["0", "0", "0.5"], "totals": {"deposits": "50.5", "payouts": "50", "refunds": "0", "revenue": "0.5"},
              "avg_deposit": "50.5", "avg_revenue": "0.5"},
    "costs": {"gas": ["0.1", "-0.05", "0.033"], "topups": ["0", "2", "0"], "balance_end": [None, "1.9", "1.769741119"],
              "totals": {"gas": "0.083", "topups": "2", "batteries": "0.15", "gas_topups": "0"},
              "batteries_count": 1, "gas_topups_count": 0, "per_completed_deal": "0.083", "synced_at": "2026-11-23T09:50:00Z"},
    "disputes": {"opened": [0, 0, 1], "opened_total": 1, "resolved_executor": 0, "resolved_customer": 0, "open_now": 1},
    "risk": {"aml_red": 0, "aml_yellow": 0, "payout_review": 0, "prohibited_words": 0, "prohibited_words_severe": 0,
             "payout_rejected": 0},
    "sources": {"by_source": [{"source": "direct", "users": 2}, {"source": "ref", "users": 1}],
                "labels": [{"label": "=HYPERLINK(\"http://evil\")", "users": 1}]},
    "services": {"active": 1, "orders": 1, "orders_confirmed": 1},
}


def test_workbook_sheets_numbers_and_no_formulas():
    wb = load_workbook(io.BytesIO(build_workbook(REP, "ru")))
    assert wb.sheetnames == ["Сводка", "По интервалам", "Источники", "Онлайн за сутки"]
    series = wb["По интервалам"]
    head = [c.value for c in series[1]]
    dep_col = head.index("Депозиты, USDT") + 1
    gas_col = head.index("Газ, TON") + 1
    assert series.cell(row=3, column=dep_col).value == Decimal("50.5") or series.cell(row=3, column=dep_col).value == 50.5
    assert float(series.cell(row=3, column=gas_col).value) == -0.05          # a negative day - as a number
    assert series.cell(row=2, column=head.index("Баланс оператора на конец, TON") + 1).value is None
    # a label from a link that looks like a formula is plain text, not a formula
    src = wb["Источники"]
    cells = [c for row in src.iter_rows() for c in row if c.value and "HYPERLINK" in str(c.value)]
    assert cells and all(c.data_type == "s" for c in cells)
    assert not any(c.data_type == "f" for ws in wb for row in ws.iter_rows() for c in row)
    # revenue as a number in the summary
    summary = {r[0].value: r[1].value for r in wb["Сводка"].iter_rows() if r[0].value}
    assert float(summary["Выручка (комиссия)"]) == 0.5 and summary["Онлайн сейчас"] == 2


def test_english_and_file_name():
    wb = load_workbook(io.BytesIO(build_workbook(REP, "en")))
    assert wb.sheetnames[0] == "Summary"
    assert file_name(REP) == "AmberShell-analytics-2026-11-21_2026-11-23.xlsx"
