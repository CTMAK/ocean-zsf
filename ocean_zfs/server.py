"""Предоставлять storage authority через ограниченный mTLS HTTPS RPC.

Транспорт предназначен для закрытого тестового стенда. Здесь нет
пользовательского login: роль выводится из проверенного client CN.
"""

import argparse
import json
import logging
import signal
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .diagnostics import configure, emit
from .errors import StorageError
from .executor import ControlClient
from .service import Service

MAX_BODY = 24 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    """Преобразовывать один HTTP request в один вызов Service."""

    server_version = "OceanStorage/0.1"

    def log_message(self, fmt, *args):
        # Headers и body могут содержать token или файлы пользователя.
        """Логировать статус, не записывая headers, token и body."""
        pass

    def respond(self, status, body):
        """Отправить JSON response без кэширования и закрыть соединение."""
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        """Проверить endpoint, CN и размер JSON перед dispatch в Service.

        Ошибки протокола и storage policy возвращаются структурированно.
        Внутренние пути и необработанные exception messages клиенту
        не передаются; неожиданный traceback остаётся в server log.
        """
        try:
            if self.path != "/v1/rpc":
                raise StorageError("NotFound", "Unknown endpoint", 404)
            certificate = self.connection.getpeercert()
            names = [
                value
                for group in certificate.get("subject", ())
                for key, value in group
                if key == "commonName"
            ]
            if len(names) != 1:
                raise StorageError(
                    "Unauthorized",
                    "One client certificate CN is required",
                    401,
                )
            if self.headers.get("Transfer-Encoding"):
                raise StorageError(
                    "InvalidRequest", "Chunked bodies are not supported"
                )
            length = int(self.headers.get("Content-Length", "-1"))
            if not 0 <= length <= MAX_BODY:
                raise StorageError("TooLarge", "Request exceeds limit", 413)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise StorageError("InvalidRequest", "Truncated body")
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(
                payload.get("operation"), str
            ):
                raise StorageError("InvalidRequest", "Operation required")
            token = self.headers.get("Authorization", "")
            if token.startswith("Bearer "):
                token = token[7:]
            else:
                token = ""
            result = self.server.service.request(
                names[0], payload["operation"], payload.get("data", {}), token, payload.get("trace_id"), payload.get("operation_id")
            )
            self.respond(200, {"result": result})
        except StorageError as error:
            self.respond(
                error.status,
                {"error": {"code": error.code, "message": str(error)}},
            )
        except FileNotFoundError:
            self.respond(
                404,
                {"error": {"code": "NotFound", "message": "File not found"}},
            )
        except FileExistsError:
            self.respond(
                409,
                {"error": {"code": "AlreadyExists", "message": "File exists"}},
            )
        except (KeyError, ValueError, TypeError):
            self.respond(
                400,
                {
                    "error": {
                        "code": "InvalidRequest",
                        "message": "Invalid request fields",
                    }
                },
            )
        except OSError as error:
            code, status = (
                ("QuotaExceeded", 507)
                if error.errno in (28, 122)
                else ("FilesystemError", 409)
            )
            self.respond(
                status,
                {
                    "error": {
                        "code": code,
                        "message": "Filesystem operation failed",
                    }
                },
            )
        except Exception:
            emit("transport.failed", level="ERROR", code="InternalError", outcome_known=False)
            self.respond(
                500,
                {
                    "error": {
                        "code": "InternalError",
                        "message": "Operation failed",
                    }
                },
            )


class Server(ThreadingHTTPServer):
    """Ограничивать число HTTPS workers и владеть Service lifetime."""

    daemon_threads = False

    # Ограничиваем число workers и время чтения одного request.
    def __init__(self, address, service, tls):
        """Настроить TLS transport и лимит параллельных requests."""
        self.service, self.tls = service, tls
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        emit("transport.failed", level="ERROR", code="TransportError", outcome_known=False)

    def get_request(self):
        """Принять соединение с timeout и выполнить TLS handshake."""
        conn, addr = super().get_request()
        conn.settimeout(20)
        try:
            return self.tls.wrap_socket(conn, server_side=True), addr
        except BaseException:
            conn.close()
            raise

    def process_request(self, request, client_address):
        """Захватить worker slot перед передачей запроса в thread."""
        self.slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        """Освободить worker slot независимо от исхода запроса."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    """Загрузить mTLS config, открыть authority и запустить HTTPS."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    configure()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(config["tls_cert"], config["tls_key"])
    context.load_verify_locations(config["tls_ca"])
    context.verify_mode = ssl.CERT_REQUIRED
    service = Service(
        config["database"],
        ControlClient(config["control_socket"]),
        config.get("backend_cn", "ocean-backend"),
    )
    server = Server(
        (config.get("listen", "127.0.0.1"), config.get("port", 8443)),
        service,
        context,
    )

    def stop(*_):
        """Запросить shutdown из другого thread без signal-handler deadlock."""
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()
