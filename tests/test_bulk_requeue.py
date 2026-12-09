"""Library-wide requeue: preview fixes a population, batches reuse requeue_book."""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from library_backlog import BacklogStore, inspect_cbz_eligibility

TAGGED = ('<?xml version="1.0"?><ComicInfo><Title>Book</Title>'
          '<Tags>uncensored, camelia:black_bars, camelia:white_bars</Tags></ComicInfo>')


class BulkRequeueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'comix'
        self.store = BacklogStore(str(Path(self.temp.name) / 'backlog.sqlite3'))
        self.scan = self.store.start_scan(str(self.root))

    def add(self, name, state, metadata=TAGGED):
        """Crawl a real CBZ, then force the row into the wanted backlog state."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, 'w') as cbz:
            cbz.writestr('001.jpg', b'page')
            if metadata:
                cbz.writestr('ComicInfo.xml', metadata)
        self.store.record_archive(self.scan, str(self.root), str(path), path.stat(), inspect_cbz_eligibility)
        book = self.store.book_progress(str(path))['id']
        with self.store.connect() as db:
            db.execute('UPDATE books SET state=? WHERE id=?', (state, book))
        return book, path

    def row(self, book):
        with self.store.connect() as db:
            return db.execute('SELECT state, selected_sequence, auto_detect FROM books WHERE id=?', (book,)).fetchone()

    def events(self, kind):
        with self.store.connect() as db:
            return db.execute('SELECT COUNT(*) FROM events WHERE event_type=?', (kind,)).fetchone()[0]

    def test_preview_scopes_completed_only_and_all_skips_held_and_processing(self):
        for name, state in (('a.cbz', 'completed'), ('b.cbz', 'completed'), ('c.cbz', 'skipped'),
                            ('d.cbz', 'held'), ('e.cbz', 'processing'), ('f.cbz', 'failed')):
            self.add(name, state)
        self.assertEqual(self.store.bulk_requeue_preview(str(self.root), 'completed')['count'], 2)
        self.assertEqual(self.store.bulk_requeue_preview(str(self.root), 'all')['count'], 4)
        with self.assertRaisesRegex(ValueError, 'Scope'):
            self.store.bulk_requeue_preview(str(self.root), 'everything')
        with self.assertRaisesRegex(ValueError, 'Retired Tower replica'):
            self.store.bulk_requeue_preview(r'Z:\comics\Comix', 'all')

    def test_new_method_queues_without_reprocess_and_recorded_method_needs_it(self):
        book, _ = self.add('a.cbz', 'completed')
        preview = self.store.bulk_requeue_preview(str(self.root), 'completed')
        args = (str(self.root), 'completed')
        result = self.store.bulk_requeue_batch(*args, ['white_bars', 'mosaic'], max_id=preview['max_id'])
        # white_bars is already tagged, so only mosaic is pending.
        self.assertEqual(result['queued'], 1)
        self.assertEqual(json.loads(self.row(book)['selected_sequence']), ['mosaic'])
        self.assertEqual(self.row(book)['auto_detect'], 0)

        with self.store.connect() as db:
            db.execute("UPDATE books SET state='completed' WHERE id=?", (book,))
        refused = self.store.bulk_requeue_batch(*args, ['white_bars'], max_id=preview['max_id'])
        self.assertEqual((refused['queued'], refused['refused']), (0, {'Methods already recorded': 1}))
        self.assertEqual(self.row(book)['state'], 'completed')

        forced = self.store.bulk_requeue_batch(*args, ['white_bars'], True, max_id=preview['max_id'])
        self.assertEqual(forced['queued'], 1)
        self.assertEqual(json.loads(self.row(book)['selected_sequence']), ['white_bars'])

    def test_batches_page_by_id_and_never_pass_the_previewed_population(self):
        books = [self.add(f'{i}.cbz', 'completed')[0] for i in range(5)]
        preview = self.store.bulk_requeue_preview(str(self.root), 'completed')
        late, _ = self.add('late.cbz', 'completed')  # discovered after the preview
        after, seen = 0, 0
        while True:
            batch = self.store.bulk_requeue_batch(str(self.root), 'completed', ['mosaic'],
                                                  after_id=after, max_id=preview['max_id'], limit=2)
            seen += batch['visited']
            after = batch['next_after_id']
            if batch['done']:
                break
        self.assertEqual(seen, 5)
        self.assertTrue(all(self.row(b)['state'] == 'queued' for b in books))
        self.assertEqual(self.row(late)['state'], 'completed')
        # One summary per batch, not one event per book.
        self.assertEqual(self.events('manual_requeue'), 0)
        self.assertEqual(self.events('bulk_requeue'), 3)

    def test_refusals_are_counted_and_the_batch_continues(self):
        missing, path = self.add('gone.cbz', 'completed')
        kept, _ = self.add('kept.cbz', 'completed')
        path.unlink()
        preview = self.store.bulk_requeue_preview(str(self.root), 'completed')
        result = self.store.bulk_requeue_batch(str(self.root), 'completed', ['mosaic'], max_id=preview['max_id'])
        self.assertEqual(result['queued'], 1)
        self.assertEqual(result['refused'], {'File missing': 1})
        self.assertEqual(self.row(missing)['state'], 'completed')
        self.assertEqual(self.row(kept)['state'], 'queued')

    def test_automatic_queues_pending_methods_and_refuses_reprocess(self):
        book, _ = self.add('a.cbz', 'completed')
        preview = self.store.bulk_requeue_preview(str(self.root), 'completed')
        with self.assertRaisesRegex(ValueError, 'Automatic processing cannot force'):
            self.store.bulk_requeue_batch(str(self.root), 'completed', [], True,
                                          automatic=True, max_id=preview['max_id'])
        result = self.store.bulk_requeue_batch(str(self.root), 'completed', [],
                                               automatic=True, max_id=preview['max_id'])
        self.assertEqual(result['queued'], 1)
        self.assertEqual(json.loads(self.row(book)['selected_sequence']), ['transparent_black', 'mosaic'])
        self.assertEqual(self.row(book)['auto_detect'], 1)

    def test_api_previews_then_applies_and_stays_local_only(self):
        import api
        book, _ = self.add('a.cbz', 'completed')
        client = api.app.test_client()
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost:3000'
        with patch.object(api.library_backlog, 'store', self.store), \
                patch.object(api.library_backlog, 'validate_root', lambda root: str(self.root)):
            body = {'root': str(self.root), 'scope': 'completed'}
            preview = client.post('/api/library-backlog/queue/bulk', json=body)
            self.assertEqual((preview.status_code, preview.json['count']), (200, 1))
            self.assertEqual(self.row(book)['state'], 'completed')  # a preview changes nothing
            applied = client.post('/api/library-backlog/queue/bulk', json={
                **body, 'dry_run': False, 'model_types': ['mosaic'], 'max_id': preview.json['max_id']})
            self.assertEqual((applied.status_code, applied.json['queued']), (200, 1))
            self.assertEqual(self.row(book)['state'], 'queued')
            bad = client.post('/api/library-backlog/queue/bulk', json={**body, 'dry_run': False, 'model_types': []})
            self.assertEqual(bad.status_code, 400)
            remote = client.post('/api/library-backlog/queue/bulk', json=body,
                                 environ_overrides={'REMOTE_ADDR': '192.0.2.10'})
            self.assertEqual(remote.status_code, 403)


if __name__ == '__main__':
    unittest.main()
