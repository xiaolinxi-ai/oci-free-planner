# OCI free instance plan

A small infrastructure deployment for Singapore West. It checks capacity about once a minute and disables its workflow once all three Ubuntu 24.04 Minimal VMs are running with their expected boot disks and distinct public IPv4 addresses, and OCI has accepted their notifications.

| Shape | Quantity | Configuration | Boot disk per VM |
| --- | ---: | --- | ---: |
| VM.Standard.A1.Flex | 1 | 2 OCPUs, 12 GB memory | 100 GB |
| VM.Standard.E2.1.Micro | 2 | Fixed micro | 50 GB |

The workflow only starts on a schedule or manual dispatch from the default branch. Manual runs default to read-only checks. A commissioning test verifies self-disablement while provisioning is disarmed. The planner never deletes resources or upgrades the account. The deployment depends on dedicated OCI compartment quotas, a restricted API identity, an existing subnet and SSH keys. No account identifiers, keys or generated inventories are committed here.

It refuses unexpected resource usage, waits on in-progress launches and stops an individual pass when OCI throttles it. A capacity report is a snapshot, so allocation can still fail. GitHub may delay or skip scheduled events. Public repositories can have inactive schedules disabled after 60 days.

## Capacity and launch diagnostics

Each pass validates the network, instance inventory and 200 GB storage ceiling. Each batch resolves the latest compatible Ubuntu Minimal image once per missing shape. After a fresh image lookup, it rechecks the inventory before using the prepared requests and retry tokens. A changed plan cancels that pass. The capacity report is the last OCI call before the first launch. The planner sends eligible requests serially, without a fixed pause between slots. It stops trying a shape after a capacity error and ends the batch on throttling. Missing counts permit one attempt per available shape.

The job log and run summary show report time (UTC+8), ARM and AMD shape names, reported counts, and each launch result. The first timing measures time from the SDK returning the report until the call to the launch method. Later timings include time waiting on earlier requests. The second timing measures the duration of the launch call itself. Neither timing indicates the time taken to boot.

Run the offline checks with `python -m unittest -v test_provision` on Python 3.12 with the OCI SDK installed.

## Timing and recovery

Each production job makes at most ten passes with a target interval of 60 seconds. It uses a monotonic clock, never sends catch-up bursts and stops early once deployment and notifications are complete. Read-only checks still run just once. The workflow checks its enabled state before each pass.

A separate ten-minute environment timer runs alongside the batch. Only the timer job waits without a runner. When its delay ends it checks that the workflow is still enabled, then queues one follow-up batch using the built-in GitHub token. Check the **reconcile** job for individual results while the workflow shows **Waiting**. Slow requests, throttling, queuing and runner startup can change the actual interval between checks. The original cron is a fallback.

The production concurrency group permits one active run and one pending run. Manual **check** is read-only. Use **resume** to restart a stopped timer without immediately submitting a launch, or **apply** to check and start retries now. Disable the workflow to stop new runs. The timer refuses rapid retries if the environment delay is removed.

## Email notifications

Each verified instance gets a separate OCI Notifications email with its name and public IPv4 address. Only a single matching, confirmed email subscription is accepted. Pending confirmation does not block provisioning. The next run checks again and sends outstanding notifications for ready instances.

An opaque commit status on a fixed revision records each accepted message across runs. The status contains no IP address, email address or resource identifier. Acceptance by OCI does not guarantee inbox delivery. A crash between publication and recording a receipt can result in a duplicate. The workflow does not need mailbox access.
