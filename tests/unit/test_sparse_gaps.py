"""Gap detection scales with evidence present, rather than evidence missing."""

import random
import subprocess
import sys

from rootsign.verdict import missing_ranges


def test_large_gap_finishes_without_enumerating_missing_records():
    # A trillion positions cannot be enumerated in ten seconds on any CI host.
    # A child bounds the failing implementation, rather than hanging pytest.
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from rootsign.verdict import missing_ranges; "
                "assert missing_ranges([1, 10**12]) == [(2, 10**12 - 1)]"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


def test_gap_ranges_agree_with_a_small_dense_reference():
    rng = random.Random(217)
    for _ in range(100):
        present = rng.choices(range(1, 100), k=30)
        missing = set(range(1, max(present) + 1)) - set(present)
        ranges = missing_ranges(present)
        assert {n for start, end in ranges for n in range(start, end + 1)} == missing
        assert all(start <= end for start, end in ranges)
        assert all(a[1] + 1 < b[0] for a, b in zip(ranges, ranges[1:]))
