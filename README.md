# OCI free instance plan

A small infrastructure deployment for Singapore West. It targets a new pass every 3.5–4 seconds and disables its workflow once all three primary Ubuntu 24.04 Minimal VMs and their boot performance are verified, OCI has accepted their notifications and the extra launch and disk verification are complete or its window closed without a launch.

| Shape | Quantity | Configuration | Boot disk per VM |
| --- | ---: | --- | ---: |
| VM.Standard.A1.Flex | 1 | 4 OCPUs, 24 GB memory | 100 GB at 10 → 120 VPUs/GB |
| VM.Standard.E2.1.Micro | 2 | Fixed micro | 50 GB at 10 → 120 VPUs/GB |

### Two time-limited additional A1 slots

Each additional A1 uses 2 OCPUs, 12 GB of memory and a 50 GB boot disk initially at 10 VPUs/GB, then 120 VPUs/GB. The five machines together can incur PAYG charges, with 8 A1 OCPUs, 48 GB of A1 memory and 300 GB of storage. The primary compartment still has its own 200 GB limit. The two additional A1s start with a combined 4 OCPUs, 24 GB and 100 GB. The separate resize can increase that total to 6 OCPUs and 36 GB with the same disks.

The workflow now selects `sg-arm-trial-02` through `OCI_TRIAL_TARGET`. It requires the completed first trial's launch, verified-running, disk binding and completion receipts. Only that specific original VM and 50 GB disk are excluded from the second slot's independent 50 GB inventory check. The first VM is never relaunched, reconfigured, notified or assigned to the second slot. The new instance uses the existing subnet without inheriting another VNIC's security groups.

The two machines have distinct SSH public keys in `SSH_TRIAL` and `SSH_TRIAL_2`, separate retry tokens, independent notifications and separate completion markers. `OCI_TRIAL_COMPARTMENT` and the exclusive Unix timestamp `OCI_TRIAL_UNTIL` are shared. A time-limited IAM permission also gates creation. The planner checks the deadline again immediately before submitting. The cutoff stops new launches only. Existing instances and disks are retained and can continue incurring charges. It does not detect early credit exhaustion.

The first batch with the new target appends a fifth generation counter after the four original counters without changing their order, request fingerprints or the receipt revision. A later downgrade to four slots is rejected. Do not run an older four-slot workflow against the expanded journal.

### Boot performance after launch

All five slots request Balanced (10 VPUs/GB) at launch. The runner checks RUNNING, placement, size, SSH key, primary network, public IPv4 and the single attached boot disk. It permanently locks the instance slot before sending the ready email or changing the disk. A boot/v1 receipt pins the verified instance and disk using opaque digests. A missing launch response requires a matching pinned request and creation time. Unverified resources are left untouched.

The existing launcher requires VOLUME_UPDATE restricted to UpdateBootVolume in the two deployment compartments and the selected region. This operation permits other boot volume edits under OCI IAM. The planner submits only vpusPerGB=120 with the original boot volume ID and its current ETag after checking the attachment again. It never resizes, detaches, deletes or replaces a disk. Check mode is read-only.

Completion requires a later read confirming 120 VPUs/GB, including the effective setting if reported. The runner waits five minutes in the current batch before retrying a pending update. A new runner checks the original disk again before writing. Every retry uses a fresh read and the shared OCI throttle. A failed upgrade cannot unlock an instance slot. A separate email receipt limits upgrade warnings to one accepted notice per instance.

**Potential storage charges.** Ultra High Performance may incur charges. A 200 GB capacity allowance alone does not establish a performance discount. Budget alerts do not stop spending.

This plan targets a PAYG tenancy with a verified A1 monthly zero-price tier of 3,000 OCPU-hours and 18,000 GB-hours. A 31-day month consumes 2,976 OCPU-hours and 17,856 GB-hours. The tier is shared across the tenancy. Check your own current subscription, other usage, home region and storage before enabling. Compartment quotas limit resources and cannot guarantee a zero bill.

