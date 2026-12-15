from typing import List, Dict, Optional


class MarketRegimeEngine:
    def __init__(self, er_window: int = 24, adx_period: int = 14):
        self.er_window = er_window
        self.adx_period = adx_period
        self.bars_5m: List[Dict] = []
        self.atr_5m: List[float] = []
        self.ema9_5m: List[float] = []
        self.ema21_5m: List[float] = []
        self.rsi14_5m: List[float] = []
        self.adx14_5m: List[float] = []

        # Internal Wilder smoothing states for ADX & RSI
        self._avg_gain = 0.0
        self._avg_loss = 0.0
        self._tr_smooth = 0.0
        self._pdm_smooth = 0.0
        self._mdm_smooth = 0.0
        self._dx_hist: List[float] = []

        # 15m trend tracking
        self.session_bars: List[Dict] = []
        self.cur_session: Optional[str] = None
        self.closes_15m: List[float] = []
        self.ema9_15m: List[float] = []
        self.ema21_15m: List[float] = []

        # Time-of-day ATR history for volatility regime
        self.tod_atr_hist: Dict[str, List[float]] = {}

        # Simple swing tracking for BOS / CHoCH
        self.swing_highs: List[float] = []
        self.swing_lows: List[float] = []
        self.structure_bias: str = "NEUTRAL"  # BULLISH | BEARISH | NEUTRAL

    def _update_indicators(self, bar: Dict, atr5: float):
        c, h, l = bar["close"], bar["high"], bar["low"]
        n = len(self.bars_5m)

        # EMA 9 & 21 on 5m
        if n == 0:
            self.ema9_5m.append(c)
            self.ema21_5m.append(c)
            self.rsi14_5m.append(50.0)
            self.adx14_5m.append(20.0)
            return

        k9, k21 = 2.0 / 10.0, 2.0 / 22.0
        self.ema9_5m.append(c * k9 + self.ema9_5m[-1] * (1.0 - k9))
        self.ema21_5m.append(c * k21 + self.ema21_5m[-1] * (1.0 - k21))

        # RSI 14 (Wilder)
        prev_c = self.bars_5m[-1]["close"]
        diff = c - prev_c
        gain = max(diff, 0.0)
        loss = max(-diff, 0.0)
        p = 14
        if n <= p:
            self._avg_gain = ((self._avg_gain * (n - 1)) + gain) / n
            self._avg_loss = ((self._avg_loss * (n - 1)) + loss) / n
        else:
            self._avg_gain = (self._avg_gain * (p - 1) + gain) / p
            self._avg_loss = (self._avg_loss * (p - 1) + loss) / p
        rs = (self._avg_gain / self._avg_loss) if self._avg_loss > 1e-9 else 100.0
        self.rsi14_5m.append(round(100.0 - (100.0 / (1.0 + rs)), 2))

        # ADX 14 (Wilder)
        prev_h = self.bars_5m[-1]["high"]
        prev_l = self.bars_5m[-1]["low"]
        up_move = h - prev_h
        dn_move = prev_l - l
        pdm = up_move if (up_move > dn_move and up_move > 0) else 0.0
        mdm = dn_move if (dn_move > up_move and dn_move > 0) else 0.0
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))

        if n <= p:
            self._tr_smooth += tr
            self._pdm_smooth += pdm
            self._mdm_smooth += mdm
            self.adx14_5m.append(20.0)
        else:
            self._tr_smooth = self._tr_smooth - (self._tr_smooth / p) + tr
            self._pdm_smooth = self._pdm_smooth - (self._pdm_smooth / p) + pdm
            self._mdm_smooth = self._mdm_smooth - (self._mdm_smooth / p) + mdm
            pdi = 100.0 * self._pdm_smooth / max(1e-9, self._tr_smooth)
            mdi = 100.0 * self._mdm_smooth / max(1e-9, self._tr_smooth)
            dx = 100.0 * abs(pdi - mdi) / max(1e-9, pdi + mdi)
            self._dx_hist.append(dx)
            if len(self._dx_hist) < p:
                adx_val = sum(self._dx_hist) / len(self._dx_hist)
            elif len(self._dx_hist) == p:
                adx_val = sum(self._dx_hist) / p
            else:
                adx_val = (self.adx14_5m[-1] * (p - 1) + dx) / p
            self.adx14_5m.append(round(adx_val, 2))

    def _update_15m_bias(self, bar: Dict):
        # Completed 15m bar check (5m open minute % 15 == 10)
        minute = int(bar["ts"][14:16])
        if minute % 15 == 10 and len(self.session_bars) >= 3:
            b1, b3 = self.session_bars[-3], self.session_bars[-1]
            if b1["ts"][:10] == b3["ts"][:10]:
                c15 = b3["close"]
                self.closes_15m.append(c15)
                if len(self.closes_15m) == 1:
                    self.ema9_15m.append(c15)
                    self.ema21_15m.append(c15)
                else:
                    self.ema9_15m.append(c15 * (2.0 / 10.0) + self.ema9_15m[-1] * (8.0 / 10.0))
                    self.ema21_15m.append(c15 * (2.0 / 22.0) + self.ema21_15m[-1] * (20.0 / 22.0))

    def _update_swings_and_bos(self) -> Dict:
        n = len(self.bars_5m)
        bos_flag = "NONE"
        choch_flag = "NONE"
        c = self.bars_5m[-1]["close"]

        # Confirm 2-bar fractal swing at n-3 (zero look-ahead)
        if n >= 5 and self.bars_5m[n - 3]["ts"][:10] == self.bars_5m[-1]["ts"][:10]:
            p = n - 3
            pb = self.bars_5m[p]
            if pb["high"] > max(self.bars_5m[p - 2]["high"], self.bars_5m[p - 1]["high"]) and pb["high"] >= max(
                self.bars_5m[p + 1]["high"], self.bars_5m[p + 2]["high"]
            ):
                self.swing_highs.append(pb["high"])
                self.swing_highs = self.swing_highs[-4:]
            if pb["low"] < min(self.bars_5m[p - 2]["low"], self.bars_5m[p - 1]["low"]) and pb["low"] <= min(
                self.bars_5m[p + 1]["low"], self.bars_5m[p + 2]["low"]
            ):
                self.swing_lows.append(pb["low"])
                self.swing_lows = self.swing_lows[-4:]

        if len(self.swing_highs) >= 2 and len(self.swing_lows) >= 2:
            if self.swing_highs[-1] > self.swing_highs[-2] and self.swing_lows[-1] > self.swing_lows[-2]:
                self.structure_bias = "BULLISH"
            elif self.swing_highs[-1] < self.swing_highs[-2] and self.swing_lows[-1] < self.swing_lows[-2]:
                self.structure_bias = "BEARISH"

        if self.swing_highs and c > self.swing_highs[-1]:
            if self.structure_bias == "BEARISH":
                choch_flag = "CHOCH_BULLISH"
                self.structure_bias = "BULLISH"
            else:
                bos_flag = "BOS_BULLISH"
                self.structure_bias = "BULLISH"
        elif self.swing_lows and c < self.swing_lows[-1]:
            if self.structure_bias == "BULLISH":
                choch_flag = "CHOCH_BEARISH"
                self.structure_bias = "BEARISH"
            else:
                bos_flag = "BOS_BEARISH"
                self.structure_bias = "BEARISH"

        return {
            "structure": self.structure_bias,
            "bos": bos_flag,
            "choch": choch_flag,
            "last_swing_high": self.swing_highs[-1] if self.swing_highs else None,
            "last_swing_low": self.swing_lows[-1] if self.swing_lows else None,
        }

    def update(self, bar: Dict, atr5: float) -> Dict:
        sess = bar["ts"][:10]
        if self.cur_session != sess:
            self.cur_session = sess
            self.session_bars = []

        self._update_indicators(bar, atr5)
        self.bars_5m.append(bar)
        self.atr_5m.append(atr5)
        self.session_bars.append(bar)
        self._update_15m_bias(bar)

        struct_info = self._update_swings_and_bos()

        # Efficiency Ratio (ER) over last er_window bars
        w = min(self.er_window, len(self.bars_5m) - 1)
        if w >= 4:
            net_move = abs(self.bars_5m[-1]["close"] - self.bars_5m[-1 - w]["close"])
            sum_moves = sum(
                abs(self.bars_5m[-k]["close"] - self.bars_5m[-k - 1]["close"]) for k in range(1, w + 1)
            )
            er = round(net_move / max(1e-6, sum_moves), 3)
        else:
            er = 0.25

        # 15m trend bias & slope
        if len(self.ema9_15m) >= 2:
            m15_dir = "BULL" if self.ema9_15m[-1] > self.ema21_15m[-1] else "BEAR"
            m15_slope = round(self.ema9_15m[-1] - self.ema9_15m[-2], 2)
        elif len(self.ema9_15m) == 1:
            m15_dir = "BULL" if self.bars_5m[-1]["close"] >= self.ema9_15m[-1] else "BEAR"
            m15_slope = 0.0
        else:
            m15_dir = "FLAT"
            m15_slope = 0.0

        adx = self.adx14_5m[-1]
        adx_rising = (len(self.adx14_5m) >= 2 and self.adx14_5m[-1] > self.adx14_5m[-2])

        # Axis 1: Trend State (TREND_STRONG | TREND_WEAK | RANGE)
        if er >= 0.34 and adx >= 21:
            trend_state = "TREND_STRONG"
        elif er >= 0.22 or adx >= 18:
            trend_state = "TREND_WEAK"
        else:
            trend_state = "RANGE"

        # Axis 2: Volatility State (LOW | NORMAL | HIGH) vs time-of-day median
        hhmm = bar["ts"][11:16]
        hist = self.tod_atr_hist.get(hhmm, [])
        if len(hist) >= 3:
            s_hist = sorted(hist[-20:])
            med_atr = s_hist[len(s_hist) // 2]
            vol_ratio = atr5 / max(5.0, med_atr)
        else:
            vol_ratio = 1.0
        self.tod_atr_hist.setdefault(hhmm, []).append(atr5)

        if vol_ratio >= 1.25:
            vol_state = "HIGH"
        elif vol_ratio <= 0.78:
            vol_state = "LOW"
        else:
            vol_state = "NORMAL"

        # Exhaustion flag (3+ strong same-direction candles + extreme RSI)
        exhaustion = "NONE"
        if len(self.bars_5m) >= 3:
            last3 = self.bars_5m[-3:]
            if all(x["close"] > x["open"] for x in last3) and self.rsi14_5m[-1] >= 76:
                exhaustion = "BULL_EXHAUSTED"
            elif all(x["close"] < x["open"] for x in last3) and self.rsi14_5m[-1] <= 24:
                exhaustion = "BEAR_EXHAUSTED"

        return {
            "trend_state": trend_state,
            "vol_state": vol_state,
            "efficiency_ratio": er,
            "m15_dir": m15_dir,
            "m15_slope": m15_slope,
            "ema9_5m": round(self.ema9_5m[-1], 2),
            "ema21_5m": round(self.ema21_5m[-1], 2),
            "rsi14": self.rsi14_5m[-1],
            "adx14": adx,
            "adx_rising": adx_rising,
            "exhaustion": exhaustion,
            **struct_info,
        }