# Keycloak minor upgrade on EKS: blue/green on one database
<!-- scope: /Users/rajeshkarunakaran/rajesh/keycloak -->

Use this when `kc-upgrade-assess.py` returns `BLUE_GREEN` (exit 10), or `BLUE_GREEN_REVIEW` (exit 11) after every `REVIEW` row has been read and judged harmless to the older release.
For `ROLLING` (exit 0) roll out pod by pod; for `RECREATE` (exit 20) use the staged recreate in `~/workspace/notes/runbooks/SHIP-8022-keycloak-2682-master.md`.

How it works: a second Keycloak cluster (green) runs the new version against the same Aurora database, in its own Infinispan cluster.
Green's first pod migrates the schema while blue keeps serving; because the schema change is additive, blue keeps working on it.
When every green pod is Ready, the Service selector moves from blue to green in one apply, and ingress-nginx follows within about a second.
Nothing is copied, so no write is lost, unlike the Aurora-clone blue/green rejected on 2026-12-09.

What it does not remove:
- Upstream does not support two minor versions on one database at the same time ("older sites writing data that other sites assume to be already migrated").
  The overlap is limited to green's startup, and admin changes are frozen for the whole window.
- Without the `stateless` feature, in-progress logins (authentication sessions) live only in blue's memory, so users mid-login at the cutover restart their login.
  Signed-in user sessions, offline sessions and login-failure counters are in the database (persistent user sessions and `login-failures:v2` are defaults in 26.8) and survive.
- Blue and green do not invalidate each other's caches (`--cache-embedded-cluster-name` without `stateless`), which is why admin changes are frozen until blue is stopped.
- Database migrations stay one-way: once green has written data in the new form, the Aurora snapshot is the only full rollback.

## Step 0: One-time hecate support (one PR, then every environment)
- [ ] In `iac/modules/fidel/keycloak/k8s_deployment`, add an optional second StatefulSet, `<short_name>-green`, whose pod label `app.kubernetes.io/component` is `<short_name>-green`, so that the existing selectors of blue, its HPA, PDB and Service never match green pods.
- [ ] Give green `KC_CACHE_EMBEDDED_CLUSTER_NAME=keycloak-green`; leave blue on the default `ISPN` so blue does not restart. Both use `jdbc-ping` on the same database, so different cluster names are what keeps them apart.
- [ ] Add inputs `green = { image_version, replicas }` (null means no green StatefulSet) and `active = "blue" | "green"`, and make the Service, both ingresses and the HPA target follow `active`.
- [ ] Add a PDB for green and copy blue's probes, preStop, resources, env and service account.
- [ ] Check Aurora `max_connections` against both clusters at full size: (blue replicas + green replicas) times the Keycloak pool maximum (`db-pool-max-size`, default 100) plus everything else on the instance.
- [ ] Atlantis plan on every environment must show only additions (no blue restart, no Service change while `active = "blue"`).
- [ ] Rehearse Steps 2 to 5 end to end in staging with a same-version green (for example 26.8.2 to 26.8.2) to measure the cutover with no migration involved.

## Step 1: Assess the upgrade (day before)
- [ ] Run `misc/upgrade-assessment/kc-upgrade-assess.py <running image tag> <target> --fetch` in this fork and save the report on the ticket or in the PR.
- [ ] For `BLUE_GREEN_REVIEW`, write one line per `REVIEW` row and per Java migration saying why blue survives it; if any row breaks blue, stop and use the recreate runbook.
- [ ] Read the upstream upgrade notes (`docs/documentation/upgrading/topics/changes/changes-<major>_<minor>_<patch>.adoc` at the target tag, for every version in between) for behaviour changes such as the 26.8 `kc-admin-api` scope, and prepare the post-migration fixes for Step 3.
- [ ] Confirm the target image exists in ECR and has a scan result.
- [ ] Prepare the four hecate PRs for the environment: green up (Step 3), cutover (Step 4), blue on target and back to blue (Step 6).
- [ ] Announce the window and the admin-change freeze: no realm, client, user-federation or Admin API writes, which includes hecate keycloak applies, client rotation, argus and keycloak-audit jobs.
- [ ] Get JIT platform-tooling Full_Administrator (`tre`) for production.

## Step 2: Open the window
- [ ] Open live monitoring before the first change: `kc-live start <env> --split`, plus `kc-monitor.py` from hecate `docs/runbooks/keycloak-availability-monitor` with a 60 s baseline.
- [ ] Take a manual Aurora snapshot of `keycloak-identity-<env>-*` and wait until it is available.
- [ ] Pin blue's HPA at its current replica count.
- [ ] Start the admin-change freeze and `mark` it in the monitor.

## Step 3: Bring up green
- [ ] Apply PR "green up": `green = { image_version = <target>, replicas = <blue replicas> }`, `active = "blue"`.
- [ ] Watch green's first pod log for the Liquibase migration and "Migrating older model to"; record how long it takes.
- [ ] Gate: the blue error rate and latency in the monitor do not change while and after the schema migrates. If they do, go to the rollback in Step 7 at once.
- [ ] Wait until every green pod is Ready.
- [ ] Smoke-test green directly (`kubectl port-forward statefulset/<short_name>-green 8080`): a client-credentials token, an authorization-code login, and an Admin API call with a service account.
- [ ] Apply the post-migration fixes prepared in Step 1, if any (they change the shared database, so blue sees them too).

## Step 4: Cutover
- [ ] Apply PR "cutover": `active = "green"`.
- [ ] Confirm the Service endpoints list only green pods (`kubectl get endpointslices -l kubernetes.io/service-name=<short_name>`).
- [ ] Watch the monitor for 15 minutes: token issuance, the authorizer path, the admin console, error rate.
- [ ] Record the measured impact; the expectation is no failed API calls and only in-progress logins restarted.

## Step 5: Soak (rollback window)
- [ ] Keep blue running, unused, for the agreed window (suggested 1 hour in staging, 24 hours in production).
- [ ] Keep the admin-change freeze until Step 6, because blue's caches go stale as green writes.

## Step 6: Close out
- [ ] Apply PR "blue on target": blue `image_version = <target>` while `active` stays `"green"`; blue restarts on the new version without serving and runs no migration.
- [ ] Wait until every blue pod is Ready, then apply PR "back to blue": `active = "blue"` and `green = null`. The switch is between two clusters on the same version.
- [ ] Unpin the HPA, lift the admin-change freeze, and announce the end of the window.
- [ ] Record the migration time, the cutover impact and anything this runbook got wrong, and update it.
- [ ] Delete the manual snapshot after 7 days.

## Step 7: Rollback
- [ ] Before the cutover: set `green = null`; blue never stopped serving, and the additive schema stays in place.
- [ ] After the cutover, within the soak window: restart blue to clear its stale caches (`kubectl rollout restart statefulset/<short_name>`, with Rajesh's OK), wait until it is Ready, then apply `active = "blue"`. Data that green wrote in new columns or tables is ignored by blue.
- [ ] If blue misbehaves on data green wrote, or after the soak window: restore the Step 2 snapshot (recreate, with downtime).
