"""Parallel execution of a planned CI sharding batch.

A planned batch is a verified-feasible partition (see :mod:`app.partition`).
Each group is executed by its own brand-new ``python -I app/runner.py``
process in its own freshly created temporary working directory -- exactly
the isolation boundary the requirement asks for.  All groups of a batch
run concurrently (one OS process per group, capped by the chosen process
limit), and the web page polls the persisted group rows for checklist,
duration and outcome.

The batch becomes ``ready`` (the checklist is marked CI-usable) **only** when
every requested case in every group was actually executed and reported
``pass``.  Any failure, missing case, crash or timeout leaves the batch
``failed`` and never marks the checklist ready.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import config, database, engine

# Batch-level terminal / progress states.
BATCH_CONFLICT = "conflict"   # no feasible partition; nothing was run
BATCH_PLANNED = "planned"     # plan persisted, waiting for the worker
BATCH_RUNNING = "running"     # groups executing in parallel
BATCH_READY = "ready"         # all cases executed and passed -> CI-ready
BATCH_FAILED = "failed"       # at least one group/case did not pass

# Group-level states.
GROUP_PENDING = "pending"
GROUP_RUNNING = "running"
GROUP_PASS = "pass"
GROUP_FAIL = "fail"
GROUP_TIMEOUT = "timeout"
GROUP_CRASHED = "crashed"

_worker_started = False
_worker_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def run_batch(batch_id: int) -> dict | None:
    """Execute every group of ``batch_id`` in parallel and finalize it.

    Safe to call directly from self-tests (no web worker needed).  The batch
    must exist; a ``conflict`` batch is a no-op because the requirement says
    a conflict must never start a trial run.
    """
    batch = database.get_ci_batch(batch_id)
    if batch is None or batch["status"] == BATCH_CONFLICT:
        return None

    groups = database.list_ci_groups(batch_id)
    if not groups:
        database.update_ci_batch(
            batch_id, status=BATCH_FAILED,
            note="分组计划为空，没有可执行的组。",
            finished_at=_now_iso(),
        )
        return database.get_ci_batch(batch_id)

    timeout_seconds = batch["timeout_seconds"] or config.DEFAULT_TIMEOUT
    work_root = Path(tempfile.mkdtemp(prefix=f"batch{batch_id}_root_"))
    database.update_ci_batch(
        batch_id, status=BATCH_RUNNING, started_at=batch["started_at"] or _now_iso()
    )

    def _execute(group_row) -> dict:
        return _run_group(batch_id, group_row, timeout_seconds, work_root)

    try:
        with ThreadPoolExecutor(max_workers=len(groups),
                                thread_name_prefix=f"ci-g{batch_id}") as pool:
            futures = [pool.submit(_execute, group) for group in groups]
            for future in futures:
                # _run_group already persists per-group errors; this guards
                # against anything unexpected in the orchestration itself.
                future.result()
    except Exception as exc:  # pragma: no cover - defensive guard
        traceback.print_exc()
        database.update_ci_batch(
            batch_id, status=BATCH_FAILED,
            note=f"分批执行器异常：{exc!r}", finished_at=_now_iso(),
        )
        return database.get_ci_batch(batch_id)

    return _finalize_batch(batch_id)


def _run_group(batch_id: int, group_row, timeout_seconds: int,
               work_root: Path) -> dict:
    """Run one group's ordered cases in one fresh process + temp dir."""
    group_id = group_row["id"]
    group_index = group_row["group_index"]
    cases = json.loads(group_row["cases_json"])

    database.update_ci_group(group_id, status=GROUP_RUNNING,
                             started_at=_now_iso())

    workdir = tempfile.mkdtemp(
        prefix=f"batch{batch_id}_g{group_index}_", dir=work_root
    )
    cmd = [
        sys.executable, "-I", str(config.RUNNER_SCRIPT),
        "--root", str(config.TEST_ROOT.resolve()),
        "--workdir", workdir,
        "--ids", *cases,
    ]

    started_monotonic = time.monotonic()
    started_iso = _now_iso()
    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=engine._clean_env(),
        )
    except Exception as exc:  # pragma: no cover - spawn failure
        record = {
            "pid": None, "return_code": None,
            "duration_ms": int((time.monotonic() - started_monotonic) * 1000),
            "per_case": [], "runner_success": False, "missing": list(cases),
        }
        database.update_ci_group(
            group_id, status=GROUP_CRASHED, pid=None,
            duration_ms=record["duration_ms"], finished_at=_now_iso(),
            workdir=workdir, result_json=json.dumps(record, ensure_ascii=False),
            output=engine._truncate(f"failed to spawn runner: {exc!r}\n"
                                    + traceback.format_exc()),
        )
        return {"group_id": group_id, "status": GROUP_CRASHED}

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()

    duration_ms = int((time.monotonic() - started_monotonic) * 1000)
    stdout = stdout or ""
    stderr = stderr or ""

    if timed_out:
        record = {
            "pid": proc.pid, "return_code": proc.returncode,
            "duration_ms": duration_ms, "runner_success": False,
            "missing": list(cases), "per_case": [],
            "timed_out": True,
        }
        output = engine._truncate(
            stdout + "\n[stderr/unittest output]\n" + stderr
            + f"\n[group timeout after {timeout_seconds}s; process killed]"
        )
        database.update_ci_group(
            group_id, status=GROUP_TIMEOUT, pid=proc.pid,
            duration_ms=duration_ms, started_at=started_iso,
            finished_at=_now_iso(), workdir=workdir,
            result_json=json.dumps(record, ensure_ascii=False), output=output,
        )
        return {"group_id": group_id, "status": GROUP_TIMEOUT}

    report = engine._extract_report(stdout)
    if report is None or report.get("runner_error"):
        record = {
            "pid": proc.pid, "return_code": proc.returncode,
            "duration_ms": duration_ms, "runner_success": False,
            "missing": list(cases), "per_case": [],
            "runner_error": report.get("runner_error") if report else None,
        }
        output = engine._truncate(
            stdout + "\n[stderr/unittest output]\n" + stderr
        )
        database.update_ci_group(
            group_id, status=GROUP_CRASHED, pid=proc.pid,
            duration_ms=duration_ms, started_at=started_iso,
            finished_at=_now_iso(), workdir=workdir,
            result_json=json.dumps(record, ensure_ascii=False), output=output,
        )
        return {"group_id": group_id, "status": GROUP_CRASHED}

    per_case = []
    for cid in cases:
        result = report.get("results", {}).get(cid)
        ran = cid in report.get("ran", []) and result is not None
        if result is None:
            outcome = "missing"
            fingerprint = None
        else:
            outcome = result.get("outcome", "unknown")
            fingerprint = result.get("fingerprint")
        per_case.append({
            "id": cid,
            "ran": ran,
            "outcome": outcome if ran else ("missing" if outcome == "missing" else outcome),
            "location": (fingerprint or {}).get("location"),
            "exc_type": (fingerprint or {}).get("exc_type"),
            "message": (fingerprint or {}).get("message"),
        })

    all_ran = all(item["ran"] for item in per_case)
    all_passed = all(item["ran"] and item["outcome"] == "pass"
                     for item in per_case)
    status = GROUP_PASS if all_passed else GROUP_FAIL

    record = {
        "pid": proc.pid,
        "return_code": proc.returncode,
        "duration_ms": duration_ms,
        "runner_success": bool(report.get("success")),
        "missing": report.get("missing", []),
        "per_case": per_case,
        "all_ran": all_ran,
        "all_passed": all_passed,
    }
    output = engine._truncate(
        stdout + "\n[stderr/unittest output]\n" + stderr
        + "\n[parsed report]\n"
        + json.dumps(report, ensure_ascii=False, indent=2)
    )
    database.update_ci_group(
        group_id, status=status, pid=proc.pid,
        duration_ms=duration_ms, started_at=started_iso,
        finished_at=_now_iso(), workdir=workdir,
        result_json=json.dumps(record, ensure_ascii=False), output=output,
    )
    return {"group_id": group_id, "status": status}


