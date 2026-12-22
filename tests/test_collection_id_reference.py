"""Offline collection reference tests: never attach to Arena or read its files."""

import json
import shlex
import sqlite3
import struct
from pathlib import Path

import pytest

from mtga_tracker import collection_api as api
from mtga_tracker import collection_export as ce
from mtga_tracker.card_database import CardDatabase


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "history.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE cards (arena_id INTEGER);"
        "CREATE TABLE participants (id TEXT, role TEXT);"
        "CREATE TABLE game_deck_cards (arena_id INTEGER, game_id TEXT, "
        "participant_id TEXT, display_name TEXT, deck_zone TEXT, quantity INTEGER);"
    )
    yield conn
    conn.close()


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    path = tmp_path / "Raw_CardDatabase_test.mtga"
    with sqlite3.connect(path) as conn:
        # Same title for every printing, no localization table or names.
        conn.execute("CREATE TABLE Cards (GrpId INTEGER, TitleId INTEGER)")
        conn.executemany("INSERT INTO Cards VALUES (?, 7)", [(i,) for i in range(2000, 3000)])
    conn.close()
    monkeypatch.setattr(CardDatabase, "_find_mtga_card_database_paths", lambda self: [(path, None)])
    monkeypatch.setattr("mtga_tracker.log_parser.MTGALogParser._find_log_path", lambda: None)
    return path


@pytest.fixture(autouse=True)
def forbid_live_memory(monkeypatch):
    def forbidden():
        pytest.fail("An offline test attempted to attach to Arena")

    monkeypatch.setattr(ce, "open_process_memory", forbidden)


class Memory:
    def __init__(self, pairs):
        self.data = b"".join(struct.pack("<II", *pair) for pair in pairs)

    def readable_regions(self):
        yield 0x1000, len(self.data)

    def read_bytes(self, address, length):
        return self.data[:length]


def test_catalogue_preserves_printing_ids_without_names(catalogue):
    assert CardDatabase().collection_arena_ids() == set(range(2000, 3000))


def test_empty_history_exports_using_catalogue(history, catalogue):
    collection = {i: 4 for i in range(2000, 2600)}
    assert ce.derive_anchors(history) == []
    assert ce.scan_collection(history, memory=Memory(collection.items())) == collection
    assert ce.derive_anchors(history) == []


@pytest.mark.parametrize("size", [60, 110, 150, 250, 499])
def test_known_decks_and_small_blocks_rejected_without_anchors(history, catalogue, size):
    with pytest.raises(ce.CollectionNotFound):
        ce.scan_collection(history, memory=Memory((i, 4) for i in range(2000, 2000 + size)))


@pytest.mark.parametrize("known_count,accepted", [(299, False), (300, True)])
def test_anchorless_known_ratio_boundary(history, catalogue, known_count, accepted):
    pairs = [(i, 4) for i in range(2000, 2000 + known_count)]
    pairs += [(i, 4) for i in range(5000, 5500 - known_count)]
    if accepted:
        assert len(ce.scan_collection(history, memory=Memory(pairs))) == 500
    else:
        with pytest.raises(ce.CollectionNotFound):
            ce.scan_collection(history, memory=Memory(pairs))


def test_every_validation_call_is_strict_without_anchors(history, catalogue, monkeypatch):
    calls = []
    original = ce.score_and_validate

    def checked(*args, **kwargs):
        calls.append(kwargs.get("strict", False))
        return original(*args, **kwargs)

    monkeypatch.setattr(ce, "score_and_validate", checked)
    ce.scan_collection(history, memory=Memory((i, 4) for i in range(2000, 3000)))
    assert calls and all(calls)


@pytest.mark.parametrize("quantity", [0, 401])
def test_out_of_range_quantities_cannot_form_collection(history, catalogue, quantity):
    with pytest.raises(ce.CollectionNotFound):
        ce.scan_collection(history, memory=Memory((i, quantity) for i in range(2000, 2600)))


def test_dirty_block_rejected(history, catalogue):
    pairs = [(i, 4) for i in range(2000, 2600)] * 2
    with pytest.raises(ce.CollectionNotFound):
        ce.scan_collection(history, memory=Memory(pairs))


@pytest.mark.parametrize("size,quantity,duplicates", [(100001, 1, 0), (2000, 400, 0), (600, 4, 31)])
def test_existing_upper_bounds_remain(size, quantity, duplicates):
    block = {i: quantity for i in range(2000, 2000 + size)}
    assert ce.score_and_validate([(block, duplicates)], [], set(block), strict=True) is None


def test_history_ids_supplement_catalogue_without_becoming_anchors(history, catalogue):
    history.execute("INSERT INTO cards VALUES (9000)")
    assert 9000 in ce.collection_id_reference(history)
    assert ce.derive_anchors(history) == []


@pytest.mark.parametrize(
    "failure,code",
    [
        (FileNotFoundError(), "card_catalogue_missing"),
        (sqlite3.DatabaseError(), "card_catalogue_unreadable"),
        (PermissionError(), "card_catalogue_unreadable"),
    ],
)
def test_missing_reference_stops_before_attachment(history, catalogue, monkeypatch, failure, code):
    def broken(self):
        raise failure

    monkeypatch.setattr(CardDatabase, "collection_arena_ids", broken)
    with pytest.raises(ce.IDReferenceError) as exc:
        ce.scan_collection(history)
    assert exc.value.code == code


def test_insufficient_nonempty_reference_stops_before_attachment(history, catalogue, monkeypatch):
    monkeypatch.setattr(CardDatabase, "collection_arena_ids", lambda self: set(range(2000, 2299)))
    with pytest.raises(ce.IDReferenceError, match="id_reference_insufficient"):
        ce.scan_collection(history)


