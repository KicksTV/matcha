"""Unit tests for the multi-player matchmaking rules (no Redis, no server).

Run with matcha's own venv from the repo root:
    .venv/bin/python -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.helpers.config import config  # noqa: E402
from app import worker  # noqa: E402
from app.worker import (  # noqa: E402
    _rank_window, _strict_rank_requested, _thin_pool, _within, _waited_seconds,
)


class RankWindowTest(unittest.TestCase):
    def test_thin_pool_never_filters_on_rank(self):
        # KiX's rule: two players in the queue race each other whatever their rank.
        self.assertIsNone(_rank_window(0, True))
        self.assertIsNone(_rank_window(400, True))

    def test_busy_pool_starts_narrow_and_widens(self):
        self.assertEqual(_rank_window(0, False), 3.0)
        window = _rank_window(90, False)
        self.assertIsNotNone(window)
        self.assertGreater(float(window), 3.0)

    def test_busy_pool_window_is_capped(self):
        self.assertEqual(_rank_window(10_000, False), 12)

    def test_within_uses_the_window(self):
        self.assertTrue(_within(5, 0, 3.0) is False)
        self.assertTrue(_within(2, 0, 3.0))
        self.assertTrue(_within(90, 0, None), "thin pool ignores the gap")
        self.assertFalse(_within(90, 0, _rank_window(0, False)))


class StrictRankTest(unittest.TestCase):
    """The thin-pool rank bypass can be disabled explicitly, without debug-only paths."""

    def test_strict_rank_disables_thin_pool_escape_hatch(self):
        self.assertTrue(_thin_pool(2, False), "default: a thin pool skips rank filtering")
        self.assertFalse(_thin_pool(2, True), "strict rank: never treat the pool as thin")
        self.assertFalse(_thin_pool(20, False), "a busy pool already filters by rank")

    def test_strict_mode_uses_real_window_in_a_thin_pool(self):
        thin = _thin_pool(2, True)
        window = _rank_window(0, thin)
        self.assertEqual(window, 3.0)
        self.assertFalse(_within(80, 20, window))
        self.assertTrue(_within(21, 20, window))

    def test_runtime_flag_and_env_flag_enable_strict_rank(self):
        with mock.patch.object(worker.matchmaking_pool, "get", return_value=b"1"):
            self.assertTrue(_strict_rank_requested())
        with mock.patch.object(worker.matchmaking_pool, "get", return_value=None):
            self.assertFalse(_strict_rank_requested())
        with mock.patch.object(config, "disable_thin_pool", True):
            self.assertTrue(_strict_rank_requested())


class ConfigTest(unittest.TestCase):
    def test_strict_rank_defaults_off_and_has_runtime_key(self):
        self.assertFalse(config.disable_thin_pool)
        self.assertEqual(config.strict_rank_key, "matchmaking:strict_rank")

    def test_group_bounds_are_ints_and_sane(self):
        self.assertIsInstance(config.max_players_per_match, int)
        self.assertIsInstance(config.min_players_per_match, int)
        self.assertGreaterEqual(config.min_players_per_match, 2)
        self.assertLessEqual(config.min_players_per_match, config.max_players_per_match)
        self.assertEqual(config.max_players_per_match, 6,
                         "a match holds up to six runners by default")

    def test_fill_wait_is_not_negative(self):
        self.assertGreaterEqual(config.fill_wait_seconds, 0)


class WaitedSecondsTest(unittest.TestCase):
    def test_garbage_scores_do_not_explode(self):
        self.assertEqual(_waited_seconds(None), 0)
        self.assertEqual(_waited_seconds("nonsense"), 0)


if __name__ == "__main__":
    unittest.main()
