from __future__ import annotations

import tempfile
import json
import os
import sqlite3
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from library_backlog import (
    DEFAULT_SEQUENCE,
    MARKED_SKIP_REASON,
    BacklogStore,
    LibraryBacklog,
    SourcePreparationRefused,
    add_uncensored_tag,
    assert_overwrite_allowed,
    excluded_library_path,
    format_elapsed_duration,
    inspect_cbz_eligibility,
    normalize_detection_result,
    pending_decensor_methods,
    processing_issue_destination,
    processing_window_status,
)


def make_cbz(path: Path, comicinfo: str | None = None, *, page_count: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for page in range(1, page_count + 1):
            archive.writestr(f"{page:03}.jpg", b"not-read-by-metadata-inspection")
        archive.writestr("extras/note.txt", b"preserve me")
        if comicinfo is not None:
            archive.writestr("metadata/ComicInfo.xml", comicinfo.encode("utf-8"))


class LibraryBacklogTests(unittest.TestCase):
    def _case_book(self, directory):
        root = Path(directory) / "Comix"
        book = root / "Échos" / "Book.cbz"
        make_cbz(book)
        alias = Path(str(book).lower())
        self.assertTrue(book.samefile(alias))
        store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
        scan = store.start_scan(str(root))
        return store, scan, root, book, alias

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_case_alias_preserves_id_queue_order_cache_and_stage_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store, scan, root, book, alias = self._case_book(directory)
            store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
            with store.connect() as db:
                db.execute("""UPDATE books SET state='held',queue_priority=77,queued_at='earlier',
                           detected_methods='["black_bars"]'""")
                db.execute("UPDATE book_stages SET state='completed' WHERE stage='black_bars'")
            inspector = unittest.mock.Mock(side_effect=AssertionError("unchanged alias must not be reinspected"))
            result = store.record_archive(scan, str(alias.parent.parent), str(alias), alias.stat(), inspector)
            with store.connect() as db:
                rows = db.execute("SELECT * FROM books").fetchall()
                stage = db.execute("SELECT state FROM book_stages WHERE stage='black_bars'").fetchone()[0]
                alias_message = db.execute("SELECT message FROM events WHERE event_type='source_alias_reused'").fetchone()[0]
            self.assertEqual(result, "unchanged")
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["id"], rows[0]["source_path"], rows[0]["state"], rows[0]["queue_priority"], rows[0]["queued_at"]),
                             (1, str(book), "held", 77, "earlier"))
            self.assertEqual(rows[0]["detected_methods"], '["black_bars"]')
            self.assertEqual(stage, "completed")
            self.assertIn(str(book), alias_message)
            self.assertIn(str(alias), alias_message)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_crawl_counts_registration_refusals_and_continues_to_later_books(self):
        for refusal in ("ambiguous", "different", "unverifiable", "processing"):
            with self.subTest(refusal=refusal), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "Comix"
                for name in ("a.cbz", "b.cbz", "c.cbz"):
                    make_cbz(root / "Series" / name)
                store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
                b = root / "Series" / "b.cbz"
                spellings = [str(b), str(b.with_name("B.CBZ"))] if refusal == "ambiguous" else [
                    str(b) if refusal == "processing" else str(b.with_name("B.CBZ"))]
                with store.connect() as db:
                    for path in spellings:
                        cursor = db.execute("""INSERT INTO books(source_path,root_path,file_size,mtime_ns,state,
                            selected_sequence,discovered_at,updated_at) VALUES(?,?,1,1,?,'[]','earlier','earlier')""",
                                            (path, str(root), "processing" if refusal == "processing" else "held"))
                        store._event(db, "fixture_history", "retained", book_id=cursor.lastrowid)
                scan = store.start_scan(str(root))
                options = {"side_effect": OSError("unreadable")} if refusal == "unverifiable" else {"return_value": False}
                # Only alternate-spelling cases call samefile; no real model
                # work or thread is launched by this synchronous crawl.
                with patch("library_backlog.os.path.samefile", **options):
                    LibraryBacklog(store, lambda *args: None)._crawl_guarded(scan, str(root))
                with store.connect() as db:
                    queued = {Path(row[0]).name for row in db.execute("SELECT source_path FROM books WHERE state='queued'")}
                    events = db.execute("SELECT message FROM events WHERE event_type='scan_refused'").fetchall()
                    historical = db.execute("SELECT COUNT(*) FROM events WHERE event_type='fixture_history'").fetchone()[0]
                    status = db.execute("SELECT * FROM scans WHERE id=?", (scan,)).fetchone()
                self.assertEqual(queued, {"a.cbz", "c.cbz"})
                self.assertEqual(len(events), 1)
                self.assertIn("b.cbz", events[0][0])
                self.assertEqual(historical, len(spellings))
                self.assertEqual(status["status"], "completed")
                self.assertEqual((status["total_found"], status["scanned_count"], status["eligible_count"], status["refused_count"]),
                                 (3, 3, 2, 1))

    def test_unexpected_registration_value_error_still_fails_the_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Comix"
            for name in ("a.cbz", "b.cbz", "c.cbz"):
                make_cbz(root / name)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan = store.start_scan(str(root))
            original = inspect_cbz_eligibility

            def inspector(path):
                if Path(path).name == "b.cbz":
                    raise ValueError("unexpected inspector failure")
                return original(path)

            with patch("library_backlog.inspect_cbz_eligibility", side_effect=inspector):
                LibraryBacklog(store, lambda *args: None)._crawl_guarded(scan, str(root))
            self.assertEqual(store.scan_status(scan), "failed")
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM books").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT refused_count FROM scans WHERE id=?", (scan,)).fetchone()[0], 0)

    def test_legacy_scan_gets_a_zero_refusal_counter_without_losing_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "state" / "backlog.sqlite3")
            store = BacklogStore(database)
            scan = store.start_scan(str(Path(directory) / "Comix"))
            store.set_scan_status(scan, "completed", "fixture complete")
            with store.connect() as db:
                db.execute("UPDATE scans SET total_found=9,scanned_count=9 WHERE id=?", (scan,))
                db.execute("ALTER TABLE scans DROP COLUMN refused_count")
            reopened = BacklogStore(database)
            with reopened.connect() as db:
                row = db.execute("SELECT * FROM scans WHERE id=?", (scan,)).fetchone()
            self.assertIn("refused_count", row.keys())
            self.assertEqual((row["status"], row["total_found"], row["scanned_count"], row["refused_count"]),
                             ("completed", 9, 9, 0))

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_changed_case_alias_updates_the_original_row_and_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store, scan, root, book, alias = self._case_book(directory)
            store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
            store.edit_queue_books([1], "hold")
            with store.connect() as db:
                db.execute("UPDATE books SET detected_methods='[\"black_bars\"]'")
            with zipfile.ZipFile(book, "a") as archive:
                archive.writestr("extra.txt", b"replacement generation")
            store.record_archive(scan, str(root), str(alias), alias.stat(), inspect_cbz_eligibility)
            with store.connect() as db:
                rows = db.execute("SELECT * FROM books").fetchall()
                held_event = db.execute("SELECT COUNT(*) FROM events WHERE event_type='queue_hold'").fetchone()[0]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["id"], rows[0]["source_path"], rows[0]["state"]), (1, str(book), "held"))
            self.assertEqual(rows[0]["file_size"], book.stat().st_size)
            self.assertIsNone(rows[0]["detected_methods"])
            self.assertEqual(held_event, 1)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_late_alias_registration_reuses_keyed_and_older_writer_rows(self):
        for older_writer in (False, True):
            with self.subTest(older_writer=older_writer), tempfile.TemporaryDirectory() as directory:
                store, scan, root, book, alias = self._case_book(directory)

                def inspector(_path):
                    inspection = inspect_cbz_eligibility(str(book))
                    store.record_archive(scan, str(root), str(alias), alias.stat(), lambda _: inspection)
                    store.edit_queue_books([1], "hold")
                    with store.connect() as db:
                        db.execute("UPDATE books SET queue_priority=45,queued_at='earlier'")
                        if older_writer:
                            db.execute("UPDATE books SET source_key=NULL")
                    return inspection

                result = store.record_archive(scan, str(root), str(book), book.stat(), inspector)
                with store.connect() as db:
                    rows = db.execute("SELECT * FROM books").fetchall()
                self.assertEqual(result, "unchanged")
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]["id"], rows[0]["state"], rows[0]["queue_priority"], rows[0]["queued_at"]),
                                 (1, "held", 45, "earlier"))
                self.assertEqual(rows[0]["source_key"], os.path.normcase(str(book)))

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_legacy_case_duplicates_keep_both_histories_and_refuse_a_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            store, scan, root, book, alias = self._case_book(directory)
            with store.connect() as db:
                for path in (book, alias):
                    cursor = db.execute("""INSERT INTO books(source_path,root_path,file_size,mtime_ns,state,
                        selected_sequence,discovered_at,updated_at) VALUES(?,?,1,1,'held','[]','earlier','earlier')""",
                                        (str(path), str(root)))
                    store._event(db, "fixture_history", "retained", book_id=cursor.lastrowid)
                db.execute("DROP INDEX books_source_key_idx")
                db.execute("ALTER TABLE books DROP COLUMN source_key")
            reopened = BacklogStore(store.database_path)
            with reopened.connect() as db:
                rows = db.execute("SELECT id,state,source_key FROM books ORDER BY id").fetchall()
                events_before = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            self.assertEqual([(row["id"], row["state"]) for row in rows], [(1, "held"), (2, "held")])
            self.assertEqual(rows[0]["source_key"], rows[1]["source_key"])
            self.assertEqual(rows[0]["source_key"], os.path.normcase(str(book)))
            with self.assertRaisesRegex(ValueError, "Ambiguous backlog source"):
                reopened.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
            with reopened.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM books").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], events_before)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_alias_lookup_refuses_a_different_or_unverifiable_physical_file(self):
        for outcome in (False, OSError("unreadable")):
            with self.subTest(outcome=repr(outcome)), tempfile.TemporaryDirectory() as directory:
                store, scan, root, book, alias = self._case_book(directory)
                store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
                options = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with patch("library_backlog.os.path.samefile", **options):
                    with self.assertRaisesRegex(ValueError, "source spelling"):
                        store.record_archive(scan, str(root), str(alias), alias.stat(), inspect_cbz_eligibility)
                with store.connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM books").fetchone()[0], 1)

    def test_a_changed_processing_generation_is_not_reset_by_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Comix"
            book = root / "Book.cbz"
            make_cbz(book)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan = store.start_scan(str(root))
            store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
            with store.connect() as db:
                db.execute("UPDATE books SET state='processing',attempts=2,detected_methods='[]'")
            with zipfile.ZipFile(book, "a") as archive:
                archive.writestr("extra.txt", b"changed during processing")
            with self.assertRaisesRegex(ValueError, "Source changed while processing"):
                store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
            with store.connect() as db:
                row = db.execute("SELECT state,attempts,detected_methods FROM books").fetchone()
            self.assertEqual(tuple(row), ("processing", 2, "[]"))

    def test_real_source_lookup_and_null_key_repair_have_bounded_database_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Comix"
            book = root / "Book.cbz"
            make_cbz(book)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan = store.start_scan(str(root))
            store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
            with store.connect() as db:
                db.executemany("""INSERT INTO books(source_path,root_path,file_size,mtime_ns,state,
                    selected_sequence,discovered_at,updated_at,source_key)
                    VALUES(?,?,1,1,'held','[]','fixture','fixture',?)""",
                    [(str(root / f"padding-{i}.cbz"), str(root), os.path.normcase(str(root / f"padding-{i}.cbz")))
                     for i in range(10000)])
            original = store.connect
            work = [0]

            def step():
                work[0] += 100
                return int(work[0] > 5000)

            @contextmanager
            def measured():
                with original() as db:
                    db.set_progress_handler(step, 100)
                    yield db

            # Bound the real registration call, not an EXPLAIN of a copied
            # query. Scanning for either NULL keys or the match exhausts it.
            with patch.object(store, "connect", measured):
                try:
                    result = store.record_archive(scan, str(root), str(book), book.stat(), inspect_cbz_eligibility)
                except sqlite3.OperationalError as error:
                    self.fail(f"Registration exceeded its bounded database work: {error}")
                self.assertEqual(result, "unchanged")
            self.assertLessEqual(work[0], 5000)

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive path spellings")
    def test_source_registration_owns_the_decision_until_insert_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            store, scan, root, book, alias = self._case_book(directory)
            selected, release, contender_lookup = threading.Event(), threading.Event(), threading.Event()
            original = BacklogStore._source_row
            counts, errors = {}, []

            def lookup(db, normalized):
                name = threading.current_thread().name
                counts[name] = counts.get(name, 0) + 1
                if name == "contender":
                    contender_lookup.set()
                result = original(db, normalized)
                if name == "owner" and counts[name] == 2:
                    selected.set()
                    if not release.wait(3):
                        raise RuntimeError("fixture release timed out")
                return result

            def register(path):
                try:
                    store.record_archive(scan, str(root), str(path), path.stat(), inspect_cbz_eligibility)
                except Exception as error:
                    errors.append(error)

            with patch.object(BacklogStore, "_source_row", side_effect=lookup):
                owner = threading.Thread(target=register, args=(book,), name="owner")
                contender = threading.Thread(target=register, args=(alias,), name="contender")
                owner.start()
                try:
                    self.assertTrue(selected.wait(3))
                    contender.start()
                    self.assertFalse(contender_lookup.wait(0.15))
                finally:
                    release.set()
                    owner.join(4)
                    if contender.ident is not None:
                        contender.join(4)
            self.assertFalse(owner.is_alive() or contender.is_alive())
            self.assertEqual(errors, [])
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM books").fetchone()[0], 1)

    def test_default_crawl_roots_allow_x_and_refuse_tower_even_when_available(self):
        with patch("library_backlog.os.path.isdir", return_value=True) as isdir:
            self.assertEqual(LibraryBacklog.validate_root(r"X:\Comix"), r"X:\Comix")
            isdir.reset_mock()
            with self.assertRaisesRegex(ValueError, "Library root must be one of"):
                LibraryBacklog.validate_root(r"Z:\comics\Comix")
            isdir.assert_not_called()

    def test_api_refuses_new_and_resumed_tower_crawls_without_removing_held_history(self):
        import api

        with tempfile.TemporaryDirectory() as directory:
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            # Repository setup is DB-only. This is retained pre-cutover history;
            # the API/manager must refuse to run it without touching a library.
            root = r"Z:\comics\Comix"
            scan = store.start_scan(root)
            store.set_scan_status(scan, "paused", "Historical fixture scan")
            with store.connect() as db:
                db.execute("""INSERT INTO books(source_path,root_path,file_size,mtime_ns,state,
                           selected_sequence,discovered_at,updated_at)
                           VALUES(?,?,1,1,'held','[]','fixture','fixture')""",
                           (root + r"\Series\Book.cbz", root))
            manager = LibraryBacklog(store, lambda *args: None)
            # Also keeps the base/mutant witness safe: a bypass cannot launch a
            # thread against the real Tower root during this API test.
            with patch.object(api, "library_backlog", manager), \
                    patch("library_backlog.os.path.isdir", return_value=True), \
                    patch("library_backlog.threading.Thread") as worker:
                for endpoint, body in (("/api/library-backlog/scan/start", {"root": root}),
                                       (f"/api/library-backlog/scan/{scan}/resume", {})):
                    with self.subTest(endpoint=endpoint):
                        response = api.app.test_client().post(endpoint, json=body,
                                                             headers={"Origin": "http://localhost:3000"})
                        self.assertEqual(response.status_code, 400)
                        self.assertIn("Library root must be one of", response.get_json()["error"])
                worker.assert_not_called()
            snapshot = store.snapshot()
            self.assertEqual(snapshot["allowed_roots"], [r"X:\comix"])
            self.assertEqual(snapshot["counts"]["held"], 1)
            self.assertEqual(store.scan_status(scan), "paused")
            self.assertEqual(store.queue_control(), "paused")

    def test_history_and_quarantine_components_are_excluded_at_any_depth(self):
        # Keep this independent list explicit: these trees contain preserved
        # copies, not new work, even when their archives have no processed tag.
        names = (
            ".cbz-canonical-naming", ".cbz-canonical-naming.lock",
            ".cbz-canonical-naming.owner.json", ".cbz-canonical-quarantine",
            ".cbz-library-writers.lock", ".cbz-library-writers.owner.json",
            ".stfolder", ".stignore", ".stversion", ".stversions", "@eadir",
            "$recycle.bin", "system volume information", "ai-decensor-originals",
            "ai_decensor_originals", "_processing issues",
            "_quarantine_superseded_2026-11-13", "_QUARANTINE_other",
        )
        root = Path(tempfile.gettempdir()) / "fixture-comix"
        for name in names:
            for prefix in (root, root / "Series"):
                directory = prefix / name.upper()
                with self.subTest(name=name, prefix=str(prefix)):
                    self.assertTrue(excluded_library_path(str(directory), str(root), directory=True))
                    self.assertTrue(excluded_library_path(str(directory / "Book.cbz"), str(root)))
        for name in ("Quarantine Story", "ai-decensor-originals extra", "_quarantine", "Book.cbz"):
            with self.subTest(ordinary=name):
                self.assertFalse(excluded_library_path(str(root / name / "Chapter.cbz"), str(root)))

    def test_a_fresh_crawl_never_queues_preserved_history_archives(self):
        # Exercise the actual directory traversal, without launching a worker.
        # Every fixture is eligible, so an exclusion bypass queues an extra row.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            for relative in (
                ".cbz-canonical-quarantine/Old.cbz",
                "Series/_quarantine_superseded_2026-11-13/Old.cbz",
                "AI_Decensor_Originals/Old.cbz",
                ".stignore/Old.cbz",
                "Ordinary/Chapter.cbz",
            ):
                make_cbz(root / relative)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan = store.start_scan(str(root))
            backlog = LibraryBacklog(store, lambda *args: None)
            backlog._crawl(scan, str(root))
            with store.connect() as db:
                rows = db.execute("SELECT source_path,state FROM books").fetchall()
            self.assertEqual([(row["source_path"], row["state"]) for row in rows],
                             [(str(root / "Ordinary" / "Chapter.cbz"), "queued")])
            self.assertEqual(store.queue_control(), "paused")

    def test_discovery_counts_image_pages_without_counting_auxiliary_files(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "Book.cbz"
            make_cbz(archive, page_count=3)

            inspection = inspect_cbz_eligibility(str(archive))

            self.assertEqual(inspection["page_count"], 3)

    def test_large_book_is_claimed_after_ordinary_book_including_legacy_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            large = root / "Large Series" / "Large.cbz"
            ordinary = root / "Short Series" / "Short.cbz"
            make_cbz(large, page_count=351)
            make_cbz(ordinary, page_count=2)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for archive in (large, ordinary):
                store.record_archive(
                    scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility
                )
            # Simulate an existing database whose page counts predate this feature.
            with store.connect() as db:
                db.execute("UPDATE books SET archive_page_count=NULL")

            self.assertEqual(store.claim_job()["source_path"], str(ordinary))
            self.assertEqual(store.claim_job()["source_path"], str(large))

    def test_series_with_more_than_six_books_is_claimed_after_small_series(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            large_series = root / "Seven Books"
            ordinary = root / "One Book" / "Only.cbz"
            series_books = [large_series / f"Book {number}.cbz" for number in range(1, 8)]
            for archive in series_books:
                make_cbz(archive)
            make_cbz(ordinary)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for archive in (*series_books, ordinary):
                store.record_archive(
                    scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility
                )

            self.assertEqual(store.claim_job()["source_path"], str(ordinary))
            self.assertEqual(store.claim_job()["source_path"], str(series_books[0]))

    def test_existing_database_migrates_queue_priority_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Series" / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(
                scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility
            )
            with store.connect() as db:
                db.execute("DROP INDEX books_series_idx")
                db.execute("DROP INDEX books_series_nocase_idx")
                db.execute("ALTER TABLE books DROP COLUMN archive_page_count")
                db.execute("ALTER TABLE books DROP COLUMN series_path")

            migrated = BacklogStore(str(database))
            with migrated.connect() as db:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(books)")}
                row = db.execute(
                    "SELECT archive_page_count,series_path FROM books WHERE source_path=?",
                    (str(archive),),
                ).fetchone()
            self.assertIn("archive_page_count", columns)
            self.assertIn("series_path", columns)
            self.assertIsNone(row["archive_page_count"])
            self.assertEqual(row["series_path"], str(archive.parent))

    def test_detection_plan_assigns_one_method_per_page_and_prefers_bars(self):
        result = normalize_detection_result({
            "page_count": 3,
            "pages_by_method": {
                "black_bars": ["001.jpg"],
                "transparent_black": ["001.jpg", "002.jpg"],
                "white_bars": ["002.jpg"],
                "mosaic": ["001.jpg", "003.jpg"],
            },
            "detected_methods": [
                "black_bars", "transparent_black", "white_bars", "mosaic"
            ],
        })

        self.assertEqual(result["pages_by_method"]["black_bars"], ["001.jpg"])
        self.assertEqual(result["pages_by_method"]["transparent_black"], ["002.jpg"])
        self.assertEqual(result["pages_by_method"]["white_bars"], [])
        self.assertEqual(result["pages_by_method"]["mosaic"], [])
        self.assertEqual(result["detected_methods"], ["black_bars", "transparent_black"])
        self.assertTrue(result["mosaic_skipped_due_to_bar"])

    def test_known_types_only_mode_is_opt_in_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            self.assertFalse(store.known_types_only())
            store.control_known_types_only(True)
            self.assertTrue(BacklogStore(str(database)).known_types_only())
            self.assertTrue(store.snapshot()["known_types_only"])

    def test_detection_mode_endpoint_persists_setting(self):
        import api

        with tempfile.TemporaryDirectory() as directory:
            store = BacklogStore(str(Path(directory) / "backlog.sqlite3"))
            with patch.object(api.library_backlog, "store", store):
                response = api.app.test_client().post(
                    "/api/library-backlog/known-types-only",
                    json={"enabled": True}, headers={"Origin": "http://localhost:3000"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(store.known_types_only())

    def test_detected_book_runs_only_matching_pass_and_persists_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            seen = []
            store.control_known_types_only(True)

            def detector(path, _job):
                seen.append(("detect", path))
                return {"page_count": 2, "pages_by_method": {
                    "black_bars": [], "transparent_black": [], "white_bars": [],
                    "mosaic": ["002.jpg"]}, "detected_methods": ["mosaic"]}

            def processor(path, sequence, _job):
                seen.append(("process", sequence))
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor, detector=detector)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(archive))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            self.assertEqual(seen, [("detect", str(archive)), ("process", ["mosaic"])])
            progress = BacklogStore(str(database)).book_progress(str(archive))
            self.assertEqual(progress["selected_sequence"], ["mosaic"])
            self.assertEqual(progress["detected_methods"], ["mosaic"])
            self.assertEqual(progress["detected_pages"]["mosaic"], ["002.jpg"])
            recent = store.snapshot()["recent_books"][0]
            self.assertIsNone(recent["detected_pages"])
            self.assertEqual(recent["detected_page_counts"]["mosaic"], 1)
            self.assertIsNotNone(progress["detection_checked_at"])
            self.assertEqual(progress["stages"][0]["state"], "not_selected")

    def test_no_detected_type_leaves_archive_unchanged_for_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            original = archive.read_bytes()
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            processed = []
            store.control_known_types_only(True)
            manager = LibraryBacklog(
                store, lambda *_: processed.append(True),
                detector=lambda *_: {"page_count": 1, "pages_by_method": {
                    method: [] for method in ("black_bars", "transparent_black", "white_bars", "mosaic")},
                    "detected_methods": []},
            )
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(archive))["state"] != "skipped":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)
            self.assertEqual(processed, [])
            self.assertEqual(archive.read_bytes(), original)
            progress = store.book_progress(str(archive))
            self.assertEqual(progress["detected_methods"], [])
            self.assertEqual(progress["selected_sequence"], [])

    def test_manual_queue_bypasses_automatic_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            store.requeue_book(str(archive), ["black_bars"])
            store.control_known_types_only(True)
            calls = []

            def processor(path, sequence, _job):
                calls.append(sequence)
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor, detector=lambda *_: self.fail("detector called"))
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(archive))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)
            self.assertEqual(calls, [["black_bars"]])
            self.assertEqual(store.book_progress(str(archive))["auto_detect"], 0)

    # Fixture pages are placeholder bytes; treat them as color so the
    # black-and-white bar set-aside does not stop the book under test.
    @patch("library_backlog.grayscale_bar_pages", return_value=[])
    def test_detector_failure_is_quarantined_and_queue_continues(self, _grayscale):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Bad Series" / "Bad.cbz"
            following = root / "Good Series" / "Good.cbz"
            make_cbz(archive)
            make_cbz(following)
            original = archive.read_bytes()
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for path in (archive, following):
                store.record_archive(scan_id, str(root), str(path), path.stat(), inspect_cbz_eligibility)
            store.control_known_types_only(True)
            processed = []

            def detector(path, _job):
                if path == str(archive):
                    raise RuntimeError("CBZ has no supported image pages to inspect")
                return {
                    "page_count": 1,
                    "pages_by_method": {
                        "black_bars": ["001.jpg"], "transparent_black": [],
                        "white_bars": [], "mosaic": [],
                    },
                    "detected_methods": ["black_bars"],
                }

            def processor(path, sequence, _job):
                processed.append(path)
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor, detector=detector)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(following))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            issue_path = Path(processing_issue_destination(str(archive), str(root)))
            progress = store.book_progress(str(issue_path))
            self.assertFalse(archive.exists())
            self.assertTrue(issue_path.exists())
            self.assertEqual(issue_path.read_bytes(), original)
            self.assertEqual(progress["state"], "quarantined")
            self.assertEqual(
                progress["last_error"],
                "Censorship check failed: RuntimeError: CBZ has no supported image pages to inspect",
            )
            self.assertIsNone(progress["detected_methods"])
            self.assertEqual(processed, [str(following)])
            snapshot = store.snapshot()
            self.assertEqual(snapshot["counts"]["quarantined"], 1)
            self.assertTrue(any(event["event_type"] == "job_quarantined"
                                and str(archive) in event["message"]
                                and str(issue_path) in event["message"]
                                for event in snapshot["events"]))

    def test_quarantine_move_failure_logs_error_and_pauses_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            store.control_known_types_only(True)

            manager = LibraryBacklog(
                store,
                lambda *_: self.fail("processor called"),
                detector=lambda *_: (_ for _ in ()).throw(RuntimeError("bad archive")),
            )
            with patch("library_backlog.os.rename", side_effect=OSError("access denied")):
                manager.resume_queue(retry_failed=False)
                manager._queue_thread.join(timeout=3)

            progress = store.book_progress(str(archive))
            self.assertTrue(archive.exists())
            self.assertEqual(progress["state"], "failed")
            self.assertIn("Censorship check failed: RuntimeError: bad archive", progress["last_error"])
            self.assertIn("could not move book to _processing issues: OSError: access denied",
                          progress["last_error"])
            self.assertEqual(store.queue_control(), "paused")

    def test_processing_failure_is_quarantined_and_queue_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            bad = root / "Bad.cbz"
            good = root / "Good.cbz"
            make_cbz(bad)
            make_cbz(good)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for path in (bad, good):
                store.record_archive(scan_id, str(root), str(path), path.stat(), inspect_cbz_eligibility)

            def processor(path, sequence, _job):
                if path == str(bad):
                    raise RuntimeError("model rejected page")
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(good))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            issue_path = Path(processing_issue_destination(str(bad), str(root)))
            self.assertEqual(store.book_progress(str(issue_path))["state"], "quarantined")
            self.assertEqual(store.book_progress(str(good))["state"], "completed")

    # Fixture pages are placeholder bytes; treat them as color so the
    # black-and-white bar set-aside does not stop the book under test.
    @patch("library_backlog.grayscale_bar_pages", return_value=[])
    def test_saved_detection_is_reused_after_interrupted_job(self, _grayscale):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            store.control_known_types_only(True)
            job = store.claim_job()
            store.save_detection(job["id"], {
                "page_count": 1,
                "pages_by_method": {"black_bars": ["001.jpg"], "transparent_black": [],
                                    "white_bars": [], "mosaic": []},
                "detected_methods": ["black_bars"],
            }, 2.5)
            restarted = BacklogStore(str(database))
            calls = []

            def processor(path, sequence, _job):
                calls.append(sequence)
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(restarted, processor, detector=lambda *_: self.fail("audit repeated"))
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and restarted.book_progress(str(archive))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)
            self.assertEqual(calls, [["black_bars"]])
            self.assertEqual(restarted.book_progress(str(archive))["detected_methods"], ["black_bars"])

    def test_elapsed_duration_formatting(self):
        self.assertEqual(format_elapsed_duration(0), "0s")
        self.assertEqual(format_elapsed_duration(377), "6m 17s")
        self.assertEqual(format_elapsed_duration(7384), "2h 3m 4s")

    def test_crawl_excludes_sync_history_folders_even_from_old_checkpoints(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            visible = root / "Series" / "Book.cbz"
            history = root / ".stversions" / "Series" / "Old.cbz"
            make_cbz(visible)
            make_cbz(history)
            self.assertTrue(excluded_library_path(str(history), str(root)))
            self.assertFalse(excluded_library_path(str(visible), str(root)))
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            manager = LibraryBacklog(store, lambda *_: None)
            scan_id = manager.start_scan(str(root), validate=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.scan_status(scan_id) != "completed":
                time.sleep(0.02)
            self.assertEqual(store.scan_status(scan_id), "completed")
            self.assertIsNone(store.snapshot()["current_file"])
            with store.connect() as db:
                paths = [row[0] for row in db.execute("SELECT source_path FROM books")]
            self.assertEqual(paths, [str(visible)])

    def test_batch_windows_use_denver_weekdays_and_every_night(self):
        zone = ZoneInfo("America/Denver")
        self.assertTrue(processing_window_status(datetime(2026, 9, 16, 10, tzinfo=zone))["in_window"])
        self.assertFalse(processing_window_status(datetime(2026, 9, 19, 10, tzinfo=zone))["in_window"])
        self.assertTrue(processing_window_status(datetime(2026, 9, 20, 2, tzinfo=zone))["in_window"])
        after_hours = processing_window_status(datetime(2026, 9, 18, 18, tzinfo=zone))
        self.assertFalse(after_hours["in_window"])
        self.assertEqual(after_hours["next_window_at"], "2026-09-19T00:00:00-06:00")

    def test_schedule_setting_survives_restart_and_claims_only_selected_root(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            first_root = base / "first"
            other_root = base / "other"
            first = first_root / "First.cbz"
            other = other_root / "Other.cbz"
            make_cbz(first)
            make_cbz(other)
            database = base / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            for root, archive in ((first_root, first), (other_root, other)):
                scan_id = store.start_scan(str(root))
                store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            store.control_schedule(True)
            recovered = BacklogStore(str(database))
            self.assertTrue(recovered.schedule_enabled())
            self.assertEqual(recovered.claim_job(root_path=str(other_root))["source_path"], str(other))
            self.assertEqual(recovered.claim_job(root_path=str(other_root)), None)
            self.assertEqual(recovered.claim_job(root_path=str(first_root))["source_path"], str(first))

    def test_scheduled_worker_waits_outside_window_then_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            window_open = [False]

            def window_status():
                return {"in_window": window_open[0], "next_window_at": "test window"}

            def processor(path, sequence, _job):
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor, sync_callback=lambda: None)
            with patch("library_backlog.SCHEDULE_ROOT", str(root)), patch(
                "library_backlog.processing_window_status", side_effect=window_status
            ):
                manager.set_batch_schedule(True)
                time.sleep(0.1)
                self.assertEqual(store.snapshot()["counts"]["queued"], 1)
                window_open[0] = True
                deadline = time.time() + 3
                while time.time() < deadline and store.snapshot()["counts"]["completed"] != 1:
                    time.sleep(0.02)
                self.assertEqual(store.snapshot()["counts"]["completed"], 1)
                manager.pause_queue()
                manager._queue_thread.join(timeout=2)
                self.assertTrue(store.schedule_enabled())
                self.assertFalse(store.scheduled_autostart())

    def test_x_queue_refuses_to_start_without_database_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            manager = LibraryBacklog(store, lambda *_: None)
            with patch("library_backlog.SCHEDULE_ROOT", str(root)):
                with self.assertRaisesRegex(ValueError, "handoff"):
                    manager.resume_queue()
                with self.assertRaisesRegex(ValueError, "handoff"):
                    manager.set_batch_schedule(True)
            self.assertEqual(store.snapshot()["counts"]["queued"], 1)
            self.assertFalse(store.schedule_enabled())

    def test_queue_refuses_without_required_backup_offload(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BacklogStore(str(Path(directory) / "backlog.sqlite3"))
            manager = LibraryBacklog(store, lambda *_: None,
                                     sync_callback=lambda: None, require_backup_offload=True)
            with self.assertRaisesRegex(ValueError, "backup offload"):
                manager.resume_queue()
            with self.assertRaisesRegex(ValueError, "backup offload"):
                manager.set_batch_schedule(True)
            self.assertFalse(store.schedule_enabled())

    def test_resume_rejects_unavailable_root_before_retrying_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            manager = LibraryBacklog(store, lambda *_: None)

            with patch("library_backlog.os.path.isdir", return_value=False):
                with self.assertRaisesRegex(ValueError, "unavailable to Camelia"):
                    manager.resume_queue()

            progress = store.book_progress(str(archive))
            self.assertEqual(progress["attempts"], 0)
            self.assertEqual(progress["state"], "queued")
            self.assertEqual(store.queue_control(), "paused")
            self.assertIsNone(manager._queue_thread)

    def test_missing_book_does_not_stop_other_queued_books(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            missing = root / "Missing.cbz"
            available = root / "Available.cbz"
            make_cbz(missing)
            make_cbz(available)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for archive in (missing, available):
                store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            missing.unlink()

            def processor(path, sequence, _job):
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(available))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            self.assertEqual(store.book_progress(str(missing))["state"], "skipped")
            self.assertEqual(store.book_progress(str(available))["state"], "completed")
            self.assertTrue(any(event["event_type"] == "job_skipped" for event in store.snapshot()["events"]))

    def test_cancel_current_book_skips_it_and_continues_with_next_book(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            cancelled = root / "Cancel Me.cbz"
            following = root / "Following.cbz"
            make_cbz(cancelled)
            make_cbz(following)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for archive in (cancelled, following):
                store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)

            processing_started = threading.Event()
            release_processor = threading.Event()

            def processor(path, sequence, _job):
                if path == str(cancelled):
                    processing_started.set()
                    release_processor.wait(timeout=2)
                    raise RuntimeError("model process terminated")
                add_uncensored_tag(path, sequence)
                return {"path": path}

            def cancel(_job):
                release_processor.set()
                return True

            manager = LibraryBacklog(store, processor, cancel_callback=cancel)
            manager.resume_queue(retry_failed=False)
            self.assertTrue(processing_started.wait(timeout=2))
            selected = manager.cancel_current_book()
            self.assertEqual(selected["source_path"], str(cancelled))

            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(following))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            self.assertEqual(store.book_progress(str(cancelled))["state"], "skipped")
            self.assertEqual(store.book_progress(str(following))["state"], "completed")
            self.assertTrue(cancelled.exists())
            self.assertTrue(any(event["event_type"] == "job_cancelled" for event in store.snapshot()["events"]))

    def test_source_moved_during_processing_is_skipped_without_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            moved = root / "Moved Away.cbz"
            following = root / "Following.cbz"
            make_cbz(moved)
            make_cbz(following)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for archive in (moved, following):
                store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)

            def processor(path, sequence, _job):
                if path == str(moved):
                    moved.unlink()
                    raise FileNotFoundError(path)
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(following))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            self.assertEqual(store.book_progress(str(moved))["state"], "skipped")
            self.assertEqual(store.book_progress(str(following))["state"], "completed")
            self.assertEqual(store.snapshot()["counts"]["failed"], 0)

    def test_unavailable_root_after_claim_does_not_consume_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            manager = LibraryBacklog(store, lambda *_: None)

            with patch("library_backlog.os.path.isdir", return_value=False):
                paused = manager._handle_source_access_error(
                    job, FileNotFoundError("mapped drive unavailable"), "Source preflight failed"
                )

            self.assertTrue(paused)
            progress = store.book_progress(str(archive))
            self.assertEqual(progress["attempts"], 0)
            self.assertEqual(progress["state"], "queued")
            self.assertEqual(store.queue_control(), "paused")
            self.assertTrue(any(event["event_type"] == "job_deferred" for event in store.snapshot()["events"]))

    def test_x_source_registration_precedes_processor_and_failure_pauses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            calls = []

            def prepare(_job):
                calls.append("register")
                raise RuntimeError("database unavailable")

            manager = LibraryBacklog(store, lambda *_: calls.append("process"),
                                     sync_callback=lambda: None, prepare_callback=prepare,
                                     require_source_registration=True)
            with patch("library_backlog.SCHEDULE_ROOT", str(root)):
                manager.resume_queue(retry_failed=False)
                deadline = time.time() + 3
                while time.time() < deadline and store.queue_control() != "paused":
                    time.sleep(0.02)
            self.assertEqual(calls, ["register"])
            self.assertEqual(store.snapshot()["counts"]["failed"], 1)
            manager._queue_thread.join(timeout=2)

    def test_only_known_book_local_registration_refusal_continues_to_next_book(self):
        for refusal in (SourcePreparationRefused('non-current'), RuntimeError('database unavailable')):
            with self.subTest(refusal=type(refusal).__name__), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'comix'
                paths = [root / 'Series' / name for name in ('a.cbz', 'b.cbz')]
                store = BacklogStore(str(Path(directory) / 'backlog.sqlite3'))
                scan = store.start_scan(str(root))
                for path in paths:
                    make_cbz(path)
                    store.record_archive(scan, str(root), str(path), path.stat(), inspect_cbz_eligibility)
                original = paths[0].read_bytes()
                calls = []
                def prepare(job):
                    calls.append(('register', job['source_path']))
                    if job['source_path'] == str(paths[0]):
                        raise refusal
                def processor(path, sequence, job):
                    calls.append(('process', path))
                    add_uncensored_tag(path, sequence)
                    return {'path': path}
                manager = LibraryBacklog(store, processor, sync_callback=lambda:None,
                                         prepare_callback=prepare, require_source_registration=True)
                try:
                    with patch('library_backlog.SCHEDULE_ROOT', str(root)):
                        manager.resume_queue(retry_failed=False)
                        deadline = time.time() + 4
                        while time.time() < deadline:
                            second = store.book_progress(str(paths[1]))['state']
                            if second == 'completed' or store.queue_control() == 'paused':
                                break
                            time.sleep(0.02)
                    self.assertEqual(store.book_progress(str(paths[0]))['state'], 'failed')
                    self.assertEqual(store.book_progress(str(paths[0]))['attempts'], 1)
                    self.assertEqual(paths[0].read_bytes(), original)
                    local = isinstance(refusal, SourcePreparationRefused)
                    self.assertEqual(second, 'completed' if local else 'queued')
                    self.assertEqual(store.queue_control(), 'running' if local else 'paused')
                    self.assertEqual(calls, [('register',str(paths[0]))] +
                        ([('register',str(paths[1])),('process',str(paths[1]))] if local else []))
                finally:
                    manager.pause_queue()
                    manager._queue_thread.join(timeout=2)


    def test_x_source_registration_runs_before_model_and_history_job_is_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Series" / "Book.cbz"
            history = root / ".stversions" / "History.cbz"
            make_cbz(archive)
            make_cbz(history)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(history), history.stat(), inspect_cbz_eligibility)
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            calls = []

            def processor(path, sequence, _job):
                calls.append("process")
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor, sync_callback=lambda: None,
                                     prepare_callback=lambda _job: calls.append("register"),
                                     require_source_registration=True)
            with patch("library_backlog.SCHEDULE_ROOT", str(root)):
                manager.resume_queue(retry_failed=False)
                deadline = time.time() + 3
                while time.time() < deadline and store.snapshot()["counts"]["completed"] != 1:
                    time.sleep(0.02)
                manager.pause_queue()
            manager._queue_thread.join(timeout=2)
            self.assertEqual(calls, ["register", "process"])
            self.assertEqual(store.snapshot()["counts"]["skipped"], 1)

    def test_handoff_failure_after_completion_pauses_without_reprocessing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            calls = []

            def processor(path, sequence, _job):
                calls.append("process")
                add_uncensored_tag(path, sequence)
                return {"path": path}

            sync_calls = []

            def sync():
                sync_calls.append("sync")
                if len(sync_calls) == 2:
                    raise RuntimeError("database unavailable")

            manager = LibraryBacklog(store, processor, sync_callback=sync)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.queue_control() != "paused":
                time.sleep(0.02)
            snapshot = store.snapshot()
            self.assertEqual(snapshot["counts"]["completed"], 1)
            self.assertEqual(snapshot["counts"]["failed"], 0)
            self.assertEqual(calls, ["process"])
            self.assertTrue(any(event["event_type"] == "sync_failure" for event in snapshot["events"]))
            manager._queue_thread.join(timeout=2)

    def test_backup_offload_failure_after_completion_pauses_without_reprocessing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            calls = []

            def processor(path, sequence, _job):
                calls.append("process")
                add_uncensored_tag(path, sequence)
                return {"path": path, "backup_path": str(Path(directory) / "original.cbz")}

            def offload(_job, result):
                if result is not None:
                    raise OSError("F: unavailable")

            manager = LibraryBacklog(store, processor, sync_callback=lambda: None,
                                     backup_callback=offload, require_backup_offload=True)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.queue_control() != "paused":
                time.sleep(0.02)
            snapshot = store.snapshot()
            self.assertEqual(snapshot["counts"]["completed"], 1)
            self.assertEqual(calls, ["process"])
            self.assertTrue(any(event["event_type"] == "backup_failure" for event in snapshot["events"]))
            manager._queue_thread.join(timeout=2)

    def test_changed_source_refuses_to_run_processor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            make_cbz(archive, "<ComicInfo><Title>Changed</Title></ComicInfo>")
            calls = []
            manager = LibraryBacklog(store, lambda *_: calls.append("process"),
                                     sync_callback=lambda: None,
                                     prepare_callback=lambda _job: calls.append("register"),
                                     require_source_registration=True)
            with patch("library_backlog.SCHEDULE_ROOT", str(root)):
                manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.snapshot()["counts"]["failed"] != 1:
                time.sleep(0.02)
            self.assertEqual(calls, [])
            self.assertIn("Source changed", next(event["message"] for event in store.snapshot()["events"]
                                                     if event["event_type"] == "job_failed"))
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

    def test_eligibility_uses_filename_title_and_tags_case_insensitively(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plain = root / "Plain.cbz"
            tagged = root / "Tagged.cbz"
            titled = root / "Titled.cbz"
            named = root / "Already DECENSORED.cbz"
            make_cbz(plain, "<ComicInfo><Title>Plain</Title><Tags>English, Color</Tags></ComicInfo>")
            make_cbz(tagged, "<ComicInfo><Tags>Color; UnCenSored</Tags></ComicInfo>")
            make_cbz(titled, "<ComicInfo><Title>Special decensored edition</Title></ComicInfo>")
            make_cbz(named)

            self.assertTrue(inspect_cbz_eligibility(str(plain))["eligible"])
            self.assertFalse(inspect_cbz_eligibility(str(tagged))["eligible"])
            self.assertFalse(inspect_cbz_eligibility(str(titled))["eligible"])
            self.assertFalse(inspect_cbz_eligibility(str(named))["eligible"])

    def test_tagging_preserves_metadata_is_idempotent_and_can_create_minimal_xml(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "Existing.cbz"
            missing = root / "Missing.cbz"
            make_cbz(existing, "<ComicInfo><Series>Example</Series><Tags>Color</Tags></ComicInfo>")
            make_cbz(missing)

            first = add_uncensored_tag(str(existing))
            second = add_uncensored_tag(str(existing))
            created = add_uncensored_tag(str(missing))

            self.assertTrue(first["changed"])
            self.assertFalse(first["created"])
            self.assertFalse(second["changed"])
            self.assertTrue(created["created"])
            for archive_path in (existing, missing):
                with zipfile.ZipFile(archive_path) as archive:
                    self.assertEqual(archive.read("extras/note.txt"), b"preserve me")
                    member = next(name for name in archive.namelist() if name.lower().endswith("comicinfo.xml"))
                    xml = ElementTree.fromstring(archive.read(member))
                    tags = next(element for element in xml.iter() if element.tag.lower().endswith("tags"))
                    self.assertEqual((tags.text or "").casefold().count("uncensored"), 1)

    def test_method_tags_allow_only_missing_methods_and_explicit_override(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "Already Uncensored.cbz"
            make_cbz(archive, "<ComicInfo><Title>Book</Title><Tags>Color</Tags></ComicInfo>")
            add_uncensored_tag(str(archive), ["black_bars"])
            add_uncensored_tag(str(archive), ["black_bars"])
            inspection = inspect_cbz_eligibility(str(archive))
            self.assertEqual(inspection["applied_methods"], ["black_bars"])
            self.assertEqual(pending_decensor_methods(inspection, ["black_bars", "mosaic"]), ["mosaic"])
            self.assertEqual(pending_decensor_methods(inspection, ["black_bars"]), [])
            self.assertEqual(pending_decensor_methods(inspection, ["black_bars"], True), ["black_bars"])
            with zipfile.ZipFile(archive) as cbz:
                tags = ElementTree.fromstring(cbz.read("metadata/ComicInfo.xml")).findtext("Tags")
            self.assertEqual(tags.casefold().count("camelia:black_bars"), 1)
            self.assertIn("Color", tags)

    def test_per_book_stage_markers_distinguish_finished_pass_from_applied_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            sequence = json.loads(job["selected_sequence"])
            for stage in sequence:
                store.update_stage(job["id"], stage, "stage_pending", f"Pending {stage}")
            self.assertIsNone(store.snapshot()["current_stage"])

            first = sequence[0]
            store.update_stage(job["id"], first, "stage_start", f"Starting {first}")
            self.assertEqual(store.snapshot()["current_stage"], first)
            store.update_stage(
                job["id"], first, "stage_complete", f"Completed {first}", 377.0
            )
            progress = store.book_progress(str(archive))
            self.assertEqual(progress["stages"][0]["state"], "passed")
            self.assertIsNone(progress["stages"][0]["applied_at"])
            self.assertEqual(progress["stages"][0]["duration_seconds"], 377.0)

            for stage in sequence[1:]:
                store.update_stage(job["id"], stage, "stage_start", f"Starting {stage}")
                store.update_stage(job["id"], stage, "stage_complete", f"Completed {stage}")
            add_uncensored_tag(str(archive), sequence)
            store.finish_job(job["id"], str(archive))
            restarted = BacklogStore(str(database))
            progress = restarted.book_progress(str(archive))
            self.assertEqual(progress["state"], "completed")
            self.assertEqual(progress["stages"][0]["duration_seconds"], 377.0)
            self.assertTrue(all(stage["state"] == "completed" and stage["applied_at"]
                                for stage in progress["stages"]))
            self.assertEqual(restarted.snapshot()["recent_books"][0]["id"], job["id"])
            restarted.requeue_book(str(archive), [first], reprocess=True)
            progress = restarted.book_progress(str(archive))
            self.assertEqual(progress["stages"][0]["state"], "pending")
            self.assertIsNotNone(progress["stages"][0]["applied_at"])
            self.assertEqual(progress["stages"][1]["state"], "completed")

    def test_finalization_timing_and_total_duration_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            sequence = json.loads(job["selected_sequence"])
            for stage in sequence:
                store.update_stage(job["id"], stage, "stage_start", f"Starting {stage}")
                store.update_stage(job["id"], stage, "stage_complete", f"Completed {stage}", 1.0)
            store.update_phase(job["id"], "cbz_rebuild", "phase_start", "Finalization start: CBZ rebuild")
            store.update_phase(
                job["id"], "cbz_rebuild", "phase_complete",
                "Finalization complete: CBZ rebuild (12s)", 12.0,
            )
            add_uncensored_tag(str(archive), sequence)
            store.finish_job(job["id"], str(archive), 42.0)

            progress = BacklogStore(str(database)).book_progress(str(archive))
            self.assertEqual(progress["duration_seconds"], 42.0)
            self.assertEqual(progress["finalization"][0]["phase"], "cbz_rebuild")
            self.assertEqual(progress["finalization"][0]["duration_seconds"], 12.0)

    def test_older_completed_backlog_gets_verified_stage_marker_backfill(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            sequence = json.loads(job["selected_sequence"])
            add_uncensored_tag(str(archive), sequence)
            store.finish_job(job["id"], str(archive))
            with store.connect() as db:
                db.execute("DELETE FROM book_stages WHERE book_id=?", (job["id"],))
                db.execute("DELETE FROM controls WHERE name='stage_marker_backfill_v1'")
            restarted = BacklogStore(str(database))
            stages = restarted.book_progress(str(archive))["stages"]
            self.assertTrue(all(stage["state"] == "completed" and stage["applied_at"]
                                for stage in stages))

    def test_stage_failure_and_restart_keep_accurate_attempt_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            sequence = json.loads(job["selected_sequence"])
            store.update_stage(job["id"], sequence[0], "stage_start", "Starting first")
            store.update_stage(job["id"], sequence[0], "stage_complete", "Completed first")
            store.update_stage(job["id"], sequence[1], "stage_start", "Starting second")
            store.update_stage(job["id"], sequence[1], "stage_failure", "Failed second: model error")
            store.fail_job(job["id"], "model error")
            restarted = BacklogStore(str(database))
            stages = restarted.book_progress(str(archive))["stages"]
            self.assertEqual([stage["state"] for stage in stages[:2]], ["passed", "failed"])
            self.assertFalse(any(stage["applied_at"] for stage in stages))
            self.assertIn("model error", stages[1]["last_error"])

            restarted.retry_failed()
            restarted.claim_job()
            restarted.update_stage(job["id"], sequence[0], "stage_pending", "Retry pending")
            self.assertEqual(restarted.book_progress(str(archive))["stages"][0]["state"], "pending")

    def test_interrupted_running_stage_is_not_reported_as_applied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = Path(directory) / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            store.update_stage(job["id"], "black_bars", "stage_start", "Starting black bars")
            restarted = BacklogStore(str(database))
            stage = restarted.book_progress(str(archive))["stages"][0]
            self.assertEqual(stage["state"], "interrupted")
            self.assertIsNone(stage["applied_at"])

    def test_book_progress_endpoint_exposes_stage_markers(self):
        import api

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            with patch.object(api.library_backlog, "store", store):
                response = api.app.test_client().get(
                    "/api/library-backlog/book-progress",
                    query_string={"source_path": str(archive)},
                    headers={"Origin": "http://localhost:3000"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["source_path"], str(archive))
            self.assertEqual(len(response.json["stages"]), 4)

    def test_unexpected_queue_control_failure_answers_in_json(self):
        """An unhandled error used to return Flask's HTML 500 page, which the
        UI showed as "Unexpected token '<' ... is not valid JSON" instead of
        the real cause (here, the lock timeout seen on cancel-current)."""
        import sqlite3

        import api

        with patch.object(
            api.library_backlog, "pause_queue",
            side_effect=sqlite3.OperationalError("database is locked"),
        ), patch.object(api.app.logger, "exception"):
            response = api.app.test_client().post(
                "/api/library-backlog/queue/pause",
                headers={"Origin": "http://localhost:3000"},
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json()["error"], "OperationalError: database is locked")

    def test_refused_crawl_start_is_saved_in_event_history(self):
        import api

        with tempfile.TemporaryDirectory() as directory:
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            with patch.object(api.library_backlog, "store", store), patch.object(
                api.library_backlog, "start_scan", side_effect=ValueError("test root unavailable")
            ):
                response = api.app.test_client().post(
                    "/api/library-backlog/scan/start",
                    json={"root": r"Z:\missing"},
                    headers={"Origin": "http://localhost:3000"},
                )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["error"], "test root unavailable")
            events = store.snapshot()["events"]
            self.assertTrue(any(
                event["event_type"] == "scan_start_refused"
                and event["message"] == "test root unavailable"
                for event in events
            ))

    def test_legacy_generic_marker_requires_override(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "Legacy.cbz"
            make_cbz(archive, "<ComicInfo><Tags>uncensored</Tags></ComicInfo>")
            inspection = inspect_cbz_eligibility(str(archive))
            self.assertEqual(pending_decensor_methods(inspection, ["mosaic"]), [])
            self.assertEqual(pending_decensor_methods(inspection, ["mosaic"], True), ["mosaic"])

    def test_crawl_skips_marked_book_but_manual_requeue_still_queues_missing_methods(self):
        """David's policy (#6257): the crawl never queues extra passes for a marked book.

        The book carries ``uncensored`` plus one method tag, so three passes are
        technically unrecorded. The crawl must skip it with the policy reason;
        an explicit manual requeue must still queue exactly the missing methods.
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive, "<ComicInfo><Tags>uncensored, camelia:black_bars</Tags></ComicInfo>")
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            self.assertEqual(store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility), "skipped")
            self.assertIsNone(store.claim_job())
            with store.connect() as db:
                row = db.execute("SELECT state, eligibility_reason, selected_sequence FROM books").fetchone()
            self.assertEqual((row["state"], row["eligibility_reason"]), ("skipped", MARKED_SKIP_REASON))
            self.assertEqual(json.loads(row["selected_sequence"]), [])
            # The manual path keeps its per-method behaviour.
            self.assertEqual(store.requeue_book(str(archive), DEFAULT_SEQUENCE),
                             ["transparent_black", "white_bars", "mosaic"])
            job = store.claim_job()
            self.assertEqual(json.loads(job["selected_sequence"]), ["transparent_black", "white_bars", "mosaic"])
            progress = store.book_progress(str(archive))
            self.assertEqual(progress["stages"][0]["state"], "not_selected")
            self.assertTrue(progress["stages"][0]["recorded_tag"])

    def test_crawl_still_queues_an_unmarked_book_with_partial_method_tags(self):
        """Only the uncensored/decensored marker triggers the skip, not method tags alone."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive, "<ComicInfo><Tags>camelia:black_bars</Tags></ComicInfo>")
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            self.assertEqual(store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility), "queued")
            job = store.claim_job()
            self.assertEqual(json.loads(job["selected_sequence"]), ["transparent_black", "white_bars", "mosaic"])

    def test_fully_recorded_marked_book_keeps_its_specific_skip_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            tags = ", ".join(["uncensored", *(f"camelia:{method}" for method in DEFAULT_SEQUENCE)])
            make_cbz(archive, f"<ComicInfo><Tags>{tags}</Tags></ComicInfo>")
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            self.assertEqual(store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility), "skipped")
            with store.connect() as db:
                reason = db.execute("SELECT eligibility_reason FROM books").fetchone()[0]
            self.assertEqual(reason, "All decensor methods already recorded")

    def test_manual_backlog_override_can_requeue_legacy_book(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Legacy.cbz"
            make_cbz(archive, "<ComicInfo><Tags>uncensored</Tags></ComicInfo>")
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            self.assertEqual(store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility), "skipped")
            with self.assertRaisesRegex(ValueError, "enable reprocess"):
                store.requeue_book(str(archive), ["mosaic"])
            self.assertEqual(store.requeue_book(str(archive), ["mosaic"], True), ["mosaic"])
            job = store.claim_job()
            self.assertEqual(json.loads(job["selected_sequence"]), ["mosaic"])
            # The worker needs the flag too, or the pipeline skips the book.
            self.assertEqual(job["reprocess"], 1)

    def test_unchanged_rescan_does_not_reopen_archive_or_duplicate_same_scan_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "Book.cbz"
            make_cbz(archive, "<ComicInfo><Title>Book</Title></ComicInfo>")
            store = BacklogStore(str(root / "state" / "backlog.sqlite3"))
            calls = []

            def inspector(path):
                calls.append(path)
                return inspect_cbz_eligibility(path)

            stat = archive.stat()
            first_scan = store.start_scan(str(root))
            store.record_archive(first_scan, str(root), str(archive), stat, inspector)
            store.record_archive(first_scan, str(root), str(archive), stat, inspector)
            store.set_scan_status(first_scan, "completed", "done")
            second_scan = store.start_scan(str(root))
            store.record_archive(second_scan, str(root), str(archive), stat, inspector)

            self.assertEqual(len(calls), 1)
            with store.connect() as db:
                first = db.execute("SELECT total_found FROM scans WHERE id=?", (first_scan,)).fetchone()[0]
                second = db.execute("SELECT total_found,scanned_count FROM scans WHERE id=?", (second_scan,)).fetchone()
            self.assertEqual(first, 1)
            self.assertEqual(tuple(second), (1, 0))

    def test_restart_recovers_directory_checkpoint_and_processing_job(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = root / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            self.assertEqual(store.claim_directory(scan_id), str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            job = store.claim_job()
            self.assertEqual(job["state"], "processing")

            recovered = BacklogStore(str(database))
            self.assertEqual(recovered.scan_status(scan_id), "paused")
            with recovered.connect() as db:
                directory_state = db.execute("SELECT status FROM scan_directories WHERE scan_id=?", (scan_id,)).fetchone()[0]
                job_state = db.execute("SELECT state,last_error FROM books WHERE id=?", (job["id"],)).fetchone()
            self.assertEqual(directory_state, "pending")
            self.assertEqual(job_state[0], "queued")
            self.assertIn("interrupted", job_state[1].lower())

    def test_existing_default_queue_gets_mosaic_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "Book.cbz"
            make_cbz(archive)
            database = root / "state" / "backlog.sqlite3"
            store = BacklogStore(str(database))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)
            with store.connect() as db:
                db.execute(
                    "UPDATE books SET selected_sequence=?, eligibility_version=1 WHERE source_path=?",
                    (json.dumps(["black_bars", "transparent_black", "white_bars"]), str(archive)),
                )
            recovered = BacklogStore(str(database))
            with recovered.connect() as db:
                sequence = db.execute("SELECT selected_sequence FROM books WHERE source_path=?", (str(archive),)).fetchone()[0]
            self.assertEqual(json.loads(sequence)[-1], "mosaic")

    def test_pause_and_resume_finishes_from_persisted_directory_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            make_cbz(root / "A" / "One.cbz")
            make_cbz(root / "B" / "Two.cbz")
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            manager = LibraryBacklog(store, lambda *_: None)
            scan_id = manager.start_scan(str(root), validate=False)
            manager.pause_scan(scan_id)
            deadline = time.time() + 2
            while time.time() < deadline and any(thread.is_alive() for thread in manager._scan_threads.values()):
                time.sleep(0.01)
            self.assertEqual(store.scan_status(scan_id), "paused")

            manager.start_scan(str(root), validate=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.scan_status(scan_id) != "completed":
                time.sleep(0.01)
            self.assertEqual(store.scan_status(scan_id), "completed")
            self.assertEqual(store.snapshot()["counts"]["queued"], 2)

    def test_unexpected_crawl_exception_is_persisted_as_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            root.mkdir()
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            manager = LibraryBacklog(store, lambda *_: None)

            with patch.object(manager, "_crawl", side_effect=RuntimeError("test crash")):
                scan_id = manager.start_scan(str(root), validate=False)
                manager._scan_threads[scan_id].join(timeout=2)

            self.assertEqual(store.scan_status(scan_id), "failed")
            events = store.snapshot()["events"]
            self.assertTrue(any(
                event["event_type"] == "scan_failed" and "test crash" in event["message"]
                for event in events
            ))

    def test_thread_start_failure_does_not_leave_crawl_running(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            root.mkdir()
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            manager = LibraryBacklog(store, lambda *_: None)

            with patch("library_backlog.threading.Thread.start", side_effect=RuntimeError("test start failure")):
                with self.assertRaisesRegex(RuntimeError, "could not start"):
                    manager.start_scan(str(root), validate=False)

            self.assertEqual(store.snapshot()["scan"]["status"], "failed")

    def test_overwrite_guard_refuses_unmarked_incoming_for_processed_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "destination.cbz"
            incoming = root / "incoming.cbz"
            accepted = root / "incoming uncensored.cbz"
            make_cbz(destination, "<ComicInfo><Tags>uncensored</Tags></ComicInfo>")
            make_cbz(incoming, "<ComicInfo><Tags>color</Tags></ComicInfo>")
            make_cbz(accepted, "<ComicInfo><Tags>color</Tags></ComicInfo>")
            with self.assertRaisesRegex(PermissionError, "Refusing to overwrite"):
                assert_overwrite_allowed(str(incoming), str(destination))
            assert_overwrite_allowed(str(accepted), str(destination))

    def test_successful_queue_job_requires_and_records_tagged_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archive = root / "Book.cbz"
            make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            store.record_archive(scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility)

            def processor(path, sequence, job):
                self.assertEqual(sequence, ["black_bars", "transparent_black", "white_bars", "mosaic"])
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.snapshot()["counts"]["completed"] != 1:
                time.sleep(0.01)
            snapshot = store.snapshot()
            self.assertEqual(snapshot["counts"]["completed"], 1)
            self.assertTrue(inspect_cbz_eligibility(str(archive))["already_processed"])
            self.assertTrue(any(event["event_type"] == "job_complete" for event in snapshot["events"]))
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)


class SingleBookRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'comix'
        self.store = BacklogStore(str(Path(self.temp.name) / 'queue.sqlite3'))
        scan = self.store.start_scan(str(self.root))
        self.paths = [self.root / name / 'Book.cbz' for name in ('Earlier', 'Pilot', 'Held', 'Failed')]
        self.ids = []
        for path in self.paths:
            make_cbz(path)
            self.store.record_archive(scan, str(self.root), str(path), path.stat(), inspect_cbz_eligibility)
            self.ids.append(self.store.book_progress(str(path))['id'])
        with self.store.connect() as db:
            db.execute('UPDATE books SET queue_priority=100 WHERE id=?', (self.ids[0],))
            db.execute("UPDATE books SET state='held' WHERE id=?", (self.ids[2],))
            db.execute("UPDATE books SET state='failed' WHERE id=?", (self.ids[3],))
        self.manager = None
        root_patch = patch('library_backlog.SCHEDULE_ROOT', str(self.root))
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.addCleanup(self.stop_worker)

    def manager_for(self, processor, **options):
        options.setdefault('sync_callback', lambda: None)
        options.setdefault('prepare_callback', lambda job: None)
        return LibraryBacklog(self.store, processor, **options)

    def stop_worker(self):
        if self.manager:
            self.manager.pause_queue()
            if self.manager._queue_thread:
                self.manager._queue_thread.join(timeout=2)

    def rows(self):
        with self.store.connect() as db:
            return {r['id']: dict(r) for r in db.execute('SELECT * FROM books')}

    def run_pilot(self, processor, **options):
        self.manager = self.manager_for(processor, **options)
        with patch.object(self.store, 'retry_failed', side_effect=AssertionError('failed jobs retried')):
            self.manager.run_one_book(self.ids[1])
            self.manager._queue_thread.join(timeout=2)
            if self.manager._queue_thread.is_alive():
                self.stop_worker()
                self.fail('single-book worker did not stop')
        self.assertEqual(self.store.queue_control(), 'paused')
        self.assertFalse(self.store.scheduled_autostart())
        self.assertIsNone(self.manager.single_book_id())
        rows = self.rows()
        for book, state in ((self.ids[0], 'queued'), (self.ids[2], 'held'), (self.ids[3], 'failed')):
            self.assertEqual((rows[book]['state'], rows[book]['attempts']), (state, 0))
        return rows

    def complete(self, path, sequence, job):
        self.assertEqual(job['id'], self.ids[1])
        add_uncensored_tag(path, sequence)
        return {'path': path, 'backup_path': 'fixture-backup'}

    def test_named_book_uses_registration_backup_and_handoff_without_touching_others(self):
        events = []
        def observe(event):
            self.assertEqual(self.store.queue_control(), 'paused')
            self.assertEqual(self.manager.single_book_id(), self.ids[1])
            events.append(event)
        def backup(job, result):
            observe('backup-after' if result else 'backup-before' if job else 'pending-backups')
        def process(*args):
            observe('process')
            return self.complete(*args)
        with patch('library_backlog.SCHEDULE_ROOT', str(self.root)):
            rows = self.run_pilot(process, backup_callback=backup,
                prepare_callback=lambda job: observe('register'),
                sync_callback=lambda: observe('handoff'))
        self.assertEqual(rows[self.ids[1]]['state'], 'completed')
        self.assertEqual(rows[self.ids[1]]['attempts'], 1)
        self.assertEqual(events, ['pending-backups','handoff','backup-before','register','process','backup-after','handoff'])

    def test_clean_detection_skip_stops_instead_of_processing_the_next_book(self):
        self.store.control_known_types_only(True)
        def detector(path, job):
            return {'page_count':1, 'detected_methods':[],
                    'pages_by_method':{m:[] for m in ('black_bars','transparent_black','white_bars','mosaic')}}
        rows = self.run_pilot(lambda *_: self.fail('clean book reached model'), detector=detector)
        self.assertEqual(rows[self.ids[1]]['state'], 'skipped')

    def test_book_local_registration_refusal_does_not_expand_one_book_budget(self):
        def prepare(job):
            raise SourcePreparationRefused('non-current')
        rows = self.run_pilot(lambda *_: self.fail('refused source reached model'), prepare_callback=prepare)
        self.assertEqual(rows[self.ids[1]]['state'], 'failed')
        self.assertEqual(rows[self.ids[1]]['attempts'], 1)

    def test_failure_outcomes_and_early_returns_always_pause(self):
        # Every case has another higher-priority book waiting. A failed pilot
        # must not turn into a successful run of that unrelated book.
        for mode in ('model','detector','backup-before','backup-after','register','handoff-before','handoff-after','claim','missing','changed','empty'):
            with self.subTest(mode=mode):
                with self.store.connect() as db:
                    db.execute("UPDATE books SET state='queued',attempts=0,archive_page_count=1,source_path=?,root_path=?,source_key=? WHERE id=?",
                               (str(self.paths[1]),str(self.root),os.path.normcase(os.path.abspath(self.paths[1])),self.ids[1]))
                make_cbz(self.paths[1])
                stat = self.paths[1].stat()
                with self.store.connect() as db:
                    db.execute('UPDATE books SET file_size=?,mtime_ns=? WHERE id=?', (stat.st_size,stat.st_mtime_ns,self.ids[1]))
                self.store.control_known_types_only(mode == 'detector')
                calls = []
                def fail(): raise RuntimeError('injected pilot failure')
                def processor(*args):
                    return fail() if mode == 'model' else self.complete(*args)
                def backup(job, result):
                    if (mode == 'backup-before' and job and result is None) or (mode == 'backup-after' and result): fail()
                def handoff():
                    calls.append('handoff')
                    if mode == 'handoff-before' or (mode == 'handoff-after' and len(calls) == 2): fail()
                if mode == 'missing': self.paths[1].unlink()
                if mode == 'changed': self.paths[1].write_bytes(b'changed after discovery')
                if mode == 'empty':
                    with self.store.connect() as db: db.execute('UPDATE books SET archive_page_count=0 WHERE id=?', (self.ids[1],))
                original_claim = self.store.claim_job
                def claim(**kwargs):
                    return fail() if mode == 'claim' else original_claim(**kwargs)
                with patch('library_backlog.SCHEDULE_ROOT', str(self.root)), patch.object(self.store,'claim_job',side_effect=claim):
                    rows = self.run_pilot(processor, detector=lambda *_: fail(), backup_callback=backup,
                        prepare_callback=lambda _: fail() if mode == 'register' else None, sync_callback=handoff)
                    row = rows[self.ids[1]]
                    self.assertEqual(row['source_key'], os.path.normcase(os.path.abspath(row['source_path'])))

    def test_requeued_selected_id_is_not_claimed_a_second_time(self):
        calls = []
        def handoff():
            calls.append('handoff')
            if len(calls) == 2:
                self.store.requeue_book(str(self.paths[1]), ['black_bars'], reprocess=True, automatic=False)
                # An old control writer can still set the durable value; the
                # claim budget is independent of the public Resume refusal.
                self.store.control_queue('running')
        rows = self.run_pilot(self.complete, sync_callback=handoff)
        self.assertEqual(len(calls), 2)
        self.assertEqual(rows[self.ids[1]]['state'], 'queued')
        self.assertEqual(rows[self.ids[1]]['attempts'], 0)  # explicit requeue resets attempts
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE book_id=? AND event_type='job_start'", (self.ids[1],)).fetchone()[0], 1)

    def test_book_held_between_request_and_claim_does_not_fall_back(self):
        def backup(job, result):
            if job is None: self.store.edit_queue_books([self.ids[1]], 'hold')
        rows = self.run_pilot(lambda *_: self.fail('held pilot processed'), backup_callback=backup)
        self.assertEqual((rows[self.ids[1]]['state'], rows[self.ids[1]]['attempts']), ('held', 0))

    def test_invalid_identity_state_schedule_or_worker_is_refused_without_start(self):
        manager = self.manager_for(lambda *_: self.fail('refused request ran'))
        self.manager = manager
        for value in (True, None, '2', 1.2, 0, -1, 999999, self.ids[2], self.ids[3]):
            with self.subTest(value=value), self.assertRaises(ValueError): manager.run_one_book(value)
        self.store.control_schedule(True)
        with self.assertRaisesRegex(ValueError, 'schedule'): manager.run_one_book(self.ids[1])
        self.store.control_schedule(False)
        self.store.control_queue('running')
        with self.assertRaisesRegex(ValueError, 'Pause'): manager.run_one_book(self.ids[1])
        self.store.control_queue('paused')
        with self.store.connect() as db: db.execute("UPDATE books SET state='processing' WHERE id=?", (self.ids[0],))
        with self.assertRaisesRegex(ValueError, 'Pause'): manager.run_one_book(self.ids[1])
        self.assertIsNone(manager._queue_thread)

    def test_thread_start_failure_leaves_queue_paused(self):
        manager = self.manager_for(self.complete)
        for mode in ('one','normal'):
            for target in ('library_backlog.threading.Thread.start','library_backlog.threading.Thread'):
                with self.subTest(target=target,mode=mode):
                    self.store.control_queue('paused')
                    with patch(target, side_effect=RuntimeError('no worker')):
                        with self.assertRaisesRegex(RuntimeError, 'no worker'):
                            if mode == 'one': manager.run_one_book(self.ids[1])
                            else: manager.resume_queue(retry_failed=False)
                    self.assertEqual(self.store.queue_control(), 'paused')
                    self.assertIsNone(manager._queue_thread)
                    self.assertIsNone(manager.single_book_id())

    def test_retired_ambiguous_and_exhausted_identity_are_refused_without_archive_io(self):
        manager = self.manager_for(self.complete)
        self.manager = manager
        with self.store.connect() as db:
            db.execute('UPDATE books SET root_path=? WHERE id=?', (r'Z:\comics\Comix',self.ids[1]))
        with patch('library_backlog.os.path.isdir', side_effect=AssertionError('replica probe')):
            with self.assertRaisesRegex(ValueError,'Retired'): manager.run_one_book(self.ids[1])
        with self.store.connect() as db:
            db.execute('UPDATE books SET root_path=? WHERE id=?', (str(self.root),self.ids[1]))
            db.execute('UPDATE books SET source_key=(SELECT source_key FROM books WHERE id=?) WHERE id=?', (self.ids[1],self.ids[0]))
        with self.assertRaisesRegex(ValueError,'ambiguous'): manager.run_one_book(self.ids[1])
        with self.store.connect() as db:
            db.execute('UPDATE books SET source_key=source_path WHERE id=?', (self.ids[0],))
            db.execute('UPDATE books SET attempts=max_retries+1 WHERE id=?', (self.ids[1],))
        with self.assertRaisesRegex(ValueError,'claimable'): manager.run_one_book(self.ids[1])
        self.assertEqual(self.store.queue_control(), 'paused')

    def test_second_launch_and_manual_resume_cannot_remove_the_running_budget(self):
        entered, release = threading.Event(), threading.Event()
        def processor(*args):
            entered.set()
            self.assertTrue(release.wait(2))
            return self.complete(*args)
        self.manager = self.manager_for(processor)
        self.manager.run_one_book(self.ids[1])
        try:
            self.assertTrue(entered.wait(2))
            with self.assertRaisesRegex(ValueError,'Pause'): self.manager.run_one_book(self.ids[0])
            with self.assertRaisesRegex(ValueError, 'single-book'):
                self.manager.resume_queue(retry_failed=False)
        finally:
            release.set()
            self.manager._queue_thread.join(2)
        self.assertFalse(self.manager._queue_thread.is_alive())
        self.assertEqual(self.store.queue_control(), 'paused')
        self.assertEqual(self.rows()[self.ids[0]]['attempts'], 0)

    def test_paused_worker_finishing_callbacks_still_blocks_a_second_launch(self):
        finishing, release = threading.Event(), threading.Event()
        def backup(job, result):
            if result:
                finishing.set()
                self.assertTrue(release.wait(2))
        self.manager = self.manager_for(self.complete, backup_callback=backup)
        self.manager.run_one_book(self.ids[1])
        try:
            self.assertTrue(finishing.wait(2))
            self.manager.pause_queue()
            self.assertIsNone(self.store.processing_book())
            with self.assertRaisesRegex(ValueError, 'Pause'): self.manager.run_one_book(self.ids[0])
            self.assertEqual(self.store.queue_control(), 'paused')
        finally:
            release.set()
            self.manager._queue_thread.join(2)

    def test_one_book_still_requires_all_integration_preflights(self):
        with patch('library_backlog.SCHEDULE_ROOT', str(self.root)):
            cases = ({'require_backup_offload':True}, {'require_source_registration':True,'sync_callback':lambda:None}, {})
            for options in cases:
                manager = LibraryBacklog(self.store, self.complete, **options)
                with self.subTest(options=options), self.assertRaises(ValueError): manager.run_one_book(self.ids[1])
        self.assertEqual(self.store.queue_control(), 'paused')

    def test_named_run_refuses_other_roots_outside_sources_and_excluded_trees(self):
        manager = self.manager_for(self.complete)
        self.manager = manager
        for root, source in ((str(self.root.parent / 'other'),str(self.paths[1])),
                             (str(self.root),str(self.root.parent / 'outside.cbz')),
                             (str(self.root),str(self.root / '.stversions' / 'Book.cbz'))):
            with self.subTest(root=root,source=source):
                with self.store.connect() as db:
                    db.execute('UPDATE books SET root_path=?,source_path=? WHERE id=?', (root,source,self.ids[1]))
                with self.assertRaisesRegex(ValueError, 'active library'): manager.run_one_book(self.ids[1])
        self.assertIsNone(manager._queue_thread)
        self.assertEqual(self.store.queue_control(), 'paused')

    def test_local_api_validates_one_book_body_and_never_uses_resume(self):
        import api
        from unittest.mock import Mock
        fake = Mock()
        fake.store.snapshot.return_value = self.store.snapshot()
        fake.single_book_id.return_value = self.ids[1]
        client = api.app.test_client()
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost:3000'
        with patch.object(api, 'library_backlog', fake):
            self.assertEqual(client.get('/api/library-backlog').json.get('single_book_id'), self.ids[1])
            response = client.post('/api/library-backlog/queue/one', json={'book_id':self.ids[1]})
            self.assertEqual(response.status_code, 200)
            fake.run_one_book.assert_called_once_with(self.ids[1])
            fake.resume_queue.assert_not_called()
            for body in (None, [], 'bad'):
                self.assertEqual(client.post('/api/library-backlog/queue/one', json=body).status_code, 400)
            fake.run_one_book.side_effect = ValueError('refused safely')
            self.assertEqual(client.post('/api/library-backlog/queue/one', json={'book_id':self.ids[1]}).status_code, 400)
            response = client.post('/api/library-backlog/queue/one', json={'book_id':self.ids[1]},headers={'Origin':'https://remote.example'})
            self.assertEqual(response.status_code, 403)

    def test_api_resume_refuses_a_bounded_run_before_retrying_failed_jobs(self):
        import api
        entered, release = threading.Event(), threading.Event()
        def processor(*args):
            entered.set()
            self.assertTrue(release.wait(2))
            return self.complete(*args)
        self.manager = self.manager_for(processor)
        self.manager.run_one_book(self.ids[1])
        try:
            self.assertTrue(entered.wait(2))
            client = api.app.test_client()
            client.environ_base['HTTP_ORIGIN'] = 'http://localhost:3000'
            with patch.object(api, 'library_backlog', self.manager), \
                    patch.object(self.store, 'retry_failed', side_effect=AssertionError('failed jobs retried')):
                response = client.post('/api/library-backlog/queue/resume')
            self.assertEqual(response.status_code, 400)
            self.assertIn('single-book', response.json['error'])
            self.assertEqual(self.store.queue_control(), 'paused')
            self.assertEqual(self.rows()[self.ids[3]]['state'], 'failed')
        finally:
            release.set()
            self.manager._queue_thread.join(2)
        self.assertEqual(self.rows()[self.ids[0]]['attempts'], 0)


class ClaimQueryPlanTests(unittest.TestCase):
    def test_claim_series_count_uses_an_index_instead_of_scanning_books(self):
        """claim_job holds the write lock while it searches, so a full scan per
        queued book (~80s on a 39k-book library) made every queue control
        button fail with "database is locked". Capture the SQL claim_job
        actually runs and require every series count to be an index search."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            archives = [root / f"Series {number}" / "Book.cbz" for number in range(3)]
            for archive in archives:
                make_cbz(archive)
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for archive in archives:
                store.record_archive(
                    scan_id, str(root), str(archive), archive.stat(), inspect_cbz_eligibility
                )

            statements = []
            native_connect = store.connect

            @contextmanager
            def traced_connect():
                with native_connect() as db:
                    db.set_trace_callback(statements.append)
                    yield db

            with patch.object(store, "connect", traced_connect):
                self.assertIsNotNone(store.claim_job())

            series_queries = [sql for sql in statements if "related.series_path" in sql]
            self.assertTrue(series_queries)
            with store.connect() as db:
                for sql in series_queries:
                    plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
                    self.assertFalse(
                        [step for step in plan if step.startswith("SCAN related")], plan
                    )


if __name__ == "__main__":
    unittest.main()
