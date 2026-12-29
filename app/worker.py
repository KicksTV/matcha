import asyncio
import json
import logging
import requests
import time
import signal
import secrets
import sys
import redis
import random

from typing import Optional

from threading import Timer

from app.helpers.db import add_match, get_match, aget_user, get_user
from app.helpers.config import config, normalize_field_size

logger = logging.getLogger("matcha_worker")
logger.setLevel(logging.DEBUG)
ch = logging.StreamHandler()
ch.setLevel(logging.DEBUG)
logger.addHandler(ch)

# Redis /1 is used for matchmaking pool
# Redis /2 is used to put matches found

matchmaking_pool = redis.Redis(**config.redis_options)
pub = redis.Redis(**config.redis_options)


def _as_str(pid) -> str:
    """Redis hands back bytes; the JSON user blobs are keyed by str."""
    if isinstance(pid, (bytes, bytearray)):
        return pid.decode('utf-8')
    return str(pid)


def publish_match(player_ids: list, event: str, field_size: Optional[int] = None):
    logger.debug(f"Publishing match for {len(player_ids)} players "
                 f"(field size {field_size}): {player_ids}")

    # create match sql record
    match_data = {
        'players': [asyncio.run(aget_user(_as_str(pid))) for pid in player_ids],
        'status': 'STARTING',
        'event': event,
        'createdOn': time.time()
    }
    # logger.debug(json.dumps(match_data))
    try:
        # logger.debug(config.baseUrl)
        resp = requests.post(
            f'{config.baseUrl}/api/matches/init-match/', data=json.dumps(match_data), headers={'Content-Type': 'application/json', 'Authorization': f'Token {config.django_auth_token}', 'X-Forwarded-Proto': 'https'}, timeout=5)
        
        if resp and resp.ok:
            match_data = resp.json()
            match = asyncio.run(add_match(match_data))
            logger.debug(f"Created match: {match}")
            pub.publish("queue", json.dumps(match_data))

            logger.debug(f"Starting queue pop timer")
            # setup a timer for 15 seconds
            timer = Timer(17.0, queue_time_out, args=(match,))
            timer.start()
        else:
            logger.debug('FAILED TO CREATE SQL MATCH')
            logger.debug(resp.reason)
            logger.debug(resp.content)
    except Exception as e:
        logger.error('Failed to save sql match')
        logger.error(e)

    

def queue_time_out(match):
    match = asyncio.run(get_match(match['id']))
    if len(match['players']) == len(list(filter(lambda r: r != "", match["responses"]))):
        # everyone responded, no need to continue
        return
    # A decline already cancelled this pop when it landed. Sweeping it again 17s later
    # is not harmless: the fan-out is routed by USER id, so a player who requeued and
    # caught a NEW pop in the meantime got this stale cancel delivered on the new
    # socket — and, because not answering now means losing your place, it also dropped
    # them from a queue they had legitimately rejoined. The pop is settled; leave it.
    if match.get('proceeding') or 'DECLINED' in match['responses']:
        logger.debug(f"Match {match['id']} already resolved — skipping timeout sweep")
        return
    logger.debug(f"Queue timed out. Match will now be cancelled!")
    match['timedout'] = True
    pub.publish("match_responses", json.dumps(match))

def _waited_seconds(queued_at) -> int:
    """Seconds this entry has been in the pool (queue time is the zset SCORE)."""
    try:
        return max(0, int(time.time()) - int(float(queued_at)))
    except (TypeError, ValueError):
        return 0


def _strict_rank_requested() -> bool:
    """True when the thin-pool rank bypass must be disabled for this scan.

    Two explicit opt-ins, neither debug-only:
      * MATCH_DISABLE_THIN_POOL=1 / MATCH_STRICT_RANK=1 in the worker's environment
        (forces strict rank matching for every scan; stays on across restarts), or
      * the runtime Redis flag toggled via matcha's POST /strict-rank/ (which the
        bot runner sets for a test run with `enforce_rank=true`).
    """
    if config.disable_thin_pool:
        return True
    try:
        raw = matchmaking_pool.get(config.strict_rank_key)
    except Exception as e:  # a Redis blip must not silently change matching
        logger.error(f"strict-rank flag read failed: {e}")
        return False
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def _thin_pool(numb_in_queue: int, strict_rank: bool) -> bool:
    """Is the pool thin enough to skip rank filtering?

    Strict rank matching disables the escape hatch: the pool is never treated as
    thin, so `_rank_window()` returns the real widening window and the per-opponent
    both-directions `_within` check runs even with 2 runners queued.
    """
    if strict_rank:
        return False
    return numb_in_queue <= config.thin_pool_threshold


def _rank_window(waited: int, thin_pool: bool) -> Optional[float]:
    """How far apart two ordinals may be before they are not comparable.

    Thin pool → None, meaning "do not filter": KiX's rule is that when only a couple of
    players are queued they should race each other regardless of the rank difference.
    A busy pool widens the window the longer someone waits (3 → 12 ordinals over ~2 min).
    """
    if thin_pool:
        return None
    return min(3 * (1 + 25 / 100) ** int(waited / 40), 12)


