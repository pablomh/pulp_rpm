import pytest
import solv

from pulp_rpm.app.depsolving import Solver, module_defaults_unit_to_solvable
from pulp_rpm.app.models import Package
from pulp_rpm.tests.unit.utils.content_factory import RepoContentFactory


def test_module_defaults_link_to_their_module():
    pool = solv.Pool()
    pool.setarch()
    repo = pool.add_repo("test")

    solvable = module_defaults_unit_to_solvable(repo, {"module": "nodejs", "stream": "18"})

    assert solvable.name == "module-default:nodejs"


@pytest.mark.django_db
def test_load_order_is_pk_sorted(monkeypatch):
    with RepoContentFactory(repo_name="order-source") as repo:
        repo.add_packages(["b", "a", "c"])
    original_filter = Package.objects.filter

    def reversed_filter(*args, **kwargs):
        return original_filter(*args, **kwargs).order_by("-pk")

    monkeypatch.setattr(Package.objects, "filter", reversed_filter)
    solver = Solver()
    repo_name = solver.load_source_repo(repo.version)

    loaded = [solvable.name for solvable in solver.mapping.get_repo(repo_name).solvables]

    assert loaded == ["b", "a", "c"]
