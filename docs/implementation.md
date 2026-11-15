# Ocean ZFS v0.1 — реализованный контракт

Срез интеграции на 15.11.2026: Backend .93/PostgreSQL и Node .92/Docker
реализованы отдельно; дубли исходников Backend удалены. Storage RPC и schema
этой актуализацией не менялись. Текущая регрессия — 33 unit tests; датированные
VM/ZFS результаты ниже не объявляются повторно выполненными.

Статус: **тестовый прототип**, 04.11.2026. Целевая архитектура шире текущей реализации; этот документ определяет фактические возможности пакета `ocean_zfs`.

## Компоненты и доверие

`server.py` принимает HTTPS RPC, требует TLS 1.3 и клиентский сертификат тестового CA. `Service` сериализует mutations, grants и revoke одним RLock. SQLite metadata локальна, WAL + synchronous FULL; межпроцессный flock не допускает две authority на одной БД. Перезапуск отзывает все grants.

`executor.py` — root-служба в host mount namespace. JSON через Unix socket, SO_PEERCRED проверяет API UID/root. Разрешены health/create/snapshot/snapshot-delete/clone/purge внутри ограниченного dataset subtree. Нет произвольных shell-команд или клиентских mountpoints. API работает непривилегированным пользователем. Root executor остаётся в namespace хоста, чтобы новые mounts были видны API.

Backend certificate `CN=ocean-backend` — привилегированная сервисная идентичность, утверждающая user/project authorization. Пользовательский login/RBAC Ocean здесь не реализован. Node certificate `ocean-node-*` действует только с grant token, связанным с CN. Компрометация worker открывает его active grants и прочитанные байты, но не административный API. Backend credentials нельзя постоянно хранить на недоверенном worker: они используются там временно для smoke test.

## Dataset и состояние

```text
oceanpool/ocean/users/<owner-id>/
  projects/<project-id>          /srv/ocean/projects/<project-id>
  session-state/<project-id>     /srv/ocean/session-state/<project-id>
```

Листы: lz4, recordsize=128K, atime=off, POSIX ACL, xattr=sa, sync=standard, dedup=off; нет автоматических NFS/SMB exports. Encryption aes-256-gcm, отдельные root-only raw keys project/state в `/etc/ocean-zfs/keys`. Это лабораторный key store, не KMS. Executor при запуске загружает ключи managed encryption roots и монтирует datasets.

Явные квоты в байтах: project refquota=live и quota=total; state quota/refquota=state. Создание idempotent по project ID/owner/квотам, Provisioning→Ready, initial structure `.agents` и baseline snapshot. Display name не используется в storage paths; удалённый ID не переиспользуется.

State: `<session UUID>/generations/<generation UUID>/native-state/`, manifest содержит native ID, agent/version, epoch и hashes. Входные файлы — base64 mapping, архивы не распаковываются. Только quiesced checkpoints: Node обязан остановить writers/использовать SQLite Backup API. Сервер проверяет байты и порядок публикации, но не может доказать честность заявления о quiesce.

Сначала fsync файлов/каталогов и atomic generation rename, затем SQLite commit ссылки. Retry после потерянного ACK и orphan после rename до DB commit сверяются по manifest/hashes. Старое committed поколение сохраняется при ошибке. Рабочая SQLite/WAL агента живёт локально на Node, не открывается сервером по сети.

## RPC API

`POST /v1/rpc`, JSON `{"operation":"...","data":{...}}`. Ответ `{"result":...}` либо `{"error":{"code":"...","message":"..."}}`. Body до 24 MiB; файл/полный checkpoint до 16 MiB. CLI: `python3 -m ocean_zfs.client --config <private.json> <operation> --data @request.json`.

