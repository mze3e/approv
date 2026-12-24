# Your data

With `APPROV_REMOTE` set, an action shows as saved only once its copy is there.

```bash
approv backup /some/folder        # a copy of everything (ApproV stopped)
approv restore /some/folder       # into an empty data folder; also a .zip or s3:// URL
approv drill /some/folder         # check that it restores; touches nothing
approv sql "SELECT * FROM workflow_instances"    # read-only SQL, any time
```

To recover after losing a server, restore from the S3 location and keep copying
to it: `approv restore s3://my-bucket/approv --remote s3://my-bucket/approv`.

### Upgrading from 1.x

Version 1 kept its data in `approv.db`. Stop ApproV, then, before first starting
the new version:

```bash
approv import-sqlite approv.db
```

Users, passwords, cases and audit entries keep their numbers. Old workflow
definitions keep working; `approv convert workflow.yaml --form form.yaml` prints
one in the current format. The S3 backup
settings `APPROV_S3_BUCKET` and `APPROV_DB_PATH` are no longer used.

A step that named no role could be acted on by anyone signed in; now it is the
starter's. If only someone else may fill in one of its fields (the 1.x sample's
president step is one), an administrator passes the task to them on **Pending
Items → Pass on anyone's task**.

**Another thing behaves differently:** the person who started a case can no longer
act on a step that asks for a role, even if they hold it. A case waiting on such
a step needs someone else with the role. If a workflow should let people approve
their own requests, add `allow_self_approval: true` to it; cases already running
keep the definition they started with.

## Health, backups and keeping data

The **Health** page (administrators) shows storage, jobs, the audit check and
backups, and lists anything that needs attention.

With `APPROV_BACKUP` set, a backup is written on schedule. **Test restoring it**
restores the latest one into a temporary folder and checks its files and audit
trail. To restore for real: stop ApproV, move the data folder aside, run
`approv restore <backup>` and start again.

Each workflow can have a limit on how long data is kept. Once a day, finished
cases older than that lose their answers and attached files. Nothing is removed
unless you set a limit, and the page first says how many cases it affects. The
audit trail stays, including comments. Backups and row history still hold the
data until they expire (`APPROV_HISTORY_DAYS`), so delete old backups too if the
data must be gone.

## Audit trail

Each audit entry holds a hash of itself and the entry before. `approv verify-audit`
(or **User Admin → Audit**) reports a changed or removed entry. Someone able to
rewrite the stored data could rebuild the chain, so note the latest hash somewhere
else now and then if you need to prove nothing changed.
