#!/usr/bin/env python3
"""Classify a Keycloak upgrade as rolling, blue/green or recreate.

Reads the Liquibase changelogs, the Java model migrations and the feature
profile of two Keycloak release tags from this git repository and reports
whether release FROM can keep serving traffic against the schema that release
TO migrates to. See README.md in this directory.

Exit codes:
   0  ROLLING            same major.minor, newer or equal patch
  10  BLUE_GREEN         every schema change is additive, nothing to review
  11  BLUE_GREEN_REVIEW  schema is additive, but some changes need a human review
  20  RECREATE           at least one change breaks the older release
   1  error
"""

import argparse
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field

UPSTREAM = "https://github.com/keycloak/keycloak.git"
CHANGELOG_DIR = "model/jpa/src/main/resources/"
MASTER_CHANGELOG = CHANGELOG_DIR + "META-INF/jpa-changelog-master.xml"
MIGRATORS_DIR = "model/storage-private/src/main/java/org/keycloak/migration/migrators"
PROFILE = "common/src/main/java/org/keycloak/common/Profile.java"

# Keycloak --db value -> Liquibase dbms name.
DBMS = {
    "postgres": "postgresql",
    "mysql": "mysql",
    "mariadb": "mariadb",
    "mssql": "mssql",
    "oracle": "oracle",
    "dev-file": "h2",
    "dev-mem": "h2",
}

ADDITIVE, REVIEW, DESTRUCTIVE = "additive", "review", "destructive"
SEVERITY = {ADDITIVE: 0, REVIEW: 1, DESTRUCTIVE: 2}

# Changes that the older release cannot survive: it reads or writes something that is gone or changed.
DESTRUCTIVE_CHANGES = {
    "dropColumn": "drops a column the older release may read or write",
    "dropTable": "drops a table the older release may use",
    "renameColumn": "renames a column the older release uses by its old name",
    "renameTable": "renames a table the older release uses by its old name",
    "renameSequence": "renames a sequence the older release uses",
    "dropSequence": "drops a sequence the older release may use",
    "modifyDataType": "changes a column type the older release maps",
    "addNotNullConstraint": "older release inserts may omit this column",
    "mergeColumns": "replaces columns the older release uses",
    "dropView": "drops a view the older release may use",
    "renameView": "renames a view the older release may use",
}

# Changes the older release usually survives, but which change semantics or data and need a reader.
REVIEW_CHANGES = {
    "customChange": "Java data migration: check what it rewrites",
    "sql": "raw SQL: check what it does",
    "sqlFile": "raw SQL file: check what it does",
    "update": "rewrites existing rows",
    "insert": "inserts rows",
    "delete": "deletes rows",
    "loadData": "loads rows",
    "loadUpdateData": "loads or updates rows",
    "addUniqueConstraint": "older release may write duplicates",
    "addPrimaryKey": "older release may write rows that violate the key",
    "addForeignKeyConstraint": "older release may write or delete rows in an order the key rejects",
    "dropNotNullConstraint": "newer release may write NULLs the older release does not expect",
    "dropDefaultValue": "older release inserts may rely on the default",
    "dropIndex": "older release queries may slow down; a unique index also stops enforcing uniqueness",
    "dropUniqueConstraint": "older release may rely on uniqueness",
    "dropPrimaryKey": "older release may rely on the key",
}

ADDITIVE_CHANGES = {
    "createTable", "createSequence", "createView", "addDefaultValue",
    "dropForeignKeyConstraint", "tagDatabase", "output", "empty", "stop",
}

# Elements of a changeSet that are not changes.
NOT_CHANGES = {"preConditions", "comment", "rollback", "validCheckSum", "modifySql"}


@dataclass
class Change:
    kind: str
    table: str
    level: str
    reason: str
    referenced: str = ""


@dataclass
class ChangeSet:
    id: str
    author: str
    file: str
    changes: list = field(default_factory=list)

    @property
    def level(self):
        return max((c.level for c in self.changes), key=SEVERITY.get, default=ADDITIVE)


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def show(repo, ref, path):
    return git(repo, "show", f"{ref}:{path}")


def tag_for(version):
    """Map an image tag such as 26.8.2-internal-2026111623 to the release tag 26.8.2."""
    m = re.match(r"^(\d+\.\d+\.\d+)", version)
    if not m:
        raise SystemExit(f"error: '{version}' does not start with a major.minor.patch version")
    return m.group(1)


def parse_version(tag):
    return tuple(int(p) for p in tag.split("."))


