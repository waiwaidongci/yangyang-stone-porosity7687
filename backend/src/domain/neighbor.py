"""Choose one neighbor library (近邻库) for the shift-handover stack.

The module is deliberately free of database and HTTP concerns so the handover
rules can be unit-tested with plain dictionaries. The sklearn-backed scoring
lives in :mod:`src.domain.algorithm`; this module owns the decision rules from
the shift brief:

* Only the stacking model's reference slices are swapped; every candidate is
  scored on the same fixed batch holdout.
* The holdout mean absolute error must pass the original gate
  (:data:`src.domain.decision.RULE` threshold, ``3.5``).
* Two safety miss counts are anchored to the *original* library's records:

  - ``saturation_misses``: measured high-porosity slices
    (``measured_porosity_pct >= PRIORITY_POROSITY``) that the candidate no
    longer flags for the saturation re-verification bench;
  - ``capillary_misses``: slices with large disagreement between the original
    two base routes (``base_disagreement_pct >= REPEAT_DISAGREEMENT``) that
    the candidate no longer flags for the capillary/absorption re-test bench.

  A slice counts as caught whenever the candidate record carries the same
  ``review`` safety flag produced by :func:`src.domain.algorithm.evaluate`.
* Among gate-passing libraries, a library that has strictly fewer misses on
  one axis and no more on the other dominates the worse library, which is
  eliminated. The remaining frontier is ranked deterministically; the slot
  desk then decides whether the choice can actually be installed and the
  caller falls back to the original library when nothing fits.
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

from src.domain import algorithm, decision


GATE_THRESHOLD: float = float(decision.RULE["threshold"])
SATURATION_POROSITY: float = float(algorithm.PRIORITY_POROSITY)
CAPILLARY_DISAGREEMENT: float = float(algorithm.REPEAT_DISAGREEMENT)

ORIGINAL_KIND = "original"
CANDIDATE_KIND = "candidate"

# Ranking order for non-dominated trade-offs: the saturation post is named
# first in the handover brief, then the capillary post, then raw accuracy.
RANK_KEYS = ("saturation_misses", "capillary_misses", "holdout_mae", "library_code")


def as_id(value: Any) -> str:
    """Normalize UUID/object identifiers to stable JSON-safe strings."""
    return str(value)


def library_key(library: dict[str, Any]) -> str:
    """Stable identity for a library: database id when present, else its code."""
    return as_id(library.get("id") or library.get("code") or library.get("name"))


def gate_passes(holdout_mae: float, threshold: float = GATE_THRESHOLD) -> bool:
    """The candidate's same-batch holdout MAE must not exceed the original gate."""
    return float(holdout_mae) <= float(threshold)


def safety_watchlists(
    base_records: Sequence[dict[str, Any]],
    saturation_threshold: float = SATURATION_POROSITY,
    disagreement_threshold: float = CAPILLARY_DISAGREEMENT,
) -> dict[str, list[str]]:
    """Return the fixed safety watch lists derived from the original run."""
    saturation_ids = [
        record["id"]
        for record in base_records
        if float(record["measured_porosity_pct"]) >= saturation_threshold
    ]
    capillary_ids = [
        record["id"]
        for record in base_records
        if float(record["base_disagreement_pct"]) >= disagreement_threshold
    ]
    return {"saturation_ids": saturation_ids, "capillary_ids": capillary_ids}


def _candidate_flag(candidate_by_id: dict[str, dict[str, Any]], slice_id: str) -> bool:
    record = candidate_by_id.get(slice_id)
    if record is None:
        # A watch slice absent from the candidate's holdout output is a miss.
        return False
    return bool(record.get("review"))


