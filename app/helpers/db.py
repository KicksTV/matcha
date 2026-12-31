import logging
import json
import time

from redis import asyncio as aioredis, Redis
from redis.commands.search.query import Query

from app.helpers.config import config, normalize_field_size

logger = logging.getLogger("matcha")

r = Redis(**config.redis_options)

# sync funcs

def get_all_users() -> dict:
    results = r.ft().search(Query("*"))
    return results.docs

def get_user_count() -> dict:
    results = r.ft().search(Query("*").paging(0, 0)).total
    return results

def get_user(user_id: str) -> dict:
    user = r.json().get(f'user:{user_id}')
    if user:
        return user
    else:
        return None
    
# async funcs

async def update_ordinal(user_id: str, ordinal: float):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    await conn.json().set(f'user:{user_id}', ".ordinal", ordinal)
    await conn.aclose()

async def update_games_played(user_id: str):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    await conn.json().numincrby(f'user:{user_id}', ".games_played", 1)
    await conn.aclose()

async def add_user(userDict: dict) -> dict:
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    user_id = str(userDict['id'])
    player = userDict.get('player') or {}
    user = {
        "id": user_id,
        # Django needs the PLAYER id to build the match: the queue key above is the USER pk,
        # and the two are different sequences. Without this, Match.init() (which looks up
        # PlayerRank by player_id) attached the wrong players to the match.
        "playerId": str(player.get('id')),
        "username": userDict.get('username'),
        "firstName": player.get('firstName'),
        "lastName": player.get('lastName'),
        "gender": player.get('gender'),
        "dob": player.get('dob'),
        "rank": player.get('rank'),
        "ordinal": player.get('ordinal'),
        "events": userDict['events'],
        "queueStart": time.time(),
        # Race format the runner picked: 2 = 1v1, 6 = 6-way (clamped into the
        # configured range). The worker only ever groups runners with the same cap,
        # so this must persist on the doc — the join frame is not re-read later.
        "fieldSize": normalize_field_size(userDict.get('fieldSize')),
        # B11: the tile/avatar can be drawn from the queue doc itself (groupStatus).
        "avatar": player.get('avatar'),
        # The route the runner picked for this race. Django's Match.init() reads
        # player['route'] to stamp SeasonResult.route_id — without it Match
        # history has no route map or playback for the race.
        "route": userDict.get('route'),
    }
    # Whatever the app sent of the season-rank shape rides along so a groupStatus
    # roster renders like Django's PlayerRank payload (mu/sigma/season/inPlacements).
    for key in ('mu', 'sigma', 'season', 'inPlacements', 'elo'):
        if key in player:
            user[key] = player[key]
    # logger.debug(f"Adding {user} to database")
    await conn.json().set(f'user:{user_id}', "$", user)
    await conn.aclose()
    return user


async def update_queue_prefs(user_id: str, ordinal: float, field_size=None, avatar=None,
                             route=None):
    """Refresh the per-join fields of an existing queue doc.

    A returning runner keeps their doc (`add_user` is skipped) — but the format they
    are queueing for NOW is what the worker must honour, so fieldSize is rewritten on
    every join. Avatar is only touched when the client actually sent one.

    Route is always rewritten too: a runner can pick a different route between
    races (or clear it), and the stale doc value would otherwise be stamped on the
    next SeasonResult.
    """
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    try:
        await conn.json().set(f'user:{user_id}', ".ordinal", ordinal)
        if field_size is not None:
            await conn.json().set(f'user:{user_id}', ".fieldSize",
                                  normalize_field_size(field_size))
        if avatar:
            await conn.json().set(f'user:{user_id}', ".avatar", avatar)
        await conn.json().set(f'user:{user_id}', ".route", route)
    finally:
        await conn.aclose()

async def del_user(user_id: str):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    user = await conn.json().delete(f'user:{user_id}')
    await conn.aclose()

async def aget_user(user_id: str) -> dict:
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    user = await conn.json().get(f'user:{user_id}')
    await conn.aclose()
    if user:
        return user
    else:
        return None
    
async def add_match(match: dict):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    # set the time when queue popped
    match.update({
        'status': 'STARTING',
        'proceeding': False,
        'timedout': False,
        'responses': ['' for i in range(len(match['players']))],
    })
    # logger.debug(f"Adding match {match} to database.")
    match_id = match["id"]
    await conn.json().set(f'match:{match_id}', "$", match)
    await conn.aclose()
    return match

async def get_match(match_id: str):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    match = await conn.json().get(f'match:{match_id}')
    await conn.aclose()
    if match:
        return match
    else:
        return None

async def insert_match_response(match_id: str, user_id: str, response: str, index: int):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    await conn.json().set(f'match:{match_id}', f"$.responses[{index}]", response)
    await conn.aclose()

async def update_match_response(match_id: str, user_id: str, response: str):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    await conn.json().arrappend(f'match:{match_id}', "$.responses", response)
    await conn.aclose()

async def update_match_proceeding(match_id: str, proceeding: bool):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    await conn.json().set(f'match:{match_id}', "$.proceeding", proceeding)
    await conn.aclose()

def _now():
    return time.time()


async def record_runner_status(match_id, player_id, payload: dict) -> dict:
    """Remember the latest live state of one runner in one match (B4/B5).

    A Redis hash per match: field = the PLAYER id (the key every relay frame and
    season result already uses), value = a JSON blob `{status, km, elapsedSeconds,
    place?, performance?, updatedAt}`. The hash lives as long as a race could
    reasonably last, so matcha can answer "is this runner already finished?"
    when a socket disappears or Django sends a late event.
    """
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    doc = {k: v for k, v in (payload or {}).items() if v is not None}
    doc['playerId'] = str(player_id)
    doc['updatedAt'] = doc.get('updatedAt') or _now()
    try:
        await conn.hset(f'match_status:{match_id}', str(player_id), json.dumps(doc))
        await conn.expire(f'match_status:{match_id}', 6 * 60 * 60)
    finally:
        await conn.aclose()
    return doc


async def get_match_statuses(match_id) -> dict:
    """Every runner status recorded for a match, keyed by player id."""
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    try:
        raw = await conn.hgetall(f'match_status:{match_id}') or {}
    finally:
        await conn.aclose()
    out = {}
    for key, value in raw.items():
        k = key.decode() if isinstance(key, (bytes, bytearray)) else str(key)
        v = value.decode() if isinstance(value, (bytes, bytearray)) else value
        try:
            out[k] = json.loads(v)
        except (TypeError, ValueError):
            continue
    return out


async def del_match_status(match_id):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    try:
        await conn.delete(f'match_status:{match_id}')
    finally:
        await conn.aclose()


async def get_match_responses(match_id: str):
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    match = await conn.json().get(f'match:{match_id}')
    await conn.aclose()
    if match:
        return match
    else:
        return None

async def add_friend_match(match: dict):
    """Store a Django-created friend race so `resumeMatch` can find it.

    Friend challenges skip the queue pop, so there is no worker `publish_match`
    to put the match in Redis. The row is already agreed (both runners accepted)
    — mark it proceeding with every slot ACCEPTED so nothing treats it as a pop
    still waiting for answers.
    """
    conn = await aioredis.from_url(f"{config.redis_url}", encoding="utf-8")
    doc = dict(match or {})
    players = doc.get('players') or []
    doc['status'] = doc.get('status') or 'STARTING'
    doc['proceeding'] = True
    doc['timedout'] = False
    doc['responses'] = ['ACCEPTED' for _ in players]
    match_id = doc.get("id")
    await conn.json().set(f'match:{match_id}', "$", doc)
    await conn.aclose()
    return doc
