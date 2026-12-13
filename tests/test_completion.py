import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import engine
import server

class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / 'test.bin'
        self.file.write_bytes(b'abc')
        self.record = {'destination':str(self.file),'expected_bytes':3}
        self.observed = {'raw_status':3,'total_bytes':3,'downloaded_bytes':3}
    def test_active_download_is_not_complete_even_when_file_exists(self):
        self.observed['raw_status']=1
        self.assertFalse(engine.verification(self.record,self.observed)[0])
    def test_wrong_byte_counts_fail(self):
        self.observed['downloaded_bytes']=2
        self.assertFalse(engine.verification(self.record,self.observed)[0])
    def test_missing_final_file_fails(self):
        self.file.unlink()
        self.assertFalse(engine.verification(self.record,self.observed)[0])
    def test_busy_file_fails(self):
        with patch.object(engine,'exclusively_available',return_value=False):
            self.assertFalse(engine.verification(self.record,self.observed)[0])
    def test_completed_file_passes(self):
        with patch.object(engine,'exclusively_available',return_value=True):
            self.assertTrue(engine.verification(self.record,self.observed)[0])
    def test_registry_size_used_when_source_size_unknown(self):
        self.record['expected_bytes']=None
        with patch.object(engine,'exclusively_available',return_value=True):
            self.assertTrue(engine.verification(self.record,self.observed)[0])

class ServerTests(unittest.TestCase):
    def test_task_id_traversal_rejected(self):
        with self.assertRaises(ValueError): server.record_path('../other')
    def test_non_http_url_rejected(self):
        with self.assertRaises(ValueError): server.start_download('file:///example','unused')
    def test_existing_idm_transfer_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            url='https://example.com/file.zip'
            observed={'raw_status':1,'source_hash':hashlib.sha256(url.encode()).hexdigest()}
            with patch.object(server,'find_idm',return_value=Path(__file__)),patch.object(engine,'ids',return_value={'1'}),patch.object(engine,'entry',return_value=observed):
                with self.assertRaisesRegex(ValueError,'active transfer'):
                    server.start_download(url,str(Path(tmp)/'new.zip'))
    def test_stopped_is_terminal(self):
        self.assertIn('stopped_by_user',engine.TERMINAL_STATES)
    def test_registry_identity_change_is_not_verified(self):
        with patch.object(server,'load',return_value={'entry_id':'1','source_hash':'original','state':'complete'}),patch.object(engine,'entry',return_value={'source_hash':'different'}):
            self.assertFalse(server.verify_completion('a'*32)['verified'])

if __name__=='__main__': unittest.main()
