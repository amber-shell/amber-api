"""LEG-03: suspicious words in the deal terms (title, description, acceptance criteria).

The words do NOT block deal creation - only an incident in Control, a human decides: false positives are inevitable
(innocent phrases share stems with prohibited ones), and a visible refusal would only teach people to rewrite the words.
Findings are visible to staff only.

What the system does (main.create_deal):
- findings present -> incident `prohibited_words` (warning, in the daily digest) or `prohibited_words_severe`
  (critical, urgent message to dispatchers) - for the `abuse` category (children, sexual services, terrorism);
- a staff member reviews the deal: false alarm -> "Resolve" with a note; violation -> "Cancel deal" (before the deposit,
  /api/control/incidents/{id}/cancel_deal);
- the incident was never resolved and the deal reached the payout -> the payout waits for review (reason
  `prohibited_words` in app/trust.py), then "Confirm" or "Reject and hand to the arbiter".

How we search:
- text in lowercase, Cyrillic "yo" -> "ye";
- "mixed" words (Cyrillic mixed with look-alike Latin letters or digits) are normalised to one alphabet - a common
  way to bypass the filter; purely Latin words are left as is;
- patterns are word beginnings (stems): a stem catches all its endings. Phrases are used where a single word
  is too ambiguous (e.g. "sports betting" rather than "bet"; "forged passport" rather than "passport").
The list is a draft, to be refined by false positives during the pilot; categories = items of the
prohibited deals list (client i18n `prohibited.items`).
"""
import re

# Categories - in the order of the prohibited deals list items
ILLEGAL, FRAUD, HACKING, EXCHANGE, ACCOUNTS, GAMBLING, ABUSE, PIRACY, SANCTIONS, SPAM = (
    "illegal", "fraud", "hacking", "exchange", "accounts", "gambling", "abuse", "piracy", "sanctions", "spam")
SEVERE = {ABUSE}   # -> critical incident and urgent message

# Word stems and phrases (regular expressions without a leading word boundary - compile adds it).
# `\w*` - any ending; `\s+` - whitespace between the words of a phrase.
WORDS: dict[str, list[str]] = {
    ILLEGAL: [
        r"наркот", r"кладмен", r"закладчик", r"мефедрон", r"меф\b", r"амфетамин", r"кокаин", r"героин", r"гашиш",
        r"марихуан", r"экстази", r"мдма", r"боеприпас", r"взрывчат", r"тротил", r"огнестрел",
        r"(поддельн|фальшив|левы)\w*\s+(паспорт|документ|прав|диплом|справк|купюр|деньг|денег)",
        r"drugs?\b", r"cocaine", r"heroin", r"meth\b", r"mdma", r"ecstasy", r"firearm", r"ammo\b", r"ammunition",
        r"explosive", r"fake\s+(passport|id|documents?|diploma|money)", r"counterfeit\s+(money|bills?|notes?)",
    ],
    FRAUD: [
        r"фишинг", r"мамонт", r"скам(?:\b|м?ер|ить|нул|ят|ом)",   # not "bench" (Russian homonym)
        r"финансов\w*\s+пирамид", r"гарантированн\w*\s+(доход|прибыл|заработ)",
        r"phishing", r"scam", r"ponzi", r"pyramid\s+scheme", r"guaranteed\s+(income|profit|returns?)",
    ],
    HACKING: [
        r"взлом", r"ддос", r"дудос", r"вредонос", r"троян", r"стилер", r"малвар", r"кейлоггер", r"ботнет",
        r"пробив", r"кардинг", r"кардер", r"слив\w*\s+баз", r"баз\w*\s+(номеров|клиентов|паспорт)",
        r"hack(?!athon)", r"ddos", r"malware", r"stealer", r"keylogger", r"botnet", r"doxx", r"carding", r"ransomware",
    ],
    EXCHANGE: [
        r"обнал", r"отмыв\w*\s+(деньг|денег|средств|крипт|дох)", r"обменник",   # not "wash a stain"
        r"обмен\w*\s+(крипт|usdt|юсдт|тезер|tether|btc|битко|рубл|долл|евро|валют|ton\b|тон\b)",
        r"(продаж|продам|продать|куплю|купить|покупк)\w*\s+(крипт|usdt|юсдт|битко|btc)",
        r"p2p\s*обмен", r"вывод\w*\s+(на\s+)?карт",
        r"cash\s*-?\s*out", r"money\s+laundering", r"launder", r"(exchange|swap|sell|buy)\w*\s+(crypto|usdt|btc|bitcoin|tether)",
    ],
    ACCOUNTS: [
        r"дроп(?:\b|ы\b|ов\b|у\b|ам\b|овод|пер)",   # not "dropshipping", "dropdown"
        r"(продаж|продам|аренд|сдам|сдаю|куплю)\w*\s+(аккаунт|акк\b|акков|карт|сим|кошел|верифицир)",
        r"верифицированн\w*\s+(аккаунт|акк|кошел)", r"(сим|sim)\s*-?\s*карт",
        r"money\s+mule", r"drop\s+accounts?", r"(sell|rent|buy)\w*\s+(accounts?|bank\s+cards?|sim\s+cards?)",
        r"verified\s+accounts?",
    ],
    GAMBLING: [
        r"казино", r"букмекер", r"беттинг", r"ставк\w*\s+на\s+спорт", r"лотере",
        r"(онлайн|интернет)\W*рулетк",   # not "measuring tape" (Russian homonym)
        r"casino", r"gambling", r"betting", r"bookmaker", r"lottery", r"roulette",
    ],
    ABUSE: [
        r"детск\w*\s+порн", r"несовершеннолетн", r"педофил", r"порно", r"эскорт", r"интим\w*\s+услуг", r"проститу",
        r"терак", r"террор", r"экстремис", r"вербовк",
        r"child\s+porn", r"csam\b", r"underage", r"porn", r"escort\s+(service|girl)", r"prostitut", r"terroris",
        r"extremis",
    ],
    PIRACY: [
        r"пиратск", r"кряк", r"крякнут", r"взломанн\w*\s+(верси|программ|игр|софт)", r"реплик\w*\s+(бренд|часов|сумк)",
        r"warez", r"cracked\s+(version|software|game)", r"keygen", r"replica\s+(watch|bag|brand)",
    ],
    SANCTIONS: [
        r"санкц(?!ионир)", r"sanction",   # not "authorised" (Russian homonym)
    ],
    SPAM: [
        r"спам", r"накрут", r"массов\w*\s+рассылк", r"(фейков|фальшив|поддельн)\w*\s+(отзыв|подписч|голос|лайк)",
        r"spam", r"fake\s+(reviews?|followers?|likes?|votes?)", r"(buy|boost)\w*\s+(followers|likes|views)",
    ],
}

