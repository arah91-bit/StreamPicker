"""Shared upstream search layer.

Both addons served by this process — the fast picker and the slow "best
quality" picker — go through here to reach their shared upstream sources.
This module is the single choke point that guarantees a given title is
searched *at most once* per TTL, no matter how many addons, retries, or
household viewers ask for it at the same moment. That is the whole reason
the slow picker can exist without doubling API calls and tripping upstream
rate limits: it does not run its own searches in parallel with the fast
picker; it joins the fast picker's search and waits for it to finish.

Mechanics: each (source, media, media_id) has one registry-owned asyncio
task. Callers never hold or cancel that task — they *join* it (shielded)
for as long as they're willing to wait. When a caller gives up early (the
fast picker bailing after its fast-lane hit, or a deadline), the underlying
search keeps running and caches its raw result, so a later joiner or the
slow picker gets it for free.
"""

import asyncio
import json
import logging
import os
import re
import time

import httpx

from app import pack_member, easynews, prowlarr, telemetry, usenet

logger = logging.getLogger("stream-picker")

PUBLIC_TRACKERS_ENABLED = (os.environ.get("PUBLIC_TRACKERS_ENABLED") or "1") \
    .strip().lower() not in ("", "0", "false", "no", "off")
HTTPS_STREAMS_ENABLED = (os.environ.get("HTTPS_STREAMS_ENABLED") or "1") \
    .strip().lower() not in ("", "0", "false", "no", "off")

FAST, STREMTHRU, MEDIAFUSION = "fast", "stremthru", "mediafusion"
# Direct usenet lane (app.usenet): our own Newznab searches + nzbdav mounts,
# not an HTTP addon — _run special-cases it, but it shares the same registry so
# a title is searched/mounted at most once per TTL across both pickers.
NZB = "nzb"
# Native Prowlarr lane (app.prowlarr): our own Prowlarr search + debrid resolve,
# also internal (not an HTTP addon) and, like NZB, slow (Prowlarr live-scrapes).
PROWLARR = "prowlarr"
# Easynews lane (app.easynews): our own Easynews search, answering with files
# that are already assembled and served over plain HTTPS. Internal like NZB and
# PROWLARR, but the opposite of them in cost — search and first byte are both
# sub-second — so it races in the fast lane rather than trailing the slow one.
EASYNEWS = "easynews"
_SOURCE_TRUST_KEY = "_source_trust"
_NZB_TRUST_SENTINEL = object()

_TORZ_MARKER = "/stremio/torz/"
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


def _torz_padded(url: str) -> str:
    """A StremThru Torz URL with its config segment's base64 padding restored.

    StremThru decodes that segment with Go's padded URL alphabet, and the
    builders here used to strip the padding — so a saved URL whose JSON length
    is not a multiple of 3 got HTTP 500 "illegal base64 data at input byte N"
    on every request. Repairing it on load means a URL
    saved by an older build works without anyone re-saving it."""
    i = url.find(_TORZ_MARKER)
    if i == -1:
        return url
    head, rest = url[:i + len(_TORZ_MARKER)], url[i + len(_TORZ_MARKER):]
    seg, sep, tail = rest.partition("/")
    if seg and len(seg) % 4 and _B64URL_RE.fullmatch(seg):
        seg += "=" * (-len(seg) % 4)
    return head + seg + sep + tail


_BASES = {
    FAST: (os.environ.get("FAST_BASE_URL") or "").rstrip("/") or None,
    # StremThru Torz — the long-tail online source (replaced AIOStreams). Its
    # crowdsourced public hash index + TorBox cache-check answers fast (~2s) with
    # deep coverage, so it races alongside Comet in the fast lane, not just slow.
    STREMTHRU: _torz_padded(
        (os.environ.get("STREMTHRU_BASE_URL") or "").rstrip("/")) or None,
    # Broad debrid-safe source: on-demand scrape of the public-only Prowlarr.
    # First hit for a title live-scrapes (~20s) then caches, so it feeds the
    # slow/quality build and later fast requests, not the first fast answer.
    MEDIAFUSION: (os.environ.get("MEDIAFUSION_BASE_URL") or "").rstrip("/") or None,
    NZB: "internal" if usenet.enabled() else None,
    PROWLARR: "internal" if prowlarr.enabled() else None,
    EASYNEWS: "internal" if easynews.enabled() else None,
}

