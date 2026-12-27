import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import numpy as np
from PIL import Image

from moments import check_batch, prepare
from windows_capture import Desktop, collect, validate_window


def ocr(offset=0):
    def box(x, y, text):
        return ([[x, y], [x+50, y], [x+50, y+30], [x, y+30]], text, .95)
    return ([box(760, 80, "相 册"), box(30, 150, "2024 年"),
             box(290, 640-offset, "03"), box(350, 651-offset, "12月"),
             box(480, 654-offset, "纸船实验"), box(480, 885-offset, "第二行内容")], 0)


class WindowsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.desktop = Mock()
        self.desktop.grab.return_value = Image.new("RGB", (1600, 1600))

    def test_target(self):
        validate_window("Weixin.exe", (0, 0, 1200, 1200), 144)
        for name, dpi in [("other.exe", 96), ("WeChat.exe", 192)]:
            with self.assertRaises(ValueError):
                validate_window(name, (0, 0, 1100, 1100), dpi)

    def test_variable_wheel_and_split_date(self):
        strip = Image.fromarray(np.random.default_rng(7).integers(
            0, 256, size=(1840, 1600), dtype=np.uint8))
        self.desktop.grab.side_effect = [strip.crop((0, i, 1600, i+1600)).convert("RGB")
                                         for i in (0, 240)]
        collect(self.folder, 2, self.desktop, Mock(side_effect=[ocr(), ocr(240)]), Mock())
        self.desktop.scroll.assert_called_once()
        self.assertTrue(check_batch(self.folder))
        prepare(self.folder)
        records = json.loads((self.folder / "review/days.json").read_text(encoding="utf-8"))
        self.assertEqual([r["date"] for r in records], ["2024-12-03"])
        self.assertEqual(records[0]["title"], "纸船实验")

    def test_no_album(self):
        with self.assertRaisesRegex(ValueError, "相册"):
            collect(self.folder, 2, self.desktop, Mock(return_value=(None, None)))
        self.assertFalse(list(self.folder.iterdir()))
        self.desktop.scroll.assert_not_called()

    def test_focus_change(self):
        self.desktop.check.side_effect = [None, ValueError("切换")]
        with self.assertRaisesRegex(ValueError, "切换"):
            collect(self.folder, 2, self.desktop, Mock(return_value=ocr()))
        self.assertFalse(list(self.folder.iterdir()))
        self.desktop.scroll.assert_not_called()

    def test_stop(self):
        (self.folder / "STOP").touch()
        with self.assertRaisesRegex(ValueError, "用户停止"):
            collect(self.folder, 2, self.desktop, Mock())
        self.desktop.grab.assert_not_called()

    def test_wheel_targets_only_album_child(self):
        desktop = Desktop.__new__(Desktop)
        desktop.check = Mock()
        desktop.target = (10, 20, (0, 0, 1000, 900), 96, "微信")
        desktop.gui = Mock()
        desktop.user = Mock()
        desktop.gui.GetCursorPos.return_value = (500, 450)
        desktop.gui.WindowFromPoint.return_value = 42
        desktop.user.GetAncestor.return_value = 11
        with self.assertRaises(ValueError):
            desktop.scroll()
        desktop.gui.PostMessage.assert_not_called()
        desktop.user.GetAncestor.return_value = 10
        desktop.scroll()
        desktop.gui.PostMessage.assert_called_once_with(42, 0x020A, -120 << 16, (450 << 16) | 500)

    def test_stall(self):
        with self.assertRaisesRegex(ValueError, "连续画面"):
            collect(self.folder, 3, self.desktop, Mock(return_value=ocr()), Mock())
        self.desktop.scroll.assert_called_once()
        self.assertEqual(len(list(self.folder.glob("*.png"))), 1)
