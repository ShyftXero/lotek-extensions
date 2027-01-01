# Plan: factory/452-registrar-infra-many-engagements-in

- **Status:** ready for review

## Purpose
First of the pieces of #452: a registrar server or domain can belong to several engagements. The core
provider hook, registrar's registration on it and scribble's report section follow. They need the hook
in lotek core first.

## Done
- `registrar_server_engagements` and `registrar_domain_engagements` replace `Server.engagement_id` and
  `Domain.checked_out_to`. `db.create_all` copies the old values over once, when a link table is new.
- Reading: one visible engagement is enough, and no surface names an engagement the caller cannot see.
- Changing or sharing an item needs operator capability on every engagement it is linked to.
- A page per server and domain to link and unlink, from the dashboard.

## Remaining
- [ ] lotek core: a hook where an extension registers as the provider of infra per engagement.
- [ ] registrar registers on it.
- [ ] scribble reads it through core and lists domains and IPs in the report (html and docx).

## Notes / gotchas
- The old columns stay in an upgraded database. Nothing reads them.
- `Server(engagement_id=...)` and `Domain(checked_out_to=...)` still work as write-only aliases, because a
  host may construct them.
