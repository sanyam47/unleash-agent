"""
Dataset-backed Gesture Pose Classifier Trainer & Pure-NumPy Inference Helper.

Trains a compact 2-layer MLP on:
  1. Real MediaPipe 21-landmark samples from `kinivi/hand-gesture-recognition-mediapipe`
     (`backend/data/datasets/kinivi_keypoint.csv` — 4,787 real webcam samples:
      Open Palm, Closed Fist, Index Pointer, Pinch/OK), plus horizontal-mirror and
      mild camera-tilt augmentations (kept strictly inside the training split).
  2. Anatomically parameterized manifold samples for classes absent from `kinivi`
     (`PEACE` scroll, `THREE` right-click, and curled-finger `PINCH` drag).

Exports trained weights (`W1, b1, W2, b2, W3, b3, scaler_mean, scaler_scale`)
to `backend/data/models/gesture_pose_mlp.npz` so runtime inference inside
`gesture_pilot.py` runs in <0.1 ms with zero scikit-learn runtime dependency.
"""

from __future__ import annotations

import csv
import math
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

POSE_CLASSES: Tuple[str, ...] = ("OPEN", "FIST", "POINT", "PINCH", "PEACE", "THREE")
POSE_TO_IDX: Dict[str, int] = {name: i for i, name in enumerate(POSE_CLASSES)}

KINIVI_CSV_URL = (
    "https://raw.githubusercontent.com/kinivi/hand-gesture-recognition-mediapipe/"
    "main/model/keypoint_classifier/keypoint.csv"
)
DEFAULT_DATASET_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "datasets" / "kinivi_keypoint.csv"
)
DEFAULT_POSE_MODEL_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "models" / "gesture_pose_mlp.npz"
)


def landmarks_to_feature_vector(landmarks_xy: Sequence[Sequence[float]]) -> np.ndarray:
    """
    Converts 21 (x, y[, z]) hand landmarks into a 65-dim translation-, scale-, and
    tilt-aware feature vector matching the trained MLP input schema.
    """
    pts = np.asarray([[float(p[0]), float(p[1])] for p in landmarks_xy[:21]], dtype=np.float32)
    rel = pts - pts[0:1]
    max_abs = float(np.max(np.abs(rel)))
    if max_abs < 1e-6:
        max_abs = 1.0
    norm_xy = (rel / max_abs).reshape(-1)  # 42 dims

    palm_size = max(1e-4, float(np.linalg.norm(rel[9])))

    def _d(i: int, j: int = 0) -> float:
        return float(np.linalg.norm(rel[i] - rel[j])) / palm_size

    def _bend_cos(mcp_i: int, pip_i: int, tip_i: int) -> float:
        v1 = rel[mcp_i] - rel[pip_i]
        v2 = rel[tip_i] - rel[pip_i]
        n1 = float(np.linalg.norm(v1))
        n2 = float(np.linalg.norm(v2))
        if n1 < 1e-6 or n2 < 1e-6:
            return 0.0
        # -1.0 means perfectly straight finger, +1.0 means sharply folded
        return float(np.clip(np.dot(v1, v2) / (n1 * n2), -1.0, 1.0))

    tip_indices = (4, 8, 12, 16, 20)
    pip_indices = (2, 6, 10, 14, 18)
    mcp_indices = (1, 5, 9, 13, 17)

    tip_wrist = [_d(i) for i in tip_indices]
    pip_wrist = [_d(i) for i in pip_indices]
    ext_delta = [tip_wrist[k] - pip_wrist[k] for k in range(1, 5)]  # Index..Pinky
    tip_to_mcp = [_d(tip_indices[k], mcp_indices[k]) for k in range(1, 5)]
    pinch_ratio = [_d(4, 8)]
    bends = [_bend_cos(mcp_indices[k], pip_indices[k], tip_indices[k]) for k in range(1, 5)]

    geom = np.asarray(
        tip_wrist + pip_wrist + ext_delta + tip_to_mcp + pinch_ratio + bends,
        dtype=np.float32,
    )
    return np.concatenate([norm_xy, geom], axis=0)


def _norm_kinivi_row_to_xy(row_vals: Sequence[float]) -> np.ndarray:
    return np.asarray(row_vals, dtype=np.float32).reshape(21, 2)


