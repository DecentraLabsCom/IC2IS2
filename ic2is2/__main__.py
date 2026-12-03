"""Collect observations, run FMU experiments or rebuild experiment reports."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import UUID

from . import __version__
from .acquisition import add_collect_arguments, collect
from .capture import capture_connected_session, utc_now
from .evidence import read_observations
from .executor_lock import export_build_context, load_source_lock, verify_source_lock
from .gateway import connect_gateway
from .marketplace import authorize_gateway_session
from .profiles import load_profile, profile_names, resolve_fmu
from .replay import replay
from .replay_report import render_replay
from .report import comparison_report, run_report
from .store import load_run, save_run, write_json

DEMO_IMAGE_TAG = "ic2is2-executor:local"
DEMO_DOCKERFILE = Path("examples/digital-shadow-pi/Dockerfile")


def command_output(*command: str, cwd: Path | None = None, timeout: float = 20) -> str:
    return subprocess.check_output(command, cwd=cwd, encoding="utf-8", timeout=timeout).strip()


def source_provenance(executor_root: Path, release_lock: dict) -> dict:
    commit = command_output("git", "rev-parse", "HEAD", cwd=executor_root)
    status = command_output("git", "status", "--porcelain", "--untracked-files=all", cwd=executor_root)
    dirty = bool(status)
    lock_matched = commit == release_lock["commit"] and not dirty
    if lock_matched:
        verify_source_lock(executor_root, release_lock)
    return {
        "sourceCommit": commit,
        "sourceDirty": dirty,
        "sourceLockMatched": lock_matched,
    }


@contextmanager
def executor_source(
    executor_root: Path,
    profile_fmu_path: str,
    *,
    external_fmu: bool,
    use_local_source: bool,
):
    """Yield a lock-pinned build tree by default, or the explicit mutable local checkout."""
    executor_root = executor_root.resolve()
    release_lock = load_source_lock()
    if use_local_source:
        yield executor_root, release_lock, source_provenance(executor_root, release_lock)
        return

    verify_source_lock(executor_root, release_lock)
    with tempfile.TemporaryDirectory(prefix="ic2is2-build-") as directory:
        build_root = Path(directory)
        additional_paths = () if external_fmu else (profile_fmu_path,)
        export_build_context(executor_root, release_lock, build_root, additional_paths)
        yield build_root, release_lock, {
            "sourceCommit": release_lock["commit"],
            "sourceDirty": False,
            "sourceLockMatched": True,
        }


def build_executor(executor_root: Path, *, release_lock: dict | None = None, provenance: dict | None = None) -> dict:
    executor_root = executor_root.resolve()
    if not (executor_root / DEMO_DOCKERFILE).is_file():
        raise ValueError(f"Missing demo Dockerfile in {executor_root}")
    release_lock = release_lock or load_source_lock()
    provenance = provenance or source_provenance(executor_root, release_lock)
    with tempfile.TemporaryDirectory(prefix="ic2is2-build-image-") as directory:
        iid = Path(directory) / "image-id"
        subprocess.run(
            [
                "docker", "build", "--file", str(DEMO_DOCKERFILE), "--tag", DEMO_IMAGE_TAG,
                "--provenance=false", "--iidfile", str(iid), ".",
            ],
            cwd=executor_root,
            check=True,
        )
        image_ref = iid.read_text(encoding="utf-8").strip()
    image_id = command_output("docker", "image", "inspect", "--format", "{{.Id}}", image_ref)
    return {"imageId": image_id, **provenance, "releaseLock": release_lock}


def capture_run(image_id: str, fixture_files: Path, source_name: str, delay_steps: int) -> dict:
    capture_file = Path(__file__).with_name("capture.py").resolve()
    original_directory_mode = None
    original_file_modes = {}
    try:
        if os.name == "posix":
            original_directory_mode = stat.S_IMODE(fixture_files.stat().st_mode)
            for name in ("plant.fmu", "profile.json"):
                path = fixture_files / name
                if path.is_file():
                    original_file_modes[path] = stat.S_IMODE(path.stat().st_mode)
                    path.chmod(original_file_modes[path] | stat.S_IROTH)
            # The image runs as uid 10001, so its process cannot traverse tempfile's 0700 dir.
            fixture_files.chmod(original_directory_mode | stat.S_IXOTH)
        output = command_output(
            "docker", "run", "--rm", "--network", "none", "--pull", "never",
            "--mount", f"type=bind,source={capture_file},target=/opt/collect_fixture.py,readonly",
            "--mount", f"type=bind,source={fixture_files},target=/opt/experiment,readonly",
            "--env", "PYTHONPATH=/opt/fmu-executor/examples/digital-shadow-pi",
            "--env", f"IC2IS2_VERSION={__version__}",
            "--entrypoint", "python", image_id, "/opt/collect_fixture.py", source_name, str(delay_steps),
            timeout=95,
        )
    finally:
        if original_directory_mode is not None:
            fixture_files.chmod(original_directory_mode)
            for path, mode in original_file_modes.items():
                path.chmod(mode)
    return json.loads(output)


def run_fixture(
    data_root: Path, image: dict, fixture_files: Path, source_name: str, delay_steps: int
) -> Path:
    capture = capture_run(image["imageId"], fixture_files, source_name, delay_steps)
    raw = save_run(data_root, capture, image, delay_steps=delay_steps)
    report = run_report(data_root, raw)
    print(f"Run {raw.name} · {len(capture['samples'])} samples · {report}", flush=True)
    return raw


async def capture_gateway(
    grant: dict, experiment: dict, delay_steps: int
) -> dict:
    async with connect_gateway(grant) as (websocket, client):
        await client.create_session(grant)
        session_anchor = {
            "gatewaySessionIdSha256": client.session_id_sha256,
            "observedAt": utc_now(),
        }
        try:
            capture = await capture_connected_session(
                websocket,
                client,
                experiment,
                delay_steps,
                fmu_path=None,
                fmu_file=None,
                executor_version=None,
                fmpy_version=None,
                reservation_key=grant["reservationKey"],
                session_anchor=session_anchor,
            )
            await asyncio.wait_for(client.terminate_session(), timeout=5)
            return capture
        except (Exception, asyncio.CancelledError):
            with suppress(Exception):
                await asyncio.wait_for(client.terminate_session(), timeout=5)
            raise


def run_gateway(data_root: Path, experiment: dict, delay_steps: int, args) -> Path:
    def show_approval(verification_uri: str, user_code: str, expires_in: int) -> None:
        print("Approve this IC2IS2 session in an authenticated Marketplace browser.")
        print("Open the reserved FMU in that browser first so Marketplace can bind the reservation.")
        print(f"Verification page: {verification_uri}")
        print(f"One-time code: {user_code}")
        print(f"The code expires in {expires_in} seconds.", flush=True)

    grant = authorize_gateway_session(
        args.marketplace_url,
        args.lab_id,
        args.reservation_key,
        on_verification=show_approval,
    )
    print("Authorization approved. Connecting to the provider Gateway WSS endpoint.", flush=True)
    try:
        capture = asyncio.run(
            asyncio.wait_for(capture_gateway(grant, experiment, delay_steps), timeout=120)
        )
    finally:
        # The one-use capability is never written to the run directory or printed.
        grant.pop("sessionTicket", None)

    raw = save_run(data_root, capture, None, delay_steps=delay_steps)
    report = run_report(data_root, raw)
    print(f"Run {raw.name} · {len(capture['samples'])} samples · {report}", flush=True)
    return raw


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    parser.add_argument("--executor-root", type=Path, default=Path("../FMU-Executor"))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Capture and report one execution")
    run.add_argument("--target", choices=("fixture", "gateway"), default="fixture")
    run.add_argument("--delay-steps", type=int, default=0)
    run.add_argument("--marketplace-url", default=os.environ.get("IC2IS2_MARKETPLACE_URL"))
    run.add_argument("--lab-id", default=os.environ.get("IC2IS2_LAB_ID"))
    run.add_argument("--reservation-key", default=os.environ.get("IC2IS2_RESERVATION_KEY"))
    compare = commands.add_parser("compare", help="Capture and compare nominal and delayed executions")
    compare.add_argument("--delay-steps", type=int, default=3)
    for command in (run, compare):
        command.add_argument("--profile", default="statespace", help="Bundled profile name or JSON file")
        command.add_argument("--fmu", type=Path, help="Override the FMU path from the profile")
        command.add_argument(
            "--use-local-executor-source",
            action="store_true",
            help="Build from the current Executor checkout instead of the pinned release source",
        )
    commands.add_parser("profiles", help="List the bundled experiment profiles")
    report = commands.add_parser("report", help="Regenerate a report from the raw run directory")
    report.add_argument("run_id", type=UUID)
    verify = commands.add_parser("verify", help="Validate the raw run without starting Docker")
    verify.add_argument("run_id", type=UUID)
    observations = commands.add_parser(
        "verify-observations", help="Validate a UTF-8 JSON Lines file of observations"
    )
    observations.add_argument("path", type=Path)
    replay_command = commands.add_parser("replay", help="Analyze closed observation files offline")
    replay_command.add_argument("--profile", required=True, type=Path)
    replay_command.add_argument("--run-id", type=UUID)
    replay_command.add_argument("--html", type=Path, help="Write a standalone report to a new file")
    replay_command.add_argument("paths", type=Path, nargs="+")
    add_collect_arguments(commands.add_parser("collect", help="Collect TShark or Telegraf metadata"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.command == "collect":
        return collect(args)
    if args.command == "replay":
        result = replay(args.profile, args.paths, run_id=str(args.run_id) if args.run_id else None)
        output = json.dumps(result, indent=2, sort_keys=True, allow_nan=False)
        if args.html:
            html = render_replay(result)
            with args.html.open("x", encoding="utf-8") as file:
                file.write(html)
        print(output)
        return 0
    if args.command == "verify-observations":
        with args.path.open("rb") as stream:
            count = sum(1 for _ in read_observations(stream))
        if not count:
            raise ValueError("The file contains no observations")
        print(f"{count} observations match the schema")
        return 0
    data_root = args.data_root.resolve()
    if args.command == "profiles":
        for name in profile_names():
            profile = load_profile(name)
            interface = profile.get("executionInterface", "CoSimulation")
            print(f"{name:18} {profile['title']} [{interface}] ({profile['fmuPath']})")
        return 0
    if args.command == "verify":
        manifest, samples, probes = load_run(data_root / "raw" / str(args.run_id))
        print(f"{manifest['runId']} · SHA-256 and schema valid · {len(samples)} samples · {len(probes)} probes")
        return 0
    if args.command == "report":
        print(run_report(data_root, data_root / "raw" / str(args.run_id)))
        return 0

    if args.delay_steps < 0 or (args.command == "compare" and args.delay_steps == 0):
        raise ValueError("Expected a non-negative delay for run, or a positive delay for compare")
    experiment = load_profile(args.profile)
    if args.delay_steps >= round(experiment["durationS"] / experiment["stepSizeS"]):
        raise ValueError("Feedback delay must be smaller than the experiment horizon")
    if args.command == "run" and args.target == "gateway":
        if not args.marketplace_url or not args.lab_id or not args.reservation_key:
            raise ValueError(
                "Gateway capture requires --marketplace-url, --lab-id and --reservation-key "
                "(or their IC2IS2_* environment variables)"
            )
        if args.fmu is not None or args.use_local_executor_source:
            raise ValueError("--fmu and --use-local-executor-source apply only to fixture capture")
        run_gateway(data_root, experiment, args.delay_steps, args)
        return 0
    with executor_source(
        args.executor_root,
        experiment["fmuPath"],
        external_fmu=args.fmu is not None,
        use_local_source=args.use_local_executor_source,
    ) as (source_root, release_lock, provenance):
        fmu = resolve_fmu(experiment, source_root, args.fmu)
        image = build_executor(source_root, release_lock=release_lock, provenance=provenance)
        with tempfile.TemporaryDirectory(prefix="ic2is2-fmu-") as directory:
            fixture_files = Path(directory)
            shutil.copyfile(fmu, fixture_files / "plant.fmu")
            write_json(fixture_files / "profile.json", experiment)
            if args.command == "run":
                run_fixture(data_root, image, fixture_files, fmu.name, args.delay_steps)
                return 0
            nominal = run_fixture(data_root, image, fixture_files, fmu.name, 0)
            delayed = run_fixture(data_root, image, fixture_files, fmu.name, args.delay_steps)
    print(f"Comparison · {comparison_report(data_root, nominal, delayed)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
