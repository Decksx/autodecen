"""Durable comic-library discovery and decensor backlog orchestration.

The crawler checkpoints directories (rather than only a last filename), which
allows an interrupted recursive walk to resume without losing subtrees.  The
queue deliberately has one worker because Camelia's model pipeline is shared
and GPU intensive.
"""

from __future__ import annotations

import copy
import io
import json
import logging
import ntpath
import os
import re
import sqlite3
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, time as clock_time, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable
from xml.etree import ElementTree
from zoneinfo import ZoneInfo


LOGGER = logging.getLogger(__name__)
PROCESSED_MARKERS = ("uncensored", "decensored")
# Operator policy (David, hive #6257, 2026-11-19): the automatic crawl never
# queues extra passes for a book already marked uncensored/decensored, even if
# its Camelia method tags show some passes were not run. Manual requeue keeps
# the per-method behaviour, so an operator can still choose extra passes.
MARKED_SKIP_REASON = "Already marked uncensored/decensored; extra passes are not queued automatically"
# Tower is now the receive-only replica. Keep its existing rows as history,
# but never offer or validate it as a new/resumed crawl destination.
DEFAULT_ROOTS = (r"X:\comix",)
EXCLUDED_DIRECTORY_NAMES = frozenset({
    ".stversions", ".stversion", ".stfolder", ".stignore", "@eadir",
    "$recycle.bin", "system volume information",
    ".cbz-canonical-naming", ".cbz-canonical-naming.lock",
    ".cbz-canonical-naming.owner.json", ".cbz-canonical-quarantine",
    ".cbz-library-writers.lock", ".cbz-library-writers.owner.json",
    "ai-decensor-originals", "ai_decensor_originals",
    "_processing issues",
})
DEFAULT_SEQUENCE = ("black_bars", "transparent_black", "white_bars", "mosaic")
BAR_METHODS = DEFAULT_SEQUENCE[:3]
# Bars a person marked by hand in the manual review page. Never part of an
# automatic sequence (DEFAULT_SEQUENCE); it is only queued by that page, with
# the reviewer's masks, and is recorded as its own camelia: tag so a later
# audit can tell machine-found bars from hand-marked ones.
MANUAL_BAR_METHOD = "manual_bars"
RECORDED_METHODS = (*DEFAULT_SEQUENCE, MANUAL_BAR_METHOD)
# Art styles the bar segmentation models misread (2026-12-21: 3D renders and AI
# images had clothing, faces and shadows repainted). Compared after removing
# "other:"/"tag:"/"parody:" prefixes, quotes and the trailing "◊" some
# sources add, so "Other: AI Generated" matches while "Character: Ai
# Hayasaka" and "Not AI Generated" do not.
BAR_EXCLUDED_STYLE_TAGS = frozenset({
    "3d", "3d comics", "3d imageset", "3d art", "comic 3d",
    "ai", "ai gen", "ai generated", "ai porn", "ai art", "ai slop", "western ai",
    "western cg", "koikatsu",
})
_STYLE_TAG_PREFIX = re.compile(r"^(?:other|tag|parody)\s*:\s*")
# On black-and-white pages the detector cannot tell a censor bar from solid
# black ink: on 2026-12-22 automatic runs repainted belts, ties, trousers and
# lettering on three uncensored B&W books, while every bar it found on a color
# book was real. Mean channel spread (max-min) of a 512px thumbnail measured
# under 1 on B&W pages and mostly over 10 on color ones (1,153 pages from 200
# queued books); 8 errs toward setting a book aside, which only delays it.
GRAYSCALE_PAGE_MAX_SPREAD = 8.0
BW_BAR_SETASIDE_REASON = "Set aside: bar censorship detected on black-and-white page(s); not processed"


def grayscale_bar_pages(source_path: str, pages_by_method: dict) -> list[str]:
    """Return the bar-flagged pages that are black-and-white.

    A page that cannot be decoded is reported as grayscale, so a book is set
    aside rather than processed when its color cannot be confirmed.
    """
    from PIL import Image, ImageChops, ImageStat

    flagged = [name for method in BAR_METHODS for name in pages_by_method.get(method, ())]
    if not flagged:
        return []
    grayscale = []
    with zipfile.ZipFile(source_path) as archive:
        for name in flagged:
            try:
                with Image.open(io.BytesIO(archive.read(name))) as opened:
                    image = opened.convert("RGB")
                image.thumbnail((512, 512))
                red, green, blue = image.split()
                # Per-pixel max-min across channels, averaged: 0 for pure gray.
                brightest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
                darkest = ImageChops.darker(ImageChops.darker(red, green), blue)
                spread = ImageStat.Stat(ImageChops.subtract(brightest, darkest)).mean[0]
            except Exception:
                spread = 0.0
            if spread < GRAYSCALE_PAGE_MAX_SPREAD:
                grayscale.append(name)
    return grayscale


def bar_excluded_style_tag(metadata_tags) -> str | None:
    """Return the first tag that marks a book as 3D/AI art, or None.

    Accepts the JSON list stored in books.metadata_tags (or a list). Unreadable
    tag data counts as no tag, so a parse problem never blocks processing.
    """
    try:
        tags = json.loads(metadata_tags) if isinstance(metadata_tags, str) else (metadata_tags or [])
    except ValueError:
        return None
    for raw in tags:
        tag = _STYLE_TAG_PREFIX.sub("", str(raw).casefold().strip()).strip(" \"'◊")
        if tag in BAR_EXCLUDED_STYLE_TAGS:
            return str(raw)
    return None
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".avif", ".bmp", ".tif", ".tiff"})
QUEUE_PRIORITY_VERSION = 3
DEFER_PAGE_COUNT = 350
DEFER_SERIES_BOOK_COUNT = 6
# Cumulative outcome states that the GUI's "Reset statistics" restarts from zero.
OUTCOME_STATES = ("completed", "failed", "quarantined", "skipped")
METHOD_TAG_PREFIX = "camelia:"
PREVIOUS_DEFAULT_SEQUENCE = ("black_bars", "transparent_black", "white_bars")
ACTIVE_STATES = ("queued", "processing")
SCHEDULE_ROOT = DEFAULT_ROOTS[0]
SCHEDULE_TIMEZONE = ZoneInfo("America/Denver")
PROCESSING_ISSUES_DIRECTORY = "_processing issues"


class RegistrationRefused(ValueError):
    """One archive cannot be registered safely; the crawl may continue past it."""


class SourcePreparationRefused(RuntimeError):
    """A known book-local catalog refusal before any archive replacement."""


def retired_replica_path(path: str) -> bool:
    """Recognize the retired mapped/canonical Tower comics trees without I/O.

    Discovery already accepts only X:\\comix. This also protects historical
    rows and old callers; it is not a resolver for every possible SMB alias.
    """
    normalized = ntpath.normcase(ntpath.normpath(os.fspath(path)))
    if normalized.startswith("\\\\?\\unc\\"):
        normalized = "\\\\" + normalized[8:]
    elif normalized.startswith("\\\\?\\"):
        normalized = normalized[4:]
    return any(normalized == root or normalized.startswith(root + "\\")
               for root in (r"z:\comics", r"\\tower\media\comics"))


_BULK_REFUSAL_REASONS = (
    ("already recorded", "Methods already recorded"),
    ("while it is processing", "Processing now"),
    ("Retired Tower replica", "Retired replica"),
    ("no longer available", "File missing"),
    ("Sync/version-history", "History folder"),
    ("Cannot inspect CBZ", "Unreadable archive"),
)


def _bulk_refusal_reason(message: str) -> str:
    """Group single-book refusals into a few stable labels for the bulk summary."""
    return next((label for needle, label in _BULK_REFUSAL_REASONS if needle in message), "Other")


def _retired_book(row) -> bool:
    """Either stored field can retain an old replica path during a partial move."""
    return retired_replica_path(row["root_path"]) or retired_replica_path(row["source_path"])


def _filesystem_path(path: str) -> str:
    """Use extended-length paths for Windows filesystem operations."""
    value = os.fspath(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return value
    normalized = os.path.abspath(value)
    if normalized.startswith("\\\\"):
        return "\\\\?\\UNC\\" + normalized[2:]
    return "\\\\?\\" + normalized


def processing_issue_destination(source_path: str, root_path: str) -> str:
    """Return the matching path under the library root's sibling issue folder."""
    source = os.path.abspath(source_path)
    root = os.path.abspath(root_path)
    try:
        relative = os.path.relpath(source, root)
    except ValueError as exc:
        raise ValueError(f"Book is outside its library root: {source}") from exc
    parts = Path(relative).parts
    if relative == os.curdir or not parts or parts[0] == os.pardir:
        raise ValueError(f"Book is outside its library root: {source}")
    return os.path.join(os.path.dirname(root), PROCESSING_ISSUES_DIRECTORY, relative)


def normalize_detection_result(result: dict) -> dict:
    """Enforce one automatic treatment per page and bar-over-mosaic policy."""
    pages = result.get("pages_by_method")
    if not isinstance(pages, dict) or set(pages) != set(DEFAULT_SEQUENCE):
        return result
    normalized = {method: [] for method in DEFAULT_SEQUENCE}
    assigned_pages = {}
    for method in DEFAULT_SEQUENCE:
        for name in pages[method]:
            assigned_method = assigned_pages.get(name)
            if assigned_method is None:
                normalized[method].append(name)
                assigned_pages[name] = method
            elif assigned_method == method:
                # Preserve duplicate archive-member occurrences assigned to
                # the same method while still rejecting cross-method overlap.
                normalized[method].append(name)
    mosaic_skipped_due_to_bar = any(normalized[method] for method in BAR_METHODS)
    if mosaic_skipped_due_to_bar:
        normalized["mosaic"] = []
    return {
        **result,
        "pages_by_method": normalized,
        "detected_methods": [
            method for method in DEFAULT_SEQUENCE if normalized[method]
        ],
        "mosaic_skipped_due_to_bar": mosaic_skipped_due_to_bar,
    }


def excluded_library_path(path: str, root: str, *, directory: bool = False) -> bool:
    """Exclude preserved copies/history at any depth and refuse paths outside root."""
    try:
        relative = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    except ValueError:  # Different Windows drives.
        return True
    if relative == os.curdir:
        return False
    parts = Path(relative).parts
    if not parts or parts[0] == os.pardir:
        return True
    checked = parts if directory else parts[:-1]
    # A fresh root crawl must not rediscover preserved originals or superseded
    # versions as eligible work. The same rule protects already-queued copies.
    return any(part.casefold() in EXCLUDED_DIRECTORY_NAMES
               or part.casefold().startswith("_quarantine_") for part in checked)


def processing_window_status(now: datetime | None = None) -> dict:
    """Local-time batch windows; DST follows America/Denver calendar time."""
    current = (now or datetime.now(timezone.utc)).astimezone(SCHEDULE_TIMEZONE)
    windows = []
    for offset in range(8):
        day = current.date() + timedelta(days=offset)
        windows.append((
            datetime.combine(day, clock_time(0), SCHEDULE_TIMEZONE),
            datetime.combine(day, clock_time(5), SCHEDULE_TIMEZONE),
        ))
        if day.weekday() < 5:
            windows.append((
                datetime.combine(day, clock_time(9), SCHEDULE_TIMEZONE),
                datetime.combine(day, clock_time(17), SCHEDULE_TIMEZONE),
            ))
    for start, end in windows:
        if start <= current < end:
            return {"in_window": True, "window_ends_at": end.isoformat(),
                    "next_window_at": None}
    next_start = min(start for start, _ in windows if start > current)
    return {"in_window": False, "window_ends_at": None,
            "next_window_at": next_start.isoformat()}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_elapsed_duration(seconds: float | int | None) -> str:
    """Format elapsed seconds compactly for logs and progress displays."""
    total_seconds = max(0, int(round(float(seconds or 0))))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, remaining_seconds = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if remaining_seconds or not parts:
        parts.append(f"{remaining_seconds}s")
    return " ".join(parts)


def elapsed_seconds(started_at: str | None, finished_at: str | None = None) -> float | None:
    """Return a non-negative wall-clock delta for persisted ISO timestamps."""
    if not started_at:
        return None
    try:
        start = datetime.fromisoformat(started_at)
        finish = datetime.fromisoformat(finished_at) if finished_at else datetime.now(timezone.utc)
        return max(0.0, (finish - start).total_seconds())
    except (TypeError, ValueError):
        return None


def contains_processed_marker(value: object) -> bool:
    text = str(value or "").casefold()
    return any(marker in text for marker in PROCESSED_MARKERS)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def _comicinfo_member(archive: zipfile.ZipFile) -> zipfile.ZipInfo | None:
    for member in archive.infolist():
        if not member.is_dir() and member.filename.replace("\\", "/").rsplit("/", 1)[-1].casefold() == "comicinfo.xml":
            return member
    return None


def _archive_page_count(archive: zipfile.ZipFile) -> int:
    """Count supported image members from ZIP metadata without extracting them."""
    return sum(
        1 for member in archive.infolist()
        if not member.is_dir() and Path(member.filename).suffix.casefold() in IMAGE_EXTENSIONS
    )


def inspect_cbz_page_count(path: str) -> int:
    """Read only a CBZ central directory and return its image-page count."""
    with zipfile.ZipFile(path) as archive:
        return _archive_page_count(archive)


def inspect_cbz_eligibility(path: str) -> dict:
    """Read ZIP metadata and ComicInfo.xml to classify one CBZ.

    Image members are never extracted. Malformed/missing ComicInfo metadata is
    logged in the result but does not make an otherwise unmarked book unsafe to
    queue.
    """
    result = {
        "eligible": True,
        "already_processed": False,
        "title": None,
        "tags": [],
        "applied_methods": [],
        "comicinfo_member": None,
        "page_count": None,
        "parse_error": None,
        "reason": "No uncensored/decensored marker found",
    }
    filename_marked = contains_processed_marker(os.path.basename(path))
    if filename_marked:
        result.update(eligible=False, already_processed=True,
                      reason="Filename contains an uncensored/decensored marker")

    try:
        with zipfile.ZipFile(path) as archive:
            result["page_count"] = _archive_page_count(archive)
            if result["page_count"] == 0:
                result.update(
                    eligible=False,
                    reason="Archive contains no supported image pages; left unchanged for review",
                )
                return result
            member = _comicinfo_member(archive)
            if member is None:
                if not filename_marked:
                    result["reason"] = "ComicInfo.xml is missing; filename is unmarked"
                return result
            result["comicinfo_member"] = member.filename
            try:
                root = ElementTree.fromstring(archive.read(member))
            except (ElementTree.ParseError, UnicodeError, ValueError) as exc:
                result["parse_error"] = f"{type(exc).__name__}: {exc}"
                if not filename_marked:
                    result["reason"] = "ComicInfo.xml could not be parsed; filename is unmarked"
                return result

            title_values: list[str] = []
            tag_values: list[str] = []
            for element in root.iter():
                name = _local_name(element.tag)
                text = (element.text or "").strip()
                if name in {"title", "series", "number", "alternateSeries".casefold()} and text:
                    title_values.append(text)
                if name in {"tags", "tag", "genre"} and text:
                    tag_values.extend(
                        item.strip() for item in text.replace(";", ",").split(",") if item.strip()
                    )
            result["title"] = " | ".join(title_values) or None
            result["tags"] = tag_values
            result["applied_methods"] = [
                method for method in RECORDED_METHODS
                if any(tag.casefold() == f"{METHOD_TAG_PREFIX}{method}" for tag in tag_values)
            ]
            metadata_text = " ".join([*title_values, *tag_values])
            if contains_processed_marker(metadata_text):
                result.update(
                    eligible=False,
                    already_processed=True,
                    reason="ComicInfo title/series/tags contain an uncensored/decensored marker",
                )
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        result["eligible"] = False
        result["parse_error"] = f"{type(exc).__name__}: {exc}"
        result["reason"] = "Archive could not be inspected"
    return result


def pending_decensor_methods(inspection: dict, selected_methods: Iterable[str],
                            reprocess: bool = False) -> list[str]:
    """Return ordered methods still needed; legacy generic markers are unknown."""
    selected = list(dict.fromkeys(selected_methods))
    if inspection.get("page_count") == 0:
        return []
    if inspection.get("parse_error") and inspection.get("reason") == "Archive could not be inspected":
        return []
    if inspection.get("eligible") is False and not inspection.get("already_processed"):
        return []
    if reprocess:
        return selected
    applied = set(inspection.get("applied_methods") or ())
    if applied:
        return [method for method in selected if method not in applied]
    return [] if inspection.get("already_processed") else selected


def archive_is_processed(path: str) -> bool:
    return bool(inspect_cbz_eligibility(path)["already_processed"])


def _clone_zip_info(member: zipfile.ZipInfo) -> zipfile.ZipInfo:
    return copy.copy(member)


def _replace_metadata_archive(temporary: str, source: str) -> None:
    """Wait briefly for Windows/SMB scanners to release an atomic replacement."""
    for attempt in range(5):
        try:
            os.replace(temporary, source)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (2 ** attempt))


