"""G03 — one approval, one claim, under genuine concurrency and across a restart.

The requirement is a count, not a label: two approvals of one parked action must
produce exactly one *claim*. ``claim_action_decision`` is the one-shot gate the
approval route passes through before it dispatches a repair, so if two concurrent
callers can both take it, the same approval dispatches the same effect twice.

These tests use real OS threads, each with its own :class:`MissionStore` connection
to the **same on-disk file**, released together by a :class:`threading.Barrier`. A
``:memory:`` database would be a separate database per connection and would prove
nothing: the whole failure being ruled out depends on two connections contending for
one file's write lock.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from actionmesh.voiceos.mission_store import MissionStore


class ApprovalRaceTest(unittest.TestCase):
    """Two or more workers, one store file, one decision allowed."""

    def setUp(self) -> None:
        # A real file in a tempdir, never ``:memory:``.
        self.dir = tempfile.mkdtemp(prefix="approval-race-")
        self.path = str(Path(self.dir, "missions.db"))
        self.store = MissionStore(self.path)
        # A pending action is what an approval is claimed against; without it the
        # claim has nothing to take and every caller would be refused for the wrong
        # reason (not bound), which would make a passing test meaningless.
        self.store.link_action(
            "act_race", "mission-1", "digest-1", now=1.0,
            action_type="device.server.start", parameters={"name": "svc"},
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_exactly_one_of_many_concurrent_claims_wins(self) -> None:
        workers = 8
        barrier = threading.Barrier(workers, timeout=10)
        outcomes: list[tuple[bool, str]] = []
        guard = threading.Lock()

        def worker() -> None:
            # Each thread owns its own connection to the same file. This is the shape
            # of two backends in separate processes, which is the production case.
            store = MissionStore(self.path)
            try:
                barrier.wait()
                allowed, why = store.claim_action_decision(
                    "act_race", decision="approved", now=2.0
                )
            finally:
                store.close()
            with guard:
                outcomes.append((allowed, why))

        threads = [threading.Thread(target=worker) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(outcomes), workers, outcomes)
        winners = [why for allowed, why in outcomes if allowed]
        self.assertEqual(
            len(winners), 1, f"exactly one claim may win, got {len(winners)}: {outcomes}"
        )
        losers = [why for allowed, why in outcomes if not allowed]
        self.assertEqual(len(losers), workers - 1)
        for reason in losers:
            self.assertIn(
                "already decided", reason,
                f"a loser must be refused because the action was taken, got: {reason!r}",
            )
        # The durable row is the winner's, and it is no longer pending.
        binding = self.store.action_binding("act_race")
        assert binding is not None
        self.assertEqual(binding["state"], "approved")

    def test_a_claimed_action_cannot_be_reclaimed_after_a_restart(self) -> None:
        allowed, why = self.store.claim_action_decision(
            "act_race", decision="approved", now=2.0
        )
        self.assertTrue(allowed, why)
        # Close every connection, as process shutdown does, then reopen the same file
        # as a fresh process would. The decision must still be on disk and still taken.
        self.store.close()
        reopened = MissionStore(self.path)
        try:
            again, reason = reopened.claim_action_decision(
                "act_race", decision="approved", now=3.0
            )
            self.assertFalse(
                again, "a durable decision must survive a restart and stay taken"
            )
            self.assertIn("already decided", reason, reason)
            binding = reopened.action_binding("act_race")
            assert binding is not None
            self.assertEqual(binding["state"], "approved")
            # The original decision time is preserved; a re-claim did not overwrite it.
            self.assertEqual(binding["decided_at"], 2.0)
        finally:
            reopened.close()

if __name__ == "__main__":
    unittest.main()