def _finalize_batch(batch_id: int) -> dict:
    batch = database.get_ci_batch(batch_id)
    groups = database.list_ci_groups(batch_id)

    sequence = json.loads(batch["sequence_json"])
    total = len(sequence)
    executed = 0
    passed = 0
    group_summaries = []
    bad_groups: list[str] = []
    for group in groups:
        result = json.loads(group["result_json"]) if group["result_json"] else {}
        cases = json.loads(group["cases_json"])
        per_case = result.get("per_case", [])
        executed += sum(1 for item in per_case if item.get("ran"))
        passed += sum(1 for item in per_case
                      if item.get("ran") and item.get("outcome") == "pass")
        group_summaries.append({
            "index": group["group_index"],
            "label": group["label"],
            "status": group["status"],
            "duration_ms": group["duration_ms"],
            "case_count": len(cases),
        })
        if group["status"] != GROUP_PASS:
            bad_groups.append(
                f"{group['label']}（{group['status']}）"
            )

    all_green = (
        bool(groups)
        and all(group["status"] == GROUP_PASS for group in groups)
        and executed == total
        and passed == total
    )
    finished = _now_iso()
    if all_green:
        note = (
            f"全部 {total} 个用例均在独立进程、独立临时目录中实际执行并通过；"
            f"{len(groups)} 个组全部成功，清单已标记为可供 CI 使用。"
        )
        status = BATCH_READY
    else:
        reasons = "、".join(bad_groups) or "存在未执行或未通过的用例"
        note = (
            f"未达到 CI 可用标准：{passed}/{total} 个用例通过，"
            f"{executed}/{total} 个实际执行；异常组：{reasons}。"
            "清单不会被标记为可供 CI 使用，可调整分组/顺序后重新提交。"
        )
        status = BATCH_FAILED

    database.update_ci_batch(
        batch_id, status=status, note=note, finished_at=finished,
    )
    return database.get_ci_batch(batch_id)


