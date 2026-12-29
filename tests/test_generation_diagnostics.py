"""Offline: only bounded observations belong to a failed task."""
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import MuseEngine, MuseGenerationError
from generation_timing import TaskTiming


class Diagnostics(unittest.TestCase):
    def test_timeout_does_not_capture_the_page(self):
        with tempfile.TemporaryDirectory() as home:
            engine = MuseEngine(SimpleNamespace(profile_dir=home, data_dir=home, media_dir=home))
            engine.page = Mock()
            engine.page.js.return_value = 'private page'
            engine.attachments = lambda: []
            engine._agent_count = lambda: 0
            engine._send = lambda prompt: 'clicked'
            engine._wait_attachment = lambda *args, **kwargs: None
            with self.assertRaisesRegex(MuseGenerationError, '超时'):
                engine._generate_attached('private prompt', 'video', float('inf'), None, None, set())
            self.assertFalse(list(Path(home).glob('debug-*')))
            engine.page.js.assert_not_called()

    def test_concurrent_attempts_have_separate_task_records(self):
        records = {}
        store = SimpleNamespace(update_task=lambda tid, **fields: records.update({tid: fields}))
        tasks = [TaskTiming(store, tid) for tid in ('first', 'second')]
        def record(index):
            tasks[index % 2].diagnostic(index // 4 + 1, index // 2 % 2, {
                'stage': 'wait', 'bubble': bool(index % 2), 'url': 'private', 'text': 'private'})
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(record, range(8)))
        for tid, bubble in [('first', False), ('second', True)]:
            history = records[tid]['diagnostics']
            self.assertEqual(len(history), 4)
            self.assertEqual({(d['attempt'], d['branch']) for d in history}, {(1,0), (1,1), (2,0), (2,1)})
            self.assertTrue(all(d['bubble'] is bubble for d in history))
            self.assertNotIn('private', json.dumps(history))


if __name__ == '__main__':
    unittest.main()
