"""首步已经接近归位时，以原尺寸特征检查到前参照的距离是否收缩。"""

import cv2
import numpy as np

from .fallback import _SIFT_LOCK
from .geometry import span


def desc(im):
    h, w = im.shape
    if w >= 3200:
        im = cv2.resize(im, (1600, max(1, round(h * 1600 / w))), interpolation=cv2.INTER_AREA)
        h, w = im.shape
    mask = np.zeros_like(im)
    mask[int(0.046 * h) : int(0.925 * h), int(0.032 * w) : int(0.96 * w)] = 255
    mask[int(0.69 * h) :, int(0.8 * w) :] = 0
    mask[int(0.32 * h) : int(0.72 * h), int(0.31 * w) : int(0.69 * w)] = 0
    now = cv2.createCLAHE(2.0, (16, 10)).apply(im)
    with _SIFT_LOCK:
        kp, d = cv2.SIFT_create(nfeatures=8300, contrastThreshold=0.014, edgeThreshold=16).detectAndCompute(
            now, mask
        )
    if d is None:
        return np.empty((0, 2)), None
    points = np.float32([p.pt for p in kp]) * 2400 / w
    return points, np.sqrt(d / np.maximum(d.sum(axis=1, keepdims=True), 1e-6))


def corr(a, b):
    p, d = a
    q, e = b
    if min(len(p), len(q)) < 4:
        return p[:0], p[:0]
    # Match from current image into the earlier one. No agreement with a prior onset is required.
    candidates = []
    for u, v in cv2.BFMatcher().knnMatch(d, e, k=2):
        if u.distance < 0.81 * v.distance:
            candidates.append((u.distance, u.queryIdx, u.trainIdx))
    seen = set()
    m = []
    for _, i, j in sorted(candidates):
        a0 = tuple((p[i] / 5).astype(int))
        b0 = tuple((q[j] / 5).astype(int))
        if (0, a0) in seen or (1, b0) in seen:
            continue
        seen.add((0, a0))
        seen.add((1, b0))
        m.append((i, j))
    if not m:
        return p[:0], p[:0]
    u, v = np.array(m).T
    return p[u], q[v]


def project(p, H):
    return cv2.perspectiveTransform(np.asarray(p, dtype="f").reshape(-1, 1, 2), H).reshape(-1, 2)


def norm(v):
    return np.hypot(v[:, 0], v[:, 1])


def layout(p):
    z = np.floor(p / [480.0, 292.5]).astype(int)
    s = np.ptp(p, axis=0) / [2400, 1170]
    return [len(set(map(tuple, z))), round(s[0], 3), round(s[1], 3)]


def estimate(p, q):
    if len(p) < 12:
        return None
    split = np.arange(len(p)) % 3 == 1
    H, _ = cv2.findHomography(p[~split], q[~split], cv2.RANSAC, 3.6, maxIters=1500, confidence=0.998)
    if H is None:
        return None
    err = norm(project(p, H) - q)
    m = err < 3.6
    if m.sum() < 8:
        return None
    v = q[m] - p[m]
    s = norm(v)
    test = np.array([[700, 200], [1700, 200], [700, 900], [1700, 900]], dtype="f")
    projected = project(test, H)
    if not (
        np.all(np.diff(projected.reshape(2, 2, 2), axis=1)[:, :, 0] > 240)
        and np.all(np.diff(projected.reshape(2, 2, 2), axis=0)[:, :, 1] > 130)
    ):
        return None
    return {
        "n": m.sum(),
        "test": (m & split).sum(),
        "regions": layout(p[m]),
        "held": layout(p[m & split]) if (m & split).any() else None,
        "err": round(np.median(err[m]).item(), 4),
        "dist": round(np.median(s).item(), 4),
        "vec": np.median(v, axis=0).round(4).tolist(),
        "H": H.astype(float).round(9).tolist(),
    }


def near(images, left, f, check):
    ref = desc(images[left])
    check()
    a = estimate(*corr(desc(images[f - 1]), ref))
    check()
    b = estimate(*corr(desc(images[f]), ref))
    return bool(
        a
        and b
        and min(a["test"], b["test"]) >= 5
        and span(a["regions"])
        and span(b["regions"])
        and a["dist"] > 12
        and b["dist"] < 0.60 * a["dist"]
    )