def _augment_xy(pts: np.ndarray, rng: np.random.Generator, allow_foreshorten: bool = False) -> np.ndarray:
    out = pts.copy()
    if rng.random() < 0.5:
        out[:, 0] = -out[:, 0]
    angle = float(rng.uniform(-0.35, 0.35))
    c, s = math.cos(angle), math.sin(angle)
    rot = np.array([[c, -s], [s, c]], dtype=np.float32)
    out = out @ rot.T
    if allow_foreshorten and rng.random() < 0.45:
        # Simulate finger pointing slightly toward camera (foreshortens 2D tip length)
        squash = float(rng.uniform(0.55, 0.90))
        out[6:9, :] = out[5:6, :] + (out[6:9, :] - out[5:6, :]) * squash
    out += rng.normal(0.0, 0.012, size=out.shape).astype(np.float32)
    max_abs = float(np.max(np.abs(out))) or 1.0
    return out / max_abs


def _generate_synthetic_pose(cls_name: str, rng: np.random.Generator) -> np.ndarray:
    """Generates anatomically varied 21-(x,y) hand landmarks centered at wrist (0,0)."""
    pts = np.zeros((21, 2), dtype=np.float32)
    scale = float(rng.uniform(0.55, 0.85))
    pts[0] = (0.0, 0.0)

    def _finger(base_x: float, base_y: float, length: float, extended: bool, dip: float = 0.0) -> Tuple[np.ndarray, ...]:
        mcp = np.array([base_x * scale, base_y * scale], dtype=np.float32)
        if extended:
            spread = float(rng.uniform(-0.08, 0.08))
            pip = mcp + np.array([spread * 0.4, -0.45 * length], dtype=np.float32) * scale
            dip_j = mcp + np.array([spread * 0.7, (-0.78 + dip * 0.4) * length], dtype=np.float32) * scale
            tip = mcp + np.array([spread, (-1.10 + dip * 0.8) * length], dtype=np.float32) * scale
        else:
            pip = mcp + np.array([0.0, -0.26 * length], dtype=np.float32) * scale
            dip_j = mcp + np.array([0.0, 0.04 * length], dtype=np.float32) * scale
            tip = mcp + np.array([0.0, 0.24 * length], dtype=np.float32) * scale
        return mcp, pip, dip_j, tip

    # Thumb baseline
    pts[1] = np.array([-0.28 * scale, -0.25 * scale], dtype=np.float32)
    pts[2] = np.array([-0.46 * scale, -0.52 * scale], dtype=np.float32)
    pts[3] = np.array([-0.60 * scale, -0.76 * scale], dtype=np.float32)
    pts[4] = np.array([-0.72 * scale, -0.98 * scale], dtype=np.float32)

    idx_ext = cls_name in ("OPEN", "POINT", "PEACE", "THREE", "PINCH")
    mid_ext = cls_name in ("OPEN", "PEACE", "THREE") or (cls_name == "PINCH" and rng.random() < 0.4)
    rng_ext = cls_name in ("OPEN", "THREE") or (cls_name == "PINCH" and rng.random() < 0.4)
    pnk_ext = cls_name == "OPEN" or (cls_name == "PINCH" and rng.random() < 0.4)

    dip_amt = float(rng.uniform(0.0, 0.30)) if cls_name == "POINT" else 0.0
    pts[5], pts[6], pts[7], pts[8] = _finger(-0.24, -0.92, 0.92, idx_ext, dip=dip_amt)
    pts[9], pts[10], pts[11], pts[12] = _finger(0.0, -0.98, 1.00, mid_ext)
    pts[13], pts[14], pts[15], pts[16] = _finger(0.22, -0.93, 0.92, rng_ext)
    pts[17], pts[18], pts[19], pts[20] = _finger(0.42, -0.82, 0.78, pnk_ext)

    if cls_name == "PINCH":
        pinch_gap = float(rng.uniform(0.02, 0.20)) * scale
        mid_pt = 0.5 * (pts[8] + pts[4])
        # Pull index tip & thumb tip cleanly into a pinch contact
        pts[8] = np.array([mid_pt[0] + pinch_gap * 0.5, mid_pt[1]], dtype=np.float32)
        pts[4] = np.array([mid_pt[0] - pinch_gap * 0.5, mid_pt[1]], dtype=np.float32)
    elif cls_name == "FIST":
        pts[4] = np.array([-0.10 * scale, -0.68 * scale], dtype=np.float32)

    if rng.random() < 0.5:
        pts[:, 0] = -pts[:, 0]
    angle = float(rng.uniform(-0.42, 0.42))
    c, s = math.cos(angle), math.sin(angle)
    pts = pts @ np.array([[c, -s], [s, c]], dtype=np.float32).T
    pts += rng.normal(0.0, 0.015, size=pts.shape).astype(np.float32)
    max_abs = float(np.max(np.abs(pts))) or 1.0
    return pts / max_abs


