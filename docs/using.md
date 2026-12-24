# Everyday use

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
