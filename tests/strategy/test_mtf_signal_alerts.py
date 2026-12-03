from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

from freqtrade.enums import CandleType, RunMode
from freqtrade.persistence import Trade
from strategies.mtf_sniper.core.contracts import RiskAuthorization
from strategies.mtf_sniper.execution import signal_alerts
from strategies.mtf_sniper.execution.entry_pipeline import EntryPipelineResult
from strategies.mtf_sniper.execution.signal_alerts import SignalAlerts
from strategies.mtf_sniper.risk.risk_engine import RiskEngine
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
    assert "Entry rejected | BTC/USDT:USDT SHORT" in message
    assert "Policy score 0.94/1" in message
    assert "REJECT RSI OVEREXTENDED" in message

    dp.reset_mock()
    monkeypatch.setattr(signal_alerts, "dt_now", lambda: CLOSED_AT + timedelta(minutes=15))
    SignalAlerts().candle_rejections(dp, PAIR, frame, result)
    dp.send_msg.assert_not_called()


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
            ("JEV |", "JEV confidence 0.65/1", "Extreme ATR volatility risk"),
        ),
        ({}, ("Risk portfolio", "OPEN POSITIONS LIMIT", "Policy score unavailable")),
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
        assert "Policy score 0.87/1" in message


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
    assert "Policy score 0.94/1 | JEV confidence 0.65/1" in message
    assert "Extreme ATR volatility risk" in message
