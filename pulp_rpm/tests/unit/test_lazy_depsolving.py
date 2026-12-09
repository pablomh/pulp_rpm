"""Tests for the lazy dependency resolver."""

import uuid
from unittest import mock

import pytest
from django.db import connection
from django.db.utils import OperationalError
from django.test.utils import CaptureQueriesContext

from pulpcore.plugin.models import Content

from pulp_rpm.app import lazy_facts
from pulp_rpm.app.depsolving import Solver
from pulp_rpm.app.lazy_depsolving import Closure, _entries, resolve_lazily
from pulp_rpm.app.lazy_facts import (
    DEPENDENCY_WEIGHT,
    FILE_WEIGHT,
    WORK_UNITS_PER_BYTE,
    Fallback,
    LazyPool,
    VersionFacts,
    WorkShare,
    _accepts_row,
    _evr_matches,
    _merge_requirements,
    _requirements,
    _version_counts,
)
from pulp_rpm.app.models import Package, RpmRepository
from pulp_rpm.app.tasks.copy import copy_content
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


class _Facts:
    def __init__(self, stored_bytes):
        self.stored_bytes = stored_bytes


def _budget(stored_bytes=1_000_000, threshold=0.5, unlimited=False):
    budget = WorkShare(unlimited=unlimited, threshold=threshold)
    budget.attach([_Facts(stored_bytes)])
    return budget


def _new_dest_repo():
    repo = RpmRepository.objects.create(name=str(uuid.uuid4()))
    return repo.latest_version()


def _fill(repo, prefix, count=100):
    repo.add_packages([f"{prefix}-filler-{i}" for i in range(count)])


def _source_name(source_version):
    return "{}: version={}".format(source_version.repository.name, source_version.number)


def _compare(source_version, dest_version, selected_pks, focus_installed=True):
    source_name = _source_name(source_version)
    content = Content.objects.filter(pk__in=selected_pks)
    entries = [
        {
            "source_repo_version": source_version,
            "dest_repo_version": dest_version,
            "source_repo_name": source_name,
            "dest_version_provided": False,
            "content": content,
        }
    ]
    lazy = resolve_lazily(
        entries, focus_installed=focus_installed, budget=WorkShare(unlimited=True)
    )

    solver = Solver()
    solver.load_source_repo(source_version)
    solver.load_target_repo(dest_version)
    solver.finalize()
    full = solver.resolve_dependencies({source_name: content}, focus_installed=focus_installed)
    return lazy.get(source_name, set()), full.get(source_name, set())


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


@pytest.mark.django_db
def test_lazy_matches_full_for_a_chain():
    with RepoContentFactory(repo_name="chain-source") as repo:
        root, middle, leaf = repo.add_packages(
            ["root", "middle", "leaf"],
            metadata={
                "root": {"requires": [["middle", "", "", "", ""]]},
                "middle": {"requires": [["leaf", "", "", "", ""]]},
            },
        )
        _fill(repo, "chain")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full == {root, middle, leaf}


@pytest.mark.django_db
def test_lazy_matches_full_for_a_cycle():
    with RepoContentFactory(repo_name="cycle-source") as repo:
        root, other = repo.add_packages(
            ["root", "other"],
            metadata={
                "root": {"requires": [["other", "", "", "", ""]]},
                "other": {"requires": [["root", "", "", "", ""]]},
            },
        )
        _fill(repo, "cycle")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full == {root, other}


@pytest.mark.django_db
def test_lazy_matches_full_for_multiple_providers():
    with RepoContentFactory(repo_name="fanout-source") as repo:
        root, first, second = repo.add_packages(
            ["root", "first", "second"],
            metadata={
                "root": {"requires": [["virtual-cap", "", "", "", ""]]},
                "first": {"provides": [["virtual-cap", "EQ", "0", "1.0", "1"]]},
                "second": {"provides": [["virtual-cap", "EQ", "0", "2.0", "1"]]},
            },
        )
        _fill(repo, "fanout")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_for_a_rich_dependency():
    with RepoContentFactory(repo_name="rich-source") as repo:
        root = repo.add_packages(
            ["root"],
            metadata={"root": {"requires": [["(first and second)", "", "", "", ""]]}},
        )[0]
        first, second = repo.add_packages(["first", "second"])
        _fill(repo, "rich")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full == {root, first, second}


@pytest.mark.django_db
def test_lazy_keeps_advisory_passthrough():
    with RepoContentFactory(repo_name="advisory-source") as repo:
        root = repo.add_packages(["root"])[0]
        advisory = repo.add_advisory("ADV-1", package_names=["root"])
        _fill(repo, "advisory")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root, advisory])
    assert lazy == full
    assert advisory in lazy


