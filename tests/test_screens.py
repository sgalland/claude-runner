"""Tests for bin/screens.py: the PNG reader and the changed-screen comparison."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "bin"))
sys.path.insert(0, str(HERE))
import pngtool  # noqa: E402
import screens  # noqa: E402


def pattern(x, y):
    return ((x * 37 + y * 11) & 0xFF, (x * y * 7) & 0xFF, (255 - x * 5 - y) & 0xFF, (x + y * 3) & 0xFF)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_every_row_filter_decodes_exactly(self):
        for bpp in (1, 2, 3, 4):
            path = self.tmp / f"p{bpp}.png"
            path.write_bytes(pngtool.encode(13, 10, lambda x, y: pattern(x, y)[:bpp], bpp, filters=(0, 1, 2, 3, 4)))
            width, height, got_bpp, rows = screens.read_png(path)
            self.assertEqual((width, height, got_bpp), (13, 10, bpp))
            for y, row in enumerate(rows):
                self.assertEqual(row, bytes(v for x in range(13) for v in pattern(x, y)[:bpp]), (bpp, y))

    def test_not_a_png(self):
        (self.tmp / "x.png").write_bytes(b"not an image")
        self.assertIsNone(screens.read_png(self.tmp / "x.png"))


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.before, self.after = self.tmp / "before", self.tmp / "after"
        self.before.mkdir()
        self.after.mkdir()

    def test_same_pixels_different_bytes_is_unchanged(self):
        (self.before / "a.png").write_bytes(pngtool.encode(9, 9, pattern, 4, filters=(0,)))
        (self.after / "a.png").write_bytes(pngtool.encode(9, 9, pattern, 4, filters=(4, 1)))
        self.assertEqual(screens.difference(self.before / "a.png", self.after / "a.png"), 0.0)

    def test_one_pixel_out_of_48(self):
        pngtool.solid(self.before / "a.png", (10, 20, 30))
        pngtool.solid(self.after / "a.png", (10, 20, 30), dot=(3, 2))
        self.assertAlmostEqual(screens.difference(self.before / "a.png", self.after / "a.png"), 1 / 48)

    def test_size_change_is_fully_changed(self):
        pngtool.solid(self.before / "a.png", (1, 2, 3), width=8)
        pngtool.solid(self.after / "a.png", (1, 2, 3), width=9)
        self.assertEqual(screens.difference(self.before / "a.png", self.after / "a.png"), 1.0)

    def test_compare_keeps_only_changes(self):
        pngtool.solid(self.before / "same.png", (1, 1, 1))
        pngtool.solid(self.after / "same.png", (1, 1, 1))
        pngtool.solid(self.before / "changed.png", (1, 1, 1))
        pngtool.solid(self.after / "changed.png", (9, 9, 9))
        pngtool.solid(self.after / "new.png", (5, 5, 5))
        pngtool.solid(self.before / "gone.png", (5, 5, 5))
        (self.after / "notes.txt").write_text("text evidence is left alone")
        summary = screens.compare(self.before, self.after)
        self.assertEqual(summary, {"changed": [{"name": "changed.png", "percent": 100.0}], "new": ["new.png"],
                                   "unchanged": ["same.png"], "removed": ["gone.png"]})
        self.assertEqual(sorted(f.name for f in self.after.iterdir()),
                         ["before-changed.png", "changed.png", "new.png", "notes.txt"])


if __name__ == "__main__":
    unittest.main()
