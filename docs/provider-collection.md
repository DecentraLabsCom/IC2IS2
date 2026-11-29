# Collecting network and plant observations

Run `python -m ic2is2 collect` on a provider host with access to the selected
feed. Each invocation reads one local source registration and writes one new
[observation JSONL file](observations.md). Collection can continue during
idle periods, maintenance, or a reservation.

## Try it with the supplied fixtures

From the IC2IS2 checkout, run these commands with unused output filenames.
The input files contain synthetic exported metadata and require only IC2IS2.

```powershell
python -m ic2is2 collect --config examples/network-monitoring/profinet-source.json --input examples/network-monitoring/profinet.tsv --output field-demo.jsonl
python -m ic2is2 collect --config examples/telegraf/snmp-source.json --input examples/telegraf/snmp.jsonl --output switch-demo.jsonl
python -m ic2is2 collect --config examples/telegraf/opcua-source.json --input examples/telegraf/opcua.jsonl --output tank-demo.jsonl
python -m ic2is2 verify-observations field-demo.jsonl
```

The field fixture contains two frames 1 ms apart and yields seven observations.
The switch sample yields nine counters or status values. The tank sample yields
a level of 37.5 mm with good quality. To replay saved observations with their
original identities and receipt times, read the output JSONL directly.
Importing producer metadata again creates a new epoch and receipt time.

## Register a provider feed

Copy the relevant registration into a provider-controlled directory. Assign
pseudonyms for the provider, producer, stream, subject and clock. Record the
equipment and control loop behind those pseudonyms, flow direction, expected
cadence by operating mode and clock uncertainty in the provider's local
instrumentation records. Give the collector account read access to its
registration and write access to its private evidence directory. The account
and source permissions establish who can supply evidence. IDs in input data or
in the registration alone cannot authenticate a remote publisher.

| Feed | Registration and measuring point | Evidence |
| --- | --- | --- |
| Cyclic PROFINET RT | Use `protocol=profinet-rt`, the two MAC addresses in the enrolled direction, and integer `frameId` at the mirror port or TAP. | Frame ID, cycle counter, data status and interarrival time. |
| Implicit EtherNet/IP I/O | Use `protocol=ethernet-ip-io`, the two MAC addresses and integer `connectionId` for one cyclic connection. Update the selection if the connection is re-established with a new ID. | Connection ID, protocol sequence and interarrival time. |
| SNMP interface | Bind one Telegraf metric and its feed tags to a measured link. Select the approved switch interface index and OIDs. | Cumulative octets, discards, errors, interface state, counter discontinuity time and agent uptime. |
| OPC UA process variable | Bind one Telegraf subscription metric and its feed tags to an asset and the engineering unit published for the node. | Scalar process value, source timestamp and reported quality. |

Choose `origin=infrastructure` for a physical capture link or switch, and
`physical` for a measured plant variable. Keep `synthetic` for fixtures.
Only configured measurement fields enter the evidence file. The provider keeps
MACs, exact node addresses, credentials and the local mapping with its tools.

## Acquire from a provider site

**TShark.** Install the Wireshark command-line tools on the observation host.
Give the capture account access to the approved mirror interface. Verify that
the selected direction and identifier uniquely identify the flow visible there.
The collector launches `dumpcap` with an Ethernet direction filter and pipes
frames directly to TShark for dissection. TShark selects the protocol fields.
IC2IS2 keeps the exported measurements. Use an explicitly authorized local PCAP
for the second command. Both commands require a registration prepared for that
source. [TShark manual](https://www.wireshark.org/docs/man-pages/tshark.html)

```sh
python -m ic2is2 collect --config /etc/ic2is2/field.json --interface mirror0 --output /var/lib/ic2is2/field-001.jsonl
python -m ic2is2 collect --config /etc/ic2is2/field.json --pcap /srv/commissioning/approved.pcapng --output /var/lib/ic2is2/import-001.jsonl
```

**Telegraf.** Start from the [SNMPv3](../examples/telegraf/snmp.conf) or
[OPC UA](../examples/telegraf/opcua.conf) configuration. Supply its environment
variables to the service account, use read-only access on the selected port or
node, and verify the OPC UA peer certificate and the variable's units. Set both
the local input configuration and registration to the same metric, tags and fields.
The templates emit one JSON metric per line. SNMP uses integer Unix nanoseconds.
OPC UA uses a UTC RFC 3339 timestamp with up to nine fractional digits so an
unavailable source time can be represented explicitly.
The collector can launch Telegraf with the trusted local configuration, or read
that same export from a file or standard input. [Telegraf CLI](https://docs.influxdata.com/telegraf/v1/commands/)
· [Telegraf JSON output](https://docs.influxdata.com/telegraf/v1/data_formats/output/json/)

```sh
python -m ic2is2 collect --config /etc/ic2is2/switch.json --telegraf-config /etc/ic2is2/snmp.conf --output /var/lib/ic2is2/switch-001.jsonl
python -m ic2is2 collect --config /etc/ic2is2/tank.json --telegraf-config /etc/ic2is2/opcua.conf --output /var/lib/ic2is2/tank-001.jsonl
```

## Storage, time and coverage

The output directory must exist. The default limit is 64 MiB per file.
Set `--max-bytes` for the approved collection interval. If the next input row
would exceed the limit, collection stops with an error and retains the preceding
complete rows. A malformed row also stops collection and reports its line number.
Valid rows outside the registration are skipped. On restart, use a new filename.
Each invocation opens its file exclusively, starts a fresh stream epoch and
assigns observation sequences independently of field-protocol counters.
Schedule file rotation, total retention and restart as part of the site deployment.

TShark timestamps refer to the capture point. A jump back on that clock marks
the frame uncertain and resets interval calculation. SNMP timestamps reflect the
Telegraf poll. OPC UA source time may be the last value change. Interpret
quality and the subscription's expected behavior before treating a period of
silence as a gap. A notification containing only a recognized quality code produces
an `opcua.statusCode` measurement with unknown source time. A bad value may repeat
the previous reading. Exclude it from nominal process data. Use switch uptime
and discontinuity counters before deriving rates across samples. `receivedAt`
records when IC2IS2 first read the metadata.
An offline import cannot recover the original delivery delay.

For the first physical acceptance run, record a nominal period outside a
reservation, idle behavior and a collector restart. Compare capture and switch
counters under the expected load, check visibility on both sides where possible
and retain the clock and mapping information alongside the output. This
increment supplies measurements for the planned baseline. Establishing
end-to-end loss, evaluating coverage during silence, and attributing a plant
deviation require further evidence. [Network monitoring and plant diagnostics](network_monitoring_and_plant_diagnostics.md)