@pytest.mark.django_db
def test_work_share_falls_back_on_a_dependency_heavy_provider(monkeypatch):
    provider_requires = [["cap-{}".format(i), "", "", "", ""] for i in range(6400)]
    provider_provides = [["shared-cap", "EQ", "0", "1.0", "1"]]
    with RepoContentFactory(repo_name="work-share-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["shared-cap", "", "", "", ""]]}}
        )[0]
        repo.add_packages(
            ["provider-a", "provider-b"],
            metadata={
                name: {"requires": provider_requires, "provides": provider_provides}
                for name in ("provider-a", "provider-b")
            },
        )
    source_version = repo.version
    dest_version = _new_dest_repo()

    monkeypatch.setattr(WorkShare, "set_timeout", lambda self: None)
    with mock.patch("pulp_rpm.app.lazy_facts.rpm_to_solvable") as convert:
        with pytest.raises(Fallback, match="work share exceeded"):
            resolve_lazily(
                [
                    {
                        "source_repo_version": source_version,
                        "dest_repo_version": dest_version,
                        "source_repo_name": _source_name(source_version),
                        "dest_version_provided": False,
                        "content": Content.objects.filter(pk__in=[root]),
                    }
                ]
            )
    convert.assert_not_called()


@pytest.mark.django_db
def test_small_closure_does_not_exhaust_the_work_share(monkeypatch):
    with RepoContentFactory(repo_name="small-work-share-source") as repo:
        root, leaf = repo.add_packages(
            ["root", "leaf"],
            metadata={"root": {"requires": [["leaf", "", "", "", ""]]}},
        )
        _fill(repo, "small-work-share")
    source_version = repo.version
    dest_version = _new_dest_repo()

    monkeypatch.setattr(WorkShare, "set_timeout", lambda self: None)
    solved = resolve_lazily(
        [
            {
                "source_repo_version": source_version,
                "dest_repo_version": dest_version,
                "source_repo_name": _source_name(source_version),
                "dest_version_provided": False,
                "content": Content.objects.filter(pk__in=[root]),
            }
        ]
    )
    assert solved[_source_name(source_version)] == {root, leaf}


@pytest.mark.django_db
def test_statement_timeout_falls_back(monkeypatch):
    with RepoContentFactory(repo_name="timeout-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["leaf", "", "", "", ""]]}}
        )[0]
        repo.add_packages(["leaf"])
    source_version = repo.version
    dest_version = _new_dest_repo()
    entries = [
        {
            "source_repo_version": source_version,
            "dest_repo_version": dest_version,
            "source_repo_name": _source_name(source_version),
            "dest_version_provided": False,
            "content": Content.objects.filter(pk__in=[root]),
        }
    ]

    def slow_match(self, predicate, params, budget):
        budget.set_timeout()
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(0.2)")

    monkeypatch.setattr(VersionFacts, "_match_counts", slow_match)
    with pytest.raises(Fallback, match="statement timed out"):
        resolve_lazily(entries, budget=WorkShare(threshold=1.0))


@pytest.mark.django_db
def test_lazy_matches_full_for_a_multilib_name_group():
    with RepoContentFactory(repo_name="multilib-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["lib", "", "", "", ""]]}}
        )[0]
        repo.add_packages(["lib"], metadata={"lib": {"arch": "aarch64"}})
        repo.add_packages(["lib"], metadata={"lib": {"arch": "i686"}})
        _fill(repo, "multilib")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_for_multiple_entries():
    with RepoContentFactory(repo_name="multi-a-source") as repo_a:
        root_a = repo_a.add_packages(
            ["root-a"], metadata={"root-a": {"requires": [["dep-a", "", "", "", ""]]}}
        )[0]
        dep_a = repo_a.add_packages(["dep-a"])[0]
        _fill(repo_a, "multi-a")
    with RepoContentFactory(repo_name="multi-b-source") as repo_b:
        root_b = repo_b.add_packages(
            ["root-b"], metadata={"root-b": {"requires": [["dep-b", "", "", "", ""]]}}
        )[0]
        dep_b = repo_b.add_packages(["dep-b"])[0]
        _fill(repo_b, "multi-b")

    dest_version = _new_dest_repo()
    name_a = _source_name(repo_a.version)
    name_b = _source_name(repo_b.version)
    content_a = Content.objects.filter(pk__in=[root_a])
    content_b = Content.objects.filter(pk__in=[root_b])

    lazy = resolve_lazily(
        [
            {
                "source_repo_version": repo_a.version,
                "dest_repo_version": dest_version,
                "source_repo_name": name_a,
                "dest_version_provided": False,
                "content": content_a,
            },
            {
                "source_repo_version": repo_b.version,
                "dest_repo_version": dest_version,
                "source_repo_name": name_b,
                "dest_version_provided": False,
                "content": content_b,
            },
        ],
        budget=WorkShare(unlimited=True),
    )

    solver = Solver()
    solver.load_source_repo(repo_a.version)
    solver.load_source_repo(repo_b.version)
    solver.load_target_repo(dest_version)
    solver.finalize()
    full = solver.resolve_dependencies({name_a: content_a, name_b: content_b}, focus_installed=True)

    assert lazy[name_a] == full[name_a] == {root_a, dep_a}
    assert lazy[name_b] == full[name_b] == {root_b, dep_b}


