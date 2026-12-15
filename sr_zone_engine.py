import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple


@dataclass
class ZoneConfig:
    atr_period: int = 14
    zigzag_k_5m: float = 0.8
    zigzag_k_15m: float = 0.8
    fractal_n: int = 2
    prov_retrace_atr: float = 0.40
    prov_wick_ratio: float = 0.35
    range_window: int = 12
    range_max_atr: float = 2.2
    range_inside_pct: float = 0.70
    cluster_tol_atr: float = 0.30
    cluster_max_span_atr: float = 0.90
    half_life_bars: float = 110.0
    emit_min_strength: float = 40.0
    keep_min_strength: float = 30.0
    relevance_atr: float = 5.0
    min_sep_atr: float = 0.80
    max_emitted: int = 8
    max_stored: int = 30


@dataclass
class Candidate:
    price: float
    source: str          # pdh, pdl, pdc, orb_hi, orb_lo, swing_15m, swing_5m, range_edge, provisional
    kind: str            # high, low, anchor
    weight: float
    known_at: str
    bar_idx: int
    session_date: str


@dataclass
class Zone:
    id: str
    price_low: float
    price_high: float
    mid: float
    status: str = "confirmed"   # provisional | confirmed
    sources: List[str] = field(default_factory=list)
    first_known_at: str = ""
    last_touch_idx: int = -99
    has_left_zone: bool = True
    events: List[Dict] = field(default_factory=list)
    event_counts: Dict[str, int] = field(default_factory=lambda: {
        "touch": 0, "rejection": 0, "sweep": 0, "break": 0, "reclaim": 0, "flip": 0
    })
    last_event: Optional[Dict] = None
    flip_state: str = "neutral"  # neutral | broken | retest_pending | flipped
    break_dir: Optional[str] = None
    break_bar_idx: int = -99
    flips_count: int = 0
    strength: float = 0.0
    components: Dict[str, float] = field(default_factory=dict)
    was_emitted: bool = False
    anchor_session: Optional[str] = None
    sessions_idle: int = 0
    sessions_low_str: int = 0


SOURCE_WEIGHTS = {
    "pdh": 1.6,
    "pdl": 1.6,
    "pdc": 1.4,
    "swing_15m": 1.4,
    "swing_5m": 1.0,
    "orb_hi": 1.0,
    "orb_lo": 1.0,
    "range_edge": 0.9,
    "provisional": 0.5,
}


class OnlineZigZag:
    def __init__(self, k: float):
        self.k = k
        self.direction = 0   # 1 = up-leg, -1 = down-leg
        self.ext = None
        self.ext_idx = -1
        self.ext_atr = 15.0
        self.ext_bar = None

    def update(self, idx: int, bar: Dict, atr: float) -> Optional[Candidate]:
        h, l, o, c = bar["high"], bar["low"], bar["open"], bar["close"]
        if self.direction == 0:
            self.direction = 1 if c >= o else -1
            self.ext = h if self.direction == 1 else l
            self.ext_idx = idx
            self.ext_atr = max(5.0, atr)
            self.ext_bar = bar
            return None

        theta = self.k * self.ext_atr
        if self.direction == 1:
            if h > self.ext:
                self.ext = h
                self.ext_idx = idx
                self.ext_atr = max(5.0, atr)
                self.ext_bar = bar
                return None
            if (self.ext - l) >= theta and self.ext_bar is not None:
                eb = self.ext_bar
                ref_px = 0.5 * (eb["high"] + max(eb["open"], eb["close"]))
                cand = Candidate(
                    price=round(ref_px, 2),
                    source="swing_5m",
                    kind="high",
                    weight=SOURCE_WEIGHTS["swing_5m"],
                    known_at=bar["ts"],
                    bar_idx=idx,
                    session_date=bar["ts"][:10],
                )
                self.direction = -1
                self.ext = l
                self.ext_idx = idx
                self.ext_atr = max(5.0, atr)
                self.ext_bar = bar
                return cand
        else:
            if l < self.ext:
                self.ext = l
                self.ext_idx = idx
                self.ext_atr = max(5.0, atr)
                self.ext_bar = bar
                return None
            if (h - self.ext) >= theta and self.ext_bar is not None:
                eb = self.ext_bar
                ref_px = 0.5 * (eb["low"] + min(eb["open"], eb["close"]))
                cand = Candidate(
                    price=round(ref_px, 2),
                    source="swing_5m",
                    kind="low",
                    weight=SOURCE_WEIGHTS["swing_5m"],
                    known_at=bar["ts"],
                    bar_idx=idx,
                    session_date=bar["ts"][:10],
                )
                self.direction = 1
                self.ext = h
                self.ext_idx = idx
                self.ext_atr = max(5.0, atr)
                self.ext_bar = bar
                return cand
        return None


