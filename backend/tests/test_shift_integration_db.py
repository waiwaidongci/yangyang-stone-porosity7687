"""PostgreSQL-backed integration tests for the confirmation-ordered desk.

These are skipped unless ``SHIFT_TEST_DATABASE_URL`` (and a reachable
``DATABASE_URL``) is provided, so the default ``pytest tests/`` run stays
dependency-free. They exercise the same SQL event drain used by the HTTP layer.
"""
import os
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("SHIFT_TEST_DATABASE_URL"),
    reason="Set SHIFT_TEST_DATABASE_URL and DATABASE_URL to run Postgres desk tests.",
)

from psycopg.types.json import Jsonb  # noqa: E402

from src.database import pool  # noqa: E402
from src.models import desk as dm  # noqa: E402
from src.models import libraries as lm  # noqa: E402
from src.services import shift_desk as sd  # noqa: E402


def _rows(ids):
    return [
        {"id": sid, "dry_density": 2.2, "echo_speed": 3000.0, "capillary_rate": 5.0,
         "fissure_mm": 0.8, "porosity_pct": 25.0}
        for sid in ids
    ]


@pytest.fixture(scope="module", autouse=True)
def pool_lifecycle():
    pool.open(wait=True)
    yield
    pool.close()


@pytest.fixture
def scenario():
    prefix = f"pytest-{uuid4().hex[:8]}"
    created_libs, created_orders, created_events = [], [], []
    with pool.connection() as conn:
        state0 = dm.get_state(conn)
        cap0, active0 = state0["capacity"], state0["active_library_id"]
        active_refs = None
        if active0 is not None:
            active_lib = lm.get(conn, active0)
            active_refs = list(active_lib["reference_ids"]) if active_lib else None
    yield {
        "prefix": prefix, "created_libs": created_libs, "created_orders": created_orders,
        "created_events": created_events, "cap0": cap0, "active0": active0,
        "active_refs": active_refs,
    }
    with pool.connection() as conn:
        if created_events:
            conn.execute("DELETE FROM desk_events WHERE confirmation_seq = ANY(%s)",
                         (created_events,))
        if created_orders:
            conn.execute("DELETE FROM slot_reservations WHERE owner_kind='order' AND owner_id = ANY(%s)",
                         (created_orders,))
            conn.execute("DELETE FROM shift_orders WHERE id = ANY(%s)", (created_orders,))
        # Restore the singleton desk pointer BEFORE deleting the scenario
        # libraries it may reference (FK desk_state.active_library_id).
        conn.execute("UPDATE desk_state SET capacity=%s, active_library_id=%s, updated_at=now() WHERE id=1",
                     (cap0, active0))
        if created_libs:
            conn.execute("DELETE FROM slot_reservations WHERE owner_kind='library' AND owner_id = ANY(%s)",
                         (created_libs,))
            conn.execute("DELETE FROM neighbor_libraries WHERE id = ANY(%s)", (created_libs,))
        if active0 is not None and active_refs is not None:
            dm.replace_library_reservation(conn, active0, active_refs)


def _make_lib(conn, sc, tag, ids):
    code = f"{sc['prefix']}-{tag}"
    lib, _ = lm.insert(conn, code=code, name=code, kind="candidate", dataset_id=None,
                       meta_alpha=2.0, rows=_rows(ids), checksum="b" * 64, actor_id=None)
    sc["created_libs"].append(lib["id"])
    return lib


def _make_order(conn, sc, lib, ids):
    order = conn.execute(
        """INSERT INTO shift_orders (id, code, dataset_id, library_id, status, slice_ids, created_by)
           VALUES (%s,%s,NULL,%s,'open',%s,NULL) RETURNING *""",
        (uuid4(), f"{sc['prefix']}-O", lib["id"], Jsonb(ids)),
    ).fetchone()
    dm.add_order_reservation(conn, order["id"], ids)
    sc["created_orders"].append(order["id"])
    return order