def _within(rank_a, rank_b, window) -> bool:
    if window is None:
        return True
    return (rank_b - window) <= rank_a <= (rank_b + window)


def _athlete_from_queue_doc(user_data: dict) -> dict:
    """Shape a queued runner's Redis doc like Django's PlayerRank.to_dict().

    The app's `playerRankFromPayload` reads the same keys from a `groupStatus`
    roster as from a `matchFound` payload, so the searching tiles get a name,
    ordinal/rank and avatar without a second round trip (B2/B11).
    """
    player_id = str(user_data.get('playerId') or '')
    return {
        'playerId': player_id,
        'id': player_id,
        'userId': str(user_data.get('id') or ''),
        'firstName': user_data.get('firstName') or '',
        'lastName': user_data.get('lastName') or '',
        'gender': user_data.get('gender') or '',
        'dob': user_data.get('dob'),
        'rank': user_data.get('rank'),
        'ordinal': user_data.get('ordinal'),
        'mu': user_data.get('mu'),
        'sigma': user_data.get('sigma'),
        'season': user_data.get('season'),
        'inPlacements': user_data.get('inPlacements'),
        'elo': user_data.get('elo'),
        'avatar': user_data.get('avatar'),
    }


def publish_group_status(group: list, group_docs: list, field_cap: int, events: list,
                         seconds_left: int = 0):
    """B2: tell the held runners where their field stands (`2 of 6 joined`).

    Published on the `group_status` channel; the API process fans it out to the
    members' sockets as `{type: 'groupStatus', joined, max, athletes[]}`.
    """
    payload = {
        'max': int(field_cap),
        'joined': len(group),
        'members': [str(m) for m in group],
        'athletes': [_athlete_from_queue_doc(doc) for doc in group_docs if doc],
        'events': list(events or []),
        'remaining': int(max(0, seconds_left)),
        'ts': time.time(),
    }
    try:
        pub.publish("group_status", json.dumps(payload))
    except Exception as e:  # a status push must never break matchmaking
        logger.error(f"Failed to publish groupStatus: {e}")


def publish_worker_status(numb_in_queue: int, thin_pool: bool, strict_rank: bool):
    """Record the last scan for GET /worker-status/ (monitoring page).

    Best-effort: a Redis blip must never abort matchmaking, so failures are
    only logged. The scan timestamp is wall-clock epoch seconds.
    """
    payload = {
        "lastScanAt": time.time(),
        "queueCount": int(numb_in_queue),
        "thinPool": bool(thin_pool),
        "strictRank": bool(strict_rank),
        "line": (f"{numb_in_queue} in queue (thin pool: {thin_pool}, "
                 f"strict rank: {strict_rank})"),
        "pollSeconds": config.poll_seconds,
        "fillWaitSeconds": config.fill_wait_seconds,
        "minPlayers": config.min_players_per_match,
        "thinPoolThreshold": config.thin_pool_threshold,
    }
    try:
        matchmaking_pool.set(config.worker_status_key, json.dumps(payload))
    except Exception as e:
        logger.error(f"failed to publish worker status: {e}")


