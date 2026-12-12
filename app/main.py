import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import pathlib
import re
import secrets
import signal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse, Response)

from app import config

# Settings saved on the /settings dashboard overlay the env file. This must
# run BEFORE the imports below bake env vars into module constants — which is
# also why edits there only land on restart. See app/config.py.
_CONFIG_APPLIED = config.apply_env()
# Validate before importing modules that parse numbers into constants. A bad
# environment now fails with one actionable message instead of a traceback in
# an arbitrary picker/proxy module. Invalid saved files are quarantined by
# config.apply_env() so the service can recover on environment/defaults.
try:
    config.validate_pending()
except ValueError as exc:
    raise RuntimeError(f"invalid stream-picker configuration: {exc}") from exc

from app import (acquire, admin_auth, adminui, anime, connect_ui, connections,  # noqa: E402
                 dashboard, decode_health, display_caps, easynews, envref,
                 home_ui, library, loopwatch,
                 meta, picker, picks_ui,
                 private_trackers, private_ui, probe, prowlarr, proxy,
                 recs_mount, reputation, scrapers, source_health, source_ui,
                 sources, tbcache, telemetry, tune_ui, usenet, usenet_health,
                 vprobe, wizard)

NOTICE_FILE = pathlib.Path(__file__).parent / "static" / "notice.mp4"
NOTICE_THEATRICAL_FILE = (pathlib.Path(__file__).parent / "static"
                          / "notice_theatrical.mp4")

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
# httpx logs every request URL at INFO — those include debrid API keys
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("stream-picker")

SECRET = os.environ["ADDON_SECRET"]
ADDON_NAME = os.environ.get("ADDON_NAME", "Auto Stream")

_READY = False
_RESTART_TASK: asyncio.Task | None = None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _READY
    if _CONFIG_APPLIED:
        logger.info("config: %d setting(s) overlaid from config.json onto "
                    "the environment", _CONFIG_APPLIED)
    data_dir = config.ensure_storage()
    if await adminui.migrate_legacy():
        logger.info("admin: migrated explicit dashboard credentials to scrypt")
    proxy.load()
    loopwatch.start()
    await telemetry.startup()
    await private_trackers.startup()
    # Daily Picks runs in this process now. Its failure must not take the
    # playback path down with it: a broken recommendation build should cost
    # catalogs, never streams.
    recs_tasks = []
    try:
        recs_tasks = await recs_mount.startup()
    except Exception:
        logger.exception("recs: startup failed; catalogs unavailable, "
                         "streaming unaffected")
    _READY = True
    logger.info("startup complete; persistent data writable at %s", data_dir)
    try:
        yield
    finally:
        _READY = False
        logger.info("shutdown: draining background work and upstream clients")
        try:
            await recs_mount.shutdown(recs_tasks)
        except Exception:
            logger.exception("recs: shutdown cleanup failed")
        hooks = []
        names = []
        for name, module in (
            ("proxy", proxy), ("picker", picker), ("probe", probe),
            ("metadata", meta), ("library", library), ("acquire", acquire),
            ("video probe", vprobe), ("sources", sources), ("usenet", usenet),
            ("prowlarr", prowlarr), ("easynews", easynews),
            ("tbcache", tbcache), ("anime", anime),
            ("private trackers", private_trackers), ("loop watch", loopwatch),
        ):
            shutdown = getattr(module, "shutdown", None)
            if shutdown is not None:
                names.append(name)
                hooks.append(shutdown())
        client = getattr(connections, "_client", None)
        if client is not None:
            names.append("settings client")
            hooks.append(client.aclose())
        results = await asyncio.gather(*hooks, return_exceptions=True)
        # Proxy and HLS shutdown can emit final play records.
        await telemetry.shutdown()
        for name, result in zip(names, results):
            if isinstance(result, BaseException):
                logger.error("shutdown: %s cleanup failed: %s", name, result,
                             exc_info=(type(result), result,
                                       result.__traceback__))


app = FastAPI(lifespan=_lifespan)

# Every admin HTML page, including the pre-redesign paths that now redirect.
# These get no-store + the strict CSP below; keep new pages in sync here.
_ADMIN_PAGES = frozenset({
    "/", "/connect", "/tune", "/health/sources", "/setup", "/picks",
    "/private-trackers", "/private-trackers/setup",
    "/settings", "/connections", "/stats",
})


