import os,subprocess,sys,unittest
from unittest.mock import patch
from window import reserve,run
class Window(unittest.TestCase):
    def test_denial_stops_before_transport(self):
        with patch('window.subprocess.Popen',wraps=subprocess.Popen) as calls:
            with patch('window.query',side_effect=RuntimeError('busy')),patch('window.reserve') as attempt:
                attempt.return_value.__enter__.side_effect=RuntimeError('busy')
                with self.assertRaises(RuntimeError):run(False)
            calls.assert_not_called()
    def test_contended_lock_releases_session(self):
        cmd=[sys.executable,'-c','import sys;sys.stdin.readline();sys.stdin.readline();print("f",flush=True);sys.stdin.read()']
        with self.assertRaisesRegex(RuntimeError,'admission'):
            with reserve(cmd,['test']):self.fail('busy lock admitted')
