"""R11 原始亮度地形测量。两段频谱的相位斜率和边缘面积独立估计位移。"""

from functools import lru_cache

import numpy as np


def coords(w, h):
    size = 2 * round(w / 80)
    grid = []
    for row, v in enumerate(np.linspace(0.155, 0.717, 13)):
        for col, u in enumerate(np.linspace(0.105, 0.892, 22)):
            if 0.338 < u < 0.662 and 0.35 < v < 0.59:
                continue
            if v > 0.61 and u > 0.815:
                continue
            if v > 0.69 and u < 0.20:
                continue
            grid.append((round(w * u), round(h * v), row, col))
    return size, np.array(grid, dtype=int)


def length(v):
    return np.hypot(v[..., 0], v[..., 1])


def layout(coords):
    x, y = coords.T
    o = x * 0
    one = o + 1.0
    return np.stack(
        [
            np.stack([one, o, x, y, o, o, x * x, x * y], axis=-1),
            np.stack([o, one, o, o, x, y, x * y, y * y], axis=-1),
        ],
        axis=1,
    )


def zones(xy):
    u = np.floor((xy[:, 0] + 0.67) * 3.0).astype(int).clip(0, 3)
    v = np.floor((xy[:, 1] + 0.19) * 5.3).astype(int).clip(0, 2)
    return u + 4 * v


def solve(X, y, w):
    R = (X.T * w) @ X
    return np.linalg.solve(R + np.eye(8) * 1e-9, (X.T * w) @ y)


def robust_fit(xy, obs, wt, normals=None):
    # Fit in normalized coordinates, equivalent scale 2880 wide. Group balance by 4 x 3 blocks.
    if len(xy) < 18:
        return None
    sector = zones(xy)
    counts = np.bincount(sector, minlength=12)
    if (counts >= 2).sum() < 6:
        return None
    X = layout(xy)
    if normals is not None:
        X = np.einsum("rjk,rj->rk", X, normals)
    else:
        X = X.reshape(-1, 8)

    def fit(a):
        return solve(X, obs.ravel(), a if normals is not None else np.repeat(a, 2))

    w0 = wt / np.maximum(counts[sector], np.median(counts[counts > 0]) * 0.4)
    w = w0
    for i in range(6):
        beta = fit(w)
        e = (X @ beta).reshape(obs.shape) - obs
        e = abs(e) if normals is not None else length(e)
        m = np.median(e)
        w = w0 / (1 + (e / max(0.035, (3.2 if i == 0 else 2.0) * m)) ** 2) ** 2
    ok = e < max(0.095, 2.8 * m)
    occ = np.bincount(sector[ok], minlength=12)
    if (occ >= 2).sum() < 6 or np.ptp(xy[ok, 0]) < 0.87 or np.ptp(xy[ok, 1]) < 0.27:
        return None
    out = beta[[0, 1, 4]]
    check = np.array([fit(w * (sector != j))[[0, 1, 4]] for j in range(12) if occ[j] >= 2])
    jack = np.sqrt(((check - out) ** 2).sum(axis=0) * (len(check) - 1) / len(check))
    g = np.column_stack([np.cos(np.arange(5) * 1.23) * 0.48, np.sin(np.arange(5) * 1.23) * 0.17 + 0.08])
    # Tail of result contains median non-projective residual and availability.
    return np.r_[
        out, jack, m, ok.sum(), (occ >= 2).sum(), np.median(length(layout(g) @ beta)), beta[2:4], beta[5:]
    ]


@lru_cache(None)
def taps(sz):
    y = np.fft.fftfreq(sz)[:, None]
    x = np.fft.rfftfreq(sz)[None, :]
    rho = np.hypot(x, y)
    # Same ranges in the normalized frame. Native coordinates and native frequencies throughout.
    sl = 72 / sz
    bands = []
    for a, b in [(0.042, 0.145), (0.158, 0.34)]:
        iy, ix = np.nonzero((rho >= a * sl) & (rho < b * sl))
        fy, fx = 2 * np.pi * y[iy, 0], 2 * np.pi * x[0, ix]
        bands.append((iy, ix, fx.astype("f"), fy.astype("f")))
    window = np.hanning(sz).astype("f")
    return window[:, None] * window[None, :], bands


