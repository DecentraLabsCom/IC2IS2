"""Local acquisition of provider-scoped TShark and Telegraf metadata."""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import IO

from .collector import DEFAULT_MAX_BYTES, JsonlCollector
from .evidence import unique_object
from .telegraf import TelegrafAdapter
from .tshark import TsharkAdapter

MAX_INPUT_BYTES = 64 * 1024


def _stop(signum: int, frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


def add_collect_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, required=True, help="Local source registration JSON")
    parser.add_argument("--output", type=Path, required=True, help="New observation JSONL file")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Output byte limit")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--input", type=Path, help="Read exported metadata (default: standard input)")
    inputs.add_argument("--pcap", type=Path, help="Read a local authorized capture with TShark")
    inputs.add_argument("--interface", help="Run TShark on this provider-approved mirror or TAP")
    inputs.add_argument("--telegraf-config", type=Path, help="Run Telegraf with a local configuration")


@contextmanager
def _child(command: list[str], stdin: IO[bytes] | int) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE)
    try:
        yield process
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def _producer(command: list[str], capture: list[str] | None) -> Iterator[IO[bytes]]:
    # In live mode dumpcap writes frames into a binary pipe. Only TShark fields reach Python.
    with ExitStack() as stack:
        upstream = None
        stdin: IO[bytes] | int = subprocess.DEVNULL
        if capture is not None:
            upstream = stack.enter_context(_child(capture, subprocess.DEVNULL))
            assert upstream.stdout is not None
            stdin = upstream.stdout
        decoder = stack.enter_context(_child(command, stdin))
        if upstream is not None and upstream.stdout is not None:
            upstream.stdout.close()
        assert decoder.stdout is not None
        yield decoder.stdout
        status = decoder.wait()
        if status:
            raise RuntimeError(f"{command[0]} exited with status {status}")
        if upstream is not None:
            try:
                capture_status = upstream.wait(timeout=5)
            except subprocess.TimeoutExpired:
                raise RuntimeError("TShark ended while dumpcap was still capturing") from None
            if capture_status:
                raise RuntimeError(f"dumpcap exited with status {capture_status}")


def _load_config(path: Path) -> dict:
    with path.open("rb") as src:
        content = src.read(MAX_INPUT_BYTES + 1)
    if len(content) > MAX_INPUT_BYTES:
        raise ValueError("Source registration exceeds 64 KiB")
    try:
        config = json.loads(content.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise ValueError("Invalid UTF-8 source registration JSON") from None
    if not isinstance(config, dict) or not all(
        isinstance(config.get(key), str) for key in ("providerId", "sourceId", "adapter")
    ):
        raise ValueError("Source registration requires providerId, sourceId and adapter")
    return config


def collect(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    command = None
    capture = None
    adapter: TsharkAdapter | TelegrafAdapter
    if config["adapter"] == "tshark":
        if args.telegraf_config is not None:
            raise ValueError("--telegraf-config requires a Telegraf registration")
        adapter = TsharkAdapter(config)
        if args.interface is not None:
            capture = adapter.capture_command(args.interface)
            command = adapter.command(pcap="-")
        elif args.pcap is not None:
            command = adapter.command(pcap=str(args.pcap.resolve(strict=True)))
    elif config["adapter"] == "telegraf":
        if args.interface is not None or args.pcap is not None:
            raise ValueError("--interface and --pcap require a TShark registration")
        adapter = TelegrafAdapter(config)
        if args.telegraf_config is not None:
            command = ["telegraf", "--config", str(args.telegraf_config.resolve(strict=True))]
    else:
        raise ValueError("Expected adapter tshark or telegraf")

    count = ignored = 0
    with ExitStack() as stack:
        previous_handler = signal.signal(signal.SIGTERM, _stop)
        stack.callback(signal.signal, signal.SIGTERM, previous_handler)
        stream: IO[bytes] = stack.enter_context(args.input.open("rb")) if args.input else sys.stdin.buffer
        sink = stack.enter_context(JsonlCollector(
            args.output, config["providerId"], config["sourceId"], max_bytes=args.max_bytes
        ))
        if command is not None:
            stream = stack.enter_context(_producer(command, capture))
        for number, line in enumerate(iter(lambda: stream.readline(MAX_INPUT_BYTES + 1), b""), 1):
            received_at = datetime.now(UTC).isoformat()
            if len(line) > MAX_INPUT_BYTES:
                raise ValueError(f"Input line {number} exceeds 64 KiB")
            try:
                measurements = adapter.parse(line)
            except (ValueError, RecursionError):
                raise ValueError(f"Invalid {config['adapter']} metadata at line {number}") from None
            if measurements:
                count += sink.write_batch(measurements, received_at=received_at)
            else:
                ignored += 1
    print(f"{count} observations written, {ignored} input rows skipped")
    return 0
