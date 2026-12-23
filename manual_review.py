"""Manual bar review: a person marks bars on set-aside pages, Camelia repairs them.

Why this exists: on black-and-white pages neither the Aletheia detector nor
Er0mangaSeg can tell a censor bar from black lettering, thick lines or roof
edges (2026-12-22, 343 labelled detections: 65 real). Books with any bar on a
B&W page are therefore set aside unprocessed. This page lets the operator
look at those books, brush over the real bars, and submit. Only the brushed
areas are repaired.

Flow, and the guard each step carries:

1. ``GET /manual-review`` serves the review page; ``/api/manual-review/...``
   lists set-aside books, serves pages (EXIF orientation applied, the same
   orientation the repair uses) and optional Er0mangaSeg suggestions.
2. ``POST .../tighten`` snaps a rough brush stroke to the solid black or white
   bar inside it, so the reviewer can stay rough. Nothing is saved.
3. ``POST .../submit`` saves the final masks with the file's size and mtime,
   saves every reviewed page to the training set, then queues the book for the
   ``manual_bars`` method and starts Camelia's ordinary one-book run. That run
   keeps every existing guard: source preflight, original backup offloaded to
   F:, ComicAutomation handoff, rebuilt-archive verification, metadata tags.
   It refuses unless the queue is paused and idle.
4. When the worker reaches the book, ``masks_for_job`` hands it the masks, and
   refuses if the file changed since review: a mask drawn on one version is
   never painted onto another.

Access: by default only this computer may use the page. The operator can let
other networks in (a phone on the home VPN, say) by listing them in
``<state>/manual_review_access.json``; see ``_load_access``. That opens the
review routes only, never the rest of Camelia. Every request must also come
from the page itself, never from another website's page (see ``_allowed``).

The review scan (bottom of this file) runs Camelia's own detector in a thread
of the web process, as the worker does. Suggestions are the only other model
use, and they run in a subprocess (manual_review_suggest.py).
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from urllib.parse import urlsplit
import ipaddress

from flask import Blueprint, Response, jsonify, request, send_file
from PIL import Image, ImageFilter, ImageOps

from library_backlog import BAR_METHODS, DEFER_PAGE_COUNT, SCHEDULE_ROOT, bar_excluded_style_tag

blueprint = Blueprint("manual_review", __name__)

SET_ASIDE_PREFIX = "Set aside: bar censorship detected on black-and-white"
# Books the review scan (below) found bars in, color or black-and-white.
SCAN_PREFIX = "Set aside for manual review: bar censorship detected"
# Left on a book the scan put back in the queue: checked, no bars found.
SCAN_CLEAN_REASON = "Checked by the manual review scan: no bars found; waiting for the queue"
METHOD = "manual_bars"
IMAGE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "bmp", "gif", "avif")
MAX_MASK_BYTES = 32 * 1024 * 1024
# Tightening (Snap to bar). Bars are thick bands of the darkest tone under
# the brush, but not necessarily black: on 2026-12-22 the real bars in
# "Remaining in love" were grey 55-70, so a fixed "near-black" cut caught only
# their edges. White is never snapped to: blank paper is as white as a white
# bar, and snapping to it repainted the paper instead. A white bar therefore
# keeps the whole brush (see MIN_SNAP_SHARE).
DARK_MARGIN = 25        # keep tones up to the brush's 2nd-percentile tone + this
DARK_CEILING = 110      # ...but never lighter than this, so mid-grey art is never "bar"
LINE_WIDTH = 5          # bands thinner than this (outlines, lettering strokes) are dropped
MIN_SNAP_SHARE = 0.10   # below this share of the brush, no bar was found: keep the brush
GROW_PIXELS = 4         # cover anti-aliased bar edges

# Keeps SET_ASIDE_PREFIX, so the book stays in this page's list.
NO_BARS_REASON = SET_ASIDE_PREFIX + " page(s); not processed (manual review: no bars)"

_config: dict = {}
_suggest_lock = threading.Lock()
_suggest_running: set[int] = set()


class ReviewNotUsable(RuntimeError):
    """The saved review can't be applied to the book as it is now.

    ``hold_for_review`` makes the backlog worker skip the book in place (as it
    does for the change guard) instead of moving it to the processing-issues
    folder: nothing is wrong with the book, only with the saved masks.
    """

    hold_for_review = True


def configure(*, backlog, state_dir: str, workspace_root: str, sort_key) -> None:
    """Wire the page to Camelia's backlog object, state folder and page order.

    Passed in rather than imported: api.py runs as __main__, so ``import api``
    here would execute a second copy of it, including a second BacklogStore,
    whose start-up recovery pauses the live queue.
    """
    _config.update(backlog=backlog, state_dir=state_dir,
                   workspace_root=workspace_root, sort_key=sort_key)


def review_root() -> str:
    return os.path.join(_config["state_dir"], "manual_review")


def training_root() -> str:
    return os.path.join(_config["state_dir"], "training_bars")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ access
ACCESS_FILE = "manual_review_access.json"


def _load_access() -> tuple[list, set[str]]:
    """Networks and host names, besides this computer, that may use the page.

    ``<state>/manual_review_access.json`` is written by the operator, never by
    Camelia, for example::

        {"networks": ["192.168.3.0/24"], "hosts": ["camelia.example.com"]}

    ``networks`` are the client addresses let in. ``hosts`` are extra names the
    page may be reached by; IP addresses and ``localhost`` always are. Read on
    every request, so an edit takes effect without a restart. A missing file
    means this computer only. An unreadable or malformed one also means this
    computer only: a typo must never open the page wider than intended.
    """
    path = os.path.join(_config["state_dir"], ACCESS_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        networks = [ipaddress.ip_network(value, strict=False) for value in data.get("networks", [])]
        hosts = {str(value).lower() for value in data.get("hosts", [])}
    except (OSError, ValueError, TypeError, AttributeError):
        return [], set()
    return networks, hosts


def _allowed(*, write: bool) -> bool:
    """May this request use the review routes?

    Three checks, each closing a different hole:

    - Client address: this computer, or a network the operator listed.
    - Host header: an IP address, ``localhost`` or a listed name. Without
      this, DNS rebinding works: a page on evil.example whose name is made to
      resolve to this computer is "same-origin" with it in the browser, and
      could read library pages through the reviewer's own browser.
    - Origin: a write must carry one, and it must be this page's own origin
      (or, on this computer, any localhost origin, as Camelia's other routes
      allow). A read may omit it: same-origin GETs and <img> loads send none,
      while another site's fetch always does, and Camelia enables CORS for
      every route, so this is what keeps other sites out.
    """
    try:
        remote = ipaddress.ip_address(request.remote_addr)
    except (TypeError, ValueError):
        return False
    networks, hosts = _load_access()
    if not (remote.is_loopback or any(remote in network for network in networks)):
        return False

    host = (urlsplit("//" + request.host).hostname or "").lower()
    if host != "localhost" and host not in hosts:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False

    origin = request.headers.get("Origin")
    if not origin:
        return not write
    parts = urlsplit(origin)
    if parts.netloc.lower() == request.host.lower():
        return True
    if remote.is_loopback:
        origin_host = parts.hostname or ""
        if origin_host == "localhost":
            return True
        try:
            return ipaddress.ip_address(origin_host).is_loopback
        except ValueError:
            return False
    return False


def _read_allowed() -> bool:
    return _allowed(write=False)


def _write_allowed() -> bool:
    return _allowed(write=True)


def _refused():
    return jsonify({"error": "Manual review isn't open to this device or page"}), 403


# ------------------------------------------------------------------- books
def _book(book_id: int) -> dict:
    with _config["backlog"].store.connect() as db:
        row = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if row is None:
        raise LookupError("No such book")
    return dict(row)


def _page_names(source_path: str) -> list[str]:
    """Image members in Camelia's processing order (natural sort)."""
    with zipfile.ZipFile(source_path) as archive:
        names = [m.filename.replace("\\", "/") for m in archive.infolist()
                 if not m.is_dir() and m.filename.rsplit(".", 1)[-1].lower() in IMAGE_EXTENSIONS]
    return sorted(names, key=_config["sort_key"])  # the order the pipeline extracts pages in


