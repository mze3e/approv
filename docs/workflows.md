# Writing workflows

Edit them on **Workflow Admin**. Saving makes a new version; cases already
running finish on the version they started with. The shipped ones, in
[`approv/templates`](https://github.com/mze3e/approv/tree/main/approv/templates), are the examples to copy from.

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

## Emails and calls to other services

These run after the person's click, and are retried if they fail. What still
fails waits on **Workflow Admin → Jobs** to be retried or skipped. A server that
stops during a call makes it again on restart, so a service may get it twice;
web requests carry an `Idempotency-Key` header for that. Email needs `SMTP_HOST`
(and `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`); without it, mail is
only logged.
