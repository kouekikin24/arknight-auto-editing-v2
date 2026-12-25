"""R9.2 四帧追踪补查。仅在 R9.3 亮度起点缺失时运行，保留唯一一致的起点。"""

import functools
from collections import Counter
import threading

import cv2
import numpy as np

from frame_types import FRAME_TYPE_PAUSE

from .geometry import extent, fit, norm, qi
from .terrain import coords

_SIFT_LOCK = threading.Lock()


def mosaic(y):
    return np.ascontiguousarray(y.reshape(13, 18, 48, 48).transpose(0, 2, 1, 3)).reshape(13 * 48, 18 * 48)


def density(v):
    return int(v.sum()), len(np.unique(zones[v]))


_, hp = coords(2880, 1620)
zones = (hp[:, 2] * 3 // 13) * 4 + hp[:, 3] * 4 // 22


def light(t, images, states):
    sc = t["scale"]
    _, grid = coords(960 * sc, 540 * sc)
    x, y = (grid[:, :2] - np.array([80, 60]) * sc - 24).T

    def tile(i):
        arr = np.lib.stride_tricks.sliding_window_view(images[i], (48, 48))[y, x]
        if states[i] == FRAME_TYPE_PAUSE:
            arr = cv2.addWeighted(arr.reshape(-1, 48), 2.0, arr.reshape(-1, 48), 0.0, -16.0).reshape(-1, 48, 48)
        return arr

    ar = np.stack([tile(i) for i in t["ids"]])
    base = mosaic(ar[0])
    eg = (
        cv2.cornerMinEigenVal(base, 5, ksize=3)
        .reshape(13, 48, 18, 48)
        .transpose(0, 2, 1, 3)
        .reshape(234, 48, 48)
    )
    v = eg[:, 16:32, 16:32].reshape(234, 256)
    u = v.argmax(1)
    i = np.arange(234)
    p0 = np.float32(np.stack([i % 18 * 48 + 16 + u % 16, i // 18 * 48 + 16 + u // 16], 1))
    good = (v.max(axis=1) > 0.00012) & (ar[0, :, 8:40, 8:40].std((1, 2)) >= 6.0)
    kwargs = {"winSize": (21, 21), "maxLevel": 0, "criteria": (3, 12, 0.012), "minEigThreshold": 0.00012}
    z = []
    ss = t["scale"] / 3
    for f, y in zip(t["ids"][1:], ar[1:]):
        img = mosaic(y)
        p, st, e = cv2.calcOpticalFlowPyrLK(base, img, p0, None, **kwargs)
        rev, bs, _ = cv2.calcOpticalFlowPyrLK(img, base, p, None, **kwargs)
        val = good & (st[:, 0] > 0) & (bs[:, 0] > 0) & (e[:, 0] < 9) & (norm(rev - p0) < 0.46)
        dp = (p - p0) / ss
        mag = norm(dp)
        ok = val & (mag < 0.65)

        z.append(density(ok))
    return z


def sift(pic, sc):
    # Coordinates in 960x540 units for the mask. Corners are reported in native pixels.
    v = 2 if sc >= 4 else sc
    work = cv2.resize(pic, (800 * v, 390 * v), interpolation=cv2.INTER_AREA) if v != sc else pic
    mask = np.zeros_like(work)

    def region(x, y, a, b, n):
        mask[round((y - 60) * v) : round((b - 60) * v), round((x - 80) * v) : round((a - 80) * v)] = n

    region(110, 79, 879, 429, 255)
    region(315, 174, 645, 343, 0)
    region(765, 328, 880, 449, 0)
    img = cv2.createCLAHE(2.0, (14, 10)).apply(work)
    with _SIFT_LOCK:
        s = cv2.SIFT_create(contrastThreshold=0.018, edgeThreshold=12)
        kp = s.detect(img, mask)
        bud = Counter()
        use = []
        n = 74
        for a in sorted(kp, key=lambda a: -a.response):
            key = (int((a.pt[0] / v + 80) // 80), int((a.pt[1] / v + 60) // 67.5))
            if bud[key] < n:
                bud[key] += 1
                use.append(a)
        if not use:
            return np.zeros((0, 2), "f"), np.zeros((0, 128), "f")
        pts, d = s.compute(img, use)
    return (np.float32([a.pt for a in pts]) / v + [80, 60]).astype("f") * sc, d


def match(a, b):
    _, d = a
    _, e = b
    if min(len(d), len(e)) < 2:
        return np.zeros((0, 2), int)
    c = cv2.BFMatcher()

    def pair(x, y):
        return {(i.queryIdx, i.trainIdx) for i, j in c.knnMatch(x, y, k=2) if i.distance < 0.79 * j.distance}

    return np.array(sorted(pair(d, e) & {(j, i) for i, j in pair(e, d)}), int).reshape(-1, 2)


def getmotion(a, b, m, sc):
    p = a[0][m[:, 0]]
    q = b[0][m[:, 1]]
    eps = 5.0
    sol = fit(p, q, eps)
    if sol is None:
        return None
    _, ii = sol
    if np.median(norm(q[ii] - p[ii])) < 1.3 * sc:
        filt = norm(q - p) > max(3 * sc, 8)
        ans = fit(p[filt], q[filt], eps)
        if ans is not None:
            _, ms = ans
            sz = extent(p[filt][ms], sc)
            if ms.sum() >= 8 and sz[0] >= 0.14 and sz[1] >= 0.075 and sz[2] >= 3:
                ii = np.flatnonzero(filt)[ms]
    return m[ii]


def cosine(a, b):
    return np.sum(a * b, axis=-1) / np.maximum(norm(a) * norm(b), 1e-6)


def tracks(t, f, get):
    sc = t["scale"]
    end = t["end"]

    def score(i):
        return t["d"][i - t["a"] + 1] or 0.0

    u = f + 1
    while u < end and u <= f + 2 and score(u) < 0.003:
        u += 1
    item = {"f": f, "follow": u if u < end else None}
    if u >= end or f < t["a"] + 2:
        return item
    if any(j not in t["native"] for j in (f - 2, f - 1, f, u)):
        return item
    g, a, b, c = [get(i) for i in (f - 2, f - 1, f, u)]
    pre = match(g, a)
    hits = match(a, b)
    post = match(b, c)
    ans = getmotion(a, b, hits, sc)
    aft = getmotion(b, c, post, sc)
    if ans is None or aft is None:
        return item
    m = ans
    m2 = aft
    prev = dict(pre[:, ::-1])
    following = dict(m2)
    v = np.float32(
        [[g[0][prev[i]], a[0][i], b[0][j], c[0][following[j]]] for i, j in m if i in prev and j in following]
    )
    if not len(v):
        return item
    _, distinct = np.unique(np.rint(v[:, 1] / 5).astype(int), axis=0, return_index=True)
    v = v[distinct]
    delta = np.diff(v, axis=1)
    lengths = norm(delta)
    align = cosine(delta[:, 1], delta[:, 2])
    reverse = cosine(delta[:, 0], delta[:, 1])
    same = (align > 0.8) & (lengths[:, 2] > 0.55)
    still = lengths[:, 0] <= 1.0 * sc / 3
    back = (reverse < -0.68) & (lengths[:, 0] > 1.5 * sc / 3)
    sel = same & (still | back) & (lengths[:, 1] >= 2.0 * sc / 3)
    item.update(
        n=len(v),
        agreed=int(sel.sum()),
        region=extent(v[sel, 1], sc) if sel.any() else [0, 0, 0],
        direc=qi(np.median(align)),
        prior=int(still.sum()),
        opposite=int(back.sum()),
        vec=[qi(x) for x in np.median(delta[:, 1], axis=0)],
    )
    return item


def cv(a, b):
    if a is None or b is None:
        return -2
    return float(cosine(np.array(a), np.array(b)))


def proposals(t, g):
    picks = {}
    for f in t["seed"]:
        j = f - t["a"] + 1
        if max(t["d"][j - 2 : j]) < 0.10:
            picks[f] = "texture"
    for j in range(3, len(g["step"])):
        a, b = g["step"][j - 1 : j + 1]
        if not a or not b or b[0] < 2.0 or b[3] < 12:
            continue
        if a[0] < 0.85 or (a[0] >= 1.5 and cv(a[1:3], b[1:3]) < -0.70):
            f = t["ids"][j]
            picks.setdefault(f, "geometry")
    return dict(sorted(picks.items()))


def desc(img, sc):
    mask = np.zeros_like(img)
    mask[21:355, 35:790] = 255
    mask[270:, 682:] = 0
    a = cv2.createCLAHE(2.0, (12, 8)).apply(img)
    s = cv2.SIFT_create(nfeatures=3400, contrastThreshold=0.014, edgeThreshold=14)
    kp, d = s.detectAndCompute(a, mask)
    if not kp:
        return np.empty((0, 2), "f"), np.empty((0, 128), "f")
    return (np.float32([x.pt for x in kp]) + [80, 60]).astype("f") * sc, np.sqrt(
        d / (1e-6 + d.sum(1, keepdims=True))
    )


def link(a, b):
    x, d = a
    y, e = b
    if min(len(x), len(y)) < 2:
        return np.empty((0, 2), int)
    bf = cv2.BFMatcher()
    z = bf.knnMatch(d, e, k=2)
    v = bf.knnMatch(e, d, k=2)
    return np.asarray(
        [
            (i.queryIdx, i.trainIdx)
            for i, j in z
            if i.distance < 0.91 * j.distance
            and v[i.trainIdx][0].trainIdx == i.queryIdx
            and v[i.trainIdx][0].distance < 0.93 * v[i.trainIdx][1].distance
        ],
        int,
    ).reshape(-1, 2)


def pointchain(sc, ii, at, bt, ct, gt):
    # Pre-window link and homogeneous fits all operate on image coordinates.
    p = at[0][ii[:, 0]]
    q = bt[0][ii[:, 1]]
    z = fit(p, q, 1.75 * sc)
    if z is None:
        return None
    _, good = z
    points = ii[good]
    prev, post = gt, ct
    gs, ab, cd = prev[0], post[0], post[1]
    earlier = prev[1]
    vv = np.float32(
        [[gs[earlier[i]], at[0][i], bt[0][j], ab[cd[j]]] for i, j in points if i in earlier and j in cd]
    )
    if len(vv) < 4:
        return None
    _, ix = np.unique(np.rint(vv[:, 1] / 6.0).astype(int), axis=0, return_index=True)
    v = vv[ix]
    diff = np.diff(v, axis=1)
    lengths = norm(diff)
    aa = cosine(diff[:, 1], diff[:, 2])
    rev = cosine(diff[:, 0], diff[:, 1])
    still = lengths[:, 0] <= 0.55 * sc
    back = (rev < -0.68) & (lengths[:, 0] > 0.70 * sc)
    same = (aa > 0.80) & (lengths[:, 2] > 0.54 * sc)
    ok = same & (still | back) & (lengths[:, 1] >= 0.75 * sc)
    if ok.sum() < 3:
        return None
    return {
        "n": len(v),
        "agreed": int(ok.sum()),
        "region": extent(v[ok, 1], sc),
        "direc": qi(np.median(aa)),
        "prior": int(still.sum()),
        "opposite": int(back.sum()),
        "vec": [qi(x) for x in np.median(diff[ok, 1], 0)],
    }


def supplement(t, geom, ar, picks, check):
    sc = t["scale"]

    @functools.lru_cache(None)
    def get(j):
        check()
        return desc(ar[j], sc)

    @functools.lru_cache(None)
    def correspondence(i, j):
        return link(get(i), get(j))

    ans = []
    for f, kind in picks.items():
        j = f - t["a"] + 1
        u = j + 1
        while u < min(len(ar), j + 3) and (
            (t["d"][u] is not None and t["d"][u] < 0.004)
            or (
                geom["step"][u] is not None
                and geom["step"][u][0] < 0.70
                and geom["step"][u][3] >= 45
                and geom["step"][u][4] >= 6
            )
        ):
            u += 1
        it = {"f": f, "proposal": kind, "follow": t["ids"][u] if u < len(ar) else None, "small": True}
        ans.append(it)
        if u >= len(ar):
            continue
        pre = correspondence(j - 2, j - 1)
        ab = correspondence(j - 1, j)
        bc = correspondence(j, u)
        if min(len(ab), len(bc)) < 6:
            continue
        g, a, b, c = map(get, [j - 2, j - 1, j, u])
        e = norm(a[0][ab[:, 0]] - b[0][ab[:, 1]]) / sc
        z = norm(b[0][bc[:, 0]] - c[0][bc[:, 1]]) / sc
        previous = (g[0], dict(pre[:, ::-1]))
        options = []
        for tol in (2.8, 0.60):
            post = bc[z > tol * 0.56]
            if len(post) < 6:
                continue
            m = fit(b[0][post[:, 0]], c[0][post[:, 1]], 1.85 * sc)
            if not m:
                continue
            post = post[m[1]]
            nxt = (c[0], dict(post))
            valid = ab[e > tol]
            more = pointchain(sc, valid, a, b, nxt, previous)
            if more:
                options.append(more)
            if options and options[0]["agreed"] >= 16 and options[0]["region"][2] >= 5:
                break
        if options:
            it.update(max(options, key=lambda x: (x["agreed"], x["region"][2])))
    return {"hits": ans}


def good(x, minimum=6):
    if x is None or x.get("agreed", 0) < minimum:
        return False
    a, b, c = x["region"]
    return a >= 0.15 and b >= 0.095 and c >= 3 and x["agreed"] >= 0.6 * x["n"] and x["direc"] >= 0.8


def near(z, px=1.25):
    return z is not None and z[0] <= px and z[3] >= 20 and z[4] >= 5


def fixed(m):
    return m is not None and m[0] >= 20 and m[1] >= 6


def unique(t, shade, g, native, aux, minimum=6):
    end = t["end"]
    z = len(t["ids"])
    ref = g["ref"]
    step = g["step"]
    ts = t["ms"]

    def back(j):
        return fixed(shade[j - 1]) or near(ref[j])

    conf = []
    seen = {}
    for ty, block in [("native", native), ("wide", aux)]:
        for m in block["hits"]:
            f = m["f"]
            if f >= end:
                continue
            seen.setdefault(f, {})
            if m["follow"] is not None and m["follow"] < end:
                seen[f][ty] = m
    for f, methods in sorted(seen.items()):
        j = f - t["a"] + 1
        if j < 3 or not -217 <= ts[j] <= 217:
            continue
        curr = step[j]
        prev = step[j - 1]
        A = methods.get("native")
        B = methods.get("wide")
        gn = good(A, minimum)
        gw = good(B, max(8, minimum))
        if not gn and not gw:
            continue
        main = A if gn else (B if gw else None)
        vector = main["vec"] if main else (curr[1:3] if curr and curr[0] > 1.6 else None)
        move = bool(main)
        disagree = gn and gw and cv(A["vec"], B["vec"]) < 0.65
        if disagree:
            move = False
        rev = bool(main and main["opposite"] > main["prior"]) or bool(
            prev and prev[0] >= 1.5 and cv(prev[1:3], vector) < -0.7 and vector is not None
        )
        # Short repeated images are not a stationary plateau. Require no coherent earlier
        # movement in either of the last two transitions unless the direction reverses.
        prior = range(max(2, j - 2), j)
        quiet = all(
            (step[i] is not None and step[i][0] <= 0.90) or (t["d"][i] is not None and t["d"][i] < 0.014)
            for i in prior
        )
        if not quiet and main and main["prior"] >= 0.80 * main["n"]:
            quiet = all((t["d"][i] or 0) < 0.04 and (not step[i] or step[i][0] < 1.5) for i in prior)
        ready = quiet or rev
        # Need orientation and at least one separate step closing on the true pre-gap position.
        # If launch displacement is too large, use the following portion of this trajectory.
        route = [
            (u, ref[u]) for u in range(j - 1, min(z, j + 9)) if ref[u] and ref[u][3] >= 10 and ref[u][4] >= 4
        ]
        decreasing = []
        away = 0
        plaus = []
        for u, v in route:
            if v[0] < 2.0:
                continue
            same = cv(vector, v[1:3]) if vector is not None else 0
            if same >= 0.50:
                plaus.append(u)
            if same < -0.55 and v[0] > 6:
                away += 1
            for h, q in route:
                if h <= u or h < j or u > j + 5:
                    continue
                if q[0] <= 0.78 * v[0] and v[0] - q[0] >= 1.5 and same >= 0.50:
                    decreasing.append([u, h, qi(same)])
                    break
        direct = bool(decreasing) and away <= len(plaus) and not back(j - 1)
        seq = [u for u in range(j + 1, min(j + 7, z)) if step[u] and step[u][0] >= 2]
        same = [u for u in seq if vector is not None and cv(vector, step[u][1:3]) > 0.70]
        opposed = [u for u in seq if vector is not None and cv(vector, step[u][1:3]) < -0.60]
        returns = [u for u in range(j, min(j + 15, z)) if back(u) and ts[u] - ts[j] <= 234]
        chain = not back(j - 1) and len(same) >= 2 and not opposed and bool(returns) and away == 0
        approaching = direct or chain

        if ready and move and approaching:
            conf.append(f)
    return conf[0] if len(conf) == 1 else None


def seeds(ds):
    picks = []
    for j in range(3, len(ds)):
        a, b, c = ds[j - 2 : j + 1]
        if c is None or a is None or b is None:
            continue
        if any(max(a, b) < t <= c for t in (0.04, 0.10, 0.20, 0.35)) or c > 0.20 and b < 0.035:
            picks.append(j)
    return picks


def recover(t, g, ar, images, states, check):
    picks = seeds(t["d"])
    t["seed"] = [t["ids"][j] for j in picks if None not in t["d"][j - 2 : j]]
    t["native"] = {f for j in picks for f in t["ids"][j - 2 : j + 2]}
    options = {f: k for f, k in proposals(t, g).items() if -217 <= t["ms"][f - t["a"] + 1] <= 217}
    if not options or min(options) > t["r"]:
        return None

    @functools.lru_cache(None)
    def get(j):
        check()
        return sift(images[j], t["scale"])

    native = {"hits": [tracks(t, f, get) for f in t["seed"] if f in options and options[f] == "texture"]}
    aux = supplement(t, g, ar, options, check)
    if not any(good(m, lim) for lim, block in ((6, native), (8, aux)) for m in block["hits"]):
        return None
    return unique(t, light(t, images, states), g, native, aux)
