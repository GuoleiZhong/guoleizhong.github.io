"""Offline integration tests for the staged Google Sites mirror and renderer."""
from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from http.client import IncompleteRead
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

from PIL import Image

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import sync_google_sites as sync
from google_sites import ParseError, parse_pages

FIXTURES = Path(__file__).parent / 'fixtures'
SEPTEMBER = datetime(2026, 9, 26, 12, tzinfo=timezone.utc)


def pdf_bytes(label: str) -> bytes:
    """A complete one-page PDF, including correct object offsets and xref."""
    label = re.sub(r'[^a-zA-Z0-9 ._-]', '', label)
    stream = f'BT /F1 12 Tf 36 72 Td ({label}) Tj ET'.encode('ascii')
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 144 144] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
               b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    data = b'%PDF-1.4\n'
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += str(number).encode() + b' 0 obj\n' + body + b'\nendobj\n'
    xref = len(data)
    data += b'xref\n0 6\n0000000000 65535 f \n'
    data += b''.join(f'{offset:010d} 00000 n \n'.encode() for offset in offsets[1:])
    return data + b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n' + str(xref).encode() + b'\n%%EOF\n'


def image_bytes() -> bytes:
    out = BytesIO()
    Image.new('RGB', (64, 48), (45, 75, 95)).save(out, 'PNG')
    return out.getvalue()


class FakeGoogle:
    """Public page/PDF/image responses; unknown or missing URLs fail loudly."""
    def __init__(self, pages: dict[str, str]):
        self.pages = deepcopy(pages)
        content = parse_pages(pages)
        urls = sync.item_links(content) | {content['profile']['cv']}
        self.pdfs = {sync.drive_id(url): pdf_bytes(sync.drive_id(url)) for url in urls if sync.drive_id(url)}
        self.images = {content['profile']['portrait']: image_bytes(), content['bannerUrl']: image_bytes()}
        self.requests: list[tuple[str, int]] = []

    def __call__(self, url: str, limit: int) -> bytes:
        self.requests.append((url, limit))
        for page, html in self.pages.items():
            if url == sync.BASE + page:
                return html.encode('utf-8')
        if url in self.images:
            return self.images[url]
        part = urlsplit(url)
        if part.hostname == 'drive.usercontent.google.com':
            identifier = parse_qs(part.query).get('id', [''])[0]
            if identifier not in self.pdfs:
                raise sync.SyncError('Mock public document is missing or private')
            return self.pdfs[identifier]
        raise AssertionError('Unexpected URL in offline test: ' + url)


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}


