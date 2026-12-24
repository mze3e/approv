# approv

An open source workflow approval engine built with FastAPI and Streamlit. Its data
is kept by [FlashDuck](https://github.com/mze3e/FlashDuck) in a folder, optionally
copied to S3. There is no database server to run.

Guides: [administrator](docs/admin-guide.md), [workflow author](docs/author-guide.md),
[developer](docs/developer-guide.md).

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
2. Sign in. Five workflows are ready: purchase, leave, expense, supplier
   onboarding and IT access. On **User Admin**, create a user with the `APPROVER` role and, for
   large amounts, one with the `FINANCE` role.
3. On the home page, start **Purchase request**, fill in the item and amount,
   and press **Submit**.
4. Sign in as the approver, open the request from **Pending Items** and press
   **Approve**. Requests over 1000 then wait for Finance.

The audit trail under the form shows who did what and when.

To try sample users instead (`admin`, `requester`, `manager`, `finance`, `hr`,
`legal`, `security`, `it`, `director`), start with `APPROV_SEED_DEMO=1` on empty data. Each password is the username. Never use this on a server others can
reach.

## Sign in with Microsoft Entra ID

The administrator from setup stays as an emergency local account. Everyone else
can sign in with Entra ID. In the Entra admin centre:

1. **App registrations → New registration.** Single tenant. Add a **Web** redirect
   URI: `http://localhost:8501/oauth2callback`, or your public address followed
   by `/oauth2callback`.
2. **Certificates & secrets → New client secret.** Copy the value.
3. **App roles → Create app role** for each role, with a **Value** such as
   `APPROVER` or `FINANCE`.
4. **Enterprise applications →** your app **→ Users and groups:** give people
   those roles. Turn on **Properties → Assignment required** so that only
   assigned people can sign in.

Then start ApproV with:

```bash
export APPROV_ENTRA_TENANT_ID=<Directory (tenant) ID>
export APPROV_OIDC_CLIENT_ID=<Application (client) ID>
export APPROV_OIDC_CLIENT_SECRET=<the secret value>
export APPROV_URL=https://approv.example.com    # only if not http://localhost:8501
approv start
```

- A role value grants the ApproV role of the same name. **User Admin → Sign-in
  mappings** maps other values, or limits a role to one workflow.
- Roles are replaced at every sign-in, so removing one in Entra removes the
  access. A session lasts at most 8 hours. To cut access at once, disable the
  account in User Admin.
- Other OpenID Connect providers work too: set `APPROV_OIDC_METADATA_URL`
  instead of the tenant id, and `APPROV_OIDC_ROLES_CLAIM` if roles are not in
  `roles`.

## Settings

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
| `APPROV_ENTRA_TENANT_ID`, `APPROV_OIDC_CLIENT_ID`, `APPROV_OIDC_CLIENT_SECRET` | Single sign-on (above) |
| `APPROV_URL` | The address people use, for the sign-in redirect |
| `ANTHROPIC_API_KEY` | Turns on the AI features (below). `APPROV_AI=off` turns them off again |
| `APPROV_AI_MODEL` | The Claude model to use |

S3 credentials come from the usual AWS variables or profile.

Mail goes over STARTTLS and the server's certificate is checked. For a relay with
a certificate of its own, set `SMTP_TLS_VERIFY=0`, or better, add its authority
to the system's. A workflow step that names its own `smtp_host` must bring its
own `smtp_user` and `smtp_pass`.

`approv start` listens on this computer only; `--host 0.0.0.0` changes that.
Run one ApproV per data folder.

## Your data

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

## Security

- Ten wrong passwords for one name in ten minutes and it must wait.
- A new password ends that account's earlier sessions. Disabling an account or
  removing a role takes effect on its next request.
- ApproV does not serve HTTPS. Put it behind a proxy that does before anyone
  uses it from another machine, and limit the size of requests there.
- Administrators write workflows, and a workflow can call any address this
  server can reach. Give the `ADMIN` role accordingly.

## Access rules

- A step with roles can be actioned by anyone holding one of them, **except the
  person who started the case**. Set `allow_self_approval: true` on the workflow
  or a step to change that.
- A step without roles can be actioned only by the person who started the case.
- A role can be held for everything, or for one workflow only (**User Admin →
  Workflow roles**). `ADMIN` is always for everything.
- A case is visible to its starter, anyone who has acted on it, whoever can act
  next, administrators and audit reviewers.
- With `require: all`, each approval must come from a different person.
- **User Admin → Access check** shows why someone can or cannot see a case.

## Everyday use

- **Inbox** (Pending Items): claim a task open to several people, release it, or give it to someone
  else who holds the role. Administrators can give any task to anyone, never to the requester.
- **Out of office**: name someone to act on your tasks between two dates. They can approve even without
  your role, never their own request, and the audit trail records whom they acted for.
- **Case page**: comments, attached files (10 MB each; `APPROV_MAX_UPLOAD_MB`), the timeline and a
  drawing of the workflow. Files are kept beside the data with their SHA-256 checksum, and are copied
  to storage and backups.
- **E-mail**: with `SMTP_HOST` set, people get a link when a task waits for them, and the requester
  when the case ends. `APPROV_URL` sets the address used in links (`approv start` fills it in).
  With single sign-on, a link opens the home page after signing in; use Pending Items.
- **Designer**: build a workflow from fields and steps, see it drawn, try it without saving anything,
  and publish. It reopens workflows it made, unless their YAML was edited by hand.

### Forms

```yaml
form:
  sections:
    - {title: Trip, fields: [kind, city]}
  fields:
    kind: {type: radio, options: [goods, travel]}
    city: {type: text_input, show_if: "kind == 'travel'", required: true}
    approver: {type: selectbox, options_from: "role:APPROVER"}   # or users, or list:NAME
    lines:
      type: table
      columns: {item: {title: Item}, cost: {title: Cost, type: number}}
      totals: {cost: total}
    total: {type: number_input}
  actions: {submit: {title: Submit}}
```

Lists for `list:NAME` are kept under Workflow Admin, Lists. A hidden field (`show_if`) counts as
unanswered. A step's `fields:` names what may be changed there and `hidden:` what is left off the page;
`hidden` is layout only, not a way to keep values secret.

## Reports

The **Reports** page shows where requests get stuck, how long cases take, what is
overdue and who holds the work. You can look at any past date, write your own SQL,
save it, and download any result as CSV or Parquet.

Administrators see every workflow. Others need the `access_audit_logs` permission
(the `REVIEWER` role), for all workflows or for one, and see only those.

A query runs on a temporary copy of the cases you may see. It holds no passwords
and cannot reach files or the network. It is stopped after 30 seconds. The page
shows 2,000 rows; a download holds up to 200,000. Past dates come from the times
recorded on cases and tasks; answers to forms are only available as they are now.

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

## Writing workflows

Edit them on **Workflow Admin**. Saving makes a new version; cases already
running finish on the version they started with. The shipped ones, in
[`approv/templates`](approv/templates), are the examples to copy from.

```yaml
format: 2
name: Purchase request
start: {next: request}          # add roles: [...] to limit who may start
steps:
  request: {type: task, assign: starter, actions: {submit: manager}}
  manager:
    type: task
    roles: [APPROVER]
    fields: []                  # fields editable here (comments always are)
    due: 2wd
    actions:
      approve:
        - {if: "amount <= 1000", to: done}
        - {to: finance}
      send_back: request
      reject: stop
  finance: {type: task, roles: [FINANCE], fields: [], actions: {approve: done, reject: stop}}
  done: {type: end, outcome: approved}
```

| Step type | Settings |
|---|---|
| `task` | `actions`, and one of `roles`, `users` or `assign: starter`; `require: all` (one approval from each role); `title`, `fields`, `due`, `remind_after`, `escalate_after` with `escalate_to` |
| `decision` | `routes`, or a `table` of `columns`, `rules` and `default` |
| `parallel` | `branches`, `next`, `join: all` (default) or `any`; a branch ends at the target `join` |
| `timer` | `wait`, `next` |
| `subworkflow` | `workflow` (its name), `next`, `input`, `output`; `child_outcome` holds how it ended |
| `email`, `sms`, `http` | who or what to send, `next`, `retries`, `on_error`; `http` can `save_as` the reply |
| `set` | `values` (field: expression), `next` |
| `end` | `outcome` |

- `stop` ends the case. A branch that reaches an end stops the other branches.
- Conditions use case fields with `and`, `or`, `not`, comparisons, `in`,
  arithmetic, `len`, `lower`, `number`, `today`, `days_between` and
  `field('name with spaces')`. An ordering comparison (`<`, `<=`, `>`, `>=`) with
  an empty value is false, so make "false" lead to the more careful path. `==`,
  `!=` and `in` treat an empty value like any other.
- With `require: all`, `reject` and `send_back` end the step at once. The step
  has one other action, which moves on when everyone has chosen it.
- Times are `30m`, `4h`, `2d`, or working time `4wh`, `2wd`, following the
  workflow's `calendar` (`timezone`, `workdays`, `start`, `end`, `holidays`;
  Monday to Friday 09:00-17:00 UTC unless set).

