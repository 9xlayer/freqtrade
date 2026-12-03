"""Stage-1 high-recall momentum candidate radar for live/deterministic entry scanning."""

from __future__ import annotations

from math import isfinite

import numpy as np
import pandas as pd
from pandas import DataFrame


_SCAN_START = 100
_BREAKOUT_BARS = 96
_SURGE_MIN_VOLUME = 4.0
_SURGE_MIN_RANGE = 2.2
_BREAKOUT_MIN_VOLUME = 2.5


def _momentum_inputs(df: DataFrame) -> tuple[pd.Series, pd.Series, pd.Series]:
    vol_sma = df["volume"].rolling(20, min_periods=1).mean().replace(0, np.nan)
    vol_ratio = (df["volume"] / vol_sma).fillna(0.0)
    atr_safe = df["atr"].replace(0, np.nan) if "atr" in df else pd.Series(np.nan, index=df.index)
    range_ratio = ((df["high"] - df["low"]) / atr_safe).fillna(0.0)
    prior_low = df["low"].rolling(_BREAKOUT_BARS).min().shift(1)
    return vol_ratio, range_ratio, prior_low


class MomentumRadar:
    """
    Stage 1: High-Recall Momentum Candidate Radar.

    Runs locally (<1ms) and triggers on volume surge or 24h range breakout impulses.
    """

    @staticmethod
    def _scan_directional_cooldown(
        length: int,
        cooldown_bars: int,
        surge_short: np.ndarray,
        breakout_short: np.ndarray,
        surge_long: np.ndarray,
        breakout_long: np.ndarray,
    ) -> list[tuple[int, str]]:
        candidates: list[tuple[int, str]] = []
        last_short_idx = -100
        last_long_idx = -100
        for i in range(_SCAN_START, length):
            if (i - last_short_idx) >= cooldown_bars:
                if surge_short[i]:
                    candidates.append((i, "MEGA_SURGE_SHORT"))
                    last_short_idx = i
                elif breakout_short[i]:
                    candidates.append((i, "BREAKOUT_24H_SHORT"))
                    last_short_idx = i

            if (i - last_long_idx) >= cooldown_bars:
                if surge_long[i]:
                    candidates.append((i, "MEGA_SURGE_LONG"))
                    last_long_idx = i
                elif breakout_long[i]:
                    candidates.append((i, "BREAKOUT_24H_LONG"))
                    last_long_idx = i
        return candidates

    @staticmethod
    def _scan_shared_cooldown(
        length: int,
        cooldown_bars: int,
        surge_short: np.ndarray,
        breakout_short: np.ndarray,
        surge_long: np.ndarray,
        breakout_long: np.ndarray,
    ) -> list[tuple[int, str]]:
        candidates: list[tuple[int, str]] = []
        last_idx = -100
        for i in range(_SCAN_START, length):
            if (i - last_idx) < cooldown_bars:
                continue
            if surge_short[i]:
                candidates.append((i, "MEGA_SURGE_SHORT"))
                last_idx = i
            elif surge_long[i]:
                candidates.append((i, "MEGA_SURGE_LONG"))
                last_idx = i
            elif breakout_short[i]:
                candidates.append((i, "BREAKOUT_24H_SHORT"))
                last_idx = i
            elif breakout_long[i]:
                candidates.append((i, "BREAKOUT_24H_LONG"))
                last_idx = i
        return candidates

    @classmethod
    def find_candidates(
        cls,
        df: DataFrame,
        cooldown_bars: int = 12,
        directional_cooldown: bool = False,
    ) -> list[tuple[int, str]]:
        """
        Scan dataframe for significant momentum impulses:
        - 12 bars cooldown (3 hours) between candidate triggers.
        - Volume surge (>= 4.0x) with wide range (>= 2.2x ATR).
        - Or 24h range breakout (96 bars) with volume >= 2.5x.
        - Zero-division protection, NaN/Inf checks.
        """
        if df is None or len(df) < _SCAN_START:
            return []

        vol_ratio, range_ratio, prior_low = _momentum_inputs(df)

        surge_short = (
            (
                (df["close"] < df["open"])
                & (vol_ratio >= _SURGE_MIN_VOLUME)
                & (range_ratio >= _SURGE_MIN_RANGE)
            )
            .fillna(False)
            .to_numpy(dtype=bool, copy=False)
        )
        surge_long = (
            (
                (df["close"] > df["open"])
                & (vol_ratio >= _SURGE_MIN_VOLUME)
                & (range_ratio >= _SURGE_MIN_RANGE)
            )
            .fillna(False)
            .to_numpy(dtype=bool, copy=False)
        )

        prior_high = df["high"].rolling(_BREAKOUT_BARS).max().shift(1)
        breakout_short = (
            ((df["close"] < prior_low) & (vol_ratio >= _BREAKOUT_MIN_VOLUME))
            .fillna(False)
            .to_numpy(dtype=bool, copy=False)
        )
        breakout_long = (
            ((df["close"] > prior_high) & (vol_ratio >= _BREAKOUT_MIN_VOLUME))
            .fillna(False)
            .to_numpy(dtype=bool, copy=False)
        )

        if directional_cooldown:
            return cls._scan_directional_cooldown(
                len(df), cooldown_bars, surge_short, breakout_short, surge_long, breakout_long
            )
        return cls._scan_shared_cooldown(
            len(df), cooldown_bars, surge_short, breakout_short, surge_long, breakout_long
        )

    @classmethod
    def short_watch_reasons(cls, df: DataFrame, cooldown_bars: int) -> list[str]:
        """Explain an unfinished short setup or a complete impulse blocked by cooldown."""
        if len(df) <= _SCAN_START or not {"open", "high", "low", "close", "atr", "volume"} <= set(
            df
        ):
            return []
        candle = df.iloc[-1]
        vol_ratio, range_ratio, prior_low = _momentum_inputs(df.iloc[-(_BREAKOUT_BARS + 1) :])
        volume, candle_range, floor = vol_ratio.iat[-1], range_ratio.iat[-1], prior_low.iat[-1]
        if (
            not all(
                isfinite(value)
                for value in (
                    volume,
                    candle_range,
                    floor,
                    candle["open"],
                    candle["close"],
                    candle["low"],
                    candle["atr"],
                )
            )
            or candle["atr"] <= 0
        ):
            return []
        bearish = candle["close"] < candle["open"]
        surge_volume = volume >= _SURGE_MIN_VOLUME
        surge_range = candle_range >= _SURGE_MIN_RANGE
        broke_floor = candle["close"] < floor
        breakout_volume = volume >= _BREAKOUT_MIN_VOLUME
        if (bearish and surge_volume and surge_range) or (broke_floor and breakout_volume):
            triggers = cls.find_candidates(df, cooldown_bars, directional_cooldown=True)
            last_short = next(
                (i for i, event in reversed(triggers) if event.endswith("_SHORT")), -1
            )
            elapsed = len(df) - 1 - last_short
            if last_short >= 0 and 0 < elapsed < cooldown_bars:
                return [f"Radar short cooldown: {cooldown_bars - elapsed} bars remaining"]
            return []

        reasons = []
        if bearish and surge_volume != surge_range:
            if not surge_volume:
                reasons.append(f"Volume surge: {volume:.2f}x volume, needs {_SURGE_MIN_VOLUME:g}x")
            else:
                reasons.append(
                    f"Volume surge: {candle_range:.2f}x ATR, needs {_SURGE_MIN_RANGE:g}x"
                )
        if broke_floor:
            reasons.append(f"24h breakout: {volume:.2f}x volume, needs {_BREAKOUT_MIN_VOLUME:g}x")
        elif candle["low"] <= floor and breakout_volume:
            reasons.append(f"24h breakout: needs a close below {floor:g}")
        return reasons
