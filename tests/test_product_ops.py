from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.product_ops import OpsError, ProductOps, digest, verify_archive, write_json


@pytest.fixture
def ops(tmp_path: Path) -> ProductOps:
    env = tmp_path / "env"
    env.write_text("SECFUSION_POSTGRES_PASSWORD=fixture-abcdefghijklmnopqrstuvwxyz\n")
    env.chmod(0o600)
    ops = ProductOps("secfusion-ops-drill-test", env, tmp_path / "results", 18443)
    ops.directory.mkdir(parents=True, mode=0o700)
    return ops


def test_rollback_rejects_schema_mismatch_before_stopping_writers(
    ops: ProductOps, tmp_path: Path
) -> None:
    receipt = tmp_path / "old-release.json"
    write_json(receipt, {"schema": ["old-schema"]})
    write_json(ops.current, {"schema": ["new-schema"]})
    with (
        patch.object(ops, "schema", return_value=["new-schema"]),
        patch.object(ops, "quiesce") as stop,
        pytest.raises(OpsError, match="incompatible database schema"),
    ):
        ops.rollback(receipt)
    stop.assert_not_called()


def test_restore_rejects_corrupt_snapshot_before_starting_postgres(
    ops: ProductOps, tmp_path: Path
) -> None:
    dump = tmp_path / "database.dump"
    dump.write_bytes(b"closed backup")
    write_json(
        tmp_path / "manifest.json",
        {
            "release": {},
            "sha256": {"database.dump": digest(dump)},
        },
    )
    dump.write_bytes(b"corrupted after backup")
    with (
        patch.object(ops, "require_empty"),
        patch.object(ops, "check_image_ids"),
        patch.object(ops, "command") as compose,
        pytest.raises(OpsError, match="checksum mismatch"),
    ):
        ops.restore(tmp_path)
    compose.assert_not_called()


def test_restore_rejects_archive_with_escaping_path(tmp_path: Path) -> None:
    archive = tmp_path / "artifacts.tar"
    with tarfile.open(archive, "w") as tar:
        member = tarfile.TarInfo("../outside")
        member.size = 5
        tar.addfile(member, io.BytesIO(b"wrong"))
    with pytest.raises(OpsError, match="invalid artifact archive member"):
        verify_archive(archive)


def test_snapshot_keeps_partial_failure_private_and_unpublished(ops: ProductOps) -> None:
    def fail_archive(*args: str, **kwargs: object) -> str:
        stream = kwargs["stdout"]
        assert isinstance(stream, io.BufferedWriter)
        stream.write(b"partial")
        if args[0] == "run":
            raise OpsError("archive failed")
        return ""

    with (
        patch.object(ops, "running", return_value=["postgres"]),
        patch.object(ops, "command", side_effect=fail_archive),
        pytest.raises(OpsError, match="archive failed"),
    ):
        ops.snapshot({})
    assert list(ops.directory.iterdir()) == []


def test_project_lock_rejects_second_writer(ops: ProductOps) -> None:
    with ops.locked(), pytest.raises(OpsError, match="another operation"):
        with ops.locked():
            pytest.fail("second operation entered the project lock")
    override = json.loads(ops.override.read_text())
    assert override["services"]["scheduler"]["restart"] == "no"
    assert ops.env["SECFUSION_BACKGROUND_LLM_ENABLED"] == "false"


def test_failed_upgrade_backup_restores_previous_service_before_candidate_start(
    ops: ProductOps,
) -> None:
    previous = {
        "git_sha": "a" * 40,
        "app_image": "old-app",
        "web_image": "old-web",
        "postgres_image": "postgres",
    }
    write_json(ops.current, previous)
    ref = "b" * 40
    with (
        patch.object(ops, "git", side_effect=["", ref]),
        patch.object(ops, "check_image_ids"),
        patch.object(ops, "command"),
        patch.object(ops, "image_id", return_value="fixture-image"),
        patch.object(ops, "quiesce"),
        patch.object(ops, "snapshot", side_effect=OpsError("backup failed")),
        patch.object(ops, "start") as start,
        pytest.raises(OpsError, match="backup failed"),
    ):
        ops.release(ref)
    start.assert_called_once_with(previous)
    assert json.loads(ops.current.read_text()) == previous
