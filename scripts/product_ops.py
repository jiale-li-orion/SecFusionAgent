"""Run versioned Product release and recovery drills on an isolated Compose project."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tarfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
WRITERS = (
    "product-web",
    "api",
    "scheduler",
    "task-event-dispatcher",
    "task-event-scheduler",
    "worker",
    "worker-collection",
)
DATA = ("postgres", "redis-broker", "redis-cache", "redis-task-bus")
QUEUES = {"collection", "enrichment", "investigation", "indexing"}
PG_IMAGE = "secfusion-postgres:pg16-pgvector"
IMAGE_SETTINGS = {
    "SECFUSION_PYTHON_BASE_IMAGE",
    "SECFUSION_NODE_BASE_IMAGE",
    "SECFUSION_NGINX_BASE_IMAGE",
    "SECFUSION_REDIS_IMAGE",
}
LOCAL_HTTP = build_opener(ProxyHandler({}))


class OpsError(RuntimeError):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat()


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path: Path, value: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.partial")
    try:
        tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise OpsError(f"expected JSON object in {path.name}")
    return data


def verify_archive(path: Path) -> None:
    with tarfile.open(path, mode="r:") as archive:
        for member in archive:
            entry = PurePosixPath(member.name)
            if (
                entry.is_absolute()
                or ".." in entry.parts
                or not (member.isfile() or member.isdir())
            ):
                raise OpsError(f"invalid artifact archive member: {member.name}")


class ProductOps:
    def __init__(self, project: str, env_file: Path, output_dir: Path, port: int) -> None:
        if not re.fullmatch(r"secfusion-ops-drill-[a-z0-9][a-z0-9-]{0,27}", project):
            raise OpsError("project must be a dedicated secfusion-ops-drill-* instance")
        if not 1024 <= port <= 65535:
            raise OpsError("choose an unprivileged loopback port")
        if not env_file.is_file() or env_file.stat().st_mode & 0o077:
            raise OpsError("provide a private env file (chmod 600)")
        values = env_file.read_text()
        if not re.fullmatch(r"SECFUSION_POSTGRES_PASSWORD=[a-zA-Z0-9_-]{24,}\n?", values):
            raise OpsError("drill env file accepts only a URL-safe PostgreSQL password")
        self.password = values.strip().partition("=")[2]
        self.project = project
        self.directory = output_dir.resolve() / project
        self.env_file = env_file.resolve()
        self.port = port
        self.current = self.directory / "current.json"
        self.override = self.directory / "drill-compose.json"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key in IMAGE_SETTINGS or not key.startswith(("SECFUSION_", "COMPOSE_"))
        }
        self.env.update(
            {
                "SECFUSION_HTTP_BIND_ADDRESS": "127.0.0.1",
                "SECFUSION_HTTP_PORT": str(port),
                "SECFUSION_BACKGROUND_LLM_ENABLED": "false",
                "SECFUSION_EDITORIAL_ENABLED": "false",
            }
        )

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.directory.stat().st_mode & 0o077:
            raise OpsError("drill output directory must be private")
        with (self.directory / "operation.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OpsError("another operation is using this project") from exc
            # Keep the regular scheduler and worker topology. The drill catalog
            # starts empty, with no external credentials or source requests.
            catalog = self.directory / "sources"
            catalog.mkdir(mode=0o700, exist_ok=True)
            services: dict[str, Any] = {name: {"restart": "no"} for name in (*WRITERS, *DATA)}
            # These are empty, initialized data volumes. The drill never copies
            # file ownership or host-inherited ACLs from an image into a new volume.
            volumes = {
                **{
                    name: ("secfusion-artifacts", "/var/lib/secfusion/artifacts")
                    for name in (*WRITERS[1:], "artifact-store-init", "migrate")
                },
                "postgres": ("secfusion-postgres", "/var/lib/postgresql/data"),
                "redis-broker": ("secfusion-redis-broker", "/data"),
                "redis-task-bus": ("secfusion-redis-task-bus", "/data"),
            }
            for name, (source, target) in volumes.items():
                services.setdefault(name, {})["volumes"] = [
                    {
                        "type": "volume",
                        "source": source,
                        "target": target,
                        "volume": {"nocopy": True},
                    }
                ]
            services["scheduler"]["environment"] = {
                "SECFUSION_SOURCE_REGISTRY_PATH": "/app/drill-sources"
            }
            services["scheduler"]["volumes"].append(f"{catalog}:/app/drill-sources:ro")
            services["redis-cache"]["tmpfs"] = ["/data"]
            services["api"]["environment"] = {"SECFUSION_OPS_DRILL": "1"}
            for service, queues in (
                ("worker", "enrichment,investigation,indexing"),
                ("worker-collection", "collection"),
            ):
                services[service]["command"] = [
                    "celery",
                    "-A",
                    "apps.worker.celery_app:celery_app",
                    "worker",
                    "-l",
                    "INFO",
                    "-Q",
                    queues,
                    "--concurrency=1",
                ]
            write_json(self.override, {"services": services})
            yield

    def command(
        self,
        *args: str,
        release: dict[str, Any] | None = None,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
        timeout: int = 120,
    ) -> str:
        env = self.env.copy()
        if release:
            env.update(
                {
                    "SECFUSION_APP_IMAGE": release["app_image"],
                    "SECFUSION_WEB_IMAGE": release["web_image"],
                    "SECFUSION_SOURCE_REVISION": release["git_sha"],
                }
            )
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--project-name",
                self.project,
                "--env-file",
                str(self.env_file),
                "-f",
                "deploy/docker-compose.production.yml",
                "-f",
                str(self.override),
                *args,
            ],
            cwd=ROOT,
            env=env,
            stdin=stdin,
            stdout=subprocess.PIPE if stdout is None else stdout,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            # Compose output can include interpolated service credentials.
            details = result.stderr.decode(errors="replace").replace(self.password, "[redacted]")
            log = self.directory / "compose-failure.log"
            log.write_text(details[-32_768:])
            raise OpsError(f"compose {args[0]} failed (exit {result.returncode}); see {log}")
        return result.stdout.decode().strip() if result.stdout is not None else ""

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True, timeout=10).strip()

    def image_id(self, image: str) -> str:
        result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            raise OpsError(f"required image is unavailable: {image}")
        return result.stdout.strip()

    def check_image_ids(self, release: dict[str, Any]) -> None:
        for name in ("app", "web", "postgres"):
            if self.image_id(release[f"{name}_image"]) != release[f"{name}_id"]:
                raise OpsError(f"{name} image no longer matches its recorded ID")

    def running(self) -> list[str]:
        return self.command("ps", "--status", "running", "--services").splitlines()

    def check_port(self) -> None:
        port = self.command("port", "product-web", "80")
        if port != f"127.0.0.1:{self.port}":
            raise OpsError("Product Web does not match the isolated loopback port")

    def schema(self) -> list[str]:
        return self.command(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-X",
            "-U",
            "secfusion",
            "-d",
            "secfusion",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "SELECT version_num FROM alembic_version ORDER BY version_num",
        ).splitlines()

    def check(self) -> dict[str, Any]:
        self.check_port()
        with LOCAL_HTTP.open(f"http://127.0.0.1:{self.port}/healthz", timeout=5) as response:
            if response.read(16) != b"ok":
                raise OpsError("/healthz returned an unexpected body")
        ready = json.loads(
            self.command(
                "exec",
                "-T",
                "api",
                "python",
                "-c",
                "from urllib.request import urlopen; "
                "print(urlopen('http://127.0.0.1:8000/health/ready', timeout=5).read().decode())",
                timeout=12,
            )
        )
        if ready.get("status") != "ready":
            raise OpsError("/health/ready failed")
        with LOCAL_HTTP.open(
            f"http://127.0.0.1:{self.port}/api/v1/observatory/system", timeout=12
        ) as response:
            overview = json.load(response)
        dependency_status = {item["component"]: item["status"] for item in overview["dependencies"]}
        queue_status = {
            item["queue_name"]: item["availability"] for item in overview["worker_probe"]["queues"]
        }
        failures = sorted(
            name
            for name in ("postgresql", "redis_broker", "redis_hot_cache", "redis_task_bus")
            if dependency_status.get(name) != "healthy"
        )
        failures += sorted(
            f"queue:{name}" for name in QUEUES if queue_status.get(name) != "available"
        )
        failures += sorted(set((*WRITERS, *DATA)) - set(self.running()))
        if overview["runtime_policy_status"] != "healthy":
            failures.append("runtime_policy")
        for name in ("outbox", "task_event_delivery"):
            oldest = overview[name]["oldest_pending_at"]
            if (
                oldest
                and (datetime.now(UTC) - datetime.fromisoformat(oldest)).total_seconds() > 15 * 60
            ):
                failures.append(f"{name}:stale")
        result = {
            "checked_at": now(),
            "project": self.project,
            "status": "failed" if failures else "ok",
            "dependencies": dependency_status,
            "queues": queue_status,
            "failed": failures,
            "outbox": overview["outbox"],
            "task_event_delivery": overview["task_event_delivery"],
            "worker_probe_at": overview["worker_probe"]["checked_at"],
        }
        write_json(self.directory / "check.json", result)
        if failures:
            raise OpsError("unhealthy components: " + ", ".join(failures))
        return result

    def start(self, release: dict[str, Any]) -> dict[str, Any]:
        self.check_image_ids(release)
        self.command(
            "up",
            "-d",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "120",
            release=release,
            timeout=150,
        )
        recorded = {
            "api": release["app_id"],
            "worker": release["app_id"],
            "worker-collection": release["app_id"],
            "product-web": release["web_id"],
            "postgres": release["postgres_id"],
        }
        for service, expected in recorded.items():
            container = self.command("ps", "-q", service)
            image = subprocess.check_output(
                ["docker", "inspect", "--format", "{{.Image}}", container],
                env=self.env,
                text=True,
                timeout=15,
            ).strip()
            if image != expected:
                raise OpsError(f"running {service} image differs from its release")
        end = time.monotonic() + 30
        while True:
            try:
                return self.check()
            except (OSError, OpsError) as exc:
                if time.monotonic() >= end:
                    raise OpsError(f"post-start check failed: {exc}") from exc
                time.sleep(2)

    def quiesce(self, release: dict[str, Any]) -> None:
        self.command("stop", "-t", "60", *WRITERS[:-2], release=release, timeout=150)
        self.command("stop", "-t", "60", *WRITERS[-2:], release=release, timeout=150)
        for service in WRITERS:
            rows = self.command("ps", "--all", "--format", "json", service).splitlines()
            for row in rows:
                parsed = json.loads(row)
                for container in parsed if isinstance(parsed, list) else [parsed]:
                    if container["State"] != "exited" or container["ExitCode"] == 137:
                        raise OpsError(f"{service} did not stop gracefully")

    def snapshot(self, release: dict[str, Any]) -> Path:
        if set(WRITERS) & set(self.running()):
            raise OpsError("stop all database and artifact writers before taking a paired backup")
        label = f"backup-{uuid4().hex}"
        destination = self.directory / label
        with TemporaryDirectory(prefix=".backup-", dir=self.directory) as tmp:
            staging = Path(tmp)
            with (staging / "database.dump").open("wb") as file:
                self.command(
                    "exec",
                    "-T",
                    "postgres",
                    "pg_dump",
                    "-U",
                    "secfusion",
                    "-Fc",
                    "secfusion",
                    stdout=file,
                    timeout=600,
                )
            with (staging / "artifacts.tar").open("wb") as file:
                self.command(
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "--user",
                    "0:0",
                    "--entrypoint",
                    "tar",
                    "api",
                    "-C",
                    "/var/lib/secfusion/artifacts",
                    "-cf",
                    "-",
                    ".",
                    release=release,
                    stdout=file,
                    timeout=600,
                )
            verify_archive(staging / "artifacts.tar")
            if (staging / "database.dump").stat().st_size == 0:
                raise OpsError("database dump is empty")
            write_json(
                staging / "manifest.json",
                {
                    "created_at": now(),
                    "project": self.project,
                    "release": release,
                    "schema": self.schema(),
                    "sha256": {p.name: digest(p) for p in staging.iterdir()},
                },
            )
            staging.rename(destination)
        return destination

    def record_current(self, release: dict[str, Any], backup: Path | None = None) -> dict[str, Any]:
        result = {
            **release,
            "schema": self.schema(),
            "recorded_at": now(),
            "previous_backup": str(backup) if backup else None,
        }
        path = self.directory / f"release-{uuid4().hex}.json"
        write_json(path, result)
        write_json(self.current, result)
        return {**result, "receipt": str(path)}

    def release(self, ref: str, *, prepared: bool = False) -> dict[str, Any]:
        if self.git("status", "--porcelain") or self.git("rev-parse", "HEAD") != ref:
            raise OpsError("release ref must equal full HEAD SHA of a clean worktree")
        previous = read_json(self.current) if self.current.exists() else None
        if previous is None:
            self.require_empty()
        if previous is not None:
            self.check_image_ids(previous)
            if previous["git_sha"] == ref:
                self.check()
                return previous
        images = {
            "git_sha": ref,
            "app_image": f"secfusion-app:{ref}",
            "web_image": f"secfusion-product-web:{ref}",
            "postgres_image": PG_IMAGE,
        }
        self.command("config", "--quiet", release=images)
        if prepared:
            for image in (images["app_image"], images["web_image"]):
                revision = subprocess.check_output(
                    [
                        "docker",
                        "image",
                        "inspect",
                        "--format",
                        '{{index .Config.Labels "org.opencontainers.image.revision"}}',
                        image,
                    ],
                    env=self.env,
                    text=True,
                    timeout=15,
                ).strip()
                if revision != ref:
                    raise OpsError(f"prepared image {image} has an unexpected source revision")
        else:
            targets = (
                ("postgres", "api", "product-web") if previous is None else ("api", "product-web")
            )
            self.command("build", *targets, release=images, timeout=1800)
        images["build_mode"] = "prepared" if prepared else "compose"
        for name in ("app", "web", "postgres"):
            images[f"{name}_id"] = self.image_id(images[f"{name}_image"])
        backup = None
        if previous is not None:
            self.check_image_ids(previous)
            self.quiesce(previous)
            try:
                backup = self.snapshot(previous)
            except (OpsError, OSError, subprocess.SubprocessError, tarfile.TarError):
                # Neither migration nor candidate startup ran, so the old schema is intact.
                self.start(previous)
                raise
        write_json(
            self.directory / "last-attempt.json",
            {
                "started_at": now(),
                "candidate": images,
                "previous_backup": str(backup) if backup else None,
            },
        )
        self.start(images)
        return self.record_current(images, backup)

    def backup(self) -> Path:
        release = read_json(self.current)
        self.check_image_ids(release)
        self.quiesce(release)
        try:
            return self.snapshot(release)
        finally:
            self.start(release)

    def rollback(self, receipt: Path) -> dict[str, Any]:
        target = read_json(receipt)
        active = read_json(self.current)
        if not target["schema"] or target["schema"] != self.schema():
            raise OpsError(
                "incompatible database schema; restore the matching backup to a new project"
            )
        self.check_image_ids(target)
        self.quiesce(active)
        self.start(target)
        return self.record_current(target)

    def require_empty(self) -> None:
        volumes = subprocess.check_output(
            [
                "docker",
                "volume",
                "ls",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={self.project}",
            ],
            env=self.env,
            text=True,
            timeout=15,
        )
        if self.current.exists() or self.command("ps", "--all", "-q") or volumes.strip():
            raise OpsError("first release and restore require a fresh project and volumes")

    def restore(self, backup: Path) -> dict[str, Any]:
        self.require_empty()
        manifest = read_json(backup / "manifest.json")
        if manifest.get("project") == self.project:
            raise OpsError("restore requires a different project from the backup source")
        release = manifest["release"]
        self.check_image_ids(release)
        for name in ("database.dump", "artifacts.tar"):
            if digest(backup / name) != manifest["sha256"][name]:
                raise OpsError(f"backup checksum mismatch: {name}")
        verify_archive(backup / "artifacts.tar")
        self.command(
            "up",
            "-d",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "90",
            "postgres",
            release=release,
            timeout=110,
        )
        with (backup / "database.dump").open("rb") as file:
            self.command(
                "exec",
                "-T",
                "postgres",
                "pg_restore",
                "-U",
                "secfusion",
                "-d",
                "secfusion",
                "--exit-on-error",
                "--single-transaction",
                "--no-owner",
                "--no-acl",
                stdin=file,
                timeout=600,
            )
        with (backup / "artifacts.tar").open("rb") as file:
            self.command(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--user",
                "0:0",
                "--entrypoint",
                "tar",
                "api",
                "-C",
                "/var/lib/secfusion/artifacts",
                "-xf",
                "-",
                release=release,
                stdin=file,
                timeout=600,
            )
        if self.schema() != manifest["schema"]:
            raise OpsError("restored schema does not match backup manifest")
        self.start(release)
        return self.record_current(release)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    commands = parser.add_subparsers(dest="command", required=True)
    release = commands.add_parser("release")
    release.add_argument("--ref", required=True)
    release.add_argument(
        "--prepared",
        action="store_true",
        help="use prebuilt revision-labelled images installed on this host",
    )
    commands.add_parser("check")
    commands.add_parser("backup")
    commands.add_parser("rollback").add_argument("--receipt", required=True, type=Path)
    commands.add_parser("restore").add_argument("--backup", required=True, type=Path)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        ops = ProductOps(args.project, args.env_file, args.output_dir, args.port)
        with ops.locked():
            if args.command == "release":
                result = ops.release(args.ref, prepared=args.prepared)
            elif args.command == "check":
                result = ops.check()
            elif args.command == "backup":
                result = {"backup": str(ops.backup())}
            elif args.command == "rollback":
                result = ops.rollback(args.receipt)
            else:
                result = ops.restore(args.backup)
    except (
        OpsError,
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
