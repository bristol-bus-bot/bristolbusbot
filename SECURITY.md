# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately using GitHub's
**private vulnerability reporting** (Security → Report a vulnerability on
this repository). That route reaches the maintainer directly without
disclosing the issue publicly.

Ordinary bugs (wrong delays, broken layout, a confused departure board)
belong in public issues, not security reports.

## Scope notes

- All public website routes are read-only consumers of locally collected open
  data, with no user accounts, no visitor cookies, no stored visitor data and
  no third-party scripts. An optional private, phone-paired spot-check page
  for the maintainer writes reports locally under
  `/var/lib/bristolbusbot/reports/reports.db` using scoped `HttpOnly`,
  `Secure`, `SameSite=Strict` cookies.
- The bot's control API binds to loopback on the production host and
  requires a bearer token; it is not internet-reachable.
- Secrets are never stored in this repository; CI scans both the working
  tree and full history on every push.

Reports about the underlying open-data feeds (BODS, TNDS, NaPTAN) should
go to their operators, though a heads-up is appreciated if this project
mishandles their data.
