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
from scipy.signal import butter, filtfilt
import joblib

from sklearn.model_selection import train_test_split, StratifiedKFold, cross_val_score
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import RandomForestClassifier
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


def simulate_external_speaker_mic(y: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Apply physical loudspeaker bandpass + mild room echo + ambient mic noise."""
    low = float(rng.uniform(180.0, 340.0))
    high = float(rng.uniform(3100.0, 4800.0))
    b, a = butter(4, [low / 8000.0, high / 8000.0], btype="band")
    y_sp = filtfilt(b, a, y).astype(np.float32)

    delay1 = int(rng.integers(240, 640))
    if len(y_sp) > delay1:
        y_sp[delay1:] += float(rng.uniform(0.08, 0.22)) * y_sp[:-delay1]

    gain = float(rng.uniform(0.14, 0.65))
    y_sp = y_sp * gain
    rms = float(np.sqrt(np.mean(y_sp ** 2))) + 1e-6
    snr_lin = 10.0 ** (-float(rng.uniform(14.0, 26.0)) / 20.0)
    noise = rng.normal(0.0, rms * snr_lin, len(y_sp)).astype(np.float32)
    return np.clip(y_sp + noise, -1.0, 1.0)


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


def train_model(sample_limit_per_category: int = 150):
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
            cap = 550 if cat == "en" else sample_limit_per_category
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

                y_sp = simulate_external_speaker_mic(y_w, rng)
                fv_sp = extract_dataset_feature_vector(y_sp, 16000)
                if fv_sp is not None:
                    X_list.append(fv_sp); y_list.append(label); meta.append("speaker")

                if augment_chunks and len(y_sp) > 14000:
                    fv_chunk = extract_dataset_feature_vector(y_sp[2000:11600], 16000)
                    if fv_chunk is not None:
                        X_list.append(fv_chunk); y_list.append(label); meta.append("chunk")
            except Exception:
                pass
            if (idx + 1) % 300 == 0 or idx == len(pairs) - 1:
                print(f"  Processed {idx + 1}/{len(pairs)} files ({time.perf_counter() - t0:.1f}s)")
        return np.array(X_list), np.array(y_list), np.array(meta)

    print("Extracting training features (clean + external-speaker + 0.6s chunk)...")
    X_train, y_train, _ = build_features(train_pairs, augment_chunks=True)

    print("Extracting holdout test features (unseen source speakers/voices)...")
    X_test, y_test, meta_test = build_features(test_pairs, augment_chunks=True)

    scaler = StandardScaler()
    X_train_scaled = scaler.fit_transform(X_train)
    X_test_scaled = scaler.transform(X_test)

    clf = RandomForestClassifier(n_estimators=180, max_depth=18, random_state=42, n_jobs=-1)
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    cv_acc = cross_val_score(clf, X_train_scaled, y_train, cv=skf, scoring="accuracy")
    print(f"\n5-Fold CV Accuracy: {np.mean(cv_acc)*100:.2f}% (+/- {np.std(cv_acc)*100:.2f}%)")

    clf.fit(X_train_scaled, y_train)
    y_prob = clf.predict_proba(X_test_scaled)[:, 1]
    y_pred = (y_prob >= 0.52).astype(int)

    overall_acc = accuracy_score(y_test, y_pred)
    overall_auc = roc_auc_score(y_test, y_prob)
    print(f"\nOVERALL HOLDOUT Accuracy: {overall_acc*100:.2f}% | ROC-AUC: {overall_auc:.4f}")
    print("Overall Confusion Matrix:\n", confusion_matrix(y_test, y_pred))

    for cond in ("clean", "speaker", "chunk"):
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
