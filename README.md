# approv

An open source workflow engine built with Python, FastAPI and Streamlit.

## Run

```bash
pip install -r requirements.txt
uvicorn api.main:app                      # API on port 8000
streamlit run client/🏠_Home.py           # UI, in a second terminal
```

On first start the API creates an `admin` user and prints its password once in the
API log. Sign in, then create users and give them roles.

To try the sample users instead, start the API with `APPROV_SEED_DEMO=1` on an
empty database. Each password is then the lowercase username (for example
`general_khan`). Never use this on a server others can reach.

## Settings

| Variable | Meaning |
|---|---|
| `APPROV_DB_PATH` | Database file (default `approv.db`) |
| `APPROV_SECRET_KEY` | Token signing key. If unset, one is generated beside the database |
| `APPROV_ADMIN_PASSWORD` | Password for the first `admin` user |
| `APPROV_CORS_ORIGINS` | Browser origins allowed to call the API (none by default) |
| `APPROV_S3_BUCKET` | Turns on hourly and on-demand backups to S3 |

## Access rules

- A step with roles can be actioned by anyone holding one of them.
- A step without roles can be actioned only by the person who started the case.
- A case is visible to its starter, anyone who has acted on it, whoever can act
  next, administrators and audit reviewers.
- `on_reject` on a step names where the Reject button leads.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```
