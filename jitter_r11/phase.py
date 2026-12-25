"""冻结的 R11 主判据。首动后 0 至 100 ms 拟合，地形证据决定是否延伸前缀。"""

import numpy as np

T = 200.0
LIMIT = 0.1


def valid(rec):
    return bool(rec and rec[3] >= 10 and rec[4] >= 4 and np.isfinite(rec[0]))


def cosine(a, b):
    if a is None or b is None:
        return 0.0
    x = np.asarray(a, float)
    y = np.asarray(b, float)
    if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
        return 0.0
    return float((x @ y) / max(1e-10, np.linalg.norm(x) * np.linalg.norm(y)))


def collect(track, f, stop):
    t0 = track[f][0]
    tick = t0 - track[f - 1][0]
    obs = []
    vec = []
    for j in range(f, stop):
        if j not in track:
            break
        stamp, anchor, step, d = track[j]
        x = stamp - t0
        if x > 100.00001:
            break
        if not valid(anchor) or anchor[0] < 1.25:
            continue
        if obs and d is not None and d < 0.012 and step and step[0] < 0.5:
            continue
        obs.append((j, x, anchor[0]))
        if anchor[0] > 4 and np.linalg.norm(anchor[1:3]) > 2:
            q = -np.array(anchor[1:3])
            vec.append(q / np.linalg.norm(q))
    assert all(t <= 100.00001 and j < stop for j, t, y in obs)
    axis = None
    if len(vec) >= 2:
        m = np.median(vec, axis=0)
        aligned = [p for p in vec if cosine(p, m) > 0.70]
        if len(aligned) >= max(2, len(vec) * 0.7):
            axis = np.median(aligned, axis=0).tolist()
    return {"obs": obs, "tick": tick, "axis": axis}


def linear(x, y, tick, lo=0.0, hi=None):
    # D(t)**.25 = b*(200 - t - phase). Huber IRLS. If a fit violates
    # phase bounds, refit the slope on the nearest boundary ray.
    hi = tick if hi is None else hi
    q = np.power(y, 0.25)
    span = T - x
    w = np.ones(len(x))
    for _ in range(12):
        sm = w.sum()
        a = float(w @ span / sm)
        c = float(w @ q / sm)
        b = float((w * (span - a)) @ (q - c) / max(1e-12, w @ ((span - a) ** 2)))
        phase = float(np.clip(a - c / b if b > 0 else lo, lo, hi))
        v = span - phase
        b = float((w * v) @ q / (w @ (v * v)))
        err = q - b * v
        # Huber transition of 4 ms in the time domain (one quarter frame at 60 Hz).
        nxt = 1 / np.maximum(1, np.abs(err) / max(1e-9, b * 4))
        if np.max(np.abs(w - nxt)) < 1e-6:
            break
        w = nxt
    return phase, (T * b) ** 4


def cross(phase, amp):
    return float(T * (1 - (LIMIT / amp) ** 0.25) - phase)


def infer(e):
    xx = e["obs"]
    tick = e["tick"]
    if not 0 < tick <= 40 or len(xx) < 3 or xx[-1][1] - xx[0][1] < 30:
        return None
    _, x, y = np.asarray(xx, dtype=float).T
    if min(y[-2:]) >= 0.85 * max(y[:2]):
        return None
    phase, amp = linear(x, y, tick)
    raw0 = T * (1 - (y / amp) ** 0.25) - x
    err = float(np.median(abs(raw0 - phase)))
    if not 1.25 < amp < 4000 or err > 0.5 * tick:
        return None
    loo = []
    for idx in range(len(x)):
        keep = np.arange(len(x)) != idx
        if np.ptp(x[keep]) >= 15:
            ph, am = linear(x[keep], y[keep], tick)
            loo.append(cross(ph, am))
    if max(loo) - min(loo) > tick:
        return None
    return {"cross": round(cross(phase, amp), 7), "tick": tick}


def strong(v):
    return bool(v and v["level"] == "偏移")


def aligned(v, axis):
    if not v or axis is None or v["level"] in ("不足", "带内") or not v["vec"]:
        return False
    return cosine(v["vec"][:2], axis) > 0.65


def credible(v):
    if not v or v["level"] in ("不足", "带内") or v.get("m") is None:
        return False
    valid = [x for x in v["channels"] if x is not None]
    return bool(v["m"] > LIMIT and v["measures"] >= 4 and sum(x > LIMIT for x in valid) >= 2)


def correction(sides, axis, fit, age, resumeonly):
    # A predicted time alone may never introduce an extra marked frame.
    L, R, C = sides
    if axis is None or any(v and v["level"] == "带内" for v in sides):
        return False
    if age < 0 or age >= T - 1e-5:
        return False
    # Limit the extra reach to one exposure beyond the predicted visual boundary.
    if age > fit["cross"] + fit["tick"] + 1e-5:
        return False
    if resumeonly:
        if not credible(L) or not aligned(L, axis):
            return False
        if min(L["first"] or 0.0, L["last"] or 0.0) <= LIMIT:
            return False
        return cosine(L["vec"][:2], axis) > 0.75 and age < fit["cross"]
    if not R:
        return False
    candidates = [v for v in sides if credible(v) and aligned(v, axis)]
    if len(candidates) < 2:
        return False
    # Require evidence from both time references. The common-patch fit is not an independent camera.
    if min(L["m"] or 0, R["m"] or 0) < LIMIT:
        return False
    if cosine(L["vec"], R["vec"]) < 0.6:
        return False
    if not (strong(L) or strong(R) or strong(C)):
        return age < fit["cross"] and credible(L) and credible(R) and credible(C)
    return True


def refine(geo, meas, fit, axis, k0, base, conservative, cap, short):
    # Reuse R9.3.2's already measured prefix. Only check the window [predicted-2,predicted+2].
    limit = min(cap, len(geo))
    base = min(base, limit)
    conservative = min(conservative, base)
    if abs(k0 - base) > 2:
        return base, "轨迹地形相差超过2帧"
    j = base
    # A projection-only marginal extension requires phase support when neither
    # temporal reference nor the common-area check registers definitive movement.
    for b in range(max(k0 - 2, conservative), min(base, k0 + 2)):
        e = geo[b]
        sides = meas[b]
        if not e["hint"] or any(strong(x) for x in sides):
            continue
        if e["age"] > fit["cross"] + fit["tick"] + 1e-5:
            return b, "近界复核"
    while j < min(limit, k0 + 2):
        if not correction(meas[j], axis, fit, geo[j]["age"], short):
            break
        j += 1
    return j, "近界复核"


def decide(track, onset, stop, records, sides, base, conservative, cap, short, ages=None):
    limit = min(cap, len(records))
    base = min(base, limit)
    conservative = min(conservative, base)
    evidence = collect(track, onset, stop)
    fit = infer(evidence)
    if fit is None:
        return base, "拟合回退"
    age_seq = (p["age"] for p in records[:limit]) if ages is None else ages
    k0 = sum(0 <= age < fit["cross"] - 1e-5 for age in age_seq)
    return refine(records[:limit], sides, fit, evidence["axis"], k0, base, conservative, limit, short)
