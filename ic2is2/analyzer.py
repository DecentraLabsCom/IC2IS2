"""Compute control, prediction and communication metrics from captured samples."""

from __future__ import annotations

import math
from statistics import fmean, median, pstdev

from . import __version__


def integrate(times: list[float], values: list[float]) -> float:
    return math.fsum(
        (right_t - left_t) * (left_v + right_v) / 2
        for left_t, right_t, left_v, right_v in zip(times, times[1:], values, values[1:])
    )


def analyze(manifest: dict, samples: list[dict], probes: list[dict]) -> tuple[dict, list[dict]]:
    plant = manifest["model"]
    a = plant["a"]
    b = plant["b"]
    prediction = plant["initialOutput"]
    residual_rows = []
    for row in samples:
        step = row["model_time"] - row["command_model_time"]
        # Exact discrete update of the nominal model under zero-order hold.
        prediction = math.exp(a * step) * prediction + (b / a) * math.expm1(a * step) * row["control_input"]
        residual_rows.append({
            "sequence": row["sequence"],
            "model_time": row["model_time"],
            "estimated_output": prediction,
            "residual": row["process_output"] - prediction,
        })

    times = [0.0, *(row["model_time"] for row in samples)]
    errors = [
        manifest["controller"]["reference"] - plant["initialOutput"],
        *(row["reference"] - row["process_output"] for row in samples),
    ]
    residuals = [row["residual"] for row in residual_rows]
    ages = [(row["command_model_time"] - row["feedback_model_time"]) * 1000 for row in samples]
    rtts = sorted(row["rtt_ms"] for row in probes)
    request_ms = [(row["received_monotonic_ns"] - row["sent_monotonic_ns"]) / 1e6 for row in samples]

    metrics = {
        "runId": manifest["runId"],
        "analyzerVersion": __version__,
        "sampleCount": len(samples),
        "control": {
            "final_output": samples[-1]["process_output"],
            "final_signed_error": errors[-1],
            "peak_absolute_error": max(map(abs, errors)),
            "iae": integrate(times, [abs(error) for error in errors]),
            "ise": integrate(times, [error**2 for error in errors]),
            "itae": integrate(times, [time_s * abs(error) for time_s, error in zip(times, errors, strict=True)]),
        },
        "residual": {
            "mean": fmean(residuals),
            "stddev": pstdev(residuals),
            "rmse": math.sqrt(fmean(value**2 for value in residuals)),
            "max_abs": max(map(abs, residuals)),
            "energy": integrate(times, [0.0, *(value**2 for value in residuals)]),
        },
        "network": {
            "probe_count": len(rtts),
            "rtt_median_ms": median(rtts),
            "rtt_p95_ms": rtts[math.ceil(0.95 * len(rtts)) - 1],
            "advance_exchange_median_ms": median(request_ms),
            "executor_compute_median_ms": median(row["executor_compute_ms"] for row in samples),
            "feedback_age_model_ms_mean_at_control_tick": fmean(ages),
            "feedback_age_model_ms_max": max(ages),
            "one_way_delay_ms": None,
            "packet_loss_percent": None,
        },
    }
    return metrics, residual_rows
