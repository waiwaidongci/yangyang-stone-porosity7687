"""Rule tests for neighbor-library gate, safety misses and dominance elimination."""
from types import SimpleNamespace

import pytest

from src.domain import catalog, neighbor
from src.domain.fixture import sample_rows


def rec(slice_id, *, measured=20.0, disagreement=0.5, review=None):
    return {
        "id": slice_id,
        "measured_porosity_pct": measured,
        "base_disagreement_pct": disagreement,
        "review": (disagreement >= neighbor.CAPILLARY_DISAGREEMENT
                   or measured >= neighbor.SATURATION_POROSITY) if review is None else review,
    }


# ---------------------------------------------------------------- gate

def test_gate_uses_original_threshold_boundary():
    assert neighbor.GATE_THRESHOLD == 3.5
    assert neighbor.gate_passes(3.5)
    assert neighbor.gate_passes(3.499999)
    assert not neighbor.gate_passes(3.500001)


# ------------------------------------------------------------- watch lists

def test_watchlists_anchor_to_measured_high_and_original_disagreement():
    base = [
        rec("hi-1", measured=28.0),          # exactly at saturation priority
        rec("hi-2", measured=31.2),
        rec("low", measured=19.0),
        rec("div-1", disagreement=2.7),      # exactly at repeat threshold
        rec("div-2", disagreement=4.1),
        rec("quiet", disagreement=1.0, measured=10.0),
    ]
    watches = neighbor.safety_watchlists(base)
    assert watches["saturation_ids"] == ["hi-1", "hi-2"]
    assert watches["capillary_ids"] == ["div-1", "div-2"]


def test_miss_counts_detect_dropped_flags_and_missing_records():
    base = [rec("hi", measured=30.0), rec("div", disagreement=3.3)]
    candidate = [
        rec("hi", review=False),                 # high-porosity slice no longer flagged
        # "div" absent from candidate output -> counted as a miss
    ]
    misses = neighbor.miss_counts(base, candidate)
    assert misses["saturation_misses"] == 1
    assert misses["saturation_miss_ids"] == ["hi"]
    assert misses["capillary_misses"] == 1
    assert misses["capillary_miss_ids"] == ["div"]


def test_candidate_keeps_watch_slices_when_review_flag_stays():
    base = [rec("hi", measured=30.0), rec("div", disagreement=3.3)]
    candidate = [rec("hi", review=True), rec("div", review=True)]
    misses = neighbor.miss_counts(base, candidate)
    assert misses["saturation_misses"] == 0
    assert misses["capillary_misses"] == 0


# ------------------------------------------------------------- dominance

def score(library_id, sat, cap, mae=1.0, kind="candidate", code=None):
    return {
        "library_id": library_id,
        "library_code": code or library_id,
        "library_name": library_id,
        "kind": kind,
        "reference_count": 10,
        "reference_ids": [],
        "holdout_mae": mae,
        "gate_threshold": 3.5,
        "gate_passed": mae <= 3.5,
        "saturation_misses": sat,
        "capillary_misses": cap,
        "saturation_miss_ids": [],
        "capillary_miss_ids": [],
    }


def test_dominance_requires_strict_improvement_on_one_axis():
    a = score("a", 0, 0)
    b = score("b", 1, 0)
    assert neighbor.dominates(a, b)          # one side strictly fewer, other equal
    assert not neighbor.dominates(b, a)
    c = score("c", 0, 1)
    assert neighbor.dominates(a, c)         # strict on capillary axis
    equal = score("eq", 0, 0)
    assert not neighbor.dominates(a, equal)  # identical vectors: neither eliminates


