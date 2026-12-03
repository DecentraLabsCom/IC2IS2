"""Render a standalone inspection report for a replay result."""

from base64 import b64encode
from collections import defaultdict
from html import escape
from io import BytesIO
from math import nan

from matplotlib.figure import Figure

from .replay_timing import NS_PER_MS, NS_PER_SECOND, stamp
from .report import display_value, page, table


def tracking_plots(series: dict, uses: list[dict]) -> str:
    groups = defaultdict(list)
    for row in series["samples"]:
        if row["time"] is not None:
            basis, clock, ns = stamp(row["time"])
            groups[(basis, clock, row["source"]["epochId"])].append((ns, row))

    plots = []
    for (basis, clock, epoch), samples in groups.items():
        samples.sort(key=lambda item: item[0])
        first, last = samples[0][0], samples[-1][0]
        figure = Figure(figsize=(9, 3.2), layout="constrained")
        ax = figure.subplots()
        times, references, measurements = [], [], []
        prior = first
        for ns, row in samples:
            if ns - prior > series["maxGapMs"] * NS_PER_MS:
                times.append(nan)
                references.append(nan)
                measurements.append(nan)
            times.append((ns - first) / NS_PER_SECOND)
            references.append(row["reference"] if row["reference"] is not None else nan)
            measurements.append(row["measured"] if row["measured"] is not None else nan)
            prior = ns
        ax.step(times, references, where="post", label="Reference", marker=".")
        ax.plot(times, measurements, label="Measured", marker=".")
        marks = set()
        for use in uses:
            mark_basis, mark_clock, mark = stamp(use["time"])
            if (basis, clock) == (mark_basis, mark_clock) and first <= mark <= last:
                mark_key = use["flow"]
                label = f"{mark_key} consumer" if mark_key not in marks else None
                ax.axvline((mark - first) / NS_PER_SECOND, color="#666", ls=":", alpha=0.65, label=label)
                marks.add(mark_key)
        ax.set(xlabel="Seconds since first sample", ylabel=series["unit"])
        ax.legend(loc="best")
        buffer = BytesIO()
        figure.savefig(buffer, format="png", dpi=125)
        encoded = b64encode(buffer.getvalue()).decode("ascii")
        description = escape(f"{basis} clock {clock}, measurement epoch {epoch}")
        plots.append(f'<figure><img alt="{description}" src="data:image/png;base64,{encoded}">'
                     f"<figcaption>{description}</figcaption></figure>")
    return "".join(plots)


def render_replay(report: dict) -> str:
    result = [
        f"<p>Provider {escape(report['providerId'])}. "
        f"{report['observationCount']} observations, {report['duplicates']} duplicates.</p>",
        table(("Origin", "Observations"), sorted(report["origins"].items())),
    ]
    use_markers = []
    for name, flow in report["flows"].items():
        result.append(f"<h2>{escape(name)}</h2>")
        result.append(table(("Producer observations", "Unused", "Reuses", "Median ms", "P95 ms"), [(
            flow["producerCount"], flow["unusedProducerCount"], flow["reusedUses"],
            display_value(flow["medianMs"]), display_value(flow["p95Ms"]),
        )]))
        result.append(table(("Consumer", "Producer", "Status", "Age ms", "Deadline"), [
            (identity(row["consumer"]), identity(row["producer"]), row["status"],
             display_value(row["ageMs"]), row["deadline"] or "")
            for row in flow["uses"]
        ]))
        use_markers.extend(
            {"time": row["consumerTime"], "flow": name} for row in flow["uses"]
            if row["status"] in ("ok", "incomparableClock") and row["consumerTime"] is not None
            and row["producerTime"] is not None
        )
    for name, series in report["tracking"].items():
        result.append(f"<h2>{escape(name)}</h2>")
        result.append(table(("Valid samples", "Observed", "Gaps", "Median interval ms",
                             "RMSE", "IAE", "Integrated s"), [(
            series["validSamples"], series["observedSamples"], series["gapCount"],
            display_value(series["observedIntervalMedianMs"]),
            display_value(series["rmse"]), display_value(series["iae"]),
            display_value(series["validDurationS"]),
        )]))
        markers = [marker for marker in use_markers if marker["flow"] in series["eventFlows"]]
        result.append(tracking_plots(series, markers))
    return page(f"Replay · {report['profileId']}", "".join(result))


def identity(source: dict | None) -> str:
    if source is None:
        return ""
    return " / ".join(str(source[field]) for field in ("id", "streamId", "epochId", "sequence"))
