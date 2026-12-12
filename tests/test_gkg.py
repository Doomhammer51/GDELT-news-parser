import io
import zipfile
from datetime import datetime

import httpx

from gkglite import GkgFetcher, GkgParser, average_tone, filter_by_keywords


def line(record_id="20261212120000-1", url="https://example.org/a", themes="", orgs="", tone=""):
    f = [""] * 27
    f[0], f[1], f[2], f[3], f[4] = record_id, "20261212120000", "1", "example.org", url
    f[8], f[14], f[15] = themes, orgs, tone
    return "\t".join(f)


def test_parse_line():
    r = GkgParser.parse_line(line(themes="MILITARY,10;ARMS_DEAL,20", orgs="Rheinmetall,5", tone="-2.5,1,3.5,4.5,20,0,300"))
    assert r.themes == ["MILITARY", "ARMS_DEAL"]
    assert r.organizations == ["Rheinmetall"]
    assert r.tone.tone == -2.5
    assert average_tone([r]) == -2.5


def test_empty_and_short_lines():
    assert GkgParser.parse_lines(["", "\t\t"]) == []
    assert GkgParser.parse_line("id-only").record_id == "id-only"


def test_whole_word_filter():
    deal = GkgParser.parse_line(line("a", themes="ARMS_DEAL,1"))
    farm = GkgParser.parse_line(line("b", url="https://example.org/farms-in-tirana"))
    assert filter_by_keywords([deal, farm], ["arms", "iran"]) == [deal]
    assert filter_by_keywords([deal], []) == []


def test_slot_urls():
    f = GkgFetcher()
    assert f.url_for(datetime(2026, 12, 12, 12, 44, 59)).endswith("/20261212123000.gkg.csv.zip")
    assert f.previous_slot(datetime(2026, 12, 12, 0, 5)) == datetime(2026, 12, 11, 23, 45)


def test_fetch_latest_walks_back_after_404():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.csv", line())

    def handler(request):
        u = str(request.url)
        if u.endswith("lastupdate.txt"):
            return httpx.Response(200, text="1 abc http://data.gdeltproject.org/gdeltv2/20261212120000.gkg.csv.zip\n")
        if "20261212114500" in u:
            return httpx.Response(200, content=buf.getvalue())
        return httpx.Response(404)

    f = GkgFetcher()
    f._client = httpx.Client(transport=httpx.MockTransport(handler))
    assert len(f.fetch_latest()) == 1
