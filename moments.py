"""Local-only WeChat album capture, review and Markdown import."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import numpy as np
from PIL import Image

TAG = "#来源/微信朋友圈"
ROOT = Path(__file__).resolve().parent


def outside_repo(path):
    path = Path(path).resolve()
    if path.is_relative_to(ROOT):
        raise ValueError("请把个人数据放在源码目录之外")
    return path


def capture(folder, limit):
    if not 1 <= limit <= 3000:
        raise ValueError("屏数应为 1–3000")
    folder.mkdir(parents=True, exist_ok=False)
    if os.name == "nt":
        from windows_capture import capture_windows
        return capture_windows(folder, limit)
    app = ROOT / "build/AlbumCapture.app"
    print("请在 5 秒内切到微信相册并把鼠标放在窗口中央", flush=True)
    subprocess.run(["open", "-n", "-W", str(app), "--args", str(folder), str(limit)], check=True)
    print((folder / "status.txt").read_text(encoding="utf-8"))


def shift(old, new):
    """Match overlapping rows. Reject a gap instead of guessing a date."""
    height = len(old)
    overlap = height // 3
    def loss(d):
        return np.abs(old[d:d+overlap:4] - new[:overlap:4]).mean()
    guesses = [d for d in (0, 720) if d <= height - overlap]
    score, offset = min((loss(d), d) for d in guesses)
    if score > 2:
        score, offset = min((loss(d), d) for d in range(height - overlap + 1))
    if score > 22:
        raise ValueError("相邻截图重叠不足，请核对原图")
    return offset


def alignment(old, new, prev_rows, rows, height):
    """Use independent text anchors when a preview finishes loading late."""
    def unique(lines):
        labels = {}
        for r in lines:
            text = r["text"].strip()
            if len(text) >= 3 and .18 < r["y"] < .98:
                labels[text] = None if text in labels else r
        return {k: v for k, v in labels.items() if v}

    a, b = unique(prev_rows), unique(rows)
    anchors = [a[k]["y"] for k in a.keys() & b.keys()
               if abs(a[k]["x"] - b[k]["x"]) < .015
               and abs((a[k]["y"] - b[k]["y"]) * height - 720) < 10]
    if len(anchors) >= 2 and max(anchors) - min(anchors) > .02:
        return 720, len(anchors)
    offset = shift(old, new)
    # Windows wheel distance depends on the system and the view.
    matches = [a[k]["y"] for k in a.keys() & b.keys()
               if abs(a[k]["x"] - b[k]["x"]) < .015
               and abs((a[k]["y"] - b[k]["y"]) * height - offset) < 10]
    return offset, len(matches) if matches and max(matches) - min(matches) > .02 else 0


def frame_files(folder):
    images = sorted(folder.glob("[0-9][0-9][0-9][0-9][0-9].png"))
    if not images:
        raise ValueError("未找到截图")
    for i, f in enumerate(images):
        if int(f.stem) != i or not f.with_suffix(".json").is_file():
            raise ValueError(f"缺少完整的第 {i:05} 屏 PNG 或 JSON")
    return images


def check_batch(folder):
    """Emit counts only. Never print OCR content or machine-specific paths."""
    images = frame_files(folder)
    if len(images) < 2:
        raise ValueError("翻页验证至少需要两屏，请用 --limit 2")
    previous = prev_rows = size = None
    duplicates, uncertain, moved = [], [], 0
    for f in images:
        rows = json.loads(f.with_suffix(".json").read_text(encoding="utf-8"))
        with Image.open(f) as img:
            w, h = img.size
            if (size and size != img.size) or w < 1440 or h < 1480:
                raise ValueError("窗口尺寸变化或过小")
            size = img.size
            left = w // 2 - 540
            sample = np.asarray(img.crop((left, 280, left+1080, h-12))
                                .convert("L"), dtype=np.int16)[:, 16::12]
        if previous is not None:
            try:
                offset, anchors = alignment(previous, sample, prev_rows, rows, h)
            except ValueError:
                offset, anchors = -1, 0
            if offset == 0:
                duplicates.append(f.stem)
            elif offset < 1 or anchors < 2:
                uncertain.append(f.stem)
            else:
                moved += 1
        previous, prev_rows = sample, rows
    status = folder / "status.txt"
    result = dict(frames=len(images), confirmed_moves=moved, repeats=duplicates,
                  inspect=uncertain, status=status.read_text(encoding="utf-8").strip() if status.exists() else "离线批次")
    print(json.dumps(result, ensure_ascii=False))
    return moved > 0 and not uncertain and not duplicates


def join_batches(dest, sources):
    """Keep each original batch intact. Check shared boundaries before use."""
    if dest.exists() or len(sources) < 2:
        raise ValueError("指定一个新目录及至少两个连续批次")
    groups = [frame_files(s) for s in sources]
    for first, second in zip(groups, groups[1:]):
        with Image.open(first[-1]) as x, Image.open(second[0]) as y:
            if x.size != y.size:
                raise ValueError("批次尺寸不一致")
            left = x.width//2 - 540
            def pixels(im):
                return np.asarray(im.crop((left, 280, left+1080, im.height-12))
                                  .convert("L"), dtype=np.int16)[:, 16::12]
            a, b = pixels(x), pixels(y)
            if np.abs(a-b).mean() > 1 or not np.any(a < 170):
                raise ValueError("批次边界不是同一屏，请人工核对后再衔接")
    dest.mkdir(parents=True)
    n = 0
    for i, files in enumerate(groups):
        for f in files[1 if i else 0:]:
            for suffix in (".png", ".json"):
                shutil.copyfile(f.with_suffix(suffix), dest / f"{n:05}{suffix}")
            n += 1
    print(f"已合并 {n} 屏，请运行 check")


def date_label(text, year):
    text = re.sub(r"\s+", "", text)
    if re.fullmatch(r"20\d\d年", text):
        return int(text[:4]), None
    match = re.fullmatch(r"(\d{2})(\d{1,2})月", text)
    if not match:
        return None
    day, month = map(int, match.groups())
    return year, dt.date(year, month, day).isoformat()


def index_frames(folder):
    frames, labels, words = [], [], []
    pos = 0
    previous = size = year = None
    for f in frame_files(folder):
        rows = json.loads(f.with_suffix(".json").read_text(encoding="utf-8"))
        with Image.open(f) as image:
            w, h = image.size
            if (size and size != image.size) or w < 1440 or h < 1480:
                raise ValueError("窗口尺寸变化或过小")
            size = image.size
            left = w // 2 - 540
            sample = np.asarray(image.crop((left, 280, left+1080, h-12))
                                .convert("L"), dtype=np.int16)[:, 16::12]
        if previous is None:
            year = next((int(m[1]) for r in rows if r["x"] < .2 and r["y"] < .2
                         and (m := re.search(r"(20\d\d)年", r["text"]))), None)
            if not year:
                raise ValueError("首屏未识别到年份")
        else:
            try:
                pos += alignment(previous, sample, prev_rows, rows, h)[0]
            except ValueError as exc:
                raise ValueError(f"第 {f.stem} 屏需要核对") from exc
        previous, prev_rows = sample, rows
        frames.append((pos, f))
        for row in rows:
            x, y = round(row["x"]*w) - left, round(row["y"]*h) - 280
            if not 0 < y < h-315:
                continue
            text = row["text"].strip()
            if 5 <= x <= 65:
                labels.append((pos+y, text))
            if 160 <= x < 1040 and row["height"]*h >= 20:
                words.append((pos+y, x, text))
    if not frames:
        raise ValueError("未找到截图")
    marks = []
    last = None
    for y, text in sorted(labels):
        parsed = date_label(text, year)
        if parsed is None:
            continue
        new_year, date = parsed
        if marks and y - marks[-1][0] < 16:
            if marks[-1][1] != date:
                raise ValueError("相邻截图的日期不一致")
            continue
        if new_year > year or (date and last and date >= last):
            raise ValueError("日期顺序异常，请核对年份和 OCR")
        year = new_year
        last = date or last
        marks.append((y, date))
    if not any(d for _, d in marks):
        raise ValueError("未识别到日期，请核对中文界面和窗口大小")
    marks.append((pos + h - 292, None))
    return frames, marks, sorted(words), left


def prepare(folder):
    frames, marks, words, left = index_frames(folder)
    review = safe_child(folder, "review")
    review.mkdir(exist_ok=False)
    records = []
    for (y, date), (end, _) in zip(marks, marks[1:]):
        if not date:
            continue
        start = max(0, y-18)
        stop = end-18 if end != marks[-1][0] else end
        if not 20 < stop-start <= 24000:
            raise ValueError("日期间隔异常，请检查缺失标签")
        card = Image.new("RGB", (1080, stop-start))
        cursor = start
        while cursor < stop:
            pos, file = max((p, f) for p, f in frames if p <= cursor)
            with Image.open(file) as image:
                boundary = min(stop, pos+image.height-292)
                if boundary <= cursor:
                    raise ValueError("截图间存在缺口")
                card.paste(image.crop((left, 280+cursor-pos, left+1080, 280+boundary-pos)),
                           (0, cursor-start))
                cursor = boundary
        card.save(review / (date+".png"))
        hints = list(dict.fromkeys(t for v, _, t in words if start <= v < stop))
        title = next((t[:16] for t in hints if len(t) >= 4), "")
        records.append(dict(date=date, title=title, text="", hints=hints, approved=False))
    (review / "days.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"生成 {len(records)} 个日期，请核对首尾、年份、原文和截图")


def safe_child(parent, name):
    path = parent / name
    if path.is_symlink() or path.resolve().parent != parent:
        raise ValueError("目标路径越界或包含符号链接")
    return path


def plan(folder, diary):
    review = safe_child(folder, "review")
    known = {}
    for p in diary.glob("20[0-9][0-9]/*.md"):
        match = re.match(r"(\d{4})[.年-](\d{1,2})[.月-](\d{1,2})(?!\d)", p.name)
        if match:
            known.setdefault("%04d-%02d-%02d" % tuple(map(int, match.groups())), []).append(p)
    seen = set()
    for r in json.loads((review / "days.json").read_text(encoding="utf-8")):
        if r.get("approved") is not True:
            continue
        d = dt.date.fromisoformat(r["date"]).isoformat()
        title = r["title"].strip()
        if not re.fullmatch(r'[^\\/:*?"<>|#^\[\]\x00-\x1f]{1,48}', title) or d in seen:
            raise ValueError(f"{d} 标题不合法或日期重复")
        seen.add(d)
        source = safe_child(review, d+".png")
        with Image.open(source) as card:
            if card.format != "PNG":
                raise ValueError("需要 PNG 截图")
            card.verify()
        year = safe_child(diary, d[:4])
        notes = known.get(d, [])
        if len(notes) > 1:
            print("同日多篇，跳过")
            continue
        note = safe_child(year, notes[0].name if notes else f"{d} {title}.md")
        if notes and note != notes[0]:
            raise ValueError("日记年份目录不匹配")
        asset = safe_child(safe_child(safe_child(diary, "imgs"), "朋友圈"), d+".png")
        old = note.read_bytes() if note.exists() else None
        marker = f"<!-- moments-day:{d} -->"
        original = old.decode() if old is not None else f"---\n日期: {d}\nsource: 微信朋友圈\n---\n\n# {d} {title}\n"
        if asset.exists() and asset.read_bytes() != source.read_bytes():
            raise ValueError(f"{d} 附件冲突")
        if marker in original:
            if not asset.exists():
                raise ValueError(f"{d} 附件缺失")
            continue
        if "<!-- wechat-moment:" in original or TAG in original:
            print("已含其他朋友圈记录，跳过")
            continue
        # Quote user-reviewed text. Keep unverified OCR hints out of the vault.
        body = "\n".join("> "+line for line in r.get("text", "").splitlines())
        content = original + f"\n\n## 微信朋友圈\n\n{TAG}\n\n{marker}\n\n### {title}\n\n"
        if body:
            content += body+"\n\n"
        content += f"![当日相册](../imgs/朋友圈/{d}.png)\n"
        yield note, old, content.encode(), source, asset


def apply_plan(folder, diary, write=False):
    if not diary.is_dir() or folder.is_relative_to(diary) or diary.is_relative_to(folder):
        raise ValueError("工作目录和日记目录必须分开，日记目录应已存在")
    actions = list(plan(folder, diary))
    print("写入" if write else "预览", len(actions), "篇")
    backup = folder / "backups" / dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    new = sum(action[1] is None for action in actions)
    print("新建", new, "追加", len(actions)-new)
    if not write:
        return
    for note, old, data, source, asset in actions:
        note.parent.mkdir(exist_ok=True)
        asset.parent.mkdir(parents=True, exist_ok=True)
        if not asset.exists():
            with asset.open("xb") as dest, source.open("rb") as src:
                shutil.copyfileobj(src, dest)
        if old is None:
            with note.open("xb") as out:
                out.write(data)
        else:
            backup.mkdir(parents=True, exist_ok=True)
            (backup / note.name).write_bytes(old)
            with tempfile.NamedTemporaryFile(dir=note.parent, delete=False) as out:
                out.write(data)
            try:
                shutil.copymode(note, out.name)
                if note.read_bytes() != old:
                    raise RuntimeError("日记在预览后已被修改")
                os.replace(out.name, note)
            finally:
                Path(out.name).unlink(missing_ok=True)
        if note.read_bytes() != data or asset.read_bytes() != source.read_bytes():
            raise IOError("写入校验失败")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("capture", "check", "join", "prepare", "import"):
        cmd = commands.add_parser(name)
        cmd.add_argument("folder", type=outside_repo)
        if name == "capture":
            cmd.add_argument("--limit", type=int, default=1)
        if name == "join":
            cmd.add_argument("sources", nargs="+", type=outside_repo)
        if name == "import":
            cmd.add_argument("diary", type=outside_repo)
            cmd.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.command == "capture":
        capture(args.folder, args.limit)
    elif args.command == "check":
        if not check_batch(args.folder):
            raise SystemExit(2)
    elif args.command == "join":
        join_batches(args.folder, args.sources)
    elif args.command == "prepare":
        prepare(args.folder)
    else:
        apply_plan(args.folder, args.diary, args.apply)
