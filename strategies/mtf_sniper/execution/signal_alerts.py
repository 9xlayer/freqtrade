"""Queue strategy entry outcomes and optional setup watch notifications."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any, TypeGuard
from zoneinfo import ZoneInfo

from cachetools import TTLCache
from pandas import DataFrame

from freqtrade.data.dataprovider import DataProvider
from freqtrade.enums import RunMode
from freqtrade.persistence import Order, Trade
from freqtrade.util.datetime_helpers import dt_now
from strategies.mtf_sniper.core.contracts import RiskAuthorization
from strategies.mtf_sniper.core.watch_text import REJECTION_TEXT, WATCH_TEXT
from strategies.mtf_sniper.directional.setup_recipes import default_sniper_recipes
from strategies.mtf_sniper.signals.momentum_radar import MomentumRadar
from strategies.mtf_sniper.signals.sensors.anomaly_waterfall import WaterfallMomentumSensor


if TYPE_CHECKING:
    from strategies.mtf_sniper.execution.entry_pipeline import EntryPipelineResult


_PAIRS = frozenset({"BTC/USDT:USDT", "ETH/USDT:USDT"})
_TRADE_MODES = (RunMode.DRY_RUN, RunMode.LIVE)
_CANDLE_DURATION = timedelta(minutes=15)
_WATCH_WINDOW = timedelta(hours=3)
_SNIPER_PART_LABELS = {
    "structure": WATCH_TEXT["structure"],
    "mtf": WATCH_TEXT["mtf"],
    "macro": WATCH_TEXT["macro"],
    "macro_floor": WATCH_TEXT["macro_floor"],
    "safety": WATCH_TEXT["safety"],
}
_MARKDOWN = str.maketrans({"_": " ", "*": "", "`": "", "[": "(", "]": ")"})


def _display(value: object) -> str:
    return " ".join(str(value).translate(_MARKDOWN).split())[:220]


def _mode(dp: DataProvider) -> str:
    return "Dry run" if dp.runmode == RunMode.DRY_RUN else "Live"


def supports_signal_alerts(dp: DataProvider | None, pair: str) -> TypeGuard[DataProvider]:
    return dp is not None and dp.runmode in _TRADE_MODES and pair in _PAIRS


class SignalAlerts:
    def __init__(self, *, watch_sniper: bool = False, watch_waterfall: bool = False) -> None:
        self._sent: TTLCache[tuple[Any, ...], bool] = TTLCache(maxsize=512, ttl=86400)
        self.watch_sniper = watch_sniper
        self._watch_waterfall = watch_waterfall
        self._last_watch: dict[tuple[str, str], datetime] = {}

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
        rejection_details: Mapping[str, Sequence[tuple[str, float, float]]] | None = None,
    ) -> None:
        timestamp = at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M %d/%m/%Y")
        key = ("reject", pair, side, setup, stage, int(at.timestamp()) // 900)
        descriptions = []
        for reason in reasons:
            measurements = (rejection_details or {}).get(reason, ())
            descriptions.extend(
                REJECTION_TEXT[label].format(
                    f"{actual:.2f}".replace(".", ","), f"{limit:g}".replace(".", ",")
                )
                for label, actual, limit in measurements
                if label in REJECTION_TEXT
            )
            if not measurements or reasons.count(reason) > 1:
                descriptions.append(
                    _display(
                        REJECTION_TEXT.get(f"{reason}:{side}", REJECTION_TEXT.get(reason, reason))
                    )
                )
        detail = "\n".join(f"• {description}" for description in dict.fromkeys(descriptions))
        score = (
            f"{policy_score:.2f}".replace(".", ",") + "/1"
            if policy_score is not None
            else REJECTION_TEXT["unavailable"]
        )
        jev = (
            REJECTION_TEXT["jev_score"].format(f"{jev_score:.2f}".replace(".", ","))
            if jev_score is not None
            else ""
        )
        mode = WATCH_TEXT["dry_run" if dp.runmode == RunMode.DRY_RUN else "live"]
        self._send(
            dp,
            key,
            REJECTION_TEXT["header"].format(
                pair,
                side.upper(),
                REJECTION_TEXT.get(f"setup:{setup}", _display(setup))
                or REJECTION_TEXT["entry_signal"],
                REJECTION_TEXT.get(f"stage:{stage}", _display(stage)),
                mode,
                timestamp,
                score,
                jev,
                detail or REJECTION_TEXT["reason_unavailable"],
            ),
        )

    def candle_rejections(
        self,
        dp: DataProvider | None,
        pair: str,
        frame: DataFrame,
        result: EntryPipelineResult,
        *,
        latest_sensor_states: Mapping[str, bool] | None = None,
    ) -> None:
        if not supports_signal_alerts(dp, pair):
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
                    rejection_details=rejection.get("rejection_details"),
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

        if self._watch_waterfall:
            self._waterfall_watch(dp, pair, frame, result, closed_at)
        if self.watch_sniper and latest_sensor_states:
            self._sniper_watch(dp, pair, frame, latest_sensor_states, closed_at)

    def _watch_available(self, pair: str, setup: str, closed_at: datetime) -> bool:
        previous = self._last_watch.get((pair, setup))
        return previous is None or closed_at - previous >= _WATCH_WINDOW

    def _send_watch(
        self,
        dp: DataProvider,
        pair: str,
        side: str,
        setup: str,
        closed_at: datetime,
        title: str,
        details: Sequence[str],
    ) -> None:
        timestamp = closed_at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M %d/%m/%Y")
        detail = "\n".join(details)
        mode = WATCH_TEXT["dry_run"] if dp.runmode == RunMode.DRY_RUN else WATCH_TEXT["live"]
        dp.send_msg(
            WATCH_TEXT["watch_header"].format(title, setup, side.upper(), mode, timestamp, detail)
        )
        self._last_watch[(pair, setup)] = closed_at

    def _sniper_watch(
        self,
        dp: DataProvider,
        pair: str,
        frame: DataFrame,
        sensor_states: Mapping[str, bool],
        closed_at: datetime,
    ) -> None:
        candle = frame.iloc[-1]
        for recipe in default_sniper_recipes():
            setup = f"{recipe.side.title()} Sniper"
            if candle[f"enter_{recipe.side}"] or not self._watch_available(pair, setup, closed_at):
                continue
            if not recipe.required_sensors <= sensor_states.keys():
                continue
            missing = [name for name in recipe.required_sensors if not sensor_states[name]]
            if len(missing) == 1:
                total = len(recipe.required_sensors)
                checklist = []
                for name in sorted(recipe.required_sensors):
                    part = name.removeprefix(f"{recipe.side}_")
                    mark = "✅" if sensor_states[name] else "❌"
                    label = _SNIPER_PART_LABELS.get(part, _display(part))
                    status = WATCH_TEXT["passed" if sensor_states[name] else "pending"]
                    checklist.append(f"{mark} *{label}* — {status}")
                pending_part = missing[0].removeprefix(f"{recipe.side}_")
                pending = _SNIPER_PART_LABELS.get(pending_part, _display(pending_part))
                checklist.append(WATCH_TEXT["pending_sniper"].format(pending.lower()))
                asset = pair.split("/", 1)[0]
                title = WATCH_TEXT["watch_progress"].format(
                    asset, recipe.side.upper(), total - 1, total
                )
                self._send_watch(
                    dp,
                    pair,
                    recipe.side,
                    setup,
                    closed_at,
                    title,
                    checklist,
                )

    def _waterfall_watch(
        self,
        dp: DataProvider,
        pair: str,
        frame: DataFrame,
        result: EntryPipelineResult,
        closed_at: datetime,
    ) -> None:
        if not self._watch_available(pair, "Waterfall", closed_at):
            return
        latest = len(frame) - 1
        if frame["enter_short"].iat[latest] or any(
            candidate.candle_index == latest and candidate.primary_sensor == "waterfall_drop"
            for candidate in result.candidates
        ):
            return

        reasons = MomentumRadar.short_watch_reasons(frame, WaterfallMomentumSensor.cooldown_bars)
        if not reasons:
            return

        title_key = "surge_title"
        if WATCH_TEXT["breakout"] in reasons:
            title_key = (
                "floor_test_title"
                if any(
                    line.startswith(WATCH_TEXT["floor_touched"].split("{", 1)[0])
                    for line in reasons
                )
                else "breakout_title"
            )
        title = WATCH_TEXT[title_key].format(pair.split("/", 1)[0])
        details = [
            line for line in reasons if line not in (WATCH_TEXT["breakout"], WATCH_TEXT["surge"])
        ]
        self._send_watch(dp, pair, "short", "Waterfall", closed_at, title, details)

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
        if not supports_signal_alerts(dp, pair):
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

    def authorization_approved(
        self,
        dp: DataProvider | None,
        pair: str,
        side: str,
        setup: str,
        at: datetime,
        candidate: Mapping[str, Any],
        jev: Mapping[str, Any],
    ) -> None:
        if not supports_signal_alerts(dp, pair):
            return
        policy = candidate.get("policy_score")
        if not isinstance(policy, (float, int)) or not 0 <= policy <= 1:
            return
        grade = _display(
            candidate.get("quality_grade") or REJECTION_TEXT["quality_grade_unavailable"]
        )
        confidence = jev.get("ai_confidence")
        decision = jev.get("ai_verdict")
        score = None
        if (
            decision == "CONFIRM"
            and jev.get("ai_score_available")
            and isinstance(confidence, (float, int))
            and 0 <= confidence <= 1
        ):
            score = min(policy, confidence)
            jev_text = REJECTION_TEXT["quality_jev"].format(
                f"{confidence * 100:.1f}".replace(".", ",")
            )
        elif decision == "DISABLED":
            score = policy
            jev_text = REJECTION_TEXT["quality_jev_disabled"]
        else:
            jev_text = REJECTION_TEXT["quality_jev_unavailable"]
        summary = (
            REJECTION_TEXT["quality_score"].format(f"{score * 100:.1f}".replace(".", ","), grade)
            if score is not None
            else REJECTION_TEXT["quality_unavailable"].format(grade)
        )
        at_local = at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M %d/%m/%Y")
        mode = WATCH_TEXT["dry_run" if dp.runmode == RunMode.DRY_RUN else "live"]
        self._send(
            dp,
            ("approved", pair, side, setup, int(at.timestamp()) // 900),
            REJECTION_TEXT["approved_header"].format(
                pair,
                side.upper(),
                REJECTION_TEXT.get(f"setup:{setup}", _display(setup))
                or REJECTION_TEXT["entry_signal"],
                mode,
                at_local,
                summary,
                f"{policy * 100:.1f}".replace(".", ","),
                jev_text,
            ),
        )

    def sizing_rejected(
        self,
        dp: DataProvider,
        pair: str,
        side: str,
        setup: str,
        at: datetime,
        stake: float,
        min_stake: float,
        policy_score: float | None,
    ) -> None:
        self._reject(
            dp,
            pair,
            side,
            setup,
            at,
            "Risk sizing",
            [f"Risk-capped stake {stake:.2f} is below minimum stake {min_stake:.2f}"],
            policy_score,
        )

    def entry_filled(self, dp: DataProvider | None, pair: str, trade: Trade, order: Order) -> None:
        if not supports_signal_alerts(dp, pair):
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
