"""Media waits must not repeat a submission or outlive the caller's budget."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cdp import CDP, command_budget
from engine import MuseEngine, MuseGenerationError


class MediaBudget(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        engine = self.engine = MuseEngine(SimpleNamespace(profile_dir=home.name, media_dir=home.name))
        engine._scroll_bottom = lambda: None
        engine._agent_count = lambda: 0
        engine.attachments = lambda: []
        engine._click_builtin_option = lambda: ''
        engine.page = Mock()
        engine.page.js.return_value = json.dumps({'cnt': 0, 'stop': True})
        self.now = 0
        clock = patch('engine.time', self)
        clock.start()
        self.addCleanup(clock.stop)

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds

    def test_cancel_before_send(self):
        stop = threading.Event()
        stop.set()
        self.engine._send = Mock(return_value='clicked')
        with self.assertRaisesRegex(MuseGenerationError, '取消'):
            self.engine._generate_attached('fixture', 'video', 30, None, stop, set())
        self.engine._send.assert_not_called()

    def test_command_deadline_and_cancellation_restore_socket(self):
        connection = object.__new__(CDP)
        connection._lock = threading.Lock()
        connection._id = 0
        connection.timeout = 90
        connection.ws = Mock()
        connection.ws.gettimeout.return_value = 90
        stop = threading.Event()
        budget = command_budget.set((3, stop))
        self.addCleanup(command_budget.reset, budget)

        def delayed_reply():
            self.sleep(4)
            return json.dumps({'id': 1})

        connection.ws.recv.side_effect = delayed_reply
        with patch('cdp.time', self):
            with self.assertRaises(TimeoutError):
                connection.send('Runtime.evaluate', timeout=60)
            self.assertEqual(connection.ws.settimeout.call_args_list[0].args, (3,))
            connection.ws.settimeout.assert_called_with(90)
            self.assertFalse(connection._lock.locked())
            stop.set()
            with self.assertRaisesRegex(TimeoutError, '取消'):
                connection.send('Runtime.evaluate')
        connection.ws.send.assert_called_once()

    def test_expired_preparation_cannot_start_an_upload(self):
        self.engine.ensure_page = lambda *args, **kwargs: self.sleep(10)
        self.engine.reset_thread = Mock()
        self.engine._attach_images = Mock()
        with self.assertRaisesRegex(MuseGenerationError, '时限'):
            self.engine.generate({}, 'fixture', timeout=3, reference_image='fixture')
        self.engine._attach_images.assert_not_called()
        self.engine.reset_thread.assert_not_called()
        self.assertIsNone(command_budget.get())

    def test_unsent_preview_does_not_trigger_another_click(self):
        self.engine._composer_unsent = lambda: 'preview'
        self.engine._click_send = Mock()
        self.engine._wait_attachment('', 40, 'video')
        self.engine._click_send.assert_not_called()
        self.assertLessEqual(self.now, 40)

    def test_viewer_uses_remaining_time(self):
        self.engine.attachments = lambda: [{'src': 'poster', 'videoWrapper': True}]
        def viewer(src, timeout=25, stop_event=None):
            self.sleep(timeout)
        self.engine._open_video_viewer = viewer
        self.engine._wait_attachment('', 3, 'video')
        self.assertLessEqual(self.now, 3)

    def test_late_result_after_completion_text(self):
        self.engine.page.js.return_value = json.dumps({'cnt': 1, 'txt': '视频已生成，规格正好。'})
        self.engine.attachments = lambda: [] if self.now < 45 else [{'vSrc': 'blob:ready', 'w': 1, 'h': 1}]
        self.assertEqual(self.engine._wait_attachment('', 60, 'video')['vSrc'], 'blob:ready')


if __name__ == '__main__':
    unittest.main()
