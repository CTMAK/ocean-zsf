# План рефакторинга Ocean ZFS после появления Backend

План от 04.11.2026 сохранён как roadmap. На 15.11 Backend, identity, scope locks,
реестр и orchestration уже реализованы отдельно; удаление вложенного дубля Backend
выполнено. Декомпозиция Storage Service, миграция его metadata и оптимизации
ниже не считаются автоматически выполненными. [Состояние](architecture.md).

Статус: **Планируется — план для согласования, рефакторинг не выполнен**.
Дата: 04.11.2026. Основание: тестовый v0.1 и запрос пользователя.
Текущий реализованный контракт: [implementation.md](implementation.md).
Подтверждённые проверки: [test-report.md](test-report.md).

Цель: сделать Ocean ZFS компактной storage-подсистемой с ясным контрактом для собственного Backend. Сначала определить ответственность и сохранить корректность, затем оптимизировать измеренные узкие места. Число строк файла само по себе не является критерием качества.

## 1. Условия начала

У Backend должны появиться стабильные Project ID/Session UUID, проверка пользовательских прав и сервисная идентичность для обращения к Storage. Контракт Node Agent должен описывать prepare/start/stop/quiesce, доставку grant и подтверждение остановки писателей. Полноценный Frontend не обязателен: первые сценарии выполняются интеграционным тестом.

Не менять уже принятые решения: отдельный dataset проекта, проектная `.agents`, нативные форматы сессий, один контейнер на активную сессию, Directory Lock на всю сессию и Editor Lock на turn. Backend не управляет удалённым Docker Engine: локальными mounts/контейнерами управляет Node Agent.

## 2. Границы ответственности Планируется

| Участник | Что принадлежит ему после интеграции Планируется |
|---|---|
| Backend | Пользователи, права, бизнес-сущность проекта, каталог сессий, agent/native ID и версии, UI-статусы, orchestration, барьеры редактора и Directory Lock |
| Ocean ZFS | Физические dataset bindings/GUID, квоты, файловые операции, серверное enforcement grant/epoch/writer phase, committed state generations, snapshots, storage lifecycle journal и backup |
| Node Agent | Локальные mounts и namespace, контейнер, staging native state, остановка writers, checkpoint/restore адаптеры и отчёт о выполнении |

Backend решает, кому разрешена операция; Storage независимо проверяет выданное разрешение и не принимает commit от устаревшего writer. Нельзя удалить storage-side fencing вместе с дублирующей бизнес-логикой. Запись в metadata DB Backend сама по себе не отзывает уже выданный сетевой доступ.

Источник истины для бизнес-прав — Backend. Storage возвращает физический binding/ref и его версию; Backend сохраняет ссылку на этот ресурс. Ни одна сторона не должна молча менять чужую модель или выводить разрешение только из UID/IP вычислителя.

## 3. Сначала зафиксировать baseline и контракт — P0, Планируется

1. Зафиксировать v0.1, текущее metadata schema и существующие project/session/snapshot refs. Сделать проверяемый backup до миграций, включая независимое сохранение ключей.
2. Описать версионируемый storage contract: request/operation IDs, авторизация, expected revision/generation, binding version, epoch, сроки, retries и ошибки. HTTP endpoint style выбрать после этого; замена RPC на REST сама по себе проблему не решает.
3. Связать Backend с Storage через отдельный client/interface. Backend не обращается к ZFS CLI или локальной SQLite Storage напрямую.
4. Добавить contract tests Backend↔Storage↔Node Agent с fake harness до интеграции реальных CLI. Сохранить существующие security regression и VM smoke tests.

Критерий завершения: один сценарий проходит через настоящий Backend — создать проект → разрешить рабочую папку → запустить test container → сохранить checkpoint → отозвать доступ → resume в новом контейнере.

## 4. Разделить Service без смены поведения — P0, Планируется

Рекомендуемое внутреннее разбиение одного приложения, не новых микросервисов:

```text
ocean_zfs/
  service.py       # Планируется: тонкий facade и координация операций
  api/             # Планируется: transport, validation, service identity
  metadata/        # Планируется: schema, migrations, repositories, journal
  projects/        # Планируется: provisioning и lifecycle storage resources
  access/          # Планируется: grants, scope, epochs, revoke/drain, phase
  checkpoints/     # Планируется: ingest, manifests, commit/CAS, restore, GC
  snapshots/       # Планируется: snapshot policy и recovery references
  backups/         # Планируется: catalog, export/replication, verification
```

Существующие `Tree`, `Client`, `ControlClient`, `ZFS` сначала оставить за текущими интерфейсами. Переносить по одному направлению, начиная с metadata repositories и checkpoint storage. Не менять одновременно transport, формат данных, блокировки и структуру пакета.

