"""First-run setup wizard — /setup, and what "/" shows until a source exists.

The settings page assumes an operator who can produce configured manifest URLs
and knows which of a dozen services matter; a non-technical user cannot. So the
wizard is a plain "do you have this?" checklist: every kind of source, mount,
automation and metadata provider is a card you switch on only if you have it,
paste its details, and the wizard live-tests each one and saves only what
passed. Nobody has to set up something they don't own.

Two shapes get special handling:

  * Debrid services. A configured Comet or StremThru URL is just base64 around
    a debrid key, so the wizard asks only "which debrid?" and mints both:
      - Comet: standard *padded* base64 of a minimal config (Comet's strict
        config check rejects urlsafe/unpadded); omitted fields take Comet's
        defaults, cachedOnly stays true.
      - StremThru Torz: URL-safe padded base64 of {indexers,stores,cached}.
    Both minted URLs are lane-tested (real streams for a universally-cached
    title) before being saved, so a typo'd key fails visibly.

  * Every other card maps 1:1 onto connections.test() — the same live checks
    behind the Settings "Test" buttons — and its fields onto config keys, so
    the wizard is a thin front-end over machinery that already exists. The lone
    exception is the custom-addon card, whose manifest URL is tested as a bare
    addon and stored into the EXTRA_ADDONS JSON list.

Setup requires a working source such as debrid, Usenet with a mount, Jellyfin,
MediaFusion or another addon. Metadata and automation alone cannot play video.
The player address test checks reachability from the container.
The operator should also test the link from the player.

The debrid/Comet/StremThru defaults point at the public deployments so a
docker-compose-only install works with zero self-hosted extras; self-hosters
override the bases in the collapsed "advanced" section.
"""

import asyncio
import base64
import html
import json
import logging
import os

import httpx

from app import adminui, config, settings_ui, uitheme

logger = logging.getLogger("stream-picker")

# The lane check searches a real title: a manifest fetch succeeds even with a
# wrong API key, but a cached-only search with a bad key comes back empty —
# so "streams found" is the only honest green light. Shawshank: ancient,
# universally cached on every debrid.
_CHECK_TITLE = "tt0111161"

ADDON_NAME = os.environ.get("ADDON_NAME", "Auto Stream")

COMET_PUBLIC = "https://comet.feels.legal"
STREMTHRU_PUBLIC = "https://stremthru.13377001.xyz"

# (id, label, stremthru store code, where to find the key)
DEBRIDS = [
    ("torbox", "TorBox", "tb", "https://torbox.app/settings"),
    ("realdebrid", "Real-Debrid", "rd", "https://real-debrid.com/apitoken"),
    ("alldebrid", "AllDebrid", "ad", "https://alldebrid.com/apikeys"),
    ("premiumize", "Premiumize", "pm", "https://www.premiumize.me/account"),
]
_ST_CODE = {sid: code for sid, _, code, _ in DEBRIDS}

# Each group is a complete route to playback. A Newznab endpoint by
# itself only finds releases, and a Jellyfin URL alone cannot log in.
_MOUNT = ("NZBDAV_URL", "NZBDAV_USER", "NZBDAV_PASS")
_SOURCE_GROUPS = (
    ("PUBLIC_TRACKERS_ENABLED", ("FAST_BASE_URL",)),
    ("PUBLIC_TRACKERS_ENABLED", ("STREMTHRU_BASE_URL",)),
    ("PUBLIC_TRACKERS_ENABLED", ("MEDIAFUSION_BASE_URL",)),
    ("USENET_ENABLED", ("NZB_INDEXERS", *_MOUNT)),
    ("JELLYFIN_ENABLED", ("JELLYFIN_URL", "JELLYFIN_USERNAME", "JELLYFIN_PASSWORD")),
    ("EASYNEWS_SOURCE", ("EASYNEWS_USER", "EASYNEWS_PASS")),
)
_SOURCE_KEYS = ("EXTRA_ADDONS", *(k for _, group in _SOURCE_GROUPS for k in group))


def _f(key: str, label: str, kind: str = "text", placeholder: str = "") -> dict:
    return {"key": key, "label": label, "kind": kind, "placeholder": placeholder}


# ── The optional "do you have this?" cards ────────────────────────────────
# Each card is a toggle that reveals its fields, is live-tested via
# connections.test(<test>), and — on success — has its field values saved.
# `source=True` marks the cards that actually yield streams (setup needs one).
# `test` is a connections.test service id; fields map onto config keys, except
# the custom-addon card (keys prefixed "__" are form-only, see _save_values).

