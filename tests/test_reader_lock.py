"""Synthetic regression tests for process exclusion and diagnostic privacy."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechat_portal import common


class ReaderLockTests(unittest.TestCase):
    def test_second_process_cannot_enter_and_lock_releases(self):
        with tempfile.TemporaryDirectory() as d:
            script = '''
import sys
from wechat_portal.common import reader_lock, Failure
try:
    with reader_lock(sys.argv[1], timeout=0.1): print("entered")
except Failure as e: print(e.code)
'''
            with common.reader_lock(d):
                r = subprocess.run([sys.executable, '-c', script, d], capture_output=True, text=True)
                self.assertEqual(r.stdout.strip(), 'READER_BUSY')
            r = subprocess.run([sys.executable, '-c', script, d], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), 'entered')

    def test_exception_releases_lock(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                with common.reader_lock(d): raise ValueError()
            with common.reader_lock(d, timeout=0): pass

    def test_symlink_lock_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p/'target').write_text('unchanged')
            (p/'reader.lock').symlink_to(p/'target')
            with self.assertRaises(OSError):
                with common.reader_lock(d): pass
            self.assertEqual((p/'target').read_text(), 'unchanged')

    def test_no_raw_diagnostic_leak_or_retry(self):
        for raw, expected in [('database is locked secret=never-print', 'database_busy'),
                              ('database disk image is malformed /secret/path', 'database_malformed'),
                              ('file is not a database aeskey=never-print', 'not_a_database'),
                              ('database xyz token=never-print', 'unclassified_backend_failure')]:
            with patch.object(common, 'run', return_value=subprocess.CompletedProcess([],1,'secret',raw)) as mock:
                with self.assertRaises(common.Failure) as ctx: common.invoke(['synthetic'])
                self.assertEqual(ctx.exception.detail, expected)
                self.assertEqual(mock.call_count,1)
                self.assertNotIn('never-print', str(ctx.exception.payload()))

    def test_permission_error_not_retried(self):
        with patch.object(common, 'run', return_value=subprocess.CompletedProcess([],1,'','permission denied database')) as mock:
            with self.assertRaises(common.Failure) as ctx: common.invoke(['synthetic'])
            self.assertEqual(ctx.exception.code, 'ACCESS_DENIED')
            self.assertEqual(mock.call_count,1)

if __name__ == '__main__': unittest.main()
