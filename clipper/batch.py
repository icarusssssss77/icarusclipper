"""Batch mode: run a few times a day (e.g. GitHub Actions on a schedule).

Each run:
  1. for each channel (list order): take the most recent part of its current/just-ended
     Twitch broadcast (the VOD), skipping what earlier runs already clipped;
     if the VOD isn't available but the channel is live, record the live stream for a while
  2. find moments, cut, caption, Gemini approves (same pipeline as `vod`)
  3. post the best approved clips (daily caps still apply)
State (what was already clipped, what was posted) lives in output/ and is kept
between runs by the workflow cache.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import pipeline, review
from .config import ROOT

log = logging.getLogger(__name__)
STATE = ROOT / "output" / "batch_state.json"
WORK = ROOT / "output" / "batch_work"


def _yt_json(args: list[str], timeout: int = 90) -> dict | None:
    try:
        out = subprocess.run(["yt-dlp", "-J", "--no-warnings", *args], capture_output=True,
                             text=True, timeout=timeout)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return None


def latest_vod(channel: str) -> dict | None:
    """Newest archived broadcast (may still be in progress) as {id, url, duration, ended_ago}."""
    lst = _yt_json(["--flat-playlist", "--playlist-items", "1",
                    f"https://www.twitch.tv/{channel}/videos?filter=archives&sort=time"])
    entries = (lst or {}).get("entries") or []
    if not entries:
        return None
    url = entries[0].get("url") or f"https://www.twitch.tv/videos/{entries[0]['id']}"
    info = _yt_json([url])
    if not info or not info.get("duration"):
        return None
    ended_ago = time.time() - (info.get("timestamp", 0) + info["duration"])
    return {"id": str(info["id"]), "url": url, "duration": float(info["duration"]), "ended_ago": ended_ago}


def parse_channel(ch: str) -> tuple[str, str, bool]:
    """'xqc' -> Twitch; or a URL like 'youtube.com/@IShowSpeed/live', 'kick.com/adinross'.
    Returns (name, live_url, is_twitch)."""
    if "/" in ch or "." in ch:
        url = ch if "://" in ch else f"https://{ch}"
        parts = [p for p in url.split("/")[3:] if p and p != "live"]
        name = (parts[0] if parts else url.split("/")[2]).lstrip("@").lower()
        return name, url, "twitch.tv" in url
    return ch.lower(), f"https://twitch.tv/{ch.lower()}", True


def live_info(url: str) -> dict | None:
    """Stream metadata (title, category) if live, else None."""
    try:
        out = subprocess.run(["streamlink", "--json", "--loglevel", "error", url],
                             capture_output=True, text=True, timeout=60)
        d = json.loads(out.stdout) if out.stdout else {}
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    return d.get("metadata") or {} if d.get("streams") else None


def is_gta(meta: dict) -> bool:
    """Category decides when the platform gives a real game (Twitch/Kick); otherwise use the title
    (YouTube only says 'Gaming')."""
    cat = (meta.get("category") or "").lower().strip()
    text = cat if cat and cat != "gaming" else (meta.get("title") or "").lower()
    return "grand theft auto" in text or "gta" in text


def is_live(url: str) -> bool:
    return live_info(url) is not None


_vod_timeouts = 0   # stuck VOD downloads this run: after one, the rest are skipped (they stall together)


TWITCH_FMT = "best[height<=720][vcodec^=avc1]/720p/720p30/720p60/best[height<=720]/best"
YOUTUBE_FMT = "bv*[height<=720][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b"


def download_section(url: str, start: float, end: float, out: Path, fmt: str = TWITCH_FMT) -> Path | None:
    """Download one part of an ENDED stream's VOD (live channels are recorded instead). Cuts are
    re-encoded at the edges: a plain stream copy gave files whose length could not be read.
    A slow or stuck download gives up after 15 minutes instead of failing the run."""
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(["yt-dlp", "--no-warnings", "-q", "-f", fmt, "--merge-output-format", "mp4",
                            "--download-sections", f"*{int(start)}-{int(end)}", "--force-keyframes-at-cuts",
                            "-o", str(out), url], timeout=900, stderr=subprocess.PIPE, text=True)
    except subprocess.TimeoutExpired:
        log.warning("VOD download timed out after 15 min: %s", url)
        global _vod_timeouts
        _vod_timeouts += 1
        for f in out.parent.glob(out.stem + ".*"):
            f.unlink(missing_ok=True)
        return None
    if r.returncode == 0 and out.exists():
        try:   # yt-dlp sometimes "succeeds" with a file that cannot be read: catch it here, with its reason
            from .pipeline import duration
            if duration(out) >= 60:
                return out
        except Exception:
            pass
    log.warning("VOD download gave no usable file (exit %s, %s bytes): %s | %s", r.returncode,
                out.stat().st_size if out.exists() else 0, url, (r.stderr or "").strip()[-400:])
    for f in out.parent.glob(out.stem + ".*"):
        f.unlink(missing_ok=True)
    if fmt != TWITCH_FMT:   # the fallbacks below are for Twitch VODs
        return None
    return _download_section_ffmpeg(url, start, end, out)


def _download_section_ffmpeg(url: str, start: float, end: float, out: Path) -> Path | None:
    """Second way to get a VOD part, for broadcasts where yt-dlp's own cutting writes an empty file:
    ask yt-dlp only for the stream address and let ffmpeg seek and re-encode the part."""
    try:
        g = subprocess.run(["yt-dlp", "--no-warnings", "-g", "-f", TWITCH_FMT, url],
                           capture_output=True, text=True, timeout=90)
        stream = (g.stdout or "").strip().splitlines()
        if g.returncode != 0 or not stream:
            log.warning("VOD fallback: no stream address (%s)", (g.stderr or "").strip()[-300:])
            return None
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(int(start)),
                            "-i", stream[0], "-t", str(int(end - start)), "-c:v", "libx264", "-preset", "veryfast",
                            "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(out)],
                           capture_output=True, text=True, timeout=720)
        from .pipeline import duration
        try:
            usable = r.returncode == 0 and out.exists() and duration(out) >= 60
        except Exception:   # an empty file has no readable length
            usable = False
        if usable:
            log.info("VOD fallback (ffmpeg) worked: %s", url)
            return out
        log.warning("VOD fallback gave no usable file (exit %s, %s bytes): %s", r.returncode,
                    out.stat().st_size if out.exists() else 0, (r.stderr or "").strip()[-400:])
        out.unlink(missing_ok=True)
        if _download_section_segments(stream[0], start, end, out):
            return out
        try:   # say how long the VOD's own playlist really is: helps tell "part is past the end" from other causes
            pr = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                 stream[0]], capture_output=True, text=True, timeout=60)
            log.warning("VOD fallback: playlist length %s s, asked for %d-%d s (%s)", (pr.stdout or "?").strip(),
                        int(start), int(end), (pr.stderr or "").strip()[-200:])
        except Exception as e:
            log.warning("VOD fallback: could not measure the playlist (%s)", e)
        try:   # and which encodings the VOD offers: the ones that cannot be cut share something
            fl = subprocess.run(["yt-dlp", "--no-warnings", "-F", url], capture_output=True, text=True, timeout=90)
            for line in (fl.stdout or "").strip().splitlines()[-10:]:
                log.warning("VOD formats: %s", line[:170])
        except Exception as e:
            log.warning("VOD formats: could not list (%s)", e)
    except subprocess.TimeoutExpired:
        log.warning("VOD fallback timed out: %s", url)
        global _vod_timeouts
        _vod_timeouts += 1
    except Exception as e:
        log.warning("VOD fallback failed: %s", e)
    for f in out.parent.glob(out.stem + ".*"):
        f.unlink(missing_ok=True)
    return None


def _download_section_segments(playlist: str, start: float, end: float, out: Path) -> bool:
    """Third way, for VODs where ffmpeg reads the stream as broken ("Invalid NAL unit size"): fetch the
    playlist ourselves, download only the segments that cover the part (plus the playlist's init
    segment, which fragmented-MP4 VODs need and ffmpeg's seeking can skip), join them and cut locally."""
    import requests
    from urllib.parse import urljoin
    from .pipeline import duration
    raw = out.with_suffix(".raw")
    try:
        text = requests.get(playlist, timeout=30).text
        if "#EXT-X-STREAM-INF" in text:   # a master playlist: take its first variant
            playlist = urljoin(playlist, next(l for l in text.splitlines() if l and not l.startswith("#")))
            text = requests.get(playlist, timeout=30).text
        init, segs, t, dur = None, [], 0.0, 0.0
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-MAP:") and 'URI="' in line:
                init = urljoin(playlist, line.split('URI="', 1)[1].split('"', 1)[0])
            elif line.startswith("#EXTINF:"):
                dur = float(line[8:].split(",", 1)[0] or 0)
            elif line and not line.startswith("#"):
                if t + dur > start and t < end:
                    segs.append((t, urljoin(playlist, line)))
                t += dur
        if not segs:
            log.warning("VOD segments: none cover %d-%d s (playlist has %.0f s)", int(start), int(end), t)
            return False
        first = segs[0][0]
        with open(raw, "wb") as f:
            for u in ([init] if init else []) + [u for _, u in segs]:
                r = requests.get(u, timeout=60)
                if r.status_code != 200:
                    u2 = u.replace(".ts", "-muted.ts") if u.endswith(".ts") else u   # muted parts get renamed
                    r = requests.get(u2, timeout=60)
                r.raise_for_status()
                f.write(r.content)
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(max(0, int(start - first))),
                            "-i", str(raw), "-t", str(int(end - start)), "-c:v", "libx264", "-preset", "veryfast",
                            "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(out)],
                           capture_output=True, text=True, timeout=720)
        try:
            ok = r.returncode == 0 and out.exists() and duration(out) >= 60
        except Exception:
            ok = False
        log.warning("VOD segments (%d, init=%s, %d bytes): %s %s", len(segs), bool(init), raw.stat().st_size,
                    "worked" if ok else "no usable file", "" if ok else (r.stderr or "").strip()[-300:])
        return ok
    except Exception as e:
        log.warning("VOD segments failed: %s", e)
        return False
    finally:
        raw.unlink(missing_ok=True)


