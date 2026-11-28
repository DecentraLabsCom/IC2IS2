from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from ic2is2.__main__ import source_provenance
from ic2is2.executor_lock import (
    BUILD_CONTEXT_PATHS,
    IMAGE_REPOSITORY,
    REPOSITORY,
    RUNTIME_PATHS,
    SOURCE_TREE_PATHS,
    export_build_context,
    load_source_lock,
    verify_source_lock,
)


def git_bytes(repository: Path, *arguments: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout


def executor_repository(tmp_path: Path, *, version: str = "1.2.3") -> tuple[Path, dict]:
    repository = tmp_path / "FMU-Executor"
    repository.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repository)], check=True)

    files = {
        "VERSION": f"{version}\n",
        "pyproject.toml": f'[project]\nversion = "{version}"\n',
        "requirements.txt": "fmpy==0.0.0\n",
        "README.md": "Fixture release source.\n",
        "app/__init__.py": "\"\"\"Fixture app.\"\"\"\n",
        "app/engine.py": "RELEASE = True\n",
        "tests/test_app.py": "def test_app():\n    assert True\n",
        "examples/digital-shadow-pi/Dockerfile": "FROM scratch\n",
        "examples/digital-shadow-pi/requirements.txt": "websockets==0.0.0\n",
        "examples/digital-shadow-pi/run_demo.py": "print('fixture')\n",
        "examples/reference-fmus/Feedthrough.fmu": "feedthrough fixture\n",
        "examples/reference-fmus/StateSpace.fmu": "state-space fixture\n",
        "examples/smart-warehouse-cell/SmartWarehouseCell-linux64.fmu": "warehouse fixture\n",
    }
    for relative_path, content in files.items():
        path = repository / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
    subprocess.run(
        [
            "git", "-C", str(repository), "-c", "user.name=IC2IS2 tests", "-c",
            "user.email=ic2is2-tests@example.invalid", "commit", "--quiet", "-m", "fixture release",
        ],
        check=True,
    )
    commit = git_bytes(repository, "rev-parse", "HEAD").decode("utf-8").strip()
    source_tree = git_bytes(repository, "ls-tree", "-r", "--full-tree", commit, "--", *SOURCE_TREE_PATHS)
    runtime_paths = git_bytes(
        repository,
        "ls-tree",
        "-r",
        "--full-tree",
        "--name-only",
        commit,
        "--",
        *RUNTIME_PATHS,
    ).decode("utf-8").splitlines()
    runtime_manifest = bytearray()
    for relative_path in sorted(runtime_paths):
        digest = hashlib.sha256(git_bytes(repository, "show", f"{commit}:{relative_path}")).hexdigest()
        runtime_manifest.extend(f"{relative_path}\t{digest}\n".encode("utf-8"))

    image_digest = "sha256:" + "a" * 64
    lock = {
        "schemaVersion": 1,
        "repository": REPOSITORY,
        "version": version,
        "runtimeDownloads": False,
        "commit": commit,
        "sourceTree": {
            "format": "git-ls-tree-manifest-v1",
            "sha256": hashlib.sha256(source_tree).hexdigest(),
        },
        "runtimePayload": {
            "format": "sha256-path-manifest-v1",
            "sha256": hashlib.sha256(runtime_manifest).hexdigest(),
        },
        "containerImage": {
            "repository": IMAGE_REPOSITORY,
            "reference": f"{IMAGE_REPOSITORY}:{version}@{image_digest}",
            "digest": image_digest,
        },
    }
    return repository, lock


def test_load_source_lock_rejects_missing_and_invalid_files(tmp_path):
    with pytest.raises(ValueError, match="Unable to read"):
        load_source_lock(tmp_path / "missing.json")

    invalid_json = tmp_path / "invalid.json"
    invalid_json.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="Unable to read"):
        load_source_lock(invalid_json)

    invalid_shape = tmp_path / "shape.json"
    invalid_shape.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="must contain an object"):
        load_source_lock(invalid_shape)


def test_load_source_lock_rejects_invalid_digest_records(tmp_path):
    invalid_lock = json.loads((Path(__file__).parents[1] / "ic2is2/fmu-executor/SOURCE.lock.json").read_text())
    invalid_lock["containerImage"] = []
    path = tmp_path / "invalid-lock.json"
    path.write_text(json.dumps(invalid_lock), encoding="utf-8")

    with pytest.raises(ValueError, match="invalid digest records"):
        load_source_lock(path)


def test_load_source_lock_rejects_mismatched_image_reference(tmp_path):
    invalid_lock = json.loads((Path(__file__).parents[1] / "ic2is2/fmu-executor/SOURCE.lock.json").read_text())
    invalid_lock["containerImage"]["reference"] = "ghcr.io/decentralabscom/fmu-executor:0.0.0@sha256:" + "a" * 64
    path = tmp_path / "invalid-lock.json"
    path.write_text(json.dumps(invalid_lock), encoding="utf-8")

    with pytest.raises(ValueError, match="invalid or not digest-pinned"):
        load_source_lock(path)


def test_verify_and_export_use_locked_commit_even_with_a_dirty_worktree(tmp_path):
    repository, lock = executor_repository(tmp_path)
    verify_source_lock(repository, lock)
    (repository / "app/engine.py").write_text("RELEASE = False\n", encoding="utf-8")

    destination = tmp_path / "build-context"
    destination.mkdir()
    extra_fmu = "examples/smart-warehouse-cell/SmartWarehouseCell-linux64.fmu"
    export_build_context(repository, lock, destination, (extra_fmu,))

    assert (destination / "app/engine.py").read_text(encoding="utf-8") == "RELEASE = True\n"
    assert (destination / extra_fmu).read_text(encoding="utf-8") == "warehouse fixture\n"
    assert all((destination / path).exists() for path in BUILD_CONTEXT_PATHS)


def test_verify_source_lock_rejects_source_and_runtime_digest_mismatches(tmp_path):
    repository, lock = executor_repository(tmp_path)
    invalid_source_lock = json.loads(json.dumps(lock))
    invalid_source_lock["sourceTree"]["sha256"] = "b" * 64
    with pytest.raises(ValueError, match="source tree does not match"):
        verify_source_lock(repository, invalid_source_lock)

    invalid_runtime_lock = json.loads(json.dumps(lock))
    invalid_runtime_lock["runtimePayload"]["sha256"] = "b" * 64
    with pytest.raises(ValueError, match="runtime payload does not match"):
        verify_source_lock(repository, invalid_runtime_lock)


def test_source_provenance_reports_clean_lock_match_and_dirty_checkout(tmp_path):
    repository, lock = executor_repository(tmp_path)

    clean = source_provenance(repository, lock)
    assert clean == {
        "sourceCommit": lock["commit"],
        "sourceDirty": False,
        "sourceLockMatched": True,
    }

    (repository / "README.md").write_text("uncommitted edit\n", encoding="utf-8")
    dirty = source_provenance(repository, lock)
    assert dirty == {
        "sourceCommit": lock["commit"],
        "sourceDirty": True,
        "sourceLockMatched": False,
    }
