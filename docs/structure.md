# Структура Ocean ZFS v0.1

```text
ocean_zfs/
  server.py          mTLS HTTPS endpoint
  service.py         storage authority, metadata, grants, checkpoints
  files.py           fd-relative файловые операции
  executor.py        root ZFS executor и Unix socket client
  client.py          HTTPS-клиент Backend/Node и CLI
  diagnostics.py     безопасные JSON события, контекст и ограничение частоты
  mount.py           ограниченный FUSE client
  scheduler.py       idle snapshots и bounded retention
  backup.py          full raw streams + metadata
  verify_backup.py   fixture-specific recovery drill
deploy/
  bootstrap_pool.py  явное создание pool на подтверждённом пустом диске
  install.py         установка служб и test PKI
  *.service/*.timer  systemd units
tests/
  test_storage.py    локальные логические проверки и проверки безопасности, без ZFS
  test_backend_preparation.py  concurrency, grant journal, renew и crash boundaries
  smoke_remote.py    настоящий mTLS/ZFS/FUSE/Docker/Git/SQLite тест
docs/
  implementation.md  фактические контракты
  backend-preparation.md  trace, create/result, renewal, inventory и recovery
  mechanisms/        алгоритмы grants и границы транзакций
  operations.md      установка и сопровождение
  test-report.md     проверенные сценарии
  architecture/      целевое проектирование
  diagrams/          Mermaid и Git PNG
  scripts/           Git PNG generator
```

Backend/Node Agent — внешние подсистемы; здесь storage integration clients. API не получает административных capabilities, ZFS executor — root-служба с allowlist. Service владеет Tree на lifetime grant; revoke закрывает его под общей блокировкой. SQLite metadata и native state — разные базы с разными владельцами/lifetime.

Развёртывание: [operations.md](operations.md), контракты: [implementation.md](implementation.md), проверки: [test-report.md](test-report.md). Промышленное HA остаётся **Планируется**. Настоящие CLI adapters уже работают
на отдельном Node; native resume сохраняет его локальный диск, не использует
test-v1 checkpoint как универсальный checkpoint настоящих CLI.

## Границы ответственности

Service хранит семь таблиц metadata, сериализует grants/файловые mutations и
владеет открытыми корнями Tree. Backend отвечает за бизнес-права и свои locks в PostgreSQL; он уже реализован
в отдельном репозитории ocean-backend. Node отвечает за контейнер, staging и подтверждение stop/cleanup.
ControlClient не имеет пользовательского File API; executor получает только
разрешённые административные операции по проверенному Unix socket.

## Основные типы

- [Service](../ocean_zfs/service.py): storage authority, журнал create/renew,
  generation/CAS и серверное fencing.
- [Tree](../ocean_zfs/files.py): ограниченные операции относительно закреплённого FD.
- [ControlClient и ZFS](../ocean_zfs/executor.py): две стороны границы процессов.
- [Client](../ocean_zfs/client.py): mTLS RPC без переноса authority на worker.
- [Workspace](../ocean_zfs/mount.py): существующий ограниченный FUSE-клиент.

## Основной сценарий

[Последовательность](architecture.md) показывает create/result, renewal и durable
checkpoint. Алгоритм хранения результатов — [grants](mechanisms/grants.md).
Подробные wire-поля и повторы — [контракт подготовки Backend](backend-preparation.md).

## Развёртывание

Storage API `/opt/ocean-zfs`, конфигурация `/etc/ocean-zfs`, metadata
`/var/lib/ocean-zfs/metadata.sqlite3`. API 8443 работает отдельным непривилегированным
пользователем; root executor слушает локальный Unix socket. Подробности, systemd
units и порядок подготовки существующего pool — [эксплуатация](operations.md).
Новый код не требует смены файлового транспорта или переноса Backend key на Node.
