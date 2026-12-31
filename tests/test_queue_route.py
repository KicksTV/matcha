"""The queue frame's `route` must survive into the Redis user doc.

Django's Match.init() stamps SeasonResult.route_id from player['route']; when
matcha's queue doc dropped it, every new match landed in Match history with no
route map and no playback. No Redis or server: the JSON connection is faked.
Run from the repo root:
    .venv/bin/python -m unittest tests.test_queue_route -v
"""

import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.main as main  # noqa: E402
from app.helpers import db  # noqa: E402


class FakeJSON:
    def __init__(self, sets):
        self.sets = sets

    async def set(self, key, path, value):
        self.sets.append((key, path, value))


class FakeConn:
    def __init__(self):
        self.sets = []

    def json(self):
        return FakeJSON(self.sets)

    async def aclose(self):
        pass


def _user_dict(route):
    user = {
        'id': '7',
        'username': 'runner',
        'events': ['5K'],
        'fieldSize': 2,
        'player': {
            'id': '11', 'firstName': 'Ada', 'lastName': 'L', 'gender': 'F',
            'dob': '1990-01-01', 'rank': 'Silver', 'ordinal': 42.0,
        },
    }
    if route is not ...:
        user['route'] = route
    return user


class AddUserRouteTest(unittest.IsolatedAsyncioTestCase):
    async def _add(self, user_dict):
        conn = FakeConn()
        with mock.patch.object(db.aioredis, 'from_url',
                               mock.AsyncMock(return_value=conn)):
            stored = await db.add_user(user_dict)
        return conn, stored

    async def test_add_user_stores_route(self):
        conn, stored = await self._add(_user_dict(3))
        self.assertEqual(stored['route'], 3)
        self.assertEqual(conn.sets[-1][0], 'user:7')
        self.assertEqual(conn.sets[-1][1], '$')
        self.assertEqual(conn.sets[-1][2]['route'], 3)

    async def test_add_user_without_route_stores_none(self):
        conn, stored = await self._add(_user_dict(...))
        self.assertIn('route', stored)
        self.assertIsNone(stored['route'])

    async def test_add_user_clears_explicit_null_route(self):
        conn, stored = await self._add(_user_dict(None))
        self.assertIsNone(stored['route'])


class UpdateQueuePrefsRouteTest(unittest.IsolatedAsyncioTestCase):
    async def _update(self, **kwargs):
        conn = FakeConn()
        with mock.patch.object(db.aioredis, 'from_url',
                               mock.AsyncMock(return_value=conn)):
            await db.update_queue_prefs('7', 42.0, **kwargs)
        return conn

    async def test_update_queue_prefs_writes_route(self):
        conn = await self._update(field_size=2, route=5)
        self.assertIn(('user:7', '.route', 5), conn.sets)

    async def test_update_queue_prefs_rewrites_route_on_every_join(self):
        # A runner switching from route 5 to route 2 (or to no route) must not
        # keep the stale route on the doc.
        conn = await self._update(route=2)
        self.assertEqual([s for s in conn.sets if s[1] == '.route'],
                         [('user:7', '.route', 2)])
        conn = await self._update(route=None)
        self.assertEqual([s for s in conn.sets if s[1] == '.route'],
                         [('user:7', '.route', None)])


class JoinQueueForwardsRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_returning_runner_route_is_passed_to_update_queue_prefs(self):
        endpoint = main.MatchMaking.__new__(main.MatchMaking)
        user_dict = _user_dict(4)
        existing = {'id': '7', 'playerId': '11', 'ordinal': 0.0, 'route': 1}
        calls = {}

        async def fake_aget_user(user_id):
            return existing

        async def fake_update(user_id, ordinal, field_size=None, avatar=None,
                              route=...):
            calls['args'] = (user_id, ordinal)
            calls['kwargs'] = {'field_size': field_size, 'avatar': avatar,
                               'route': route}

        async def fake_put(user_id, ordinal):
            pass

        async def fake_tick(ws):
            await asyncio.sleep(3600)

        class StubListener:
            def add_user(self, user):
                calls['user'] = user

            def register(self, ws, user_id):
                calls['registered'] = user_id

        class StubWS:
            async def send_json(self, payload):
                pass

        def fake_sync_to_async(fn):
            async def call(*args, **kwargs):
                return None
            return call

        with mock.patch.object(main, '_queue_blocked_state',
                               return_value={'blocked': False}), \
             mock.patch.object(main, 'aget_user', fake_aget_user), \
             mock.patch.object(main, 'update_queue_prefs', fake_update), \
             mock.patch.object(main, '_put_user_queue', fake_put), \
             mock.patch.object(main, 'queue_listener', StubListener()), \
             mock.patch.object(main, 'sync_to_async', fake_sync_to_async), \
             mock.patch.object(main.MatchMaking, 'tick', staticmethod(fake_tick)):
            await endpoint.handle_join_queue(StubWS(), {'user': user_dict})
        task = getattr(endpoint, 'ticker_task', None)
        if task:
            task.cancel()
        self.assertEqual(calls['kwargs']['route'], 4)
        self.assertEqual(calls['kwargs']['field_size'], 2)


if __name__ == '__main__':
    unittest.main()
