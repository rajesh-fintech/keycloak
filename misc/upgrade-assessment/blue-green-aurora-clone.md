# Keycloak minor upgrade on EKS: blue/green on an Aurora clone with one-way replication

Status: design, not yet proven.
Nothing here has been run against a real cluster.
The lab checks in [Lab proof](#lab-proof-before-staging) must pass before this becomes a runbook for staging.

Use this when `kc-upgrade-assess.py` returns `RECREATE` (exit 20), which rules out [blue/green on one database](blue-green-runbook.md), and the recreate window (63 s in the lab, 90 s in staging for 26.7.4 to 26.8.2) is not acceptable.
It runs the unmodified upstream image.

## How it works

Blue is the running Keycloak on the running Aurora cluster.
Green is a second Keycloak, on the new version, on an Aurora clone of blue's database.

1. Blue's database starts recording every change from a known point (a logical replication slot).
2. The database is cloned. The clone is a full copy as of that point, and blue is not touched.
3. Green Keycloak starts on the clone and migrates it. Blue keeps serving on the old schema.
4. The clone subscribes to blue's changes, starting at the clone point. Everything blue wrote after the clone arrives on green.
5. Traffic moves from blue to green in one apply. Blue stops, its last writes drain to green, and the replication is removed.

Schema changes are never replicated, so green's migration stays on green and the old version never sees the new schema.
That is what removes the window: the two versions never share a database.

## What it achieves and what it does not

| | Expected | Basis |
|---|---|---|
| Failed token and API requests at cutover | None | Service selector move, as in the same-database runbook. Not measured. |
| Writes lost | None, provided replication has drained before it is removed | Step 6 gate. |
| Signed-in user sessions and offline sessions | Kept | They are rows in `OFFLINE_USER_SESSION` and `OFFLINE_CLIENT_SESSION`, which are replicated. |
| Logins in progress at cutover | Restart | On 26.7.4 authentication sessions live in blue's memory, not in the database. |
| Brute-force counters | Reset when blue is on 26.7.x | `login-failures:v2` (database) is default only from 26.8. |
| Rollback before cutover | Free | Blue and its database never changed. |
| Rollback after cutover | Loses what green wrote since cutover | Replication is one-way. |

Two limits remain.

- **A lag-sized consistency gap at cutover.**
  For as long as replication lags (expected well under a second), a request on green can miss a row that blue has just written.
  The visible case is a refresh token used within that moment after its session was created on blue: the client gets `invalid_grant` and signs in again.
  Client-credentials tokens are not affected, because they are validated by signature and the keys are already on green.
- **Upstream does not describe or support this procedure.**
  Their supported path for a minor upgrade is the recreate.

## Why the 26.7.4 to 26.8.2 upgrade fits

Replication fails or misbehaves only where blue writes a row that green's migrated table cannot take, or that the new version misreads.
The tables that 26.8 changes (from `kc-upgrade-assess.py 26.7.4 26.8.2`):

| Table | Change on green | Does blue write it during the window? | Result |
|---|---|---|---|
| `OFFLINE_USER_SESSION` | `SESSION_BUCKET` and `LAST_SESSION_REFRESH_COARSE` added, `NOT NULL DEFAULT 0`; indexes rebuilt | Yes, on every login and refresh | Row accepted, new columns get 0. Safe: the expiry job selects by the coarse value, then checks the exact `LAST_SESSION_REFRESH` before deleting, and corrects the coarse value of live sessions (`UserSessionExpirationLogic.java:278` at tag 26.8.2). |
| `OFFLINE_CLIENT_SESSION` | Index dropped | Yes | No effect on rows. |
| `ROOT_AUTH_SESSION`, `AUTH_SESSION` | Three columns added with default 0; indexes | Only with the `stateless` feature, which is not enabled | Same pattern as above if it were. |
| `IDENTITY_PROVIDER` | `ORGANIZATION_ID` dropped | Admin changes only | Frozen. A change would stop replication (see below). |
| `ORG_DOMAIN` | `REALM_ID` added and made `NOT NULL`; IdP columns and keys | Admin changes only | Frozen. An insert would stop replication. |
| `ORG_IDENTITY_PROVIDER` | New table | No, blue does not know it | Not published. |
| `WORKFLOW_STATE` | Index | Workflows feature only | No effect on rows. |

The two Java migrations (`MigrateTo26_8_0`, `MigrateTo26_8_2`) add client scopes, admin-permission scopes and client-registration policies.
They write configuration rows on green only, and blue's configuration is frozen, so nothing overwrites them.

Users, credentials, federated identities, consents and events are unchanged in 26.8 and replicate as they are.

## Rules for any other upgrade

For each table blue writes during the window, check what green's migration did to it.
The assessment report lists the changes per table.

| Green's change to a table blue writes | Effect on replication | Action |
|---|---|---|
| New nullable column, or `NOT NULL` with a default | Row accepted, column gets the default | Read how the new version treats the default value. |
| New `NOT NULL` column without default, or `NOT NULL` added to a column blue leaves empty | Replication stops | Freeze writes to that table, or use the recreate. |
| Column dropped or renamed, table dropped or renamed | Replication stops | Freeze writes to that table, or leave the column out with a publication column list. |
| Type changed | Works if the text form converts | Test it. |
| New unique or primary key | Stops on the first violating row | Check blue cannot produce one. |
| New foreign key | Not checked for replicated rows | Check blue cannot orphan a row. |
| Data rewritten by a changeset or a Java migration | Later rows from blue arrive in the old form | Freeze, or use the recreate. A trigger on green can translate rows, but that is custom code per upgrade. |
| Index added or dropped | None | |

Replication stopping is loud and harmless before cutover: blue keeps serving, lag grows, and the upgrade is abandoned or the cause fixed.
For that reason publish every application table without column lists, and treat a stop as a freeze violation to investigate, not something to skip past.

## Prerequisites (one time per environment)

All changes go through hecate PRs and Atlantis.

1. **Turn on logical replication.**
   Set `rds.logical_replication = 1` in the cluster parameter group (`iac/modules/fidel/aurora_cluster/parameter_group.tf`).
   It is a static parameter, so the writer must be restarted once; plan that as its own short window.
   Check `max_replication_slots`, `max_wal_senders`, `max_logical_replication_workers` and `max_worker_processes` allow one slot and one subscription.
2. **A second Aurora cluster slot in hecate.**
   An optional green cluster created as a clone of blue (`restore_to_point_in_time` with `restore_type = "copy-on-write"`; confirm the iac-modules Aurora module exposes it).
   After an upgrade the clone is the production database and the old cluster is deleted, so the two slots swap roles at each upgrade.
3. **Network path between the two clusters.**
   The Aurora security group admits only the Keycloak and Atlantis security groups today (`iac/modules/fidel/aurora_cluster/main.tf:51-74`).
   Green's cluster must reach blue's on 5432.
4. **A replication role on the database.**
   A login role with `rds_replication` and `SELECT` on the Keycloak tables, password in Secrets Manager through SOPS.
   The subscription stores its connection string in `pg_subscription`, so do not use the Keycloak or master password.
5. **Green Keycloak in the module.**
   The second StatefulSet from Step 0 of the [same-database runbook](blue-green-runbook.md), with one addition: green takes its own `database_host`.
   It still needs `KC_CACHE_EMBEDDED_CLUSTER_NAME=keycloak-green`, although on separate databases the two can no longer discover each other through `jdbc-ping`.
6. **Capacity.**
   The clusters run at 0.5 to 1.0 ACU (`iac/_envcommon/aurora-cluster.hcl:39-40`).
   Check blue has headroom for a WAL sender and that the clone is given the same range.

## Procedure

Open monitoring first, as in every Keycloak change: `kc-live start <env> --split`, and take an Aurora snapshot of blue.
Freeze admin changes (realms, clients, identity providers, organizations) from Step 1 until Step 7.

### Step 1: Assess

Run `kc-upgrade-assess.py <running tag> <target> --fetch` and go through [Rules for any other upgrade](#rules-for-any-other-upgrade) for every table in the report.
Stop here if any runtime table fails a rule.

### Step 2: Publication and slot on blue

The publication must exist before the slot, because changes are decoded against the publication as it was when they were written.

```sql
-- On blue. List every application table except Keycloak's per-cluster bookkeeping.
SELECT string_agg(format('%I.%I', schemaname, tablename), ', ' ORDER BY tablename)
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename NOT IN ('databasechangelog', 'databasechangeloglock', 'migration_model',
                        'jgroups_ping', 'server_config', 'cluster_event', 'outbox_entry');

CREATE PUBLICATION kc_upgrade FOR TABLE <that list>;
SELECT pg_create_logical_replication_slot('kc_upgrade', 'pgoutput');
```

From this moment blue's database keeps WAL until green consumes it.
If the upgrade is abandoned, drop the slot (see [Rollback](#rollback)), or storage grows without limit.

### Step 3: Clone

Create the green cluster as a clone of blue (hecate PR).
On the clone:

```sql
SELECT aurora_volume_logical_start_lsn();        -- note the value, for example 0/402E2F0
SELECT pg_drop_replication_slot('kc_upgrade');   -- the slot was copied into the clone
DROP PUBLICATION kc_upgrade;
```

### Step 4: Green Keycloak migrates the clone

Bring up green on the target image against the clone (hecate PR: `green = { image_version, replicas, database_host }`).
Its first pod runs the Liquibase and Java migrations on the clone.
Gate: every green pod Ready, migration finished in the log, blue's error rate unchanged.

### Step 5: Start replication

```sql
-- On green's database.
CREATE SUBSCRIPTION kc_upgrade
  CONNECTION 'host=<blue writer endpoint> dbname=keycloak user=<replication role> password=<from Secrets Manager>'
  PUBLICATION kc_upgrade
  WITH (copy_data = false, create_slot = false, enabled = false, connect = true, slot_name = 'kc_upgrade');

SELECT roname FROM pg_replication_origin;                             -- for example pg_24586
SELECT pg_replication_origin_advance('<roname>', '<LSN from Step 3>');
ALTER SUBSCRIPTION kc_upgrade ENABLE;
```

Watch the lag on blue until it stays near zero:

```sql
SELECT slot_name, active,
       pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS lag_bytes
FROM pg_replication_slots WHERE slot_name = 'kc_upgrade';
```

And for errors on green:

```sql
SELECT subname, apply_error_count FROM pg_stat_subscription_stats;
```

Gate: slot active, lag near zero and steady, `apply_error_count = 0`.
Then restart green's pods one at a time.
Green has served no traffic, so this costs nothing, and it clears anything green cached before blue's rows arrived.

### Step 6: Cutover

One hecate apply: `active = "green"` and blue's replicas to 0.
The Service selector moves to green while blue's pods finish their in-flight requests and stop.

When no blue pod is left, blue's database takes no more writes.
Gate before going on: `lag_bytes = 0` on blue's slot and `apply_error_count = 0` on green.
That is the proof that nothing was lost.

A stricter variant stops blue first, waits for `lag_bytes = 0`, then moves the Service.
It closes the consistency gap but puts an outage between the two applies, so it only makes sense if both are run by hand in quick succession.

### Step 7: Remove replication and soak

```sql
-- On green's database. This also drops the slot on blue.
DROP SUBSCRIPTION kc_upgrade;
-- On blue's database.
DROP PUBLICATION kc_upgrade;
```

Lift the admin freeze.
Soak as in the same-database runbook.
Keep blue's cluster, stopped from Keycloak's side, until the soak ends; then delete it in a hecate PR and make green the default slot.

## Rollback

- **Before cutover (Steps 2 to 5).**
  Remove green Keycloak and the clone, then on blue run `SELECT pg_drop_replication_slot('kc_upgrade');` and `DROP PUBLICATION kc_upgrade;`.
  Blue was never changed.
- **After cutover.**
  Start blue again on its own database and set `active = "blue"`.
  Everything green wrote since the cutover is lost, so decide within minutes or go forward.
  Replicating back from green to blue is not offered: it is the same schema-mismatch problem in the other direction.

## Lab proof before staging

Run 26.7.4 to 26.8.2 in the upgrade lab with load from `kc-monitor.py`, and record:

1. Failed requests and latency through the cutover, for token requests and for a refresh-token loop.
2. Replication lag under load, and how long the final drain takes.
3. Row counts and a checksum per published table on blue and green after the drain.
4. A session created on blue after the clone is still valid on green after cutover and after one run of green's expiry job.
5. A deliberate admin change on blue (edit an identity provider) stops replication with a clear error and leaves blue serving.
6. Green Keycloak behaves with rows arriving underneath it (no errors in its log, background jobs included).
7. The table list in Step 2: confirm the schema name and that `server_config` is per-cluster bookkeeping.
8. Whether `rds.logical_replication` can be enabled on these clusters at 0.5 ACU without trouble, and how long the restart takes.

## Not chosen

- **Two-way replication.**
  Both sides would have to accept each other's rows across a schema change, and there is no conflict handling in PostgreSQL 16.
- **Aurora managed blue/green deployments.**
  They use the same one-way replication, but they are built for engine upgrades: a schema change on green that breaks replication blocks the managed switchover.
- **Deferring destructive changesets in a fork.**
  It stops running the upstream image.

## Sources

- [Using logical replication to perform a major version upgrade for Aurora PostgreSQL](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraPostgreSQL.MajorVersionUpgrade.html): the clone, LSN, subscription and lag steps.
- [aurora_volume_logical_start_lsn](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora_volume_logical_start_lsn.html)
- [PostgreSQL 16: subscription](https://www.postgresql.org/docs/16/logical-replication-subscription.html): extra columns on the subscriber take their default; columns match by name.
- [PostgreSQL 16: conflicts](https://www.postgresql.org/docs/16/logical-replication-conflicts.html): a constraint violation stops replication; an update or delete of a missing row is skipped.
- [PostgreSQL 16: restrictions](https://www.postgresql.org/docs/16/logical-replication-restrictions.html): schema changes and sequences are not replicated.
