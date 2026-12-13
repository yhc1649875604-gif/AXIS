"""Construct quota-backed environments only for deployments that configure them."""

import docker

from app.sandbox.clients.quota_volumes import QuotaBudget, QuotaVolumes
from app.sandbox.services.docker_environment import SandboxEnvironments, SandboxLimits
from app.sandbox.services.managed_environments import ManagedEnvironments


def open_managed_sandbox(profile):
    volumes = QuotaVolumes(profile.ssh_host, profile.quota_root, QuotaBudget(
        profile.volume_bytes, profile.volume_inodes, profile.disk_budget_bytes,
        profile.host_disk_reserve_bytes, profile.volume_slots,
    ))
    if not 1 <= profile.execution_slots <= profile.volume_slots:
        raise ValueError("Sandbox 执行名额须纳入总卷数限制")
    # The SDK's SSH transport verifies known hosts and supports the hijacked
    # Docker exec stream through a channel with read timeouts.
    client = docker.DockerClient(base_url=f"ssh://{profile.ssh_host}", timeout=10)
    try:
        limits = SandboxLimits(profile.cpus, profile.memory_bytes, profile.pids, profile.tmp_bytes,
                               profile.execution_slots)
        host = client.info()
        if (limits.cpus * limits.execution_slots + profile.host_cpu_reserve > host["NCPU"]
                or limits.memory_bytes * limits.execution_slots + profile.host_memory_reserve_bytes > host["MemTotal"]):
            raise ValueError("Sandbox 配额超出 VM 在预留宿主资源后的预算")
        return ManagedEnvironments(SandboxEnvironments(client, profile.image_id, profile.namespace, limits), volumes)
    except Exception:
        client.close()
        raise
