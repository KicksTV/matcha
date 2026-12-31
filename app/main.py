import asyncio
import os
from asyncio import exceptions
import json
import logging
import threading
import time
import redis
import requests
import traceback

from asyncio.exceptions import CancelledError
from asgiref.sync import sync_to_async
from urllib.parse import unquote
from redis import asyncio as aioredis
from redis.exceptions import ResponseError
from urllib.parse import unquote
from threading import Event, Thread


from starlette.applications import Starlette
from starlette.responses import Response, JSONResponse
from starlette.routing import Route, Mount, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.endpoints import WebSocketEndpoint
from starlette.websockets import WebSocket, WebSocketState
from starlette.middleware import Middleware
from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.helpers.db import (
    update_ordinal,
    update_queue_prefs,
    record_runner_status,
    get_match_statuses,
    add_user,
    del_user,
    get_all_users,
    get_user_count,
    aget_user,
    update_games_played,
    update_match_response,
    insert_match_response,
    update_match_proceeding,
    get_match,
    add_friend_match,
)
from app.helpers.elo import calculate_new_rating
from app.helpers.matchmaking import (
    search_match, start_match, match_responses, match_finished, match_result, _put_user_queue, _remove_user_queue)
from app.helpers.config import config
from app.helpers.create_indexes import create_indexes

logger = logging.getLogger("matcha")
logger.setLevel(logging.DEBUG)
ch = logging.StreamHandler()
ch.setLevel(logging.DEBUG)
logger.addHandler(ch)



def call_repeatedly(interval, func, *args):
    stopped = Event()
    def loop():
        while not stopped.wait(interval): # the first call is in `interval` secs
            asyncio.run(func(*args))
    Thread(target=loop).start()    
    return stopped.set


HEART_BEAT_INTERVAL = 3.0


# The redis pubsub listeners run in their own threads, but a websocket belongs to
# uvicorn's loop. Driving it with asyncio.run() from the listener thread spins up a
# second loop around a socket it does not own; when that misbehaves the exception dies
# in the listener thread and the player simply never hears anything. Hop onto the real
# loop instead.
MAIN_LOOP = None

# One lock per socket: uvicorn owns the socket on MAIN_LOOP, and every frame
# (pings, progress broadcasts, match events, queue updates) must be written
# through this single serialised path. The old sync broadcast_json called
# asyncio.run(ws.send_json(...)) from a worker thread — a second event loop
# writing the same transport interleaved frames with the heartbeat and the
# clients got malformed JSON ("Extra data" / empty frames), then dropped.
_WS_SEND_LOCKS = {}


def _ws_lock(ws) -> asyncio.Lock:
    lock = _WS_SEND_LOCKS.get(id(ws))
    if lock is None:
        lock = asyncio.Lock()
        _WS_SEND_LOCKS[id(ws)] = lock
    return lock


async def _send_ws_async(ws, payload: dict):
    """Send one frame to ws on the loop that owns it, serialised per socket."""
    async with _ws_lock(ws):
        await ws.send_json(payload)


def _on_main_loop() -> bool:
    try:
        return MAIN_LOOP is not None and asyncio.get_running_loop() is MAIN_LOOP
    except RuntimeError:
        return False


def send_to_socket(ws, payload: dict) -> bool:
    """Send a frame to a websocket from whichever thread we are on."""
    try:
        loop = MAIN_LOOP
        coro = _send_ws_async(ws, payload)
        if _on_main_loop():
            asyncio.ensure_future(coro)
        elif loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            fut.result(timeout=5)
        else:
            asyncio.run(coro)
        return True
    except Exception as e:
        logger.error(f'failed to send {payload.get("type")} to socket: {e!r}')
        return False


def client_key(player: dict) -> str:
    """Key a match-payload player back to a registered socket.

    Sockets are registered under USER ids (matcha's queue key, as sent by the app), but a
    match payload's players carry PLAYER ids — different sequences. Django therefore adds
    `userId` to Player.to_dict(); fall back to the raw id for older payloads.
    """
    return str(player.get('userId') or player.get('id'))


# --- live race status (B4/B5) ---------------------------------------------------
# One vocabulary on the wire, matching what the app's RunnerStatus parser accepts
# (and what Django's MatchProgress stores). `dq` covers both DQ and DSQ: the app
# folds a DQ into its out-state, and Django keeps the precise code on the result.
TERMINAL_STATUSES = ('finished', 'dnf', 'dns', 'dq', 'dropped')

_STATUS_ALIASES = {
    'ready': 'ready', 'joined': 'ready', 'accepted': 'ready',
    'notstarted': 'ready', 'not_started': 'ready',
    'racing': 'racing', 'running': 'racing', 'live': 'racing', 'oncourse': 'racing',
    'finished': 'finished', 'finish': 'finished', 'done': 'finished',
    'complete': 'finished', 'completed': 'finished',
    'dnf': 'dnf',
    'dq': 'dq', 'dsq': 'dq',
    'dns': 'dns',
    'dropped': 'dropped', 'disconnected': 'dropped', 'offline': 'dropped', 'lost': 'dropped',
}

# The shortest gap between two progress reports for the same runner (B5). Terminal
# statuses are never throttled — the last frame of a race always gets through.
PROGRESS_THROTTLE_SECONDS = 2


def normalize_status(raw):
    """Map any spelling of a race status onto the wire vocabulary (or None)."""
    if raw is None:
        return None
    key = str(raw).strip().lower()
    if not key:
        return None
    return _STATUS_ALIASES.get(key)


def is_terminal(status) -> bool:
    return (normalize_status(status) or status) in TERMINAL_STATUSES


def runner_for_match(match, *, player_id=None, user_id=None):
    """Find one runner in a stored match doc by PLAYER id or USER id.

    The two identifiers are separate sequences and collide often — a 6-way
    match can easily have one runner's player id equal to another runner's user
    id (e.g. players 54..59, users 59..64). Pooling both into one key set then
    picks whichever colliding runner comes first in the doc, so a relayed
    `matchResult` (which carries the PLAYER id in both `playerResult.player`
    and the top-level `userId`) can be attributed to the wrong runner and
    leave the real finisher unfiled.

    Every player-id match is therefore tried first, and user-id matching is
    only a fallback for older/bot frames that carry a user id instead.
    """
    if not match:
        return None
    players = match.get('players') or []
    if player_id not in (None, ''):
        wanted = str(player_id)
        for player in players:
            if str(player.get('id')) == wanted:
                return player
    if user_id not in (None, ''):
        wanted = str(user_id)
        for player in players:
            if str(player.get('userId')) == wanted:
                return player
    return None


def runner_identity(runner):
    """(player_id, user_id) for a match player entry; (None, None) if absent."""
    if not runner:
        return None, None
    return str(runner.get('id')), str(runner.get('userId') or '')


def _full_name(runner) -> str:
    if not runner:
        return ''
    return ' '.join(p for p in [runner.get('firstName'), runner.get('lastName')] if p).strip()


def _post_json(url, body, headers, timeout=3):
    try:
        resp = requests.post(url, data=json.dumps(body), headers=headers, timeout=timeout)
        if resp.status_code >= 400:
            logger.warning(f'POST {url} -> {resp.status_code}: {resp.text[:200]}')
    except Exception as e:
        logger.debug(f'POST {url} failed: {e!r}')


