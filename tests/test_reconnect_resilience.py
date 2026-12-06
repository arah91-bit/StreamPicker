"""Reconnect budgets: how much failure a stream absorbs before it gives up.

Field-review case (2026-10-15). Three paths shared one weakness:

  * the buffered producer failed the whole entry on the first reconnect that
    did not answer — reproduced: a single connect blip ended a buffer at 50 %
    while the next request would have been served — and the rest of the film
    then degraded to a cold upstream fetch per range;
  * the direct paths counted reconnects per *stream*, never reset, so the
    fourth blip anywhere in a two-hour film ended it;
  * every retry fired back to back, so one hiccup could spend the budget.
"""

import asyncio
import os
import re
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app import proxy

TOTAL = 256 * 1024
HALF = TOTAL // 2
DATA = bytes(range(256)) * (TOTAL // 256)
DATA = b"\x1aE\xdf\xa3" + DATA[4:]


class _Resp:
    """A 206 from `start` that streams DATA, dropping after `fail_after` bytes."""

    def __init__(self, start: int, *, fail_after: int | None = None,
                 end: int | None = None, chunk: int = 4096):
        self.status_code = 206
        last = TOTAL - 1 if end is None else end
        self.headers = {"content-range": f"bytes {start}-{last}/{TOTAL}"}
        self._start, self._end = start, last + 1
        self._fail, self._chunk = fail_after, chunk
        self.closed = False

    async def aiter_raw(self):
        sent = 0
        for i in range(self._start, self._end, self._chunk):
            if self._fail is not None and sent >= self._fail:
                raise httpx.ReadError("connection reset")
            piece = DATA[i:min(i + self._chunk, self._end)]
            sent += len(piece)
            yield piece

    async def aclose(self):
        self.closed = True


def _cand(**kw):
    return dict({"u": "https://cdn.example/f.mkv", "sig": "file:" + "a" * 64,
                 "lbl": "1080p X", "dbr": "TB+", "need": 0, "rh": {},
                 "cid": "url:x"}, **kw)


class _Upstream:
    """A fake `_send` that honours the requested Range. Each call takes the
    next step of `plan`: "refuse" raises ConnectError, an int is a response
    that drops after that many bytes, None is a response that runs to the end."""

    def __init__(self, plan):
        self.plan, self.ranges = list(plan), []

    async def __call__(self, _cand, range_header):
        self.ranges.append(range_header)
        step = self.plan.pop(0) if self.plan else None
        if step == "refuse":
            raise httpx.ConnectError("refused")
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header or "bytes=0-")
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else None
        return _Resp(start, fail_after=step, end=end)


def _quick_backoff():
    """Keep the spacing in the code path without making the suite wait."""
    return patch("app.proxy._reconnect_delay", MagicMock(return_value=0.0))


async def _drain(agen, limit: float = 10.0) -> bytes:
    async def collect():
        return b"".join([c async for c in agen])
    return await asyncio.wait_for(collect(), limit)


class _EntryCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for p in (patch("app.proxy.reputation", MagicMock()),
                  patch("app.proxy.telemetry.record_buffer"),
                  patch("app.proxy.telemetry.record_play"),
                  patch("app.proxy.usenet_health")):
            p.start()
            self.addCleanup(p.stop)

    def entry(self, cand=None):
        cand = cand or _cand()
        e = proxy._Entry("url:x", os.path.join(self.dir.name, "f.bin"), [cand],
                         cand, "video/x-matroska", TOTAL, "fast", "tt1")
        e.consumers = 1
        proxy._entries[e.sig] = e
        self.addCleanup(proxy._entries.pop, e.sig, None)
        return e


class ProducerResumeTests(_EntryCase):
    async def test_one_refused_reconnect_no_longer_fails_the_buffer(self):
        first = _Resp(0, fail_after=HALF)
        up = _Upstream(["refuse", None])
        e = self.entry()
        with patch("app.proxy._send", new=up):
            await proxy._produce(e, "tok", first, first.aiter_raw(), [])

        self.assertTrue(e.complete)
        self.assertFalse(e.failed)
        self.assertEqual(2, len(up.ranges), "refused once, then resumed")
        with open(e.path, "rb") as f:
            self.assertEqual(DATA, f.read())

    async def test_a_source_that_never_returns_fails_within_the_budget(self):
        first = _Resp(0, fail_after=HALF)
        send = AsyncMock(side_effect=httpx.ConnectError("gone"))
        e = self.entry()
        t0 = time.monotonic()
        with patch("app.proxy._send", send), \
             patch("app.proxy.BUFFER_RESUME_BUDGET", 1.0):
            await proxy._produce(e, "tok", first, first.aiter_raw(), [])

        self.assertTrue(e.failed)
        self.assertGreater(send.await_count, 1, "budget means more than one try")
        self.assertLess(time.monotonic() - t0, 5.0)