class ZoneEngine:
    def __init__(self, config: Optional[ZoneConfig] = None):
        self.cfg = config or ZoneConfig()
        self.bars_5m: List[Dict] = []
        self.atr_5m: List[float] = []
        self.zz_5m = OnlineZigZag(self.cfg.zigzag_k_5m)
        self.zz_15m = OnlineZigZag(self.cfg.zigzag_k_15m)
        self.bars_15m: List[Dict] = []
        self.atr_15m: List[float] = []
        self.zones: List[Zone] = []
        self.cur_session: Optional[str] = None
        self.session_bars: List[Dict] = []
        self.prev_session_bars: List[Dict] = []
        self.zone_counter = 0

    def _compute_next_atr(self, bars: List[Dict], atrs: List[float], new_bar: Dict, is_session_start: bool) -> float:
        h, l = new_bar["high"], new_bar["low"]
        if not bars or is_session_start:
            tr = h - l
        else:
            pc = bars[-1]["close"]
            tr = max(h - l, abs(h - pc), abs(l - pc))
        tr = max(2.0, tr)
        if not atrs:
            return tr
        prev_atr = atrs[-1]
        tr_w = min(tr, 3.0 * prev_atr)
        n = self.cfg.atr_period
        return ((prev_atr * (n - 1)) + tr_w) / n

    def _update_15m_if_complete(self, bar_5m: Dict, is_new_sess: bool):
        dt = datetime.strptime(bar_5m["ts"], "%Y-%m-%d %H:%M:%S")
        # 5m bar open times: :00, :05, :10 complete a 15m bar on :10 close (:15)
        if dt.minute % 15 == 10 and len(self.session_bars) >= 3:
            b1, b2, b3 = self.session_bars[-3], self.session_bars[-2], self.session_bars[-1]
            if b1["ts"][:10] == b3["ts"][:10]:
                m15_bar = {
                    "ts": bar_5m["ts"],
                    "open": b1["open"],
                    "high": max(b1["high"], b2["high"], b3["high"]),
                    "low": min(b1["low"], b2["low"], b3["low"]),
                    "close": b3["close"],
                }
                atr15 = self._compute_next_atr(self.bars_15m, self.atr_15m, m15_bar, is_new_sess)
                self.bars_15m.append(m15_bar)
                self.atr_15m.append(atr15)
                cand = self.zz_15m.update(len(self.bars_15m) - 1, m15_bar, atr15)
                if cand is not None:
                    cand.source = "swing_15m"
                    cand.weight = SOURCE_WEIGHTS["swing_15m"]
                    cand.bar_idx = len(self.bars_5m) - 1
                    self._ingest_candidate(cand, self.atr_5m[-1], confirmed=True)

    def _detect_provisional_swing(self, idx: int, atr: float) -> Optional[Candidate]:
        zz = self.zz_5m
        if zz.ext is None or zz.ext_bar is None or idx <= zz.ext_idx:
            return None
        eb = zz.ext_bar
        eb_rng = max(0.05, eb["high"] - eb["low"])
        cur_b = self.bars_5m[idx]
        since_bars = self.bars_5m[zz.ext_idx + 1: idx + 1]
        if not since_bars:
            return None

        if zz.direction == 1:
            min_l = min(x["low"] for x in since_bars)
            if (zz.ext - min_l) < self.cfg.prov_retrace_atr * atr:
                return None
            wick_r = (eb["high"] - max(eb["open"], eb["close"])) / eb_rng
            body_mid = 0.5 * (eb["open"] + eb["close"])
            if wick_r >= self.cfg.prov_wick_ratio or cur_b["close"] < body_mid:
                ref_px = 0.5 * (eb["high"] + max(eb["open"], eb["close"]))
                return Candidate(round(ref_px, 2), "provisional", "high", SOURCE_WEIGHTS["provisional"], cur_b["ts"], idx, cur_b["ts"][:10])
        else:
            max_h = max(x["high"] for x in since_bars)
            if (max_h - zz.ext) < self.cfg.prov_retrace_atr * atr:
                return None
            wick_r = (min(eb["open"], eb["close"]) - eb["low"]) / eb_rng
            body_mid = 0.5 * (eb["open"] + eb["close"])
            if wick_r >= self.cfg.prov_wick_ratio or cur_b["close"] > body_mid:
                ref_px = 0.5 * (eb["low"] + min(eb["open"], eb["close"]))
                return Candidate(round(ref_px, 2), "provisional", "low", SOURCE_WEIGHTS["provisional"], cur_b["ts"], idx, cur_b["ts"][:10])
        return None

    def _detect_fractal(self, idx: int, atr: float) -> List[Candidate]:
        out = []
        if idx < 4:
            return out
        p = idx - 2
        if self.bars_5m[p]["ts"][:10] != self.bars_5m[idx]["ts"][:10]:
            return out
        win = self.bars_5m[p - 2: p + 3]
        pb = self.bars_5m[p]
        cur_ts = self.bars_5m[idx]["ts"]
        span = max(x["high"] for x in win) - min(x["low"] for x in win)
        if span < 0.6 * atr:
            return out
        if pb["high"] > max(win[0]["high"], win[1]["high"]) and pb["high"] >= max(win[3]["high"], win[4]["high"]):
            ref_px = 0.5 * (pb["high"] + max(pb["open"], pb["close"]))
            out.append(Candidate(round(ref_px, 2), "swing_5m", "high", SOURCE_WEIGHTS["swing_5m"], cur_ts, idx, cur_ts[:10]))
        if pb["low"] < min(win[0]["low"], win[1]["low"]) and pb["low"] <= min(win[3]["low"], win[4]["low"]):
            ref_px = 0.5 * (pb["low"] + min(pb["open"], pb["close"]))
            out.append(Candidate(round(ref_px, 2), "swing_5m", "low", SOURCE_WEIGHTS["swing_5m"], cur_ts, idx, cur_ts[:10]))
        return out

    def _detect_range_edges(self, idx: int, atr: float) -> List[Candidate]:
        w = self.cfg.range_window
        if len(self.session_bars) < w:
            return []
        sub = self.session_bars[-w:]
        hi = max(x["high"] for x in sub)
        lo = min(x["low"] for x in sub)
        if (hi - lo) > self.cfg.range_max_atr * atr:
            return []
        inside = sum(1 for x in sub if lo <= x["close"] <= hi)
        if (inside / w) < self.cfg.range_inside_pct:
            return []
        ts = self.bars_5m[idx]["ts"]
        return [
            Candidate(round(hi, 2), "range_edge", "high", SOURCE_WEIGHTS["range_edge"], ts, idx, ts[:10]),
            Candidate(round(lo, 2), "range_edge", "low", SOURCE_WEIGHTS["range_edge"], ts, idx, ts[:10]),
        ]

    def _ingest_candidate(self, cand: Candidate, atr: float, confirmed: bool = True):
        tol = self.cfg.cluster_tol_atr * atr
        best_z = None
        best_dist = 1e9
        for z in self.zones:
            dist = abs(z.mid - cand.price)
            if dist <= tol and dist < best_dist:
                best_z = z
                best_dist = dist

        if best_z is not None:
            # Merge into existing zone (respect max cluster span)
            new_lo = min(best_z.price_low, cand.price - 0.20 * atr)
            new_hi = max(best_z.price_high, cand.price + 0.20 * atr)
            if (new_hi - new_lo) <= self.cfg.cluster_max_span_atr * atr:
                best_z.price_low = round(new_lo, 2)
                best_z.price_high = round(new_hi, 2)
                best_z.mid = round(0.5 * (best_z.price_low + best_z.price_high), 2)
            if cand.source not in best_z.sources:
                best_z.sources.append(cand.source)
            if confirmed and best_z.status == "provisional":
                best_z.status = "confirmed"
            best_z.events.append({
                "type": "pivot",
                "bar_idx": cand.bar_idx,
                "weight": cand.weight,
                "excursion_atr": 0.0,
                "at": cand.known_at,
            })
        else:
            self.zone_counter += 1
            hw = max(3.0, min(0.6 * atr, 0.22 * atr))
            zid = f"Z-{cand.session_date}-{int(round(cand.price))}-{self.zone_counter}"
            z = Zone(
                id=zid,
                price_low=round(cand.price - hw, 2),
                price_high=round(cand.price + hw, 2),
                mid=round(cand.price, 2),
                status="confirmed" if confirmed else "provisional",
                sources=[cand.source],
                first_known_at=cand.known_at,
                anchor_session=cand.session_date if cand.source in ("pdh", "pdl", "pdc", "orb_hi", "orb_lo") else None,
            )
            z.events.append({
                "type": "pivot",
                "bar_idx": cand.bar_idx,
                "weight": cand.weight,
                "excursion_atr": 0.0,
                "at": cand.known_at,
            })
            self.zones.append(z)

    def _update_zone_events_and_strength(self, idx: int, bar: Dict, atr: float):
        h, l, o, c = bar["high"], bar["low"], bar["open"], bar["close"]
        rng = max(0.05, h - l)
        body_ratio = abs(c - o) / rng
        tau = 0.10 * atr

        for z in self.zones:
            # 1. Update excursion_atr for recent events (up to 6 bars post-event, zero lookahead)
            for ev in z.events:
                age = idx - ev["bar_idx"]
                if 1 <= age <= 6:
                    exc = max(abs(h - z.mid), abs(z.mid - l)) / max(5.0, atr)
                    if exc > ev["excursion_atr"]:
                        ev["excursion_atr"] = exc

            # Check if price separated from zone by >= 0.6 ATR
            if l > z.price_high + 0.6 * atr or h < z.price_low - 0.6 * atr:
                z.has_left_zone = True

            # 2. Failed break / reclaim check (within 6 bars of break)
            if z.flip_state == "broken" and 1 <= (idx - z.break_bar_idx) <= 6:
                if z.break_dir == "UP" and c <= z.price_low - 0.15 * atr:
                    z.flip_state = "neutral"
                    z.event_counts["reclaim"] += 1
                    z.event_counts["rejection"] += 1
                    z.last_event = {"type": "failed_break_reclaim", "at": bar["ts"]}
                    z.events.append({"type": "reclaim", "bar_idx": idx, "weight": 1.4, "excursion_atr": 0.0, "at": bar["ts"]})
                    continue
                elif z.break_dir == "DOWN" and c >= z.price_high + 0.15 * atr:
                    z.flip_state = "neutral"
                    z.event_counts["reclaim"] += 1
                    z.event_counts["rejection"] += 1
                    z.last_event = {"type": "failed_break_reclaim", "at": bar["ts"]}
                    z.events.append({"type": "reclaim", "bar_idx": idx, "weight": 1.4, "excursion_atr": 0.0, "at": bar["ts"]})
                    continue

            # 3. Break detection
            prev_c = self.bars_5m[idx - 1]["close"] if idx > 0 else o
            up_break = (c >= z.price_high + 0.20 * atr) and (
                prev_c >= z.price_high + 0.10 * atr or (c >= z.price_high + 0.45 * atr and body_ratio >= 0.55)
            )
            dn_break = (c <= z.price_low - 0.20 * atr) and (
                prev_c <= z.price_low - 0.10 * atr or (c <= z.price_low - 0.45 * atr and body_ratio >= 0.55)
            )
            if up_break and z.break_dir != "UP":
                z.flip_state = "broken"
                z.break_dir = "UP"
                z.break_bar_idx = idx
                z.event_counts["break"] += 1
                z.last_event = {"type": "break_up", "at": bar["ts"]}
                z.events.append({"type": "break", "bar_idx": idx, "weight": 1.0, "excursion_atr": 0.0, "at": bar["ts"]})
                continue
            elif dn_break and z.break_dir != "DOWN":
                z.flip_state = "broken"
                z.break_dir = "DOWN"
                z.break_bar_idx = idx
                z.event_counts["break"] += 1
                z.last_event = {"type": "break_down", "at": bar["ts"]}
                z.events.append({"type": "break", "bar_idx": idx, "weight": 1.0, "excursion_atr": 0.0, "at": bar["ts"]})
                continue

            # 4. Retest & Flip confirmation (within 24 bars after break)
            if z.flip_state in ("broken", "retest_pending") and 1 <= (idx - z.break_bar_idx) <= 24:
                touches = (l <= z.price_high + tau) and (h >= z.price_low - tau)
                if touches:
                    if z.break_dir == "UP" and c >= z.price_low:
                        z.flip_state = "retest_pending"
                        z.last_event = {"type": "retest_hold", "at": bar["ts"]}
                    elif z.break_dir == "DOWN" and c <= z.price_high:
                        z.flip_state = "retest_pending"
                        z.last_event = {"type": "retest_hold", "at": bar["ts"]}
                if z.flip_state == "retest_pending":
                    if (z.break_dir == "UP" and c >= z.price_high + 0.5 * atr) or (
                        z.break_dir == "DOWN" and c <= z.price_low - 0.5 * atr
                    ):
                        z.flip_state = "flipped"
                        z.flips_count += 1
                        z.event_counts["flip"] += 1
                        z.last_event = {"type": "flip_confirmed", "at": bar["ts"]}
                        z.events.append({"type": "flip", "bar_idx": idx, "weight": 1.5, "excursion_atr": 0.5, "at": bar["ts"]})

            # 5. Touch & Sweep detection
            touches = (l <= z.price_high + tau) and (h >= z.price_low - tau)
            if touches and (z.has_left_zone or (idx - z.last_touch_idx) >= 3):
                z.last_touch_idx = idx
                z.has_left_zone = False
                z.event_counts["touch"] += 1

                # Sweep above resistance or below support
                if h >= z.price_high + 0.10 * atr and c <= z.price_high:
                    z.event_counts["sweep"] += 1
                    z.event_counts["rejection"] += 1
                    z.last_event = {"type": "sweep_high", "at": bar["ts"]}
                    z.events.append({"type": "sweep", "bar_idx": idx, "weight": 1.2, "excursion_atr": 0.0, "at": bar["ts"]})
                elif l <= z.price_low - 0.10 * atr and c >= z.price_low:
                    z.event_counts["sweep"] += 1
                    z.event_counts["rejection"] += 1
                    z.last_event = {"type": "sweep_low", "at": bar["ts"]}
                    z.events.append({"type": "sweep", "bar_idx": idx, "weight": 1.2, "excursion_atr": 0.0, "at": bar["ts"]})
                else:
                    z.last_event = {"type": "touch", "at": bar["ts"]}
                    z.events.append({"type": "touch", "bar_idx": idx, "weight": 1.0, "excursion_atr": 0.0, "at": bar["ts"]})

            # 6. Compute Strength Score (0-100)
            sum_e = 0.0
            sum_er = 0.0
            for ev in z.events:
                delta = max(0, idx - ev["bar_idx"])
                e_j = ev["weight"] * (2.0 ** (-delta / self.cfg.half_life_bars))
                r_j = max(0.0, min(1.0, (ev["excursion_atr"] - 0.5) / 1.5))
                if ev["type"] == "pivot" and z.anchor_session is not None and ev["excursion_atr"] == 0.0:
                    r_j = 0.40  # Neutral prior for fresh session anchors
                sum_e += e_j
                sum_er += e_j * r_j

            comp_t = min(1.0, sum_e / 3.0)
            comp_r = (sum_er / sum_e) if sum_e > 0 else 0.40
            max_w = max((SOURCE_WEIGHTS.get(s, 1.0) for s in z.sources), default=1.0)
            comp_tf = min(1.0, max_w / 1.6)
            comp_f = min(1.0, 0.6 * z.flips_count)
            comp_c = min(1.0, max(0, len(set(z.sources)) - 1) / 3.0)

            raw_s = 100.0 * (0.35 * comp_t + 0.30 * comp_r + 0.10 * comp_tf + 0.15 * comp_f + 0.10 * comp_c)
            if z.status == "provisional":
                raw_s = min(45.0, raw_s)
            if z.flip_state == "broken" and (idx - z.break_bar_idx) > 3 and z.flips_count == 0:
                raw_s *= 0.5

            z.strength = round(min(100.0, raw_s), 1)
            z.components = {
                "touches": round(comp_t, 2),
                "reaction": round(comp_r, 2),
                "timeframe": round(comp_tf, 2),
                "flips": round(comp_f, 2),
                "confluence": round(comp_c, 2),
            }

    def _prune_and_rank(self, close_px: float, atr: float) -> Tuple[List[Dict], List[Dict]]:
        eligible = []
        targets = []
        for z in self.zones:
            is_active_anchor = (z.anchor_session == self.cur_session)
            min_s = self.cfg.keep_min_strength if z.was_emitted else self.cfg.emit_min_strength
            if z.strength < min_s and not is_active_anchor:
                continue

            dist_atr = abs(z.mid - close_px) / max(5.0, atr)
            role = "contested"
            if z.price_low > close_px:
                role = "resistance"
            elif z.price_high < close_px:
                role = "support"

            is_anchor_src = any(s in ("pdh", "pdl", "orb_hi", "orb_lo") for s in z.sources)
            tier = "major" if (z.status == "confirmed" and (z.strength >= 65 or (is_anchor_src and z.strength >= 50))) else "minor"

            z_dict = {
                "id": z.id,
                "price_low": z.price_low,
                "price_high": z.price_high,
                "mid": z.mid,
                "width_atr": round((z.price_high - z.price_low) / max(5.0, atr), 2),
                "role": role,
                "tier": tier,
                "status": z.status,
                "strength": z.strength,
                "strength_components": z.components,
                "sources": z.sources,
                "first_known_at": z.first_known_at,
                "last_event": z.last_event,
                "event_counts": dict(z.event_counts),
                "flip_state": z.flip_state,
                "distance_atr": round(dist_atr, 2),
                "_rank_score": z.strength - 8.0 * dist_atr,
                "_obj": z,
            }

            if dist_atr <= self.cfg.relevance_atr:
                eligible.append(z_dict)
            else:
                targets.append({
                    "id": z.id, "mid": z.mid, "role": role, "tier": tier, "distance_atr": round(dist_atr, 2)
                })

        # Enforce minimum separation (0.8 * ATR)
        eligible.sort(key=lambda x: -x["strength"])
        separated = []
        for item in eligible:
            if all(abs(item["mid"] - kept["mid"]) >= self.cfg.min_sep_atr * atr for kept in separated):
                separated.append(item)

        above = sorted([x for x in separated if x["mid"] >= close_px], key=lambda x: -x["_rank_score"])[:3]
        below = sorted([x for x in separated if x["mid"] < close_px], key=lambda x: -x["_rank_score"])[:3]
        emitted = sorted(above + below, key=lambda x: -x["mid"])[: self.cfg.max_emitted]

        for item in emitted:
            item["_obj"].was_emitted = True
            del item["_rank_score"]
            del item["_obj"]

        return emitted, sorted(targets, key=lambda x: x["distance_atr"])[:4]

    def update(self, bar: Dict) -> Dict:
        idx = len(self.bars_5m)
        sess_date = bar["ts"][:10]
        is_new_sess = (self.cur_session != sess_date)

        if is_new_sess:
            if self.session_bars:
                self.prev_session_bars = list(self.session_bars)
            self.cur_session = sess_date
            self.session_bars = []
            # Age & prune stored zones across sessions
            kept_zones = []
            for z in self.zones:
                z.sessions_idle += 1
                if z.strength < 25:
                    z.sessions_low_str += 1
                else:
                    z.sessions_low_str = 0
                if z.sessions_low_str >= 2 or z.sessions_idle >= 5:
                    continue
                kept_zones.append(z)
            self.zones = kept_zones[-self.cfg.max_stored:]

        atr = self._compute_next_atr(self.bars_5m, self.atr_5m, bar, is_new_sess)
        self.bars_5m.append(bar)
        self.atr_5m.append(atr)
        self.session_bars.append(bar)

        # 1. Inject Prior-Session Anchors on first bar of session
        if is_new_sess and self.prev_session_bars:
            pdh = max(x["high"] for x in self.prev_session_bars)
            pdl = min(x["low"] for x in self.prev_session_bars)
            pdc = self.prev_session_bars[-1]["close"]
            for px, src in [(pdh, "pdh"), (pdl, "pdl"), (pdc, "pdc")]:
                self._ingest_candidate(
                    Candidate(round(px, 2), src, "anchor", SOURCE_WEIGHTS[src], bar["ts"], idx, sess_date),
                    atr,
                    confirmed=True,
                )

        # 2. Finalize ORB at 09:40 bar close (6th bar of session: 09:15..09:40)
        if len(self.session_bars) == 6:
            orb_hi = max(x["high"] for x in self.session_bars)
            orb_lo = min(x["low"] for x in self.session_bars)
            for px, src in [(orb_hi, "orb_hi"), (orb_lo, "orb_lo")]:
                self._ingest_candidate(
                    Candidate(round(px, 2), src, "anchor", SOURCE_WEIGHTS[src], bar["ts"], idx, sess_date),
                    atr,
                    confirmed=True,
                )

        # 3. Update 15m swings, 5m ZigZag, Fractals, Provisional swings & Range edges
        self._update_15m_if_complete(bar, is_new_sess)

        zz_cand = self.zz_5m.update(idx, bar, atr)
        if zz_cand is not None:
            self._ingest_candidate(zz_cand, atr, confirmed=True)

        for fc in self._detect_fractal(idx, atr):
            self._ingest_candidate(fc, atr, confirmed=True)

        prov_cand = self._detect_provisional_swing(idx, atr)
        if prov_cand is not None:
            self._ingest_candidate(prov_cand, atr, confirmed=False)

        for rc in self._detect_range_edges(idx, atr):
            self._ingest_candidate(rc, atr, confirmed=True)

        # 4. Update zone state machine (touch, sweep, break, reclaim, flip) & strength
        self._update_zone_events_and_strength(idx, bar, atr)

        # 5. Prune & rank top zones
        emitted_zones, target_cands = self._prune_and_rank(bar["close"], atr)

        near_res = next((z for z in reversed(emitted_zones) if z["mid"] >= bar["close"]), None)
        near_sup = next((z for z in emitted_zones if z["mid"] < bar["close"]), None)
        corridor = round((near_res["price_low"] - near_sup["price_high"]) / max(5.0, atr), 2) if (near_res and near_sup) else None

        return {
            "as_of": bar["ts"],
            "symbol": "NIFTY50",
            "bar_interval": "5m",
            "last_close": bar["close"],
            "atr5": round(atr, 2),
            "zones": emitted_zones,
            "target_candidates": target_cands,
            "context": {
                "nearest_resistance_id": near_res["id"] if near_res else None,
                "nearest_support_id": near_sup["id"] if near_sup else None,
                "corridor_width_atr": corridor,
            },
            "engine_version": "sr-1.0",
            "data_ok": True,
        }