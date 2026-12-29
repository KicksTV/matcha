"""Operator queue controls: server-side kick + global queue-block flag.

No Redis or server: pub / queue_listener / DB helpers are patched. Run from the
repo root:
    .venv/bin/python -m unittest tests.test_queue_controls -v
"""

import asyncio
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.main as main  # noqa: E402
import app.worker as worker  # noqa: E402
from app.helpers import config as config_mod  # noqa: E402


class FakeRequest:
    def __init__(self, method='GET', body=None, query=None, token=None):
        self.method = method
        self._body = body
        self.query_params = query or {}
        self.headers = {'x-matcha-token': token} if token else {}

    async def json(self):
        if self._body is None:
            raise ValueError('no body')
        return self._body


class FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = []

    async def send_json(self, payload):
        self.sent.append(payload)

    async def close(self, code=1000):
        self.closed.append(code)


def _body(resp):
    return json.loads(resp.body)


class QueueBlockedStateTests(unittest.TestCase):
    def test_env_flag_forces_block_even_without_redis_key(self):
        with mock.patch.object(main, 'pub') as pub, \
                mock.patch.object(main.config, 'queue_blocked_default', True), \
                mock.patch.object(main.config, 'queue_blocked_reason', 'Env pause'):
            pub.get.return_value = None
            state = main._queue_blocked_state()
        self.assertTrue(state['blocked'])
        self.assertTrue(state['forcedByEnv'])
        self.assertFalse(state['enabled'])
        self.assertEqual(state['reason'], 'Env pause')

    def test_runtime_json_flag_and_reason(self):
        raw = json.dumps({'blocked': True, 'reason': 'Fixing matchmaking'}).encode()
        with mock.patch.object(main, 'pub') as pub, \
                mock.patch.object(main.config, 'queue_blocked_default', False):
            pub.get.return_value = raw
            state = main._queue_blocked_state()
        self.assertTrue(state['blocked'])
        self.assertTrue(state['enabled'])
        self.assertEqual(state['reason'], 'Fixing matchmaking')

    def test_redis_error_means_not_blocked(self):
        with mock.patch.object(main, 'pub') as pub, \
                mock.patch.object(main.config, 'queue_blocked_default', False):
            pub.get.side_effect = RuntimeError('down')
            state = main._queue_blocked_state()
        self.assertFalse(state['blocked'])


class QueueBlockedEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_returns_state(self):
        with mock.patch.object(main, 'pub') as pub, \
                mock.patch.object(main.config, 'queue_blocked_default', False):
            pub.get.return_value = json.dumps({'blocked': False, 'reason': ''})
            resp = await main.queue_blocked(FakeRequest())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(_body(resp)['blocked'])

    async def test_post_requires_internal_token_when_configured(self):
        with mock.patch.object(main, 'pub'), \
                mock.patch.object(main.config, 'internal_token', 'tok'):
            resp = await main.queue_blocked(
                FakeRequest('POST', {'blocked': True}, token='wrong'))
        self.assertEqual(resp.status_code, 403)

    async def test_post_sets_redis_and_notifies_queued_sockets(self):
        ws = FakeWS()
        with mock.patch.object(main, 'pub') as pub, \
                mock.patch.object(main, 'queue_listener') as listener, \
                mock.patch.object(main, 'send_to_socket',
                                  side_effect=lambda sock, frame: sock.sent.append(frame) or True), \
                mock.patch.object(main.config, 'internal_token', 'tok'):
            listener.clients = {'7': ws, '8': FakeWS()}
            pub.get.return_value = None
            resp = await main.queue_blocked(
                FakeRequest('POST', {'blocked': True, 'reason': 'Back in 5'}, token='tok'))
        self.assertEqual(resp.status_code, 200)
        key, raw = pub.set.call_args[0]
        self.assertEqual(key, config_mod.config.queue_blocked_key)
        self.assertEqual(json.loads(raw), {'blocked': True, 'reason': 'Back in 5'})
        frame = ws.sent[0]
        self.assertEqual(frame['type'], 'queueBlocked')
        self.assertTrue(frame['blocked'])
        self.assertEqual(frame['reason'], 'Back in 5')
        self.assertIs(frame['queued'], True)

    async def test_unblock_deletes_the_key_and_tells_queued_sockets(self):
        ws = FakeWS()
        with mock.patch.object(main, 'pub') as pub, \
                mock.patch.object(main, 'queue_listener') as listener, \
                mock.patch.object(main, 'send_to_socket',
                                  side_effect=lambda sock, frame: sock.sent.append(frame) or True), \
                mock.patch.object(main.config, 'internal_token', 'tok'):
            listener.clients = {'7': ws}
            pub.get.return_value = None
            resp = await main.queue_blocked(
                FakeRequest('POST', {'blocked': False}, token='tok'))
        self.assertEqual(resp.status_code, 200)
        pub.delete.assert_called_once_with(config_mod.config.queue_blocked_key)
        self.assertFalse(ws.sent[0]['blocked'])

    async def test_post_without_blocked_is_400(self):
        with mock.patch.object(main.config, 'internal_token', ''):
            resp = await main.queue_blocked(FakeRequest('POST', {}))
        self.assertEqual(resp.status_code, 400)