def _report_progress(match_id, player_id, user_id, tick: dict):
    """B5: forward a throttled live tick to Django (background thread).

    Called from the websocket receive path, so it must never block or raise: the
    relay to the other runners has already gone out by the time this runs.
    """
    status = normalize_status(tick.get('status')) or tick.get('status')
    terminal = status in TERMINAL_STATUSES
    try:
        if not terminal and pub is not None:
            # SET NX EX is the whole throttle: the first tick in a window wins.
            if not pub.set(f'progress_throttle:{match_id}:{player_id}', '1',
                           nx=True, ex=PROGRESS_THROTTLE_SECONDS):
                return
    except Exception as e:
        logger.debug(f'progress throttle failed: {e!r}')

    body = {
        'playerId': str(player_id),
        'km': tick.get('km'),
        'elapsedSeconds': tick.get('elapsedSeconds'),
        'status': status,
    }
    if user_id:
        body['userId'] = str(user_id)
    if tick.get('place'):
        body['place'] = tick.get('place')
    if tick.get('performance') not in (None, ''):
        body['performance'] = str(tick.get('performance'))
    # Drop keys Django would store as nulls.
    body = {k: v for k, v in body.items() if v not in (None, '')}

    base = (config.baseUrl or '').rstrip('/')
    if not base:
        return
    headers = {'Content-Type': 'application/json'}
    if config.django_auth_token:
        headers['Authorization'] = f'Token {config.django_auth_token}'
    url = f'{base}/api/matches/{match_id}/progress/report/'
    threading.Thread(target=_post_json, args=(url, body, headers), daemon=True).start()


async def push_runner_status(match_id, player_id, status, *, km=None, elapsed=None,
                             place=None, performance=None):
    """Record + broadcast one runner's authoritative status to the match (B4).

    Used by the Django -> matcha hook (`POST /match-event/`) and by the dropped
    push when a socket dies mid-race. The frame keeps the `matchResult` shape and
    carries a bare `progress` block with no result `id`, so the app's live
    standings move the runner while `handleMatchResult` skips it as "not a
    persisted row" — backward compatible with the 1v1 client.
    """
    match_id = str(match_id)
    player_id = str(player_id)
    status = normalize_status(status) or status
    match = await get_match(match_id)
    runner = runner_for_match(match, player_id=player_id)

    tick = {'status': status, 'km': km, 'elapsedSeconds': elapsed,
            'place': place, 'performance': performance}
    await record_runner_status(match_id, player_id, tick)

    progress = {
        'km': float(km) if km not in (None, '') else 0.0,
        'elapsedSeconds': int(float(elapsed)) if elapsed not in (None, '') else 0,
        'status': status,
    }
    if place not in (None, ''):
        progress['place'] = int(place)
    player_result = {'id': None, 'player': player_id, 'progress': progress}
    if performance not in (None, ''):
        player_result['performance'] = str(performance)
    if runner:
        player_result['userId'] = str(runner.get('userId') or '')
        if runner.get('avatar'):
            player_result['avatar'] = runner.get('avatar')
        if runner.get('ordinal') is not None:
            player_result['ordinal'] = runner.get('ordinal')
        name = _full_name(runner)
        if name:
            player_result['name'] = name
        player_result.setdefault('firstName', runner.get('firstName') or '')
        player_result.setdefault('lastName', runner.get('lastName') or '')

    frame = {
        'type': 'matchResult',
        'matchId': int(match_id) if match_id.isdigit() else match_id,
        # Same convention as the app's own relay frames: userId carries the PLAYER id.
        'userId': player_id,
        'playerResult': player_result,
    }
    try:
        await MatchMaking.broadcast_json_async(f'match:{match_id}', frame)
    except Exception as e:
        logger.debug(f'push_runner_status broadcast failed: {e!r}')
    return frame


async def _drop_from_matches(ws, user_id):
    """A socket that vanishes mid-race becomes `dropped` for the others (B4)."""
    match_ids = list(MATCH_SESSIONS.pop(id(ws), set()) or [])
    if not match_ids or not user_id:
        return
    # A reconnect that already resumed the match owns the user now: the old
    # socket timing out afterwards must not overwrite the new status with
    # `dropped`.
    owner = match_listener.clients.get(str(user_id))
    if owner is not None and owner is not ws:
        logger.info(f'dropped push skipped: user {user_id} resumed on a newer socket')
        return
    for match_id in match_ids:
        try:
            match = await get_match(match_id)
            runner = runner_for_match(match, user_id=user_id)
            if not runner:
                continue
            player_id, _ = runner_identity(runner)
            statuses = await get_match_statuses(match_id)
            current = (statuses.get(player_id) or {}).get('status')
            if is_terminal(current):
                continue
            last = statuses.get(player_id) or {}
            await push_runner_status(match_id, player_id, 'dropped',
                                     km=last.get('km'), elapsed=last.get('elapsedSeconds'),
                                     place=last.get('place'))
        except Exception as e:
            logger.debug(f'dropped push for match {match_id} failed: {e!r}')


async def is_websocket_active(ws: WebSocket) -> bool:
    if not (ws.application_state == WebSocketState.CONNECTED and ws.client_state == WebSocketState.CONNECTED):
        return False
    try:
        await asyncio.wait_for(_send_ws_async(ws, {'type': 'ping'}), HEART_BEAT_INTERVAL)
        message = await asyncio.wait_for(ws.receive(), HEART_BEAT_INTERVAL)
        assert message['type'] == 'pong'
    except Exception as e:  # asyncio.TimeoutError and ws.close()
        logger.error(e)
        await ws.close()
    return True

def queue_data(request):
    'Return all the queue data'
    results = []
    try:
        results = get_all_users()
        logger.debug(results)
    except ResponseError as e:
        print(e)
        create_indexes()

    users = []
    for r in results:
        users.append(json.loads(r['json']))
    return JSONResponse(users)

def get_queue_count(request):
    'Return all the queue data'
    count = 0
    try:
        count = get_user_count()
        logger.debug(count)
    except ResponseError as e:
        print(e)
        create_indexes()
    logger.debug(f"queue count: {count}")
    return JSONResponse({"queueCount": count})

def _strict_rank_state():
    """Current strict-rank setting: runtime flag + env default + effective result."""
    raw = pub.get(config.strict_rank_key)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    runtime = str(raw or "").strip().lower() in ("1", "true", "yes", "on")
    return {
        "enabled": runtime,                 # runtime toggle stored in Redis
        "forcedByEnv": bool(config.disable_thin_pool),
        "effective": bool(runtime or config.disable_thin_pool),
    }


async def strict_rank(request):
    """Read or toggle strict rank matching (no thin-pool bypass).

    GET  /strict-rank/                 -> {enabled, forcedByEnv, effective}
    POST /strict-rank/ {enabled: bool} -> set the runtime flag and return the state

    This is the runtime switch the dev bot harness drives (`enforce_rank=true` on
    its POST /bots), so a test run can exercise the real rank window in a thin
    pool without restarting the worker. `MATCH_DISABLE_THIN_POOL=1` in the worker's
    environment forces it on regardless of this flag.
    """
    if request.method == "POST":
        if config.internal_token:
            given = request.headers.get("x-matcha-token") or ""
            if given != config.internal_token:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        raw = request.query_params.get("enabled")
        if raw is None:
            try:
                data = await request.json()
                if isinstance(data, dict):
                    raw = data.get("enabled")
            except Exception:
                raw = None
        if raw is None:
            return JSONResponse({"error": "enabled is required"}, status_code=400)
        if isinstance(raw, bool):
            on = raw
        else:
            on = str(raw).strip().lower() in ("1", "true", "yes", "on")
        try:
            if on:
                pub.set(config.strict_rank_key, "1")
            else:
                pub.delete(config.strict_rank_key)
        except Exception as e:
            logger.error(f"failed to set strict-rank flag: {e}")
            return JSONResponse({"error": "redis unavailable"}, status_code=503)
        logger.info(f"strict rank matching {'ENABLED' if on else 'disabled'} (enabled={on})")
    return JSONResponse(_strict_rank_state())


