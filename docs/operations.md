# Ocean ZFS — установка и эксплуатация v0.1

Срез интеграции на 15.11.2026: Backend .93/PostgreSQL и Node .92/Docker
реализованы отдельно; дубли исходников Backend удалены. Storage RPC и schema
этой актуализацией не менялись. Текущая регрессия — 33 unit tests; датированные
VM/ZFS результаты ниже не объявляются повторно выполненными.

## Размещение

Storage `deploy@192.168.1.90`, Proxmox VMID 105: OpenZFS в Linux, systemd-службы `ocean-zfs-executor`, `ocean-zfs`, timer `ocean-zfs-snapshots`. API `192.168.1.90:8443`, TLS 1.3 + client certificate.

Worker `deploy@192.168.1.92`: Docker, FUSE, storage client и smoke test в `/opt/ocean-zfs`. Полный Ocean Node Agent не установлен: подготовку mounts/контейнера выполняет тестовый runner. Контейнер удаляется после проверки.

## Новая установка

Ubuntu 24.04/Python 3.12: установить `zfsutils-linux python3-venv` через apt. Использовать совместимые kernel/OpenZFS packages. Выделить отдельный пустой диск.

Проверка устройства без записи:

```bash
sudo python3 deploy/bootstrap_pool.py \
  --device /dev/disk/by-id/scsi-SQEMU_QEMU_HARDDISK_ocean-zfs-data \
  --expected-serial ocean-zfs-data
```

`--create` создаёт pool и Ocean root после проверки serial/partitions/mounts/signatures, без force. Только для подтверждённого пустого тестового диска. **На текущем стенде pool уже создан**, повторять bootstrap не требуется.

После копирования проекта на VM:

```bash
sudo python3 deploy/install.py --server-ip 192.168.1.90 --source "$PWD"
```

Установщик сохраняет configs/keys, код в `/opt/ocean-zfs`, пользователь `ocean-zfs`. CA: `/etc/ocean-zfs/pki`; clients: `/etc/ocean-zfs/clients`; dataset keys: `/etc/ocean-zfs/keys`. Test certificates на 90 дней, автоматической ротации нет. Private data не публикуются в Git/Obsidian.

На worker установить `docker.io fuse3 python3-fusepy`, пакет в `/opt/ocean-zfs`, Node client certificate и CA в защищённый каталог. Backend credentials на worker допускаются только временно для административного smoke test. Контейнер агента не получает Docker socket/privileged/host namespaces.

## Диагностика

```bash
sudo systemctl status ocean-zfs ocean-zfs-executor
sudo journalctl -u ocean-zfs -u ocean-zfs-executor -n 50 --no-pager
sudo systemctl list-timers ocean-zfs-snapshots.timer
sudo zpool status oceanpool
sudo zfs list -r -o name,used,available,mountpoint oceanpool/ocean
cd /opt/ocean-zfs
sudo python3 -m ocean_zfs.client --config /etc/ocean-zfs/clients/backend.json ready
```

Grant response содержит token: применять `umask 077`, сохранять в приватный файл. После рестарта Backend выдаёт новые grants. Утрата dataset keys делает encrypted data/backup невосстановимыми.

Snapshot timer: каждые 15 минут, только idle проекты, последние 96 собственных снимков. Запуск сейчас: `sudo systemctl start ocean-zfs-snapshots.service`. Проверять логи skips/retention failures; это не SLA. Baseline/pre-risk/backup snapshots управляются отдельно.

## Резервное копирование

После отзыва всех grants на Storage Server:

```bash
cd /opt/ocean-zfs
sudo python3 -m ocean_zfs.backup
```

Под server lock создаются snapshot pairs и SQLite metadata copy, затем full encrypted raw streams. Bundle: `/var/lib/ocean-zfs-exports/<backup UUID>/`: catalog.json, metadata.sqlite3, project/state `.zfs`, SHA256SUMS. Переносить весь комплект на отдельный сервер, там выполнить `sha256sum -c SHA256SUMS`. `.part` не считать backup. Keys не включены — отдельный защищённый escrow обязателен.

Лабораторная копия на worker — другой guest того же физического компьютера, не независимый disaster backup.

Проверочный инструмент для smoke fixture:

```bash
sudo python3 -m ocean_zfs.verify_backup \
  --bundle /path/to/received/bundle \
  --project smoke-REPLACE_WITH_REAL_ID
```

Проверяет hashes, raw receive project/state в временный namespace, загрузку отдельно сохранённых keys, manifests/native files, SQLite integrity и smoke result. Удаляет только собственные temporary datasets. Live binding не меняется; для произвольных проектов нужен отдельный restore workflow.

## Ограничения стенда

Один виртуальный диск 32 GiB без избыточности. Proxmox сообщил thin provisioning overcommit; контролировать ёмкость гипервизора отдельно от guest. NFS/SMB exports не включены.

Smoke datasets/read-only clones удерживают историю: удалять после проверки origin/dependencies. API не использует force или recursive clone destroy. Purge требует soft delete, отсутствия grants, точного ID confirmation и не подтверждает backup/key erasure.

## Подготовительный контракт Backend — 05.11.2026

Новые операции и условия совместимости: [backend-preparation.md](backend-preparation.md).
Основной Node — Docker 9443; установленный Podman trial 9444 в этом этапе не
обновлялся. Перед обновлением служб нужны отсутствие активных grants и нормальное
завершение рабочих сессий; диагностические staging и retained containers не удалять.

JSON-диагностика: journalctl -u ocean-zfs -o cat либо
journalctl -u ocean-node-agent -o cat. Логи не содержат tokens/payload и не заменяют
журналы операций. При неизвестном исходе записи сохранить staging, сверить ACK и
текущее состояние; timeout не доказывает неуспех и не разрешает снять lock.