def spectrum(pat):
    # rfft2 = rfft(X) 后再 fft(Y)；跳过频带永不读取的高频列，数学等价。
    win, bands = taps(pat.shape[-1])
    last = max(int(c.max()) for _, c, _, _ in bands) + 1
    pic = pat.astype("f")
    z = np.fft.rfft((pic - np.mean(pic, axis=(1, 2), keepdims=True)) * win, axis=-1)
    fft = np.fft.fft(z[..., :last], axis=-2)
    return [np.ascontiguousarray(fft[:, y, x]) for y, x, _, _ in bands]


def slope(a, b, x, y):
    c = a * b.conj()
    e = abs(c)
    denom = np.sqrt(np.sum(abs(a) ** 2, axis=1) * np.sum(abs(b) ** 2, axis=1)) + 1e-7
    corr = c.real.sum(axis=1) / denom
    theta = np.angle(c)
    w = e / np.sqrt(e + 0.22 * np.mean(e, axis=1, keepdims=True) + 1e-8)

    def dot(p, r):
        return np.einsum("ij,j->i", p, r)

    xx = dot(w, x * x)
    xy = dot(w, x * y)
    yy = dot(w, y * y)
    tx = dot(w * theta, x)
    ty = dot(w * theta, y)
    det = xx * yy - xy * xy + 1.0e-9
    u = (tx * yy - ty * xy) / det
    v = (ty * xx - tx * xy) / det
    fit = theta - u[:, None] * x - v[:, None] * y
    residual = np.sum(w * np.minimum(fit**2, 2.7), axis=1) / np.maximum(w.sum(axis=1), 1.0e-6)
    qual = det / np.maximum((xx + yy) ** 2, 0.00001)
    return np.stack((u, v), axis=-1), corr, residual, qual


def texture(p):
    return np.std(p, axis=(1, 2))


def take_edges(a, b, scale, xy):
    # Select near-axis step edges with two flat plateaus and durable contrast in both references.
    data = []
    for ax in (0, 1):
        left = a if not ax else a.transpose(0, 2, 1)
        right = b if not ax else b.transpose(0, 2, 1)
        mean = (left + right) * 0.5
        sz = mean.shape[-1]
        t0 = np.arange(6, sz - 6, 7)
        r = mean[:, t0, :]
        g = np.abs(r[:, :, 2:] - r[:, :, :-2])
        g[:, :, :8] = 0
        g[:, :, -8:] = 0
        for peak in [0, 1]:
            ix = np.argmax(g, axis=2) + 1
            it, j = np.nonzero(np.max(g, axis=2) > 15)
            x = ix[it, j]
            y = t0[j]
            for z in range(-7, 8):
                g[it, j, x - 1 + z] = 0

            def profiles(i, offset=0, it=it, y=y, x=x):
                return (
                    sum(
                        i[it[:, None], y[:, None] + u + offset, x[:, None] + np.arange(-7, 8)]
                        for u in (-1, 0, 1)
                    )
                    / 3.0
                )

            A = profiles(left)
            B = profiles(right)

            def delta(M):
                return np.mean(M[:, -3:], axis=1) - np.mean(M[:, :3], axis=1)

            da = delta(A)
            db = delta(B)
            d = (da + db) / 2.0
            steady = (abs(d) > 22) & (abs(da - db) < 0.12 * abs(d)) & (np.std(A - B, axis=1) < 0.08 * abs(d))
            plateau = np.maximum(
                np.std((A + B)[:, :3] / 2, axis=1), np.std((A + B)[:, -3:] / 2, axis=1)
            ) < 0.12 * abs(d)
            gradient = (profiles(mean, 2) - profiles(mean, -2))[:, 3:-3].sum(axis=1) / (
                np.where(abs(d) < 1, 1, d) * 4
            )
            keep = steady & plateau & (abs(gradient) < 0.48)
            ii = it[keep]
            xx = x[keep]
            yy = y[keep]
            sl = gradient[keep]
            pos = xy[ii] + (np.stack([xx, yy], axis=1)[:, :: 1 if ax == 0 else -1] - 0.5 * sz) / (
                scale * 1728.0
            )
            norm = np.stack([np.ones_like(sl), sl], axis=1)[:, :: 1 if ax == 0 else -1]
            data.append((ax, ii, xx, yy, pos, norm, A[keep], B[keep]))
    return data


