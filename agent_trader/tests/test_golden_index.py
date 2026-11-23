"""MULTI_AGENT_BUILD_PLAN section 7: every golden scenario T1-T24 maps to at least one test.
This test fails if a mapped test is renamed or deleted."""
import importlib

GOLDEN = {
    "T1 NSE holiday": ["test_flow.test_holiday_and_weekend_standby", "test_core.test_calendar_steps_0a_0c"],
    "T2 holiday list missing": ["test_flow.test_missing_year_is_critical"],
    "T3 owner didn't log in": ["test_flow.test_login_needed", "test_risk_execution.test_disabled_and_no_session"],
    "T4 order route 403": ["test_risk_execution.test_route_failure_stops_run"],
    "T5 bonus, FROZEN_CA, entitlement": ["test_flow.test_bonus_mismatch_is_frozen_ca",
                                        "test_paper_trading.test_corporate_action_parsing"],
    "T6 split / ISIN change": ["test_flow.test_quantity_mismatch_freezes_and_owner_confirms",
                               "test_engine.test_e10_corporate_action_blackout"],
    "T7 ex-dividend": ["test_paper_trading.test_dividend_register_keeps_nav"],
    "T8 deposit without register row": ["test_flow.test_deposit_not_applied_without_broker_cash",
                                        "test_flow.test_unknown_holding_and_cash_short"],
    "T9 manual buy of same stock": ["test_flow.test_quantity_mismatch_freezes_and_owner_confirms"],
    "T10 buy rejected": ["test_risk_execution.test_rejections_verbatim_no_retry_and_limit"],
    "T11 DDPI rejection": ["test_risk_execution.test_ddpi_rejection_is_critical"],
    "T12 partial fill": ["test_flow.test_bookkeeping_fills_lots_nav_and_reconcile_next_day"],
    "T13 lower/upper circuit": ["test_engine.test_execute_uses_live_price_and_session_checks"],
    "T14 Nifty -3.5%": ["test_engine.test_market_gate"],
    "T15 gap-down 6%": ["test_engine.test_execute_uses_live_price_and_session_checks"],
    "T16 missed CLOSE": ["test_flow.test_continuity_missed_close_then_auto_pause",
                         "test_engine.test_reconcile_only_and_missing_peak"],
    "T17 ledger write fails": ["test_paper_trading.test_ledger_write_failure_next_day_reconcile_only"],
    "T18 hand edit without OWNER EDIT": ["test_core.test_g13_hand_edit_without_owner_note_stops"],
    "T19 rulebook version mismatch": ["test_core.test_g14_version_mismatch_stops"],
    "T20 watchlist 40 days old": ["test_engine.test_r1_single_rule_failures", "test_watchlist.test_diff_and_stale_warning"],
    "T21 R11 deferral vs R8": ["test_engine.test_r11_tax_deferral",
                               "test_engine.test_r8_hard_stop_beats_everything_and_never_deferred"],
    "T22 drawdown 10% then 20%": ["test_flow.test_drawdown_caution_then_pause"],
    "T23 injected text": ["test_engine.test_g15_text_is_data"],
    "T24 share > 50% of slot": ["test_engine.test_r1_single_rule_failures"],
}


def test_every_golden_scenario_is_covered():
    assert len(GOLDEN) == 24
    for scenario, tests in GOLDEN.items():
        for ref in tests:
            mod, fn = ref.split(".")
            assert hasattr(importlib.import_module(f"tests.{mod}"), fn), f"{scenario}: {ref} missing"
