from datetime import datetime, timedelta
from typing import List, Dict, Optional


class V77Engine:
    """
    Production V7.7 NIFTY 50 Intraday Engine:
- Core Setups: 2_SWEEP_RECLAIM (liquidity sweep & fakeout reclaim) + 3_FLIP_RETEST
- Dynamic Levels: Confirmed S&R Zones (Strength >= 50) + PDH/PDL + Opening Range (09:15-09:45)
- Active Window: 09:40 - 14:45 IST (14:15 on Tuesday Expiry)
- Risk Controls: Max 2 SL/day, 30-min same-side SL cooldown, 20-min signal spacing, 0.85R major room check
    """

    VERSION = "V7.7"

    def __init__(
        self,
        score_threshold: float = 63.0,
        expiry_score_threshold: float = 67.0,
        max_sl_pts: float = 28.0,
        min_sl_pts: float = 12.0,
        lot_size: int = 75,
        max_risk_inr: float = 2000.0,
    ):
        self.score_threshold = score_threshold
        self.expiry_score_threshold = expiry_score_threshold
        self.max_sl_pts = max_sl_pts
        self.min_sl_pts = min_sl_pts
        self.lot_size = lot_size
        self.max_risk_inr = max_risk_inr

        self.cur_date: Optional[str] = None
        self.persisted_date: Optional[str] = None
        self.triggered_move_ids: set = set()
        self.sl_count_today: int = 0
        self.last_side_sl_dt: Dict[str, Optional[datetime]] = {"CE": None, "PE": None}
        self.last_signal_dt: Optional[datetime] = None

        self.prev_day_hi: Optional[float] = None
        self.prev_day_lo: Optional[float] = None
        self.cur_day_hi: Optional[float] = None
        self.cur_day_lo: Optional[float] = None
        self.orb_hi: Optional[float] = None
        self.orb_lo: Optional[float] = None

    def load_persisted_state(self, state: Dict):
        """Restore daily deduplication and cooldown state from bot_state.json."""
        if not isinstance(state, dict):
            return
        saved_date = state.get("v77_cur_date") or state.get("v83_cur_date")
        if saved_date:
            self.persisted_date = saved_date
            self.cur_date = saved_date
            self.triggered_move_ids = set(
                state.get("v77_triggered_move_ids", state.get("v83_triggered_move_ids", []))
            )
            self.sl_count_today = int(
                state.get("v77_sl_count_today", state.get("v83_sl_count_today", 0))
            )
            last_sig = state.get("v77_last_signal_dt") or state.get("v83_last_signal_dt")
            if last_sig:
                try:
                    self.last_signal_dt = datetime.strptime(last_sig, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    self.last_signal_dt = None
            sl_map = state.get("v77_last_side_sl_dt", state.get("v83_last_side_sl_dt", {}))
            for side in ("CE", "PE"):
                val = sl_map.get(side)
                if val:
                    try:
                        self.last_side_sl_dt[side] = datetime.strptime(val, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        self.last_side_sl_dt[side] = None

    def export_persisted_state(self) -> Dict:
        """Export daily deduplication and cooldown state for bot_state.json."""
        return {
            "engine_version": self.VERSION,
            "v77_cur_date": self.persisted_date or self.cur_date,
            "v77_triggered_move_ids": sorted(list(self.triggered_move_ids)),
            "v77_sl_count_today": self.sl_count_today,
            "v77_last_signal_dt": (
                self.last_signal_dt.strftime("%Y-%m-%d %H:%M:%S")
                if self.last_signal_dt
                else None
            ),
            "v77_last_side_sl_dt": {
                side: (dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None)
                for side, dt in self.last_side_sl_dt.items()
            },
        }

    def update_session_levels(self, bar: Dict):
        date_str = bar["ts"][:10]
        end_dt = datetime.strptime(bar["ts"], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=5)
        t_str = end_dt.strftime("%H:%M")

        if self.cur_date != date_str:
            if self.cur_day_hi is not None and self.cur_day_lo is not None:
                self.prev_day_hi = self.cur_day_hi
                self.prev_day_lo = self.cur_day_lo
            self.cur_date = date_str
            # Only wipe daily cooldowns/locks if we truly rolled over past persisted_date
            if self.persisted_date is None or date_str > self.persisted_date:
                self.triggered_move_ids = set()
                self.sl_count_today = 0
                self.last_side_sl_dt = {"CE": None, "PE": None}
                self.last_signal_dt = None
                self.persisted_date = date_str
            self.cur_day_hi = bar["high"]
            self.cur_day_lo = bar["low"]
            self.orb_hi = None
            self.orb_lo = None
        else:
            self.cur_day_hi = max(self.cur_day_hi, bar["high"])
            self.cur_day_lo = min(self.cur_day_lo, bar["low"])

        if t_str <= "09:45":
            self.orb_hi = bar["high"] if self.orb_hi is None else max(self.orb_hi, bar["high"])
            self.orb_lo = bar["low"] if self.orb_lo is None else min(self.orb_lo, bar["low"])

    def record_sl_hit(self, side: str, hit_dt: datetime):
        self.sl_count_today += 1
        if side in self.last_side_sl_dt:
            self.last_side_sl_dt[side] = hit_dt

    def _build_augmented_zones(self, z_snap: Dict, atr: float) -> List[Dict]:
        zones = [
            z
            for z in z_snap.get("zones", [])
            if z["status"] == "confirmed" and z["strength"] >= 50.0
        ]
        pad = 0.12 * atr
        synthetic = []
        if self.prev_day_hi is not None:
            synthetic.append({
                "id": f"PDH-{round(self.prev_day_hi, 1)}",
                "price_low": self.prev_day_hi - pad,
                "price_high": self.prev_day_hi + pad,
                "mid": self.prev_day_hi,
                "strength": 78.0,
                "status": "confirmed",
                "tier": "major",
                "flip_state": "intact",
                "last_event": {},
            })
        if self.prev_day_lo is not None:
            synthetic.append({
                "id": f"PDL-{round(self.prev_day_lo, 1)}",
                "price_low": self.prev_day_lo - pad,
                "price_high": self.prev_day_lo + pad,
                "mid": self.prev_day_lo,
                "strength": 78.0,
                "status": "confirmed",
                "tier": "major",
                "flip_state": "intact",
                "last_event": {},
            })
        if self.orb_hi is not None and self.orb_lo is not None:
            synthetic.append({
                "id": f"ORH-{round(self.orb_hi, 1)}",
                "price_low": self.orb_hi - pad,
                "price_high": self.orb_hi + pad,
                "mid": self.orb_hi,
                "strength": 66.0,
                "status": "confirmed",
                "tier": "intraday",
                "flip_state": "intact",
                "last_event": {},
            })
            synthetic.append({
                "id": f"ORL-{round(self.orb_lo, 1)}",
                "price_low": self.orb_lo - pad,
                "price_high": self.orb_lo + pad,
                "mid": self.orb_lo,
                "strength": 66.0,
                "status": "confirmed",
                "tier": "intraday",
                "flip_state": "intact",
                "last_event": {},
            })

        for sz in synthetic:
            if not any(abs(ez["mid"] - sz["mid"]) <= 0.35 * atr for ez in zones):
                zones.append(sz)
        return zones

    def _find_major_room(self, side: str, entry: float, zones: List[Dict], targets: List[Dict]) -> float:
        if side == "CE":
            above = [
                z["price_low"]
                for z in zones
                if z.get("tier") == "major" and z["strength"] >= 75 and z["price_low"] > entry + 8.0
            ]
            above += [t["mid"] for t in targets if t.get("tier") == "major" and t["mid"] > entry + 8.0]
            return (min(above) - entry) if above else 999.0
        else:
            below = [
                z["price_high"]
                for z in zones
                if z.get("tier") == "major" and z["strength"] >= 75 and z["price_high"] < entry - 8.0
            ]
            below += [t["mid"] for t in targets if t.get("tier") == "major" and t["mid"] < entry - 8.0]
            return (entry - max(below)) if below else 999.0

    def evaluate(
        self,
        bar: Dict,
        recent_bars: List[Dict],
        z_snap: Dict,
        r_snap: Dict,
        fut_vwap_bull: Optional[bool] = None,
        rel_vol: float = 1.0,
        oc_score_adj: float = 0.0,
    ) -> Dict:
        date_str = bar["ts"][:10]
        end_dt = datetime.strptime(bar["ts"], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=5)
        t_str = end_dt.strftime("%H:%M")
        day_dt = datetime.strptime(date_str, "%Y-%m-%d")
        is_expiry = (day_dt.weekday() == 1)
        cutoff_time = "14:15" if is_expiry else "14:45"

        if self.sl_count_today >= 2:
            return {"status": "NO_TRADE", "reason": "Daily 2-SL shield active", "score": 0}
        if t_str < "09:40" or t_str > cutoff_time:
            return {"status": "NO_TRADE", "reason": f"Outside active window ({t_str})", "score": 0}
        if self.last_signal_dt is not None and (end_dt - self.last_signal_dt).total_seconds() < 1200:
            return {"status": "NO_TRADE", "reason": "Min 20m spacing cooldown", "score": 0}
        base_min = self.expiry_score_threshold if is_expiry else self.score_threshold
        min_score = (base_min + 3.0) if t_str < "11:30" else base_min

        c, o, h, l = bar["close"], bar["open"], bar["high"], bar["low"]
        rng = max(0.05, h - l)
        body_ratio = abs(c - o) / rng
        upper_wick_r = (h - max(o, c)) / rng
        lower_wick_r = (min(o, c) - l) / rng
        close_loc_bull = (c - l) / rng
        close_loc_bear = (h - c) / rng
        atr = max(10.0, z_snap["atr5"])

        zones = self._build_augmented_zones(z_snap, atr)
        targets = z_snap.get("target_candidates", [])
        trend_state = r_snap["trend_state"]
        vol_state = r_snap["vol_state"]
        m15_dir = r_snap["m15_dir"]
        struct_bias = r_snap["structure"]
        rsi = r_snap["rsi14"]
        adx = r_snap["adx14"]
        adx_rising = r_snap["adx_rising"]
        ema9 = r_snap["ema9_5m"]
        ema21 = r_snap["ema21_5m"]

        prev_b = recent_bars[-2] if len(recent_bars) >= 2 else None
        prev_c = prev_b["close"] if prev_b else o
        prev_h = prev_b["high"] if prev_b else h
        prev_l = prev_b["low"] if prev_b else l
        tau = 0.20 * atr

        candidates = []
        for z in zones:
            zlo, zhi = z["price_low"], z["price_high"]
            fstate = z.get("flip_state", "intact")
            last_ev = (z.get("last_event") or {}).get("type", "")

            # SETUP 2: LIQUIDITY SWEEP / FAKEOUT RECLAIM
            is_1bar_sweep_dn = ((h - zhi) >= 0.16 * atr and c <= zhi and upper_wick_r >= 0.38 and c < o)
            is_2bar_reclaim_dn = (prev_b is not None and prev_c > zhi and c <= zhi and c < o and body_ratio >= 0.42)
            is_ev_reclaim_dn = (last_ev == "failed_break_reclaim" and c < zlo and c < o)
            if is_1bar_sweep_dn or is_2bar_reclaim_dn or is_ev_reclaim_dn:
                candle_q = 20 if (is_2bar_reclaim_dn or is_ev_reclaim_dn) else 18
                sl_px = max(h, prev_h, zhi) + 0.18 * atr
                candidates.append(("PE", "2_SWEEP_RECLAIM", z, candle_q, sl_px))

            is_1bar_sweep_up = ((zlo - l) >= 0.16 * atr and c >= zlo and lower_wick_r >= 0.38 and c > o)
            is_2bar_reclaim_up = (prev_b is not None and prev_c < zlo and c >= zlo and c > o and body_ratio >= 0.42)
            is_ev_reclaim_up = (last_ev == "failed_break_reclaim" and c > zhi and c > o)
            if is_1bar_sweep_up or is_2bar_reclaim_up or is_ev_reclaim_up:
                candle_q = 20 if (is_2bar_reclaim_up or is_ev_reclaim_up) else 18
                sl_px = min(l, prev_l, zlo) - 0.18 * atr
                candidates.append(("CE", "2_SWEEP_RECLAIM", z, candle_q, sl_px))

            # SETUP 3: ZONE FLIP / BREAKOUT RETEST HOLD
            if z["strength"] >= 52.0 and fstate in ("broken", "retest_pending", "flipped"):
                if z.get("break_dir") == "UP" and l <= zhi + tau and c > zhi and c > o and close_loc_bull >= 0.58:
                    if m15_dir == "BULL":
                        candidates.append(("CE", "3_FLIP_RETEST", z, 19, min(l, zlo) - 0.18 * atr))
                elif z.get("break_dir") == "DOWN" and h >= zlo - tau and c < zlo and c < o and close_loc_bear >= 0.58:
                    if m15_dir == "BEAR":
                        candidates.append(("PE", "3_FLIP_RETEST", z, 19, max(h, zhi) + 0.18 * atr))

        best_signal = None
        for side, setup, z, candle_q, sl_px in candidates:
            move_id = f"{z['id']}|{side}|{date_str}"
            if move_id in self.triggered_move_ids:
                continue

            if self.last_side_sl_dt[side] is not None:
                if (end_dt - self.last_side_sl_dt[side]).total_seconds() < 1800:
                    continue

            raw_sl_dist = abs(c - sl_px)
            if raw_sl_dist > self.max_sl_pts:
                continue
            sl_dist = max(self.min_sl_pts, round(raw_sl_dist, 2))

            room_pts = self._find_major_room(side, c, zones, targets)
            if room_pts < 0.85 * sl_dist:
                continue

            lvl_score = min(24.0, round((z["strength"] / 100.0) * 24.0, 1))
            struct_align = 8.0
            if (side == "CE" and m15_dir == "BULL") or (side == "PE" and m15_dir == "BEAR"):
                struct_align += 5.0
            if (side == "CE" and struct_bias == "BULLISH") or (side == "PE" and struct_bias == "BEARISH"):
                struct_align += 5.0

            primary = lvl_score + candle_q + struct_align

            supp = 0.0
            if side == "CE":
                supp += 4.0 if ema9 > ema21 else -2.0
                if fut_vwap_bull is True:
                    supp += 5.0
                elif fut_vwap_bull is False:
                    supp -= 2.0
                if 50 <= rsi <= 75:
                    supp += 3.0
            else:
                supp += 4.0 if ema9 < ema21 else -2.0
                if fut_vwap_bull is False:
                    supp += 5.0
                elif fut_vwap_bull is True:
                    supp -= 2.0
                if 25 <= rsi <= 50:
                    supp += 3.0

            if rel_vol >= 1.05:
                supp += 4.0
            if adx >= 18 and adx_rising:
                supp += 3.0
            supp += max(-4.0, min(6.0, oc_score_adj))

            if setup == "2_SWEEP_RECLAIM":
                reg_fit = 6.0 if trend_state == "RANGE" else (2.0 if trend_state == "TREND_WEAK" else -2.0)
            else:
                reg_fit = 6.0 if trend_state != "RANGE" else -2.0
            if vol_state == "LOW":
                reg_fit -= 3.0

            total_score = round(max(0.0, min(100.0, primary + supp + reg_fit)), 1)
            if total_score < min_score:
                continue

            t1_dist = round(min(sl_dist * 1.45, max(sl_dist * 1.15, room_pts * 0.85)), 2)
            t2_dist = round(sl_dist * 2.40, 2)
            t2_ok = room_pts >= (t2_dist * 0.85)
            if not t2_ok:
                sl_dist = min(28.0, round(t1_dist / 2.0, 2))
            else:
                sl_dist = min(28.0, sl_dist)
            max_chase = round(c + (0.35 * atr if side == "CE" else -0.35 * atr), 2)

            if side == "CE":
                sl, t1, t2 = round(c - sl_dist, 2), round(c + t1_dist, 2), round(c + t2_dist, 2)
            else:
                sl, t1, t2 = round(c + sl_dist, 2), round(c - t1_dist, 2), round(c - t2_dist, 2)

            est_delta = 0.65 if is_expiry else 0.58
            est_opt_sl = max(8.0, round(sl_dist * est_delta, 1))
            rec_lots = max(1, int(self.max_risk_inr // (est_opt_sl * self.lot_size)))

            cand_dict = {
                "status": "SIGNAL",
                "version": self.VERSION,
                "time": t_str,
                "side": side,
                "setup": setup,
                "zone_id": z["id"],
                "zone_mid": z["mid"],
                "move_id": move_id,
                "score": total_score,
                "entry": c,
                "max_chase": max_chase,
                "sl": sl,
                "sl_dist": sl_dist,
                "t1": t1,
                "t2": t2,
                "t2_ok": t2_ok,
                "active_stage": 2 if t2_ok else 1,
                "room_pts": round(room_pts, 1),
                "valid_until_sec": 150,
                "rec_lots": rec_lots,
                "est_opt_sl": est_opt_sl,
                "is_expiry": is_expiry,
                "regime": f"{trend_state}/{vol_state}",
                "atr5": round(atr, 2),
                "m15_dir": m15_dir,
                "structure": struct_bias,
            }
            if best_signal is None or total_score > best_signal["score"]:
                best_signal = cand_dict

        if best_signal is not None:
            self.triggered_move_ids.add(best_signal["move_id"])
            self.last_signal_dt = end_dt
            return best_signal

        return {
            "status": "NO_TRADE",
            "version": self.VERSION,
            "reason": f"No setup >= {min_score} (Regime: {trend_state}/{vol_state}, m15: {m15_dir})",
            "score": 0,
        }