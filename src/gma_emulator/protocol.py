"""Bounded JSON metadata plus binary payload; protocol major version 1."""

import json
import os
from pathlib import Path
import socket
import struct

VERSION = 1
MAX_METADATA = 64 * 1024
MAX_PAYLOAD = 16 * 1024 * 1024


class ProtocolError(Exception): pass


def default_endpoint():
    base = os.environ.get('XDG_RUNTIME_DIR')
    return str(Path(base) / 'gma-emulator.sock') if base else f'/tmp/gma-emulator-{os.getuid()}/bench.sock'


def _read(sock, count):
    data = bytearray()
    while len(data) < count:
        part = sock.recv(count-len(data))
        if not part: raise EOFError('Emulator connection closed')
        data.extend(part)
    return bytes(data)


def receive(sock):
    count, = struct.unpack('!I', _read(sock, 4))
    if not 0 < count <= MAX_METADATA: raise ProtocolError('Invalid metadata length')
    try:
        metadata = json.loads(_read(sock, count), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (ValueError, UnicodeError) as exc:
        raise ProtocolError('Invalid JSON metadata') from exc
    if not isinstance(metadata, dict): raise ProtocolError('Metadata must be an object')
    size = metadata.get('payload_bytes', 0)
    if type(size) is not int or not 0 <= size <= MAX_PAYLOAD: raise ProtocolError('Invalid payload length')
    return metadata, _read(sock, size)


def send(sock, metadata, payload=b''):
    if len(payload) > MAX_PAYLOAD: raise ProtocolError('Payload too large')
    metadata = {**metadata, 'payload_bytes': len(payload)}
    data = json.dumps(metadata, allow_nan=False, separators=(',', ':')).encode()
    if not 0 < len(data) <= MAX_METADATA: raise ProtocolError('Metadata too large')
    sock.sendall(struct.pack('!I', len(data))+data)
    if payload: sock.sendall(payload)


class Connection:
    def __init__(self, endpoint, role, timeout_s=2):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(timeout_s)
        self.sequence = 0
        self.closed = False
        try:
            self.socket.connect(str(endpoint))
            send(self.socket, dict(protocol=VERSION, role=role))
            reply, payload = receive(self.socket)
            if not reply.get('ok') or reply.get('protocol') != VERSION or payload:
                raise ProtocolError('Incompatible emulator handshake')
            self.identity = reply
        except Exception:
            self.close()
            raise

    def request(self, op, **values):
        self.sequence += 1
        send(self.socket, dict(request_id=self.sequence, op=op, **values))
        reply, payload = receive(self.socket)
        if reply.get('request_id') != self.sequence: raise ProtocolError('Response ID mismatch')
        return reply, payload

    def close(self):
        if not self.closed:
            self.closed = True
            self.socket.close()
