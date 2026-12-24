# AI and agents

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
