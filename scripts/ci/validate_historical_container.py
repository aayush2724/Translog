"""Run a synthetic-only Railway image check on an internal Docker network.

No host credentials, credential volumes or production endpoints are mounted.
The web receives a read-only Redis ACL credential, no Gmail files and no model
key. Temporary named volumes avoid bind-mount permissions on SELinux hosts.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent


def docker(*args: str, check: bool = True) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if check and result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def wait_for(container: str, command: list[str]) -> None:
    for _ in range(60):
        result = subprocess.run(
            ["docker", "exec", container, *command], capture_output=True, check=False
        )
        if result.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError(f"Container did not become ready: {container}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="translog-history-web:local")
    parser.add_argument("--results", type=Path, default=Path("/tmp/translog-history-results"))
    parser.add_argument("--keep-preview", action="store_true")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--history-only", action="store_true")
    args = parser.parse_args()
    args.results.mkdir(parents=True, exist_ok=True)
    prefix = f"translog-history-{uuid.uuid4().hex[:8]}"
    network, volume = f"{prefix}-net", f"{prefix}-fixtures"
    redis, proxy, web = f"{prefix}-redis", f"{prefix}-proxy", f"{prefix}-web"
    containers: list[str] = []
    evidence: list[str] = []
    success = False

    def temporary_probe(mode: str) -> None:
        name = f"{prefix}-{mode}"
        containers.append(name)
        docker(
            "create",
            "--name",
            name,
            "--network",
            network,
            "-v",
            f"{volume}:/evidence",
            "--entrypoint",
            "python",
            args.image,
            "/tmp/historical_probe.py",
            mode,
        )
        docker(
            "cp", str(HERE / "historical_container_probe.py"), f"{name}:/tmp/historical_probe.py"
        )
        evidence.append(docker("start", "-a", name))
        assert docker("inspect", "-f", "{{.State.ExitCode}}", name) == "0"

    try:
        docker("network", "create", "--internal", network)
        docker("volume", "create", volume)
        containers.append(redis)
        docker(
            "run",
            "-d",
            "--name",
            redis,
            "--network",
            network,
            "--network-alias",
            "translog-history-redis",
            "redis:7-alpine",
        )
        wait_for(redis, ["redis-cli", "ping"])
        temporary_probe("seed")
        containers.append(proxy)
        docker(
            "create",
            "--name",
            proxy,
            "--network",
            network,
            "--network-alias",
            "translog-history-proxy",
            "--entrypoint",
            "python",
            args.image,
            "/tmp/capture.py",
            "--host",
            "0.0.0.0",
        )
        docker("cp", str(HERE / "gmail_capture_proxy.py"), f"{proxy}:/tmp/capture.py")
        docker("start", proxy)
        wait_for(
            proxy,
            [
                "python",
                "-c",
                "from urllib.request import urlopen; "
                "urlopen('http://127.0.0.1:8877/__stats').read()",
            ],
        )
        from historical_container_probe import ACL_URL, ADMIN_SECRET, DESK_SECRET, ROSTER

        env = {
            "HOST": "0.0.0.0",
            "PORT": "8765",
            "TRANSLOG_GMAIL__SEND_ENABLED": "false",
            "TRANSLOG_DEMO__MAINTENANCE_READ_ONLY": "false" if args.history_only else "true",
            "TRANSLOG_DEMO__HISTORY_ONLY": "true" if args.history_only else "false",
            "TRANSLOG_DEMO__DURABLE_BACKEND": "redis",
            "TRANSLOG_DEMO__HISTORY_MANIFEST": "/evidence/history.json",
            "TRANSLOG_QUEUE__REDIS_URL": ACL_URL,
            "TRANSLOG_DASHBOARD_TOKEN": DESK_SECRET,
            "TRANSLOG_ADMIN_TOKEN": ADMIN_SECRET,
            "TRANSLOG_USERS": json.dumps(ROSTER),
            "TRANSLOG_WEBCARGO__MODE": "browser",
            # These poison values prove maintenance bypasses all provisioning.
            "TRANSLOG_GMAIL__ACCOUNTS_DIR": "/tmp/credential-staging-tripwire",
            "TRANSLOG_SECRET_FILES_TGZ_B64": "invalid-bundle-tripwire",
            "HTTP_PROXY": "http://translog-history-proxy:8877",
            "HTTPS_PROXY": "http://translog-history-proxy:8877",
            "NO_PROXY": "127.0.0.1,localhost,translog-history-redis",
        }
        containers.append(web)
        command = [
            "create",
            "--name",
            web,
            "--network",
            network,
            "-p",
            f"127.0.0.1:{args.port}:8765",
            "-v",
            f"{volume}:/evidence:ro",
        ]
        for key, value in env.items():
            command.extend(("-e", f"{key}={value}"))
        docker(*command, args.image)
        docker("cp", str(HERE / "historical_container_probe.py"), f"{web}:/tmp/historical_probe.py")
        docker("start", web)
        wait_for(
            web,
            [
                "python",
                "-c",
                "from urllib.request import urlopen; "
                "urlopen('http://127.0.0.1:8765/health', timeout=2).read()",
            ],
        )
        evidence.append(docker("exec", web, "python", "/tmp/historical_probe.py", "probe"))
        # Restart the same actual web image; only its read-only fixture volume
        # is attached. No grant or previous process memory is needed.
        docker("restart", web)
        wait_for(
            web,
            [
                "python",
                "-c",
                "from urllib.request import urlopen; "
                "urlopen('http://127.0.0.1:8765/health', timeout=2).read()",
            ],
        )
        evidence.append(docker("exec", web, "python", "/tmp/historical_probe.py", "probe"))
        temporary_probe("compare")
        stats = json.loads(
            docker(
                "exec",
                proxy,
                "python",
                "-c",
                "from urllib.request import urlopen; "
                "print(urlopen('http://127.0.0.1:8877/__stats').read().decode())",
            )
        )
        assert stats == {"count": 0, "hosts": []}, "external provider requests attempted"
        evidence.append(
            "PASS: internal-only network; zero captured Gmail/OAuth/HTTP provider requests."
        )
        image_id = docker("image", "inspect", "-f", "{{.Id}}", args.image)
        report = {
            "image": args.image,
            "image_id": image_id,
            "evidence": evidence,
            "network": network,
            "volume": volume,
            "containers": containers,
            "preview": f"http://127.0.0.1:{args.port}",
        }
        (args.results / "container-validation.json").write_text(json.dumps(report, indent=2) + "\n")
        (args.results / "web-container.log").write_text(docker("logs", web))
        print("\n".join(evidence))
        if args.keep_preview:
            print(f"Synthetic read-only preview: http://127.0.0.1:{args.port}")
        success = True
    finally:
        if not (success and args.keep_preview):
            for container in reversed(containers):
                docker("rm", "-f", container, check=False)
            docker("volume", "rm", volume, check=False)
            docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