SOURCE_CARDS = [
    dict(id="indexers", title="Usenet indexers", test="indexers", source=True,
         blurb="Newznab indexers you have accounts with. Switch on the InfiniDysk "
               "mount below too — the usenet lane needs both to play anything.",
         fields=[_f("NZB_INDEXERS", "Indexers", "indexers")]),
    dict(id="jellyfin", title="Jellyfin library", test="jellyfin", source=True,
         blurb="Plays titles you already own through Jellyfin's native API. "
               "Credentials are encrypted and never sent to the player.",
         fields=[_f("JELLYFIN_URL", "Server URL reachable by StreamPicker", "url",
                    "http://jellyfin:8096"),
                 _f("JELLYFIN_USERNAME", "Playback-only username"),
                 _f("JELLYFIN_PASSWORD", "Password", "secret")]),
    dict(id="mediafusion", title="MediaFusion", test="mediafusion", source=True,
         blurb="A broad community scraper. Slower first hit; widens the search.",
         fields=[_f("MEDIAFUSION_BASE_URL", "Manifest base URL", "url",
                    "https://mediafusion.example")]),
    dict(id="addon", title="Another Nuvio/Stremio addon", test="addon",
         source=True,
         blurb="Any addon that returns streams — paste its manifest URL.",
         fields=[_f("__name", "A name for it", "text", "My addon"),
                 _f("url", "Manifest URL", "url",
                    "https://addon.example/manifest.json")]),
]

HELPER_CARDS = [
    dict(id="nzbdav", title="InfiniDysk", test="nzbdav", source=False,
         blurb="Required for the usenet indexers above to play — it mounts "
               "each release so it streams without downloading. Set up both, "
               "or neither works.",
         fields=[_f("NZBDAV_URL", "Base URL", "url", "http://infinidysk:3000"),
                 _f("NZBDAV_USER", "WebDAV user", "text"),
                 _f("NZBDAV_PASS", "WebDAV password", "secret"),
                 _f("NZBDAV_API_KEY",
                    "API key (optional — shows the queue in the dashboard)",
                    "secret")]),
    dict(id="radarr", title="Radarr", test="radarr", source=False,
         blurb="Grabs missing movies on request.",
         fields=[_f("RADARR_URL", "Base URL", "url", "http://radarr:7878"),
                 _f("RADARR_API_KEY", "API key", "secret"),
                 _f("RADARR_QUALITY_PROFILE", "Quality profile (optional)",
                    "text", "HD-1080p")]),
    dict(id="sonarr", title="Sonarr", test="sonarr", source=False,
         blurb="Grabs missing series on request.",
         fields=[_f("SONARR_URL", "Base URL", "url", "http://sonarr:8989"),
                 _f("SONARR_API_KEY", "API key", "secret"),
                 _f("SONARR_QUALITY_PROFILE", "Quality profile (optional)",
                    "text", "HD-1080p")]),
    dict(id="jellyseerr", title="Jellyseerr", test="jellyseerr", source=False,
         blurb="Preferred path for requesting missing titles.",
         fields=[_f("JELLYSEERR_URL", "Base URL", "url",
                    "http://jellyseerr:5055"),
                 _f("JELLYSEERR_API_KEY", "API key", "secret")]),
]

META_CARDS = [
    dict(id="tmdb", title="TMDB", test="tmdb", source=False, recommended=True,
         key_url="https://www.themoviedb.org/settings/api",
         blurb="Better titles, languages and next-episode handling. Free.",
         fields=[_f("TMDB_API_KEY", "API key", "secret")]),
    dict(id="omdb", title="OMDb", test="omdb", source=False,
         key_url="https://www.omdbapi.com/apikey.aspx",
         blurb="Independent title / year / type corroboration. Free.",
         fields=[_f("OMDB_API_KEY", "API key", "secret")]),
    dict(id="tvdb", title="TVDB", test="tvdb", source=False,
         key_url="https://thetvdb.com/api-information",
         blurb="Season-rollover fallback for episode prefetch.",
         fields=[_f("TVDB_API_KEY", "API key", "secret")]),
]

ALL_CARDS = SOURCE_CARDS + HELPER_CARDS + META_CARDS
CARD_BY_ID = {c["id"]: c for c in ALL_CARDS}


