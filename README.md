# OCI free instance plan

A small infrastructure deployment for Singapore West. It checks capacity every ten minutes and disables its workflow once all three Ubuntu 24.04 Minimal VMs are running with their expected boot disks and distinct public IPv4 addresses.

| Shape | Quantity | Configuration | Boot disk per VM |
| --- | ---: | --- | ---: |
| VM.Standard.A1.Flex | 1 | 2 OCPUs, 12 GB memory | 100 GB |
| VM.Standard.E2.1.Micro | 2 | Fixed micro | 50 GB |

The workflow only starts on a schedule or manual dispatch from the default branch. Manual runs default to read-only checks. A commissioning test verifies self-disablement while provisioning is disarmed. The planner never deletes resources or upgrades the account. The deployment depends on dedicated OCI compartment quotas, a restricted API identity, an existing subnet and SSH keys. No account identifiers, keys or generated inventories are committed here.

It refuses unexpected resource usage, waits on in-progress launches and stops an individual pass when OCI throttles it. A capacity report is a snapshot, so allocation can still fail. GitHub may delay or skip scheduled events. Public repositories can have inactive schedules disabled after 60 days.
