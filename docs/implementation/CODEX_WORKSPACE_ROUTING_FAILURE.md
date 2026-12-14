# Workspace routing failures before an image call

A Codex workspace discovery failure can produce a failed turn with an unloaded items view. An empty view, an expired lease or a lost connection cannot establish that the tool never ran.

The executor matches a single failed completion to the saved start, thread and turn and to the single complete rollout in that attempt's working directory. Both event sources must agree on the specific workspace discovery error and times. Only input and setup records may precede the terminal record. Missing, conflicting, additional tool, assistant or file evidence keeps the result unknown. The worker never starts another turn during reconciliation.

The version 1 terminal failure endpoint accepts the additional reason code `codex_workspace_routing_failed`. It requires a bound thread and turn, the original node and assignment, and no prior upload or receipt. The existing terminal failure transaction closes that assignment without a reward. Only a confirmed, uncanceled failure exposes this reason on the task view. The source application owns any subsequent provider decision.

Upgrade the service before the worker. An older service will reject the new evidence and leave the report pending. Older consumers keep their existing failed-task handling. No credentials, prompt text or rollout contents are added to the API. No database migration is required. Rollback should retain the journal and unconfirmed evidence for the same attempt.
