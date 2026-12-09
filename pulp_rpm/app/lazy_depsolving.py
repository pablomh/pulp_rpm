import collections
import logging

import solv
from django.db import transaction
from django.db.utils import OperationalError

from pulpcore.plugin.models import Content

from pulp_rpm.app.capabilities import (
    NATIVE_ARCHES,
    capability_lookup_names,
    dependency_capabilities,
    is_rich_dependency,
)
from pulp_rpm.app.depsolving import COMBINED_TARGET_REPO_NAME
from pulp_rpm.app.lazy_facts import (
    DEPENDENCY_WEIGHT,
    FILE_WEIGHT,
    LAZY_RPM_FIELDS,
    Fallback,
    LazyPool,
    VersionFacts,
    WorkShare,
    _merge_requirements,
    _requirements,
)
from pulp_rpm.app.models import Modulemd, Package
from pulp_rpm.app.sql_utils import safe_in

logger = logging.getLogger(__name__)


def missing_capabilities(problems):
    missing = set()
    rule_types = (
        solv.Solver.SOLVER_RULE_JOB_NOTHING_PROVIDES_DEP,
        solv.Solver.SOLVER_RULE_JOB_UNKNOWN_PACKAGE,
        solv.Solver.SOLVER_RULE_PKG_NOTHING_PROVIDES_DEP,
        solv.Solver.SOLVER_RULE_PKG_REQUIRES,
    )
    for problem in problems:
        for rule in problem.findallproblemrules():
            for info in rule.allinfos() or [rule.info()]:
                if info and info.type in rule_types and info.dep:
                    dependency = str(info.dep)
                    missing.add(
                        dependency if is_rich_dependency(dependency) else dependency.split()[0]
                    )
    return missing


def _name_groups(loaded_arches, seeded, focus_installed):
    return {
        name
        for name, arches in loaded_arches.items()
        if name not in seeded
        and (not focus_installed or any(arch not in NATIVE_ARCHES for arch in arches))
    }


def _entries(entries):
    source_versions = {}
    dest_versions = {}
    passthrough = collections.defaultdict(set)
    selected_packages = collections.defaultdict(set)
    selected_modules = collections.defaultdict(set)
    for entry in entries:
        content = entry["content"]
        if content is None:
            raise Fallback("copy-all is solved in full")
        source = entry["source_repo_version"]
        dest = entry["dest_repo_version"]
        source_name = entry["source_repo_name"]
        source_versions[source_name], dest_versions[dest.pk] = source, dest
        package_type = Package.get_pulp_type()
        module_type = Modulemd.get_pulp_type()
        for pk, pulp_type in content.values_list("pk", "pulp_type"):
            passthrough[source_name].add(pk)
            if pulp_type == package_type:
                selected_packages[source_name].add(pk)
            elif pulp_type == module_type:
                selected_modules[source_name].add(pk)
    return source_versions, dest_versions, passthrough, selected_packages, selected_modules


