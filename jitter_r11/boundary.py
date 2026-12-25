"""冻结的 R9.3 方向前缀，供 R11 在曲线交点附近复核或直接回退。"""

import math

import numpy as np

from .geometry import cos, registered
from .phase import decide


def fit_curve(t, g, f, stop):
    # No stable-tail information enters the fit. The onset is the first changed
    # recorded frame, not the timestamp when the engine received the input.
    i = t["ids"].index(f)
    ts = t["ms"]
    tick = max(0.0, min(40.0, ts[i] - ts[i - 1]))
    obs = []
    for j in range(i, len(ts)):
        if t["ids"][j] >= stop:
            break
        u = ts[j] - ts[i]
        x = g["ref"][j]
        if u > 133.5:
            break
        if not registered(x) or x[0] < 1.25:
            continue
        if obs and t["d"][j] is not None and t["d"][j] < 0.012 and g["step"][j] and g["step"][j][0] < 0.5:
            continue
        obs.append([u, x[0]])
    if len(obs) < 3 or obs[-1][0] - obs[0][0] < 30:
        return None
    T, X = np.float64(obs).T
    if min(X[-2:]) >= 0.85 * max(X[:2]):
        return None
    options = []
    for age in np.linspace(0, tick, 17):
        # A robust log-scale fit; timing phase confined to the preceding frame.
        coeff = np.maximum(0, 1 - (T + age) / 200.0) ** 4
        a = np.median(np.log(X / coeff))
        errs = np.abs(np.log(X / coeff) - a)
        score = float(np.median(errs) + 0.25 * np.quantile(errs, 0.8))
        options.append((score, age, math.exp(a)))
    score, phase, amp = min(options)
    tau = 200.0 * (1 - (0.1 / amp) ** 0.25) - phase
    return {
        "obs": obs,
        "A": round(amp, 4),
        "age": round(phase, 3),
        "loss": round(score, 5),
        "ok": score <= 0.40 and 1.25 < amp < 4000,
        "cross": round(tau, 4),
    }


def stable(m):
    return m is not None and m["level"] == "带内"


def moved(m):
    return m is not None and m["level"] == "偏移"


def directional(t, g, f, stop):
    # Residual motion relative to the normal terrain has the opposite sign from
    # the map-to-normal warp. Only read the large motion before the test frame.
    if f is None:
        return None
    vector = []
    for j, i in enumerate(t["ids"]):
        if i < f or i >= stop:
            continue
        q = g["ref"][j]
        if not registered(q) or q[0] < 4:
            continue
        u = np.array(q[1:3], float)
        if np.linalg.norm(u) > 2:
            vector.append(-u / np.linalg.norm(u))
    if len(vector) < 2:
        return None
    direction = np.median(vector, axis=0)
    if np.linalg.norm(direction) < 0.8 or min(cos(v, direction) for v in vector) < 0.60:
        return None
    return direction / np.linalg.norm(direction)


def projection(m, direction):
    if not usable(m) or direction is None:
        return False
    return bool(
        min(m["first"], m["last"]) > 0.1
        and sum(x is not None and x > 0.1 for x in m["channels"]) >= 2
        and np.dot(m["vec"][:2], direction) > 0.1
        and cos(m["vec"][:2], direction) > 0.85
    )


def usable(m):
    return m is not None and m["level"] != "不足" and m["m"] is not None


def boundary(t, g, f, motion, visible, right, times, cap, stop):
    start = t["r"]
    onset = times[f]
    fit = fit_curve(t, g, f, stop)
    geo = dict(zip(t["ids"], g["ref"]))
    records = []
    sides = []
    for item in visible:
        i = item["f"]
        A = item["L"]
        B = item.get("R") if right else None
        C = item.get("cross") if right else None
        ref = geo.get(i)
        dist = ref[0] if registered(ref) else None
        age = times[i] - onset if f is not None else None
        timed = age is not None and 0 <= age < 200 - 1.0e-5
        theory = (
            fit["A"] * max(0.0, 1 - (age + fit["age"]) / 200.0) ** 4 if fit and fit["ok"] and age >= 0 else None
        )
        coarse = dist is not None and dist > 2 and not stable(A) and not stable(B)
        # Two left estimates are used even when no right-side frame is available.
        if right and B is None:
            kind = "参照"
        elif stable(A) and (B is None or stable(B)) and not moved(C):
            kind = "稳"
        elif stable(B) and stable(C):
            kind = "交集稳"
        elif stable(B):
            kind = "后稳"
        elif stable(A):
            kind = "前稳"
        elif coarse and (not usable(A) or A["m"] > 0.1) and (not usable(B) or B["m"] > 0.1):
            kind = "大幅"
        elif moved(A) and (B is None or (moved(B) and cos(A["vec"], B["vec"]) > 0.5)) and not stable(C):
            kind = "动"
        elif moved(B) and moved(C) and cos(B["vec"], C["vec"]) > 0.65 and usable(A) and A["m"] > 0.1:
            kind = "交集动"
        elif (
            B
            and usable(A)
            and usable(B)
            and (moved(A) or moved(B))
            and min(A["m"], B["m"]) > 0.1
            and cos(A["vec"], B["vec"]) > 0.7
        ):
            kind = "单侧超界"
        else:
            kind = "存疑"
        axis = directional(t, g, f, i)
        hint = bool(
            kind in ("存疑", "单侧超界")
            and not stable(C)
            and projection(A, axis)
            and (B is None or projection(B, axis) or (moved(B) and usable(A) and cos(A["vec"], B["vec"]) > 0.7))
        )

        records.append(
            {
                "f": i,
                "age": age,
                "timed": timed,
                "hint": hint,
                "theory": None if theory is None else round(theory, 6),
                "kind": kind,
                "L": A["level"],
                "R": B["level"] if B else "",
            }
        )
        sides.append((A, B, C))
    # Only fill a missing high-displacement measurement at the leading edge when
    # two independent cues show an ongoing return. Never bridge a measured stable frame.
    for a, p in enumerate(records):
        nxt = records[a + 1 : a + 4]
        if (
            p["kind"] == "存疑"
            and p["L"] == "不足"
            and p["R"] in ("", "不足")
            and motion
            and p["timed"]
            and p["theory"] is not None
            and p["theory"] > 2
            and any(q["kind"] == "大幅" for q in nxt)
        ):
            p["kind"] = "大幅邻接"
    # Only one prefix can ever be a candidate. Ambiguity breaks the prefix.
    confident = ("大幅", "动", "大幅邻接", "交集动")

    def prefix(test):
        j = 0
        for x in records:
            if not test(x):
                break
            j += 1
        return j

    def defensible(p):
        # A fit to the large early motion must never overrule measured single-frame tails.
        return p["kind"] in confident and p["timed"] and motion

    lo = min(cap, prefix(defensible))
    projected = min(cap, prefix(lambda p: defensible(p) or (p["hint"] and p["timed"] and motion)))

    track = {
        i: (ms, ref, step, d)
        for i, ms, ref, step, d in zip(t["ids"], t["ms"], g["ref"], g["step"], t["d"], strict=True)
    }
    ages = (
        [times[i] - onset for i in range(start, min(stop, start + cap)) if i in times]
        if f is not None and cap > 0
        else []
    )
    return decide(
        track,
        f,
        stop,
        records,
        sides,
        projected,
        lo,
        cap,
        stop - start <= 2,
        ages=ages if len(ages) == cap else None,
    )
