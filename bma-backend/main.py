"""bma_engine.py - BMA (Babylon Market Annihilation) engine. Pure Python, no dependencies."""

DEFAULTS = {
    "regMode": "HTF + Structure", "emaF": 21, "emaS": 50, "swLen": 5, "sweepATR": 0.05,
    "needDiv": True, "needVol": False, "volLen": 20, "volMult": 1.5, "mssWin": 12, "pullWin": 20,
    "dispMult": 0.8, "useFvg": True, "useOb": True, "useAbs": False, "needReact": True,
    "slBuf": 0.2, "tpR": 2.0, "maxRisk": 5.0,
}


def _ema(vals, n):
    k, out, e = 2.0 / (n + 1), [], None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def _atr(c, n=14):
    out, trs, a = [], [], 0.0
    for i, x in enumerate(c):
        if i == 0:
            tr = x["h"] - x["l"]
        else:
            tr = max(x["h"] - x["l"], abs(x["h"] - c[i - 1]["c"]), abs(x["l"] - c[i - 1]["c"]))
        trs.append(tr)
        a = sum(trs) / len(trs) if i < n else (a * (n - 1) + tr) / n
        out.append(a)
    return out


def bias_series_for(c, ltf_sec, htf, htf_sec, P=None):
    """Regime bias (+1 / -1 / 0) from the last CLOSED higher-timeframe candle, aligned to every candle in c."""
    P = {**DEFAULTS, **(P or {})}
    if not htf:
        return [0] * len(c)
    cl = [x["c"] for x in htf]
    ef, es = _ema(cl, P["emaF"]), _ema(cl, P["emaS"])
    b = [1 if cl[j] > ef[j] > es[j] else -1 if cl[j] < ef[j] < es[j] else 0 for j in range(len(htf))]
    out, j = [], -1
    for x in c:
        cut = x["t"] + ltf_sec
        while j + 1 < len(htf) and htf[j + 1]["t"] + htf_sec <= cut:
            j += 1
        out.append(b[j] if j >= P["emaS"] else 0)
    return out


def _end(fv, t):
    if fv["end"] is None:
        fv["end"] = t


