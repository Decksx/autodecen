"""Manual bar review: masks drawn by a person reach exactly the pages they marked.

What these would catch:
- snapping that drops a reviewer's mark, or spreads past the brushed area;
- a mask of the wrong size, or not a PNG, being accepted;
- the review routes answering another computer, or another website's page;
- submit not saving the masks with the file version, not keeping training
  samples of the untouched page, or not queuing exactly manual_bars;
- a "nothing here" review queuing a repair;
- the worker painting masks onto a book that changed since review, or a stale
  review moving the book to processing-issues instead of holding it in place;
- manual_bars running without masks, or masks smuggling in other methods;
- the manual_bars tag not being recognised once written.
"""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

import api
import manual_review
from library_backlog import (
    BW_BAR_SETASIDE_REASON, BacklogStore, LibraryBacklog, add_uncensored_tag, inspect_cbz_eligibility,
)

SIZE = (200, 300)


def bw_page(bar=(60, 100, 140, 140)) -> bytes:
    """A grey B&W page with one solid black bar."""
    image = Image.new("RGB", SIZE, (150, 150, 150))
    ImageDraw.Draw(image).rectangle(bar, fill=(0, 0, 0))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def mask_url(box, size=SIZE) -> str:
    mask = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(mask).rectangle(box, fill=(229, 72, 77, 255))
    out = io.BytesIO()
    mask.save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def white_pixels(image: Image.Image) -> int:
    return image.histogram()[255]


class TightenTests(unittest.TestCase):
    def test_rough_brush_snaps_to_the_bar_and_stays_inside_the_brush(self):
        page = Image.open(io.BytesIO(bw_page())).convert("RGB")
        rough = Image.new("L", SIZE, 0)
        ImageDraw.Draw(rough).rectangle((40, 80, 160, 160), fill=255)

        snapped = manual_review.tighten(page, rough)

        bar = 81 * 41
        self.assertGreaterEqual(white_pixels(snapped), bar)            # the whole bar
        self.assertLess(white_pixels(snapped), white_pixels(rough) * 0.6)  # not the grey around it
        outside = Image.composite(snapped, Image.new("L", SIZE, 0), rough.point(lambda v: 255 - v))
        self.assertEqual(white_pixels(outside), 0)

    def test_brush_cutting_across_a_bar_never_grows_past_the_brush(self):
        # The brush covers only the middle of the bar, so the kept part touches
        # the brush edge; growing it for anti-aliasing must stop at the brush.
        page = Image.open(io.BytesIO(bw_page())).convert("RGB")
        rough = Image.new("L", SIZE, 0)
        ImageDraw.Draw(rough).rectangle((80, 90, 120, 150), fill=255)
        snapped = manual_review.tighten(page, rough)
        outside = Image.composite(snapped, Image.new("L", SIZE, 0), rough.point(lambda v: 255 - v))
        self.assertEqual(white_pixels(outside), 0)

    def test_grey_striped_bars_snap_but_paper_and_outlines_do_not(self):
        # Modelled on "Remaining in love" p.14 (2026-12-22): grey bars around
        # tone 60 over mid-grey art, white paper and thin dark outlines inside
        # the same rough brush. The first snap rule kept the paper and missed
        # most of each bar.
        page = Image.new("L", SIZE, 170)
        draw = ImageDraw.Draw(page)
        draw.rectangle((0, 200, 199, 299), fill=245)                  # paper
        draw.line((20, 40, 180, 60), fill=20, width=2)                 # outline
        for top in (80, 110, 140):
            draw.rectangle((50, top, 150, top + 14), fill=62)           # grey bars
        rough = Image.new("L", SIZE, 0)
        ImageDraw.Draw(rough).rectangle((10, 30, 190, 260), fill=255)
        snapped = manual_review.tighten(page.convert("RGB"), rough)
        pixel = snapped.getpixel
        self.assertTrue(all(pixel((100, top + 7)) == 255 for top in (80, 110, 140)))  # every bar
        self.assertEqual(pixel((100, 230)), 0)   # not the paper
        self.assertEqual(pixel((100, 50)), 0)    # not the outline
        self.assertEqual(pixel((100, 102)), 0)   # not the art between bars

    def test_brush_over_no_solid_bar_is_kept_whole(self):
        page = Image.open(io.BytesIO(bw_page())).convert("RGB")
        rough = Image.new("L", SIZE, 0)
        ImageDraw.Draw(rough).rectangle((10, 200, 60, 260), fill=255)  # plain grey area
        self.assertIs(manual_review.tighten(page, rough), rough)


