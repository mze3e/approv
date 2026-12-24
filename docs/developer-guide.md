# Developer guide

## The parts

```
Streamlit pages (approv/ui)  ->  FastAPI (approv/api)  ->  engine  ->  FlashDuck store
MCP client -> approv/mcp_server.py ->  |                    worker: timers, mail, web calls, agents
```

The pages only call the API, so anything they can do, a script can. The API's
own description is at `http://localhost:8000/docs`.

| Module | What it holds |
|---|---|
| `engine.py` | Moves cases between steps. All of it runs inside one transaction |
| `definition.py` | Reads and checks workflow YAML; converts the old format |
| `expr.py` | Conditions, without `eval` |
| `access.py` | Who may see and act. Put permission rules here, not in routers |
| `worker.py` | Runs queued jobs outside the transaction that queued them |
| `db.py` | Tables, migrations and the store |
| `forms.py`, `form_spec.py`, `designer.py` | Forms and the Designer's model |
| `reporting.py` | The copy of the data that report SQL runs on |
| `ops.py` | Backup, restore, health and retention |
| `ai/` | Agent steps, drafting, questions and their evaluation |

## Rules to keep

- Change data through `db.transaction()`. It is all saved or none of it is.
- Never call the network inside a transaction: queue a job. There is one writer,
  and a slow call would stop everyone.
- Jobs run at least once. A job must be safe to run again.
- Never edit a migration that has shipped. Add the next one to `MIGRATIONS` in
  `db.py`; `tests/upgrade/run.py` then checks that each earlier version upgrades.
- A published workflow version never changes.
- An agent account may do less than a person. New ways to change a case must
  ask `access.agent_may_act`.

## Adding a step type

1. Name its settings in `TYPES` in `definition.py` and check their values there.
2. Handle entering it in `engine.py`. If it waits on the outside world, queue a
   job and handle it in `worker.py`, including what happens when it gives up.
3. Teach `testrun.py` to walk through it, and the diagram to draw it.
4. Add it to the table in the README.

## Testing

```bash
pip install -e ".[dev]"
python -m pytest                      # about 10 to 25 minutes
python -m pytest tests/test_engine.py # one area
python tests/upgrade/run.py           # upgrades from every earlier version
python tests/load/run.py              # 300 people over ten minutes
```

The upgrade test needs the full git history and also
`boto3 python-jose[cryptography] python-multipart`, which old versions used.

## FlashDuck

ApproV installs FlashDuck from PyPI; the accepted versions are in `pyproject.toml`.
To work on both, `pip install -e ../FlashDuck` after installing ApproV. When ApproV
needs something new in FlashDuck, release FlashDuck first and raise the minimum here.
