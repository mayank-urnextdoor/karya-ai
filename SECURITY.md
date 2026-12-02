# Security policy

## Supported versions

karya-ai is alpha software. Security fixes go into `main` and the next release; older releases are not
patched.

| Version | Supported |
| ------- | --------- |
| 0.1.x   | Yes       |

## Reporting a vulnerability

Please report vulnerabilities privately through
[GitHub private vulnerability reporting](https://github.com/mayank-urnextdoor/karya-ai/security/advisories/new).
Do not open a public issue for a security problem.

Include what you can: the affected component (agent, connector, pack, dashboard or CLI), steps to
reproduce, the impact you expect, and any suggested fix. You will get an acknowledgement within a few
days, and a fix or a decision as soon as the issue is confirmed.

## Scope

In scope: approval and guardrail bypasses, prompt-injection paths that lead to unapproved actions,
secret or customer-data exposure in logs or the dashboard, dashboard authentication, sessions, CSRF and
CSP, and connector request forgery.

The design is described in the [README safety model](README.md#safety-model) and in
[ARCHITECTURE.md](ARCHITECTURE.md#14-security-model).
