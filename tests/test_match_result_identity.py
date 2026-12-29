"""matchResult attribution when a player id equals another runner's user id.

A 6-way match numbers players and users from separate sequences, so a field can
contain player id 59 (user 64) alongside player id 54 (user 59). The app's
relayed `matchResult` frame carries the PLAYER id in both `playerResult.player`
and the top-level `userId` (route_view_live.dart: resultMap['userId'] =
resultMap['player']). `runner_for_match` used to pool both identifiers into one
key set, so the frame for player 59 matched player 54 first (because 59 is that
runner's USER id): the finish was recorded against the wrong runner and the real
finisher was never filed — the match then never finished and the summary had no
result for the last runner home.

No Redis or server: db helpers are patched per test. Run from the repo root:
    .venv/bin/python -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.main as main  # noqa: E402


def _six_way():
    """Players 54..59, users 59..64 — player 59 collides with user 59."""
    return {
        'id': 134,
        'players': [
            {'id': 54, 'userId': '59', 'firstName': 'Bot', 'lastName': '01'},
            {'id': 55, 'userId': '60', 'firstName': 'Bot', 'lastName': '02'},
            {'id': 56, 'userId': '61', 'firstName': 'Bot', 'lastName': '03'},
            {'id': 57, 'userId': '62', 'firstName': 'Bot', 'lastName': '04'},
            {'id': 58, 'userId': '63', 'firstName': 'Bot', 'lastName': '05'},
            {'id': 59, 'userId': '64', 'firstName': 'Bot', 'lastName': '06'},
        ],
    }


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)


class RunnerForMatchTest(unittest.TestCase):
    def setUp(self):
        self.match = _six_way()

    def test_player_id_wins_over_colliding_user_id(self):
        runner = main.runner_for_match(self.match, player_id='59', user_id='59')
        self.assertIsNotNone(runner)
        self.assertEqual(str(runner['id']), '59',
                         'player id 59 is the runner whose player id matches, not '
                         'the runner whose user id happens to be 59')
        self.assertEqual(str(runner['userId']), '64')

    def test_collision_does_not_steal_earlier_players(self):
        # Every id 54..58 is unambiguous; 59 is the collision case.
        for pid, uid in ((54, 59), (55, 60), (56, 61), (57, 62), (58, 63), (59, 64)):
            runner = main.runner_for_match(self.match, player_id=str(pid), user_id=str(pid))
            self.assertEqual(str(runner['id']), str(pid))
            self.assertEqual(str(runner['userId']), str(uid))

    def test_user_id_fallback_for_legacy_frames(self):
        # Older/bot frames carry a USER id instead: 64 is not a player id here.
        runner = main.runner_for_match(self.match, player_id='64', user_id='64')
        self.assertIsNotNone(runner)
        self.assertEqual(str(runner['id']), '59')
        self.assertEqual(str(runner['userId']), '64')

    def test_user_id_only_lookup(self):
        runner = main.runner_for_match(self.match, user_id='60')
        self.assertEqual(str(runner['id']), '55')

    def test_unknown_identity_and_empty_match(self):
        self.assertIsNone(main.runner_for_match(self.match, player_id='999', user_id='999'))
        self.assertIsNone(main.runner_for_match(self.match))
        self.assertIsNone(main.runner_for_match(None, player_id='54'))


class HandleMatchResultTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.match = _six_way()
        self.recorded = []
        self.reported = []
        self.broadcasts = []
        self.ws = FakeWS()
        self.endpoint = main.MatchMaking.__new__(main.MatchMaking)

        async def fake_get_match(match_id):
            return self.match

        async def fake_record(match_id, player_id, tick):
            self.recorded.append((match_id, player_id, tick))
            return tick

        def fake_report(match_id, player_id, user_id, tick):
            self.reported.append((match_id, player_id, user_id, tick))

        broadcast = self.broadcasts

        class Stub:
            @staticmethod
            def broadcast_json(channel, payload, init_ws=None):
                broadcast.append((channel, payload))

            @staticmethod
            async def broadcast_json_async(channel, payload, init_ws=None):
                broadcast.append((channel, payload))

        def fake_sync_to_async(fn):
            async def call(*args, **kwargs):
                return fn(*args, **kwargs)
            return call

        self._patches = [
            mock.patch.object(main, 'get_match', fake_get_match),
            mock.patch.object(main, 'record_runner_status', fake_record),
            mock.patch.object(main, '_report_progress', fake_report),
            mock.patch.object(main, 'sync_to_async', fake_sync_to_async),
            mock.patch.object(main.MatchMaking, 'broadcast_json',
                              staticmethod(Stub.broadcast_json)),
            mock.patch.object(main.MatchMaking, 'broadcast_json_async',
                              staticmethod(Stub.broadcast_json_async)),
        ]
        for p in self._patches:
            p.start()
        main.MATCH_SESSIONS.clear()
        main.match_making_sessions.clear()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        main.MATCH_SESSIONS.clear()
        main.match_making_sessions.clear()

    def _finish_frame(self, player_id='59'):
        return {
            'type': 'matchResult',
            'matchId': 134,
            # The app's relay convention: userId carries the PLAYER id.
            'userId': player_id,
            'playerResult': {
                'player': player_id,
                'userId': player_id,
                'season': '2026-27',
                'matchId': 134,
                'disqualification': '',
                'performance': '210.036',
                'formattedPerformance': '3:30.0',
                'progress': {'km': 1.5, 'elapsedSeconds': 210, 'status': 'finished'},
            },
        }

    async def test_last_finisher_is_credited_to_their_own_player_row(self):
        await self.endpoint.handle_match_result(self.ws, self._finish_frame('59'))

        self.assertEqual(len(self.recorded), 1)
        _, player_id, tick = self.recorded[0]
        self.assertEqual(player_id, '59',
                         'finish must be recorded against player 59, not player 54 '
                         'whose user id is 59')
        self.assertEqual(tick['status'], 'finished')
        self.assertEqual(tick['performance'], '210.036')

        self.assertEqual(len(self.reported), 1)
        _, rep_player, rep_user, rep_tick = self.reported[0]
        self.assertEqual((rep_player, rep_user), ('59', '64'))
        self.assertEqual(rep_tick['status'], 'finished')

        channel, frame = self.broadcasts[0]
        self.assertEqual(channel, 'match:134')
        self.assertEqual(frame['playerResult']['name'], 'Bot 06',
                         'relayed frame should be decorated from player 59 (q66)')
        # The relay convention keeps the PLAYER id in playerResult.userId.
        self.assertEqual(frame['playerResult']['userId'], '59')

    async def test_intermediate_ticks_are_attributed_by_player_id_too(self):
        frame = {
            'type': 'matchResult',
            'matchId': 134,
            'userId': '59',
            'playerResult': {
                'player': '59',
                'userId': '59',
                'progress': {'km': 1.2, 'elapsedSeconds': 180, 'status': 'racing'},
            },
        }
        await self.endpoint.handle_match_result(self.ws, frame)
        self.assertEqual(self.recorded[0][1], '59')
        self.assertEqual(self.recorded[0][2]['status'], 'racing')

    async def test_legacy_user_id_frame_still_resolves(self):
        # An older/bot frame carries the USER id (64) everywhere.
        frame = self._finish_frame('64')
        await self.endpoint.handle_match_result(self.ws, frame)
        self.assertEqual(len(self.recorded), 1)
        _, player_id, _ = self.recorded[0]
        self.assertEqual(player_id, '59',
                         'user id 64 falls back to player 59 (its only match)')
        self.assertEqual(self.reported[0][1], '59')
        self.assertEqual(self.reported[0][2], '64')


if __name__ == '__main__':
    unittest.main()


def tearDownModule():
    """Stop the module-level Redis pubsub listeners started by importing app.main.

    Importing app.main connects three non-daemon listener threads (queue, group,
    match). They never exit on their own, so the test process hangs at shutdown
    whenever Redis happens to stay reachable. Nothing here uses them.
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
