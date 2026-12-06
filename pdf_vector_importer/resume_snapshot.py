"""Bounded-memory storage and atomic publication of a completed-page checkpoint."""

import hashlib
import io
import json
import os
from pathlib import Path
import zlib

from .pdfcadcore.atomic_io import AtomicWriteError, _extended_path, _temporary_name


def _json_blocks(value, encoder):
    # The large members are lists of independent source-item records. Encode
    # one record at a time with CPython's JSON encoder and retain their order.
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        yield "{"
        for index, key in enumerate(sorted(value)):
            if index:
                yield ","
            yield encoder.encode(key)
            yield ":"
            yield from _json_blocks(value[key], encoder)
        yield "}"
    elif isinstance(value, (list, tuple)):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield encoder.encode(item)
        yield "]"
    else:
        yield encoder.encode(value)


class ResumeSnapshot(dict):
    """The live mapping is needed only during publication. Keep packed bytes for rollback."""

    def __init__(self, state):
        super().__init__(state)
        compressor = zlib.compressobj(level=1)
        stream = io.BytesIO()
        encoder = json.JSONEncoder(allow_nan=False, separators=(",", ":"), sort_keys=True)
        for block in _json_blocks(state, encoder):
            stream.write(compressor.compress(block.encode("utf-8")))
        stream.write(compressor.compress(b"\n"))
        stream.write(compressor.flush())
        self.packed = stream.getvalue()

    def _blocks(self):
        reader = zlib.decompressobj()
        for offset in range(0, len(self.packed), 8192):
            compressed = self.packed[offset:offset + 8192]
            while compressed:
                yield reader.decompress(compressed, 65536)
                compressed = reader.unconsumed_tail
        yield reader.flush()

    def publish(self, path):
        """Preserve the previous checkpoint until every replacement byte is verified."""
        _publish_blocks(path, self._blocks())

    @staticmethod
    def restore(packed):
        return json.loads(zlib.decompress(packed))


def _publish_blocks(path, blocks):
    target = _extended_path(Path(path))
    temporary = target.with_name(_temporary_name(target.name))
    expected = hashlib.sha256()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("xb") as stream:
            for block in blocks:
                stream.write(block)
                expected.update(block)
            stream.flush()
            os.fsync(stream.fileno())
        actual = hashlib.sha256()
        with temporary.open("rb") as stream:
            for block in iter(lambda: stream.read(65536), b""):
                actual.update(block)
        if actual.digest() != expected.digest():
            raise OSError("artifact byte verification failed")
        temporary.replace(target)
    except OSError as exc:
        raise AtomicWriteError(f"could not publish {path}: {exc}") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def write_import_report_json(report, path):
    """Publish the normal indented JSON without copying the entire source-item ledger."""
    from dataclasses import fields
    from .pdfcadcore.import_report import _require_finite_json_numbers

    payload = {field.name: getattr(report, field.name) for field in fields(report)}
    _require_finite_json_numbers(payload)
    encoder = json.JSONEncoder(indent=2, allow_nan=False)

    def blocks():
        buf = bytearray()
        for token in encoder.iterencode(payload):
            buf.extend(token.encode("utf-8"))
            if len(buf) >= 65536:
                yield buf
                buf = bytearray()
        buf.extend(b"\n")
        yield buf

    _publish_blocks(path, blocks())