def test_entries_falls_back_for_copy_all():
    with pytest.raises(Fallback, match="copy-all is solved in full"):
        _entries([{"content": None}])


@pytest.mark.django_db
def test_advisory_only_selection_passes_through():
    with RepoContentFactory(repo_name="advisory-only") as repo:
        repo.add_packages(["root"])
        advisory = repo.add_advisory("ADV-1", package_names=["root"])
    dest_version = _new_dest_repo()
    name = _source_name(repo.version)
    entries = [
        {
            "source_repo_version": repo.version,
            "dest_repo_version": dest_version,
            "source_repo_name": name,
            "dest_version_provided": False,
            "content": Content.objects.filter(pk__in=[advisory]),
        }
    ]

    solved = resolve_lazily(entries, budget=WorkShare(unlimited=True))

    assert solved == {name: {advisory}}


def test_merge_requirements_unions_duplicate_exact_specs():
    target = {}
    _merge_requirements(target, {"cap": frozenset({("0", "1.0", "1")})})
    _merge_requirements(target, {"cap": frozenset({("0", "2.0", "1")})})

    assert target["cap"] == frozenset({("0", "1.0", "1"), ("0", "2.0", "1")})
    for version in ("1.0", "2.0"):
        row = {"name": "cap", "epoch": "0", "version": version, "release": "1", "provides": []}
        assert _accepts_row(row, target)
    row = {"name": "cap", "epoch": "0", "version": "3.0", "release": "1", "provides": []}
    assert not _accepts_row(row, target)


@pytest.mark.django_db
def test_resolve_lazily_converts_a_statement_timeout_to_fallback(monkeypatch):
    def timeout(*args, **kwargs):
        raise OperationalError("statement timeout")

    monkeypatch.setattr("pulp_rpm.app.lazy_depsolving._resolve_lazily", timeout)

    with pytest.raises(Fallback, match="statement timed out"):
        resolve_lazily([], budget=WorkShare(unlimited=True))


@pytest.mark.django_db
def test_resolve_lazily_reraises_other_operational_errors(monkeypatch):
    def failure(*args, **kwargs):
        raise OperationalError("connection lost")

    monkeypatch.setattr("pulp_rpm.app.lazy_depsolving._resolve_lazily", failure)

    with pytest.raises(OperationalError, match="connection lost"):
        resolve_lazily([], budget=WorkShare(unlimited=True))


def test_requirements_falls_back_on_an_unparseable_dependency():
    with pytest.raises(Fallback, match="unparseable dependency"):
        _requirements({"requires": [["(a and", "", "", "", ""]]})


def test_promote_falls_back_on_an_unparseable_dependency():
    closure = Closure({}, {}, {}, WorkShare(unlimited=True), None, True)

    with pytest.raises(Fallback, match="unparseable dependency"):
        closure.promote(["(a and"])


@pytest.mark.django_db
def test_copy_falls_back_to_the_full_solve(settings, monkeypatch):
    with RepoContentFactory(repo_name="copy-fallback-source") as repo:
        root, leaf = repo.add_packages(
            ["root", "leaf"], metadata={"root": {"requires": [["leaf", "", "", "", ""]]}}
        )
    dest_repo = RpmRepository.objects.create(name="copy-fallback-dest")
    name = _source_name(repo.version)
    solver = Solver()
    solver.load_source_repo(repo.version)
    solver.load_target_repo(dest_repo.latest_version())
    solver.finalize()
    expected = solver.resolve_dependencies(
        {name: Content.objects.filter(pk__in=[root])}, focus_installed=True
    )[name]
    settings.SOLVER_LAZY_LOADING = True
    monkeypatch.setattr(
        "pulp_rpm.app.tasks.copy.resolve_lazily", mock.Mock(side_effect=Fallback("nope"))
    )

    copy_content(
        [
            {
                "source_repo_version": repo.version.pk,
                "dest_repo": dest_repo.pk,
                "content": [root],
            }
        ],
        dependency_solving=True,
    )

    units = set(dest_repo.latest_version().content.values_list("pk", flat=True))
    assert units == expected == {root, leaf}


