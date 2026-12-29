import json
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import clip_app as ca
import clip_studio_pro as pro
import speech_clipper as sp


class RankingWrapperTests(unittest.TestCase):
    def setUp(self):
        self.clips = [
            {"start": 0, "end": 30, "score": 10},
            {"start": 100, "end": 130, "score": 30},
            {"start": 200, "end": 230, "score": 20},
            {"start": 300, "end": 330, "score": 40},
        ]

    def test_pool_size_adds_spare_candidates_and_is_capped(self):
        self.assertEqual(ca.rank_pool_size(1), 9)
        self.assertEqual(ca.rank_pool_size(15), 23)
        self.assertEqual(ca.rank_pool_size(24), 32)
        self.assertEqual(ca.rank_pool_size(50), 50)

    def test_rank_moments_uses_local_scorer_logs_picks_and_trims(self):
        logs = []
        ranked = ca.rank_moments(self.clips, top=2, log=logs.append)
        self.assertEqual([c["start"] for c in ranked], [100, 300])
        self.assertTrue(all("rank_score" in c and "rank_reason" in c for c in ranked))
        self.assertTrue(any("Local scoring top pick(s)" in line for line in logs))
        self.assertNotIn("rank_score", self.clips[0])

    def test_rank_moments_falls_back_to_heuristic_order(self):
        logs = []
        with mock.patch.object(ca.moment_ranker, "rank_candidates",
                               side_effect=RuntimeError("scorer exploded")):
            ranked = ca.rank_moments(self.clips, top=2, log=logs.append)
        self.assertEqual([c["start"] for c in ranked], [100, 300])
        self.assertTrue(any("Local scoring failed (scorer exploded)" in line for line in logs))
        self.assertTrue(any("using the usual scores" in line for line in logs))
        self.assertNotIn("rank_score", ranked[0])

    def test_rank_moments_maps_ranking_cancelled_to_app_cancel(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(ca.Cancelled):
            ca.rank_moments(self.clips, cancel_event=event)

    def test_load_settings_drops_legacy_ai_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            settings.write_text(json.dumps({"pre": 12, "sens": "Normal",
                                            "ai_rerank": True, "ai_model": "qwen3:1.7b"}),
                                encoding="utf-8")
            with mock.patch.object(ca, "SETTINGS", str(settings)):
                loaded = ca.load_settings()
        self.assertEqual(loaded, {"pre": 12, "sens": "Normal"})


class VerifyClipsTests(unittest.TestCase):
    def test_verify_filters_recenters_and_scores_with_audio_features(self):
        info = ("Twitch", "vid", "https://example.invalid/vod")
        clips = [
            {"start": 100, "end": 130, "score": 5, "label": "silent"},
            {"start": 200, "end": 230, "score": 10, "label": "loud"},
            {"start": 300, "end": 330, "score": 8, "label": "broken"},
        ]
        touched = []

        def probe(url, clip, out_stem, log, cancel_event=None):
            path = Path(out_stem + ".wav")
            path.write_bytes(b"probe")
            touched.append(path)
            if clip["label"] == "broken":
                raise RuntimeError("network failed")
            return 0, str(path)

        def analyze(path, pre=20.0, log=None, cancel_event=None):
            if Path(path).name == "p1.wav":
                return {
                    "stats": {"peak_db": -50.0, "focus_db": -50.0, "ratio": 1.0,
                              "focus_sec": 0.0, "focus_strong": 0},
                    "features": {"loudness_db": -50.0, "loudness_rise_db": 0.0,
                                 "reaction_kind": None, "reaction_prob": None,
                                 "reaction_time": None},
                }
            return {
                "stats": {"peak_db": -10.0, "focus_db": -12.0, "ratio": 8.0,
                          "focus_sec": 4.0, "focus_strong": 8},
                "features": {"loudness_db": -10.0, "loudness_rise_db": 8.0,
                             "reaction_kind": "laughter", "reaction_prob": 0.8,
                             "reaction_time": 2.0},
            }

        logs = []
        progress = []
        with mock.patch.object(ca, "_probe_audio", side_effect=probe), \
                mock.patch.object(ca.moment_ranker, "analyze_audio",
                                  side_effect=analyze) as analyze_mock:
            live = ca.verify_clips(info, clips, 20, 1000, logs.append,
                                   progress=lambda n, total: progress.append((n, total)))
        self.assertEqual([c["label"] for c in live], ["loud", "broken"])
        loud, broken = live
        self.assertEqual((loud["start"], loud["end"]), (184, 214))
        self.assertEqual(loud["audio_ratio"], 8.0)
        self.assertEqual(loud["audio_db"], -12.0)
        self.assertEqual(loud["rank_evidence"]["reaction"]["kind"], "laughter")
        self.assertIn("reaction", loud["rank_evidence"])
        self.assertGreater(loud["rank_score"], broken["rank_score"])
        self.assertIn("rank_score", broken)
        self.assertNotIn("reaction", broken["rank_evidence"])
        self.assertEqual((broken["start"], broken["end"]), (300, 330))
        self.assertEqual(analyze_mock.call_count, 2)
        self.assertEqual(progress, [(1, 3), (2, 3), (3, 3)])
        self.assertTrue(any("silent or muted" in line for line in logs))
        self.assertTrue(any("Audio scoring top pick(s)" in line for line in logs))
        self.assertTrue(all(not path.exists() for path in touched))
        self.assertEqual(len({path.parent for path in touched}), 1)
        self.assertFalse(touched[0].parent.exists())
        self.assertNotIn("rank_score", clips[0])
        self.assertEqual(clips[1]["start"], 200)

    def test_verify_maps_rank_cancelled_and_cleans_probe_files(self):
        info = ("Twitch", "vid", "https://example.invalid/vod")
        clips = [{"start": 200, "end": 230, "score": 10}]
        touched = []

        def probe(url, clip, out_stem, log, cancel_event=None):
            path = Path(out_stem + ".wav")
            path.write_bytes(b"probe")
            touched.append(path)
            return 0, str(path)

        def analyze(path, pre=20.0, log=None, cancel_event=None):
            raise ca.moment_ranker.RankCancelled()

        with mock.patch.object(ca, "_probe_audio", side_effect=probe), \
                mock.patch.object(ca.moment_ranker, "analyze_audio", side_effect=analyze):
            with self.assertRaises(ca.Cancelled):
                ca.verify_clips(info, clips, 5, 1000, lambda message: None, auto_timing=True)
        self.assertEqual(len(touched), 1)
        self.assertFalse(touched[0].exists())
        self.assertFalse(touched[0].parent.exists())


class SpeechTimingTests(unittest.TestCase):
    def test_speech_candidates_include_rate_and_not_legacy_ai_context(self):
        transcript = {
            "duration": 12.0,
            "source": "test",
            "audio_db": [],
            "segments": [
                [0.0, 4.5, "You will not believe this no way oh my god here is why the secret turns out"],
                [4.6, 8.5, "watch this listen to this what if the truth no way guess what"],
                [8.6, 11.5, "that was insane you will not believe this check this out"],
            ],
        }
        clips, length = sp.moments_from_transcript(
            transcript, 2, 2, "More clips", 3, auto_timing=True, target=10)
        self.assertEqual(length, 12.0)
        self.assertTrue(clips)
        for clip in clips:
            words = [word for word in re.findall(r"\w+(?:['’]\w+)*", clip["text"])
                     if any(ch.isalpha() for ch in word)]
            expected = round(len(words) / (clip["end"] - clip["start"]), 2)
            self.assertGreater(clip["speech_rate"], 0.0)
            self.assertEqual(clip["speech_rate"], expected)
            self.assertNotIn("ai_context", clip)


class ProGetMomentsTests(unittest.TestCase):
    def test_podcast_path_always_uses_local_ranking_and_pool(self):
        clips = [{"start": 0, "end": 30, "score": 10}]
        ranked = [dict(clips[0], rank_score=77.0, rank_reason="local test")]
        logs = []
        cancel = threading.Event()
        with mock.patch.object(pro.sp, "moments_for", return_value=(clips, 100.0, "note")) as moments, \
                mock.patch.object(pro.ca, "rank_moments", return_value=ranked) as rank:
            result = pro.get_moments(("Podcast", "p1", "url"), {"top": 15}, logs.append,
                                     cancel_event=cancel)
        self.assertEqual(result, (ranked, 100.0, "note"))
        self.assertEqual(moments.call_args.args[1]["pool_top"], ca.rank_pool_size(15))
        rank.assert_called_once_with(clips, top=15, log=logs.append, cancel_event=cancel)

    def test_chat_path_uses_rank_pool_and_scores_after_analysis(self):
        clips = [{"start": 0, "end": 30, "score": 10}]
        ranked = [dict(clips[0], rank_score=66.0, rank_reason="local test")]
        logs = []
        options = {"pre": 20, "post": 8, "sens": "Normal", "top": 10}
        with mock.patch.object(pro, "get_chat", return_value="chat.json") as chat, \
                mock.patch.object(pro.ca, "analyze", return_value=(clips, 500.0, None)) as analyze, \
                mock.patch.object(pro.ca, "rank_moments", return_value=ranked) as rank:
            result = pro.get_moments(("Twitch", "vid", "url"), options, logs.append)
        self.assertEqual(result, (ranked, 500.0, None))
        chat.assert_called_once()
        analyze.assert_called_once_with("chat.json", "Twitch", 20, 8, "Normal", 10,
                                        pool_top=ca.rank_pool_size(10))
        rank.assert_called_once_with(clips, top=10, log=logs.append, cancel_event=None)


if __name__ == "__main__":
    unittest.main()