## AI and agents

All of it is optional. Without `ANTHROPIC_API_KEY`, agent steps go to a person
and the other AI buttons are not shown. With it, the text and files named below
are sent to Anthropic, which charges for each request. The default model needs
30-day data retention on your Anthropic account. If the model declines a
request, Anthropic may retry it on another Claude model.

### Agent steps

```yaml
  read:
    type: agent
    title: Read the invoice
    mode: extract               # extract, classify, draft or recommend
    instructions: Read the supplier and the total.
    input: [notes]              # the only answers the agent is given
    attachments: true           # and the files on the case (PDF, images, text)
    output: {supplier: text, amount: number}
    review: [APPROVER]          # who checks what it answered
    next: manager
```

- `classify` and `recommend` use `save_as: field` and `choices: [a, b]`.
- A person in `review` checks and can change the answers before the case moves
  on. `auto: true` skips that when the agent reports at least `confidence`
  (default 0.8) and filled in everything. `on_reject: target` adds a reject button.
- An agent can only write the fields named in `output`, never the status or an
  action, and those fields cannot be used as an email, SMS or web address.
- What it was given, what it answered, the model and the cost are kept on the case.

### Agent accounts and MCP

Under **User Admin**, tick **This is an agent account** for software. Such an
account cannot be an administrator, and can act only on its own requests and on
steps with `allow_agents: true`. Elsewhere it can read and comment.

