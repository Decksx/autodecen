"""The bar change guard holds over-edited books before install (2026-12-21 damage)."""
from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

import api
from library_backlog import BacklogStore, LibraryBacklog, add_uncensored_tag, inspect_cbz_eligibility


def make_cbz(path: Path, comicinfo: str | None = None) -> None:
    """A one-page CBZ; the page bytes are never decoded by these tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.jpg", b"not-read-by-metadata-inspection")
        if comicinfo is not None:
            archive.writestr("ComicInfo.xml", comicinfo.encode("utf-8"))


class BarChangeGuardRuleTests(unittest.TestCase):
    def test_bar_pass_changing_most_pages_is_held(self):
        # The damaging run: transparent_black + white_bars repainted 19 of 22 pages.
        with self.assertRaises(api.ChangeGuardHeld) as caught:
            api.check_bar_change_guard(("transparent_black", "white_bars"), 19, 22)
        self.assertTrue(caught.exception.hold_for_review)
        self.assertIn("19 of 22", str(caught.exception))

    def test_bar_pass_at_or_under_the_limit_installs(self):
        # Exactly half is allowed; the rule is "more than" the limit.
        api.check_bar_change_guard(("black_bars",), 11, 22)
        api.check_bar_change_guard(("white_bars",), 2, 40)

    def test_mosaic_only_run_is_exempt(self):
        # Mosaic was not part of the failure, and a heavily mosaicked book is legitimate.
        api.check_bar_change_guard(("mosaic",), 30, 30)

    def test_mixed_run_with_any_bar_method_is_guarded(self):
        with self.assertRaises(api.ChangeGuardHeld):
            api.check_bar_change_guard(("mosaic", "black_bars"), 30, 30)

    def test_empty_book_does_not_divide_by_zero(self):
        api.check_bar_change_guard(("black_bars",), 0, 0)


def _png(fill):
    buffer = io.BytesIO()
    image = Image.new("RGB", (120, 160), "white")
    ImageDraw.Draw(image).rectangle((20, 30, 100, 130), fill=fill)
    image.save(buffer, "PNG")
    return buffer.getvalue()


class GuardWiringTests(unittest.TestCase):
    def test_over_edited_archive_is_refused_before_backup_or_install(self):
        # Exercises the real rebuild path: if the guard call were removed from
        # create_processed_cbz, the original would be backed up and replaced.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lib" / "Book.cbz"
            source.parent.mkdir()
            with zipfile.ZipFile(source, "w") as cbz:
                cbz.writestr("001.png", _png("red"))
                cbz.writestr("002.png", _png("blue"))
            before = source.read_bytes()
            results = []
            for number in (1, 2):  # both pages repainted: 2 of 2 changed
                out = root / f"out-{number}.png"
                out.write_bytes(_png("black"))
                results.append({"processed_path": str(out), "filename": f"00{number}.png"})
            context = {
                "archive_path": str(source),
                "page_member_indices": [0, 1],
                "original_name": "Book.cbz",
                "source_path": str(source),
                "output_mode": "replace",
                "backup_dir": str(root / "backups"),
                "completed_methods": ["transparent_black"],
            }
            with self.assertRaises(api.ChangeGuardHeld):
                api.create_processed_cbz(results, context, "guard-test-session")
            self.assertEqual(source.read_bytes(), before)
            self.assertFalse((root / "backups").exists())
            # The temporary rebuilt archive was cleaned up too.
            self.assertEqual(sorted(p.name for p in source.parent.iterdir()), ["Book.cbz"])


class HeldBookBacklogTests(unittest.TestCase):
    def test_held_book_is_skipped_in_place_not_quarantined(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "comix"
            held = root / "Held.cbz"
            good = root / "Good.cbz"
            make_cbz(held)
            make_cbz(good)
            before = held.read_bytes()
            store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
            scan_id = store.start_scan(str(root))
            for path in (held, good):
                store.record_archive(scan_id, str(root), str(path), path.stat(), inspect_cbz_eligibility)

            def processor(path, sequence, _job):
                if path == str(held):
                    raise api.ChangeGuardHeld("Held for review: bar pass changed 19 of 22 pages")
                add_uncensored_tag(path, sequence)
                return {"path": path}

            manager = LibraryBacklog(store, processor)
            manager.resume_queue(retry_failed=False)
            deadline = time.time() + 3
            while time.time() < deadline and store.book_progress(str(good))["state"] != "completed":
                time.sleep(0.02)
            manager.pause_queue()
            manager._queue_thread.join(timeout=2)

            progress = store.book_progress(str(held))
            self.assertEqual(progress["state"], "skipped")
            self.assertIn("19 of 22", progress["last_error"])
            # Still in the library, byte for byte; the queue carried on.
            self.assertEqual(held.read_bytes(), before)
            self.assertEqual(store.book_progress(str(good))["state"], "completed")


class StyleTagRuleTests(unittest.TestCase):
    def test_3d_and_ai_tags_match_in_their_library_spellings(self):
        from library_backlog import bar_excluded_style_tag
        for tags in (["3D"], ["Other: AI Generated"], ['Tag: "AI Generated"'], ["AI Gen"],
                     ["AI generated \u25ca"], ["3D Comics"], ["Parody: Koikatsu"], ["Western CG"]):
            self.assertIsNotNone(bar_excluded_style_tag(json.dumps(tags)), tags)

    def test_character_names_and_negations_do_not_match(self):
        from library_backlog import bar_excluded_style_tag
        for tags in (["Character: Ai Hayasaka"], ["Not AI Generated"], ["Big Breasts", "Color"], [],
                     ["Parody: Summertime Render"]):
            self.assertIsNone(bar_excluded_style_tag(json.dumps(tags)), tags)

    def test_unreadable_tag_data_counts_as_untagged(self):
        from library_backlog import bar_excluded_style_tag
        self.assertIsNone(bar_excluded_style_tag("not json"))
        self.assertIsNone(bar_excluded_style_tag(None))


class StyleTagBacklogTests(unittest.TestCase):
    def _run(self, directory, comicinfo, methods):
        root = Path(directory) / "comix"
        book = root / "Book.cbz"
        make_cbz(book, comicinfo)
        before = book.read_bytes()
        store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
        scan_id = store.start_scan(str(root))
        store.record_archive(scan_id, str(root), str(book), book.stat(), inspect_cbz_eligibility)
        store.requeue_book(str(book), methods, True)
        calls = []

        def processor(path, sequence, _job):
            calls.append(list(sequence))
            add_uncensored_tag(path, sequence)
            return {"path": path}

        manager = LibraryBacklog(store, processor)
        manager.resume_queue(retry_failed=False)
        deadline = time.time() + 3
        while time.time() < deadline and store.book_progress(str(book))["state"] in ("queued", "processing"):
            time.sleep(0.02)
        manager.pause_queue()
        manager._queue_thread.join(timeout=2)
        return store.book_progress(str(book)), calls, before, book

    def test_tagged_3d_book_with_only_bar_methods_is_skipped_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            progress, calls, before, book = self._run(
                directory, "<ComicInfo><Tags>3D, Big Breasts</Tags></ComicInfo>",
                ["transparent_black", "white_bars"])
            self.assertEqual(calls, [])
            self.assertEqual(progress["state"], "skipped")
            self.assertIn("3D", progress["last_error"])
            self.assertEqual(book.read_bytes(), before)

    def test_tagged_ai_book_still_gets_its_mosaic_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            progress, calls, _before, _book = self._run(
                directory, "<ComicInfo><Tags>Other: AI Generated</Tags></ComicInfo>",
                ["white_bars", "mosaic"])
            self.assertEqual(calls, [["mosaic"]])

    def test_untagged_book_runs_its_bar_methods(self):
        with tempfile.TemporaryDirectory() as directory:
            progress, calls, _before, _book = self._run(
                directory, "<ComicInfo><Tags>Color</Tags></ComicInfo>", ["white_bars"])
            self.assertEqual(calls, [["white_bars"]])


if __name__ == "__main__":
    unittest.main()
