import os
from dotenv import load_dotenv

load_dotenv()

class Config:
    environment = os.getenv("MATCHA_ENVIRONMENT", "DEBUG")

    # How many runners one match can hold. A pop is created as soon as
    # `min_players_per_match` compatible players are queued, and fills up to the max —
    # so 2 in the pool is still a 1v1, 6 are a 6-way race. Always parse to int: these
    # came back as strings from os.getenv and `players_per_match - 1` then raised
    # TypeError inside the worker's scan (matchmaking silently produced nothing).
    max_players_per_match = max(2, int(os.getenv("MATCH_MAX_PLAYERS", 6) or 6))
    min_players_per_match = max(2, min(
        int(os.getenv("MATCH_MIN_PLAYERS", 2) or 2),
        max_players_per_match,
    ))
    # Below this many players in the pool the rank window is ignored entirely: with a
    # thin queue, waiting for the perfect opponent means waiting forever.
    thin_pool_threshold = int(os.getenv("MATCH_THIN_POOL", 10) or 10)
    # Explicit opt-out of the thin-pool shortcut: when true the worker ALWAYS applies
    # the real rank window, even with only a couple of runners queued. Default off
    # (the product rule for a thin pool is unchanged). Can also be switched at runtime
    # for a test run through the Redis key below (POST /strict-rank/, or the bot
    # runner's `enforce_rank=true`).
    disable_thin_pool = os.getenv("MATCH_DISABLE_THIN_POOL", "").strip().lower() in (
        "1", "true", "yes", "on",
    ) or os.getenv("MATCH_STRICT_RANK", "").strip().lower() in ("1", "true", "yes", "on")
    strict_rank_key = "matchmaking:strict_rank"
    # Last scan heartbeat written by the worker (JSON: lastScanAt, queueCount,
    # thinPool, strictRank, line). Read by GET /worker-status/ so the Django
    # monitoring page can show whether the worker is alive and what it saw last
    # without reading container logs.
    worker_status_key = "matchmaking:worker_status"
    # Operator global queue-block flag (set from the monitoring page). While ON
    # new joins are refused and the worker skips matching. JSON {"blocked":bool,"reason":str}.
    queue_blocked_key = "matchmaking:queue_blocked"
    queue_blocked_default = os.getenv("QUEUE_BLOCKED", "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    queue_blocked_reason = os.getenv("QUEUE_BLOCKED_REASON", "")
    # How long a partial group is held back hoping to fill to max_players_per_match.
    # Only in effect while the pool has nothing else to offer that player; after this
    # many seconds the group pops with whoever it has (down to 2).
    fill_wait_seconds = max(0, int(os.getenv("MATCH_FILL_WAIT", 5) or 5))
    # Legacy alias (main_old.py, docs). New code uses the group's own size.
    players_per_match = max_players_per_match

    # --- race format (fieldSize) -------------------------------------------------
    # A queued runner asks for a field of `user.fieldSize` runners: 2 = 1v1,
    # 6 = 6-way. Anything in [min_field_size, max_field_size] is honoured; anything
    # outside is clamped, and a missing value means the default (the max). A group is
    # only ever built from runners who asked for the SAME cap, so a 1v1 request can
    # never be pooled into a 6-way race (docs/multi-athlete-race-design.md B1).
    min_field_size = max(2, min(min_players_per_match, max_players_per_match))
    max_field_size = max_players_per_match
    default_field_size = max(
        min_field_size,
        min(max_field_size, int(os.getenv("MATCHA_DEFAULT_FIELD_SIZE", max_players_per_match) or max_players_per_match)),
    )
    # The formats the product offers (the app's selector). Any int in the range is
    # still accepted so a newer client is not rejected by an older matcha.
    supported_field_sizes = tuple(sorted({min_field_size, max_field_size}))
    # How often the worker scans the queue. Also bounds how quickly a partial group's
    # `groupStatus` reaches the searching clients (design target: ~2 s).
    poll_seconds = max(1, int(os.getenv("MATCHA_POLL_SECONDS", 2) or 2))
    # Shared secret for Django -> matcha status pushes (`POST /match-event/`). Empty =
    # open (dev); when set on either side it must match.
    internal_token = os.getenv("MATCHA_INTERNAL_TOKEN", "")

    redis_options = {
        'host': os.getenv("REDIS_HOST", ''),
        'port': os.getenv("REDIS_PORT", 6379),
        'username': os.getenv("REDIS_USERNAME", ''),
        'password': os.getenv("REDIS_PASSWORD", ''),
        'db': os.getenv("DB", 0),
    }
    redis_url = os.getenv("REDIS_URL", '')
    baseUrl = os.getenv("BASE_URL", '')
    django_auth_token = os.getenv("DJANGO_AUTH_TOKEN", '') or os.environ['django_auth_token']


def normalize_field_size(raw, default=None, minimum=None, maximum=None) -> int:
    """Coerce a requested race field size to a usable group cap.

    None / '' / garbage -> the default (6). Anything numeric is clamped into
    [min_field_size, max_field_size], so `2` stays a 1v1 and `6` a 6-way while an
    out-of-range request still gets a race instead of an error.
    """
    lo = config.min_field_size if minimum is None else minimum
    hi = config.max_field_size if maximum is None else maximum
    fallback = config.default_field_size if default is None else default
    if raw is None or raw == '':
        return max(lo, min(hi, int(fallback)))
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return max(lo, min(hi, int(fallback)))
    return max(lo, min(hi, value))


config = Config()