def test_missing_catalogue_can_use_sufficient_history(history, catalogue, monkeypatch, caplog):
    def missing(self):
        raise FileNotFoundError()

    monkeypatch.setattr(CardDatabase, "collection_arena_ids", missing)
    history.executemany("INSERT INTO cards VALUES (?)", [(i,) for i in range(2000, 2600)])
    assert len(ce.scan_collection(history, memory=Memory((i, 4) for i in range(2000, 2600)))) == 600
    assert "catalogue missing" in caplog.text


def test_actual_unreadable_catalogue_is_not_silently_empty(catalogue):
    catalogue.write_bytes(b"not sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        CardDatabase().collection_arena_ids()


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_api_uses_same_resolved_reference(history, catalogue, monkeypatch, platform):
    history.commit()
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    history.execute("INSERT INTO cards VALUES (9000)")
    history.commit()
    expected = set(range(2000, 3000)) | {9000}

    def scan(conn, *, progress, known_ids, token_ids):
        assert known_ids == expected
        return {2000: 4}

    def helper(db_path, progress, *, known_ids, card_db):
        assert db_path == path
        assert known_ids == expected
        return {2000: 4}

    monkeypatch.setattr(api.sys, "platform", platform)
    monkeypatch.setattr(ce, "scan_collection", scan)
    monkeypatch.setattr(api, "_scan_macos_elevated", helper)
    assert api._scan(path, lambda message: None) == {2000: 4}


def test_helper_receives_parent_reference_and_cleans_temp_file(history, catalogue, monkeypatch):
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    reference = set(range(2000, 2600))
    seen = []

    def popen(args, **kwargs):
        # Decode the shell command embedded in the AppleScript, without executing it.
        script = args[2]
        inner = script.split('do shell script "', 1)[1].rsplit('" with administrator', 1)[0]
        tokens = shlex.split(inner.replace('\\"', '"').replace("\\\\", "\\"))
        ref_path = Path(tokens[tokens.index("--id-reference") + 1])
        out_path = Path(tokens[tokens.index("--scan-json") + 2])
        assert set(json.loads(ref_path.read_text())) == reference
        seen.append(ref_path)
        # Run the real CLI with fake memory; its own catalogue resolver must not run.
        monkeypatch.setattr(
            ce, "collection_id_reference", lambda conn: pytest.fail("Reference rediscovered")
        )
        monkeypatch.setattr(ce, "open_process_memory", lambda: Memory((i, 4) for i in reference))
        assert ce.run_scan_cli(tokens[tokens.index("--scan-json") :]) == 0

        class Process:
            returncode = 0

            def poll(self):
                return 0

            def communicate(self):
                return "", ""

        assert out_path.exists()
        return Process()

    monkeypatch.setattr(api.subprocess, "Popen", popen)
    result = api._scan_macos_elevated(path, lambda message: None, known_ids=reference)
    assert len(result) == 600
    assert seen and not seen[0].exists()


def test_api_reports_reference_error_before_macos_prompt(history, catalogue, monkeypatch):
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(api.sys, "platform", "darwin")

    def missing(self):
        raise FileNotFoundError()

    monkeypatch.setattr(CardDatabase, "collection_arena_ids", missing)
    monkeypatch.setattr(
        api, "_scan_macos_elevated", lambda *a, **kw: pytest.fail("Unexpected prompt")
    )
    with pytest.raises(api._ExportError) as exc:
        api._scan(path, lambda message: None)
    assert exc.value.code == "card_catalogue_missing"


def test_cli_reports_reference_failure(history, catalogue, capsys, monkeypatch):
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(CardDatabase, "_find_mtga_card_database_paths", lambda self: [])
    assert ce.run_scan_cli(["--scan-json", str(path), str(path.with_suffix(".json"))]) == 9
    assert "ERROR card_catalogue_missing" in capsys.readouterr().err


def test_missing_catalogue_does_not_create_file(tmp_path, monkeypatch):
    missing = tmp_path / "Raw_CardDatabase_missing.mtga"
    db = CardDatabase()
    monkeypatch.setattr(db, "_resolve_mtga_db_path", lambda: missing)
    with pytest.raises(sqlite3.OperationalError):
        db.collection_arena_ids()
    assert not missing.exists()


def test_missing_grpid_column_is_unreadable(catalogue):
    with sqlite3.connect(catalogue) as conn:
        conn.execute("ALTER TABLE Cards RENAME COLUMN GrpId TO WrongId")
    conn.close()
    with pytest.raises(sqlite3.OperationalError):
        CardDatabase().collection_arena_ids()


def test_malformed_helper_reference_is_rejected_before_attachment(history, tmp_path, capsys):
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    reference = tmp_path / "ids.json"
    reference.write_text('[true, "2000"]')
    assert (
        ce.run_scan_cli(
            [
                "--scan-json",
                str(path),
                str(tmp_path / "out.json"),
                "--id-reference",
                str(reference),
            ]
        )
        == 7
    )
    assert "ERROR scan_failed" in capsys.readouterr().err


def test_catalogue_reference_preserves_new_token_guard(history, catalogue):
    tokens = set(range(2000, 2010))
    collection = {i: 4 for i in range(2000, 2600)}
    with pytest.raises(ce.CollectionNotFound):
        ce.scan_collection(history, memory=Memory(collection.items()), token_ids=tokens)


def test_catalogue_reference_preserves_new_quantity_distribution_guard(history, catalogue):
    collection = {i: 5 for i in range(2000, 2600)}
    with pytest.raises(ce.CollectionNotFound):
        ce.scan_collection(history, memory=Memory(collection.items()))
