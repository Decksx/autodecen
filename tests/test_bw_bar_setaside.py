"""Black-and-white pages with bar detections are set aside, not repainted (2026-12-22).

On B&W pages the detector reads solid black ink (belts, ties, lettering) as
censor bars, so a book with any bar-flagged B&W page must not reach the
processor. Color pages are unaffected, including color pages at the start of
a book whose story pages are black and white.
"""
from __future__ import annotations

import io
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from PIL import Image

from library_backlog import (
    BW_BAR_SETASIDE_REASON, BacklogStore, LibraryBacklog, add_uncensored_tag,
    grayscale_bar_pages, inspect_cbz_eligibility,
)


def page(color: bool) -> bytes:
    """A 64px PNG: half red when color, half black (solid ink) when not."""
    image = Image.new("RGB", (64, 64), (255, 255, 255))
    image.paste((220, 30, 30) if color else (0, 0, 0), (0, 0, 64, 32))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def make_book(path: Path, pages: dict[str, bool]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, color in pages.items():
            archive.writestr(name, page(color))


def detection(**pages_by_method):
    pages = {method: list(pages_by_method.get(method, ()))
             for method in ("black_bars", "transparent_black", "white_bars", "mosaic")}
    return {"page_count": 3, "pages_by_method": pages,
            "detected_methods": [m for m, names in pages.items() if names]}


class GrayscaleBarPagesTests(unittest.TestCase):
    def test_reports_only_flagged_black_and_white_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "Book.cbz"
            make_book(book, {"001.png": True, "002.png": False, "003.png": False})
            self.assertEqual(
                grayscale_bar_pages(str(book), detection(black_bars=["001.png", "003.png"])["pages_by_method"]),
                ["003.png"])

    def test_mosaic_pages_are_not_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "Book.cbz"
            make_book(book, {"001.png": False, "002.png": False, "003.png": False})
            self.assertEqual(grayscale_bar_pages(str(book), detection(mosaic=["002.png"])["pages_by_method"]), [])

    def test_undecodable_flagged_page_counts_as_black_and_white(self):
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "Book.cbz"
            with zipfile.ZipFile(book, "w") as archive:
                archive.writestr("001.png", b"not an image")
            self.assertEqual(grayscale_bar_pages(str(book), detection(white_bars=["001.png"])["pages_by_method"]),
                             ["001.png"])


class BlackAndWhiteSetAsideBacklogTests(unittest.TestCase):
    def _run(self, directory, pages, found):
        root = Path(directory) / "comix"
        book = root / "Book.cbz"
        make_book(book, pages)
        before = book.read_bytes()
        store = BacklogStore(str(Path(directory) / "state" / "backlog.sqlite3"))
        scan_id = store.start_scan(str(root))
        store.record_archive(scan_id, str(root), str(book), book.stat(), inspect_cbz_eligibility)
        store.control_known_types_only(True)
        calls = []

        def processor(path, sequence, _job):
            calls.append(list(sequence))
            add_uncensored_tag(path, sequence)
            return {"path": path}

        manager = LibraryBacklog(store, processor, detector=lambda *_: found)
        manager.resume_queue(retry_failed=False)
        deadline = time.time() + 3
        while time.time() < deadline and store.book_progress(str(book))["state"] in ("queued", "processing"):
            time.sleep(0.02)
        manager.pause_queue()
        manager._queue_thread.join(timeout=2)
        return store.book_progress(str(book)), calls, before, book

    def test_color_intro_then_black_and_white_story_is_set_aside_untouched(self):
        # The case David raised: color opening pages, B&W story pages, and the
        # detector flags bars on both. Nothing may be processed.
        with tempfile.TemporaryDirectory() as directory:
            progress, calls, before, book = self._run(
                directory, {"001.png": True, "002.png": False, "003.png": False},
                detection(black_bars=["001.png", "003.png"]))
            self.assertEqual(calls, [])
            self.assertEqual(progress["state"], "skipped")
            self.assertTrue(progress["last_error"].startswith(BW_BAR_SETASIDE_REASON))
            self.assertEqual(book.read_bytes(), before)

    def test_bars_only_on_color_pages_of_a_mixed_book_are_processed(self):
        with tempfile.TemporaryDirectory() as directory:
            progress, calls, _before, _book = self._run(
                directory, {"001.png": True, "002.png": False, "003.png": False},
                detection(black_bars=["001.png"]))
            self.assertEqual(calls, [["black_bars"]])
            self.assertEqual(progress["state"], "completed")

    def test_black_and_white_mosaic_book_still_runs_mosaic(self):
        with tempfile.TemporaryDirectory() as directory:
            progress, calls, _before, _book = self._run(
                directory, {"001.png": False, "002.png": False, "003.png": False},
                detection(mosaic=["002.png"]))
            self.assertEqual(calls, [["mosaic"]])


if __name__ == "__main__":
    unittest.main()
