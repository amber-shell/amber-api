"""Service by link: order rules and the service fingerprint (app/services.py)."""
from types import SimpleNamespace

from app import services
from app.services import order_problem, service_hash


def svc(**kw):
    base = dict(status="active", owner_id="1", capacity=None, acceptance_criteria=[])
    return SimpleNamespace(**{**base, **kw})


FREE = {"pending": 0, "busy": 0, "completed": 0, "total": 0}


def test_order_allowed():
    assert order_problem(svc(), "2", FREE, 0, 0) is None


def test_order_blockers_in_order():
    assert order_problem(svc(status="closed"), "2", FREE, 0, 0) == "service_closed"
    assert order_problem(svc(status="paused"), "2", FREE, 0, 0) == "service_paused"
    assert order_problem(svc(acceptance_criteria=["старый критерий"]), "2", FREE, 0, 0) == "service_outdated"
    assert order_problem(svc(), "1", FREE, 0, 0) == "service_self"
    assert order_problem(svc(), "2", FREE, 1, 1) == "service_order_pending"
    assert order_problem(svc(), "2", FREE, services.MAX_PENDING_ORDERS, 0) == "service_order_limit"
    assert order_problem(svc(), "2", {**FREE, "pending": services.MAX_SERVICE_QUEUE}, 0, 0) == "service_queue_full"
    assert order_problem(svc(capacity=2), "2", {**FREE, "busy": 2}, 0, 0) == "service_busy"
    assert order_problem(svc(capacity=2), "2", {**FREE, "busy": 1}, 0, 0) is None


ARGS = ("1", "Монтаж", "До 3 минут", ["1080p"], ["Ссылка"], 50_000_000, 100, 5, None)


def test_service_hash_stable_and_sensitive():
    h = service_hash(*ARGS)
    assert h == service_hash(*ARGS) and len(h) == 64
    changed = list(ARGS)
    changed[5] = 51_000_000
    assert service_hash(*changed) != h
    att = {"name": "tz.pdf", "size": 1, "sha256": "ab" * 32, "file_id": "X"}
    att2 = {**att, "file_id": "Y"}   # where the file is stored in Telegram - not part of the terms
    assert service_hash(*ARGS[:8], att) == service_hash(*ARGS[:8], att2) != h
