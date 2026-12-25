from datetime import datetime
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.logs import EventLog
from app import watcher


class WatchActivityTest(unittest.TestCase):
    def test_manual_check_bypasses_silent_interval(self):
        now = 1800000000
        build = {'last_seen_fingerprint': 'tag:test',
                 'dispatched_at': datetime.fromtimestamp(now - 1800).isoformat(),
                 'last_fp_check': now - 10}
        store = Mock(spec=['list_firmware_sources', 'save', 'cloud_monitor'])
        store.cloud_monitor = Mock()
        store.cloud_monitor.artifact_anchor.return_value = ''
        store.list_firmware_sources.return_value = [{'id': 'router', 'build': build}]
        with tempfile.TemporaryDirectory() as folder:
            log = EventLog(folder)
            with patch.object(watcher.time, 'time', return_value=now), patch.object(
                    watcher.fetch_mod, 'build_fingerprint', return_value='tag:test') as fetch:
                watcher.tick(store, log, None, None)
                self.assertEqual(0, fetch.call_count)
                watcher.tick(store, log, None, None, force=True)
                self.assertEqual(1, fetch.call_count)
                self.assertEqual(now, build['last_fp_check'])

    def test_check_results_and_silent_period(self):
        now = 1800000000
        with tempfile.TemporaryDirectory() as folder:
            log = EventLog(folder)
            store = Mock()
            build = {'last_seen_fingerprint': 'tag:test'}
            store.list_firmware_sources.return_value = [{'id': 'router', 'build': build}]
            with patch.object(watcher.time, 'time', return_value=now), patch.object(
                    watcher.fetch_mod, 'build_fingerprint', side_effect=['tag:test', '']) as fetch:
                watcher.tick(store, log, None, None)
                watcher.tick(store, log, None, None)  # normal interval not yet due
                build['last_fp_check'] = 0
                build['dispatched_at'] = datetime.fromtimestamp(now - 1800).isoformat()
                watcher.tick(store, log, None, None)  # silent phase
                build.pop('dispatched_at')
                watcher.tick(store, log, None, None)
                self.assertEqual(fetch.call_count, 2)
            log.log('info', 'config', 'updated')
            self.assertEqual([e['code'] for e in log.query(sources=['watcher'])],
                             ['watch_empty', 'watch_same'])
