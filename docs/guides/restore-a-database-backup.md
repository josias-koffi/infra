# Restore Koklo's database from a backup (staging)

Runbook for ticket **KO-309** (Koklo v0.1.0): daily encrypted backups kept off
the server, and one restore tested on staging and written down here.

> **Status: no restore has been tested yet.** Nothing below was run by the
> person who wrote it (no access to the servers). The test log at the end is
> empty on purpose: fill it in after the first real run, and fix any step that
> turns out wrong.

General restore notes (volumes, rebuilding a server) are in
[backups-and-restore.md](backups-and-restore.md). This page is the
step-by-step for **one database, on staging**.

## 1. What exists today

Koklo's `.deploy/manifest.yaml` (repo `koklo-dev/koklo`) declares two Postgres
17 databases, `core` (the real one, Drizzle) and `db` (legacy Prisma, kept for
the data migration). It has no `backups:` block, so the platform defaults
apply (`modules/dokploy-app/backups.tf`, `locals.tf`):

| Property | Value | Where it comes from |
|---|---|---|
| Schedule | daily, 03:00 (server time) | `backup_db_cron` default |
| Where | Cloudflare R2, a bucket per environment (`R2_BACKUP_BUCKET_PROD` / `_STAGING`), never the VPS disk | `platform/destinations.tf` (`dokploy_destination.backups`) |
| Paths | `db/koklo/<env>/core/` and `db/koklo/<env>/db/` | `backup_db_prefix` |
| Retention | 35 dumps in production, 7 in staging | `backup_keep` |
| Access | one token per bucket: staging cannot read production backups | `platform/destinations.tf` |
| Checked | weekly, `backup-verify.yml`: newest dump < 26 h old, restored into a throw-away container, query > 0 | `scripts/backups.py verify` |

`modules/dokploy-app/tests/manifests.tftest.hcl` (`koklo_*_database_backups`)
pins this for both Koklo databases, so a change of default cannot silently
remove them.

## 2. Encryption: what is and is not true

Be careful with the word "encrypted". Honest state:

- **At rest on R2: yes.** Cloudflare R2 encrypts every object at rest
  (AES-256, keys managed by Cloudflare). This is on for all buckets, nothing to
  configure, and it is not under our control either.
- **In transit: yes** (HTTPS to R2).
- **Client-side encryption of the dump (only we hold the key): no.** Nothing in
  this repo encrypts the dump before it leaves the server, and Dokploy's backup
  feature, as used here, uploads the `pg_dump` output as is (gzip). Anyone with
  the R2 token or a Cloudflare account admin can read the dumps. The
  `include_encryption_key = true` flag set in `backups.tf` is a provider
  attribute whose effect on the dump content was **not verified** from this
  repo: do not rely on it as dump encryption.