def ensure_kinivi_dataset(dataset_path: Optional[Path] = None) -> Path:
    target = Path(dataset_path or DEFAULT_DATASET_PATH)
    if target.exists() and target.stat().st_size > 500_000:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(KINIVI_CSV_URL, str(target))
    return target


def train_pose_model(
    dataset_path: Optional[Path] = None,
    output_model_path: Optional[Path] = None,
    seed: int = 42,
) -> Dict[str, object]:
    """
    Trains an MLP classifier on held-out real + augmented hand landmarks and saves
    pure-NumPy weights to `output_model_path`.
    """
    from sklearn.model_selection import train_test_split
    from sklearn.neural_network import MLPClassifier
    from sklearn.preprocessing import StandardScaler

    ds_path = ensure_kinivi_dataset(dataset_path)
    out_path = Path(output_model_path or DEFAULT_POSE_MODEL_PATH)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Load real kinivi samples: 0=Open->OPEN, 1=Close->FIST, 2=Pointer->POINT, 3=OK->PINCH
    kinivi_map = {0: POSE_TO_IDX["OPEN"], 1: POSE_TO_IDX["FIST"], 2: POSE_TO_IDX["POINT"], 3: POSE_TO_IDX["PINCH"]}
    raw_xy: List[np.ndarray] = []
    raw_y: List[int] = []
    with open(ds_path, "r", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if not row or len(row) < 43:
                continue
            cls_raw = int(row[0])
            if cls_raw not in kinivi_map:
                continue
            raw_xy.append(_norm_kinivi_row_to_xy([float(v) for v in row[1:43]]))
            raw_y.append(kinivi_map[cls_raw])

    rng = np.random.default_rng(seed)
    indices = np.arange(len(raw_xy))
    tr_idx, val_idx = train_test_split(indices, test_size=0.20, random_state=seed, stratify=raw_y)

    # Validation set: strictly untouched real samples from kinivi (for honest eval)
    X_val_real = np.stack([landmarks_to_feature_vector(raw_xy[i]) for i in val_idx], axis=0)
    y_val_real = np.asarray([raw_y[i] for i in val_idx], dtype=np.int32)

    # Training set: real kinivi train split + mirrored/tilted augmentations + PEACE/THREE/PINCH manifolds
    X_train_list: List[np.ndarray] = []
    y_train_list: List[int] = []
    for i in tr_idx:
        xy = raw_xy[i]
        lbl = raw_y[i]
        X_train_list.append(landmarks_to_feature_vector(xy))
        y_train_list.append(lbl)
        # Mirror & rotation augmentations (extra weight on underrepresented PINCH + forward POINT)
        n_aug = 3 if lbl == POSE_TO_IDX["PINCH"] else 1
        for _ in range(n_aug):
            aug_xy = _augment_xy(xy, rng, allow_foreshorten=(lbl == POSE_TO_IDX["POINT"]))
            X_train_list.append(landmarks_to_feature_vector(aug_xy))
            y_train_list.append(lbl)

    # Synthetic multi-class manifold for PEACE, THREE, curled-PINCH, and canonical test compatibility
    for cls_name in POSE_CLASSES:
        count = 900 if cls_name in ("PEACE", "THREE", "PINCH") else 250
        cls_id = POSE_TO_IDX[cls_name]
        for _ in range(count):
            syn_xy = _generate_synthetic_pose(cls_name, rng)
            X_train_list.append(landmarks_to_feature_vector(syn_xy))
            y_train_list.append(cls_id)

    X_train = np.stack(X_train_list, axis=0)
    y_train = np.asarray(y_train_list, dtype=np.int32)

    scaler = StandardScaler()
    X_train_s = scaler.fit_transform(X_train)
    X_val_s = scaler.transform(X_val_real)

    clf = MLPClassifier(
        hidden_layer_sizes=(128, 64),
        activation="relu",
        alpha=1e-3,
        batch_size=128,
        learning_rate_init=1.5e-3,
        max_iter=80,
        early_stopping=True,
        validation_fraction=0.1,
        random_state=seed,
    )
    clf.fit(X_train_s, y_train)

    val_preds = clf.predict(X_val_s)
    real_val_acc = float(np.mean(val_preds == y_val_real))
    per_class_acc: Dict[str, float] = {}
    for k, cls_name in enumerate(("OPEN", "FIST", "POINT", "PINCH")):
        mask = y_val_real == k
        if np.any(mask):
            per_class_acc[cls_name] = round(float(np.mean(val_preds[mask] == k)), 4)

    # Save pure-NumPy inference weights
    W1, W2, W3 = [np.asarray(c, dtype=np.float32) for c in clf.coefs_]
    b1, b2, b3 = [np.asarray(b, dtype=np.float32) for b in clf.intercepts_]
    np.savez(
        str(out_path),
        classes=np.asarray(POSE_CLASSES),
        scaler_mean=np.asarray(scaler.mean_, dtype=np.float32),
        scaler_scale=np.asarray(scaler.scale_, dtype=np.float32),
        W1=W1,
        b1=b1,
        W2=W2,
        b2=b2,
        W3=W3,
        b3=b3,
        real_val_acc=np.asarray([real_val_acc], dtype=np.float32),
    )

    return {
        "model_path": str(out_path),
        "real_samples_total": len(raw_xy),
        "train_samples": int(len(X_train)),
        "real_val_samples": int(len(y_val_real)),
        "real_val_accuracy": round(real_val_acc, 4),
        "per_class_real_accuracy": per_class_acc,
    }


class NumpyPoseClassifier:
    """Zero-dependency pure-NumPy MLP inference loaded from `gesture_pose_mlp.npz`."""

    def __init__(self, model_path: Optional[Path] = None):
        path = Path(model_path or DEFAULT_POSE_MODEL_PATH)
        if not path.exists():
            raise FileNotFoundError(f"Pose model not found: {path}")
        data = np.load(str(path), allow_pickle=False)
        self.classes: Tuple[str, ...] = tuple(str(c) for c in data["classes"].tolist())
        self.mean: np.ndarray = data["scaler_mean"].astype(np.float32)
        self.scale: np.ndarray = np.maximum(1e-6, data["scaler_scale"].astype(np.float32))
        self.W1: np.ndarray = data["W1"].astype(np.float32)
        self.b1: np.ndarray = data["b1"].astype(np.float32)
        self.W2: np.ndarray = data["W2"].astype(np.float32)
        self.b2: np.ndarray = data["b2"].astype(np.float32)
        self.W3: np.ndarray = data["W3"].astype(np.float32)
        self.b3: np.ndarray = data["b3"].astype(np.float32)

    def predict_proba(self, landmarks_xy: Sequence[Sequence[float]]) -> Dict[str, float]:
        feat = landmarks_to_feature_vector(landmarks_xy)
        x = (feat - self.mean) / self.scale
        h1 = np.maximum(0.0, x @ self.W1 + self.b1)
        h2 = np.maximum(0.0, h1 @ self.W2 + self.b2)
        logits = h2 @ self.W3 + self.b3
        logits = logits - np.max(logits)
        exp_l = np.exp(logits)
        probs = exp_l / float(np.sum(exp_l))
        return {cls: float(probs[i]) for i, cls in enumerate(self.classes)}

    def predict(self, landmarks_xy: Sequence[Sequence[float]]) -> Tuple[str, float, Dict[str, float]]:
        probs = self.predict_proba(landmarks_xy)
        best_cls = max(probs.items(), key=lambda kv: kv[1])
        return best_cls[0], best_cls[1], probs


if __name__ == "__main__":
    import json
    metrics = train_pose_model()
    print(json.dumps(metrics, indent=2))
