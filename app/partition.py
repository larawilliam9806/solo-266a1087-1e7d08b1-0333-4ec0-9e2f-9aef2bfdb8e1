"""CI 分批（进程分片）约束求解。

顺序依赖修复之前，CI 仍需按既定顺序跑齐这批用例。本模块把一个**有序**的
用例批次划分到 ``k`` 个独立进程组（``k`` 只能是 2 或 3，是“可用进程数
上限”）：

* 每个用例恰好属于一个组；
* 组内严格沿用批次输入顺序（每个组都是原序列的一个子序列）；
* 任何一组都不得按原复现顺序完整包含某条**已逐项验证的复现序列**
  （复现序列是有序 id 列表，判定方式为子序列匹配，允许中间隔着其他用例）。

一旦某个组在单进程内跑完了整条复现链，模块级共享状态污染就会在该组内
重现失败；把链条拆到不同进程组后，每个组的独立解释器 + 临时目录都是干净
状态，污染无法跨组传递。

规模上限 12、组上限 3，直接枚举每个用例的组归属（最坏 ``3**12 = 531441``
种）即可，无需复杂 CSP。可行方案中选择**组数恰为 min(k, n)、组大小最均衡、
归属元组字典序最小**的确定性分组，便于网页展示与自测复现。
"""
from __future__ import annotations

from itertools import product
from typing import Sequence

#: 单个 CI 批次允许的最大不同用例数（需求硬约束）。
MAX_CASES = 12

#: 网页允许选择的可用进程数上限。
ALLOWED_PROCESS_LIMITS: tuple[int, ...] = (2, 3)


class PlanningError(ValueError):
    """批次输入不合法（为空、超量、取值非法等）。"""


def parse_csv_ids(raw: str | None) -> list[str]:
    """Parse a comma-separated id field, trimming and de-duplicating.

    The web editor already prevents duplicates; the server keeps the same
    lenient de-duplication convention as the minimizer's prefix field.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        tid = part.strip()
        if tid and tid not in seen:
            seen.add(tid)
            ordered.append(tid)
    return ordered


def normalize_order(ids: Sequence[str]) -> list[str]:
    """Validate an ordered id list (distinct, non-empty, within the cap).

    Unlike :func:`parse_csv_ids` this rejects duplicates instead of silently
    dropping them, so programmatic callers get an explicit error.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        tid = str(raw).strip()
        if not tid:
            continue
        if tid in seen:
            raise PlanningError(
                f"用例重复：{tid}；每批最多 {MAX_CASES} 个**不同**用例"
            )
        seen.add(tid)
        ordered.append(tid)
    if not ordered:
        raise PlanningError("请至少指定 1 个用例的执行顺序")
    if len(ordered) > MAX_CASES:
        raise PlanningError(
            f"每批最多 {MAX_CASES} 个不同用例，当前指定了 {len(ordered)} 个"
        )
    return ordered


def normalize_limit(process_limit: int | str) -> int:
    """Validate the process cap (only 2 or 3)."""
    try:
        limit = int(process_limit)
    except (TypeError, ValueError) as exc:
        raise PlanningError("可用进程数上限必须是 2 或 3") from exc
    if limit not in ALLOWED_PROCESS_LIMITS:
        raise PlanningError("可用进程数上限只能是 2 或 3")
    return limit


def is_subsequence(needle: Sequence[str], haystack: Sequence[str]) -> bool:
    """Return True if ``needle`` appears in ``haystack`` in order.

    Matching is by dotted test id with arbitrary gaps (subsequence, not
    contiguous substring), which is exactly "按原复现顺序包含一条完整序列".
    """
    if not needle:
        return False
    pos = 0
    for item in haystack:
        if pos < len(needle) and item == needle[pos]:
            pos += 1
            if pos == len(needle):
                return True
    return False


def group_contains_any_sequence(group: Sequence[str],
                                forbidden: Sequence[Sequence[str]]) -> bool:
    """Whether ``group`` contains any forbidden reproduction sequence."""
    for pattern in forbidden:
        if pattern and is_subsequence(pattern, group):
            return True
    return False


