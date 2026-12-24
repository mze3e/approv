# Security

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