def test_promote_displaced_reopens_a_deferred_capability():
    closure = Closure({}, {}, {}, WorkShare(unlimited=True), None, True)
    closure.frontier = {"tool": None}
    closure.processed = {"tool"}
    closure.deferred = {"tool"}
    closure.installed_cover = {"tool": {"tool"}}
    closure.candidate_names = {"tool"}

    closure._promote_displaced()

    assert closure.deferred == set()
    assert closure.processed == set()
    assert closure.promoted == {"tool"}
    assert closure.frontier == {"tool": None}


@pytest.mark.django_db
def test_lazy_promotes_a_displaced_installed_provider():
    with RepoContentFactory(repo_name="displaced-source") as repo:
        root = repo.add_package(
            "root", {"requires": [["tool", "", "", "", ""], ["other", "", "", "", ""]]}
        )
        repo.add_package(
            "tool",
            {
                "version": "2.0",
                "provides": [["tool", "EQ", "0", "2.0", "1"], ["extra-cap", "", "", "", ""]],
            },
        )
        repo.add_package(
            "other",
            {"requires": [["extra-cap", "", "", "", ""]], "provides": [["other", "", "", "", ""]]},
        )
        _fill(repo, "displaced")
    with RepoContentFactory(repo_name="displaced-dest") as dest:
        dest.add_package("tool", {"version": "1.0", "provides": [["tool", "EQ", "0", "1.0", "1"]]})
        _fill(dest, "displaced-dest")
    lazy, full = _compare(repo.version, dest.version, [root])

    assert lazy == full


@pytest.mark.django_db
def test_conflicting_packages_ignores_rows_at_the_installed_version():
    with RepoContentFactory(repo_name="conflict-same-version") as repo:
        repo.add_package("foo", {"version": "2.0", "release": "1"})
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    rows = facts.conflicting_packages(
        [{"name": "foo", "epoch": "0", "version": "2.0", "release": "1"}]
    )

    assert rows == []


@pytest.mark.django_db
def test_lazy_follows_a_path_provided_as_a_package_capability():
    with RepoContentFactory(repo_name="path-provide-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["/bin/tool", "", "", "", ""]]}}
        )[0]
        tool = repo.add_packages(
            ["tool"], metadata={"tool": {"provides": [["/bin/tool", "", "", "", ""]]}}
        )[0]
        _fill(repo, "path-provide")
    dest_version = _new_dest_repo()

    lazy, full = _compare(repo.version, dest_version, [root])

    assert lazy == full == {root, tool}


@pytest.mark.django_db
def test_scan_paths_skips_already_scanned_paths_without_a_query():
    closure = Closure({}, {}, {}, WorkShare(unlimited=True), None, True)
    version = mock.Mock(pk="version-1")
    closure.scanned_paths[version.pk] = {"/bin/tool"}
    facts = mock.Mock()
    facts.path_providers.side_effect = AssertionError("should not query")

    with CaptureQueriesContext(connection) as queries:
        rows, paths = closure._scan_paths(version, facts, ["/bin/tool"], "repo", True)

    assert (rows, paths) == ([], {})
    assert len(queries) == 0


@pytest.mark.django_db
def test_lazy_pool_skips_filelists_for_unknown_solvables():
    with RepoContentFactory(repo_name="pool-orphan-file") as repo:
        repo.add_packages(["pkg"])
    name = "{}: version={}".format(repo.version.repository.name, repo.version.number)
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    pool = LazyPool([name])
    pool.add(name, facts.units_named(["pkg"]))
    pool.add(name, [], file_paths={"missing-pk": {"/bin/tool"}})

    pool._build()

    assert pool.solver.mapping.get_solvable("missing-pk", name) is None


@pytest.mark.django_db
def test_packages_for_artifacts_falls_back_on_an_unparseable_artifact():
    with RepoContentFactory(repo_name="bad-artifact-source") as repo:
        repo.add_packages(["pkg"])
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))

    with pytest.raises(Fallback, match="unparseable module artifact"):
        facts.packages_for_artifacts(["not-a-nevra"])


