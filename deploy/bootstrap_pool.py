#!/usr/bin/env python3
"""Проверять выделенный тестовый диск и явно создавать Ocean pool.

Без --create команда только читает состояние. Непустые устройства,
partitions, mounts и несовпавший serial запрещены; force не применяется.
"""

import argparse
import json
import os
import re
import subprocess


def output(*args):
    """Прочитать stdout системной команды с проверкой exit status."""
    return subprocess.check_output(args, text=True)


def main():
    """Проверить диск и создать pool только при явном --create."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", required=True)
    parser.add_argument("--expected-serial", required=True)
    parser.add_argument("--pool", default="oceanpool")
    parser.add_argument("--create", action="store_true")
    args = parser.parse_args()
    if not args.device.startswith("/dev/disk/by-id/") or not re.fullmatch(
        r"[A-Za-z][A-Za-z0-9_-]*", args.pool
    ):
        parser.error("Expected persistent device path and a simple pool name")
    disks = json.loads(
        output(
            "lsblk",
            "--json",
            "-b",
            "-o",
            "PATH,TYPE,SIZE,FSTYPE,MOUNTPOINTS,SERIAL",
            args.device,
        )
    )["blockdevices"]
    if len(disks) != 1:
        parser.error("Exactly one disk is required")
    disk = disks[0]
    if (
        disk["type"] != "disk"
        or disk.get("children")
        or disk.get("fstype")
        or any(disk.get("mountpoints") or [])
        or disk.get("serial") != args.expected_serial
        or int(disk["size"]) < 1024**3
    ):
        parser.error("Device is not the expected empty unmounted disk")
    if json.loads(output("wipefs", "--json", "--no-act", args.device)).get(
        "signatures", []
    ):
        parser.error("Disk has signatures; refusing to erase them")
    if args.pool in output("zpool", "list", "-H", "-o", "name").splitlines():
        parser.error(
            "Pool already exists; inspect it instead of bootstrapping again"
        )
    print(
        json.dumps(
            {
                "device": args.device,
                "serial": disk["serial"],
                "size": disk["size"],
                "empty": True,
            }
        )
    )
    if not args.create:
        return
    if os.geteuid() != 0:
        parser.error("Root required")
    subprocess.run(
        [
            "zpool",
            "create",
            "-o",
            "ashift=12",
            "-O",
            "mountpoint=none",
            "-O",
            "compression=lz4",
            "-O",
            "atime=off",
            "-O",
            "sharenfs=off",
            "-O",
            "sharesmb=off",
            args.pool,
            args.device,
        ],
        check=True,
    )
    subprocess.run(
        [
            "zfs",
            "create",
            "-o",
            "canmount=off",
            "-o",
            "mountpoint=none",
            args.pool + "/ocean",
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
