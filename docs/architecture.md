# Архитектурные представления Ocean ZFS

Overview, Sequence и ERD описывают **целевую архитектуру Planned**. Class Diagram отражает классы тестового v0.1. Фактический объём: [implementation.md](implementation.md). Решения и границы доверия: [Ocean ZFS](architecture/storage/ocean-zfs.md). Каждый Mermaid source хранится отдельно.

## 1. System Overview

Рекомендуемый строгий доступ идёт через файловый модуль существующего Backend на Storage Server. NFS — сравниваемый вариант для доверенных Nodes, не параллельно обязательный транспорт.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/overview.mmd]]

[Исходник Mermaid](diagrams/overview.mmd).

## 2. Sequence Diagram

Запуск в выбранной директории включает Directory Lock, проверку grant, state restore и editor save barrier. Ошибка подготовки не позволяет освободить Lock, пока старый writer не fenced.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/sequence.mmd]]

[Исходник Mermaid](diagrams/sequence.mmd).

## 3. Class Diagram

Классы Python v0.1: Server получает Service, Service владеет metadata connection и открытыми Tree/grant roots, использует ControlClient. Workspace использует HTTPS Client. Привилегированный ZFS executor работает отдельным процессом.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/classes.mmd]]

[Исходник Mermaid](diagrams/classes.mmd).

## 4. ER Diagram

Концептуальная модель метаданных Planned, не схема миграции выбранной СУБД. `native_session_id` nullable до запуска, `node_id` nullable вне active state; native ID не уникален глобально. WorkspaceGrant относится к одной Session и одному Node; Session может иметь много исторических grants/поколений, но только один текущий writer epoch. Ограничение уникального active owner и конфликтов предок/потомок обеспечивается транзакционной политикой Backend, не одним FK.

![[Projects/Linux/Ocean/ocean-zfs/docs/diagrams/erd.mmd]]

[Исходник Mermaid](diagrams/erd.mmd).

`Project` имеет ровно одну актуальную `StorageBinding` после Provisioning; в промежуточных/ошибочных состояниях привязка может отсутствовать. `committed_generation_id` nullable и проверяется как поколение именно данной Session через составной FK/transaction constraint при реализации. `directory_id` — ссылка на логическую идентичность каталога в файловой системе, не FK на несуществующую таблицу. `CheckpointGeneration` immutable после публикации. Owner/User — внешняя для этой подсистемы сущность Backend; её существующая схема неизвестна.
