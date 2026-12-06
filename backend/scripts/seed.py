"""CLI seed script for PourHold SQLite and Firestore stores."""

from __future__ import annotations

import argparse

from backend.app.config import load_store_settings
from backend.app.firestore_store import FirestoreStore
from backend.app.models import FixtureMode
from backend.app.repository import StoreRepository
from backend.app.sqlite_store import SQLiteStore


def seed_database(
    mode: FixtureMode = "standard",
    *,
    if_empty: bool = False,
) -> StoreRepository:
    cfg = load_store_settings()
    if mode == "expanded" and cfg.store_mode != "sqlite":
        raise ValueError("The expanded demo queue requires SQLite.")
    store: StoreRepository
    if cfg.store_mode == "firestore":
        store = FirestoreStore(project=cfg.google_cloud_project)
    else:
        store = SQLiteStore(db_path=cfg.sqlite_db_path)

    store.initialize()
    try:
        if if_empty:
            store.seed_if_empty(mode=mode)
        else:
            store.seed_fixture(mode=mode, force=True)
    finally:
        store.close()
    return store


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed PourHold demo-rmc fixture.")
    parser.add_argument(
        "--mode",
        choices=("standard", "ambiguous", "expanded"),
        default="standard",
        help="Fixture mode. 'expanded' adds 15 fictional orders and requires SQLite.",
    )
    parser.add_argument(
        "--if-empty",
        action="store_true",
        help="Only seed if demo-rmc does not already exist.",
    )
    args = parser.parse_args()
    cfg = load_store_settings()
    seed_database(mode=args.mode, if_empty=args.if_empty)
    target = cfg.sqlite_db_path if cfg.store_mode == "sqlite" else f"firestore:{cfg.google_cloud_project}"
    print(f"Seeded PourHold fixture (mode={args.mode}, store={cfg.store_mode}, target={target}).")


if __name__ == "__main__":
    main()
