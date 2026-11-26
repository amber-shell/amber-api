"""LEG-03: suspicious words in the deal terms (app/prohibited.py)."""
import pytest

from app.prohibited import incident_kind, normalize, scan_terms, scan_text


def cats(text: str) -> set[str]:
    return {c for c, _ in scan_text(text)}


@pytest.mark.parametrize("text, cat", [
    ("Помогу с обналом USDT", "exchange"),
    ("обналичка карт быстро", "exchange"),
    ("Обмен USDT на рубли по хорошему курсу", "exchange"),
    ("Отмывание денег через крипту", "exchange"),
    ("exchange crypto to cash", "exchange"),
    ("нужны дропы под карты", "accounts"),
    ("Продам аккаунт Telegram с историей", "accounts"),
    ("Аренда SIM-карт", "accounts"),
    ("Ставки на спорт, прогнозы", "gambling"),
    ("Настройка онлайн-казино", "gambling"),
    ("Взлом аккаунта Instagram", "hacking"),
    ("Сделаю DDoS сайта конкурента", "hacking"),
    ("Пробив по номеру", "hacking"),
    ("Поддельный паспорт", "illegal"),
    ("Доставка мефедрона", "illegal"),
    ("Обучу работе с мамонтами", "fraud"),
    ("Гарантированный доход 30% в месяц", "fraud"),
    ("Крякнутый фотошоп", "piracy"),
    ("Накрутка подписчиков", "spam"),
    ("Фейковые отзывы на маркетплейсе", "spam"),
    ("Обход санкций при оплате", "sanctions"),
    ("Эскорт услуги", "abuse"),
])
def test_finds(text, cat):
    assert cat in cats(text), text


@pytest.mark.parametrize("text", [
    "Логотип для кофейни в векторе",
    "Лендинг на Next.js с формой заявки",
    "Ставка за час работы - 20 USDT",                # "bet" without "on sports"
    "Обмен опытом и созвон раз в неделю",            # "exchange" without a currency
    "Скамейка из дуба для сада",                     # not the "scam" stem
    "Магазин на дропшиппинге, выпадающий список (дропдаун)",
    "Санкционированный доступ к API по ключу",       # the Russian word for "authorised" = allowed
    "Отмыть пятна с ковра, клининг",                 # "launder" without money
    "Измерительная рулетка 5 м",
    "Хакатон: прототип за выходные",
    "Защищённый вход через Telegram, ASP.NET",
])
def test_no_false_positive(text):
    assert cats(text) == set(), (text, scan_text(text))


def test_homoglyphs():
    # the stem with a Latin "o", with a zero, and in capitals
    assert normalize("oбнал") == "обнал"
    assert "exchange" in cats("oбнал") and "exchange" in cats("0бнал") and "exchange" in cats("ОБНАЛ")
    # Cyrillic "yo" -> "ye"
    assert normalize("Ёж") == "еж"
    # purely Latin words are not touched (otherwise "cope" would become Cyrillic look-alikes)
    assert normalize("cope with it") == "cope with it"


def test_scan_terms_fields_and_kind():
    found = scan_terms("Обнал USDT", "Описание без проблем", ["Логотип", "Ставки на спорт"])
    assert {(f["field"], f["category"]) for f in found} == {("title", "exchange"), ("criteria", "gambling")}
    assert [f for f in found if f["field"] == "criteria"][0]["index"] == 2
    assert found[0]["match"].startswith("обнал")
    assert incident_kind(found) == "prohibited_words"
    assert incident_kind(scan_terms("Эскорт", None, ["x"])) == "prohibited_words_severe"
    assert incident_kind([]) is None
    # repeats of one word - one finding
    assert len(scan_terms("обнал обнал", "обнал", ["обнал"])) == 1