def worker_status(request):
    """Last worker scan heartbeat (written by app/worker.py each poll).

    Read-only monitoring surface for the Django matchmaking monitor: whether
    the matching worker is alive, when it last scanned, and the
    `N in queue (thin pool: …, strict rank: …)` snapshot it logged. Never
    writes; a missing heartbeat (old worker / worker dead since boot) is
    reported as available=false rather than an error.
    """
    try:
        raw = pub.get(config.worker_status_key)
    except Exception as e:
        logger.error(f"worker_status: redis read failed: {e}")
        return JSONResponse({"available": False, "error": "redis unavailable"}, status_code=503)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not raw:
        return JSONResponse({"available": False})
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return JSONResponse({"available": False, "error": "bad heartbeat payload"})
    if not isinstance(payload, dict):
        return JSONResponse({"available": False})
    payload["available"] = True
    last_scan = payload.get("lastScanAt")
    if isinstance(last_scan, (int, float)):
        payload["ageSeconds"] = max(0, round(time.time() - float(last_scan), 1))
    return JSONResponse(payload)


def _queue_blocked_state():
    """Operator global queue-block state (Redis runtime flag + env default)."""
    raw = None
    try:
        raw = pub.get(config.queue_blocked_key)
    except Exception as e:
        logger.error(f"queue_blocked: redis read failed: {e}")
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    runtime = False
    reason = ""
    if raw:
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                runtime = bool(payload.get("blocked"))
                reason = str(payload.get("reason") or "")
        except (TypeError, ValueError):
            runtime = str(raw).strip().lower() in ("1", "true", "yes", "on")
    effective = bool(runtime or config.queue_blocked_default)
    if not reason and effective:
        reason = config.queue_blocked_reason
    return {
        "blocked": effective,
        "reason": reason,
        "enabled": bool(runtime),
        "forcedByEnv": bool(config.queue_blocked_default),
    }


async def queue_blocked(request):
    """Read or toggle the global queue-block flag.

    GET  /queue-blocked/                       -> {blocked, reason, enabled, forcedByEnv}
    POST /queue-blocked/ {blocked: bool, reason: str}  (internal token gated)
    While ON, handle_join_queue refuses joins and the worker skips matching.
    """
    if request.method == "POST":
        if config.internal_token:
            given = request.headers.get("x-matcha-token") or ""
            if given != config.internal_token:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        data = {}
        try:
            body = await request.json()
            if isinstance(body, dict):
                data = body
        except Exception:
            data = {}
        raw = data.get("blocked") if "blocked" in data else data.get("enabled")
        if raw is None:
            raw = request.query_params.get("blocked")
        if raw is None:
            raw = request.query_params.get("enabled")
        if raw is None:
            return JSONResponse({"error": "blocked is required"}, status_code=400)
        if isinstance(raw, bool):
            on = raw
        else:
            on = str(raw).strip().lower() in ("1", "true", "yes", "on")
        reason = str(data.get("reason") or request.query_params.get("reason") or "").strip()
        try:
            if on:
                pub.set(config.queue_blocked_key, json.dumps({"blocked": True, "reason": reason}))
            else:
                pub.delete(config.queue_blocked_key)
        except Exception as e:
            logger.error(f"failed to set queue-blocked flag: {e}")
            return JSONResponse({"error": "redis unavailable"}, status_code=503)
        logger.info(f"queue blocked {'ENABLED' if on else 'disabled'} (reason={reason!r})")
        frame = {"type": "queueBlocked", "blocked": bool(on), "reason": reason, "queued": True}
        for member, ws in list(queue_listener.clients.items()):
            try:
                send_to_socket(ws, frame)
            except Exception as e:
                logger.debug(f"queueBlocked notify failed for {member}: {e!r}")
    return JSONResponse(_queue_blocked_state())


async def queue_kick(request):
    """Remove a queued runner server-side (operator 'Kick' button).

    POST /queue/kick/ {userId}  (internal token gated)
    Deletes them from the Redis pool/time/user doc, unregisters their queue
    socket, tells their phone `queueKicked`, broadcasts updateQueue REMOVE and
    closes the socket. The worker re-reads the pool every scan, so a kicked
    runner can never be matched after this returns.
    """
    if request.method != "POST":
        return JSONResponse({"error": "method not allowed"}, status_code=405)
    if config.internal_token:
        given = request.headers.get("x-matcha-token") or ""
        if given != config.internal_token:
            return JSONResponse({"error": "forbidden"}, status_code=403)
    data = {}
    try:
        body = await request.json()
        if isinstance(body, dict):
            data = body
    except Exception:
        data = {}
    raw_id = data.get("userId") if data.get("userId") is not None else data.get("user_id")
    if raw_id is None:
        raw_id = data.get("id")
    user_id = str(raw_id).strip() if raw_id is not None else ""
    if not user_id:
        return JSONResponse({"error": "userId is required"}, status_code=400)

    ws = queue_listener.clients.get(user_id)
    in_pool = False
    try:
        in_pool = pub.zscore("matchmaking_pool", user_id) is not None
    except Exception as e:
        logger.debug(f"queue_kick: pool check for {user_id} failed: {e!r}")
    if not in_pool and ws is None and user_id not in queue_listener.users:
        # Not queued: never touch user:* for someone we are not removing (they
        # could be mid-match). Kicking twice is a harmless no-op.
        return JSONResponse({"ok": True, "kicked": True, "userId": user_id,
                             "wasQueued": False})

    user = None
    try:
        user = await aget_user(user_id)
    except Exception as e:
        logger.debug(f"queue_kick: aget_user({user_id}) failed: {e!r}")
    try:
        await _remove_user_queue(user_id)
    except Exception as e:
        logger.error(f"queue_kick: _remove_user_queue({user_id}) failed: {e!r}")
    try:
        await del_user(user_id)
    except Exception as e:
        logger.error(f"queue_kick: del_user({user_id}) failed: {e!r}")
    if ws is not None:
        try:
            if user_id in queue_listener.clients:
                queue_listener.unregister(user_id)
            queue_listener.remove_user(user_id)
        except Exception as e:
            logger.debug(f"queue_kick: listener cleanup failed: {e!r}")

    remove_user = user if isinstance(user, dict) else {"id": user_id}
    try:
        await MatchMaking.broadcast_json_async("match-making", {
            "type": "updateQueue", "action": "REMOVE", "user": remove_user,
        })
    except Exception as e:
        logger.debug(f"queue_kick: REMOVE broadcast failed: {e!r}")

    message = str(data.get("message") or "You were removed from the queue by an operator.")
    if ws is not None:
        try:
            await _send_ws_async(ws, {"type": "queueKicked", "message": message, "userId": user_id})
        except Exception as e:
            logger.debug(f"queue_kick: send queueKicked failed: {e!r}")
        try:
            await ws.close(code=4001)
        except Exception as e:
            logger.debug(f"queue_kick: close socket failed: {e!r}")
    logger.info(f"queue_kick: user {user_id} removed (in_pool={in_pool} ws={ws is not None})")
    return JSONResponse({
        "ok": True,
        "kicked": True,
        "userId": user_id,
        "wasQueued": True,
    })


def match_config(request):
    """The race formats this matchmaker actually honours (B1).

    The app's selector reads this so it can never promise a field size the server
    would silently clamp. `supported` lists the product formats (2 = 1v1, 6 = the
    full field); any integer in [min, max] is still accepted and clamped.
    """
    return JSONResponse({
        'min': config.min_field_size,
        'max': config.max_field_size,
        'default': config.default_field_size,
        'supported': list(config.supported_field_sizes),
        'fillWaitSeconds': config.fill_wait_seconds,
        'pollSeconds': config.poll_seconds,
        'thinPoolThreshold': config.thin_pool_threshold,
        'groupStatus': True,
        'progressSnapshot': '/api/matches/<id>/progress/',
        'strictRank': _strict_rank_state(),
    })


