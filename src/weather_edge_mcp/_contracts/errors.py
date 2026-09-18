"""Typed reasons and statuses shared across contracts, adapters, risk and operations (WP-02 error-code registry).

Every refusal string emitted by the contracts package is registered here so diagnostics can classify without
parsing prose, and a test asserts that emitted reasons are registered. Operational statuses follow
07_RUNTIME_RELEASE_AND_OPERATIONS.md.
"""

from __future__ import annotations

from enum import Enum


class ContractError(ValueError):
    """Raised when a contract/payload cannot be normalized safely. ``reason`` is a registered code."""

    def __init__(self, reason: str, detail: str = ""):
        if reason not in REASONS:
            raise AssertionError(f"unregistered reason: {reason}")
        self.reason = reason
        self.detail = detail
        super().__init__(reason if not detail else f"{reason}: {detail}")


class OperationalStatus(str, Enum):
    NO_OPPORTUNITY = "NO_OPPORTUNITY"
    NO_EXECUTABLE_DEPTH = "NO_EXECUTABLE_DEPTH"
    COLLECTOR_ERROR = "COLLECTOR_ERROR"
    STALE_DATA = "STALE_DATA"
    RESEARCH_INCONCLUSIVE = "RESEARCH_INCONCLUSIVE"
    EVIDENCE_REJECTED = "EVIDENCE_REJECTED"
    POLICY_NOT_AUTHORIZED = "POLICY_NOT_AUTHORIZED"
    OPERATOR_HOLD = "OPERATOR_HOLD"
    RISK_CAP = "RISK_CAP"
    RECONCILIATION_ERROR = "RECONCILIATION_ERROR"
    ORDER_UNKNOWN = "ORDER_UNKNOWN"
    VENUE_UNAVAILABLE = "VENUE_UNAVAILABLE"


class ResearchOutcome(str, Enum):
    SUPPORTED = "SUPPORTED"
    REJECTED = "REJECTED"
    INCONCLUSIVE = "INCONCLUSIVE"
    DATA_INVALID = "DATA_INVALID"


# --- registered refusal reasons (snake_case, stable) -------------------------------------------------------
REASONS: frozenset[str] = frozenset({
    # money
    "money_amount_missing", "money_amount_unparseable", "money_amount_not_finite", "money_unit_missing",
    "money_unit_unknown", "money_unit_mismatch", "money_scale_invalid", "money_fee_sign_unknown",
    "money_negative_quantity", "money_quantity_step_violation", "money_precision_exceeded",
    # direction
    "direction_missing", "direction_conflict", "direction_value_unknown", "direction_action_missing",
    # time
    "time_missing", "time_not_timezone_aware", "time_unparseable", "time_convention_unknown",
    "time_standard_offset_missing", "time_explicit_interval_missing", "time_interval_inverted",
    "time_zone_unknown", "time_received_before_source",
    # contract spec
    "contract_venue_missing", "contract_market_id_missing", "contract_rules_missing", "contract_payoff_type_unknown",
    "contract_payoff_definition_missing", "contract_settlement_source_missing", "contract_observation_window_missing",
    "contract_bounds_invalid", "contract_bounds_inclusivity_missing", "contract_tick_missing", "contract_tick_invalid",
    "contract_quantity_step_invalid", "contract_fee_class_missing", "contract_unit_missing", "contract_scalar_range_missing",
    "contract_outcome_value_missing", "contract_outcome_value_out_of_range", "contract_status_unverified",
    "contract_partition_gap", "contract_partition_overlap", "contract_close_after_determination",
    # market snapshot
    "snapshot_sequence_gap", "snapshot_stale", "snapshot_unknown_freshness", "snapshot_schema_unknown",
    "snapshot_depth_missing", "snapshot_price_out_of_range", "snapshot_book_hash_mismatch", "snapshot_status_not_tradable",
    # adapters
    "payload_schema_unknown", "payload_field_missing", "payload_field_invalid", "payload_venue_mismatch",
    "payload_legacy_only_fields", "payload_price_field_missing", "payload_quantity_field_missing", "payload_fee_field_missing",
    # hashes / evidence
    "hash_missing", "hash_invalid",
    # fees / incentives (WP-05)
    "fee_schedule_unknown", "fee_schedule_not_effective", "fee_liquidity_role_unknown", "fee_account_type_unknown",
    "fee_market_class_unknown", "fee_reported_missing", "fee_reported_mismatch", "fee_query_invalid",
    "incentive_program_unknown", "incentive_ineligible", "incentive_not_paid", "incentive_credit_duplicate",
    # account authority (WP-06): authorization / data validity / evidence / operator / risk, kept separate
    "account_unknown", "trust_root_missing", "policy_missing", "capability_denied",
    "risk_snapshot_missing", "risk_snapshot_stale", "starting_equity_unknown", "snapshot_provenance_not_live", "budget_state_unreadable",
    "evidence_missing", "evidence_not_qualified", "evidence_hash_mismatch", "evidence_expired",
    "stop_latched", "stop_state_unreadable", "operator_hold_active", "operator_hold_invalid",
    "lifetime_loss_budget_exhausted", "budget_reset_forbidden", "close_only_would_increase_exposure",
    "risk_cash_floor", "risk_additional_debit_cap", "risk_worst_case_loss_cap", "risk_event_cluster_cap", "risk_unhedged_leg_cap",
    "risk_orders_per_day_cap", "risk_reservation_duplicate", "risk_journal_unreadable", "risk_request_invalid",
    "risk_fill_after_release", "risk_fill_exceeds_reservation", "risk_unknown_submission",
    # standing-policy verifier (WP-01) refusals surfaced by the authority; parameterised codes register their base
    "policy_shape_invalid", "policy_field_missing", "policy_schema_version_invalid", "policy_is_template", "policy_id_invalid",
    "policy_generation_invalid", "policy_unsigned", "policy_signature_block_invalid", "policy_signature_alg_unsupported", "policy_key_unknown",
    "policy_signature_invalid", "policy_revoked", "policy_generation_superseded", "policy_validity_window_invalid", "policy_not_yet_valid",
    "policy_expired", "policy_disabled", "policy_mode_invalid", "policy_mode_not_live", "policy_venue_mismatch", "policy_environment_mismatch",
    "policy_account_mismatch", "policy_actions_invalid", "policy_action_unknown", "policy_action_not_allowed", "policy_strategy_hashes_invalid",
    "policy_no_strategy_bound", "policy_strategy_not_allowed", "policy_owner_approval_ref_missing", "policy_budget_invalid", "policy_zero_budget",
    # order lifecycle (WP-07)
    "price_drift_exceeds_approved", "order_submit_uncertain", "order_not_at_venue", "order_log_unreadable",
    "duplicate_live_order_open", "order_resurrected", "fill_price_worse_than_limit", "ledger_namespace_mismatch", "account_ref_mismatch", "order_unconfirmed_past_watch", "order_closed_unconfirmed", "order_fills_query_failed",
    # parity harness (WP-08): a record whose payload or header is not exactly-typed JSON has no identity
    "payload_not_json_native",
    # weather contract resolver (WP-11)
    "weather_series_unknown", "weather_station_rule_mismatch", "weather_forecast_vintage_missing",
    "weather_report_not_final", "weather_report_product_mismatch",
})


def ensure_registered(reason: str) -> str:
    if reason not in REASONS:
        raise AssertionError(f"unregistered reason: {reason}")
    return reason
