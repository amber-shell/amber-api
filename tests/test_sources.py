"""GROW-03: parsing the launch link parameter (app/sources.py)."""
from app.sources import (KIND_DEAL, KIND_DIRECT, KIND_INVITE, KIND_OTHER, KIND_PASSPORT, KIND_REF,
                         parse_start_param)

UUID = "b5d2a117-b505-4393-a200-acabef880819"


def test_direct():
    assert parse_start_param(None)["kind"] == KIND_DIRECT
    assert parse_start_param("")["kind"] == KIND_DIRECT


def test_ref_label_lowercased():
    p = parse_start_param("ref_VC_Post-1")
    assert p["kind"] == KIND_REF and p["label"] == "vc_post-1"


def test_ref_bad_label_is_other():
    assert parse_start_param("ref_")["kind"] == KIND_OTHER
    assert parse_start_param("ref_" + "a" * 33)["kind"] == KIND_OTHER


def test_deal():
    p = parse_start_param("deal_" + UUID)
    assert p["kind"] == KIND_DEAL and p["deal_id"] == UUID
    assert parse_start_param("deal_not-a-uuid")["kind"] == KIND_OTHER


def test_invite():
    p = parse_start_param("invite_Ab3-x_9")
    assert p["kind"] == KIND_INVITE and p["invite_code"] == "Ab3-x_9"


def test_passport():
    p = parse_start_param("passport_Zx9-_aB")
    assert p["kind"] == KIND_PASSPORT and p["passport_code"] == "Zx9-_aB"
    assert parse_start_param("passport_")["kind"] == KIND_OTHER


def test_other_kept_and_garbage_dropped():
    p = parse_start_param("control")
    assert p["kind"] == KIND_OTHER and p["label"] == "control"
    bad = parse_start_param("ref_a b<script>")
    assert bad["kind"] == KIND_OTHER and bad["label"] is None
    assert parse_start_param("x" * 65)["label"] is None