def pick_video(cfg: dict, state: dict) -> tuple[str, Path, str] | None:
    """[videos]: one long YouTube video per run (podcasts, interviews, explainers). Channels are taken in turn;
    from each channel's newest uploads the first one not used up is cut around its MOST REPLAYED part
    (YouTube's own heatmap), or walked from the start in windows when it has none. Returns (name, file, link)."""
    v = cfg.get("videos") or {}
    chans = v.get("channels") or []
    if not v.get("enabled") or not chans:
        return None
    win = v.get("window_minutes", 12) * 60
    done = state.setdefault("videos", {})          # video id -> list of [start, end] already clipped
    turn = int(state.get("videos_turn", 0))
    for k in range(len(chans)):
        ch = chans[(turn + k) % len(chans)]
        url = ch if "://" in ch else f"https://www.{ch}" if ch.startswith("youtube.com") else f"https://www.youtube.com/{ch}"
        name = url.rstrip("/").split("/")[-1].lstrip("@").lower()
        lst = _yt_json(["--flat-playlist", "--playlist-items", f"1:{v.get('newest', 3)}", url.rstrip("/") + "/videos"])
        for e in (lst or {}).get("entries") or []:
            vid = e.get("id")
            if not vid or done.get(vid) == "used":
                continue
            if e.get("duration") and e["duration"] < v.get("min_minutes", 8) * 60:
                continue
            info = _yt_json([f"https://www.youtube.com/watch?v={vid}"], timeout=120)
            if not info or not info.get("duration"):
                log.info("[%s] video %s: no info (YouTube may be blocking this server)", name, vid)
                continue
            if time.time() - float(info.get("timestamp") or time.time()) > v.get("max_age_days", 10) * 86400:
                break                                  # the rest of this channel's list is older still
            length, used = float(info["duration"]), done.setdefault(vid, [])
            free = lambda a, b: all(b <= x or a >= y for x, y in used)
            peaks = sorted(info.get("heatmap") or [], key=lambda h: -h.get("value", 0))
            start = None
            for h in peaks:                            # most replayed first
                mid = (h["start_time"] + h["end_time"]) / 2
                a = max(0.0, min(mid - win / 2, length - win))
                if free(a, a + win):
                    start = a
                    break
            if start is None and not peaks:
                start = next((a for a in range(60, int(length - 120), int(win)) if free(a, a + win)), None)
            if start is None or len(used) >= v.get("windows_per_video", 3):
                done[vid] = "used"
                continue
            used.append([start, min(length, start + win)])
            log.info("[%s] video %s '%s': clipping %.0f-%.0f min (%s)", name, vid, str(info.get("title", ""))[:60],
                     start / 60, (start + win) / 60, "most replayed part" if peaks else "next part")
            f = download_section(f"https://www.youtube.com/watch?v={vid}", start, min(length, start + win),
                                 WORK / f"{name}-yt.mp4", fmt=YOUTUBE_FMT)
            state["videos_turn"] = (turn + k + 1) % len(chans)
            if f:
                return name, f, f"https://www.youtube.com/watch?v={vid}"
            return None                                # one download try per run
    state["videos_turn"] = (turn + 1) % len(chans)
    return None


