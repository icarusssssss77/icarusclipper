"""Original faceless Shorts: Gemini writes a short script on one of the channel's topics (money hacks,
AI tools, beauty and fashion facts...), a free neural voice (edge-tts) reads it, and each line is shown as
a big animated text slide. 100% own content: no copyright risk, counts as original for monetization.

At most [originals] per_day are made; each goes into the queue as an approved clip and is posted
like the others (the posting order and view counts decide how often they win)."""
from __future__ import annotations

import logging
import random
import shutil
import subprocess
import textwrap
import time
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import edit, llm, review
from .config import ROOT

log = logging.getLogger(__name__)

PALETTES = {   # (top colour, bottom colour, accent) per topic family
    "money": ("#0B3D2E", "#02140F", "#3DFF9A"),
    "ai": ("#1B1446", "#05030F", "#7CC4FF"),
    "beauty": ("#4A0F2E", "#12030B", "#FF7AC3"),
    "movies": ("#3A2508", "#0D0802", "#FFB347"),
    "default": ("#1E1E1E", "#050505", "#FFE600"),
}

SYSTEM = """You write scripts for faceless YouTube Shorts (25-45 seconds when read aloud) for a channel about
money, AI, beauty/fashion and new movies. The viewer must learn something real or be surprised in every line.
Rules:
- Line 1 is the hook: a bold, curiosity-gap sentence that makes people stay ("Banks hope you never learn these 3 tricks").
- Then 5-8 short lines (max 14 words each), one idea per line, concrete and specific (numbers, names, examples).
- Last line: a short call to follow for more on the topic.
- Only well-known, verifiable facts. Money: general tips only, never promise returns, never name a stock or coin to buy,
  no "get rich quick". AI: real tools that exist. Movies: real, verifiable facts (cast, behind-the-scenes, box office, easter eggs, confirmed release dates); clearly say "theory" for theories; no leaked plots. Beauty/fashion: respectful, no body shaming, nothing sexual.
- Plain spoken English, no emojis, no hashtags inside lines, no stage directions.
Answer in JSON: {"title": str (max 70 chars, punchy, no clickbait lies), "banner": str (max 5 words, shown on screen
the whole time), "lines": [str], "family": "money" | "ai" | "beauty" | "movies", "hashtags": [3-5 single words],
"description": str (1-2 sentences)}"""


def _font(cfg: dict, size: int):
    return ImageFont.truetype(cfg["captions"]["font_path"], size)


def _slide(cfg: dict, text: str, banner: Path, pal: tuple[str, str, str], out: Path, k: int, n: int,
           subscribe: Path | None) -> Path:
    W, H = cfg["edit"]["width"], cfg["edit"]["height"]
    top, bottom, accent = (tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in pal)
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):   # vertical gradient
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3)))
    b = Image.open(banner)
    img.paste(b, (0, 230), b)
    words = text.upper().split()
    size = 124
    while True:   # biggest size whose greedy word-wrap fits the safe width in at most 6 lines
        f = _font(cfg, size)
        lines, cur = [], ""
        for w in words:
            t = f"{cur} {w}".strip()
            if cur and d.textlength(t, font=f) > W - 260:
                lines.append(cur)
                cur = w
            else:
                cur = t
        lines.append(cur)
        if (len(lines) <= 6 and max(d.textlength(l, font=f) for l in lines) <= W - 260) or size <= 64:
            break
        size -= 6
    lh = int(size * 1.15)
    y = (H - lh * len(lines)) // 2 + 60
    for i, l in enumerate(lines):
        lw = d.textlength(l, font=f)
        fill = accent if i == 0 and k == 0 else (255, 255, 255)
        d.text(((W - lw) / 2, y + i * lh), l, font=f, fill=fill, stroke_width=10, stroke_fill=(0, 0, 0))
    bar_w = int((W - 160) * (k + 1) / n)   # progress bar: keeps people watching to the end
    d.rounded_rectangle([80, H - 330, W - 80, H - 314], radius=8, fill=(255, 255, 255, 60))
    d.rounded_rectangle([80, H - 330, 80 + bar_w, H - 314], radius=8, fill=accent)
    if subscribe:
        s = Image.open(subscribe)
        img.paste(s, (0, H - 520), s)
    img.save(out)
    return out


def _tts(text: str, voice: str, out: Path) -> Path:
    subprocess.run(["edge-tts", "--voice", voice, "--rate", "+8%", "--text", text, "--write-media", str(out)],
                   check=True, capture_output=True, timeout=120)
    if not out.exists() or out.stat().st_size < 1000:
        raise RuntimeError("no speech returned")
    return out


def _seconds(p: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True)
    return float(r.stdout.strip())


