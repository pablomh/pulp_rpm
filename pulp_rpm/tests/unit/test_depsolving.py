import solv

from pulp_rpm.app.depsolving import module_defaults_unit_to_solvable


def test_module_defaults_link_to_their_module():
    pool = solv.Pool()
    pool.setarch()
    repo = pool.add_repo("test")

    solvable = module_defaults_unit_to_solvable(repo, {"module": "nodejs", "stream": "18"})

    assert solvable.name == "module-default:nodejs"
