# approv

An open source workflow approval engine built with FastAPI and Streamlit. Its data
is kept by [FlashDuck](https://github.com/mze3e/FlashDuck) in a folder, optionally
copied to S3. There is no database server to run.

## Run

With Docker:

```bash
git clone https://github.com/mze3e/approv && cd approv
docker build -t approv .
docker run -p 127.0.0.1:8501:8501 -v approv-data:/data approv
```

Or with Python 3.11 or newer:

```bash
git clone https://github.com/mze3e/approv && cd approv
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install .
approv start
```

Then open http://localhost:8501.

The page is plain HTTP. Both commands above keep it on this computer. To let
others reach it, put a proxy that provides HTTPS in front.

## Set up and try it

1. The first screen asks for the **setup code** printed in the terminal (or in
   `docker logs`), your organisation's name, and an administrator password.
   Optionally give a place to copy the data to, such as `s3://my-bucket/approv`.
2. Sign in. On **User Admin**, create a user with the `APPROVER` role and, for
   large amounts, one with the `FINANCE` role.
3. On the home page, start **Purchase request**, fill in the item and amount,
   and press **Submit**.
4. Sign in as the approver, open the request from **Pending Items** and press
   **Approve**. Requests over 1000 then wait for Finance.

The audit trail under the form shows who did what and when.

To try sample users instead (`admin`, `requester`, `manager`, `finance`), start
with `APPROV_SEED_DEMO=1` on empty data. Each password is the username. Never use this on a server others can
reach.

## Settings

| Variable | Meaning |
|---|---|
| `APPROV_DATA` | Data folder (default `./approv-data`; `/data` in Docker) |
| `APPROV_REMOTE` | Copy every save here: `s3://bucket/prefix` or a folder |
| `APPROV_S3_ENDPOINT` | Address of an S3-compatible server, if not AWS |
| `APPROV_BACKUP` | Folder or `s3://` URL for a daily backup and the **Back up now** button |
| `APPROV_HISTORY_DAYS` | Days of row history to keep (default 30). The audit trail is always kept |
| `APPROV_ADMIN_PASSWORD` | Create the `admin` user with this password and skip the setup screen |
| `APPROV_SECRET_KEY` | Token signing key. If unset, one is kept in the data folder |
| `APPROV_CORS_ORIGINS` | Browser origins allowed to call the API (none by default) |

S3 credentials come from the usual AWS variables or profile.

`approv start` listens on this computer only; `--host 0.0.0.0` changes that.
Run one ApproV per data folder.

## Your data

With `APPROV_REMOTE` set, an action shows as saved only once its copy is there.

```bash
approv backup /some/folder        # a copy of everything (ApproV stopped)
approv restore /some/folder       # into an empty data folder; also a .zip or s3:// URL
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

Users, passwords, cases and audit entries keep their numbers. The S3 backup
settings `APPROV_S3_BUCKET` and `APPROV_DB_PATH` are no longer used.

## Access rules

- A step with roles can be actioned by anyone holding one of them.
- A step without roles can be actioned only by the person who started the case.
- A case is visible to its starter, anyone who has acted on it, whoever can act
  next, administrators and audit reviewers.
- `on_reject` on a step names where the Reject button leads.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest
```
