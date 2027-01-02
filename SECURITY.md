# Security policy

## Reporting a vulnerability

Please report a vulnerability in Assizio privately. Do not open a public issue, pull request or discussion for it, and do not post details anywhere else until a fix is out.

There are two private ways to reach us:

- **GitHub private vulnerability reporting (preferred).** Open the [report form](https://github.com/Assizio/Assizio/security/advisories/new), or choose the **Security** tab of the public Assizio repository and then **Report a vulnerability**. You need a GitHub account. Only you, the maintainers and anyone added to the report can see it.
- **Email.** Write to `security@assizio.com` if you do not have a GitHub account or cannot use the form. Email is not end-to-end encrypted, so leave out the most sensitive details and we will agree a safer way to send them.

Please use one route for each report, and include:

- the version (the footer of every page, or `python -m app.cli version`);
- whether it is a self-hosted install or the hosted service;
- the steps to reproduce it, and what an attacker gains;
- anything that would help us check it, such as a request and response with all secrets removed;
- whether it is already being used in attacks or is already public, as far as you know.

Never send a real password, token, `.env` file or key, or anyone's personal data. If a report needs one, say so and we will agree another way.

Please test only on an install you own or have permission to test. The demo company (`./install.sh --demo`) is a good place to reproduce a problem without real data.

This policy covers Assizio Core, its Compose and release bundle (`compose.yaml`, `install.sh`, `assizio-upgrade`), Assizio Intelligence, the on-site collector and the hosted service. It does not cover your own reverse proxy, host or PostgreSQL server, or the vendor products the connectors read.

## Isolation and tenancy boundary

An Assizio instance serves **one organisation** (and can connect multiple Microsoft 365 tenants and multiple connectors per kind under that organisation).

- **Hard isolation between separate organisations or MSP customers:** deploy separate Assizio instances with separate databases (the hosted fleet uses one dedicated instance per organisation).
- **Scoped access for internal IT teams within one organisation:** use Tag-Based Access Restrictions (enforced at the data query layer) together with built-in or custom roles.
- **Multi-company mode is retired (since v4.7.0):** creating a second `Company` row is disabled. Do not treat multiple `Company` rows inside one shared database as a tenant security boundary.

For anything that is not a security problem, open an issue. Licensing questions go to `licensing@assizio.com`.

## What to expect

- We acknowledge a report within 5 working days.
- We aim to assess it within 15 working days, and tell you whether we accept it as a vulnerability and how serious we think it is.
- We escalate urgent cases promptly, such as a flaw that is already being used in attacks. Put "urgent" in the title or subject and say why.
- We do not promise a date for a fix, because that depends on the problem. We tell you when the fix ships.
- We credit you in the release notes if you wish. Tell us if you prefer not to be named.

Working days are Monday to Friday, except public holidays in England. If you do not hear from us in the times above, add a note to your GitHub report or reply to your own email.

## Supported versions

| Version | Security fixes |
| --- | --- |
| The latest release | Yes |
| Any older release | No. Upgrade to the latest release. |

The latest release is the newest entry in [CHANGELOG.md](CHANGELOG.md). Every release is a full replacement of the one before it, and we do not maintain older release lines. [Upgrading](docs/DEPLOY.md#upgrading) has the steps. We upgrade the hosted service ourselves.

## If you think your own install has been attacked

Contain it first, then tell us if the cause may be a flaw in Assizio.

- **Stolen `.env` or key:** treat every value in the file as known to the attacker and replace it. Follow [Moving to a new encryption key](docs/DEPLOY.md#moving-to-a-new-encryption-key) for `ENCRYPTION_KEY`. If a copy of the database or a backup may have been taken too, also change each stored connector credential at the vendor.
- **Stolen API token:** revoke it under Settings, API tokens, then make a new one.
- **Stolen connector credential:** change it at the vendor, then enter the new one in Assizio.
- **Compromised account:** another admin deactivates it, which signs it out, and revokes its API tokens. Then check the audit log for what it did, including any accounts, tokens or connectors it added.