def add_uncensored_tag(path: str, applied_methods: Iterable[str] = ()) -> dict:
    """Idempotently add ``uncensored`` and completed method tags to ComicInfo.xml.

    If metadata is absent, a minimal ComicInfo document is created. This is
    safer than treating a processed archive as unmarked, and changes no image
    or existing auxiliary member.
    """
    applied_methods = tuple(dict.fromkeys(applied_methods))
    invalid = [method for method in applied_methods if method not in RECORDED_METHODS]
    if invalid:
        raise ValueError(f"Unknown completed decensor method(s): {', '.join(invalid)}")
    source = os.path.abspath(path)
    temporary = f"{source}.metadata-{uuid.uuid4().hex}.tmp"
    created = False
    changed = False
    member_name = "ComicInfo.xml"
    try:
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            metadata_member = _comicinfo_member(archive)
            metadata_index = members.index(metadata_member) if metadata_member else None
            if metadata_member:
                member_name = metadata_member.filename
                payload = archive.read(metadata_member)
                try:
                    parser = ElementTree.XMLParser(
                        target=ElementTree.TreeBuilder(insert_comments=True)
                    )
                    root = ElementTree.fromstring(payload, parser=parser)
                except ElementTree.ParseError as exc:
                    raise ValueError(
                        "Refusing to replace malformed ComicInfo.xml after processing"
                    ) from exc
            else:
                root = ElementTree.Element("ComicInfo")
                created = True

            tags_element = next(
                (element for element in root.iter() if _local_name(element.tag) == "tags"),
                None,
            )
            if tags_element is None:
                tags_element = ElementTree.SubElement(root, "Tags")
            tags = [item.strip() for item in (tags_element.text or "").replace(";", ",").split(",") if item.strip()]
            additions = ["uncensored", *(f"{METHOD_TAG_PREFIX}{method}" for method in applied_methods)]
            for tag in additions:
                if any(item.casefold() == tag.casefold() for item in tags):
                    continue
                tags.append(tag)
                changed = True
            if changed:
                tags_element.text = ", ".join(tags)
            recorded_methods = [
                method for method in RECORDED_METHODS
                if any(tag.casefold() == f"{METHOD_TAG_PREFIX}{method}" for tag in tags)
            ]

            if not changed and not created:
                return {"changed": False, "created": False, "member": member_name,
                        "applied_methods": recorded_methods}

            xml_payload = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
            with zipfile.ZipFile(temporary, "w") as target:
                target.comment = archive.comment
                for index, member in enumerate(members):
                    if index == metadata_index:
                        target.writestr(_clone_zip_info(member), xml_payload)
                    elif member.is_dir():
                        target.writestr(_clone_zip_info(member), b"")
                    else:
                        target.writestr(_clone_zip_info(member), archive.read(member))
                if metadata_member is None:
                    target.writestr(member_name, xml_payload)

        with zipfile.ZipFile(temporary) as check:
            if check.testzip() is not None:
                raise RuntimeError("Tagged archive failed CRC verification")
        _replace_metadata_archive(temporary, source)
        return {"changed": True, "created": created, "member": member_name,
                "applied_methods": recorded_methods}
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def assert_overwrite_allowed(incoming_path: str, destination_path: str) -> None:
    """Enforce the processed-destination overwrite invariant."""
    if not os.path.exists(destination_path):
        return
    if archive_is_processed(destination_path) and not archive_is_processed(incoming_path):
        message = (
            "Refusing to overwrite an uncensored/decensored destination with "
            f"an unmarked incoming archive: {destination_path}"
        )
        LOGGER.warning(message)
        raise PermissionError(message)