def test_close_first_allows_install_in_confirmation_order(scenario):
    sc = scenario
    orig_ids = [f"{sc['prefix']}-o{i}" for i in range(8)]
    cand_ids = [f"{sc['prefix']}-c{i}" for i in range(8)] + [orig_ids[0]]

    with pool.connection() as conn:
        orig = _make_lib(conn, sc, "orig", orig_ids)
        cand = _make_lib(conn, sc, "cand", cand_ids)
        dm.ensure_state(conn, 9)
        dm.set_capacity(conn, 9)
        dm.set_active(conn, orig["id"])
        dm.replace_library_reservation(conn, orig["id"], orig_ids)
        order = _make_order(conn, sc, orig, orig_ids)
        order_id = order["id"]

    with pool.connection() as conn:
        close_ev = dm.insert_event(conn, "order.close", order_id, None,
                                   f"{sc['prefix']}-close", {"order_id": str(order_id)})
        install_ev = dm.insert_event(conn, "library.install", cand["id"], None,
                                     f"{sc['prefix']}-install",
                                     {"library_id": str(cand["id"]), "slice_ids": cand_ids})
        sc["created_events"] += [close_ev["confirmation_seq"], install_ev["confirmation_seq"]]
        assert close_ev["confirmation_seq"] < install_ev["confirmation_seq"]

    sd.drain_desk()

    with pool.connection() as conn:
        close_row = conn.execute("SELECT status,result FROM desk_events WHERE confirmation_seq=%s",
                                 (close_ev["confirmation_seq"],)).fetchone()
        install_row = conn.execute("SELECT status,result FROM desk_events WHERE confirmation_seq=%s",
                                  (install_ev["confirmation_seq"],)).fetchone()
        state = dm.get_state(conn)
        final_order = dm.retrieve_order(conn, order_id)

    assert close_row["status"] == "applied"
    assert close_row["result"]["replayed"] is False
    assert install_row["status"] == "applied"
    assert install_row["result"]["installed"] is True
    assert install_row["result"]["occupied_slots"] == 9
    assert state["active_library_id"] == cand["id"]
    assert final_order["status"] == "closed"
    # Per-order readback keeps the library the order was confirmed against.
    assert final_order["library_id"] == orig["id"]


def test_install_first_skips_for_capacity_then_close_still_applies(scenario):
    sc = scenario
    orig_ids = [f"{sc['prefix']}-p{i}" for i in range(8)]
    cand_ids = [f"{sc['prefix']}-q{i}" for i in range(8)] + [orig_ids[0]]

    with pool.connection() as conn:
        orig = _make_lib(conn, sc, "orig2", orig_ids)
        cand = _make_lib(conn, sc, "cand2", cand_ids)
        dm.set_capacity(conn, 9)
        dm.set_active(conn, orig["id"])
        dm.replace_library_reservation(conn, orig["id"], orig_ids)
        order = _make_order(conn, sc, orig, orig_ids)
        order_id = order["id"]

    with pool.connection() as conn:
        install_ev = dm.insert_event(conn, "library.install", cand["id"], None,
                                     f"{sc['prefix']}-install2",
                                     {"library_id": str(cand["id"]), "slice_ids": cand_ids})
        close_ev = dm.insert_event(conn, "order.close", order_id, None,
                                   f"{sc['prefix']}-close2", {"order_id": str(order_id)})
        sc["created_events"] += [install_ev["confirmation_seq"], close_ev["confirmation_seq"]]
        assert install_ev["confirmation_seq"] < close_ev["confirmation_seq"]

    sd.drain_desk()

    with pool.connection() as conn:
        install_row = conn.execute("SELECT status,result FROM desk_events WHERE confirmation_seq=%s",
                                   (install_ev["confirmation_seq"],)).fetchone()
        close_row = conn.execute("SELECT status,result FROM desk_events WHERE confirmation_seq=%s",
                                 (close_ev["confirmation_seq"],)).fetchone()
        state = dm.get_state(conn)
        final_order = dm.retrieve_order(conn, order_id)

    assert install_row["status"] == "skipped"
    assert install_row["result"]["reason"] == "slot_capacity"
    assert install_row["result"]["required_slots"] == 16
    assert close_row["status"] == "applied"
    assert state["active_library_id"] == orig["id"]  # fallback to incumbent
    assert final_order["status"] == "closed"