@app.middleware("http")
async def _log_request(request: Request, call_next):
    # Logs the real client (Caddy forwards X-Forwarded-For) and the User-Agent
    # so we can tell which app is actually hitting which endpoint — e.g. whether
    # Nuvio is querying /slow/ at all, vs. bots hitting the bare domain.
    loopwatch.note_request(request.method, _masked_path(request.url.path))
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if (request.url.path in _ADMIN_PAGES
            or request.url.path.startswith("/api/")):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
            "img-src 'self' data:; media-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
    client = adminui.client_ip(request) or "untrusted-forwarder"
    ua = (request.headers.get("user-agent") or "-")[:70]
    # The addon secret is a path segment — mask it so logs can't leak an
    # installable addon URL.  Proxy tokens are short-lived playback capabilities
    # and must be masked for the same reason.
    path = _masked_path(request.url.path)
    logger.info(f'req {client} "{request.method} {path}" '
                f'{resp.status_code} ua="{ua}"')
    return resp


# A Daily Picks viewer's personal addon token is as installable as the shared
# secret — it was logged in full on every catalog, manifest and stream request.
_VIEWER_TOKEN_RE = re.compile(
    r"^/[A-Za-z0-9_-]{16,}(?=/(?:manifest\.json|mobile/|slow/|stream/|"
    r"playback/|catalog/|collections\.json|refresh|"
    r"streaming-collection\.json|taste))")


def _masked_path(path: str) -> str:
    """A request path safe to log: no addon secret, no viewer token, no
    playback capability."""
    path = path.replace(SECRET, "<secret>")
    path = _VIEWER_TOKEN_RE.sub("/<token>", path)
    path = re.sub(r"^/proxy/[^/]+", "/proxy/<token>", path)
    path = re.sub(r"^/library/[^/]+", "/library/<token>", path)
    path = re.sub(r"^/private/[^/]+", "/private/<token>", path)
    return path

SLOW_NAME = os.environ.get("SLOW_ADDON_NAME", f"{ADDON_NAME} (Best Quality)")

MANIFEST = {
    "id": "org.streampicker.auto",
    "version": "1.0.0",
    "name": ADDON_NAME,
    "description": "Races debrid and direct usenet sources, verifies playback, "
                   "and puts a high-quality English/original-language stream "
                   "first.",
    "resources": [{"name": "stream", "types": ["movie", "series"],
                   "idPrefixes": ["tt"]}],
    "types": ["movie", "series"],
    "catalogs": [],
    "behaviorHints": {"configurable": False, "configurationRequired": False},
}

# The slow / best-quality sibling addon. Same process, same searches — it just
# waits for every source to finish and ranks harder (TRaSH-guides scoring)
# before answering, so install it alongside the fast one, not instead of it.
SLOW_MANIFEST = {
    **MANIFEST,
    "id": "org.streampicker.auto.slow",
    "name": SLOW_NAME,
    "description": "Waits for every source to finish, digs through all of "
                   "them, and returns the best quality that actually plays "
                   "(TRaSH-guides ranked). Slower to first answer; reuses the "
                   "fast picker's search so it won't double API calls.",
}


def _check(secret: str) -> None:
    if not secrets.compare_digest(secret, SECRET):
        raise HTTPException(status_code=404)


def _setup_local(request: Request) -> None:
    """First-run enrollment is always local, even if the dashboard is public."""
    if not adminui.is_local(request):
        raise HTTPException(status_code=404)


async def _admin(request: Request, *, mutation: bool = False) -> None:
    """Apply network, authentication, and (for writes) CSRF boundaries."""
    if adminui.setup_required():
        _setup_local(request)
        if request.url.path.startswith("/api/"):
            raise HTTPException(status_code=428,
                                detail="administrator setup required")
        raise HTTPException(status_code=307, headers={"Location": "/"})
    local_only = os.environ.get("DASHBOARD_LOCAL_ONLY", "1") not in (
        "0", "false", "no", "off", "")
    if local_only and not adminui.is_local(request):
        raise HTTPException(status_code=404)
    await adminui.require_auth(request)
    if mutation:
        adminui.require_csrf(request)