Общую сериализацию сохранить до отдельного этапа конкурентности. Разрезание файла не даёт права разбить один revoke/commit барьер на независимые несогласованные locks. Facade координирует операции, а не содержит всю SQL и файловую реализацию.

Критерий завершения: прежний API и persisted данные совместимы, security tests и VM scenarios проходят, природа ошибок/retries не изменилась. Не назначать произвольный предел строк вместо проверки ответственности модулей.

## 5. Убрать дублирование Backend metadata — P0, Планируется

SQLite в текущем Storage локальна: она не является нативной БД агента и не открывается через NFS. Сам факт появления Backend не делает её автоматически лишней.

| Текущие данные | Направление изменения Планируется |
|---|---|
| Бизнес-состояние проекта/сессии, agent type, native ID/version | Основная запись в Backend; совместимые сведения для восстановления остаются в immutable manifests |
| Dataset name/GUID, storage generation, provisioning/deletion progress | Минимальный локальный registry/journal Storage; Backend получает ref/status/version |
| Grant scope, Node identity, epoch, revocation, current writer phase | Enforcement на Storage, команда выдачи/отзыва приходит от Backend |
| Current committed generation и CAS state | Storage; Backend хранит ссылку и отображаемый статус, не назначает поколение успешным до durable ACK |

Возможная модель: `storage_projects`, `state_streams`, `grants`, `generations`, `operations` — названия Планируется, не готовая новая схема. Выбирать SQL/SQLite или другое durable хранилище после описания требований; не переносить живой control-state в JSON только ради отказа от SQL.

Миграция: versioned schema → копия и dry run → сопоставление старых IDs/refs → проверка generations/manifests → maintenance/fencing → переключение → проверка → сохранение rollback window. Не удалять старые таблицы, backup и keys до успешной сверки. При rollback отозвать новые grants: возврат старой БД не должен возродить старого writer.

Критерий завершения: один владелец каждого бизнес-поля, явные storage refs и проверенное восстановление после прерывания миграции. Нативные форматы и UUID сессий не меняются.

## 6. Пересмотреть файловый транспорт — P0, Планируется

Собственный FUSE не считать окончательно выбранным только потому, что есть прототип. Backend управляет жизненным циклом файлового доступа независимо от транспорта; data plane не обязан проксировать каждый байт через бизнес-процесс Backend.

| Вариант Планируется | Когда рассматривать | Что требуется доказать |
|---|---|---|
| NFSv4 с ограниченной серверной политикой | Worker доверенный, важна зрелая файловая семантика | Допустимый host blast radius, namespace, UID/auth policy, stale handles и реальный fencing |
| Scoped gateway и FUSE client | Нужно server-side ограничение worker выбранной областью | POSIX-совместимость, отсутствие scope escape, отзыв handles, performance и стоимость сопровождения |
| Другой зрелый filesystem gateway | Есть подходящий готовый компонент | Сначала его реальные scope/auth/revocation возможности и лицензия, затем сравнение на том же workload |

Mount подготавливает Node Agent в приватном mount namespace, контейнер видит `/workspace` и отдельно разрешённые RO config/utilities. Root worker потенциально видит ресурсы контейнера при любом из этих вариантов; смена места mount не защищает выданную область от самого хоста. Storage policy должна ограничивать доступ вне разрешённой области.

Общий NFS export с bind mount контейнера не доказывает ограничение worker. В то же время для работы с подпапкой необязательно монтировать весь проект: решающим остаётся серверное разрешение и его проверенная граница. Если принимается trusted-worker режим, явно зафиксировать это ограничение.

Критерий завершения: согласованы threat model и transport decision с измерениями. До этого не расширять FUSE в полноценную собственную файловую систему и не обещать совместимость со всеми development tools.

## 7. Оптимизация только после измерений — P1, Планируется

Собрать baseline: p50/p95/p99 read/write/stat/readdir/fsync, число RPC и TLS handshakes, CPU/RAM обеих VM, bytes transferred, throughput, lock wait/fence duration и checkpoint/backup lag. Workloads: Git checkout/status/commit, выбранные npm/pip/build проекты, мелкие файлы, большие binaries и несколько непересекающихся сессий. Сравнивать одинаковые данные/нагрузку до и после изменения.

Рекомендуемый порядок оптимизаций:

1. **Соединения:** connection reuse/pooling вместо нового handshake для каждой операции, если замеры подтверждают его стоимость. Сохранять mTLS identity и привязку Node/grant.
2. **Передача данных:** заменить full-file base64 в JSON на bounded streaming/ranged reads и staged uploads. Лимиты, квоты, cancellation, atomic publication, checksum, revision/CAS и durable ACK сохраняются. Успех отправки chunk не равен commit файла.
3. **Metadata round trips:** объединённые stat/readdir+attributes, bounded cache и invalidation по generation/phase. Отзыв разрешения не должен зависеть от устаревшего cache entry.
4. **Буфер клиента:** ограничить общую память, использовать локальный spool и явно сохранять dirty state при ошибке flush. Определить порядок восстановления и конфликтов; не выгружать старые dirty данные после нового epoch.
5. **Конкурентность:** заменить global lock только после модели project/grant locks и drain. Независимые проекты работают параллельно; revoke закрывает admission и ждёт старые mutations, а backup/migration берут необходимые барьеры в фиксированном порядке.
6. **ZFS/control overhead:** кешировать проверенные физические сведения только при доказанном bottleneck и безопасной invalidation. Не кешировать разрешение Node вместо его проверки. Storage properties менять отдельными benchmark-обоснованными решениями.

Критерии задаются по фактической нагрузке и SLA; численные latency/RPO/RTO пока неизвестны. Оптимизация принимается, если даёт измеримый выигрыш без потери изоляции, durability и корректности повторов.

## 8. Интеграция lifecycle и эксплуатация — P1, Планируется

- Backend запускает provisioning/recovery/delete через operation journal. Повтор запроса с тем же ID не создаёт второй ресурс; неизвестный исход сначала проверяется.
- Для turn: freeze editors → разрешённые pending saves → durable save barrier → agent phase → stop/drain всех writers → reload/revision refresh → browser phase. Проверять несколько вкладок и фоновые subprocesses.
- Для сессий: local staging, versioned harness adapter, корректный SQLite backup/quiesce, immutable generation, проверка checksum, resume на новом Node. Реальные Codex/Claude/DeepSeek проверяются каждый отдельно.
- Backup: независимый сервер/площадка и admin identity, incremental replication, catalog+metadata+keys recovery, bounded retention, alerts и регулярные restore drills. Вторая VM на том же компьютере не выполняет физическую независимость.
- Отдельно согласовать restore отдельного файла/проекта, атомарное переключение binding generation и инвалидирование старых grants. Не делать destructive rollback основным пользовательским путём.
- Убрать test CA и временные Backend credentials с worker; продумать ротацию сертификатов, secret/key store, audit без содержимого файлов и resource limits служб.

## 9. Проверки перед переключением — P0/P1, Планируется

Contract/regression tests дополняются сценариями: Backend restart/timeout, Storage restart, потерянный ACK, replay старого epoch, два Node с одной сессией, Node/network partition, rename/symlink/inode races, ENOSPC во время fsync/checkpoint, dirty client cache после revoke, падение между FS и metadata commit, interrupted schema migration и восстановление из backup без исходного primary.

Отдельно сравнить семантику выбранного транспорта: exec, permission bits, atomic rename/replace, открытые handles, locks, mmap, file watchers и допустимые links. Разрешение symlinks/hardlinks требует новой доказанной scope policy; просто снять текущие запреты недостаточно.

Критерий приёмки: старый writer не может зафиксировать новые данные после подтверждённого fence; подтверждённый checkpoint восстанавливается; конфликтующая browser/agent запись не теряется молча; восстановление не требует предположения, что старый primary уже выключен.

## 10. Вопросы до начала реализации плана

1. Какие Backend API, metadata DB и service identity приняты?
2. Worker считается доверенным сервером или потенциально скомпрометированным участником?
3. Какой filesystem/POSIX subset и реальные project workloads обязательны?
4. Допустимы ли записи по действующему короткому lease до TTL при потере Backend, либо нужен немедленный fail-closed барьер? Где хранится авторитетный epoch и как обрабатываются clock jumps?
5. Какие SLA, пределы размеров, количество сессий и failure domains нужны?
6. Кто владеет key escrow, внешним backup и разрешением на окончательное удаление?

Порядок реализации после согласования: контракт и baseline → структурный рефакторинг → metadata ownership/migration → решение о транспорте → измеренные оптимизации → lifecycle/failure tests → ограниченное включение через Backend. HA и новые физические storage hosts проектируются отдельно при подтверждённой потребности.

## Уточнение 05.11.2026 — ограниченная подготовка выполнена

До общего рефакторинга отдельно реализованы grant.create/result idempotency,
согласованный lease update, Node inventory и JSON diagnostics. См.
[подготовительный контракт](backend-preparation.md) и [новые проверки](test-report.md).
Это не выполнение разделов миграции metadata, декомпозиции Service, смены
транспорта или внедрения Backend; остальной план сохраняет статус Планируется.
