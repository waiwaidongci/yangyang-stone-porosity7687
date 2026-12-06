"""Create the three local accounts and deterministic observations once."""
import json
import logging

from src.config import settings
from src.database import pool
from src.domain.contract import SAMPLE_FILE
from src.domain.fixture import sample_rows
from src.enums import Role
from src.models import datasets, users
from src.schemas.datasets import DatasetInput
from src.security import password_digest
from src.services.datasets import prepare

logger = logging.getLogger(__name__)


def seed():
    if len(settings.demo_password) < 12:
        raise RuntimeError("Set DEMO_PASSWORD before seeding.")
    rows, checksum = prepare(DatasetInput(name=SAMPLE_FILE, rows=sample_rows()))
    with pool.connection() as conn:
        for role in Role:
            if users.by_username(conn, role.value) is None:
                users.insert(conn, role.value, role.value, password_digest(settings.demo_password))
        datasets.insert(conn, SAMPLE_FILE, checksum, rows, None)
        counts = conn.execute(
            "SELECT (SELECT count(*) FROM users) AS users, (SELECT count(*) FROM datasets) AS datasets"
        ).fetchone()

    catalog = None
    try:
        from scripts.seed_libraries import seed_shift_catalog

        with pool.connection() as conn:
            catalog = seed_shift_catalog(conn)
    except Exception:
        logger.exception("Shift neighbor-library catalog seed failed")
    return {"users": counts["users"], "datasets": counts["datasets"], "catalog": catalog}


if __name__ == "__main__":
    pool.open(wait=True)
    try:
        print(json.dumps(seed(), default=str))
    finally:
        pool.close()