def batch_summary(batch_row, group_rows) -> dict:
    """Build a JSON-serializable summary for the manifest endpoint."""
    sequence = json.loads(batch_row["sequence_json"])
    groups = []
    executed = passed = 0
    for group in group_rows:
        result = json.loads(group["result_json"]) if group["result_json"] else {}
        per_case = result.get("per_case", [])
        executed += sum(1 for item in per_case if item.get("ran"))
        passed += sum(1 for item in per_case
                      if item.get("ran") and item.get("outcome") == "pass")
        groups.append({
            "group_index": group["group_index"],
            "label": group["label"],
            "cases": json.loads(group["cases_json"]),
            "status": group["status"],
            "pid": group["pid"],
            "duration_ms": group["duration_ms"],
            "workdir": group["workdir"],
            "started_at": group["started_at"],
            "finished_at": group["finished_at"],
            "per_case": per_case,
        })
    status = batch_row["status"]
    return {
        "batch_id": batch_row["id"],
        "status": status,
        "ci_ready": status == BATCH_READY,
        "source_job_id": batch_row["source_job_id"],
        "process_limit": batch_row["process_limit"],
        "timeout_seconds": batch_row["timeout_seconds"],
        "sequence": sequence,
        "forbidden": json.loads(batch_row["forbidden_json"] or "[]"),
        "groups": groups,
        "total_cases": len(sequence),
        "executed_cases": executed,
        "passed_cases": passed,
        "note": batch_row["note"],
        "created_at": batch_row["created_at"],
        "started_at": batch_row["started_at"],
        "finished_at": batch_row["finished_at"],
    }


def _ci_worker_loop() -> None:
    while True:
        try:
            batch = database.next_planned_ci_batch()
            if batch is None:
                time.sleep(0.5)
                continue
            run_batch(batch["id"])
        except Exception as exc:  # never let the worker die silently
            print(f"[ci-batch-worker] unexpected error: {exc!r}", flush=True)
            time.sleep(1.0)


def ensure_ci_worker() -> None:
    """Start the single background thread that claims planned CI batches."""
    global _worker_started
    with _worker_lock:
        if not _worker_started:
            threading.Thread(target=_ci_worker_loop, name="ci-batch-worker",
                              daemon=True).start()
            _worker_started = True