def _has_source(settings: dict, submitted: dict | None = None) -> bool:
    """A new setup must complete at least one source it just checked."""
    def enabled(key):
        return settings.get(key, "1") == "1"

    if ((submitted is None or "EXTRA_ADDONS" in submitted)
            and settings.get("EXTRA_ADDONS")
            and (enabled("PUBLIC_TRACKERS_ENABLED") or enabled("HTTPS_STREAMS_ENABLED"))):
        return True
    for switch, keys in _SOURCE_GROUPS:
        if submitted is not None and not any(key in submitted for key in keys):
            continue
        if switch == "EASYNEWS_SOURCE" and not enabled("HTTPS_STREAMS_ENABLED"):
            continue
        if switch in ("USENET_ENABLED", "EASYNEWS_SOURCE") and not enabled("PROXY_PLAYBACK"):
            continue
        if enabled(switch) and all(settings.get(key, "").strip() for key in keys):
            return True
    return False


def needed() -> bool:
    from app import private_trackers
    if private_trackers.enabled():
        return False
    try:
        return not _has_source(config.validate_pending())
    except ValueError:
        # Keep the dashboard accessible if a hand edit broke the pending
        # configuration. Readiness and the restart endpoint report the error.
        return False


def comet_url(debrids: list[tuple[str, str]], base: str = COMET_PUBLIC) -> str:
    """(service id, api key) pairs -> configured Comet manifest base URL."""
    cfg = {"cachedOnly": True, "removeTrash": True,
           "debridServices": [{"service": s, "apiKey": k} for s, k in debrids]}
    b64 = base64.b64encode(json.dumps(cfg).encode()).decode()
    return f"{base.rstrip('/')}/{b64}"


def stremthru_url(debrids: list[tuple[str, str]],
                  base: str = STREMTHRU_PUBLIC) -> str:
    stores = [{"c": _ST_CODE[s], "t": k} for s, k in debrids if s in _ST_CODE]
    cfg = {"indexers": None, "stores": stores, "cached": True}
    b64 = (base64.urlsafe_b64encode(
        json.dumps(cfg, separators=(",", ":")).encode())
        .decode())        # padded: StremThru rejects unpadded (see debrid)
    return f"{base.rstrip('/')}/stremio/torz/{b64}"


