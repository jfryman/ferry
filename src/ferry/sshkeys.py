"""SSH key types for ferry's throwaway job keys: one registry, chosen by configuration at runtime.

Why: ferry generates a throwaway SSH key for every job and has an SSH CA sign it, so the key type
has to be one the CA's role signs. CAs move (ed25519 to ECDSA P-384 today, a post-quantum type
some day), so the key type is a setting, not something written into the code paths.

How it fits together:
  - KEY_TYPES below is the only place a key type is described: how ssh-keygen makes it, its file
    name, and how its public key and certificate look on the wire. Nothing else in ferry names an
    algorithm. Supporting a new type (for example a post-quantum one, once OpenSSH and OpenBao
    sign it) is one new entry here plus its tests.
  - Which types are used is configuration: FERRY_OPENBAO_SSH_KEY_TYPES, a comma-separated list.
    The first type is the one the service generates for its own jobs and the one it tells
    `ferry run` to generate (GET /api/version). Every listed type is accepted from `ferry run`,
    so a CA can be migrated by listing the new type first and the old one second for a while.
  - Default: ed25519 only, which is what ferry did before this setting existed.

Changes nothing by itself: this module only describes keys and checks them. It never reads or
writes key files except through the ssh-keygen command line it builds for the caller.
"""
from __future__ import annotations

import base64
import binascii
import struct
from dataclasses import dataclass
from typing import Callable

DEFAULT_KEY_TYPES = "ed25519"


# Field checks: each public-key field in the OpenSSH wire format is a length-prefixed string.
# These small helpers say what one field must look like.

def exact(expected: bytes) -> Callable[[bytes], bool]:
    """The field must be exactly these bytes (e.g. the curve name 'nistp384')."""
    return lambda value: value == expected


def length(size: int) -> Callable[[bytes], bool]:
    """The field must be exactly this many bytes (e.g. a 32-byte ed25519 public key)."""
    return lambda value: len(value) == size


def ec_point(coordinate_bytes: int) -> Callable[[bytes], bool]:
    """An uncompressed elliptic-curve point: 0x04, then the x and y coordinates."""
    return lambda value: len(value) == 1 + 2 * coordinate_bytes and value[:1] == b"\x04"


@dataclass(frozen=True)
class KeyType:
    # The configuration value, e.g. "ecdsa-p384".
    name: str
    # ssh-keygen arguments that create this type (after the program name, before -f).
    keygen_args: tuple[str, ...]
    # Private key file name. ssh finds "<file_name>-cert.pub" next to it on its own.
    file_name: str
    # The public key algorithm: the first word of the .pub line and the first wire field.
    algorithm: str
    # What each public-key field after the algorithm must look like, in wire order.
    # Certificates carry the same fields, in the same order, right after the nonce.
    key_fields: tuple[Callable[[bytes], bool], ...]

    @property
    def certificate_algorithm(self) -> str:
        return f"{self.algorithm}-cert-v01@openssh.com"


# The registry. Add new types here, and to tests/test_sshkeys.py.
KEY_TYPES: dict[str, KeyType] = {
    key_type.name: key_type
    for key_type in (
        KeyType("ed25519", ("-t", "ed25519"), "id_ed25519", "ssh-ed25519",
                (length(32),)),
        KeyType("ecdsa-p256", ("-t", "ecdsa", "-b", "256"), "id_ecdsa", "ecdsa-sha2-nistp256",
                (exact(b"nistp256"), ec_point(32))),
        KeyType("ecdsa-p384", ("-t", "ecdsa", "-b", "384"), "id_ecdsa", "ecdsa-sha2-nistp384",
                (exact(b"nistp384"), ec_point(48))),
        KeyType("ecdsa-p521", ("-t", "ecdsa", "-b", "521"), "id_ecdsa", "ecdsa-sha2-nistp521",
                (exact(b"nistp521"), ec_point(66))),
    )
}


def parse_key_types(value: str | None) -> tuple[KeyType, ...]:
    """FERRY_OPENBAO_SSH_KEY_TYPES ("ecdsa-p384,ed25519") -> key types, preferred first."""
    names = [part.strip() for part in (value or DEFAULT_KEY_TYPES).split(",") if part.strip()]
    if not names:
        names = [DEFAULT_KEY_TYPES]
    chosen: list[KeyType] = []
    for name in names:
        if name not in KEY_TYPES:
            raise ValueError(f"unknown SSH key type {name!r}; known: {', '.join(KEY_TYPES)}")
        if KEY_TYPES[name] not in chosen:
            chosen.append(KEY_TYPES[name])
    return tuple(chosen)


