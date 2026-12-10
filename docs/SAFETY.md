# Safety contract

The production adapter now sends real model turns. Its safety contract is explicit preflight and conservative refusal, not an impossible promise of atomic remote execution.

## Included-usage checks

Before every external automatic continuation, and before substantive work inside an already-started native heartbeat:

- Authentication must be ChatGPT Plus, not API-key or another paid provider.
- Backend `accountId` must match the armed task, and `ordinaryUsageAllowed` must be literally true.
- A complete authoritative snapshot must be fresh. Time passing alone never authorizes execution.
- Every reported quota bucket is checked. The adapter does not guess a model mapping when `normalModelSlug` is null. Unknown window shapes pause instead of silently ignoring a bucket.
- Both the 300-minute and 10080-minute windows must have usage available, regardless of primary/secondary order.
- Weekly remaining usage must exceed the default 5% reserve. Weekly exhaustion disarms the task and requires fresh user action even after reset.
- Credits must explicitly report no balance, no unlimited credits and `hasCredits=false`. Nonzero or unknown balances refuse continuation.
- Spend control must be available and clear. Custom endpoints/providers and non-default speed tiers refuse continuation.

The official default ChatGPT endpoint is accepted. The original OpenAI provider, model, sandbox and approval configuration are restored rather than changed. No API key, billing purchase, paid fallback, account switch, upgrade or reset redemption is performed by the companion. Backend service limits remain authoritative throughout execution.

These checks establish the current included-usage path. They cannot reserve future quota or protect against a concurrent external account/configuration/billing change after the final read. A user who changes those settings while a continuation is being dispatched can create a race; no stronger guarantee is claimed.

## Task and concurrency checks

Each task is explicitly armed. **Add conversation** watches idle or running chats through ordinary manual turns without a submission on selection. Only a confirmed five-hour interruption or an opted-in context checkpoint pins a turn for recovery. A newer manual turn after that point stops the pending recovery. Cancellation, an identity or context change, missing history, and pending approval also stop automation. Global OFF disarms waiting work. Turning it back on requires selecting chats again.

An open turn owned by another runtime is a separate monitoring case. When a `notLoaded` reader reports `interrupted` or `inProgress` with no error or completion time, the adapter records an unresolved observation. It may be explicitly armed and watched for a confirmed result, but it cannot enter dispatch preflight. A confirmed cancellation still stops the task. If an already confirmed usage-limit failure becomes unresolved while waiting, the task pauses instead of using the older failure to continue.

The controller checks state again after `thread/resume`, then sends one contextual continuation. There is a short remaining cross-client read/submission race because the API has no conditional revision argument. Do not use the same armed conversation concurrently in another client. If user activity is observed, automatic continuation stops. Different projects/conversations remain usable normally.

SQLite uses full durability, atomic transactions and a unique outstanding-submission reservation per conversation. A crash/lost acknowledgement never causes a submission retry. Uncertain outcomes block further automatic dispatch in that conversation until inspected; other chats remain independent. This trades availability for avoiding duplicated operations; it is not a claim of remote exactly-once delivery.

## Opt-in context checkpoint recovery

Context recovery is disabled by default and recorded per arming. It permits a new turn only after a recognized context-budget checkpoint or structured context-window failure. The same fresh included-usage, identity, approval, reservation and attempt-limit checks still apply. A goal that is non-active or has an exhausted/unknown configured token budget blocks recovery. No goal or budget is changed. The model-reported checkpoint is evidence of a stop declaration, not proof of objective completion; unsupported or ambiguous final responses do not trigger recovery. See [Recovery modes](RECOVERY.md).

## Native admission boundary

Native scheduling is explicitly configured for a desktop-owned chat. The scheduler starts a normal model turn before the local guard can run. Codex’s account settings govern that admission; the companion cannot reserve included usage or guarantee a pre-inference billing check for it. The prompt authorizes no research, file changes, experiments or publishing unless `native-claim` returns `action=continue`. Automated tests cover this guard. A real scheduled native wake-up passed the guard and resumed saved research on 23 October 2026; this does not validate repeated checkpoint cycles or a natural quota reset.

The guard pins the heartbeat identity and original task configuration, checks the prior checkpoint and intervening turns, and reserves an admitted work turn durably. `native-finish` closes that reservation and reports checkpoint/completion/block. The external scheduler never dispatches native-bound tasks. OFF blocks further substantive work; pausing the heartbeat also stops future model wake-ups. No automatic approval or credit purchase is permitted.

## Operational defaults

The external engine allows up to three automatic continuation attempts per arming. Native mode allows at most ten admitted work turns, configurable downward to one. Temporary connection failures during monitoring retry with backoff capped at five minutes. Unverified allowance snapshots receive up to three retries. An uncertain submission requires inspection. The scheduler wakes every five seconds and schedules reset verification with a five-second buffer. These are engine defaults, not exposed GUI settings. Normally stopping the controller disarms tasks. Closing a window-owned controller also disarms; closing a service-owned control panel leaves background work enabled. OFF always disarms. On Linux, an armed controller holds a sleep inhibitor, without inhibiting screen locking or shutdown. It releases the inhibitor when recovery is OFF or no tasks remain armed. Actual suspend/reboot recovery remains unverified.

## Approvals and local data

The companion never approves sensitive actions. A server approval or input request pauses the registered task and remains unanswered. Approval routing from an independently connected desktop client to the daemon-owned turn is not verified; manually inspect Codex before continuing.

On Ubuntu state files use mode 0600 and newly created state directories 0700. An application ID prevents overwriting unrelated databases. State contains account/thread/project identifiers, safety metadata, and any recovery message you save. Auto-Resume keeps saved recovery messages out of the activity log and does not copy transcripts or credentials into its database. Logs do not include raw backend error messages. Public live evidence omits the test thread ID.

The socket is restricted to the current user's official daemon. Closing the window/connection does not kill an acknowledged running daemon turn. Uninstall preserves task history and never modifies Codex's files. Windows ACLs and transport behavior remain unverified.

## Native queue admission

A continuation gets a durable per-chat reservation before any message is sent. The background controller verifies fresh included usage, identity, pending approvals and the existing goal budget. Queue admission uses a client message ID that must appear in the actual started turn before Auto-Resume reports it as running. Missing acknowledgements or an unconfirmed start pause without retrying. The same guards apply to explicit idle-start intents saved by earlier versions, including the native guard's check for the exact reserved message identity and literal text.
