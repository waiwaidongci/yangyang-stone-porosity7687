"""Tests for slot dedup, confirmation ordering and idempotent order closure."""
import threading

import pytest

from src.domain import rack


def test_shared_reference_slice_occupies_one_slot():
    desk = rack.HandoverDesk(capacity=10, original_library_id="orig",
                             original_slice_ids=["a", "b", "c", "d", "e", "f", "g", "h"])
    # Open order pinned to the same original references -> no new distinct slots.
    desk.open_order("O1", "orig", ["a", "b", "c", "d", "e", "f", "g", "h"])
    assert desk.occupied_slots() == 8

    # Candidate shares a,b,c with the open order/original and adds x,y.
    result = desk.install_library("C1", ["a", "b", "c", "x", "y"])
    assert result["installed"] is True
    install = result["event"]["result"]
    assert install["shared_with_open_orders"] == 3
    assert install["new_slots"] == 2
    assert install["occupied_slots"] == 10
    assert desk.active_library_id == "C1"
    snap = desk.snapshot()
    assert snap["reservations"]["library:C1"] == ["a", "b", "c", "x", "y"]
    assert len(set().union(*(set(v) for v in snap["reservations"].values()))) == 10


def test_install_is_skipped_when_post_switch_union_exceeds_capacity():
    desk = rack.HandoverDesk(capacity=9, original_library_id="orig",
                             original_slice_ids=[f"o{i}" for i in range(8)])
    desk.open_order("O1", "orig", [f"o{i}" for i in range(8)])
    result = desk.install_library("C1", [f"o{i}" for i in range(8)] + ["x", "y"])
    assert result["installed"] is False
    event = result["event"]
    assert event["status"] == rack.STATUS_SKIPPED
    assert event["result"]["reason"] == "slot_capacity"
    assert event["result"]["required_slots"] == 10
    # Incumbent stays in place and no reservation was mutated.
    assert desk.active_library_id == "orig"
    assert desk.occupied_slots() == 8


def test_close_then_install_ordering_determines_outcome():
    """The same two intents produce opposite results depending on confirmation order."""
    orig_ids = [f"o{i}" for i in range(8)]
    # Candidate has 8 brand-new slices plus one shared original slice:
    # 9 distinct refs; with the open order's 8 pins still present the union
    # is 16 and over capacity 9; after the close releases the order pin the
    # post-switch set is just the candidate's 9 slices and fits.
    candidate_ids = [f"c{i}" for i in range(8)] + ["o0"]

    # Order A: close confirmed first (seq 1), install second (seq 2).
    close_first = rack.HandoverDesk(capacity=9, original_library_id="orig",
                                    original_slice_ids=orig_ids)
    close_first.open_order("O1", "orig", orig_ids)
    close_first.submit(rack.KIND_ORDER_CLOSE, "O1", {"order_id": "O1"})
    close_first.submit(rack.KIND_LIBRARY_INSTALL, "C1",
                       {"library_id": "C1", "slice_ids": candidate_ids})
    events_a = close_first.drain()
    assert [e["kind"] for e in events_a if e["status"] != "confirmed"]
    close_ev = next(e for e in events_a if e["kind"] == rack.KIND_ORDER_CLOSE)
    install_ev = next(e for e in events_a if e["kind"] == rack.KIND_LIBRARY_INSTALL)
    assert close_ev["result"]["replayed"] is False
    assert install_ev["status"] == rack.STATUS_APPLIED
    assert install_ev["result"]["installed"] is True
    assert close_first.active_library_id == "C1"
    # The closed order still reads back the original library it used.
    assert close_first.read_order_library("O1")["library_id"] == "orig"

    # Order B: install confirmed first (seq 1) while O1 is still open and pinned.
    install_first = rack.HandoverDesk(capacity=9, original_library_id="orig",
                                       original_slice_ids=orig_ids)
    install_first.open_order("O1", "orig", orig_ids)
    install_first.submit(rack.KIND_LIBRARY_INSTALL, "C1",
                          {"library_id": "C1", "slice_ids": candidate_ids})
    install_first.submit(rack.KIND_ORDER_CLOSE, "O1", {"order_id": "O1"})
    events_b = install_first.drain()
    install_ev_b = next(e for e in events_b if e["kind"] == rack.KIND_LIBRARY_INSTALL)
    close_ev_b = next(e for e in events_b if e["kind"] == rack.KIND_ORDER_CLOSE)
    assert install_ev_b["status"] == rack.STATUS_SKIPPED
    assert install_ev_b["result"]["reason"] == "slot_capacity"
    assert install_first.active_library_id == "orig"
    # The later close still runs and releases the order owner.
    assert close_ev_b["status"] == rack.STATUS_APPLIED
    assert install_first.get_order("O1").status == rack.ORDER_CLOSED