def test_pool_artifact_index_falls_back_on_an_unparseable_artifact():
    pool = LazyPool(["source: version=1"])
    solvable = mock.Mock()
    solvable.name = "module:mod:stream:1:ctx"
    solvable.arch = "noarch"

    with pytest.raises(Fallback, match="unparseable module artifact"):
        pool._remember_module_artifacts({"artifacts": ["not-a-nevra"]}, solvable)


@pytest.mark.django_db
def test_range_requirement_keeps_looking_up_every_build():
    with RepoContentFactory(repo_name="range-build-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["lib", "GE", "0", "1.5", None]]}}
        )[0]
        repo.add_package(
            "lib",
            {
                "version": "1.0",
                "release": "1",
                "provides": [["lib", "EQ", "0", "1.0", "1"]],
            },
        )
        newest = repo.add_package(
            "lib",
            {
                "version": "2.0",
                "release": "3",
                "provides": [["lib", "EQ", "0", "2.0", "3"]],
            },
        )
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full == {root, newest}


@pytest.mark.django_db
def test_lazy_prunes_a_capability_installed_in_the_destination():
    with RepoContentFactory(repo_name="installed-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["shared-cap", "", "", "", ""]]}}
        )[0]
        repo.add_packages(
            ["source-provider"],
            metadata={"source-provider": {"provides": [["shared-cap", "EQ", "0", "2.0", "1"]]}},
        )
        _fill(repo, "installed")
    source_version = repo.version

    with RepoContentFactory(repo_name="installed-dest") as dest_repo:
        dest_repo.add_packages(
            ["installed-provider"],
            metadata={"installed-provider": {"provides": [["shared-cap", "EQ", "0", "1.0", "1"]]}},
        )
        _fill(dest_repo, "installed-dest")
    dest_version = dest_repo.version

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_for_an_installed_package_with_a_source_only_dependency():
    with RepoContentFactory(repo_name="dontfix-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["installed-pkg", "", "", "", ""]]}}
        )[0]
        repo.add_packages(["needed"])
        _fill(repo, "dontfix")
    source_version = repo.version

    with RepoContentFactory(repo_name="dontfix-dest") as dest_repo:
        dest_repo.add_packages(
            ["installed-pkg"],
            metadata={"installed-pkg": {"requires": [["needed", "", "", "", ""]]}},
        )
        _fill(dest_repo, "dontfix-dest")
    dest_version = dest_repo.version

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_prunes_installed_provider_but_not_in_upgrade_mode():
    with RepoContentFactory(repo_name="upgrade-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["tool", "", "", "", ""]]}}
        )[0]
        newer = repo.add_packages(["tool"], metadata={"tool": {"version": "2.0"}})[0]
        _fill(repo, "upgrade")
    source_version = repo.version

    with RepoContentFactory(repo_name="upgrade-dest") as dest_repo:
        dest_repo.add_packages(["tool"], metadata={"tool": {"version": "1.0"}})
        _fill(dest_repo, "upgrade-dest")
    dest_version = dest_repo.version

    lazy, full = _compare(source_version, dest_version, [root], focus_installed=True)
    assert lazy == full

    lazy, full = _compare(source_version, dest_version, [root], focus_installed=False)
    assert lazy == full
    assert newer in lazy


@pytest.mark.django_db
def test_lazy_promotes_a_versioned_requirement_covered_by_an_older_installed_package():
    with RepoContentFactory(repo_name="versioned-source") as repo:
        bar = repo.add_packages(
            ["bar"], metadata={"bar": {"requires": [["foo", "GE", "0", "2.0", "1"]]}}
        )[0]
        newer = repo.add_packages(
            ["foo"],
            metadata={
                "foo": {
                    "version": "2.0",
                    "provides": [["foo", "EQ", "0", "2.0", "1"]],
                }
            },
        )[0]
        _fill(repo, "versioned")
    source_version = repo.version

    with RepoContentFactory(repo_name="versioned-dest") as dest_repo:
        dest_repo.add_packages(
            ["foo"],
            metadata={
                "foo": {
                    "version": "1.0",
                    "provides": [["foo", "EQ", "0", "1.0", "1"]],
                }
            },
        )
        _fill(dest_repo, "versioned-dest")
    dest_version = dest_repo.version

    lazy, full = _compare(source_version, dest_version, [bar])
    assert lazy == full
    assert newer in lazy


