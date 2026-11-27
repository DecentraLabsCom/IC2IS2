"""Run the local control fixture or rebuild reports from saved evidence."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import UUID

from .report import comparison_report, run_report
from .store import load_run, save_run


DEMO_IMAGE_TAG = "ic2is2-statespace:local"
DEMO_DOCKERFILE = Path("examples/digital-shadow-pi/Dockerfile")


def command_output(*command: str, cwd: Path | None = None, timeout: float = 20) -> str:
    return subprocess.check_output(command, cwd=cwd, encoding="utf-8", timeout=timeout).strip()


def build_executor(executor_root: Path) -> dict:
    executor_root = executor_root.resolve()
    if not (executor_root / DEMO_DOCKERFILE).is_file():
        raise ValueError(f"Missing demo Dockerfile in {executor_root}")
    commit = command_output("git", "rev-parse", "HEAD", cwd=executor_root)
    status = command_output("git", "status", "--porcelain", cwd=executor_root)
    with tempfile.TemporaryDirectory(prefix="ic2is2-build-") as directory:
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
    return {"imageId": image_id, "sourceCommit": commit, "sourceDirty": bool(status)}


def capture_run(image_id: str, delay_steps: int) -> dict:
    capture_file = Path(__file__).with_name("capture.py").resolve()
    output = command_output(
        "docker", "run", "--rm", "--network", "none", "--pull", "never",
        "--mount", f"type=bind,source={capture_file},target=/opt/collect_fixture.py,readonly",
        "--env", "PYTHONPATH=/opt/fmu-executor/examples/digital-shadow-pi",
        "--entrypoint", "python", image_id, "/opt/collect_fixture.py", str(delay_steps),
        timeout=95,
    )
    return json.loads(output)


def run_fixture(data_root: Path, image: dict, delay_steps: int) -> Path:
    capture = capture_run(image["imageId"], delay_steps)
    raw = save_run(data_root, capture, image, delay_steps=delay_steps)
    report = run_report(data_root, raw)
    print(f"Run {raw.name} · {len(capture['samples'])} muestras · {report}", flush=True)
    return raw


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    parser.add_argument("--executor-root", type=Path, default=Path("../FMU-Executor"))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Capture and report one execution")
    run.add_argument("--delay-steps", type=int, default=0)
    compare = commands.add_parser("compare", help="Capture and compare nominal and delayed executions")
    compare.add_argument("--delay-steps", type=int, default=3)
    report = commands.add_parser("report", help="Regenerate a report from the raw run directory")
    report.add_argument("run_id", type=UUID)
    verify = commands.add_parser("verify", help="Validate the raw run without starting Docker")
    verify.add_argument("run_id", type=UUID)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    data_root = args.data_root.resolve()
    if args.command == "verify":
        manifest, samples, probes = load_run(data_root / "raw" / str(args.run_id))
        print(f"{manifest['runId']} · SHA-256 y esquema válidos · {len(samples)} muestras · {len(probes)} sondas")
        return 0
    if args.command == "report":
        print(run_report(data_root, data_root / "raw" / str(args.run_id)))
        return 0

    if args.delay_steps < 0 or (args.command == "compare" and args.delay_steps == 0):
        raise ValueError("Expected a non-negative delay for run, or a positive delay for compare")
    image = build_executor(args.executor_root)
    if args.command == "run":
        run_fixture(data_root, image, args.delay_steps)
        return 0
    nominal = run_fixture(data_root, image, 0)
    delayed = run_fixture(data_root, image, args.delay_steps)
    print(f"Comparación · {comparison_report(data_root, nominal, delayed)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
