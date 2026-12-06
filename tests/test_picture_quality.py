import unittest
from unittest.mock import patch

from app import picture_quality as pq


class PictureRankingTests(unittest.TestCase):
    def test_same_scene_reordered_without_promoting_other_story(self):
        def scenes(offset, damage):
            return [
                [
                    pq.Frame(
                        tuple((i * 7 + offset) % 220 for i in range(140)), damage, 25
                    )
                ]
                for _ in range(3)
            ]

        streams = [{"url": "https://example/" + n} for n in ["tape", "other", "clean"]]
        cache = {
            pq.encode_key(s): evidence
            for s, evidence in zip(
                streams, [scenes(0, True), scenes(100, False), scenes(0, False)]
            )
        }
        with patch.object(pq, "_cache", cache):
            result = streams.copy()
            pq.reorder(result, lambda s: s, lambda a, b: True)
        self.assertEqual(result, [streams[2], streams[1], streams[0]])

    def test_black_letterbox_is_neutral(self):
        row = bytes((x * 7) % 255 for x in range(pq.W))
        frame = row * (pq.H - 8) + bytes(8 * pq.W)
        self.assertFalse(pq.measure(frame).strip)

    def test_cutoff(self):
        from app.content_identity import IdentityProfile

        for year, month, expected in [
            (2005, None, True),
            (2006, "2006-03", True),
            (2006, "2006-04", False),
            (2006, None, False),
        ]:
            profile = IdentityProfile(
                "movie",
                "tt1234567",
                ("Title",),
                frozenset({year}),
                premiere_month=month,
            )
            self.assertEqual(pq.in_scope(profile), expected)
