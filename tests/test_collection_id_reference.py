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


def test_history_ids_stay_separate_from_catalogue_without_becoming_anchors(history, catalogue):
    history.execute("INSERT INTO cards VALUES (9000)")
    assert 9000 in ce.known_arena_ids(history)
    assert 9000 not in ce.collection_id_reference(history)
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
    expected = set(range(2000, 3000))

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


def _table(start, size):
    return {i: 1 + i % 4 for i in range(start, start + size)}


def _tables(*tables):
    pairs = []
    for table in tables:
        if pairs:
            pairs.extend([(0, 0)] * (ce.MAX_GAP * 4))
        pairs.extend(table.items())
    return Memory(pairs)


def _record_history(history, owned, deck_size=4):
    history.executemany("INSERT INTO cards VALUES (?)", [(i,) for i in owned])
    history.execute("INSERT INTO participants VALUES ('me', 'player')")
    history.executemany(
        "INSERT INTO game_deck_cards VALUES (?, 'game', 'me', 'Card', 'deck', ?)",
        list(owned.items())[:deck_size],
    )


@pytest.fixture
def two_tables(catalogue):
    owned, other = _table(2000, 600), _table(3000, 800)
    with sqlite3.connect(catalogue) as db:
        db.executemany("INSERT INTO Cards VALUES (?, 7)", [(i,) for i in other])
    db.close()
    return owned, other


@pytest.mark.parametrize("reverse", [False, True])
def test_issue_71_history_wins_in_same_window(history, two_tables, reverse):
    owned, other = two_tables
    _record_history(history, owned)
    assert len(ce.derive_anchors(history)) == 4
    tables = (other, owned) if reverse else (owned, other)
    assert ce.scan_collection(history, memory=_tables(*tables)) == owned


def test_issue_71_history_without_deck_evidence(history, two_tables):
    owned, other = two_tables
    _record_history(history, owned, deck_size=0)
    assert ce.scan_collection(history, memory=_tables(other, owned)) == owned


@pytest.mark.parametrize("reverse", [False, True])
def test_issue_71_catalogue_alone_cannot_choose_by_size(history, two_tables, reverse):
    tables = two_tables[::-1] if reverse else two_tables
    with pytest.raises(ce.IDReferenceError, match="collection_ambiguous"):
        ce.scan_collection(history, memory=_tables(*tables))


def test_independent_subset_is_ambiguous(history, catalogue):
    # A physically separate table is not another view of the same bytes.
    with pytest.raises(ce.IDReferenceError, match="collection_ambiguous"):
        ce.scan_collection(history, memory=_tables(_table(2000, 1000), _table(2000, 500)))


def test_repeated_views_and_identical_copies_are_one_result(history, catalogue):
    table = _table(2000, 1000)
    assert ce.scan_collection(history, memory=_tables(table, table)) == table


def test_same_ids_different_counts_are_ambiguous(history, catalogue):
    table = _table(2000, 600)
    with pytest.raises(ce.IDReferenceError, match="collection_ambiguous"):
        ce.scan_collection(history, memory=_tables(table, {**table, 2000: 4}))


def test_no_mixed_reference_at_threshold(history, catalogue):
    # 299 catalogue hits and one historical hit cannot jointly meet 60%.
    history.execute("INSERT INTO cards VALUES (5000)")
    table = {**_table(2000, 299), **_table(5000, 201)}
    with pytest.raises(ce.CollectionNotFound):
        ce.scan_collection(history, memory=_tables(table))


def test_history_and_catalogue_must_independently_pass_preflight(history, monkeypatch):
    history.execute("INSERT INTO cards VALUES (5000)")
    monkeypatch.setattr(CardDatabase, "collection_arena_ids", lambda self: set(range(2000, 2299)))
    monkeypatch.setattr("mtga_tracker.log_parser.MTGALogParser._find_log_path", lambda: None)
    with pytest.raises(ce.IDReferenceError, match="id_reference_insufficient"):
        ce.scan_collection(history)


def test_single_strict_fallback_with_sparse_history(history, two_tables):
    owned, other = two_tables
    _record_history(history, dict(list(owned.items())[:1]), deck_size=1)
    assert (
        ce.scan_collection(history, memory=_tables(owned, dict(list(other.items())[:250]))) == owned
    )


def test_ambiguous_across_regions_even_with_early_size(history, two_tables):
    first, second = _tables(_table(2000, 1000)).data, _tables(two_tables[1]).data

    class Regions:
        def readable_regions(self):
            return [(0, len(first)), (1, len(second))]

        def read_bytes(self, address, length):
            return (first, second)[address]

    # The lone anchor locates the first block but cannot validate it.
    _record_history(history, {2000: 1}, deck_size=1)
    with pytest.raises(ce.IDReferenceError, match="collection_ambiguous"):
        ce.scan_collection(history, memory=Regions())


def test_history_in_deep_pass_precedes_catalogue(history, two_tables):
    owned, other = two_tables
    _record_history(history, owned, deck_size=0)
    history.execute("INSERT INTO game_deck_cards VALUES (3000, 'game', 'me', 'Card', 'deck', 1)")

    class Regions:
        data = [_tables(other).data, _tables(owned).data]

        def readable_regions(self):
            return [(i, len(data)) for i, data in enumerate(self.data)]

        def read_bytes(self, address, length):
            return self.data[address]

    assert ce.scan_collection(history, memory=Regions()) == owned


def test_ambiguous_api_result_never_cached(history, two_tables, monkeypatch):
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(api.sys, "platform", "win32")
    monkeypatch.setattr(api, "_arena_card_db_path", lambda: None)
    monkeypatch.setattr(ce, "open_process_memory", lambda: _tables(*two_tables))
    monkeypatch.setattr(api, "_store_collection", lambda _: pytest.fail("Unexpected cache write"))
    with pytest.raises(api._ExportError) as error:
        api._run_export("offline", path, "json", refresh=True, progress=lambda _: None)
    assert error.value.code == "collection_ambiguous"
    assert "No collection was selected" in error.value.message


def test_helper_reports_ambiguity_without_output(
    history, two_tables, monkeypatch, tmp_path, capsys
):
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    reference = tmp_path / "ids.json"
    reference.write_text(json.dumps(sorted(set().union(*two_tables))))
    output = tmp_path / "out.json"
    monkeypatch.setattr(ce, "open_process_memory", lambda: _tables(*two_tables))
    args = ["--scan-json", str(path), str(output), "--id-reference", str(reference)]
    assert ce.run_scan_cli(args) == 9
    assert api._parse_helper_error(capsys.readouterr().err) == "collection_ambiguous"
    assert not output.exists()


def test_helper_keeps_local_history_first(history, two_tables, monkeypatch, tmp_path):
    owned, other = two_tables
    _record_history(history, owned)
    history.commit()
    path = Path(history.execute("PRAGMA database_list").fetchone()[2])
    reference = tmp_path / "ids.json"
    reference.write_text(json.dumps(sorted(set(owned) | set(other))))
    output = tmp_path / "out.json"
    monkeypatch.setattr(ce, "open_process_memory", lambda: _tables(other, owned))
    args = ["--scan-json", str(path), str(output), "--id-reference", str(reference)]
    assert ce.run_scan_cli(args) == 0
    assert json.loads(output.read_text()) == {str(k): v for k, v in owned.items()}


def test_large_catalogue_match_cannot_bypass_history(history, two_tables):
    owned, _ = two_tables
    _record_history(history, owned)
    larger = _table(3000, 1200)
    ids = set(owned) | set(larger)
    assert ce.scan_collection(history, memory=_tables(larger, owned), known_ids=ids) == owned
