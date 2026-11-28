"""Render standalone scientific plots and reports from validated evidence."""

from __future__ import annotations

import tempfile
from html import escape
from pathlib import Path
from uuid import uuid4

from matplotlib.figure import Figure

from .analyzer import analyze
from .store import checksum_text, experiment_config, load_run, write_json, write_rows

CSS = """
body { font-family: system-ui, sans-serif; max-width: 960px; padding: 24px; margin: auto; color: #172336; }
table { border-collapse: collapse; margin-bottom: 24px; }
th, td { padding: 6px 12px; border-bottom: 1px solid #d8e0e8; text-align: left; }
img { max-width: 100%; height: auto; }
pre { overflow: auto; background: #f3f6f9; padding: 12px; }
"""


def page(title: str, content: str) -> str:
    title = escape(title)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title><style>{CSS}</style></head>
<body><h1>{title}</h1>{content}</body></html>
"""


def table(headers: tuple[str, ...], rows: list[tuple]) -> str:
    headings = "".join(f"<th>{escape(value)}</th>" for value in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table>"


def display_value(value: float | None) -> str:
    return "Unavailable" if value is None else f"{value:.6g}"


def phase_plot(path: Path, manifest: dict, samples: list[dict], probes: list[dict], residuals: list[dict]) -> None:
    experiment = experiment_config(manifest)
    input_unit = experiment["signals"]["input"]["unit"]
    output_unit = experiment["signals"]["output"]["unit"]
    figure = Figure(figsize=(8.8, 8.2 if residuals else 6.4), layout="constrained")
    axes = figure.subplots(4 if residuals else 3, 1)
    response, command = axes[:2]
    link = axes[-1]
    times = [0.0, *(row["model_time"] for row in samples)]
    command_times = [row["command_model_time"] for row in samples]
    initial = manifest["model"]["initialOutput"]
    response.plot(times, [initial, *(row["process_output"] for row in samples)], label="Plant output")
    if residuals:
        response.plot(times, [initial, *(row["estimated_output"] for row in residuals)], "--", label="Prediction")
    response.step(command_times, [row["feedback_output"] for row in samples], where="post", label="Feedback used")
    response.axhline(experiment["controller"]["reference"], color="#777777", linestyle=":", label="Setpoint")
    response.set_ylabel(f"Output ({output_unit})")
    response.legend(loc="best", fontsize="small")
    inputs = [row["control_input"] for row in samples]
    command.step(times, [*inputs, inputs[-1]], where="post")
    command.set_ylabel(f"Applied input ({input_unit})")
    if residuals:
        axes[2].plot(times, [0.0, *(row["residual"] for row in residuals)])
        axes[2].set_ylabel(f"Residual ({output_unit})")
    axes[-2].set_xlabel("Model time (s)")
    probe_start = probes[0]["monotonic_ns"]
    link.plot([(row["monotonic_ns"] - probe_start) / 1e9 for row in probes],
              [row["rtt_ms"] for row in probes], "o-")
    link.set_ylabel("WebSocket RTT (ms)")
    link.set_xlabel("Elapsed time since first probe (s)")
    for axis in axes:
        axis.grid(alpha=0.25)
    figure.savefig(path, dpi=144)


def run_report(data_root: Path, raw: Path) -> Path:
    manifest, samples, probes = load_run(raw)
    experiment = experiment_config(manifest)
    metrics, residuals = analyze(manifest, samples, probes)
    run_id = manifest["runId"]
    processed = data_root / "processed" / run_id
    report = data_root / "reports" / run_id
    processed.mkdir(parents=True, exist_ok=True)
    report.mkdir(parents=True, exist_ok=True)

    write_json(processed / "derived-metrics.json", metrics)
    processed_files = ("derived-metrics.json",)
    residual_link = ""
    if residuals:
        write_rows(processed / "residuals.csv", list(residuals[0]), residuals)
        processed_files += ("residuals.csv",)
        residual_link = f' · <a href="../../processed/{run_id}/residuals.csv">Residuals</a>'
    (processed / "checksums.txt").write_text(
        checksum_text(processed, processed_files), encoding="utf-8", newline="\n"
    )

    profile = manifest["networkProfile"]
    metadata = [
        ("Run", run_id),
        ("Experiment", experiment["id"]),
        ("FMU", manifest["model"].get("fmuFile") or "Provider-managed FMU"),
        ("FMI version", manifest["model"]["fmiVersion"]),
        ("FMI interface", manifest["model"]["executionInterface"]),
        ("Input", f"{experiment['signals']['input']['variable']} ({experiment['signals']['input']['unit']})"),
        ("Output", f"{experiment['signals']['output']['variable']} ({experiment['signals']['output']['unit']})"),
        ("Provenance", manifest["sourceKind"]),
        ("Status", manifest["status"]),
        ("Feedback profile", profile["name"]),
        ("Configured feedback delay (model seconds)", display_value(profile["delayModelSeconds"])),
        ("Predictor", experiment["predictor"]["kind"] if experiment["predictor"] else "Unavailable"),
        ("Validated samples", metrics["sampleCount"]),
        (
            "FMU SHA-256",
            manifest["model"].get("fmuSha256") or "Not exposed by the Gateway",
        ),
        (
            "Executor revision",
            manifest["executorBuild"].get("sourceCommit")
            or manifest["executorBuild"].get("reportedRevision")
            or "Not exposed by the provider",
        ),
        (
            "Versions",
            ", ".join(
                f"{key} {value if value is not None else 'not reported'}"
                for key, value in manifest["softwareVersions"].items()
            ),
        ),
    ]
    executor_build = manifest["executorBuild"]
    if "releaseLock" in executor_build:
        release_lock = executor_build["releaseLock"]
        metadata.extend(
            [
                ("FMU-Executor release", release_lock["version"]),
                ("Release lock commit", release_lock["commit"]),
                ("Source lock matched", str(executor_build["sourceLockMatched"]).lower()),
                ("Executor source dirty", str(executor_build["sourceDirty"]).lower()),
                ("Custom fixture image ID", executor_build["imageId"]),
                ("Pinned OCI image", release_lock["containerImage"]["reference"]),
            ]
        )
    if manifest["sessionAnchor"] is not None:
        metadata.append(
            (
                "Observed Gateway session ID SHA-256",
                manifest["sessionAnchor"]["gatewaySessionIdSha256"],
            )
        )
    metric_rows = [
        (category, name, display_value(value))
        for category in ("control", "residual", "network")
        for name, value in (metrics[category] or {}).items()
    ]
    content = f"""
{table(("Field", "Value"), metadata)}
<p>The feedback delay uses model time. RTT comes from WebSocket ping/pong probes over
{escape(manifest['networkMeasurement']['linkId'])}.
The elapsed advance time includes the request, computation, and response.</p>
<img src="series.png" alt="Setpoint, output, applied input, and measured RTT">
<h2>Metrics</h2>{table(("Category", "Metric", "Value"), metric_rows)}
<h2>Evidence</h2>
<p><a href="../../raw/{run_id}/manifest.json">Manifest</a> ·
<a href="../../raw/{run_id}/control.csv">Control</a> ·
<a href="../../raw/{run_id}/network.csv">Probes</a> ·
<a href="../../processed/{run_id}/derived-metrics.json">JSON metrics</a>{residual_link}</p>
<pre>{escape((raw / "checksums.txt").read_text(encoding="utf-8"))}</pre>
"""
    with tempfile.TemporaryDirectory(prefix=".render-", dir=report) as directory:
        staging = Path(directory)
        phase_plot(staging / "series.png", manifest, samples, probes, residuals)
        (staging / "report.html").write_text(page(f"IC2IS2 · {experiment['title']}", content), encoding="utf-8")
        for name in ("series.png", "report.html"):
            (staging / name).replace(report / name)
    return report / "report.html"


def comparison_plot(path: Path, runs: list[tuple[dict, list[dict], list[dict]]]) -> None:
    experiment = experiment_config(runs[0][0])
    figure = Figure(figsize=(8.8, 5.8), layout="constrained")
    response, age = figure.subplots(2, 1, sharex=True)
    for manifest, rows, _ in runs:
        label = manifest["networkProfile"]["name"]
        response.plot([0.0, *(row["model_time"] for row in rows)],
                      [manifest["model"]["initialOutput"], *(row["process_output"] for row in rows)], label=label)
        age.step([row["command_model_time"] for row in rows],
                 [(row["command_model_time"] - row["feedback_model_time"]) * 1000 for row in rows],
                 where="post", label=label)
    response.axhline(experiment["controller"]["reference"], color="#777777", linestyle=":", label="Setpoint")
    response.set_ylabel(f"Output ({experiment['signals']['output']['unit']})")
    age.set_ylabel("Feedback age (model ms)")
    age.set_xlabel("Model time (s)")
    for axis in (response, age):
        axis.grid(alpha=0.25)
        axis.legend(loc="best", fontsize="small")
    figure.savefig(path, dpi=144)


def comparison_report(data_root: Path, nominal: Path, delayed: Path) -> Path:
    runs = [load_run(nominal), load_run(delayed)]
    before, after = (run[0] for run in runs)
    experiment = experiment_config(before)
    if experiment != experiment_config(after) or any(
        before[key] != after[key] for key in ("model", "executorBuild")
    ):
        raise ValueError("Comparison requires the same model, controller and Executor build")
    if before["networkProfile"]["delaySteps"] != 0 or after["networkProfile"]["delaySteps"] == 0:
        raise ValueError("Expected one nominal and one delayed run")
    nominal_metrics, delayed_metrics = [analyze(*run)[0] for run in runs]
    run_ids = [before["runId"], after["runId"]]
    rows = [
        (key, display_value(value), display_value(delayed_metrics[group][key]),
         display_value(delayed_metrics[group][key] - value))
        for group, names in (
            ("control", ("final_output", "final_signed_error", "iae", "ise", "itae")),
            ("residual", ("rmse",)),
            ("network", ("rtt_median_ms", "feedback_age_model_ms_max")),
        )
        if nominal_metrics[group] is not None
        for key in names
        for value in [nominal_metrics[group][key]]
    ]
    content = f"""
