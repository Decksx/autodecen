"""A page the model hands back unchanged keeps its original bytes in the rebuilt CBZ."""
from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

import api


def jpeg(image):
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=85)
    return buffer.getvalue()


class UnchangedPageTests(unittest.TestCase):
    def test_unchanged_processed_page_is_copied_not_reencoded(self):
        page = Image.new('RGB', (120, 160), 'white')
        ImageDraw.Draw(page).ellipse((10, 10, 110, 150), fill=(180, 90, 60))
        edited = page.copy()
        ImageDraw.Draw(edited).rectangle((40, 60, 80, 90), fill='black')
        originals = [jpeg(page), jpeg(page), jpeg(page)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, rebuilt = root / 'source.cbz', root / 'rebuilt.cbz'
            with zipfile.ZipFile(source, 'w') as cbz:
                for number, data in enumerate(originals, start=1):
                    cbz.writestr(f'{number:03d}.jpg', data)
            # Page 1: the model copied it through byte for byte (no mosaic found).
            unchanged = root / 'out-001.jpg'
            unchanged.write_bytes(originals[0])
            # Page 2: the model really edited it.
            changed = root / 'out-002.png'
            edited.save(changed, 'PNG')
            results = [{'processed_path': str(unchanged)}, {'processed_path': str(changed)},
                       {'processed_path': None}]  # page 3 was not part of the pass

            with mock.patch.object(api, '_encode_processed_page', wraps=api._encode_processed_page) as encode:
                api._copy_archive_with_processed_pages(str(source), str(rebuilt), results, [0, 1, 2])
            # Only the edited page pays for a re-encode.
            self.assertEqual([call.args[0] for call in encode.call_args_list], [str(changed)])

            with zipfile.ZipFile(rebuilt) as cbz:
                stored = [cbz.read(name) for name in ('001.jpg', '002.jpg', '003.jpg')]
            self.assertEqual(stored[0], originals[0])  # no generation loss on the untouched page
            self.assertNotEqual(stored[1], originals[1])
            self.assertEqual(stored[2], originals[2])
            api._verify_rebuilt_archive(str(source), str(rebuilt), [0, 1, 2], results)
            self.assertEqual(api.count_changed_pages(str(source), str(rebuilt), [0, 1, 2], results), 1)


if __name__ == '__main__':
    unittest.main()
