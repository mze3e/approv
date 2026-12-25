# Administrator guide

For whoever installs ApproV and looks after it. Installation, settings, single
sign-on and backups are in the [other pages](index.md); this is the order to do
things in and what to watch.

## Before people use it

1. Run it where it will stay, with a data folder that survives restarts.
2. Put a proxy in front that serves HTTPS and limits request sizes to a little
   over `APPROV_MAX_UPLOAD_MB`. Set `APPROV_URL` to the address people type.
3. Set `APPROV_REMOTE`, so every save is also somewhere else, and
   `APPROV_BACKUP`, ideally a different place. A copy follows a mistake; a
   backup lets you go back before it.
4. Set `SMTP_HOST` and the other mail settings, or nobody is told that a task
   is waiting.
5. Set up [single sign-on](sso.md), and
   keep the setup administrator's password somewhere safe.
6. On **Health**, run a backup and **Test restoring it**.

## People and roles

- With single sign-on, roles come from the provider. Elsewhere, create users on
  **User Admin**.
- Give `ADMIN` to few people: an administrator writes workflows, which can call
  any address the server reaches, and can read every case.
- Use a workflow role where someone approves for one workflow only.
- Disable an account when someone leaves. It takes effect on their next click.
  Then pass on what they held: **Pending Items → Pass on anyone's task**.

## Looking after it

| Look at | For |
|---|---|
| **Health** | Anything needing attention: storage, failed jobs, the audit check, backups |
| **Workflow Admin → Jobs** | Mail or calls that gave up; retry or skip them |
| **Reports** | Overdue tasks and where requests wait |

`GET /health` on the API answers without signing in. `unconfirmed: true` means a
save has not reached `APPROV_REMOTE` yet.

Once a month, restore a backup on another machine or run
`approv drill /some/folder` against the backup.

## Upgrading

### The published Docker image

```bash
docker stop approv
docker run --rm -v approv-data:/data -v "$PWD":/backup alpine tar czf /backup/approv-data.tgz -C /data .
docker pull ghcr.io/mze3e/approv:2.0
docker rm approv
docker run --name approv -p 127.0.0.1:8501:8501 -v approv-data:/data ghcr.io/mze3e/approv:2.0
```

Give the last command the same `-e` settings you started with. For a newer minor
version, change the tag. To go back, stop and remove the container, unpack the
archive into an empty volume with `tar xzf`, and run the old tag on it. The
archive holds everything, keys included, so keep it somewhere private.

### From Python or a checkout

1. `approv backup /some/folder` with ApproV stopped.
2. `pip install -U approv`; or from a checkout, `git pull` and `pip install -U .`, or build the image again.
3. Start it. The data is changed to the new shape on the first start.

People sign in again after upgrading to 2.0. From 1.x, also read
[Upgrading from 1.x](data.md#upgrading-from-1x). To go back, restore the
backup from step 1 into an empty folder and run the old version.

## How much it can take

One server, one writer. Reads are answered from memory. A save takes about a
third of a second on a 4-core machine, so roughly three a second: enough for a
few hundred people through a working day. If many act in the same minute, their
saves queue and each waits its turn; none is lost. `tests/load/run.py` measures
this on your own hardware. A remote copy adds its upload time to each save.

Everything current is held in memory as well as on disk, and retention rules
keep it small. `APPROV_HISTORY_DAYS` only limits how much past history stays on
disk.

## When something is wrong

| Sign | What to do |
|---|---|
| "Another process has ... open" | A second ApproV is using the data folder. Stop it |
| "Another server has taken over this data" | Two servers share one `APPROV_REMOTE`. Keep one and restart it |
| "Saved on the server, but not yet copied to storage" | Check the storage and its credentials. It retries every 30 seconds |
| "Too many wrong passwords" | Wait ten minutes, or restart to clear the count |
| A case is stuck | **User Admin → Access check** shows who can act and why; failed steps are under Jobs |
| The setup code is lost | Restart; a new one is printed |