# httpx request timeout per source — how long the *underlying* search may run,
# independent of how long any one caller chooses to wait for it.
_REQ_TIMEOUT = {
    FAST: float(os.environ.get("FAST_TIMEOUT", "8")),
    STREMTHRU: float(os.environ.get("STREMTHRU_TIMEOUT", "20")),
    # generous: the first hit for a title live-scrapes prowlarr-public + FlareSolverr
    MEDIAFUSION: float(os.environ.get("MEDIAFUSION_TIMEOUT", "60")),
}

# ── user-added player addons ─────────────────────────────────────────────────
# Any addon that serves /stream/{type}/{id}.json — AIOStreams, a usenet addon,
# a debrid catalog — can be plugged in from the dashboard. Each becomes a
# first-class online source keyed `x:<slug>`: it joins the same shared search,
# and its streams flow through the identical filter + playback-probe pipeline,
# so only *verified* results reach the player. Stored as a JSON list of
# {name, url} in EXTRA_ADDONS (managed by the settings dashboard).
EXTRA_TIMEOUT = float(os.environ.get("EXTRA_ADDON_TIMEOUT", "30"))
BUILTIN_ONLINE = [FAST, STREMTHRU, MEDIAFUSION]
EXTRAS: list[str] = []          # extra source keys, in configured order
EXTRA_META: list[dict] = []     # [{key, name, url}] for the dashboard


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "addon"


