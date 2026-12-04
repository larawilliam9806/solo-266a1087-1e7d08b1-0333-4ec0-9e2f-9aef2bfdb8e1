"""Web routes for the CI sharding / batch-verification feature.

Pages
-----
* ``GET /ci``                 - builder: pick an item-wise verified sequence,
                                 edit the <=12-case order, choose cap 2 or 3.
* ``POST /ci/batches``        - validate + solve the partition; a conflict is
                                 persisted and shown without launching runs.
* ``GET /ci/batches/<id>``    - group checklists, durations and results.
* ``GET /ci/batches/<id>/groups/<gid>/output`` - raw runner output of a group.
* ``GET /ci/batches/<id>/manifest``           - machine-readable CI manifest.
"""
from __future__ import annotations

import json

from flask import (Blueprint, abort, jsonify, redirect, render_template,
                   request, url_for)

from . import ci_batch, config, database, discovery, partition

bp = Blueprint("ci", __name__)

#: Canonical verified chain shipped with samples/pollution (test_04 -> 05 -> 06).
#: Used only for the one-click sample affordance on the builder page; the real
#: constraint always comes from an item-wise verified job sequence or the
#: chain snapshotted in the submitted form.
SAMPLE_CHAIN_IDS = [
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
    "tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account",
]

_BATCH_STATUS_LABELS = {
    "conflict": "冲突·未试跑",
    "planned": "已计划",
    "running": "试跑中",
    "ready": "可供 CI",
    "failed": "未通过",
}
_GROUP_STATUS_LABELS = {
    "pending": "待运行",
    "running": "运行中",
    "pass": "通过",
    "fail": "失败",
    "timeout": "超时",
    "crashed": "崩溃",
}


@bp.route("/ci")
def index():
    test_ids = discovery.discover_test_ids()
    known = set(test_ids)
    sample_chain = [tid for tid in SAMPLE_CHAIN_IDS if tid in known]
    verified = [_verified_view(row) for row in database.list_verified_sequences()]

    initial_order: list[str] = []
    initial_forbidden: list[str] = []
    initial_limit: int | None = None
    source_job_id: int | None = None

    source_job = request.args.get("source_job", type=int)
    copy_batch = request.args.get("copy_batch", type=int)
    limit_arg = request.args.get("limit", type=int)

    if source_job is not None:
        job = database.get_job(source_job)
        if job is not None and job["status"] == "reproduced" and job["shortest_json"]:
            source_job_id = job["id"]
            initial_order = json.loads(job["shortest_json"])
            initial_forbidden = list(initial_order)
            initial_limit = 2

    if copy_batch is not None:
        batch = database.get_ci_batch(copy_batch)
        if batch is not None:
            initial_order = json.loads(batch["sequence_json"])
            forbidden = json.loads(batch["forbidden_json"] or "[]")
            initial_forbidden = forbidden[0] if forbidden else []
            source_job_id = batch["source_job_id"]
            initial_limit = batch["process_limit"]

    if limit_arg in partition.ALLOWED_PROCESS_LIMITS:
        initial_limit = limit_arg

    batches = [_batch_list_view(row) for row in database.list_ci_batches()]

    return render_template(
        "ci.html",
        test_ids=test_ids,
        verified=verified,
        batches=batches,
        initial_order=initial_order,
        initial_forbidden=initial_forbidden,
        initial_limit=initial_limit,
        source_job_id=source_job_id,
        sample_chain=sample_chain,
        default_timeout=config.DEFAULT_TIMEOUT,
        poll_ms=config.POLL_INTERVAL_MS,
        max_cases=partition.MAX_CASES,
        allowed_limits=partition.ALLOWED_PROCESS_LIMITS,
    )


