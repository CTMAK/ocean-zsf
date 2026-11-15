# Архитектура Ocean ZFS v0.1

Состояние на 15.11.2026: Storage v0.1 и scoped контракты реализованы;
Backend с PostgreSQL работает отдельно на .93, Node — на .92.
Актуализация документации не меняет Storage RPC/DDL. Новые RPC проверены на основном Docker
Node 9443. Podman trial 9444 не обновлялся, его прежние испытания не подтверждают
новый контракт. Границы локальных/VM-проверок: [отчёт](test-report.md).

## 1. Обзор системы

Service проверяет Backend либо scoped Node identity, сериализует допуск записей,
grants и fencing. ControlClient обращается к отдельному root executor через
Unix socket. Файлы браузера проходят через Backend File API; агентские байты
идут через scoped FUSE напрямую к Storage, без транзита через Backend.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/overview.mmd]]

[Исходник Mermaid](diagrams/overview.mmd).

## 2. Диаграмма последовательности

Grant и результат create фиксируются одной SQLite-транзакцией. Renewal состоит
из Storage renew и Node lease_update; очистка staging допускается только после
durable checkpoint ACK. Directory Lock и reservations Backend реализованы в PostgreSQL; server fencing
действует независимо от них. Схема ниже показывает test-v1 checkpoint путь.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/sequence.mmd]]

[Исходник Mermaid](diagrams/sequence.mmd). [Механизм grants](mechanisms/grants.md).

## 3. Диаграмма классов

Server агрегирует внедрённый Service; Service создаёт и закрывает Tree корней
grants, использует внешний ControlClient. Workspace использует Client. Функции
JSON-диагностики находятся в diagnostics.py; отдельного класса logger нет.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/classes.mmd]]

[Исходник Mermaid](diagrams/classes.mmd).

## 4. Диаграмма сущностей и связей

Показаны семь реальных таблиц SQLite из Service.__init__. Пунктирные связи —
логические ссылки, **SQL FOREIGN KEY не объявлены**. Связь sessions.generation
с generations nullable и проверяется Service/CAS; epoch хранится в sessions,
не в grants. Текстовые PK не имеют явного NOT NULL в DDL SQLite; допустимые
идентификаторы обеспечивает Service. Дополнительных UNIQUE constraints нет.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/erd.mmd]]

[Исходник Mermaid](diagrams/erd.mmd). binding, policy, manifest, refs и response
сериализованы в JSON. grants содержит hash token; grant_operations временно
содержит приватный recoverable результат. Реальный token на схеме не показан.

## Решения и границы доверия

- Backend CN имеет административную роль; Node не получает этот certificate.
- Scope/Node CN/token, текущий epoch, TTL и writer phase проверяются Storage.
- Общий RLock обеспечивает барьер старых RPC перед revoke ACK; нет обещания
  общей транзакции SQLite и файловой системы либо распределённой транзакции Node.
- SQLite WAL/FULL и fsync generations не заменяют независимый backup/HA.
- Restart Storage отзывает grants. Tombstones не позволяют повтору create
  воскресить прежний доступ; Node сохраняет staging при неизвестном исходе.
- Будущая миграция metadata и смена транспорта описаны отдельно и **Планируются**.

[Фактический контракт](implementation.md), [подготовка Backend](backend-preparation.md),
[план рефакторинга](backend-refactoring-plan.md), [целевая архитектура](architecture/storage/ocean-zfs.md).

## Сохранённые целевые представления — Планируется

Прежние источники сохранены отдельно; это концепции, а не состояние установленного
стенда. Приватные пространства имён, полный интерактивный цикл и независимая
репликация из этих схем **Планируются**.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/overview-planned.mmd]]

[Целевой обзор](diagrams/overview-planned.mmd).

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/sequence-planned.mmd]]

[Целевая последовательность](diagrams/sequence-planned.mmd).

Концептуальная модель метаданных — Планируется, не схема миграции выбранной СУБД. `native_session_id` nullable до запуска, `node_id` nullable вне active state; native ID не уникален глобально. WorkspaceGrant относится к одной Session и одному Node; Session может иметь много исторических grants/поколений, но только один текущий writer epoch. Ограничение уникального active owner и конфликтов предок/потомок обеспечивается транзакционной политикой Backend, не одним FK.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/erd-planned.mmd]]

[Исходник Mermaid](diagrams/erd-planned.mmd).

`Project` имеет ровно одну актуальную `StorageBinding` после Provisioning; в промежуточных/ошибочных состояниях привязка может отсутствовать. `committed_generation_id` nullable и проверяется как поколение именно данной Session через составной FK/transaction constraint при реализации. `directory_id` — ссылка на логическую идентичность каталога в файловой системе, не FK на несуществующую таблицу. `CheckpointGeneration` immutable после публикации. Owner/User — внешняя для этой подсистемы сущность Backend; её фактическая схема теперь находится в отдельном ocean-backend/migrations.
Приведённая planned ERD сохранена как историческая концепция, не DDL Backend.

## Эксплуатация и сопровождение

JSON diagnostics содержат UTC timestamp, level, service, event, duration_ms,
code и применимые IDs. trace_id связывает сценарий, operation_id — конкретную
операцию. Ни журналы, ни inventory не заменяют durable intents и fencing ACK.

[Эксплуатация](operations.md), [проверки](test-report.md), [Git](diagrams/git.md).
Рендеринг Mermaid и отображение .mmd-встраиваний в Obsidian не подтверждены;
текстовая публикация и проверка объявлений не равны рендерингу.
