# Keycloak upgrade assessment

`kc-upgrade-assess.py` reads two Keycloak release tags from this repository and says how to upgrade from one to the other without downtime, if that is possible.
It needs Python 3.9 or later and git, and nothing else.

```shell
misc/upgrade-assessment/kc-upgrade-assess.py 26.7.4 26.8.2 --fetch
misc/upgrade-assessment/kc-upgrade-assess.py 26.7.4-internal-2026110501 26.8.2 --json
```

`--fetch` downloads a missing release tag from the upstream repository.
An image tag such as `26.7.4-internal-2026110501` is reduced to its release tag.
`--db` selects the database vendor (default `postgres`), so that changesets for other vendors are left out.

## Verdicts

| Exit | Verdict | Meaning | Procedure |
|---|---|---|---|
| 0 | `ROLLING` | Same `major.minor`, equal or newer patch. | Confirm with `kc.sh update-compatibility check`, then roll out pod by pod. |
| 10 | `BLUE_GREEN` | Every new schema change is additive and there is no Java model migration. | [Blue/green runbook](blue-green-runbook.md). |
| 11 | `BLUE_GREEN_REVIEW` | The schema is additive, but data changes, key changes or Java model migrations need a reader. | Read every `REVIEW` row; if none breaks the older release, use the blue/green runbook, otherwise recreate. |
| 20 | `RECREATE` | A change breaks the older release, for example a dropped column or a new `NOT NULL` column without a default. | Recreate window with a database snapshot taken first. A design that avoids the window, not yet proven, is in [blue/green on an Aurora clone](blue-green-aurora-clone.md). |
| 1 | error | Bad version, missing tag, or a downgrade. | |

## What it checks

The question it answers is whether the older release can keep serving traffic against the schema that the newer release migrates to.
That is the condition for blue/green on one database: the new cluster migrates the schema on startup while the old cluster still serves.

1. The Liquibase changesets in `model/jpa/src/main/resources/META-INF` that the newer tag has and the older tag does not, filtered by database vendor.
   Each change is classified as `ADDITIVE`, `REVIEW` or `DESTRUCTIVE`.
   Keys, constraints and indexes on a table that the same upgrade creates count as additive, because the older release never uses that table.
   A foreign key from such a table to an existing one stays under review unless it cascades, because the older release may delete the parent row.
2. The Java model migrations (`MigrateTo<version>.java`) between the two versions.
   They rewrite realm data once and cannot be undone, so they always need a reader.
   `MigrateTo26_8_0` is an example: it attached the `kc-admin-api` client scope, which every service account that calls the Admin API then needed.
3. Feature changes in `Profile.java`, for information only.

## Limits

* The classification is lexical.
  It does not know what the older release does with a table, so a `REVIEW` row is a question for a person, not a finding.
* Preconditions on schema state are treated as passing, which can only make the report more cautious.
* A `ROLLING` verdict ignores the changesets of a patch release, because upstream already classifies them for `kc.sh update-compatibility check`.
* Upstream does not support running two minor versions against one database at the same time.
  The blue/green runbook keeps that overlap to the startup time of the new cluster and freezes admin changes during it, but the risk is accepted per upgrade, not removed.

## Tests

```shell
python3 -m unittest discover -s misc/upgrade-assessment -p 'test_*.py'
```
