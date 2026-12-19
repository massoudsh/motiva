import http.client
from html.parser import HTMLParser
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from test_server import OperationsFixture


APP = Path(__file__).resolve().parent
LANDING = APP.parent / 'landing'


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def attrs(self, tag):
        return [attrs for name, attrs in self.tags if name == tag]


class LandingIdentityTests(unittest.TestCase):
    def test_persian_structure_and_local_assets(self):
        page = Page((LANDING / 'index.html').read_text(encoding='utf-8'))
        self.assertEqual(page.attrs('html'), [{'lang': 'fa', 'dir': 'rtl'}])
        self.assertEqual(len(page.attrs('h1')), 1)
        ids = [attrs['id'] for _, attrs in page.tags if 'id' in attrs]
        self.assertEqual(len(ids), len(set(ids)))
        for attr in ('aria-labelledby',):
            for _, attrs in page.tags:
                for target in attrs.get(attr, '').split():
                    self.assertIn(target, ids)
        for attrs in page.attrs('a'):
            if attrs['href'].startswith('#'):
                self.assertIn(attrs['href'][1:], ids)
        self.assertTrue(page.attrs('link'))
        for attrs in page.attrs('link'):
            self.assertFalse(urlsplit(attrs['href']).netloc)
            self.assertTrue((LANDING / attrs['href']).is_file())
        self.assertFalse(page.attrs('script'))
        self.assertFalse(page.attrs('form'))
        self.assertTrue(all(attrs.get('dir') == 'ltr' for attrs in page.attrs('bdi')))


class DashboardIdentityTests(OperationsFixture):
    def test_dashboard_delivers_local_font_and_stylesheet(self):
        client = http.client.HTTPConnection(*self.http.server_address, timeout=5)
        self.addCleanup(client.close)

        def fetch(path, expected_type):
            client.request('GET', path)
            response = client.getresponse()
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('Content-Type'), expected_type)
            self.assertEqual(int(response.getheader('Content-Length')), len(body))
            return body

        page = Page(fetch('/', 'text/html; charset=utf-8').decode())
        self.assertIn({'rel': 'stylesheet', 'href': 'assets/typography.css'}, page.attrs('link'))
        css = fetch('/assets/typography.css', 'text/css; charset=utf-8')
        self.assertIn(b'vazirmatn-v33.003.woff2', css)
        font = fetch('/assets/vazirmatn-v33.003.woff2', 'font/woff2')
        self.assertEqual(font[:4], b'wOF2')
        self.assertEqual(font, (APP / 'assets/vazirmatn-v33.003.woff2').read_bytes())