class DecodeMaskTests(unittest.TestCase):
    def test_painted_alpha_becomes_the_mask(self):
        mask = manual_review._decode_mask(mask_url((10, 10, 19, 19)), SIZE)
        self.assertEqual(white_pixels(mask), 100)

    def test_wrong_size_or_not_png_is_refused(self):
        with self.assertRaises(ValueError):
            manual_review._decode_mask(mask_url((1, 1, 5, 5), size=(10, 10)), SIZE)
        with self.assertRaises(ValueError):
            manual_review._decode_mask("data:image/jpeg;base64,AAAA", SIZE)
        with self.assertRaises(ValueError):
            manual_review._decode_mask("data:image/png;base64,not-base64!", SIZE)


class ReviewFlowTests(unittest.TestCase):
    """A real set-aside book, then the review routes on Camelia's Flask app."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        directory = Path(self.tmp.name)
        root = directory / "comix"
        self.book = root / "Book.cbz"
        self.book.parent.mkdir(parents=True)
        with zipfile.ZipFile(self.book, "w") as archive:
            archive.writestr("001.png", bw_page())
            archive.writestr("002.png", bw_page())
        self.store = BacklogStore(str(directory / "state" / "backlog.sqlite3"))
        scan_id = self.store.start_scan(str(root))
        self.store.record_archive(scan_id, str(root), str(self.book), self.book.stat(), inspect_cbz_eligibility)
        self.store.control_known_types_only(True)
        found = {"page_count": 2, "pages_by_method": {"black_bars": ["001.png", "002.png"], "transparent_black": [],
                                                      "white_bars": [], "mosaic": []},
                 "detected_methods": ["black_bars"]}
        self.manager = LibraryBacklog(self.store, lambda *a: {"path": str(self.book)}, detector=lambda *_: found)
        self.manager.resume_queue(retry_failed=False)
        deadline = time.time() + 3
        while time.time() < deadline and self.store.book_progress(str(self.book))["state"] in ("queued", "processing"):
            time.sleep(0.02)
        self.manager.pause_queue()
        self.manager._queue_thread.join(timeout=2)
        progress = self.store.book_progress(str(self.book))
        self.assertTrue(progress["last_error"].startswith(BW_BAR_SETASIDE_REASON))
        self.book_id = progress["id"]
        self.started = []
        self.manager.run_one_book = lambda book_id: self.started.append(book_id)
        self.saved = dict(manual_review._config)
        manual_review.configure(backlog=self.manager, state_dir=str(directory / "state"),
                                workspace_root=api.WORKSPACE_ROOT,
                                sort_key=api.natural_sort_key)
        self.client = api.app.test_client()

    def tearDown(self):
        manual_review._config.clear()
        manual_review._config.update(self.saved)
        self.tmp.cleanup()

    def job(self) -> dict:
        with self.store.connect() as db:
            return dict(db.execute("SELECT * FROM books WHERE id=?", (self.book_id,)).fetchone())

    def post(self, path, body):
        return self.client.post(path, json=body, headers={"Origin": "http://localhost:5000"})

    def test_reads_refuse_other_computers_and_other_websites(self):
        path = f"/api/manual-review/books/{self.book_id}/pages/0"
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get(path, headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.client.get(path, environ_base={"REMOTE_ADDR": "192.168.3.40"}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/manual-review/books/{self.book_id}/submit", json={}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/manual-review/books/{self.book_id}/tighten", json={}).status_code, 403)
        self.assertEqual(self.client.post(f"/api/manual-review/books/{self.book_id}/suggestions", json={}).status_code, 403)

    def allow(self, text):
        Path(manual_review._config["state_dir"], manual_review.ACCESS_FILE).write_text(
            text, encoding="utf-8")

    def test_a_listed_network_may_review_from_the_page_itself(self):
        # The phone on the home VPN (192.168.3.0/24) reaching the PC by its address.
        self.allow('{"networks": ["192.168.3.0/24"]}')
        phone = {"REMOTE_ADDR": "192.168.3.2"}
        host = {"Host": "192.168.42.117:5000"}
        page = f"/api/manual-review/books/{self.book_id}/pages/0"
        self.assertEqual(self.client.get(page, headers=host, environ_base=phone).status_code, 200)
        res = self.client.post(f"/api/manual-review/books/{self.book_id}/tighten", environ_base=phone,
                               json={"index": 0, "mask": mask_url((40, 80, 160, 160))},
                               headers={**host, "Origin": "http://192.168.42.117:5000"})
        self.assertEqual(res.status_code, 200)
        # Same device, but a write without the page's own origin, or from another site.
        tighten = f"/api/manual-review/books/{self.book_id}/tighten"
        self.assertEqual(self.client.post(tighten, json={}, headers=host, environ_base=phone).status_code, 403)
        self.assertEqual(self.client.post(tighten, json={}, environ_base=phone, headers={
            **host, "Origin": "http://192.168.42.117:8080"}).status_code, 403)
        # A localhost page on the phone (some other app's server) is not this page.
        self.assertEqual(self.client.post(tighten, json={}, environ_base=phone, headers={
            **host, "Origin": "http://localhost:5000"}).status_code, 403)
        # A device on a network nobody listed (the house LAN).
        self.assertEqual(self.client.get(page, headers=host, environ_base={"REMOTE_ADDR": "192.168.42.50"}).status_code, 403)

    def test_dns_rebinding_host_names_are_refused_unless_listed(self):
        # evil.example resolving to this PC is same-origin with itself; only the
        # Host check stops its page reading books through the reviewer's browser.
        self.allow('{"networks": ["192.168.3.0/24", "192.168.42.6/32"], "hosts": ["camelia.example.com"]}')
        page = f"/api/manual-review/books/{self.book_id}/pages/0"
        phone = {"REMOTE_ADDR": "192.168.3.2"}
        self.assertEqual(self.client.get(page, environ_base=phone, headers={
            "Host": "evil.example:5000", "Origin": "http://evil.example:5000"}).status_code, 403)
        self.assertEqual(self.client.get(page, environ_base=phone, headers={"Host": "evil.example:5000"}).status_code, 403)
        # A name the operator listed (a tunnel hostname) works, from the tunnel's address.
        self.assertEqual(self.client.get(page, environ_base={"REMOTE_ADDR": "192.168.42.6"}, headers={
            "Host": "camelia.example.com", "Origin": "https://camelia.example.com"}).status_code, 200)

    def test_a_malformed_access_file_means_this_computer_only(self):
        page = f"/api/manual-review/books/{self.book_id}/pages/0"
        phone = {"REMOTE_ADDR": "192.168.3.2"}
        for text in ('{"networks": ["192.168.3.0/24"', '{"networks": ["not-a-network"]}', '["192.168.3.0/24"]'):
            self.allow(text)
            self.assertEqual(self.client.get(page, environ_base=phone, headers={"Host": "192.168.42.117:5000"}).status_code,
                             403, text)
        self.assertEqual(self.client.get(page).status_code, 200)

    def test_set_aside_book_is_listed_with_its_flagged_pages(self):
        listed = self.client.get("/api/manual-review/books").get_json()["books"]
        self.assertEqual([b["id"] for b in listed], [self.book_id])
        detail = self.client.get(f"/api/manual-review/books/{self.book_id}").get_json()
        self.assertEqual([(p["name"], p["flagged"]) for p in detail["pages"]], [("001.png", True), ("002.png", True)])

    def test_submit_saves_masks_and_training_then_queues_manual_bars_only(self):
        before = self.book.read_bytes()
        res = self.post(f"/api/manual-review/books/{self.book_id}/submit",
                        {"pages": [{"index": 0, "mask": mask_url((40, 80, 160, 160)), "snap": True}],
                         "nothing": [1]})

        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(self.started, [self.book_id])
        self.assertEqual(self.book.read_bytes(), before)  # nothing repaired by the route itself
        job = self.job()
        self.assertEqual(json.loads(job["selected_sequence"]), ["manual_bars"])
        self.assertEqual(job["state"], "queued")
        masks = manual_review.masks_for_job(job)
        self.assertEqual(list(masks), ["001.png"])
        mask = Image.open(masks["001.png"])
        self.assertEqual(mask.size, SIZE)
        self.assertLess(white_pixels(mask), 121 * 81)  # snapped, not the whole brush
        training = Path(manual_review.training_root())
        samples = {p.name: json.loads((p / "meta.json").read_text(encoding="utf-8"))["label"] for p in training.iterdir()}
        self.assertEqual(samples, {f"{self.book_id}-0000": "bars", f"{self.book_id}-0001": "none"})
        with zipfile.ZipFile(self.book) as archive:
            self.assertEqual((training / f"{self.book_id}-0000" / "page.png").read_bytes(), archive.read("001.png"))

    def test_a_reviewed_book_can_be_reopened_with_its_saved_marks(self):
        # The "Reviewed" tab: the list says when each book was reviewed, and a
        # reopened book shows last time's marks for the pages that had them.
        self.post(f"/api/manual-review/books/{self.book_id}/submit",
                  {"pages": [{"index": 0, "mask": mask_url((40, 80, 160, 160)), "snap": False}], "nothing": [1]})
        listed = self.client.get("/api/manual-review/books").get_json()["books"][0]
        self.assertEqual(listed["review"], "submitted")
        self.assertTrue(listed["reviewed_at"])
        res = self.client.get(f"/api/manual-review/books/{self.book_id}/review-masks/0")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(white_pixels(Image.open(io.BytesIO(res.data))), 121 * 81)  # the brush, unsnapped
        self.assertEqual(self.client.get(f"/api/manual-review/books/{self.book_id}/review-masks/1").status_code, 404)
        self.assertEqual(self.client.get(f"/api/manual-review/books/{self.book_id}/review-masks/0",
                                         headers={"Origin": "https://evil.example"}).status_code, 403)

    def test_an_unreviewed_book_has_no_saved_marks(self):
        self.assertIsNone(self.client.get("/api/manual-review/books").get_json()["books"][0]["reviewed_at"])
        self.assertEqual(self.client.get(f"/api/manual-review/books/{self.book_id}/review-masks/0").status_code, 404)

    def test_nothing_here_review_records_and_queues_nothing(self):
        res = self.post(f"/api/manual-review/books/{self.book_id}/submit", {"pages": [], "nothing": [0, 1]})
        self.assertEqual(res.get_json()["status"], "no_bars")
        self.assertEqual(self.started, [])
        self.assertEqual(self.store.book_progress(str(self.book))["state"], "skipped")

    def test_no_bars_after_an_unstarted_repair_takes_the_book_out_of_the_queue(self):
        # 2026-12-23, "Inran Jukujo Shimai": a Submit with marks queued the book but
        # its run didn't start; a later "nothing here" review left it queued, so the
        # worker would have picked it up with no masks.
        def busy(_book_id):
            raise ValueError("The queue is running")
        self.manager.run_one_book = busy
        res = self.post(f"/api/manual-review/books/{self.book_id}/submit",
                        {"pages": [{"index": 0, "mask": mask_url((40, 80, 160, 160))}]})
        self.assertEqual(res.get_json()["status"], "saved_not_started")
        self.assertEqual(self.job()["state"], "queued")

        res = self.post(f"/api/manual-review/books/{self.book_id}/submit", {"pages": [], "nothing": [0, 1]})
        self.assertIn("cancelled", res.get_json()["message"])
        job = self.job()
        self.assertEqual(job["state"], "skipped")
        self.assertTrue(job["last_error"].startswith(manual_review.SET_ASIDE_PREFIX))
        listed = self.client.get("/api/manual-review/books").get_json()["books"]
        self.assertEqual([(b["id"], b["review"]) for b in listed], [(self.book_id, "no_bars")])

    def test_no_bars_leaves_a_book_queued_for_other_methods_alone(self):
        self.store.requeue_book(str(self.book), ["black_bars"], True)
        self.post(f"/api/manual-review/books/{self.book_id}/submit", {"pages": [], "nothing": [0]})
        self.assertEqual(self.job()["state"], "queued")

    def test_return_to_set_aside_never_touches_a_claimed_book(self):
        self.store.requeue_book(str(self.book), ["manual_bars"], True)
        with self.store.connect() as db:
            db.execute("UPDATE books SET state='processing' WHERE id=?", (self.book_id,))
        self.assertFalse(self.store.return_to_set_aside(self.book_id, "x"))
        self.assertEqual(self.job()["state"], "processing")

    def test_a_book_changed_after_review_is_held_not_repainted(self):
        self.post(f"/api/manual-review/books/{self.book_id}/submit",
                  {"pages": [{"index": 0, "mask": mask_url((40, 80, 160, 160))}]})
        job = self.job()
        stat = self.book.stat()
        os.utime(self.book, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
        with self.assertRaises(manual_review.ReviewNotUsable) as caught:
            manual_review.masks_for_job(job)
        self.assertTrue(caught.exception.hold_for_review)

    def test_tighten_route_previews_without_saving(self):
        res = self.post(f"/api/manual-review/books/{self.book_id}/tighten",
                        {"index": 0, "mask": mask_url((40, 80, 160, 160))})
        self.assertTrue(res.get_json()["snapped"])
        self.assertFalse(Path(manual_review.review_root()).exists())


class ReviewScanTests(unittest.TestCase):
    """"Find more books": queued books are checked, the ones with bars come here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        directory = Path(self.tmp.name)
        self.root = directory / "comix"
        self.books = {}
        for name, tags in (("Bars", None), ("Clean", None), ("AI", "AI Generated")):
            path = self.root / name / f"{name}.cbz"
            path.parent.mkdir(parents=True)
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("001.png", bw_page())
                archive.writestr("002.png", bw_page())
                if tags:
                    archive.writestr("ComicInfo.xml", f"<ComicInfo><Series>{name}</Series><Tags>{tags}</Tags></ComicInfo>")
            self.books[name] = path
        self.before = {name: path.read_bytes() for name, path in self.books.items()}
        self.store = BacklogStore(str(directory / "state" / "backlog.sqlite3"))
        scan_id = self.store.start_scan(str(self.root))
        for path in self.books.values():
            self.store.record_archive(scan_id, str(self.root), str(path), path.stat(), inspect_cbz_eligibility)
        self.store.control_known_types_only(True)
        self.detected = []

        def detector(source, _job):
            self.detected.append(Path(source).stem)
            bars = ["002.png"] if Path(source).stem == "Bars" else []
            return {"page_count": 2, "detected_methods": ["black_bars"] if bars else [],
                    "pages_by_method": {"black_bars": bars, "transparent_black": [], "white_bars": [], "mosaic": []}}

        self.manager = LibraryBacklog(self.store, lambda *a: {"path": ""}, detector=detector)
        self.saved = dict(manual_review._config)
        manual_review.configure(backlog=self.manager, state_dir=str(directory / "state"),
                                workspace_root=api.WORKSPACE_ROOT, sort_key=api.natural_sort_key)
        patcher = mock.patch.object(manual_review, "SCHEDULE_ROOT", str(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = api.app.test_client()

    def tearDown(self):
        manual_review._config.clear()
        manual_review._config.update(self.saved)
        self.tmp.cleanup()

    def book(self, name):
        with self.store.connect() as db:
            return dict(db.execute("SELECT * FROM books WHERE source_path=?", (str(self.books[name]),)).fetchone())

    def scan(self, count=5):
        res = self.client.post("/api/manual-review/scan", json={"count": count}, headers={"Origin": "http://localhost:5000"})
        deadline = time.time() + 10
        while manual_review._scan.get("running") and time.time() < deadline:
            time.sleep(0.05)
        return res

    def test_books_with_bars_come_here_and_clean_ones_go_back_unchanged(self):
        before_attempts = self.book("Clean")["attempts"]
        self.assertEqual(self.scan().status_code, 200)

        bars = self.book("Bars")
        self.assertEqual(bars["state"], "skipped")
        self.assertTrue(bars["last_error"].startswith(manual_review.SCAN_PREFIX))
        clean = self.book("Clean")
        self.assertEqual((clean["state"], clean["attempts"]), ("queued", before_attempts))
        # Put back on the clean path, not via the error handler (2026-12-23: a
        # None reason failed the event log, and 14 clean books took the error
        # path, ending in the same state with a misleading "check failed").
        self.assertEqual(clean["last_error"], manual_review.SCAN_CLEAN_REASON)
        self.assertEqual(json.loads(clean["detected_methods"]), [])   # the worker won't check it again
        # 3D/AI books never get bar passes, so they aren't checked or moved.
        self.assertNotIn("AI", self.detected)
        self.assertEqual(self.book("AI")["state"], "queued")
        self.assertEqual({n: p.read_bytes() for n, p in self.books.items()}, self.before)  # no file written

        listed = self.client.get("/api/manual-review/books").get_json()["books"]
        self.assertEqual([b["name"] for b in listed], ["Bars.cbz"])
        detail = self.client.get(f"/api/manual-review/books/{bars['id']}").get_json()
        self.assertEqual([p["name"] for p in detail["pages"] if p["flagged"]], ["002.png"])
        status = self.client.get("/api/manual-review/scan").get_json()
        self.assertEqual((status["found"], status["checked"], status["running"]), (1, 2, False))
        self.assertEqual((status.get("clean"), status.get("error")), (1, None))

    def test_a_book_changed_since_discovery_is_not_checked(self):
        path = self.books["Bars"]
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
        self.scan()
        self.assertNotIn("Bars", self.detected)
        self.assertEqual(self.book("Bars")["state"], "queued")

    def test_the_scan_refuses_to_start_while_the_queue_runs_and_stops_if_it_starts(self):
        with mock.patch.object(self.store, "queue_control", return_value="running"):
            self.assertEqual(self.scan().status_code, 409)
        self.assertEqual(self.detected, [])
        # Started while paused, then the queue starts before the first book.
        controls = iter(["paused"] + ["running"] * 10)
        with mock.patch.object(self.store, "queue_control", side_effect=lambda: next(controls)):
            self.scan()
        self.assertEqual(self.detected, [])
        self.assertIn("queue was started", self.client.get("/api/manual-review/scan").get_json()["stopped_because"])

    def test_scan_needs_the_page_itself_and_a_sane_count(self):
        self.assertEqual(self.client.post("/api/manual-review/scan", json={"count": 5}).status_code, 403)
        for bad in (0, 201, "100", True):
            self.assertEqual(self.client.post("/api/manual-review/scan", json={"count": bad},
                                              headers={"Origin": "http://localhost:5000"}).status_code, 400, bad)


class PipelineWiringTests(unittest.TestCase):
    def test_manual_bars_needs_masks_and_runs_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "comix" / "Book.cbz"
            book.parent.mkdir()
            with zipfile.ZipFile(book, "w") as archive:
                archive.writestr("001.png", bw_page())
            for kwargs in ({"model_types": ["manual_bars"]},
                           {"model_types": ["manual_bars", "black_bars"], "manual_masks": {"001.png": "m.png"}},
                           {"model_types": ["manual_bars"], "manual_masks": {}}):
                with self.assertRaises(ValueError):
                    api.process_cbz_archive_sync(str(book), output_mode="copy",
                                                 output_dir=str(Path(directory) / "comix" / "out"), **kwargs)

    def test_runtime_check_needs_lama_but_no_segmentation_model_for_manual_bars(self):
        # Found by the first real run: the check looked up a segmentation model
        # for every non-mosaic method and raised KeyError for manual_bars.
        with mock.patch.object(api, "WORKSPACE_ROOT", tempfile.gettempdir()):
            with self.assertRaises(FileNotFoundError) as caught:
                api._validate_runtime_files(["manual_bars"])
        self.assertIn("best.ckpt", str(caught.exception))
        self.assertNotIn(".pth", str(caught.exception))

    def test_staged_masks_match_page_names_and_size(self):
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            page = d / "p.png"
            page.write_bytes(bw_page())
            good, bad = d / "good.png", d / "bad.png"
            Image.new("L", SIZE, 255).save(good)
            Image.new("L", (10, 10), 255).save(bad)
            with mock.patch.dict(api.manual_mask_sources, {"s": {str(page): str(good)}}):
                api._stage_manual_masks([str(page)], ["p.png"], "s", str(d / "temp"))
            self.assertEqual(os.listdir(d / "temp" / "images"), os.listdir(d / "temp" / "masks"))
            with mock.patch.dict(api.manual_mask_sources, {"s": {str(page): str(bad)}}):
                with self.assertRaises(RuntimeError):
                    api._stage_manual_masks([str(page)], ["p.png"], "s", str(d / "temp2"))
            with self.assertRaises(RuntimeError):
                api._stage_manual_masks([str(page)], ["p.png"], "no-session", str(d / "temp3"))


class TagTests(unittest.TestCase):
    def test_manual_bars_tag_is_written_and_recognised(self):
        with tempfile.TemporaryDirectory() as directory:
            book = Path(directory) / "Book.cbz"
            with zipfile.ZipFile(book, "w") as archive:
                archive.writestr("001.png", bw_page())
            add_uncensored_tag(str(book), ["manual_bars"])
            inspection = inspect_cbz_eligibility(str(book))
            self.assertIn("manual_bars", inspection["applied_methods"])
            self.assertTrue(inspection["already_processed"])


if __name__ == "__main__":
    unittest.main()
