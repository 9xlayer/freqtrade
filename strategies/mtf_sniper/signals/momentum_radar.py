"""Stage-1 high-recall momentum candidate radar for live/deterministic entry scanning."""

from __future__ import annotations

from math import isfinite

import numpy as np
import pandas as pd
from pandas import DataFrame

from strategies.mtf_sniper.core.watch_text import WATCH_TEXT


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


def _display_price(price: float) -> str:
    return f"{price:,.8f}".rstrip("0").rstrip(".").translate(str.maketrans(",.", ".,"))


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
        surge_ready = bearish and surge_volume and surge_range
        breakout_ready = broke_floor and breakout_volume
        cooldown_remaining = 0
        if surge_ready or breakout_ready:
            triggers = cls.find_candidates(df, cooldown_bars, directional_cooldown=True)
            last_short = next(
                (i for i, event in reversed(triggers) if event.endswith("_SHORT")), -1
            )
            elapsed = len(df) - 1 - last_short
            if last_short < 0 or not 0 < elapsed < cooldown_bars:
                return []
            cooldown_remaining = cooldown_bars - elapsed

        reasons = []
        close_text = _display_price(candle["close"])
        volume_text = f"{volume:.2f}".replace(".", ",")
        floor_text = _display_price(floor)
        if surge_ready or (not cooldown_remaining and bearish and surge_volume != surge_range):
            range_text = f"{candle_range:.2f}".replace(".", ",")
            volume_mark = "✅" if surge_volume else "❌"
            range_mark = "✅" if surge_range else "❌"
            reasons.extend(
                [
                    WATCH_TEXT["surge"],
                    WATCH_TEXT["bearish"],
                    WATCH_TEXT["surge_volume"].format(
                        volume_mark, volume_text, str(_SURGE_MIN_VOLUME).replace(".", ",")
                    ),
                    WATCH_TEXT["surge_range"].format(
                        range_mark, range_text, str(_SURGE_MIN_RANGE).replace(".", ",")
                    ),
                ]
            )
        min_volume = str(_BREAKOUT_MIN_VOLUME).replace(".", ",")
        if breakout_ready or (not cooldown_remaining and broke_floor):
            reasons.extend(
                [
                    WATCH_TEXT["breakout"],
                    WATCH_TEXT["floor_broken"].format(close_text, floor_text),
                    WATCH_TEXT["volume_ready" if breakout_ready else "volume_missing"].format(
                        volume_text, min_volume
                    ),
                ]
            )
        elif not cooldown_remaining and candle["low"] <= floor and breakout_volume:
            reasons.extend(
                [
                    WATCH_TEXT["breakout"],
                    WATCH_TEXT["floor_touched"].format(floor_text),
                    WATCH_TEXT["volume_ready"].format(volume_text, min_volume),
                ]
            )
        if cooldown_remaining:
            reasons.append(WATCH_TEXT["radar_wait"].format(cooldown_remaining))
        return reasons
