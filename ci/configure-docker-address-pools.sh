#!/usr/bin/env bash
set -euo pipefail

python3 - <<'PY'
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

config_path = Path("/etc/docker/daemon.json")
desired_pools = [{"base": "172.28.0.0/16", "size": 24}]

try:
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
except (OSError, json.JSONDecodeError) as exc:
    raise SystemExit(f"ERROR: Cannot read Docker daemon config {config_path}: {exc}")

if not isinstance(config, dict):
    raise SystemExit(f"ERROR: Docker daemon config must contain a JSON object: {config_path}")

file_mode = stat.S_IMODE(config_path.stat().st_mode) if config_path.exists() else 0o644
config_changed = config.get("default-address-pools") != desired_pools

if config_changed:
    config["default-address-pools"] = desired_pools
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=".daemon.json.",
            delete=False,
        ) as temporary_file:
            json.dump(config, temporary_file, indent=2)
            temporary_file.write("\n")
            temporary_path = Path(temporary_file.name)
        os.chmod(temporary_path, file_mode)
        os.replace(temporary_path, config_path)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise SystemExit(f"ERROR: Cannot update Docker daemon config {config_path}: {exc}")
    print(f"Configured Docker default address pool in {config_path}.")
else:
    print("Docker default address pool is already configured.")


def active_pools():
    result = subprocess.run(
        ["docker", "info", "--format", "{{json .DefaultAddressPools}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return None
    try:
        pools = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(pools, list):
        return None
    return [
        {
            "base": pool.get("Base", pool.get("base")),
            "size": pool.get("Size", pool.get("size")),
        }
        for pool in pools
        if isinstance(pool, dict)
    ]


if config_changed or active_pools() != desired_pools:
    print("Restarting Docker to apply the address-pool configuration.")
    subprocess.run(["systemctl", "restart", "docker"], check=True)
    subprocess.run(["systemctl", "is-active", "--quiet", "docker"], check=True)

if active_pools() != desired_pools:
    raise SystemExit("ERROR: Docker is active but did not load the configured default address pool.")

print("Verified active Docker default address pool: 172.28.0.0/16, size 24.")
PY