def miss_counts(
    base_records: Sequence[dict[str, Any]],
    candidate_records: Sequence[dict[str, Any]],
    watchlists: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Count safety watch slices the candidate fails to keep flagged."""
    watches = watchlists or safety_watchlists(base_records)
    candidate_by_id = {record["id"]: record for record in candidate_records}

    saturation_miss_ids = [
        slice_id for slice_id in watches["saturation_ids"]
        if not _candidate_flag(candidate_by_id, slice_id)
    ]
    capillary_miss_ids = [
        slice_id for slice_id in watches["capillary_ids"]
        if not _candidate_flag(candidate_by_id, slice_id)
    ]
    return {
        "saturation_watch_ids": list(watches["saturation_ids"]),
        "capillary_watch_ids": list(watches["capillary_ids"]),
        "saturation_misses": len(saturation_miss_ids),
        "capillary_misses": len(capillary_miss_ids),
        "saturation_miss_ids": saturation_miss_ids,
        "capillary_miss_ids": capillary_miss_ids,
    }


def score_library(
    library: dict[str, Any],
    base_records: Sequence[dict[str, Any]],
    candidate_report: dict[str, Any],
    watchlists: dict[str, list[str]] | None = None,
    threshold: float = GATE_THRESHOLD,
) -> dict[str, Any]:
    """Build the comparable score row for one candidate evaluation report."""
    metrics = candidate_report["metrics"]
    misses = miss_counts(base_records, candidate_report["records"], watchlists)
    mae = float(metrics["holdout_mae"])
    reference_ids = candidate_report.get("diagnostics", {}).get("reference_library", {}).get(
        "reference_ids", [row["id"] for row in library.get("rows", [])]
    )
    return {
        "library_id": library_key(library),
        "library_code": library.get("code", library_key(library)),
        "library_name": library.get("name", library.get("code", library_key(library))),
        "kind": library.get("kind", CANDIDATE_KIND),
        "reference_count": int(library.get("reference_count", len(library.get("rows", reference_ids)))),
        "reference_ids": list(reference_ids),
        "holdout_mae": mae,
        "gate_threshold": float(threshold),
        "gate_passed": gate_passes(mae, threshold),
        **misses,
    }


def dominates(better: dict[str, Any], worse: dict[str, Any]) -> bool:
    """Weak Pareto dominance with a strict improvement on at least one axis."""
    sat_b = int(better["saturation_misses"])
    cap_b = int(better["capillary_misses"])
    sat_w = int(worse["saturation_misses"])
    cap_w = int(worse["capillary_misses"])
    return (
        sat_b <= sat_w
        and cap_b <= cap_w
        and (sat_b < sat_w or cap_b < cap_w)
    )


def _score_rank_key(score: dict[str, Any]) -> tuple[Any, ...]:
    return (
        int(score["saturation_misses"]),
        int(score["capillary_misses"]),
        float(score["holdout_mae"]),
        str(score["library_code"]),
    )


def eliminate_dominated(scores: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Remove every score dominated by another score in the set.

    Returns ``(survivors, eliminations)``. Each elimination records the
    deterministically chosen dominating library. Equal miss vectors never
    eliminate each other because the brief requires one side to be strictly
    fewer.
    """
    survivors: list[dict[str, Any]] = []
    eliminations: list[dict[str, Any]] = []
    ordered = sorted(scores, key=_score_rank_key)
    for candidate in scores:
        dominators = [other for other in ordered if other["library_id"] != candidate["library_id"]
                      and dominates(other, candidate)]
        if dominators:
            champion = min(dominators, key=_score_rank_key)
            eliminations.append({
                "library_id": candidate["library_id"],
                "library_code": candidate["library_code"],
                "reason": "dominated",
                "eliminated_by": champion["library_id"],
                "eliminated_by_code": champion["library_code"],
                "misses": {
                    "saturation_misses": candidate["saturation_misses"],
                    "capillary_misses": candidate["capillary_misses"],
                },
                "dominator_misses": {
                    "saturation_misses": champion["saturation_misses"],
                    "capillary_misses": champion["capillary_misses"],
                },
            })
        else:
            survivors.append(candidate)
    survivors.sort(key=_score_rank_key)
    return survivors, eliminations


def select_from_scores(
    scores: Sequence[dict[str, Any]],
    threshold: float = GATE_THRESHOLD,
    original_library_id: str | None = None,
) -> dict[str, Any]:
    """Apply gate -> dominance elimination -> deterministic single choice.

    Input scores are comparable rows produced by :func:`score_library` (or
    equivalent plain dictionaries). The original/incumbent library is excluded
    from candidate elimination even if its score is present; it is the
    fallback reported by the caller.
    """
    candidate_scores = [
        score for score in scores
        if score.get("kind", CANDIDATE_KIND) != ORIGINAL_KIND
        and (original_library_id is None or score["library_id"] != as_id(original_library_id))
    ]
    gate_failed = [
        {
            "library_id": score["library_id"],
            "library_code": score["library_code"],
            "holdout_mae": float(score["holdout_mae"]),
            "gate_threshold": float(threshold),
            "reason": "holdout_mae_over_gate",
        }
        for score in candidate_scores
        if not gate_passes(float(score["holdout_mae"]), threshold)
    ]
    eligible = [score for score in candidate_scores if gate_passes(float(score["holdout_mae"]), threshold)]
    survivors, eliminations = eliminate_dominated(eligible)

    eliminated_ids = {item["library_id"] for item in eliminations}
    ranked = []
    for rank, score in enumerate(survivors):
        row = dict(score)
        row["rank"] = rank + 1
        row["eliminated"] = False
        ranked.append(row)
    for score in eligible:
        if score["library_id"] in eliminated_ids:
            row = dict(score)
            row["rank"] = None
            row["eliminated"] = True
            ranked.append(row)
    ranked.sort(key=lambda row: (row["rank"] is None, row["rank"] or 0, _score_rank_key(row)))

    if survivors:
        chosen = survivors[0]
        basis = "unique_pareto" if len(survivors) == 1 else "frontier_safety_rank"
        chosen_id = chosen["library_id"]
    else:
        chosen_id = None
        basis = "no_installable_library"

    return {
        "gate_threshold": float(threshold),
        "original_library_id": as_id(original_library_id) if original_library_id is not None else None,
        "candidates": ranked,
        "gate_failed": gate_failed,
        "eliminated": eliminations,
        "frontier_ids": [score["library_id"] for score in survivors],
        "chosen_library_id": chosen_id,
        "choice_basis": basis,
        "fallback_library_id": as_id(original_library_id) if original_library_id is not None else None,
        "install_library_id": chosen_id,
    }


def build_selection(
    rows: Sequence[dict[str, Any]],
    params: Any,
    libraries: Sequence[dict[str, Any]],
    original_library_id: str | None = None,
    threshold: float = GATE_THRESHOLD,
) -> dict[str, Any]:
    """Run the full deterministic evaluation + selection for a batch.

    ``libraries`` are plain dictionaries with ``id``, ``code``, ``name``,
    optional ``kind`` and ``rows`` (observation dictionaries). The first
    library with ``kind='original'`` (or ``original_library_id``) is used as
    the incumbent and its direct batch evaluation anchors the watch lists;
    when no original library is supplied the batch's own stacking run is the
    baseline.
    """
    # Fit the unchanged stacking model once; every candidate only swaps the
    # local neighbor route's references and reuses this fit's linear route and
    # meta coefficients.
    fit = algorithm.fit_stack(rows, params)
    fit["rows"] = rows
    base_report = algorithm.evaluate(rows, params, fit=fit)
    watchlists = safety_watchlists(base_report["records"])

    original = None
    if original_library_id is not None:
        original = next(
            (lib for lib in libraries if library_key(lib) == as_id(original_library_id)), None
        )
    if original is None:
        original = next((lib for lib in libraries if lib.get("kind") == ORIGINAL_KIND), None)

    scores: list[dict[str, Any]] = []
    original_score: dict[str, Any] | None = None
    if original is not None and original.get("rows"):
        original_report = algorithm.evaluate_reference_library(
            rows, params, original["rows"], library_id=library_key(original), fit=fit
        )
        original_score = score_library(
            original, base_report["records"], original_report, watchlists, threshold
        )
        original_score["kind"] = ORIGINAL_KIND
        scores.append(original_score)

    for library in libraries:
        if original is not None and library_key(library) == library_key(original):
            continue
        report = algorithm.evaluate_reference_library(
            rows, params, library["rows"], library_id=library_key(library), fit=fit
        )
        scores.append(score_library(library, base_report["records"], report, watchlists, threshold))

    decision = select_from_scores(scores, threshold=threshold, original_library_id=(
        library_key(original) if original is not None else original_library_id
    ))
    decision["watchlists"] = watchlists
    decision["baseline_metrics"] = base_report["metrics"]
    decision["baseline_records"] = base_report["records"]
    if original_score is not None:
        decision["original_score"] = original_score
    return decision


def is_selectable(decision: dict[str, Any], library_id: str) -> bool:
    """True when a library may be installed: gate-passing and not eliminated."""
    library_id = as_id(library_id)
    if decision.get("chosen_library_id") == library_id:
        return True
    return any(
        row["library_id"] == library_id and not row.get("eliminated") and row.get("gate_passed")
        for row in decision.get("candidates", [])
    )
