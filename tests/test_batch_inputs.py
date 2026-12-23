"""A bad task must stop the batch before any provider request."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from scripts import edit, gen


class BatchInputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source.png"
        Image.new("RGB", (4, 4)).save(self.source)

    def check_rejected(self, module, **invalid):
        batch = edit.edit_batch if module is edit else gen.generate_batch
        tasks = [dict(prompt="poster", input=str(self.source), output=str(self.root / name))
                 for name in ("a.png", "b.png")]
        tasks[1].update(invalid)
        with patch.object(module, "_request_once", return_value=httpx.Response(400)) as request:
            results = batch(tasks, "fixture", "https://example.test", "gpt-image-2.6-sunburst",
                            workers=1, max_retries=0)
        request.assert_not_called()
        self.assertEqual([r["index"] for r in results], [0, 1])
        self.assertTrue(all(not r["success"] and "#2" in r["error"] for r in results))

    def test_later_invalid_task_blocks_generation_and_editing(self):
        for module in (gen, edit):
            for invalid in ({"prompt": " "}, {"prompt": 42}, {"aspect_ratio": "99:1"},
                            {"aspect_ratio": []}, {"aspect_ratio": None}):
                with self.subTest(module=module.__name__, invalid=invalid):
                    self.check_rejected(module, **invalid)

    def test_later_invalid_reference_stops_all_edits(self):
        empty = self.root / "empty.png"
        empty.touch()
        broken = self.root / "broken.png"
        broken.write_bytes(b"corrupt")
        for value in ([], None, [str(self.source), ""], str(empty), str(broken), str(self.root),
                      [str(self.source), str(self.root / "missing.png")]):
            with self.subTest(value=value):
                self.check_rejected(edit, input=value)

    def test_another_edit_must_not_replace_a_reference(self):
        reference = self.root / "a.png"
        reference.write_bytes(self.source.read_bytes())
        alias = self.root / "alias.png"
        alias.symlink_to(reference)
        for path in (reference, alias):
            with self.subTest(path=path):
                self.check_rejected(edit, input=str(path))