@pytest.mark.django_db
def test_lazy_matches_full_when_a_selected_package_implicitly_obsoletes_an_installed_one():
    with RepoContentFactory(repo_name="nonmodular-obsolete-source") as repo:
        selected = repo.add_package(
            "foo",
            {
                "version": "2",
                "release": "1",
                "provides": [["foo", "EQ", "0", "2", "1"]],
            },
        )
    with RepoContentFactory(repo_name="nonmodular-obsolete-dest") as dest_repo:
        dest_repo.add_package(
            "foo",
            {
                "version": "1",
                "release": "1",
                "provides": [["foo", "EQ", "0", "1", "1"]],
            },
        )
        dest_repo.add_package(
            "bar",
            {
                "requires": [["foo", "EQ", "0", "1", "1"]],
                "provides": [["bar", "", "", "", ""]],
            },
        )
    lazy, full = _compare(repo.version, dest_repo.version, [selected])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_when_a_selected_package_implicitly_obsoletes_a_soname_owner():
    with RepoContentFactory(repo_name="nonmodular-soname-source") as repo:
        selected = repo.add_package(
            "foo",
            {
                "version": "2",
                "release": "1",
                "provides": [
                    ["foo", "EQ", "0", "2", "1"],
                    ["libfoo.so.2()(64bit)", "", "", "", ""],
                ],
            },
        )
    with RepoContentFactory(repo_name="nonmodular-soname-dest") as dest_repo:
        dest_repo.add_package(
            "foo",
            {
                "version": "1",
                "release": "1",
                "provides": [
                    ["foo", "EQ", "0", "1", "1"],
                    ["libfoo.so.1()(64bit)", "", "", "", ""],
                ],
            },
        )
        dest_repo.add_package(
            "bar",
            {
                "requires": [["libfoo.so.1()(64bit)", "", "", "", ""]],
                "provides": [["bar", "", "", "", ""]],
            },
        )
    lazy, full = _compare(repo.version, dest_repo.version, [selected])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_when_a_dependency_implicitly_obsoletes_an_installed_package():
    with RepoContentFactory(repo_name="nonmodular-dependency-source") as repo:
        root = repo.add_package("root", {"requires": [["foo", "EQ", "0", "2", "1"]]})
        repo.add_package(
            "foo",
            {
                "version": "2",
                "release": "1",
                "provides": [["foo", "EQ", "0", "2", "1"]],
            },
        )
    with RepoContentFactory(repo_name="nonmodular-dependency-dest") as dest_repo:
        dest_repo.add_package(
            "foo",
            {
                "version": "1",
                "release": "1",
                "provides": [["foo", "EQ", "0", "1", "1"]],
            },
        )
        dest_repo.add_package(
            "bar",
            {
                "requires": [["foo", "EQ", "0", "1", "1"]],
                "provides": [["bar", "", "", "", ""]],
            },
        )
    lazy, full = _compare(repo.version, dest_repo.version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_follows_a_file_requirement():
    with RepoContentFactory(repo_name="file-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["/bin/tool", "", "", "", ""]]}}
        )[0]
        repo.add_packages(
            ["tool"],
            metadata={"tool": {"files": [["file", "/bin/", "tool"]]}},
        )
        _fill(repo, "file")
    source_version = repo.version
    with RepoContentFactory(repo_name="file-dest") as dest_repo:
        _fill(dest_repo, "file-dest")
    dest_version = dest_repo.version

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_path_entry_attached_to_an_owner_already_loaded_by_name():
    with RepoContentFactory(repo_name="loaded-owner-source") as repo:
        root = repo.add_packages(
            ["root"],
            metadata={"root": {"requires": [["early", "", "", "", ""], ["leaf", "", "", "", ""]]}},
        )[0]
        early = repo.add_packages(
            ["early"], metadata={"early": {"files": [["file", "/path/", "early"]]}}
        )[0]
        leaf = repo.add_packages(
            ["leaf"], metadata={"leaf": {"requires": [["/path/early", "", "", "", ""]]}}
        )[0]
        _fill(repo, "loaded-owner")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full == {root, early, leaf}


@pytest.mark.django_db
def test_paths_discovered_in_two_name_waves_scan_each_version_once():
    with RepoContentFactory(repo_name="deferred-paths-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["a", "", "", "", ""]]}}
        )[0]
        a = repo.add_packages(
            ["a"],
            metadata={
                "a": {
                    "requires": [
                        ["b", "", "", "", ""],
                        ["/path/one", "", "", "", ""],
                    ]
                }
            },
        )[0]
        b = repo.add_packages(["b"], metadata={"b": {"requires": [["/path/two", "", "", "", ""]]}})[
            0
        ]
        one = repo.add_packages(["one"], metadata={"one": {"files": [["file", "/path/", "one"]]}})[
            0
        ]
        two = repo.add_packages(["two"], metadata={"two": {"files": [["file", "/path/", "two"]]}})[
            0
        ]
        _fill(repo, "deferred-paths")
    source_version = repo.version
    dest_version = _new_dest_repo()

    with mock.patch.object(
        VersionFacts,
        "path_providers",
        autospec=True,
        wraps=VersionFacts.path_providers,
    ) as scans:
        lazy, full = _compare(source_version, dest_version, [root])

    assert lazy == full == {root, a, b, one, two}
    source_scans = [call for call in scans.call_args_list if call[0][0].package_count]
    assert len(source_scans) == 1


@pytest.mark.django_db
def test_lazy_pool_contains_modules_and_defaults():
    with RepoContentFactory(repo_name="pool-modules") as repo:
        _, module_pks = repo.add_modulemds(["mod"])
        default_pk = repo.add_modulemd_defaults("mod", "stream0")
    name = "{}: version={}".format(repo.version.repository.name, repo.version.number)
    facts = VersionFacts(repo.version, WorkShare(unlimited=True))
    pool = LazyPool([name])
    pool.add(name, facts.modules(), kind="modules")
    pool.add(name, facts.module_defaults(), kind="defaults")

    pool._build()

    assert pool.solver.mapping.get_solvable(module_pks[0], name) is not None
    assert pool.solver.mapping.get_solvable(default_pk, name) is not None


@pytest.mark.django_db
def test_lazy_matches_full_for_modular_versions():
    with RepoContentFactory(repo_name="module-source") as repo:
        root = repo.add_packages(["root"])[0]
        repo.add_modulemds(["testmodule"])
        _fill(repo, "module")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_module_selection_installs_its_artifacts():
    with RepoContentFactory(repo_name="module-artifact-source") as repo:
        package_pk = repo.add_packages(["artifact-pkg"])[0]
        _, module_pks = repo.add_modulemds(
            ["artifact-mod"],
            metadata={"artifact-mod": {"artifacts": ["artifact-pkg-1.0-1.noarch"]}},
        )
        _fill(repo, "module-artifact")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [module_pks[0]])
    assert lazy == full
    assert {package_pk, module_pks[0]} <= lazy


