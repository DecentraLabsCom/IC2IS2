"""Render standalone scientific plots and reports from validated evidence."""

from __future__ import annotations

import tempfile
from html import escape
from pathlib import Path
from uuid import uuid4

from matplotlib.figure import Figure

from .analyzer import analyze
from .store import checksum_text, load_run, write_json, write_rows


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
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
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
    return "Sin medición" if value is None else f"{value:.6g}"


def phase_plot(path: Path, manifest: dict, samples: list[dict], probes: list[dict], residuals: list[dict]) -> None:
    figure = Figure(figsize=(8.8, 8.2), layout="constrained")
    response, command, residual, link = figure.subplots(4, 1)
    times = [0.0, *(row["model_time"] for row in samples)]
    command_times = [row["command_model_time"] for row in samples]
    initial = manifest["model"]["initialOutput"]
    response.plot(times, [initial, *(row["process_output"] for row in samples)], label="Salida de planta")
    response.plot(times, [initial, *(row["estimated_output"] for row in residuals)], "--", label="Predicción nominal")
    response.step(command_times, [row["feedback_output"] for row in samples], where="post", label="Salida que usa el PI")
    response.axhline(manifest["controller"]["reference"], color="#777777", linestyle=":", label="Referencia")
    response.set_ylabel("Salida (1)")
    response.legend(loc="best", fontsize="small")
    inputs = [row["control_input"] for row in samples]
    command.step(times, [*inputs, inputs[-1]], where="post")
    command.set_ylabel("Mando aplicado (1)")
    residual.plot(times, [0.0, *(row["residual"] for row in residuals)])
    residual.set_ylabel("Residuo (1)")
    residual.set_xlabel("Tiempo de modelo (s)")
    probe_start = probes[0]["monotonic_ns"]
    link.plot([(row["monotonic_ns"] - probe_start) / 1e9 for row in probes],
              [row["rtt_ms"] for row in probes], "o-")
    link.set_ylabel("RTT WebSocket (ms)")
    link.set_xlabel("Tiempo desde la primera sonda (s de reloj)")
    for axis in (response, command, residual, link):
        axis.grid(alpha=0.25)
    figure.savefig(path, dpi=144)


def run_report(data_root: Path, raw: Path) -> Path:
    manifest, samples, probes = load_run(raw)
    metrics, residuals = analyze(manifest, samples, probes)
    run_id = manifest["runId"]
    processed = data_root / "processed" / run_id
    report = data_root / "reports" / run_id
    processed.mkdir(parents=True, exist_ok=True)
    report.mkdir(parents=True, exist_ok=True)

    write_json(processed / "derived-metrics.json", metrics)
    write_rows(processed / "residuals.csv", list(residuals[0]), residuals)
    (processed / "checksums.txt").write_text(
        checksum_text(processed, ("derived-metrics.json", "residuals.csv")), encoding="utf-8", newline="\n"
    )

    profile = manifest["networkProfile"]
    metadata = [
        ("Ejecución", run_id),
        ("Procedencia", manifest["sourceKind"]),
        ("Estado", manifest["status"]),
        ("Perfil del PI", profile["name"]),
        ("Retardo configurado en tiempo de modelo (s)", display_value(profile["delayModelSeconds"])),
        ("Ancla de reserva", "No aplicable al fixture"),
        ("Muestras validadas", metrics["sampleCount"]),
        ("FMU SHA-256", manifest["model"]["fmuSha256"]),
        ("Revisión del Executor", manifest["executorBuild"]["sourceCommit"]),
        ("Versiones", ", ".join(f"{key} {value}" for key, value in manifest["softwareVersions"].items())),
    ]
    metric_rows = [
        (category, name, display_value(value))
        for category in ("control", "residual", "network")
        for name, value in metrics[category].items()
    ]
    content = f"""
{table(("Dato", "Valor"), metadata)}
<p>El retardo usa el reloj de la FMU. El RTT procede de sondas ping/pong sobre el WebSocket de loopback.
El tiempo de un avance incluye la llamada al Executor y el tiempo de cálculo.</p>
<img src="series.png" alt="Referencia, salida, mando aplicado, residuo y RTT medido">
<h2>Métricas</h2>{table(("Serie", "Métrica", "Valor"), metric_rows)}
<h2>Evidencia</h2>
<p><a href="../../raw/{run_id}/manifest.json">Manifiesto</a> ·
<a href="../../raw/{run_id}/control.csv">Control</a> ·
<a href="../../raw/{run_id}/network.csv">Sondas</a> ·
<a href="../../processed/{run_id}/derived-metrics.json">Métricas JSON</a> ·
<a href="../../processed/{run_id}/residuals.csv">Residuos</a></p>
<pre>{escape((raw / "checksums.txt").read_text(encoding="utf-8"))}</pre>
"""
    with tempfile.TemporaryDirectory(prefix=".render-", dir=report) as directory:
        staging = Path(directory)
        phase_plot(staging / "series.png", manifest, samples, probes, residuals)
        (staging / "report.html").write_text(page("Ejecución IC2IS2", content), encoding="utf-8")
        for name in ("series.png", "report.html"):
            (staging / name).replace(report / name)
    return report / "report.html"