class FetchTests(unittest.TestCase):
    def response(self, data: bytes = b'complete response', headers: dict | None = None) -> MagicMock:
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = headers or {}
        response.read.return_value = data
        return response

    def fetch_request(self, url: str) -> Request:
        with patch.object(sync, 'build_opener') as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.headers = {}
            response.read.return_value = b'public response'
            self.assertEqual(sync.fetch(url, 1024), b'public response')
            return build.return_value.open.call_args.args[0]

    def test_sites_html_is_fresh_to_avoid_expired_image_links(self):
        with patch.object(sync.time, 'time_ns', return_value=123456789):
            request = self.fetch_request(sync.BASE + 'home?existing=yes')
        part = urlsplit(request.full_url)
        self.assertEqual(part.hostname, 'sites.google.com')
        self.assertEqual(part.path, '/view/guoleizhongshomepage/home')
        self.assertEqual(parse_qs(part.query), {'existing': ['yes'], 'homepage_sync': ['123456789']})

    def test_signed_image_and_document_urls_are_preserved(self):
        for url in ('https://sites.google.com/sitesv-images-rt/signed-image=w1280',
                    sync.drive_download_url('PublicDocument012345')):
            with self.subTest(url=url):
                self.assertEqual(self.fetch_request(url).full_url, url)

    def test_transient_http_recovery_honors_bounded_retry_after(self):
        url = sync.BASE + 'home'
        for retry_after, expected_wait in [('12', 12), ('3600', 30), ('invalid', 2),
                                           ('Thu, 15 Oct 2026 04:00:12 GMT', 12)]:
            with self.subTest(retry_after=retry_after), patch.object(sync, 'build_opener') as build, \
                    patch.object(sync.time, 'sleep') as sleep, \
                    patch.object(sync.time, 'time', return_value=datetime(2026, 10, 15, 4, tzinfo=timezone.utc).timestamp()):
                failure = HTTPError(url, 429, 'Too Many Requests', {'Retry-After': retry_after}, None)
                build.return_value.open.side_effect = [failure, self.response()]
                self.assertEqual(sync.fetch(url, 1024), b'complete response')
                self.assertEqual(build.return_value.open.call_count, 2)
                sleep.assert_called_once_with(expected_wait)

    def test_permanent_http_failure_is_labeled_without_exposing_signed_url(self):
        url = 'https://sites.google.com/sitesv-images-rt/secret-signed-path?token=secret-query'
        for status in (403, 404):
            with self.subTest(status=status), patch.object(sync, 'build_opener') as build, \
                    patch.object(sync.time, 'sleep') as sleep:
                build.return_value.open.side_effect = HTTPError(url, status, url, {}, None)
                with self.assertRaises(sync.DownloadError) as caught:
                    sync.fetch(url, 1024)
                error = caught.exception
                self.assertEqual(error.status, status)
                self.assertFalse(error.transient)
                self.assertIn(f'HTTP {status}', str(error))
                self.assertIn('Google image at sites.google.com', str(error))
                self.assertNotIn('secret', str(error))
                self.assertEqual(build.return_value.open.call_count, 1)
                sleep.assert_not_called()

    def test_exhausted_http_retries_report_page_and_status_without_final_sleep(self):
        url = sync.BASE + 'research?private-query=secret'
        with patch.object(sync, 'build_opener') as build, patch.object(sync.time, 'sleep') as sleep:
            build.return_value.open.side_effect = HTTPError(url, 503, url, {}, None)
            with self.assertRaises(sync.DownloadError) as caught:
                sync.fetch(url, 1024)
            self.assertEqual(caught.exception.status, 503)
            self.assertTrue(caught.exception.transient)
            self.assertIn('Google Sites research page', str(caught.exception))
            self.assertIn('HTTP 503', str(caught.exception))
            self.assertNotIn('secret', str(caught.exception))
            self.assertEqual(build.return_value.open.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4])

    def test_transport_failures_retry_and_recover_without_leaking_details(self):
        url = sync.drive_download_url('PublicDocument012345')
        for failure in (URLError('secret signed URL'), TimeoutError('secret signed URL'),
                        OSError('secret signed URL'), IncompleteRead(b'secret partial bytes', 100)):
            with self.subTest(failure=type(failure).__name__), patch.object(sync, 'build_opener') as build, \
                    patch.object(sync.time, 'sleep') as sleep:
                first = self.response()
                first.read.side_effect = failure
                build.return_value.open.side_effect = [first, self.response()]
                self.assertEqual(sync.fetch(url, 1024), b'complete response')
                self.assertEqual(build.return_value.open.call_count, 2)
                sleep.assert_called_once_with(2)
                build.return_value.open.reset_mock()
                sleep.reset_mock()
                build.return_value.open.side_effect = failure
                with self.assertRaises(sync.DownloadError) as caught:
                    sync.fetch(url, 1024)
                self.assertTrue(caught.exception.transient)
                self.assertIsNone(caught.exception.status)
                self.assertIn('Google Drive document', str(caught.exception))
                self.assertNotIn('secret', str(caught.exception))
                self.assertEqual(build.return_value.open.call_count, 3)
                self.assertEqual(sleep.call_count, 2)

    def test_empty_and_short_responses_retry_but_never_return_partial_bytes(self):
        for data, headers in [(b'', {}), (b'partial', {'Content-Length': '100'})]:
            with self.subTest(data=data), patch.object(sync, 'build_opener') as build, \
                    patch.object(sync.time, 'sleep') as sleep:
                build.return_value.open.side_effect = [self.response(data, headers), self.response()]
                self.assertEqual(sync.fetch(sync.BASE + 'home', 1024), b'complete response')
                sleep.assert_called_once_with(2)
                build.return_value.open.reset_mock()
                sleep.reset_mock()
                build.return_value.open.side_effect = None
                build.return_value.open.return_value = self.response(data, headers)
                with self.assertRaises(sync.DownloadError) as caught:
                    sync.fetch(sync.BASE + 'home', 1024)
                self.assertTrue(caught.exception.transient)
                self.assertEqual(build.return_value.open.call_count, 3)
                self.assertEqual(sleep.call_count, 2)

    def test_oversized_or_invalid_length_is_rejected_without_retry(self):
        cases = [(b'large response', {}, 4), (b'partial', {'Content-Length': '2048'}, 1024),
                 (b'partial', {'Content-Length': '-1'}, 1024),
                 (b'partial', {'Content-Length': 'invalid'}, 1024)]
        for data, headers, limit in cases:
            with self.subTest(headers=headers, limit=limit), patch.object(sync, 'build_opener') as build, \
                    patch.object(sync.time, 'sleep') as sleep:
                response = self.response(data, headers)
                build.return_value.open.return_value = response
                with self.assertRaises(sync.DownloadError) as caught:
                    sync.fetch(sync.BASE + 'home', limit)
                self.assertFalse(caught.exception.transient)
                self.assertEqual(build.return_value.open.call_count, 1)
                sleep.assert_not_called()
                if headers:
                    response.read.assert_not_called()


class SyncIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pages = {name: (FIXTURES / (name + '.html')).read_text(encoding='utf-8') for name in sync.PAGES}
        cls.base_temp = tempfile.TemporaryDirectory(prefix='guolei-sync-test-base-')
        cls.base = Path(cls.base_temp.name) / 'site'
        for relative in ('source', 'assets/fonts', 'assets/images', 'files'):
            (cls.base / relative).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / 'build.py', cls.base / 'source/build.py')
        content = parse_pages(cls.pages)
        (cls.base / 'source/content.json').write_text(json.dumps(content), encoding='utf-8')
        (cls.base / 'source/local-files.json').write_text('{}', encoding='utf-8')
        for relative in ('assets/style.css', 'assets/fonts/lora-latin.woff2', 'assets/favicon.svg'):
            (cls.base / relative).write_bytes(b'fixture asset')
        with redirect_stdout(StringIO()):
            sync.mirror(cls.base, FakeGoogle(cls.pages), now=SEPTEMBER)

    @classmethod
    def tearDownClass(cls):
        cls.base_temp.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='guolei-sync-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'site'
        shutil.copytree(self.base, self.root)
        self.google = FakeGoogle(self.pages)

    def mirror(self, **kwargs):
        with redirect_stdout(StringIO()):
            return sync.mirror(self.root, self.google, now=kwargs.pop('now', SEPTEMBER), **kwargs)

    def test_unchanged_sync_is_idempotent(self):
        before = tree_bytes(self.root)
        changed = self.mirror(now=datetime(2026, 9, 29, tzinfo=timezone.utc))
        self.assertEqual(changed, [])
        self.assertEqual(tree_bytes(self.root), before)
        pdf_requests = [url for url, _ in self.google.requests if 'drive.usercontent.google.com' in url]
        self.assertEqual(len(pdf_requests), len(self.google.pdfs))

    def test_travel_page_navigation_redirect_and_future_updates(self):
        html = (self.root / 'travel-conference.html').read_text()
        data = json.loads((self.root / 'source/content.json').read_text())
        from html import escape
        positions = [html.index(escape(label, quote=True))
                     for label in ('Upcoming:', 'Past:')]
        self.assertLess(*positions)
        self.assertIn('16 January 2027', html)
        self.assertIn('18 April 2022', html)
        for row in data['travelItems']:
            for link in row['links']:
                self.assertIn('href="' + escape(link['url'], quote=True) + '"', html)
        for name in ('index.html', 'research.html', 'talks.html', 'teaching.html', 'links.html'):
            nav = (self.root / name).read_text().split('</nav>')[0]
            self.assertLess(nav.index('href="talks.html"'), nav.index('href="travel-conference.html"'))
            self.assertLess(nav.index('href="travel-conference.html"'), nav.index('href="teaching.html"'))
        redirect = (self.root / 'travel-conference/index.html').read_text()
        self.assertIn('../travel-conference.html', redirect)
        self.google.pages['travel-conference'] = self.pages['travel-conference'].replace('16 January 2027', '17 January 2027')
        changed = self.mirror()
        self.assertIn('travel-conference.html', changed)
        html = (self.root / 'travel-conference.html').read_text()
        self.assertIn('17 January 2027', html)
        self.assertNotIn('16 January 2027', html)
        self.assertEqual(self.mirror(), [])

    def test_invalid_travel_page_and_large_removal_preserve_published_site(self):
        before = tree_bytes(self.root)
        self.google.pages['travel-conference'] = '<html><title>Sign in</title></html>'
        with self.assertRaises(ParseError):
            self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        source = self.pages['travel-conference']
        self.google.pages['travel-conference'] = re.sub(r'<li\b[^>]*>.*?</li>', '', source, flags=re.S)
        with self.assertRaisesRegex(sync.SyncError, 'Unexpected loss of travelItems'):
            self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        self.mirror(allow_large_removal=True)
        html = (self.root / 'travel-conference.html').read_text()
        self.assertIn('Upcoming:', html)
        self.assertIn('Past:', html)
        self.assertNotIn('16 January 2027', html)
        self.assertEqual(self.mirror(), [])

    def test_email_addresses_remain_plain_text_without_domain_or_mail_links(self):
        for separator in ('[AT]', '[At]', '@'):
            with self.subTest(separator=separator):
                self.google.pages['home'] = self.pages['home'].replace('[AT]', separator)
                self.mirror()
                html = (self.root / 'index.html').read_text()
                for local, domain in (('glzhong', 'math.ecnu.edu.cn'), ('zhongguolei', 'u.nus.edu')):
                    self.assertIn(f'{local}{separator}{domain}', html)
                self.assertNotIn('href="mailto:', html)
                self.assertNotIn('href="http://u.nus.edu"', html)
                self.assertIn(f'(to contact me, please replace {separator} with @)', html)
                self.assertIn('href="https://www.nus.edu.sg">National University of Singapore</a>', html)

    def test_changed_text_and_new_cv_url_are_published_together(self):
        old = json.loads((self.root / 'source/content.json').read_text())
        old_cv = old['profile']['cv']
        new_id = 'NewPublicCurriculumVitae012345'
        new_cv = 'https://drive.google.com/file/d/' + new_id + '/view?usp=sharing'
        self.google.pages['home'] = self.google.pages['home'].replace(old_cv, new_cv).replace('Room 221', 'Room 321')
        new_pdf = pdf_bytes('New curriculum vitae')
        self.google.pdfs[new_id] = new_pdf
        changed = self.mirror()
        data = json.loads((self.root / 'source/content.json').read_text())
        self.assertEqual(data['profile']['cv'], new_cv)
        self.assertIn('Room 321', (self.root / 'index.html').read_text())
        self.assertIn('href="files/guolei-zhong-cv.pdf">CV</a>', (self.root / 'index.html').read_text())
        self.assertEqual((self.root / 'files/guolei-zhong-cv.pdf').read_bytes(), new_pdf)
        self.assertTrue({'index.html', 'source/content.json', 'source/local-files.json', 'files/guolei-zhong-cv.pdf'} <= set(changed))

    def test_standalone_home_paragraph_is_synchronized_in_source_order(self):
        notice = ('For students attending my lectures: I prefer to discuss mathematics by email. '
                  'Please learn how to write a proper email before contacting me. '
                  'You are also welcome to come to my office to ask questions. '
                  'Unless the matter is urgent, I do not respond to messages on social media.')
        marker = '<li><p role="presentation"><span>Phone:'
        self.assertIn(marker, self.google.pages['home'])
        self.google.pages['home'] = self.google.pages['home'].replace(
            marker, '</ul><p>' + notice + '</p><ul>' + marker, 1)
        changed = self.mirror()
        self.assertIn('index.html', changed)
        data = json.loads((self.root / 'source/content.json').read_text())
        row = next(row for row in data['homeItems'] if row['text'] == notice)
        self.assertEqual(row['kind'], 'paragraph')
        html = (self.root / 'index.html').read_text()
        self.assertIn('</ul><p class="about-list">' + notice + '</p><ul class="about-list">', html)
        self.assertLess(html.index('zhongguolei[AT]u.nus.edu'), html.index(notice))
        self.assertLess(html.index(notice), html.index('Phone:'))
        self.assertNotIn('href="mailto:', html)
        self.assertEqual(self.mirror(), [])
        revised = notice.replace('proper email', 'clear email')
        self.google.pages['home'] = self.google.pages['home'].replace(notice, revised)
        self.mirror()
        html = (self.root / 'index.html').read_text()
        self.assertIn(revised, html)
        self.assertNotIn(notice, html)

    def test_notice_moved_from_home_to_teaching_is_kept_in_source_order(self):
        notice = ('For students attending my lectures: I prefer to discuss mathematics by email. '
                  'Please learn how to write a proper email before contacting me. '
                  'You are also welcome to come to my office to ask questions. '
                  'Unless the matter is urgent, I do not respond to messages on social media.')
        home_marker = '<li><p role="presentation"><span>Phone:'
        self.google.pages['home'] = self.pages['home'].replace(
            home_marker, '</ul><p>' + notice + '</p><ul>' + home_marker, 1)
        self.mirror()
        self.assertIn(notice, (self.root / 'index.html').read_text())
        unchanged = {name: (self.root / name).read_bytes() for name in ('research.html', 'talks.html', 'links.html')}
        self.google.pages['home'] = self.pages['home']
        self.assertIn('</li><li>', self.google.pages['teaching'])
        self.google.pages['teaching'] = self.pages['teaching'].replace(
            '</li><li>', '</li></ul><p><span style="color: #4a86e8">' + notice + '</span></p><ul><li>', 1)
        changed = self.mirror()
        self.assertTrue({'index.html', 'teaching.html', 'source/content.json'} <= set(changed))
        data = json.loads((self.root / 'source/content.json').read_text())
        self.assertEqual(len(data['teaching']), 8)
        self.assertEqual(data['teaching'][1], {'text': notice, 'links': [], 'kind': 'paragraph', 'color': '#4a86e8'})
        self.assertNotIn(notice, (self.root / 'index.html').read_text())
        html = (self.root / 'teaching.html').read_text()
        self.assertEqual(html.count(notice), 1)
        self.assertIn('</ul><p class="about-list" style="color:#4a86e8">' + notice + '</p><ul class="academic-list notes-list">', html)
        self.assertLess(html.index('Fall 2026'), html.index(notice))
        self.assertLess(html.index(notice), html.index('Fall 2021'))
        self.assertIn('href="https://math.ecnu.edu.cn/en/facultydetailen.html?uid=lluo">Li Luo</a>', html)
        self.assertIn('style="color:#4a86e8"', html)
        self.assertNotIn('href="mailto:', html)
        for name, before in unchanged.items():
            self.assertEqual((self.root / name).read_bytes(), before)
        self.assertEqual(self.mirror(), [])

    def test_teaching_paragraph_updates_keep_email_addresses_plain(self):
        first = ('Please write to zhongguolei[AT]<a href="http://u.nus.edu">u.nus.edu</a> '
                 'or <a href="mailto:glzhong@math.ecnu.edu.cn">glzhong@math.ecnu.edu.cn</a>.')
        self.google.pages['teaching'] = self.pages['teaching'].replace(
            '</li><li>', '</li></ul><p>' + first + '</p><ul><li>', 1)
        self.mirror()
        html = (self.root / 'teaching.html').read_text()
        self.assertIn('Please write to zhongguolei[AT]u.nus.edu or glzhong@math.ecnu.edu.cn.', html)
        self.assertNotIn('href="mailto:', html)
        self.assertNotIn('href="http://u.nus.edu"', html)
        self.google.pages['teaching'] = self.google.pages['teaching'].replace('Please write to', 'Please send questions to')
        changed = self.mirror()
        html = (self.root / 'teaching.html').read_text()
        self.assertIn('teaching.html', changed)
        self.assertIn('Please send questions to zhongguolei[AT]u.nus.edu or glzhong@math.ecnu.edu.cn.', html)
        self.assertNotIn('Please write to', html)
        self.assertNotIn('href="mailto:', html)
        self.assertNotIn('href="http://u.nus.edu"', html)
        self.assertEqual(self.mirror(), [])

    def test_replaced_cv_and_archived_old_cv_keep_separate_files(self):
        data = json.loads((self.root / 'source/content.json').read_text())
        old_cv = data['profile']['cv']
        old_pdf = self.google.pdfs[sync.drive_id(old_cv)]
        new_id = 'ReplacementCurriculumVitae012345'
        new_cv = 'https://drive.google.com/file/d/' + new_id + '/view'
        new_pdf = pdf_bytes('Current CV with archived previous version')
        self.google.pdfs[new_id] = new_pdf
        self.google.pages['home'] = self.google.pages['home'].replace(old_cv, new_cv)
        archive = '<li>Archived document: <a href="' + old_cv + '">Previous CV</a></li>'
        self.google.pages['research'] = self.google.pages['research'].replace('</ul>', archive + '</ul>', 1)
        self.mirror()
        mapping = json.loads((self.root / 'source/local-files.json').read_text())
        self.assertNotEqual(mapping[old_cv], mapping[new_cv])
        self.assertEqual((self.root / mapping[old_cv]).read_bytes(), old_pdf)
        self.assertEqual((self.root / mapping[new_cv]).read_bytes(), new_pdf)

    def test_same_drive_id_with_updated_pdf_bytes_is_detected(self):
        data = json.loads((self.root / 'source/content.json').read_text())
        identifier = sync.drive_id(data['profile']['cv'])
        replacement = pdf_bytes('Updated CV using the same Drive file id')
        self.google.pdfs[identifier] = replacement
        old_home = (self.root / 'index.html').read_bytes()
        self.assertEqual(self.mirror(), ['files/guolei-zhong-cv.pdf'])
        self.assertEqual((self.root / 'files/guolei-zhong-cv.pdf').read_bytes(), replacement)
        self.assertEqual((self.root / 'index.html').read_bytes(), old_home)

    def test_missing_invalid_or_truncated_pdf_leaves_entire_root_unchanged(self):
        identifier = sorted(self.google.pdfs)[-1]  # Earlier resources may already have staged writes.
        cases = [None, b'<html>Sign in to view this file</html>', b'%PDF-1.7\nIncomplete response']
        for response in cases:
            with self.subTest(response=response):
                self.google = FakeGoogle(self.pages)
                self.google.pages['home'] = self.google.pages['home'].replace('Room 221', 'Room 321')
                if response is None:
                    del self.google.pdfs[identifier]
                else:
                    self.google.pdfs[identifier] = response
                before = tree_bytes(self.root)
                with self.assertRaises(sync.SyncError):
                    self.mirror()
                self.assertEqual(tree_bytes(self.root), before)

    def test_fetch_parse_image_build_and_validation_failures_roll_back(self):
        before = tree_bytes(self.root)
        self.google.pages['research'] = '<html><title>Temporarily unavailable</title></html>'
        with self.assertRaises(ParseError):
            self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        self.google = FakeGoogle(self.pages)
        self.google.images = {url: b'Not an image' for url in self.google.images}
        with self.assertRaises(sync.SyncError):
            self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        self.google = FakeGoogle(self.pages)
        self.google.pages['home'] = self.google.pages['home'].replace('Room 221', 'Room 321')
        with patch.object(sync.runpy, 'run_path', side_effect=RuntimeError('Build failed')):
            with self.assertRaises(RuntimeError):
                self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        with patch.object(sync, 'validate_site', side_effect=sync.SyncError('Validation failed')):
            with self.assertRaises(sync.SyncError):
                self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        def failed_fetch(*_):
            raise sync.SyncError('Fetch failed')
        with self.assertRaises(sync.SyncError):
            sync.mirror(self.root, failed_fetch, now=SEPTEMBER)
        self.assertEqual(tree_bytes(self.root), before)

    def test_large_removal_requires_explicit_allow_flag(self):
        matches = list(re.finditer(r'<li\b[^>]*>.*?</li>', self.google.pages['teaching'], re.S))
        self.assertEqual(len(matches), 7)
        for match in reversed(matches[2:]):
            self.google.pages['teaching'] = self.google.pages['teaching'][:match.start()] + self.google.pages['teaching'][match.end():]
        before = tree_bytes(self.root)
        with self.assertRaisesRegex(sync.SyncError, 'Unexpected loss of teaching'):
            self.mirror()
        self.assertEqual(tree_bytes(self.root), before)
        changed = self.mirror(allow_large_removal=True)
        self.assertIn('teaching.html', changed)
        current = json.loads((self.root / 'source/content.json').read_text())
        self.assertEqual(len(current['teaching']), 2)

    def test_unsafe_download_redirects_and_local_paths_are_rejected(self):
        unsafe_urls = ['http://sites.google.com/page', 'https://evil.example/file', 'https://127.0.0.1/file',
                       'file:///etc/passwd', 'https://sites.google.com.evil.example/file',
                       'https://evil.googleusercontent.com.evil.example/file',
                       'https://user:password@sites.google.com/page', 'https://sites.google.com:444/page']
        handler = sync.SafeRedirect()
        request = Request(sync.BASE + 'home')
        for url in unsafe_urls:
            with self.subTest(url=url):
                self.assertFalse(sync.allowed_google_url(url))
                with self.assertRaises(sync.SyncError):
                    handler.redirect_request(request, None, 302, 'Found', {}, url)
        for path in ('../outside.pdf', '/tmp/outside.pdf', 'files/../outside.pdf', 'files/nested/outside.pdf', 'files/a.html', 'files/a.pdf.sync-tmp'):
            with self.subTest(path=path):
                self.assertFalse(sync.public_pdf_path(path))
                map_path = self.root / 'source/local-files.json'
                mapping = json.loads(map_path.read_text())
                mapping[next(iter(mapping))] = path
                map_path.write_text(json.dumps(mapping))
                before = tree_bytes(self.root)
                with self.assertRaises(sync.SyncError):
                    self.mirror()
                self.assertEqual(tree_bytes(self.root), before)

    def test_future_year_and_untrusted_text_render_as_source_text(self):
        self.google.pages['talks'] = self.google.pages['talks'].replace('2026', '2027')
        self.google.pages['talks'] = re.sub(r'<p><span>Talks before.*?</p>', '<p>Talks before 2027:</p>', self.google.pages['talks'])
        self.google.pages['home'] = self.google.pages['home'].replace('Room 221', 'Room 321 &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; test')
        self.mirror()
        talk_html = (self.root / 'talks.html').read_text()
        home_html = (self.root / 'index.html').read_text()
        self.assertIn('Talks in 2027:', talk_html)
        self.assertIn('Talks before 2027:', talk_html)
        self.assertNotIn('Talks in 2026:', talk_html)
        self.assertIn('&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; test', home_html)
        self.assertNotIn('<script>', home_html)
        sync.validate_site(self.root)

    def test_academic_profile_links_survive_dynamic_rendering(self):
        html = (self.root / 'research.html').read_text()
        from html import escape
        for link in parse_pages(self.pages)['profile']['profiles']:
            self.assertIn('href="' + escape(link['url'], quote=True) + '"', html)

    def test_monthly_health_rollover_changes_only_state(self):
        old_content = (self.root / 'source/content.json').read_bytes()
        changed = self.mirror(now=datetime(2026, 10, 1, tzinfo=timezone.utc))
        self.assertEqual(changed, ['source/sync-state.json'])
        state = json.loads((self.root / 'source/sync-state.json').read_text())
        self.assertEqual(state['last_successful_month'], '2026-10')
        self.assertEqual((self.root / 'source/content.json').read_bytes(), old_content)
        self.assertEqual(self.mirror(now=datetime(2026, 10, 5, tzinfo=timezone.utc)), [])

    def test_images_are_downloaded_before_documents(self):
        self.mirror()
        urls = [url for url, _ in self.google.requests]
        first_pdf = next(index for index, url in enumerate(urls) if 'drive.usercontent.google.com' in url)
        for url in self.google.images:
            self.assertLess(urls.index(url), first_pdf)

    def test_expired_image_links_refresh_home_and_current_cv_together(self):
        original = parse_pages(self.google.pages)
        portrait = original['profile']['portrait']
        fresh_portrait = 'https://sites.google.com/sitesv-images-rt/fresh-portrait=w1280'
        new_id = 'RefreshedHomeCurriculumVitae012345'
        new_cv = 'https://drive.google.com/file/d/' + new_id + '/view'
        self.google.pdfs[new_id] = pdf_bytes('CV from refreshed home')
        calls = []

        def download(url, limit):
            calls.append(url)
            if url == portrait:
                self.google.pages['home'] = (self.google.pages['home']
                    .replace(portrait, fresh_portrait)
                    .replace(original['profile']['cv'], new_cv)
                    .replace('Room 221', 'Room 321'))
                self.google.images[fresh_portrait] = self.google.images[portrait]
                raise sync.DownloadError('Google image: HTTP 403', status=403)
            return self.google(url, limit)

        with redirect_stdout(StringIO()):
            sync.mirror(self.root, download, now=SEPTEMBER)
        self.assertEqual(calls.count(sync.BASE + 'home'), 2)
        self.assertEqual(calls.count(portrait), 1)
        self.assertIn(fresh_portrait, calls)
        self.assertIn('Room 321', (self.root / 'index.html').read_text())
        self.assertEqual((self.root / 'files/guolei-zhong-cv.pdf').read_bytes(), self.google.pdfs[new_id])

    def test_persistent_image_denial_is_bounded_and_preserves_site(self):
        before = tree_bytes(self.root)
        portrait = parse_pages(self.google.pages)['profile']['portrait']
        calls = []

        def download(url, limit):
            calls.append(url)
            if url == portrait:
                raise sync.DownloadError('Google image: HTTP 404', status=404)
            return self.google(url, limit)

        with redirect_stdout(StringIO()), self.assertRaisesRegex(sync.SyncError, 'homepage portrait.*HTTP 404'):
            sync.mirror(self.root, download, now=SEPTEMBER)
        self.assertEqual(calls.count(sync.BASE + 'home'), 2)
        self.assertEqual(calls.count(portrait), 2)
        self.assertEqual(tree_bytes(self.root), before)

    def test_refresh_does_not_trust_an_already_replaced_staged_image(self):
        original = parse_pages(self.google.pages)
        portrait, banner = original['profile']['portrait'], original['bannerUrl']
        picture = BytesIO()
        Image.new('RGB', (64, 48), (180, 90, 25)).save(picture, 'PNG')
        original_bytes = self.google.images[portrait]
        before = (self.root / 'assets/images/guolei-zhong-huangshan.webp').read_bytes()
        self.google.images[portrait] = picture.getvalue()
        banner_attempts = 0

        def download(url, limit):
            nonlocal banner_attempts
            if url == banner:
                banner_attempts += 1
                if banner_attempts == 1:
                    self.google.images[portrait] = original_bytes
                    raise sync.DownloadError('Google image: HTTP 403', status=403)
            return self.google(url, limit)

        with redirect_stdout(StringIO()):
            sync.mirror(self.root, download, now=SEPTEMBER)
        self.assertEqual(banner_attempts, 2)
        self.assertEqual((self.root / 'assets/images/guolei-zhong-huangshan.webp').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