def area_shift(edges, image, side, scale):
    # The integrated intensity of an aligned step divided by its contrast gives displacement.
    pieces = []
    for ax, i, x, y, pos, norm, A, B in edges:
        ref = A if side == 0 else B
        source = image if ax == 0 else image.transpose(0, 2, 1)
        now = (
            sum(
                source[i[:, None], y[:, None] + u, x[:, None] + np.arange(-7, 8)].astype("f")
                for u in (-1, 0, 1)
            )
            / 3.0
        )

        def normalized(m):
            l = np.mean(m[:, :3], axis=1)
            d = np.mean(m[:, -3:], axis=1) - l
            return (m - l[:, None]) / np.where(abs(d) < 1, 1, d)[:, None], d

        ra, da = normalized(ref)
        rb, db = normalized(now)
        use = (abs(da - db) < 0.18 * abs(da)) & (np.std(ra - rb, axis=1) < 0.23)
        shift = np.sum((ra - rb)[:, 3:-3], axis=1) / scale
        parts = (pos[use], shift[use], np.minimum(abs(da[use]) / 64.0, 1.0), norm[use])
        pieces.append(parts)
    return robust_fit(*(np.concatenate(p) for p in zip(*pieces)))


class Reference:
    def __init__(self, w, grid, anchor, prior):
        self.xy = (grid[:, :2] / (w / 2880.0) - [1440.0, 583.2]) / 1728.0
        self.scale = w / 2880.0
        self.refs = [anchor.astype("f"), np.median(prior, axis=0).astype("f")]
        a, b = self.refs
        self.refsp = [spectrum(t) for t in self.refs]
        self.bands = taps(a.shape[-1])[1]
        self.active = []
        texture_ok = np.minimum(texture(a), texture(b)) > 7
        for j, (_, _, x, y) in enumerate(self.bands):
            disp, cc, _, q = slope(self.refsp[0][j], self.refsp[1][j], x, y)
            self.active.append(
                texture_ok
                & (cc > (0.935 if not j else 0.875))
                & (length(disp) / self.scale < 0.24)
                & (q > 0.035)
            )
        self.edge = take_edges(a, b, self.scale, self.xy)

    def measure(self, frame, spec):
        results = np.full((2, 3, 15), np.nan)
        for j, (_, _, x, y) in enumerate(self.bands):
            active = self.active[j]
            if active.sum() < 18:
                continue
            xy = self.xy[active]
            sub = spec[j][active]
            for g in (0, 1):
                v, _, e, q = slope(self.refsp[g][j][active], sub, x, y)
                ok = (e < (0.43 if j == 0 else 0.68)) & (q > 0.031)
                vec = robust_fit(
                    xy[ok], v[ok] / self.scale, np.clip(q[ok] * 7.0, 0.25, 1.0) / (0.065 + e[ok])
                )
                if vec is not None:
                    results[g, j] = vec
        for g in (0, 1):
            est = area_shift(self.edge, frame, g, self.scale)
            if est is not None:
                results[g, 2] = est
        return results


def med(a, axis=None):
    # 避免多个并行接缝任务修改进程级 warnings 过滤器。
    empty = np.all(np.isnan(a), axis=axis, keepdims=True)
    if not empty.any():
        return np.nanmedian(a, axis=axis)
    result = np.nanmedian(np.where(empty, 0.0, a), axis=axis)
    if axis is None:
        return np.nan
    return np.where(np.squeeze(empty, axis=axis), np.nan, result)


def axis(v):
    return max(np.hypot(*v[:2]), abs(v[2]))


def finite(x):
    return round(float(x), 6) if np.isfinite(x) else None


def vector(v):
    return [finite(x) for x in v]


def cos(a, b):
    return float(np.dot(a, b) / max(1e-6, np.linalg.norm(a) * np.linalg.norm(b)))


