"""Page capture keeps a page's own text inside the clerk's window (F-B4-32)."""
from resource_librarian import clerk
from resource_librarian.intake import page_text

LEAD = "In deep learning, the transformer is a family of neural network architectures."


def _menu(n: int) -> str:
    return " ".join(f"<li><a href='/m{i}'>Menu entry {i}</a></li>" for i in range(n))


def test_a_page_with_long_menus_gives_the_clerk_its_article_not_its_chrome():
    raw = (f"<html><head><title>Transformer</title><style>.x{{}}</style></head><body>"
           f"<header><nav><ul>{_menu(300)}</ul></nav></header>"
           f"<main><nav id='toc'><ul>{_menu(200)}</ul></nav>"
           f"<p>{LEAD}</p>" + "<p>It relies on attention over the whole sequence.</p>" * 40 +
           f"</main><aside>{_menu(50)}</aside><footer>Privacy policy</footer></body></html>")
    text = page_text(raw)
    assert text.startswith(LEAD)
    assert "Menu entry" not in text and "Privacy policy" not in text
    window = clerk.points(text).clipped()
    assert LEAD in window


def test_a_page_without_structure_keeps_its_whole_text():
    raw = "<html><body>" + "<p>Plain paragraph about caching.</p>" * 30 + "</body></html>"
    assert page_text(raw).startswith("Plain paragraph about caching.")


def test_markup_that_would_hide_most_of_the_page_falls_back_to_the_whole_text():
    body = "<p>Readable text that must not be lost.</p>" * 40
    raw = f"<html><body><header>Site name {body}</body></html>"      # header never closed
    assert "Readable text that must not be lost." in page_text(raw)
