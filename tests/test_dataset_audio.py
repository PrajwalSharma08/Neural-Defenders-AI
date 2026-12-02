"""
SentinelShield AI — Dataset Sample Verification Suite.
"""
import os
import sys
import unittest
from pathlib import Path
import scipy.io.wavfile as wavfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend.services.voice_dsp import analyze_audio_chunk, _load_ml_model

DATASET_DIR = Path(Path(__file__).resolve().parent.parent / "data" / "voice_data")


class TestDatasetSamples(unittest.TestCase):

    def test_ml_model_loaded(self):
        payload = _load_ml_model()
        self.assertIsNotNone(payload)
        self.assertIn("model", payload)
        self.assertIn("scaler", payload)

    def test_real_dataset_audio_classification(self):
        if not DATASET_DIR.exists():
            return

        ai_dir = DATASET_DIR / "ai"
        human_dir = DATASET_DIR / "human"
        if not ai_dir.exists() or not human_dir.exists():
            return

        # Select representative samples across diverse Indian languages
        langs = ["hi", "bn", "ta", "te", "mr", "gu", "pa", "kn", "ur"]
        ai_files = [ai_dir / f"ai_{l}_001.wav" for l in langs if (ai_dir / f"ai_{l}_001.wav").exists()]
        if not ai_files:
            ai_files = sorted(list(ai_dir.glob("*.wav")))[:10]

        human_files = sorted(list(human_dir.glob("*.wav")))[:10]

        ai_scores = []
        for af in ai_files:
            sr, data = wavfile.read(str(af))
            if data.ndim > 1:
                data = data.mean(axis=1)
            pcm_bytes = data.astype('int16').tobytes()
            res = analyze_audio_chunk(pcm_bytes, session_id="test_ai", chunk_index=0, sample_rate=sr)
            ai_scores.append(res.risk_score)

        human_scores = []
        for hf in human_files:
            sr, data = wavfile.read(str(hf))
            if data.ndim > 1:
                data = data.mean(axis=1)
            pcm_bytes = data.astype('int16').tobytes()
            res = analyze_audio_chunk(pcm_bytes, session_id="test_human", chunk_index=0, sample_rate=sr)
            human_scores.append(res.risk_score)

        if ai_scores:
            mean_ai = sum(ai_scores) / len(ai_scores)
            ai_flagged = sum(1 for s in ai_scores if s >= 0.35)
            self.assertGreaterEqual(ai_flagged / len(ai_scores), 0.80, "At least 80% of AI samples must trigger detection")
            self.assertGreater(mean_ai, 0.70, "Average AI risk score must exceed 0.70")

        if human_scores:
            human_safe = sum(1 for s in human_scores if s < 0.35)
            self.assertGreaterEqual(human_safe / len(human_scores), 0.80, "At least 80% of Human samples must stay in SAFE band")

    def test_external_speaker_playback_separation(self):
        """Verify BOTH AI and Human separate accurately when attenuated & band-limited (speaker -> mic)."""
        if not DATASET_DIR.exists():
            return
        from scipy.signal import butter, filtfilt
        import numpy as np

        rng = np.random.default_rng(101)
        ai_files = sorted((DATASET_DIR / "ai").glob("*.wav"))[50:65]
        hu_files = sorted((DATASET_DIR / "human").glob("*.wav"))[50:65]
        if not ai_files or not hu_files:
            return

        def pass_through_speaker(raw_pcm_f32, sr):
            if sr != 16000:
                n = int(len(raw_pcm_f32) * 16000 / sr)
                raw_pcm_f32 = np.interp(np.linspace(0, len(raw_pcm_f32), n, endpoint=False), np.arange(len(raw_pcm_f32)), raw_pcm_f32)
            b, a = butter(4, [240 / 8000, 3600 / 8000], btype="band")
            y_sp = filtfilt(b, a, raw_pcm_f32).astype(np.float32)
            if len(y_sp) > 420:
                y_sp[420:] += 0.14 * y_sp[:-420]
            y_sp = y_sp * 0.25 + rng.normal(0.0, 0.004, len(y_sp)).astype(np.float32)
            return np.clip(y_sp * 32767.0, -32768, 32767).astype(np.int16).tobytes()

        ai_hits, hu_safe = 0, 0
        for af in ai_files:
            sr, d = wavfile.read(str(af))
            if d.ndim > 1: d = d.mean(axis=1)
            pcm = pass_through_speaker(d.astype(np.float32) / 32768.0, sr)
            res = analyze_audio_chunk(pcm, session_id="spkr_ai", chunk_index=0, sample_rate=16000)
            if res.verdict in ("AI_DETECTED", "AI_SUSPECTED"):
                ai_hits += 1

        for hf in hu_files:
            sr, d = wavfile.read(str(hf))
            if d.ndim > 1: d = d.mean(axis=1)
            pcm = pass_through_speaker(d.astype(np.float32) / 32768.0, sr)
            res = analyze_audio_chunk(pcm, session_id="spkr_hu", chunk_index=0, sample_rate=16000)
            if res.verdict == "HUMAN":
                hu_safe += 1

        self.assertGreaterEqual(ai_hits / len(ai_files), 0.85, f"Speaker AI detection too low: {ai_hits}/{len(ai_files)}")
        self.assertGreaterEqual(hu_safe / len(hu_files), 0.85, f"Speaker Human safe rate too low: {hu_safe}/{len(hu_files)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
