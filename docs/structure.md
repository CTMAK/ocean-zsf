# Структура Ocean ZFS v0.1

```text
ocean_zfs/
  server.py          mTLS HTTPS endpoint
  service.py         storage authority, metadata, grants, checkpoints
  files.py           fd-relative файловые операции
  executor.py        root ZFS executor и Unix socket client
  client.py          Backend/Node HTTPS client и CLI
  mount.py           ограниченный FUSE client
  scheduler.py       idle snapshots и bounded retention
  backup.py          full raw streams + metadata
  verify_backup.py   fixture-specific recovery drill
deploy/
  bootstrap_pool.py  явное создание pool на подтверждённом пустом диске
  install.py         установка служб и test PKI
  *.service/*.timer  systemd units
tests/
  test_storage.py    локальные логические/security tests, без ZFS
  smoke_remote.py    настоящий mTLS/ZFS/FUSE/Docker/Git/SQLite тест
docs/
  implementation.md  фактические контракты
  operations.md      установка и сопровождение
  test-report.md     проверенные сценарии
  architecture/      целевое проектирование
  diagrams/          Mermaid и Git PNG
  scripts/           Git PNG generator
```

Backend/Node Agent — внешние подсистемы; здесь storage integration clients. API не получает административных capabilities, ZFS executor — root-служба с allowlist. Service владеет Tree на lifetime grant; revoke закрывает его под общей блокировкой. SQLite metadata и native state — разные базы с разными владельцами/lifetime.

Развёртывание: [operations.md](operations.md), контракты: [implementation.md](implementation.md), проверки: [test-report.md](test-report.md). Production deployment и harness adapters остаются Planned.
