## Reporting a Vulnerability

If you discover a security vulnerability, please **do not** open a public GitHub issue.

Submit your report through the [private vulnerability reporting form on GitHub](https://github.com/ZolKush/PulseBot/security/advisories/new).

Include the following details in your report.

- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

I aim to respond within 72 hours and release a fix within 14 days for confirmed issues.

## Scope

This bot monitors server infrastructure and manages user access via Telegram. The security policy covers the following areas.

- **Authentication bypass** — unauthorized access to bot commands
- **Command injection** — unintended execution of host commands
- **Privilege escalation** — gaining admin access without authorization
- **Sensitive data exposure** — API tokens, passwords or subscription links

## Out of Scope

- Denial of service attacks
- Issues in third-party dependencies (report to their maintainers)
- Theoretical vulnerabilities without proof of concept

## Security Measures

- Administrative actions require an active account with the appropriate staff role
- Monitoring reads server status through the Zabbix HTTPS API using the token's read permissions
- Secrets are loaded from a separate environment file or the process environment
