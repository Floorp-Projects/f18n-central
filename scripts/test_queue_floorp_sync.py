import subprocess
import unittest
from unittest.mock import call, patch

import queue_floorp_sync as sync


ENTRY = {"position": 1, "state": "QUEUED"}
ADMITTED = {"enqueuePullRequest": {"mergeQueueEntry": ENTRY}}


def snapshot(checks="SUCCESS", **changes):
    commit = {"oid": "head", "statusCheckRollup": {"state": checks} if checks else None}
    pr = {
        "id": "pr", "state": "OPEN", "mergeStateStatus": "CLEAN",
        "baseRefName": "main", "baseRefOid": "base",
        "headRefName": "sync", "headRefOid": "head", "isCrossRepository": False,
        "mergeQueueEntry": None, "commits": {"nodes": [{"commit": commit}]},
    }
    pr.update(changes)
    return {"repository": {"pullRequest": pr}}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(sync, "graphql"))
        self.enterContext(patch.object(sync.time, "sleep"))

    def run_sync(self, *responses):
        self.api.side_effect = responses
        sync.wait_for_merge("org/repo", 7, "sync", "base", "head")

    def test_late_required_check_then_queue_and_merge(self):
        self.run_sync(
            snapshot(None), snapshot(mergeStateStatus="BLOCKED"), snapshot("PENDING"),
            snapshot(), ADMITTED, snapshot(mergeQueueEntry=ENTRY, baseRefOid="new"),
            snapshot(state="MERGED", baseRefOid="new"),
        )
        read = call(sync.PR_QUERY, owner="org", repo="repo", number=7)
        self.assertEqual(self.api.call_args_list, [
            read, read, read, read, call(sync.ENQUEUE, id="pr", head="head"), read, read,
        ])

    def test_never_enqueue_untrusted_or_failing_revision(self):
        for response in (
            snapshot("FAILURE"), snapshot("ERROR"), snapshot(state="CLOSED"),
            snapshot(headRefOid="different"), snapshot(baseRefOid="different"),
            snapshot(baseRefName="other"), snapshot(headRefName="other"),
            snapshot(isCrossRepository=True), snapshot(mergeStateStatus="DIRTY"),
        ):
            with self.subTest(response=response), self.assertRaises(RuntimeError):
                self.run_sync(response)

    def test_already_queued_is_observed_without_resubmission(self):
        self.run_sync(snapshot(mergeQueueEntry=ENTRY), snapshot(state="MERGED"))
        self.assertEqual(self.api.call_count, 2)

    def test_removal_is_not_a_merge(self):
        with self.assertRaisesRegex(RuntimeError, "left the merge queue"):
            self.run_sync(snapshot(), ADMITTED, snapshot())

    def test_no_retry_of_uncertain_mutation(self):
        error = subprocess.TimeoutExpired("gh", 60)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_sync(error, snapshot(), error)
        self.assertEqual(self.api.call_count, 3)

    def test_timeout_while_waiting_for_checks(self):
        with patch.object(sync.time, "monotonic", side_effect=[0, 1, 21000]):
            with self.assertRaises(TimeoutError):
                self.run_sync(snapshot("PENDING"))

    def test_do_not_force_push_over_queued_pr(self):
        pr = {"number": 7, "mergeQueueEntry": ENTRY}
        self.api.return_value = {"repository": {"pullRequests": {"nodes": [pr]}}}
        with self.assertRaisesRegex(RuntimeError, "queued sync PR"):
            sync.check_before_push("org/repo", "sync")
        pr["mergeQueueEntry"] = None
        sync.check_before_push("org/repo", "sync")
