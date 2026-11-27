import json

import pytest

from ic2is2.profiles import load_profile, profile_names, resolve_fmu


def test_all_bundled_profiles_load_and_validate():
    names = profile_names()

    assert names == [
        "feedthrough",
        "mass-spring-me",
        "qfmu",
        "qfmu-me",
        "smart-warehouse",
        "statespace",
        "statespace-me",
        "water-tank",
    ]
    assert all(load_profile(name)["signals"] for name in names)


def test_load_profile_from_json_file(tmp_path):
    profile = load_profile("statespace")
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps(profile), encoding="utf-8")

    assert load_profile(str(path)) == profile


@pytest.mark.parametrize("contents", ["not json", "{}"])
def test_load_profile_rejects_invalid_file_contents(tmp_path, contents):
    path = tmp_path / "invalid.json"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises((json.JSONDecodeError, ValueError)):
        load_profile(str(path))


def test_load_profile_rejects_unknown_name(tmp_path):
    with pytest.raises(ValueError, match="Unknown profile"):
        load_profile(str(tmp_path / "missing.json"))


def test_resolve_fmu_from_executor_checkout(tmp_path):
    profile = {"fmuPath": "examples/models/plant.fmu"}
    fmu = tmp_path / profile["fmuPath"]
    fmu.parent.mkdir(parents=True)
    fmu.write_bytes(b"FMU")

    assert resolve_fmu(profile, tmp_path) == fmu.resolve()


def test_resolve_fmu_rejects_path_traversal(tmp_path):
    outside = tmp_path.parent / "outside.fmu"
    outside.write_bytes(b"FMU")

    with pytest.raises(ValueError, match="must stay inside"):
        resolve_fmu({"fmuPath": "../outside.fmu"}, tmp_path)


def test_resolve_fmu_accepts_explicit_external_override(tmp_path):
    outside = tmp_path / "external" / "plant.fmu"
    outside.parent.mkdir()
    outside.write_bytes(b"FMU")

    assert resolve_fmu({"fmuPath": "unused.fmu"}, tmp_path / "executor", outside) == outside.resolve()


@pytest.mark.parametrize("filename", ["plant.txt", "missing.fmu"])
def test_resolve_fmu_requires_an_existing_fmu(tmp_path, filename):
    path = tmp_path / filename
    if filename.endswith(".txt"):
        path.write_text("not an FMU", encoding="utf-8")

    with pytest.raises(ValueError, match="Expected an FMU file"):
        resolve_fmu({"fmuPath": filename}, tmp_path)