def _sequence(book: dict) -> list[str]:
    try:
        value = json.loads(book.get("selected_sequence") or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _flagged_pages(book: dict) -> list[str]:
    try:
        pages = json.loads(book.get("detected_pages") or "{}")
    except ValueError:
        return []
    return sorted({name for method in ("black_bars", "transparent_black", "white_bars")
                   for name in pages.get(method, [])})


def _review_dir(book_id: int) -> str:
    return os.path.join(review_root(), str(book_id))


def _load_review(book_id: int) -> dict | None:
    path = os.path.join(_review_dir(book_id), "review.json")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _page_image(source_path: str, name: str) -> Image.Image:
    with zipfile.ZipFile(source_path) as archive:
        data = archive.read(name)
    image = Image.open(io.BytesIO(data))
    return ImageOps.exif_transpose(image).convert("RGB")


@blueprint.route("/manual-review", methods=["GET"])
def page():
    if not _read_allowed():
        return _refused()
    return send_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), "manual_review.html"),
                     mimetype="text/html", max_age=0)


@blueprint.route("/api/manual-review/books", methods=["GET"])
def list_books():
    if not _read_allowed():
        return _refused()
    with _config["backlog"].store.connect() as db:
        rows = db.execute(
            """SELECT id, source_path, state, last_error FROM books
               WHERE (state='skipped' AND (last_error LIKE ? OR last_error LIKE ?))
                  OR selected_sequence LIKE ?
               ORDER BY source_path""",
            (SET_ASIDE_PREFIX + "%", SCAN_PREFIX + "%", f'%"{METHOD}"%'),
        ).fetchall()
    books = []
    for row in rows:
        review = _load_review(row["id"])
        books.append({
            "id": row["id"], "path": row["source_path"], "name": os.path.basename(row["source_path"]),
            "state": row["state"], "last_error": row["last_error"],
            "review": review["status"] if review else None,
            "reviewed_at": review["submitted_at"] if review else None,
        })
    return jsonify({"books": books})


