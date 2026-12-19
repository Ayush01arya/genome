"""Tool contracts from data/tools.md: get_account_state and raise_service_request."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from app.config import ACCOUNTS_PATH
from app.tools import (AccountService, CustomerNotFound, InvalidCategory, ServiceRequestService, ToolError,
                       UpstreamTimeout)

ACCOUNT_FIELDS = {
    "customer_id", "name", "card_product", "current_limit", "statement_balance", "minimum_due", "due_date",
    "card_year_spend", "open_dispute", "vulnerable_flag", "last_limit_increase_date", "kyc_last_done",
    "kyc_risk_band", "months_repayment_history", "avg_utilisation_3m", "behavioural_score",
}


def run(coro):
    return asyncio.run(coro)


def make_accounts(**kw) -> AccountService:
    params = {"latency_s": 0.0, "failure_rate": 0.0, "upstream_timeout_s": 0.0}
    params.update(kw)
    return AccountService(ACCOUNTS_PATH, **params)


# ------------------------------------------------------------------------------------------ get_account_state
def test_get_account_state_returns_the_full_record():
    rec = run(make_accounts().get_account_state("CUST-2003"))
    assert set(rec) == ACCOUNT_FIELDS
    assert rec["customer_id"] == "CUST-2003"
    assert rec["open_dispute"] is True


def test_get_account_state_returns_a_copy():
    svc = make_accounts()
    rec = run(svc.get_account_state("CUST-2000"))
    rec["current_limit"] = 1
    assert run(svc.get_account_state("CUST-2000"))["current_limit"] == 120000


def test_unknown_customer_raises_customer_not_found():
    with pytest.raises(CustomerNotFound):
        run(make_accounts().get_account_state("CUST-9999"))


def test_force_timeout_raises_upstream_timeout_even_with_zero_failure_rate():
    with pytest.raises(UpstreamTimeout):
        run(make_accounts(failure_rate=0.0).get_account_state("CUST-2000", force_timeout=True))


def test_tool_errors_share_a_base_class():
    assert issubclass(CustomerNotFound, ToolError)
    assert issubclass(UpstreamTimeout, ToolError)
    assert issubclass(InvalidCategory, ToolError)


@pytest.mark.parametrize("rate,expect_timeout", [(1.0, True), (0.0, False)])
def test_failure_rate_extremes(rate, expect_timeout):
    svc = make_accounts(failure_rate=rate)
    for _ in range(20):
        if expect_timeout:
            with pytest.raises(UpstreamTimeout):
                run(svc.get_account_state("CUST-2000"))
        else:
            assert run(svc.get_account_state("CUST-2000"))["customer_id"] == "CUST-2000"


def _outcomes(svc: AccountService, n: int) -> list[str]:
    async def go():
        out = []
        for _ in range(n):
            try:
                await svc.get_account_state("CUST-2000")
                out.append("ok")
            except UpstreamTimeout:
                out.append("timeout")
        return out
    return asyncio.run(go())


def test_seeded_failures_are_reproducible_and_near_one_in_twelve():
    a = make_accounts(failure_rate=1 / 12, seed=1234)
    b = make_accounts(failure_rate=1 / 12, seed=1234)
    seq_a, seq_b = _outcomes(a, 1200), _outcomes(b, 1200)
    assert seq_a == seq_b
    rate = seq_a.count("timeout") / len(seq_a)
    assert 0.05 < rate < 0.12, rate
    assert _outcomes(make_accounts(failure_rate=1 / 12, seed=99), 1200) != seq_a


def test_directory_exposes_no_balances_or_flags():
    directory = make_accounts().directory()
    assert len(directory) == 10
    assert all(set(row) == {"customer_id", "name", "card_product"} for row in directory)
    assert [r["customer_id"] for r in directory] == sorted(r["customer_id"] for r in directory)


# ------------------------------------------------------------------------------------------ raise_service_request
@pytest.fixture
def sr_service(corpus, tmp_path):
    return ServiceRequestService(corpus.queues, make_accounts(), log_path=tmp_path / "sr.jsonl")


def test_service_request_shape(sr_service, tmp_path):
    result = run(sr_service.raise_service_request("CUST-2002", "DISPUTES", "Unrecognised card-present transaction"))
    assert set(result) == {"request_id", "queue", "sla_hours"}
    assert re.fullmatch(r"SR-[0-9A-F]{8}", result["request_id"])
    assert result["queue"] == "DISPUTES"
    assert result["sla_hours"] == 48 and isinstance(result["sla_hours"], int)
    logged = [json.loads(line) for line in (tmp_path / "sr.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(logged) == 1
    assert logged[0]["customer_id"] == "CUST-2002" and logged[0]["request_id"] == result["request_id"]
    assert sr_service.created[0]["request_id"] == result["request_id"]


def test_every_pol_svc_006_queue_is_accepted_with_its_sla(sr_service, corpus):
    for queue, meta in corpus.queues.items():
        result = run(sr_service.raise_service_request("CUST-2000", queue, "test"))
        assert result["queue"] == queue and result["sla_hours"] == meta["sla_hours"]
    ids = [sr["request_id"] for sr in sr_service.created]
    assert len(ids) == len(set(ids)) == len(corpus.queues)


@pytest.mark.parametrize("category", ["disputes", "FRAUD", "", "Transaction dispute", "CREDIT OPS"])
def test_unrecognised_category_raises_invalid_category(sr_service, category):
    with pytest.raises(InvalidCategory):
        run(sr_service.raise_service_request("CUST-2000", category, "x"))
    assert sr_service.created == []


def test_service_request_for_unknown_customer(sr_service):
    with pytest.raises(CustomerNotFound):
        run(sr_service.raise_service_request("CUST-9999", "GENERAL", "x"))
    assert sr_service.created == []


def test_service_request_summary_is_truncated_in_the_log(sr_service):
    run(sr_service.raise_service_request("CUST-2000", "GENERAL", "x" * 2000))
    assert len(sr_service.created[0]["summary"]) == 500


def test_service_requests_need_parsed_queues():
    with pytest.raises(RuntimeError):
        ServiceRequestService({}, make_accounts())
