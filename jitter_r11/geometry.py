"""从原始亮度检测首动，使用暂停前最后一帧正常地图作为透视配准参照。"""

import functools

import cv2
import numpy as np

from frame_types import FRAME_TYPE_PAUSE


def blocks(scale):
    return [
        (slice(i * 36 * scale, (i + 1) * 36 * scale), slice(j * 60 * scale, (j + 1) * 60 * scale))
        for i in range(9)
        for j in range(12)
        if not (2 <= i < 7 and 3 <= j < 9)
    ]


def stat(img, grid):
    res = []
    for a, b in grid:
        tile = img[a, b]
        mu, st = cv2.meanStdDev(tile)
        res.append((tile, float(mu[0, 0]), float(st[0, 0])))
    return res


def change(cur, prev, scale):
    count = 36 * 60 * scale * scale
    vals = []
    for (p, x, y), (q, a, b) in zip(prev, cur):
        if min(y, b) < 6:
            continue
        vals.append((cv2.norm(p, q, cv2.NORM_L2SQR) / count - (x - a) ** 2 - (y - b) ** 2) / (2 * y * b))
    return round(float(np.median(vals)), 7) if vals else None


def norm(z):
    return np.linalg.norm(z, axis=-1)


def qi(a):
    return round(float(a), 4)


def fit(p, q, eps):
    if len(p) < 6:
        return None
    H, ok = cv2.findHomography(p, q, cv2.USAC_MAGSAC, eps, maxIters=8000, confidence=0.999)
    if H is None or ok.sum() < 6:
        return None
    return H, ok[:, 0].astype(bool)


def extent(p, sc):
    u = p / [960 * sc, 540 * sc]
    cells = (u * [6, 4]).astype(int)
    span = np.ptp(u, axis=0)
    return [qi(span[0]), qi(span[1]), len(set(map(tuple, cells)))]


mask = np.full((390, 800), 255, "uint8")
mask[:22] = 0
mask[357:] = 0
mask[:, :40] = 0
mask[:, 770:] = 0
mask[112:280, 234:570] = 0
mask[265:, 682:] = 0
points = np.float32([[x, y] for y in (62, 170, 312) for x in (140, 300, 450, 645)])


def project(p, H):
    return cv2.perspectiveTransform(p.reshape(-1, 1, 2), H).reshape(-1, 2)


def transform(p, q, threshold, source):
    if len(p) < 10:
        return None
    a = fit(p, q, threshold)
    if a is None:
        return None
    H, I = a
    p = p[I]
    q = q[I]
    # No local group without support across the play field.
    if len(p) < 10:
        return None
    ext = extent(p + [80, 60], 1)
    if ext[0] < 0.223 or ext[1] < 0.135 or ext[2] < 4:
        return None
    pos = project(points, H)
    delta = (pos - points) * 3
    lengths = norm(delta)
    area = pos.reshape(3, 4, 2)
    if (
        not np.all(np.diff(area[:, :, 0], axis=1) > 65)
        or not np.all(np.diff(area[:, :, 1], axis=0) > 50)
        or np.max(lengths) > 1350
    ):
        return None
    return [
        qi(np.median(lengths)),
        *[qi(k) for k in np.median(delta, axis=0)],
        len(p),
        int(ext[2]),
        source,
        qi(np.median(norm(project(p, H) - q))),
    ]


def adjacent(a, b, pts, levels):
    if pts is None or len(pts) < 15:
        return None
    args = {"winSize": (19, 19), "maxLevel": levels, "criteria": (3, 14, 0.018)}
    out, st, err = cv2.calcOpticalFlowPyrLK(a, b, pts, None, **args)
    valid = (st[:, 0] > 0) & (err[:, 0] < 16)
    if valid.sum() < 12:
        return None
    p = pts[valid]
    q = out[valid]
    orig, back, _ = cv2.calcOpticalFlowPyrLK(b, a, q, None, **args)
    ok = (back[:, 0] > 0) & (norm(orig - p) < 0.85)
    return transform(p[ok], q[ok], 1.5, "LK")


def bfeat(img):
    kp, d = cv2.ORB_create(
        nfeatures=1650, scaleFactor=1.22, nlevels=5, fastThreshold=10, edgeThreshold=16
    ).detectAndCompute(img, mask)
    return np.float32([v.pt for v in kp]).reshape(-1, 2), d


def geom(a, b):
    x, d = a
    y, e = b
    if min(len(x), len(y)) < 12:
        return None
    bf = cv2.BFMatcher(cv2.NORM_HAMMING)
    pairs = [(i.queryIdx, i.trainIdx) for i, j in bf.knnMatch(d, e, k=2) if i.distance < 0.80 * j.distance]
    if len(pairs) < 12:
        return None
    p, q = np.array(pairs).T
    xx = x[p]
    yy = y[q]
    v = transform(xx, yy, 2.0, "ORB")
    if v is None or v[0] < 2.2:
        big = norm(xx - yy) > 2.4
        if big.sum() >= 18:
            v2 = transform(xx[big], yy[big], 2.0, "ORB2")
            if v2 is not None and v2[3] >= 14:
                return v2
    return v