class Closure:
    def __init__(self, source_versions, dest_versions, facts, budget, pool, focus_installed):
        self.source_versions = source_versions
        self.dest_versions = list(dest_versions.values())
        self.facts = facts
        self.budget = budget
        self.pool = pool
        self.focus_installed = focus_installed
        self.frontier = {}
        self.processed = set()
        self.deferred = set()
        self.promoted = set()
        self.installed_cover = collections.defaultdict(set)
        self.candidate_names = set()
        self.loaded_arches = {}
        self.seeded = set()
        self.scanned_paths = collections.defaultdict(set)
        self.jobs = collections.defaultdict(set)
        self.module_rows = {}

    def _admit(self, repo_name, rows, candidate=True, file_paths=None):
        dependencies = sum(len(row["requires"] or ()) + len(row["provides"] or ()) for row in rows)
        file_entries = sum(len(paths) for paths in (file_paths or {}).values())
        work = dependencies * DEPENDENCY_WEIGHT + file_entries * FILE_WEIGHT
        self.pool.add(repo_name, rows, file_paths)
        if repo_name != COMBINED_TARGET_REPO_NAME:
            for dest in self.dest_versions:
                if self.facts[dest.pk].package_count:
                    conflict_rows = self.facts[dest.pk].conflicting_packages(rows)
                    self._admit(COMBINED_TARGET_REPO_NAME, conflict_rows, candidate=False)
        if candidate:
            self.budget.check(work)
            self.budget.spent += work
            for row in rows:
                self.loaded_arches.setdefault(row["name"], set()).add(row["arch"] or "noarch")
            self.candidate_names.update(row["name"] for row in rows)
            for row in rows:
                _merge_requirements(self.frontier, _requirements(row))

    def seed_modules(self):
        for source_name, source in self.source_versions.items():
            rows = self.facts[source.pk].modules()
            self.module_rows[source.pk] = rows
            self.pool.add(source_name, rows, kind="modules")
        for dest in self.dest_versions:
            rows = self.facts[dest.pk].modules()
            self.module_rows[dest.pk] = rows
            self.pool.add(COMBINED_TARGET_REPO_NAME, rows, kind="modules")
        self.pool.solver._pool.createwhatprovides()
        for source_name, source in self.source_versions.items():
            self.pool.add(source_name, self.facts[source.pk].module_defaults(), kind="defaults")
        for dest in self.dest_versions:
            self.pool.add(
                COMBINED_TARGET_REPO_NAME, self.facts[dest.pk].module_defaults(), kind="defaults"
            )

    def _selected_artifacts(self, selected_modules):
        artifacts = set()
        pks = set().union(*selected_modules.values())
        for rows in self.module_rows.values():
            for row in rows:
                if row["pk"] in pks:
                    artifacts.update(row.get("artifacts") or ())
        return artifacts

    def seed_selection(self, selected_packages, selected_modules):
        for source_name, pks in selected_packages.items():
            self.jobs[source_name].update(pks)
        for source_name, pks in selected_modules.items():
            self.jobs[source_name].update(pks)
            artifacts = self._selected_artifacts({source_name: pks})
            self._admit(
                source_name,
                self.facts[self.source_versions[source_name].pk].packages_for_artifacts(artifacts),
            )
        for source_name, pks in selected_packages.items():
            selected = Content.objects.filter(safe_in("pk", pks), pulp_type=Package.get_pulp_type())
            rows = list(
                Package.objects.filter(pk__in=selected.values("pk")).values(*LAZY_RPM_FIELDS)
            )
            self._admit(source_name, rows)
        installed_artifacts = self._selected_artifacts(selected_modules)
        for dest in self.dest_versions:
            rows = self.facts[dest.pk].packages_for_artifacts(installed_artifacts)
            self._admit(COMBINED_TARGET_REPO_NAME, rows, candidate=False)

    def _scan_paths(self, version, facts, paths, repo_name, candidate):
        new_paths = [path for path in paths if path not in self.scanned_paths[version.pk]]
        if not new_paths:
            return [], {}
        rows, file_paths = facts.path_providers(new_paths)
        self.scanned_paths[version.pk].update(new_paths)
        self._admit(repo_name, rows, candidate=candidate, file_paths=file_paths)
        return rows, file_paths

    def _cover(self, caps, rows, owned_paths=None):
        for row in rows:
            names = {row["name"]} | {
                provide[0] for provide in row["provides"] or () if provide and provide[0]
            }
            owned = (owned_paths or {}).get(row["pk"], ())
            for cap in caps:
                if cap in names or cap in owned:
                    self.installed_cover[cap].add(row["name"])

    def _split_needed(self, caps):
        needed = set()
        for cap in caps:
            cover = self.installed_cover.get(cap)
            if (
                self.focus_installed
                and cap not in self.promoted
                and cover
                and not (cover & self.candidate_names)
            ):
                self.deferred.add(cap)
            else:
                needed.add(cap)
        return needed

    def _name_wave(self, caps):
        versions = {cap: self.frontier[cap] for cap in caps if self.frontier.get(cap)}
        for dest in self.dest_versions:
            rows = self.facts[dest.pk].providers(caps, versions)
            self._admit(COMBINED_TARGET_REPO_NAME, rows, candidate=False)
            self._cover(caps, rows)
        needed = self._split_needed(caps)
        for source_name, source in self.source_versions.items():
            self._admit(
                source_name,
                self.facts[source.pk].providers(
                    sorted(needed), {cap: versions[cap] for cap in needed if cap in versions}
                ),
            )
        pending = _name_groups(self.loaded_arches, self.seeded, self.focus_installed)
        if pending:
            for source_name, source in self.source_versions.items():
                self._admit(source_name, self.facts[source.pk].units_named(sorted(pending)))
            for dest in self.dest_versions:
                self._admit(
                    COMBINED_TARGET_REPO_NAME,
                    self.facts[dest.pk].units_named(sorted(pending)),
                    candidate=False,
                )
            self.seeded.update(pending)
        self.processed.update(caps)
        self._promote_displaced()

    def _path_wave(self, caps):
        for dest in self.dest_versions:
            rows, file_paths = self._scan_paths(
                dest, self.facts[dest.pk], caps, COMBINED_TARGET_REPO_NAME, False
            )
            self._cover(caps, rows, file_paths)
        needed = self._split_needed(caps)
        for source_name, source in self.source_versions.items():
            self._scan_paths(source, self.facts[source.pk], sorted(needed), source_name, True)
        self.processed.update(caps)
        self._promote_displaced()

    def _promote_displaced(self):
        for cap in list(self.deferred):
            if self.installed_cover.get(cap, set()) & self.candidate_names:
                self.deferred.discard(cap)
                self.processed.discard(cap)
                self.promoted.add(cap)
                self.frontier.setdefault(cap, None)

    def wave(self):
        caps = set(self.frontier) - self.processed
        if not caps:
            return False
        name_caps = sorted(cap for cap in caps if not cap.startswith("/"))
        if name_caps:
            self._name_wave(name_caps)
        else:
            self._path_wave(sorted(caps))
        return True

    def promote(self, missing):
        promote = set()
        for dependency in missing:
            leaves = dependency_capabilities(dependency)
            if leaves is None:
                raise Fallback("unparseable dependency {}".format(dependency))
            for leaf in leaves:
                for cap in capability_lookup_names(leaf):
                    if (
                        cap in self.deferred
                        or cap not in self.processed
                        or self.frontier.get(cap) is not None
                    ):
                        promote.add(cap)
        for cap in promote:
            self.deferred.discard(cap)
            self.processed.discard(cap)
            self.promoted.add(cap)
            self.frontier[cap] = None
        return bool(promote)


