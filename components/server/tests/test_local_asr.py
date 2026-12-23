"""SenseVoice backend: cleaning and use through the processor (no model needed)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from liferecord.local_asr import clean_segments  # noqa: E402


class CleanSegmentsTest(unittest.TestCase):
    def test_drops_punctuation_only_pieces(self):
        raw = [(0.48, 1.07, "嗯。"), (2.59, 3.92, "。"), (11.1, 26.9, "  其实我更喜欢吃面一些。 "), (30.0, 30.4, "")]
        self.assertEqual(clean_segments(raw), [
            {"start": 0.48, "end": 1.07, "text": "嗯。"},
            {"start": 11.1, "end": 26.9, "text": "其实我更喜欢吃面一些。"}])


if __name__ == "__main__":
    unittest.main()
