"""Business analytics: report export to Excel (.xlsx) - the bot sends the file to the private chat.

Via the bot rather than a download: file downloads inside Telegram (WebView) are unreliable. Library: openpyxl.

Content = the same report as on screen (app/analytics_report.build_report): aggregate numbers only, no names,
Telegram IDs or wallets. Sheets: "Summary", "By interval", "Sources", "Online per day". Money as numbers
(Decimal, no precision loss) with cell formats; header language - the recipient's bot language (ru/en).

Security: all texts are written strictly as text (data_type 's') - otherwise a source label from a link like
"=HYPERLINK(...)" would become a formula (formula injection). The file is built in memory and never touches the disk.
"""
import io
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

USDT_FMT = '#,##0.00####'
TON_FMT = '#,##0.000######'
INT_FMT = '#,##0'
HEAD_FILL = PatternFill("solid", fgColor="FFF2CC")

T = {
    "ru": {
        "summary": "Сводка", "series": "По интервалам", "sources": "Источники", "online": "Онлайн за сутки",
        "title": "Аналитика AmberShell", "period": "Период", "bucket": "Разбивка", "generated": "Сформировано (UTC)",
        "bucket_day": "по дням", "bucket_week": "по неделям", "bucket_month": "по месяцам",
        "privacy": "Только сводные числа - без имён, Telegram ID и кошельков.",
        "sec_now": "Сейчас", "sec_users": "Пользователи за период", "sec_deals": "Сделки за период",
        "sec_money": "Деньги за период, USDT", "sec_costs": "Расходы за период, TON", "sec_risk": "Споры и риски за период",
        "sec_services": "Услуги по ссылке",
        "online_now": "Онлайн сейчас", "users_total": "Пользователей всего", "active_1d": "Активны за сутки",
        "active_7d": "Активны за 7 дней", "active_30d": "Активны за 30 дней", "open_deals": "Незакрытых сделок",
        "in_escrow": "В сейфах, USDT", "open_disputes": "Открытых споров", "operator_balance": "Кошелёк оператора, TON",
        "operator_days": "Хватит на дней (прогноз)",
        "new_users": "Новые", "active_users": "Активные (разные люди)", "total_end": "Всего на конец периода",
        "created": "Создано", "accepted": "Принято", "funded": "Оплачено", "completed": "Завершено",
        "refunded": "Возвращено", "cancelled": "Отменено",
        "funnel": "Воронка (созданные за период - докуда дошли)",
        "kind_customer": "Вид: заказчик пишет условия", "kind_invoice": "Вид: счёт исполнителя",
        "kind_addressed": "Вид: адресная сделка", "kind_service": "Вид: заказ по услуге",
        "deposits": "Внесено в сейфы", "payouts": "Выплачено исполнителям", "refunds": "Возвращено заказчикам",
        "revenue": "Выручка (комиссия)", "avg_deposit": "Средний депозит",
        "gas": "Газ", "batteries": "из них остаток в отменённых сейфах", "batteries_n": "отменённых сейфов",
        "gas_topups": "из них \"подкинуто\" на газ", "gas_per_deal": "Газ на завершённую сделку", "topups": "Пополнения кошелька",
        "synced": "Сверено с блокчейном (UTC)",
        "disputes_opened": "Открыто споров", "resolved_executor": "Решено в пользу исполнителя",
        "resolved_customer": "Решено в пользу заказчика", "aml_red": "AML: красный", "aml_yellow": "AML: жёлтый",
        "payout_review": "Выплаты на проверке", "payout_rejected": "Выплат отклонено",
        "prohibited": "Подозрительные слова", "prohibited_severe": "Подозрительные слова (тяжёлые)",
        "services_active": "Принимают заказы", "orders": "Заказов за период", "orders_confirmed": "Подтверждено",
        "interval": "Начало интервала", "online_peak": "Онлайн: пик", "online_avg": "Онлайн: среднее",
        "balance_end": "Баланс оператора на конец, TON", "gas_ton": "Газ, TON", "topups_ton": "Пополнения, TON",
        "deposits_u": "Депозиты, USDT", "payouts_u": "Выплаты, USDT", "refunds_u": "Возвраты, USDT",
        "revenue_u": "Выручка, USDT",
        "source": "Источник", "label": "Ссылка-метка", "people": "Новых пользователей", "by_label": "По ссылкам-меткам",
        "src_ref": "по ссылке-метке", "src_deal": "по ссылке сделки", "src_invite": "по личной ссылке",
        "src_direct": "сами (без ссылки)", "src_other": "другое", "src_unknown": "неизвестно (до учёта)",
        "time": "Время (UTC)", "users_online": "Онлайн", "peak": "Пик за 5 минут до замера",
    },
    "en": {
        "summary": "Summary", "series": "By interval", "sources": "Sources", "online": "Online 24h",
        "title": "AmberShell analytics", "period": "Period", "bucket": "Breakdown", "generated": "Generated (UTC)",
        "bucket_day": "daily", "bucket_week": "weekly", "bucket_month": "monthly",
        "privacy": "Aggregated numbers only - no names, Telegram IDs or wallets.",
        "sec_now": "Right now", "sec_users": "Users in the period", "sec_deals": "Deals in the period",
        "sec_money": "Money in the period, USDT", "sec_costs": "Costs in the period, TON",
        "sec_risk": "Disputes and risks in the period", "sec_services": "Services by link",
        "online_now": "Online now", "users_total": "Users total", "active_1d": "Active in 24 h",
        "active_7d": "Active in 7 days", "active_30d": "Active in 30 days", "open_deals": "Open deals",
        "in_escrow": "In escrow, USDT", "open_disputes": "Open disputes", "operator_balance": "Operator wallet, TON",
        "operator_days": "Enough for days (forecast)",
        "new_users": "New", "active_users": "Active (distinct people)", "total_end": "Total at the end of the period",
        "created": "Created", "accepted": "Accepted", "funded": "Funded", "completed": "Completed",
        "refunded": "Refunded", "cancelled": "Cancelled",
        "funnel": "Funnel (deals created in the period - how far they got)",
        "kind_customer": "Kind: customer writes the terms", "kind_invoice": "Kind: executor invoice",
        "kind_addressed": "Kind: addressed deal", "kind_service": "Kind: service order",
        "deposits": "Deposited into escrows", "payouts": "Paid to executors", "refunds": "Refunded to customers",
        "revenue": "Revenue (fee)", "avg_deposit": "Average deposit",
        "gas": "Gas", "batteries": "of which left in cancelled escrows", "batteries_n": "cancelled escrows",
        "gas_topups": "of which topped up for gas", "gas_per_deal": "Gas per completed deal", "topups": "Wallet top-ups",
        "synced": "Checked against the blockchain (UTC)",
        "disputes_opened": "Disputes opened", "resolved_executor": "Resolved for the executor",
        "resolved_customer": "Resolved for the customer", "aml_red": "AML: red", "aml_yellow": "AML: yellow",
        "payout_review": "Payouts on review", "payout_rejected": "Payouts rejected",
        "prohibited": "Suspicious words", "prohibited_severe": "Suspicious words (severe)",
        "services_active": "Accepting orders", "orders": "Orders in the period", "orders_confirmed": "Confirmed",
        "interval": "Interval start", "online_peak": "Online: peak", "online_avg": "Online: average",
        "balance_end": "Operator balance at the end, TON", "gas_ton": "Gas, TON", "topups_ton": "Top-ups, TON",
        "deposits_u": "Deposits, USDT", "payouts_u": "Payouts, USDT", "refunds_u": "Refunds, USDT",
        "revenue_u": "Revenue, USDT",
        "source": "Source", "label": "Tracking link", "people": "New users", "by_label": "By tracking link",
        "src_ref": "tracking link", "src_deal": "deal link", "src_invite": "personal link",
        "src_direct": "on their own (no link)", "src_other": "other", "src_unknown": "unknown (before tracking)",
        "time": "Time (UTC)", "users_online": "Online", "peak": "Peak in the 5 minutes before",
    },
}


