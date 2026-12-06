"""Compare bounded samples of verified vintage releases. Unknown evidence is neutral."""

import asyncio
import hashlib
import re
import statistics
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import vprobe

W, H = 160, 120
_SLOTS = asyncio.Semaphore(2)
_cache = OrderedDict()


def in_scope(profile):
    if not profile or not profile.years:
        return False
    if profile.premiere_month:
        return profile.premiere_month <= "2006-03"
    return min(profile.years) < 2006


def encode_key(s):
    torrent = str(s.get("infoHash") or "").lower()
    index = s.get("fileIdx")
    if (
        re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", torrent)
        and isinstance(index, int)
        and index >= 0
    ):
        return f"{torrent}:{index}"
    return hashlib.sha256(s["url"].encode()).hexdigest()


@dataclass(frozen=True)
class Frame:
    fingerprint: tuple
    strip: bool
    detail: float


def measure(frame):
    # Remove pillarboxing before measuring or comparing 4:3 and 16:9 encodes.
    rows = [frame[y : y + W] for y in range(0, W * H, W)]
    cols = [x for x in range(W) if max(row[x] for row in rows[4:-4:4]) > 30]
    if len(cols) < W // 2:
        return None
    rows = [row[cols[0] : cols[-1] + 1] for row in rows]
    while rows and max(rows[-1]) < 24:
        rows.pop()
    if len(rows) < 80:
        return None

    # A black matte or a fade changes row brightness uniformly. Count local
    # discontinuities after subtracting that common brightness change.
    def discontinuity(a, b):
        diffs = [x - y for x, y in zip(a, b)]
        center = statistics.median(diffs)
        return sum(abs(d - center) for d in diffs) / len(diffs)

    edges = [discontinuity(a, b) for a, b in zip(rows[-11:], rows[-10:])]
    strip = sum(e > max(8, 2 * statistics.median(edges[:6])) for e in edges[-4:]) >= 2
    middle = rows[8:-8]
    width = len(rows[0])
    # Block averages survive small crops and slight alignment differences.
    fingerprint = []
    for y in range(10):
        band = middle[y * len(middle) // 10:(y + 1) * len(middle) // 10]
        for x in range(14):
            left, right = x * width // 14, (x + 1) * width // 14
            fingerprint.append(sum(sum(row[left:right]) for row in band)
                               // (len(band) * (right - left)))
    fingerprint = tuple(fingerprint)
    if statistics.pstdev(fingerprint) < 18:
        return None
    # Normalize strong edge energy by total contrast to reduce exposure bias.
    gradients = [abs(a - b) for row in middle[::2] for a, b in zip(row, row[1:])]
    detail = sum(g * g for g in gradients) / max(1, sum(gradients))
    return Frame(fingerprint, strip, detail)


async def sample(source, second, local):
    formats = "mov,matroska,avi,mpegts,mpeg,mpegvideo,asf,flv"
    proc = await asyncio.create_subprocess_exec(
        vprobe._FFMPEG,
        "-v",
        "error",
        "-nostdin",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-format_whitelist",
        formats,
        "-protocol_whitelist",
        "file" if local else "http,https,tcp,tls",
        "-ss",
        str(second),
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        "fps=3,scale=160:120",
        "-frames:v",
        "3",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        data, _ = await asyncio.wait_for(proc.communicate(), 3)
    finally:
        await vprobe._terminate(proc)
    return [
        f
        for i in range(0, len(data) - W * H + 1, W * H)
        if (f := measure(data[i : i + W * H]))
    ]


async def inspect(s):
    from . import proxy

    key = encode_key(s)
    if key in _cache or not vprobe._FFMPEG:
        return
    url = s["url"]
    if urlsplit(url).scheme not in ("http", "https") or proxy._stream_is_hls(s):
        return
    digest = hashlib.sha256(url.encode()).hexdigest()
    files = list(Path(proxy.BUFFER_DIR).glob(f"url_{digest}*.bin"))
    source = max(files, key=lambda p: p.stat().st_size) if files else url
    async with _SLOTS:
        scenes = []
        for sec in (10, 95, 215):
            try:
                scenes.append(await sample(source, sec, bool(files)))
            except (OSError, asyncio.TimeoutError):
                scenes.append([])
        if sum(bool(scene) for scene in scenes) >= 2:
            _cache[key] = scenes
            if len(_cache) > 512:
                _cache.popitem(last=False)


def verdict(scenes):
    votes = [sum(f.strip for f in scene) * 2 > len(scene) for scene in scenes if scene]
    return -1 if sum(votes) >= 2 else 1 if len(votes) >= 2 and not any(votes) else 0


def compare(a, b):
    """Two matching scenes protect differently numbered stories and shared intros."""
    pairs = []
    for left, right in zip(a, b):
        matches = [
            (sum(abs(x - y) for x, y in zip(f.fingerprint, g.fingerprint)) / 140, f, g)
            for f in left
            for g in right
        ]
        if matches:
            distance, f, g = min(matches, key=lambda m: m[0])
            if distance < 13:
                pairs.append((f.detail, g.detail))
    if len(pairs) < 2:
        return 0
    if verdict(a) != verdict(b):
        return verdict(a) - verdict(b)
    if all(x > 1.15 * y for x, y in pairs):
        return 1
    if all(y > 1.15 * x for x, y in pairs):
        return -1
    return 0


def _story_label(stream):
    """An explicit story suffix, beyond just the show and an episode number."""
    filename = (stream.get("behaviorHints") or {}).get("filename", "")
    match = re.search(r"(?:\d+x\d+|s\d+e\d+)\s+-\s+(.+)\.[^.]+$", filename, re.I)
    return match.group(1).strip().casefold() if match else ""


def reorder(items, stream, compatible):
    # Only exchange comparable copies. Never move an unrelated story up
    # simply because another candidate was found to have tape damage.
    if not _cache:
        return
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = stream(items[i]), stream(items[j])
            if not a.get("url") or not b.get("url") or not compatible(a, b):
                continue
            left, right = _cache.get(encode_key(a)), _cache.get(encode_key(b))
            if left and right:
                preference = compare(right, left)
            elif _story_label(a) and _story_label(a) == _story_label(b):
                preference = (verdict(right) if right else 0) - (
                    verdict(left) if left else 0
                )
            else:
                preference = 0
            if preference > 0:
                items[i], items[j] = items[j], items[i]
