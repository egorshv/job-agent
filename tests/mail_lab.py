"""Local TLS endpoints for exercising imaplib and smtplib with ephemeral credentials."""

import socketserver
import ssl
import subprocess
import threading
from contextlib import contextmanager

import pytest


@pytest.fixture
def tls(tmp_path, monkeypatch):
    key, cert = tmp_path / "test.key", tmp_path / "test.crt"
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-x509",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-keyout",
            key,
            "-out",
            cert,
            "-subj",
            "/CN=localhost",
            "-days",
            "1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


@contextmanager
def server(handler, ctx, **options):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler) as socket:
        socket.socket = ctx.wrap_socket(socket.socket, server_side=True)
        socket.__dict__.update(options)
        socket.port = socket.server_address[1]
        thread = threading.Thread(target=socket.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield socket
        finally:
            socket.shutdown()
            thread.join()


class Endpoint(socketserver.StreamRequestHandler):
    def write(self, data):
        self.wfile.write(data + b"\r\n")


class SMTP(Endpoint):
    def handle(self):
        self.write(b"220 test.local ready")
        while line := self.rfile.readline():
            verb = line.split()[0]
            if verb.lower() == b"ehlo":
                self.write(b"250-test.local\r\n250 AUTH PLAIN")
            elif verb.lower() == b"quit":
                self.write(b"221 closing")
                return
            elif verb.lower() == b"auth":
                self.write(b"235 ok")
            elif verb.lower() == b"rcpt":
                self.server.recipients.append(line.strip())
                self.write(b"250 ok")
            elif verb.lower() == b"data":
                self.write(b"354 send")
                body = []
                while (line := self.rfile.readline()) and line != b".\r\n":
                    body.append(line)
                self.server.messages.append(b"".join(body))
                if self.server.drop:
                    return
                self.write(b"250 accepted")
            else:
                self.write(b"250 ok")


class IMAP(Endpoint):
    def handle(self):
        self.write(b"* OK hello")
        while line := self.rfile.readline():
            tag, cmd, *args = line.strip().split()
            if cmd == b"CAPABILITY":
                self.write(b"* CAPABILITY IMAP4rev1")
            elif cmd == b"EXAMINE":
                self.write(b"* 1 EXISTS")
                self.write(b"* OK [UIDVALIDITY 21] mailbox")
            elif cmd == b"UID" and args[0] == b"SEARCH":
                self.server.searches.append(line)
                self.write(b"* SEARCH 42" if b"hh.ru" in line else b"* SEARCH")
            elif cmd == b"UID" and args[0] == b"FETCH":
                assert b"BODY.PEEK" in line
                raw = self.server.notice
                if b"HEADER.FIELDS" in line:
                    raw = raw.split(b"\n\n")[0] + b"\n\n"
                else:
                    self.server.fetched += 1
                self.write(b"* 1 FETCH (UID 42 BODY[] {" + str(len(raw)).encode() + b"}")
                self.write(raw + b")")
            elif cmd == b"LOGOUT":
                self.write(b"* BYE closing")
                return
            elif cmd != b"LOGIN":
                self.write(tag + b" BAD unexpected")
                return
            self.write(tag + b" OK done")
