"""Independent collection ID evidence; never generates ownership anchors."""

import logging
import sqlite3
from typing import Set


class IDReferenceError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def validate_id_reference(known, anchors, status="id_reference_insufficient") -> None:
    # Evidence needed by existing size/ratio rules, not a relaxed scan threshold.
    minimum = 300 if not anchors else (1 if len(anchors) >= 3 else 27)
    if len(known) < minimum:
        raise IDReferenceError(status)


def collection_id_reference(conn, *, card_db_path=None) -> Set[int]:
    from .card_database import CardDatabase
    from .collection_export import MIN_ARENA_ID, MAX_ARENA_ID, derive_anchors, known_arena_ids
    from .log_parser import MTGALogParser

    known = known_arena_ids(conn)
    anchors = derive_anchors(conn)
    # v0.8.0 also derives ownership hints from current saved deck revisions.
    known.update(anchor.arena_id for anchor in anchors)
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
        known.update(catalogue.collection_arena_ids())
    except FileNotFoundError:
        status = "card_catalogue_missing"
        logging.getLogger(__name__).warning("Collection ID catalogue missing")
    except (OSError, ValueError, sqlite3.Error):
        status = "card_catalogue_unreadable"
        logging.getLogger(__name__).warning("Collection ID catalogue unreadable")
    known = {aid for aid in known if MIN_ARENA_ID <= aid < MAX_ARENA_ID}
    validate_id_reference(known, anchors, status)
    return known
