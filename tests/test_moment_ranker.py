import hashlib
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import moment_ranker as mr


class FakeResponse:
    def __init__(self, payload, on_read=None):
        self.payload = payload
        self.on_read = on_read
        self.read_once = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, size=-1):
        if self.read_once:
            return b""
        self.read_once = True
        if self.on_read is not None:
            self.on_read()
        return self.payload


class FakeSession:
    def __init__(self, path, providers=None):
        self.path = path
        self.providers = providers
        self.calls = []

    def get_inputs(self):
        return [types.SimpleNamespace(name="waveform")]

    def get_outputs(self):
        return [types.SimpleNamespace(name="output_0")]

    def run(self, names, feeds):
        waveform = feeds["waveform"]
        self.calls.append((names, len(waveform)))
        scores = np.zeros((5, 521), dtype=np.float32)
        scores[:, 13] = 0.8
        scores[:, 6] = 0.2
        return [scores]


def make_pcm(seconds=12.0, burst_start=4.5, burst_end=6.5):
    t = np.arange(int(seconds * mr.SR), dtype=np.float64) / mr.SR
    pcm = (0.0005 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    mask = (t >= burst_start) & (t < burst_end)
    pcm[mask] = (0.3 * np.sin(2 * np.pi * 440 * t[mask])).astype(np.float32)
    return pcm


class RankingTests(unittest.TestCase):
    def test_positive_z_is_robust_clipped_and_handles_missing(self):
        values = [10.0, 10.0, 10.0, 20.0, None, float("nan")]
        z = mr._positive_z(values, 2.0)
        self.assertEqual(z.shape, (len(values),))
        self.assertEqual(list(z[:3]), [0.0, 0.0, 0.0])
        self.assertAlmostEqual(float(z[3]), 5.0)
        self.assertTrue(np.all(np.isfinite(z)))
        values = [0.0, 1000.0]
        z = mr._positive_z(values, 1.0)
        self.assertLessEqual(float(np.max(z)), 6.0)

    def test_initial_ranking_preserves_input_trims_pool_and_orders_by_time(self):
        clips = [
            {"start": 0, "end": 30, "score": 1},
            {"start": 100, "end": 130, "score": 20},
            {"start": 200, "end": 230, "score": 5},
            {"start": 300, "end": 330, "score": 10},
        ]
        ranked = mr.rank_candidates(clips, top=2)
        self.assertEqual([c["start"] for c in ranked], [100, 300])
        self.assertGreater(ranked[0]["rank_score"], ranked[1]["rank_score"])
        self.assertGreaterEqual(ranked[0]["rank_score"], 1.0)
        self.assertLessEqual(ranked[0]["rank_score"], 100.0)
        self.assertIn("chat spike", ranked[0]["rank_reason"])
        self.assertIn("base", ranked[0]["rank_evidence"])
        self.assertNotIn("rank_score", clips[0])
        self.assertEqual(list(mr.rank_candidates([], top=4)), [])

    def test_speech_rate_boosts_fast_candidates_and_explains_why(self):
        clips = [
            {"start": 0, "end": 30, "score": 5, "source": "speech", "speech_rate": 0.5},
            {"start": 100, "end": 130, "score": 5, "source": "speech", "speech_rate": 1.0},
            {"start": 200, "end": 230, "score": 5, "source": "speech", "speech_rate": 4.0},
        ]
        ranked = mr.rank_candidates(clips)
        by_start = {c["start"]: c for c in ranked}
        self.assertGreater(by_start[200]["rank_score"], by_start[100]["rank_score"])
        self.assertIn("fast talking", by_start[200]["rank_reason"].lower())
        self.assertGreaterEqual(by_start[200]["rank_evidence"]["speech_rate"]["z"], 1.5)
        self.assertEqual(by_start[0]["rank_evidence"]["speech_rate"]["z"], 0.0)
        self.assertEqual(by_start[0]["rank_evidence"]["speech_rate"]["words_per_s"], 0.5)

    def test_audio_ranking_combines_reaction_and_loudness(self):
        clips = [
            {"start": 0, "end": 30, "score": 5},
            {"start": 100, "end": 130, "score": 5},
            {"start": 200, "end": 230, "score": 5},
        ]
        features = [
            {"loudness_db": 0.0, "loudness_rise_db": 0.0, "reaction_kind": "shout",
             "reaction_prob": 0.02, "reaction_time": 1.0},
            {"loudness_db": 12.0, "loudness_rise_db": 10.0, "reaction_kind": "laughter",
             "reaction_prob": 0.85, "reaction_time": 3.0},
            {"loudness_db": 0.5, "loudness_rise_db": 0.0, "reaction_kind": "cheer",
             "reaction_prob": 0.03, "reaction_time": 2.0},
        ]
        ranked = mr.rank_with_audio(clips, features)
        self.assertEqual([c["start"] for c in ranked], [0, 100, 200])
        best = ranked[1]
        self.assertEqual(best["rank_evidence"]["reaction"]["kind"], "laughter")
        self.assertAlmostEqual(best["rank_evidence"]["reaction"]["prob"], 0.85)
        self.assertIn("Laughter detected", best["rank_reason"])
        self.assertIn("audio 10 dB above its median", best["rank_reason"])
        self.assertGreater(best["rank_score"], ranked[0]["rank_score"])

    def test_audio_ranking_tolerates_missing_and_short_feature_lists(self):
        clips = [
            {"start": 0, "end": 30, "score": 5},
            {"start": 50, "end": 80, "score": 6},
            {"start": 100, "end": 130, "score": 7},
        ]
        features = [None, {"loudness_db": 8.0, "loudness_rise_db": 5.0,
                           "reaction_kind": "cheer", "reaction_prob": 0.7,
                           "reaction_time": 2.0}]
        ranked = mr.rank_with_audio(clips, features)
        self.assertEqual(len(ranked), 3)
        self.assertIn("reaction", ranked[1]["rank_evidence"])
        self.assertNotIn("reaction", ranked[0]["rank_evidence"])
        self.assertNotIn("reaction", ranked[2]["rank_evidence"])

    def test_ranking_cancellation(self):
        event = threading.Event()
        event.set()
        clip = [{"start": 0, "end": 20, "score": 1}]
        with self.assertRaises(mr.RankCancelled):
            mr.rank_candidates(clip, cancel_event=event)
        with self.assertRaises(mr.RankCancelled):
            mr.rank_with_audio(clip, [None], cancel_event=event)


class AudioFeatureTests(unittest.TestCase):
    def test_stats_silent_and_short_inputs(self):
        silent = mr.stats_from_pcm(np.zeros(mr.SR * 8, dtype=np.float32), pre=5.0)
        self.assertEqual(silent["peak_db"], -180.0)
        self.assertEqual(silent["focus_strong"], 0)
        self.assertIsNone(mr.stats_from_pcm(np.zeros(mr.SR, dtype=np.float32)))
        self.assertIsNone(mr.stats_from_pcm(None))

    def test_stats_find_the_loud_burst(self):
        pcm = make_pcm()
        stats = mr.stats_from_pcm(pcm, pre=5.0)
        self.assertIsNotNone(stats)
        self.assertGreater(stats["peak_db"], -20.0)
        self.assertGreater(stats["focus_db"], -20.0)
        self.assertGreater(stats["ratio"], 20.0)
        self.assertGreaterEqual(stats["focus_strong"], 3)
        self.assertGreaterEqual(stats["focus_sec"], 4.0)
        self.assertLessEqual(stats["focus_sec"], 7.0)

    def test_features_pick_the_strongest_reaction_and_keep_loudness(self):
        pcm = make_pcm()
        stats = mr.stats_from_pcm(pcm, pre=5.0)
        frames = len(pcm) // mr.STEP
        probs = {name: np.zeros(frames, dtype=np.float32) for name in mr.REACTIONS}
        probs["laughter"][9:13] = 0.9
        probs["shout"][9:13] = 0.4
        probs["gasp"][2:4] = 0.2
        probs["cheer"][2:4] = 0.1
        with mock.patch.object(mr, "predict_reactions", return_value=probs) as predict:
            features = mr.features_from_pcm(pcm, stats)
        predict.assert_called_once()
        self.assertEqual(features["reaction_kind"], "laughter")
        self.assertAlmostEqual(features["reaction_prob"], 0.9)
        self.assertEqual(features["reaction_time"], 4.5)
        self.assertAlmostEqual(features["loudness_db"], round(stats["peak_db"], 2))
        self.assertGreater(features["loudness_rise_db"], 20.0)

    def test_features_still_return_loudness_without_reaction_model(self):
        pcm = make_pcm()
        stats = mr.stats_from_pcm(pcm, pre=5.0)
        with mock.patch.object(mr, "predict_reactions", return_value=None):
            features = mr.features_from_pcm(pcm, stats)
        self.assertIsNone(features["reaction_kind"])
        self.assertIsNone(features["reaction_prob"])
        self.assertIsNone(features["reaction_time"])
        self.assertIn("loudness_db", features)
        self.assertIsNone(mr.features_from_pcm(pcm, None))
        self.assertIsNone(mr.features_from_pcm(np.zeros(mr.SR, dtype=np.float32), stats))

    def test_analyze_audio_returns_stats_and_features(self):
        pcm = make_pcm()
        with mock.patch.object(mr, "decode_pcm", return_value=pcm), \
                mock.patch.object(mr, "predict_reactions", return_value=None):
            result = mr.analyze_audio("clip.wav", pre=5.0)
        self.assertEqual(set(result), {"stats", "features"})
        self.assertGreater(result["stats"]["ratio"], 20.0)
        self.assertIn("loudness_db", result["features"])
        with mock.patch.object(mr, "decode_pcm", return_value=None):
            self.assertIsNone(mr.analyze_audio("clip.wav"))

    def test_analyze_audio_checks_cancel_after_decoding(self):
        event = threading.Event()
        pcm = make_pcm()

        def decode(path):
            event.set()
            return pcm

        with mock.patch.object(mr, "decode_pcm", side_effect=decode):
            with self.assertRaises(mr.RankCancelled):
                mr.analyze_audio("clip.wav", cancel_event=event)


class ModelLifecycleTests(unittest.TestCase):
    def setUp(self):
        mr.reset_runtime_state()
        self.addCleanup(mr.reset_runtime_state)

    def test_valid_cached_model_is_reused_without_network(self):
        payload = b"already cached model"
        digest = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"CLIPPER_MODEL_DIR": tmp}, clear=False), \
                mock.patch.object(mr, "MODEL_SHA256", digest), \
                mock.patch("urllib.request.urlopen") as urlopen:
            path = Path(tmp) / mr.MODEL_FILENAME
            path.write_bytes(payload)
            self.assertEqual(mr._ensure_model(), path)
            urlopen.assert_not_called()

    def test_download_verifies_checksum_and_replaces_corrupt_cache(self):
        payload = b"repaired model"
        digest = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"CLIPPER_MODEL_DIR": tmp}, clear=False), \
                mock.patch.object(mr, "MODEL_SHA256", digest), \
                mock.patch("urllib.request.urlopen",
                           return_value=FakeResponse(payload)) as urlopen:
            target = Path(tmp) / mr.MODEL_FILENAME
            target.write_bytes(b"corrupt")
            path = mr._ensure_model()
            self.assertEqual(path, target)
            self.assertEqual(target.read_bytes(), payload)
            self.assertFalse(target.with_name(target.name + ".part").exists())
            urlopen.assert_called_once()
            self.assertEqual(mr._ensure_model(), target)
            urlopen.assert_called_once()

    def test_checksum_mismatch_disables_model_for_the_run(self):
        logs = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"CLIPPER_MODEL_DIR": tmp}, clear=False), \
                mock.patch.object(mr, "MODEL_SHA256", hashlib.sha256(b"expected").hexdigest()), \
                mock.patch("urllib.request.urlopen",
                           return_value=FakeResponse(b"wrong")) as urlopen:
            self.assertIsNone(mr._ensure_model(log=logs.append))
            target = Path(tmp) / mr.MODEL_FILENAME
            self.assertFalse(target.exists())
            self.assertFalse(target.with_name(target.name + ".part").exists())
            self.assertTrue(mr._DISABLED)
            log_text = "\n".join(logs)
            self.assertIn("checksum", log_text)
            self.assertIn("loudness, chat, and speech signals", log_text)
            self.assertIsNone(mr._ensure_model(log=logs.append))
            urlopen.assert_called_once()

    def test_unexpected_download_error_falls_back_gracefully(self):
        logs = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"CLIPPER_MODEL_DIR": tmp}, clear=False), \
                mock.patch("urllib.request.urlopen", side_effect=RuntimeError("gateway broke")):
            self.assertIsNone(mr._ensure_model(log=logs.append))
            text = "\n".join(logs)
            self.assertIn("gateway broke", text)
            self.assertIn("Could not download the local audio reaction model", text)
            self.assertTrue(mr._DISABLED)

    def test_cancellation_during_download_removes_partial_file(self):
        payload = b"partial data"
        event = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"CLIPPER_MODEL_DIR": tmp}, clear=False), \
                mock.patch.object(mr, "MODEL_SHA256", hashlib.sha256(payload).hexdigest()), \
                mock.patch("urllib.request.urlopen",
                           return_value=FakeResponse(payload, on_read=event.set)):
            with self.assertRaises(mr.RankCancelled):
                mr._ensure_model(cancel_event=event)
            target = Path(tmp) / mr.MODEL_FILENAME
            self.assertFalse(target.exists())
            self.assertFalse(target.with_name(target.name + ".part").exists())
            self.assertFalse(mr._DISABLED)

    def test_predict_uses_session_and_buckets_reactions(self):
        fake_ort = types.ModuleType("onnxruntime")
        sessions = []

        def build_session(path, providers=None):
            session = FakeSession(path, providers)
            sessions.append(session)
            return session

        fake_ort.InferenceSession = build_session
        fake_path = Path("fake-yamnet.onnx")
        with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                mock.patch.object(mr, "_ensure_model", return_value=fake_path):
            loaded = mr._get_session()
            self.assertEqual(loaded, (sessions[0], "waveform", "output_0"))
            self.assertIs(mr._get_session(), loaded)
            out = mr.predict_reactions(np.zeros(mr.SR * 3, dtype=np.float32))
            self.assertEqual(set(out), set(mr.REACTIONS))
            self.assertEqual(out["laughter"].shape, (6,))
            self.assertTrue(np.allclose(out["laughter"][:5], 0.8))
            self.assertEqual(out["laughter"][5], 0.0)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].calls[0][0], ["output_0"])
            self.assertEqual(sessions[0].calls[0][1], mr.SR * 3)
            self.assertIsNone(mr.predict_reactions(np.zeros(mr.SR // 2, dtype=np.float32)))

    def test_session_load_failure_disables_sound_events_only(self):
        fake_ort = types.ModuleType("onnxruntime")

        def fail_session(path, providers=None):
            raise RuntimeError("bad model")

        fake_ort.InferenceSession = fail_session
        logs = []
        with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                mock.patch.object(mr, "_ensure_model", return_value=Path("fake.onnx")):
            self.assertIsNone(mr._get_session(log=logs.append))
            self.assertTrue(mr._DISABLED)
            self.assertIsNone(mr._get_session(log=logs.append))
        self.assertIn("Could not load the local audio reaction model", "\n".join(logs))


if __name__ == "__main__":
    unittest.main()
