from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from freqtrade.enums import CandleType, RunMode
from freqtrade.persistence import Trade
from strategies.mtf_sniper.core.contracts import RiskAuthorization
from strategies.mtf_sniper.directional.setup_composer import SetupComposer
from strategies.mtf_sniper.directional.setup_recipes import default_sniper_recipes
from strategies.mtf_sniper.execution import signal_alerts
from strategies.mtf_sniper.execution.entry_pipeline import EntryPipelineResult
from strategies.mtf_sniper.execution.signal_alerts import SignalAlerts
from strategies.mtf_sniper.risk.risk_engine import RiskEngine
from strategies.mtf_sniper.signals.momentum_radar import MomentumRadar
from strategies.mtf_sniper.strategy_mtf_sniper import StrategyMTFSniper


PAIR = "BTC/USDT:USDT"
CLOSED_AT = datetime(2026, 12, 3, 5, 30, tzinfo=UTC)


def test_policy_rejection_reports_score_and_reason_once(monkeypatch):
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(seconds=5))
    dp = Mock(runmode=RunMode.DRY_RUN)
    alerts = SignalAlerts()
    frame = pd.DataFrame(
        {"date": [CLOSED_AT - timedelta(minutes=15)], "enter_short": [0], "enter_long": [0]}
    )
    result = EntryPipelineResult(
        enter_short=pd.Series([False]),
        enter_long=pd.Series([False]),
        enter_tag=pd.Series([""]),
        rejected=[
            {
                "candle_index": 0,
                "side": "short",
                "setup": "waterfall_collapse",
                "reasons": ["REJECT_RSI_OVEREXTENDED"],
                "policy_score": 0.94,
            }
        ],
    )
    alerts.candle_rejections(dp, PAIR, frame, result)
    alerts.candle_rejections(dp, PAIR, frame, result)
    dp.send_msg.assert_called_once()
    message = dp.send_msg.call_args.args[0]
    assert "Bị từ chối | BTC/USDT:USDT SHORT" in message
    assert "Điểm tín hiệu trước bộ lọc: 0,94/1" in message
    assert "RSI đã xuống quá thấp" in message
    assert "REJECT RSI" not in message

    dp.reset_mock()
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(minutes=15))
    SignalAlerts().candle_rejections(dp, PAIR, frame, result)
    dp.send_msg.assert_not_called()


@pytest.fixture
def waterfall_impulse_frame():
    frame = pd.DataFrame(
        {
            "date": pd.date_range(end=CLOSED_AT - timedelta(minutes=15), periods=101, freq="15min"),
            "open": 100.0,
            "high": 100.1,
            "low": 99.0,
            "close": 99.8,
            "atr": 0.4,
            "volume": 100.0,
            "enter_short": 0,
            "enter_long": 0,
        }
    )
    frame.loc[100, ["low", "close", "volume"]] = [97.9, 98.1, 185.0]
    return frame


def test_waterfall_watch_is_opt_in_and_deduplicated_per_pair(waterfall_impulse_frame, monkeypatch):
    frame = waterfall_impulse_frame
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(seconds=5))
    dp = Mock(runmode=RunMode.DRY_RUN)
    result = EntryPipelineResult(
        frame.enter_long, frame.enter_short, pd.Series("", index=frame.index)
    )
    SignalAlerts().candle_rejections(dp, PAIR, frame, result)
    dp.send_msg.assert_not_called()

    alerts = SignalAlerts(watch_waterfall=True)
    alerts.candle_rejections(dp, PAIR, frame, result)
    alerts.candle_rejections(dp, PAIR, frame, result)
    dp.send_msg.assert_called_once()
    assert "BTC phá đáy 24 giờ · Bot chưa vào lệnh" in dp.send_msg.call_args.args[0]
    assert (
        "Khối lượng mới gấp 1,77 lần trung bình 20 nến. Cần ít nhất 2,5 lần."
        in dp.send_msg.call_args.args[0]
    )

    frame["date"] += timedelta(hours=1)
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(hours=1, seconds=5))
    alerts.candle_rejections(dp, PAIR, frame, result)
    alerts.candle_rejections(dp, "ETH/USDT:USDT", frame, result)
    assert dp.send_msg.call_count == 2

    frame["date"] += timedelta(hours=2)
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(hours=3, seconds=5))
    alerts.candle_rejections(dp, PAIR, frame, result)
    assert dp.send_msg.call_count == 3


