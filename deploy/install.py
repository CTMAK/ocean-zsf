#!/usr/bin/env python3
"""Устанавливать Ocean services на подготовленный Storage Server.

Pool и диск здесь не создаются. Existing keys/configs сохраняются;
генерируемые сертификаты предназначены для лабораторного стенда.
"""

import argparse
import grp
import json
import os
import pwd
import shutil
import subprocess
from pathlib import Path


def run(*args):
    """Выполнить установочную команду без shell и проверить exit status."""
    subprocess.run(args, check=True)


def main():
    """Установить код, права, test PKI и systemd services от root."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-ip", required=True)
    parser.add_argument("--dataset-root", default="oceanpool/ocean")
    parser.add_argument(
        "--source", default=str(Path(__file__).resolve().parent.parent)
    )
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run as root on the Storage VM")
    import ipaddress

    ip = str(ipaddress.ip_address(args.server_ip))
    run("zfs", "list", "-H", args.dataset_root)
    try:
        pwd.getpwnam("ocean-zfs")
    except KeyError:
        run(
            "useradd",
            "--system",
            "--home-dir",
            "/var/lib/ocean-zfs",
            "--shell",
            "/usr/sbin/nologin",
            "ocean-zfs",
        )
    gid = grp.getgrnam("ocean-zfs").gr_gid
    source = Path(args.source)
    dest = Path("/opt/ocean-zfs")
    dest.mkdir(mode=0o755, exist_ok=True)
    shutil.copytree(
        source / "ocean_zfs",
        dest / "ocean_zfs",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    config = Path("/etc/ocean-zfs")
    config.mkdir(mode=0o750, exist_ok=True)
    os.chown(config, 0, gid)
    for name, mode in (("pki", 0o750), ("clients", 0o700), ("keys", 0o700)):
        directory = config / name
        directory.mkdir(mode=mode, exist_ok=True)
        os.chown(directory, 0, gid if name == "pki" else 0)
    for name in ("projects", "session-state", "recovery"):
        directory = Path("/srv/ocean") / name
        directory.mkdir(parents=True, mode=0o711, exist_ok=True)
    pki = config / "pki"
    old_umask = os.umask(0o077)
    try:
        ca_key, ca_cert = pki / "ca.key", pki / "ca.crt"
        if not ca_cert.exists():
            if ca_key.exists():
                raise RuntimeError(
                    "CA key exists without certificate; reconcile manually"
                )
            run(
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-days",
                "365",
                "-subj",
                "/CN=Ocean Test CA",
                "-keyout",
                str(ca_key),
                "-out",
                str(ca_cert),
            )
        for name, cn, usage in (
            ("server", "Ocean-zfs", "serverAuth"),
            ("backend", "ocean-backend", "clientAuth"),
            ("node", "ocean-node-test", "clientAuth"),
        ):
            directory = pki if name == "server" else config / "clients"
            key, cert = directory / f"{name}.key", directory / f"{name}.crt"
            if cert.exists():
                continue
            if key.exists():
                raise RuntimeError(
                    f"Incomplete certificate creation for {name}"
                )
            csr, ext = directory / f"{name}.csr", directory / f"{name}.ext"
            run(
                "openssl",
                "req",
                "-new",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-subj",
                f"/CN={cn}",
                "-keyout",
                str(key),
                "-out",
                str(csr),
            )
            ext.write_text(
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                f"extendedKeyUsage={usage}\n"
                + (
                    f"subjectAltName=IP:{ip},IP:127.0.0.1,DNS:Ocean-zfs\n"
                    if name == "server"
                    else ""
                )
            )
            run(
                "openssl",
                "x509",
                "-req",
                "-in",
                str(csr),
                "-CA",
                str(ca_cert),
                "-CAkey",
                str(ca_key),
                "-CAcreateserial",
                "-days",
                "90",
                "-extfile",
                str(ext),
                "-out",
                str(cert),
            )
            csr.unlink()
            ext.unlink()
        for name in ("server.key", "server.crt", "ca.crt"):
            os.chown(pki / name, 0, gid)
            os.chmod(pki / name, 0o640)
        configurations = {
            "executor.json": {
                "dataset_root": args.dataset_root,
                "service_user": "ocean-zfs",
                "service_group": "ocean-zfs",
                "control_socket": "/run/ocean-zfs/control.sock",
                "mount_root": "/srv/ocean",
                "key_dir": "/etc/ocean-zfs/keys",
            },
            "server.json": {
                "listen": ip,
                "port": 8443,
                "backend_cn": "ocean-backend",
                "database": "/var/lib/ocean-zfs/metadata.sqlite3",
                "control_socket": "/run/ocean-zfs/control.sock",
                "tls_cert": str(pki / "server.crt"),
                "tls_key": str(pki / "server.key"),
                "tls_ca": str(ca_cert),
            },
        }
        for name, data in configurations.items():
            path = config / name
            if not path.exists():
                path.write_text(json.dumps(data, indent=2) + "\n")
            os.chown(path, 0, gid)
            os.chmod(path, 0o640 if name == "server.json" else 0o600)
        for role in ("backend", "node"):
            path = config / "clients" / f"{role}.json"
            if not path.exists():
                path.write_text(
                    json.dumps(
                        {
                            "url": f"https://{ip}:8443",
                            "ca": str(ca_cert),
                            "cert": str(config / "clients" / f"{role}.crt"),
                            "key": str(config / "clients" / f"{role}.key"),
                        },
                        indent=2,
                    )
                    + "\n"
                )
        for name in (
            "ocean-zfs-executor.service",
            "ocean-zfs.service",
            "ocean-zfs-snapshots.service",
            "ocean-zfs-snapshots.timer",
        ):
            shutil.copyfile(
                source / "deploy" / name, Path("/etc/systemd/system") / name
            )
    finally:
        os.umask(old_umask)
    run("systemctl", "daemon-reload")
    run(
        "systemctl",
        "enable",
        "ocean-zfs-executor.service",
        "ocean-zfs.service",
    )
    run("systemctl", "restart", "ocean-zfs-executor.service")
    run("systemctl", "restart", "ocean-zfs.service")
    run("systemctl", "enable", "--now", "ocean-zfs-snapshots.timer")
    print(
        (
            "Ocean storage services installed. Test certificates expire after "
            "90 days."
        )
    )
    print(
        (
            "CA and dataset keys remain under /etc/ocean-zfs; back them up "
            "independently."
        )
    )


if __name__ == "__main__":
    main()
