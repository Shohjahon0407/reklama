"""Collected content is untrusted: it must never run as script in the panel."""

from builder import ITEM_XSS
from panel.web import clean_html, mark_spans, safe_url


def test_post_with_script_is_escaped(client):
    page = client.get(f"/items/{ITEM_XSS}").text
    assert "<script>alert" not in page
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in page
    # the formatted (text_html) view keeps formatting only
    assert "onclick" not in page and "steal()" not in page
    assert "javascript:alert(2)" not in page
    assert "tg-emoji" not in page
    assert "<b>Salom</b>" in page
    # neither the formatted text nor the post's button may become a javascript: link
    assert "javascript:" not in page
    assert "Tugmalar" in page and ">Bos</a>" in page


def test_api_returns_the_raw_text(client):
    data = client.get(f"/api/items/{ITEM_XSS}").json()
    assert data["text"].startswith("<script>")  # JSON is data; escaping is the renderer's job


def test_clean_html_allow_list():
    out = str(clean_html('<a href="https://x.uz" onclick="e()">x</a><img src=x onerror=alert(1)>'
                         '<iframe src="https://evil"></iframe><b style="x">b</b>'))
    assert out == '<a href="https://x.uz" target="_blank" rel="noopener noreferrer nofollow">x</a><b>b</b>'


def test_mark_spans_escapes_and_merges():
    out = str(mark_spans("<b>a & b</b>", [(3, 8, "v-1", 'rule "x"'), (5, 10, "v-2", "y")]))
    assert out == ('&lt;b&gt;<a id="v-2"></a><mark class="ev" id="v-1" title="rule &#34;x&#34; · y">a &amp; b&lt;/'
                   '</mark>b&gt;')
    assert str(mark_spans("abc", [(5, 9, "v-1", "out of range")])) == "abc"


def test_safe_url():
    assert safe_url("https://t.me/x") == "https://t.me/x"
    assert safe_url("tg://resolve?domain=x") == "tg://resolve?domain=x"
    for bad in ("javascript:alert(1)", " JaVaScRiPt:alert(1)", "data:text/html,x", "vbscript:x", None, ""):
        assert safe_url(bad) == "#"