- **EU storage:** set `EU_BACKUP_BUCKETS=true` (see
  [backups-and-restore.md](backups-and-restore.md#buckets-de-sauvegarde-dans-lue-rgpd))
  for a guaranteed EU jurisdiction. This is about location, not encryption.

Koklo stores AI provider keys encrypted by the application
(`KOKLO_ENCRYPTION_KEY`, a locked secret), so those columns are ciphertext in
the dump, and are unreadable without that key (see the warning in step 5).
Everything else (emails, project data) is plaintext in the dump.

### Option if client-side encryption is required (not applied)

Not implemented, because it needs a key that only Jo can create and keep. The
least invasive shape:

1. Generate an [age](https://age-encryption.org) key pair on a trusted machine;
   keep the **private key** in a password manager and offline (never in this
   repo, never in GitHub secrets alone). Only the public key is shared.
2. Add a scheduled job (new workflow, not `deploy-app.yml`) that downloads the
   newest dump from R2, runs `age -r <public key>`, and uploads the result to a
   **second** bucket (e.g. `…-encrypted`) with a write-only token.
3. Restore with `age -d -i <private key> | gunzip | psql …`.

Cost: one more bucket, token and workflow, and a key whose loss makes the
encrypted copy useless (the plain R2 dumps stay as the fallback). Decide first
whether the at-rest guarantee above is enough for v0.1.0.

## 3. Prerequisites for a restore test

- Operator access to the VPS (`ssh root@<vps20>`), as in
  [backups-and-restore.md](backups-and-restore.md).
- The **staging** R2 token (`R2_BACKUP_STAGING_ACCESS_KEY_ID` /
  `_SECRET_ACCESS_KEY`), the bucket name and `R2_ENDPOINT` (repo variables /
  secrets, see [configuration](../reference/configuration.md)). With
  `EU_BACKUP_BUCKETS=true`, the endpoint is the `.eu.` one and the bucket ends
  with `-eu`.
- `aws` CLI on your machine.
- A time window: Koklo staging is down or read-only during step 4.

**Staging and production share one server (`vps20`).** Every command below
names the staging container; check the name twice before running `psql` or
`dropdb`.

## 4. Restore the latest backup onto staging

Replace the `<…>` placeholders. Record the start time for the test log.

```bash
# 0. Set the S3 coordinates (staging bucket only)
export AWS_ACCESS_KEY_ID=…  AWS_SECRET_ACCESS_KEY=…  AWS_DEFAULT_REGION=auto
export R2_ENDPOINT=…  BUCKET=…            # the STAGING bucket

# 1. Find the newest dump of the core database
aws s3 ls "s3://$BUCKET/db/koklo/staging/core/" --endpoint-url "$R2_ENDPOINT" --recursive | sort | tail -3
#    -> note the key of the last line (this is "backup used" in the log)

# 2. Download it and check it
aws s3 cp "s3://$BUCKET/<key>" ./koklo-core.dump.gz --endpoint-url "$R2_ENDPOINT"
gzip -t koklo-core.dump.gz && ls -l koklo-core.dump.gz
gunzip -c koklo-core.dump.gz | head -c 5      # "PGDMP" = custom format (pg_restore); else plain SQL (psql)
```

Before touching anything, take a **safety dump of staging as it is now**, so
the restore itself can be rolled back (section 6):

```bash
ssh root@<vps20>
docker ps --format '{{.Names}}' | grep -i 'koklo.*core'      # pick the STAGING one
PG=<staging-core-container>
docker exec "$PG" pg_dump -U koklo -d koklo -Fc > /root/koklo-staging-before-restore-$(date +%F-%H%M).dump
exit
```

Quick reference counts, to compare after (run in the same `ssh` session if you
prefer):

```bash
docker exec "$PG" psql -U koklo -d koklo -tA -c \
  "select 'organizations',count(*) from organizations union all select 'users',count(*) from users \
   union all select 'projects',count(*) from projects union all select 'members',count(*) from members"
```

Stop what writes to the database, restore, restart:

```bash
# 3. Stop the writers (Dokploy panel -> koklo / staging -> stop `api` and `worker`;
#    leave the Postgres service `core` running). Do NOT stop anything of the
#    production environment.

# 4. Copy the dump to the server and restore into a fresh database
scp koklo-core.dump.gz root@<vps20>:/root/
ssh root@<vps20>
PG=<staging-core-container>
docker exec "$PG" psql -U koklo -d postgres -c "drop database koklo with (force)" -c "create database koklo owner koklo"

# plain SQL dump:
gunzip -c /root/koklo-core.dump.gz | docker exec -i "$PG" psql -q -U koklo -d koklo -v ON_ERROR_STOP=0
# custom-format dump (PGDMP header):
gunzip -c /root/koklo-core.dump.gz | docker exec -i "$PG" pg_restore -U koklo -d koklo --no-owner --no-acl
```

`ON_ERROR_STOP=0` keeps going on errors; read the output and write down any
`ERROR:` line in the log, a clean restore prints none. (If the dump contains
`CREATE EXTENSION` lines the `koklo` user cannot run, note them: do not
silently ignore.)

```bash
# 5. Start the writers again: Dokploy panel -> start `api`, then `worker`.
#    The API applies pending migrations at boot, if any.
```

> **Secrets travel separately.** The dump holds AI provider keys encrypted
> with `KOKLO_ENCRYPTION_KEY` and sessions signed with `BETTER_AUTH_SECRET`.
> Both are `lockedSecrets` of the *staging* environment and never change
> there, so restoring a **staging** dump onto staging keeps them valid. A
> **production** dump restored onto staging would have keys that staging
> cannot decrypt (and would put real customer data on staging: do not do it
> without an explicit decision).

## 5. Verify

Run all of these; every one must pass.

| # | Check | How | Expected |
|---|---|---|---|
| 1 | API is up | `curl -fsS https://app-staging.koklo.dev/health` and `/api/health` | `{"ok":true}` |
| 2 | Public config answers (the deploy healthcheck) | `curl -fsS https://app-staging.koklo.dev/api/config` | HTTP 200 JSON |
| 3 | Row counts | the `select … count(*)` query above, after the restore | the same counts as the dump's day: equal to the pre-restore counts only if staging did not change since that dump. Record both. |
| 4 | Migrations coherent | API log at start (Dokploy -> `api` -> Logs) | no migration error, no crash loop |
| 5 | Awa's desktop opens | sign in as Awa Diallo (below) | the organization picker lists **Atelier Lumière** and **Studio Nord**; Atelier Lumière opens her desktop with the project **Portail de réservation** (Product space); Studio Nord shows **Refonte du site** |
| 6 | Another person | Marie Lefèvre (client) | sees "Portail de réservation" in the Salon Lumière client space |
| 7 | Write works | create a throw-away project or edit a note, reload | it persists; delete it afterwards |

Notes on check 5 and 6, which depend on what staging actually contains:

- These names (Awa Diallo, Atelier Lumière, Studio Nord, Portail de
  réservation, Refonte du site, Marie Lefèvre) come from Koklo's demo seed
  (`apps/api/src/seed/demo.ts`). **Koklo refuses `/api/dev/sign-in/<person>`
  outside development** (the API will not start with `KOKLO_DEV_SIGN_IN=1` and
  `APP_ENV=staging`), so on staging Awa signs in the normal way (email code or
  GitHub) with the address registered on her account. Find it with:
  `select email from users where name = 'Awa Diallo'` (run with the same
  `docker exec … psql` as above).
- If staging has no demo data (it was never seeded), replace 5 and 6 with: pick
  two real people and their organizations from the *pre-restore* counts
  (`select o.name, count(p.id) from organizations o left join projects p on
  p.organization_id = o.id group by 1`), and check the same names and project
  counts appear in the UI after the restore. Write the chosen ones in the log.
- Never run `pnpm seed` on this database: it empties it.

Suggested addition to Koklo's manifest (in `koklo-dev/koklo`, not here), so the
weekly automatic restore test checks something meaningful instead of a table
count: `databases.core.verify.query: "select count(*) from organizations"`.

## 6. Roll back

If a check fails and the cause is not obvious in 15 minutes:

```bash
# stop api + worker in the panel, then, on the server:
PG=<staging-core-container>
docker exec "$PG" psql -U koklo -d postgres -c "drop database koklo with (force)" -c "create database koklo owner koklo"
docker exec -i "$PG" pg_restore -U koklo -d koklo --no-owner --no-acl < /root/koklo-staging-before-restore-<date>.dump
# start api, then worker; re-run checks 1-3
```

Alternatively redeploy staging from the panel and restore an **older** dump
(step 4 with another key). Production is untouched by this procedure; if
something production-side looks wrong, stop and call it an incident.

Delete the safety dump and the downloaded dump files when you are done (they
contain user data): `rm /root/koklo-*.dump* koklo-core.dump.gz`.

## 7. Production

Restoring production uses the same steps with the production bucket, prefix
`db/koklo/production/core/`, production containers and `app.koklo.dev`, and
always **after** a successful staging test and a fresh safety dump. Announce a
maintenance window first.

## 8. Restore test log

Fill one row per restore test. Keep failed tests too.

| Date | Backup used (R2 key) | Duration (start → app verified) | Result (pass / fail, checks 1–7) | Who | Notes (errors, fixes to this page) |
|---|---|---|---|---|---|
| | | | | | |
| | | | | | |
| | | | | | |
