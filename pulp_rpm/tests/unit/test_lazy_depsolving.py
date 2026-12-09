"""Tests for the lazy dependency resolver."""

from unittest import mock

import pytest

from pulp_rpm.app import lazy_facts
from pulp_rpm.app.lazy_facts import (
    DEPENDENCY_WEIGHT,
    FILE_WEIGHT,
    WORK_UNITS_PER_BYTE,
    Fallback,
    LazyPool,
    VersionFacts,
    WorkShare,
    _evr_matches,
    _version_counts,
)
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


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


@pytest.mark.django_db
def test_units_named_returns_only_the_requested_names():
    with RepoContentFactory(repo_name="facts-named") as repo:
        repo.add_packages(["first", "second"])
        wanted = repo.add_packages(["wanted"])[0]
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.units_named(["wanted"])

    assert [row["pk"] for row in rows] == [wanted]


@pytest.mark.django_db
def test_fetched_rows_decode_dependency_json():
    with RepoContentFactory(repo_name="facts-json") as repo:
        repo.add_packages(["root"], metadata={"root": {"requires": [["leaf", "", "", "", ""]]}})
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    row = facts.units_named(["root"])[0]

    assert row["requires"] == [["leaf", "", "", "", ""]]
    assert row["provides"] == []


@pytest.mark.django_db
def test_stored_bytes_and_content_ids_cover_the_version():
    with RepoContentFactory(repo_name="facts-bytes") as repo:
        first = repo.add_packages(["first"])[0]
        repo.add_packages(["second"])
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    assert facts.package_count == 2
    assert facts.stored_bytes > 0
    assert first in facts.content_ids


@pytest.mark.django_db
def test_providers_matches_package_names_and_explicit_provides():
    with RepoContentFactory(repo_name="facts-providers") as repo:
        by_name = repo.add_packages(["virtual-cap"])[0]
        provider = repo.add_packages(
            ["provider"], metadata={"provider": {"provides": [["other-cap", "", "", "", ""]]}}
        )[0]
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.providers(["virtual-cap", "other-cap"])

    assert sorted(row["pk"] for row in rows) == sorted([by_name, provider])


@pytest.mark.django_db
def test_providers_filters_to_exact_versions():
    with RepoContentFactory(repo_name="facts-eq") as repo:
        repo.add_package(
            "lib",
            {"version": "1.0", "release": "1", "provides": [["lib", "EQ", "0", "1.0", "1"]]},
        )
        newest = repo.add_package(
            "lib",
            {"version": "2.0", "release": "1", "provides": [["lib", "EQ", "0", "2.0", "1"]]},
        )
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.providers(["lib"], {"lib": frozenset({("0", "2.0", "1")})})

    assert [row["pk"] for row in rows] == [newest]


@pytest.mark.django_db
def test_domain_wide_provider_lookup_filters_to_the_version(monkeypatch):
    with RepoContentFactory(repo_name="domain-filter-source") as repo:
        provider = repo.add_package("lib", {"version": "2.0", "release": "1"})
    with RepoContentFactory(repo_name="domain-filter-other") as other:
        other.add_package("lib", {"version": "1.0", "release": "1"})
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    monkeypatch.setattr(lazy_facts, "DOMAIN_LOOKUP_MIN_PACKAGES", 0)
    monkeypatch.setattr(lazy_facts, "SCOPED_LOOKUP_MAX_PACKAGES", 0)

    rows = facts.providers(["lib"])

    assert [row["pk"] for row in rows] == [provider]


def test_evr_matches_treats_a_missing_epoch_as_zero():
    assert _evr_matches(None, "2.0", "1", ("0", "2.0", "1"))
    assert _evr_matches("0", "2.0", "1", ("0", "2.0", "1"))
    assert not _evr_matches(None, "2.0", "1", ("1", "2.0", "1"))


def test_evr_matches_ignores_the_release_when_the_spec_has_none():
    assert _evr_matches("0", "2.0", "anything", ("0", "2.0", ""))
    assert not _evr_matches("0", "1.0", "1", ("0", "2.0", ""))


@pytest.mark.django_db
def test_providers_accepts_an_unversioned_provide_for_a_versioned_requirement():
    with RepoContentFactory(repo_name="facts-unversioned-provide") as repo:
        provider = repo.add_packages(
            ["provider"], metadata={"provider": {"provides": [["virtual-cap", "", "", "", ""]]}}
        )[0]
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.providers(["virtual-cap"], {"virtual-cap": frozenset({("0", "9.9", "1")})})

    assert [row["pk"] for row in rows] == [provider]


@pytest.mark.django_db
def test_providers_accepts_a_non_eq_provide():
    with RepoContentFactory(repo_name="facts-non-eq-provide") as repo:
        provider = repo.add_packages(
            ["provider"],
            metadata={"provider": {"provides": [["virtual-cap", "GE", "0", "1.0", "1"]]}},
        )[0]
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.providers(["virtual-cap"], {"virtual-cap": frozenset({("0", "9.9", "1")})})

    assert [row["pk"] for row in rows] == [provider]


