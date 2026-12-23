"""Independent collection ID evidence; never generates ownership anchors."""

import logging
import sqlite3
from typing import Set


class IDReferenceError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def validate_id_reference(history, anchors, catalogue, status="id_reference_insufficient") -> None:
    # Evidence needed by existing size/ratio rules, not a relaxed scan threshold.
    # Three anchors can pass the ownership override without any known IDs.
    if len(anchors) >= 3 or len(catalogue) >= 300:
        return
    if len(history) < (27 if anchors else 300):
        raise IDReferenceError(status)


def collection_id_reference(conn, *, card_db_path=None) -> Set[int]:
    """Return only catalogue IDs. Each caller reads history from its own tracker connection."""
    from .card_database import CardDatabase
    from .collection_export import MIN_ARENA_ID, MAX_ARENA_ID, derive_anchors, known_arena_ids
    from .log_parser import MTGALogParser

    catalogue_ids = set()
    status = "id_reference_insufficient"
    try:
        log_path = MTGALogParser._find_log_path()
    except OSError:
        log_path = None
    catalogue = CardDatabase(log_path=log_path)
    if card_db_path is not None:
        catalogue._mtga_db_path = card_db_path
        catalogue._mtga_db_resolved = True
    try:
        catalogue_ids = catalogue.collection_arena_ids()
    except FileNotFoundError:
        status = "card_catalogue_missing"
        logging.getLogger(__name__).warning("Collection ID catalogue missing")
    except (OSError, ValueError, sqlite3.Error):
        status = "card_catalogue_unreadable"
        logging.getLogger(__name__).warning("Collection ID catalogue unreadable")
    catalogue_ids = {aid for aid in catalogue_ids if MIN_ARENA_ID <= aid < MAX_ARENA_ID}
    validate_id_reference(known_arena_ids(conn), derive_anchors(conn), catalogue_ids, status)
    return catalogue_ids