def record_live(url: str, minutes: float, out: Path) -> Path | None:
    out.parent.mkdir(parents=True, exist_ok=True)
    sl = subprocess.Popen(["streamlink", "--stdout", "--loglevel", "error", url,
                           "720p,720p60,best"], stdout=subprocess.PIPE)
    ff = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", "pipe:0",
                         "-t", str(int(minutes * 60)), "-c", "copy", str(out)], stdin=sl.stdout)
    sl.kill()
    return out if ff.returncode == 0 and out.exists() and out.stat().st_size > 1_000_000 else None


def run(cfg: dict) -> None:
    b = cfg["batch"]
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    shutil.rmtree(WORK, ignore_errors=True)
    try:   # real view counts decide whose clips go first (never fails the run)
        from . import stats
        stats.adopt(cfg.get("stats", {}).get("adopt_posts", []))
        stats.refresh(cfg.get("stats", {}).get("extra_videos", []))
        review.PERFORMANCE = stats.channel_buckets()
        review.KIND_PERFORMANCE = {k: v for k, v in stats.channel_buckets(key="kind").items() if k}
        review.WINNER_WORDS = stats.winner_words()
        if review.WINNER_WORDS:
            log.info("title words of the top Shorts (posted first): %s", sorted(review.WINNER_WORDS))
        if review.KIND_PERFORMANCE:
            log.info("views so far by kind of clip: %s", review.KIND_PERFORMANCE)
        if review.PERFORMANCE:
            log.info("views so far (2 = above typical, 0 = below): %s", review.PERFORMANCE)
    except Exception as e:
        log.warning("could not read view counts: %s", e)
    try:   # today's original AI-voiced Short ([originals]), queued like any approved clip
        from . import originals
        originals.maybe_make(cfg, state)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, indent=2))
    except Exception as e:
        log.warning("original Short failed: %s", e)
    # 1) clips approved in earlier runs: post one right away, before any recording
    posted = review.post_batch(cfg, b["posts_per_run"], {})   # variety clips too: they are what gets views, no reason to wait for the end of the run
    # 2) clips an earlier run rendered but never got reviewed (it crashed or ran out of time)
    max_age = cfg["auto"]["max_age_hours"] * 3600
    for m in review.items("pending"):
        if cfg["auto"]["enabled"] and not m.get("ai_review") and time.time() - m["created"] < max_age:
            try:
                review.auto_review(m["id"], cfg)
            except Exception as e:
                log.warning("[%s] late review failed: %s", m["id"], e)
    posted = review.post_batch(cfg, b["posts_per_run"], posted, backups=False)

    sources: list[tuple[str, Path, str]] = []          # (channel, file, credit link)
    to_record: list[tuple[str, str]] = []              # (channel, live url)
    seen: set[str] = set()
    any_game = {c.lower() for c in b.get("any_game_channels", [])}
    topics: dict[str, str] = {}                        # channel -> "any" when it is not a GTA stream
    backfill_from = {c.lower() for c in b.get("backfill_channels", [])}
    # held clips never post: they must not stop the search for new ones
    queue_has_clips = any(not review.is_held(m, cfg) for m in review.items("approved"))

    for ch in cfg["stream"]["channels"]:               # list order = priority (biggest first)
        if len(sources) + len(to_record) >= b["max_channels"]:
            break
        name, url, twitch = parse_channel(ch)
        if name in seen:
            continue
        if float(state.get("skip_until", {}).get(name, 0)) > time.time():
            log.info("[%s] skipped (nothing usable last time)", name)
            continue
        meta = live_info(url)
        if meta is not None and b.get("only_gta", True) and not is_gta(meta):
            if name in any_game:   # top streamers: viral non-GTA moments (music reactions, IRL) are wanted too
                topics[name] = "any"
                log.info("[%s] live, not on GTA (%s) - recording for viral moments", name,
                         meta.get("category") or meta.get("title"))
            else:   # live on another game: don't spend the run clipping its VOD either
                log.info("[%s] live but not playing GTA (%s)", name, meta.get("category") or meta.get("title"))
                continue
        if twitch and meta is None:   # just-ended Twitch broadcast: clip the saved VOD
            # (while a stream is still live its VOD download hangs, so live channels are recorded instead)
            vod = latest_vod(name)
            backfill = (vod and name in backfill_from and not queue_has_clips and not _vod_timeouts
                        and vod["ended_ago"] < b.get("backfill_hours", 72) * 3600
                        and (vod["ended_ago"] >= b["recent_hours"] * 3600 or vod["id"] in state))
            if backfill:
                # Nothing waiting to post and this streamer's Shorts get views: go further back in their
                # latest broadcast, one window per run, walking from the end towards the start.
                back = float(state.get(vod["id"] + ":back",
                                       vod["duration"] - b["minutes"] * 60 if vod["id"] in state else vod["duration"]))
                start = max(0.0, back - b.get("backfill_minutes", b["minutes"]) * 60)   # shorter part: downloads in time
                if back - start >= b["min_new_minutes"] * 60:
                    log.info("[%s] queue is empty - older part of VOD %s: clipping %.0f-%.0f min",
                             name, vod["id"], start / 60, back / 60)
                    f = download_section(vod["url"], start, back, WORK / f"{name}.mp4")
                    state[vod["id"] + ":back"] = start      # also on failure: never retry the same window
                    if f:
                        topics[name] = "any"
                        sources.append((name, f, f"https://twitch.tv/{name}"))
                        seen.add(name)
                        continue
            elif vod and vod["ended_ago"] < b["recent_hours"] * 3600:
                done_until = float(state.get(vod["id"], 0))
                start = max(done_until, vod["duration"] - b["minutes"] * 60)
                if _vod_timeouts:
                    log.info("[%s] VOD skipped: an earlier VOD download got stuck this run", name)
                elif vod["duration"] - start >= b["min_new_minutes"] * 60:
                    log.info("[%s] VOD %s: clipping %.0f-%.0f min", name, vod["id"], start / 60, vod["duration"] / 60)
                    f = download_section(vod["url"], start, vod["duration"], WORK / f"{name}.mp4")
                    if not f and not _vod_timeouts and start >= 2700 and not done_until:
                        # the very end of a VOD is sometimes not downloadable (empty file): try the
                        # part 30 minutes earlier once before giving up on this broadcast
                        log.info("[%s] last part of the VOD gave nothing - trying 30 min earlier", name)
                        f = download_section(vod["url"], start - 1800, vod["duration"] - 1800, WORK / f"{name}.mp4")
                    if f:
                        state[vod["id"]] = vod["duration"]
                        # an ended broadcast's game is unknown and is almost never GTA 6 now: write its
                        # titles without "in GTA 6" (the reviewer was re-reviewing every one of these)
                        topics.setdefault(name, "any")
                        sources.append((name, f, f"https://twitch.tv/{name}"))
                        seen.add(name)
                        continue
                    if _vod_timeouts:   # don't spend 15 minutes on the same stuck VOD every run
                        state[vod["id"]] = vod["duration"]
        if meta is None:
            log.info("[%s] not live", name)
        else:
            to_record.append((name, url))
            seen.add(name)

    if to_record:   # live now: record all of them in parallel
        log.info("recording live for %s min: %s", b["live_record_minutes"], ", ".join(n for n, _ in to_record))
        results: dict[str, Path | None] = {}
        threads = [threading.Thread(target=lambda n=n, u=u: results.__setitem__(
            n, record_live(u, b["live_record_minutes"], WORK / f"{n}-live.ts"))) for n, u in to_record]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        links = dict(to_record)
        sources += [(n, f, links[n].removesuffix("/live")) for n, f in results.items() if f]

    try:   # one long YouTube video (podcast / interview / explainer) per run, on top of the streams
        picked = pick_video(cfg, state)
        if picked:
            sources.append(picked)
            topics[picked[0]] = "any"
    except Exception as e:
        log.warning("video source failed: %s", e)

    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2))

    from . import captions
    translate = {c.lower() for c in b.get("translate_channels", [])}
    for ch, f, link in sources:
        captions.TRANSLATE = ch.lower() in translate   # Darija / Arabic speech -> English captions
        if captions.TRANSLATE:
            log.info("[%s] non-English streamer: speech is translated to English captions", ch)
        try:
            metas = pipeline.process_vod(str(f), cfg, ch, None, source_label=link, topic=topics.get(ch, "gta"))
            # nothing usable at all (not in-game, AFK, sleeping): don't spend the next runs on this channel
            if metas and all(m.get("status") == "rejected" and int((m.get("ai_review") or {}).get("score", 10)) <= 3
                             for m in metas):
                hours = b.get("skip_hours_after_dud", 3)
                state.setdefault("skip_until", {})[ch] = time.time() + hours * 3600
                STATE.write_text(json.dumps(state, indent=2))
                log.info("[%s] nothing usable this run - skipping this channel for %s h", ch, hours)
        except Exception as e:
            log.exception("[%s] processing failed: %s", ch, e)
        f.unlink(missing_ok=True)
        posted = review.post_batch(cfg, b["posts_per_run"], posted, backups=False)   # gameplay clip ready: post now

    review.post_batch(cfg, b["posts_per_run"], posted)   # nothing posted yet: backups allowed
    review.cleanup(cfg)
    try:   # how the posted Shorts are doing (never fails the run)
        from . import stats
        stats.report(cfg)
    except Exception as e:
        log.warning("views report failed: %s", e)
    shutil.rmtree(WORK, ignore_errors=True)
