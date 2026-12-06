"""Persistence for shift orders, the slot ledger and the confirmation log."""
from uuid import uuid4

from psycopg.types.json import Jsonb


# --------------------------------------------------------------------------- desk state

def ensure_state(conn, capacity):
    conn.execute(
        """INSERT INTO desk_state (id, capacity) VALUES (1, %s)
           ON CONFLICT (id) DO NOTHING""",
        (capacity,),
    )
    return get_state(conn)


def get_state(conn, lock=False):
    statement = "SELECT * FROM desk_state WHERE id=1"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement).fetchone()


def set_capacity(conn, capacity):
    conn.execute(
        "UPDATE desk_state SET capacity=%s, updated_at=now() WHERE id=1", (capacity,)
    )
    return get_state(conn)


def set_active(conn, library_id):
    conn.execute(
        "UPDATE desk_state SET active_library_id=%s, updated_at=now() WHERE id=1",
        (library_id,),
    )


# ----------------------------------------------------------------- reservations

def replace_library_reservation(conn, library_id, slice_ids):
    """The active library placement is the only owner of kind 'library'."""
    conn.execute("DELETE FROM slot_reservations WHERE owner_kind='library'")
    if slice_ids:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO slot_reservations (owner_kind, owner_id, slice_id)
                   VALUES ('library', %s, %s) ON CONFLICT DO NOTHING""",
                [(library_id, slice_id) for slice_id in dict.fromkeys(slice_ids)],
            )


def add_order_reservation(conn, order_id, slice_ids):
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO slot_reservations (owner_kind, owner_id, slice_id)
               VALUES ('order', %s, %s) ON CONFLICT DO NOTHING""",
            [(order_id, slice_id) for slice_id in dict.fromkeys(slice_ids)],
        )


def remove_order_reservation(conn, order_id):
    conn.execute(
        "DELETE FROM slot_reservations WHERE owner_kind='order' AND owner_id=%s", (order_id,)
    )


def reservation_slice_sets(conn):
    rows = conn.execute(
        "SELECT owner_kind, owner_id, slice_id FROM slot_reservations"
    ).fetchall()
    owners: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        owners.setdefault((row["owner_kind"], str(row["owner_id"])), set()).add(row["slice_id"])
    return owners


def occupied_slot_count(conn):
    return conn.execute(
        "SELECT count(DISTINCT slice_id) AS n FROM slot_reservations"
    ).fetchone()["n"]


def reservation_groups(conn):
    rows = conn.execute(
        """SELECT owner_kind, owner_id, count(*) AS rows,
                  count(DISTINCT slice_id) AS slices,
                  array_agg(DISTINCT slice_id ORDER BY slice_id) AS slice_ids
           FROM slot_reservations GROUP BY owner_kind, owner_id ORDER BY owner_kind, owner_id"""
    ).fetchall()
    return [dict(row) for row in rows]


# ----------------------------------------------------------------------- orders

ORDER_SUMMARY = (
    "o.id, o.code, o.dataset_id, o.library_id, l.code AS library_code, "
    "l.name AS library_name, l.kind AS library_kind, o.status, o.request_key, "
    "o.confirmation_seq, o.opened_at, o.closed_at, o.close_seq, "
    "o.recompute_status, o.recomputed_at, o.created_at"
)


def insert_order(conn, *, code, dataset_id, library_id, slice_ids, actor_id, request_key):
    return conn.execute(
        """INSERT INTO shift_orders
            (id, code, dataset_id, library_id, status, slice_ids, request_key, created_by)
            VALUES (%s,%s,%s,%s,'open',%s,%s,%s)
            ON CONFLICT (created_by, request_key) DO NOTHING
            RETURNING *""",
        (uuid4(), code, dataset_id, library_id, Jsonb(list(slice_ids)), request_key, actor_id),
    ).fetchone()


def retrieve_order(conn, order_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"""SELECT o.*, l.code AS library_code, l.name AS library_name, l.kind AS library_kind
            FROM shift_orders o JOIN neighbor_libraries l ON l.id=o.library_id
            WHERE o.id=%s{suffix}""",
        (order_id,),
    ).fetchone()


def list_orders(conn, limit, offset):
    return conn.execute(
        f"""SELECT {ORDER_SUMMARY} FROM shift_orders o
            JOIN neighbor_libraries l ON l.id=o.library_id
            ORDER BY o.created_at DESC, o.id DESC LIMIT %s OFFSET %s""",
        (limit, offset),
    ).fetchall()


def mark_closed(conn, order_id, actor_id, close_seq):
    return conn.execute(
        """UPDATE shift_orders SET status='closed', closed_at=now(),
           closed_by=%s, close_seq=%s WHERE id=%s AND status='open'
           RETURNING id""",
        (actor_id, close_seq, order_id),
    ).fetchone()


def mark_recompute_queued_for_library_change(conn, new_library_id):
    return conn.execute(
        """UPDATE shift_orders SET recompute_status='queued'
           WHERE status='open' AND library_id <> %s AND recompute_status <> 'done'
           RETURNING id""",
        (new_library_id,),
    ).fetchall()


def set_recompute_result(conn, order_id, status, report):
    conn.execute(
        """UPDATE shift_orders SET recompute_status=%s, recompute_report=%s,
           recomputed_at=now() WHERE id=%s""",
        (status, Jsonb(report) if report is not None else None, order_id),
    )


def queued_orders(conn):
    return conn.execute(
        "SELECT id FROM shift_orders WHERE recompute_status='queued' ORDER BY opened_at, id"
    ).fetchall()


# ----------------------------------------------------------------------- events

def insert_event(conn, kind, resource_id, actor_id, request_key, payload):
    return conn.execute(
        """INSERT INTO desk_events (kind, resource_id, actor_id, request_key, payload)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (actor_id, request_key) DO NOTHING
           RETURNING *""",
        (kind, resource_id, actor_id, request_key, Jsonb(payload)),
    ).fetchone()


def event_by_key(conn, actor_id, request_key):
    if request_key is None:
        return None
    return conn.execute(
        "SELECT * FROM desk_events WHERE actor_id=%s AND request_key=%s",
        (actor_id, request_key),
    ).fetchone()


def pending_events(conn):
    return conn.execute(
        "SELECT * FROM desk_events WHERE status='confirmed' ORDER BY confirmation_seq FOR UPDATE"
    ).fetchall()


def set_event_result(conn, event_id, status, result, error=None):
    conn.execute(
        "UPDATE desk_events SET status=%s, result=%s, error=%s, applied_at=now() WHERE confirmation_seq=%s",
        (status, Jsonb(result) if result is not None else None, error, event_id),
    )


def recent_events(conn, limit=20):
    return conn.execute(
        "SELECT confirmation_seq, kind, resource_id, status, result, error, created_at, applied_at "
        "FROM desk_events ORDER BY confirmation_seq DESC LIMIT %s",
        (limit,),
    ).fetchall()