class QueueKickEndpointTests(unittest.IsolatedAsyncioTestCase):
    def _start(self, in_pool=1.0, ws=None):
        self.listener = SimpleNamespace(clients={}, users={}, unregister=mock.Mock(),
                                         remove_user=mock.Mock())
        if ws is not None:
            self.listener.clients['7'] = ws
        self.pub = mock.MagicMock()
        self.pub.zscore.return_value = in_pool
        self.aget_user = mock.AsyncMock(return_value={'id': '7', 'firstName': 'Ada'})
        self.remove_queue = mock.AsyncMock()
        self.del_user = mock.AsyncMock()
        self.send_ws = mock.AsyncMock()
        self.broadcast = mock.AsyncMock()
        patches = [
            mock.patch.object(main, 'pub', self.pub),
            mock.patch.object(main, 'queue_listener', self.listener),
            mock.patch.object(main, 'aget_user', new=self.aget_user),
            mock.patch.object(main, '_remove_user_queue', new=self.remove_queue),
            mock.patch.object(main, 'del_user', new=self.del_user),
            mock.patch.object(main, '_send_ws_async', new=self.send_ws),
            mock.patch.object(main.MatchMaking, 'broadcast_json_async',
                              new=self.broadcast),
            mock.patch.object(main.config, 'internal_token', 'tok'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_kick_removes_pool_doc_notifies_and_closes_socket(self):
        ws = mock.MagicMock()
        ws.close = mock.AsyncMock()
        self._start(ws=ws)
        resp = await main.queue_kick(
            FakeRequest('POST', {'userId': 7}, token='tok'))
        self.assertEqual(resp.status_code, 200)
        body = _body(resp)
        self.assertTrue(body['kicked'])
        self.assertTrue(body['wasQueued'])
        self.remove_queue.assert_awaited_once_with('7')
        self.del_user.assert_awaited_once_with('7')
        self.listener.unregister.assert_called_once_with('7')
        self.listener.remove_user.assert_called_once_with('7')
        # phone gets queueKicked before the socket closes
        sent = self.send_ws.await_args[0][1]
        self.assertEqual(sent['type'], 'queueKicked')
        self.assertIn('removed from the queue', sent['message'])
        ws.close.assert_awaited_once()
        broadcast = self.broadcast.await_args[0]
        self.assertEqual(broadcast[0], 'match-making')
        self.assertEqual(broadcast[1]['type'], 'updateQueue')
        self.assertEqual(broadcast[1]['action'], 'REMOVE')
        self.assertEqual(broadcast[1]['user']['id'], '7')

    async def test_kick_without_a_socket_still_removes_from_pool(self):
        self._start(ws=None)
        resp = await main.queue_kick(
            FakeRequest('POST', {'userId': '7'}, token='tok'))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(_body(resp)['wasQueued'])
        self.remove_queue.assert_awaited_once_with('7')
        self.send_ws.assert_not_awaited()

    async def test_kick_of_a_user_not_in_the_queue_is_a_safe_noop(self):
        self._start(in_pool=None, ws=None)
        resp = await main.queue_kick(
            FakeRequest('POST', {'userId': '404'}, token='tok'))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(_body(resp)['wasQueued'])
        self.aget_user.assert_not_awaited()
        self.del_user.assert_not_awaited()
        self.remove_queue.assert_not_awaited()

    async def test_kick_requires_token_and_user_id_and_post(self):
        with mock.patch.object(main.config, 'internal_token', 'tok'):
            r1 = await main.queue_kick(FakeRequest('POST', {'userId': '7'}, token='bad'))
            r2 = await main.queue_kick(FakeRequest('POST', {}, token='tok'))
            r3 = await main.queue_kick(FakeRequest('GET', token='tok'))
        self.assertEqual(r1.status_code, 403)
        self.assertEqual(r2.status_code, 400)
        self.assertEqual(r3.status_code, 405)


class HandleJoinWhileBlockedTests(unittest.IsolatedAsyncioTestCase):
    async def test_join_refused_with_queue_blocked_frame(self):
        ws = FakeWS()
        saved = []

        async def fake_send(sock, payload):
            sock.sent.append(payload)

        mm = object.__new__(main.MatchMaking)
        mm.userDict = {}
        with mock.patch.object(main, '_queue_blocked_state',
                               return_value={'blocked': True, 'reason': 'Paused'}):
            with mock.patch.object(main, '_send_ws_async', side_effect=fake_send):
                with mock.patch.object(main.queue_listener, 'register',
                                       side_effect=lambda *a: saved.append(a)):
                    await mm.handle_join_queue(ws, {'user': {'id': '7'}})
        self.assertEqual(saved, [], 'blocked join never registers a queue socket')
        self.assertEqual(ws.sent[0]['type'], 'queueBlocked')
        self.assertIs(ws.sent[0]['queued'], False)
        self.assertEqual(ws.sent[0]['reason'], 'Paused')


class WorkerBlockedTests(unittest.TestCase):
    def test_worker_flag_reads_redis_json_and_env(self):
        with mock.patch.object(worker, 'pub') as pub, \
                mock.patch.object(worker.config, 'queue_blocked_default', False):
            pub.get.return_value = json.dumps({'blocked': True, 'reason': 'x'})
            self.assertTrue(worker.is_queue_blocked())
            pub.get.return_value = b'1'
            self.assertTrue(worker.is_queue_blocked())
            pub.get.return_value = None
            self.assertFalse(worker.is_queue_blocked())
            pub.get.side_effect = RuntimeError('down')
            self.assertFalse(worker.is_queue_blocked())

    def test_find_matches_skips_scan_while_blocked(self):
        with mock.patch.object(worker, 'matchmaking_pool') as pool, \
                mock.patch.object(worker, 'publish_worker_status'), \
                mock.patch.object(worker, 'is_queue_blocked', return_value=True), \
                mock.patch.object(worker, 'get_user') as get_user:
            pool.zscan_iter.return_value = [('7', 1.0), ('8', 2.0)]
            worker.find_matches()
        get_user.assert_not_called()
        pool.zrange.assert_not_called()

    def test_find_matches_scans_when_not_blocked(self):
        with mock.patch.object(worker, 'matchmaking_pool') as pool, \
                mock.patch.object(worker, 'publish_worker_status'), \
                mock.patch.object(worker, 'is_queue_blocked', return_value=False):
            pool.zscan_iter.return_value = []
            worker.find_matches()
        pool.zrange.assert_called_once()


if __name__ == '__main__':
    unittest.main()
