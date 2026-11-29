from dataclasses import asdict

import pytest

from ic2is2.tshark import TsharkAdapter

SRC = "02:00:00:00:00:01"
DST = "02:00:00:00:00:02"


def registration(**overrides):
    return {
        "adapter": "tshark", "providerId": "provider-a", "sourceId": "mirror",
        "streamId": "loop-a-in", "subjectId": "link-a", "clockId": "capture-a",
        "origin": "synthetic", "sourceMac": SRC, "destinationMac": DST,
        "protocol": "profinet-rt", "frameId": 32768, **overrides,
    }


def frame(time="1700000000.999999998", src=SRC, dst=DST, *fields):
    return ("\t".join((time, src, dst, *(fields or ("0x8000", "65535", "0x35")))) + "\r\n").encode()


def test_cycle_wrap_and_other_flows_do_not_distort_interarrival():
    adapter = TsharkAdapter(registration())
    first = adapter.parse(frame())
    assert [m.value for m in first] == [32768, 65535, 53]
    assert first[1].source_at == "2023-11-14T22:13:20.999999998Z"
    assert first[1].subject_type == "link" and first[1].domain == "network"
    assert first[1].origin == "synthetic" and first[1].stream_id == "loop-a-in"
    assert SRC not in str(asdict(first[0]))
    assert adapter.parse(frame("1700000000.999999999", DST, SRC)) == []
    assert adapter.parse(frame("1700000000.999999999", SRC, DST, "0x8001", "4", "0")) == []
    second = adapter.parse(frame("1700000001.000000001", SRC, DST, "32768", "0", "0x35"))
    assert [(m.name, m.value, m.unit) for m in second] == [
        ("profinet.frame_id", 32768, "1"), ("profinet.cycle_counter", 0, "1"),
        ("profinet.data_status", 53, "1"), ("network.interarrival", 3, "ns"),
    ]


def test_clock_reversal_marks_row_uncertain_without_negative_interval():
    adapter = TsharkAdapter(registration())
    adapter.parse(frame())
    regressed = adapter.parse(frame("1700000000.9"))
    assert {m.quality for m in regressed} == {"uncertain"}
    assert not any(m.name == "network.interarrival" for m in regressed)


def test_connected_io_uses_encapsulation_sequence_and_scoped_fields():
    config = registration(protocol="ethernet-ip-io", connectionId=305419896)
    del config["frameId"]
    adapter = TsharkAdapter(config)
    row = frame("1700000000", SRC.upper(), DST, "0x12345678", "4294967295")
    records = adapter.parse(row)
    assert [(r.name, r.value) for r in records] == [
        ("enip.connection_id", 305419896), ("enip.sequence", 4294967295),
    ]
    command = adapter.command(pcap="authorized capture.pcapng")
    assert command[command.index("-r") + 1] == "authorized capture.pcapng"
    assert command[-4:] == ["-e", "enip.cpf.sai.connid", "-e", "enip.cpf.sai.seq"]
    assert "-i" not in command and "-w" not in command


def test_live_capture_has_local_selectors_and_explicit_field_list():
    adapter = TsharkAdapter(registration())
    assert adapter.capture_command("Mirror 1") == [
        "dumpcap", "-q", "-i", "Mirror 1", "-f", f"ether src {SRC} and ether dst {DST}", "-w", "-",
    ]
    command = adapter.command(pcap="-")
    assert command[command.index("-r") + 1] == "-"
    assert "pn_rt.frame_id == 32768" in command[command.index("-Y") + 1]
    fields = [command[i + 1] for i, arg in enumerate(command) if arg == "-e"]
    assert fields == ["frame.time_epoch", "eth.src", "eth.dst", "pn_rt.frame_id",
                      "pn_rt.cycle_counter", "pn_rt.ds"]


def test_no_implicit_capture_interface_or_input_file():
    adapter = TsharkAdapter(registration())
    with pytest.raises(ValueError):
        adapter.command(pcap="")
    with pytest.raises(ValueError):
        adapter.capture_command("")


@pytest.mark.parametrize("updates", [
    {"protocol": "raw"}, {"sourceMac": "redact-me"}, {"frameId": True}, {"frameId": -1},
    {"frameId": 65536}, {"origin": "physical"}, {"extraField": "raw"},
    {"clockId": ""}, {"connectionId": 5},
])
def test_rejects_invalid_enrollment_before_capture(updates):
    with pytest.raises(ValueError) as error:
        TsharkAdapter(registration(**updates))
    assert "redact-me" not in str(error.value)


@pytest.mark.parametrize("row", [
    b"secret", b"\xff", frame("nan"), frame("1700000000.0000000001"),
    frame("1700000000", SRC, DST, "32768", "-1", "4"),
    frame("1700000000", SRC, DST, "32768", "1,2", "4"),
    frame("1700000000", SRC, DST, "32768", "5", "0x100"),
    frame("1700000000", SRC, DST, "32768", "1", ""),
])
def test_malformed_or_ambiguous_input_is_redacted_and_does_not_update_cadence(row):
    adapter = TsharkAdapter(registration())
    with pytest.raises(ValueError) as error:
        adapter.parse(row)
    assert "secret" not in str(error.value) and SRC not in str(error.value)
    assert len(adapter.parse(frame())) == 3