def _clean_base(url: str) -> str:
    url = str(url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("server addresses must start with http:// or https://")
    return url


# Validate an API key against the debrid's own account endpoint. The lane
# search alone is not enough: Comet lists cached results without ever using
# the key (learned live — a fake TorBox key still returned 30+ streams), so
# a typo would configure a lane that only fails at play time.
async def _key_check(sid: str, key: str) -> dict:
    try:
        async with httpx.AsyncClient(follow_redirects=True) as c:
            if sid == "torbox":
                r = await c.get("https://api.torbox.app/v1/api/user/me",
                                headers={"Authorization": f"Bearer {key}"},
                                timeout=20)
                ok = r.status_code == 200 and r.json().get("success") is True
            elif sid == "realdebrid":
                r = await c.get("https://api.real-debrid.com/rest/1.0/user",
                                headers={"Authorization": f"Bearer {key}"},
                                timeout=20)
                ok = r.status_code == 200
            elif sid == "alldebrid":
                r = await c.get("https://api.alldebrid.com/v4/user",
                                params={"agent": "streampicker",
                                        "apikey": key}, timeout=20)
                ok = r.status_code == 200 and r.json().get("status") == "success"
            elif sid == "premiumize":
                r = await c.get("https://www.premiumize.me/api/account/info",
                                params={"apikey": key}, timeout=20)
                ok = r.status_code == 200 and r.json().get("status") == "success"
            else:
                return {"ok": False, "detail": "unknown service"}
        return ({"ok": True, "detail": "key accepted"} if ok else
                {"ok": False, "detail": "the service rejected this API key"})
    except Exception as e:
        return {"ok": False, "detail": f"could not reach the service "
                f"({type(e).__name__})"}


async def _lane_check(base: str) -> dict:
    """Prove a minted source URL actually produces streams for a title every
    debrid has cached. Details are user-facing; never include the URL (it
    embeds the key)."""
    try:
        async with httpx.AsyncClient(follow_redirects=True,
                                     headers={"User-Agent": "Stremio"}) as c:
            r = await c.get(f"{base}/stream/movie/{_CHECK_TITLE}.json",
                            timeout=45)
        if r.status_code != 200:
            return {"ok": False, "detail": f"HTTP {r.status_code}"}
        streams = r.json().get("streams") or []
        real = [s for s in streams
                if (s.get("url") or s.get("infoHash"))
                and "OBSOLETE" not in (s.get("description") or "")
                and not (s.get("name") or "").startswith("[❌]")]
        if not real:
            return {"ok": False, "detail": "reachable, but no streams came "
                    "back — double-check the API key"}
        return {"ok": True, "detail": f"{len(real)} streams found"}
    except Exception as e:
        return {"ok": False, "detail": type(e).__name__}


def _result(r) -> dict:
    if isinstance(r, BaseException):
        return {"ok": False, "detail": type(r).__name__}
    return {"ok": bool(r.get("ok")), "detail": str(r.get("detail", ""))[:200]}


def _parse_debrids(raw) -> list[tuple[str, str]]:
    out = []
    for d in raw or []:
        sid = str((d or {}).get("service", ""))
        key = str((d or {}).get("key", "")).strip()
        if sid not in _ST_CODE:
            raise ValueError(f"unknown debrid service: {sid[:24]}")
        if not key:
            raise ValueError(f"missing API key for {sid}")
        out.append((sid, key))
    return out


def _parse_cards(raw) -> list[tuple[dict, dict]]:
    """(card spec, {field key: value}) for every card that was toggled on and
    has at least one value. Unknown card ids are ignored (forward-compat)."""
    active = []
    for cid, submitted in (raw or {}).items():
        card = CARD_BY_ID.get(cid)
        if card is None:
            continue
        vals = {fld["key"]: str((submitted or {}).get(fld["key"], "")).strip()
                for fld in card["fields"]}
        if any(vals.values()):
            active.append((card, vals))
    return active


def _test_overrides(card: dict, vals: dict) -> dict:
    """What connections.test() gets. The custom addon is tested as a bare
    manifest URL; every other card's field keys already are config keys."""
    if card["id"] == "addon":
        return {"url": vals.get("url", "")}
    return {k: v for k, v in vals.items() if not k.startswith("__")}


def _merge_addon(name: str, url: str) -> str:
    """Append this addon to the EXTRA_ADDONS JSON list (de-duped by URL),
    leaving any addon the operator already configured in place."""
    existing = []
    raw = config.pending("EXTRA_ADDONS")
    if raw:
        try:
            loaded = json.loads(raw)
            existing = [it for it in loaded if isinstance(it, dict)]
        except ValueError:
            existing = []
    # The stored URL loses its manifest suffix during validation. Apply the
    # same normalization here so "Edit and retry" cannot append duplicates.
    url = url.strip().rstrip("/").removesuffix("/manifest.json").rstrip("/")
    existing = [it for it in existing if it.get("url") != url]
    existing.append({"name": name.strip() or url, "url": url})
    return json.dumps(existing, separators=(",", ":"))


def _save_values(card: dict, vals: dict) -> dict:
    """The config keys to persist for a card whose test passed."""
    if card["id"] == "addon":
        return {"EXTRA_ADDONS": _merge_addon(vals.get("__name", ""),
                                             vals.get("url", ""))}
    return {k: v for k, v in vals.items() if not k.startswith("__") and v}


async def apply(body: dict) -> dict:
    """Live-test every switched-on card and mint+test the debrid lanes, then
    save only what passed. Succeeds when at least one stream source came up;
    never echoes a key back."""
    from app import connections

    debrids = _parse_debrids(body.get("debrids"))
    active = _parse_cards(body.get("cards"))
    public = str(body.get("public_url") or "").strip()
    if not debrids and not active:
        raise ValueError("Switch on at least one service you have and "
                         "fill in its details.")
    # Validate the minting bases up front so malformed input fails fast.
    comet_base = _clean_base(body.get("comet_base") or COMET_PUBLIC)
    st_base = _clean_base(body.get("stremthru_base") or STREMTHRU_PUBLIC)

    # Round 1: debrid key checks and every card test — all independent.
    probes: dict = {}
    for sid, key in debrids:
        probes[("key", sid)] = _key_check(sid, key)
    for card, vals in active:
        probes[("card", card["id"])] = connections.test(
            card["test"], _test_overrides(card, vals))
    settled = await asyncio.gather(*probes.values(), return_exceptions=True)
    got = {k: _result(r) for k, r in zip(probes, settled)}

    results: dict = {}
    values: dict = {}

    for card, vals in active:
        res = got[("card", card["id"])]
        results[card["id"]] = res
        if res["ok"]:
            values.update(_save_values(card, vals))

    keys_ok = bool(debrids)
    for sid, _ in debrids:
        res = got[("key", sid)]
        results[sid] = res
        keys_ok = keys_ok and res["ok"]

    # Round 2: only mint and lane-test the torrent lanes if every debrid key
    # was accepted (Comet lists cached streams even with a bad key).
    if keys_ok:
        fast = comet_url(debrids, comet_base)
        torz = stremthru_url(debrids, st_base)
        lanes = await asyncio.gather(_lane_check(fast), _lane_check(torz),
                                     return_exceptions=True)
        results["comet"] = _result(lanes[0])
        results["stremthru"] = _result(lanes[1])
        if results["comet"]["ok"]:
            values["FAST_BASE_URL"] = fast
        if results["stremthru"]["ok"]:
            values["STREMTHRU_BASE_URL"] = torz

    settings = config.validate_pending()
    settings.update(values)
    if "NZB_INDEXERS" in values and (
            not all(settings.get(key) for key in _MOUNT)
            or ("nzbdav" in results and not results["nzbdav"]["ok"])):
        results["indexers"] = {
            "ok": False, "detail": "Connect InfiniDysk below to play Usenet results."}
        values.pop("NZB_INDEXERS")
    if not _has_source(settings, values):
        return {"ok": False, "results": results, "saved": []}

    if public:
        values["ADDON_PUBLIC_URL"] = public
    config.save(values)
    logger.info(f"wizard: configured {sorted(values)} "
                f"({len(debrids)} debrid service(s), {len(active)} card(s))")
    return {"ok": True, "results": results, "saved": sorted(values),
            "restart_needed": True}


_CSS = """
/* page-specific layout — tokens & common components live in uitheme.BASE_CSS */
body{padding-bottom:160px}
.blurb{color:var(--mut);font-size:13px;margin:-6px 0 12px;max-width:62ch}
.cards{grid-template-columns:repeat(auto-fill,minmax(min(310px,100%),1fr))}
.cards .card.on[data-card="indexers"],.cards .card:only-child{grid-column:1/-1}
.cards .card{padding:15px 16px;transition:border-color .15s,box-shadow .15s}
.cards .card.on{border-color:var(--accent);
box-shadow:0 0 0 1px var(--accent),var(--shadow)}
.chead{display:flex;justify-content:space-between;align-items:center;gap:10px}
.cname{font-weight:650;font-size:15px;display:flex;align-items:center}
.cname .badge{margin-left:8px}
.keylink{font-size:12px;white-space:nowrap}
.kfield{margin-top:12px}
.kfield[hidden]{display:none}
.kfield label,.flabel{display:block;font-size:11.5px;color:var(--mut);
margin:10px 0 4px}
.kfield .flabel:first-of-type{margin-top:0}
.cblurb{font-size:12px;color:var(--mut);margin:0 0 8px;line-height:1.45}
.cnote{font-size:11.5px;color:var(--mut);margin:7px 0 0;font-style:italic}
.hintlist{margin:6px 0 4px;padding-left:18px;font-size:12px;color:var(--mut)}
.hintlist li{margin:3px 0;line-height:1.45}
.hintlist code{font:11.5px var(--mono);background:var(--accent-soft);
border-radius:5px;padding:1px 5px;color:var(--fg)}
details.acc{margin-top:26px}
details.acc .card{margin-top:10px;padding:2px 16px 8px}
.later{margin-top:26px;font-size:13px;color:var(--mut)}
.gobar{position:fixed;left:50%;transform:translateX(-50%);bottom:18px;
display:flex;flex-direction:column;gap:8px;background:var(--card);
border:1px solid var(--line);border-radius:14px;padding:12px 18px;
box-shadow:var(--shadow2);z-index:50;min-width:min(340px,92vw);max-width:92vw}
.gorow{display:flex;align-items:center;gap:14px;justify-content:space-between}
.gomsg{font-size:13px;color:var(--mut)}
.gomsg b{color:var(--fg)}
.checks{display:none;flex-direction:column;gap:3px;font:12.5px var(--mono);
max-height:34vh;overflow:auto}
.checks.show{display:flex}
.checks .ok{color:var(--ok)}
.checks .bad{color:var(--bad)}
@media(max-width:680px){
 .gobar{width:92vw}
 .gorow{flex-wrap:wrap;gap:8px}
 .gomsg{width:100%}
}

"""

_JS = uitheme.RESTART_JS + """
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
$$('.swi').forEach(sw=>sw.addEventListener('change',()=>{
 const card=sw.closest('.card'),kf=card.querySelector('.kfield');
 card.classList.toggle('on',sw.checked);
 if(kf){kf.hidden=!sw.checked;
  if(sw.checked){const f=kf.querySelector('input,textarea');if(f)f.focus();}}
}));
const csrf=()=>document.querySelector('[data-csrf]').dataset.csrf;
async function post(url,body){
 const r=await fetch(url,{method:'POST',
  headers:{'Content-Type':'application/json','X-CSRF-Token':csrf()},
  body:JSON.stringify(body||{})});
 const data=await r.json().catch(()=>({}));
 if(!r.ok)throw new Error(data.detail||('HTTP '+r.status));
 return data;
}
function cardVals(card){
 const o={};
 card.querySelectorAll('[data-key]').forEach(el=>{
  const v=el.value.trim();if(v)o[el.dataset.key]=v;});
 return o;
}
function collect(){
 const debrids=$$('.card[data-service]').filter(c=>c.querySelector('.swi').checked)
  .map(c=>({service:c.dataset.service,
   key:c.querySelector('input[type=password]').value.trim()}));
 const cards={};
 $$('.card[data-card]').forEach(c=>{
  if(c.querySelector('.swi').checked){
   const v=cardVals(c);if(Object.keys(v).length)cards[c.dataset.card]=v;}});
 return {debrids,cards,public_url:$('#publicurl').value.trim(),
  comet_base:$('#cometbase').value.trim(),stremthru_base:$('#stbase').value.trim()};
}
const NICE={comet:'Torrent lane (Comet)',stremthru:'Torrent lane (StremThru)',
 torbox:'TorBox key',realdebrid:'Real-Debrid key',alldebrid:'AllDebrid key',
 premiumize:'Premiumize key',indexers:'Usenet indexers',jellyfin:'Jellyfin library',
 mediafusion:'MediaFusion',addon:'Custom addon',nzbdav:'InfiniDysk',radarr:'Radarr',
 sonarr:'Sonarr',jellyseerr:'Jellyseerr',tmdb:'TMDB',omdb:'OMDb',tvdb:'TVDB'};
function showChecks(results){
 const box=$('#checks');box.classList.add('show');
 box.innerHTML=Object.entries(results).map(([k,v])=>
  `<span class="${v.ok?'ok':'bad'}">${v.ok?'✓':'✗'} ${NICE[k]||k}`+
  `${v.ok?'':' — '+(v.detail||'failed').replace(/</g,'&lt;')}</span>`).join('');
}
let phase='setup';
$('#retrysetup').addEventListener('click',()=>{phase='setup';
 $('#retrysetup').hidden=true;$('#gobtn').textContent='Test and save again';
 $('#gomsg').textContent='Edit the failed services above, then retry.';});
$('#gobtn').addEventListener('click',async()=>{
 const btn=$('#gobtn'),msg=$('#gomsg');
 if(phase==='restart'){
  btn.disabled=true;msg.innerHTML='Restarting… this takes a few seconds.';
  let before;
  try{before=await bootStatus();
   await post('/api/settings/restart');}
  catch(e){msg.textContent='Restart failed: '+e.message+' Fix the settings and retry.';btn.disabled=false;return;}
  for(let i=0;i<60;i++){
   await new Promise(r=>setTimeout(r,2000));
   try{if(await restartApplied(before)){location.href='/';return;}}catch(e){}
  }
  msg.textContent='Restart was not confirmed. Check container logs and retry.';btn.disabled=false;return;
 }
 const body=collect();
 if(!body.public_url){
  $('#publicurl').focus();
  msg.textContent='Enter the server address your player can reach.';
  return;
 }
 const bad=v=>msg.innerHTML='<span style="color:var(--bad)">'+v+'</span>';
 if(body.debrids.some(d=>!d.key))
  return bad('Paste the API key for each debrid you switched on.');
 if(!body.debrids.length&&!Object.keys(body.cards).length)
  return bad('Switch on at least one service you have and fill in its details.');
 btn.disabled=true;msg.textContent='Testing your services…';
 try{
  const res=await post('/api/setup/apply',body);
  showChecks(res.results);
  if(res.ok){phase='restart';btn.textContent='Finish →';btn.disabled=false;
   const failed=Object.values(res.results).filter(v=>!v.ok).length;
   $('#retrysetup').hidden=!failed;
   msg.innerHTML=failed?'<b>Ready.</b> Saved what worked. Edit failed services and retry, or finish now.':'<b>All set.</b> One restart and your '+
    'addon links appear.';}
  else{btn.disabled=false;
   msg.innerHTML='<span style="color:var(--bad)">Nothing playable yet — '+
    'check your source details and the switches in Connect, then try again.</span>';}
 }catch(e){btn.disabled=false;
  msg.textContent='Could not save: '+e.message+'. Your entries are still here. Check the values and persistent storage, then retry; inspect container logs if it continues.';}
});

/* Public address: call it and see whether it lands back on this server.
   Unreachable is inconclusive (NAT loopback), so it reads as a warning. */
$('#pubtest').addEventListener('click',async()=>{
 const btn=$('#pubtest'),out=$('#pubres');
 const url=$('#publicurl').value.trim();
 if(!url){out.className='result';out.textContent=
  'Enter your LAN or HTTPS address first.';return;}
 btn.disabled=true;out.className='result';out.textContent='Calling it…';
 try{const r=await post('/api/settings/test/publicurl',
   {values:{ADDON_PUBLIC_URL:url}});
  out.className='result '+(r.ok?'ok':'bad');
  out.textContent=(r.ok?'✓ ':'✗ ')+r.detail;
 }catch(e){out.className='result bad';out.textContent=e.message;}
 btn.disabled=false;
});
"""


def _debrid_card(sid: str, label: str, key_url: str) -> str:
    return f"""<div class="card" data-service="{sid}">
 <div class="chead"><span class="cname">{html.escape(label)}</span>
  <input type="checkbox" class="swi" aria-label="I have {html.escape(label)}"></div>
 <div class="kfield" hidden><label>API key
  <a class="keylink" href="{html.escape(key_url)}" target="_blank"
     rel="noopener noreferrer">where is my key?</a></label>
  <input type="password" autocomplete="off" spellcheck="false"
         placeholder="paste your {html.escape(label)} API key"></div>
</div>"""


def _field_html(card_id: str, fld: dict) -> str:
    fid = f"{card_id}-{fld['key']}"
    label = html.escape(fld["label"])
    ph = html.escape(fld.get("placeholder", ""))
    key = html.escape(fld["key"])
    if fld["kind"] == "indexers":
        # Same row editor as /connect, wired by the shared ixeditor script.
        # Nothing is saved yet on first run, so it starts as one blank row.
        return (f'<label class="flabel">{label}</label>'
                f'{settings_ui._indexer_editor(fld["key"])}')
    if fld["kind"] == "multiline":
        control = (f'<textarea data-key="{key}" id="{fid}" rows="3" '
                   f'autocomplete="off" spellcheck="false" '
                   f'placeholder="{ph}"></textarea>')
    else:
        typ = {"secret": "password", "url": "url"}.get(fld["kind"], "text")
        control = (f'<input type="{typ}" data-key="{key}" id="{fid}" '
                   f'autocomplete="off" spellcheck="false" placeholder="{ph}">')
    return f'<label class="flabel" for="{fid}">{label}</label>{control}'


def _source_card(card: dict) -> str:
    fields = "".join(_field_html(card["id"], f) for f in card["fields"])
    badge = ('<span class="badge info">recommended</span>'
             if card.get("recommended") else "")
    blurb = (f'<p class="cblurb">{html.escape(card["blurb"])}</p>'
             if card.get("blurb") else "")
    key_link = ""
    if card.get("key_url"):
        key_link = (f'<a class="keylink" href="{html.escape(card["key_url"])}" '
                    f'target="_blank" rel="noopener noreferrer">'
                    f'where is my key?</a> ')
    return f"""<div class="card" data-card="{card['id']}">
 <div class="chead"><span class="cname">{html.escape(card['title'])}{badge}</span>
  <input type="checkbox" class="swi"
         aria-label="I have {html.escape(card['title'])}"></div>
 <div class="kfield" hidden>{blurb}{key_link}{fields}</div>
</div>"""


def render(*, active: str = "home") -> str:
    """The guided setup. ``active`` is the rail tab to light up: "home" when
    this is standing in for the home page on a fresh install, "" when it was
    reached deliberately at /setup (nothing in the rail is where you are)."""
    debrid_cards = "".join(_debrid_card(sid, label, key_url)
                           for sid, label, _, key_url in DEBRIDS)
    source_cards = "".join(_source_card(c) for c in SOURCE_CARDS)
    helper_cards = "".join(_source_card(c) for c in HELPER_CARDS)
    meta_cards = "".join(_source_card(c) for c in META_CARDS)
    address = config.pending("ADDON_PUBLIC_URL")
    if address == config.default("ADDON_PUBLIC_URL"):
        address = ""
    body = f"""
{uitheme.section("TORRENT LANES", "Debrid services")}
<p class="blurb">Where most streams come from. Switch on any you have — one is
enough — and the two torrent search lanes are built for you.</p>
<div class="cards">{debrid_cards}</div>

{uitheme.section("SOURCES", "More sources of streams")}
<p class="blurb">Optional. Any of these can stand in for — or add to — a
debrid.</p>
<div class="cards">{source_cards}</div>

{uitheme.section("AUTOMATION", "Usenet mount & automation")}
<p class="blurb">InfiniDysk is required for Usenet indexers. The other
helpers are optional.</p>
<div class="cards">{helper_cards}</div>

{uitheme.section("METADATA", "Metadata")}
<p class="blurb">Optional, all free. Better titles, languages, and
episode handling.</p>
<div class="cards">{meta_cards}</div>

{uitheme.section("INSTALL", "Player address")}
<div class="cards">
 <div class="card">
  <div class="kfield">
   <p class="cblurb">Enter the address your player and the Stream Picker container
    can both reach. Every install link and playback URL uses this address.</p>
   <ul class="hintlist">
    <li><b>At home</b> use this server’s LAN address and published port,
     e.g. <code>http://192.168.1.50:8011</code>. On a TV, localhost points to the TV.</li>
    <li><b>Away from home</b> use your reverse proxy or tunnel’s HTTPS address,
     e.g. <code>https://streams.example.com</code>.</li>
   </ul>
   <label class="flabel" for="publicurl">Server URL</label>
   <input type="url" id="publicurl" autocomplete="off" spellcheck="false"
          value="{html.escape(address)}" placeholder="http://192.168.1.50:8011" required>
   <div class="btnrow" style="margin-top:10px">
    <button type="button" class="btn ghost sm" id="pubtest">Test address</button>
    <span class="result" id="pubres"></span>
   </div>
   <p class="cnote">The test calls that address and checks it lands back here.
    If it can't, the address may still be fine — many routers won't route a
    local request to their own public name.</p>
  </div>
 </div>
</div>

<details class="acc"><summary><span class="acc-t">Advanced</span>
<span class="acc-hint">use different Comet / StremThru servers</span></summary>
 <div class="card">
  <div class="kfield"><label class="flabel" for="cometbase">Comet server</label>
   <input type="url" id="cometbase" value="{COMET_PUBLIC}"></div>
  <div class="kfield"><label class="flabel" for="stbase">StremThru server</label>
   <input type="url" id="stbase" value="{STREMTHRU_PUBLIC}"></div>
 </div></details>

<p class="later">You can change services in <a href="/connect">Connect</a>
and playback settings in <a href="/tune">Tune</a> at any time.</p>

<div class="gobar">
 <div id="checks" class="checks"></div>
 <div class="gorow"><span id="gomsg" class="gomsg">Takes about a minute.</span>
 <button id="retrysetup" class="btn" hidden>Edit and retry</button>
 <button id="gobtn" class="btn">Set up my streams</button></div>
</div>"""
    head_block = (
        "<div class='pagehead'><p class='eyebrow'>FIRST RUN</p>"
        "<h1>Set up your streams</h1>"
        "<p class='sub'>Switch on the things you actually have and fill in "
        "their details — leave the rest off. Each one is tested before it's "
        "saved. Enter your player address below. "
        "<a href='https://github.com/arah91-bit/StreamPicker/wiki/Setup-guide' "
        "target='_blank' rel='noopener noreferrer'>New here? See the illustrated guide</a>.</p></div>")
    return uitheme.shell(
        title="setup", name=ADDON_NAME, active=active,
        csrf=adminui.csrf_token(),
        body=head_block + body,
        head=f"<style>{_CSS}{settings_ui.INDEXER_CSS}</style>",
        scripts=f"<script>{settings_ui.INDEXER_JS}{_JS}</script>",
        robots="noindex,nofollow")
