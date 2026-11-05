# Ocean ZFS

Файловый сервер Ocean на OpenZFS. **v0.1 — тестовый прототип**, не production-платформа. Backend получает защищённый API, вычислительные узлы — scoped filesystem client.

Storage: `192.168.1.90`, worker: `192.168.1.92`. OpenZFS установлен в Linux Storage VM; API и ограниченный ZFS executor работают как systemd-службы. На worker проверяются FUSE и временные Docker-контейнеры.

Реализованы project/session datasets, encryption, quotas, файловый API с ревизиями, scoped grants, writer phases, checkpoint/restore, snapshots, read-only recovery clones, soft delete/purge, snapshot timer и full backup bundles. Python 3.12, без внешних серверных библиотек; FUSE требует `python3-fusepy`.

## Быстрый старт

Локальные тесты:

```bash
python3 -m unittest discover -v
```

На установленном Storage Server:

```bash
ssh deploy@192.168.1.90
sudo systemctl status ocean-zfs ocean-zfs-executor
cd /opt/ocean-zfs
sudo python3 -m ocean_zfs.client --config /etc/ocean-zfs/clients/backend.json ready
sudo zpool status oceanpool
```

Для новой установки прочитайте [инструкцию](docs/operations.md). Установщик не форматирует диски. Root executor имеет узкий локальный контракт; API работает непривилегированным пользователем.

Ограничения: файл/checkpoint до 16 MiB, POSIX subset без symlinks/hardlinks. Нет реальных harness adapters, автоматического live restore, production HA и автоматической внешней репликации. Полные Backend и Node Agent не реализуются здесь: предоставлены storage client и интеграционный runner.

## Документация и помощь

- [Подготовительный контракт Backend, grants/lease/inventory/logs](docs/backend-preparation.md).

- [Реализованный контракт и ограничения](docs/implementation.md).
- [Установка и эксплуатация](docs/operations.md).
- [Результаты испытаний](docs/test-report.md).
- [План рефакторинга после появления Backend](docs/backend-refactoring-plan.md).
- [Целевая архитектура](docs/architecture/storage/ocean-zfs.md).
- [Архитектурные представления](docs/architecture.md).
- [Структура проекта](docs/structure.md).
- [Источники и границы проверок](docs/verification.md).
- [Состояние локального Git](docs/diagrams/git.md).

Контекст: `Projects/Linux/Ocean/Ocean_Architecture_Context.md` в Obsidian. Публикация документации: `Projects/Linux/Ocean/ocean-zfs/`. Private keys, certificates, runtime configs и metadata не публикуются в Git/Obsidian.

## Git и участие

Ветка `main` отслеживает `origin/main`, remote — `https://github.com/CTMAK/ocean-zsf.git`. Пользователь создал коммит `e547ac4` (`Ocean ZFS test server`). Агент не выполняет commit/push автоматически. После просмотра новых изменений:

```bash
git add .
git commit -m "Document Backend integration and refactoring plan"
git push -u origin main
```

Инфраструктурные изменения проверяйте на тестовых проектах; изменения архитектуры сопровождайте описанием границ доверия и восстановления.
