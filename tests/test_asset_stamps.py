"""JS/CSS are named by content stamp and cached for good; HTML is not.

Each page view used to revalidate every script and stylesheet with this
server through the tunnel (1.1–1.4 s each on prod). api/asset_version.py
stamps the links so the edge can keep them; these tests fail if a page goes
back to bare links or a stamped asset loses its immutable header.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rollCall"))

from fastapi.testclient import TestClient

_LOCAL_ASSET = re.compile(r'(?:src|href)="(/(?:web|shared|portal|help)/[^"]+\.(?:js|css)(?:\?[^"]*)?)"')


def _client():
    from api.main import create_app
    return TestClient(create_app())


class TestStampedPages(unittest.TestCase):

    def test_every_page_names_its_assets_by_stamp(self):
        c = _client()
        for path in ("/web/", "/web/index.html", "/web/group/tok", "/web/join/tok",
                     "/portal/", "/portal/index.html", "/help/", "/help/index.html"):
            with self.subTest(path=path):
                resp = c.get(path)
                self.assertEqual(resp.status_code, 200)
                links = _LOCAL_ASSET.findall(resp.text)
                self.assertTrue(links, "page names no local JS/CSS")
                for link in links:
                    self.assertRegex(link, r"\?v=[0-9a-f]{10}$")

    def test_html_is_still_revalidated(self):
        c = _client()
        for path in ("/web/", "/web/group/tok", "/portal/", "/help/"):
            with self.subTest(path=path):
                cc = c.get(path).headers.get("Cache-Control", "")
                self.assertIn("no-cache", cc)
                self.assertNotIn("immutable", cc)

    def test_a_stamped_asset_is_immutable(self):
        c = _client()
        links = _LOCAL_ASSET.findall(c.get("/web/").text)
        self.assertTrue(any(l.startswith("/web/app.js?v=") for l in links))
        for link in links:
            with self.subTest(link=link):
                resp = c.get(link)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers.get("Cache-Control"),
                                 "public, max-age=31536000, immutable")

    def test_bare_or_wrong_stamp_keeps_revalidating(self):
        """A stale stamp must not pin today's bytes under yesterday's URL."""
        c = _client()
        for url in ("/web/app.js", "/web/app.js?v=0000000000", "/web/app.js?v=x&y=1"):
            with self.subTest(url=url):
                self.assertEqual(c.get(url).headers.get("Cache-Control"),
                                 "no-cache, must-revalidate")

    def test_the_service_worker_is_never_stamped(self):
        from api import asset_version
        self.assertIsNone(asset_version.stamp_for("/web/sw.js"))
        self.assertNotIn("immutable",
                         _client().get("/web/sw.js").headers.get("Cache-Control", ""))

    def test_stamp_follows_content(self):
        from api import asset_version
        a = asset_version.stamp_for("/web/app.js")
        b = asset_version.stamp_for("/web/style.css")
        self.assertNotEqual(a, b)
        self.assertIsNone(asset_version.stamp_for("/web/../main.py"))
        self.assertIsNone(asset_version.stamp_for("/web/nope.js"))


if __name__ == "__main__":
    unittest.main()


def test_odd_urls_do_not_grow_the_stamp_table():
    # Pre-deploy review: "/web//app.js", "/web///app.js"… (StaticFiles serves
    # them) each added an entry, and misses were remembered too — memory a
    # stranger could grow without bound.
    from api import asset_version as av
    av.stamp_for("/web/app.js")
    before = len(av._hashes)
    for n in range(2, 12):
        assert av.stamp_for("/web" + "/" * n + "app.js") is None
        assert av.stamp_for(f"/web/nope{n}.js") is None
        assert av.stamp_for(f"/web/./app.js?{n}") is None
    assert len(av._hashes) == before
