import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

os.environ.setdefault('BOOK_SITE_DOMAIN', 'https://source.example.invalid')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts' / 'sync'))
import safe_incremental as sync
import find_max_book_id as finder
import http_client


def book(title='新书', link='https://a.ctfile.com/f/2?p=1234', tags=None):
    return {'title': title, 'author': '作者', 'download_url': link, 'tags': tags or ['文学']}


class SyncSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name)
        sync.write_json(self.output / 'max_book_id.json', {'max_book_id': 10})

    def run_sync(self, fetch, end=12, max_ids=100):
        with contextlib.redirect_stdout(io.StringIO()):
            return sync.synchronize(end, output=self.output, fetch=fetch, delay=0, max_ids=max_ids)

    def test_existing_category_rows_are_preserved(self):
        old = '# 文学\n\n| 书名 | 作者 | epub/mobi/azw3 |\n| --- | --- | --- |\n| 老书 | 老作者 | [下载](https://a.ctfile.com/f/1) |\n'
        p = self.output / '文学.md'
        p.write_text(old, encoding='utf-8')
        sync.merge_book(book(), self.output)
        result = p.read_text(encoding='utf-8')
        self.assertTrue(result.startswith(old))
        self.assertIn('| 新书 |', result)

    def test_retry_does_not_duplicate_rows_or_touch_existing_bytes(self):
        sync.merge_book(book(), self.output)
        p = self.output / '文学.md'
        before = p.read_bytes()
        sync.merge_book(book(), self.output)
        self.assertEqual(before, p.read_bytes())

    def test_failed_id_blocks_checkpoint_but_later_success_is_retained(self):
        report = self.run_sync(lambda url: {} if '-11.' in url else book())
        self.assertEqual(report['checkpoint_id'], 10)
        self.assertEqual(sync.read_json(self.output/'processed_ids.json', []), [12])
        self.assertEqual(report['pending_failed_ids'], [11])
        calls = []
        def retry(url):
            calls.append(url)
            return book('重试成功', 'https://a.ctfile.com/f/3')
        report = self.run_sync(retry)
        self.assertEqual(len(calls), 1)
        self.assertIn('-11.', calls[0])
        self.assertEqual(report['checkpoint_id'], 12)
        self.assertEqual(report['pending_failed_ids'], [])

    def test_missing_download_is_not_marked_successful(self):
        report = self.run_sync(lambda url: {'title':'有标题但没有下载链接'}, end=11)
        self.assertEqual(report['checkpoint_id'], 10)
        self.assertEqual(sync.read_json(self.output/'processed_ids.json', []), [])
        self.assertFalse(list(self.output.glob('*.md')))

    def test_all_failures_preserve_checkpoint_and_stop_early(self):
        calls=[]
        def fail(url):
            calls.append(url)
            raise TimeoutError()
        original=(self.output/'max_book_id.json').read_bytes()
        report=self.run_sync(fail, end=100)
        self.assertEqual(len(calls),3)
        self.assertEqual(report['saved_this_run'],0)
        self.assertEqual(original,(self.output/'max_book_id.json').read_bytes())

    def test_bounded_scan_uses_id_count(self):
        report=self.run_sync(lambda url: book(), end=100, max_ids=2)
        self.assertEqual(report['scan_end_id'],12)
        self.assertEqual(report['checkpoint_id'],12)
        self.assertTrue(report['has_backlog'])

    def test_category_write_failure_does_not_acknowledge_id(self):
        with patch.object(sync,'merge_book',side_effect=OSError('disk full')):
            report=self.run_sync(lambda url: book(),end=11)
        self.assertEqual(report['checkpoint_id'],10)
        self.assertEqual(sync.read_json(self.output/'processed_ids.json', []),[])

    def test_category_names_cannot_escape_output_directory(self):
        sync.merge_book(book(tags=['../../escape']),self.output)
        self.assertEqual(len(list(self.output.glob('*.md'))),1)
        self.assertTrue(all(p.parent==self.output for p in self.output.glob('*.md')))

    def test_missing_state_fails_before_any_fetch(self):
        (self.output/'max_book_id.json').unlink()
        fetch=Mock()
        with self.assertRaises(ValueError):
            self.run_sync(fetch)
        fetch.assert_not_called()

    def test_homepage_uses_supported_compression_and_html_bytes(self):
        response=Mock(status_code=200, headers={'Content-Type':'text/html'},
                      content=b'<html><title>books</title><a href="/book-content-68336.html">book</a></html>')
        response.text='deliberately wrong text decoding'
        with patch.object(finder.requests,'get',return_value=response) as get:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(finder.find_max_book_id_from_homepage(),68336)
        self.assertNotIn('br',get.call_args.kwargs['headers']['Accept-Encoding'])

    def test_unexpected_homepage_does_not_return_a_fake_id(self):
        response=Mock(status_code=200,headers={'Content-Type':'text/html'},
                      content=b'<html><title>Access restricted</title></html>')
        with patch.object(finder.requests,'get',return_value=response):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(finder.find_max_book_id_from_homepage())

    def test_download_host_validation(self):
        self.assertFalse(sync.valid_download(book(link='javascript:alert(1)')))
        self.assertFalse(sync.valid_download(book(link='https://ctfile.com.evil.invalid/f/1')))
        self.assertTrue(sync.valid_download(book()))

    def test_check_only_never_runs_writer(self):
        with patch.object(sys,'argv',['sync','--check-only']), \
             patch.object(sync,'find_max_book_id_from_homepage',return_value=68336), \
             patch.object(sync,'parse_book_detail_enhanced',return_value=book()), \
             patch.object(sync,'synchronize') as writer, \
             patch.object(sync,'write_json') as write, \
             contextlib.redirect_stdout(io.StringIO()):
            sync.main()
        writer.assert_not_called()
        write.assert_not_called()

    def test_check_only_fails_if_detail_has_no_valid_download(self):
        with patch.object(sys,'argv',['sync','--check-only']), \
             patch.object(sync,'find_max_book_id_from_homepage',return_value=68336), \
             patch.object(sync,'parse_book_detail_enhanced',return_value={}), \
             patch.object(sync,'synchronize') as writer:
            with self.assertRaises(RuntimeError):
                sync.main()
        writer.assert_not_called()

    def test_transient_timeout_is_retried_with_bounded_timeout(self):
        response=Mock(status_code=200)
        with patch.object(http_client.requests,'get',side_effect=[http_client.requests.exceptions.Timeout(),response]) as get, \
             patch.object(http_client.time,'sleep'):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIs(http_client.get_html('https://example.invalid',headers={}),response)
        self.assertEqual(get.call_count,2)
        self.assertEqual(get.call_args.kwargs['timeout'],(10,30))

    def test_persistent_timeout_stops_after_three_attempts(self):
        with patch.object(http_client.requests,'get',side_effect=http_client.requests.exceptions.Timeout()) as get, \
             patch.object(http_client.time,'sleep'):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(http_client.requests.exceptions.Timeout):
                http_client.get_html('https://example.invalid',headers={})
        self.assertEqual(get.call_count,3)

    def test_origin_522_error_is_retried(self):
        unavailable=Mock(status_code=522)
        good=Mock(status_code=200)
        with patch.object(http_client.requests,'get',side_effect=[unavailable,good]) as get, \
             patch.object(http_client.time,'sleep'), contextlib.redirect_stdout(io.StringIO()):
            self.assertIs(http_client.get_html('https://example.invalid',headers={}),good)
        self.assertEqual(get.call_count,2)
        unavailable.close.assert_called_once()


if __name__=='__main__':
    unittest.main()