def _base_of(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.endswith("/manifest.json"):
        url = url[:-len("/manifest.json")].rstrip("/")
    return url


def _load_extras() -> None:
    raw = (os.environ.get("EXTRA_ADDONS") or "").strip()
    if not raw:
        return
    try:
        items = json.loads(raw)
    except ValueError:
        logger.warning("EXTRA_ADDONS: invalid JSON — ignoring custom addons")
        return
    used: set[str] = set()
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        base = _torz_padded(_base_of(str(it.get("url", ""))))
        if not base.startswith(("http://", "https://")):
            continue
        name = str(it.get("name", "")).strip() or base
        slug, key, i = _slug(name), "", 2
        key = f"x:{slug}"
        while key in used:
            key = f"x:{slug}-{i}"
            i += 1
        used.add(key)
        _BASES[key] = base
        _REQ_TIMEOUT[key] = EXTRA_TIMEOUT
        EXTRAS.append(key)
        EXTRA_META.append({"key": key, "name": name, "url": base})
    if EXTRAS:
        logger.info(f"custom addons enabled: {', '.join(m['name'] for m in EXTRA_META)}")


_load_extras()


_LABELS = {FAST: "Comet", STREMTHRU: "StremThru", MEDIAFUSION: "MediaFusion",
           NZB: "Usenet", PROWLARR: "Prowlarr", EASYNEWS: "Easynews"}


def label(source: str) -> str:
    """The name a person knows a lane by."""
    if source in _LABELS:
        return _LABELS[source]
    meta = next((m for m in EXTRA_META if m["key"] == source), None)
    return meta["name"] if meta else str(source)


def search_all() -> list[str]:
    """Every source to search for a title, built-ins + user addons, that is
    actually configured. Easynews leads — it answers in well under a second with
    a directly playable file. The slow internal lanes (Prowlarr, then NZB) stay
    last."""
    return [k for k in [EASYNEWS, *BUILTIN_ONLINE, *EXTRAS, PROWLARR, NZB]
            if has(k)]


# Successful (non-empty) searches are reused for RAW_TTL. Empty results —
# usually a transient upstream hiccup rather than "this title truly has no
# sources" — are only briefly reused, enough to dedupe two addons opening the
# same title together, then re-searched.
RAW_TTL = float(os.environ.get("RAW_CACHE_TTL", str(6 * 3600)))
NEG_TTL = float(os.environ.get("RAW_NEG_TTL", "90"))

_client = httpx.AsyncClient(timeout=None, headers={"User-Agent": "Stremio"})

# (source, media, media_id) -> (finished_at, streams)
_raw: dict[tuple, tuple[float, list[dict]]] = {}
# (source, media, media_id) -> in-flight task (present only while running)
_inflight: dict[tuple, asyncio.Task] = {}
# Last terminal state is kept separately from the list-valued compatibility
# API.  An empty, successful search is materially different from an upstream
# failure: callers may still choose to display ``[]``, while diagnostics and
# acquisition policy can inspect this without guessing from the list length.
_outcomes: dict[tuple, dict] = {}


def has(source: str) -> bool:
    if _BASES.get(source) is None:
        return False
    if source == NZB:
        return True
    if source == EASYNEWS:
        # Its rows are direct HTTPS files, so the master gate for that output
        # lane applies — its own toggle is already folded into _BASES.
        return HTTPS_STREAMS_ENABLED
    if source in EXTRAS:
        # A custom addon may return both debrid/torrent and direct HTTPS rows;
        # search it while either output lane is enabled, then filter per row.
        return PUBLIC_TRACKERS_ENABLED or HTTPS_STREAMS_ENABLED
    return PUBLIC_TRACKERS_ENABLED


def _extra_is_tracker(stream: dict) -> bool:
    text = " ".join(str(stream.get(k) or "")
                    for k in ("name", "title", "description"))
    return bool(stream.get("infoHash") or telemetry.debrid_tag(text))


def _extra_allowed(stream: dict) -> bool:
    return (PUBLIC_TRACKERS_ENABLED if _extra_is_tracker(stream)
            else HTTPS_STREAMS_ENABLED)


def _fresh(hit: tuple[float, list[dict]]) -> bool:
    ts, streams = hit
    ttl = RAW_TTL if streams else NEG_TTL
    return (time.monotonic() - ts) < ttl


async def _run(key: tuple, base: str, media: str, media_id: str,
               timeout: float) -> list[dict]:
    source = key[0]
    t0 = time.monotonic()
    streams: list[dict] | None = None
    state = "failed"
    detail = ""
    try:
        if source == NZB:      # internal lane, not an HTTP addon
            # app.usenet owns its long-running search/mount job.  Do not wrap
            # it in this addon's ordinary HTTP timeout: doing so used to cancel
            # the coroutine before it installed its finisher and poison the
            # title as permanently "in progress".  streams() itself returns a
            # progressive snapshot after its configured early window.
            streams = await usenet.streams(media, media_id)
            nzb_state = usenet.outcome(media, media_id)
            state = str(nzb_state.get("state") or
                        ("ok" if streams else "empty"))
            detail = str(nzb_state.get("detail") or "")[:160]
        elif source == PROWLARR:   # internal lane, not an HTTP addon
            # app.prowlarr owns its long-running Prowlarr search + debrid
            # resolve; like NZB it is deliberately not wrapped in an HTTP
            # timeout and returns [] rather than raising.
            streams = await prowlarr.streams(media, media_id)
            pr_state = prowlarr.outcome(media, media_id)
            state = str(pr_state.get("state") or
                        ("ok" if streams else "empty"))
            detail = str(pr_state.get("detail") or "")[:160]
        elif source == EASYNEWS:   # internal lane, not an HTTP addon
            # app.easynews returns [] rather than raising, and is fast enough
            # that it needs no special deadline handling of its own.
            streams = await easynews.streams(media, media_id)
            en_state = easynews.outcome(media, media_id)
            state = str(en_state.get("state") or
                        ("ok" if streams else "empty"))
            detail = str(en_state.get("detail") or "")[:160]
        else:
            url = f"{base}/stream/{media}/{media_id}.json"
            r = await _client.get(url, timeout=timeout)
            r.raise_for_status()
            streams = r.json().get("streams") or []
            state = "ok" if streams else "empty"
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        detail = f" HTTP {status}" if status else ""
        logger.warning(f"upstream {source} failed: {type(e).__name__}{detail}")
        streams = []
        state = "failed"
        detail = f"{type(e).__name__}{detail}"
    assert streams is not None
    if source in EXTRAS:
        streams = [stream for stream in streams
                   if isinstance(stream, dict) and _extra_allowed(stream)]
    # Stremio stream objects have no public underscore-prefixed fields.  Strip
    # every such field from HTTP addons before adding our own provenance so an
    # upstream cannot forge picker verification, library identity, or direct-NZB
    # evidence.  The internal Usenet lane is in-process and keeps its private
    # mount/identity annotations.
    normalized: list[dict] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        if source == NZB:
            item = dict(stream)
            item[_SOURCE_TRUST_KEY] = _NZB_TRUST_SENTINEL
        elif source in (PROWLARR, EASYNEWS):
            # In-process lanes: keep our own annotations (there is no untrusted
            # upstream to strip), but they earn no NZB playability trust — every
            # link still goes through the normal playback probe. For Easynews
            # that is the whole point: its index says a file exists and what it
            # claims to be, never that the file plays or is the right content.
            item = dict(stream)
        else:
            item = {k: v for k, v in stream.items()
                    if not str(k).startswith("_")}
        item["_source_key"] = source
        normalized.append(item)
    streams = normalized
    if source == FAST and media == "series" and streams:
        token = dict(prowlarr._stores()).get("torbox")
        if token:
            await pack_member.enrich(_client, streams, base, token)
    # Cache + outcome update are atomic (no await between) so a concurrent
    # joiner sees either the running task or the terminal snapshot, never a gap.
    finished = time.monotonic()
    _raw[key] = (finished, streams)
    _outcomes[key] = {"state": state, "detail": detail,
                      "finished_at": finished}
    if len(_raw) > 800:
        old = next(iter(_raw))
        _raw.pop(old, None)
        _outcomes.pop(old, None)
    logger.info(f"shared {source} {media}/{media_id}: {len(streams)} streams "
                f"in {time.monotonic() - t0:.1f}s")
    telemetry.record_source_search(source, label(source), state, detail,
                                   time.monotonic() - t0, len(streams))
    return streams


def trusted_nzb(stream: dict) -> bool:
    """True only for an item normalized from the in-process Usenet lane."""
    return stream.get(_SOURCE_TRUST_KEY) is _NZB_TRUST_SENTINEL


def normalize_nzb(streams: list[dict]) -> list[dict]:
    """Stamp progressive results read directly from app.usenet as trusted."""
    out: list[dict] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        item = dict(stream)
        item["_source_key"] = NZB
        item[_SOURCE_TRUST_KEY] = _NZB_TRUST_SENTINEL
        out.append(item)
    return out


def _task(source: str, media: str, media_id: str) -> asyncio.Task | None:
    """Ensure a shared search task exists for this title/source and return it,
    or None if a fresh cached result already answers it. Starts a search only
    when neither a fresh cache entry nor an in-flight task exists — this is
    where double-searching is prevented."""
    base = _BASES.get(source)
    if not base or not has(source):
        return None
    key = (source, media, media_id)
    hit = _raw.get(key)
    if hit and _fresh(hit):
        return None
    task = _inflight.get(key)
    if task is None or task.done():
        def retire(finished: asyncio.Task) -> None:
            # Keep the search registered through enrichment and cache publication.
            # A done callback also covers cancellation before _run starts.
            if _inflight.get(key) is finished:
                _inflight.pop(key)
                if finished.cancelled():
                    _outcomes[key] = {"state": "cancelled", "detail": "task-cancelled",
                                      "finished_at": time.monotonic()}

        task = asyncio.create_task(
            _run(key, base, media, media_id, _REQ_TIMEOUT.get(source, 0.0)))
        _inflight[key] = task
        task.add_done_callback(retire)
    return task


def start(source: str, media: str, media_id: str) -> None:
    """Kick off (register) the shared search now without waiting. Lets slow
    sources like Usenet begin at t=0 while the caller works on something else.
    No-op if disabled or already fresh/running."""
    _task(source, media, media_id)


def peek(source: str, media: str, media_id: str) -> list[dict] | None:
    """Non-blocking: the raw streams if the search has finished, else None.
    Never starts or waits on a search."""
    if not has(source):
        return None
    hit = _raw.get((source, media, media_id))
    return hit[1] if hit and _fresh(hit) else None


def outcome(source: str, media: str, media_id: str) -> dict:
    """Return the last structured source state without changing list callers."""
    key = (source, media, media_id)
    task = _inflight.get(key)
    if task is not None and not task.done():
        return {"state": "running", "detail": "", "finished_at": 0.0}
    if source == NZB:
        live = usenet.outcome(media, media_id)
        if live.get("state") != "unknown":
            return live
    if source == PROWLARR:
        live = prowlarr.outcome(media, media_id)
        if live.get("state") != "unknown":
            return live
    if source == EASYNEWS:
        live = easynews.outcome(media, media_id)
        if live.get("state") != "unknown":
            return live
    return dict(_outcomes.get(key) or {
        "state": "unknown", "detail": "", "finished_at": 0.0})


def in_progress(media: str, media_id: str) -> bool:
    """Whether any shared source search for this title is still running."""
    return any(key[1:] == (media, media_id) and not task.done()
               for key, task in _inflight.items())


async def wait_complete(media: str, media_id: str, wait: float) -> bool:
    """Wait event-driven for this title's current source searches to drain.

    Tasks are shielded by ownership in this registry; timing out here merely
    detaches the waiter and never cancels a search another picker is using.
    The loop catches a task registered while an earlier snapshot was settling.
    """
    deadline = time.monotonic() + max(wait, 0.0)
    while True:
        tasks = [task for key, task in _inflight.items()
                 if key[1:] == (media, media_id) and not task.done()]
        if not tasks:
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        _, pending = await asyncio.wait(tasks, timeout=left,
                                        return_when=asyncio.ALL_COMPLETED)
        if pending:
            return False


def invalidate(media: str, media_id: str) -> int:
    """Drop completed URL-bearing source lists for one title.

    Result URLs can be signed and expire sooner than the six-hour catalog cache.
    A stale-result refresh uses retained release evidence to prioritize work, but
    needs each addon to mint current URLs. In-flight work remains shared and is
    never cancelled. Returns the number of completed cache entries removed.
    """
    keys = [key for key in _raw if key[1:] == (media, media_id)]
    for key in keys:
        _raw.pop(key, None)
    return len(keys)


async def get(source: str, media: str, media_id: str,
              wait: float) -> list[dict]:
    """Join the shared search and wait up to `wait` seconds for it. Returns
    whatever is available now (possibly []). Shielded, so a timeout here never
    cancels the underlying search — it keeps running and caches its result for
    the next joiner."""
    base = _BASES.get(source)
    if not base or not has(source):
        return []
    key = (source, media, media_id)
    hit = _raw.get(key)
    if hit and _fresh(hit):
        return hit[1]
    task = _task(source, media, media_id)
    if task is None:                      # became fresh between the checks
        return peek(source, media, media_id) or []
    try:
        return await asyncio.wait_for(asyncio.shield(task), max(wait, 0.1))
    except asyncio.TimeoutError:
        return peek(source, media, media_id) or []
    except asyncio.CancelledError:
        # Two different events arrive as the same exception. The shared search
        # being cancelled under us (shutdown, a reloader) is the search's
        # business: answer with what we have. *This caller* being cancelled is
        # not ours to swallow — doing so turned a cancelled waiter into a
        # normal return, which defeats every timeout and shutdown above it.
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        return peek(source, media, media_id) or []


async def shutdown() -> None:
    """Cancel registry-owned addon requests and close the shared HTTP client."""
    tasks = list(_inflight.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _inflight.clear()
    await _client.aclose()
