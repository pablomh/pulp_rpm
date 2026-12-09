import functools
import json

import solv
from django.db import connection

from pulpcore.plugin.util import get_domain_pk

from pulp_rpm.app.capabilities import (
    capability_lookup_names,
    dependency_capabilities,
    eq_requirement,
)
from pulp_rpm.app.depsolving import (
    COMBINED_TARGET_REPO_NAME,
    MODULE_DEFAULTS_FIELDS,
    MODULE_FIELDS,
    RPM_FIELDS,
    Solver,
    module_defaults_unit_to_solvable,
    module_to_solvable,
    parse_nevra,
    rpm_to_solvable,
)
from pulp_rpm.app.models import Modulemd, ModulemdDefaults, Package
from pulp_rpm.app.sql_utils import get_content_in_repoversion

PROVIDES_NAMES_SQL = "jsonb_path_query_array(rpm_package.provides, '$[*][0]')"
_DEPENDENCY_COUNT_SQL = "coalesce(jsonb_array_length({alias}.requires), 0) + coalesce(jsonb_array_length({alias}.provides), 0)"
SCOPED_LOOKUP_MAX_PACKAGES = 5000
DOMAIN_LOOKUP_MIN_PACKAGES = 10000
PROVIDER_BATCH_SIZE = 100
LAZY_RPM_FIELDS = tuple(field for field in RPM_FIELDS if field != "files") + ("is_modular",)
WORK_SHARE_LIMIT = 0.1  # measured safe band; catches both kernel losses
DEPENDENCY_WEIGHT = 0.00000408  # measured full-load cost per requires/provides entry, in seconds
FILE_WEIGHT = 0.00000233  # measured full-load cost per file entry, in seconds
WORK_UNITS_PER_BYTE = 0.0000001835  # measured bytes-to-work ratio, 0.152-0.205 us/byte


class Fallback(Exception):
    reason = property(str)


class WorkShare:
    def __init__(self, unlimited=False, threshold=WORK_SHARE_LIMIT):
        self.unlimited = unlimited
        self.threshold = threshold
        self.spent = 0.0
        self._facts = ()
        self._total = None

    def attach(self, facts):
        self._facts = tuple(facts)

    @property
    def total_units(self):
        if self._total is None:
            self._total = sum(fact.stored_bytes for fact in self._facts) * WORK_UNITS_PER_BYTE
        return self._total

    def check(self, projected):
        if self.unlimited:
            return
        if self.spent + projected > self.total_units * self.threshold:
            raise Fallback("work share exceeded")

    def set_timeout(self):
        if self.unlimited:
            return
        budget = self.total_units
        if budget <= 0:
            raise Fallback("work share exceeded")
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = %s", [max(1, int(budget * 1000))])

    def limit(self):
        if self.unlimited:
            return None
        remaining = self.total_units * self.threshold - self.spent
        return max(1, int(max(0.0, remaining) / min(DEPENDENCY_WEIGHT, FILE_WEIGHT)))


def _version_counts(repo_version):
    counts = getattr(repo_version, "counts", None)
    if counts is None:
        raise Fallback("repository version has no content counts")
    rows = dict(counts.filter(count_type="P").values_list("content_type", "count"))
    packages = rows.get(Package.get_pulp_type(), 0)
    return (
        packages,
        rows.get(Modulemd.get_pulp_type(), 0),
        rows.get(ModulemdDefaults.get_pulp_type(), 0),
    )


def _nevra_key(name, epoch, version, release, arch):
    return (name, int(epoch or 0), version, release, arch or "noarch")


def _evr_matches(epoch, version, release, spec):
    epoch = str(epoch) if epoch not in (None, "") else "0"
    return version == spec[1] and epoch == spec[0] and (not spec[2] or (release or "") == spec[2])


def _accepts_row(row, versions):
    entries = row["provides"] or ()
    names = {row["name"]} | {entry[0] for entry in entries if entry and entry[0]}
    if any(
        entry
        and entry[0] in versions
        and (
            entry[1] != "EQ"
            or any(_evr_matches(entry[2], entry[3], entry[4], spec) for spec in versions[entry[0]])
        )
        for entry in entries
    ):
        return True
    if any(
        row["name"] == name
        and any(_evr_matches(row["epoch"], row["version"], row["release"], spec) for spec in specs)
        for name, specs in versions.items()
    ):
        return True
    return any(name not in versions for name in names)