The workflow only starts on a schedule or manual dispatch from the default branch. Manual runs default to read-only checks. A commissioning test verifies self-disablement while provisioning is disarmed. The planner never deletes resources or upgrades the account. The deployment depends on dedicated OCI compartment quotas, a restricted API identity, an existing subnet and SSH keys. No account identifiers, keys or generated inventories are committed here.

It refuses unexpected resource usage, waits on in-progress launches and pauses OCI requests during a shared cooldown when OCI throttles it. GitHub may delay or skip scheduled events. Public repositories can have inactive schedules disabled after 60 days.

## Direct launches and diagnostics

The workflow runs the offline tests before loading production secrets. Run them locally with `python -m unittest` on Python 3.12 with the pinned OCI SDK installed.

Each pass reads the subnet, security list, compartment hierarchy, instances, boot volumes and block volumes. Independent SDK sessions overlap these reads, including when both temporary slots have finished. This normally allows nine reads in parallel for the primary plan, or twelve with the temporary plan. Both plans must share the network and have disjoint resource scopes. All pages and validation must finish before submission. A failed preflight blocks the entire group, and simultaneous OCI 429 responses use the longest Retry-After. The runner caches images within the batch. It rechecks inventory after image resolution and refreshes stale inventory before submission.

Each eligible slot gets one direct LaunchInstance attempt per round. Live runs and read-only checks make no Compute capacity report calls, including smaller A1 diagnostics. OCI host capacity is determined by the launch response. Quota checks and inventory remain separate from host capacity.

The primary A1, both AMD Micro slots and the selected temporary A1 can launch together. Neither AMD slot waits for the other to succeed. The coordinator checks inventory, network, quotas, expiry, receipts and cooldowns, then pins an independent request and retry token per slot. Up to four workers use separate SDK clients and start together. The coordinator collects all results and records each acceptance before handling errors or follow-up work. An uncertain result keeps the same token and payload. An unconfirmed acceptance receipt blocks new launches pending review.

For each slot, every aligned block of ten generations requests automatic placement six times, FD1 twice and FD2 and FD3 once each. The existing order and retry tokens carry across releases. A replay keeps its original placement and token. OCI decides the actual physical placement.

The runner logs elapsed preflight time, the interval between the first SDK calls of consecutive launch groups, and the spread within each group. The next group waits at least the target interval from the latest actual start. Per-slot logs include shape, requested placement, response category, a short request ID digest and SDK duration. Public logs omit OCIDs, raw responses, retry tokens and addresses.

Every 30 rounds and at batch completion the summary groups the two AMD Micro slots together and separates A1 sizes. It counts actual launch attempts, including token replays, accepted requests, explicit capacity denials and launch throttles. The log also records throttles during reads. Lifecycle figures cover new acceptances and pending work from prior batches. A terminated VM may also count as a failed launch. Only verified running instances count as started.

After LimitExceeded or QuotaExceeded, only that slot waits. The runner checks its compartment and availability domain using GetResourceAvailability for compute and storage in parallel. The first reading records conditions at denial. Follow-up checks target 15-second intervals until every required value is sufficient. Missing, invalid and failed reads keep the hold. Identical simultaneous AMD checks share one result. A pending timer survives a runner change through a quota/v1 receipt saved before closing the launch journal. No polling read changes the token.

Recovery immediately returns the slot to the first eligible pass, including a fresh inventory, the normal launch spacing and all duplicate guards. Timers cannot write to OCI. In-flight calls, runner changes and throttling may delay probes. The same 429 cooldown applies to quota and work-request reads. A host capacity error alone never starts quota checks. Service quotas do not establish free billing allowances.

## Timing and recovery

