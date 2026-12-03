"""Deliberately flaky tests — the detector MUST quarantine both of these.

They exist to validate Phase 3 flakiness detection. Do not "fix" them.
"""

import random
import time


def test_flaky_random():
    """Fails ~35% of runs."""
    assert random.random() > 0.35


def test_flaky_timing():
    """Fails ~25% of runs (sub-millisecond timing slice)."""
    assert (time.time() * 1000) % 4 > 1.0
