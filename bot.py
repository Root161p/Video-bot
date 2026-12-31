#!/usr/bin/env python3
"""Private Telegram video shrinker bot (MTProto via Telethon).

Owner sends a video in a private chat; the bot downloads it, downscales the
short side to 480 (never upscales, never goes below the source size), speeds
it up 2x, compresses it, and sends the result back in the same chat.

Config comes from environment variables (see video-bot.env.example):
  BOT_TOKEN, API_ID, API_HASH, OWNER_ID (optional until claimed)
"""
import asyncio
import json
import os
import shutil
import subprocess
import json
import urllib.request
import sys
import tempfile
import time
from pathlib import Path

from telethon import TelegramClient, events
from telethon.tl.types import DocumentAttributeVideo

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", BASE))
WORK = DATA / "work"
MAX_BYTES = 2_000_000_000  # Telegram per-file ceiling for non-Premium


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    has_audio = any(s["codec_type"] == "audio" for s in data["streams"])
    return {
        "width": int(video["width"]),
        "height": int(video["height"]),
        "duration": float(data["format"].get("duration", 0)),
        "has_audio": has_audio,
    }


def target_size(width: int, height: int, short_side: int = 480) -> tuple[int, int]:
    """Scale so the short side is 480, never upscale, keep aspect, even dims."""
    short = min(width, height)
    if short <= short_side:
        w, h = width, height
    else:
        scale = short_side / short
        w, h = round(width * scale), round(height * scale)
    return max(2, w // 2 * 2), max(2, h // 2 * 2)


def ffmpeg_cmd(src: Path, dst: Path, info: dict) -> list[str]:
    w, h = target_size(info["width"], info["height"])
    cmd = [
        "ffmpeg", "-y", "-i", str(src),
        "-vf", f"scale={w}:{h},setpts=0.5*PTS",
        "-map", "0:v:0",
    ]
    if info["has_audio"]:
        cmd += ["-map", "0:a:0?", "-af", "atempo=2.0",
                "-c:a", "aac", "-b:a", "96k"]
    # Cap bitrate at the source bitrate so the output is always smaller
    total_kbps = src.stat().st_size * 8 / max(info["duration"], 1) / 1000
    total_kbps = min(max(total_kbps, 220), 796)
    audio_kbps = 64 if total_kbps < 400 else 96
    video_kbps = int(total_kbps - audio_kbps)
    cmd = [c.replace("96k", f"{audio_kbps}k") for c in cmd]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
        "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
        "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        str(dst),
    ]
    return cmd


async def run_ffmpeg(src: Path, dst: Path, info: dict, on_progress) -> None:
    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_cmd(src, dst, info),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    total_us = info["duration"] * 1_000_000 / 2  # output is half as long
    last = 0.0
    assert proc.stdout is not None
    async for line in proc.stdout:
        text = line.decode(errors="ignore").strip()
        if text.startswith("out_time_us=") and total_us > 0:
            try:
                pct = min(100, int(text.split("=", 1)[1]) / total_us * 100)
            except ValueError:
                continue
            if pct - last >= 5:
                last = pct
                await on_progress(pct)
    stderr = (await proc.stderr.read()).decode(errors="ignore") if proc.stderr else ""
    await proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {stderr[-500:]}")


def load_config() -> dict:
    cfg = {k: os.environ.get(k, "").strip()
           for k in ("BOT_TOKEN", "API_ID", "API_HASH", "OWNER_ID")}
    missing = [k for k in ("BOT_TOKEN", "API_ID", "API_HASH") if not cfg[k]]
    if missing:
        sys.exit(f"Missing config: {', '.join(missing)}")
    cfg["API_ID"] = int(cfg["API_ID"])
    cfg["OWNER_ID"] = int(cfg["OWNER_ID"]) if cfg["OWNER_ID"] else None
    return cfg


async def main() -> None:
    cfg = load_config()
    WORK.mkdir(exist_ok=True)
    client = TelegramClient(str(DATA / "video_bot"), cfg["API_ID"], cfg["API_HASH"])
    await client.start(bot_token=cfg["BOT_TOKEN"])
    me = await client.get_me()
    print(f"Bot @{me.username} is running. Owner: {cfg['OWNER_ID']}", flush=True)

    queue: asyncio.Queue = asyncio.Queue()

    async def worker() -> None:
        while True:
            event, status = await queue.get()
            try:
                await process(client, event, status)
            except Exception as exc:  # keep the worker alive
                print(f"job failed: {exc}", flush=True)
                try:
                    await status.edit(f"❌ خطا پیش اومد: {exc}")
                except Exception:
                    pass
            finally:
                queue.task_done()

    asyncio.create_task(worker())

    @client.on(events.NewMessage(incoming=True))
    async def handler(event) -> None:
        if not event.is_private:
            return
        sender_id = event.sender_id
        if cfg["OWNER_ID"] is None:
            await event.reply(
                f"شناسه عددی تو: {sender_id}\n"
                "این عدد رو بهم بگو تا بات فقط برای تو فعال بشه."
            )
            return
        if sender_id != cfg["OWNER_ID"]:
            return  # silently ignore everyone else
        if event.raw_text.strip() in ("/start", "/help"):
            await event.reply(
                "سلام! ویدیو رو بفرست؛ کیفیتش رو می‌کنم ۴۸۰ (اگه خودش کمتر بود "
                "همون اندازه می‌مونه)، سرعتش رو دو برابر می‌کنم و کم‌حجمش رو "
                "همین‌جا برمی‌گردونم. 🎬"
            )
            return
        if not (event.video or (event.document and
                (event.document.mime_type or "").startswith("video/"))):
            await event.reply("یه ویدیو بفرست تا پردازشش کنم. 🎬")
            return
        size = event.file.size or 0
        if size > MAX_BYTES:
            await event.reply("این فایل از سقف ۲ گیگابایت تلگرام بزرگ‌تره.")
            return
        ahead = queue.qsize()
        note = "⏳ گرفتمش، دارم دانلودش می‌کنم…" if ahead == 0 else \
            f"⏳ توی صف گذاشتمش؛ {ahead} ویدیو جلوتر از اینه."
        status = await event.reply(note)
        await queue.put((event, status))

    run_seconds = int(os.environ.get("RUN_SECONDS", "0"))
    if run_seconds:
        try:
            await asyncio.wait_for(client.run_until_disconnected(), run_seconds)
        except asyncio.TimeoutError:
            print("Run window finished; exiting for the next scheduled run.", flush=True)
    else:
        await client.run_until_disconnected()