_UNSET = object()


class _Maps:
    """按需缩放并缓存 800×390 地图灰图，避免无首动早停时白算恢复后画面。"""

    __slots__ = ("ids", "frames", "states", "results")

    def __init__(self, ids, images, states):
        self.ids = ids
        self.frames = images
        self.states = states
        self.results = {}

    def __len__(self):
        return len(self.ids)

    def __getitem__(self, j):
        if isinstance(j, slice):
            return [self[k] for k in range(*j.indices(len(self.ids)))]
        if j < 0:
            j += len(self.ids)
        if j < 0 or j >= len(self.ids):
            raise IndexError(j)
        if j not in self.results:
            i = self.ids[j]
            m = cv2.resize(self.frames[i], (800, 390), interpolation=cv2.INTER_AREA)
            if self.states[i] == FRAME_TYPE_PAUSE:
                cv2.addWeighted(m, 2.0, m, 0.0, -16.0, dst=m)
            self.results[j] = m
        return self.results[j]

    def __iter__(self):
        for j in range(len(self.ids)):
            yield self[j]


def _no_option(t, steps):
    from .fallback import proposals as fb_proposals
    from .fallback import seeds as fb_seeds

    trial = dict(t)
    trial["seed"] = [t["ids"][j] for j in fb_seeds(t["d"]) if None not in t["d"][j - 2 : j]]
    opts = fb_proposals(trial, {"step": steps})
    return not any(
        f <= t["r"] and 0 <= f - t["a"] + 1 < len(t["ms"]) and -217 <= t["ms"][f - t["a"] + 1] <= 217
        for f in opts
    )


def geometry(t, ar, first, check):
    @functools.lru_cache(None)
    def corners(j):
        p = cv2.goodFeaturesToTrack(
            ar[j], maxCorners=310, qualityLevel=0.008, minDistance=13, mask=mask, blockSize=5
        )
        return p.reshape(-1, 2) if p is not None else None

    @functools.lru_cache(None)
    def orb(j):
        return bfeat(ar[j])

    @functools.lru_cache(None)
    def compare(i, j, big):
        v = adjacent(ar[i], ar[j], corners(i), 3 if big else 0)
        if not big:
            return v
        if v is not None and v[3] >= 35 and v[4] >= 7 and v[0] > 1.0:
            return v
        z = geom(orb(i), orb(j))
        if z is None:
            return v
        if v is None or z[3] >= v[3] or (v[0] < 1 and z[0] > 8 and v[4] < 7):
            return z
        return v

    ref = [None]
    adj = [None, None]
    copy_at = [False]
    step_prev = [None, None]
    step_was_big = [False, False]
    fallback = not proposals(t, t["r"], t["n"])
    previous = -1
    backfilled = False

    def resolve_ref(k):
        # 迭代回溯相同帧链，避免自引用闭包环滞留高分辨率图像引用。
        chain = []
        cur = k
        while ref[cur] is _UNSET and cur > max(first, 1) and copy_at[cur]:
            chain.append(cur)
            cur -= 1
        val = ref[cur]
        if val is _UNSET:
            check()
            now = compare(cur, 0, False)
            if now is None or now[3] < 22 or now[4] < 5:
                now = compare(cur, 0, True)
            val = now
            ref[cur] = val
        for idx in chain:
            ref[idx] = val
        return val

    def _in_no_opt_cand(m):
        if m < 3 or m >= len(t["ids"]):
            return False
        f = t["ids"][m]
        idx_ms = f - t["a"] + 1
        return f <= t["r"] and 0 <= idx_ms < len(t["ms"]) and -217 <= t["ms"][idx_ms] <= 217

    def backfill(upto):
        for k in range(max(1, first), upto):
            if ref[k] is _UNSET:
                resolve_ref(k)
        for k in range(max(2, first), upto):
            if not copy_at[k] and not step_was_big[k] and (adj[k] is None or adj[k][5] != "copy"):
                if ref[k] is None or ref[k - 1] is None:
                    check()
                    adj[k] = compare(step_prev[k], k, True)
                    step_was_big[k] = True

    for j in range(1, len(ar)):
        if fallback and not backfilled and t["ids"][j] > t["r"]:
            if _no_option(t, adj):
                return {"ref": [None if v is _UNSET else v for v in ref], "step": adj}
            backfill(j)
            backfilled = True
        if j < first:
            ref.append(None)
            copy_at.append(False)
            if j > 1:
                adj.append(None)
                step_prev.append(None)
                step_was_big.append(False)
            continue
        check()
        in_lazy = fallback and not backfilled and t["ids"][j] <= t["r"]
        is_copy = (
            j > max(first, 1)
            and t["d"][j] is not None
            and t["d"][j] < 0.00001
            and np.array_equal(ar[j - 1], ar[j])
        )
        if is_copy:
            ref.append(_UNSET if in_lazy else ref[-1])
            copy_at.append(True)
            adj.append([0.0, 0.0, 0.0, 0, 0, "copy", 0.0])
            step_prev.append(previous)
            step_was_big.append(False)
            continue
        copy_at.append(False)
        if in_lazy:
            ref.append(_UNSET)
        else:
            # Read every frame directly against the normal reference. Never look ahead here.
            now = compare(j, 0, False)
            if now is None or now[3] < 22 or now[4] < 5:
                now = compare(j, 0, True)
            ref.append(now)
        if j <= 1:
            previous = j
            continue
        d = t["d"][j]
        if d is not None and d < 0.00001 and np.array_equal(ar[j - 1], ar[j]):
            s = [0.0, 0.0, 0.0, 0, 0, "copy", 0.0]
            pidx, big = previous, False
        else:
            pidx = previous if previous >= 0 else j - 1
            d_big = d is None or d > 0.025 or ref[-2] is None
            if not in_lazy:
                big = d_big or ref[-1] is None
                s = compare(pidx, j, big)
            elif d_big:
                big = True
                s = compare(pidx, j, True)
            elif _in_no_opt_cand(j) or _in_no_opt_cand(j + 1):
                big = resolve_ref(j) is None or resolve_ref(j - 1) is None
                s = compare(pidx, j, big)
            else:
                s = compare(pidx, j, False)
                if s is not None and s[3] >= 22 and s[4] >= 5:
                    big = False
                else:
                    big = resolve_ref(j) is None or resolve_ref(j - 1) is None
                    if big:
                        s = compare(pidx, j, True)
        adj.append(s)
        step_prev.append(pidx)
        step_was_big.append(big)
        previous = j

    if fallback and not backfilled:
        if _no_option(t, adj):
            ref = [None if v is _UNSET else v for v in ref]
        else:
            backfill(len(ar))
    return {"ref": ref, "step": adj}