def analyze(c, htf_bias, P=None):
    P = {**DEFAULTS, **(P or {})}
    n = len(c)
    res = {"regime": 0, "trend": 0, "grabs": [], "mss": [], "fvgs": [], "trades": [], "state": {}, "stats": {}}
    if n < 60:
        return res
    O = [x["o"] for x in c]
    H = [x["h"] for x in c]
    LO = [x["l"] for x in c]
    C = [x["c"] for x in c]
    T = [x["t"] for x in c]
    atr = _atr(c)
    SL_ = P["swLen"]
    # order flow: real delta when taker-buy volume exists, otherwise estimated from candle shape x volume
    cvd, s = [], 0.0
    for x in c:
        v = x.get("v") or 0.0
        if x.get("tb") is not None and v > 0:
            d = 2 * x["tb"] - v
        else:
            rg = x["h"] - x["l"]
            d = (v if v > 0 else 1.0) * ((x["c"] - x["l"]) - (x["h"] - x["c"])) / rg if rg > 0 else 0.0
        s += d
        cvd.append(s)
    ve = [x["v"] if x.get("v") and x["v"] > 0 else 1.0 for x in c]
    spike = []
    for i in range(n):
        w = ve[max(0, i - P["volLen"] + 1): i + 1]
        spike.append(ve[i] / (sum(w) / len(w)) > P["volMult"])

    sH = sL = None
    hBrk = lBrk = True
    hSwp = lSwp = False
    trend = 0
    cvdH = cvdL = None
    gDir, gBar, gExt, gRef, gAT, gAB = 0, None, None, None, None, None
    mss, mssBar = False, None
    fT = fB = fBar = oT = oB = None
    curF = None
    trade = None
    regime = 0
    for i in range(n):
        a = atr[i]
        # ---- manage open trade (SL first, then TP, then Law 5: close beyond the grab wick) ----
        if trade is not None and i > trade["i"]:
            d = trade["dir"]
            hitSL = LO[i] <= trade["sl"] if d == 1 else H[i] >= trade["sl"]
            hitTP = H[i] >= trade["tp"] if d == 1 else LO[i] <= trade["tp"]
            wick = C[i] < trade["wick"] if d == 1 else C[i] > trade["wick"]
            px, st = (trade["sl"], "sl") if hitSL else (trade["tp"], "tp") if hitTP else (C[i], "wick") if wick else (None, None)
            if px is not None:
                trade.update(status=st, exitT=T[i], exitPrice=px, r=round((px - trade["entry"]) * d / trade["risk"], 2))
                trade = None
        # ---- swings (pivots confirmed SL_ bars later) ----
        if i >= 2 * SL_:
            p = i - SL_
            if H[p] > max(H[p - SL_:p]) and H[p] >= max(H[p + 1:i + 1]):
                sH, hBrk, hSwp, cvdH = H[p], False, False, cvd[p]
            if LO[p] < min(LO[p - SL_:p]) and LO[p] <= min(LO[p + 1:i + 1]):
                sL, lBrk, lSwp, cvdL = LO[p], False, False, cvd[p]
        bullBrk = sH is not None and not hBrk and C[i] > sH
        bearBrk = sL is not None and not lBrk and C[i] < sL
        if bullBrk:
            trend = 1
        elif bearBrk:
            trend = -1
        hb = htf_bias[i]
        if P["regMode"] == "HTF only":
            regime = hb
        elif P["regMode"] == "Structure only":
            regime = trend
        else:
            regime = trend if hb == trend else 0
        # ---- trap (liquidity grab) + absorption (CVD divergence) ----
        thr = a * P["sweepATR"]
        bullGrab = sL is not None and not lSwp and not lBrk and LO[i] < sL - thr and C[i] > sL
        bearGrab = sH is not None and not hSwp and not hBrk and H[i] > sH + thr and C[i] < sH
        absL = (not P["needDiv"] or (cvdL is not None and cvd[i] > cvdL)) and (not P["needVol"] or spike[i])
        absS = (not P["needDiv"] or (cvdH is not None and cvd[i] < cvdH)) and (not P["needVol"] or spike[i])
        armLong = bool(bullGrab and regime == 1 and absL)
        armShort = bool(bearGrab and regime == -1 and absS)
        hBrk = hBrk or bullBrk
        lBrk = lBrk or bearBrk
        hSwp = hSwp or bool(bearGrab)
        lSwp = lSwp or bool(bullGrab)
        if bullGrab or bearGrab:
            res["grabs"].append({"t": T[i], "price": LO[i] if bullGrab else H[i], "dir": 1 if bullGrab else -1, "armed": armLong or armShort})
        # ---- setup state: grab -> MSS -> FVG -> pullback ----
        if gDir != 0 and (i - gBar > P["mssWin"] + P["pullWin"] or (gDir == 1 and C[i] < gExt) or (gDir == -1 and C[i] > gExt)):
            gDir = 0
            if curF is not None:
                _end(res["fvgs"][curF], T[i])
                curF = None
        if armLong or armShort:
            if curF is not None:
                _end(res["fvgs"][curF], T[i])
                curF = None
            gDir = 1 if armLong else -1
            gBar, gExt = i, (LO[i] if armLong else H[i])
            win = slice(max(0, i - 5), i + 1)
            gRef = max(H[win]) if armLong else min(LO[win])
            gAT, gAB = max(O[i], C[i]), min(O[i], C[i])
            mss, mssBar = False, None
            fT = fB = fBar = oT = oB = None
        if gDir != 0 and not mss and i > gBar and i - gBar <= P["mssWin"] and abs(C[i] - O[i]) > a * P["dispMult"] \
                and ((gDir == 1 and C[i] > gRef and C[i] > O[i]) or (gDir == -1 and C[i] < gRef and C[i] < O[i])):
            mss, mssBar = True, i
            res["mss"].append({"t": T[i], "price": C[i], "dir": gDir})
        bullF = i >= 2 and LO[i] > H[i - 2] and C[i - 1] > H[i - 2] and (LO[i] - H[i - 2]) > a * 0.1
        bearF = i >= 2 and H[i] < LO[i - 2] and C[i - 1] < LO[i - 2] and (LO[i - 2] - H[i]) > a * 0.1
        if (gDir == 1 and fB is not None and C[i] < fB) or (gDir == -1 and fT is not None and C[i] > fT):
            fT = fB = None
            if curF is not None:
                _end(res["fvgs"][curF], T[i])
                curF = None
        if gDir != 0 and i >= gBar and (bullF if gDir == 1 else bearF):
            if curF is not None:
                _end(res["fvgs"][curF], T[i])
            fT, fB = (LO[i], H[i - 2]) if gDir == 1 else (LO[i - 2], H[i])
            fBar = i
            isOb = (C[i - 2] < O[i - 2]) if gDir == 1 else (C[i - 2] > O[i - 2])
            oT, oB = (H[i - 2], LO[i - 2]) if isOb else (None, None)
            res["fvgs"].append({"t0": T[i - 2], "top": fT, "bottom": fB, "dir": gDir, "end": None})
            curF = len(res["fvgs"]) - 1
        # ---- pullback trigger (never chase) ----
        trig = False
        if gDir != 0 and mss and fT is not None and fBar is not None and i > mssBar and i > fBar and i - mssBar <= P["pullWin"]:
            if gDir == 1:
                tap = (P["useFvg"] and LO[i] <= fT and C[i] > fB) or (P["useOb"] and oT is not None and LO[i] <= oT and C[i] > oB) \
                    or (P["useAbs"] and LO[i] <= gAT and C[i] > gAB)
                react = (not P["needReact"]) or C[i] > O[i]
            else:
                tap = (P["useFvg"] and H[i] >= fB and C[i] < fT) or (P["useOb"] and oT is not None and H[i] >= oB and C[i] < oT) \
                    or (P["useAbs"] and H[i] >= gAB and C[i] < gAT)
                react = (not P["needReact"]) or C[i] < O[i]
            trig = bool(tap and react)
        if trig:
            sl = gExt - a * P["slBuf"] if gDir == 1 else gExt + a * P["slBuf"]
            risk = (C[i] - sl) if gDir == 1 else (sl - C[i])
            if trade is None and 0 < risk <= a * P["maxRisk"]:
                trade = {"t": T[i], "i": i, "dir": gDir, "entry": C[i], "sl": sl, "tp": C[i] + gDir * risk * P["tpR"], "risk": risk,
                         "wick": gExt, "status": "open", "exitT": None, "exitPrice": None, "r": None}
                res["trades"].append(trade)
            gDir = 0
            if curF is not None:
                _end(res["fvgs"][curF], T[i])
                curF = None
    ann = gDir != 0 and mss and fT is not None and regime == gDir
    res["regime"], res["trend"] = regime, trend
    res["state"] = {"grabDir": gDir, "mss": bool(gDir and mss), "fvg": bool(gDir and fT is not None),
                    "annihilate": bool(ann), "htfBias": htf_bias[-1], "openTrade": trade is not None}
    closed = [t for t in res["trades"] if t["status"] != "open"]
    wins = [t for t in closed if t["r"] > 0]
    res["stats"] = {"trades": len(res["trades"]), "closed": len(closed), "wins": len(wins),
                    "winRate": round(100.0 * len(wins) / len(closed), 1) if closed else None,
                    "netR": round(sum(t["r"] for t in closed), 2)}
    return res
