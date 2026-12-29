# OCI free instance plan

A small infrastructure deployment for Singapore West. It checks capacity about once a minute and disables its workflow once all three primary Ubuntu 24.04 Minimal VMs are verified, OCI has accepted their notifications and the extra launch is complete or its window has closed.

| Shape | Quantity | Configuration | Boot disk per VM |
| --- | ---: | --- | ---: |
| VM.Standard.A1.Flex | 1 | 4 OCPUs, 24 GB memory | 100 GB at 120 VPUs/GB |
| VM.Standard.E2.1.Micro | 2 | Fixed micro | 50 GB at 120 VPUs/GB |

### Time-limited additional A1

One additional A1 uses 2 OCPUs, 12 GB of memory and a 50 GB boot volume at 120 VPUs/GB. All four machines together can incur PAYG charges, with 6 A1 OCPUs, 36 GB of A1 memory and 250 GB of storage. The additional machine has a separate compartment, resource caps, SSH key, capacity report, retry token and acceptance record. The three primary slots keep their existing configuration and 200 GB cap.

The extra slot requires three Actions secrets. `OCI_TRIAL_COMPARTMENT` identifies the separate compartment, `SSH_TRIAL` holds the public key without its comment and `OCI_TRIAL_UNTIL` is an exclusive Unix timestamp in seconds. An independent, time-limited IAM permission also gates creation. The planner checks the deadline again just before sending the request. It leaves existing instances running, sends a notification after verification and never replenishes an accepted slot. The cutoff is fixed in advance. It does not track early credit exhaustion.

**Potential storage charges.** New boot volumes request Ultra High Performance (120 VPUs/GB). A 200 GB capacity allowance alone does not establish a performance discount. Budget alerts do not stop spending. The workflow leaves existing volumes unchanged.

This plan targets a PAYG tenancy with a verified A1 monthly zero-price tier of 3,000 OCPU-hours and 18,000 GB-hours. A 31-day month consumes 2,976 OCPU-hours and 17,856 GB-hours. The tier is shared across the tenancy. Check your own current subscription, other usage, home region and storage before enabling. Compartment quotas limit resources and cannot guarantee a zero bill.

The workflow only starts on a schedule or manual dispatch from the default branch. Manual runs default to read-only checks. A commissioning test verifies self-disablement while provisioning is disarmed. The planner never deletes resources or upgrades the account. The deployment depends on dedicated OCI compartment quotas, a restricted API identity, an existing subnet and SSH keys. No account identifiers, keys or generated inventories are committed here.

It refuses unexpected resource usage, waits on in-progress launches and pauses OCI requests during a shared cooldown when OCI throttles it. A capacity report is a snapshot, so allocation can still fail. GitHub may delay or skip scheduled events. Public repositories can have inactive schedules disabled after 60 days.

## Capacity and launch diagnostics

Each pass validates the network, instance inventory and each compartment’s storage ceiling. Each batch resolves the latest compatible Ubuntu Minimal image once per missing shape. After a fresh image lookup, it rechecks the inventory before using the prepared requests and retry tokens. A changed plan cancels that pass. The capacity report is the last OCI call before the first launch. The planner sends eligible requests serially, without a fixed pause between slots. It skips only the affected shape on either recognized host capacity error. A 429 stops all submissions and starts a shared cooldown. Missing counts permit one attempt per available shape.

The job log and run summary show report time (UTC+8), ARM and AMD shape names, reported counts, and each launch result. The first timing measures time from the SDK returning the report until the call to the launch method. Later timings include time waiting on earlier requests. The second timing measures the duration of the launch call itself. Neither timing indicates the time taken to boot.

Run the offline checks with `python -m unittest -v` on Python 3.12 with the OCI SDK installed.

### Read-only comparison and volume checks

The primary A1 request always uses 4 OCPUs and 24 GB. While A1 is missing, a separate read-only report after the live path samples 1/6, 2/12 and 3/18 OCPU/GB pairs. A successful submission takes priority over the comparison. Results are matched by CPU and memory. If the API cannot distinguish rows, the job switches to a rotating single-size observation. These results cannot select a launch size or trigger a launch.

The planner reads each attached boot volume's configured and effective VPUs/GB during verification. A mismatch or missing value produces a workflow warning. It never changes or replaces that volume, and still delivers the normal ready notification.

