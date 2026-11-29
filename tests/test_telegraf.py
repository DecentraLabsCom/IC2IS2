import json
import tomllib
from pathlib import Path

import pytest

from ic2is2.telegraf import TelegrafAdapter

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "telegraf"


def config(mode):
    return json.loads((EXAMPLES / f"{mode}-source.json").read_bytes())


def metric(mode, **overrides):
    record = json.loads((EXAMPLES / f"{mode}.jsonl").read_bytes().splitlines()[0])
    return json.dumps({**record, **overrides}).encode()


def test_switch_projection_keeps_counter_precision_and_clock_without_private_labels():
    adapter = TelegrafAdapter(config("snmp"))
    samples = adapter.parse(metric(
        "snmp", tags={"feed": "port-a", "agent_host": "private"}, timestamp=1700000000123456789,
        fields={"if_in_discards": 7, "if_hc_in_octets": 2**60 + 1, "description": "private"},
    ))
    assert [(m.name, m.value, m.unit) for m in samples] == [
        ("interface.inOctets", 2**60 + 1, "By"), ("interface.inDiscards", 7, "packets"),
    ]
    assert all(m.source_at == "2023-11-14T22:13:20.123456789Z" for m in samples)
    assert all((m.subject_type, m.domain, m.quality) == ("link", "network", "good") for m in samples)
    assert all(m.clock_id == config("snmp")["clockId"] for m in samples)
    assert "private" not in repr(samples)


@pytest.mark.parametrize("override", [
    {"name": "another_metric"}, {"tags": {"feed": "port-b"}}, {"tags": {}},
    {"fields": {"unapproved": "private"}},
])
def test_only_registered_measurement_tags_and_fields_are_admitted(override):
    assert TelegrafAdapter(config("snmp")).parse(metric("snmp", **override)) == []


@pytest.mark.parametrize(("status", "expected"), [
    ("OK (0x0)", "good"), ("Uncertain (0x40900000)", "uncertain"),
    ("0x80040000", "bad"), (0x80000000, "bad"), ("unrecognized", "uncertain"),
    (None, "uncertain"), (True, "uncertain"),
])
def test_opcua_severity_and_missing_quality(status, expected):
    fields = {"level_mm": 4.25}
    if status is not None:
        fields["Quality"] = status
    [sample] = TelegrafAdapter(config("opcua")).parse(metric("opcua", fields=fields))
    assert (sample.subject_type, sample.domain, sample.unit, sample.quality) == (
        "asset", "process", "mm", expected,
    )


def test_opcua_status_without_a_value_preserves_code_without_claiming_sample_time():
    adapter = TelegrafAdapter(config("opcua"))
    [status] = adapter.parse(metric("opcua", fields={"Quality": "BadNoData (0x809B0000)"}))
    assert (status.name, status.value, status.unit, status.quality, status.source_at) == (
        "opcua.statusCode", 0x809B0000, "1", "bad", None,
    )
    assert adapter.parse(metric("opcua", fields={"private": 1, "Quality": "OK (0x0)"})) == []
    with pytest.raises(ValueError, match="status code"):
        adapter.parse(metric("opcua", fields={"Quality": "unknown"}))


@pytest.mark.parametrize(("timestamp", "source_at"), [
    ("2023-11-14T22:13:20.123456789Z", "2023-11-14T22:13:20.123456789Z"),
    ("0001-01-01T00:00:00Z", None), ("1601-01-01T00:00:00Z", None), (None, None),
])
def test_opcua_source_timestamp_precision_and_missing_clock(timestamp, source_at):
    [sample] = TelegrafAdapter(config("opcua")).parse(metric("opcua", timestamp=timestamp))
    assert sample.source_at == source_at


@pytest.mark.parametrize("bad", [1700000000, "2023-02-30T05:03:03Z", "2023-01-01"])
def test_opcua_refuses_ambiguous_or_invalid_timestamps(bad):
    with pytest.raises(ValueError):
        TelegrafAdapter(config("opcua")).parse(metric("opcua", timestamp=bad))


@pytest.mark.parametrize("line", [
    b'{"name":"x","name":"y"}', b'[]', b'{"metrics":[]}', b'\xff',
    b'{"name":"x","tags":3}', b'NaN',
])
def test_malformed_or_batch_input_is_rejected_without_echo(line):
    with pytest.raises(ValueError, match="Telegraf"):
        TelegrafAdapter(config("snmp")).parse(line)


@pytest.mark.parametrize("override", [
    {"fields": {"if_in_discards": True}}, {"fields": {"if_hc_in_octets": -1}},
    {"fields": {"if_in_discards": 1.25}}, {"fields": {"if_in_discards": "secret"}},
    {"timestamp": True}, {"timestamp": 1.6}, {"timestamp": 2**64},
])
def test_invalid_counter_or_timestamp_fails_without_exporting_bad_data(override):
    with pytest.raises(ValueError) as caught:
        TelegrafAdapter(config("snmp")).parse(metric("snmp", **override))
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("override", [
    {"mode": "typo"}, {"origin": "physical"}, {"tags": {}}, {"fields": {}}, {"tagfilter": {}},
    {"clockId": "private value"}, {"fields": {"x": {"name": "x", "unit": ""}}},
    {"fields": {"a": {"name": "v", "unit": "1"}, "b": {"name": "v", "unit": "mm"}}},
])
def test_invalid_registration_fails_at_startup(override):
    with pytest.raises(ValueError):
        TelegrafAdapter({**config("snmp"), **override})


@pytest.mark.parametrize("mode", ["snmp", "opcua"])
def test_example_export_registration_and_plugin_config_agree(mode):
    settings = config(mode)
    template = tomllib.loads((EXAMPLES / f"{mode}.conf").read_text(encoding="utf8"))
    [output] = template["outputs"]["file"]
    assert output["namepass"] == [settings["measurement"]]
    assert output["use_batch_format"] is False
    assert output["taginclude"] == list(settings["tags"])
    assert set(settings["fields"]) <= set(output["fieldinclude"])
    if mode == "opcua":
        assert output["json_timestamp_format"] == "2006-01-02T15:04:05.999999999Z07:00"
        assert "Quality" in output["fieldinclude"]
        assert template["inputs"]["opcua_listener"][0]["timestamp"] == "source"
    else:
        assert output["json_timestamp_units"] == "1ns"
        assert template["inputs"]["snmp"][0]["sec_level"] == "authPriv"
    adapter = TelegrafAdapter(settings)
    samples = [m for line in (EXAMPLES / f"{mode}.jsonl").read_bytes().splitlines()
               for m in adapter.parse(line)]
    assert {m.name for m in samples} == {binding["name"] for binding in settings["fields"].values()}
    assert {m.origin for m in samples} == {"synthetic"}
