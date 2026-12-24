# Changelog

All notable changes are listed here. The project follows [semantic versioning](https://semver.org/).

## Unreleased

## 2.0.0

A rebuild of 1.x. Read [Upgrading from 1.x](https://mze3e.github.io/approv/data/#upgrading-from-1x) first.

### Added
- Storage in FlashDuck, copied to S3, with backups and restore drills.
- Single sign-on with Microsoft Entra ID and other OpenID Connect providers.
- Workflow steps for decisions, parallel work, timers, sub-workflows, email, SMS and HTTP.
- Designer, inbox with claim and out of office, comments and files on cases.
- Reports, read-only SQL, health page and data retention.
- AI drafting, agent steps, questions over data and an MCP server.

### Changed
- The person who started a case can no longer approve it unless the workflow allows it.
- Disabled accounts and removed roles take effect on the next request.
