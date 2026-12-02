"""
SentinelShield AI — Speaker-Invariant Dual-Domain Voice Model Trainer.

Trains on clean audio AND simulated external-speaker -> microphone playback + 0.6s sub-chunks
from data/voice_data/ (and data/voice data1/ if present) using the shared 29-biomarker extractor
in backend/services/voice_dsp.py so production inference matches training 100%.
"""
import os
import sys
import time
from pathlib import Path
from collections import defaultdict
import numpy as np
import scipy.io.wavfile as wavfile
from scipy.signal import butter, filtfilt, lfilter, fftconvolve
import joblib

from sklearn.model_selection import train_test_split, StratifiedKFold, cross_val_score
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import RandomForestClassifier, HistGradientBoostingClassifier, VotingClassifier
from sklearn.metrics import classification_report, confusion_matrix, roc_auc_score, accuracy_score

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR.parent))

from backend.services.voice_dsp import extract_dataset_feature_vector, FEATURE_NAMES

MODELS_DIR = BASE_DIR / "models"
MODELS_DIR.mkdir(parents=True, exist_ok=True)
MODEL_OUTPUT_PATH = MODELS_DIR / "voice_classifier.joblib"

CANDIDATE_DIRS = [
    BASE_DIR.parent / "data" / "voice data1",
    BASE_DIR.parent / "data" / "voice_data",
]


def load_16k(fpath: Path) -> np.ndarray:
    sr, data = wavfile.read(str(fpath))
    dt = data.dtype
    data = data[: int(sr * 5.2)]
    if data.ndim > 1:
        data = data.mean(axis=1)
    y = data.astype(np.float32)
    if np.issubdtype(dt, np.integer):
        y /= float(np.iinfo(dt).max)
    else:
        mx = float(np.max(np.abs(y))) if len(y) else 1.0
        if mx > 1.0:
            y /= mx
    if sr != 16000 and len(y) > 0:
        n = int(len(y) * 16000 / sr)
        y = np.interp(np.linspace(0, len(y), n, endpoint=False), np.arange(len(y)), y).astype(np.float32)
    if len(y) > 80000:
        y = y[:80000]
    return y


_SPKR_FILTERS = [butter(3, [lo / 8000.0, hi / 8000.0], btype="band") for lo, hi in [(220.0, 3200.0), (260.0, 3600.0), (310.0, 3900.0), (200.0, 4200.0)]]
_NOISE_LP_FILTERS = [butter(1, f / 8000.0, btype="low") for f in (900.0, 1400.0, 2200.0)]
_LAPTOP_MIC_FILTERS = [butter(2, f / 8000.0, btype="low") for f in (3600.0, 4600.0, 6000.0)]