@pytest.mark.django_db
def test_providers_accepts_a_self_provide_by_name():
    with RepoContentFactory(repo_name="facts-self-provide") as repo:
        repo.add_package("lib", {"version": "1.0", "release": "1"})
        newest = repo.add_package("lib", {"version": "2.0", "release": "1"})
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.providers(["lib"], {"lib": frozenset({("0", "2.0", "1")})})

    assert [row["pk"] for row in rows] == [newest]


def test_version_counts_requires_content_counts():
    with pytest.raises(Fallback, match="no content counts"):
        _version_counts(mock.Mock(counts=None))


@pytest.mark.django_db
def test_middle_lookup_shape_returns_the_same_rows(monkeypatch):
    with RepoContentFactory(repo_name="facts-middle-shape") as repo:
        first = repo.add_packages(
            ["first"], metadata={"first": {"provides": [["cap", "", "", "", ""]]}}
        )[0]
        second = repo.add_packages(
            ["second"], metadata={"second": {"provides": [["cap", "", "", "", ""]]}}
        )[0]
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    expected = sorted(row["pk"] for row in facts.providers(["cap"]))
    monkeypatch.setattr(lazy_facts, "SCOPED_LOOKUP_MAX_PACKAGES", 0)
    monkeypatch.setattr(lazy_facts, "DOMAIN_LOOKUP_MIN_PACKAGES", 10**9)

    middle = sorted(row["pk"] for row in facts.providers(["cap"]))

    assert middle == expected == sorted([first, second])


@pytest.mark.django_db
def test_provider_lookup_falls_back_when_the_sql_limit_is_reached(monkeypatch):
    with RepoContentFactory(repo_name="facts-limit") as repo:
        repo.add_packages(
            ["first", "second"],
            metadata={
                "first": {"provides": [["cap", "", "", "", ""]]},
                "second": {"provides": [["cap", "", "", "", ""]]},
            },
        )
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    monkeypatch.setattr(WorkShare, "limit", lambda self: 1)

    with pytest.raises(Fallback, match="work share exceeded"):
        facts.providers(["cap"])


@pytest.mark.django_db
def test_providers_returns_empty_when_nothing_provides():
    with RepoContentFactory(repo_name="facts-missing") as repo:
        repo.add_packages(["unrelated"])
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    assert facts.providers(["missing-cap"]) == []
    assert facts.providers(["missing-cap"], {"missing-cap": frozenset({("0", "1.0", "1")})}) == []


@pytest.mark.django_db
def test_batched_provider_lookup_merges_matches(monkeypatch):
    with RepoContentFactory(repo_name="batched-provider-source") as repo:
        first, second = repo.add_packages(
            ["first", "second"],
            metadata={
                "first": {"provides": [["capability", "", "", "", ""]]},
                "second": {"provides": [["other-capability", "", "", "", ""]]},
            },
        )
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    monkeypatch.setattr(lazy_facts, "DOMAIN_LOOKUP_MIN_PACKAGES", 0)
    monkeypatch.setattr(lazy_facts, "SCOPED_LOOKUP_MAX_PACKAGES", 0)
    monkeypatch.setattr(lazy_facts, "PROVIDER_BATCH_SIZE", 1)

    rows = facts.providers(["capability", "other-capability"])

    assert sorted(row["pk"] for row in rows) == sorted([first, second])


@pytest.mark.django_db
def test_lazy_pool_builds_packages_in_pk_order():
    with RepoContentFactory(repo_name="pool-order") as repo:
        repo.add_packages(["b", "a", "c"])
    name = "{}: version={}".format(repo.version.repository.name, repo.version.number)
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    rows = facts.units_named(["a", "b", "c"])
    pool = LazyPool([name])
    pool.add(name, rows)

    pool._build()

    loaded = [solvable.name for solvable in pool.solver.mapping.get_repo(name).solvables]
    expected = [row["name"] for row in sorted(rows, key=lambda row: row["pk"])]
    assert loaded == expected


@pytest.mark.django_db
def test_lazy_pool_solves_the_selected_package():
    with RepoContentFactory(repo_name="pool-solve") as repo:
        root, leaf = repo.add_packages(
            ["root", "leaf"], metadata={"root": {"requires": [["leaf", "", "", "", ""]]}}
        )
    name = "{}: version={}".format(repo.version.repository.name, repo.version.number)
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    rows = facts.units_named(["root", "leaf"])
    pool = LazyPool([name])
    pool.add(name, rows)

    solver, problems = pool.solve({name: {root}}, focus_installed=True)
    solved = pool.solver._result(solver, problems, {})

    assert solved[name] == {root, leaf}