async def download_parallel(client, event, dst: Path, on_progress) -> None:
    """Download with several MTProto streams at once; much faster for big files."""
    size = event.file.size or 0
    chunk = 524288
    workers = 8 if size > 20_000_000 else 1
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.ftruncate(fd, size)
    done = 0
    lock = asyncio.Lock()

    async def worker(index: int) -> None:
        nonlocal done
        pos = index * chunk
        async for data in client.iter_download(
                event.message.media, offset=pos, stride=workers * chunk,
                chunk_size=chunk, request_size=chunk, file_size=size):
            os.pwrite(fd, data, pos)
            pos += workers * chunk
            async with lock:
                done += len(data)
                current = done
            await on_progress(current, size)

    try:
        await asyncio.gather(*(worker(i) for i in range(workers)))
    finally:
        os.close(fd)


def upload_download_link(path: Path) -> str | None:
    """Upload the result as a GitHub Release asset and return a direct link."""
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        return None
    tag = "video-" + time.strftime("%Y%m%d-%H%M%S")
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    body = json.dumps({"tag_name": tag, "name": tag,
                       "body": "Processed video"}).encode()
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases", data=body,
        headers={**headers, "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        release = json.load(resp)
    upload_url = release["upload_url"].split("{")[0]
    req = urllib.request.Request(
        f"{upload_url}?name={path.name}", data=path.read_bytes(),
        headers={**headers, "Content-Type": "video/mp4"}, method="POST")
    with urllib.request.urlopen(req, timeout=3600) as resp:
        asset = json.load(resp)
    return asset["browser_download_url"]


async def process(client, event, status) -> None:
    tmp = Path(tempfile.mkdtemp(dir=WORK))
    last_edit = 0.0

    async def edit(text: str, force: bool = False) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if force or now - last_edit >= 5:
            last_edit = now
            try:
                await status.edit(text)
            except Exception:
                pass

    try:
        src = tmp / "input.mp4"
        await download_parallel(
            client, event, src,
            lambda done, total: edit(
                f"⬇️ دانلود: {done / total * 100:.0f}% "
                f"({human(done)} از {human(total)})"))
        if src.stat().st_size != (event.file.size or src.stat().st_size):
            raise RuntimeError("دانلود کامل نشد")
        info = probe(src)
        w, h = target_size(info["width"], info["height"])
        await edit(
            f"🎬 {info['width']}×{info['height']}، {info['duration'] / 60:.1f} دقیقه\n"
            f"⚙️ دارم می‌کنمش {w}×{h} با سرعت دو برابر…", force=True)

        dst = tmp / "output.mp4"
        await run_ffmpeg(src, dst, info,
                         lambda pct: edit(f"⚙️ پردازش: {pct:.0f}%"))
        out_info = probe(dst)
        before, after = src.stat().st_size, dst.stat().st_size
        await edit("⬆️ دارم خروجی رو می‌فرستم…", force=True)
        await client.send_file(
            event.chat_id, str(dst),
            caption=(
                f"✅ آماده‌ست!\n"
                f"حجم: {human(before)} ← {human(after)}\n"
                f"مدت: {info['duration'] / 60:.1f} ← {out_info['duration'] / 60:.1f} دقیقه\n"
                f"ابعاد: {w}×{h}، سرعت دو برابر"
            ),
            supports_streaming=True, part_size_kb=512,
            attributes=[DocumentAttributeVideo(
                duration=int(out_info["duration"]), w=w, h=h,
                supports_streaming=True)],
            progress_callback=lambda done, total: asyncio.create_task(
                edit(f"⬆️ ارسال: {done / total * 100:.0f}%")),
        )
        try:
            link = await asyncio.to_thread(upload_download_link, dst)
        except Exception:
            link = None
        if link:
            await client.send_message(
                event.chat_id,
                f"🔗 لینک دانلود مستقیم (برای ADM):\n{link}")
        await status.delete()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