def test_retry_close_does_not_free_slots_twice():
    desk = rack.HandoverDesk(capacity=10, original_library_id="orig",
                             original_slice_ids=["a"])
    # Order owns two slices not held by the library placement.
    desk.open_order("O1", "orig", ["a", "b", "c"])
    assert desk.occupied_slots() == 3

    first = desk.close_order("O1")
    assert first["event"]["result"]["replayed"] is False
    assert first["event"]["result"]["slots_freed"] == 2  # b and c released at union level
    assert desk.occupied_slots() == 1

    second = desk.close_order("O1")
    assert second["event"]["result"]["replayed"] is True
    assert second["event"]["result"]["slots_freed"] == 0
    assert desk.occupied_slots() == 1
    assert desk.get_order("O1").replay_count == 1

    # Same idempotency key returns the original confirmation event.
    ev1 = desk.apply_now(rack.KIND_ORDER_CLOSE, "O2", {"order_id": "O2"}, idempotency_key="close-k")
    ev2 = desk.apply_now(rack.KIND_ORDER_CLOSE, "O2", {"order_id": "O2"}, idempotency_key="close-k")
    assert ev1["confirmation_seq"] == ev2["confirmation_seq"]


def test_order_readback_always_reports_its_own_library_after_switch():
    desk = rack.HandoverDesk(capacity=100, original_library_id="orig",
                             original_slice_ids=[f"o{i}" for i in range(5)])
    desk.open_order("OLD", "orig", [f"o{i}" for i in range(5)])
    desk.install_library("NEW", [f"n{i}" for i in range(5)])
    desk.open_order("NEWO", "NEW", [f"n{i}" for i in range(5)])
    assert desk.read_order_library("OLD")["library_id"] == "orig"
    assert desk.read_order_library("NEWO")["library_id"] == "NEW"
    assert desk.snapshot()["active_library_id"] == "NEW"


def test_concurrent_closes_and_installs_keep_ledger_consistent():
    desk = rack.HandoverDesk(capacity=1000, original_library_id="orig",
                             original_slice_ids=["base"])
    for i in range(20):
        desk.open_order(f"O{i}", "orig", [f"base", f"uniq-{i}"])

    errors = []

    def close_many():
        try:
            for i in range(20):
                desk.close_order(f"O{i}")
                desk.close_order(f"O{i}")  # retries must be safe
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    def install_many():
        try:
            for j in range(5):
                desk.install_library(f"C{j}", [f"c{j}-{k}" for k in range(20)])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=close_many), threading.Thread(target=install_many)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    # Every order ended closed; retries never resurrected reservations.
    assert all(order.status == rack.ORDER_CLOSED for order in desk.orders.values())
    # Slot invariant: the distinct union never exceeds capacity.
    assert desk.occupied_slots() <= desk.capacity
    # Exactly one library placement owner exists (the last successful install).
    library_owners = [owner for owner in desk.reservations if owner.startswith("library:")]
    assert len(library_owners) == 1


def test_capacity_must_be_positive():
    with pytest.raises(rack.DeskError):
        rack.HandoverDesk(capacity=0)
