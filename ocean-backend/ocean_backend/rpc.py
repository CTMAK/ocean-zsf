import http.client
import json
import ssl
import urllib.error
import urllib.request

from .config import endpoint
from .core import canonical_json

MAX_RESPONSE = 24 * 1024 * 1024


class Uncertain(Exception):
    pass


class Rejected(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, url, credentials, timeout):
        self.url = endpoint(url)
        self.timeout = timeout
        context = ssl.create_default_context(cafile=credentials["ca"])
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(credentials["cert"], credentials["key"])
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                                 urllib.request.HTTPSHandler(context=context))

    def call(self, envelope=None, *, path="/v1/rpc"):
        request = urllib.request.Request(self.url + path,
            data=canonical_json(envelope) if envelope is not None else None,
            headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            try:
                response = self.opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise ValueError()
            body = json.loads(data)
            if not isinstance(body, dict):
                raise ValueError()
            if isinstance(body.get("error"), dict) and isinstance(body["error"].get("code"), str):
                raise Rejected(body["error"]["code"])
            if not 200 <= response.code < 300 or not isinstance(body.get("result"), dict):
                raise ValueError()
            return body["result"]
        except (OSError, http.client.HTTPException, ValueError):
            raise Uncertain() from None


def client(settings, row, service):
    timeout = settings.timing.storage_timeout if service == "storage" else settings.timing.node_timeout
    try:
        return Client(row["endpoint"], settings.tls[row["tls_ref"]], timeout)
    except (OSError, ValueError, KeyError):
        raise Uncertain() from None


def storage_envelope(method, data, operation_id, trace):
    return {"operation": method, "data": data, "trace_id": str(trace), "operation_id": str(operation_id)}


def node_envelope(worker, session, method, data, operation_id, trace):
    return {"version": 1, "node_id": worker["node_id"], "session_id": str(session["id"]),
            "grant_id": session["grant_id"], "epoch": session["epoch"], "operation": method,
            "data": data, "operation_id": str(operation_id), "trace_id": str(trace)}