def simulate_dry_laptop_mic(y: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Close laptop/USB microphone coloration & mild AGC compression without room echo."""
    b, a = _LAPTOP_MIC_FILTERS[int(rng.integers(0, len(_LAPTOP_MIC_FILTERS)))]
    y_m = lfilter(b, a, np.tanh(y * float(rng.uniform(0.9, 1.8)))).astype(np.float32)
    gain = float(rng.uniform(0.28, 1.0))
    noise = rng.normal(0.0, float(rng.uniform(0.0005, 0.003)), len(y_m)).astype(np.float32)
    return np.clip(y_m * gain + noise, -1.0, 1.0)


def simulate_external_speaker_mic(y: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Apply physical loudspeaker bandpass + mild room echo + ambient mic noise."""
    b, a = _SPKR_FILTERS[int(rng.integers(0, len(_SPKR_FILTERS)))]
    y_sp = lfilter(b, a, y).astype(np.float32)

    delay1 = int(rng.integers(240, 640))
    if len(y_sp) > delay1:
        y_sp[delay1:] += float(rng.uniform(0.08, 0.22)) * y_sp[:-delay1]

    gain = float(rng.uniform(0.14, 0.65))
    y_sp = y_sp * gain
    rms = float(np.sqrt(np.mean(y_sp ** 2))) + 1e-6
    snr_lin = 10.0 ** (-float(rng.uniform(14.0, 26.0)) / 20.0)
    noise = rng.normal(0.0, rms * snr_lin, len(y_sp)).astype(np.float32)
    return np.clip(y_sp + noise, -1.0, 1.0)


def simulate_real_room_speaker_mic(y: np.ndarray, rng: np.random.Generator, harsh: bool = False) -> np.ndarray:
    """Apply nonlinear speaker compression + bandpass + RT60 room reverb + fan hum & colored room noise."""
    y_sp = np.tanh(y * float(rng.uniform(1.1, 2.4))).astype(np.float32)
    b, a = _SPKR_FILTERS[int(rng.integers(0, len(_SPKR_FILTERS)))]
    y_sp = lfilter(b, a, y_sp).astype(np.float32)

    ir_len = int(rng.integers(1200, 4400))
    ir = np.zeros(ir_len, dtype=np.float32)
    ir[0] = 1.0
    decay = float(rng.uniform(400.0, 1400.0))
    ir[50:] = (
        rng.normal(0.0, 1.0, ir_len - 50).astype(np.float32)
        * np.exp(-np.arange(ir_len - 50, dtype=np.float32) / decay)
        * float(rng.uniform(0.03, 0.12))
    )
    ir /= (float(np.sqrt(np.sum(ir ** 2))) + 1e-6)
    y_sp = fftconvolve(y_sp, ir, mode="full")[: len(y_sp)].astype(np.float32)

    sig_amp = float(rng.uniform(0.08, 0.35))
    y_sp = y_sp / (float(np.max(np.abs(y_sp))) + 1e-6) * sig_amp

    t = np.arange(len(y_sp), dtype=np.float32) / 16000.0
    hum_freq = float(rng.choice([50.0, 60.0, 100.0]))
    hum = float(rng.uniform(0.002, 0.014)) * np.sin(
        2.0 * np.pi * hum_freq * t + float(rng.uniform(0.0, 6.28))
    )
    n_lvl = float(rng.uniform(0.007, 0.022) if harsh else rng.uniform(0.003, 0.015))
    w = rng.normal(0.0, n_lvl, len(y_sp)).astype(np.float32)
    if harsh:
        return np.clip(y_sp + w + hum, -1.0, 1.0).astype(np.float32)
    b_l, a_l = _NOISE_LP_FILTERS[int(rng.integers(0, len(_NOISE_LP_FILTERS)))]
    return np.clip(y_sp + lfilter(b_l, a_l, w) + hum, -1.0, 1.0).astype(np.float32)


def group_files(files):
    grouped = defaultdict(list)
    for f in files:
        parts = f.stem.split("_")
        if f.name.startswith("ai_yt_") or f.name.startswith("human_yt_"):
            cat = "yt_" + (parts[2] if len(parts) > 2 else "misc")
        else:
            cat = parts[1] if len(parts) > 1 else "misc"
        grouped[cat].append(f)
    return grouped


def train_model(sample_limit_per_category: int = 110):
    dataset_dir = next((d for d in CANDIDATE_DIRS if d.exists() and (d / "ai").exists()), None)
    if dataset_dir is None:
        print("Error: No dataset folder found.")
        sys.exit(1)

    ai_all = sorted(list((dataset_dir / "ai").glob("*.wav")))
    hu_all = sorted(list((dataset_dir / "human").glob("*.wav")))
    print(f"Dataset directory: {dataset_dir} ({len(ai_all)} AI + {len(hu_all)} Human)")

    ai_grouped = group_files(ai_all)
    hu_grouped = group_files(hu_all)

    selected_ai, selected_hu = [], []
    for cat in sorted(ai_grouped.keys()):
        if cat in hu_grouped:
            cap = 400 if cat == "en" else sample_limit_per_category
            ai_c = ai_grouped[cat]
            hu_c = hu_grouped[cat]
            step_a = max(1, len(ai_c) // cap)
            step_h = max(1, len(hu_c) // cap)
            selected_ai.extend(ai_c[::step_a][:cap])
            selected_hu.extend(hu_c[::step_h][:cap])

    print(f"Selected {len(selected_ai)} AI + {len(selected_hu)} Human source clips across {len(ai_grouped)} categories.")

    # Split at source-file level FIRST so clean + speaker variants NEVER leak across train & test!
    files_paired = [(f, 1) for f in selected_ai] + [(f, 0) for f in selected_hu]
    train_pairs, test_pairs = train_test_split(
        files_paired, test_size=0.20, random_state=42, stratify=[lbl for _, lbl in files_paired]
    )

    rng = np.random.default_rng(42)

    def build_features(pairs, augment_chunks=True):
        X_list, y_list, meta = [], [], []
        t0 = time.perf_counter()
        for idx, (fpath, label) in enumerate(pairs):
            try:
                y_w = load_16k(fpath)
                fv_clean = extract_dataset_feature_vector(y_w, 16000)
                if fv_clean is not None:
                    X_list.append(fv_clean); y_list.append(label); meta.append("clean")

                y_mic = simulate_dry_laptop_mic(y_w, rng)
                fv_mic = extract_dataset_feature_vector(y_mic, 16000)
                if fv_mic is not None:
                    X_list.append(fv_mic); y_list.append(label); meta.append("laptop_mic")

                y_sp = simulate_external_speaker_mic(y_w, rng)
                fv_sp = extract_dataset_feature_vector(y_sp, 16000)
                if fv_sp is not None:
                    X_list.append(fv_sp); y_list.append(label); meta.append("speaker")

                y_rm = simulate_real_room_speaker_mic(y_w, rng, harsh=False)
                fv_rm = extract_dataset_feature_vector(y_rm, 16000)
                if fv_rm is not None:
                    X_list.append(fv_rm); y_list.append(label); meta.append("real_room")

                y_hr = simulate_real_room_speaker_mic(y_w, rng, harsh=True)
                fv_hr = extract_dataset_feature_vector(y_hr, 16000)
                if fv_hr is not None:
                    X_list.append(fv_hr); y_list.append(label); meta.append("harsh_room")

                if augment_chunks and len(y_rm) > 24000:
                    fv_chunk = extract_dataset_feature_vector(y_rm[2000:24000], 16000)
                    if fv_chunk is not None:
                        X_list.append(fv_chunk); y_list.append(label); meta.append("chunk")
            except Exception:
                pass
            if (idx + 1) % 300 == 0 or idx == len(pairs) - 1:
                print(f"  Processed {idx + 1}/{len(pairs)} files ({time.perf_counter() - t0:.1f}s)")
        return np.array(X_list), np.array(y_list), np.array(meta)

    print("Extracting training features (clean + speaker + real_room + harsh_room + 1.0s chunk)...")
    X_train, y_train, _ = build_features(train_pairs, augment_chunks=True)

    print("Extracting holdout test features (unseen source speakers/voices)...")
    X_test, y_test, meta_test = build_features(test_pairs, augment_chunks=True)

    scaler = StandardScaler()
    X_train_scaled = scaler.fit_transform(X_train)
    X_test_scaled = scaler.transform(X_test)

    hgb = HistGradientBoostingClassifier(
        max_iter=320, max_depth=7, learning_rate=0.07, min_samples_leaf=15, random_state=42
    )
    rf = RandomForestClassifier(n_estimators=160, max_depth=20, random_state=42, n_jobs=1)
    clf = VotingClassifier(estimators=[("hgb", hgb), ("rf", rf)], voting="soft", weights=[2, 1])

    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    cv_acc = cross_val_score(hgb, X_train_scaled, y_train, cv=skf, scoring="accuracy")
    print(f"\n5-Fold CV Accuracy (HGB): {np.mean(cv_acc)*100:.2f}% (+/- {np.std(cv_acc)*100:.2f}%)")

    clf.fit(X_train_scaled, y_train)
    y_prob = clf.predict_proba(X_test_scaled)[:, 1]
    y_pred = (y_prob >= 0.52).astype(int)

    overall_acc = accuracy_score(y_test, y_pred)
    overall_auc = roc_auc_score(y_test, y_prob)
    print(f"\nOVERALL HOLDOUT Accuracy: {overall_acc*100:.2f}% | ROC-AUC: {overall_auc:.4f}")
    print("Overall Confusion Matrix:\n", confusion_matrix(y_test, y_pred))

    for cond in ("clean", "laptop_mic", "speaker", "real_room", "harsh_room", "chunk"):
        mask = meta_test == cond
        if np.any(mask):
            c_acc = accuracy_score(y_test[mask], y_pred[mask])
            c_auc = roc_auc_score(y_test[mask], y_prob[mask])
            cm = confusion_matrix(y_test[mask], y_pred[mask])
            print(f"  [{cond:8s}] Acc={c_acc*100:.2f}% | AUC={c_auc:.4f} | AI={cm[1,1]}/{cm[1].sum()} | HU={cm[0,0]}/{cm[0].sum()}")

    payload = {
        "model": clf,
        "scaler": scaler,
        "feature_names": FEATURE_NAMES,
        "accuracy": float(overall_acc),
        "roc_auc": float(overall_auc),
        "total_samples": len(ai_all) + len(hu_all),
        "trained_samples": len(X_train) + len(X_test),
        "version": "4.0.0_speaker_robust_dual_domain",
    }
    joblib.dump(payload, MODEL_OUTPUT_PATH)
    print(f"\n[SUCCESS] Saved speaker-robust classifier to: {MODEL_OUTPUT_PATH}")


if __name__ == "__main__":
    train_model(sample_limit_per_category=100)
