"""Ban on links in the terms (app/links.py). The same cases are in the frontend test (amber-app/app/lib/links.js)."""
import pytest

from app.links import has_link

LINKS = [
    "как на https://example.com", "http://site.ru/page", "www.example.org", "смотри t.me/channel", "telegram.me/x",
    "сайт example.com", "Example.com/путь", "макет на figma.io", "домен сайт.рф", "a.b.c.dev",
    "HTTPS://EXAMPLE.COM",
]
NOT_LINKS = [
    "Логотип в SVG", "версия 1.2", "Node.js и Vue.js", "ASP.NET Core", "и т.д.", "т.е. всё", "3.5 часа", "e.g. this",
    "Сайт компании Example", "@username", "почта me@site.ru", "файл.pdf", "ООО \"Ромашка\"", "", None,
]


@pytest.mark.parametrize("text", LINKS)
def test_links_found(text):
    assert has_link(text), text


@pytest.mark.parametrize("text", NOT_LINKS)
def test_not_links(text):
    assert not has_link(text), text