def put(ws, row: int, col: int, value, fmt: str | None = None, bold: bool = False):
    """Write a cell. Strings are always text (no formulas from data)."""
    cell = ws.cell(row=row, column=col)
    if isinstance(value, str):
        cell.value = value
        cell.data_type = "s"
    else:
        cell.value = value
        if fmt:
            cell.number_format = fmt
    if bold:
        cell.font = Font(bold=True)
    return cell


def dec(s) -> Decimal | None:
    return Decimal(s) if s not in (None, "") else None


def _widths(ws, widths: list[int]):
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _iso_dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.rstrip("Z")) if s else None


def build_workbook(rep: dict, lang: str = "ru") -> bytes:
    tr = T.get(lang, T["ru"])
    wb = Workbook()

    # ---------- Summary ----------
    ws = wb.active
    ws.title = tr["summary"]
    _widths(ws, [46, 22])
    row = 1
    put(ws, row, 1, tr["title"], bold=True).font = Font(bold=True, size=14)
    row += 1
    p = rep["period"]
    put(ws, row, 1, tr["period"])
    put(ws, row, 2, f'{p["from"]} - {p["to"]}')
    row += 1
    put(ws, row, 1, tr["bucket"])
    put(ws, row, 2, tr[f'bucket_{p["bucket"]}'])
    row += 1
    put(ws, row, 1, tr["generated"])
    put(ws, row, 2, _iso_dt(rep["generated_at"]), "yyyy-mm-dd hh:mm")
    row += 1
    put(ws, row, 1, tr["privacy"]).font = Font(italic=True, color="666666")
    row += 2

    def section(title, items):
        nonlocal row
        c = put(ws, row, 1, title, bold=True)
        c.fill = HEAD_FILL
        ws.cell(row=row, column=2).fill = HEAD_FILL
        row += 1
        for key, value, fmt in items:
            if value is None:
                continue
            put(ws, row, 1, tr[key])
            put(ws, row, 2, value, fmt)
            row += 1
        row += 1

    now, users, deals, money, costs = rep["now"], rep["users"], rep["deals"], rep["money"], rep["costs"]
    section(tr["sec_now"], [
        ("online_now", now["online"], INT_FMT), ("users_total", now["users_total"], INT_FMT),
        ("active_1d", now["active_1d"], INT_FMT), ("active_7d", now["active_7d"], INT_FMT),
        ("active_30d", now["active_30d"], INT_FMT), ("open_deals", now["open_deals"], INT_FMT),
        ("in_escrow", dec(now["in_escrow"]), USDT_FMT), ("open_disputes", now["open_disputes"], INT_FMT),
        ("operator_balance", dec(now["operator_balance"]), TON_FMT),
        ("operator_days", now["operator_days_left"], "0.0"),
    ])
    section(tr["sec_users"], [
        ("new_users", users["new_total"], INT_FMT), ("active_users", users["active_total"], INT_FMT),
        ("total_end", users["total_end"], INT_FMT),
    ])
    f = deals["funnel"]
    section(tr["sec_deals"], [
        ("created", deals["created_total"], INT_FMT),
        *[(m, deals["totals"][m], INT_FMT) for m in ("accepted", "funded", "completed", "refunded", "cancelled")],
        *[(f"kind_{k}", deals["by_kind"][k], INT_FMT) for k in ("customer", "invoice", "addressed", "service")],
    ])
    section(tr["funnel"], [(m, f[m], INT_FMT) for m in ("created", "accepted", "funded", "completed", "refunded",
                                                        "cancelled")])
    section(tr["sec_money"], [
        ("deposits", dec(money["totals"]["deposits"]), USDT_FMT), ("payouts", dec(money["totals"]["payouts"]), USDT_FMT),
        ("refunds", dec(money["totals"]["refunds"]), USDT_FMT), ("revenue", dec(money["totals"]["revenue"]), USDT_FMT),
        ("avg_deposit", dec(money["avg_deposit"]), USDT_FMT),
    ])
    section(tr["sec_costs"], [
        ("gas", dec(costs["totals"]["gas"]), TON_FMT), ("batteries", dec(costs["totals"]["batteries"]), TON_FMT),
        ("batteries_n", costs["batteries_count"], INT_FMT), ("gas_topups", dec(costs["totals"]["gas_topups"]), TON_FMT),
        ("gas_per_deal", dec(costs["per_completed_deal"]), TON_FMT), ("topups", dec(costs["totals"]["topups"]), TON_FMT),
        ("synced", _iso_dt(costs["synced_at"]), "yyyy-mm-dd hh:mm"),
    ])
    d, risk = rep["disputes"], rep["risk"]
    section(tr["sec_risk"], [
        ("disputes_opened", d["opened_total"], INT_FMT), ("resolved_executor", d["resolved_executor"], INT_FMT),
        ("resolved_customer", d["resolved_customer"], INT_FMT), ("aml_red", risk["aml_red"], INT_FMT),
        ("aml_yellow", risk["aml_yellow"], INT_FMT), ("payout_review", risk["payout_review"], INT_FMT),
        ("payout_rejected", risk["payout_rejected"], INT_FMT), ("prohibited", risk["prohibited_words"], INT_FMT),
        ("prohibited_severe", risk["prohibited_words_severe"], INT_FMT),
    ])
    section(tr["sec_services"], [
        ("services_active", rep["services"]["active"], INT_FMT), ("orders", rep["services"]["orders"], INT_FMT),
        ("orders_confirmed", rep["services"]["orders_confirmed"], INT_FMT),
    ])

    # ---------- By interval ----------
    ws = wb.create_sheet(tr["series"])
    cols = [
        ("interval", [date.fromisoformat(x) for x in rep["labels"]], "yyyy-mm-dd"),
        ("new_users", users["new"], INT_FMT), ("active_users", users["active"], INT_FMT),
        ("online_peak", rep["online"]["max"], INT_FMT), ("online_avg", rep["online"]["avg"], "0.0"),
        ("created", deals["created"], INT_FMT), ("accepted", deals["accepted"], INT_FMT),
        ("funded", deals["funded"], INT_FMT), ("completed", deals["completed"], INT_FMT),
        ("refunded", deals["refunded"], INT_FMT), ("cancelled", deals["cancelled"], INT_FMT),
        ("deposits_u", [dec(x) for x in money["deposits"]], USDT_FMT),
        ("payouts_u", [dec(x) for x in money["payouts"]], USDT_FMT),
        ("refunds_u", [dec(x) for x in money["refunds"]], USDT_FMT),
        ("revenue_u", [dec(x) for x in money["revenue"]], USDT_FMT),
        ("gas_ton", [dec(x) for x in costs["gas"]], TON_FMT),
        ("topups_ton", [dec(x) for x in costs["topups"]], TON_FMT),
        ("balance_end", [dec(x) for x in costs["balance_end"]], TON_FMT),
        ("disputes_opened", d["opened"], INT_FMT),
    ]
    for c, (key, values, fmt) in enumerate(cols, start=1):
        h = put(ws, 1, c, tr[key], bold=True)
        h.fill = HEAD_FILL
        h.alignment = Alignment(wrap_text=True, vertical="top")
        for r, v in enumerate(values, start=2):
            put(ws, r, c, v, fmt)
    _widths(ws, [14] + [13] * (len(cols) - 1))
    ws.row_dimensions[1].height = 45
    ws.freeze_panes = "B2"

    # ---------- Sources ----------
    ws = wb.create_sheet(tr["sources"])
    _widths(ws, [32, 20])
    for c, key in enumerate(("source", "people"), start=1):
        put(ws, 1, c, tr[key], bold=True).fill = HEAD_FILL
    r = 2
    for s in rep["sources"]["by_source"]:
        put(ws, r, 1, tr.get(f'src_{s["source"]}', s["source"]))
        put(ws, r, 2, s["users"], INT_FMT)
        r += 1
    if rep["sources"]["labels"]:
        r += 1
        put(ws, r, 1, tr["by_label"], bold=True).fill = HEAD_FILL
        ws.cell(row=r, column=2).fill = HEAD_FILL
        r += 1
        for s in rep["sources"]["labels"]:
            put(ws, r, 1, str(s["label"] or ""))
            put(ws, r, 2, s["users"], INT_FMT)
            r += 1

    # ---------- Online per day ----------
    ws = wb.create_sheet(tr["online"])
    _widths(ws, [20, 12, 26])
    for c, key in enumerate(("time", "users_online", "peak"), start=1):
        put(ws, 1, c, tr[key], bold=True).fill = HEAD_FILL
    for r, s in enumerate(rep["online"]["last24h"], start=2):
        put(ws, r, 1, _iso_dt(s["at"]), "yyyy-mm-dd hh:mm")
        put(ws, r, 2, s["users"], INT_FMT)
        put(ws, r, 3, s["peak"], INT_FMT)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def file_name(rep: dict) -> str:
    p = rep["period"]
    return f'AmberShell-analytics-{p["from"]}_{p["to"]}.xlsx'
