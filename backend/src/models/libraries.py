"""Persistence for neighbor reference libraries."""
from uuid import uuid4

from psycopg.types.json import Jsonb


SUMMARY = (
    "id, code, name, kind, dataset_id, meta_alpha, reference_count, "
    "holdout_mae, saturation_misses, capillary_misses, gate_passed, created_at"
)


def insert(conn, *, code, name, kind, dataset_id, meta_alpha, rows, checksum, actor_id):
    reference_ids = [row["id"] for row in rows]
    created = conn.execute(
        """INSERT INTO neighbor_libraries
           (id, code, name, kind, dataset_id, meta_alpha, reference_count,
            reference_ids, "references", checksum, created_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT(code) DO NOTHING RETURNING *""",
        (uuid4(), code, name, kind, dataset_id, meta_alpha, len(rows),
         Jsonb(reference_ids), Jsonb(rows), checksum, actor_id),
    ).fetchone()
    if created:
        return created, True
    return get_by_code(conn, code), False


def get(conn, library_id):
    return conn.execute("SELECT * FROM neighbor_libraries WHERE id=%s", (library_id,)).fetchone()


def get_by_code(conn, code):
    return conn.execute("SELECT * FROM neighbor_libraries WHERE code=%s", (code,)).fetchone()


def list_recent(conn, limit, offset):
    return conn.execute(
        f"SELECT {SUMMARY} FROM neighbor_libraries ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def list_for_dataset(conn, dataset_id):
    return conn.execute(
        f"SELECT {SUMMARY} FROM neighbor_libraries WHERE dataset_id=%s ORDER BY kind DESC, created_at, id",
        (dataset_id,),
    ).fetchall()


def list_all_with_rows(conn):
    return conn.execute("SELECT * FROM neighbor_libraries ORDER BY created_at, id").fetchall()


def update_evaluation(conn, library_id, score):
    conn.execute(
        """UPDATE neighbor_libraries SET evaluation=%s, holdout_mae=%s,
           saturation_misses=%s, capillary_misses=%s, gate_passed=%s
           WHERE id=%s""",
        (Jsonb(score), score["holdout_mae"],
         score["saturation_misses"], score["capillary_misses"], score["gate_passed"], library_id),
    )