All eligible slots share a target interval drawn uniformly from 3.5–4 seconds once per pass during normal operation. Read retries share the same deadline. A monotonic clock keeps launch groups at least the target interval apart and prevents catch-up bursts. A batch has a 61-minute budget of at most 360 passes. Workload, throttling, startup and queuing can lengthen intervals. A separate delayed job queues one successor after ten minutes. Hourly scheduling remains a fallback. The production concurrency group allows only one running job with one pending successor. The reconcile job runs even while the delayed job shows Waiting.

Read-only mode `check` runs once and checks quota visibility. When armed, `apply-once` runs one live pass and `apply-sample` runs up to eight. Neither queues its own successor. Use `apply` for sustained operation or `resume` for a delayed restart. Disabling the workflow stops future passes.

Each live pass verifies the workflow state with GitHub over a reused HTTPS session. After a successful active response, a conditional GET with its ETag allows GitHub to confirm that state with HTTP 304. There is no offline fallback. Unknown responses prevent launches. If the ETag is absent or GitHub repeatedly returns full responses, the runner uses a 5-second minimum until a 304 confirms the workflow state. The OCI cooldown always takes precedence.

Read retries wait 2 and then 5 seconds, only when the delay fits before the shared deadline and no launch has been submitted. After a launch attempt, the next pass starts with fresh inventory. On an OCI HTTP 429, already dispatched launches settle before the shared pause. The longest Retry-After in the group wins. Both compartments pause OCI requests for 5, 10, 20, 40 and up to 80 minutes on repeated throttling, or longer if Retry-After requests it. After the pause the planner draws a random interval of 16–20 seconds for three completed passes, 8–10 seconds for three and 5–6 seconds for four. It then observes 20 completed passes at normal speed before clearing the level. Another 429 during any of these 30 passes escalates the cooldown. A capacity rejection alone does not trigger throttling. Shared cooldowns persist in the original poll/v1 receipts. If a batch ends during recovery the next runner restarts the staged recovery.

## Preventing duplicate launches

An accepted LaunchInstance call starts provisioning. It does not mean the VM is running. The runner records the slot, generation and digests of the instance and work request identifiers in append-only vm/v3 receipts. It never publishes raw identifiers or failure messages. ListWorkRequests determines the lifecycle outcome. Only after a matched, finished FAILED launch does the runner call ListWorkRequestErrors. The optional detail lookup cannot unlock a slot. A 429 suspends the runner before it retires the failed attempt.

With the 3072-bit RSA public key in OCI_DIAGNOSTIC_PUBLIC_KEY the runner logs an allowlisted code and encrypted diagnostic records. Each record contains the request ID, available instance ID, generation, timestamps, error code and up to 4,096 characters of the message. At most 32 errors over eight pages are recorded per lookup. Logs follow the repository retention setting. Keep the private key only on the operator machine. To inspect a completed run locally, pipe its log to the decoder in a private terminal.

```sh
gh run view RUN_ID --log | python diagnostics.py /path/to/local-private-key.pem
```

Every slot keeps its existing retry token until an explicit host-capacity rejection or a confirmed asynchronous launch failure. For asynchronous failures the runner requires two clean inventories at least ten seconds apart with no matching active instance or unaccounted disk, and a finished FAILED LaunchInstance work request for the correct compartment and instance or exact work request ID. Only then does it record the failure and advance that slot once. A later pass starts again with network, storage, quota guards and current inventory. The temporary deadline remains in force. Legacy A1 acceptance records require a unique terminated VM matching compartment, availability domain, shape, size and acceptance timestamp before work verification. The earlier records stay intact.

An absent VM, stale inventory, 404, unfinished work, successful work or a failed delete is never sufficient. A missing slot blocks duplicate requests for the same shape in that compartment. Unrelated shapes remain eligible after a complete inventory check. A verified running instance stays protected even if later deleted. A timeout, network error or ambiguous response pins the token, placement and request fingerprint. Replays require a fresh inventory check and identical parameters. The workflow refuses unresolved requests after 23 hours or if the payload changes. Never reset the fixed receipt revision. Interrupted or contradictory recovery records fail closed.

