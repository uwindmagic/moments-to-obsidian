from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image, ImageDraw
from moments import TAG, check_batch, join_batches, apply_plan, date_label, outside_repo, prepare


class AlbumTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / "album"
        self.diary = self.folder.parent / "diary"
        self.folder.mkdir()
        self.diary.mkdir()
        self.review = self.folder / "review"
        self.manifest = self.review / "days.json"

    def generate(self):
        # Synthetic pixels and OCR results only. The same day spans both frames.
        strip = Image.new("RGB", (1840, 2322), "white")
        draw = ImageDraw.Draw(strip)
        for y in range(300, 2250, 43):
            draw.rectangle((440, y, 1110, y+20), fill="teal")
        for i, offset in enumerate((0, 720)):
            file = self.folder / f"{i:05}.png"
            strip.crop((0, offset, 1840, offset+1602)).save(file)
            rows = [dict(x=.02, y=.13, height=.02, text="2002年")]
            for x, y, label in [(410, 550, "0301月"), (558, 550, "纸船实验"),
                                (410, 1150, "0101月"), (410, 1710, "2001年"),
                                (410, 1920, "3112月")]:
                if 280 < y-offset < 1550:
                    rows.append(dict(x=x/1840, y=(y-offset)/1602, height=.02, text=label))
            file.with_suffix(".json").write_text(json.dumps(rows))
        prepare(self.folder)
        return json.loads(self.manifest.read_text(encoding="utf-8"))

    def approve(self, **fields):
        day = self.generate()[0]
        day.update(approved=True, **fields)
        self.manifest.write_text(json.dumps([day]))

    def test_overlap_and_year(self):
        rows = self.generate()
        self.assertEqual([r["date"] for r in rows], ["2002-01-03", "2002-01-01", "2001-12-31"])
        self.assertEqual(rows[0]["title"], "纸船实验")
        with Image.open(self.review / "2002-01-03.png") as image:
            self.assertEqual(image.height, 600)
        apply_plan(self.folder, self.diary, True)
        self.assertFalse(list(self.diary.iterdir()))

    def test_preview_and_repeat(self):
        self.approve(text="在水面放一只纸船")
        output = StringIO()
        with redirect_stdout(output):
            apply_plan(self.folder, self.diary)
        self.assertNotIn("纸船实验", output.getvalue())
        self.assertIn("新建 1 追加 0", output.getvalue())
        self.assertFalse(list(self.diary.iterdir()))
        for _ in range(2):
            apply_plan(self.folder, self.diary, True)
        note = self.diary / "2002/2002-01-03 纸船实验.md"
        self.assertEqual(note.read_text(encoding="utf-8").count(TAG), 1)
        self.assertIn("> 在水面放一只纸船", note.read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.diary.rglob("*.png"))), 1)

    def test_append_and_backup(self):
        self.approve()
        note = self.diary / "2002/2002-1-3 旧标题.md"
        note.parent.mkdir()
        old = b"---\r\nsource: other\r\n---\r\n"
        note.write_bytes(old)
        apply_plan(self.folder, self.diary, True)
        self.assertTrue(note.read_bytes().startswith(old))
        self.assertEqual(next((self.folder / "backups").rglob("*.md")).read_bytes(), old)

    def test_duplicate_day(self):
        self.approve()
        year = self.diary / "2002"
        year.mkdir()
        for name in ("A", "B"):
            (year / f"2002-01-03 {name}.md").write_text(name)
        apply_plan(self.folder, self.diary, True)
        self.assertEqual(sorted(p.read_text(encoding="utf-8") for p in year.iterdir()), ["A", "B"])

    def test_collision(self):
        self.approve()
        image = self.diary / "imgs/朋友圈/2002-01-03.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"other")
        with self.assertRaises(ValueError):
            apply_plan(self.folder, self.diary, True)
        self.assertEqual(image.read_bytes(), b"other")

    def test_title_and_path(self):
        self.approve(title="../bad")
        with self.assertRaises(ValueError):
            apply_plan(self.folder, self.diary, True)
        with self.assertRaises(ValueError):
            outside_repo(Path(__file__))
        with self.assertRaises(ValueError):
            date_label("3102月", 2002)

    def test_symlink(self):
        self.approve()
        try:
            (self.diary / "imgs").symlink_to(self.folder, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows 未允许创建符号链接")
            raise
        with self.assertRaises(ValueError):
            apply_plan(self.folder, self.diary, True)

    def test_check_join_and_stall(self):
        self.generate()
        # Two independent lines move by one scroll, at different heights.
        for i in range(2):
            f = self.folder / f"{i:05}.json"
            rows = json.loads(f.read_text(encoding="utf-8"))
            rows.append(dict(x=.4, y=(1320 - i*720)/1602, height=.02, text="合成示例"))
            f.write_text(json.dumps(rows))
        self.assertTrue(check_batch(self.folder))
        second = self.folder.parent / "next"
        second.mkdir()
        for i in range(2):
            for ext in ("png", "json"):
                src = self.folder / f"00001.{ext}"
                (second / f"{i:05}.{ext}").write_bytes(src.read_bytes())
        self.assertFalse(check_batch(second))
        dest = self.folder.parent / "joined"
        join_batches(dest, [self.folder, second])
        self.assertEqual(len(list(dest.glob("*.png"))), 3)
        with self.assertRaises(ValueError):
            join_batches(self.folder.parent / "wrong", [second, self.folder])

    def test_incomplete_pair(self):
        self.generate()
        (self.folder / "00001.json").unlink()
        with self.assertRaises(ValueError):
            check_batch(self.folder)
