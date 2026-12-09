"""Tests for the lazy dependency resolver."""

from unittest import mock

import pytest

from pulp_rpm.app.lazy_facts import (
    DEPENDENCY_WEIGHT,
    FILE_WEIGHT,
    WORK_UNITS_PER_BYTE,
    Fallback,
    WorkShare,
)


class _Facts:
    def __init__(self, stored_bytes):
        self.stored_bytes = stored_bytes


def _budget(stored_bytes=1_000_000, threshold=0.5, unlimited=False):
    budget = WorkShare(unlimited=unlimited, threshold=threshold)
    budget.attach([_Facts(stored_bytes)])
    return budget


def test_work_share_totals_stored_bytes():
    budget = WorkShare()
    budget.attach([_Facts(1_000_000), _Facts(500_000)])

    assert budget.total_units == pytest.approx(1_500_000 * WORK_UNITS_PER_BYTE)


def test_work_share_rejects_projected_work_over_the_threshold():
    budget = _budget()
    budget.spent = budget.total_units * 0.4

    budget.check(budget.total_units * 0.05)
    with pytest.raises(Fallback, match="work share exceeded"):
        budget.check(budget.total_units * 0.2)


def test_unlimited_work_share_never_rejects():
    budget = _budget(unlimited=True)
    budget.spent = budget.total_units * 10

    budget.check(budget.total_units * 10)
    assert budget.limit() is None
    budget.set_timeout()


def test_work_share_limit_uses_the_remaining_budget():
    budget = _budget()
    budget.spent = budget.total_units * 0.25

    remaining = budget.total_units * budget.threshold - budget.spent

    assert budget.limit() == max(1, int(remaining / min(DEPENDENCY_WEIGHT, FILE_WEIGHT)))


def test_work_share_limit_is_at_least_one():
    budget = _budget()
    budget.spent = budget.total_units * budget.threshold

    assert budget.limit() == 1


def test_work_share_sets_the_statement_timeout_from_the_total_budget(monkeypatch):
    budget = _budget()
    cursor = mock.MagicMock()
    manager = mock.MagicMock()
    manager.__enter__.return_value = cursor
    monkeypatch.setattr(
        "pulp_rpm.app.lazy_facts.connection.cursor", mock.MagicMock(return_value=manager)
    )

    budget.set_timeout()

    cursor.execute.assert_called_once_with(
        "SET LOCAL statement_timeout = %s", [max(1, int(budget.total_units * 1000))]
    )


def test_work_share_rejects_an_empty_budget():
    budget = WorkShare()
    budget.attach([])

    with pytest.raises(Fallback, match="work share exceeded"):
        budget.set_timeout()
