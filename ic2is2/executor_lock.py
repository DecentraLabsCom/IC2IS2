"""Load and verify the canonical FMU-Executor release lock."""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import tarfile
import tomllib
from pathlib import Path, PurePosixPath

REPOSITORY = "DecentraLabsCom/FMU-Executor"
IMAGE_REPOSITORY = "ghcr.io/decentralabscom/fmu-executor"
SOURCE_TREE_PATHS = ("VERSION", "pyproject.toml", "requirements.txt", "README.md", "app", "tests")
RUNTIME_PATHS = ("VERSION", "requirements.txt", "app")
BUILD_CONTEXT_PATHS = (
    "VERSION",
    "app",
    "examples/digital-shadow-pi/Dockerfile",
    "examples/digital-shadow-pi/requirements.txt",
    "examples/digital-shadow-pi/run_demo.py",
    "examples/reference-fmus/Feedthrough.fmu",
    "examples/reference-fmus/StateSpace.fmu",
)
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
IMAGE_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+$")
LOCK_PATH = Path(__file__).with_name("fmu-executor") / "SOURCE.lock.json"


def _git_bytes(repository: Path, *arguments: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return result.stdout


def load_source_lock(path: Path = LOCK_PATH) -> dict:
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unable to read FMU-Executor source lock at {path}") from exc

    if not isinstance(lock, dict):
        raise ValueError("FMU-Executor SOURCE.lock.json must contain an object")
    source_tree = lock.get("sourceTree")
    runtime_payload = lock.get("runtimePayload")
    image = lock.get("containerImage")
    if not isinstance(source_tree, dict) or not isinstance(runtime_payload, dict) or not isinstance(image, dict):
        raise ValueError("FMU-Executor SOURCE.lock.json contains invalid digest records")

    version = str(lock.get("version", ""))
    if (
        lock.get("schemaVersion") != 1
        or lock.get("repository") != REPOSITORY
        or lock.get("runtimeDownloads") is not False
        or not VERSION_PATTERN.fullmatch(version)
        or not COMMIT_PATTERN.fullmatch(str(lock.get("commit", "")))
        or source_tree.get("format") != "git-ls-tree-manifest-v1"
        or not SHA256_PATTERN.fullmatch(str(source_tree.get("sha256", "")))
        or runtime_payload.get("format") != "sha256-path-manifest-v1"
        or not SHA256_PATTERN.fullmatch(str(runtime_payload.get("sha256", "")))
        or image.get("repository") != IMAGE_REPOSITORY
        or not IMAGE_DIGEST_PATTERN.fullmatch(str(image.get("digest", "")))
        or image.get("reference") != f"{IMAGE_REPOSITORY}:{version}@{image.get('digest')}"
    ):
        raise ValueError("FMU-Executor SOURCE.lock.json is invalid or not digest-pinned")
    return lock


def verify_source_lock(repository: Path, lock: dict) -> None:
    """Verify the release identity against the immutable Git objects in a checkout."""
    commit = lock["commit"]
    resolved = _git_bytes(repository, "rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    if resolved != commit:
        raise ValueError("The pinned FMU-Executor commit does not resolve to the lock commit")

    version = _git_bytes(repository, "show", f"{commit}:VERSION").decode("utf-8").strip()
    pyproject = tomllib.loads(_git_bytes(repository, "show", f"{commit}:pyproject.toml").decode("utf-8"))
    if version != lock["version"] or pyproject.get("project", {}).get("version") != version:
        raise ValueError("The FMU-Executor release lock version does not match its source")

    source_tree = _git_bytes(
        repository,
        "ls-tree",
        "-r",
        "--full-tree",
        commit,
        "--",
        *SOURCE_TREE_PATHS,
    )
    source_digest = hashlib.sha256(source_tree).hexdigest()
    if source_digest != lock["sourceTree"]["sha256"]:
        raise ValueError("FMU-Executor source tree does not match SOURCE.lock.json")

    runtime_paths = _git_bytes(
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
        digest = hashlib.sha256(_git_bytes(repository, "show", f"{commit}:{relative_path}")).hexdigest()
        runtime_manifest.extend(f"{relative_path}\t{digest}\n".encode("utf-8"))
    runtime_digest = hashlib.sha256(runtime_manifest).hexdigest()
    if runtime_digest != lock["runtimePayload"]["sha256"]:
        raise ValueError("FMU-Executor runtime payload does not match SOURCE.lock.json")


def export_build_context(
    repository: Path,
    lock: dict,
    destination: Path,
    additional_paths: tuple[str, ...] = (),
) -> None:
    """Export build inputs from the lock commit, independent of worktree edits."""
    paths: list[str] = list(BUILD_CONTEXT_PATHS)
    for value in additional_paths:
        relative = PurePosixPath(value)
        if (
            not value
            or "\\" in value
            or ":" in value
            or relative.is_absolute()
            or not relative.parts
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise ValueError(f"Invalid path in FMU-Executor profile: {value!r}")
        if value not in paths:
            paths.append(value)

    archive = _git_bytes(repository, "archive", "--format=tar", lock["commit"], "--", *paths)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source_archive:
        source_archive.extractall(destination, filter="data")

    missing = [path for path in paths if not (destination / Path(*PurePosixPath(path).parts)).exists()]
    if missing:
        raise ValueError(
            "Pinned FMU-Executor release does not contain required build or FMU files: "
            + ", ".join(missing)
        )
