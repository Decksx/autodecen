"""Library queue layout: run progress, pause reason, tabs, requeue and folded settings.

Built UI with held API responses; never connects to live Camelia. Build
camelia-ui first. Local runs may set CAMELIA_TEST_BROWSER=chrome.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest

from playwright.sync_api import sync_playwright, expect


def stage(name, state='not_selected', recorded=False):
    return dict(stage=name, recorded_tag=recorded, state=state, applied_at=None, started_at=None,
                passed_at=None, duration_seconds=None, last_error=None)


def book(book_id, path, state, **extra):
    row = dict(id=book_id, source_path=path, state=state, attempts=1, current_stage=None, last_error=None,
               started_at=None, completed_at=None, duration_seconds=None, updated_at='2026-12-09T17:00:00+00:00',
               auto_detect=0, detected_methods=None, detected_pages=None, detected_page_counts=None,
               detection_checked_at=None, detection_duration_seconds=None, detection_page_count=None,
               archive_page_count=20, series_path=None, pages_changed=None, selected_sequence=['mosaic'],
               stages=[stage('black_bars'), stage('transparent_black'), stage('white_bars'), stage('mosaic', 'pending')],
               finalization=[])
    row.update(extra)
    return row


class ConsoleLayoutTests(unittest.TestCase):
    def test_status_tabs_requeue_and_settings(self):
        root = Path(__file__).resolve().parents[2] / 'camelia-ui'
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        with tempfile.TemporaryFile(mode='w+') as log:
            server = subprocess.Popen(['node', '.output/server/index.mjs'], cwd=root,
                env=dict(os.environ, NITRO_HOST='127.0.0.1', NITRO_PORT=str(port)), stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if server.poll() is not None:
                        log.seek(0)
                        self.fail(log.read())
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.1)
                self.check_page(port)
            finally:
                server.terminate()
                server.wait(timeout=10)

    def check_page(self, port):
        posts, page_errors = [], []
        counts = dict.fromkeys(['discovered', 'eligible', 'queued', 'held', 'processing', 'completed',
                                'failed', 'quarantined', 'skipped'], 0)
        counts.update(queued=7, completed=3)
        # Automatic book on its mosaic pass: 7 detected pages of 20.
        current = book(1, 'X:\\comix\\Series\\Running Book.cbz', 'processing', current_stage='mosaic',
                       auto_detect=1, detected_methods=['mosaic'], detected_page_counts={'mosaic': 7},
                       started_at='2026-12-09T17:00:00+00:00',
                       stages=[stage('black_bars'), stage('transparent_black'), stage('white_bars'),
                               stage('mosaic', 'running')])
        finished = book(2, 'X:\\comix\\Series\\Done Book.cbz', 'completed', pages_changed=5,
                        stages=[stage('black_bars'), stage('transparent_black'), stage('white_bars'),
                                stage('mosaic', 'completed')])
        looked_up = book(3, 'X:\\comix\\Other\\Looked Up.cbz', 'queued')
        status = dict(
            allowed_roots=['X:\\comix'], scan=None, queue_status='paused', known_types_only=False,
            counts=counts, current_file=None, current_stage='mosaic', recent_books=[current, finished],
            events=[dict(id=1, event_type='backup_failure', message='Original remains on C: after fixture',
                         created_at='2026-12-09T17:05:50+00:00')],
            batch_schedule={'enabled': False, 'auto_resume': False, 'in_window': False},
            backup_offload_configured=True, comic_automation_handoff_configured=True,
            source_registration_configured=True, single_book_id=None,
            run=dict(started_at='2026-12-09T16:40:00+00:00', done=3, total=10, pages_changed=12,
                     books_measured=1, outcomes=dict(completed=2, skipped=1, failed=0, quarantined=0)),
            pause_reason=dict(event_type='backup_failure', message='Original remains on C: after fixture',
                              at='2026-12-09T17:05:51+00:00'),
        )
        headers = {'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Methods': 'GET,POST,OPTIONS',
                   'Access-Control-Allow-Headers': 'content-type'}

        def respond(route, data, code=200):
            route.fulfill(status=code, content_type='application/json', body=json.dumps(data), headers=headers)

        def api(route):
            request = route.request
            if request.method == 'OPTIONS':
                respond(route, {})
            elif request.url.endswith('/queue/book'):
                posts.append(request.post_data_json)
                respond(route, {'selected_sequence': ['white_bars', 'mosaic']})
            elif '/book-progress?' in request.url:
                respond(route, looked_up)
            elif '/books?' in request.url:
                respond(route, dict(items=[], total=0, counts=counts, limit=50, offset=0))
            else:
                respond(route, status)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=os.environ.get('CAMELIA_TEST_BROWSER') or None, headless=True)
            try:
                page = browser.new_page(viewport={'width': 1200, 'height': 900})
                page.on('pageerror', lambda error: page_errors.append(str(error)))
                page.route('**/api/**', api)
                page.goto(f'http://127.0.0.1:{port}', wait_until='domcontentloaded')

                # Why it stopped and how far the run got, at the top.
                expect(page.get_by_role('alert').filter(has_text='Paused automatically')).to_contain_text(
                    'Original remains on C: after fixture')
                expect(page.get_by_text('Paused by an error', exact=True)).to_be_visible()
                expect(page.get_by_text('3 of 10 books')).to_be_visible()
                expect(page.get_by_role('progressbar')).to_have_attribute('aria-valuenow', '3')
                status_box = page.get_by_test_id('queue-status')
                expect(status_box).to_contain_text('Pages changed 12')
                expect(status_box).to_contain_text('counted in 1 of 2 books')
                expect(status_box).to_contain_text('Mosaic')
                expect(status_box).to_contain_text('on 7 of 20 pages')

                # Tabs: the activity log and recent books are one click away.
                page.get_by_role('tab', name='Activity log').click()
                expect(page.get_by_role('tabpanel').filter(has_text='[backup_failure]')).to_be_visible()
                page.get_by_role('tab', name='Recent books').click()
                expect(page.get_by_text('5 pages changed')).to_be_visible()

                # Settings are folded away until asked for.
                crawl = page.get_by_role('button', name='Start / resume crawl', exact=True)
                expect(crawl).to_be_hidden()
                page.get_by_text('Settings, library crawl and help').click()
                expect(crawl).to_be_visible()

                # One requeue panel handles a single book with the chosen methods.
                panel = page.get_by_test_id('requeue-panel')
                panel.get_by_label('One book').check()
                panel.get_by_placeholder('Full path to a CBZ in the crawled library').fill('X:\\comix\\Other\\Looked Up.cbz')
                panel.get_by_label('Reprocess: run them even where the book already records them').check()
                panel.get_by_role('button', name='Queue this book', exact=True).click()
                expect(panel.get_by_role('status')).to_contain_text('Queued for White bars, Mosaic (reprocess)')
                self.assertEqual(posts, [{'source_path': 'X:\\comix\\Other\\Looked Up.cbz',
                                          'model_types': ['white_bars', 'mosaic'], 'reprocess': True,
                                          'automatic': False}])
                # The queued book opens in Recent books.
                expect(page.get_by_text('Looked up', exact=True)).to_be_visible()
                self.assertEqual(page_errors, [])
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