def ensure_tag(repo, tag, fetch):
    try:
        git(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
        return
    except subprocess.CalledProcessError:
        pass
    if not fetch:
        raise SystemExit(f"error: tag {tag} is not in {repo}; rerun with --fetch to get it from {UPSTREAM}")
    git(repo, "fetch", "--quiet", "--no-tags", UPSTREAM, f"refs/tags/{tag}:refs/tags/{tag}")


def local(tag):
    return tag.split("}")[-1]


def applies_to(element, dbms):
    """Evaluate a dbms attribute such as 'postgresql,mysql' or '!oracle'."""
    value = element.get("dbms")
    if not value:
        return True
    items = [v.strip() for v in value.split(",") if v.strip()]
    negated = [v[1:] for v in items if v.startswith("!")]
    positive = [v for v in items if not v.startswith("!")]
    if dbms in negated:
        return False
    return not positive or dbms in positive or "all" in positive


def dbms_condition(cond, dbms):
    """True or False when the precondition depends only on the database vendor, None when unknown."""
    name = local(cond.tag)
    if name == "dbms":
        return dbms in [t.strip() for t in cond.get("type", "").split(",")]
    results = [dbms_condition(c, dbms) for c in cond]
    if name == "not":
        return None if len(results) != 1 or results[0] is None else not results[0]
    if name == "and":
        return False if False in results else None
    if name == "or":
        return False if results and all(r is False for r in results) else None
    return None


def preconditions_allow(changeset, dbms):
    """Skip a changeset only when its preconditions rule out this database vendor.

    Preconditions on schema state are treated as passing, which only makes the report more cautious.
    """
    for pre in changeset:
        if local(pre.tag) == "preConditions":
            # The <preConditions> element itself combines its children with AND.
            if any(dbms_condition(c, dbms) is False for c in pre):
                return False
    return True


def classify(element):
    kind = local(element.tag)
    table = element.get("tableName") or element.get("newTableName") or element.get("baseTableName") or ""
    if kind in DESTRUCTIVE_CHANGES:
        return Change(kind, table, DESTRUCTIVE, DESTRUCTIVE_CHANGES[kind])
    if kind == "addColumn":
        for column in element:
            if local(column.tag) != "column":
                continue
            has_default = any(k.startswith("defaultValue") for k in column.attrib)
            for constraint in column:
                if (local(constraint.tag) == "constraints"
                        and constraint.get("nullable") == "false" and not has_default):
                    return Change(kind, table, DESTRUCTIVE,
                                  f"NOT NULL column {column.get('name')} without a default: older release inserts fail")
        return Change(kind, table, ADDITIVE, "nullable or defaulted column")
    if kind == "createIndex":
        if element.get("unique") == "true":
            return Change(kind, table, REVIEW, "unique index: older release may write duplicates")
        return Change(kind, table, ADDITIVE, "index")
    if kind in REVIEW_CHANGES:
        detail = element.get("class", "")
        reason = REVIEW_CHANGES[kind] + (f" ({detail.rsplit('.', 1)[-1]})" if detail else "")
        referenced = element.get("referencedTableName", "")
        if kind == "addForeignKeyConstraint" and element.get("onDelete", "").upper() == "CASCADE":
            referenced = ""
        return Change(kind, table, REVIEW, reason, referenced)
    if kind in ADDITIVE_CHANGES:
        return Change(kind, table, ADDITIVE, "")
    return Change(kind, table, REVIEW, "change type not known to this script")


def changesets(repo, ref, dbms):
    master = ET.fromstring(show(repo, ref, MASTER_CHANGELOG))
    files = [inc.get("file") for inc in master if local(inc.tag) == "include"]
    result = {}
    for name in files:
        root = ET.fromstring(show(repo, ref, CHANGELOG_DIR + name))
        for cs in root:
            if local(cs.tag) != "changeSet":
                continue
            key = (cs.get("id"), cs.get("author"), name)
            entry = ChangeSet(*key)
            if applies_to(cs, dbms) and preconditions_allow(cs, dbms):
                entry.changes = [classify(c) for c in cs if local(c.tag) not in NOT_CHANGES]
            result[key] = entry
    return result


def relax_new_tables(new_sets):
    """Keys, constraints and indexes on a table the upgrade creates cannot affect the older release.

    A foreign key from a new table to an existing one stays under review unless it cascades: the older
    release may delete a parent row that the newer release referenced from the new table.
    """
    created = {c.table.upper() for cs in new_sets for c in cs.changes if c.kind == "createTable"}
    for cs in new_sets:
        for c in cs.changes:
            if c.level != REVIEW or c.table.upper() not in created:
                continue
            if c.kind == "addForeignKeyConstraint" and c.referenced and c.referenced.upper() not in created:
                c.reason = f"new table references existing {c.referenced}: older release deletes of it may fail"
                continue
            if c.kind in ("addPrimaryKey", "addForeignKeyConstraint", "addUniqueConstraint", "createIndex"):
                c.level, c.reason = ADDITIVE, "on a table this upgrade creates"


def migrators(repo, ref, low, high):
    """Java model migrations with low < version <= high."""
    names = git(repo, "ls-tree", "--name-only", f"{ref}:{MIGRATORS_DIR}").split()
    found = []
    for name in names:
        m = re.match(r"MigrateTo(\d+)_(\d+)_(\d+)\.java$", name)
        if m and low < tuple(int(g) for g in m.groups()) <= high:
            found.append(f"{MIGRATORS_DIR}/{name}")
    return sorted(found)


def features(repo, ref):
    pattern = re.compile(r'^\s+([A-Z][A-Z0-9_]+)\("[^"]*",\s*Type\.([A-Z_]+)', re.M)
    return dict(pattern.findall(show(repo, ref, PROFILE)))


def feature_changes(repo, old, new):
    before, after = features(repo, old), features(repo, new)
    out = []
    for name in sorted(set(before) | set(after)):
        if before.get(name) != after.get(name):
            out.append({"feature": name, "from": before.get(name, "-"), "to": after.get(name, "-")})
    return out


def assess(repo, old, new, db, fetch):
    old_tag, new_tag = tag_for(old), tag_for(new)
    old_v, new_v = parse_version(old_tag), parse_version(new_tag)
    if new_v < old_v:
        raise SystemExit(f"error: {new_tag} is older than {old_tag}; Keycloak migrations are one-way")
    for tag in (old_tag, new_tag):
        ensure_tag(repo, tag, fetch)
    dbms = DBMS[db]

    before = changesets(repo, old_tag, dbms)
    after = changesets(repo, new_tag, dbms)
    new_sets = [cs for key, cs in after.items() if key not in before and cs.changes]
    skipped = [cs for key, cs in after.items() if key not in before and not cs.changes]
    relax_new_tables(new_sets)
    java = migrators(repo, new_tag, old_v, new_v)

    worst = max((cs.level for cs in new_sets), key=SEVERITY.get, default=ADDITIVE)
    if old_v[:2] == new_v[:2]:
        verdict, code = "ROLLING", 0
    elif worst == DESTRUCTIVE:
        verdict, code = "RECREATE", 20
    elif worst == REVIEW or java:
        verdict, code = "BLUE_GREEN_REVIEW", 11
    else:
        verdict, code = "BLUE_GREEN", 10

    return code, {
        "from": old_tag,
        "to": new_tag,
        "db": db,
        "verdict": verdict,
        "exit_code": code,
        "changesets": [dict(id=cs.id, author=cs.author, file=cs.file, level=cs.level,
                            changes=[asdict(c) for c in cs.changes]) for cs in new_sets],
        "changesets_not_for_this_db": [cs.id for cs in skipped],
        "java_migrations": java,
        "feature_changes": feature_changes(repo, old_tag, new_tag),
    }


NEXT_STEP = {
    "ROLLING": "Patch upgrade. Confirm with `kc.sh update-compatibility check` (exit 0), then roll out pod by pod.",
    "BLUE_GREEN": "Additive schema. Use the blue/green runbook.",
    "BLUE_GREEN_REVIEW": "Additive schema with items to review. Read every REVIEW row and Java migration below; "
                         "if none of them breaks the older release, use the blue/green runbook, otherwise recreate.",
    "RECREATE": "The older release cannot run on the new schema. Use a recreate window with a snapshot taken first.",
}


def markdown(report):
    out = [f"# Keycloak {report['from']} -> {report['to']} ({report['db']})", "",
           f"Verdict: **{report['verdict']}** (exit {report['exit_code']})", "",
           NEXT_STEP[report["verdict"]], ""]
    rows = [(cs, c) for cs in report["changesets"] for c in cs["changes"]]
    out += [f"## Schema changes ({len(report['changesets'])} new changesets)", ""]
    if rows:
        out += ["| Level | Change | Table | Changeset | Reason |", "|---|---|---|---|---|"]
        rows.sort(key=lambda r: -SEVERITY[r[1]["level"]])
        for cs, c in rows:
            out.append(f"| {c['level'].upper()} | {c['kind']} | {c['table']} | "
                       f"{cs['id']} ({cs['file'].rsplit('/', 1)[-1]}) | {c['reason']} |")
    else:
        out.append("None.")
    if report["changesets_not_for_this_db"]:
        out += ["", "Not applied on this database: " + ", ".join(report["changesets_not_for_this_db"])]
    out += ["", "## Java model migrations (one-way changes to realm data)", ""]
    out += [f"- `{j}`" for j in report["java_migrations"]] or ["None."]
    out += ["", "## Feature changes (information only)", ""]
    out += [f"- {f['feature']}: {f['from']} -> {f['to']}" for f in report["feature_changes"]] or ["None."]
    return "\n".join(out) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("from_version", help="running version, e.g. 26.7.4 or 26.7.4-internal-2026110501")
    parser.add_argument("to_version", help="target version, e.g. 26.8.2")
    parser.add_argument("--db", default="postgres", choices=sorted(DBMS), help="database vendor (default postgres)")
    parser.add_argument("--repo", help="Keycloak git checkout (default: the one holding this script)")
    parser.add_argument("--fetch", action="store_true", help=f"fetch missing release tags from {UPSTREAM}")
    parser.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    args = parser.parse_args()

    repo = args.repo or git(sys.path[0] or ".", "rev-parse", "--show-toplevel").strip()
    try:
        code, report = assess(repo, args.from_version, args.to_version, args.db, args.fetch)
    except subprocess.CalledProcessError as e:
        print(f"error: {' '.join(e.cmd)}: {e.stderr.strip()}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2) if args.json else markdown(report), end="" if not args.json else "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
