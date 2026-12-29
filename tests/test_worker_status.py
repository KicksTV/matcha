"""Worker heartbeat + GET /worker-status/ (matchmaking monitoring).

The monitoring page must be able to say "the matching worker scanned N seconds
ago and logged: `2 in queue (thin pool: True, strict rank: False)`" without
reading container logs. worker.publish_worker_status writes that snapshot to
Redis on every scan and main.worker_status serves it.

No Redis or server: the Redis clients are patched. Run from the repo root:
    .venv/bin/python -m unittest tests.test_worker_status -v
"""

import json
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.main as main  # noqa: E402
import app.worker as worker  # noqa: E402
from app.helpers import config as config_mod  # noqa: E402


class PublishWorkerStatusTests(unittest.TestCase):
    def test_writes_heartbeat_json_with_line_and_flags(self):
        fake_redis = mock.Mock()
        with mock.patch.object(worker, 'matchmaking_pool', fake_redis):
            before = time.time()
            worker.publish_worker_status(3, True, False)
            after = time.time()
        key, raw = fake_redis.set.call_args[0]
        self.assertEqual(key, config_mod.config.worker_status_key)
        payload = json.loads(raw)
        self.assertEqual(payload['queueCount'], 3)
        self.assertIs(payload['thinPool'], True)
        self.assertIs(payload['strictRank'], False)
        self.assertEqual(payload['line'],
                         '3 in queue (thin pool: True, strict rank: False)')
        self.assertGreaterEqual(payload['lastScanAt'], before)
        self.assertLessEqual(payload['lastScanAt'], after)
        self.assertEqual(payload['minPlayers'], config_mod.config.min_players_per_match)
        self.assertEqual(payload['thinPoolThreshold'], config_mod.config.thin_pool_threshold)

    def test_strict_rank_on_is_reported_in_line(self):
        fake_redis = mock.Mock()
        with mock.patch.object(worker, 'matchmaking_pool', fake_redis):
            worker.publish_worker_status(2, False, True)
        payload = json.loads(fake_redis.set.call_args[0][1])
        self.assertIs(payload['thinPool'], False)
        self.assertIs(payload['strictRank'], True)
        self.assertEqual(payload['line'],
                         '2 in queue (thin pool: False, strict rank: True)')

    def test_redis_failure_never_raises_into_the_scan(self):
        fake_redis = mock.Mock()
        fake_redis.set.side_effect = RuntimeError('redis blip')
        with mock.patch.object(worker, 'matchmaking_pool', fake_redis):
            # Must not raise: a status write failure cannot abort matchmaking.
            worker.publish_worker_status(0, True, False)


class WorkerStatusEndpointTests(unittest.TestCase):
    def _payload(self, age=1.5, **overrides):
        payload = {
            'lastScanAt': time.time() - age,
            'queueCount': 2,
            'thinPool': True,
            'strictRank': False,
            'line': '2 in queue (thin pool: True, strict rank: False)',
        }
        payload.update(overrides)
        return payload

    def test_returns_heartbeat_with_age_seconds(self):
        raw = json.dumps(self._payload(age=4.0))
        with mock.patch.object(main, 'pub') as pub:
            pub.get.return_value = raw.encode()
            body = json.loads(main.worker_status(SimpleNamespace()).body)
        self.assertIs(body['available'], True)
        self.assertEqual(body['queueCount'], 2)
        self.assertGreaterEqual(body['ageSeconds'], 3.5)
        self.assertLess(body['ageSeconds'], 6.0)

    def test_missing_heartbeat_is_available_false_not_500(self):
        with mock.patch.object(main, 'pub') as pub:
            pub.get.return_value = None
            resp = main.worker_status(SimpleNamespace())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.body), {'available': False})

    def test_redis_error_is_503_not_a_crash(self):
        with mock.patch.object(main, 'pub') as pub:
            pub.get.side_effect = RuntimeError('down')
            resp = main.worker_status(SimpleNamespace())
        self.assertEqual(resp.status_code, 503)
        self.assertIs(json.loads(resp.body)['available'], False)

    def test_bad_json_is_available_false(self):
        with mock.patch.object(main, 'pub') as pub:
            pub.get.return_value = b'not json'
            body = json.loads(main.worker_status(SimpleNamespace()).body)
        self.assertIs(body['available'], False)

    def test_worker_status_route_is_registered_get_only(self):
        paths = {getattr(r, 'path', None): r for r in main.routes}
        route = paths.get('/worker-status/')
        self.assertIsNotNone(route)
        methods = list(route.methods)
        self.assertIn('GET', methods)
        for forbidden in ('POST', 'PUT', 'PATCH', 'DELETE'):
            self.assertNotIn(forbidden, methods)
        self.assertIsNotNone(paths.get('/strict-rank/'))


if __name__ == '__main__':
    unittest.main()


def tearDownModule():
    """Stop the module-level Redis pubsub listeners started by importing app.main.

    They are non-daemon threads and would otherwise keep the test process alive.
    """
    for name in ('queue_listener', 'group_listener', 'match_listener'):
        listener = getattr(main, name, None)
        thread = getattr(listener, 'thread', None)
        if thread is not None:
            try:
                thread.stop()
                thread.join(timeout=1)
            except Exception:
                pass
