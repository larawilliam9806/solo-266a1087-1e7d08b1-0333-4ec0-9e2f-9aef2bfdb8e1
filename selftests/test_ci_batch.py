"""Self-tests for the CI sharding planner and parallel group runner.

Covers:
* the constraint solver (coverage/order preservation, chain splitting for
  k=2 and k=3, singleton and hypergraph conflicts, input caps, determinism);
* real parallel group execution through the subprocess runner with fresh
  temp directories (all-pass -> ci_ready; chain-inside-group -> failed);
* timeout / crash group classification;
* genuine wall-clock parallelism between two groups.

The web/HTTP layer is exercised in selftests/test_web.py.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app import ci_batch, config, database, partition  # noqa: E402


POLLUTION_TREE = {
    "ci_pkg/__init__.py": "",
    "ci_pkg/state.py": (
        "ENV_INITIALIZED = False\n"
        "ACCOUNT_CREATED = False\n"
    ),
    "ci_pkg/test_noise.py": (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_n1(self): self.assertEqual(1, 1)\n"
        "    def test_n2(self): self.assertTrue(True)\n"
    ),
    "ci_pkg/test_env.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_env(self): state.ENV_INITIALIZED = True\n"
    ),
    "ci_pkg/test_acct.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_acct(self):\n"
        "        if state.ENV_INITIALIZED:\n"
        "            state.ACCOUNT_CREATED = True\n"
    ),
    "ci_pkg/test_target.py": (
        "import unittest\nfrom . import state\n"
        "class T(unittest.TestCase):\n"
        "    def test_target(self):\n"
        "        self.assertEqual(\n"
        "            1 if state.ACCOUNT_CREATED else 0, 0,\n"
        "            'no account expected')\n"
    ),
}

SLOW_TREE = {
    "slow_pkg/__init__.py": "",
    "slow_pkg/test_slow.py": (
        "import time, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_slow(self): time.sleep(2.0)\n"
        "    def test_slow_other(self): time.sleep(2.0)\n"
    ),
}

MIXED_TREE = {
    "mix_pkg/__init__.py": "",
    "mix_pkg/test_ok.py": (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_ok(self): self.assertEqual(2 + 2, 4)\n"
    ),
    "mix_pkg/test_slow.py": (
        "import time, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_loops(self):\n"
        "        while True:\n"
        "            time.sleep(5)\n"
    ),
    "mix_pkg/test_crash.py": (
        "import os, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_dies(self): os.kill(os.getpid(), 9)\n"
    ),
}

ENV = "ci_pkg.test_env.T.test_env"
ACCT = "ci_pkg.test_acct.T.test_acct"
TARGET = "ci_pkg.test_target.T.test_target"
N1 = "ci_pkg.test_noise.T.test_n1"
N2 = "ci_pkg.test_noise.T.test_n2"
CHAIN = [ENV, ACCT, TARGET]


def write_tree(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="ddm-ci-tree-"))
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


class PartitionSolverTests(unittest.TestCase):
    def test_01_splits_chain_for_k2_and_k3(self):
        sequence = [N1, N2, ENV, ACCT, TARGET]
        for limit, expected_groups in ((2, 2), (3, 3)):
            plan = partition.plan_batch(sequence, [CHAIN], limit)
            self.assertTrue(plan["ok"], plan.get("conflict"))
            groups = plan["groups"]
            self.assertEqual(len(groups), expected_groups)
            self.assertEqual(partition.validate_partition(
                sequence, groups, [CHAIN]), [])
            # Every case exactly once, order preserved inside each group.
            self.assertEqual(sorted(x for g in groups for x in g),
                             sorted(sequence))
            for group in groups:
                self.assertFalse(partition.is_subsequence(CHAIN, group))

    def test_02_chain_only_batch_k2_is_valid_and_green_shape(self):
        plan = partition.plan_batch(CHAIN, [CHAIN], 2)
        self.assertTrue(plan["ok"])
        # Canonical balanced tie-break: [chain[0], chain[1]] + [chain[2]].
        self.assertEqual(plan["groups"], [[ENV, ACCT], [TARGET]])

    def test_03_conflict_on_singleton_chain(self):
        single = [N1]
        plan = partition.plan_batch(single, [single], 2)
        self.assertFalse(plan["ok"])
        self.assertIsNone(plan["groups"])
        conflict = plan["conflict"]
        self.assertEqual(conflict["tried_limit"], 2)
        self.assertIsNone(conflict["alternative_limit"])
        self.assertIn("只包含 1 个用例", conflict["reason"])

    def test_04_overlapping_chains_2color_conflict_but_k3_works(self):
        seq = ["a", "b", "c"]
        pairs = [["a", "b"], ["b", "c"], ["a", "c"]]
        p2 = partition.plan_batch(seq, pairs, 2)
        self.assertFalse(p2["ok"])
        self.assertEqual(p2["conflict"]["alternative_limit"], 3)
        p3 = partition.plan_batch(seq, pairs, 3)
        self.assertTrue(p3["ok"])
        self.assertEqual(p3["groups"], [["a"], ["b"], ["c"]])

    def test_05_input_caps_and_limits(self):
        with self.assertRaises(partition.PlanningError):
            partition.normalize_order([])
        with self.assertRaises(partition.PlanningError):
            partition.normalize_order([f"t{i}" for i in range(13)])
        with self.assertRaises(partition.PlanningError):
            partition.normalize_order(["a", "a"])
        with self.assertRaises(partition.PlanningError):
            partition.normalize_limit(4)
        with self.assertRaises(partition.PlanningError):
            partition.normalize_limit("x")
        self.assertEqual(partition.parse_csv_ids(" a,,b,a "), ["a", "b"])
        self.assertEqual(partition.MAX_CASES, 12)
        self.assertEqual(partition.ALLOWED_PROCESS_LIMITS, (2, 3))

    def test_06_subsequence_allows_gaps(self):
        self.assertTrue(partition.is_subsequence(["a", "c"], ["a", "b", "c"]))
        self.assertFalse(partition.is_subsequence(["c", "a"], ["a", "b", "c"]))
        self.assertFalse(partition.is_subsequence([], ["a"]))

    def test_07_deterministic_canonical_partition(self):
        seq = [N1, N2, ENV, ACCT, TARGET]
        first = partition.find_partition(seq, [CHAIN], 2)
        second = partition.find_partition(seq, [CHAIN], 2)
        self.assertEqual(first, second)
        self.assertIsNotNone(first)


class BatchExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-ci-selftest-"))
        config.DB_PATH = cls.tmp / "ci.db"
        database.init_db()
        cls.pollution_root = write_tree(POLLUTION_TREE)
        cls.slow_root = write_tree(SLOW_TREE)
        cls.mixed_root = write_tree(MIXED_TREE)

    def _make_batch(self, sequence, forbidden, limit=2, timeout=30,
                    plan=None, status=ci_batch.BATCH_PLANNED):
        if plan is None:
            result = partition.plan_batch(sequence, forbidden, limit)
            self.assertTrue(result["ok"], result.get("conflict"))
            plan = result["groups"]
        batch_id = database.create_ci_batch(
            sequence=sequence, forbidden=forbidden, process_limit=limit,
            timeout_seconds=timeout, status=status, plan=plan,
        )
        database.create_ci_groups(batch_id, plan)
        return batch_id

    def test_10_happy_path_all_groups_pass_and_ready(self):
        old_root = config.TEST_ROOT
        config.TEST_ROOT = self.pollution_root
        try:
            sequence = [N1, N2, ENV, ACCT, TARGET]
            bid = self._make_batch(sequence, [CHAIN], limit=3, timeout=30)
            batch = ci_batch.run_batch(bid)
            self.assertEqual(batch["status"], ci_batch.BATCH_READY,
                             batch["note"])

            groups = database.list_ci_groups(bid)
            self.assertEqual(len(groups), 3)
            self.assertTrue(all(g["status"] == ci_batch.GROUP_PASS
                                for g in groups))
            workdirs = [g["workdir"] for g in groups]
            self.assertEqual(len(workdirs), len(set(workdirs)))
            pids = [g["pid"] for g in groups]
            self.assertTrue(all(pids))
            self.assertEqual(len(set(pids)), len(pids),
                             "groups must run in distinct processes")
            self.assertTrue(all(g["duration_ms"] is not None
                                and g["duration_ms"] >= 0 for g in groups))

            summary = ci_batch.batch_summary(database.get_ci_batch(bid),
                                             groups)
            self.assertTrue(summary["ci_ready"])
            self.assertEqual(summary["total_cases"], 5)
            self.assertEqual(summary["executed_cases"], 5)
            self.assertEqual(summary["passed_cases"], 5)
            for group in summary["groups"]:
                self.assertTrue(all(pc["ran"] and pc["outcome"] == "pass"
                                    for pc in group["per_case"]))
        finally:
            config.TEST_ROOT = old_root

    def test_11_group_containing_full_chain_fails_batch_not_ready(self):
        old_root = config.TEST_ROOT
        config.TEST_ROOT = self.pollution_root
        try:
            # Deliberately bypass the planner: a bad plan that keeps the
            # whole reproducing chain inside one group.  The runner must
            # catch the real failure and the batch must stay un-ready.
            bad_plan = [CHAIN, [N1, N2]]
            bid = self._make_batch(
                [N1, N2, *CHAIN], [CHAIN], limit=2, timeout=30,
                plan=bad_plan,
            )
            batch = ci_batch.run_batch(bid)
            self.assertEqual(batch["status"], ci_batch.BATCH_FAILED)
            groups = database.list_ci_groups(bid)
            by_index = {g["group_index"]: g for g in groups}
            chain_group = by_index[0]
            self.assertEqual(chain_group["status"], ci_batch.GROUP_FAIL)
            result = json.loads(chain_group["result_json"])
            target_pc = next(pc for pc in result["per_case"]
                             if pc["id"] == TARGET)
            self.assertEqual(target_pc["outcome"], "fail")
            self.assertIn("test_target.py", target_pc["location"])
            self.assertIn("未达到 CI 可用标准", batch["note"])
        finally:
            config.TEST_ROOT = old_root

    def test_12_timeout_and_crash_groups_mark_batch_failed(self):
        old_root = config.TEST_ROOT
        config.TEST_ROOT = self.mixed_root
        try:
            ok = "mix_pkg.test_ok.T.test_ok"
            slow = "mix_pkg.test_slow.T.test_loops"
            crash = "mix_pkg.test_crash.T.test_dies"

            bid_to = self._make_batch([slow, ok], [], limit=2, timeout=2,
                                       plan=[[slow], [ok]])
            batch_to = ci_batch.run_batch(bid_to)
            self.assertEqual(batch_to["status"], ci_batch.BATCH_FAILED)
            groups = {g["group_index"]: g for g in
                      database.list_ci_groups(bid_to)}
            self.assertEqual(groups[0]["status"], ci_batch.GROUP_TIMEOUT)
            self.assertEqual(groups[1]["status"], ci_batch.GROUP_PASS)
            self.assertIn("timeout", groups[0]["output"].lower())

            bid_cr = self._make_batch([crash, ok], [], limit=2, timeout=10,
                                       plan=[[crash], [ok]])
            batch_cr = ci_batch.run_batch(bid_cr)
            self.assertEqual(batch_cr["status"], ci_batch.BATCH_FAILED)
            groups_cr = {g["group_index"]: g for g in
                         database.list_ci_groups(bid_cr)}
            self.assertEqual(groups_cr[0]["status"], ci_batch.GROUP_CRASHED)
            self.assertEqual(groups_cr[1]["status"], ci_batch.GROUP_PASS)
        finally:
            config.TEST_ROOT = old_root

    def test_13_two_groups_run_in_wall_clock_parallel(self):
        old_root = config.TEST_ROOT
        config.TEST_ROOT = self.slow_root
        try:
            slow1 = "slow_pkg.test_slow.T.test_slow"
            slow2 = "slow_pkg.test_slow.T.test_slow_other"
            # Two distinct slow cases, one per group: each group's process
            # sleeps ~2s; if groups ran serially the wall time would be ~4s+.
            bid = self._make_batch([slow1, slow2], [], limit=2, timeout=20,
                                   plan=[[slow1], [slow2]])
            t0 = time.monotonic()
            batch = ci_batch.run_batch(bid)
            wall_ms = int((time.monotonic() - t0) * 1000)
            self.assertEqual(batch["status"], ci_batch.BATCH_READY,
                             batch["note"])
            groups = database.list_ci_groups(bid)
            sum_durations = sum(g["duration_ms"] for g in groups)
            # Two 2s sleeps must overlap: wall time materially below the
            # sum of group durations.
            self.assertLess(wall_ms + 1000, sum_durations,
                            f"wall={wall_ms}ms sum={sum_durations}ms "
                            "groups appear to run serially")
        finally:
            config.TEST_ROOT = old_root

    def test_14_conflict_batch_is_never_executed(self):
        conflict = partition.plan_batch([N1], [[N1]], 2)
        self.assertFalse(conflict["ok"])
        bid = database.create_ci_batch(
            sequence=[N1], forbidden=[[N1]], process_limit=2,
            timeout_seconds=30, status=ci_batch.BATCH_CONFLICT,
            conflict=conflict["conflict"],
        )
        self.assertIsNone(ci_batch.run_batch(bid))
        self.assertEqual(database.list_ci_groups(bid), [])
        batch = database.get_ci_batch(bid)
        self.assertEqual(batch["status"], ci_batch.BATCH_CONFLICT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
