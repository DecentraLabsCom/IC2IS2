import json
import os
import runpy
import stat
import subprocess
import sys
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

import pytest

from ic2is2 import __main__ as cli
from ic2is2.executor_lock import load_source_lock
from ic2is2.profiles import load_profile


def test_profiles_command_lists_and_validates_every_bundled_profile(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["ic2is2", "profiles"])

    assert cli.main() == 0
    output = capsys.readouterr().out
    assert "statespace-me" in output
    assert "ModelExchange" in output
    assert "mass-spring-me" in output


def test_verify_command_reports_valid_run(monkeypatch, tmp_path, capsys):
    run_id = UUID("d795aa67-43b2-4adf-88f5-a66065540614")
    monkeypatch.setattr(
        cli,
        "parse_args",
        lambda: Namespace(command="verify", data_root=tmp_path, run_id=run_id),
    )
    monkeypatch.setattr(cli, "load_run", lambda path: ({"runId": str(run_id)}, [1, 2], [3]))

    assert cli.main() == 0
    output = capsys.readouterr().out
    assert str(run_id) in output
    assert "2 samples" in output
    assert "1 probes" in output


def test_report_command_regenerates_report(monkeypatch, tmp_path, capsys):
    run_id = UUID("d795aa67-43b2-4adf-88f5-a66065540614")
    report = tmp_path / "reports" / str(run_id) / "report.html"
    monkeypatch.setattr(
        cli,
        "parse_args",
        lambda: Namespace(command="report", data_root=tmp_path, run_id=run_id),
    )
    monkeypatch.setattr(cli, "run_report", lambda data_root, run_dir: report)

    assert cli.main() == 0
    assert str(report) in capsys.readouterr().out


def cli_args(command, tmp_path, *, delay_steps=0):
    return Namespace(
        command=command,
        data_root=tmp_path,
        executor_root=tmp_path / "executor",
        target="fixture",
        delay_steps=delay_steps,
        profile="statespace",
        fmu=None,
        use_local_executor_source=False,
    )


def stub_capture_setup(monkeypatch, tmp_path):
    fmu = tmp_path / "plant.fmu"
    fmu.write_bytes(b"FMU")
    experiment = load_profile("statespace")
    experiment.update(durationS=1.0, stepSizeS=0.1)
    image = {
        "imageId": "sha256:" + "b" * 64,
        "sourceCommit": "a" * 40,
        "sourceDirty": False,
        "sourceLockMatched": False,
        "releaseLock": load_source_lock(),
    }
    monkeypatch.setattr(cli, "load_profile", lambda name: experiment)
    monkeypatch.setattr(cli, "resolve_fmu", lambda profile, root, override: fmu)
    monkeypatch.setattr(cli, "executor_source", lambda root, fmu_path, **kwargs: nullcontext((
        root,
        load_source_lock(),
        {"sourceCommit": "a" * 40, "sourceDirty": False, "sourceLockMatched": False},
    )))
    monkeypatch.setattr(cli, "build_executor", lambda root, **kwargs: image)
    monkeypatch.setattr(
        cli.shutil,
        "copyfile",
        lambda source, dest: Path(dest).write_bytes(Path(source).read_bytes()),
    )
    monkeypatch.setattr(
        cli,
        "write_json",
        lambda path, value: Path(path).write_text(json.dumps(value), encoding="utf-8"),
    )
    return fmu, experiment, image


def test_run_command_captures_one_run(monkeypatch, tmp_path):
    args = cli_args("run", tmp_path)
    fmu, experiment, image = stub_capture_setup(monkeypatch, tmp_path)
    raw = tmp_path / "raw" / "run-id"
    calls = []
    fixture_contents = []

    def fake_run_fixture(*values):
        fixture_files = values[2]
        fixture_contents.append(
            (
                (fixture_files / "plant.fmu").read_bytes(),
                json.loads((fixture_files / "profile.json").read_text(encoding="utf-8")),
            )
        )
        calls.append(values)
        return raw

    monkeypatch.setattr(cli, "parse_args", lambda: args)
    monkeypatch.setattr(cli, "run_fixture", fake_run_fixture)

    assert cli.main() == 0

    assert len(calls) == 1
    assert calls[0][1:] == (image, calls[0][2], fmu.name, 0)
    assert fixture_contents == [(b"FMU", experiment)]
    assert experiment["id"] == "statespace-pi-v1"


