# Settings

| Variable | Meaning |
|---|---|
| `APPROV_DATA` | Data folder (default `./approv-data`; `/data` in Docker) |
| `APPROV_REMOTE` | Copy every save here: `s3://bucket/prefix` or a folder |
| `APPROV_S3_ENDPOINT` | Address of an S3-compatible server, if not AWS |
| `APPROV_BACKUP` | Folder or `s3://` URL for scheduled backups and the **Back up now** button |
| `APPROV_BACKUP_HOURS` | Hours between scheduled backups (default 24) |
| `APPROV_HISTORY_DAYS` | Days of row history to keep (default 30). The audit trail is always kept |
| `APPROV_ADMIN_PASSWORD` | Create the `admin` user with this password and skip the setup screen |
| `APPROV_SECRET_KEY` | Token signing key. If unset, one is kept in the data folder |
| `APPROV_CORS_ORIGINS` | Browser origins allowed to call the API (none by default) |
| `APPROV_ENTRA_TENANT_ID`, `APPROV_OIDC_CLIENT_ID`, `APPROV_OIDC_CLIENT_SECRET` | [Single sign-on](sso.md) |
| `APPROV_URL` | The address people use, for the sign-in redirect |
| `ANTHROPIC_API_KEY` | Turns on the [AI features](ai.md). `APPROV_AI=off` turns them off again |
| `APPROV_AI_MODEL` | The Claude model to use |

S3 credentials come from the usual AWS variables or profile.

Mail goes over STARTTLS and the server's certificate is checked. For a relay with
a certificate of its own, set `SMTP_TLS_VERIFY=0`, or better, add its authority
to the system's. A workflow step that names its own `smtp_host` must bring its
own `smtp_user` and `smtp_pass`.

`approv start` listens on this computer only; `--host 0.0.0.0` changes that.
Run one ApproV per data folder.