@bp.route("/ci/batches", methods=["POST"])
def create_batch():
    data = request.get_json(silent=True) if request.is_json else None

    def _field(*names: str) -> str:
        """Read a scalar/csv value from a JSON body or the form, with aliases."""
        for name in names:
            if data is not None and name in data and data[name] is not None:
                value = data[name]
                if isinstance(value, (list, tuple)):
                    # Flat lists become comma-separated ids; nested lists are
                    # multi-chain payloads handled by the ``chains`` logic.
                    if all(isinstance(v, (str, int, float, bool)) for v in value):
                        return ",".join(str(v) for v in value)
                    continue
                return str(value)
            value = request.form.get(name)
            if value is not None and value != "":
                return value
        return ""

    order = partition.parse_csv_ids(_field(
        "sequence_order", "sequence", "cases_order", "order", "cases", "ids",
    ))
    try:
        order = partition.normalize_order(order)
        process_limit = partition.normalize_limit(
            _field("process_limit", "limit", "max_processes", "processes",
                   "workers", "parallel")
        )
        timeout_seconds = int(_field("timeout_seconds", "timeout") or config.DEFAULT_TIMEOUT)
    except (partition.PlanningError, ValueError) as exc:
        abort(400, str(exc))

    if not (1 <= timeout_seconds <= 3600):
        abort(400, "单次组超时必须在 1–3600 秒之间")

    known = set(discovery.discover_test_ids())
    unknown = [tid for tid in order if tid not in known]
    if unknown:
        abort(400, "未知用例 id：" + ", ".join(unknown))

    forbidden_raw = _field(
        "forbidden_order", "forbidden", "chain_order", "reproduction_order",
        "chain", "reproduction",
    )
    forbidden = partition.parse_csv_ids(forbidden_raw)
    source_job_id = request.form.get("source_job_id", type=int)
    if data is not None and data.get("source_job_id") is not None:
        try:
            source_job_id = int(data["source_job_id"])
        except (TypeError, ValueError):
            source_job_id = None

    # A JSON body may carry several forbidden chains as a list of lists.
    patterns: list[list[str]] = []
    if data is not None:
        chains = data.get("chains") or data.get("forbidden_chains")
        if isinstance(chains, list):
            for chain in chains:
                if isinstance(chain, (list, tuple)):
                    patterns.append([str(x).strip() for x in chain if str(x).strip()])
                elif isinstance(chain, str):
                    patterns.append(partition.parse_csv_ids(chain))
    if forbidden:
        patterns.insert(0, forbidden)

    # A verified sequence chosen from the library is the authoritative
    # forbidden reproduction chain.  Fall back to the stored shortest
    # sequence if the constraint field was not submitted.
    if not patterns and source_job_id is not None:
        job = database.get_job(source_job_id)
        if job is not None and job["shortest_json"]:
            patterns = [json.loads(job["shortest_json"])]

    plan = partition.plan_batch(order, patterns, process_limit)

    if not plan["ok"]:
        conflict = plan["conflict"]
        batch_id = database.create_ci_batch(
            sequence=order,
            forbidden=patterns,
            process_limit=process_limit,
            timeout_seconds=timeout_seconds,
            status=ci_batch.BATCH_CONFLICT,
            source_job_id=source_job_id,
            conflict=conflict,
            note=conflict["reason"],
        )
        return _redirect_detail(batch_id)

    batch_id = database.create_ci_batch_with_groups(
        sequence=order,
        forbidden=patterns,
        process_limit=process_limit,
        timeout_seconds=timeout_seconds,
        groups=plan["groups"],
        source_job_id=source_job_id,
        note=(f"已找到可行分组：{plan['group_count']} 个进程组，"
              "等待后台并行试跑。"),
    )
    return _redirect_detail(batch_id)


@bp.route("/ci/batches/<int:batch_id>")
def batch_detail(batch_id: int):
    batch = database.get_ci_batch(batch_id)
    if batch is None:
        abort(404)
    groups = [_group_view(row) for row in database.list_ci_groups(batch_id)]
    return render_template(
        "ci_batch.html",
        b=_batch_view(batch),
        groups=groups,
        poll_ms=config.POLL_INTERVAL_MS,
        batch_status_labels=_BATCH_STATUS_LABELS,
        group_status_labels=_GROUP_STATUS_LABELS,
    )


@bp.route("/ci/batches/<int:batch_id>/groups/<int:group_id>/output")
def group_output(batch_id: int, group_id: int):
    group = database.get_ci_group(group_id)
    if group is None or group["batch_id"] != batch_id:
        abort(404)
    return (group["output"] or "", 200,
            {"Content-Type": "text/plain; charset=utf-8"})


@bp.route("/ci/batches/<int:batch_id>/manifest")
def manifest(batch_id: int):
    batch = database.get_ci_batch(batch_id)
    if batch is None:
        abort(404)
    groups = database.list_ci_groups(batch_id)
    return jsonify(ci_batch.batch_summary(batch, groups))


def _redirect_detail(batch_id: int):
    return redirect(url_for("ci.batch_detail", batch_id=batch_id))


def _verified_view(row) -> dict:
    sequence = json.loads(row["shortest_json"]) if row["shortest_json"] else []
    verification = json.loads(row["verification_json"]) if row["verification_json"] else []
    all_necessary = bool(verification) and all(
        item.get("necessary") is True for item in verification
    )
    return {
        "job_id": row["id"],
        "target": row["target"],
        "sequence": sequence,
        "length": len(sequence),
        "all_necessary": all_necessary,
        "created_at": row["created_at"],
    }


def _batch_list_view(row) -> dict:
    view = dict(row)
    view["sequence"] = json.loads(row["sequence_json"])
    view["group_count"] = len(json.loads(row["plan_json"])) if row["plan_json"] else 0
    return view


def _batch_view(row) -> dict:
    view = dict(row)
    view["sequence"] = json.loads(row["sequence_json"])
    view["forbidden"] = json.loads(row["forbidden_json"] or "[]")
    view["plan"] = json.loads(row["plan_json"]) if row["plan_json"] else None
    view["conflict"] = (
        json.loads(row["conflict_json"]) if row["conflict_json"] else None
    )
    return view


def _group_view(row) -> dict:
    view = dict(row)
    view["cases"] = json.loads(row["cases_json"])
    view["result"] = json.loads(row["result_json"]) if row["result_json"] else None
    return view