def test_waterfall_watch_skips_candle_with_an_evaluated_setup(waterfall_impulse_frame, monkeypatch):
    frame = waterfall_impulse_frame
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(seconds=5))
    dp = Mock(runmode=RunMode.LIVE)
    result = EntryPipelineResult(
        frame.enter_long,
        frame.enter_short,
        pd.Series("", index=frame.index),
        candidates=[Mock(candle_index=100, primary_sensor="waterfall_drop")],
        rejected=[
            {
                "candle_index": 100,
                "side": "short",
                "setup": "waterfall_collapse",
                "reasons": ["REJECT_RSI_OVEREXTENDED"],
                "policy_score": 0.94,
            }
        ],
    )
    SignalAlerts(watch_waterfall=True).candle_rejections(dp, PAIR, frame, result)
    dp.send_msg.assert_called_once()
    assert "Bị từ chối" in dp.send_msg.call_args.args[0]
    assert "Điểm tín hiệu trước bộ lọc: 0,94/1" in dp.send_msg.call_args.args[0]


def test_waterfall_watch_reports_actual_radar_cooldown(waterfall_impulse_frame):
    frame = waterfall_impulse_frame.assign(volume=100.0)
    frame.loc[100, "volume"] = 550.0
    assert MomentumRadar.short_watch_reasons(frame, 12) == []
    next_bar = frame.iloc[[-1]].copy()
    next_bar.loc[:, ["low", "close", "volume"]] = [96.0, 96.1, 650.0]
    extended = pd.concat([frame, next_bar], ignore_index=True)
    assert MomentumRadar.find_candidates(extended, 12, directional_cooldown=True) == [
        (100, "MEGA_SURGE_SHORT")
    ]
    reasons = MomentumRadar.short_watch_reasons(extended, 12)
    assert "Nhánh Waterfall · Bán mạnh" in reasons
    assert "Nhánh Waterfall · Phá đáy 24 giờ" in reasons
    assert reasons[-1] == "❌ Còn 11 nến cooldown trước khi Radar được kích hoạt lại."


@pytest.mark.parametrize("side", ["long", "short"])
def test_sniper_watch_uses_required_sensor_masks(waterfall_impulse_frame, monkeypatch, side):
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(seconds=5))
    frame = waterfall_impulse_frame
    dp = Mock(runmode=RunMode.DRY_RUN)
    result = EntryPipelineResult(
        frame.enter_long, frame.enter_short, pd.Series("", index=frame.index)
    )
    recipe = next(recipe for recipe in default_sniper_recipes() if recipe.side == side)
    sensors = {}
    for name in recipe.required_sensors:
        sensor = Mock()
        sensor.name = name
        sensor.scan_mask.return_value = np.full(len(frame), not name.endswith("_mtf"))
        sensors[name] = sensor
    suite = Mock(sensors=list(sensors.values()))
    states: dict[str, bool] = {}
    composer = SetupComposer(recipes=[recipe])
    assert composer.compose_suite(suite, frame, PAIR, latest_sensor_states=states) == []

    SignalAlerts().candle_rejections(dp, PAIR, frame, result, latest_sensor_states=states)
    dp.send_msg.assert_not_called()
    states[f"{side}_structure"] = False
    SignalAlerts(watch_sniper=True).candle_rejections(
        dp, PAIR, frame, result, latest_sensor_states=states
    )
    dp.send_msg.assert_not_called()
    states[f"{side}_structure"] = True

    alerts = SignalAlerts(watch_sniper=True)
    alerts.candle_rejections(dp, PAIR, frame, result, latest_sensor_states=states)
    alerts.candle_rejections(dp, PAIR, frame, result, latest_sensor_states=states)
    dp.send_msg.assert_called_once()
    message = dp.send_msg.call_args.args[0]
    assert f"BTC {side.upper()} đạt 3/4 điều kiện · Bot chưa vào lệnh" in message
    assert "❌ *Xác nhận đa khung thời gian* — Chưa đạt" in message
    assert message.count("✅") == 3
    assert "Bot chưa vào lệnh" in message

    dp.reset_mock()
    states[f"{side}_mtf"] = True
    SignalAlerts(watch_sniper=True).candle_rejections(
        dp, PAIR, frame, result, latest_sensor_states=states
    )
    dp.send_msg.assert_not_called()
    for sensor in sensors.values():
        sensor.scan_mask.assert_called_once()