def ballot(v, floor):
    # On all scales answer one question: is the map in the reference band of 0.1px?
    coords = v[..., :3]
    valid = np.isfinite(coords[..., 0])
    center = med(coords, axis=(0, 1))
    m = axis(center)
    left, right = med(coords, axis=1)
    channels = med(coords, axis=0)
    per = np.array([axis(q) for q in channels])
    # Guard derived from digital-shift controls, stationary controls, block omission and disagreement.
    scatter = med(np.abs(np.array([[axis(q) for q in row] for row in coords]) - m))
    jack = med(np.max(v[..., 3:6], axis=-1))
    margin = max(0.012, floor, scatter, jack)
    cross = np.array([axis(left), axis(right)])
    per_side = min(valid.sum(axis=1)) >= 2
    both = (valid.sum(axis=0) >= 2).sum() >= 2
    method = [cos(x, center) if np.isfinite(x[0]) else -1.0 for x in channels]
    same = sum((per[j] > 0.1 and method[j] > 0.65) for j in range(3))
    status = "临界"
    if not (per_side and both):
        status = "不足"
    elif (
        m - margin > 0.1
        and np.min(cross) > 0.1
        and same >= 2
        and min(cos(a, center) for a in [left, right]) > 0.6
    ):
        status = "偏移"
    elif m + margin < 0.1 and np.max(cross) < 0.1 and np.sum(per < 0.1) >= 2:
        status = "带内"
    data = {
        "level": status,
        "m": finite(m),
        "first": finite(cross[0]),
        "last": finite(cross[1]),
        "channels": vector(per),
        "vec": vector(center),
        "measures": int(valid.sum()),
    }
    return data


class _Budget:
    """首见“带内”即阻断前缀与近界延伸；若前序存在“不足”，保留向后 3 帧补查。"""

    __slots__ = ("limit", "pending", "at")

    def __init__(self, cap):
        self.limit = cap
        self.pending = 0
        self.at = 0

    def observe(self, a, b):
        if self.at < self.limit:
            if a["level"] == "带内" or (b and b["level"] == "带内"):
                self.limit = self.at + 1
            elif a["level"] == "不足" and (not b or b["level"] == "不足"):
                self.pending = self.at + 4
        self.at += 1
        return self.at >= max(self.pending, self.limit)


def measure(width, images, pre, seq, cap, times, onset, check):
    """只读可能参与前缀的帧、相邻三帧和右参照稳定性检查所需的两帧。"""
    size, grid = coords(width, width * 9 // 16)
    scale = width // 960
    x, y = (grid[:, :2] - np.array([80, 60]) * scale - size // 2).T
    tiles = {}

    def tile(i):
        arr = tiles.get(i)
        if arr is None:
            arr = np.lib.stride_tricks.sliding_window_view(images[i], (size, size))[y, x]
            tiles[i] = arr
        return arr

    left_tiles = [tile(i) for i in pre]
    left = Reference(width, grid, left_tiles[-1], left_tiles[:-1])
    right = common = last = None
    tail = []

    def right_reference():
        ref_right = ref_last = None
        ref_tail = []
        if len(seq) >= 12:
            ref_tail = [seq[-5], seq[-4], seq[-2], seq[-1]]
            hold = [i for i in seq if i not in ref_tail and times[i] >= onset + 200 - 1.0e-5][-2:]
            if len(hold) == 2 and times[ref_tail[0]] >= onset + 200 - 1.0e-5:
                check()
                ref_last = [tile(i) for i in ref_tail]
                ref_right = Reference(width, grid, ref_last[-1], ref_last[:-1])
                for h_idx in hold:
                    img_h = tile(h_idx)
                    if ballot(ref_right.measure(img_h, spectrum(img_h)), 0.012)["level"] != "带内":
                        ref_right = None
                        break
        return ref_right, ref_tail, ref_last

    records = []
    budget = _Budget(cap)
    for i in seq[: cap + 3]:
        check()
        img = tile(i)
        spec = spectrum(img)
        a = ballot(left.measure(img, spec), 0.012)
        b = c = None
        if i == seq[0] and a["level"] != "带内":
            right, tail, last = right_reference()
        if right and i not in tail and a["level"] != "带内":
            b = ballot(right.measure(img, spec), 0.012)
            if b["level"] != "带内" and any(v["m"] is not None and v["m"] <= 2 for v in (a, b)):
                if common is None:
                    common = Reference(width, grid, np.median(left_tiles, axis=0), last)
                c = ballot(common.measure(img, spec), 0.012)
        records.append({"f": i, "L": a, "R": b, "cross": c})
        if budget.observe(a, b):
            break
    return records, right is not None
