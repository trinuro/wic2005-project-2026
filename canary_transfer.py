"""Small deterministic UDP import probe for an already-running Teras network."""

import argparse
import hashlib
import json
import select
import socket
import subprocess
import sys
import time
from pathlib import Path


class TransferError(RuntimeError):
    pass


def receive(port, count, timeout):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", port))
    sock.settimeout(timeout)
    chunks = {}
    print("READY", flush=True)
    while len(chunks) < count:
        data, sender = sock.recvfrom(2048)
        if len(data) < 4:
            continue
        index = int.from_bytes(data[:4], "big")
        if index >= count:
            continue
        chunks[index] = data[4:]
        sock.sendto(b"ACK:" + data[:4], sender)
    payload = b"".join(chunks[index] for index in range(count))
    print(json.dumps({"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(), "chunks": count}), flush=True)


def send(address, port, count, size, interval, *, verbose=False):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.3)
    for index in range(count):
        chunk = index.to_bytes(4, "big") + hashlib.sha256(f"teras-import:{index}".encode()).digest()[:size]
        for attempt in range(3):
            sock.sendto(chunk, (address, port))
            try:
                ack, _ = sock.recvfrom(128)
            except socket.timeout:
                if attempt == 2:
                    raise TransferError(f"No acknowledgement for import chunk {index}")
                continue
            if ack == b"ACK:" + index.to_bytes(4, "big"):
                if verbose:
                    print(f"chunk {index + 1:02d}/{count:02d}: sent {size} bytes, ACK received", flush=True)
                break
        else:
            raise TransferError(f"Invalid acknowledgement for import chunk {index}")
        if interval:
            time.sleep(interval)


def transfer(client, source, target, address, *, port=19001, count=16, size=32, interval=0.05, verbose=False):
    source_pid = client.containers.get(source).attrs["State"]["Pid"]
    target_pid = client.containers.get(target).attrs["State"]["Pid"]
    if not source_pid or not target_pid:
        raise TransferError("Both import hosts must be running")
    if count < 1 or not 1 <= size <= 32 or interval < 0:
        raise TransferError("Count must be positive, chunk size must be 1-32 bytes, and interval must not be negative")
    script = str(Path(__file__).resolve())

    def command(pid, *args):
        return ["nsenter", "-t", str(pid), "-n", sys.executable, script, *map(str, args)]

    if verbose:
        print(f"UDP import: {source} -> {target} ({address}:{port}); "
              f"{count} chunks x {size} bytes, interval={interval}s", flush=True)
    receiver = subprocess.Popen(
        command(target_pid, "receive", port, count, 8),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        if not select.select([receiver.stdout], [], [], 3)[0] or receiver.stdout.readline().strip() != "READY":
            raise TransferError("Import receiver did not become ready")
        if verbose:
            print(f"Receiver ready: {target}", flush=True)
        send_args = (address, port, count, size, interval)
        if verbose:
            send_args = ("--verbose", *send_args)
        sender = subprocess.run(
            command(source_pid, "send", *send_args),
            capture_output=True, text=True, timeout=10,
        )
        if sender.returncode:
            raise TransferError(sender.stderr.strip() or sender.stdout.strip())
        if verbose:
            print(sender.stdout, end="", flush=True)
        output, errors = receiver.communicate(timeout=10)
        if receiver.returncode:
            raise TransferError(errors.strip() or output.strip())
        result = json.loads(output)
        expected = b"".join(hashlib.sha256(f"teras-import:{index}".encode()).digest()[:size] for index in range(count))
        if result != {"bytes": len(expected), "sha256": hashlib.sha256(expected).hexdigest(), "chunks": count}:
            raise TransferError(f"Import checksum mismatch: {result}")
        if verbose:
            print(f"Verified: {count}/{count} chunks, {len(expected)} bytes, SHA-256={result['sha256']}", flush=True)
        return result
    finally:
        if receiver.poll() is None:
            receiver.terminate()
            receiver.wait(timeout=3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("receive", "send"))
    parser.add_argument("values", nargs="+")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    if args.mode == "receive":
        receive(int(args.values[0]), int(args.values[1]), int(args.values[2]))
    else:
        send(args.values[0], int(args.values[1]), int(args.values[2]), int(args.values[3]), float(args.values[4]),
             verbose=args.verbose)