@pytest.mark.django_db
def test_lazy_module_dependency_installs_the_other_module():
    with RepoContentFactory(repo_name="module-dep-source") as repo:
        _, module_pks = repo.add_modulemds(
            ["module-a", "module-b"],
            metadata={"module-a": {"dependencies": [{"requires": {"module-b": ["stream0"]}}]}},
        )
        _fill(repo, "module-dep")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [module_pks[0]])
    assert lazy == full
    assert set(module_pks) <= lazy


@pytest.mark.django_db
def test_lazy_links_a_modular_package_pulled_as_a_provider():
    with RepoContentFactory(repo_name="modular-provider-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["artifact-pkg", "", "", "", ""]]}}
        )[0]
        repo.add_packages(["artifact-pkg"])
        _, module_pks = repo.add_modulemds(
            ["provider-mod"],
            metadata={"provider-mod": {"artifacts": ["artifact-pkg-1.0-1.noarch"]}},
        )
        _fill(repo, "modular-provider")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full
    assert module_pks[0] in lazy


@pytest.mark.django_db
def test_lazy_matches_full_for_a_modular_package_in_a_module_destination():
    with RepoContentFactory(repo_name="modular-conflict-source") as repo:
        artifact = repo.add_packages(
            ["artifact"], metadata={"artifact": {"version": "1.0", "release": "1"}}
        )[0]
        Package.objects.filter(pk=artifact).update(is_modular=True)
        repo.add_modulemds(
            ["mod"],
            metadata={
                "mod": {
                    "stream": "stream0",
                    "context": "c0",
                    "artifacts": ["artifact-1.0-1.noarch"],
                }
            },
        )
    source_version = repo.version
    with RepoContentFactory(repo_name="modular-conflict-dest") as dest_repo:
        dest_repo.add_packages(
            ["artifact"], metadata={"artifact": {"version": "0.5", "release": "1"}}
        )
        dest_repo.add_modulemds(
            ["mod"],
            metadata={
                "mod": {
                    "stream": "stream0",
                    "context": "c0",
                    "artifacts": ["artifact-1.0-1.noarch"],
                }
            },
        )
    lazy, full = _compare(source_version, dest_repo.version, [artifact])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_with_multiple_module_versions():
    with RepoContentFactory(repo_name="modular-multi-source") as repo:
        artifacts = repo.add_packages(
            ["artifact0", "artifact1"],
            metadata={
                "artifact0": {"version": "1.0", "release": "1"},
                "artifact1": {"version": "2.0", "release": "1"},
            },
        )
        Package.objects.filter(pk__in=artifacts).update(is_modular=True)
        repo.add_modulemds(
            ["mod"],
            metadata={
                "mod": {
                    "stream": "stream0",
                    "version": "1",
                    "context": "c0",
                    "artifacts": ["artifact0-1.0-1.noarch"],
                }
            },
        )
        repo.add_modulemds(
            ["mod"],
            metadata={
                "mod": {
                    "stream": "stream1",
                    "version": "2",
                    "context": "c1",
                    "artifacts": ["artifact1-2.0-1.noarch"],
                }
            },
        )
    source_version = repo.version
    with RepoContentFactory(repo_name="modular-multi-dest") as dest_repo:
        dest_repo.add_modulemds(
            ["mod"],
            metadata={
                "mod": {
                    "stream": "stream0",
                    "version": "1",
                    "context": "c0",
                    "artifacts": ["artifact0-1.0-1.noarch"],
                }
            },
        )
    lazy, full = _compare(source_version, dest_repo.version, artifacts)
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_when_source_and_destination_share_a_module():
    with RepoContentFactory(repo_name="shared-module-source") as repo:
        artifact = repo.add_packages(["shared-artifact"])[0]
        _, module_pks = repo.add_modulemds(
            ["shared-mod"],
            metadata={"shared-mod": {"artifacts": ["shared-artifact-1.0-1.noarch"]}},
        )
    source_version = repo.version
    dest_repo = RpmRepository.objects.create(name="shared-module-dest")
    with dest_repo.new_version() as version:
        version.add_content(Content.objects.filter(pk__in=[module_pks[0]]))
    dest_version = dest_repo.latest_version()

    lazy, full = _compare(source_version, dest_version, [module_pks[0]])
    assert lazy == full == {module_pks[0], artifact}