# Before the stem - not a letter or digit (otherwise the stem would match inside longer unrelated words)
_START = r"(?<![0-9a-zа-я])"
PATTERNS = {cat: re.compile("|".join(f"{_START}(?:{w})" for w in words)) for cat, words in WORDS.items()}

# Look-alike characters: Latin letters/digits used in place of Cyrillic, and vice versa
_TO_CYR = str.maketrans({"a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х", "y": "у", "k": "к", "m": "м",
                         "t": "т", "h": "н", "b": "в", "0": "о", "3": "з", "6": "б"})
_TO_LAT = str.maketrans({"а": "a", "с": "c", "е": "e", "о": "o", "р": "p", "х": "x", "у": "y", "к": "k", "м": "m",
                         "т": "t", "н": "h", "в": "b", "0": "o", "1": "i"})
_CYR = re.compile(r"[а-я]")
_LAT = re.compile(r"[a-z]")
_TOKEN = re.compile(r"[0-9a-zа-я]+")

MAX_FINDINGS = 20


def normalize(text: str) -> str:
    """Lowercase, Cyrillic "yo" -> "ye", mixed words - to one alphabet (by the majority of letters)."""
    s = (text or "").lower().replace("ё", "е")

    def fix(m: re.Match) -> str:
        token = m.group(0)
        cyr, lat = len(_CYR.findall(token)), len(_LAT.findall(token))
        if cyr and (lat or any(ch.isdigit() for ch in token)) and cyr >= lat:
            return token.translate(_TO_CYR)
        if lat and cyr and lat > cyr:
            return token.translate(_TO_LAT)
        return token
    return _TOKEN.sub(fix, s)


def scan_text(text: str) -> list[tuple[str, str]]:
    """Findings in one text: [(category, matched fragment)]."""
    s = normalize(text)
    found = []
    for cat, pattern in PATTERNS.items():
        for m in pattern.finditer(s):
            # the fragment extends to the end of the word so staff see the whole word, not just the stem
            end = m.end()
            while end < len(s) and (s[end].isalnum()):
                end += 1
            found.append((cat, s[m.start():end][:60]))
    return found


def scan_terms(title: str, description: str | None, criteria: list[str], brief: str | None = None) -> list[dict]:
    """All findings in the deal terms: [{field, index?, category, match}], without duplicates, at most MAX_FINDINGS.
    brief - the client's order description (service by link)."""
    fields = [("title", None, title), ("description", None, description or "")]
    fields += [("criteria", i + 1, c) for i, c in enumerate(criteria)]
    if brief:
        fields.append(("brief", None, brief))
    seen, result = set(), []
    for field, index, text in fields:
        for cat, match in scan_text(text):
            key = (cat, match)
            if key in seen:
                continue
            seen.add(key)
            item = {"field": field, "category": cat, "match": match}
            if index is not None:
                item["index"] = index
            result.append(item)
            if len(result) >= MAX_FINDINGS:
                return result
    return result


def incident_kind(findings: list[dict]) -> str | None:
    """Incident kind by findings: severe - if there is a category from SEVERE."""
    if not findings:
        return None
    return "prohibited_words_severe" if any(f["category"] in SEVERE for f in findings) else "prohibited_words"


PROHIBITED_KINDS = ("prohibited_words", "prohibited_words_severe")