@blueprint.route("/api/manual-review/books/<int:book_id>", methods=["GET"])
def book_detail(book_id: int):
    if not _read_allowed():
        return _refused()
    try:
        book = _book(book_id)
        names = _page_names(book["source_path"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (OSError, zipfile.BadZipFile) as exc:
        return jsonify({"error": f"Book can't be read: {exc}"}), 409
    flagged = set(_flagged_pages(book))
    suggestions = os.path.join(_review_dir(book_id), "suggestions")
    return jsonify({
        "id": book_id, "path": book["source_path"], "state": book["state"], "last_error": book["last_error"],
        "pages": [{"index": i, "name": n, "flagged": n in flagged} for i, n in enumerate(names)],
        "review": _load_review(book_id),
        "suggestions": {
            "running": book_id in _suggest_running,
            "ready": sorted(int(f.split(".")[0]) for f in os.listdir(suggestions) if f.endswith(".png"))
            if os.path.isdir(suggestions) else [],
        },
    })


@blueprint.route("/api/manual-review/books/<int:book_id>/review-masks/<int:index>", methods=["GET"])
def review_mask(book_id: int, index: int):
    """The marks saved by this book's last review for one page, as a 0/255 PNG.

    Lets a reopened book show what was marked (and so what was repaired) last
    time. Served by page index; the saved file path never leaves the server.
    """
    if not _read_allowed():
        return _refused()
    review = _load_review(book_id)
    entry = next((page for page in (review or {}).get("pages", {}).values() if page.get("index") == index), None)
    if entry is None or not os.path.isfile(entry["mask"]):
        return jsonify({"error": "No saved marks for this page"}), 404
    return send_file(entry["mask"], mimetype="image/png", max_age=0)


@blueprint.route("/api/manual-review/books/<int:book_id>/pages/<int:index>", methods=["GET"])
def page_image(book_id: int, index: int):
    if not _read_allowed():
        return _refused()
    try:
        book = _book(book_id)
        names = _page_names(book["source_path"])
        image = _page_image(book["source_path"], names[index])
    except (LookupError, IndexError):
        return jsonify({"error": "No such page"}), 404
    out = io.BytesIO()
    image.save(out, "JPEG", quality=92)
    return Response(out.getvalue(), mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@blueprint.route("/api/manual-review/books/<int:book_id>/suggestions/<int:index>", methods=["GET"])
def suggestion(book_id: int, index: int):
    if not _read_allowed():
        return _refused()
    path = os.path.join(_review_dir(book_id), "suggestions", f"{index}.png")
    if not os.path.isfile(path):
        return jsonify({"error": "No suggestion for this page"}), 404
    return send_file(path, mimetype="image/png", max_age=0)


@blueprint.route("/api/manual-review/books/<int:book_id>/suggestions", methods=["POST"])
def start_suggestions(book_id: int):
    """Mark likely bars on the detector-flagged pages, in a subprocess."""
    if not _write_allowed():
        return _refused()
    try:
        book = _book(book_id)
        names = _page_names(book["source_path"])
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    flagged = [i for i, n in enumerate(names) if n in set(_flagged_pages(book))]
    if not flagged:
        return jsonify({"started": False, "reason": "The detector flagged no pages in this book"})
    with _suggest_lock:
        if book_id in _suggest_running:
            return jsonify({"started": False, "reason": "Already running"})
        _suggest_running.add(book_id)
    out_dir = os.path.join(_review_dir(book_id), "suggestions")
    os.makedirs(out_dir, exist_ok=True)
    command = [sys.executable, "-u", os.path.join(_config["workspace_root"], "manual_review_suggest.py"),
               "--archive", book["source_path"], "--out", out_dir,
               "--pages", json.dumps({str(i): names[i] for i in flagged})]

    def run():
        try:
            subprocess.run(command, cwd=_config["workspace_root"], capture_output=True, timeout=1800, check=False)
        finally:
            with _suggest_lock:
                _suggest_running.discard(book_id)

    threading.Thread(target=run, daemon=True, name=f"manual-review-suggest-{book_id}").start()
    return jsonify({"started": True, "pages": len(flagged)})


# ----------------------------------------------------------------- masks
def _decode_mask(data_url: str, size: tuple[int, int]) -> Image.Image:
    """A PNG data URL from the page, as a 0/255 mask the size of the page."""
    if not isinstance(data_url, str) or not data_url.startswith("data:image/png;base64,"):
        raise ValueError("A mask must be a PNG data URL")
    raw = data_url.split(",", 1)[1]
    if len(raw) > MAX_MASK_BYTES:
        raise ValueError("Mask is too large")
    try:
        mask = Image.open(io.BytesIO(base64.b64decode(raw, validate=True)))
        mask.load()
    except (binascii.Error, OSError) as exc:
        raise ValueError("Mask is not a readable PNG") from exc
    if mask.size != size:
        raise ValueError(f"Mask is {mask.size}, page is {size}")
    # The page draws with a translucent colour; any painted pixel counts.
    alpha = mask.getchannel("A") if mask.mode in ("RGBA", "LA") else mask.convert("L")
    return alpha.point(lambda value: 255 if value > 0 else 0)


def tighten(page: Image.Image, rough: Image.Image) -> Image.Image:
    """Snap a rough brushed area to the dark bar bands inside it.

    Keeps brushed pixels in the darkest tone range under the brush, drops
    anything thinner than LINE_WIDTH (outlines, lettering), fills small gaps,
    and grows the result a few pixels to cover anti-aliased edges, never past
    the brush. If that keeps under MIN_SNAP_SHARE of the brushed area, no bar
    was found and the brush is returned unchanged: the reviewer's mark is
    never silently dropped.
    """
    gray = page.convert("L")
    empty = Image.new("L", gray.size, 0)
    histogram = Image.composite(gray, empty, rough).histogram(mask=rough)
    brushed = sum(histogram)
    if brushed == 0:
        return rough
    # The tone 2% of the brushed pixels are at or below: the bar's own tone
    # when a bar is there, robust to a few stray pure-black specks.
    running, darkest = 0, 0
    for tone, count in enumerate(histogram):
        running += count
        if running >= 0.02 * brushed:
            darkest = tone
            break
    cut = min(DARK_CEILING, darkest + DARK_MARGIN)
    solid = gray.point(lambda v: 255 if v <= cut else 0)
    inside = Image.composite(solid, empty, rough)
    # Opening drops strokes thinner than LINE_WIDTH; closing fills screentone gaps.
    inside = inside.filter(ImageFilter.MinFilter(LINE_WIDTH)).filter(ImageFilter.MaxFilter(LINE_WIDTH))
    inside = inside.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
    grown = inside.filter(ImageFilter.MaxFilter(2 * GROW_PIXELS + 1))
    snapped = Image.composite(grown, empty, rough)
    kept = snapped.histogram()[255]
    if kept < MIN_SNAP_SHARE * brushed:
        return rough
    return snapped


def _png_data_url(image: Image.Image) -> str:
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")


@blueprint.route("/api/manual-review/books/<int:book_id>/tighten", methods=["POST"])
def tighten_route(book_id: int):
    if not _write_allowed():
        return _refused()
    data = request.get_json(silent=True) or {}
    try:
        book = _book(book_id)
        names = _page_names(book["source_path"])
        page_ = _page_image(book["source_path"], names[int(data.get("index"))])
        rough = _decode_mask(data.get("mask"), page_.size)
    except (LookupError, IndexError, TypeError):
        return jsonify({"error": "No such page"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    snapped = tighten(page_, rough)
    return jsonify({"mask": _png_data_url(snapped), "snapped": snapped is not rough})


def _save_training_sample(book: dict, name: str, index: int, final: Image.Image | None,
                          rough: Image.Image | None) -> None:
    """Keep the untouched page and the reviewer's verdict for future training.

    The page bytes are copied before the book is repaired, so the sample is
    the censored original. "none" samples (reviewed, no bar) matter as much
    as bars: they are exactly the lettering and lines today's models mistake.
    """
    folder = os.path.join(training_root(), f"{book['id']}-{index:04d}")
    os.makedirs(folder, exist_ok=True)
    with zipfile.ZipFile(book["source_path"]) as archive:
        data = archive.read(name)
    extension = name.rsplit(".", 1)[-1].lower()
    with open(os.path.join(folder, f"page.{extension}"), "wb") as handle:
        handle.write(data)
    if final is not None:
        final.save(os.path.join(folder, "mask.png"))
        rough.save(os.path.join(folder, "rough.png"))
    with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as handle:
        json.dump({"source": book["source_path"], "member": name, "index": index,
                   "label": "bars" if final is not None else "none",
                   "orientation": "exif_transposed", "reviewed_at": _utc_now()}, handle, indent=1)


@blueprint.route("/api/manual-review/books/<int:book_id>/submit", methods=["POST"])
def submit(book_id: int):
    """Save masks and training samples, then repair the marked pages.

    Body: ``{"pages": [{"index": i, "mask": <png data url>, "snap": bool}],
    "nothing": [i, ...]}``. With no marked pages the review is recorded and
    nothing is repaired.
    """
    if not _write_allowed():
        return _refused()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A review object is required"}), 400
    try:
        book = _book(book_id)
        source = book["source_path"]
        names = _page_names(source)
        before = os.stat(source)
        marked = []
        for item in data.get("pages") or []:
            index = int(item["index"])
            name = names[index]
            page_ = _page_image(source, name)
            rough = _decode_mask(item.get("mask"), page_.size)
            if rough.histogram()[255] == 0:
                continue
            final = tighten(page_, rough) if item.get("snap", True) else rough
            marked.append((index, name, rough, final))
        nothing = sorted({int(i) for i in data.get("nothing") or []} - {m[0] for m in marked})
        for index in nothing:
            names[index]  # IndexError for a page that does not exist
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except (IndexError, KeyError, TypeError):
        return jsonify({"error": "The review names a page this book doesn't have"}), 400
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if book["state"] == "processing":
        return jsonify({"error": "This book is being processed right now"}), 409

    folder = _review_dir(book_id)
    masks_dir = os.path.join(folder, "masks")
    os.makedirs(masks_dir, exist_ok=True)
    pages = {}
    for index, name, rough, final in marked:
        mask_path = os.path.join(masks_dir, f"{index:04d}.png")
        final.save(mask_path)
        pages[name] = {"index": index, "mask": mask_path}
        _save_training_sample(book, name, index, final, rough)
    for index in nothing:
        _save_training_sample(book, names[index], index, None, None)
    after = os.stat(source)
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        return jsonify({"error": "The book changed while it was being reviewed; reload it"}), 409
    review = {
        "book_id": book_id, "source_path": source, "file_size": after.st_size, "mtime_ns": after.st_mtime_ns,
        "pages": pages, "nothing": [names[i] for i in nothing], "submitted_at": _utc_now(),
        "status": "submitted" if pages else "no_bars",
    }
    with open(os.path.join(folder, "review.json"), "w", encoding="utf-8") as handle:
        json.dump(review, handle, indent=1, ensure_ascii=False)
    if not pages:
        # A book already queued for a manual repair (an earlier Submit whose run
        # didn't start) goes back to set-aside, or the worker would later pick
        # it up with no masks. Anything else queued for it is left alone.
        message = "Saved: no bars on this book, nothing to repair."
        if book["state"] == "queued" and _sequence(book) == [METHOD]:
            if _config["backlog"].store.return_to_set_aside(book_id, NO_BARS_REASON):
                message += " It was waiting for a repair; that's been cancelled."
        return jsonify({"status": "no_bars", "message": message})

    backlog = _config["backlog"]
    try:
        backlog.store.requeue_book(source, [METHOD], True)
        backlog.run_one_book(book_id)
    except ValueError as exc:
        # The masks are saved; the book is queued (or still set aside) and can
        # be run later from here or by resuming the queue.
        review["status"] = "saved_not_started"
        with open(os.path.join(folder, "review.json"), "w", encoding="utf-8") as handle:
            json.dump(review, handle, indent=1, ensure_ascii=False)
        return jsonify({"status": "saved_not_started", "message": f"Masks saved, but the repair didn't start: {exc}"}), 409
    return jsonify({"status": "started", "pages": len(pages),
                    "message": f"Repairing {len(pages)} page(s). The original is backed up to F: first."})


def masks_for_job(job: dict) -> dict[str, str]:
    """The reviewer's masks for this queued book, by archive member name.

    Refuses if there is no submitted review, if it was for another file, or if
    the file changed since the review: those masks were drawn on other pixels.
    """
    review = _load_review(job["id"])
    if not review or not review.get("pages"):
        raise ReviewNotUsable("No submitted manual review for this book")
    if os.path.normcase(review["source_path"]) != os.path.normcase(job["source_path"]):
        raise ReviewNotUsable("The manual review was for a different file")
    current = os.stat(job["source_path"])
    if (current.st_size, current.st_mtime_ns) != (review["file_size"], review["mtime_ns"]):
        raise ReviewNotUsable("The book changed since it was reviewed; review it again")
    masks = {name: page["mask"] for name, page in review["pages"].items()}
    missing = [path for path in masks.values() if not os.path.isfile(path)]
    if missing:
        raise ReviewNotUsable(f"Reviewer mask file missing: {missing[0]}")
    return masks


# ------------------------------------------------------------- review scan
#
# Finds more books for this page. Queued books are checked with Camelia's own
# detector, one at a time, the same way the worker checks them; a book with
# bars on any page (color or black-and-white) is set aside here instead of
# going to the bar models, and a book without bars goes back in the queue
# unchanged, with its check saved so the worker doesn't repeat it. No file is
# ever written.
#
# The worker and the scan never handle the same book: each book is taken with
# the worker's own claim (queued -> processing, atomic), and the scan refuses
# to start, and stops, whenever the queue is running.

SCAN_MAX_TARGET = 200
SCAN_TRIES_PER_FIND = 15      # about 1 in 8 queued books has bars (2026-12, 243/1,993)

_scan_lock = threading.Lock()
_scan: dict = {"running": False}


def _scan_candidates(limit: int) -> list[dict]:
    """Queued, unchecked X:\\comix books in random order, for a mix of everything."""
    with _config["backlog"].store.connect() as db:
        rows = db.execute(
            """SELECT * FROM books
               WHERE state='queued' AND auto_detect=1 AND detected_methods IS NULL
                 AND attempts <= max_retries AND root_path = ? COLLATE NOCASE
                 AND archive_page_count > 0 AND archive_page_count <= ?
               ORDER BY random() LIMIT ?""",
            (SCHEDULE_ROOT, DEFER_PAGE_COUNT, limit),
        ).fetchall()
    # 3D and AI books never get bar passes (the worker drops them), so they
    # would only be set aside for nothing.
    return [dict(row) for row in rows if not bar_excluded_style_tag(row["metadata_tags"])]


def _scan_one(job: dict) -> str:
    """Check one book. Returns found, clean, changed, busy or error."""
    store = _config["backlog"].store
    claimed = store.claim_job(book_id=job["id"])
    if claimed is None:
        return "busy"   # the worker or a person got to it first
    book_id = claimed["id"]
    try:
        current = os.stat(claimed["source_path"])
        if (current.st_size, current.st_mtime_ns) != (claimed["file_size"], claimed["mtime_ns"]):
            store.defer_job(book_id, "Source changed since discovery; recrawl before processing")
            return "changed"
        store.mark_detection_started(book_id)
        started = time.perf_counter()
        detection = _config["backlog"].detector(claimed["source_path"], claimed)
        current = os.stat(claimed["source_path"])
        if (current.st_size, current.st_mtime_ns) != (claimed["file_size"], claimed["mtime_ns"]):
            store.defer_job(book_id, "Source changed during censorship check")
            return "changed"
        store.save_detection(book_id, detection, time.perf_counter() - started)
        pages = (detection.get("pages_by_method") or {})
        bar_pages = {name for method in BAR_METHODS for name in pages.get(method, [])}
        if bar_pages:
            store.skip_job(book_id, f"{SCAN_PREFIX} ({len(bar_pages)} page(s))")
            return "found"
        # The event log needs a message (None failed on 2026-12-23 and sent
        # 14 clean books down the error path).
        store.defer_job(book_id, SCAN_CLEAN_REASON)
        return "clean"
    except Exception as exc:  # one bad book must not end the scan
        try:
            store.defer_job(book_id, f"Review scan check failed: {type(exc).__name__}: {exc}")
        except Exception:
            pass
        _scan["last_error"] = f"{os.path.basename(claimed['source_path'])}: {type(exc).__name__}: {exc}"
        return "error"


def _run_scan(target: int) -> None:
    store = _config["backlog"].store
    try:
        candidates = _scan_candidates(target * SCAN_TRIES_PER_FIND)
        _scan["candidates"] = len(candidates)
        for job in candidates:
            if _scan["found"] >= target or _scan["stop"]:
                break
            if store.queue_control() == "running":
                _scan["stopped_because"] = "The queue was started; the scan stopped so they don't compete"
                break
            _scan["current"] = os.path.basename(job["source_path"])
            outcome = _scan_one(job)
            _scan["checked"] += 1
            _scan[outcome] = _scan.get(outcome, 0) + 1
    finally:
        _scan.update(running=False, current=None, finished_at=_utc_now())


@blueprint.route("/api/manual-review/scan", methods=["GET"])
def scan_status():
    if not _read_allowed():
        return _refused()
    return jsonify({k: v for k, v in _scan.items() if k != "stop"})


@blueprint.route("/api/manual-review/scan", methods=["POST"])
def scan_start():
    """Start finding up to ``count`` more books with bars for this page."""
    if not _write_allowed():
        return _refused()
    data = request.get_json(silent=True) or {}
    count = data.get("count", 100)
    if type(count) is not int or not 1 <= count <= SCAN_MAX_TARGET:
        return jsonify({"error": f"Choose 1 to {SCAN_MAX_TARGET} books"}), 400
    store = _config["backlog"].store
    with _scan_lock:
        if _scan.get("running"):
            return jsonify({"error": "A scan is already running"}), 409
        if store.queue_control() == "running" or store.processing_book() is not None:
            return jsonify({"error": "Pause the queue and let the current book finish first"}), 409
        _scan.clear()
        _scan.update(running=True, stop=False, target=count, checked=0, found=0,
                     started_at=_utc_now(), current=None, last_error=None)
        threading.Thread(target=_run_scan, args=(count,), name="manual-review-scan", daemon=True).start()
    return jsonify({"started": True, "target": count})


@blueprint.route("/api/manual-review/scan/stop", methods=["POST"])
def scan_stop():
    if not _write_allowed():
        return _refused()
    _scan["stop"] = True
    return jsonify({"stopping": bool(_scan.get("running"))})
