"""Notify users about strategy entry outcomes through Freqtrade's message queue."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any

from cachetools import TTLCache
from pandas import DataFrame

from freqtrade.data.dataprovider import DataProvider
from freqtrade.enums import RunMode
from freqtrade.persistence import Order, Trade
from freqtrade.util.datetime_helpers import dt_now
from strategies.mtf_sniper.core.contracts import RiskAuthorization


if TYPE_CHECKING:
    from strategies.mtf_sniper.execution.entry_pipeline import EntryPipelineResult


_PAIRS = frozenset({"BTC/USDT:USDT", "ETH/USDT:USDT"})
_TRADE_MODES = (RunMode.DRY_RUN, RunMode.LIVE)
_CANDLE_DURATION = timedelta(minutes=15)
_MARKDOWN = str.maketrans({"_": " ", "*": "", "`": "", "[": "(", "]": ")"})


def _display(value: object) -> str:
    return " ".join(str(value).translate(_MARKDOWN).split())[:220]


def _mode(dp: DataProvider) -> str:
    return "Dry run" if dp.runmode == RunMode.DRY_RUN else "Live"


class SignalAlerts:
    def __init__(self) -> None:
        self._sent: TTLCache[tuple[Any, ...], bool] = TTLCache(maxsize=512, ttl=86400)

    def _send(self, dp: DataProvider, key: tuple[Any, ...], message: str) -> None:
        if key not in self._sent:
            dp.send_msg(message)
            self._sent[key] = True

    def _reject(
        self,
        dp: DataProvider,
        pair: str,
        side: str,
        setup: str,
        at: datetime,
        stage: str,
        reasons: Sequence[str],
        policy_score: float | None,
        jev_score: float | None = None,
    ) -> None:
        timestamp = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        key = ("reject", pair, side, setup, stage, int(at.timestamp()) // 900)
        detail = "\n".join(f"• {_display(reason)}" for reason in dict.fromkeys(reasons))
        score = f"{policy_score:.2f}/1" if policy_score is not None else "unavailable"
        jev = f" | JEV confidence {jev_score:.2f}/1" if jev_score is not None else ""
        self._send(
            dp,
            key,
            f"{_mode(dp)} | Entry rejected | {pair} {side.upper()}\n"
            f"{_display(setup) or 'Entry signal'} | {_display(stage)} | {timestamp}\n"
            f"Policy score {score}{jev}\n{detail or 'Reason unavailable'}",
        )

    def candle_rejections(
        self, dp: DataProvider | None, pair: str, frame: DataFrame, result: EntryPipelineResult
    ) -> None:
        if dp is None or dp.runmode not in _TRADE_MODES or pair not in _PAIRS:
            return
        if frame.empty or "date" not in frame:
            return
        latest = len(frame) - 1
        candle = frame.iloc[-1]
        opened_at = candle["date"]
        if not isinstance(opened_at, datetime) or opened_at.tzinfo is None:
            return
        closed_at = opened_at + _CANDLE_DURATION
        if not timedelta(0) <= dt_now() - closed_at < _CANDLE_DURATION:
            return

        for rejection in result.rejected:
            if rejection.get("candle_index") == latest and "policy_score" in rejection:
                self._reject(
                    dp,
                    pair,
                    rejection["side"],
                    rejection["setup"] or "",
                    closed_at,
                    "Policy",
                    rejection["reasons"],
                    rejection["policy_score"],
                )

        for candidate, policy in result.accepted:
            if candidate.candle_index != latest:
                continue
            side = candidate.side.value
            if candle[f"enter_{side}"]:
                continue
            conflicting = (
                not result.enter_short.iat[latest] and not result.enter_long.iat[latest]
            ) or (
                result.enter_short.iat[latest]
                and result.enter_long.iat[latest]
                and not candle["enter_short"]
                and not candle["enter_long"]
            )
            reason = "Conflicting long and short signals" if conflicting else "Entry cooldown"
            self._reject(
                dp,
                pair,
                side,
                str(policy.metadata.get("entry_tag") or ""),
                closed_at,
                "Signal filter",
                [reason],
                policy.score,
            )

    def authorization_rejected(
        self,
        dp: DataProvider | None,
        pair: str,
        side: str,
        setup: str,
        at: datetime,
        authorization: RiskAuthorization,
        candidate: Mapping[str, Any],
        jev: Mapping[str, Any],
    ) -> None:
        if dp is None or dp.runmode not in _TRADE_MODES or pair not in _PAIRS:
            return
        veto = (
            jev.get("approved") is False
            or "AI_VETO_LOW_CONFIDENCE" in authorization.rejection_reasons
        )
        stage = "JEV" if veto else f"Risk {authorization.stage_rejected}".strip()
        reasons = list(authorization.rejection_reasons)
        if veto and jev.get("ai_reasons"):
            reasons = [str(reason) for reason in jev["ai_reasons"]][:8]
        confidence = jev.get("ai_confidence") if veto and jev.get("ai_score_available") else None
        self._reject(
            dp, pair, side, setup, at, stage, reasons, candidate.get("policy_score"), confidence
        )

    def entry_filled(self, dp: DataProvider | None, pair: str, trade: Trade, order: Order) -> None:
        if dp is None or dp.runmode not in _TRADE_MODES or pair not in _PAIRS:
            return
        if (
            order.ft_order_side != trade.entry_side
            or order.ft_is_open
            or not (isfinite(order.safe_filled) and order.safe_filled > 0)
            or trade.nr_of_successful_entries != 1
        ):
            return

        side = "SHORT" if trade.is_short else "LONG"
        setup = _display(trade.enter_tag or "") or "Entry signal"
        self._send(
            dp,
            ("fill", pair, order.order_id),
            f"{_mode(dp)} | Entry filled | {pair} {side}\n"
            f"{setup} | Fill price {order.safe_price:g}",
        )
