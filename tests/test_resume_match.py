"""resumeMatch: a runner whose relay socket died mid-race can re-attach.

Covers matcha's side of the "minimising the app stops updating my opponent"
fix: a fresh socket (iOS reconnection after the heartbeat dropped the old
one) sends `resumeMatch` and must be subscribed to `match:<id>`, put back on
the heartbeat, and — if the field was told they were `dropped` — restored to
`racing` at the progress they had reached.

No Redis or server: the db helpers are patched per test and the websocket is a
recording stub. Run with matcha's own venv from the repo root:
    .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.main as main  # noqa: E402


class FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = []

    async def send_json(self, payload):
        self.sent.append(payload)

    async def close(self, code=None):
        self.closed.append(code)


def _match(players=None):
    return {
        'id': 91,
        'players': players or [
            {'id': 11, 'userId': '7', 'firstName': 'Ada', 'lastName': 'L'},
            {'id': 12, 'userId': '8', 'firstName': 'Bea', 'lastName': 'R'},
        ],
    }


class ResumeMatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ws = FakeWS()
        # __new__: no Starlette scope needed for a pure handler call.
        self.endpoint = main.MatchMaking.__new__(main.MatchMaking)
        self.endpoint.userDict = {}
        self.endpoint.ticker_task = None
        self.endpoint.is_alive = False
        self.endpoint.received_pong = False

        self.calls = []
        self.match = _match()
        self.statuses = {'11': {'status': 'dropped', 'km': 2.4,
                                'elapsedSeconds': 600, 'playerId': '11'}}
        self.recorded = []
        self.tick_starts = []

        async def fake_tick(ws):
            # Real tick pings a real socket and then calls on_disconnect (Redis)
            # on timeout; here it only proves the heartbeat task was started.
            self.tick_starts.append(ws)
            await asyncio.sleep(3600)

        self._tick_patch = mock.patch.object(
            main.MatchMaking, 'tick', staticmethod(fake_tick))
        self._tick_patch.start()

        async def fake_get_match(match_id):
            return self.match

        async def fake_get_statuses(match_id):
            return self.statuses

        async def fake_push(match_id, player_id, status, **kwargs):
            self.calls.append(('push', match_id, player_id, status, kwargs))
            return {'type': 'matchResult'}

        async def fake_record(match_id, player_id, tick):
            self.recorded.append((match_id, player_id, tick))
            return tick

        self._orig = (main.get_match, main.get_match_statuses,
                      main.push_runner_status)
        main.get_match = fake_get_match
        main.get_match_statuses = fake_get_statuses
        main.push_runner_status = fake_push
        main.MATCH_SESSIONS.clear()
        main.match_making_sessions.pop('match:91', None)
        main.match_listener.clients.pop('7', None)
        main.match_listener.users.pop('7', None)

    def tearDown(self):
        task = self.endpoint.ticker_task
        if task is not None and not task.done():
            task.cancel()
        self._tick_patch.stop()
        (main.get_match, main.get_match_statuses,
         main.push_runner_status) = self._orig
        main.MATCH_SESSIONS.pop(id(self.ws), None)
        main.match_making_sessions.pop('match:91', None)
        main.match_listener.clients.pop('7', None)
        main.match_listener.users.pop('7', None)

    async def test_resubscribes_and_recovers_dropped_runner(self):
        await self.endpoint.handle_resume_match(
            self.ws, {'type': 'resumeMatch', 'userId': '7', 'matchId': '91'})

        self.assertIn(self.ws, main.match_making_sessions.get('match:91', []),
                      'socket must be subscribed to the match channel')
        self.assertIn('91', main.MATCH_SESSIONS.get(id(self.ws), set()),
                      'socket must be tracked for a later dropped push')
        self.assertEqual(self.endpoint.userDict.get('id'), '7')
        self.assertEqual(main.match_listener.clients.get('7'), self.ws)

        self.assertEqual(len(self.calls), 1)
        _, match_id, player_id, status, kwargs = self.calls[0]
        self.assertEqual((match_id, player_id, status), ('91', '11', 'racing'))
        self.assertEqual(kwargs.get('km'), 2.4,
                         'progress must not be reset when restoring racing')
        self.assertEqual(kwargs.get('elapsed'), 600)

        ack = self.ws.sent[-1]
        self.assertEqual(ack['type'], 'resumeMatch')
        self.assertTrue(ack['ok'])
        self.assertTrue(ack['recovered'])
        self.assertEqual(ack['status'], 'racing')

    async def test_resume_while_still_racing_only_re_subscribes(self):
        self.statuses = {'11': {'status': 'racing', 'km': 1.2,
                                'elapsedSeconds': 300, 'playerId': '11'}}
        await self.endpoint.handle_resume_match(
            self.ws, {'type': 'resumeMatch', 'userId': '7', 'matchId': '91'})

        self.assertIn(self.ws, main.match_making_sessions.get('match:91', []))
        self.assertEqual(self.calls, [], 'no status change to broadcast')
        ack = self.ws.sent[-1]
        self.assertTrue(ack['ok'])
        self.assertFalse(ack['recovered'])
        self.assertEqual(ack['status'], 'racing')

    async def test_terminal_result_is_not_resurrected(self):
        self.statuses = {'11': {'status': 'finished', 'km': 5.0,
                                'elapsedSeconds': 1500, 'playerId': '11'}}
        await self.endpoint.handle_resume_match(
            self.ws, {'type': 'resumeMatch', 'userId': '7', 'matchId': '91'})
        self.assertEqual(self.calls, [])
        self.assertFalse(self.ws.sent[-1]['recovered'])

    async def test_unknown_match_or_runner_is_refused(self):
        await self.endpoint.handle_resume_match(
            self.ws, {'type': 'resumeMatch', 'userId': '999', 'matchId': '91'})
        ack = self.ws.sent[-1]
        self.assertEqual(ack['type'], 'resumeMatch')
        self.assertFalse(ack['ok'])
        self.assertEqual(ack['error'], 'not_in_match')
        self.assertNotIn(self.ws, main.match_making_sessions.get('match:91', []))

        self.match = None
        await self.endpoint.handle_resume_match(
            self.ws, {'type': 'resumeMatch', 'userId': '7', 'matchId': '404'})
        self.assertEqual(self.ws.sent[-1]['error'], 'no_match')
        self.assertEqual(self.calls, [])

    async def test_resume_is_idempotent_and_starts_one_heartbeat(self):
        for _ in range(3):
            await self.endpoint.handle_resume_match(
                self.ws, {'type': 'resumeMatch', 'userId': '7', 'matchId': '91'})
        self.assertEqual(
            main.match_making_sessions['match:91'].count(self.ws), 1,
            'the same socket must not be added to the channel twice')
        task = self.endpoint.ticker_task
        self.assertIsNotNone(task)
        self.assertFalse(task.done())
        await asyncio.sleep(0)
        self.assertEqual(self.tick_starts, [self.ws],
                         'one heartbeat task per resumed socket')

        # The heartbeat task answers pings; cancel it before the loop closes.
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_resume_takes_over_from_a_stale_socket(self):
        self.statuses = {'11': {'status': 'racing', 'km': 1.0,
                                'elapsedSeconds': 200, 'playerId': '11'}}
        stale = FakeWS()
        main.match_listener.clients['7'] = stale
        main.match_listener.users['7'] = {'id': '7'}
        main.MATCH_SESSIONS[id(stale)] = {'91'}

        await self.endpoint.handle_resume_match(
            self.ws, {'type': 'resumeMatch', 'userId': '7', 'matchId': '91'})
        self.assertIs(main.match_listener.clients.get('7'), self.ws,
                      'match pushes must go to the resumed socket')

        # The old socket timing out afterwards must not overwrite the resumed
        # runner's status with `dropped`.
        await main._drop_from_matches(stale, '7')
        self.assertEqual(self.calls, [],
                         'a resumed runner must not be marked dropped by the '
                         'old socket timing out')


def tearDownModule():
    # Importing app.main starts its Redis pubsub listener threads; close them
    # so the unittest process can exit after the run.
    for listener in (main.queue_listener, main.group_listener, main.match_listener):
        try:
            listener.pubsub.close()
        except Exception:
            pass


if __name__ == '__main__':
    unittest.main()