def _merge_requirements(target, requirements):
    for name, spec in requirements.items():
        if name not in target:
            target[name] = spec
        elif target[name] is None or spec is None:
            target[name] = None
        else:
            target[name] = target[name] | spec


@functools.lru_cache(maxsize=4096)
def _dependency_spec(dependency):
    leaves = dependency_capabilities(dependency[0] if dependency else None)
    if leaves is None:
        return None
    spec = eq_requirement(dependency)
    return leaves, None if spec is None else frozenset({spec})


@functools.lru_cache(maxsize=4096)
def _capability_names(capability):
    return frozenset(capability_lookup_names(capability))


def _requirements(row):
    capabilities = {}
    for dependency in row["requires"] or ():
        parsed = _dependency_spec(tuple(dependency) if dependency else ())
        if parsed is None:
            raise Fallback("unparseable dependency {}".format(dependency))
        leaves, spec = parsed
        for leaf in leaves:
            _merge_requirements(
                capabilities,
                {name: spec for name in _capability_names(leaf)},
            )
    return capabilities


def _query_dicts(sql, params):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        columns = [column.name for column in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    for row in rows:
        for field in ("provides", "requires"):
            if isinstance(row.get(field), str):
                row[field] = json.loads(row[field])
    return rows


class VersionFacts:
    def __init__(self, repo_version, budget):
        self.repo_version = repo_version
        self.budget = budget
        self.package_count, self.module_count, self.default_count = _version_counts(repo_version)
        self._content_ids = None
        self._stored_bytes = None

    @property
    def stored_bytes(self):
        if self._stored_bytes is None:
            columns = " + ".join(
                "pg_column_size(p.{})".format(field) for field in RPM_FIELDS if field != "pk"
            )
            sql = (
                "SELECT coalesce(sum(" + columns + "), 0) AS stored_bytes FROM rpm_package p"
                " WHERE p.content_ptr_id IN (SELECT unnest(content_ids) FROM core_repositoryversion WHERE pulp_id = %s)"
            )
            self._stored_bytes = _query_dicts(sql, [self.repo_version.pk])[0]["stored_bytes"]
        return self._stored_bytes

    @property
    def content_ids(self):
        if self._content_ids is None:
            self._content_ids = frozenset(
                get_content_in_repoversion(self.repo_version).values_list("pk", flat=True)
            )
        return self._content_ids

    def _match_counts(self, predicate, params, budget):
        if self.package_count > DOMAIN_LOOKUP_MIN_PACKAGES:
            sql = (
                "SELECT rpm_package.content_ptr_id, "
                + _DEPENDENCY_COUNT_SQL.format(alias="rpm_package")
                + " FROM rpm_package WHERE rpm_package._pulp_domain_id = %s AND ("
                + predicate
                + ")"
            )
            arguments = [get_domain_pk(), *params]
        elif self.package_count <= SCOPED_LOOKUP_MAX_PACKAGES:
            sql = (
                "WITH matched AS MATERIALIZED (SELECT content_ptr_id FROM rpm_package WHERE _pulp_domain_id = %s AND ("
                + predicate
                + ")),"
                " scoped AS MATERIALIZED (SELECT content_ptr_id FROM matched WHERE content_ptr_id IN (SELECT unnest(content_ids) FROM core_repositoryversion WHERE pulp_id = %s))"
                " SELECT p.content_ptr_id, "
                + _DEPENDENCY_COUNT_SQL.format(alias="p")
                + " AS dependency_count FROM rpm_package p JOIN scoped s ON p.content_ptr_id = s.content_ptr_id"
            )
            arguments = [get_domain_pk(), *params, self.repo_version.pk]
        else:
            sql = (
                "WITH scoped AS MATERIALIZED (SELECT unnest(content_ids) AS id FROM core_repositoryversion WHERE pulp_id = %s)"
                " SELECT rpm_package.content_ptr_id, "
                + _DEPENDENCY_COUNT_SQL.format(alias="rpm_package")
                + " AS dependency_count FROM rpm_package JOIN scoped ON rpm_package.content_ptr_id = scoped.id WHERE rpm_package._pulp_domain_id = %s AND ("
                + predicate
                + ")"
            )
            arguments = [self.repo_version.pk, get_domain_pk(), *params]
        limit = budget.limit()
        if limit is not None:
            sql += " LIMIT %s"
            arguments.append(limit)
        budget.set_timeout()
        with connection.cursor() as cursor:
            cursor.execute(sql, arguments)
            rows = cursor.fetchall()
        if limit is not None and len(rows) >= limit:
            raise Fallback("work share exceeded")
        if self.package_count > DOMAIN_LOOKUP_MIN_PACKAGES:
            return [(pk, count) for pk, count in rows if pk in self.content_ids]
        return rows

    def _matched_rows(self, predicate, params, budget):
        matches = self._match_counts(predicate, params, budget)
        budget.check(sum(count for _, count in matches) * DEPENDENCY_WEIGHT)
        if not matches:
            return []
        return self._fetch_rows_by_pks([pk for pk, _ in matches])

    def _minimal_rows(self, pks, names):
        sql = (
            "SELECT p.content_ptr_id AS pk, p.name, p.epoch, p.version, p.release, coalesce((SELECT jsonb_agg(e)"
            " FROM jsonb_array_elements(coalesce(p.provides,'[]'::jsonb)) e WHERE e->>0 = ANY(%s)), '[]'::jsonb) AS provides"
            " FROM rpm_package p WHERE p.content_ptr_id = ANY(%s)"
        )
        self.budget.set_timeout()
        with connection.cursor() as cursor:
            cursor.execute(sql, [list(names), list(pks)])
            columns = [column.name for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        for row in rows:
            if isinstance(row["provides"], str):
                row["provides"] = json.loads(row["provides"])
        return rows

    def _fetch_rows_by_pks(self, pks):
        columns = ", ".join("p.{}".format(field) for field in LAZY_RPM_FIELDS)
        columns = columns.replace("p.pk", "p.content_ptr_id AS pk", 1)
        rows_sql = "SELECT " + columns + " FROM rpm_package p WHERE p.content_ptr_id = ANY(%s)"
        self.budget.set_timeout()
        return _query_dicts(rows_sql, [list(pks)])

    def conflicting_packages(self, rows):
        candidates = json.dumps(
            [{k: row[k] for k in ("name", "epoch", "version", "release")} for row in rows]
        )
        columns = ", ".join("p.{}".format(field) for field in LAZY_RPM_FIELDS)
        columns = columns.replace("p.pk", "p.content_ptr_id AS pk", 1)
        self.budget.set_timeout()
        return _query_dicts(
            "WITH candidates AS (SELECT * FROM jsonb_to_recordset(%s::jsonb) AS c (name text, epoch text, version text, release text)), installed AS"
            " (SELECT p.name, p.provides FROM rpm_package p JOIN candidates c USING (name)"
            " WHERE p.content_ptr_id IN (SELECT unnest(content_ids) FROM core_repositoryversion WHERE pulp_id = %s) AND (coalesce(p.epoch,''), p.version, p.release) IS DISTINCT FROM (coalesce(c.epoch,''), c.version, c.release)), caps AS (SELECT DISTINCT split_part(e->>0, '(', 1) AS cap"
            " FROM installed CROSS JOIN LATERAL jsonb_array_elements (coalesce(provides,'[]'::jsonb)) e) SELECT "
            + columns
            + " FROM rpm_package p"
            " WHERE p.content_ptr_id IN (SELECT unnest(content_ids) FROM core_repositoryversion WHERE pulp_id = %s) AND (p.name IN"
            " (SELECT name FROM installed) OR EXISTS (SELECT 1 FROM jsonb_array_elements(coalesce(p.requires,'[]'::jsonb)) r WHERE"
            " split_part(r->>0, '(', 1) IN (SELECT name FROM installed) OR"
            " split_part(r->>0, '(', 1) IN (SELECT cap FROM caps)))",
            [candidates, self.repo_version.pk, self.repo_version.pk],
        )

    def providers(self, capabilities, versions=None):
        capabilities = list(dict.fromkeys(capabilities))
        if not capabilities or not self.package_count:
            return []
        names = list(dict.fromkeys(capabilities))
        batches = (
            [names]
            if SCOPED_LOOKUP_MAX_PACKAGES < self.package_count <= DOMAIN_LOOKUP_MIN_PACKAGES
            else [
                names[i : i + PROVIDER_BATCH_SIZE]
                for i in range(0, len(names), PROVIDER_BATCH_SIZE)
            ]
        )
        queries = [
            (
                "(name = ANY(%s) OR {} ?| %s)".format(PROVIDES_NAMES_SQL),
                [batch, batch],
            )
            for batch in batches
        ]
        if not versions:
            rows = {}
            for predicate, params in queries:
                rows.update(
                    (row["pk"], row) for row in self._matched_rows(predicate, params, self.budget)
                )
            return list(rows.values())
        counts = {}
        for predicate, params in queries:
            counts.update(self._match_counts(predicate, params, self.budget))
        if not counts:
            return []
        accepted = [
            row for row in self._minimal_rows(counts, versions) if _accepts_row(row, versions)
        ]
        self.budget.check(sum(counts[row["pk"]] for row in accepted) * DEPENDENCY_WEIGHT)
        return self._fetch_rows_by_pks([row["pk"] for row in accepted]) if accepted else []

    def path_providers(self, paths):
        paths = list(dict.fromkeys(paths))
        if not paths or not self.package_count:
            return [], {}
        rows = self._matched_rows("{} ?| %s".format(PROVIDES_NAMES_SQL), [paths], self.budget)
        matched_paths = {}
        wanted = set(paths)
        for row in rows:
            provided = {
                provide[0] for provide in row["provides"] or () if provide and provide[0] in wanted
            }
            if provided:
                matched_paths.setdefault(row["pk"], set()).update(provided)
        owners_sql = (
            "SELECT p.content_ptr_id, array_agg(DISTINCT (f->>1) || (f->>2)) FROM rpm_package p"
            " CROSS JOIN LATERAL jsonb_array_elements(p.files) AS f"
            " WHERE p.content_ptr_id IN (SELECT unnest(content_ids) FROM core_repositoryversion WHERE pulp_id = %s)"
            " AND (f->>1) || (f->>2) = ANY(%s) GROUP BY p.content_ptr_id"
        )
        self.budget.check(len(paths) * FILE_WEIGHT)
        self.budget.set_timeout()
        with connection.cursor() as cursor:
            cursor.execute(owners_sql, [self.repo_version.pk, paths])
            owners = cursor.fetchall()
        for pk, owned in owners:
            matched_paths.setdefault(pk, set()).update(owned)
        known = {row["pk"] for row in rows}
        owned_rows = self._fetch_rows_by_pks(pk for pk, _ in owners if pk not in known)
        rows += owned_rows
        deduplicated = {row["pk"]: row for row in rows}
        return list(deduplicated.values()), matched_paths

    def units_named(self, names):
        names = list(dict.fromkeys(names))
        if not names or not self.package_count:
            return []
        return self._matched_rows("name = ANY(%s)", [names], self.budget)

    def modules(self):
        if not self.module_count:
            return []
        return list(
            get_content_in_repoversion(
                self.repo_version, pulp_type=Modulemd.get_pulp_type(), cast=True
            ).values(*MODULE_FIELDS)
        )

    def module_defaults(self):
        if not self.default_count:
            return []
        return list(
            get_content_in_repoversion(
                self.repo_version, pulp_type=ModulemdDefaults.get_pulp_type(), cast=True
            ).values(*MODULE_DEFAULTS_FIELDS)
        )

    def packages_for_artifacts(self, artifacts):
        if not artifacts or not self.package_count:
            return []
        names = set()
        wanted = set()
        for artifact in artifacts:
            try:
                name, epoch, version, release, arch = parse_nevra(artifact)
            except ValueError:
                raise Fallback("unparseable module artifact {}".format(artifact))
            names.add(name)
            wanted.add(_nevra_key(name, epoch, version, release, arch))
        rows = self._matched_rows("name = ANY(%s)", [sorted(names)], self.budget)
        return [
            row
            for row in rows
            if _nevra_key(row["name"], row["epoch"], row["version"], row["release"], row["arch"])
            in wanted
        ]


class LazyPool:
    def __init__(self, repo_names):
        self.repo_names = [n for n in dict.fromkeys(repo_names) if n != COMBINED_TARGET_REPO_NAME]
        self.repo_names.append(COMBINED_TARGET_REPO_NAME)
        self._rows = {
            name: {"packages": {}, "modules": {}, "defaults": {}} for name in self.repo_names
        }
        self._files = {name: {} for name in self.repo_names}
        self._dirty = True
        self._build()

    def _ensure_repo(self, repo_name):
        repo = self.solver.mapping.get_repo(repo_name)
        if repo is None:
            repo = self.solver.mapping.register_repo(
                repo_name, self.solver._pool.add_repo(repo_name)
            )
            self._repodata[repo_name] = repo.add_repodata()
        return repo

    def _build(self):
        if not self._dirty:
            return
        self.solver, self._repodata, self._nevra_index, self._module_artifacts = (
            Solver(),
            {},
            {},
            {},
        )
        for repo_name in self.repo_names:
            self._ensure_repo(repo_name)
        for repo_name in self.repo_names:
            bucket = self._rows[repo_name]
            repo = self._ensure_repo(repo_name)
            packages = sorted(
                bucket["packages"].values(), key=lambda row: (row["is_modular"], row["pk"])
            )
            for row in packages:
                solvable = rpm_to_solvable(repo, row)
                self._nevra_index.setdefault(
                    _nevra_key(
                        row["name"], row["epoch"], row["version"], row["release"], row["arch"]
                    ),
                    [],
                ).append(solvable)
                self.solver.mapping.register(row["pk"], solvable, repo_name)
            for row in sorted(bucket["modules"].values(), key=lambda row: row["pk"]):
                solvable = module_to_solvable(
                    repo, row, nevra_index=self._nevra_index, create_index=False
                )
                self._remember_module_artifacts(row, solvable)
                self.solver.mapping.register(row["pk"], solvable, repo_name)
            self.solver._create_whatprovides()
            for row in sorted(bucket["defaults"].values(), key=lambda row: row["pk"]):
                solvable = module_defaults_unit_to_solvable(repo, row)
                self.solver.mapping.register(row["pk"], solvable, repo_name)
            for row in packages:
                self._attach_module_requires(
                    self.solver.mapping.get_solvable(row["pk"], repo_name), row
                )
            for pk, paths in self._files[repo_name].items():
                solvable = self.solver.mapping.get_solvable(pk, repo_name)
                if solvable is None:
                    continue
                for path in paths:
                    dirname, _, filename = path.rpartition("/")
                    if dirname and filename:
                        repodata = self._repodata[repo_name]
                        repodata.add_dirstr(
                            solvable.id,
                            solv.SOLVABLE_FILELIST,
                            repodata.str2dir(dirname + "/"),
                            filename,
                        )
            self._repodata[repo_name].internalize()
        self._dirty = False

    def add(self, repo_name, rows=(), file_paths=None, kind="packages"):
        bucket = self._rows[repo_name][kind]
        before = len(bucket)
        bucket.update((row["pk"], row) for row in rows)
        self._dirty = self._dirty or len(bucket) > before or bool(file_paths)
        for pk, paths in (file_paths or {}).items():
            self._files[repo_name].setdefault(pk, set()).update(paths)

    def solve(self, selected, focus_installed):
        self._build()
        solvables = []
        for repo_name, pks in selected.items():
            for pk in pks:
                solvable = self.solver.mapping.get_solvable(pk, repo_name)
                if solvable is not None:
                    solvables.append(solvable)
        self.solver.finalize()
        return self.solver._solve(self.solver._install_jobs(solvables), focus_installed)

    def _remember_module_artifacts(self, data, solvable):
        module_rel = self.solver._pool.rel2id(
            self.solver._pool.str2id(solvable.name),
            self.solver._pool.str2id(solvable.arch),
            solv.REL_ARCH,
        )
        for artifact in data.get("artifacts", ()):
            try:
                name, epoch, version, release, arch = parse_nevra(artifact)
            except ValueError:
                raise Fallback("unparseable module artifact {}".format(artifact))
            key = _nevra_key(name, epoch, version, release, arch)
            self._module_artifacts.setdefault(key, []).append(module_rel)

    def _attach_module_requires(self, solvable, row):
        matches = self._module_artifacts.get(
            _nevra_key(row["name"], row["epoch"], row["version"], row["release"], row["arch"])
        )
        if not matches:
            return
        modular = self.solver._pool.Dep("modular-package()")
        for module_rel in matches:
            solvable.add_deparray(solv.SOLVABLE_REQUIRES, module_rel)
            solvable.add_deparray(solv.SOLVABLE_PROVIDES, modular)