def _resolve_lazily(entries, focus_installed=True, budget=None):
    (
        source_versions,
        dest_versions,
        passthrough,
        selected_packages,
        selected_modules,
    ) = _entries(entries)
    if not any(selected_packages.values()) and not any(selected_modules.values()):
        for source_name in source_versions:
            passthrough.setdefault(source_name, set())
        return dict(passthrough)
    all_versions = {
        version.pk: version
        for version in list(source_versions.values()) + list(dest_versions.values())
    }
    if all(map(any, (selected_modules.values(), selected_packages.values()))) and any(
        d.number for d in dest_versions.values()
    ):
        raise Fallback("mixed module and package selection")  # noqa: E701
    if budget is None:
        budget = WorkShare()
    facts = {version.pk: VersionFacts(version, budget) for version in all_versions.values()}
    budget.attach(facts.values())
    pool = LazyPool(set(source_versions) | {COMBINED_TARGET_REPO_NAME})
    closure = Closure(source_versions, dest_versions, facts, budget, pool, focus_installed)
    closure.seed_modules()
    closure.seed_selection(selected_packages, selected_modules)
    while True:
        while closure.wave():
            pass
        solver, problems = pool.solve(closure.jobs, focus_installed)
        if not closure.promote(missing_capabilities(problems)):
            solved = pool.solver._result(solver, problems, passthrough)
            logger.info(
                "Lazy dependency solving: %d pool rows, %d resolved units",
                sum(len(bucket[k]) for bucket in pool._rows.values() for k in bucket),
                sum(len(units) for units in solved.values()),
            )
            return solved


def resolve_lazily(entries, focus_installed=True, budget=None):
    try:
        with transaction.atomic():
            return _resolve_lazily(entries, focus_installed, budget)
    except OperationalError as exc:
        if "statement timeout" in str(exc).lower():
            raise Fallback("statement timed out") from exc
        raise
