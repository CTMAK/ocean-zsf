# Ocean ZFS v0.1 — результаты испытаний

Текущая регрессия 15.11.2026: **33 unit tests PASS**, выполнена pre-push hook.
Backend и Node уже работают отдельными сервисами; локальная проверка Storage
не является повтором VM/ZFS испытаний ниже. [Текущая архитектура](architecture.md).
Ниже сохранены датированные исторические прогоны и их собственные ограничения.

Дата: 04.11.2026. Проверки выполнялись на локальной машине и настоящих Ubuntu VM. Это функциональные/security regression tests прототипа, не production certification и не нагрузочный benchmark.

## Среда

| Узел | Подтверждённое состояние |
|---|---|
| Ocean-zfs, 192.168.1.90, VMID 105 | Ubuntu 24.04, 2 vCPU, 2 GiB RAM; после reboot kernel 6.8.0-147-generic, userspace/module OpenZFS 2.2.2-0ubuntu9.5 |
| Test disk | Новый SCSI-диск 32 GiB, serial ocean-zfs-data, `/dev/disk/by-id/scsi-SQEMU_QEMU_HARDDISK_ocean-zfs-data`; системный диск не форматировался |
| Pool | oceanpool, single-disk, ONLINE; scrub repaired 0B, 0 errors |
| Службы | ocean-zfs-executor и ocean-zfs active, snapshots timer active; mTLS API 192.168.1.90:8443 |
| Ocean-agent-worker, 192.168.1.92 | Docker, Python storage client, python3-fusepy/libfuse2, fuse3; full Node Agent отсутствует |
| Контейнер | python:3.12-slim, проверенный digest sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30 |

## Локальные регрессионные проверки

`python3 -W error::ResourceWarning -m unittest discover -v`: **25 PASS**. Проверены CAS revisions, traversal/symlink/hardlink/special-file denial, overlapping locks, sibling prefix, node certificate/token binding, writer phase, revoked/expired grants, restart invalidation, single authority flock, pinned config allowlist, checkpoint CAS/idempotency/orphan reconciliation/tamper, soft delete preconditions, ENOSPC до replace, metadata backup quiesce и отказ операций при отсутствующем dataset mount (без fallback на системный диск).

Эти тесты используют обычную локальную FS и FakeControl; они не доказывают работу ZFS. Настоящие ZFS проверки ниже выполнялись отдельно.

## Между VM: tests/smoke_remote.py

**11 сценариев PASS** в финальном прогоне:

1. mTLS readiness и доступность ZFS root.
2. Создание отдельных encrypted project/state datasets с GUID, quotas и initial structure.
3. Запрет Node administrative API, traversal за grant root и overlapping grants.
4. FUSE mount только Backend/API, без соседнего Frontend.
5. Python в Docker читает source через FUSE и пишет result.txt в настоящий ZFS. Контейнер без сети/capabilities, read-only root, отдельный tmp, отдельные config/utilities RO и agent-state RW mounts.
6. Git init/add и два коммита в синтетическом проекте через FUSE. Основной репозиторий Ocean не коммитился.
7. Durable checkpoint и отказ старому grant после revoke.
8. Resume JSONL и SQLite под новым epoch; SQLite создана локально на Node, скопирована через Backup API, после restore прошла integrity_check.
9. Snapshot pair и read-only recovery clone.
10. Реальный ZFS refquota отклонил запись несжимаемых данных, прежний файл сохранился.
11. Soft delete → undelete → подтверждённый purge отдельного disposable quota project.

Финальный retained fixture: `smoke-d4b38238ec5d`, session `24964bd1-c987-46e0-af91-85ffbf5a9a21`, snapshot `c8c7e558-b4ed-4039-bd27-204a25e6683c`. Предыдущие smoke datasets/read-only clones оставлены для осмотра и занимают место; это не пользовательские проекты.

## Резервное копирование, restore и restart

Backup UUID `20261104-0000-4000-8000-000000000001`:

- Под server lock подготовлены snapshot pairs и SQLite metadata copy.
- Создан encrypted full-stream bundle в `/var/lib/ocean-zfs-exports/<UUID>/`.
- Скопирован на worker в `/var/lib/ocean-zfs-backups/<UUID>/`; **12/12 SHA-256 проверок PASS** (10 project/state streams + catalog + metadata).
- С worker возвращён в отдельный restore-check каталог Storage VM. Выполнен raw receive обоих datasets финального smoke-проекта, загрузка отдельно сохранённых keys, проверка result.txt, двух native files, SQLite state и metadata integrity. Live bindings не менялись; временный receive namespace удалён.
- В первом recovery drill обнаружен повторный mount уже смонтированного ZFS dataset; verifier исправлен, повторный drill PASS.
- Storage VM перезагружена. Pool импортирован, managed encryption keys доступны, project/state datasets mounted, обе службы и timer active. Kernel/module/userspace после reboot совместимы. Сетевой API после reboot проверен через worker: ready и live отвечают успешно.

