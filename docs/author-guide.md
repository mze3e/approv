# Workflow author guide

For whoever turns a process into a workflow. The step types, form fields and
expression rules are listed in the [README](../README.md#writing-workflows);
this is how to get from a process to a working one.

## Build one

1. Write down who asks, who decides, what they need to see, and every way it can
   end.
2. Open **Designer**. Add the fields people fill in, then the steps. Or start
   from a template (**Workflow Admin → Templates**) and change it. With AI turned
   on, **Describe it** drafts one for you to check.
3. Try it in the Designer. Nothing is saved while you try.
4. Publish. Start one as a normal user and follow it to each ending.

For what the Designer cannot draw (parallel branches, timers, services, tables of
rules), edit the YAML on **Workflow Admin**.

## Rules that save trouble

- Roles, not names. People change; `roles: [APPROVER]` keeps working.
- Give every approval a way out: `approve`, `reject`, and `send_back` where the
  requester can fix something.
- Make "false" the careful path. `amount <= 1000` skipping Finance means an empty
  amount goes to Finance.
- Say what each step may change with `fields:`. An approver should not be able to
  edit the amount they approve.
- Do not add `allow_self_approval: true` to make testing easier; use a second
  account.
- Set `due` and `escalate_after` on anything that can sit forgotten.

## Changing a workflow that is in use

Publishing makes a new version. Cases already running finish on the version they
started with, so a change never strands them, and also never reaches them. To
move a case to the new rules, reject it and start again.

Deactivating a workflow stops new cases; running ones continue.

## Testing before you publish

- Walk each branch: under and over every limit, reject, send back.
- Leave optional fields empty and see which way the case goes.
- Check that the person who starts it cannot approve it.
- For agent steps, try a file or text that tells the model what to answer, and
  keep `review` on until you have seen enough real results to trust `auto`.

## Data people type

Everything in the form is visible to everyone who can see the case. Do not ask
for passwords or anything you would not want in a backup. `hidden:` changes the
layout only. Set a retention limit for workflows that collect personal data.