def cos(a, b):
    return float(np.dot(a, b) / max(1.0e-7, np.linalg.norm(a) * np.linalg.norm(b)))


def span(a):
    return bool(a and a[0] >= 3 and a[1] >= 0.15 and a[2] >= 0.095)


def registered(x):
    return x is not None and x[3] >= 10 and x[4] >= 4


def proposals(v, r, n, low=0.065, high=0.14):
    a = v["d"]
    ts = v["ms"]
    center = ts[v["ids"].index(r)]
    return [
        f
        for i, f in enumerate(v["ids"])
        if i >= 4
        and f < r + n
        and -217 <= ts[i] - center <= 217
        and None not in a[i - 2 : i + 1]
        and max(a[i - 2 : i]) < low
        and a[i] > high
    ]


def contracting(t, g, f):
    seq = {j: {"ms": stamp, "ref": ref} for j, stamp, ref in zip(t["ids"], t["ms"], g["ref"])}
    refs = [
        (j, e["ref"])
        for j, e in sorted(seq.items())
        if j >= f and e["ms"] - seq[f]["ms"] <= 200 and registered(e["ref"])
    ]
    # Position relative to the normal field, positive sign means remaining travel.
    ref = next(((j, t) for j, t in refs if j <= f + 3 and t[0] > 1.25), None)
    if ref:
        ix, prev = ref
        axis = prev[1:3]
        closer = [
            j for j, t in refs if j > ix and t[0] < 0.72 * prev[0] and (t[0] < 2.0 or cos(axis, t[1:3]) > 0.5)
        ]
        reversals = [j for j, t in refs if j > ix and t[0] > max(5, prev[0] * 0.4) and cos(axis, t[1:3]) < -0.5]
        if closer and not reversals:
            return True
    return False


def onset(images, states, ids, scale, start, times, check):
    grid = blocks(scale)
    prev = None
    d = [None]
    check()
    for i in ids[1:]:
        check()
        field = images[i]
        now = stat(field[30 * scale : 354 * scale, 40 * scale : 760 * scale], grid)
        d.append(change(now, prev, scale) if prev else None)
        prev = now
    ar = _Maps(ids, images, states)
    n = ids[-1] + 1 - start
    t = {
        "ids": ids,
        "a": ids[1],
        "r": start,
        "n": n,
        "end": start + n,
        "scale": scale,
        "d": d,
        "ms": [times[j] for j in ids],
    }
    hits = proposals(t, start, n)
    if hits:
        f = hits[0]
        if f > start or times[f] + 200 <= 1.0e-5:
            return t, None, f
        g = geometry(t, ar, ids.index(f), check)
    else:
        from .fallback import recover

        # R9.2 needs the two previous steps even for a change on the edge of the time window.
        first = max(1, next(j for j, i in enumerate(ids) if times[i] >= -217) - 3)
        g = geometry(t, ar, first, check)
        f = recover(t, g, ar, images, states, check)
    return t, g, f