@pytest.mark.django_db
def test_lazy_matches_full_for_modules_installed_in_the_destination():
    with RepoContentFactory(repo_name="dest-module-source") as repo:
        root = repo.add_packages(
            ["root"], metadata={"root": {"requires": [["dest-cap", "", "", "", ""]]}}
        )[0]
        _fill(repo, "dest-module")
    source_version = repo.version

    with RepoContentFactory(repo_name="dest-module-dest") as dest_repo:
        dest_repo.add_packages(
            ["dest-artifact"],
            metadata={"dest-artifact": {"provides": [["dest-cap", "EQ", "0", "1.0", "1"]]}},
        )
        dest_repo.add_modulemds(
            ["dest-mod"],
            metadata={"dest-mod": {"artifacts": ["dest-artifact-1.0-1.noarch"]}},
        )
        _fill(dest_repo, "dest-module-dest")
    dest_version = dest_repo.version

    lazy, full = _compare(source_version, dest_version, [root])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_matches_full_with_module_defaults():
    with RepoContentFactory(repo_name="module-defaults-source") as repo:
        _, module_pks = repo.add_modulemds(["default-mod"])
        default_pk = repo.add_modulemd_defaults("default-mod", "stream0")
        _fill(repo, "module-defaults")
    source_version = repo.version
    dest_version = _new_dest_repo()

    lazy, full = _compare(source_version, dest_version, [module_pks[0], default_pk])
    assert lazy == full


@pytest.mark.django_db
def test_lazy_falls_back_for_mixed_module_and_package_selection():
    with RepoContentFactory(repo_name="mixed-source") as repo:
        package_pk = repo.add_packages(["root"])[0]
        _, module_pks = repo.add_modulemds(["mod"])
    with RepoContentFactory(repo_name="mixed-dest") as dest:
        dest.add_packages(["installed"])
    entries = [
        {
            "source_repo_version": repo.version,
            "dest_repo_version": dest.version,
            "source_repo_name": _source_name(repo.version),
            "dest_version_provided": False,
            "content": Content.objects.filter(pk__in=[package_pk, module_pks[0]]),
        }
    ]

    with pytest.raises(Fallback, match="mixed module and package selection"):
        resolve_lazily(entries, budget=WorkShare(unlimited=True))
