"""Ban on links in the deal terms.

Why: the contract must be immutable, but content behind a link can be changed after consent (Google Docs), deleted
or access-restricted - the arbiter will not know what the parties saw. A detailed spec goes as a PDF file (its
fingerprint is part of the terms); links, if needed, go inside the PDF. The ban applies to the title, description and
criteria; the delivery form is untouched (on delivery the executor gives links to the result).

What counts as a link: http(s)://, www., t.me/ and name.zone where the zone is from a list of domain zones. The zone is lowercase:
so "ASP.NET" is not caught, while "example.com" is. False positives are possible ("Socket.io") - the person sees
a red warning and rewrites it ("Socket IO"). An email address (me@site.ru) is not a link - it is a contact.
The SAME rule is in the frontend: amber-app/app/lib/links.js (change together; tests - tests/test_links.py and
amber-app/tests/links.test.mjs).
"""
import re

TLDS = (
    "com|ru|org|net|io|dev|app|me|info|biz|co|xyz|site|online|store|shop|tech|ai|su|ua|by|kz|uk|de|fr|us|eu|tv|gg|"
    "ly|cc|cloud|website|ton|рф|онлайн|сайт"
)
LINK_RE = re.compile(
    r"(?:(?i:https?://|www\.)|(?<![\w.-])(?i:t|telegram)\.me/"
    r"|(?<![\w@.-])[\w-]+(?:\.[\w-]+)*\.(?:" + TLDS + r")(?![\w-]))"
)


def has_link(text: str | None) -> bool:
    return bool(text) and LINK_RE.search(text) is not None
