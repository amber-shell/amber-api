"""Bot message dictionary (app/bot_texts.py): language pairs, placeholders, language choice, all keys used in code exist."""
import re
import string
from pathlib import Path

from app.bot_texts import BUTTONS, LANGS, TEXTS, Msg, button_label, lang_for, render

APP = Path(__file__).resolve().parent.parent / "app"


def placeholders(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


def test_every_text_has_both_languages_with_same_placeholders():
    for key, entry in TEXTS.items():
        assert set(entry) == set(LANGS), key
        assert placeholders(entry["ru"]) == placeholders(entry["en"]), key
    for key, entry in BUTTONS.items():
        assert set(entry) == set(LANGS), key


def test_lang_for():
    assert lang_for("en", "ru") == "en"          # the choice in Profile beats the Telegram language
    assert lang_for("ru", "en") == "ru"
    assert lang_for(None, "ru-RU") == "ru"
    assert lang_for(None, "uk") == "en"          # other Telegram languages - English (as in the interface)
    assert lang_for(None, "en") == "en"
    assert lang_for(None, None) == "ru"          # language unknown (has not visited since the update) - Russian
    assert lang_for("de", None) == "ru"          # an unknown choice value - as "not chosen"


def test_render_nested_and_plain():
    msg = Msg("deal.dispute", side=Msg("side.executor"), title="Logo", reason="late")
    assert render(msg, "ru") == "⚖️ Исполнитель открыл спор по \"Logo\". Сделку рассмотрит арбитр. Причина: late"
    assert render(msg, "en").startswith("⚖️ The executor opened a dispute on \"Logo\"")
    assert render("plain text", "en") == "plain text"
    assert button_label("open_control", "en") == "Open Control"
    assert button_label("unknown", "en") == "unknown"


def test_all_keys_used_in_code_exist():
    """Every Msg("...") and string key in the message tables is in the dictionary; Msg(f"side.{x}") - all sides."""
    source = "\n".join(p.read_text(encoding="utf-8") for p in APP.glob("*.py"))
    sections = "deal|pay|time|dev|arb|staff|watch|work|ctl|side|side_l|word"
    used = set(re.findall(rf'"((?:{sections})\.[a-z_0-9]+)"', source))
    assert len(used) > 40, f"too few keys found ({len(used)}) - the regex is outdated"
    missing = sorted(k for k in used if k not in TEXTS)
    assert not missing, missing
    for side in ("customer", "executor", "unknown"):
        assert f"side.{side}" in TEXTS and f"side_l.{side}" in TEXTS
    for key in ("time.dispute_overdue", "time.dispute_soon"):
        assert key in TEXTS and f"{key}_free" in TEXTS


def test_no_russian_bot_strings_left_in_sends():
    """No Russian strings directly in send calls - only Msg."""
    pattern = re.compile(r"(notify_user|send_bot_message|notify_staff|extra_messages\.append)\([^)]*f?\"[^\"]*[А-Яа-я]")
    for path in APP.glob("*.py"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            assert not pattern.search(line), f"{path.name}:{n}: {line.strip()}"