class BacklogStore:
    """Small transactional repository for scan and queue state."""

    def __init__(self, database_path: str):
        self.database_path = os.path.abspath(database_path)
        os.makedirs(os.path.dirname(self.database_path), exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()
        self.recover_interrupted_work()

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS scans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    root_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_path TEXT,
                    total_found INTEGER NOT NULL DEFAULT 0,
                    scanned_count INTEGER NOT NULL DEFAULT 0,
                    eligible_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    parse_error_count INTEGER NOT NULL DEFAULT 0,
                    refused_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE TABLE IF NOT EXISTS scan_directories (
                    scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    error TEXT,
                    PRIMARY KEY (scan_id, path)
                );
                CREATE TABLE IF NOT EXISTS books (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT NOT NULL UNIQUE,
                    root_path TEXT NOT NULL,
                    last_scan_id INTEGER REFERENCES scans(id),
                    file_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    metadata_title TEXT,
                    metadata_tags TEXT,
                    eligibility_reason TEXT,
                    eligibility_version INTEGER NOT NULL DEFAULT 1,
                    auto_detect INTEGER NOT NULL DEFAULT 1,
                    detected_methods TEXT,
                    detected_pages TEXT,
                    detection_checked_at TEXT,
                    detection_duration_seconds REAL,
                    detection_page_count INTEGER,
                    archive_page_count INTEGER,
                    series_path TEXT,
                    state TEXT NOT NULL,
                    selected_sequence TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 2,
                    current_stage TEXT,
                    last_error TEXT,
                    output_path TEXT,
                    discovered_at TEXT NOT NULL,
                    queued_at TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    duration_seconds REAL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS books_state_idx ON books(state, queued_at, id);
                CREATE TABLE IF NOT EXISTS book_stages (
                    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    stage TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','running','passed','completed','failed','interrupted')),
                    attempt INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT,
                    passed_at TEXT,
                    applied_at TEXT,
                    failed_at TEXT,
                    duration_seconds REAL,
                    last_error TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(book_id, stage)
                );
                CREATE TABLE IF NOT EXISTS book_phases (
                    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    phase TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('running','completed','failed','interrupted')),
                    attempt INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT,
                    completed_at TEXT,
                    duration_seconds REAL,
                    last_error TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(book_id, phase)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scan_id INTEGER REFERENCES scans(id),
                    book_id INTEGER REFERENCES books(id),
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_book_id_idx ON events(book_id);
                CREATE TABLE IF NOT EXISTS controls (
                    name TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                -- Display-only log of books *entering* an outcome state, for the
                -- GUI's "Reset statistics". The AUTOINCREMENT id orders every
                -- transition exactly, so a reset needs no timestamps. Triggers
                -- catch every write path (crawl inserts, worker updates, direct
                -- SQL) without touching any of them. An unchanged rescan changes
                -- no state and so logs nothing.
                CREATE TABLE IF NOT EXISTS outcome_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    book_id INTEGER NOT NULL,
                    state TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS outcome_log_insert AFTER INSERT ON books
                WHEN NEW.state IN ('completed','failed','quarantined','skipped')
                BEGIN
                    INSERT INTO outcome_log(book_id, state) VALUES (NEW.id, NEW.state);
                END;
                CREATE TRIGGER IF NOT EXISTS outcome_log_update AFTER UPDATE OF state ON books
                WHEN NEW.state IN ('completed','failed','quarantined','skipped') AND NEW.state IS NOT OLD.state
                BEGIN
                    INSERT INTO outcome_log(book_id, state) VALUES (NEW.id, NEW.state);
                END;
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(books)")}
            scan_columns = {row["name"] for row in db.execute("PRAGMA table_info(scans)")}
            if "refused_count" not in scan_columns:
                db.execute("ALTER TABLE scans ADD COLUMN refused_count INTEGER NOT NULL DEFAULT 0")
            if "eligibility_version" not in columns:
                db.execute("ALTER TABLE books ADD COLUMN eligibility_version INTEGER NOT NULL DEFAULT 1")
            if "duration_seconds" not in columns:
                db.execute("ALTER TABLE books ADD COLUMN duration_seconds REAL")
            for name, definition in (
                ("auto_detect", "INTEGER NOT NULL DEFAULT 1"),
                ("detected_methods", "TEXT"),
                ("detected_pages", "TEXT"),
                ("detection_checked_at", "TEXT"),
                ("detection_duration_seconds", "REAL"),
                ("detection_page_count", "INTEGER"),
                ("archive_page_count", "INTEGER"),
                ("series_path", "TEXT"),
                ("queue_priority", "INTEGER NOT NULL DEFAULT 0"),
                ("source_key", "TEXT"),
                ("reprocess", "INTEGER NOT NULL DEFAULT 0"),
                ("pages_changed", "INTEGER"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE books ADD COLUMN {name} {definition}")
            # Non-unique deliberately: keep historical case-duplicate rows,
            # refusing ambiguous lookups rather than merging their histories.
            db.execute("CREATE INDEX IF NOT EXISTS books_source_key_idx ON books(source_key)")
            self._fill_source_keys(db)
            # Add the index only after migrating existing databases, then
            # cheaply populate directory identity for old rows. Page counts
            # are filled lazily.
            db.execute("CREATE INDEX IF NOT EXISTS books_series_idx ON books(root_path, series_path)")
            # claim_job counts series members case-insensitively while it
            # holds the write lock. A BINARY index cannot serve COLLATE NOCASE
            # lookups, so without this one each claim rescans the whole index
            # per queued book (~80s on 39k books) and every control button
            # times out on "database is locked" in the meantime.
            db.execute(
                "CREATE INDEX IF NOT EXISTS books_series_nocase_idx "
                "ON books(root_path COLLATE NOCASE, series_path COLLATE NOCASE)"
            )
            missing_series = db.execute(
                "SELECT id,source_path FROM books WHERE series_path IS NULL OR series_path=''"
            ).fetchall()
            db.executemany(
                "UPDATE books SET series_path=? WHERE id=?",
                [(os.path.dirname(row["source_path"]), row["id"]) for row in missing_series],
            )
            stage_columns = {row["name"] for row in db.execute("PRAGMA table_info(book_stages)")}
            if "duration_seconds" not in stage_columns:
                db.execute("ALTER TABLE book_stages ADD COLUMN duration_seconds REAL")
            db.execute(
                "INSERT OR IGNORE INTO controls(name, value, updated_at) VALUES('queue', 'paused', ?)",
                (utc_now(),),
            )
            db.execute(
                "INSERT OR IGNORE INTO controls(name, value, updated_at) VALUES('batch_schedule', 'disabled', ?)",
                (utc_now(),),
            )
            db.execute(
                "INSERT OR IGNORE INTO controls(name, value, updated_at) VALUES('known_types_only', 'disabled', ?)",
                (utc_now(),),
            )
            db.execute(
                "INSERT OR IGNORE INTO controls(name, value, updated_at) VALUES('scheduled_autostart', 'disabled', ?)",
                (utc_now(),),
            )
            db.execute(
                "INSERT OR IGNORE INTO controls(name, value, updated_at) VALUES('instance_uuid', ?, ?)",
                (uuid.uuid4().hex, utc_now()),
            )
            if not db.execute("SELECT 1 FROM controls WHERE name='stage_marker_backfill_v1'").fetchone():
                # Earlier releases only marked a book complete after all
                # selected method tags were verified on the installed CBZ.
                for book in db.execute(
                    "SELECT id, selected_sequence, attempts, completed_at FROM books WHERE state='completed'"
                ).fetchall():
                    for stage in json.loads(book["selected_sequence"]):
                        db.execute(
                            """INSERT OR IGNORE INTO book_stages
                               (book_id,stage,state,attempt,applied_at,updated_at)
                               VALUES(?,?,'completed',?,?,?)""",
                            (book["id"], stage, book["attempts"],
                             book["completed_at"], utc_now()),
                        )
                db.execute(
                    "INSERT INTO controls(name,value,updated_at) VALUES('stage_marker_backfill_v1','done',?)",
                    (utc_now(),),
                )

    def recover_interrupted_work(self) -> None:
        now = utc_now()
        with self.connect() as db:
            scans = db.execute("SELECT id FROM scans WHERE status = 'running'").fetchall()
            for row in scans:
                db.execute("UPDATE scans SET status='paused', updated_at=? WHERE id=?", (now, row["id"]))
                db.execute("UPDATE scan_directories SET status='pending' WHERE scan_id=? AND status='scanning'", (row["id"],))
                self._event(db, "recovery", "Interrupted crawl recovered in paused state", scan_id=row["id"])
            jobs = db.execute("SELECT id FROM books WHERE state='processing'").fetchall()
            for row in jobs:
                db.execute(
                    """UPDATE book_stages SET state='interrupted', updated_at=?
                       WHERE book_id=? AND state IN ('pending','running','passed')""",
                    (now, row["id"]),
                )
                db.execute(
                    """UPDATE book_phases SET state='interrupted', updated_at=?
                       WHERE book_id=? AND state='running'""",
                    (now, row["id"]),
                )
                db.execute(
                    "UPDATE books SET state='queued', current_stage=NULL, last_error=?, updated_at=? WHERE id=?",
                    ("Recovered after interrupted processing; safe retry queued", now, row["id"]),
                )
                self._event(db, "recovery", "Interrupted job returned to the queue", book_id=row["id"])
            # Adopt the newly supported mosaic stage only for jobs retaining
            # the prior default. Never rewrite custom sequences or completed
            # work. Recovered processing jobs are now safe to update as well.
            upgraded = db.execute(
                """UPDATE books SET selected_sequence=?, updated_at=?
                   WHERE state IN ('queued', 'failed') AND eligibility_version=1 AND selected_sequence=?""",
                (json.dumps(DEFAULT_SEQUENCE), now, json.dumps(PREVIOUS_DEFAULT_SEQUENCE)),
            )
            if upgraded.rowcount:
                self._event(db, "sequence_upgrade", f"Added mosaic to {upgraded.rowcount} pending default job(s)")
            db.execute("UPDATE controls SET value='paused', updated_at=? WHERE name='queue'", (now,))

    @staticmethod
    def _event(db, event_type: str, message: str, scan_id=None, book_id=None) -> None:
        db.execute(
            "INSERT INTO events(scan_id, book_id, event_type, message, created_at) VALUES(?,?,?,?,?)",
            (scan_id, book_id, event_type, message, utc_now()),
        )

    def start_scan(self, root_path: str) -> int:
        root = os.path.abspath(root_path)
        now = utc_now()
        with self.connect() as db:
            active = db.execute(
                "SELECT id FROM scans WHERE root_path=? AND status IN ('running','paused') ORDER BY id DESC LIMIT 1",
                (root,),
            ).fetchone()
            if active:
                scan_id = active["id"]
                db.execute("UPDATE scans SET status='running', updated_at=? WHERE id=?", (now, scan_id))
                self._event(db, "scan_resume", f"Crawl resumed: {root}", scan_id=scan_id)
                return scan_id
            cursor = db.execute(
                "INSERT INTO scans(root_path,status,created_at,updated_at) VALUES(?, 'running', ?, ?)",
                (root, now, now),
            )
            scan_id = cursor.lastrowid
            db.execute(
                "INSERT INTO scan_directories(scan_id,path,status) VALUES(?,?,'pending')",
                (scan_id, root),
            )
            self._event(db, "scan_start", f"Crawl started: {root}", scan_id=scan_id)
            return scan_id

    def set_scan_status(self, scan_id: int, status: str, message: str) -> None:
        if status not in {"running", "paused", "stopped", "completed", "failed"}:
            raise ValueError(f"Invalid scan status: {status}")
        with self.connect() as db:
            db.execute(
                "UPDATE scans SET status=?, updated_at=?, completed_at=CASE WHEN ? IN ('completed','stopped','failed') THEN ? ELSE completed_at END WHERE id=?",
                (status, utc_now(), status, utc_now(), scan_id),
            )
            self._event(db, f"scan_{status}", message, scan_id=scan_id)

    def scan_status(self, scan_id: int) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT status FROM scans WHERE id=?", (scan_id,)).fetchone()
            return row["status"] if row else None

    def claim_directory(self, scan_id: int) -> str | None:
        with self._lock, self.connect() as db:
            row = db.execute(
                "SELECT path FROM scan_directories WHERE scan_id=? AND status='pending' ORDER BY path LIMIT 1",
                (scan_id,),
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE scan_directories SET status='scanning', error=NULL WHERE scan_id=? AND path=?",
                (scan_id, row["path"]),
            )
            db.execute("UPDATE scans SET current_path=?, updated_at=? WHERE id=?", (row["path"], utc_now(), scan_id))
            return row["path"]

    def finish_directory(self, scan_id: int, directory: str, children: Iterable[str], error: str | None = None) -> None:
        with self.connect() as db:
            for child in children:
                db.execute(
                    "INSERT OR IGNORE INTO scan_directories(scan_id,path,status) VALUES(?,?,'pending')",
                    (scan_id, child),
                )
            db.execute(
                "UPDATE scan_directories SET status=?, error=? WHERE scan_id=? AND path=?",
                ("failed" if error else "done", error, scan_id, directory),
            )
            if error:
                self._event(db, "scan_error", f"Could not read {directory}: {error}", scan_id=scan_id)

    @staticmethod
    def _fill_source_keys(db) -> None:
        """Backfill legacy/older-writer rows inside the caller's transaction."""
        rows = db.execute("SELECT id,source_path FROM books WHERE source_key IS NULL").fetchall()
        db.executemany("UPDATE books SET source_key=? WHERE id=?",
                       [(os.path.normcase(os.path.abspath(row["source_path"])), row["id"]) for row in rows])

    @staticmethod
    def _source_row(db, normalized: str):
        """Find one normalized path; verify alternate spellings on the filesystem."""
        # Older running versions can still insert NULL keys after initialization.
        # Both this repair and the lookup run under BEGIN IMMEDIATE, so a late
        # registration cannot slip between the decision and the update/insert.
        BacklogStore._fill_source_keys(db)
        key = os.path.normcase(normalized)
        rows = db.execute("SELECT * FROM books WHERE source_key=? LIMIT 2", (key,)).fetchall()
        if len(rows) > 1:
            raise RegistrationRefused(f"Ambiguous backlog source records; retained for review: {normalized}")
        prior = rows[0] if rows else None
        if prior and prior["source_path"] != normalized:
            try:
                same = os.path.samefile(prior["source_path"], normalized)
            except OSError as exc:
                raise RegistrationRefused(f"Cannot verify backlog source spelling: {normalized}") from exc
            if not same:
                raise RegistrationRefused(f"Backlog source spellings name different files: {normalized}")
        return prior

    def _reuse_unchanged(self, db, prior, scan_id: int, normalized: str, stat, now: str) -> bool:
        """Reuse the same generation without resetting its queue order or history."""
        if not (prior and prior["eligibility_version"] >= QUEUE_PRIORITY_VERSION
                and prior["file_size"] == stat.st_size and prior["mtime_ns"] == stat.st_mtime_ns):
            return False
        db.execute("UPDATE books SET last_scan_id=?, updated_at=? WHERE id=?", (scan_id, now, prior["id"]))
        if prior["source_path"] != normalized:
            self._event(db, "source_alias_reused",
                        f"Source alias reused: {normalized}; retained queue path: {prior['source_path']}",
                        scan_id=scan_id, book_id=prior["id"])
        if prior["last_scan_id"] != scan_id:
            self._increment_scan(db, scan_id, prior["state"], unchanged=True)
            self._event(db, "scan_unchanged", f"Unchanged archive reused: {normalized}", scan_id=scan_id, book_id=prior["id"])
        return True

    def record_archive(self, scan_id: int, root: str, path: str, stat, inspector: Callable[[str], dict]) -> str:
        """Inspect/register an archive while retaining one identity for path-case aliases."""
        normalized = os.path.abspath(path)
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = self._source_row(db, normalized)
            if self._reuse_unchanged(db, prior, scan_id, normalized, stat, now):
                return "unchanged"

        # ZIP I/O happens outside the write transaction.
        inspection = inspector(normalized)
        sequence = pending_decensor_methods(inspection, DEFAULT_SEQUENCE)
        reason = inspection.get("reason")
        if inspection.get("applied_methods"):
            reason = (f"Pending methods: {', '.join(sequence)}" if sequence else
                      "All decensor methods already recorded")
        if sequence and inspection.get("already_processed"):
            # Checked after the method-tag reason so a fully recorded book keeps
            # its more specific "All decensor methods already recorded" reason.
            sequence, reason = [], MARKED_SKIP_REASON
        state = "queued" if sequence else "skipped"
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = self._source_row(db, normalized)
            if self._reuse_unchanged(db, prior, scan_id, normalized, stat, now):
                return "unchanged"
            if prior and prior["state"] == "processing":
                raise RegistrationRefused(f"Source changed while processing; retry after the job finishes: {normalized}")
            if prior and prior["state"] == "held" and sequence:
                state = "held"
            values = (
                root, scan_id, stat.st_size, stat.st_mtime_ns,
                inspection.get("title"), json.dumps(inspection.get("tags", [])),
                reason, state, json.dumps(sequence),
                now if state == "queued" else None, inspection.get("parse_error"), now,
                inspection.get("page_count"), os.path.dirname(normalized),
            )
            if prior:
                # The bytes changed; pass markers from the old archive can no
                # longer certify this replacement. Event history remains.
                db.execute("DELETE FROM book_stages WHERE book_id=?", (prior["id"],))
                db.execute(
                    """UPDATE books SET root_path=?, last_scan_id=?, file_size=?, mtime_ns=?,
                       metadata_title=?, metadata_tags=?, eligibility_reason=?, state=?,
                       selected_sequence=?, attempts=0, current_stage=NULL, queued_at=?,
                       last_error=?, completed_at=NULL, updated_at=?, eligibility_version=?,
                       auto_detect=1, reprocess=0, detected_methods=NULL, detected_pages=NULL,
                       detection_checked_at=NULL, detection_duration_seconds=NULL,
                       detection_page_count=NULL, archive_page_count=?, series_path=?
                       WHERE id=?""",
                    (*values[:12], QUEUE_PRIORITY_VERSION, *values[12:], prior["id"]),
                )
                book_id = prior["id"]
            else:
                cursor = db.execute(
                    """INSERT INTO books(source_path,root_path,last_scan_id,file_size,mtime_ns,
                       metadata_title,metadata_tags,eligibility_reason,state,selected_sequence,
                       eligibility_version,queued_at,last_error,discovered_at,updated_at,
                       archive_page_count,series_path,source_key)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        normalized, root, scan_id, stat.st_size, stat.st_mtime_ns,
                        inspection.get("title"), json.dumps(inspection.get("tags", [])),
                        reason, state, json.dumps(sequence), QUEUE_PRIORITY_VERSION,
                        now if state == "queued" else None, inspection.get("parse_error"), now, now,
                        inspection.get("page_count"), os.path.dirname(normalized), os.path.normcase(normalized),
                    ),
                )
                book_id = cursor.lastrowid
                self._event(db, "discovered", f"Discovered {normalized}", scan_id=scan_id, book_id=book_id)
            for stage in sequence:
                db.execute(
                    """INSERT INTO book_stages(book_id,stage,state,updated_at)
                       VALUES(?,?,'pending',?)""",
                    (book_id, stage, now),
                )
            decision = ("Eligible and queued" if state == "queued" else
                        "Eligible; held by user" if state == "held" else f"Skipped: {reason}")
            if inspection.get("parse_error"):
                decision += f"; metadata warning: {inspection['parse_error']}"
            self._event(db, "scan_decision", decision, scan_id=scan_id, book_id=book_id)
            self._increment_scan(db, scan_id, state, parse_error=bool(inspection.get("parse_error")))
        return state

    @staticmethod
    def _increment_scan(db, scan_id: int, state: str, unchanged=False, parse_error=False) -> None:
        eligible = int(state in {"eligible", "queued", "held", "processing", "completed", "failed"})
        skipped = int(state == "skipped")
        db.execute(
            """UPDATE scans SET total_found=total_found+1, scanned_count=scanned_count+?,
               eligible_count=eligible_count+?, skipped_count=skipped_count+?,
               parse_error_count=parse_error_count+?, refused_count=refused_count+?, updated_at=? WHERE id=?""",
            (0 if unchanged else 1, eligible, skipped, int(parse_error), int(state == "refused"), utc_now(), scan_id),
        )

    def control_queue(self, status: str) -> None:
        if status not in {"running", "paused", "stopped"}:
            raise ValueError(f"Invalid queue status: {status}")
        with self.connect() as db:
            previous = db.execute("SELECT value FROM controls WHERE name='queue'").fetchone()
            now = utc_now()
            db.execute("UPDATE controls SET value=?, updated_at=? WHERE name='queue'", (status, now))
            if status == "running" and (previous is None or previous["value"] != "running"):
                # The GUI's "this run" counts outcomes logged after this point.
                last_outcome = db.execute("SELECT COALESCE(MAX(id), 0) FROM outcome_log").fetchone()[0]
                db.execute("INSERT INTO controls(name,value,updated_at) VALUES('run_baseline',?,?) "
                           "ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                           (json.dumps({"at": now, "outcome_id": last_outcome}), now))
            self._event(db, f"queue_{status}", f"Processing queue {status}")

    def queue_control(self) -> str:
        with self.connect() as db:
            return db.execute("SELECT value FROM controls WHERE name='queue'").fetchone()["value"]

    def known_types_only(self) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT value FROM controls WHERE name='known_types_only'").fetchone()
            return bool(row and row["value"] == "enabled")

    def statistics_reset_at(self) -> str | None:
        """When the GUI statistics were last reset, or None if never."""
        reset = self._statistics_baseline()
        return reset["at"] if reset else None

    def _statistics_baseline(self, db=None) -> dict | None:
        """The stored reset: its time and the last outcome_log and scan ids at that moment."""
        if db is None:
            with self.connect() as own:
                return self._statistics_baseline(own)
        row = db.execute("SELECT value FROM controls WHERE name='stats_reset'").fetchone()
        return json.loads(row["value"]) if row else None

    def reset_statistics(self) -> str:
        """Start the GUI's outcome counters from zero (David, hive #6698, option A).

        Only what the counters display changes: no book row, state, stage or
        event is altered, so the queue and the marked-book skip are untouched.

        After a reset, Completed/Failed/Issues/Skipped count **transitions into**
        those states logged in ``outcome_log`` after the reset, and
        Found/Scanned/Eligible show only scans with a higher id. Both boundaries
        are auto-increment ids taken in one ``BEGIN IMMEDIATE`` transaction, so
        they order exactly. Neither timestamps (an unchanged rescan refreshes
        ``updated_at``; whole seconds can't order same-second activity) nor net
        state counts (an old book leaving a state would hide a new one entering
        it) are used. Queued, held and processing always show the real queue.
        Log rows at or before the boundary are deleted, so the log stays small.
        """
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last_outcome = db.execute("SELECT COALESCE(MAX(id), 0) FROM outcome_log").fetchone()[0]
            last_scan = db.execute("SELECT COALESCE(MAX(id), 0) FROM scans").fetchone()[0]
            db.execute("DELETE FROM outcome_log WHERE id <= ?", (last_outcome,))
            value = json.dumps({"at": now, "outcome_id": last_outcome, "scan_id": last_scan})
            db.execute("INSERT INTO controls(name,value,updated_at) VALUES('stats_reset',?,?) "
                       "ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                       (value, now))
            self._event(db, "statistics_reset", "GUI statistics reset; counters start from zero")
        return now

    def control_known_types_only(self, enabled: bool) -> None:
        with self.connect() as db:
            if db.execute("SELECT 1 FROM books WHERE state='processing' LIMIT 1").fetchone():
                raise ValueError("Wait for the current book to finish before changing censorship check mode")
            if db.execute("SELECT value FROM controls WHERE name='queue'").fetchone()["value"] == "running":
                raise ValueError("Pause the queue before changing censorship check mode")
            db.execute("UPDATE controls SET value=?, updated_at=? WHERE name='known_types_only'",
                       ("enabled" if enabled else "disabled", utc_now()))
            self._event(db, "censorship_check_enabled" if enabled else "censorship_check_disabled",
                        "Known-censorship-types-only queue mode " + ("enabled" if enabled else "disabled"))

    def schedule_enabled(self) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT value FROM controls WHERE name='batch_schedule'").fetchone()
            return bool(row and row["value"] == "enabled")

    def control_schedule(self, enabled: bool) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE controls SET value=?, updated_at=? WHERE name='batch_schedule'",
                ("enabled" if enabled else "disabled", utc_now()),
            )
            self._event(db, "schedule_enabled" if enabled else "schedule_disabled",
                        f"X:\\comix processing window {'enabled' if enabled else 'disabled'}")

    def scheduled_autostart(self) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT value FROM controls WHERE name='scheduled_autostart'").fetchone()
            return bool(row and row["value"] == "enabled")

    def has_queued_root(self, root_path: str, include_failed: bool = False) -> bool:
        with self.connect() as db:
            return db.execute(
                """SELECT 1 FROM books WHERE root_path=? COLLATE NOCASE
                   AND (state='queued' OR (? AND state='failed' AND attempts <= max_retries))
                   LIMIT 1""",
                (root_path, int(include_failed)),
            ).fetchone() is not None

    def pending_roots(self, include_failed: bool = False,
                      root_path: str | None = None,
                      exclude_root: str | None = None) -> list[str]:
        """Return roots whose eligible jobs the queue could claim on resume."""
        with self.connect() as db:
            return [row["root_path"] for row in db.execute(
                """SELECT DISTINCT root_path FROM books
                   WHERE (state='queued' OR (? AND state='failed'))
                     AND attempts <= max_retries
                     AND (? IS NULL OR root_path = ? COLLATE NOCASE)
                     AND (? IS NULL OR root_path <> ? COLLATE NOCASE)""",
                (int(include_failed), root_path, root_path, exclude_root, exclude_root),
            ) if not retired_replica_path(row["root_path"])]

    def control_scheduled_autostart(self, enabled: bool) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE controls SET value=?, updated_at=? WHERE name='scheduled_autostart'",
                ("enabled" if enabled else "disabled", utc_now()),
            )

    def record_schedule_event(self, event_type: str, message: str) -> None:
        self.record_event(event_type, message)

    def record_event(self, event_type: str, message: str) -> None:
        with self.connect() as db:
            self._event(db, event_type, message)

    def claim_job(self, root_path: str | None = None,
                  exclude_root: str | None = None, book_id: int | None = None) -> dict | None:
        """Claim within the requested scope; a named run never falls back to another ID."""
        parameters = (root_path, root_path, exclude_root, exclude_root, book_id, book_id)
        scope = """state='queued' AND attempts <= max_retries
                   AND (? IS NULL OR root_path = ? COLLATE NOCASE)
                   AND (? IS NULL OR root_path <> ? COLLATE NOCASE)
                   AND (? IS NULL OR id = ?)"""
        series_size = """(SELECT COUNT(*) FROM books AS related
                            WHERE related.root_path = books.root_path COLLATE NOCASE
                              AND related.series_path = books.series_path COLLATE NOCASE)"""

        while True:
            with self._lock, self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                promoted = db.execute(
                    f"SELECT * FROM books WHERE {scope} AND queue_priority>0 "
                    "ORDER BY queue_priority DESC, queued_at, id LIMIT 1", parameters,
                ).fetchone()
                if promoted is not None:
                    claimed = self._claim_row(db, promoted)
                    if claimed is not None:
                        return claimed
                    continue
                # Preserve FIFO within each tier. Known ordinary jobs always
                # run before large books/series, regardless of discovery time.
                row = db.execute(
                    f"""SELECT * FROM books WHERE {scope}
                       AND archive_page_count IS NOT NULL
                       AND archive_page_count <= ? AND {series_size} <= ?
                       ORDER BY queued_at, id LIMIT 1""",
                    (*parameters, DEFER_PAGE_COUNT, DEFER_SERIES_BOOK_COUNT),
                ).fetchone()
                if row is not None:
                    claimed = self._claim_row(db, row)
                    if claimed is not None:
                        return claimed
                    continue

                # Databases created before queue priority metadata was added
                # are classified from the ZIP central directory before any
                # deferred job can start. No image is extracted or decoded.
                unknown = db.execute(
                    f"""SELECT id,source_path,root_path FROM books WHERE {scope}
                       AND archive_page_count IS NULL
                       AND {series_size} <= ?
                       ORDER BY queued_at, id LIMIT 1""",
                    (*parameters, DEFER_SERIES_BOOK_COUNT),
                ).fetchone()
                if unknown is None:
                    deferred = db.execute(
                        f"""SELECT * FROM books WHERE {scope}
                           ORDER BY queued_at, id LIMIT 1""",
                        parameters,
                    ).fetchone()
                    if deferred is None:
                        return None
                    claimed = self._claim_row(db, deferred)
                    if claimed is not None:
                        return claimed
                    continue
                # Unknown page counts otherwise open the archive outside the
                # transaction. Retire the row before any replica filesystem I/O.
                if self._hold_retired_row(db, unknown):
                    continue

            try:
                page_count = inspect_cbz_page_count(unknown["source_path"])
                warning = None
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                # Classification failure must not strand a valid queued job;
                # normal processing will report any actual archive failure.
                page_count = -1
                warning = f"Queue priority page count unavailable: {type(exc).__name__}: {exc}"
            with self._lock, self.connect() as db:
                updated = db.execute(
                    """UPDATE books SET archive_page_count=?, updated_at=?
                       WHERE id=? AND state='queued' AND archive_page_count IS NULL""",
                    (page_count, utc_now(), unknown["id"]),
                )
                if updated.rowcount and warning:
                    self._event(db, "queue_priority_warning", warning, book_id=unknown["id"])

    def _hold_retired_row(self, db: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Hold an obsolete queued job before consuming an attempt or touching files."""
        if not _retired_book(row):
            return False
        # Both callers selected this queued row under BEGIN IMMEDIATE.
        db.execute("UPDATE books SET state='held',current_stage=NULL,updated_at=? WHERE id=?",
                   (utc_now(), row["id"]))
        self._event(db, "retired_root_hold",
                    f"Retired Tower replica job held; discover its X: copy instead: {row['source_path']}",
                    book_id=row["id"])
        return True

    def _claim_row(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict | None:
        if self._hold_retired_row(db, row):
            return None
        now = utc_now()
        db.execute(
            """UPDATE books SET state='processing', attempts=attempts+1, started_at=?,
               completed_at=NULL, duration_seconds=NULL, updated_at=?, current_stage='starting'
               WHERE id=? AND state='queued'""",
            (now, now, row["id"]),
        )
        self._event(db, "job_start", f"Processing started: {row['source_path']}", book_id=row["id"])
        return dict(db.execute("SELECT * FROM books WHERE id=?", (row["id"],)).fetchone())

    def update_stage(self, book_id: int, stage: str, event: str, message: str,
                     duration_seconds: float | None = None) -> None:
        states = {"stage_pending": "pending", "stage_start": "running",
                  "stage_complete": "passed", "stage_failure": "failed"}
        if event not in states:
            raise ValueError(f"Unknown stage event: {event}")
        now = utc_now()
        with self.connect() as db:
            book = db.execute(
                "SELECT selected_sequence,attempts,state FROM books WHERE id=?", (book_id,)
            ).fetchone()
            if book is None or book["state"] != "processing" or stage not in json.loads(book["selected_sequence"]):
                raise ValueError(f"Stage {stage} is not selected for the processing book {book_id}")
            db.execute(
                """INSERT OR IGNORE INTO book_stages(book_id,stage,state,attempt,updated_at)
                   VALUES(?,?,'pending',?,?)""",
                (book_id, stage, book["attempts"], now),
            )
            if event == "stage_pending":
                db.execute(
                    """UPDATE book_stages SET state='pending', attempt=?, started_at=NULL,
                       passed_at=NULL, failed_at=NULL, duration_seconds=NULL,
                       last_error=NULL, updated_at=?
                       WHERE book_id=? AND stage=?""",
                    (book["attempts"], now, book_id, stage),
                )
            elif event == "stage_start":
                db.execute(
                    """UPDATE book_stages SET state='running', attempt=?, started_at=?,
                       passed_at=NULL, failed_at=NULL, duration_seconds=NULL,
                       last_error=NULL, updated_at=?
                       WHERE book_id=? AND stage=?""",
                    (book["attempts"], now, now, book_id, stage),
                )
            elif event == "stage_complete":
                if duration_seconds is None:
                    started = db.execute(
                        "SELECT started_at FROM book_stages WHERE book_id=? AND stage=?",
                        (book_id, stage),
                    ).fetchone()
                    duration_seconds = elapsed_seconds(started["started_at"], now) if started else None
                db.execute(
                    """UPDATE book_stages SET state='passed', passed_at=?, duration_seconds=?, updated_at=?
                       WHERE book_id=? AND stage=?""",
                    (now, duration_seconds, now, book_id, stage),
                )
            else:
                if duration_seconds is None:
                    started = db.execute(
                        "SELECT started_at FROM book_stages WHERE book_id=? AND stage=?",
                        (book_id, stage),
                    ).fetchone()
                    duration_seconds = elapsed_seconds(started["started_at"], now) if started else None
                db.execute(
                    """UPDATE book_stages SET state='failed', failed_at=?, duration_seconds=?,
                       last_error=?, updated_at=?
                       WHERE book_id=? AND stage=?""",
                    (now, duration_seconds, message, now, book_id, stage),
                )
            db.execute(
                "UPDATE books SET current_stage=?, updated_at=? WHERE id=?",
                (stage if event in {"stage_start", "stage_failure"} else None, now, book_id),
            )
            self._event(db, event, message, book_id=book_id)

    def update_phase(self, book_id: int, phase: str, event: str, message: str,
                     duration_seconds: float | None = None) -> None:
        states = {"phase_start": "running", "phase_complete": "completed", "phase_failure": "failed"}
        if event not in states:
            raise ValueError(f"Unknown finalization event: {event}")
        now = utc_now()
        with self.connect() as db:
            book = db.execute("SELECT attempts,state FROM books WHERE id=?", (book_id,)).fetchone()
            if book is None or book["state"] != "processing":
                raise ValueError(f"Finalization phase {phase} does not belong to processing book {book_id}")
            if event == "phase_start":
                db.execute(
                    """INSERT INTO book_phases(book_id,phase,state,attempt,started_at,updated_at)
                       VALUES(?,?,'running',?,?,?)
                       ON CONFLICT(book_id,phase) DO UPDATE SET
                         state='running', attempt=excluded.attempt,
                         started_at=excluded.started_at, completed_at=NULL,
                         duration_seconds=NULL, last_error=NULL, updated_at=excluded.updated_at""",
                    (book_id, phase, book["attempts"], now, now),
                )
            else:
                existing = db.execute(
                    "SELECT started_at FROM book_phases WHERE book_id=? AND phase=?",
                    (book_id, phase),
                ).fetchone()
                if duration_seconds is None:
                    duration_seconds = elapsed_seconds(existing["started_at"], now) if existing else None
                db.execute(
                    """INSERT INTO book_phases
                       (book_id,phase,state,attempt,started_at,completed_at,duration_seconds,last_error,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(book_id,phase) DO UPDATE SET
                         state=excluded.state, attempt=excluded.attempt,
                         completed_at=excluded.completed_at,
                         duration_seconds=excluded.duration_seconds,
                         last_error=excluded.last_error, updated_at=excluded.updated_at""",
                    (book_id, phase, states[event], book["attempts"], now, now,
                     duration_seconds, message if event == "phase_failure" else None, now),
                )
            self._event(db, event, message, book_id=book_id)

    def finish_job(self, book_id: int, output_path: str,
                   duration_seconds: float | None = None,
                   pages_changed: int | None = None) -> None:
        output_stat = os.stat(output_path)
        now = utc_now()
        with self.connect() as db:
            book = db.execute(
                "SELECT selected_sequence,attempts,started_at FROM books WHERE id=?", (book_id,)
            ).fetchone()
            if duration_seconds is None:
                duration_seconds = elapsed_seconds(book["started_at"], now)
            for stage in json.loads(book["selected_sequence"]):
                row = db.execute(
                    "SELECT state FROM book_stages WHERE book_id=? AND stage=?", (book_id, stage)
                ).fetchone()
                if row is None or row["state"] != "passed":
                    self._event(db, "stage_marker_reconciled",
                                f"Pass marker recovered from verified completed archive: {stage}",
                                book_id=book_id)
                db.execute(
                    """INSERT INTO book_stages(book_id,stage,state,attempt,applied_at,updated_at)
                       VALUES(?,?,'completed',?,?,?)
                       ON CONFLICT(book_id,stage) DO UPDATE SET
                         state='completed', attempt=excluded.attempt,
                         applied_at=excluded.applied_at, failed_at=NULL,
                         last_error=NULL, updated_at=excluded.updated_at""",
                    (book_id, stage, book["attempts"], now, now),
                )
            db.execute(
                """UPDATE books SET state='completed', current_stage=NULL, output_path=?,
                   file_size=?, mtime_ns=?, last_error=NULL, completed_at=?,
                   duration_seconds=?, pages_changed=?, updated_at=?
                   WHERE id=?""",
                (
                    output_path,
                    output_stat.st_size,
                    output_stat.st_mtime_ns,
                    now,
                    duration_seconds,
                    pages_changed,
                    now,
                    book_id,
                ),
            )
            duration = f" ({format_elapsed_duration(duration_seconds)})" if duration_seconds is not None else ""
            self._event(db, "job_complete", f"Completed and tagged: {output_path}{duration}", book_id=book_id)

    def fail_job(self, book_id: int, error: str) -> None:
        with self.connect() as db:
            row = db.execute("SELECT attempts,max_retries,current_stage FROM books WHERE id=?", (book_id,)).fetchone()
            if row["current_stage"]:
                db.execute(
                    """UPDATE book_stages SET state='failed', failed_at=?, last_error=?, updated_at=?
                       WHERE book_id=? AND stage=? AND state='running'""",
                    (utc_now(), error, utc_now(), book_id, row["current_stage"]),
                )
            # A failed run is explicit. The user can resume/retry it later; this
            # avoids a hot loop repeatedly invoking an expensive model failure.
            db.execute(
                "UPDATE books SET state='failed', current_stage=NULL, last_error=?, updated_at=? WHERE id=?",
                (error, utc_now(), book_id),
            )
            self._event(db, "job_failed", f"Processing failed: {error} (attempt {row['attempts']})", book_id=book_id)

    def quarantine_job(self, book_id: int, original_path: str, issue_path: str,
                       error: str, issue_stat: os.stat_result) -> None:
        """Record a failed book after it has been moved out of the active library."""
        now = utc_now()
        with self.connect() as db:
            row = db.execute(
                "SELECT state,attempts,current_stage,started_at FROM books WHERE id=?", (book_id,)
            ).fetchone()
            if row is None or row["state"] not in {"processing", "failed"}:
                raise ValueError(f"Cannot quarantine book {book_id} from state {row['state'] if row else 'missing'}")
            if row["current_stage"]:
                db.execute(
                    """UPDATE book_stages SET state='failed', failed_at=?, last_error=?, updated_at=?
                       WHERE book_id=? AND stage=? AND state='running'""",
                    (now, error, now, book_id, row["current_stage"]),
                )
            db.execute(
                """UPDATE book_phases SET state='failed', completed_at=?, last_error=?, updated_at=?
                   WHERE book_id=? AND state='running'""",
                (now, error, now, book_id),
            )
            db.execute(
                """UPDATE books SET source_path=?, source_key=?, state='quarantined', current_stage=NULL,
                   last_error=?, output_path=NULL, file_size=?, mtime_ns=?, completed_at=?,
                   duration_seconds=?, updated_at=? WHERE id=?""",
                (issue_path, os.path.normcase(os.path.abspath(issue_path)), error, issue_stat.st_size, issue_stat.st_mtime_ns, now,
                 elapsed_seconds(row["started_at"], now), now, book_id),
            )
            self._event(
                db,
                "job_quarantined",
                f"Quarantined after {error}: {original_path} -> {issue_path} (attempt {row['attempts']})",
                book_id=book_id,
            )

    def source_path_known(self, source_path: str) -> bool:
        with self.connect() as db:
            return db.execute(
                "SELECT 1 FROM books WHERE source_path=? COLLATE NOCASE LIMIT 1",
                (os.path.abspath(source_path),),
            ).fetchone() is not None

    def defer_job(self, book_id: int, reason: str) -> None:
        """Undo a claim made before an unavailable source root was detected."""
        with self.connect() as db:
            row = db.execute("SELECT state FROM books WHERE id=?", (book_id,)).fetchone()
            if row is None or row["state"] != "processing":
                raise ValueError(f"Cannot defer book {book_id} unless it is processing")
            now = utc_now()
            db.execute(
                """UPDATE books SET state='queued', attempts=MAX(0, attempts-1),
                   current_stage=NULL, started_at=NULL, last_error=?, updated_at=?
                   WHERE id=?""",
                (reason, now, book_id),
            )
            self._event(db, "job_deferred", reason, book_id=book_id)

    def skip_job(self, book_id: int, reason: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE books SET state='skipped', current_stage=NULL, last_error=?, updated_at=? WHERE id=?",
                (reason, utc_now(), book_id),
            )
            self._event(db, "job_skipped", reason, book_id=book_id)

    def return_to_set_aside(self, book_id: int, reason: str) -> bool:
        """Put a still-queued book back to skipped with ``reason``; True if it changed.

        For a book queued for a manual repair whose review then found no bars.
        The state check is in the same UPDATE, so a book the worker has already
        claimed is never changed under it: that returns False instead.
        """
        with self._lock, self.connect() as db:
            changed = db.execute(
                """UPDATE books SET state='skipped', current_stage=NULL, last_error=?, updated_at=?
                   WHERE id=? AND state='queued'""",
                (reason, utc_now(), book_id),
            ).rowcount
            if changed:
                self._event(db, "job_skipped", reason, book_id=book_id)
        return bool(changed)

    def cancel_job(self, book_id: int, reason: str) -> None:
        """Mark one claimed book skipped after its active work was cancelled."""
        now = utc_now()
        with self.connect() as db:
            row = db.execute(
                "SELECT state,started_at FROM books WHERE id=?", (book_id,)
            ).fetchone()
            if row is None or row["state"] != "processing":
                raise ValueError(f"Cannot cancel book {book_id} unless it is processing")
            db.execute(
                """UPDATE book_stages SET state='interrupted', updated_at=?
                   WHERE book_id=? AND state IN ('pending','running','passed')""",
                (now, book_id),
            )
            db.execute(
                """UPDATE book_phases SET state='interrupted', updated_at=?
                   WHERE book_id=? AND state='running'""",
                (now, book_id),
            )
            db.execute(
                """UPDATE books SET state='skipped', current_stage=NULL, last_error=?,
                   completed_at=?, duration_seconds=?, updated_at=? WHERE id=?""",
                (reason, now, elapsed_seconds(row["started_at"], now), now, book_id),
            )
            self._event(db, "job_cancelled", reason, book_id=book_id)

    def processing_book(self) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM books WHERE state='processing' ORDER BY started_at,id LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def mark_detection_started(self, book_id: int) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE books SET current_stage='detecting', updated_at=? WHERE id=? AND state='processing'",
                (utc_now(), book_id),
            )
            self._event(db, "censorship_check_start", "Checking page censorship types", book_id=book_id)

    def save_detection(self, book_id: int, result: dict, duration_seconds: float) -> None:
        """Save a complete audit; never interpret a detector error as no censorship."""
        result = normalize_detection_result(result)
        methods = result["detected_methods"]
        pages = result["pages_by_method"]
        count = result["page_count"]
        if (not isinstance(methods, list) or not isinstance(pages, dict)
                or not isinstance(count, int) or count <= 0
                or set(pages) != set(DEFAULT_SEQUENCE)
                or any(not isinstance(names, list) or len(names) > count
                       or any(not isinstance(name, str) for name in names)
                       for names in pages.values())
                or methods != [method for method in DEFAULT_SEQUENCE if pages[method]]):
            raise ValueError("Detector returned an invalid page audit")
        now = utc_now()
        with self.connect() as db:
            book = db.execute("SELECT state FROM books WHERE id=?", (book_id,)).fetchone()
            if book is None or book["state"] != "processing":
                raise ValueError("Detection can only be saved for the processing book")
            db.execute(
                """UPDATE books SET detected_methods=?, detected_pages=?,
                   detection_checked_at=?, detection_duration_seconds=?,
                   detection_page_count=?, current_stage=NULL, updated_at=? WHERE id=?""",
                (json.dumps(methods), json.dumps(pages), now, duration_seconds,
                 count, now, book_id),
            )
            self._event(db, "censorship_detected",
                        f"Inspected {count} page(s): {', '.join(methods) if methods else 'no reliable detection'} "
                        f"({format_elapsed_duration(duration_seconds)})"
                        + ("; mosaic skipped because bar censorship was found"
                           if result.get("mosaic_skipped_due_to_bar") else ""),
                        book_id=book_id)

    def select_detected_methods(self, book_id: int, methods: Iterable[str]) -> list[str]:
        """Narrow the automatic plan without adding methods absent from the queue."""
        with self.connect() as db:
            book = db.execute("SELECT selected_sequence,state FROM books WHERE id=?", (book_id,)).fetchone()
            if book is None or book["state"] != "processing":
                raise ValueError("Only a processing book can have its pass plan narrowed")
            detected = set(methods)
            selected = [method for method in json.loads(book["selected_sequence"]) if method in detected]
            db.execute("UPDATE books SET selected_sequence=?, updated_at=? WHERE id=?",
                       (json.dumps(selected), utc_now(), book_id))
            for stage in DEFAULT_SEQUENCE:
                if stage not in selected:
                    db.execute("DELETE FROM book_stages WHERE book_id=? AND stage=? AND state='pending'",
                               (book_id, stage))
            self._event(db, "censorship_plan", f"Selected detected passes: {', '.join(selected) or 'none'}",
                        book_id=book_id)
            return selected

    def retry_failed(self) -> int:
        with self.connect() as db:
            cursor = db.execute(
                "UPDATE books SET state='queued', queued_at=?, updated_at=? WHERE state='failed' AND attempts <= max_retries",
                (utc_now(), utc_now()),
            )
            if cursor.rowcount:
                self._event(db, "queue_retry", f"Requeued {cursor.rowcount} failed job(s)")
            return cursor.rowcount

    def bulk_requeue_preview(self, root_path: str, scope: str) -> dict:
        """Count the rows a bulk requeue would visit, from the database only.

        ``max_id`` fixes the population: the apply batches never go past it,
        so books a crawl discovers mid-run are not swept into an operator's
        bulk decision they were never counted in.
        """
        where, parameters = self._bulk_requeue_where(root_path, scope)
        with self.connect() as db:
            row = db.execute(f"SELECT COUNT(*) AS count, MAX(id) AS max_id FROM books WHERE {where}",
                             parameters).fetchone()
        return {"root": root_path, "scope": scope, "count": row["count"], "max_id": row["max_id"] or 0}

    def bulk_requeue_batch(self, root_path: str, scope: str, selected_methods: Iterable[str],
                           reprocess: bool = False, *, automatic: bool = False,
                           after_id: int = 0, max_id: int = 0, limit: int = 50) -> dict:
        """Requeue the next ``limit`` books of a previewed population.

        Every book goes through ``requeue_book`` so the bulk path keeps the
        exact single-book rules (processing/retired/missing refusals, recorded
        tag skipping unless ``reprocess``). A refused book is counted by
        reason and the batch continues; the client pages with ``next_after_id``.
        """
        for name, value in (("after_id", after_id), ("max_id", max_id), ("limit", limit)):
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if not 1 <= limit <= 200:
            raise ValueError("Use a batch limit from 1 to 200")
        if automatic and reprocess:
            raise ValueError("Automatic processing cannot force previously applied methods")
        selected = list(selected_methods)
        if not automatic and not selected:
            raise ValueError("Choose at least one decensor method")
        where, parameters = self._bulk_requeue_where(root_path, scope)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id, source_path FROM books WHERE {where} AND id > ? AND id <= ? ORDER BY id LIMIT ?",
                (*parameters, after_id, max_id, limit),
            ).fetchall()
        queued = 0
        refused: dict[str, int] = {}
        examples: list[dict] = []
        for row in rows:
            try:
                self.requeue_book(row["source_path"], selected, reprocess,
                                  automatic=automatic, record_event=False)
                queued += 1
            except (ValueError, OSError) as exc:
                reason = _bulk_refusal_reason(str(exc))
                refused[reason] = refused.get(reason, 0) + 1
                if len(examples) < 5:
                    examples.append({"source_path": row["source_path"], "error": str(exc)})
        next_after_id = rows[-1]["id"] if rows else max_id
        done = len(rows) < limit or next_after_id >= max_id
        if queued:
            methods = "automatic" if automatic else " -> ".join(selected)
            with self._lock, self.connect() as db:
                self._event(db, "bulk_requeue",
                            f"Bulk {scope} requeue in {root_path}: queued {queued} of {len(rows)} "
                            f"for {methods} (reprocess={reprocess})")
        return {"visited": len(rows), "queued": queued, "refused": refused,
                "examples": examples, "next_after_id": next_after_id, "done": done}

    @staticmethod
    def _bulk_requeue_where(root_path: str, scope: str) -> tuple[str, tuple]:
        """Shared population filter so preview and apply can never disagree."""
        root = str(root_path or "").strip()
        if not root:
            raise ValueError("Choose a library root")
        if retired_replica_path(root):
            raise ValueError("Retired Tower replica jobs cannot be requeued; crawl X:\\comix instead")
        if scope == "completed":
            return "root_path = ? COLLATE NOCASE AND state = 'completed'", (root,)
        if scope == "all":
            # Held rows are an operator's explicit decision and processing
            # rows belong to the worker; neither is swept by a bulk requeue.
            return "root_path = ? COLLATE NOCASE AND state NOT IN ('processing', 'held')", (root,)
        raise ValueError("Scope must be 'completed' or 'all'")

    def requeue_book(self, source_path: str, selected_methods: Iterable[str],
                     reprocess: bool = False, *, automatic: bool = False,
                     record_event: bool = True) -> list[str]:
        """Queue one known book for missing methods or an explicit repeat run."""
        source = os.path.abspath(source_path)
        with self.connect() as db:
            row = db.execute("SELECT id,state,source_path,root_path FROM books WHERE source_path=?", (source,)).fetchone()
        if row is None:
            raise ValueError("Book is not in the library backlog; crawl its root first")
        if row["state"] == "processing":
            raise ValueError("Cannot change a book while it is processing")
        if _retired_book(row):
            raise ValueError("Retired Tower replica jobs cannot be requeued; crawl X:\\comix instead")
        if excluded_library_path(source, row["root_path"]):
            raise ValueError("Sync/version-history directories cannot be queued for processing")
        if not os.path.isfile(source):
            raise ValueError(f"Book is no longer available: {source}")
        inspection = inspect_cbz_eligibility(source)
        if inspection["reason"] == "Archive could not be inspected":
            raise ValueError(f"Cannot inspect CBZ: {inspection['parse_error']}")
        if automatic and reprocess:
            raise ValueError("Automatic processing cannot force previously applied methods")
        sequence = pending_decensor_methods(
            inspection, DEFAULT_SEQUENCE if automatic else selected_methods, reprocess
        )
        if not sequence:
            raise ValueError("Selected methods are already recorded; enable reprocess to repeat them")
        stat = os.stat(source)
        now = utc_now()
        with self._lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT state,source_path,root_path FROM books WHERE id=?", (row["id"],)).fetchone()
            if current is None:
                raise ValueError("Book is no longer in the backlog; refresh the list")
            if _retired_book(current):
                raise ValueError("Retired Tower replica jobs cannot be requeued; crawl X:\\comix instead")
            if current["state"] == "processing":
                raise ValueError("Cannot change a book while it is processing")
            db.execute(
                """UPDATE books SET state='queued', selected_sequence=?, attempts=0,
                   queued_at=?, started_at=NULL, completed_at=NULL, current_stage=NULL,
                   duration_seconds=NULL, last_error=NULL, output_path=NULL,
                   file_size=?, mtime_ns=?, updated_at=?, auto_detect=?, reprocess=?,
                   detected_methods=NULL, detected_pages=NULL, detection_checked_at=NULL,
                   detection_duration_seconds=NULL, detection_page_count=NULL
                   WHERE id=?""",
                (json.dumps(sequence), now, stat.st_size, stat.st_mtime_ns, now, int(automatic),
                 int(reprocess), row["id"]),
            )
            for stage in sequence:
                db.execute(
                    """INSERT INTO book_stages(book_id,stage,state,attempt,updated_at)
                       VALUES(?,?,'pending',0,?)
                       ON CONFLICT(book_id,stage) DO UPDATE SET
                          state='pending', attempt=0, started_at=NULL,
                          passed_at=NULL, failed_at=NULL, duration_seconds=NULL, last_error=NULL,
                         updated_at=excluded.updated_at""",
                    (row["id"], stage, now),
                )
            db.execute("DELETE FROM book_phases WHERE book_id=?", (row["id"],))
            # A bulk run writes one summary event per batch instead, so a
            # library-wide requeue does not add tens of thousands of rows.
            if record_event:
                self._event(db, "manual_requeue",
                            f"Queued {source} for {' -> '.join(sequence)} (reprocess={reprocess}, automatic={automatic})",
                            book_id=row["id"])
        return sequence

    def list_queue_books(self, *, state: str = "queued", query: str = "",
                         root: str = "", limit: int = 50, offset: int = 0) -> dict:
        """Page/search the durable backlog without reading archives or page audits."""
        states = {"all", "queued", "held", "processing", "failed", "quarantined", "skipped", "completed"}
        if state not in states:
            raise ValueError("Invalid book status")
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("Use a limit from 1 to 100 and a nonnegative offset")
        if len(query) > 500:
            raise ValueError("Search is limited to 500 characters")
        clauses, parameters = [], []
        if root:
            clauses.append("b.root_path = ? COLLATE NOCASE")
            parameters.append(root)
        if query.strip():
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("(b.source_path LIKE ? ESCAPE '\\' OR b.metadata_title LIKE ? ESCAPE '\\')")
            parameters.extend([f"%{escaped}%"] * 2)
        scope = " AND ".join(clauses) or "1=1"
        filtered = scope + (" AND b.state=?" if state != "all" else "")
        selected_parameters = parameters + ([state] if state != "all" else [])
        with self.connect() as db:
            counts = {r["state"]: r["count"] for r in db.execute(
                f"SELECT b.state,COUNT(*) AS count FROM books b WHERE {scope} GROUP BY b.state", parameters
            )}
            total = db.execute(f"SELECT COUNT(*) FROM books b WHERE {filtered}", selected_parameters).fetchone()[0]
            rows = db.execute(
                f"""SELECT b.id,b.source_path,b.root_path,b.metadata_title,b.state,b.attempts,
                           b.current_stage,b.last_error,b.selected_sequence,b.auto_detect,
                           b.queue_priority,b.archive_page_count,b.series_path,b.updated_at,
                           CASE WHEN b.archive_page_count > ? OR s.book_count > ? THEN 1 ELSE 0 END AS deferred
                    FROM books b LEFT JOIN (
                        SELECT root_path,series_path,COUNT(*) AS book_count FROM books
                        GROUP BY root_path COLLATE NOCASE,series_path COLLATE NOCASE
                    ) s ON s.root_path=b.root_path COLLATE NOCASE AND s.series_path=b.series_path COLLATE NOCASE
                    WHERE {filtered}
                    ORDER BY CASE b.state WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                             CASE WHEN b.queue_priority>0 THEN 0
                                  WHEN b.archive_page_count IS NOT NULL AND b.archive_page_count<=? AND s.book_count<=? THEN 1
                                  WHEN b.archive_page_count IS NULL AND s.book_count<=? THEN 2 ELSE 3 END,
                             b.queue_priority DESC,b.queued_at,b.id
                    LIMIT ? OFFSET ?""",
                (DEFER_PAGE_COUNT, DEFER_SERIES_BOOK_COUNT, *selected_parameters,
                 DEFER_PAGE_COUNT, DEFER_SERIES_BOOK_COUNT, DEFER_SERIES_BOOK_COUNT, limit, offset),
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["selected_sequence"] = json.loads(item["selected_sequence"])
                item["deferred"] = bool(item["deferred"])
                items.append(item)
            return {"items": items, "total": total, "counts": counts, "limit": limit, "offset": offset}

    def edit_queue_books(self, book_ids: list[int], action: str) -> int:
        """Atomically edit pending jobs; never delete archives or processing history."""
        if not isinstance(action, str) or action not in {"hold", "release", "next", "normal"}:
            raise ValueError("Invalid queue edit action")
        if (not isinstance(book_ids, list) or not 1 <= len(book_ids) <= 100
                or any(type(i) is not int or i < 1 for i in book_ids)
                or len(set(book_ids)) != len(book_ids)):
            raise ValueError("Choose 1 to 100 distinct book IDs")
        placeholders = ",".join("?" for _ in book_ids)
        with self._lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = {r["id"]: r for r in db.execute(
                f"SELECT id,state,source_path,root_path FROM books WHERE id IN ({placeholders})", book_ids
            )}
            if len(rows) != len(book_ids):
                raise ValueError("A selected book is no longer in the backlog; refresh the list")
            if action == "release" and any(_retired_book(row) for row in rows.values()):
                raise ValueError("Retired Tower replica jobs must stay held; crawl X:\\comix instead")
            expected = "held" if action == "release" else "queued"
            if any(r["state"] != expected for r in rows.values()):
                raise ValueError(f"This action requires {expected} books; refresh the list. Processing books are locked.")
            now = utc_now()
            priority = db.execute("SELECT COALESCE(MAX(queue_priority),0) FROM books").fetchone()[0]
            for index, book_id in enumerate(book_ids):
                if action in {"hold", "release"}:
                    db.execute("UPDATE books SET state=?,updated_at=? WHERE id=?",
                               ("held" if action == "hold" else "queued", now, book_id))
                else:
                    # Preserve the selected list's order ahead of prior promotions.
                    value = priority + len(book_ids) - index if action == "next" else 0
                    db.execute("UPDATE books SET queue_priority=?,updated_at=? WHERE id=?", (value, now, book_id))
                self._event(db, f"queue_{action}", f"Queue {action}: {rows[book_id]['source_path']}", book_id=book_id)
        return len(book_ids)

    @staticmethod
    def _progress_rows(db: sqlite3.Connection, books: list[sqlite3.Row],
                       *, include_detected_pages: bool = False) -> list[dict]:
        if not books:
            return []
        ids = [book["id"] for book in books]
        placeholders = ",".join("?" for _ in ids)
        stages = {
            (row["book_id"], row["stage"]): dict(row)
            for row in db.execute(
                f"SELECT * FROM book_stages WHERE book_id IN ({placeholders})", ids
            )
        }
        result = []
        for book in books:
            selected = json.loads(book["selected_sequence"])
            observed_tags = {str(tag).casefold() for tag in json.loads(book["metadata_tags"] or "[]")}
            item = {key: book[key] for key in (
                "id", "source_path", "state", "attempts", "current_stage",
                "last_error", "started_at", "completed_at", "duration_seconds", "updated_at",
                "auto_detect", "detected_methods", "detected_pages", "detection_checked_at",
                "detection_duration_seconds", "detection_page_count",
                "archive_page_count", "series_path", "pages_changed",
            )}
            item["detected_methods"] = json.loads(item["detected_methods"]) if item["detected_methods"] else None
            detected_pages = json.loads(item["detected_pages"]) if item["detected_pages"] else None
            item["detected_page_counts"] = (
                {method: len(names) for method, names in detected_pages.items()}
                if detected_pages is not None else None
            )
            item["detected_pages"] = detected_pages if include_detected_pages else None
            item["selected_sequence"] = selected
            item["stages"] = [
                {
                    "stage": stage,
                    "recorded_tag": f"{METHOD_TAG_PREFIX}{stage}" in observed_tags,
                    "state": stages.get((book["id"], stage), {}).get(
                        "state", "pending" if stage in selected else "not_selected"
                    ),
                    "applied_at": stages.get((book["id"], stage), {}).get("applied_at"),
                    "started_at": stages.get((book["id"], stage), {}).get("started_at"),
                    "passed_at": stages.get((book["id"], stage), {}).get("passed_at"),
                    "duration_seconds": stages.get((book["id"], stage), {}).get("duration_seconds"),
                    "last_error": stages.get((book["id"], stage), {}).get("last_error"),
                }
                for stage in DEFAULT_SEQUENCE
            ]
            item["finalization"] = [
                dict(row) for row in db.execute(
                    """SELECT phase,state,started_at,completed_at,duration_seconds,last_error
                       FROM book_phases WHERE book_id=? ORDER BY rowid""",
                    (book["id"],),
                ).fetchall()
            ]
            result.append(item)
        return result

    def book_progress(self, source_path: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM books WHERE source_path=? COLLATE NOCASE", (os.path.abspath(source_path),)
            ).fetchone()
            return self._progress_rows(db, [row], include_detected_pages=True)[0] if row else None

    def snapshot(self, event_limit: int = 100) -> dict:
        with self.connect() as db:
            reset = self._statistics_baseline(db)
            reset_at = reset["at"] if reset else None
            scan = db.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 1").fetchone()
            counts = {row["state"]: row["count"] for row in db.execute("SELECT state,COUNT(*) AS count FROM books GROUP BY state")}
            if reset:
                # Outcome states count transitions logged after the reset
                # boundary. Active states always count the real queue.
                since = {row["state"]: row["count"] for row in db.execute(
                    "SELECT state, COUNT(*) AS count FROM outcome_log WHERE id > ? GROUP BY state",
                    (reset["outcome_id"],))}
                for state in OUTCOME_STATES:
                    counts[state] = since.get(state, 0)
            scan_after_reset = scan is not None and (reset is None or scan["id"] > reset["scan_id"])
            current = db.execute("SELECT source_path,current_stage FROM books WHERE state='processing' ORDER BY started_at LIMIT 1").fetchone()
            recent = db.execute(
                """SELECT * FROM books WHERE state IN ('processing','completed','failed','quarantined')
                   OR (state='skipped' AND detection_checked_at IS NOT NULL)
                   ORDER BY CASE state WHEN 'processing' THEN 0 ELSE 1 END,
                            updated_at DESC, id DESC LIMIT 12"""
            ).fetchall()
            events = [dict(row) for row in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (event_limit,)).fetchall()]
            run = self._run_summary(db, counts_queued=counts.get("queued", 0))
            return {
                "allowed_roots": list(DEFAULT_ROOTS),
                "scan": dict(scan) if scan else None,
                "queue_status": self.queue_control(),
                "known_types_only": self.known_types_only(),
                "batch_schedule": {
                    "enabled": self.schedule_enabled(),
                    "auto_resume": self.scheduled_autostart(),
                    "root": SCHEDULE_ROOT,
                    "timezone": "America/Denver",
                    "windows": "Every day 00:00–05:00; Monday–Friday 09:00–17:00",
                    **processing_window_status(),
                },
                "counts": {name: counts.get(name, 0) for name in ("discovered", "eligible", "queued", "held", "processing", "completed", "failed", "quarantined", "skipped")},
                "stats_reset_at": reset_at,
                "scan_totals": {
                    "found": scan["total_found"] if scan_after_reset else 0,
                    "scanned": scan["scanned_count"] if scan_after_reset else 0,
                    "eligible": scan["eligible_count"] if scan_after_reset else 0,
                },
                "current_file": (
                    current["source_path"] if current else
                    scan["current_path"] if scan and scan["status"] in {"running", "paused"} else None
                ),
                "current_stage": current["current_stage"] if current else None,
                "recent_books": self._progress_rows(db, recent),
                "events": list(reversed(events)),
                "run": run,
                "pause_reason": self._pause_reason(db),
            }

    @staticmethod
    def _run_summary(db: sqlite3.Connection, counts_queued: int) -> dict | None:
        """Outcomes since the queue last started, for the GUI's progress bar.

        ``outcome_log`` logs each book entering an outcome state, so a book
        that completes twice in one run counts twice; ``total`` is that done
        count plus what is still queued.
        """
        row = db.execute("SELECT value FROM controls WHERE name='run_baseline'").fetchone()
        if row is None:
            return None
        baseline = json.loads(row["value"])
        outcomes = {state: 0 for state in OUTCOME_STATES}
        for item in db.execute(
            "SELECT state, COUNT(*) AS n FROM outcome_log WHERE id > ? GROUP BY state",
            (baseline["outcome_id"],),
        ):
            outcomes[item["state"]] = item["n"]
        pages = db.execute(
            """SELECT COALESCE(SUM(b.pages_changed), 0) AS changed,
                      COUNT(b.pages_changed) AS measured
               FROM books b
               WHERE b.state='completed' AND b.id IN (
                   SELECT book_id FROM outcome_log WHERE id > ? AND state='completed')""",
            (baseline["outcome_id"],),
        ).fetchone()
        done = sum(outcomes.values())
        return {
            "started_at": baseline["at"],
            "outcomes": outcomes,
            "done": done,
            "total": done + counts_queued,
            "pages_changed": pages["changed"],
            "books_measured": pages["measured"],
        }

    # Event types that make the worker pause the queue on its own.
    AUTO_PAUSE_EVENTS = ("backup_failure", "sync_failure", "single_book_error", "job_failed", "scan_error")

    @classmethod
    def _pause_reason(cls, db: sqlite3.Connection) -> dict | None:
        """Why the queue last paused, when the worker (not a person) paused it."""
        paused = db.execute(
            "SELECT id, created_at FROM events WHERE event_type IN ('queue_paused','queue_stopped') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if paused is None:
            return None
        resumed = db.execute(
            "SELECT 1 FROM events WHERE event_type='queue_running' AND id > ? LIMIT 1", (paused["id"],)
        ).fetchone()
        if resumed is not None:
            return None
        placeholders = ",".join("?" for _ in cls.AUTO_PAUSE_EVENTS)
        # Only a failure logged just before the pause, within the same run.
        cause = db.execute(
            f"""SELECT event_type, message, created_at FROM events
                WHERE id < ? AND id > COALESCE(
                    (SELECT MAX(id) FROM events WHERE event_type='queue_running' AND id < ?), 0)
                  AND event_type IN ({placeholders})
                ORDER BY id DESC LIMIT 1""",
            (paused["id"], paused["id"], *cls.AUTO_PAUSE_EVENTS),
        ).fetchone()
        if cause is None:
            return None
        gap = (datetime.fromisoformat(paused["created_at"]) - datetime.fromisoformat(cause["created_at"])).total_seconds()
        if gap > 5:
            return None
        return {"event_type": cause["event_type"], "message": cause["message"], "at": paused["created_at"]}


class LibraryBacklog:
    def __init__(self, store: BacklogStore, processor: Callable,
                 sync_callback: Callable[[], object] | None = None,
                 backup_callback: Callable[[dict | None, dict | None], object] | None = None,
                 require_backup_offload: bool = False,
                 prepare_callback: Callable[[dict], object] | None = None,
                 require_source_registration: bool = False,
                 detector: Callable[[str, dict], dict] | None = None,
                 cancel_callback: Callable[[dict], bool | None] | None = None):
        self.store = store
        self.processor = processor
        self.sync_callback = sync_callback
        self.backup_callback = backup_callback
        self.require_backup_offload = require_backup_offload
        self.prepare_callback = prepare_callback
        self.require_source_registration = require_source_registration
        self.detector = detector
        self.cancel_callback = cancel_callback
        self._scan_threads: dict[int, threading.Thread] = {}
        self._queue_thread: threading.Thread | None = None
        self._single_book_id: int | None = None
        self._thread_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_book_id: int | None = None

    def prune_missing_books(self, **options) -> dict:
        """Preview/apply missing records only after crawl and queue workers settle."""
        from backlog_prune import prune_missing_books
        with self._thread_lock:
            if (any(thread.is_alive() for thread in self._scan_threads.values())
                    or (self._queue_thread is not None and self._queue_thread.is_alive())):
                raise ValueError("Pause the crawl and queue, then wait for active work to finish")
            return prune_missing_books(self.store, **options)

    @staticmethod
    def validate_root(root: str, allowed_roots: Iterable[str] = DEFAULT_ROOTS) -> str:
        candidate = os.path.normcase(os.path.abspath(root))
        permitted = {os.path.normcase(os.path.abspath(item)) for item in allowed_roots}
        if candidate not in permitted:
            raise ValueError(f"Library root must be one of: {', '.join(allowed_roots)}")
        if not os.path.isdir(root):
            detail = ""
            if os.name == "nt" and os.path.splitdrive(root)[0]:
                detail = (
                    " Mapped drives are visible only in the Windows logon session that launched "
                    "Camelia; reconnect the drive there and restart Camelia."
                )
            raise ValueError(f"Library root is not available: {root}.{detail}")
        return os.path.abspath(root)

    def start_scan(self, root: str, *, validate=True) -> int:
        root = self.validate_root(root) if validate else os.path.abspath(root)
        scan_id = self.store.start_scan(root)
        with self._thread_lock:
            thread = self._scan_threads.get(scan_id)
            if not thread or not thread.is_alive():
                thread = threading.Thread(target=self._crawl_guarded, args=(scan_id, root), daemon=True, name=f"library-scan-{scan_id}")
                self._scan_threads[scan_id] = thread
                try:
                    thread.start()
                except Exception as exc:
                    self._scan_threads.pop(scan_id, None)
                    message = f"Crawl worker could not start for {root}: {type(exc).__name__}: {exc}"
                    LOGGER.exception(message)
                    self.store.set_scan_status(scan_id, "failed", message)
                    raise RuntimeError(message) from exc
        return scan_id

    def pause_scan(self, scan_id: int) -> None:
        self.store.set_scan_status(scan_id, "paused", "Crawl paused at a directory checkpoint")

    def stop_scan(self, scan_id: int) -> None:
        self.store.set_scan_status(scan_id, "stopped", "Crawl stopped; completed directory checkpoints were retained")

    def _crawl_guarded(self, scan_id: int, root: str) -> None:
        """Persist and log exceptions that escape the background worker."""
        try:
            self._crawl(scan_id, root)
        except Exception as exc:
            message = f"Crawl failed for {root}: {type(exc).__name__}: {exc}"
            LOGGER.exception(message)
            try:
                self.store.set_scan_status(scan_id, "failed", message)
            except Exception:
                LOGGER.exception("Could not persist failure state for crawl %s", scan_id)

    def _crawl(self, scan_id: int, root: str) -> None:
        while self.store.scan_status(scan_id) == "running":
            directory = self.store.claim_directory(scan_id)
            if directory is None:
                self.store.set_scan_status(scan_id, "completed", f"Crawl completed: {root}")
                return
            if excluded_library_path(directory, root, directory=True):
                self.store.record_schedule_event("scan_excluded", f"Excluded library history directory: {directory}")
                self.store.finish_directory(scan_id, directory, [])
                continue
            children: list[str] = []
            error = None
            try:
                with os.scandir(directory) as entries:
                    ordered = sorted(entries, key=lambda entry: entry.name.casefold())
                for entry in ordered:
                    if self.store.scan_status(scan_id) != "running":
                        # Revisit the whole small directory on resume. Unchanged
                        # file fingerprints prevent duplicate ZIP reads.
                        self.store.finish_directory(scan_id, directory, [], error="interrupted")
                        with self.store.connect() as db:
                            db.execute("UPDATE scan_directories SET status='pending', error=NULL WHERE scan_id=? AND path=?", (scan_id, directory))
                        return
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if excluded_library_path(entry.path, root, directory=True):
                                self.store.record_schedule_event("scan_excluded", f"Excluded library history directory: {entry.path}")
                            else:
                                children.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and entry.name.casefold().endswith(".cbz"):
                            self.store.record_archive(scan_id, root, entry.path, entry.stat(follow_symlinks=False), inspect_cbz_eligibility)
                    except RegistrationRefused as exc:
                        LOGGER.warning("Archive registration refused: %s: %s", entry.path, exc)
                        with self.store.connect() as db:
                            self.store._event(db, "scan_refused", f"Archive registration refused: {entry.path}: {exc}", scan_id=scan_id)
                            self.store._increment_scan(db, scan_id, "refused")
                    except OSError as exc:
                        LOGGER.warning("Could not inspect %s: %s", entry.path, exc)
                        with self.store.connect() as db:
                            self.store._event(db, "scan_error", f"Could not inspect {entry.path}: {exc}", scan_id=scan_id)
            except OSError as exc:
                error = f"{type(exc).__name__}: {exc}"
            self.store.finish_directory(scan_id, directory, children, error=error)

    def resume_queue(self, retry_failed=True) -> int:
        """Resume normal continuous processing, optionally retrying failed records."""
        return self._start_queue(retry_failed=retry_failed)

    def run_one_book(self, book_id: int) -> None:
        """Run one already-queued identity through the ordinary pipeline, then pause.

        This never releases held records or retries failed work. The ID filter
        and worker claim budget both remain in force if the book is skipped,
        disappears, or is held after the request but before the worker claims it.
        """
        if type(book_id) is not int or book_id <= 0:
            raise ValueError("Choose one positive integer book_id")
        self._start_queue(retry_failed=False, book_id=book_id)

    def single_book_id(self) -> int | None:
        """Expose the bounded worker while the normal queue remains paused."""
        with self._thread_lock:
            return self._single_book_id

    def _start_queue(self, retry_failed: bool, book_id: int | None = None) -> int:
        # Serialize launch decisions, including the paused-thread shutdown gap.
        with self._thread_lock:
            return self._start_queue_locked(retry_failed, book_id)

    def _start_queue_locked(self, retry_failed: bool, book_id: int | None) -> int:
        # A normal Resume must not temporarily unpause a bounded run or retry
        # unrelated failures while its book is still in preflight/processing.
        if book_id is None and self._single_book_id is not None:
            raise ValueError("Wait for the single-book run to finish before resuming the queue")
        if book_id is not None:
            if (self.store.queue_control() == "running"
                    or (self._queue_thread and self._queue_thread.is_alive())
                    or self.store.processing_book() is not None):
                raise ValueError("Pause the queue and wait for its current worker to finish")
            if self.store.schedule_enabled():
                raise ValueError("Disable the batch schedule before running one book")
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
                if row is None or row["state"] != "queued" or row["attempts"] > row["max_retries"]:
                    raise ValueError("The selected book is not queued and claimable")
                if _retired_book(row):
                    raise ValueError("Retired Tower replica jobs cannot be processed")
                if (os.path.normcase(os.path.abspath(row["root_path"])) != os.path.normcase(os.path.abspath(SCHEDULE_ROOT))
                        or excluded_library_path(row["source_path"], SCHEDULE_ROOT)):
                    raise ValueError(f"Choose a queued book inside the active library {SCHEDULE_ROOT}")
                if db.execute("SELECT COUNT(*) FROM books WHERE source_key=?", (row["source_key"],)).fetchone()[0] != 1:
                    raise ValueError("The selected book has an ambiguous source identity")
        if self.store.known_types_only() and self.detector is None:
            raise ValueError("Known-types-only queue mode requires a censorship detector")
        if self.require_backup_offload and self.backup_callback is None:
            raise ValueError("Backlog processing requires verified F: backup offload configuration")
        if (self.require_source_registration and self.prepare_callback is None
                and self.store.has_queued_root(SCHEDULE_ROOT, retry_failed)):
            raise ValueError("X:\\comix jobs require ComicAutomation source registration preflight")
        if self.sync_callback is None and self.store.has_queued_root(SCHEDULE_ROOT, retry_failed):
            raise ValueError("X:\\comix jobs require ComicAutomation database handoff configuration")
        if self.store.schedule_enabled() and self.sync_callback is None:
            raise ValueError("Scheduled X:\\comix processing requires ComicAutomation database handoff")
        scheduled = self.store.schedule_enabled()
        for root in self.store.pending_roots(
            include_failed=retry_failed,
            root_path=SCHEDULE_ROOT if scheduled else None,
            exclude_root=SCHEDULE_ROOT if self.sync_callback is None else None,
        ):
            if not os.path.isdir(root):
                raise ValueError(self._unavailable_root_message(root))
        retried = self.store.retry_failed() if retry_failed else 0
        if self.store.schedule_enabled():
            self.store.control_scheduled_autostart(True)
        self.store.control_queue("paused" if book_id is not None else "running")
        if book_id is not None:
            self.store.control_scheduled_autostart(False)
        if not self._queue_thread or not self._queue_thread.is_alive():
            try:
                self._single_book_id = book_id
                self._queue_thread = threading.Thread(
                    target=self._process_queue, kwargs={"book_id": book_id} if book_id is not None else {},
                    daemon=True, name="library-backlog")
                self._queue_thread.start()
            except Exception:
                self._queue_thread = None
                self._single_book_id = None
                self.pause_queue()
                raise
        return retried

    @staticmethod
    def _unavailable_root_message(root: str) -> str:
        return (
            f"Library root is unavailable to Camelia: {root}. If this is a mapped drive, "
            "reconnect it in the Windows session that started Camelia, then resume the queue."
        )

    def _handle_source_access_error(self, job: dict, error: OSError, context: str) -> bool:
        """Return True when the queue must pause, False for one missing book."""
        root = job["root_path"]
        if isinstance(error, FileNotFoundError) and os.path.isdir(root):
            self.store.skip_job(
                job["id"],
                f"{context}: source was removed from the library; skipped without retry",
            )
            return False
        reason = (
            self._unavailable_root_message(root) if not os.path.isdir(root)
            else f"{context}: {error}"
        )
        self.store.defer_job(job["id"], reason)
        self.pause_queue()
        return True

    def cancel_current_book(self) -> dict:
        """Request safe cancellation of the currently claimed book."""
        job = self.store.processing_book()
        if job is None:
            raise ValueError("No book is currently processing")
        book_id = job["id"]
        with self._cancel_lock:
            if self._cancel_book_id == book_id:
                return job
            self._cancel_book_id = book_id
        try:
            if self.cancel_callback is not None and self.cancel_callback(job) is False:
                raise ValueError(
                    "The current book is already installing its rebuilt archive and can no longer be safely cancelled"
                )
            self.store.record_event(
                "job_cancel_requested", f"Cancellation requested: {job['source_path']}"
            )
            return job
        except Exception:
            with self._cancel_lock:
                if self._cancel_book_id == book_id:
                    self._cancel_book_id = None
            raise

    def _cancel_requested(self, book_id: int) -> bool:
        with self._cancel_lock:
            return self._cancel_book_id == book_id

    def _finish_cancellation(self, job: dict) -> bool:
        with self._cancel_lock:
            if self._cancel_book_id != job["id"]:
                return False
            self._cancel_book_id = None
        self.store.cancel_job(
            job["id"], "Cancelled by user; original archive left unchanged and book skipped",
        )
        return True

    def _skip_if_source_removed(self, job: dict, context: str) -> bool:
        if os.path.isdir(job["root_path"]) and not os.path.isfile(job["source_path"]):
            self.store.skip_job(
                job["id"],
                f"{context}: source was removed from the library; skipped without retry",
            )
            return True
        return False

    def _available_issue_destination(self, job: dict) -> str:
        preferred = processing_issue_destination(job["source_path"], job["root_path"])
        if (not os.path.exists(_filesystem_path(preferred))
                and not self.store.source_path_known(preferred)):
            return preferred
        stem, extension = os.path.splitext(preferred)
        candidate = f"{stem} (issue {job['id']}){extension}"
        sequence = 2
        while (os.path.exists(_filesystem_path(candidate))
               or self.store.source_path_known(candidate)):
            candidate = f"{stem} (issue {job['id']}-{sequence}){extension}"
            sequence += 1
        return candidate

    def quarantine_job(self, job: dict, error: str) -> str:
        """Move one bad CBZ aside and preserve its exact failure in the backlog."""
        source = os.path.abspath(job["source_path"])
        destination = self._available_issue_destination(job)
        os.makedirs(_filesystem_path(os.path.dirname(destination)), exist_ok=True)
        os.rename(_filesystem_path(source), _filesystem_path(destination))
        try:
            issue_stat = os.stat(_filesystem_path(destination))
            self.store.quarantine_job(job["id"], source, destination, error, issue_stat)
        except Exception:
            try:
                if (os.path.exists(_filesystem_path(destination))
                        and not os.path.exists(_filesystem_path(source))):
                    os.rename(_filesystem_path(destination), _filesystem_path(source))
            except Exception:
                LOGGER.critical(
                    "Could not restore %s after quarantine state update failed", source,
                    exc_info=True,
                )
            raise
        return destination

    def _quarantine_failed_job(self, job: dict, error: str) -> bool:
        """Return True after quarantine, or pause safely if the move cannot complete."""
        try:
            destination = self.quarantine_job(job, error)
            LOGGER.error("Quarantined failed backlog book %s at %s: %s",
                         job["source_path"], destination, error)
            return True
        except Exception as quarantine_error:
            combined = (
                f"{error}; could not move book to {PROCESSING_ISSUES_DIRECTORY}: "
                f"{type(quarantine_error).__name__}: {quarantine_error}"
            )
            LOGGER.exception("Could not quarantine failed backlog book %s", job["source_path"])
            try:
                self.store.fail_job(job["id"], combined)
            finally:
                self.pause_queue()
            return False

    def set_batch_schedule(self, enabled: bool) -> None:
        """Opt-in scheduled processing; disabling never frees a running job."""
        if enabled and self.require_backup_offload and self.backup_callback is None:
            raise ValueError("Configure verified F: backup offload before enabling batches")
        if enabled and self.require_source_registration and self.prepare_callback is None:
            raise ValueError("Configure ComicAutomation source registration before enabling batches")
        if enabled and self.sync_callback is None:
            raise ValueError("Configure ComicAutomation database handoff before enabling X:\\comix batches")
        self.store.control_schedule(enabled)
        if enabled:
            self.resume_queue(retry_failed=False)
        else:
            self.pause_queue()

    def pause_queue(self) -> None:
        self.store.control_scheduled_autostart(False)
        self.store.control_queue("paused")

    def stop_queue(self) -> None:
        self.store.control_scheduled_autostart(False)
        self.store.control_queue("stopped")

    def _process_queue(self, book_id: int | None = None) -> None:
        """Keep the single-book budget across every ordinary pipeline outcome."""
        try:
            self._process_queue_body(book_id)
        except Exception as exc:
            if book_id is None:
                raise
            LOGGER.exception("Single-book worker failed for %s", book_id)
            self.store.record_schedule_event("single_book_error", f"Book {book_id}: {type(exc).__name__}: {exc}")
        finally:
            if book_id is not None:
                try:
                    self.pause_queue()
                finally:
                    with self._thread_lock:
                        self._single_book_id = None

    def _process_queue_body(self, selected_book_id: int | None = None) -> None:
        if self.backup_callback is not None:
            try:
                self.backup_callback(None, None)
            except Exception as exc:
                self.store.record_schedule_event("backup_failure", f"Pending original backup offload failed: {exc}")
                self.pause_queue()
                return
        if self.sync_callback is not None:
            try:
                self.sync_callback()
            except Exception as exc:
                self.store.record_schedule_event("sync_failure", f"ComicAutomation handoff failed before processing: {exc}")
                self.pause_queue()
                return
        waiting_for_window = False
        claimed_once = False
        while True:
            control = self.store.queue_control()
            if ((selected_book_id is None and control != "running")
                    or (selected_book_id is not None and control == "stopped")):
                break
            # Count a claim, rather than a successful replacement: clean skips
            # and handled errors must never advance a one-book run to a sibling.
            if selected_book_id is not None and claimed_once:
                return
            scheduled = self.store.schedule_enabled()
            if scheduled:
                window = processing_window_status()
                if not window["in_window"]:
                    if not waiting_for_window:
                        self.store.record_schedule_event(
                            "schedule_wait",
                            f"Waiting for next America/Denver window at {window['next_window_at']}",
                        )
                        waiting_for_window = True
                    time.sleep(1)
                    continue
                if waiting_for_window:
                    self.store.record_schedule_event(
                        "schedule_window_open", "Processing window opened",
                    )
                    waiting_for_window = False
            job = self.store.claim_job(
                root_path=SCHEDULE_ROOT if scheduled else None,
                exclude_root=SCHEDULE_ROOT if self.sync_callback is None else None,
                **({"book_id": selected_book_id} if selected_book_id is not None else {}),
            )
            if job is None:
                if selected_book_id is not None:
                    return
                # Stay alive while a crawl is still discovering work. This
                # also lets a running queue consume books added by a later
                # scan without another manual resume click.
                time.sleep(0.5)
                continue
            claimed_once = True
            book_id = job["id"]
            book_started = time.perf_counter()
            sequence = json.loads(job["selected_sequence"])
            if self._finish_cancellation(job):
                continue
            if excluded_library_path(job["source_path"], job["root_path"]):
                self.store.skip_job(book_id, "Refused sync/version-history path outside the active library")
                continue
            try:
                current = os.stat(job["source_path"])
                if (current.st_size, current.st_mtime_ns) != (job["file_size"], job["mtime_ns"]):
                    raise RuntimeError("Source changed since discovery; recrawl or review an interrupted replacement before retrying")
            except OSError as exc:
                if self._handle_source_access_error(job, exc, "Source preflight failed"):
                    return
                continue
            except RuntimeError as exc:
                self.store.fail_job(book_id, f"Source preflight failed: {exc}")
                self.pause_queue()
                return
            if self._finish_cancellation(job):
                continue
            if job.get("archive_page_count") == 0:
                self.store.skip_job(
                    book_id,
                    "Archive contains no supported image pages; left unchanged for review",
                )
                continue
            if self.store.known_types_only() and job["auto_detect"]:
                try:
                    if job["detected_methods"] is None:
                        self.store.mark_detection_started(book_id)
                        detection_started = time.perf_counter()
                        detection = normalize_detection_result(
                            self.detector(job["source_path"], job)
                        )
                        current = os.stat(job["source_path"])
                        if (current.st_size, current.st_mtime_ns) != (job["file_size"], job["mtime_ns"]):
                            raise RuntimeError("Source changed during censorship check")
                        self.store.save_detection(
                            book_id, detection, time.perf_counter() - detection_started
                        )
                        detected_methods = detection["detected_methods"]
                        job["detected_methods"] = json.dumps(detected_methods)
                        job["detected_pages"] = json.dumps(detection["pages_by_method"])
                    else:
                        detection = normalize_detection_result({
                            "page_count": job["detection_page_count"],
                            "pages_by_method": json.loads(job["detected_pages"]),
                            "detected_methods": json.loads(job["detected_methods"]),
                        })
                        detected_methods = detection["detected_methods"]
                        job["detected_methods"] = json.dumps(detected_methods)
                        job["detected_pages"] = json.dumps(detection["pages_by_method"])
                    if self._cancel_requested(book_id):
                        raise RuntimeError("Cancellation requested")
                    sequence = self.store.select_detected_methods(book_id, detected_methods)
                    if not sequence:
                        self.store.skip_job(
                            book_id,
                            "No queued censorship type was detected; archive left unchanged for review",
                        )
                        continue
                    if set(BAR_METHODS).intersection(sequence):
                        # The whole book waits, not only its B&W pages, so the
                        # later B&W rework finds it by this reason with nothing
                        # half-applied and recorded as done.
                        bw_pages = grayscale_bar_pages(job["source_path"], detection["pages_by_method"])
                        if bw_pages:
                            self.store.skip_job(
                                book_id, f"{BW_BAR_SETASIDE_REASON} ({len(bw_pages)} page(s))"
                            )
                            continue
                except Exception as exc:
                    if self._finish_cancellation(job):
                        continue
                    if self._skip_if_source_removed(job, "Source disappeared during censorship check"):
                        continue
                    LOGGER.exception("Censorship check failed for %s", job["source_path"])
                    error = f"Censorship check failed: {type(exc).__name__}: {exc}"
                    if not self._quarantine_failed_job(job, error):
                        return
                    continue
            excluded_tag = bar_excluded_style_tag(job.get("metadata_tags"))
            if excluded_tag and set(BAR_METHODS).intersection(sequence):
                # The bar segmentation models were trained on drawn Japanese
                # pages; on 3D renders and AI images they repaint clothing,
                # faces and shadows. Drop the bar passes for tagged books and
                # skip the book if nothing else is left to run.
                remaining = [method for method in sequence if method not in BAR_METHODS]
                if not remaining:
                    self.store.skip_job(
                        book_id,
                        f"Bar methods skipped: tagged '{excluded_tag}' (3D/AI art); left unchanged",
                    )
                    continue
                sequence = remaining
            if self._finish_cancellation(job):
                continue
            if self.backup_callback is not None:
                try:
                    self.backup_callback(job, None)
                except Exception as exc:
                    self.store.fail_job(book_id, f"Backup preflight failed: {exc}")
                    self.pause_queue()
                    return
            if self._finish_cancellation(job):
                continue
            if self.prepare_callback is not None and job["root_path"].casefold() == SCHEDULE_ROOT.casefold():
                try:
                    self.prepare_callback(job)
                except SourcePreparationRefused as exc:
                    self.store.fail_job(book_id, f"ComicAutomation source registration refused: {exc}")
                    continue
                except Exception as exc:
                    self.store.fail_job(book_id, f"ComicAutomation source registration failed: {exc}")
                    self.pause_queue()
                    return
            if self._finish_cancellation(job):
                continue
            try:
                current = os.stat(job["source_path"])
                if (current.st_size, current.st_mtime_ns) != (job["file_size"], job["mtime_ns"]):
                    raise RuntimeError("Source changed since discovery; recrawl or review an interrupted replacement before retrying")
            except OSError as exc:
                if self._handle_source_access_error(job, exc, "Source changed during preflight"):
                    return
                continue
            except RuntimeError as exc:
                self.store.fail_job(book_id, f"Source changed during preflight: {exc}")
                self.pause_queue()
                return
            try:
                for index, stage in enumerate(sequence, start=1):
                    self.store.update_stage(book_id, stage, "stage_pending", f"Stage {index}/{len(sequence)} queued: {stage}")
                result = self.processor(job["source_path"], sequence, job)
                if self._cancel_requested(book_id):
                    raise RuntimeError("Cancellation requested")
                output_path = result["path"] if isinstance(result, dict) else str(result)
                inspection = inspect_cbz_eligibility(output_path)
                if not inspection["already_processed"]:
                    raise RuntimeError("Processed archive is missing the uncensored metadata marker")
                if not set(sequence).issubset(inspection["applied_methods"]):
                    raise RuntimeError("Processed archive is missing one or more completed method tags")
                self.store.finish_job(
                    book_id, output_path, time.perf_counter() - book_started,
                    pages_changed=result.get("pages_changed") if isinstance(result, dict) else None,
                )
            except Exception as exc:  # worker boundary: persist every failure
                if self._finish_cancellation(job):
                    continue
                if self._skip_if_source_removed(job, "Source disappeared during processing"):
                    continue
                if getattr(exc, "hold_for_review", False):
                    # The change guard refused the rebuilt archive before
                    # install. The original is intact and in place, so this is
                    # a review item, not a failure to retry or quarantine.
                    self.store.skip_job(book_id, str(exc))
                    continue
                LOGGER.exception("Backlog job failed for %s", job["source_path"])
                if not self._quarantine_failed_job(job, f"{type(exc).__name__}: {exc}"):
                    return
            else:
                if self.backup_callback is not None:
                    try:
                        self.backup_callback(job, result if isinstance(result, dict) else None)
                    except Exception as exc:
                        self.store.record_schedule_event(
                            "backup_failure", f"Original remains on C: after {output_path}: {exc}"
                        )
                        self.pause_queue()
                        return
                if self.sync_callback is not None:
                    try:
                        self.sync_callback()
                    except Exception as exc:
                        self.store.record_schedule_event(
                            "sync_failure", f"ComicAutomation handoff failed after {output_path}: {exc}"
                        )
                        self.pause_queue()
                        return
        # A quick pause/resume can race the old worker's final loop check.
        # Replace it only if the queue was resumed while this thread exited.
        with self._thread_lock:
            if (selected_book_id is None and self._queue_thread is threading.current_thread()
                    and self.store.queue_control() == "running"):
                self._queue_thread = threading.Thread(
                    target=self._process_queue, daemon=True, name="library-backlog"
                )
                self._queue_thread.start()