def _readiness() -> tuple[bool, str]:
    if not _READY:
        return False, "startup not complete"
    try:
        config.validate_pending()
    except ValueError as exc:
        return False, f"configuration invalid: {exc}"
    if not config.storage_ready():
        return False, "persistent data directory is not writable"
    return True, "ready"


@app.get("/health/live")
async def health_live():
    # `instance` is an opaque per-process nonce, not a secret — it lets the
    # public-URL check confirm the address it was given loops back to *this*
    # server rather than to some other host that happens to answer.
    return {"ok": True, "status": "alive", "instance": adminui.INSTANCE_ID}


@app.get("/health/ready")
async def health_ready():
    ok, detail = _readiness()
    return JSONResponse({"ok": ok, "status": detail},
                        status_code=200 if ok else 503)


@app.get("/health")
async def health():
    """Compatibility/readiness endpoint used by the container healthcheck."""
    return await health_ready()


SKIN_DIR = pathlib.Path(__file__).parent / "static" / "skins"


@app.get("/skin/{name}.jpg")
async def skin(name: str):
    """Backdrop art for the loud dashboard themes. Ungated like the notice
    video — it is decoration, discloses nothing, and a CSS background can't
    carry the admin session on every browser."""
    if name not in ("shark", "kdrama"):
        raise HTTPException(status_code=404)
    return FileResponse(SKIN_DIR / f"{name}.jpg", media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/notice.mp4")
async def notice():
    # The "being added" placeholder video the slow picker points at when it has
    # to send a title to Sonarr/Radarr. Ungated on purpose — it's not sensitive.
    return FileResponse(NOTICE_FILE, media_type="video/mp4",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/notice_theatrical.mp4")
async def notice_theatrical():
    # The "not out yet" placeholder shown when no proper digital release exists
    # (cam/theatrical only, or not aired) and nothing was sent to Sonarr/Radarr.
    return FileResponse(NOTICE_THEATRICAL_FILE, media_type="video/mp4",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/{secret}/manifest.json")
async def manifest(secret: str):
    # One route shape, two addons. `/{token}/manifest.json` from app/recs
    # compiles to this identical pattern, so the dispatch has to live here
    # rather than in a second registration that would never be reached.
    viewer = await recs_mount.viewer_for(secret, SECRET)
    if viewer:
        return await recs_mount.personal_manifest(secret)
    _check(secret)
    return MANIFEST


@app.get("/{secret}/mobile/manifest.json")
async def manifest_mobile(secret: str):
    _check(secret)
    return {**MANIFEST, "id": MANIFEST["id"] + ".mobile",
            "name": f"{ADDON_NAME} (Mobile)",
            "description": "Bandwidth-capped variant for phones/tablets: "
                           "1080p max, modest file bitrates."}


@app.get("/{secret}/slow/manifest.json")
async def manifest_slow(secret: str):
    if await recs_mount.viewer_for(secret, SECRET):
        return await recs_mount.personal_manifest(secret, "slow")
    _check(secret)
    return SLOW_MANIFEST


@app.get("/{secret}/slow/mobile/manifest.json")
async def manifest_slow_mobile(secret: str):
    _check(secret)
    return {**SLOW_MANIFEST, "id": SLOW_MANIFEST["id"] + ".mobile",
            "name": f"{SLOW_NAME} (Mobile)",
            "description": "Best-quality picker, bandwidth-capped for "
                           "phones/tablets: 1080p max, modest file bitrates."}


async def _streams(media: str, media_id: str, profile: str, slow: bool = False,
                   viewer: dict | None = None, request: Request | None = None):
    if media not in ("movie", "series"):
        return JSONResponse({"streams": []})
    # What the screen at the other end can render, if the player bothered to
    # say. Absent — every stock player — this is None and picking falls back to
    # the configured DV_REJECT / HDR_DEMOTE defaults, unchanged. Set before the
    # pick so the background finisher inherits it along with the context.
    caps = display_caps.parse(request.headers.get("x-display-caps")
                              if request is not None else None)
    display_caps.current_caps.set(caps)
    if caps is not None:
        logger.info(f"display caps for {media}/{media_id}: "
                    f"{display_caps.describe(caps)}")
    # Tag every probe this request spawns with what's being watched + which
    # picker, so the telemetry log can attribute a slow source to a title.
    # `viewer` is the Daily Picks token when the request came through someone's
    # personal addon — recorded as the token prefix only, which is enough to
    # group a household's plays without writing an installable secret to a log.
    telemetry.request_ctx.set(
        {"media": media, "media_id": media_id,
         "viewer": (viewer or {}).get("name") or "",
         "picker": ("slow" if slow else "fast") + ("/mob" if profile == "mobile" else "")})
    fn = picker.pick_slow if slow else picker.pick
    try:
        streams = await fn(media, media_id, profile)
    except Exception:
        logger.exception(f"pick failed for {media}/{media_id}")
        streams = []
    if streams and not streams[0].get("_private_action"):
        telemetry.record_served(streams[0])   # log real host/source before rewrite
    picker_label = ("slow" if slow else "fast") + ("/mob" if profile == "mobile" else "")
    streams = proxy.wrap(streams, media, media_id, picker_label,
                         viewer=(viewer or {}).get("name") or "",
                         viewer_key=recs_mount.viewer_key(viewer))  # → /proxy URLs
    streams = picker.binge_groups(streams, picker_label)
    return JSONResponse({"streams": picker.clean_output(streams)})


@app.get("/{secret}/stream/{media}/{media_id}.json")
async def stream(secret: str, media: str, media_id: str, request: Request):
    # A personal addon's stream request carries that viewer's token, which is
    # the whole reason catalogs and streams had to become one addon: it is the
    # only point where a play can be tied to a person.
    viewer = await recs_mount.viewer_for(secret, SECRET)
    if viewer:
        return await _streams(media, media_id, "full", viewer=viewer,
                              request=request)
    _check(secret)
    return await _streams(media, media_id, "full", request=request)


class DecodeFailureBody(BaseModel):
    """What one television could not play, in its own words."""
    device: str = ""
    vcodec: str = ""            # "h264-10bit", "av1", …
    acodecs: list[str] = []
    label: str = ""             # release name, for diagnosing the store later


@app.post("/{secret}/playback/decode-failure")
async def decode_failure(secret: str, body: DecodeFailureBody):
    """A player reporting a format its decoder refused.

    The proxy already infers rejection from traffic shape, but inference needs
    the player to *behave* like it is rejecting — silence, or a retry loop —
    and a hardware decoder that refuses a profile outright does neither. It
    reads the format, fails, and stops. Nothing about that is visible from the
    byte stream, which is why 10-bit AVC could keep being offered to a box that
    has never once managed it.

    Scoped to the reporting device: one APK now runs on several televisions and
    what they can decode differs, so a Shield refusing High 10 AVC must not stop
    an LG panel being offered it. Unsigned and unauthenticated beyond the addon
    secret, deliberately — the worst a forged report can do is demote a codec
    for one made-up device id, and a play credits it straight back.
    """
    if not await recs_mount.viewer_for(secret, SECRET):
        _check(secret)
    vcodec = (body.vcodec or "").strip().lower()[:40]
    acodecs = [a.strip().lower()[:40] for a in (body.acodecs or []) if a.strip()][:8]
    if not vcodec and not acodecs:
        return {"ok": False, "reason": "nothing reported"}
    decode_health.record_reject(acodecs, vcodec, label=(body.label or "")[:120],
                                device=(body.device or "").strip())
    logger.info("decode failure from device %s: v=%s a=%s (%s)",
                (body.device or "?")[:12], vcodec or "-",
                ",".join(acodecs) or "-", (body.label or "")[:60])
    return {"ok": True}


@app.get("/{secret}/mobile/stream/{media}/{media_id}.json")
async def stream_mobile(secret: str, media: str, media_id: str, request: Request):
    _check(secret)
    return await _streams(media, media_id, "mobile", request=request)


@app.get("/{secret}/slow/stream/{media}/{media_id}.json")
async def stream_slow(secret: str, media: str, media_id: str, request: Request):
    viewer = await recs_mount.viewer_for(secret, SECRET)
    if viewer:
        return await _streams(media, media_id, "full", slow=True,
                              viewer=viewer, request=request)
    _check(secret)
    return await _streams(media, media_id, "full", slow=True, request=request)


@app.get("/{secret}/slow/mobile/stream/{media}/{media_id}.json")
async def stream_slow_mobile(secret: str, media: str, media_id: str,
                             request: Request):
    _check(secret)
    return await _streams(media, media_id, "mobile", slow=True, request=request)


@app.api_route("/library/{token}", methods=["GET", "HEAD"])
async def library_playback(token: str, request: Request):
    """Opaque native-Jellyfin playback URL; credentials stay server-side."""
    return await library.serve(token, request)


@app.api_route("/library/{token}/master.m3u8", methods=["GET", "HEAD"])
async def library_transcode(token: str, request: Request):
    """The same capability for the transcode lane, spelled so that players
    recognise HLS from the URL (see library._mint)."""
    return await library.serve(token, request)


@app.api_route("/private/{token}", methods=["GET", "HEAD"])
async def private_playback(token: str, request: Request):
    """Opaque click-to-activate private torrent capability."""
    return await private_trackers.serve(token, request)


# ── local admin dashboard (clean paths, no secret; see _admin guard) ─────────
def _addon_links(request: Request) -> list[tuple[str, str]]:
    """Manifest URLs for every picker variant, ready to paste into the player
    (Nuvio, Stremio, or any Stremio-protocol client).
    Prefer the configured public URL; a plain-LAN install falls back to the
    address the dashboard itself was reached on."""
    base = (os.environ.get("ADDON_PUBLIC_URL") or "").rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    return [
        (ADDON_NAME, f"{base}/{SECRET}/manifest.json"),
        (SLOW_NAME, f"{base}/{SECRET}/slow/manifest.json"),
        (f"{ADDON_NAME} (Mobile)", f"{base}/{SECRET}/mobile/manifest.json"),
        (f"{SLOW_NAME} (Mobile)",
         f"{base}/{SECRET}/slow/mobile/manifest.json"),
    ]


@app.get("/")
async def dash_home(request: Request):
    if adminui.setup_required():
        _setup_local(request)
        return HTMLResponse(adminui.setup_page(ADDON_NAME))
    await _admin(request)
    if wizard.needed():
        # Fresh install with no stream source yet: the overview would be an
        # empty ledger, so the home tab walks through setup instead.
        return HTMLResponse(wizard.render())
    blocks = reputation.listing() + usenet_health.blocked_listing()
    return HTMLResponse(home_ui.render(await telemetry.load_async(),
                                       addons=_addon_links(request),
                                       blocks=blocks))


# New IA paths (Home / Connect / Tune / Health); the pre-redesign paths
# redirect so old bookmarks keep working.
@app.get("/connect")
async def connect_page(request: Request):
    await _admin(request)
    return HTMLResponse(connect_ui.render())


@app.get("/tune")
async def tune_page(request: Request):
    await _admin(request)
    return HTMLResponse(tune_ui.render())


@app.get("/health/sources")
async def health_page(request: Request, min_n: int = 3):
    # Nested under /health so the bare /health readiness JSON above keeps its
    # ungated contract for container healthchecks and external monitors.
    await _admin(request)
    blocks = reputation.listing() + usenet_health.blocked_listing()
    return HTMLResponse(dashboard.render(await telemetry.load_async(), blocks,
                                         min_n=min_n))


@app.get("/health/source/{name:path}")
async def source_page(request: Request, name: str):
    """One source's own page. The home-page warning names a source; landing
    that link on the full health dump leaves you to find it again yourself."""
    await _admin(request)
    return HTMLResponse(source_ui.render(name, await telemetry.load_async()))


@app.get("/connections")
async def connections_page(request: Request):
    await _admin(request)
    return RedirectResponse("/connect", status_code=301)


@app.get("/settings")
async def settings_page(request: Request):
    await _admin(request)
    return RedirectResponse("/tune", status_code=301)


@app.get("/stats")
async def stats(request: Request, min_n: int = 3):
    await _admin(request)
    return RedirectResponse(f"/health/sources?min_n={min_n}", status_code=301)


@app.get("/setup")
async def setup_wizard(request: Request):
    """The guided first-run setup; revisitable any time by URL."""
    await _admin(request)
    return HTMLResponse(wizard.render(active=""))


@app.post("/api/setup/apply")
async def setup_apply(request: Request):
    """Mint source URLs from the wizard's picks, live-test them, save what
    passed. Same mutation gate as every settings write."""
    await _admin(request, mutation=True)
    body = await _json_body(request)
    try:
        return await wizard.apply(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/admin/setup", status_code=201)
async def admin_setup(request: Request):
    """Create the one and only administrator account from a local browser."""
    _setup_local(request)
    if not adminui.setup_required():
        raise HTTPException(status_code=409,
                            detail="administrator account is already initialized")
    adminui.require_csrf(request)
    body = await _json_body(request)
    username = body.get("username")
    password = body.get("password")
    confirmation = body.get("confirmation")
    if not all(isinstance(v, str)
               for v in (username, password, confirmation)):
        raise HTTPException(status_code=400, detail="all account fields are required")
    if password != confirmation:
        raise HTTPException(status_code=400, detail="passwords do not match")
    try:
        username = await adminui.create_account(username, password)
    except admin_auth.AccountExistsError:
        raise HTTPException(status_code=409,
                            detail="administrator account is already initialized")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    logger.info("admin: first-run administrator account initialized")
    return {"ok": True, "username": username}


@app.get("/private-trackers")
async def private_trackers_page(request: Request):
    await _admin(request)
    metrics = telemetry.aggregate_private_trackers(
        await telemetry.load_async(kinds=("private_tracker",)))
    return HTMLResponse(private_ui.render(metrics))


@app.get("/picks")
async def picks_page(request: Request):
    """Per-viewer home-row configuration for the Daily Picks catalogs."""
    await _admin(request)
    setup_secret = os.environ.get("SETUP_SECRET", "")
    if not setup_secret:
        # Picks is a permanent nav item, so an install without it must land on
        # a page that explains itself rather than a raw 503 body.
        return HTMLResponse(picks_ui.render_unconfigured(), status_code=503)
    return HTMLResponse(picks_ui.render(setup_secret))


@app.get("/private-trackers/setup")
async def private_trackers_setup_page(request: Request):
    await _admin(request)
    return HTMLResponse(private_ui.render_setup())


@app.get("/api/private-trackers/status.json")
async def private_trackers_status(request: Request):
    await _admin(request)
    current = await private_trackers.status()
    current["metrics"] = telemetry.aggregate_private_trackers(
        await telemetry.load_async(kinds=("private_tracker",)))
    return current


@app.get("/api/private-trackers/indexers.json")
async def private_trackers_indexers(request: Request):
    await _admin(request)
    try:
        return {"ok": True, "indexers": await private_trackers.indexer_preferences()}
    except Exception as exc:
        return {"ok": False, "indexers": [], "detail": str(exc)[:200]}


@app.post("/api/private-trackers/save")
async def private_trackers_save(request: Request):
    await _admin(request, mutation=True)
    body = await _json_body(request)
    submitted = dict(body.get("values") or {})
    unknown = set(submitted) - set(private_ui.KEYS)
    if unknown:
        raise HTTPException(status_code=400, detail="unknown private setting")
    try:
        return config.save(submitted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/private-trackers/test")
async def private_trackers_test(request: Request):
    await _admin(request, mutation=True)
    body = await _json_body(request)
    submitted = dict(body.get("values") or {})
    unknown = set(submitted) - set(private_ui.KEYS)
    if unknown:
        raise HTTPException(status_code=400, detail="unknown private setting")
    # Blank secret fields mean "use the stored secret", exactly like Save.
    for key in ("PRIVATE_PROWLARR_API_KEY", "PRIVATE_QBITTORRENT_PASSWORD",
                "PRIVATE_RQBIT_PASSWORD", "PRIVATE_RQBIT_VPN_API_KEY"):
        if not submitted.get(key):
            submitted[key] = config.pending(key)
    return await private_trackers.test_connections(submitted)


@app.get("/api/stats.json")
async def stats_json(request: Request, min_n: int = 3):
    await _admin(request)
    recs = await telemetry.load_async()
    return {
        "records": len(recs),
        "by_source": telemetry.aggregate(recs, "src", min_n=min_n),
        "by_debrid": telemetry.aggregate(recs, "debrid", min_n=min_n),
        "by_group": telemetry.aggregate(recs, "grp", min_n=min_n),
        "nzb_indexers": usenet_health.indexer_listing(),
        "nzb_blocked": usenet_health.blocked_listing(),
        "nzb_failure_samples": telemetry.aggregate_usenet_failures(recs),
        "cache": telemetry.aggregate_cache(recs),
    }


@app.post("/api/unblock")
async def unblock(request: Request, sig: str):
    await _admin(request, mutation=True)
    if sig.startswith("nzb:"):
        usenet_health.unblock(sig)
    else:
        reputation.unblock(sig)
    return RedirectResponse(url="/health/sources", status_code=303)


@app.post("/api/source/dismiss")
async def source_dismiss(request: Request, name: str):
    await _admin(request, mutation=True)
    source_health.dismiss(name)
    return RedirectResponse(url=f"/health/source/{quote(name)}", status_code=303)


@app.post("/api/source/block")
async def source_block(request: Request, name: str):
    await _admin(request, mutation=True)
    source_health.block(name)
    return RedirectResponse(url=f"/health/source/{quote(name)}", status_code=303)


@app.post("/api/source/clear")
async def source_clear(request: Request, name: str):
    await _admin(request, mutation=True)
    source_health.clear(name)
    return RedirectResponse(url=f"/health/source/{quote(name)}", status_code=303)


@app.post("/api/decode/clear")
async def decode_clear(request: Request, key: str):
    await _admin(request, mutation=True)
    from app import decode_health
    decode_health.clear(key)
    return RedirectResponse(url="/health/sources", status_code=303)


@app.post("/api/nzb-indexer/clear")
async def nzb_indexer_clear(request: Request, name: str):
    await _admin(request, mutation=True)
    usenet_health.clear_fetch_health(name)
    return RedirectResponse(url="/health/sources", status_code=303)


_BOOT_ID = secrets.token_hex(16)


@app.get("/api/settings/status.json")
async def settings_status(request: Request):
    await _admin(request)
    return {"playing": proxy.active_streams(), "boot_id": _BOOT_ID,
            "restart_pending": config.restart_pending()}


@app.get("/api/admin/csrf")
async def admin_csrf(request: Request):
    """Issue the process-local mutation token to an authenticated operator."""
    await _admin(request)
    return {"csrf_token": adminui.csrf_token()}


@app.post("/api/settings/save")
async def settings_save(request: Request):
    await _admin(request, mutation=True)
    body = await _json_body(request)
    try:
        return config.save(dict(body.get("values") or {}))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/settings/test/{service}")
async def settings_test(service: str, request: Request):
    await _admin(request, mutation=True)
    body = await _json_body(request)
    try:
        return await connections.test(service, dict(body.get("values") or {}))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/settings/scrapers")
async def settings_scrapers(request: Request):
    """Save the unified Sources catalog: mint every enabled scraper engine from
    the central debrid key and rewrite the runtime source keys (FAST_BASE_URL /
    STREMTHRU_BASE_URL / MEDIAFUSION_BASE_URL / EXTRA_ADDONS + SCRAPERS),
    clearing the keys of engines toggled off. A blank debrid key keeps the
    stored one; dry_run only tests the keys. Persists through config.save so the
    rewritten (secret) URLs are encrypted at rest. Never echoes a key back."""
    await _admin(request, mutation=True)
    body = await _json_body(request)
    try:
        res = await scrapers.apply(
            config.pending("FAST_BASE_URL"),
            config.pending("STREMTHRU_BASE_URL"),
            config.pending("MEDIAFUSION_BASE_URL"),
            config.pending("EXTRA_ADDONS"),
            body.get("debrids"),
            body.get("engines"),
            prowlarr_submitted=body.get("prowlarr"),
            prowlarr_url=config.pending("PROWLARR_URL"),
            prowlarr_key=config.pending("PROWLARR_API_KEY"),
            easynews_submitted=body.get("easynews"),
            easynews_user=config.pending("EASYNEWS_USER"),
            easynews_pass=config.pending("EASYNEWS_PASS"),
            mf_api_password=config.pending("MEDIAFUSION_API_PASSWORD"),
            dry_run=bool(body.get("dry_run")))
        values = res.pop("values", None)
        clears = res.pop("clears", None)
        if values:
            config.save(values)
        if clears:
            config.clear(clears)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if values or clears:
        res["restart_needed"] = config.restart_pending()
    return res


@app.get("/api/settings/export.env")
async def settings_export(request: Request):
    # The current effective config as a ready-to-edit .env (secrets redacted).
    await _admin(request)
    return PlainTextResponse(
        envref.current_dotenv(),
        headers={"Content-Disposition":
                 "attachment; filename=stream-picker.env"})


@app.post("/api/settings/restart")
async def settings_restart(request: Request):
    # SIGTERM lets Uvicorn stop accepting work and execute the lifespan cleanup;
    # the container's restart policy then brings the process back with new config.
    await _admin(request, mutation=True)
    try:
        config.validate_pending()
    except ValueError as exc:
        raise HTTPException(status_code=409,
                            detail=f"configuration cannot restart: {exc}")
    global _RESTART_TASK
    if _RESTART_TASK is None or _RESTART_TASK.done():
        _RESTART_TASK = asyncio.create_task(_signal_restart())
    logger.info("settings: graceful restart requested")
    return {"ok": True}


async def _json_body(request: Request, limit: int = 256 * 1024) -> dict:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="application/json required")
    declared = request.headers.get("content-length", "")
    if declared:
        try:
            if int(declared) > limit:
                raise HTTPException(status_code=413, detail="request body too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid Content-Length")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="request body too large")
    try:
        value = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid JSON") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="JSON object required")
    return value


async def _signal_restart() -> None:
    await asyncio.sleep(0.6)  # allow the JSON response to reach the browser
    os.kill(os.getpid(), signal.SIGTERM)


@app.api_route("/proxy/{token}", methods=["GET", "HEAD"])
async def proxy_stream(token: str, request: Request):
    # No secret gate: the token itself is an unguessable capability, and the
    # player must fetch it without our addon secret.
    return await proxy.serve(token, request)


@app.get("/proxy/{token}/standby.json")
async def proxy_standby(token: str):
    # The same capability as the stream itself: whoever may play it may ask
    # what to switch to. Read by a player that wants to re-open a different
    # copy at the same timestamp after a stall or an error.
    answer = proxy.standby(token)
    if answer is None:
        return JSONResponse({"standby": []}, status_code=410,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


@app.post("/proxy/{token}/warm")
async def proxy_warm(token: str):
    # The same capability again: whoever may play it may ask for it to be got
    # ready. Answers at once; the start gate, tail warm and a short read-ahead
    # run server-side and never judge a release (see proxy.warm).
    status, body = proxy.warm(token)
    headers = {"Cache-Control": "no-store"}
    if status == 204:
        return Response(status_code=204, headers=headers)
    if status == 429:
        headers["Retry-After"] = str(body.get("retry_after", 30))
    return JSONResponse(body, status_code=status, headers=headers)


@app.api_route("/proxy/{token}/hls", methods=["GET", "HEAD"])
async def proxy_hls(token: str, request: Request):
    # HLS sub-resources (variants, segments, keys) rewritten into the playlist
    # by app.hlsproxy; each URL carries an HMAC binding it to this token, so
    # this cannot be used as an open proxy.
    return await proxy.serve_hls(token, request)


# ── Daily Picks (app/recs) ───────────────────────────────────────────────
# Registered last so every route stream-picker owns — including the two shapes
# it dispatches, /{secret}/manifest.json and /{secret}/stream/… — is already in
# the table and wins the match. Anything app/recs adds here is a path this
# service does not otherwise serve.
try:
    _RECS_ROUTES = recs_mount.attach(app)
    logger.info("recs: mounted %d Daily Picks routes", _RECS_ROUTES)
except Exception:
    # Same contract as its startup below, moved to import time: app/recs reads
    # its own required keys (TMDB, Trakt) at module import, so an install that
    # has not configured Daily Picks would otherwise fail to boot at all —
    # catalogs taking streaming down with them.
    _RECS_ROUTES = 0
    logger.exception("recs: mount failed; catalogs unavailable, "
                     "streaming unaffected")
