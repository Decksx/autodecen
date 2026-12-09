"""Run summary, auto-pause reason and changed-page counting for the GUI."""
from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

import api
from library_backlog import BacklogStore, inspect_cbz_eligibility


class RunProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'comix'
        self.store = BacklogStore(str(Path(self.temp.name) / 'backlog.sqlite3'))
        self.scan = self.store.start_scan(str(self.root))

    def add(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, 'w') as cbz:
            cbz.writestr('001.jpg', b'page')
        self.store.record_archive(self.scan, str(self.root), str(path), path.stat(), inspect_cbz_eligibility)
        return self.store.book_progress(str(path))['id'], path

    def set_state(self, book, state, pages_changed=None):
        with self.store.connect() as db:
            db.execute('UPDATE books SET state=?, pages_changed=? WHERE id=?', (state, pages_changed, book))

    def event(self, kind, message='x', at=None):
        with self.store.connect() as db:
            db.execute('INSERT INTO events(event_type,message,created_at) VALUES(?,?,?)',
                       (kind, message, at or '2026-12-09T17:05:50+00:00'))

    def test_run_counts_outcomes_since_the_queue_started(self):
        books = [self.add(f'{n}.cbz')[0] for n in 'abcd']
        self.set_state(books[0], 'completed', 3)  # before the run: not counted
        for book in books[1:]:
            self.set_state(book, 'queued')
        self.assertIsNone(self.store.snapshot()['run'])

        self.store.control_queue('running')
        self.set_state(books[1], 'completed', 5)
        self.set_state(books[2], 'skipped')
        self.store.control_queue('running')  # already running: same run
        run = self.store.snapshot()['run']
        self.assertEqual(run['done'], 2)
        self.assertEqual(run['total'], 3)  # 2 done + 1 still queued
        self.assertEqual(run['outcomes']['completed'], 1)
        self.assertEqual(run['outcomes']['skipped'], 1)
        self.assertEqual(run['pages_changed'], 5)
        self.assertEqual(run['books_measured'], 1)

        self.store.control_queue('paused')
        self.store.control_queue('running')  # a new start begins a new run
        run = self.store.snapshot()['run']
        self.assertEqual((run['done'], run['total'], run['pages_changed']), (0, 1, 0))

    def test_pause_reason_only_for_a_failure_right_before_the_pause(self):
        self.store.control_queue('running')
        self.store.control_queue('paused')
        self.assertIsNone(self.store.snapshot()['pause_reason'])  # a person paused it

        self.store.control_queue('running')
        self.event('backup_failure', 'Original remains on C:', '2026-12-09T17:05:50+00:00')
        self.event('queue_paused', 'Processing queue paused', '2026-12-09T17:05:51+00:00')
        reason = self.store.snapshot()['pause_reason']
        self.assertEqual(reason['event_type'], 'backup_failure')
        self.assertEqual(reason['message'], 'Original remains on C:')

        self.store.control_queue('running')
        self.assertIsNone(self.store.snapshot()['pause_reason'])  # resumed since

        self.event('job_failed', 'old', '2026-12-09T17:00:00+00:00')
        self.event('queue_paused', 'Processing queue paused', '2026-12-09T17:10:00+00:00')
        self.assertIsNone(self.store.snapshot()['pause_reason'])  # too long before

    def test_finish_job_stores_pages_changed(self):
        book, path = self.add('a.cbz')
        with self.store.connect() as db:
            db.execute("UPDATE books SET state='processing', selected_sequence='[]' WHERE id=?", (book,))
        self.store.finish_job(book, str(path), 1.0, pages_changed=7)
        self.assertEqual(self.store.book_progress(str(path))['pages_changed'], 7)


def jpeg(image, quality):
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=quality)
    return buffer.getvalue()


class ChangedPageTests(unittest.TestCase):
    def test_only_edited_pages_count_not_reencoding_noise(self):
        page = Image.new('RGB', (200, 300), 'white')
        ImageDraw.Draw(page).ellipse((20, 20, 180, 280), fill=(200, 120, 90))
        edited = page.copy()
        ImageDraw.Draw(edited).rectangle((60, 100, 140, 140), fill='black')
        with tempfile.TemporaryDirectory() as directory:
            source, rebuilt = Path(directory) / 's.cbz', Path(directory) / 'r.cbz'
            with zipfile.ZipFile(source, 'w') as cbz:
                for name in ('1.jpg', '2.jpg', '3.jpg', '4.jpg'):
                    cbz.writestr(name, jpeg(page, 90))
            with zipfile.ZipFile(rebuilt, 'w') as cbz:
                cbz.writestr('1.jpg', jpeg(page, 90))     # byte-identical
                cbz.writestr('2.jpg', jpeg(page, 75))     # re-encoded only
                cbz.writestr('3.jpg', jpeg(edited, 90))   # really edited
                cbz.writestr('4.jpg', jpeg(edited, 90))   # edited but not processed
            results = [{'processed_path': 'x'}, {'processed_path': 'x'}, {'processed_path': 'x'},
                       {'processed_path': None}]
            self.assertEqual(api.count_changed_pages(str(source), str(rebuilt), [0, 1, 2, 3], results), 1)


if __name__ == '__main__':
    unittest.main()
