# Sign in with Microsoft Entra ID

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