@pytest.mark.parametrize(
    ("jev", "expected"),
    [
        (
            {
                "approved": False,
                "ai_score_available": True,
                "ai_confidence": 0.65,
                "ai_reasons": ["Extreme ATR volatility risk"],
            },
            ("JEV ·", "Độ tin cậy JEV: 0,65/1", "Extreme ATR volatility risk"),
        ),
        (
            {},
            (
                "Quản trị rủi ro danh mục",
                "OPEN POSITIONS LIMIT",
                "Điểm tín hiệu trước bộ lọc: Chưa có",
            ),
        ),
    ],
)
def test_authorization_rejection_uses_actual_stage_and_scores(jev, expected):
    dp = Mock(runmode=RunMode.LIVE)
    alerts = SignalAlerts()
    auth = RiskAuthorization(
        is_approved=False,
        stake_amount=0.0,
        leverage=0.0,
        stoploss_rate=0.0,
        rejection_reasons=["OPEN_POSITIONS_LIMIT"],
        stage_rejected="portfolio",
    )
    candidate = {"policy_score": 0.87} if jev else {}
    for second in (0, 10):
        alerts.authorization_rejected(
            dp,
            PAIR,
            "short",
            "waterfall_collapse",
            CLOSED_AT + timedelta(seconds=second),
            auth,
            candidate,
            jev,
        )
    dp.send_msg.assert_called_once()
    message = dp.send_msg.call_args.args[0]
    assert all(fragment in message for fragment in expected)
    if jev:
        assert "Điểm tín hiệu trước bộ lọc: 0,87/1" in message


def test_entry_notification_requires_first_entry_fill():
    dp = Mock(runmode=RunMode.DRY_RUN)
    alerts = SignalAlerts()
    trade = Mock(is_short=False, entry_side="buy", nr_of_successful_entries=1, enter_tag="long_A80")
    order = Mock(
        order_id="123",
        ft_order_side="sell",
        ft_is_open=False,
        safe_filled=1.0,
        safe_price=98.1,
    )
    alerts.entry_filled(dp, PAIR, trade, order)
    order.ft_order_side = "buy"
    order.ft_is_open = True
    alerts.entry_filled(dp, PAIR, trade, order)
    order.ft_is_open = False
    order.safe_filled = 0.0
    alerts.entry_filled(dp, PAIR, trade, order)
    order.safe_filled = 1.0
    trade.nr_of_successful_entries = 2
    alerts.entry_filled(dp, PAIR, trade, order)
    dp.send_msg.assert_not_called()

    trade.nr_of_successful_entries = 1
    alerts.entry_filled(dp, PAIR, trade, order)
    alerts.entry_filled(dp, PAIR, trade, order)
    dp.send_msg.assert_called_once()
    assert "Entry filled | BTC/USDT:USDT LONG" in dp.send_msg.call_args.args[0]
    assert "Fill price 98.1" in dp.send_msg.call_args.args[0]


@pytest.mark.parametrize("mode", [RunMode.BACKTEST, RunMode.HYPEROPT])
def test_trade_outcome_alerts_are_silent_in_research(mode):
    dp = Mock(runmode=mode)
    alerts = SignalAlerts()
    alerts.entry_filled(dp, PAIR, Mock(), Mock())
    alerts.candle_rejections(dp, PAIR, pd.DataFrame(), Mock())
    alerts.authorization_rejected(dp, PAIR, "short", "", CLOSED_AT, Mock(), {}, {})
    dp.send_msg.assert_not_called()


