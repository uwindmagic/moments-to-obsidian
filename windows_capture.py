"""Windows client-only capture. GUI dependencies are loaded only on Windows."""
import ctypes
import json
import ntpath
import re
import time
from contextlib import ExitStack

import numpy as np
from PIL import Image


def validate_window(exe, rect, dpi):
    if ntpath.basename(exe).lower() not in {"wechat.exe", "weixin.exe"}:
        raise ValueError("请将微信相册置于前台")
    x, y, w, h = rect
    if dpi <= 0 or w * 96 < 720 * dpi or h * 96 < 740 * dpi:
        raise ValueError("请放大独立窗口")


class Desktop:
    def __init__(self):
        import win32gui
        import win32process
        import win32api
        self.gui, self.process, self.api = win32gui, win32process, win32api
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        if not self.user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4)):
            raise ValueError("需要支持每显示器 DPI 的 Windows 版本")
        self.target = self.current()

    def current(self):
        g = self.gui
        hwnd = g.GetForegroundWindow()
        if not hwnd or g.IsIconic(hwnd):
            raise ValueError("窗口不可见")
        pid = self.process.GetWindowThreadProcessId(hwnd)[1]
        handle = self.api.OpenProcess(0x410, False, pid)
        try:
            exe = self.process.GetModuleFileNameEx(handle, 0)
        finally:
            handle.Close()
        rect = (*g.ClientToScreen(hwnd, (0, 0)), *g.GetClientRect(hwnd)[2:])
        dpi = self.user.GetDpiForWindow(ctypes.c_void_p(hwnd))
        validate_window(exe, rect, dpi)
        return hwnd, pid, rect, dpi, g.GetWindowText(hwnd)

    def check(self):
        if self.current() != self.target:
            raise ValueError("窗口已切换、移动或缩放")

    def grab(self):
        self.check()
        hwnd, _, (_, _, w, h), dpi, _ = self.target
        with ExitStack() as stack:
            dc = self.gui.GetDC(hwnd)
            stack.callback(self.gui.ReleaseDC, hwnd, dc)
            mem = self.gui.CreateCompatibleDC(dc)
            stack.callback(self.gui.DeleteDC, mem)
            bmp = self.gui.CreateCompatibleBitmap(dc, w, h)
            stack.callback(self.gui.DeleteObject, bmp)
            old = self.gui.SelectObject(mem, bmp)
            stack.callback(self.gui.SelectObject, mem, old)
            # PW_CLIENTONLY | PW_RENDERFULLCONTENT. Never fall back to the desktop.
            if not self.user.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(int(mem)), 3):
                raise ValueError("无法截取微信窗口")
            buf = ctypes.create_string_buffer(w*h*4)
            if ctypes.windll.gdi32.GetBitmapBits(ctypes.c_void_p(int(bmp)), len(buf), buf) != len(buf):
                raise ValueError("需要 32 位显示颜色")
            image = Image.frombytes("RGB", (w, h), buf.raw, "raw", "BGRX")
        self.check()
        return image.resize((round(w*192/dpi), round(h*192/dpi)), Image.Resampling.LANCZOS)

    def scroll(self):
        hwnd, _, (x, y, w, h), _, _ = self.target
        px, py = self.gui.GetCursorPos()
        child = self.gui.WindowFromPoint((px, py))
        if not (child and self.user.GetAncestor(ctypes.c_void_p(child), 2) == hwnd
                and .2 < (px-x)/w < .8 and .25 < (py-y)/h < .8
                and -32768 <= px <= 32767 and -32768 <= py <= 32767):
            raise ValueError("请把鼠标放在相册内容区中央")
        self.check()
        if self.gui.GetCursorPos() != (px, py) or self.gui.WindowFromPoint((px, py)) != child:
            raise ValueError("鼠标位置已变化")
        # WM_MOUSEWHEEL to this view only. No global input or mouse clicks.
        self.gui.PostMessage(child, 0x020A, -120 << 16, (py << 16) | (px & 65535))


def recognize(image, engine):
    w, h = image.size
    result, _ = engine(np.asarray(image)[:, :, ::-1].copy())
    rows = []
    for box, text, score in result or []:
        if score < .6:
            continue
        xs, ys = zip(*box)
        rows.append(dict(text=text.strip(), x=min(xs)/w, y=min(ys)/h,
                         height=(max(ys)-min(ys))/h))
    return rows


def album_rows(rows, w, h):
    for r in rows:
        if r["y"] < .2 or r["x"]*w < w/2-380:
            r["text"] = re.sub(r"\s+", "", r["text"])
    if not (any(.4 < r["x"] < .6 and r["y"] < .15 and r["text"] == "相册" for r in rows)
            and any(r["x"] < .2 and r["y"] < .2 and re.fullmatch(r"20\d\d年", r["text"])
                    for r in rows)):
        raise ValueError("未识别到相册和年份，请检查中文界面、布局或空白截图")
    # Normalize OCR boxes in the date gutter to the shared two-times layout.
    left = w/2 - 540
    gutter = [r for r in rows if -10 <= r["x"]*w-left < 150 and r["y"]*h > 280]
    for r in gutter:
        if r["x"]*w-left > 80:
            continue
        if re.fullmatch(r"\d{1,2}日?", r["text"]):
            months = [m for m in gutter if r["x"] < m["x"] and
                      abs(m["y"]-r["y"])*h < 38 and re.fullmatch(r"\d{1,2}月", m["text"])]
            if len(months) == 1:
                r["text"] = r["text"].rstrip("日").zfill(2) + months[0]["text"]
        if re.fullmatch(r"\d{3,4}月|20\d\d年", r["text"]):
            r["x"] = (left+30)/w
    return rows


def collect(folder, limit, desktop, engine, wait=time.sleep):
    def check():
        if (folder / "STOP").exists():
            raise ValueError("用户停止")
        desktop.check()

    previous = None
    for i in range(limit):
        for attempt in range(3):
            check()
            image = desktop.grab()
            rows = album_rows(recognize(image, engine), *image.size)
            check()
            current = [(r["text"], round(r["y"]*100)) for r in rows if r["y"] > .17]
            if current != previous:
                break
            if attempt < 2:
                wait(1.5)
        else:
            raise ValueError("连续画面相同，请核对是否到底")
        previous = current
        with (folder / f"{i:05}.png").open("xb") as out:
            image.save(out, "PNG")
        with (folder / f"{i:05}.json").open("x", encoding="utf-8") as out:
            json.dump(rows, out, ensure_ascii=False)
        if i+1 < limit:
            check()
            desktop.scroll()
            wait(1.2)


def capture_windows(folder, limit):
    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR()
    print("请在 5 秒内切到微信相册并把鼠标放在窗口中央", flush=True)
    time.sleep(5)
    message = "采集失败，请检查窗口和依赖"
    try:
        collect(folder, limit, Desktop(), engine)
        message = "已达到设置的屏数"
    except ValueError as exc:
        message = str(exc)
    finally:
        (folder / "status.txt").write_text(message, encoding="utf-8")
        print(message)
