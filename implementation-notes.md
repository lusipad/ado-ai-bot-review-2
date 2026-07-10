# Implementation notes — Azure DevOps AI Review Bot

Plan: conversation plan approved on 2026-07-10

Implemented the webhook service, durable queue, repository-aware review tools, model gateway,
Azure DevOps comments/status integration, Windows authentication, Docker packaging, and tests.
Validated the complete event/review/recheck/question flow against the local Azure DevOps Server.

## Decisions

- Use a single FastAPI process with a durable SQLite queue for the initial workload of fewer than 20 PRs per day.
- Keep the review worker read-only and use Git/search tools instead of executing repository code.
- Support PAT authentication everywhere and Windows integrated authentication for an on-premises Windows service host.
- Keep at most eight new inline comments per run while retaining all structured findings in the summary.

## Deviations

- The initial plan assumed PAT authentication. Local Azure DevOps Server testing exposed a Windows Integrated Authentication requirement, so an optional `windows-auth` install mode was added without changing the default PAT deployment.
- The local HTTP Service Hook test used a path secret without Basic Auth because Azure DevOps Server correctly refuses to send Basic credentials to an HTTP endpoint. Production guidance remains HTTPS plus Basic Auth and source-IP filtering.

## Surprises

- The provided workspace was empty and was not an existing Git repository, so this implementation is a greenfield scaffold rather than a migration of existing YAML.
- Real Server testing rejected `FirstComparingIteration=0` for the first PR iteration; the line-comment context now clamps the first comparison iteration to 1.
- Security review found that raw diff text bypassed file-level secret redaction; diff output now goes through the same redaction before model submission.
- The local E2E used a deterministic fake model because no public model API key was available. It still exercised the real tool-call loop and all Azure DevOps writes.

## Questions for review
