"""Corroborate episode-only Comet filenames against TorBox's cached file list."""
import asyncio
import re
from urllib.parse import urlsplit

_EP = re.compile(r"^s(\d{1,3})e(\d{1,4})(?=[. _-])", re.I)
_ROUTE = re.compile(r"/playback/([a-fA-F0-9]{40})/\d+/(\d+)/\d+/\d+$")


async def enrich(client, streams, base, token):
    groups = {}
    for stream in streams:
        hints = stream.get("behaviorHints") or {}
        name = hints.get("filename")
        if not isinstance(name, str) or not _EP.match(name):
            continue
        url = urlsplit(stream.get("url") or "")
        match = _ROUTE.search(url.path)
        if match and url.netloc == urlsplit(base).netloc:
            groups.setdefault(match[1].lower(), []).append((stream, int(match[2])))
    async def lookup(digest, candidates):
        response = await client.get("https://api.torbox.app/v1/api/torrents/checkcached",
                                    headers={"Authorization": "Bearer " + token},
                                    params={"hash": digest, "format": "list", "list_files": "true"},
                                    follow_redirects=False, timeout=3)
        response.raise_for_status()
        for pack in response.json().get("data") or []:
            if str(pack.get("hash")).lower() != digest:
                continue
            members = {f.get("id"): f for f in pack.get("files", [])}
            for stream, idx in candidates:
                member = members.get(idx, {})
                hints = stream["behaviorHints"]
                if (member.get("short_name") == hints["filename"]
                        and member.get("size") and member["size"] == hints.get("videoSize")):
                    stream["_source_pack_title"] = pack.get("name")
    await asyncio.gather(*(lookup(k, v) for k, v in list(groups.items())[:4]),
                         return_exceptions=True)


def qualified(profile, filename, label, pack):
    """Retain all episode checks; supply just the independently established series name."""
    if not isinstance(pack, str) or profile.media != "series" or label not in ("", filename):
        return None
    episode = _EP.match(filename)
    if not episode or tuple(map(int, episode.groups())) != (profile.season, profile.episode):
        return None
    # Multilingual pack names often put the international title after Cyrillic.
    # Require a complete series-title field immediately before the season tag.
    for alias in profile.aliases:
        pattern = (r"(?:^|\s{2,}|\s[/|]\s)" + re.escape(alias)
                   + r"\s*(?:[/|\[(]\s*)?(?:season|сезон|s)\s*0*\d+\b")
        if re.search(pattern, pack, re.I):
            return alias + " " + filename
    return None