def test_elimination_matches_brief_tournament_outcome():
    # winner has zero misses on both safety axes; all ordinary archives lose.
    scores = [
        score("winner", 0, 0, mae=2.8),
        score("compact", 1, 0, mae=0.9),     # lower MAE but one saturation miss
        score("wide", 1, 0, mae=0.85),
        score("shared", 1, 1, mae=1.1),
        score("tradeoff", 1, 2, mae=0.7),   # worse on both safety axes
        score("drift", 0, 0, mae=6.67),     # fails the gate, excluded earlier
    ]
    decision = neighbor.select_from_scores(scores)
    assert decision["gate_failed"][0]["library_code"] == "drift"
    assert decision["frontier_ids"] == ["winner"]
    eliminated = {item["library_code"]: item["eliminated_by_code"]
                  for item in decision["eliminated"]}
    assert eliminated == {"compact": "winner", "wide": "winner",
                          "shared": "winner", "tradeoff": "winner"}
    # Unique non-dominated survivor is installed.
    assert decision["chosen_library_id"] == "winner"
    assert decision["choice_basis"] == "unique_pareto"
    assert decision["install_library_id"] == "winner"


def test_tradeoff_frontier_is_ranked_by_saturation_then_capillary_then_mae():
    scores = [score("cap-better", 1, 0, mae=0.8),
              score("sat-better", 0, 1, mae=0.9)]
    decision = neighbor.select_from_scores(scores)
    assert set(decision["frontier_ids"]) == {"cap-better", "sat-better"}
    # Saturation post is the first safety axis in the handover brief.
    assert decision["chosen_library_id"] == "sat-better"
    assert decision["choice_basis"] == "frontier_safety_rank"
    ranked = decision["candidates"]
    assert [row["library_id"] for row in ranked if row["rank"]] == ["sat-better", "cap-better"]


def test_no_eligible_library_falls_back_to_original():
    scores = [score("bad-1", 0, 0, mae=4.0), score("bad-2", 2, 2, mae=3.9)]
    decision = neighbor.select_from_scores(scores, original_library_id="orig")
    assert decision["chosen_library_id"] is None
    assert decision["choice_basis"] == "no_installable_library"
    assert decision["fallback_library_id"] == "orig"
    assert len(decision["gate_failed"]) == 2


def test_original_library_is_never_eliminated_as_candidate():
    scores = [score("orig", 1, 0, kind="original"),
              score("cand", 0, 0)]
    decision = neighbor.select_from_scores(scores, original_library_id="orig")
    assert decision["chosen_library_id"] == "cand"
    assert all(row["library_id"] != "orig" for row in decision["candidates"])


def test_is_selectable_refuses_dominated_and_gate_failed():
    decision = neighbor.select_from_scores([
        score("winner", 0, 0), score("loser", 1, 0), score("broken", 1, 1, mae=5.0)
    ])
    assert neighbor.is_selectable(decision, "winner")
    assert not neighbor.is_selectable(decision, "loser")
    assert not neighbor.is_selectable(decision, "broken")
    assert not neighbor.is_selectable(decision, "ghost")


# ------------------------------------------------------- real fixture catalog

def test_demo_catalog_selection_is_deterministic_and_selects_safety_core():
    rows = sample_rows()
    specs = catalog.demo_library_specs(rows)
    codes = {spec["code"] for spec in specs}
    assert {catalog.ORIGINAL_CODE, catalog.SAFETY_CORE_CODE, catalog.DRIFT_CODE} <= codes

    params = SimpleNamespace(meta_alpha=2.0)
    first = neighbor.build_selection(rows, params, specs)
    second = neighbor.build_selection(rows, params, specs)
    assert first["chosen_library_id"] == catalog.SAFETY_CORE_CODE
    assert first["chosen_library_id"] == second["chosen_library_id"]

    by_code = {row["library_code"]: row for row in first["candidates"]}
    safety = by_code[catalog.SAFETY_CORE_CODE]
    assert safety["gate_passed"] is True
    assert safety["saturation_misses"] == 0
    assert safety["capillary_misses"] == 0
    assert safety["eliminated"] is False

    drift_failed = next(item for item in first["gate_failed"]
                        if item["library_code"] == catalog.DRIFT_CODE)
    assert drift_failed["holdout_mae"] > neighbor.GATE_THRESHOLD

    # The original baseline itself misses the hard high-porosity slice 022.
    original = first["original_score"]
    assert original["saturation_misses"] >= 1
    assert "stone-poro-022" in original["saturation_miss_ids"]
    assert original["capillary_misses"] == 0
