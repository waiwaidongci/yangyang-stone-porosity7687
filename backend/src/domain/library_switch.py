"""Facade for the neighbor-library switch decision and slot desk.

The canonical implementations live in :mod:`src.domain.neighbor` (gate, safety
misses, Pareto elimination and selection) and :mod:`src.domain.rack`
(shared-slot accounting and confirmation-ordered closure/installation). This
module re-exports them under the handover vocabulary used by the shift brief so
callers and tests can import the whole feature from one place.
"""
from src.domain.neighbor import (
    CANDIDATE_KIND,
    GATE_THRESHOLD,
    ORIGINAL_KIND,
    SATURATION_POROSITY,
    CAPILLARY_DISAGREEMENT,
    build_selection,
    dominates,
    eliminate_dominated,
    gate_passes,
    is_selectable,
    library_key,
    miss_counts,
    safety_watchlists,
    score_library,
    select_from_scores,
)
from src.domain.rack import (
    HandoverDesk,
    OrderNotFound,
    SlotCapacityExceeded,
    SlotRack,
    install_capacity_report,
    order_pinned_slices,
    post_install_slice_set,
    run_confirmed_in_order,
    union_slice_ids,
)

# Vocabulary aliases.
select_libraries = select_from_scores
choose_installation = select_from_scores
evaluate_batch_selection = build_selection
LibrarySlotDesk = HandoverDesk
ConfirmationDesk = HandoverDesk
SlotLedger = HandoverDesk

__all__ = [
    "GATE_THRESHOLD", "SATURATION_POROSITY", "CAPILLARY_DISAGREEMENT",
    "ORIGINAL_KIND", "CANDIDATE_KIND",
    "gate_passes", "safety_watchlists", "miss_counts", "score_library",
    "dominates", "eliminate_dominated", "select_from_scores", "build_selection",
    "is_selectable", "library_key",
    "select_libraries", "choose_installation", "evaluate_batch_selection",
    "HandoverDesk", "SlotRack", "LibrarySlotDesk", "ConfirmationDesk", "SlotLedger",
    "SlotCapacityExceeded", "OrderNotFound",
    "install_capacity_report", "union_slice_ids", "order_pinned_slices",
    "post_install_slice_set", "run_confirmed_in_order",
]
