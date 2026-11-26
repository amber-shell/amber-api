"""Business analytics: report for a period - GET /api/analytics/report.

Access: analyst and owner (role analyst, app/staff.py). Aggregate numbers only - no names, Telegram IDs or wallets;
"who brought people" by name - separately, owner only (/api/admin/sources).

Parameters: from, to - dates (UTC, inclusive; last 30 days by default), bucket - day | week | month
(week starts on Monday, like date_trunc in Postgres). Series are aligned to labels - interval starts.

Where things come from:
- users - users.created_at; active - activity_days (unique people per interval); online - metric_samples;
- deals - transition moments from the event log (first event with to_status: accepted / funded / completed / refunded /
  cancelled); funnel - over deals CREATED in the period (how far they got);
- money (USDT, strings without precision loss): deposits - deals funded in the period (deals.amount = deposit);
  executor payouts and revenue (fee) - deals completed in the period (app/money.deal_money: both "fee on top"
  and the old "fee from the amount"); refunds - deals refunded in the period;
- costs (TON, strings): gas - gas_days (operator wallet history on the blockchain, app/gas_ledger.py); of which
  GRAM left in cancelled escrows (0.15 TON x deals cancelled in the period with a created escrow) and TON for gas
  to customers (gas_topup);
- disputes, risks (AML incidents, payout reviews, suspicious words), sources (GROW-03), services.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import DateTime, and_, cast, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import analytics
from app.database import get_db
from app.models import (
    ActivityDay, ChainOperation, Deal, DealEvent, GasDay, Incident, MetricSample, Service, SystemState, User,
)
from app.money import deal_money, fmt_units
from app.operator_funds import STATE_KEY as OPERATOR_BALANCE_KEY, forecast
from app.security import verify_telegram_init_data
from app.sources import KIND_REF
from app.staff import is_analyst
from app.bot_texts import Msg, lang_for, render

router = APIRouter(prefix="/api/analytics")

BUCKETS = ("day", "week", "month")
MAX_POINTS = 400
NANO = 10 ** 9
BATTERY_NANO = 150_000_000          # contract EMERGENCY_RESERVE: stays in a cancelled escrow forever
ESCROW_CANCELLED = 5
OPEN_STATUSES = ("created", "requested", "accepted", "funded", "in_progress", "submitted", "refund_requested",
                 "disputed", "releasing", "refunding")
IN_ESCROW_STATUSES = ("funded", "in_progress", "submitted", "refund_requested", "disputed", "releasing", "refunding")
MILESTONES = ("accepted", "funded", "completed", "refunded", "cancelled")
RISK_KINDS = ("aml_red", "aml_yellow", "payout_review", "prohibited_words", "prohibited_words_severe")


def fmt_nano(n: int) -> str:
    """Nano-TON -> TON string without trailing zeros: 150000000 -> '0.15'."""
    return format((Decimal(n) / Decimal(NANO)).normalize(), "f") if n else "0"


def bucket_of(d: date, unit: str) -> date:
    if unit == "week":
        return d - timedelta(days=d.weekday())
    if unit == "month":
        return d.replace(day=1)
    return d


def bucket_labels(start: date, end: date, unit: str) -> list[date]:
    """Interval starts from start to end inclusive (week - from Monday, month - from the 1st)."""
    out, cur = [], bucket_of(start, unit)
    while cur <= end:
        out.append(cur)
        if unit == "day":
            cur += timedelta(days=1)
        elif unit == "week":
            cur += timedelta(days=7)
        else:
            cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def parse_period(date_from: str | None, date_to: str | None, unit: str, today: date) -> tuple[date, date]:
    """Pure function (tests). Errors - ValueError with a code for the frontend."""
    if unit not in BUCKETS:
        raise ValueError("bad_bucket")
    try:
        end = date.fromisoformat(date_to) if date_to else today
        start = date.fromisoformat(date_from) if date_from else end - timedelta(days=29)
    except ValueError:
        raise ValueError("bad_date") from None
    if start > end:
        raise ValueError("bad_period")
    if len(bucket_labels(start, end, unit)) > MAX_POINTS:
        raise ValueError("range_too_large")
    return start, end


class Series:
    """Values per interval, aligned to labels."""

    def __init__(self, labels: list[date], unit: str):
        self.index = {d: i for i, d in enumerate(labels)}
        self.unit = unit
        self.size = len(labels)

    def empty(self):
        return [0] * self.size

    def put(self, values: list, when, amount=1):
        d = when.date() if isinstance(when, datetime) else when
        i = self.index.get(bucket_of(d, self.unit))
        if i is not None:
            values[i] += amount
        return values


async def _trunc_counts(db, unit, col, *where, count=None):
    """{interval start: number} via date_trunc in Postgres."""
    b = func.date_trunc(unit, col).label("b")
    rows = (await db.execute(select(b, count if count is not None else func.count()).where(*where).group_by(b))).all()
    return {(r[0].date() if isinstance(r[0], datetime) else r[0]): r[1] for r in rows}


def _aligned(labels, counts: dict) -> list:
    return [counts.get(d, 0) for d in labels]


async def build_report(db: AsyncSession, start: date, end: date, unit: str, now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    t0 = datetime.combine(start, datetime.min.time())
    t1 = datetime.combine(end + timedelta(days=1), datetime.min.time())
    labels = bucket_labels(start, end, unit)
    S = Series(labels, unit)

    # ---------- users ----------
    new_users = _aligned(labels, await _trunc_counts(db, unit, User.created_at, User.created_at >= t0,
                                                      User.created_at < t1))
    # date -> timestamp explicitly: otherwise Postgres casts the date to timestamptz in the session time zone
    active = _aligned(labels, await _trunc_counts(db, unit, cast(ActivityDay.day, DateTime), ActivityDay.day >= start,
                                                  ActivityDay.day <= end,
                                                  count=func.count(distinct(ActivityDay.telegram_id))))
    total_end = (await db.execute(select(func.count()).select_from(User).where(User.created_at < t1))).scalar_one()
    period_active = (await db.execute(select(func.count(distinct(ActivityDay.telegram_id))).where(
        ActivityDay.day >= start, ActivityDay.day <= end))).scalar_one()

    async def active_since(days: int) -> int:
        return (await db.execute(select(func.count(distinct(ActivityDay.telegram_id))).where(
            ActivityDay.day > (now.date() - timedelta(days=days))))).scalar_one()

    # ---------- online ----------
    b = func.date_trunc(unit, MetricSample.at).label("b")
    peak_col = func.coalesce(MetricSample.extra["peak"].as_integer(), MetricSample.value)
    online_rows = (await db.execute(select(b, func.max(peak_col), func.avg(MetricSample.value)).where(
        MetricSample.kind == "online", MetricSample.at >= t0, MetricSample.at < t1).group_by(b))).all()
    online_max, online_avg = S.empty(), S.empty()
    for when, mx, avg in online_rows:
        S.put(online_max, when, mx or 0)
        S.put(online_avg, when, round(float(avg or 0), 1))
    last24 = (await db.execute(select(MetricSample.at, MetricSample.value, peak_col).where(
        MetricSample.kind == "online", MetricSample.at >= now - timedelta(hours=24)).order_by(MetricSample.at))).all()

    # ---------- deals ----------
    created_q = select(Deal.id, Deal.created_at, Deal.created_by, Deal.addressed, Deal.service_id).where(
        Deal.created_at >= t0, Deal.created_at < t1)
    created_rows = (await db.execute(created_q)).all()
    created_series = S.empty()
    by_kind = {"customer": 0, "invoice": 0, "addressed": 0, "service": 0}
    for _, at, created_by, addressed, service_id in created_rows:
        S.put(created_series, at)
        kind = "service" if service_id else "addressed" if addressed else "invoice" if created_by == "executor" \
            else "customer"
        by_kind[kind] += 1

    first = (select(DealEvent.deal_id, DealEvent.to_status, func.min(DealEvent.created_at).label("at"))
             .where(DealEvent.to_status.in_(MILESTONES)).group_by(DealEvent.deal_id, DealEvent.to_status).subquery())
    ms_rows = (await db.execute(select(first.c.deal_id, first.c.to_status, first.c.at).where(
        first.c.at >= t0, first.c.at < t1))).all()
    ms_series = {m: S.empty() for m in MILESTONES}
    ms_ids = {m: [] for m in MILESTONES}
    for deal_id, status, at in ms_rows:
        S.put(ms_series[status], at)
        ms_ids[status].append((deal_id, at))

    # funnel: deals created in the period - how far they got
    created_ids = [r[0] for r in created_rows]
    reached = {m: 0 for m in MILESTONES}
    if created_ids:
        for status, n in (await db.execute(select(DealEvent.to_status, func.count(distinct(DealEvent.deal_id))).where(
                DealEvent.deal_id.in_(created_ids), DealEvent.to_status.in_(MILESTONES))
                .group_by(DealEvent.to_status))).all():
            reached[status] = n
    status_now = {s: n for s, n in (await db.execute(select(Deal.status, func.count()).group_by(Deal.status))).all()}

    # ---------- money ----------
    need = {d for m in ("funded", "completed", "refunded") for d, _ in ms_ids[m]}
    deals = {}
    if need:
        deals = {d.id: d for d in (await db.execute(select(Deal).where(Deal.id.in_(need)))).scalars()}
    money = {k: S.empty() for k in ("deposits", "payouts", "refunds", "revenue")}
    totals = {k: 0 for k in money}
    for kind, status, part in (("deposits", "funded", 0), ("payouts", "completed", 2), ("revenue", "completed", 1),
                               ("refunds", "refunded", 0)):
        for deal_id, at in ms_ids[status]:
            deal = deals.get(deal_id)
            if deal is None:
                continue
            units = deal_money(deal)[part]
            S.put(money[kind], at, units)
            totals[kind] += units
    in_escrow = (await db.execute(select(func.coalesce(func.sum(Deal.amount), 0)).where(
        Deal.status.in_(IN_ESCROW_STATUSES)))).scalar_one()
    completed_n = len(ms_ids["completed"])

    # ---------- costs (TON) ----------
    gas, topups = S.empty(), S.empty()
    gas_total = topups_total = 0
    balance_end = [None] * len(labels)
    for g in (await db.execute(select(GasDay).where(GasDay.day >= start, GasDay.day <= end)
                               .order_by(GasDay.day))).scalars():
        S.put(gas, g.day, g.cost)
        S.put(topups, g.day, g.topups)
        gas_total += g.cost
        topups_total += g.topups
        if g.balance_end is not None:
            balance_end[S.index[bucket_of(g.day, unit)]] = g.balance_end
    batteries = (await db.execute(select(func.count(distinct(first.c.deal_id))).select_from(first).join(
        Deal, Deal.id == first.c.deal_id).where(first.c.to_status == "cancelled", first.c.at >= t0, first.c.at < t1,
                                                Deal.escrow_state == ESCROW_CANCELLED))).scalar_one()
    topup_ops = (await db.execute(select(ChainOperation.params).where(
        ChainOperation.kind == "gas_topup", ChainOperation.status == "done", ChainOperation.result == "ok",
        ChainOperation.done_at >= t0, ChainOperation.done_at < t1))).scalars().all()
    gas_topups_nano = sum(int((p or {}).get("value") or 0) for p in topup_ops)
    ledger = await db.get(SystemState, "gas_ledger")
    op_state = await db.get(SystemState, OPERATOR_BALANCE_KEY)
    fc = forecast(op_state.value if op_state else None, now)

    # ---------- disputes ----------
    disputes_opened = _aligned(labels, await _trunc_counts(db, unit, Deal.dispute_opened_at,
                                                           Deal.dispute_opened_at >= t0, Deal.dispute_opened_at < t1))
    resolved = {a: n for a, n in (await db.execute(select(DealEvent.action, func.count()).where(
        DealEvent.action.in_(("resolve_release", "resolve_refund")), DealEvent.created_at >= t0,
        DealEvent.created_at < t1).group_by(DealEvent.action))).all()}

    # ---------- risks ----------
    risk = {k: 0 for k in RISK_KINDS}
    for kind, n in (await db.execute(select(Incident.kind, func.count()).where(
            Incident.kind.in_(RISK_KINDS), Incident.first_seen_at >= t0, Incident.first_seen_at < t1)
            .group_by(Incident.kind))).all():
        risk[kind] = n
    risk["payout_rejected"] = (await db.execute(select(func.count()).select_from(DealEvent).where(
        DealEvent.action == "payout_review_rejected", DealEvent.created_at >= t0,
        DealEvent.created_at < t1))).scalar_one()

    # ---------- sources (arrived in the period) ----------
    in_period = and_(User.created_at >= t0, User.created_at < t1)
    by_source = [{"source": s or "unknown", "users": n} for s, n in (await db.execute(
        select(User.source, func.count()).where(in_period).group_by(User.source))).all()]
    labels_ref = [{"label": s, "users": n} for s, n in (await db.execute(
        select(User.source_label, func.count()).where(in_period, User.source == KIND_REF)
        .group_by(User.source_label))).all()]
    by_source.sort(key=lambda r: -r["users"])
    labels_ref.sort(key=lambda r: -r["users"])

    # ---------- services ----------
    services_active = (await db.execute(select(func.count()).select_from(Service).where(
        Service.status == "active"))).scalar_one()
    order_ids = [r[0] for r in created_rows if r[4]]
    orders_confirmed = 0
    if order_ids:
        orders_confirmed = (await db.execute(select(func.count(distinct(DealEvent.deal_id))).where(
            DealEvent.deal_id.in_(order_ids), DealEvent.to_status == "accepted"))).scalar_one()

    online_users, online_conns = analytics.current_online()
    return {
        "period": {"from": start.isoformat(), "to": end.isoformat(), "bucket": unit},
        "labels": [d.isoformat() for d in labels],
        "generated_at": now.isoformat() + "Z",
        "now": {
            "online": online_users, "online_connections": online_conns,
            "users_total": (await db.execute(select(func.count()).select_from(User))).scalar_one(),
            "active_1d": await active_since(1), "active_7d": await active_since(7), "active_30d": await active_since(30),
            "open_deals": sum(n for s, n in status_now.items() if s in OPEN_STATUSES),
            "in_escrow": format(Decimal(in_escrow).normalize(), "f") if in_escrow else "0",
            "open_disputes": status_now.get("disputed", 0),
            "operator_balance": fmt_nano(fc["balance"]) if fc["balance"] is not None else None,
            "operator_per_day": fmt_nano(fc["per_day"]) if fc["per_day"] else None,
            "operator_days_left": fc["days_left"],
        },
        "users": {"new": new_users, "active": active, "new_total": sum(new_users), "total_end": total_end,
                  "active_total": period_active},
        "online": {"max": online_max, "avg": online_avg,
                   "last24h": [{"at": at.isoformat() + "Z", "users": v, "peak": p} for at, v, p in last24]},
        "deals": {
            "created": created_series, "created_total": len(created_rows), "by_kind": by_kind,
            **{m: ms_series[m] for m in MILESTONES},
            "totals": {m: len(ms_ids[m]) for m in MILESTONES},
            "funnel": {"created": len(created_rows), **reached},
            "status_now": status_now,
        },
        "money": {
            **{k: [fmt_units(v) for v in vals] for k, vals in money.items()},
            "totals": {k: fmt_units(v) for k, v in totals.items()},
            "avg_deposit": fmt_units(totals["deposits"] // len(ms_ids["funded"])) if ms_ids["funded"] else "0",
            "avg_revenue": fmt_units(totals["revenue"] // completed_n) if completed_n else "0",
        },
        "costs": {
            "gas": [fmt_nano(v) for v in gas], "topups": [fmt_nano(v) for v in topups],
            "balance_end": [fmt_nano(v) if v is not None else None for v in balance_end],
            "totals": {"gas": fmt_nano(gas_total), "topups": fmt_nano(topups_total),
                       "batteries": fmt_nano(batteries * BATTERY_NANO), "gas_topups": fmt_nano(gas_topups_nano)},
            "batteries_count": batteries, "gas_topups_count": len(topup_ops),
            "per_completed_deal": fmt_nano(gas_total // completed_n) if completed_n and gas_total > 0 else None,
            "synced_at": ((ledger.value or {}).get("synced_at") + "Z") if ledger and (ledger.value or {}).get(
                "synced_at") else None,
        },
        "disputes": {"opened": disputes_opened, "opened_total": sum(disputes_opened),
                     "resolved_executor": resolved.get("resolve_release", 0),
                     "resolved_customer": resolved.get("resolve_refund", 0),
                     "open_now": status_now.get("disputed", 0)},
        "risk": risk,
        "sources": {"by_source": by_source, "labels": labels_ref[:50]},
        "services": {"active": services_active, "orders": len(order_ids), "orders_confirmed": orders_confirmed},
    }


@router.get("/report")
async def analytics_report(
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    bucket: str = Query("day"),
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    if not await is_analyst(db, str(current_user["id"])):
        raise HTTPException(403, "analyst_only")
    try:
        start, end = parse_period(date_from, date_to, bucket, datetime.utcnow().date())
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return await build_report(db, start, end, bucket)


class ExportBody(BaseModel):
    date_from: str | None = None
    date_to: str | None = None
    bucket: str = "day"


@router.post("/export")
async def analytics_export(
    payload: ExportBody,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """The same report as an Excel file in the private chat with the bot (downloads inside Telegram are unreliable)."""
    from app.analytics_export import build_workbook, file_name   # openpyxl is loaded only for the export
    from app.files import XLSX_MIME, FileError, send_bytes_to_chat

    uid = str(current_user["id"])
    if not await is_analyst(db, uid):
        raise HTTPException(403, "analyst_only")
    try:
        start, end = parse_period(payload.date_from, payload.date_to, payload.bucket, datetime.utcnow().date())
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    rep = await build_report(db, start, end, payload.bucket)
    user = await db.get(User, uid)
    lang = lang_for(user.language, user.language_code) if user else "ru"
    data = build_workbook(rep, lang)
    caption = render(Msg("file.analytics", date_from=rep["period"]["from"], date_to=rep["period"]["to"]), lang)
    try:
        await send_bytes_to_chat(uid, data, file_name(rep), XLSX_MIME, caption)
    except FileError as e:
        raise HTTPException(409 if str(e) == "bot_not_started" else 503, str(e)) from None
    print(f"[ANALYTICS] {uid} exported a report {rep['period']['from']}...{rep['period']['to']} ({len(data)} bytes)")
    return {"ok": True, "size": len(data)}