def make_one(cfg: dict, topic: str, avoid: list[str], tts=None) -> dict | None:
    o = cfg["originals"]
    script = llm.ask_json(cfg, SYSTEM, f"Today is {time.strftime('%B %d, %Y')}: only say what is still true today, never call past years upcoming.\nTopic for this Short: {topic}\nDo NOT repeat these earlier titles: "
                          + "; ".join(avoid[-30:]))
    if not script or not script.get("lines") or not script.get("title"):
        log.warning("originals: no script for '%s'", topic)
        return None
    lines = [str(x).strip() for x in script["lines"] if str(x).strip()][:10]
    clip_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    d = review.QUEUE / clip_id
    work = d / "work"
    work.mkdir(parents=True, exist_ok=True)
    pal = PALETTES.get(str(script.get("family", "")).lower(), PALETTES["default"])
    banner = edit.hook_png(str(script.get("banner") or script["title"])[:40], cfg, work / "banner.png")
    sub = edit.subscribe_png(cfg, work / "sub.png")
    voice = random.choice(o.get("voices", ["en-US-AndrewMultilingualNeural"]))
    segs = []
    try:
        for k, line in enumerate(lines):
            audio = (tts or _tts)(line, voice, work / f"a{k}.mp3")
            dur = _seconds(audio) + 0.25
            png = _slide(cfg, line, banner, pal, work / f"s{k}.png", k, len(lines), sub if k == len(lines) - 1 else None)
            seg = work / f"seg{k}.mp4"
            frames = int(dur * 30)
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", str(png), "-i", str(audio),
                            "-filter_complex",
                            f"[0:v]zoompan=z='1+0.06*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                            f":d={frames}:s={cfg['edit']['width']}x{cfg['edit']['height']}:fps=30[v];[1:a]apad[a]",
                            "-map", "[v]", "-map", "[a]", "-t", f"{dur:.2f}", "-c:v", "libx264", "-preset", "veryfast",
                            "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", str(seg)],
                           check=True)
            segs.append(seg)
        listing = work / "list.txt"
        listing.write_text("".join(f"file '{p.name}'\n" for p in segs))
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                        "-movflags", "+faststart", str(d / "v1.mp4")], check=True, cwd=work)
        Image.open(work / "s0.png").convert("RGB").save(d / "thumb.jpg", "JPEG", quality=88)
        length = _seconds(d / "v1.mp4")
    except Exception as e:
        log.warning("originals: render failed for '%s': %s", script["title"], str(e)[:300])
        shutil.rmtree(d, ignore_errors=True)
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)
    tags = [str(t).strip("# ").replace(" ", "") for t in script.get("hashtags", []) if str(t).strip("# ")][:5]
    meta = {
        "id": clip_id, "status": "approved", "channel": o.get("channel_label", "originals"), "source": "original",
        "created": time.time(), "start": 0, "end": round(length, 2),
        "score": 8, "signal": "original", "ai": True, "facecam": None,
        "hooks": [{"text": str(script.get("banner") or script["title"]), "structure": "original"}],
        "variant": 1, "title": script["title"][:100],
        "caption": str(script.get("description", "")).strip(), "hashtags": tags or ["shorts"],
        "transcript": " ".join(lines), "posts": {}, "topic": "any", "tier": "backup", "kind": "original",
        "theme": False, "ai_review": {"score": 8, "summary": "original script: " + topic},
    }
    review.save(meta)
    log.info("original Short queued %s: '%s' (%d lines, voice %s)", clip_id, meta["title"], len(lines), voice)
    return meta


def maybe_make(cfg: dict, state: dict) -> None:
    """Called once per batch run: makes today's original Short(s) if not done yet. Its memory is kept in
    the batch state (state["originals"]), which the workflow saves between runs."""
    o = cfg.get("originals") or {}
    if not o.get("enabled") or not o.get("topics"):
        return
    st = state.get("originals") or {}
    day = review.quota_day()
    if st.get("day") != day:
        st = {"day": day, "made": 0, "titles": st.get("titles", [])[-60:], "turn": st.get("turn", 0)}
    posted = [h for h in review._history() if h.get("kind") == "original"]   # also counts posts the state missed
    st["made"] = max(st["made"], sum(1 for h in posted if h.get("date") == day))
    st["turn"] = max(st["turn"], len(posted))
    st["titles"] = list(dict.fromkeys(st["titles"] + [h.get("title", "") for h in posted if h.get("title")]))
    state["originals"] = st
    if st["made"] >= int(o.get("per_day", 1)):
        return
    topic = o["topics"][st["turn"] % len(o["topics"])]
    st["turn"] += 1
    st["made"] += 1          # counted even on failure: never retry all day long
    m = make_one(cfg, topic, st["titles"])
    if m:
        st["titles"].append(m["title"])