async def match_event(request):
    """Django -> matcha: one runner's authoritative status changed (B4).

    POST {matchId, playerId?, userId?, status, place?, performance?, km?, elapsedSeconds?}
    Records the status in Redis and relays a `matchResult` frame carrying only a
    `progress` block, so every live client moves that runner to finished / DNF /
    DNS / DQ (or dropped) without inferring it from silence. Token is optional:
    checked only when MATCHA_INTERNAL_TOKEN is configured on matcha.
    """
    if config.internal_token:
        given = request.headers.get('x-matcha-token') or ''
        if given != config.internal_token:
            return JSONResponse({'error': 'forbidden'}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({'error': 'bad json'}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({'error': 'bad payload'}, status_code=400)

    match_id = str(data.get('matchId') or data.get('match_id') or '')
    player_id = str(data.get('playerId') or data.get('player_id') or '')
    user_id = str(data.get('userId') or data.get('user_id') or '')
    if not match_id or not (player_id or user_id):
        return JSONResponse({'error': 'matchId and playerId or userId are required'}, status_code=400)
    if not player_id:
        match = await get_match(match_id)
        runner = runner_for_match(match, user_id=user_id)
        player_id, _ = runner_identity(runner)
    if not player_id:
        return JSONResponse({'error': 'unknown runner'}, status_code=404)

    frame = await push_runner_status(
        match_id, player_id, data.get('status'),
        km=data.get('km'),
        elapsed=data.get('elapsedSeconds', data.get('elapsed_seconds')),
        place=data.get('place'),
        performance=data.get('performance'),
    )
    return JSONResponse({'ok': True, 'matchId': match_id, 'playerId': player_id,
                         'frame': frame})


async def friend_match(request):
    """Django -> matcha: register a friend-challenge match (no queue pop).

    POST {match: {id, players: [...], event, ...}} (or the match itself). The
    Django row already carries the full roster; storing it here lets the live
    relay's `resumeMatch` subscribe both runners to `match:<id>`.
    """
    if config.internal_token:
        given = request.headers.get('x-matcha-token') or ''
        if given != config.internal_token:
            return JSONResponse({'error': 'forbidden'}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({'error': 'bad json'}, status_code=400)
    match = data.get('match') if isinstance(data, dict) and isinstance(data.get('match'), dict) else data
    if not isinstance(match, dict) or not match.get('id') or not isinstance(match.get('players'), list):
        return JSONResponse({'error': 'match with id and players required'}, status_code=400)
    doc = await add_friend_match(match)
    logger.info(f'friend-match registered: id={doc.get("id")} '
                f'players={[p.get("id") for p in doc.get("players") or []]}')
    return JSONResponse({'ok': True, 'matchId': doc.get('id')})


pub = redis.Redis(**config.redis_options)


logger.debug({k: v for k, v in config.redis_options.items() if k != "password"})

class QueuePubSubListener(object):
    def __init__(self):
        self.clients = {}
        self.users = {}

        self.channel = 'queue'
        self.pubsub = pub.pubsub(ignore_subscribe_messages=False)
        self.pubsub.subscribe(**{self.channel: self.match_found_handler})
        self.thread = self.pubsub.run_in_thread(sleep_time=0.001)

    def register(self, client, user_id: str):
        if user_id not in self.clients:
            self.clients[user_id] = client
        else:
            logger.error(f'{user_id} already exists in QueuePubSubListener clients list. They should not be allowed to join queue if already searching!!!')

    def unregister(self, user_id: str):
        if user_id in self.clients:
            del self.clients[user_id]
        else:
            logger.error(f'{user_id} never existed in QueuePubSubListener clients list!!!!')

    def match_found_handler(self, message):
        msg = message['data']
        if msg is not None:
            logger.debug(f"(Reader) Queue Message Received: {msg}")
            match = json.loads(msg.decode())

            # notify all players that a match was found for them
            missing_players = []
            for player in match["players"]:
                pid = client_key(player)
                if pid in self.clients:
                    ws = self.clients[pid]
                    # Subscribe the socket to the match channel here, where we provably
                    # hold it: broadcasts of matchResult go to match:<id>, and a socket
                    # that missed this registration receives nothing during the run.
                    MatchMaking.add_session_to_match(ws, match["id"])
                    MatchMaking.handle_match_found(pid, ws, match)
                else:
                    missing_players.append(pid)

            if len(missing_players):
                logger.error(f'Player missing from QueuePubSubListener: {missing_players}')

        # if type(_message) != int:
        #     self.send(_message)

    # def send(self, data):
    #     for user_id, client in list(self.clients.items()):
    #         try:
    #             client.send(data)
    #         except Exception:
    #             del self.clients[user_id]
    #             del self.users[user_id]

    def add_user(self, user: dict):
        self.users[user['id']] = user
    
    def remove_user(self, user_id: str):
        try:
            del self.users[user_id]
        except Exception as e:
            logger.error(e)
            logger.debug(f'Failed to delete user from queue: {self.users}')

class GroupStatusListener(object):
    """B2: fan the worker's held-group status out to the searching sockets.

    The worker publishes `{max, joined, members, athletes[], events, remaining}`
    on the `group_status` channel every scan (poll interval, default 2 s). Each
    member's queue socket gets `{type: 'groupStatus', joined, max, athletes[]}` —
    the exact frame the app's queue controller already parses.
    """

    def __init__(self):
        self.channel = 'group_status'
        self.pubsub = pub.pubsub(ignore_subscribe_messages=False)
        self.pubsub.subscribe(**{self.channel: self.handler})
        self.thread = self.pubsub.run_in_thread(sleep_time=0.001)

    def handler(self, message):
        data = message.get('data')
        if not data:
            return
        try:
            payload = json.loads(data.decode() if isinstance(data, (bytes, bytearray)) else data)
        except Exception as e:
            logger.error(f'groupStatus: unreadable payload {e!r}')
            return
        members = [str(m) for m in payload.get('members') or []]
        if not members:
            return
        frame = {
            'type': 'groupStatus',
            'joined': payload.get('joined', len(members)),
            'max': payload.get('max'),
            'athletes': payload.get('athletes') or [],
            'events': payload.get('events') or [],
            'remaining': payload.get('remaining'),
        }
        for member in members:
            ws = queue_listener.clients.get(member)
            if ws is None:
                continue
            if not send_to_socket(ws, frame):
                logger.debug(f'groupStatus for {member}: socket gone')


class MatchPubSubListener(object):
    def __init__(self):
        self.clients = {}
        self.users = {}
        self.channel = 'match_responses'
        self.pubsub = pub.pubsub(ignore_subscribe_messages=False)
        self.pubsub.subscribe(**{self.channel: self.handler_match_response})
        self.thread = self.pubsub.run_in_thread(sleep_time=0.001)

    def register(self, client, user_id: str):
        if user_id not in self.clients:
            self.clients[user_id] = client
        else:
            logger.error(f'{user_id} already exists in MatchPubSubListener clients list. They should not be allowed to join queue if already searching!!!')

    def unregister(self, user_id: str):
        if user_id in self.clients:
            del self.clients[user_id]
        else:
            logger.error(f'{user_id} never existed in MatchPubSubListener clients list!!!!')

    def handler_match_response(self, message):
        msg = message['data']
        logger.debug(f"Received match response msg: {msg}")
        if msg is not None:
            logger.debug(f"(Reader) Match Response Message Received: {msg}")
            match = json.loads(msg.decode())
            match_id = match['id']

            if 'timedout' in match and match['timedout']:
                responses = [r for r in match['responses'] if r != ""]
                if len(match['players']) == len(responses):
                    # already handled match
                    return
                logger.debug(f"Not all players responded in time. Match cancelled!")
                match['proceeding'] = False
                all_players_responded = True
                asyncio.run(update_match_proceeding(match_id, proceeding=False))

                for player in match['players']:
                    pid = client_key(player)
                    if pid in self.clients:
                        ws = self.clients[pid]
                        MatchMaking.handle_match_status(pid, ws, match)
                return

            all_players_responded = False
            accepted = [r for r in match['responses'] if r == 'ACCEPTED']
            declined = [r for r in match['responses'] if r == 'DECLINED']

            if len(accepted) >= len(match['players']):
                logger.debug(f"All players have ACCEPTED the queue pop.")
                match['proceeding'] = True
                all_players_responded = True
            elif declined:
                # One decline is enough — the field cannot be filled without them, and
                # making the others sit out the 17s timer only holds them on a pop that
                # can never start. Everyone else keeps their place in the queue.
                decliners = [
                    client_key(p) for i, p in enumerate(match['players'])
                    if i < len(match['responses']) and match['responses'][i] == 'DECLINED'
                ]
                logger.debug(f"Match {match_id} declined by {decliners} — cancelling now, "
                             f"{len([r for r in match['responses'] if r == ''])} player(s) still to answer")
                match['proceeding'] = False
                all_players_responded = True
            
            if all_players_responded:
                # send players a message that the match will start
                missing_players = []
                for player in match['players']:
                    pid = client_key(player)
                    if pid in self.clients:
                        ws = self.clients[pid]
                        MatchMaking.handle_match_status(pid, ws, match)
                    else:
                        missing_players.append(pid)

                # Persist the decision we just sent. This used to write proceeding=False
                # unconditionally, even when everyone ACCEPTED — the stored doc then contradicted
                # the matchResponse already delivered, and the next publish (second player's
                # response, timeout sweep) told the app "not proceeding", so it stayed on the pop.
                asyncio.run(update_match_proceeding(match_id, proceeding=bool(match['proceeding'])))

                # Matched players are no longer looking for a game. This used to happen
                # only on socket close, so both players stayed in the pool for the whole
                # run: queue-count kept reporting them and the app kept showing the queue.
                if match['proceeding']:
                    for player in match['players']:
                        pid = client_key(player)
                        # make sure this socket is subscribed to the match channel so
                        # splits/results broadcast to match:<id> actually reach it
                        try:
                            sock = queue_listener.clients.get(pid)
                            if sock is not None:
                                MatchMaking.add_session_to_match(sock, match_id)
                                logger.debug(f'subscribed {pid} to match:{match_id} broadcasts')
                            else:
                                logger.debug(f'{pid} has no queue socket left; match-found already subscribed it')
                        except Exception as e:
                            logger.error(f'failed to subscribe {pid} to match {match_id}: {e}')
                        try:
                            asyncio.run(del_user(pid))
                            logger.debug(f'removed {pid} from the queue pool (match {match_id} proceeding)')
                        except Exception as e:
                            logger.error(f'failed to drop {pid} from queue pool: {e}')
                        try:
                            queue_listener.remove_user(pid)
                        except Exception:
                            pass
                        try:
                            asyncio.run(_remove_user_queue(pid))
                        except Exception:
                            pass
                        # B7 seed: everyone who accepted is in the race, on the grid.
                        try:
                            asyncio.run(record_runner_status(
                                match_id, str(player.get('id')),
                                {'status': 'ready', 'km': 0, 'elapsedSeconds': 0}))
                        except Exception as e:
                            logger.debug(f'could not seed ready status for {pid}: {e}')

                if len(missing_players):
                    logger.error(f'Player missing from MatchPubSubListener: {missing_players}')

        else:
            logger.error("Message is None!")
        # if type(_message) != int:
        #     self.send(_message)

    # def send(self, data):
    #     for client in self.clients:
    #         try:
    #             client.send(data)
    #         except Exception:
    #             self.clients.remove(client)

    def add_user(self, user: dict):
        self.users[user['id']] = user
    
    def remove_user(self, user_id: str):
        del self.users[user_id]
    


queue_listener = QueuePubSubListener()
group_listener = GroupStatusListener()
match_listener = MatchPubSubListener()

match_making_sessions = {'match-making': []}

# Which match(es) a socket is subscribed to: id(ws) -> {match_id}. A socket that
# disappears mid-race is reported as `dropped` to the rest of its field (B4).
MATCH_SESSIONS = {}

class MatchMaking(WebSocketEndpoint):

    # Per-connection state lives on the INSTANCE (set in on_connect). These used to be class
    # attributes, i.e. shared by every socket: one socket closing ran on_disconnect with the
    # other socket's userDict and wiped a player who was still queued (queue emptied ~seconds
    # after joining, with "Cannot call send once a close message has been sent" in the log).
    is_alive = True
    received_pong = False
    userDict = {}
    ticker_task = None

    def get_params(self, websocket: WebSocket) -> dict:
        params_raw = websocket.get("query_string", b"").decode("utf-8")
        if '=' in params_raw:
            return {
                param.split("=")[0]: param.split("=")[1] for param in params_raw.split("&")
            }
        return {}

    async def on_connect(self, websocket: WebSocket):
        params = self.get_params(websocket)
        app = self.scope.get("app", None)
        self.channel_name = "match-making" # self.get_params(websocket).get('username', 'default_name')

        # uvicorn's loop, for the pubsub threads to send frames on.
        global MAIN_LOOP
        MAIN_LOOP = asyncio.get_running_loop()

        # Instance state: never share queue membership between sockets.
        self.is_alive = True
        self.received_pong = False
        self.userDict = {}
        self.ticker_task = None

        await websocket.accept()

        if self.channel_name in match_making_sessions:
            match_making_sessions[self.channel_name].append(websocket)
        else:
            match_making_sessions[self.channel_name] = [websocket]

    async def on_disconnect(self, websocket: WebSocket, close_code: int):
        user_id = None
        if self.userDict:
            try:
                user_id = self.userDict['id']
                logger.debug(
                    f"Removing session {self.userDict['player']['fullName']} from queue."
                )
            except:
                pass

        logger.info(f'ws disconnect: close_code={close_code} user={user_id} '
                    f'in_queue={bool(user_id)} sock={id(websocket)}')

        self.is_alive = False
        if self.ticker_task:
            self.ticker_task.cancel()
        _WS_SEND_LOCKS.pop(id(websocket), None)

        if user_id:
            # A stale socket for this user must not evict the current one. The bot workflow
            # "Clear bots" then "Add bot" reuses the same user ids, and the old socket's disconnect
            # lands AFTER the new join — it used to delete the fresh doc/pool entry, so the bot
            # reported "queued" while matcha's queue was empty. Same race exists for a phone that
            # reconnects and rejoins before its old socket's close is processed.
            owner = queue_listener.clients.get(user_id)
            if owner is not None and owner is not websocket:
                logger.info(f'ws disconnect: user {user_id} has a newer live socket — '
                            f'leaving their queue entry alone')
                await websocket.close(code=1008)
                return

            try:
                await del_user(user_id)
            except Exception as e:
                logger.debug(e)

            try:
                queue_listener.unregister(user_id)
                queue_listener.remove_user(user_id)
            except Exception as e:
                pass

            try:
                # Same stale-socket guard as the queue above. A reconnect (phone or the
                # bots' clear+re-add) registers the NEW ws, then the old socket's close
                # unregistered it — the next pop's cancel/result fan-out then found no
                # client for that user ("Player missing from MatchPubSubListener") and
                # the phone sat on the pop with nothing coming.
                match_owner = match_listener.clients.get(user_id)
                if match_owner is None or match_owner is websocket:
                    match_listener.unregister(user_id)
                    match_listener.remove_user(user_id)
                else:
                    logger.info(f'ws disconnect: user {user_id} has a newer match socket — '
                                f'keeping it registered')
            except Exception as e:
                pass

            await _remove_user_queue(user_id)

            # If this socket was in a live match and the runner was not already
            # finished/dnf'd, the rest of the field must see them as `dropped` (B4).
            await _drop_from_matches(websocket, user_id)

            await self.broadcast_json_async(
                self.channel_name,
                {"type": "updateQueue", "action": "REMOVE", "user": self.userDict}
            )
        await websocket.close(code=1008)

    async def on_receive(self, ws, data):
        # logger.debug(f"Received ws msg with data {data}.")
        data = json.loads(data)

        if data['type'] == 'pong':
            # logger.debug('Received PONG')
            self.received_pong = True
            return
        
        if data['type'] == 'joinQueue':
            await self.handle_join_queue(ws, data)
            return
        
        if data['type'] == 'leaveQueue':
            await self.handle_leave_queue(ws, data)
            return

        if data['type'] == 'resumeMatch':
            await self.handle_resume_match(ws, data)
            return

        user = await aget_user(str(data['userId']))
        # logger.debug(f"Fetched user: {user}")

        if data['type'] == 'matchResponse':
            await self.handle_match_response(ws, data)
        elif data['type'] == 'matchResult':
            await self.handle_match_result(ws, data)
        elif data['type'] == 'updateQueue':
            if data['action'] == 'ADD':
                # notify about a new person joining queue
                await self.broadcast_json_async(
                    self.channel_name,
                    {"type": "updateQueue", "action": "ADD", "user": user}
                )
            elif data['action'] == 'REMOVE':
                 # notify about a new person joining queue
                await self.broadcast_json_async(
                    self.channel_name,
                    {"type": "updateQueue", "action": "REMOVE", "user": data['user']}
                )

    async def tick(self, ws: WebSocket) -> None:
        # counter = 0
        while self.is_alive:
            try:
                # Reset before each ping: leaving it True meant a dead socket was never
                # detected after the first pong.
                self.received_pong = False
                await asyncio.wait_for(_send_ws_async(ws, {"type": 'ping'}), HEART_BEAT_INTERVAL)
                # await asyncio.wait_for(self.received_pong(), HEART_BEAT_INTERVAL)

                counter = 0
                while not self.received_pong and counter < 5:
                    counter += 1
                    await asyncio.sleep(1)
                if not self.received_pong:
                    logger.info(f'WAITING FOR PONG TIMED OUT: user={self.userDict.get("id")}')
                    raise exceptions.TimeoutError()
                # logger.debug(f"RECEIVED MSG: {msg}")
            except Exception as e:
                tracebac = traceback.format_exc()
                self.is_alive = False
                logger.info(f'CLOSING WS, didn\'t receive pong: {e}\n{tracebac}')
                await self.on_disconnect(ws, 1008)
                return
            await asyncio.sleep(3)

    @staticmethod
    def add_session_to_match(ws: WebSocket, match_id: str):
        match_key = f'match:{match_id}'
        sessions = match_making_sessions.setdefault(match_key, [])
        if ws not in sessions:
            sessions.append(ws)
        # Remember it for the dropped push: a socket that dies mid-race is
        # reported to the rest of its field (B4).
        MATCH_SESSIONS.setdefault(id(ws), set()).add(str(match_id))

    @staticmethod
    async def broadcast_json_async(channel: str, json_payload: dict,
                                   init_ws=None):
        """Send a frame from an async handler (the loop owns the sockets there)."""
        for ws in list(match_making_sessions.get(channel, [])):
            if ws is init_ws:
                continue
            try:
                await _send_ws_async(ws, json_payload)
            except Exception as e:
                logger.debug(e)
                try:
                    match_making_sessions[channel].remove(ws)
                except ValueError:
                    pass

    @staticmethod
    def broadcast_json(channel: str, json: dict, init_ws=None):
        """Sync-safe broadcast: hands the send to MAIN_LOOP, never a private loop.

        Callers from listener threads / sync_to_async workers block until the
        frames are written; a call already on MAIN_LOOP schedules a task.
        """
        logger.debug(f'Received data for channel {channel} to broadcast: {json}')
        if channel.startswith('match:'):
            # how many live sockets this broadcast can actually reach — 0 or 1 here
            # means a player's phone is never going to see the pin move
            logger.debug(
                f'broadcast {json.get("type")} -> {channel} has '
                f'{len(match_making_sessions.get(channel, []))} socket(s)'
            )
        if channel not in match_making_sessions:
            return
        coro = MatchMaking.broadcast_json_async(channel, json, init_ws=init_ws)
        try:
            loop = MAIN_LOOP
            if _on_main_loop():
                asyncio.ensure_future(coro)
            elif loop is not None and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                fut.result(timeout=5)
            else:
                asyncio.run(coro)
        except Exception as e:
            logger.debug(f'broadcast_json failed: {e!r}')



    @staticmethod
    def handle_match_found(user_id: str, ws: WebSocket, match: dict):
        if not send_to_socket(ws, {'type': 'matchFound', 'match': match}):
            logger.error("Tried to send a match found response but Websocket is closed. Have we not removed a ws from queue?")
        user_dict = asyncio.run(aget_user(user_id))

        # subscribe to match listener
        match_listener.register(ws, user_id)
        match_listener.add_user(user_dict)


    @staticmethod
    def handle_match_status(user_id: str, ws: WebSocket, match: dict):
        user = asyncio.run(aget_user(user_id))

        # Who loses their queue place when a pop is cancelled?
        #  * Timed out (nobody accepted in time): not answering is a no, so anyone who did
        #    not ACCEPT is dropped — they let the window run out and keeping them in the pool
        #    pairs a player who never looks at their phone.
        #  * Declined (another player said no): the pop is void for everyone, so ONLY the
        #    decliner loses their place. Someone who was still deciding (responses[i] == '')
        #    did nothing wrong and must go straight back to searching — kicking them meant
        #    every decline-bot test silently dumped the real player out of the queue.
        # A player who DID accept always keeps their place.
        kicked = False
        index = None
        if not match['proceeding']:
            # Look the player up by USER id (client_key), not `player['id']` — those are
            # different sequences, so the old lookup always missed and the assert killed
            # the fan-out loop before the remaining players were told anything. Cancelled
            # matches then looked exactly like a dead socket to everyone involved.
            for i, player in enumerate(match['players']):
                if client_key(player) == user_id:
                    index = i
                    break

            if index is None:
                logger.error(f'cancel frame for user {user_id} but they are not in match '
                             f'{match.get("id")} (players: {[client_key(p) for p in match["players"]]})')
                return

            my_response = match['responses'][index]
            if match.get('timedout'):
                kicked = my_response != 'ACCEPTED'
            else:
                kicked = my_response == 'DECLINED'

        send_to_socket(ws, {
            'type': 'matchResponse',
            'proceeding': match['proceeding'],
            'timedout': match['timedout'] if 'timedout' in match else False,
            # Per socket: whether THIS player still has a queue place. Without it the
            # app shows "still searching" for someone the server has already dropped.
            'kicked': kicked,
            'match': match
        })

        if match['proceeding']:
            # remove them from queue
            logger.debug(f"Match starting - remove player {user_id} from queue")
            queue_listener.unregister(user_id)
            queue_listener.remove_user(user_id)
            # match_listener.unregister(user_id)
            # match_listener.remove_user(user_id)

            asyncio.run(
                del_user(user_id))

            MatchMaking.broadcast_json('match-making',
                                    {"type": "updateQueue", "action": "REMOVE", "user": user})

            MatchMaking.add_session_to_match(ws, match['id'])
        else:
            # `kicked` / `index` were resolved above, before the frame went out.
            if kicked:
                queue_listener.unregister(user_id)
                queue_listener.remove_user(user_id)

                asyncio.run(
                    del_user(user_id))
                
                MatchMaking.broadcast_json('match-making', {
                    'type': 'updateQueue',
                    'action': 'REMOVE',
                    "user": {
                        **user
                    }
                })

            else:
                # TODO: add them back into queue
                asyncio.run(_put_user_queue(user_id, user['ordinal'], user['queueStart']))

            match_listener.unregister(user_id)
            match_listener.remove_user(user_id)

    async def handle_leave_queue(self, ws, data):
        logger.debug('Removing user from queue')
        user_id = str(data["userId"])
        logger.debug(f"Removing user from queue: {data}.")
        if not user_id:
            await ws.close(code=1008)

        # Only the socket that currently owns the queue slot may remove the user. A stopped bot
        # (or a phone that reconnected) can deliver leaveQueue late, after the same user has
        # already rejoined on a new socket — that used to delete the fresh queue entry.
        owner = queue_listener.clients.get(user_id)
        if owner is not None and owner is not ws:
            logger.info(f'leaveQueue for user {user_id} arrived on a stale socket — ignoring')
            return

        user = await aget_user(user_id)
        print("found user to remove: ", user)

        queue_listener.remove_user(user_id)
        queue_listener.unregister(user_id)

        if not user:
            return
        

        # logger.debug(f"Registered user into queue: {user}")

        # was missing `await`, so the REMOVE broadcast never actually went out
        await self.broadcast_json_async('match-making', {
                'type': 'updateQueue',
                'action': 'REMOVE',
                'user': {
                **user
                }
            }
        )

        await _remove_user_queue(user_id)

        await del_user(user_id)

        

    async def handle_resume_match(self, ws, data):
        """Re-attach a reconnected socket to a match already under way.

        iOS suspends the app in the background: heartbeat pings go unanswered,
        matcha closes the socket (1008) and `_drop_from_matches` tells the field
        this runner is `dropped`. The app then opens a new socket — without this
        the runner stays dropped, is never subscribed to `match:<id>` and their
        progress frames reach nobody. Idempotent: the same socket may resume
        repeatedly (the client re-sends on every reconnect and foreground).
        """
        user_id = str(data.get('userId') or '')
        match_id = str(data.get('matchId') or '')
        if not user_id or not match_id:
            return
        match = await get_match(match_id)
        if not match:
            logger.info(f'resumeMatch: no match {match_id} for user {user_id}')
            await _send_ws_async(ws, {'type': 'resumeMatch', 'ok': False,
                                      'error': 'no_match', 'matchId': match_id})
            return
        runner = runner_for_match(match, user_id=user_id)
        if not runner:
            logger.info(f'resumeMatch: user {user_id} not in match {match_id}')
            await _send_ws_async(ws, {'type': 'resumeMatch', 'ok': False,
                                      'error': 'not_in_match', 'matchId': match_id})
            return

        # Own the socket like a fresh joiner so its disconnect is handled the
        # same way (dropped push, queue cleanup) and matcha heartbeats it again.
        # Keep the rich userDict a queue socket already carries (the on_disconnect
        # REMOVE broadcast uses it); only fill a bare id for a fresh socket.
        if not self.userDict or not self.userDict.get('id'):
            self.userDict = {'id': user_id}
        MatchMaking.add_session_to_match(ws, match_id)
        try:
            # This socket is now the user's match socket — replace any stale
            # registration so match pushes reach the live connection. The old
            # socket's on_disconnect guards against unregistering the new one.
            owner = match_listener.clients.get(user_id)
            if owner is not ws:
                if owner is not None:
                    match_listener.unregister(user_id)
                match_listener.register(ws, user_id)
            match_listener.add_user({'id': user_id})
        except Exception as e:
            logger.debug(f'resumeMatch: listener register failed: {e!r}')
        if not self.ticker_task or self.ticker_task.done():
            self.is_alive = True
            self.ticker_task = asyncio.create_task(self.tick(ws))

        player_id, _ = runner_identity(runner)
        statuses = await get_match_statuses(match_id)
        last = statuses.get(player_id) or {}
        current = normalize_status(last.get('status'))
        recovered = False
        if current == 'dropped':
            # They did not leave the race — they lost the socket. Put them back
            # in it at the progress they had reached (progress-only frame).
            await push_runner_status(
                match_id, player_id, 'racing',
                km=last.get('km'), elapsed=last.get('elapsedSeconds'),
                place=last.get('place'),
            )
            recovered = True
        logger.info(f'resumeMatch: user={user_id} match={match_id} '
                    f'player={player_id} recovered={recovered}')
        try:
            await _send_ws_async(ws, {
                'type': 'resumeMatch',
                'ok': True,
                'matchId': int(match_id) if match_id.isdigit() else match_id,
                'playerId': player_id,
                'status': 'racing' if recovered else last.get('status'),
                'recovered': recovered,
            })
        except Exception as e:
            logger.debug(f'resumeMatch ack failed: {e!r}')

    async def handle_join_queue(self, ws, data):
        block = _queue_blocked_state()
        if block.get("blocked"):
            await _send_ws_async(ws, {
                "type": "queueBlocked",
                "blocked": True,
                "reason": block.get("reason") or "",
                "queued": False,
            })
            return
        self.userDict = data['user']
        logger.debug(self.userDict)
        user_id = str(self.userDict["id"])
        self.userDict["id"] = user_id
        player = self.userDict["player"]
        ordinal = float(player["ordinal"])
        events = self.userDict["events"]
        # B1: the race format the runner picked (2 = 1v1, 6 = 6-way). Optional —
        # an older client sends nothing and gets the configured default (6).
        field_size = self.userDict.get("fieldSize")

        # logger.debug(f"Rating for {user_id} is {ordinal}.")
        if not user_id:
            await ws.close(code=1008)
        user = await aget_user(user_id)
        # Add user to databaase as guest if not yet registered (and refresh records written
        # before playerId was stored — the queue key is a user id, Django needs the player id)
        if not user or 'playerId' not in user:
            user = await add_user(self.userDict)
        else:
            # A returning runner keeps their Redis doc, but the format they are
            # queueing for NOW is what the worker must honour — rewrite fieldSize
            # (and the avatar, if the app sent one this time) on every join.
            await update_queue_prefs(
                user_id, ordinal, field_size=field_size,
                avatar=player.get('avatar'),
                route=self.userDict.get('route'),
            )
            user = await aget_user(user_id) or user
        
        await _put_user_queue(user_id, ordinal)
        queue_listener.add_user(user)
        # register to queue listener
        queue_listener.register(ws, user_id)

        # logger.debug(f"Registered user into queue: {user}")

        await sync_to_async(self.broadcast_json)('match-making', {
                'type': 'updateQueue',
                'action': 'ADD',
                'user': {**user}
            }
        )

        # check to make sure connection is alive
        self.ticker_task = asyncio.create_task(self.tick(ws))

    async def handle_match_response(self, ws: WebSocket, data: dict):
        user_id = str(data['userId'])
        match_id = data['matchId']
        response = data['response']

        match = await get_match(match_id)
        if not match:
            logger.error(f"match_response for unknown match {match_id} (user {user_id})")
            return

        # Resolve the sender's slot by USER id (`client_key`). Never compare the raw
        # `player['id']` in the same pass: player ids and user ids are separate
        # sequences, so in a 6-player match user 6 also looked like "player 6" (a
        # different player in the same match) and the answer was written into the wrong
        # slot — one runner's ACCEPTED vanished, so `proceeding` never became true.
        index = None
        for i, player in enumerate(match['players']):
            if client_key(player) == user_id:
                index = i
                break
        if index is None:
            # Legacy payload without `userId`: only trust the player id when exactly one
            # player in the match carries it.
            candidates = [i for i, p in enumerate(match['players'])
                          if str(p.get('id')) == user_id]
            if len(candidates) == 1:
                index = candidates[0]

        if index is None:
            logger.error(f"match_response from user {user_id} but they are not in match "
                         f"{match_id} (players: {[client_key(p) for p in match.get('players', [])]})")
            return

        await insert_match_response(match_id, user_id, response, index)

        # Re-read so the published doc carries EVERY response. Publishing this handler's own
        # local copy meant each player's publish showed only their own answer, so the
        # listener could never see "all players responded" and the queue pop never proceeded.
        match = await get_match(match_id) or match
        match['responses'][index] = response

        logger.debug(
            f"handle_match_response, match: {match_id} user: {user_id} response: {response}."
        )
        pub = aioredis.from_url(f"{config.redis_url}", decode_responses=True)
        await pub.publish("match_responses", json.dumps(match))
        await pub.close()

    async def handle_match_result(self, ws: WebSocket, result: dict):
        logger.debug("Received match result")
        # {
        #   'type': 'matchResult',
        #   'playerId': `${userID.value}`,
        #   'match': 242,
        #    'playerResult': {
        #        'season': '2024-25',
        #        'player': `${userID.value}`,
        #        'place': 2,
        #        'performance': "180.0",
        #        'formattedPerformance': "3:00.00",
        #        'disqualification': '',
        #        'progress': {'km': 3.2, 'elapsedSeconds': 600, 'status': 'racing'},
        #     }
        # }
        try:
            match_id = str(result.get('matchId') or result.get('match') or '')
            frame = dict(result)
            if match_id:
                frame['matchId'] = result.get('matchId', match_id)
            player_result = dict(frame.get('playerResult') or {})
            progress = dict(player_result.get('progress') or {})

            match = await get_match(match_id) if match_id else None
            # A relay frame's `userId` is the PLAYER id (the app sends `result.player`),
            # while an older/bot frame may carry the USER id. Try both.
            runner = runner_for_match(
                match,
                player_id=player_result.get('player') or frame.get('userId'),
                user_id=frame.get('userId'),
            )
            player_id, user_id = runner_identity(runner)

            if runner:
                # B8: avatar / ordinal / name ride the relayed frame so live rows and
                # map pins don't need the roster to have hydrated.
                if not player_result.get('avatar') and runner.get('avatar'):
                    player_result['avatar'] = runner['avatar']
                if not player_result.get('ordinal') and runner.get('ordinal') is not None:
                    player_result['ordinal'] = runner['ordinal']
                if not player_result.get('name'):
                    name = _full_name(runner)
                    if name:
                        player_result['name'] = name
                # B4: the runner's own frame is authoritative for their status.
                status = normalize_status(progress.get('status') or player_result.get('status'))
                if status is None and (progress or player_result.get('performance')):
                    status = 'racing'
                if status:
                    progress['status'] = status
                    player_result['status'] = status
            else:
                # Unknown runner (match doc gone): still normalise what was sent so
                # the other clients see a status they understand.
                status = normalize_status(progress.get('status') or player_result.get('status'))
                if status:
                    progress['status'] = status

            if progress:
                player_result['progress'] = progress
            frame['playerResult'] = player_result

            if player_id:
                tick = {
                    'status': progress.get('status') or player_result.get('status') or 'racing',
                    'km': progress.get('km'),
                    'elapsedSeconds': progress.get('elapsedSeconds'),
                    'place': progress.get('place') or player_result.get('place'),
                    'performance': player_result.get('performance'),
                }
                await record_runner_status(match_id, player_id, tick)
                # B5: throttled progress snapshot to Django (background, non-blocking).
                _report_progress(match_id, player_id, user_id, tick)

            await self.broadcast_json_async(f'match:{match_id}', frame)
        except Exception as e:
            logger.debug(f'Got error: {e}')
            logger.debug(f'Received result: {result}')




# async def queue(websocket):
#         user = str(websocket.query_params["user"])
#         logger.debug(user)
#         userDict = json.loads(user)
#         logger.debug(userDict)
#         user_id = str(userDict["id"])
#         player = userDict["player"]
#         ordinal = player["ordinal"]
#         ordinal = float(ordinal)
#         logger.debug(f"Rating for {user_id} is {ordinal}.")
#         if not user_id:
#             await websocket.close(code=1008)

#         user = await aget_user(user_id)

#         # Add user to databaase as guest if not yet registered
#         if not user:
#             user = await add_user(userDict)
#         else:
#             logger.debug(f"Updating ordinal {ordinal} for {user_id}.")
#             await update_ordinal(user_id, ordinal)
        
#         await websocket.accept()

#         logger.debug(f"Adding {user} to the queue.")

#         # Add user to the queue
#         search_match_task = asyncio.create_task(search_match(user))
        
#         async def check_queue_status(func):
#             is_alive = await func
#             if not is_alive:
#                 print(f"connection no longer alive, removing {user} from queue")
#                 # we cancel if we find the connection has been disconnected
#                 search_match_task.cancel()
#                 await del_user(user_id)
#                 await websocket.close()
#             return is_alive
            
            
#         async def check_queue_status_again():
#             try:
#                 await asyncio.sleep(3)
#                 check_ws_alive_task = asyncio.create_task(is_websocket_active(websocket))
#                 is_alive = await check_queue_status(check_ws_alive_task)
#                 return is_alive
#             except CancelledError:
#                 print("Is alive check cancelled probably found match!")
#                 return False

#         async def aa():
#             while not search_match_task.done():
#                 is_alive = await check_queue_status_again()
#                 if not is_alive:
#                     break
                
#             print("not search_match_task.done()", not search_match_task.done())
#             if not is_alive and not search_match_task.done():
#                 return None
#             return search_match_task.result()

        
#         aaa = asyncio.create_task(aa())

#         def found_match(task):
#             print("found match, cancel is_alive check")
#             aaa.cancel()
#         search_match_task.add_done_callback(found_match)

#         match = await aaa

#         if not match:
#             print("is_alive is false")
#             return


#         logger.debug(f"Got a match response: {match}.")
#         # Return room  id to user when match is found
#         match_response = {"type": "matchFound", "match": match}
#         logger.debug(f"Got a match response: {match_response}.")
#         await websocket.send_json(match_response)

#         # create the match in sql
        

#         # now listen for match responses
#         # await for response to accepting the match
#         match = await match_responses(match['id'], user_id)
#         # logger.debug(f"{match}.")

#         match_response = {
#             'type': 'matchResponse',
#             'proceeding': match['proceeding'],
#             'match': match
#         }
#         if match['proceeding']:
#             logger.debug(f"Match is proceeding: {match_response}.")
#         else:
#             logger.debug(f"Match will not be proceeding: {match_response}.")
            
#         await websocket.send_json(match_response)
#         await del_user(user_id)
#         await websocket.close()


def startup():
    logger.info("Fueled up and ready to roll out!")


def health(request):
    """Lightweight liveness probe for the container HEALTHCHECK (no auth, no Redis
    round-trip so it still answers while Redis is restarting)."""
    return JSONResponse({"status": "ok"})


if config.environment == "debug":
    allowed_hosts=['127.0.0.1:8002', '172.23.109.48:8002', '192.168.0.38:8002']
else:
    allowed_hosts=['*']

middleware = [
    Middleware(
        TrustedHostMiddleware,
        allowed_hosts=allowed_hosts,
    ),
]
# TLS is terminated by the proxy/edge in front of matcha; blind HTTP->HTTPS
# redirects break the internal http://matcha:8002 and ws://matcha:8002 calls
# (Django -> matcha, worker -> matcha, the app's matchmaking socket). Opt in only
# when matcha itself is the public TLS terminator.
if os.getenv("MATCHA_HTTPS_REDIRECT", "0") == "1":
    middleware.append(Middleware(HTTPSRedirectMiddleware))

routes = [
    Route("/queue-data/", queue_data, methods=["GET"]),
    Route("/queue-count/", get_queue_count, methods=["GET"]),
    Route("/match-config/", match_config, methods=["GET"]),
    Route("/strict-rank/", strict_rank, methods=["GET", "POST"]),
    Route("/queue-blocked/", queue_blocked, methods=["GET", "POST"]),
    Route("/queue/kick/", queue_kick, methods=["POST"]),
    Route("/worker-status/", worker_status, methods=["GET"]),
    Route("/match-event/", match_event, methods=["POST"]),
    Route("/friend-match/", friend_match, methods=["POST"]),
    Route("/health", health, methods=["GET"]),
    WebSocketRoute("/match-making/", MatchMaking),
]

if config.environment == "debug":
    routes.append(Mount("/", app=StaticFiles(directory="static"), name="static"))

app = Starlette(debug=(config.environment == "debug"), routes=routes, on_startup=[startup])
