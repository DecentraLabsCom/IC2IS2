# Offline replay of provider observations

Replay reads one or more closed observation JSONL files. A profile identifies
the signals and producer/consumer relationships for the bank. The same
processor handles local control, supervisory commands, video and distributed
I/O. It emits JSON with source records, measured durations, tracking indicators
and SHA-256 digests of the profile and input bytes. An optional standalone HTML
report shows tracking curves and consumer events recorded on the same clock.

## Run the synthetic examples

Run these commands from the IC2IS2 checkout with the Python package installed.
Use unused report filenames.

```powershell
python -m ic2is2 replay --profile examples/replay/drone.profile.json --html drone.html examples/replay/drone.jsonl
python -m ic2is2 replay --profile examples/replay/plc.profile.json --html plc.html examples/replay/plc.jsonl
```

In the `drone` example, a two-axis gimbal holds the drone. The board accepts a command 12 ms after emission
and first uses it at 20 ms. Vision uses a frame twice, at ages of 18 and 41 ms.
An app telemetry gap occurs while the local attitude record has no gap.
In the PLC example, the task uses the same pressure sample at 11 and 25 ms.
The actuator applies a PLC output aged 13 ms. All times, deadlines and clock
calibrations in these examples are synthetic.

Pass `--run-id <UUID>` to select explicitly tagged observations. With no
selection, the supplied files form one window for the configured provider and
may include at most one tagged run. Untagged observations can be included in
that window. Pick files containing the relevant interval. A reference to an
emission outside the chosen interval or explicitly selected run appears as
`missingProducer`. Identical copies of a record count once. Conflicting
records with the same identity stop analysis.

## Configure a bank

The [profile schema](../ic2is2/schemas/replay-profile.schema.json) validates
configuration. Each signal selector uses `sourceId`, `streamId`, `name`
and an optional `subjectId` within the configured provider.

- A `flows` entry selects a producer and a consumer. The consumer publishes
  an observation event with `data.reference` pointing to the exact producer
  record. Give separate selectors to emission, acceptance, and use when those
  are separate events. For age of information at a control tick, the producer
  is the original sample, and the consumer is the event for the tick that
  actually used it. For delivery or actuation delay, select the matching
  timestamps at the two points of interest.
- A `tracking` entry selects the measured signal, the effective reference and
  optionally the applied input. Record the three scalar values with the same
  controller snapshot timestamp and clock. Reference and measurement must use
  the configured unit. The input retains its own unit. Missing, ambiguous or
  bad observations leave missing values. Reported sample coverage uses the
  observed measurement records as its denominator. RMSE uses valid pairs. IAE
  uses trapezoids of absolute error across adjacent valid pairs in the same
  measurement epoch and clock. Intervals above `maxGapMs` are counted as gaps
  and excluded. The median observed spacing describes the logged cadence.
  An IAE requires at least one valid interval. An optional
  `eventFlows` list names the flows whose consumer times should be annotated
  in the chart when they use its native clock.
- Native clock comparisons require the same time basis and clock ID. Use a
  fresh monotonic clock ID on reboot or reset. To compare different clocks,
  add a `clocks` entry for each clock ID with its `basis`, signed
  `offsetNs` to a common timeline, and `uncertaintyNs` valid for the
  window. Include residual drift in that bound. The processor adds the two
  bounds and reports deadline classification as uncertain if the resulting
  interval spans the deadline. The profile's clock calibration comes from the
  lab. Missing time or incomparable clocks leave the duration unavailable.
  Tracking joins use the snapshot's native time and clock, since clock
  alignment alone supplies no evidence that two samples were taken in the
  same cycle.

Flow counts describe the selected observations. An unused producer record
may be a frame superseded before use, a command that was never applied, or a
missing consumer record. Establish loss and expected coverage with receiver and
source evidence before interpreting that count as network loss.

## Connect a new source

Export or normalize the native log to the [observation contract](observations.md).
An adapter can append fully formed observations with
`JsonlCollector.write_observations`. Assign one collector writer per
registered producer. Preserve native clock and epoch plus the identities
used by any matching consumer. Convert native sample/command IDs to observation
keys with a consistent rule across both exporters. A capture clock reset gets
a new clock ID and a sequence reset gets a new epoch.

Record receipt at the first collector, even when it is a later import.
Historical transport or use times come from native records. If the equipment
publishes only a value and receipt time, leave historical use duration
unavailable. The existing `collect` transport adapters can still provide
switch and field-network context for the same provider window.
