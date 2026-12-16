"""Playback eligibility when only the byte probe reveals the audio tracks."""

import unittest
from unittest.mock import AsyncMock, patch

from app import content_identity, picker, probe, vprobe


class ProbedAudioTests(unittest.IsolatedAsyncioTestCase):
    title = "tt0113568"
    dub = "https://video.invalid/dub"

    def setUp(self):
        self.tracks = {self.dub: ("it",)}
        self.releases = [{
            "name": "Stream",
            "url": self.dub,
            "behaviorHints": {"filename": "Ghost.in.the.Shell.1995.1080p.WEB-DL.mkv"},
        }]
        profile = content_identity.IdentityProfile(
            "movie", self.title, ("Ghost in the Shell",), frozenset({1995}))
        self.original = AsyncMock(return_value="ja")
        self.enterContext(patch.multiple(
            picker.meta, enabled=lambda: True, original_language=self.original,
            expected_runtime=AsyncMock(return_value=5400),
            identity_profile=AsyncMock(return_value=profile)))
        self.enterContext(patch.multiple(
            picker.sources, search_all=lambda: [picker.sources.FAST],
            start=lambda *_: None, get=self.search, peek=lambda *_: []))
        self.enterContext(patch.multiple(
            picker, _cache={}, _fast_verified={}, _stale_cache={}, _background={},
            _runtime_cache={}, _profile_tasks={}, _notice_until={}, AUDIO_GATE=True,
            _finish_in_background=AsyncMock(), _finish_slow=AsyncMock(), SLOW_VBR_N=0))
        self.enterContext(patch.object(picker.library, "enabled", return_value=False))
        self.enterContext(patch.object(picker.private_trackers, "enabled", return_value=False))
        self.enterContext(patch.object(probe, "probe", self.measure))
        self.enterContext(patch.object(probe, "_record"))

    async def search(self, source, *_args, **_kwargs):
        return self.releases if source == picker.sources.FAST else []

    async def measure(self, url, *_args, **_kwargs):
        return probe.ProbeResult(True, ttfb=0.1, speed_bps=20_000_000,
                                 audio_langs=self.tracks[url])

    async def test_dub_alone_cannot_win_either_picker(self):
        for select in (picker.pick, picker.pick_slow):
            with self.subTest(picker=select.__name__):
                self.assertEqual([], await select("movie", self.title))

    async def test_confirmed_dub_does_not_return_as_a_fallback(self):
        original = "https://video.invalid/original"
        self.releases.append({
            "name": "Stream",
            "url": original,
            "behaviorHints": {"filename": "Ghost.in.the.Shell.1995.720p.BluRay.mkv"},
        })
        self.tracks[original] = ("ja",)
        for select in (picker.pick, picker.pick_slow):
            with self.subTest(picker=select.__name__):
                rows = await select("movie", self.title)
                self.assertEqual([original], [row["url"] for row in rows])

    async def test_revalidation_revokes_the_shared_result(self):
        self.tracks[self.dub] = ()
        rows = await picker.pick("movie", self.title)
        self.assertEqual(self.dub, rows[0]["url"])
        self.tracks[self.dub] = ("it",)
        with patch.object(picker, "CACHE_REVERIFY_AFTER", 0):
            self.assertEqual([], await picker.pick("movie", self.title))
        self.assertEqual([], await picker.pick_slow("movie", self.title))

    async def test_two_measured_dubs_cannot_substitute_for_the_original(self):
        self.tracks[self.dub] = ("it", "fr")
        self.assertEqual([], await picker.pick("movie", self.title))

    async def test_untagged_track_alongside_a_dub_may_be_the_original(self):
        process = AsyncMock()
        process.communicate.return_value = (b'''{"streams": [
            {"codec_type":"audio","codec_name":"aac","tags":{"language":"ita"}},
            {"codec_type":"audio","codec_name":"aac"}
        ]}''', b"")
        with (patch.object(vprobe, "FFPROBE", "ffprobe"),
              patch("asyncio.create_subprocess_exec", return_value=process)):
            details = await vprobe.media_details_of(b"head")
        self.tracks[self.dub] = tuple(details.langs)
        rows = await picker.pick("movie", self.title)
        self.assertEqual([self.dub], [row["url"] for row in rows])

    async def test_english_among_multiple_tracks_is_acceptable(self):
        self.tracks[self.dub] = ("it", "en")
        rows = await picker.pick("movie", self.title)
        self.assertEqual(self.dub, rows[0]["url"])

    async def test_multi_label_with_incomplete_track_info_stays_eligible(self):
        self.releases[0]["behaviorHints"]["filename"] = (
            "Ghost.in.the.Shell.1995.MULTI.Italian.1080p.WEB-DL.mkv")
        self.tracks[self.dub] = ()
        rows = await picker.pick("movie", self.title)
        self.assertEqual(self.dub, rows[0]["url"])

    async def test_unknown_original_language_keeps_a_possible_original(self):
        self.original.return_value = None
        rows = await picker.pick("movie", self.title)
        self.assertEqual(self.dub, rows[0]["url"])

    async def test_disabled_audio_gate_keeps_the_dub(self):
        with patch.object(picker, "AUDIO_GATE", False):
            rows = await picker.pick_slow("movie", self.title)
        self.assertEqual(self.dub, rows[0]["url"])