def test_compare_command_runs_nominal_and_delayed_then_reports(monkeypatch, tmp_path, capsys):
    args = cli_args("compare", tmp_path, delay_steps=2)
    _, _, image = stub_capture_setup(monkeypatch, tmp_path)
    nominal = tmp_path / "raw" / "nominal"
    delayed = tmp_path / "raw" / "delayed"
    calls = []
    report = tmp_path / "reports" / "comparison" / "report.html"
    monkeypatch.setattr(cli, "parse_args", lambda: args)
    monkeypatch.setattr(cli, "run_fixture", lambda *values: calls.append(values) or (nominal if len(calls) == 1 else delayed))
    monkeypatch.setattr(cli, "comparison_report", lambda data_root, first, second: report)

    assert cli.main() == 0

    assert [call[4] for call in calls] == [0, 2]
    assert calls[0][2] == calls[1][2]
    assert calls[0][1] == calls[1][1] == image
    assert str(report) in capsys.readouterr().out


def test_cli_rejects_invalid_delays_before_building_executor(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "parse_args", lambda: cli_args("compare", tmp_path, delay_steps=0))
    monkeypatch.setattr(cli, "build_executor", lambda root: (_ for _ in ()).throw(AssertionError("built")))

    with pytest.raises(ValueError, match="positive delay"):
        cli.main()


def test_module_entrypoint_exits_successfully(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["ic2is2", "profiles"])
    monkeypatch.delitem(sys.modules, "ic2is2.__main__")

    with pytest.raises(SystemExit) as exc:
        runpy.run_module("ic2is2.__main__", run_name="__main__")

    assert exc.value.code == 0
    assert "statespace-me" in capsys.readouterr().out


def test_module_entrypoint_converts_runtime_errors_to_exit_one(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["ic2is2", "run", "--delay-steps", "-1"])
    monkeypatch.delitem(sys.modules, "ic2is2.__main__")

    with pytest.raises(SystemExit) as exc:
        runpy.run_module("ic2is2.__main__", run_name="__main__")

    assert exc.value.code == 1
    assert "Error: Expected a non-negative delay" in capsys.readouterr().err


def test_build_executor_records_image_and_source_state(monkeypatch, tmp_path):
    dockerfile = tmp_path / cli.DEMO_DOCKERFILE
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("FROM scratch", encoding="utf-8")
    command_results = iter(("a" * 40, "", "sha256:image"))
    monkeypatch.setattr(cli, "command_output", lambda *command, **kwargs: next(command_results))

    def fake_run(command, cwd, check):
        iidfile = Path(command[command.index("--iidfile") + 1])
        iidfile.write_text("sha256:build-result", encoding="utf-8")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    result = cli.build_executor(tmp_path)

    assert result == {
        "imageId": "sha256:image",
        "sourceCommit": "a" * 40,
        "sourceDirty": False,
        "sourceLockMatched": False,
        "releaseLock": load_source_lock(),
    }


def test_build_executor_requires_demo_dockerfile(tmp_path):
    with pytest.raises(ValueError, match="Missing demo Dockerfile"):
        cli.build_executor(tmp_path)


@pytest.mark.parametrize(
    ("external_fmu", "expected_paths"),
    [(False, ("examples/profile.fmu",)), (True, ())],
)
def test_executor_source_exports_the_pinned_context(monkeypatch, tmp_path, external_fmu, expected_paths):
    lock = load_source_lock()
    provenance = {
        "sourceCommit": lock["commit"],
        "sourceDirty": False,
        "sourceLockMatched": True,
    }
    calls = {}
    monkeypatch.setattr(cli, "load_source_lock", lambda: lock)
    monkeypatch.setattr(cli, "verify_source_lock", lambda root, release_lock: calls.update(verified=root))
    monkeypatch.setattr(
        cli,
        "export_build_context",
        lambda root, release_lock, destination, additional_paths: calls.update(
            exported=(root, release_lock, destination, additional_paths)
        ),
    )

    with cli.executor_source(
        tmp_path,
        "examples/profile.fmu",
        external_fmu=external_fmu,
        use_local_source=False,
    ) as (source_root, actual_lock, actual_provenance):
        assert source_root == calls["exported"][2]
        assert source_root.is_dir()
        assert actual_lock is lock
        assert actual_provenance == provenance

    assert calls["verified"] == tmp_path.resolve()
    assert calls["exported"][3] == expected_paths


