"""sources.get() must not swallow its caller's cancellation.

Field review (2026-10-15): get() caught CancelledError alongside TimeoutError
and returned normally, so a cancelled waiter looked like a finished one — a
timeout or shutdown above it never took effect.
"""

import asyncio
import unittest
from unittest.mock import patch

import httpx

from app import sources, wizard


class GetCancellationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for p in (patch.dict(sources._BASES, {"x:test": "https://addon.invalid"}),
                  patch.object(sources, "EXTRAS", ["x:test"]),
                  patch.object(sources, "_raw", {}),
                  patch.object(sources, "_inflight", {})):
            p.start()
            self.addCleanup(p.stop)

    def _slow_search(self, done: asyncio.Event):
        async def run(key, base, media, media_id, timeout):
            try:
                await asyncio.sleep(3600)
            finally:
                done.set()
        return patch.object(sources, "_run", side_effect=run)

    async def test_a_cancelled_caller_is_cancelled(self):
        done = asyncio.Event()
        with self._slow_search(done):
            waiter = asyncio.create_task(
                sources.get("x:test", "movie", "tt1", wait=30))
            await asyncio.sleep(0.05)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            # ...while the shared search itself carries on for other joiners.
            self.assertFalse(done.is_set())
            for t in list(sources._inflight.values()):
                t.cancel()

    async def test_the_shared_search_cancelled_under_us_is_an_answer(self):
        done = asyncio.Event()
        with self._slow_search(done):
            waiter = asyncio.create_task(
                sources.get("x:test", "movie", "tt1", wait=30))
            await asyncio.sleep(0.05)
            for t in list(sources._inflight.values()):
                t.cancel()
            self.assertEqual([], await waiter)

    async def test_a_timeout_is_still_an_answer(self):
        done = asyncio.Event()
        with self._slow_search(done):
            self.assertEqual([], await sources.get("x:test", "movie", "tt1",
                                                   wait=0.1))
            for t in list(sources._inflight.values()):
                t.cancel()


class EpisodePackSearchTests(unittest.IsolatedAsyncioTestCase):
    media_id = "tt1:1:2"
    digest = "a" * 40
    filename = "S01E02.mkv"
    pack_title = "Example Series Season 1"

    def setUp(self):
        self.base = wizard.comet_url([("torbox", "token")], base="https://comet.invalid")
        for p in (patch.dict("os.environ", {"FAST_BASE_URL": self.base}),
                  patch.dict(sources._BASES, {sources.FAST: self.base}),
                  patch.object(sources, "PUBLIC_TRACKERS_ENABLED", True),
                  patch.object(sources, "_raw", {}),
                  patch.object(sources, "_inflight", {}),
                  patch.object(sources, "_outcomes", {})):
            p.start()
            self.addCleanup(p.stop)

    def _stream_response(self):
        return httpx.Response(200, json={"streams": [{
            "url": f"{self.base}/playback/{self.digest}/1/2/1/2",
            "behaviorHints": {"filename": self.filename, "videoSize": 100},
        }]})

    def _pack_response(self):
        return httpx.Response(200, json={"data": [{
            "hash": self.digest, "name": self.pack_title,
            "files": [{"id": 2, "short_name": self.filename, "size": 100}],
        }]})

    async def _get(self):
        return await sources.get(sources.FAST, "series", self.media_id, wait=2)

    async def test_callers_share_the_episode_search_until_pack_enrichment_finishes(self):
        enriching = asyncio.Event()
        finish_enrichment = asyncio.Event()
        source_requests = []

        async def respond(request):
            if request.url.host == "comet.invalid":
                source_requests.append(request.url.path)
                return self._stream_response()
            enriching.set()
            await finish_enrichment.wait()
            return self._pack_response()

        second_started = asyncio.Event()

        async def join():
            second_started.set()
            return await self._get()

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(sources, "_client", client):
                first = asyncio.create_task(self._get())
                await asyncio.wait_for(enriching.wait(), timeout=2)
                second = asyncio.create_task(join())
                await second_started.wait()
                finish_enrichment.set()
                first_result, second_result = await asyncio.gather(first, second)
                cached_result = await self._get()

        self.assertEqual(1, len(source_requests))
        self.assertEqual(first_result, second_result)
        self.assertEqual(first_result, cached_result)
        self.assertEqual(self.pack_title, first_result[0]["_source_pack_title"])

    async def test_cancelled_enrichment_allows_a_new_search(self):
        enriching = asyncio.Event()
        cancelled = asyncio.Event()

        async def respond(request):
            if request.url.host == "comet.invalid":
                return self._stream_response()
            if cancelled.is_set():
                return self._pack_response()
            enriching.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport) as client:
            with patch.object(sources, "_client", client):
                first = asyncio.create_task(self._get())
                await asyncio.wait_for(enriching.wait(), timeout=2)
                await sources.shutdown()
                self.assertEqual([], await first)
                self.assertTrue(cancelled.is_set())
                self.assertEqual("cancelled", sources.outcome(
                    sources.FAST, "series", self.media_id)["state"])

        async with httpx.AsyncClient(transport=transport) as client:
            with patch.object(sources, "_client", client):
                result = await self._get()
        self.assertEqual(self.pack_title, result[0]["_source_pack_title"])

    async def test_enrichment_failure_allows_a_new_search(self):
        attempts = 0

        async def respond(request):
            nonlocal attempts
            if request.url.host == "comet.invalid":
                attempts += 1
                if attempts == 1:
                    return httpx.Response(200, json={"streams": [{"behaviorHints": 42}]})
                return self._stream_response()
            return self._pack_response()

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(sources, "_client", client):
                with self.assertRaises(AttributeError):
                    await self._get()
                result = await self._get()
        self.assertEqual(self.pack_title, result[0]["_source_pack_title"])


if __name__ == "__main__":
    unittest.main()
