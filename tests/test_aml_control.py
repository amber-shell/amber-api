"""SEC-15: permissions on address lists - "stricter - any dispatcher, softer - owner only"."""
from app import aml_control
from app.aml_control import can_change, rights


def test_can_change(monkeypatch):
    monkeypatch.setattr(aml_control, "is_owner", lambda uid: uid == "owner")
    # dispatcher: may tighten
    assert can_change("disp", "block", removing=False)      # to the blocklist
    assert can_change("disp", "allow", removing=True)       # remove from the allowlist
    # dispatcher: may not soften
    assert not can_change("disp", "allow", removing=False)  # to the allowlist
    assert not can_change("disp", "block", removing=True)   # remove from the blocklist
    # owner - everything
    assert all(can_change("owner", k, r) for k in ("block", "allow") for r in (False, True))


def test_rights(monkeypatch):
    monkeypatch.setattr(aml_control, "is_owner", lambda uid: uid == "owner")
    blocked = type("E", (), {"kind": "block"})()
    allowed = type("E", (), {"kind": "allow"})()
    assert rights("disp", None) == {"block": True, "allow": False, "remove": False, "is_owner": False}
    assert rights("disp", blocked) == {"block": False, "allow": False, "remove": False, "is_owner": False}
    assert rights("disp", allowed) == {"block": True, "allow": False, "remove": True, "is_owner": False}
    assert rights("owner", blocked) == {"block": False, "allow": True, "remove": True, "is_owner": True}