def choose_advertised(names: object) -> KeyType:
    """`ferry run`: the key type to generate, from the service's advertised list.

    An older service advertises nothing: it only ever accepted ed25519, so use that.
    Otherwise take the first advertised type this ferry knows (the list is preferred first).
    """
    if names is None:
        return KEY_TYPES[DEFAULT_KEY_TYPES]
    if not isinstance(names, list):
        raise ValueError("service advertised an invalid ssh_key_types list")
    for name in names:
        if isinstance(name, str) and name in KEY_TYPES:
            return KEY_TYPES[name]
    raise ValueError("service accepts no SSH key type this ferry knows; upgrade ferry")


def keygen_command(key_type: KeyType, key_path: str, keygen: str = "ssh-keygen",
                   comment: str | None = None) -> list[str]:
    """The ssh-keygen command line that writes a new passphrase-less key of this type."""
    command = [keygen, "-q", *key_type.keygen_args, "-N", ""]
    if comment is not None:
        command += ["-C", comment]
    command += ["-f", key_path]
    return command


class WireReader:
    """Reads OpenSSH wire-format fields (RFC 4251 strings and integers) from one blob."""

    def __init__(self, blob: bytes):
        self.blob = blob
        self.pos = 0

    def string(self) -> bytes:
        size = self.uint32()
        value = self.blob[self.pos:self.pos + size]
        if len(value) != size:
            raise ValueError("truncated SSH data")
        self.pos += size
        return value

    def uint32(self) -> int:
        return self._unpack(">I", 4)

    def uint64(self) -> int:
        return self._unpack(">Q", 8)

    def at_end(self) -> bool:
        return self.pos == len(self.blob)

    def _unpack(self, layout: str, size: int) -> int:
        if self.pos + size > len(self.blob):
            raise ValueError("truncated SSH data")
        (value,) = struct.unpack_from(layout, self.blob, self.pos)
        self.pos += size
        return value


def _decode(text: str) -> tuple[str, bytes]:
    """'<algorithm> <base64> [comment]' -> (algorithm, blob)."""
    parts = text.split()
    if len(parts) < 2:
        raise ValueError("not an OpenSSH key or certificate line")
    try:
        return parts[0], base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("invalid base64 in OpenSSH line") from None


def _read_key_fields(reader: WireReader, key_type: KeyType) -> None:
    for check in key_type.key_fields:
        if not check(reader.string()):
            raise ValueError(f"malformed {key_type.name} public key")


def read_public_key(line: str, accepted: tuple[KeyType, ...]) -> KeyType:
    """Check one public key line against the accepted types; return its type.

    The error text only ever names registered types, so it is safe to send back to a client.
    """
    algorithm, blob = _decode(line)
    by_algorithm = {key_type.algorithm: key_type for key_type in KEY_TYPES.values()}
    key_type = by_algorithm.get(algorithm)
    if key_type is None:
        raise ValueError("unsupported SSH public key type")
    if key_type not in accepted:
        raise ValueError(f"SSH key type {key_type.name} is not accepted here; "
                         f"accepted: {', '.join(t.name for t in accepted)}")
    reader = WireReader(blob)
    if reader.string() != algorithm.encode():
        raise ValueError("SSH public key algorithm mismatch")
    _read_key_fields(reader, key_type)
    if not reader.at_end():
        raise ValueError("trailing data after SSH public key")
    return key_type


@dataclass(frozen=True)
class Certificate:
    key_type: KeyType
    serial: int
    kind: int          # 1 = user certificate, 2 = host certificate
    valid_before: int  # Unix seconds


def read_certificate(line: str, accepted: tuple[KeyType, ...]) -> Certificate:
    """Read the fields ferry needs from a signed OpenSSH certificate (PROTOCOL.certkeys)."""
    algorithm, blob = _decode(line)
    by_certificate = {key_type.certificate_algorithm: key_type for key_type in accepted}
    key_type = by_certificate.get(algorithm)
    reader = WireReader(blob)
    if key_type is None or reader.string() != algorithm.encode():
        raise ValueError("certificate is not one of the accepted SSH key types")
    reader.string()                      # nonce
    _read_key_fields(reader, key_type)   # the certified public key
    serial = reader.uint64()
    kind = reader.uint32()
    reader.string()                      # key id
    reader.string()                      # principals
    reader.uint64()                      # valid after
    valid_before = reader.uint64()
    return Certificate(key_type, serial, kind, valid_before)


def sensitive_globs() -> list[str]:
    """Private key file globs for every registered type, so their diffs are never shown."""
    return sorted({f"*/{key_type.file_name}*" for key_type in KEY_TYPES.values()})
