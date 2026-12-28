"""Offline regression for delayed file control and attachment preview."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import MuseEngine, MuseGenerationError


class UploadWait(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.engine = MuseEngine(SimpleNamespace(profile_dir=home.name))
        self.engine._clear_attachments = lambda: None
        self.engine.page = self
        self.now = self.ready = self.preview = 0
        self.sets = []
        timer = patch('engine.time', self)
        timer.start()
        self.addCleanup(timer.stop)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def send(self, method, params, timeout=None):
        if method == 'Runtime.evaluate':
            result = {'objectId': 'control'} if self.now >= self.ready else {}
            return {'result': {'result': result}}
        self.assertEqual(method, 'DOM.setFileInputFiles')
        self.sets.append(self.now)
        return {'result': {}}

    def js(self, script):
        if script == self.engine._ATTACHED_COUNT_JS:
            return int(bool(self.sets) and self.now >= self.preview)
        return ''

    def attach(self):
        upload = self.engine._attach_images(['data:image/png;base64,eA=='])
        shutil.rmtree(upload['dir'])

    def test_delayed_control(self):
        self.ready = 11
        self.attach()
        self.assertEqual(self.sets, [11])

    def test_late_preview_is_not_a_dropped_file(self):
        self.preview = 9
        self.attach()
        self.assertEqual(self.sets, [0])

    def test_missing_control_is_bounded(self):
        self.ready = 100
        with self.assertRaisesRegex(MuseGenerationError, '找不到上传控件'):
            self.attach()
        self.assertLessEqual(self.now, 30)
        self.assertFalse(self.sets)
        self.assertFalse(list(Path(self.engine.cfg.profile_dir).iterdir()))

    def test_generation_budget_caps_lookup_and_wait(self):
        for self.ready in (11, 0):
            self.now = 0
            self.preview = 9
            with self.assertRaises(MuseGenerationError):
                self.engine._attach_images(['data:image/png;base64,eA=='], deadline=2)
            self.assertLessEqual(self.now, 2)
        self.assertEqual(self.sets, [0])

    def test_cancellation_stops_lookup_and_cleans_files(self):
        self.ready = 11
        stop = SimpleNamespace(is_set=lambda: self.now >= 1)
        with self.assertRaisesRegex(MuseGenerationError, '已取消'):
            self.engine._attach_images(['data:image/png;base64,eA=='], stop_event=stop)
        self.assertFalse(self.sets)
        self.assertFalse(list(Path(self.engine.cfg.profile_dir).iterdir()))


if __name__ == '__main__':
    unittest.main()
