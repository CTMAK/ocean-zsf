import json
import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from ocean_backend.auth import Clerk
from ocean_backend.core import Problem, Secrets
from ocean_backend.rpc import Client, Rejected, node_envelope, storage_envelope


def test_clerk_claims_and_signature(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = Clerk(SimpleNamespace(issuer="https://clerk.example", origins=("https://app.example",),
                                     audience="ocean"))
    monkeypatch.setattr(verifier.keys, "get_signing_key", lambda kid: SimpleNamespace(key=key.public_key()))
    now = int(datetime.now(UTC).timestamp())
    claims = {"sub": "user_fixture", "sid": "sess_fixture", "iss": "https://clerk.example",
              "aud": "ocean", "azp": "https://app.example", "exp": now + 120, "iat": now, "nbf": now}

    def sign(claims, signing_key=key):
        return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "fixture"})

    assert verifier.subject(sign(claims)) == "user_fixture"
    for override in ({"exp": now - 1}, {"nbf": now + 60}, {"azp": "https://other.example"},
                     {"aud": "convex"}, {"iss": "https://other.example"}, {"sts": "pending"}):
        with pytest.raises(Problem, match="Unauthenticated"):
            verifier.subject(sign({**claims, **override}))
    with pytest.raises(Problem, match="Unauthenticated"):
        verifier.subject(sign(claims, rsa.generate_private_key(public_exponent=65537, key_size=2048)))


def test_encrypted_envelopes_are_bound_to_record():
    secret = Secrets(b"x" * 32)
    grant = {"token": "test-grant-not-plaintext"}
    label = uuid4()
    envelope = secret.encrypt(label, grant)
    assert b"test-grant-not-plaintext" not in envelope
    assert secret.decrypt(label, envelope) == grant
    assert envelope != secret.encrypt(label, grant)
    from cryptography.exceptions import InvalidTag

    with pytest.raises(InvalidTag):
        secret.decrypt(uuid4(), envelope)


def issue(common_name, issuer=None, issuer_key=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer or subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=10)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key((issuer_key or key).public_key()),
                           critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                key_cert_sign=issuer is None, crl_sign=issuer is None, encipher_only=False,
                decipher_only=False), critical=True))
    if common_name == "localhost":
        cert = cert.add_extension(x509.SubjectAlternativeName([x509.DNSName(common_name)]), critical=False)
    return cert.sign(issuer_key or key, hashes.SHA256()), key


def test_tls_transport_wire_contract(tmp_path):
    ca, ca_key = issue("local contract fixture CA")
    ca_path = tmp_path / "ca.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))

    def credentials(role):
        cert, key = issue(role, ca.subject, ca_key)
        cert_path, key_path = tmp_path / (role + ".pem"), tmp_path / (role + ".key")
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        return {"ca": str(ca_path), "cert": str(cert_path), "key": str(key_path)}

    server_credentials = credentials("localhost")
    exchanges = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def exchange(self):
            identity = self.connection.getpeercert()["subject"][0][0][1]
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else None
            exchanges.append((identity, self.path, body, self.connection.version()))
            denied = self.path == "/denied"
            self.send_response(409 if denied else 200)
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"code": "RevisionConflict", "message": "private path"}}
                                        if denied else {"result": {"ok": True}}).encode())

        do_POST = do_GET = exchange

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=str(ca_path))
        context.load_cert_chain(server_credentials["cert"], server_credentials["key"])
        server.socket = context.wrap_socket(server.socket, server_side=True)
        runner = threading.Thread(target=server.serve_forever)
        runner.start()
        try:
            endpoint = f"https://localhost:{server.server_port}"
            storage = Client(endpoint, credentials("ocean-backend"), 2)
            node = Client(endpoint, credentials("ocean-node-controller"), 2)
            trace, step = uuid4(), uuid4()
            data = {"operation_id": str(step)}
            storage_rpc = storage_envelope("grant.create", data, step, trace)
            assert storage.call(storage_rpc) == {"ok": True}
            assert node.call(path="/v1/inventory") == {"ok": True}
            session = {"id": uuid4(), "epoch": 1, "grant_id": uuid4().hex}
            node_rpc = node_envelope({"node_id": "ocean-node-test"}, session, "session.lease_update", {}, uuid4(), trace)
            assert node.call(node_rpc) == {"ok": True}
            with pytest.raises(Rejected, match="^RevisionConflict$"):
                storage.call(path="/denied")
            assert exchanges[:3] == [
                ("ocean-backend", "/v1/rpc", storage_rpc, "TLSv1.3"),
                ("ocean-node-controller", "/v1/inventory", None, "TLSv1.3"),
                ("ocean-node-controller", "/v1/rpc", node_rpc, "TLSv1.3"),
            ]
        finally:
            server.shutdown()
            runner.join(timeout=5)
