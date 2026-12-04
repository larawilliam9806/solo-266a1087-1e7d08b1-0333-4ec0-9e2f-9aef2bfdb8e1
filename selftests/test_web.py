"""End-to-end checks for the Flask layer (no network sockets needed)."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(REPO_ROOT))

from app import config, database, engine  # noqa: E402
from app.web import create_app  # noqa: E402

TARGET = "tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account"
PREFIXES = [
    "tests.test_a_noise.TestNoise.test_01_sanity",
    "tests.test_a_noise.TestNoise.test_02_string_ops",
    "tests.test_a_noise.TestNoise.test_03_resets_own_state",
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
]


class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-web-"))
        config.DB_PATH = cls.tmp / "web.db"
        config.TEST_ROOT = REPO_ROOT / "samples" / "pollution"
        cls.app = create_app()
        cls.client = cls.app.test_client()

    def test_01_index_lists_discovered_ids(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(TARGET, body)
        self.assertIn(PREFIXES[0], body)

    def test_02_create_job_rejects_unknown_id(self):
        resp = self.client.post("/jobs", data={
            "target": "tests.nope.DoesNot.exist",
            "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

    def test_03_create_job_and_wait_for_minimized_result(self):
        resp = self.client.post("/jobs", data={
            "target": TARGET,
            "prefixes_order": ",".join(PREFIXES),
            "max_attempts": "40",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_REPRODUCED, job["note"])
        shortest = json.loads(job["shortest_json"])
        self.assertEqual(shortest, [
            "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
            "tests.test_c_account.TestAccountCreation.test_05_creates_account",
            TARGET,
        ])
        verification = json.loads(job["verification_json"])
        self.assertEqual(len(verification), 2)
        self.assertTrue(all(v["necessary"] for v in verification))

        # Job page renders records and the output endpoint serves text.
        page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
        self.assertIn("最短复现序列", page)
        self.assertIn("逐项验证", page)
        attempts = database.list_attempts(job_id)
        out = self.client.get(
            f"/jobs/{job_id}/attempts/{attempts[0]['id']}/output"
        )
        self.assertEqual(out.status_code, 200)
        self.assertIn("AssertionError", out.get_data(as_text=True))

    def test_04_target_alone_job_is_not_reproduced(self):
        resp = self.client.post("/jobs", data={
            "target": TARGET, "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        })
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_NOT_REPRODUCED)

    def test_05_ci_page_lists_verified_sequence_and_prefills(self):
        resp = self.client.get("/ci")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("CI 分批验证", body)
        self.assertIn("test_04_bootstraps_environment", body)
        self.assertIn("最多", body)
        self.assertIn('name="process_limit"', body)

        reproduced = [j for j in database.list_jobs()
                      if j["status"] == engine.JOB_REPRODUCED]
        self.assertTrue(reproduced, "expected the test_03 reproduced job")
        job_id = reproduced[-1]["id"]
        page = self.client.get(f"/ci?source_job={job_id}").get_data(as_text=True)
        self.assertIn("test_05_creates_account", page)
        self.assertIn("test_06_billing_report_has_no_account", page)

    def test_06_ci_batch_happy_path_marks_ready_and_serves_manifest(self):
        # Produce a fresh item-wise verified sequence through the real flow.
        resp = self.client.post("/jobs", data={
            "target": TARGET,
            "prefixes_order": ",".join(PREFIXES),
            "max_attempts": "40",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        source_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        source = self._wait_terminal(source_id)
        self.assertEqual(source["status"], engine.JOB_REPRODUCED, source["note"])
        shortest = json.loads(source["shortest_json"])
        self.assertEqual(len(shortest), 3)

        resp = self.client.post("/ci/batches", data={
            "sequence_order": ",".join(shortest),
            "forbidden_order": ",".join(shortest),
            "source_job_id": str(source_id),
            "process_limit": "3",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        batch_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        batch = self._wait_batch_terminal(batch_id)
        self.assertEqual(batch["status"], "ready", batch["note"])

        groups = database.list_ci_groups(batch_id)
        self.assertEqual(len(groups), 3)  # n=3 with cap 3 -> one case per group
        self.assertTrue(all(g["status"] == "pass" for g in groups))
        workdirs = [g["workdir"] for g in groups]
        self.assertEqual(len(workdirs), len(set(workdirs)))
        pids = [g["pid"] for g in groups]
        self.assertTrue(all(pids))
        self.assertEqual(len(set(pids)), 3)

        page = self.client.get(f"/ci/batches/{batch_id}").get_data(as_text=True)
        self.assertIn("可供 CI 使用", page)
        self.assertIn("各组执行清单、耗时与结果", page)
        self.assertIn("查看该组完整输出", page)

        manifest = self.client.get(f"/ci/batches/{batch_id}/manifest")
        self.assertEqual(manifest.status_code, 200)
        data = manifest.get_json()
        self.assertTrue(data["ci_ready"])
        self.assertEqual(data["total_cases"], 3)
        self.assertEqual(data["executed_cases"], 3)
        self.assertEqual(data["passed_cases"], 3)
        self.assertEqual(len(data["groups"]), 3)

        out = self.client.get(
            f"/ci/batches/{batch_id}/groups/{groups[0]['id']}/output"
        )
        self.assertEqual(out.status_code, 200)
        self.assertIn("test_04_bootstraps_environment",
                      out.get_data(as_text=True))

    def test_07_ci_conflict_shows_message_and_runs_nothing(self):
        single = PREFIXES[0]  # a single-case "sequence" cannot be split
        resp = self.client.post("/ci/batches", data={
            "sequence_order": single,
            "forbidden_order": single,
            "process_limit": "2",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        batch_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        batch = database.get_ci_batch(batch_id)
        self.assertEqual(batch["status"], "conflict")
        self.assertEqual(database.list_ci_groups(batch_id), [])

        page = self.client.get(f"/ci/batches/{batch_id}").get_data(as_text=True)
        self.assertIn("无可行分组", page)
        self.assertIn("未启动试跑", page)
        self.assertIn("只包含 1 个用例", page)

        manifest = self.client.get(f"/ci/batches/{batch_id}/manifest")
        data = manifest.get_json()
        self.assertEqual(data["status"], "conflict")
        self.assertFalse(data["ci_ready"])

    def test_08_ci_batch_validation_rejects_bad_input(self):
        thirteen = ",".join(f"tests.x.Test{t}.test_{t}" for t in range(13))
        resp = self.client.post("/ci/batches", data={
            "sequence_order": thirteen, "process_limit": "2",
            "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post("/ci/batches", data={
            "sequence_order": TARGET, "process_limit": "4",
            "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post("/ci/batches", data={
            "sequence_order": "tests.nope.Does.not.exist",
            "process_limit": "2", "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post("/ci/batches", data={
            "sequence_order": "", "process_limit": "2",
            "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

    def _wait_terminal(self, job_id: int, timeout: float = 60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = database.get_job(job_id)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.2)
        self.fail(f"job {job_id} did not finish in time")

    def _wait_batch_terminal(self, batch_id: int, timeout: float = 90.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            batch = database.get_ci_batch(batch_id)
            if batch["status"] not in ("planned", "running"):
                return batch
            time.sleep(0.2)
        self.fail(f"ci batch {batch_id} did not finish in time")


if __name__ == "__main__":
    unittest.main(verbosity=2)