def is_queue_blocked() -> bool:
    """True while an operator has paused queueing/matching globally."""
    if config.queue_blocked_default:
        return True
    try:
        raw = pub.get(config.queue_blocked_key)
    except Exception as e:
        logger.error(f"queue block check failed: {e}")
        return False
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not raw:
        return False
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            return bool(payload.get("blocked"))
    except (TypeError, ValueError):
        pass
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def find_matches():
    """Group queued players into one match of the race format they asked for.

    A runner joins with `user.fieldSize` (2 = 1v1, 6 = 6-way, stored on their
    Redis doc, clamped into [min_field_size, max_field_size]). B1: a group is only
    ever built from runners queued for the SAME cap and never grows past it, so a
    1v1 request can never be pooled into a 6-way race. A group of 2–6 pops as soon
    as `min_players_per_match` compatible runners are queued and either the cap is
    reached or the oldest member has waited `fill_wait_seconds`.

    Compatibility = shared EVENT (a 1.5K runner cannot race a 5K runner) plus,
    when the pool is busy, an overlapping rank window; in a thin pool the rank
    window is dropped entirely. While a group is held, the worker publishes its
    size to the `group_status` channel (B2) so the searching clients can show
    `2 of 6 joined` with the other runner named.
    """
    queued = [(_as_str(pid), score) for pid, score in
              matchmaking_pool.zscan_iter("matchmaking_time")]
    numb_in_queue = len(queued)
    strict_rank = _strict_rank_requested()
    thin_pool = _thin_pool(numb_in_queue, strict_rank)
    queue_times = {player_id: score for player_id, score in queued}

    logger.info(f"------------------------------")
    logger.info(f"{numb_in_queue} in queue (thin pool: {thin_pool}, strict rank: {strict_rank})")
    publish_worker_status(numb_in_queue, thin_pool, strict_rank)

    if is_queue_blocked():
        logger.info("Queue blocked by operator — skipping matchmaking this scan")
        return

    taken = set()

    # Everyone's rank is read once: zrange returns members ordered by ordinal.
    ranks = {_as_str(pid): score for pid, score in
             matchmaking_pool.zrange("matchmaking_pool", 0, -1, withscores=True)}

    for player_id, queued_at in queued:
        if player_id in taken:
            continue

        player_rank = ranks.get(player_id)
        if player_rank is None:
            logger.info(f"No rank in pool.... skipping: {player_id}")
            continue

        player_data = get_user(player_id)
        if not player_data:
            logger.error(f'No player data for {player_id}')
            continue

        player_events = set(player_data.get('events') or [])
        if not player_events:
            logger.info(f"No events.... skipping: {player_id}")
            continue

        # B1: the race format this runner asked for is the group's cap.
        field_cap = normalize_field_size(player_data.get('fieldSize'))

        waited = _waited_seconds(queued_at)
        window = _rank_window(waited, thin_pool)
        logger.info(f"Checking: {player_id} rank={player_rank} waited={waited}s "
                    f"window={window} fieldSize={field_cap}")

        candidates = []
        for opponent_id, opponent_rank in ranks.items():
            if opponent_id == player_id or opponent_id in taken:
                continue

            opponent_data = get_user(opponent_id)
            if not opponent_data:
                logger.error(f'No player data for {opponent_id}')
                continue
            # B1: never pool two runners who asked for different formats.
            if normalize_field_size(opponent_data.get('fieldSize')) != field_cap:
                continue
            opponent_events = set(opponent_data.get('events') or [])
            if not opponent_events & player_events:
                continue

            opponent_waited = _waited_seconds(queue_times.get(opponent_id))

            # Both directions must agree: the candidate has to be inside this player's
            # window and this player inside the candidate's own (widened by their wait).
            if not thin_pool:
                opponent_window = _rank_window(opponent_waited, thin_pool)
                if not (_within(player_rank, opponent_rank, window)
                        and _within(opponent_rank, player_rank, opponent_window)):
                    continue

            candidates.append({
                'id': opponent_id,
                'rank': opponent_rank,
                'waited': opponent_waited,
                'events': opponent_events,
                'doc': opponent_data,
            })

        # Longest waiters first: the people who have been staring at the spinner get in.
        candidates.sort(key=lambda c: c['waited'], reverse=True)

        group = [player_id]
        group_docs = {player_id: player_data}
        common_events = set(player_events)
        for candidate in candidates:
            if len(group) >= field_cap:
                break
            shared = common_events & candidate['events']
            if not shared:
                # no event common to the whole group — cannot add without splitting it
                continue
            group.append(candidate['id'])
            common_events = shared
            group_docs[candidate['id']] = candidate['doc']

        oldest_waited = max(_waited_seconds(queue_times.get(pid)) for pid in group)
        fill_wait_left = max(0, config.fill_wait_seconds - oldest_waited)

        logger.info(f"possible_opponents: {group[1:]} "
                    f"(group size {len(group)}, cap {field_cap}, "
                    f"common events {sorted(common_events)})")

        enough = len(group) >= config.min_players_per_match
        full = len(group) >= field_cap
        waited_out = oldest_waited >= config.fill_wait_seconds

        if not enough or (not full and not waited_out):
            # Hold the group (a burst of joins should build one 6-way race, not
            # three 1v1s) and report its size to the people waiting in it.
            taken.update(group)
            publish_group_status(group, [group_docs.get(pid) for pid in group],
                                 field_cap, sorted(common_events), fill_wait_left)
            if enough:
                logger.info(f"Holding pop for {len(group)} players "
                            f"({fill_wait_left}s left to fill, max {field_cap})")
            else:
                logger.info(f"Not enough players for a match yet ({len(group)} of {field_cap})")
            continue

        # Everyone left in the group shares these; pick one fairly (not always the same).
        event = random.choice(sorted(common_events))
        logger.info(f"Match found: {len(group)} players for {event} (format {field_cap})")

        for pid in group:
            matchmaking_pool.zrem("matchmaking_time", pid)
            matchmaking_pool.zrem("matchmaking_pool", pid)
            ranks.pop(pid, None)
            taken.add(pid)

        publish_match(group, event, field_cap)


def terminate(signal, frame):
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)

    while True:
        logger.info("Finding matches...")

        find_matches()
        # Was a flat 5 s. The poll interval also bounds how quickly a held group's
        # `groupStatus` ("2 of 6 joined") reaches the searching clients (B2: ≤2 s).
        time.sleep(config.poll_seconds)
