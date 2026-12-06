"""Seed the deterministic A23 neighbor-library catalog and initial slot desk.

Runs idempotently as part of ``scripts.seed_demo`` (SEED_DEMO=true) and can be
re-run standalone:  ``python -m scripts.seed_libraries``.
"""
import hashlib
import json
import logging

from src.config import settings
from src.database import pool
from src.domain import catalog, neighbor
from src.domain.contract import SAMPLE_FILE
from src.models import desk as desk_model
from src.models import libraries as lib_model

logger = logging.getLogger(__name__)


def _checksum(rows) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _find_demo_dataset(conn):
    return conn.execute(
        "SELECT * FROM datasets WHERE name=%s", (SAMPLE_FILE,)
    ).fetchone()


def seed_shift_catalog(conn) -> dict:
    dataset = _find_demo_dataset(conn)
    if dataset is None:
        logger.warning("Demo dataset %s missing; skipping neighbor catalog seed.", SAMPLE_FILE)
        return {"libraries": 0}

    specs = catalog.demo_library_specs(dataset["rows"])
    persisted = []
    for spec in specs:
        rows = spec["rows"]
        checksum = _checksum(rows)
        item, _created = lib_model.insert(
            conn, code=spec["code"], name=spec["name"], kind=spec["kind"],
            dataset_id=dataset["id"], meta_alpha=spec.get("meta_alpha", 2.0),
            rows=rows, checksum=checksum, actor_id=None,
        )
        persisted.append({"id": item["id"], "code": item["code"], "kind": item["kind"],
                          "rows": rows})

    params = type("Params", (), {"meta_alpha": 2.0})()
    decision = neighbor.build_selection(dataset["rows"], params, persisted)

    for score in list(decision.get("candidates", [])) + [decision.get("original_score")]:
        if score is None:
            continue
        lib_model.update_evaluation(conn, score["library_id"], score)

    state = desk_model.ensure_state(conn, settings.slot_capacity)
    original = next(item for item in persisted if item["kind"] == "original")
    if state["active_library_id"] is None:
        desk_model.set_active(conn, original["id"])
        desk_model.replace_library_reservation(
            conn, original["id"], [row["id"] for row in original["rows"]]
        )

    return {
        "libraries": len(persisted),
        "chosen": decision["chosen_library_id"],
        "frontier": decision["frontier_ids"],
        "gate_failed": [item["library_code"] for item in decision["gate_failed"]],
        "eliminated": [item["library_code"] for item in decision["eliminated"]],
    }


if __name__ == "__main__":
    pool.open(wait=True)
    try:
        with pool.connection() as conn:
            print(seed_shift_catalog(conn))
    finally:
        pool.close()