### One-time trial during the first production hour

Production includes one bounded trial across all runners, with up to four extra launch attempts, at least 15 minutes apart. A complete report must show explicit host shortage for the selected missing shape and no normal launch opportunities. The first eligible poll can submit immediately. Candidates alternate between A1 and Micro when both are eligible. A probe uses the exact same prepared request, token, quota checks, receipt ledger and notifications as a normal submission. It can create a billable VM.

A reservation is saved before each probe. An unfinished reservation, uncertain launch, permission failure or throttling pauses further probes. The time window never resets on a new job. After it closes, the usual report-based plan continues. Read-only checks never start or consume the trial.

## Timing and recovery

A temporary failure reading GitHub's workflow state or initial receipt history gets bounded retries after 2 and 5 seconds. Without confirmation the planner skips the pass. A disabled workflow stops the job. HTTP 401, 403 and 404 from GitHub fail the batch.

OCI rate limits pause production calls for 5, 10, 20, 40 and up to 80 minutes on consecutive throttles, or longer when Retry-After requires it. A successful pass after the cooldown resets the backoff. Trial progress and cooldown deadlines use non-secret poll/v1 commit statuses on the existing receipt revision. Keep this revision unchanged across deployments. Read-only checks honor existing cooldowns and never write status records.

Each regular production job makes at most 60 passes with a target interval of 60 seconds. It uses a monotonic clock, never sends catch-up bursts and stops early once deployment and notifications are complete. A 61-minute batch budget reserves time for finishing the last pass. Read-only checks run one pass. The workflow checks its enabled state before each production attempt.

Temporary OCI read failures (including request timeouts, connection errors and HTTP 408, 500, 502, 503 and 504) allow at most two extra attempts per pass. Backoffs are 2 and 5 seconds, provided the next attempt can start before the next polling deadline. Each retry starts over with network and inventory checks. Capacity queries can be retried within the same minute after a failed request. A successful query sets the next 60-second interval. Public diagnostics only include the stage, error category, elapsed time and retry decision.

If the attempts fail, the job warns and continues with the next pass. A batch with no completed pass reports failure. Launch and email outcomes can be ambiguous, so the planner waits for a fresh pass and checks inventory and receipts before sending again. Credentials, certificate errors, quota or safety violations and HTTP 429 never trigger fast retries.

A ten-minute environment timer runs alongside the batch without occupying a runner during its wait. When its delay ends it checks that the workflow is still enabled and pre-queues one follow-up batch using the built-in GitHub token. The next batch waits for the current run to finish. Check the **reconcile** job for individual results while the workflow shows **Waiting**. Slow requests, throttling, queuing and runner startup can change the actual interval between checks. An hourly cron is a fallback.

The production concurrency group permits one active run and one pending run. Manual **check** is read-only. **apply-once** runs one live pass when armed and never queues a successor. Use **resume** to restart a stopped timer without immediately submitting a launch, or **apply** to check and start retries now. Disable the workflow to stop new runs. The timer refuses rapid retries if the environment delay is removed.

## Preventing duplicate launches

Before submitting, the job checks inventory for all three expected names, shapes, disks and network attachments. A provisioning VM pauses submissions. Unexpected or duplicate VMs, extra storage and failed inventory reads block launches. The dedicated compartment has caps of 4 A1 OCPUs, 24 GB A1 memory, two Micro slots and 200 GB total block storage.

Every planned VM has a stable OCI retry token, including across image refreshes. Tokens have a limited lifetime. The job also stores an opaque commit status after a launch is accepted or a VM is verified. If a previously recorded VM disappears from the list, the planner holds launches for manual review. This also prevents automatic replacement after a deliberate deletion. A crash before the receipt write relies on inventory, the retry token and compartment quotas. Keep the fixed receipt revision unchanged.

## Email notifications

Each verified instance gets a separate OCI Notifications email with its name and public IPv4 address. Only a single matching, confirmed email subscription is accepted. Pending confirmation does not block provisioning. The next run checks again and sends outstanding notifications for ready instances.

An opaque commit status on a fixed revision records each accepted message across runs. The status contains no IP address, email address or resource identifier. Acceptance by OCI does not guarantee inbox delivery. A crash between publication and recording a receipt can result in a duplicate. The workflow does not need mailbox access.