<p>The delayed run holds feedback for {after["networkProfile"]["delaySteps"]} model steps.
Feedback age measures model time from sampling the plant output to using it in the controller.</p>
{table(("Metric", "Nominal", "Delayed", "Difference"), rows)}
<img src="comparison.png" alt="Output trajectories and feedback age">
<p><a href="../{run_ids[0]}/report.html">Nominal report</a> ·
<a href="../{run_ids[1]}/report.html">Delayed report</a> ·
<a href="comparison.json">JSON comparison</a></p>
"""
    relative = Path(f"comparison-{uuid4()}")
    reports = data_root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".compare-", dir=reports) as directory:
        staging = Path(directory) / relative
        staging.mkdir()
        comparison_plot(staging / "comparison.png", runs)
        write_json(staging / "comparison.json", {
            "experimentId": experiment["id"],
            "executionInterface": before["model"]["executionInterface"],
            "outputUnit": experiment["signals"]["output"]["unit"],
            "sourceKind": before["sourceKind"],
            "nominal": nominal_metrics,
            "delayed": delayed_metrics,
            "modeledFeedbackDelayS": after["networkProfile"]["delayModelSeconds"],
        })
        (staging / "report.html").write_text(
            page(f"IC2IS2 · {experiment['title']} comparison", content), encoding="utf-8"
        )
        (staging / "checksums.txt").write_text(
            checksum_text(staging, ("report.html", "comparison.png", "comparison.json")),
            encoding="utf-8", newline="\n",
        )
        staging.rename(reports / relative)
    return reports / relative / "report.html"
