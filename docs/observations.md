# Observation format 1.x

An observation is a measurement or an event about a provider's equipment or
infrastructure. The same [schema](../ic2is2/schemas/observation-v1.schema.json)
serves data collected during operation, imported logs, and replay. The schema
version belongs to this format and is independent of the package version and of
the FMU experiment manifest version.

| Field | Meaning |
| --- | --- |
| `providerId` and `subject` | Provider namespace and the asset, station, gateway, measured link, service, or provider under observation. |
| `source` | Configured producer ID, stream ID, stream epoch, and sequence. The key is `(providerId, source.id, source.streamId, source.epochId, source.sequence)`. A producer increases sequence in each stream epoch and changes the epoch when it resets that sequence. Replays preserve the key. |
| `origin` and `domain` | Provenance of the record and the area it describes. A provider FMU emits `simulated` process observations. A provider's network, access, or runtime feed usually emits `infrastructure` observations. A fixture can be labelled `synthetic`. Replay preserves the original origin. |
| `sourceTime` | The original UTC timestamp, model seconds, or monotonic nanoseconds, with the clock ID. Use a new clock ID when a model or monotonic clock resets. Monotonic nanoseconds use a decimal string to preserve their integer precision. Use `null` when the source has no timestamp. |
| `receivedAt` | UTC time at the first IC2IS2 collector. An import or replay preserves the original receipt time when recorded. If the first receipt is a historical import, mark the historical transport delay as unavailable in derived results. |
| `quality` | `good`, `uncertain`, or `bad` describes the reported quality of the observation. Stream health and expected cadence determine coverage during silence. |
| `data` | A named measurement with a finite number, boolean, or numeric vector and a unit, or a named event with an optional reason code. Use `1` for dimensionless values. Provider mappings define the signal units and event semantics. |
| `context` | Optional experiment `runId`, pseudonym `sessionRef`, or pseudonym `reservationRef`. These references are evidence for correlation and confer no permissions. Omit the object when there is no correlation to attach. |

Version 1.1.0 adds optional `data.reference` on an event. It contains the
producer observation's `source` object (`id`, `streamId`, `epochId` and
`sequence`) within the same provider. The event's own source and time describe
the receiving or consuming operation. This supports multiple uses of a single
sample and distinct receipt and application events. Version 1.0.0 records can
still be read and can serve as referenced observations. [Replay profiles](replay.md)

Here is a single illustrative record displayed over multiple lines.

```json
{
  "schemaVersion": "1.0.0",
  "providerId": "provider-example",
  "subject": {"type": "service", "id": "collector-a"},
  "source": {"id": "collector-a", "streamId": "health", "epochId": "boot-1", "sequence": 0},
  "origin": "synthetic",
  "domain": "runtime",
  "sourceTime": null,
  "receivedAt": "2026-11-28T12:00:00Z",
  "quality": "good",
  "data": {"kind": "event", "name": "collector.started"}
}
```

Use one object per line in a UTF-8 JSON Lines file. The Python reader limits
each line to 64 KiB including its line ending. To inspect a file locally, run
the verifier against the saved file.

```powershell
python -m ic2is2 verify-observations observations.jsonl
```

The verifier checks file encoding, JSON, schema, and calendar dates. Evidence
admission requires authenticated source registration. Offline replay uses
a configured profile to check clock comparability, link producer and consumer
events, and evaluate tracking over valid intervals. The observation format can coexist with the
existing experiment manifest and CSV artifacts.