def find_partition(sequence: Sequence[str],
                   forbidden: Sequence[Sequence[str]],
                   process_limit: int) -> list[list[str]] | None:
    """Find the canonical feasible partition, or ``None`` if impossible.

    The returned list has exactly ``min(process_limit, len(sequence))``
    non-empty groups; every sequence element appears exactly once and each
    group preserves the input order.  When no assignment satisfies the
    containment constraints the result is ``None`` (conflict).
    """
    limit = normalize_limit(process_limit)
    seq = list(sequence)
    n = len(seq)
    if n == 0:
        return []

    patterns = [list(p) for p in forbidden if p]
    group_count = min(limit, n)

    best_groups: list[list[str]] | None = None
    best_key: tuple | None = None

    # assignment[i] = group label of sequence position i.
    for assignment in product(range(group_count), repeat=n):
        # Every group must be non-empty: the cap is an upper bound on the
        # number of *processes*, and we use exactly min(cap, n) groups so the
        # chosen cap is reflected in the plan.  Splitting a safe group can
        # never create a forbidden containment, so an <=cap solution always
        # yields such a partition when n >= group_count.
        if len(set(assignment)) != group_count:
            continue

        groups: list[list[str]] = [[] for _ in range(group_count)]
        for index, label in enumerate(assignment):
            groups[label].append(seq[index])

        if any(group_contains_any_sequence(group, patterns) for group in groups):
            continue

        sizes = [len(group) for group in groups]
        # Most balanced first (minimize sum of squares), then smallest
        # largest group, then lexicographically smallest assignment.
        key = (sum(size * size for size in sizes), max(sizes), assignment)
        if best_key is None or key < best_key:
            best_key = key
            best_groups = [list(group) for group in groups]

    return best_groups


def validate_partition(sequence: Sequence[str],
                       groups: Sequence[Sequence[str]],
                       forbidden: Sequence[Sequence[str]]) -> list[str]:
    """Check a proposed partition; return a list of problems (empty = OK).

    Used by self-tests and as a defensive guard before execution.
    """
    problems: list[str] = []
    flat = [tid for group in groups for tid in group]
    if len(flat) != len(sequence):
        problems.append(
            f"分组覆盖 {len(flat)} 个用例，批次共 {len(sequence)} 个"
        )
    if sorted(flat) != sorted(sequence):
        problems.append("分组没有做到每个用例恰好分到一组（有遗漏或重复）")
    if len(set(flat)) != len(flat):
        problems.append("同一用例被分到了多个组")
    for gi, group in enumerate(groups):
        positions = [sequence.index(tid) for tid in group if tid in sequence]
        if positions != sorted(positions):
            problems.append(f"第 {gi + 1} 组没有沿用输入顺序")
        if group_contains_any_sequence(group, forbidden):
            problems.append(f"第 {gi + 1} 组完整包含了一条复现序列")
    return problems


def build_conflict(sequence: Sequence[str],
                   forbidden: Sequence[Sequence[str]],
                   process_limit: int,
                   alternative_limit: int | None) -> dict:
    """Build the machine-readable + human-readable conflict payload."""
    singleton = next((list(p) for p in forbidden if len(p) == 1), None)
    if singleton is not None:
        reason = (
            f"复现序列 {singleton[0]} 只包含 1 个用例：该用例无论被分到哪一组，"
            "那一组都会完整包含这条复现序列，因此在 2 或 3 个进程上限下都"
            "无法分组。请先修复该用例本身的失败，或将其从本批次移除。"
        )
    elif process_limit == 2 and alternative_limit == 3:
        reason = (
            "在最多 2 个进程组下，已验证复现序列的拆分约束相互冲突"
            "（存在重叠的复现链，无法用 2 组同时拆开）；改用 3 个进程上限"
            "可以找到可行分组。"
        )
    else:
        reason = (
            f"在最多 {process_limit} 个进程组下，不存在满足“任何一组都不完整"
            "包含已验证复现序列”的分组。请调整用例顺序、增删用例，或提高"
            "可用进程数上限后重试。"
        )
    return {
        "reason": reason,
        "tried_limit": process_limit,
        "alternative_limit": alternative_limit,
        "constraints": [list(p) for p in forbidden],
        "sequence": list(sequence),
    }


def plan_batch(sequence: Sequence[str],
               forbidden: Sequence[Sequence[str]] | None,
               process_limit: int | str) -> dict:
    """End-to-end planning entry point used by the web route and tests.

    Returns a dict with ``ok`` and either ``groups`` or ``conflict``.
    """
    seq = normalize_order(sequence)
    limit = normalize_limit(process_limit)
    patterns = [list(p) for p in (forbidden or []) if p]

    groups = find_partition(seq, patterns, limit)
    if groups is not None:
        return {
            "ok": True,
            "groups": groups,
            "group_count": len(groups),
            "process_limit": limit,
            "forbidden": patterns,
            "conflict": None,
        }

    alternative = None
    if limit == 2:
        if find_partition(seq, patterns, 3) is not None:
            alternative = 3
    conflict = build_conflict(seq, patterns, limit, alternative)
    return {
        "ok": False,
        "groups": None,
        "group_count": 0,
        "process_limit": limit,
        "forbidden": patterns,
        "conflict": conflict,
    }