class ReviveTests(_EntryCase):
    def failed_entry(self):
        e = self.entry()
        with open(e.path, "wb") as f:
            f.write(DATA[:HALF])
        e.avail, e.failed = HALF, True
        return e

    async def test_a_failed_entry_resumes_at_its_write_head(self):
        e = self.failed_entry()
        send = AsyncMock(return_value=_Resp(HALF))
        with patch("app.proxy._send", send):
            self.assertTrue(await proxy._revive(e, "tok"))
            await asyncio.wait_for(e.producer, 5)

        self.assertEqual(f"bytes={HALF}-", send.await_args.args[1])
        self.assertTrue(e.complete)
        with open(e.path, "rb") as f:
            self.assertEqual(DATA, f.read(), "resume must append, not truncate")

    async def test_a_reader_at_the_edge_of_a_failed_entry_is_not_cut_off(self):
        """The player's own response continues across the revive."""
        e = self.failed_entry()
        e.consumers = 0
        with patch("app.proxy._send", AsyncMock(return_value=_Resp(HALF))):
            body = await _drain(proxy._consume(e, 0, None, "tok"))
        self.assertEqual(DATA, body)

    async def test_an_entry_retired_meanwhile_is_left_alone(self):
        e = self.failed_entry()

        async def send(*_a, **_k):
            proxy._entries.pop(e.sig, None)        # an opening request won
            return _Resp(HALF)

        with patch("app.proxy._send", side_effect=send):
            self.assertFalse(await proxy._revive(e, "tok"))
        self.assertIsNone(e.producer)
        self.assertTrue(e.failed)


class DirectBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for p in (patch("app.proxy.reputation", MagicMock()),
                  patch("app.proxy.telemetry.record_buffer"),
                  patch("app.proxy.telemetry.record_play"),
                  patch("app.proxy.usenet_health"),
                  patch("app.proxy._RECONNECT_RESET_BYTES", 16 * 1024)):
            p.start()
            self.addCleanup(p.stop)

    async def test_four_spread_out_blips_do_not_end_a_direct_stream(self):
        """RECONNECT_MAX bounds consecutive failures, not failures per film."""
        step = TOTAL // 5
        first = _Resp(0, fail_after=step)
        up = _Upstream([step, step, step, None])
        with patch("app.proxy._send", new=up), _quick_backoff():
            body = await _drain(proxy._body(
                {"total": TOTAL}, 0, _cand(), first, first.aiter_raw(), [], 0,
                None, 0.1, "tok", {}))
        self.assertEqual(DATA, body)
        self.assertEqual(4, len(up.ranges))

    async def test_a_refused_reconnect_is_retried_not_fatal(self):
        first = _Resp(0, fail_after=HALF)
        up = _Upstream(["refuse", None])
        with patch("app.proxy._send", new=up), \
             _quick_backoff() as delay:
            body = await _drain(proxy._body(
                {"total": TOTAL}, 0, _cand(), first, first.aiter_raw(), [], 0,
                None, 0.1, "tok", {}))
        self.assertEqual(DATA, body)
        self.assertEqual([1, 2], [c.args[0] for c in delay.call_args_list],
                         "each attempt is spaced by its own backoff step")

    async def test_seek_path_retries_the_reconnect_not_the_closed_response(self):
        request = MagicMock()
        request.headers = {"range": f"bytes={HALF // 2}-"}
        start = HALF // 2
        up = _Upstream([HALF // 2, "refuse", None])
        with patch("app.proxy._send", new=up), _quick_backoff():
            resp = await proxy._serve_direct(
                {"picker": "fast", "id": "tt1"}, [_cand()], request, "tok",
                source=_cand(), expected_total=TOTAL)
            body = await _drain(resp.body_iterator)
        self.assertEqual(DATA[start:], body)
        self.assertEqual(3, len(up.ranges))
        self.assertEqual(up.ranges[1], up.ranges[2],
                         "the refused reconnect is retried at the same byte")


class NearHeadTests(_EntryCase):
    async def test_a_reader_reopening_at_the_write_head_waits_for_the_fill(self):
        """Not a second upstream connection beside the producer."""
        e = self.entry()
        e.consumers = 0
        with open(e.path, "wb") as f:
            f.write(DATA[:HALF])
        e.avail = HALF
        gate = asyncio.Event()

        async def produce():
            await gate.wait()
            with open(e.path, "r+b") as f:
                f.seek(HALF)
                f.write(DATA[HALF:])
            async with e.cond:
                e.avail, e.complete = TOTAL, True
                e.cond.notify_all()

        e.producer = asyncio.create_task(produce())
        request = MagicMock()
        request.headers = {"range": f"bytes={HALF}-"}
        session = {"bufcid": e.sig, "picker": "fast", "id": "tt1"}
        with patch("app.proxy._serve_direct", AsyncMock()) as direct:
            resp = await proxy._serve_buffered(
                "tok", session, [_cand()], HALF, None, True, request)
            gate.set()
            body = await _drain(resp.body_iterator)
        direct.assert_not_awaited()
        self.assertEqual(DATA[HALF:], body)


if __name__ == "__main__":
    unittest.main()


class FileResponseTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, session, send, range_header=None, method="GET"):
        request = MagicMock(method=method)
        request.headers = {"range": range_header} if range_header else {}
        with patch.object(proxy, "_lookup", return_value=session), \
             patch.object(proxy, "_send", new=send), \
             patch.object(proxy, "PROXY_BUFFER", False), \
             patch.object(proxy, "_persist"), \
             patch.object(proxy, "_schedule_prefetch"), \
             patch.object(proxy.telemetry, "record_play"), _quick_backoff():
            response = await proxy.serve("fixture", request)
            body = await _drain(response.body_iterator) if hasattr(
                response, "body_iterator") else response.body
        return response, body

    async def test_capped_response_ends_at_advertised_byte(self):
        cand = _cand(key="chosen")
        session = {"cands": [cand], "sel": "chosen", "total": TOTAL}
        send = AsyncMock(side_effect=[_Resp(10, end=29), _Resp(30, end=99)])
        response, body = await self.request(session, send, "bytes=10-99")
        self.assertEqual(f"bytes 10-29/{TOTAL}", response.headers["content-range"])
        self.assertEqual(DATA[10:30], body)
        send.assert_awaited_once()

    async def test_short_open_returns_exact_range(self):
        cand = _cand(key="chosen")
        async def send(_candidate, header):
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", header)
            start, end = match.groups()
            return _Resp(int(start), end=min(int(end), TOTAL - 1) if end else None)
        response, body = await self.request({"cands": [cand]}, send, "bytes=0-1")
        self.assertEqual(206, response.status_code)
        self.assertEqual(f"bytes 0-1/{TOTAL}", response.headers["content-range"])
        self.assertEqual(DATA[:2], body)

    async def test_head_describes_pinned_candidate(self):
        first, selected = _cand(key="first"), _cand(key="chosen")
        async def send(candidate, _header):
            response = _Resp(0, end=0)
            total = 1234 if candidate is selected else 4567
            response.headers["content-range"] = f"bytes 0-0/{total}"
            return response

        response, body = await self.request(
            {"cands": [first, selected], "sel": "chosen"}, send, method="HEAD")
        self.assertEqual("1234", response.headers["content-length"])
        self.assertEqual(b"", body)

    async def test_retry_updates_file_length_with_selected_release(self):
        first, selected = _cand(key="first"), _cand(key="chosen")
        first["u"] = "https://unavailable.example/movie"
        session = {"cands": [first, selected], "sel": "first", "total": TOTAL + 1}

        async def send(candidate, header):
            if candidate is first:
                raise httpx.ConnectError("unavailable")
            if header == f"bytes={TOTAL - 10}-":
                return _Resp(TOTAL - 10)
            return _Resp(0)

        response, body = await self.request(session, send, "bytes=0-")
        self.assertEqual(206, response.status_code)
        self.assertEqual(DATA, body)
        response, body = await self.request(session, send, f"bytes={TOTAL - 10}-")
        self.assertEqual(206, response.status_code)
        self.assertEqual(DATA[-10:], body)


class ForegroundReadTests(_EntryCase):
    async def test_pending_seek_releases_idle_origin_then_fill_resumes(self):
        idle = self.entry()
        idle.consumers = 0
        read_started = asyncio.Event()
        let_idle_chunk_finish = asyncio.Event()
        seek_opening = asyncio.Event()
        allow_seek = asyncio.Event()
        released = asyncio.Event()

        class IdleOrigin(_Resp):
            async def aiter_raw(self):
                read_started.set()
                await let_idle_chunk_finish.wait()
                yield DATA[:4096]
                raise AssertionError("idle origin was read again during a pending seek")

            async def aclose(self):
                released.set()

        idle_origin = IdleOrigin(0)
        seeker = _cand(u="https://seek.example/movie", key="movie", cid="url:seek")
        session = {"cands": [seeker], "sel": "movie"}
        req = MagicMock(headers={"range": "bytes=131072-135167"})

        async def send(cand, header):
            if cand is seeker:
                seek_opening.set()
                await allow_seek.wait()
                return _Resp(131072, end=135167)
            self.assertEqual("bytes=4096-", header)
            return _Resp(4096)

        with patch.object(proxy, "_send", side_effect=send):
            async with asyncio.TaskGroup() as group:
                producer = group.create_task(proxy._produce(
                    idle, "idle", idle_origin, idle_origin.aiter_raw(), []))
                await asyncio.wait_for(read_started.wait(), 2)
                seek = group.create_task(proxy._serve_direct(
                    session, [seeker], req, "seek", source=seeker, expected_total=TOTAL))
                await asyncio.wait_for(seek_opening.wait(), 2)
                let_idle_chunk_finish.set()
                await asyncio.wait_for(released.wait(), 2)
                self.assertEqual(4096, idle.avail)
                allow_seek.set()
                response = await asyncio.wait_for(seek, 2)
                self.assertEqual(DATA[131072:135168], await _drain(response.body_iterator))
                await asyncio.wait_for(producer, 2)

        self.assertTrue(idle.complete)
        with open(idle.path, "rb") as cached:
            self.assertEqual(DATA, cached.read())
        proxy.reputation.cooldown.assert_not_called()