`approv mcp` gives an MCP client the tools to list tasks, read, start and act on
cases, and comment, signed in as that account:

```json
{"mcpServers": {"approv": {"command": "approv", "args": ["mcp"], "env": {
  "APPROV_API_URL": "http://localhost:8000",
  "APPROV_AGENT_USER": "assistant", "APPROV_AGENT_PASSWORD": "..."}}}}
```

It needs `pip install "approv[mcp]"` (the Docker image has it) and a running ApproV.

### Drafting and questions

- **Designer → Describe it** drafts a workflow from a description, using your
  role names, and test-runs it. Nothing is saved until you publish it.
- **Reports → Ask a question** writes SQL and shows it. The model gets your
  question and the names of workflows, steps and fields, never the rows, and the
  query can read only what you can.

`approv eval` scores these features on a made-up test set, including cases that
try to give the model instructions through a form or a file.

## Emails and calls to other services

These run after the person's click, and are retried if they fail. What still
fails waits on **Workflow Admin → Jobs** to be retried or skipped. A server that
stops during a call makes it again on restart, so a service may get it twice;
web requests carry an `Idempotency-Key` header for that. Email needs `SMTP_HOST`
(and `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`); without it, mail is
only logged.

## Audit trail

Each audit entry holds a hash of itself and the entry before. `approv verify-audit`
(or **User Admin → Audit**) reports a changed or removed entry. Someone able to
rewrite the stored data could rebuild the chain, so note the latest hash somewhere
else now and then if you need to prove nothing changed.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest
```