Это backup на другую VM того же физического компьютера; отказ гипервизора/физического диска не покрыт. Dataset keys в bundle не включены; независимый key escrow не настроен.

## Границы результата

Нет испытаний реальных Codex/Claude/DeepSeek, npm/pip со ссылками, больших файлов, long-running load, нескольких физических storage hosts, сетевого partition под write load, независимой площадки и HA. Прототип нельзя считать реализацией всех Планируется возможностей исходной архитектуры.

Временные Backend credentials удалены с worker после проверки, постоянная административная копия остаётся только на Storage Server. Node certificate сохранён; отсутствие контейнеров и FUSE mounts после теста проверено. Secrets не помещались в репозиторий/Obsidian.

## Подготовка Backend — проверка 05.11.2026

Реализованы JSON diagnostics/trace, durable grant.create/result, идемпотентный
Storage renew, scoped grant.lease, Node session.lease_update и GET /v1/inventory.
Контракт: [backend-preparation.md](backend-preparation.md).

Локально: Storage 33 tests, Node 43 tests с -W error::ResourceWarning — PASS.
FakeControl/runtime проверки не являются испытаниями OpenZFS/Docker/FUSE.
Покрыты concurrency/retry/conflicting payload, потерянный/игнорируемый ответ,
отказ транзакции, реальный выход subprocess до/после SQLite COMMIT, restart
с fencing старого результата, expiry/revoke, задержанный lease response,
wall-clock rollback и monotonic expiry, Pending/OutcomeUnknown, сохранение
staging, отсутствие секретов в diagnostics и авторизация inventory handler.
Clock jumps и crash boundaries моделировались локально; часы VM не менялись.

На VM обновлены Storage API/executor и основной Docker Node 9443; код клиента
на worker и административный runner также обновлены. Предыдущий код сохранён
в /opt/*-before-backend-preparation-20261105. Конфиги/credentials не переносились.
Podman trial 9444 не обновлялся; его новые RPC этим отчётом не подтверждаются.

На настоящих mTLS/Docker/FUSE/ZFS выполнен tests.smoke_vm --backend-preparation:
два epoch, native JSONL/SQLite, grant retry/lookup, renew/update и повтор ACK,
inventory, turn/quiesce/checkpoint/durable ACK/finish/revoke и restore в новом
контейнере. Первый запуск сразу после start службы получил ConnectionRefused
до окончания reconciliation; повтор после готовности прошёл. Ошибка не трактовалась
как результат mutation и не создала fixture.

Отдельный tests.lease_vm: после согласованного renewal контейнер пережил исходный
TTL и штатно сохранился; Storage-only renew не обошёл исходный Node deadline;
revoke между renew/update привёл к RecoveryRequired и writers_stopped=true.
Все grants тестов отозваны. Новые и прежние проекты/аварийные staging сохранены.
Fixture коротких TTL: lease-test-8bd80f982784; recovery sessions:
13d7a3cd-4d96-4524-9510-8230b039be57 и 04a1a434-15f3-407b-9583-297f4672076f.
Примеры успешных lifecycle fixtures: node-test-f2eca4641d23,
node-test-314d62635a10. Повтор runner создаёт собственную новую fixture.

Не проверялись в этом этапе: SIGKILL служб на VM с активным новым grant,
реальное изменение часов VM, физическая потеря питания/диска, HA и load tests.
Исторические отказные испытания ниже/выше относятся к прежнему контракту и не
подменяют новые проверки. Потеря ответа моделируется retry после игнорирования
результата, а не перехватом и обрывом TCP ACK на стенде.

Same-container resume, реальные harness и интерактивный writer barrier,
recovery-import, production credential protection/retention, Backend DB/locks
и scheduler остаются открытыми. Commit/push не выполнялись.

## Актуализация архитектуры после публикации подготовительного этапа

Сверены текущие Python-типы, SQL DDL, API, deployment и новые grant/lease/inventory
механизмы. Архитектура отделяет уже реализованный прототип от Backend и целевых
изменений «Планируется». Исторические испытания не объявлены повторно выполненными.
В этом запуске документации службы и VM не изменялись, runtime не мигрировал.

Проверены локальные ссылки и единые источники диаграмм, соответствие полей ERD
реальным SQLite-таблицам и отсутствие вымышленных SQL FK. Русские подписи Git PNG
сохраняют исходные имена refs, авторов и сообщения коммитов. PNG сгенерированы,
имеют ненулевой размер и декодируются Pillow. Локальная среда не содержит
Mermaid CLI/парсера: автоматический разбор и рендеринг Mermaid не подтверждены.
Поддержка .mmd-встраиваний интерфейсом Obsidian не проверялась; формат сохранён.

Публикация документации выполняется через MCP в существующие
Projects/Linux/Ocean/ocean-zfs/ и Projects/Linux/Ocean/ocean-node-agent/.
Фактическая полнота подтверждается обратным чтением текста и PNG; локальная
точка синхронизации сохраняется только после проверки всего набора публикации.
Новые изменения документации в этом запуске не коммитятся автоматически.