Each live batch opens a journal on the receipt revision before submitting. It saves generation counters and any pending request fingerprints at exit. An interrupted batch with no closing record, or a failed acceptance receipt, blocks further creation pending manual reconciliation. Check OCI inventory, attachments and audit events before any recovery. No raw request payload or credential is stored. The primary compartment is capped at 4 A1 OCPUs, 24 GB A1 memory, two AMD Micro slots and 200 GB of disk. The additional compartment allows 6 A1 OCPUs, 36 GB of A1 memory and 100 GB of disk including the separate resize.

## Email notifications

Each verified instance gets a separate OCI Notifications email with its name and public IPv4 address. Only a single matching, confirmed email subscription is accepted. Pending confirmation does not block provisioning. The next run checks again and sends outstanding notifications for ready instances.

An opaque commit status on a fixed revision records each accepted message across runs. After confirming those receipts, a runner skips repeated notification lookups for the same set of ready primary VMs. The status contains no IP address, email address or resource identifier. Acceptance by OCI does not guarantee inbox delivery. A crash between publication and recording a receipt can result in a duplicate. The workflow does not need mailbox access.

## Independent resize of the second temporary A1

The launch workflow targets the three main slots every 3.5–4 seconds. Its
completion receipts keep both temporary slots out of the launch queue. A separate
`resize.yml` workflow serializes 30-minute batches. A delayed job queues one successor
after ten minutes, with a ten-minute cron fallback. Only one pending run can wait. Runner startup, GitHub
scheduling and slow API calls can add gaps. A resize has no effect on the launch
workflow's enable switch or concurrency group.

The resize runner uses the existing trial cutoff and operator, a separate
`RESIZE_ENABLED` switch, and a fixed `RESIZE_REVISION` for its journal. Keep this
revision unchanged between releases. The initial VM and boot disk binding and mail
receipts stay on `NOTICE_REVISION`. A live pass requires a verified launch receipt,
matching instance and boot disk hashes, the dedicated defined tag, original SSH
public key, the expected compartment, AD and A1 shape, its 50 GB 120 VPU/GB disk,
RUNNING state and no open work. A time-limited tag-based policy grants only
UpdateInstance for that tagged resource in the trial compartment in Singapore West.
The API permits other edits. This runner sends only a 4 OCPU / 24 GB shape config
with If-Match. The compartment cap for both temporary slots is now 6 OCPUs,
36 GB and 100 GB. If all five VMs are present the total can reach 10 A1 OCPUs,
60 GB of A1 memory and 300 GB of disk. PAYG charges can apply.

Normal resize attempts are at least two seconds apart. HTTP 429 backs off for
60, 120, 240, 480 or 960 seconds, honoring any longer Retry-After value. An
explicit capacity rejection permits another guarded attempt. Only a fresh
synchronous denial with the same instance ETag allows skipping a redundant work
request list. After a denial the runner uses three independent SDK sessions
to check the original instance, its boot attachment and disk concurrently.
Every check must pass before a single If-Match update. A concurrent 429 takes
priority over other read failures and the longest Retry-After wins. An accepted or
uncertain write, including an interrupted open batch, leaves future passes in
monitor-only mode until confirmed. Review an unresolved receipt against OCI
work requests before any manual recovery. No automatic stop, termination,
replacement or downgrade of a VM is implemented.

Two stable checks of 4/24 and RUNNING at least ten seconds apart, plus
completion of any known work request, precede the email. A separate delivery receipt suppresses repeat sends after
acknowledgment. If notification is unresolved, only delivery is retried.
After success and notification acceptance, or at the end of the attempt window
with no outstanding write, the workflow disables only itself. The source VM
reboots when OCI applies the resize. The other VM and the three main slots are
independent. Use the manual `check` mode for read-only verification.