def test_executor_source_uses_local_checkout_only_when_requested(monkeypatch, tmp_path):
    lock = load_source_lock()
    provenance = {"sourceCommit": "a" * 40, "sourceDirty": True, "sourceLockMatched": False}
    monkeypatch.setattr(cli, "load_source_lock", lambda: lock)
    monkeypatch.setattr(cli, "source_provenance", lambda root, release_lock: provenance)

    with cli.executor_source(
        tmp_path,
        "examples/profile.fmu",
        external_fmu=False,
        use_local_source=True,
    ) as (source_root, actual_lock, actual_provenance):
        assert source_root == tmp_path.resolve()
        assert actual_lock is lock
        assert actual_provenance == provenance


def test_capture_run_uses_network_isolated_container(monkeypatch, tmp_path):
    fmu = tmp_path / "plant.fmu"
    fmu.write_bytes(b"FMU")
    (tmp_path / "profile.json").write_text("{}", encoding="utf-8")
    if os.name == "posix":
        tmp_path.chmod(0o700)
        fmu.chmod(0o600)
        (tmp_path / "profile.json").chmod(0o600)
    expected = {"samples": [1]}
    calls = []

    def fake_command_output(*command, **kwargs):
        if os.name == "posix":
            assert stat.S_IMODE(tmp_path.stat().st_mode) & stat.S_IXOTH
            assert stat.S_IMODE(fmu.stat().st_mode) & stat.S_IROTH
            assert stat.S_IMODE((tmp_path / "profile.json").stat().st_mode) & stat.S_IROTH
        calls.append((command, kwargs))
        return json.dumps(expected)

    monkeypatch.setattr(cli, "command_output", fake_command_output)

    assert cli.capture_run("sha256:image", tmp_path, fmu.name, 2) == expected
    if os.name == "posix":
        assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
        assert stat.S_IMODE(fmu.stat().st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "profile.json").stat().st_mode) == 0o600
    command, kwargs = calls[0]
    assert "--network" in command and command[command.index("--network") + 1] == "none"
    assert "--pull" in command and command[command.index("--pull") + 1] == "never"
    assert kwargs["timeout"] == 95


def test_capture_run_restores_fixture_permissions_after_docker_failure(monkeypatch, tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX file modes are only enforced on Linux and macOS")
    fmu = tmp_path / "plant.fmu"
    fmu.write_bytes(b"FMU")
    (tmp_path / "profile.json").write_text("{}", encoding="utf-8")
    tmp_path.chmod(0o700)
    fmu.chmod(0o600)
    (tmp_path / "profile.json").chmod(0o600)

    def fail_command(*command, **kwargs):
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(cli, "command_output", fail_command)

    with pytest.raises(subprocess.CalledProcessError):
        cli.capture_run("sha256:image", tmp_path, fmu.name, 0)

    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    assert stat.S_IMODE(fmu.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "profile.json").stat().st_mode) == 0o600


def test_run_fixture_persists_capture_and_writes_report(monkeypatch, tmp_path, capsys):
    raw = tmp_path / "raw" / "run"
    report = tmp_path / "reports" / "run" / "report.html"
    monkeypatch.setattr(cli, "capture_run", lambda *args: {"samples": [1, 2]})
    monkeypatch.setattr(cli, "save_run", lambda *args, **kwargs: raw)
    monkeypatch.setattr(cli, "run_report", lambda data_root, run_dir: report)

    assert cli.run_fixture(tmp_path, {"imageId": "sha256:image"}, tmp_path, "plant.fmu", 0) == raw
    assert "2 samples" in capsys.readouterr().out


def test_command_output_captures_stdout():
    result = cli.command_output(sys.executable, "-c", "print('captured')")

    assert result == "captured"
