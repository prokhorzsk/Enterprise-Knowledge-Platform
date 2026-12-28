"""A PostgreSQL server that accepts the login and then never answers.

It speaks just enough of the protocol for a client to log in: it declines SSL and GSS
encryption, accepts any password, then reads the queries and cancel requests it gets
and never replies, like a server that hangs after the connection is made.
"""

import socket
import struct
import threading

SSL_REQUEST = 80877103
GSS_REQUEST = 80877104
CANCEL_REQUEST = 80877102


def _message(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("!I", len(payload) + 4) + payload


def _parameter(name: bytes, value: bytes) -> bytes:
    return _message(b"S", name + b"\0" + value + b"\0")


LOGIN_REPLY = (
    _message(b"R", struct.pack("!I", 0))  # AuthenticationOk
    + _parameter(b"server_version", b"17.0")
    + _parameter(b"client_encoding", b"UTF8")
    + _parameter(b"standard_conforming_strings", b"on")
    + _parameter(b"integer_datetimes", b"on")
    + _parameter(b"DateStyle", b"ISO, MDY")
    + _message(b"K", struct.pack("!II", 4242, 1234))  # BackendKeyData
    + _message(b"Z", b"I")  # ReadyForQuery
)


def _receive(connection: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


class HangingAfterLogin:
    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        self.queries: list[str] = []
        self.cancel_requests = 0
        self.sessions_open = 0
        self.most_sessions_open = 0
        self.connections_open = 0  # sessions and cancel requests
        self.query_received = threading.Event()
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return  # closed
            self._sockets.append(connection)
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _count(self, sessions: int, connections: int) -> None:
        with self._lock:
            self.sessions_open += sessions
            self.most_sessions_open = max(self.most_sessions_open, self.sessions_open)
            self.connections_open += connections

    def _serve(self, connection: socket.socket) -> None:
        connection.settimeout(60)
        self._count(0, 1)
        session = False
        try:
            length, code = struct.unpack("!II", _receive(connection, 8))
            while code in (SSL_REQUEST, GSS_REQUEST):
                connection.sendall(b"N")
                length, code = struct.unpack("!II", _receive(connection, 8))
            _receive(connection, length - 8)
            if code == CANCEL_REQUEST:
                with self._lock:
                    self.cancel_requests += 1
            else:
                session = True
                self._count(1, 0)
                connection.sendall(LOGIN_REPLY)
            while data := connection.recv(65536):  # never answers; b"" when closed
                if data[:1] == b"Q":
                    self.queries.append(data[5:].rstrip(b"\0").decode())
                    self.query_received.set()
        except (OSError, EOFError):
            pass
        finally:
            self._count(-1 if session else 0, -1)

    def close(self) -> None:
        self.listener.close()
        for connection in self._sockets:
            connection.close()