| Роль | Операции | Поля |
|---|---|---|
| Доверенный mTLS client | `live` | Версия процесса |
| Backend | `ready`, `project.list/get` | project_id где требуется |
| Backend | `project.create` | project_id, owner_id, quotas: live/total/state |
| Backend | `project.delete/undelete/purge` | Для purge confirmation=project_id, сначала soft delete |
| Backend | `file.read/list/stat/write/mkdir/remove/rename/chmod/utimens` | project_id, относительный path; write требует expected_revision (null для нового) |
| Backend | `grant.create` | project_id, directory, session_id, node_cn; новая сессия: native_session_id, agent_type, harness_version; optional config_paths, operation_id, ttl_seconds 1..3600, default 300 |
| Backend | `grant.result` | operation_id; только результат активного create |
| Node | `grant.lease` | grant_id/token; session/epoch/expiry/remaining_seconds |
| Backend | `grant.phase/renew/revoke` | grant_id; browser/agent phase; revoke ACK — server fence |
| Node | `workspace.*` файловые операции | grant_id, относительный path, Bearer token |
| Node | `grant.config` | Pinned allowlist explicit `.agents` files |
| Node | `checkpoint.commit` | grant_id, generation_id, expected_generation, consistency=quiesced, files |
| Node | `checkpoint.restore` | grant_id → committed manifest/files |
| Backend | `snapshot.create/clone/delete` | Snapshot UUID; clone: recovery_id; delete: confirmation=snapshot UUID |
| Backend | `backup.prepare` | Backup UUID, отсутствие всех active grants |

Write content — base64, ordinary Unix mode optional. Ревизия — SHA-256 содержимого; atomic replace/fsync до ACK. Rename с заменой файла требует expected_target_revision. Directory replacement не поддерживается. Rename/remove топологии, пересекающей grant, запрещены.

## Ограниченный mount и фазы записи

`python3 -m ocean_zfs.mount --config <private mount.json> <mountpoint>` работает на worker foreground. Config: Client URL/cert/key/CA, token, grant_id; mode 0600. Будущий Node Agent управляет lifetime/cgroup. Docker получает bind только FUSE mount выбранной папки.

Directory Lock охватывает пересекающиеся папки, один session UUID имеет один active grant и монотонный epoch. Default browser phase: Node читает, но не пишет. Backend переводит в agent после save barrier; server запрещает browser mutations в этой области. Полный протокол вкладок не реализован. Общая сериализация обеспечивает drain старых операций до revoke ACK.

Пути: pinned directory FDs, O_NOFOLLOW, запрет traversal, `.zfs`, special files, hardlinks и другого filesystem device. Деревья изменяются только через API; внешние mounts/писатели запрещены. Workspace не открывает `.agents`; grant.config выдаёт pinned allowlist. Node подключает config/utilities отдельными RO mounts.

## Ограничения

- FUSE — POSIX subset: нет symlinks/hardlinks, полного locking/mmap контракта, unlink/rename открытых файлов и directory replacement. Открытые файлы буферизуются на Node; durable save только после успешного flush/fsync. Quarantine dirty cache после ошибок — будущая ответственность Node Agent, workflow ещё не реализован.
- До 16 MiB на файл/checkpoint. Streaming больших Office/binaries отсутствует. Npm/pip workloads с symlinks не подтверждены.
- Python stdlib HTTP server — для закрытого стенда; нет production DoS-hardening, security audit, load testing.
- Нет запуска настоящих Codex/Claude/DeepSeek: проверены Python, Git, синтетические JSONL/SQLite. Harness adapters/credentials/resume конкретных версий — отдельная интеграция.
- Clone read-only позволяет проверять/вручную восстанавливать файлы. Автоматическое переключение live dataset, transfer между storage hosts и UI file history остаются Планируется.
- Scheduler: idle проекты, последние 96 собственных snapshots. Active grants/holds/clones могут нарушать лимит/RPO. Backup snapshots не затрагиваются. GC generations/orphans и внешняя retention не реализованы.
- Backup: full raw streams + metadata + hashes, без keys. Нет автоматической incremental replication. Purge удаляет live datasets, но не backup и не keys. Нет production HA и независимой физической backup-площадки.

## Подготовительный этап Backend — 05.11.2026

Добавлены grant.create с data.operation_id, Backend-only grant.result,
идемпотентный grant.renew с session/epoch/operation_id и scoped grant.lease.
JSON diagnostics и необязательный trace_id совместимы с прежними RPC.
Новые таблицы grant_operations/renew_operations не являются общим RPC journal.
Recoverable token временно хранится в приватном результате операции; grants
по-прежнему содержит hash. Подробности: [подготовительный контракт](backend-preparation.md).
