"""Вызывать storage RPC по HTTPS с обязательным клиентским сертификатом."""

import argparse
import json
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .errors import StorageError


class Client:
    """Хранить TLS-контекст и при необходимости Node grant token."""

    def __init__(self, url, ca, cert, key, token=""):
        """Проверить HTTPS URL и настроить mTLS с минимумом TLS 1.3."""
        if not url.startswith("https://"):
            raise ValueError("HTTPS required")
        self.url, self.token = url.rstrip("/"), token
        self.context = ssl.create_default_context(cafile=ca)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.load_cert_chain(cert, key)

    def call(self, operation, *, trace_id=None, **data):
        """Выполнить RPC и преобразовать HTTP-отказ в StorageError.

        Token передаётся в Authorization, а не в URL или JSON body.
        Сетевые и TLS-ошибки не маскируются под успешный storage result.
        """
        payload = {"operation": operation, "data": data}
        trace_id = trace_id or getattr(self, "trace_id", None)
        if trace_id is not None:
            payload["trace_id"] = trace_id
        if getattr(self, "rpc_operation_id", None) is not None:
            payload["operation_id"] = self.rpc_operation_id
        body = json.dumps(payload).encode()
        request = urllib.request.Request(
            self.url + "/v1/rpc", body, {"Content-Type": "application/json"}
        )
        if self.token:
            request.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(
                request, context=self.context, timeout=180
            ) as response:
                return json.load(response)["result"]
        except urllib.error.HTTPError as error:
            payload = json.load(error).get("error", {})
            raise StorageError(
                payload.get("code", "HTTPError"),
                payload.get("message", "Request failed"),
                error.code,
            ) from None


def main():
    """Выполнить один административный или Node RPC из CLI.

    Ответ grant.create содержит секретный token. Перенаправляйте
    его в приватный файл, а не в общедоступный журнал терминала.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config",
        required=True,
        help="Private JSON containing URL and certificate paths",
    )
    parser.add_argument("operation")
    parser.add_argument("--data", default="{}", help="JSON or @filename")
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text())
    data = json.loads(
        Path(args.data[1:]).read_text()
        if args.data.startswith("@")
        else args.data
    )
    try:
        result = Client(**config).call(args.operation, **data)
        # Ответ содержит grant token: сохраняйте его в файл с mode 0600.
        print(json.dumps(result, indent=2))
    except StorageError as error:
        print(
            json.dumps({"error": error.code, "message": str(error)}),
            file=sys.stderr,
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
