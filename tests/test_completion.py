import hashlib
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_STATE = tempfile.mkdtemp()
os.environ['IDM_MCP_STATE'] = _STATE
import engine
import server


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / 'test.bin'
        self.file.write_bytes(b'abc')
        self.record = {'destination': str(self.file), 'expected_bytes': 3}
        self.observed = {'raw_status': 3, 'total_bytes': 3, 'downloaded_bytes': 3}
    def test_active_download_is_not_complete_even_when_file_exists(self):
        self.observed['raw_status'] = 1
        self.assertFalse(engine.verification(self.record, self.observed)[0])
    def test_wrong_byte_counts_fail(self):
        self.observed['downloaded_bytes'] = 2
        self.assertFalse(engine.verification(self.record, self.observed)[0])
    def test_missing_final_file_fails(self):
        self.file.unlink()
        self.assertFalse(engine.verification(self.record, self.observed)[0])
    def test_busy_file_fails(self):
        with patch.object(engine, 'exclusively_available', return_value=False):
            self.assertFalse(engine.verification(self.record, self.observed)[0])
    def test_completed_file_passes(self):
        with patch.object(engine, 'exclusively_available', return_value=True):
            self.assertTrue(engine.verification(self.record, self.observed)[0])
    def test_curl_size_mismatch_fails(self):
        self.record['expected_bytes'] = 5
        self.assertFalse(engine.file_verification(self.record, self.file)[0])


class TrackerTests(unittest.TestCase):
    def test_stall_detected_when_bytes_stop(self):
        t = engine.Tracker(stall_seconds=0.3)
        t.update(100, 1000)
        time.sleep(0.4)
        p = t.update(100, 1000)
        self.assertTrue(p['stalled'])
        self.assertEqual(p['percent'], 10.0)
    def test_progress_gives_speed_and_eta(self):
        t = engine.Tracker(stall_seconds=60)
        t.update(0, 1000)
        time.sleep(0.2)
        p = t.update(500, 1000)
        self.assertFalse(p['stalled'])
        self.assertGreater(p['speed_bytes_per_second'], 0)
        self.assertIsNotNone(p['eta_seconds'])
    def test_summary_is_plain(self):
        s = engine.summary({'state': 'downloading', 'engine': 'idm', 'progress': {'percent': 42.0, 'downloaded_bytes': 420, 'total_bytes': 1000, 'speed_bytes_per_second': 2048, 'eta_seconds': 90, 'seconds_since_progress': 0}})
        self.assertIn('42.0%', s); self.assertIn('2.0 KB/s', s); self.assertIn('1m 30s left', s)


class ServerTests(unittest.TestCase):
    def test_task_id_traversal_rejected(self):
        with self.assertRaises(ValueError): server.record_path('../other')
    def test_non_http_url_rejected(self):
        with self.assertRaises(ValueError): server.start_download('file:///example', 'unused')
    def test_missing_idm_message(self):
        with patch.object(server, 'idm_available', return_value=False), patch.object(server, 'find_idm', side_effect=FileNotFoundError):
            r = server.check_idm()
        self.assertFalse(r['idm_installed'])
        self.assertIn("doesn't have Internet Download Manager", r['message'])
    def test_forcing_idm_without_idm_fails_clearly(self):
        with patch.object(server, 'idm_available', return_value=False):
            with self.assertRaisesRegex(FileNotFoundError, "doesn't have Internet Download Manager"):
                server.start_download('https://example.com/a.zip', str(Path(tempfile.gettempdir()) / 'x_idm_test.zip'), engine_choice='idm')
    def test_existing_idm_transfer_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            url = 'https://example.com/file.zip'
            observed = {'raw_status': 1, 'source_hash': hashlib.sha256(url.encode()).hexdigest()}
            with patch.object(server, 'idm_available', return_value=True), patch.object(engine, 'ids', return_value={'1'}), patch.object(engine, 'entry', return_value=observed):
                with self.assertRaisesRegex(ValueError, 'active transfer'):
                    server.start_download(url, str(Path(tmp) / 'new.zip'))
    def test_registry_identity_change_is_not_verified(self):
        with patch.object(server, 'load', return_value={'entry_id': '1', 'source_hash': 'original', 'state': 'complete', 'engine': 'idm'}), patch.object(engine, 'entry', return_value={'source_hash': 'different'}):
            self.assertFalse(server.verify_completion('a' * 32)['verified'])


class _Slow(http.server.BaseHTTPRequestHandler):
    stall = False
    def log_message(self, *a): pass
    def do_GET(self):
        body = b'x' * 200000
        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers()
        if _Slow.stall:
            self.wfile.write(body[:1000]); self.wfile.flush(); time.sleep(30); return
        self.wfile.write(body)
    do_HEAD = lambda self: (self.send_response(200), self.send_header('Content-Length', '200000'), self.end_headers())


class CurlEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Slow)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.httpd.server_port}/f.bin'
    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def _wait(self, tid, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            r = server.load(tid)
            if r['state'] in engine.TERMINAL_STATES: return r
            time.sleep(0.5)
        self.fail('timed out: ' + json.dumps(server.load(tid)))

    def test_curl_download_completes(self):
        _Slow.stall = False
        d = Path(tempfile.mkdtemp()) / 'ok.bin'
        r = server.start_download(self.url + '?ok', str(d), engine_choice='curl')
        r = self._wait(r['task_id'])
        self.assertEqual(r['state'], 'complete', r)
        self.assertEqual(d.stat().st_size, 200000)

    def test_stall_is_detected_and_fails_after_retries(self):
        _Slow.stall = True
        d = Path(tempfile.mkdtemp()) / 'stuck.bin'
        r = server.start_download(self.url + '?stuck', str(d), engine_choice='curl', stall_seconds=10, max_retries=0)
        r = self._wait(r['task_id'])
        self.assertEqual(r['state'], 'failed')
        self.assertIn('stalled', r['error'])


if __name__ == '__main__': unittest.main()