def comparison_plot(path: Path, runs: list[tuple[dict, list[dict], list[dict]]]) -> None:
    figure = Figure(figsize=(8.8, 5.8), layout="constrained")
    response, age = figure.subplots(2, 1, sharex=True)
    for manifest, rows, _ in runs:
        label = manifest["networkProfile"]["name"]
        response.plot([0.0, *(row["model_time"] for row in rows)],
                      [manifest["model"]["initialOutput"], *(row["process_output"] for row in rows)], label=label)
        age.plot([row["command_model_time"] for row in rows],
                 [(row["command_model_time"] - row["feedback_model_time"]) * 1000 for row in rows],
                 label=label)
    response.axhline(runs[0][0]["controller"]["reference"], color="#777777", linestyle=":", label="Referencia")
    response.set_ylabel("Salida (1)")
    age.set_ylabel("Edad al usar la muestra (ms de modelo)")
    age.set_xlabel("Tiempo de modelo (s)")
    for axis in (response, age):
        axis.grid(alpha=0.25)
        axis.legend(loc="best", fontsize="small")
    figure.savefig(path, dpi=144)


def comparison_report(data_root: Path, nominal: Path, delayed: Path) -> Path:
    runs = [load_run(nominal), load_run(delayed)]
    before, after = (run[0] for run in runs)
    keys = ("experimentDefinition", "model", "controller", "executorBuild", "stepSizeS", "durationS")
    if any(before[key] != after[key] for key in keys):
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
        for key in names
        for value in [nominal_metrics[group][key]]
    ]
    content = f"""
<p>Experimento StateSpace con PI externo. La columna de retardo usa una memoria de
{after["networkProfile"]["delaySteps"]} muestras en el controlador. El pico de edad representa el tiempo
de modelo transcurrido desde que se calculó la muestra hasta que el PI la usó.</p>
{table(("Métrica", "Nominal", "Con retardo", "Diferencia"), rows)}
<img src="comparison.png" alt="Trayectorias de salida y edad simulada de la señal en el PI">
<p><a href="../{run_ids[0]}/report.html">Informe nominal</a> ·
<a href="../{run_ids[1]}/report.html">Informe con retardo</a> ·
<a href="comparison.json">Comparación JSON</a></p>
"""
    relative = Path(f"comparison-{uuid4()}")
    reports = data_root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".compare-", dir=reports) as directory:
        staging = Path(directory) / relative
        staging.mkdir()
        comparison_plot(staging / "comparison.png", runs)
        write_json(staging / "comparison.json", {
            "sourceKind": before["sourceKind"],
            "nominal": nominal_metrics,
            "delayed": delayed_metrics,
            "modeledFeedbackDelayS": after["networkProfile"]["delayModelSeconds"],
        })
        (staging / "report.html").write_text(page("IC2IS2 · nominal y retardo", content), encoding="utf-8")
        (staging / "checksums.txt").write_text(
            checksum_text(staging, ("report.html", "comparison.png", "comparison.json")),
            encoding="utf-8", newline="\n",
        )
        staging.rename(reports / relative)
    return reports / relative / "report.html"