def test_confirm_callback_preserves_jev_veto_and_reports_its_detail(monkeypatch):
    monkeypatch.setattr(Trade, "get_trades_proxy", Mock(return_value=[]))
    strategy = StrategyMTFSniper({"candle_type_def": CandleType.FUTURES})
    strategy.dp = Mock(runmode=RunMode.DRY_RUN)
    strategy._signal_alerts = SignalAlerts()
    strategy._risk_engine = RiskEngine()
    strategy.enable_jev_decision = True
    strategy._get_valid_decision_window = Mock(return_value=pd.DataFrame())
    strategy._resolve_candidate_id = Mock(return_value="candidate")
    strategy._lookup_accepted_candidate_meta = Mock(return_value={"policy_score": 0.94})
    strategy._decision_adapter = Mock()
    strategy._decision_adapter.status.SUCCESS.value = "SUCCESS"
    strategy._decision_adapter.evaluate.return_value = {
        "status": "SUCCESS",
        "decision": "VETO",
        "confidence": 0.65,
        "reasons": ["Extreme ATR volatility risk"],
    }

    approved = strategy.confirm_trade_entry(
        PAIR, "limit", 1.0, 98.1, "gtc", CLOSED_AT, "waterfall_collapse", "short"
    )
    assert approved is False
    strategy._decision_adapter.evaluate.assert_called_once()
    strategy.dp.send_msg.assert_called_once()
    message = strategy.dp.send_msg.call_args.args[0]
    assert "Điểm tín hiệu trước bộ lọc: 0,94/1 | Độ tin cậy JEV: 0,65/1" in message
    assert "Extreme ATR volatility risk" in message

    assert "Điểm chất lượng lệnh: chưa chấm" in message

    strategy._decision_adapter.evaluate.return_value.update(decision="CONFIRM", confidence=0.8)
    approved = strategy.confirm_trade_entry(
        PAIR, "limit", 1.0, 98.1, "gtc", CLOSED_AT, "waterfall_collapse", "short"
    )
    assert approved is True
    assert strategy.dp.send_msg.call_count == 2
    message = strategy.dp.send_msg.call_args.args[0]
    assert "Điểm chất lượng lệnh nội bộ: 80,0/100" in message
    assert "Đã duyệt tín hiệu" in message


@pytest.mark.parametrize(
    ("jev", "expected"),
    [
        ({"ai_verdict": "CONFIRM", "ai_score_available": True, "ai_confidence": 0.8}, "80,0/100"),
        ({"ai_verdict": "DISABLED"}, "94,0/100"),
        ({"ai_verdict": "BYPASS"}, "Điểm chất lượng tổng hợp: chưa có"),
        ({"ai_verdict": "CONFIRM", "ai_confidence": 0.0}, "Điểm chất lượng tổng hợp: chưa có"),
    ],
)
def test_approved_quality_score_respects_available_evidence(jev, expected):
    dp = Mock(runmode=RunMode.DRY_RUN)
    alerts = SignalAlerts()
    candidate = {"policy_score": 0.94, "quality_grade": "A+"}
    args = (dp, PAIR, "short", "waterfall_collapse", CLOSED_AT, candidate, jev)
    alerts.authorization_approved(*args)
    alerts.authorization_approved(*args)
    dp.send_msg.assert_called_once()
    message = dp.send_msg.call_args.args[0]
    assert expected in message
    assert "Xếp hạng setup: A+" in message
    assert "Chờ kết quả khớp lệnh" in message


def test_risk_budget_stake_rejection_queues_outcome_without_changing_stake():
    strategy = StrategyMTFSniper({"candle_type_def": CandleType.FUTURES})
    strategy.dp = Mock(runmode=RunMode.DRY_RUN)
    strategy.enable_dynamic_sizing = False
    strategy.risk_per_trade_pct = 0.03
    strategy._risk_engine = RiskEngine(risk_per_trade_pct=0.03)
    strategy._resolve_wallet_equity = Mock(return_value=100.0)
    strategy._resolve_candidate_id = Mock(return_value="candidate")
    strategy._lookup_accepted_candidate_meta = Mock(return_value={"policy_score": 0.91})
    args = (PAIR, CLOSED_AT, 50000.0, 50.0, 20.0, 70.0, 10.0, "long_A80_plus", "long")

    assert strategy.custom_stake_amount(*args) == 0.0
    strategy.dp.send_msg.assert_not_called()
    strategy._signal_alerts = SignalAlerts()
    assert strategy.custom_stake_amount(*args) == 0.0
    assert strategy.custom_stake_amount(*args) == 0.0
    strategy.dp.send_msg.assert_called_once()
    message = strategy.dp.send_msg.call_args.args[0]
    assert "Giới hạn vốn vào lệnh" in message
    assert "Điểm tín hiệu trước bộ lọc: 0,91/1" in message
    assert "Risk-capped stake 12.00 is below minimum stake 20.00" in message
