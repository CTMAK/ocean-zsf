# Ocean ZFS — архитектура файлового хранилища Ocean

Это сохранённое целевое проектирование от 04.11, не текущая схема развёртывания.
На 15.11 Backend/Node и реальные CLI уже существуют; актуальные границы, включая
локальный native resume, описаны в [архитектуре](../../architecture.md).
Промышленная репликация, HA и универсальный checkpoint CLI остаются Планируется.

Дата: 04.11.2026. Статус: **целевая архитектура Планируется; отдельно реализован тестовый прототип v0.1**. Ниже сохранено проектирование, включая ещё не реализованные возможности. Фактический объём: [implementation.md](../../implementation.md); установка: [operations.md](../../operations.md); проверки: [test-report.md](../../test-report.md). Не считать все проектные возможности ниже уже работающими.

Основание: задание пользователя и `Projects/Linux/Ocean/Ocean_Architecture_Context.md` в подключённом Obsidian vault, версия 0.1 от 03.11.2026. Текущее задание уточняет этот контекст: dataset на проект и отдельный Ocean Node Agent для MVP уже приняты. Остальные рекомендации ниже не считаются утверждёнными.

## 1. Назначение и границы ответственности

Ocean ZFS хранит обычные пользовательские файлы, проектные `.agents`, долговременное нативное состояние harness и snapshots. Обеспечивает квоты, контроль целостности блоков и материал для внешних резервных копий. ZFS не является базой авторизации, диспетчером контейнеров или распределённым менеджером блокировок.

| Компонент Планируется | Ответственность | Граница |
|---|---|---|
| Frontend | Выбор проекта/директории, редактор, чат, согласие на удаление | Только Backend API, без NFS и ZFS credentials |
| Backend | Права, File API, Project/Session UUID, Directory Lock, Editor Lock, epochs, операции и аудит | Не управляет удалённым Docker Engine |
| Agent Runtime | Логический модуль Backend: выбор узла, orchestration, адаптеры harness | Не новый микросервис |
| Node Agent | Локальный Docker, staging, mounts, process barriers, checkpoint transfer | Нет административных прав ZFS |
| Storage Server | OpenZFS, локальные файловые операции и ограниченные административные действия | Не принимает произвольные shell-команды и пути от Node |
| Backup Server | Независимая копия, своя ретенция, проверка восстановления | Не синхронный второй писатель |

Для строгого режима рекомендуется разместить файловый модуль Backend рядом с локально смонтированным ZFS на Storage Server. Это вариант размещения существующего Backend, а не обязательный новый сервис. Привилегированные ZFS-операции — узкий локальный исполнитель с allowlist и делегированными правами; File API не запускается как неограниченный root. Если Backend должен жить на другом сервере, защищённый storage-control endpoint потребует отдельного согласования размещения и доверия. Удалённый вызов произвольного `zfs` по SSH не является контрактом приложения.

## 2. Утверждённые инварианты

- Отдельный dataset на проект, стабильные ID пользователей/проектов.
- `.agents` — часть проекта; глобальная пользовательская `.agents` не принята.
- Одна активная сессия — один временный контейнер. Сессия переживает контейнер.
- Backend хранит метаданные и native session ID, нативные форматы сохраняются в ZFS.
- Directory Lock действует всю сессию на выбранную директорию и пересекающиеся предки/потомки; непересекающиеся ветви допустимы. Конфликт запуска отклоняется, без очереди.
- Browser Editor Lock действует во время отдельного turn и серверной передачи права записи.
- Node Agent управляет локальными контейнерами и mount namespace; Backend не подключается к удалённому Docker API.
- Snapshots и независимая резервная копия — разные уровни защиты.

## 3. Dataset Architecture

### 3.1. Рекомендуемая иерархия Планируется

```text
tank/ocean                                  организационный dataset
  users                                    организационный dataset
    <user-id>                              агрегат пользовательских квот
      projects                             организационный dataset
        <project-id>                       dataset файлов проекта, включая .agents
      session-state                        организационный dataset
        <project-id>                       dataset состояний всех сессий проекта
  service                                  служебный dataset без доступа агентов
    catalog                                manifests backup/recovery, журнал reconciliation
    recovery                               временные clones/receive для восстановления
```

Организационные datasets не содержат пользовательских файлов: явные административные mountpoints и `canmount=off`. Листовые dataset монтируются только Storage Server в непубличные пути `/srv/ocean/projects/<project-id>` и `/srv/ocean/session-state/<project-id>`. Путь mountpoint не обязан повторять имя dataset. Автоматического NFS sharing у дерева нет; `sharenfs=off`, exports управляются отдельно только для согласованного NFS-варианта.

Состояния сессий — соседний dataset, не дочерний mount внутри рабочей директории. Поэтому выбор корня проекта не открывает историю всех чатов и не включает её в обычную файловую выгрузку. Initial structure: `Backend/`, `Frontend/`, `docs/`, `.agents/{codex,claude,deepseek,shared,utilities}/`. Это обычные директории, не datasets. Вложенные datasets внутри проекта по умолчанию запрещены: иначе меняются границы snapshots, квот, mounts и backup.

| Вариант хранения сессий | Плюсы | Издержки | Вывод |
|---|---|---|---|
| В проектном dataset, скрытая директория | Простое совместное snapshot | Утечка при workspace=корень, связанная ретенция, rollback затрагивает историю | Не рекомендуется |
| Один общий dataset всех сессий Ocean | Мало datasets | Общая квота/ретенция, тяжёлое восстановление одного проекта, большой blast radius | Не рекомендуется |
| Dataset состояний на проект, каталоги UUID | Изолированное резервирование/квота проекта; число datasets примерно 2× число проектов | Snapshot включает состояния соседних сессий; индивидуальное удаление остаётся в старых snapshots | Рекомендация для MVP |
| Dataset на каждую сессию | Индивидуальные квоты, snapshots, encryption roots и send | Много datasets/snapshots, служебные операции и нагрузка control plane | Пересмотреть при отдельной тарификации/ретенции сессий и после benchmark |

Проект остаётся самостоятельным dataset по принятому варианту B; добавленный sibling dataset состояний — рекомендация, а не замена этого решения. Восстановление проекта и его сессий использует пару snapshot refs с consistency manifest, не предположение об одной общей транзакции файловой системы и БД.

### 3.2. Связь с Backend

Рекомендуемая запись `StorageBinding`: `project_id`, `owner_id`, `storage_server_id`, `pool_id`, `project_dataset_name`, `project_dataset_guid`, `state_dataset_name`, `state_dataset_guid`, `binding_version`, `lifecycle_status`, `policy_version`. Backend — источник актуальной привязки. Свойства `ocean:project-id`, `ocean:owner-id`, `ocean:role` — административные метки для сверки; клиентам менять их нельзя. При несовпадении GUID, владельца или версии — fail closed и reconciliation.

Человеческое название проекта — только metadata. UUID проекта не меняется при переименовании, переносе узла и восстановлении; filesystem GUID после clone/receive проверяется и переобвязывается явно. Пользовательская строка никогда не становится ZFS dataset name. Restore создаёт новый storage generation и увеличивает `binding_version`, инвалидируя старые handles.

## 4. Свойства Storage — Планируется

Это исходные профили для экспериментов, не готовая production-конфигурация. Версии Linux/OpenZFS, CPU, диски, число файлов, размер проектов и интенсивность записи ещё неизвестны. Не создаём dataset на каждый тип файла внутри смешанного проекта.

| Данные | Начальное предложение | Обоснование и проверка |
|---|---|---|
| Код, текст, `.agents` | `compression=lz4`, `recordsize=128K` на dataset проекта | Базовый смешанный профиль; измерить checkout/build, stat/readdir, множество мелких файлов |
| Office | Тот же профиль | Уже сжатые контейнеры документов; отдельно измерить полную перезапись и рост snapshots |
| Крупные бинарные файлы | Сначала тот же профиль; кандидат `recordsize=1M` только для выделенного согласованного binary dataset | Проверить throughput, random overwrite, память, backup amplification; не дробить дерево до подтверждения потребности |
| Архивные session generations | `lz4`, кандидат `128K`; сравнить с `zstd-3` | Хранятся закрытые поколения, важны скорость checkpoint и восстановления; более сильное сжатие оправдать CPU/latency |
| SQLite рабочая | Локальная POSIX FS Node, не NFS | Профиль локального диска зависит от harness; если это локальный ZFS — сравнить recordsize 16K/32K/128K с фактической page size и I/O |
| Другие живые БД | Отдельный design по движку | Пользовательская БД внутри workspace не получает гарантий штатной эксплуатации по сети; остановка/backup API перед согласованным snapshot |

Общие предложения: `atime=off` (если приложению не нужен access time); `acltype=posixacl`, `xattr=sa` для Linux; ACL проверять на реальных create/chmod/rename/restore сценариях. Не считать POSIX ACL эквивалентом NFSv4 ACL. Пользовательские файлы не должны иметь setuid/device семантику на Node; политику `exec` различать по mount: workspace может требовать запуск собранных программ, конфиги — `noexec`, utilities — только разрешённое исполнение. `dedup=off` как исходное решение до доказанной выгоды и расчёта памяти.

`sync=standard` — начальная рекомендация; запретить `sync=disabled` для постоянных данных. Успех durable write определяется явным flush/fsync и контрактом транспорта, а не одним закрытием файла. `sync=always` тестировать только при требовании превращать асинхронные записи в синхронные; это не замена application-consistency. SLOG не назначается без измерений и дисков с защитой от потери питания.

Квоты проектируются отдельно: `refquota` ограничивает текущие данные листа; `quota` — полный расход dataset с историей и потомками. Для проекта назначить лимит live-files и больший history budget, для sibling session dataset — свой лимит; на `<user-id>` — общий верхний предел. Размеры зависят от тарифа и нагрузки, сейчас не утверждены. Мониторить `used`, `referenced`, `usedbysnapshots`, расход сессий, reserved capacity и скорость роста. Приложение не обещает, что ZFS physical usage равен сумме размеров файлов. `reservation/refreservation=none` по умолчанию: не резервировать ёмкость каждому проекту; общий операционный запас держать политикой admission control, а не вымышленной гарантией свободного места.

Encryption: рекомендованы encryption roots отдельно для dataset файлов проекта и dataset состояний, ключи вне pool/backup в управляемом хранилище ключей. Алгоритм-кандидат `aes-256-gcm`; процедуру восстановления ключей согласовать до создания datasets. Не наследовать один общий ключ Ocean, если нужно независимое удаление/разблокировка проектов. Шифрование at rest не защищает от Storage Server root при загруженных ключах; транспорт шифруется отдельно. Crypto-erasure требует учёта всех копий ключей и backup, не является автоматическим свойством `destroy`.

Техническая база для интерпретации свойств: [OpenZFS zfsprops](https://openzfs.github.io/openzfs-docs/man/master/7/zfsprops.7.html). Проверенные факты: свойства наследуются; recordsize задаёт рекомендуемый размер блоков файлов и смена значения не переписывает уже существующие данные; quota учитывает потомков/snapshots, refquota — текущую ссылочную ёмкость; Linux использует POSIX ACL; encryption root определяет границу ключа. Значения профилей выше — инженерные предложения Ocean, требующие собственных замеров.

## 5. Сетевая архитектура и доступ

### 5.1. Сравнение вариантов

| Вариант Планируется | Защита от root на Node | Сложность | Производительность и семантика |
|---|---|---|---|
| A. Общий NFSv4 export + Node bind mount | Низкая: Node видит общий export | Низкая | Нативный POSIX-подобный доступ; хороший кандидат для доверенной лаборатории |
| B. Export dataset проекта на конкретный Node | Ограничивает другие проекты, но Node читает соседние папки допущенного проекта | Средняя: динамические exports/ACL | Меньше blast radius; не выполняет строгое требование scope=поддиректория |
| C. Export выбранной поддиректории, Kerberos principal/ACL на grant | Не доказана одной настройкой: filehandles, aliases, старые credentials и отзыв | Высокая, требуется adversarial PoC | Прямой доступ; subtree checks и rename могут менять поведение; нельзя считать bind-export самостоятельной FS-границей |
| D. Файловый модуль Backend на Storage + scoped filesystem client/FUSE Node | Сервер ограничивает операции корнем grant, права Node не шире активных grants | Высокая: файловый протокол, cache coherence, POSIX subset | Дополнительный hop/CPU; benchmark git/build, fsync, mmap, locks, large files обязателен |
| E. Локальная копия выбранной папки + контролируемый commit через Backend | Нет прямого NFS-доступа Node | Средняя/высокая: merge, upload, conflict recovery | Быстрый local I/O, дорогая передача; расходится с live shared workspace, отдельное продуктовое решение |

**Рекомендация:** D, если требуется защита остальных директорий при компрометации Agent Node. Использовать существующий File Service Backend, расширив его внутренним scoped filesystem contract; FUSE — способ предоставления `/workspace` на Node, не новый самостоятельный бизнес-сервис. Это архитектурное предложение, его производительность и полноту POSIX ещё нужно доказать. Если MVP выбирает A/B ради скорости реализации, явно принять доверие root на Node и возможность доступа шире папки. Строгое требование защиты от Node тогда остаётся невыполненным и должно блокировать публичный multi-tenant выпуск. Пока выбор не согласован, считать D рекомендуемым, а сетевой протокол — открытым.

Строгая граница не защищает выданную рабочую область от скомпрометированного Node: он может читать/портить все области одновременно активных на нём grants и видеть доставленные credentials. Для защиты одной сессии от root её хоста нужны доверенные вычисления/другая граница исполнения; это не обещание данной архитектуры.

### 5.2. NFSv4 — условный профиль

Не экспортировать `tank/ocean` всем Nodes; не включать неявный `crossmnt` всей иерархии. Для A/B — allowlist отдельных Nodes и datasets, read/write policy, `root_squash`, серверный durable export, отдельная management network. `AUTH_SYS` доверяет предъявляемым UID: root на Node может выбрать непривилегированный UID; `root_squash` это не исправляет. `all_squash` на session identity сокращает UID impersonation, но не создаёт безопасной границы поддиректории и не решает отзыв уже открытых файлов.

Предпочтительный NFS-кандидат — NFSv4.1+, Kerberos `sec=krb5p` с узкой выдачей principals, firewall и отдельной сетью; альтернатива защищённый туннель с отдельным обоснованием аутентификации. Kerberos защищает RPC, но похищенный Node credential действует в пределах своей серверной авторизации. IP allowlist/VPN не заменяют object authorization. Нельзя считать NFSv4.1 TLS-транспортом автоматически.

Linux exports отдельно предупреждает о проблемах subdirectory exports, угадывании filehandles и несогласованной обработке security options; root squash отображает UID 0, а `sec=krb5p` задаёт privacy. Это основания не объявлять C готовым решением. Проверить точные версии kernel/nfs-utils, subtree policy, client cache и stale handles. [Первичный источник: exports(5)](https://man7.org/linux/man-pages/man5/exports.5.html).

### 5.3. Рекомендуемый scoped gateway contract

Backend авторизует `project_id`, `directory_id`, права и Node, затем создаёт серверную grant-запись: `grant_id`, `session_uuid`, `node_id`, `root_object_ref`, `binding_version`, `epoch`, `rights`, `expires_at`, `policy_version`. Подпись bearer token сама по себе не обеспечивает немедленный отзыв: сервер проверяет актуальную grant/epoch на каждой операции и перед фиксацией mutation. mTLS привязывает credential к Node. При недоступности авторитетного состояния новые записи отклоняются.

Файловые handles выдаёт сервер; они привязаны к grant, объекту и storage generation. Клиент не задаёт произвольный storage path, dataset name или inode. Read/write/list/stat/mkdir/rename/unlink/link проходят серверную проверку границ; hardlinks между scope запрещены. Grant не открывает каталог сессий, snapshots или служебные datasets. Для `.agents` Backend отдельно собирает версионированную RO-проекцию только разрешённых файлов; session state переносится через отдельный checkpoint API.

Кэш записей допускается только с документированным flush/commit: `flush` не равен durable `fsync`. При утрате grant грязный кэш не может молча попасть в storage после выдачи следующего epoch; пользователь получает явную ошибку и восстановление из карантинной копии. Отзыв завершён после остановки admission старых операций и drain/cancel уже допущенных mutations. Лишь затем выдаётся новый писатель.

## 6. Mount Architecture

Для `/project/Backend/API` Backend на Storage разрешает directory ID относительно корня dataset, берёт Directory Lock и запрещает rename/delete самой locked directory и её предков до конца сессии. Серверная topology policy не позволяет переместить поддерево за границу grant, даже если запрос пришёл от другого пользователя через File API. Смена inode означает смену directory identity и требует нового разрешения.

Node Agent проверяет подписанную команду, node/session/epoch, создаёт отдельный private mount namespace и приватные mountpoints. В строгом варианте он монтирует scoped client; в доверенном NFS-варианте монтирует допущенный export вне контейнера и делает bind выбранного каталога. Контейнерный root не получает host root; агент запускается непривилегированным UID, без Docker socket, host PID/network, CAP_SYS_ADMIN, mount propagation, host devices. Capabilities drop, seccomp/LSM и egress policy — отдельные контролируемые настройки.

| Target в контейнере | Источник Планируется | Режим |
|---|---|---|
| `/workspace` | Только `Backend/API`, серверный grant или bind доверенного NFS | RW, nosuid,nodev, без вложенных чужих mounts |
| `/agent-config` | Отобранные `.agents/<harness>` и `.agents/shared`, pinned revision | RO,nodev,nosuid,noexec |
| `/utilities` | Разрешённая версия utilities | RO,nodev,nosuid, exec только по принятой политике |
| `/agent-state` | Локальный staging данной сессии/epoch | RW, доступ только владельцу session runtime |
| `/tmp` | Отдельный tmpfs/локальный scratch с лимитом | RW, изолирован от других сессий |

RO bind не запрещает изменение того же файла через другой RW путь. Если пользователь выбрал корень проекта и `.agents` видна через `/workspace`, применить серверный запрет mutations конфигов во время turn либо скрыть/перекрыть эту область RO-проекцией. Utilities/config берутся из pinned копии, а не из изменяемого alias исходных файлов. Редактирование настроек — отдельная разрешённая операция вне активного turn с обновлением версии проекции.

Не использовать recursive bind без анализа вложенных mounts. Запретить symlink/magiclink, device nodes, сокеты и сохранённые host file descriptors как способ выдачи доступа. `noexec` не предотвращает чтение и запуск скрипта интерпретатором. После завершения: остановить всё cgroup процесса, закрыть handles, checkpoint, отозвать grant, unmount, удалить контейнер/staging после подтверждения сохранения, освободить Lock. Открытые mounts при сбое карантинировать; lazy unmount не является fencing.

## 7. Session State Storage

### 7.1. Файловая модель — Планируется

```text
/srv/ocean/session-state/<project-id>/
  <ocean-session-uuid>/
    generations/
      <generation-id>/
        manifest.json
        native-state/              оригинальная структура harness
    incoming/<upload-id>/          не доступно restore до commit
```

Backend хранит `session_uuid`, `owner_id`, `project_id`, `agent_type`, `harness_version`, `image_digest`, `native_session_id`, `working_directory_id`, `state_storage_ref`, `committed_generation`, `epoch`, `node_id`, `status`. Native ID не глобальный ключ Ocean: уникальность в контексте session/agent. Manifest описывает format/schema version адаптера, epoch, native ID, относительные пути, размеры, hashes, время, consistency level, config revision и workspace barrier/snapshot ref, если он создан. Секреты не должны попадать в manifest.

Локальный путь Node: отдельный приватный staging `sessions/<uuid>/<epoch>/native-state`; диск зашифрован, с лимитом и мониторингом. В контейнер подключается только этот каталог. Один session home на сессию предотвращает попадание историй других пользователей в harness-wide индексы. Не предполагать, что перенос одного JSONL восстанавливает всю сессию: адаптер версионированного harness перечисляет необходимые ancillary files, home/config path и зависимости. Абсолютные пути внутри native state должны оставаться совместимы с постоянным `/workspace`; неподдерживаемый resume завершается явной ошибкой, без автоматической потери истории.

### 7.2. Checkpoint и атомарная публикация

1. Backend резервирует session operation и проверяет текущий epoch. Node приостанавливает admission новых turn; адаптер завершает текущую операцию и останавливает все writers состояния или применяет подтверждённый harness snapshot API.
2. Локально создаётся согласованный staging snapshot/копия. SQLite: закрыть соединения и выполнить корректный checkpoint с проверкой busy/error либо использовать Online Backup API; multi-file состояние требует общего quiesce. Копировать только `.db` при работающем WAL нельзя. При аварийной копии сохранить согласованную пару DB/WAL и выполнить recovery на копии; не удалять WAL вслепую.
3. JSONL: flush/fsync и зафиксированный byte offset; копировать только согласованную границу записей. Оборванный хвост не исправлять в оригинале без процедуры адаптера. Для прочих форматов — закрытая копия либо документированный engine backup; не применять generic rsync к работающему дереву.
4. Node передаёт неизменяемое поколение в `incoming/<upload-id>`, с ограничением путей, количества файлов, размера и распаковки; сервер проверяет hashes, manifest, harness version и epoch. Ни одна server path не берётся из архива без проверки.
5. Storage выполняет fsync файлов и каталогов, атомарно публикует generation в том же dataset. Публикация manifest/каталога ещё не означает commit сессии в Backend.
6. Backend CAS по `(session_uuid, epoch, previous_generation)` фиксирует ссылку. CAS конфликт/устаревший epoch — upload остаётся orphan, GC после grace period и проверки refs. Потерянный ACK безопасно повторяется по operation ID.
7. Только после durable ACK разрешается удаление локальной последней копии и переход `Saved`. Final checkpoint failed — `SaveFailed/RecoveryRequired`, удержать staging и права восстановления, не сообщать пользователю, что сессия сохранена.

Immutable generations позволяют читать подтверждённую версию при параллельной загрузке следующей. Node не получает RW ко всему session dataset. Серверный checksum доказывает точность полученных байтов, а не семантическую корректность состояния или честность скомпрометированного Node.

SQLite WAL требует shared-memory координации на одном хосте и не предназначен для network filesystem; Backup API предоставляет согласованную копию одной БД. Он не делает атомарным дерево из нескольких SQLite/JSONL файлов. [SQLite WAL](https://www.sqlite.org/wal.html), [SQLite Online Backup API](https://www.sqlite.org/backup.html).

### 7.3. Restore, отказ и единственный владелец

Resume: атомарно получить Directory Lock и session ownership → доказать fencing старого epoch → выбрать committed generation → проверить manifest/hashes/совместимость → загрузить в новое staging → выдать новый grant → запустить новый контейнер → resume native ID. При несовместимой версии сохранять старые данные и предложить тестовый migration/новую сессию; не переписывать исходный checkpoint автоматически.

Epoch монотонный и хранится в транзакционной БД Backend. Истечение heartbeat/lease само по себе не доказывает остановку писателя. Для gateway сервер закрывает старые grants, дожидается drain и только затем допускает новый epoch. Для прямого NFS metadata epoch не проверяется data plane: нужен доказанный network/storage fencing всего старого Node (либо подтверждённая остановка процесса и mounts при доверенном Node), иначе сессия остаётся `RecoveryRequired`. Отзыв export, `umount` или сообщение Node без проверки не гарантируют отзыв всех старых handles.

При потере Node восстанавливается только последнее server-committed поколение; новые локальные события могут быть потеряны. Workspace пишет напрямую в ZFS и может быть новее session history. Это не транзакция. UI показывает время и consistency level checkpoint. Согласованный recovery point создаётся отдельным барьером: quiesce workspace writers → final checkpoint → snapshots обеих datasets + manifest refs → commit backup catalog. Если требуется совпадение истории с файлами, восстанавливать пару; обычный resume не откатывает пользовательские файлы автоматически.

Кандидат периодики: checkpoint на границе turn и не реже 5 минут для длинных turn только при наличии безопасного адаптера. Без такого адаптера реальная потеря истории ограничивается временем от последнего завершённого turn, а не обещанными 5 минутами. Потеря Node после ACK не теряет это поколение при исправном Storage Server; потеря Storage Server ограничена последней проверенной внешней копией.

## 8. Project Lifecycle

| Этап Планируется | Последовательность и результат |
|---|---|
| Create | Backend создаёт `Provisioning` и operation ID, проверяет policy/quota; создаёт два листовых dataset и ключи, фиксирует GUID; не выдаёт доступ до готовности |
| Права/структура | Внутренний storage UID/GID, каталоги по allowlist, restrictive umask и ACL, свойства/квоты; контейнерный UID не равен праву на весь user dataset |
| Ready | Создать baseline snapshot, записать StorageBinding, атомарно сменить `Ready`; повтор create возвращает тот же результат |
| Files | Только проверенные File API/grants, server revision checks, quota admission, Directory/Editor barriers |
| Snapshots | Расписание и pre-risk операция с labels/consistency; запись snapshot refs в catalog |
| Restore | Maintenance/exclusive project lock, остановка/fencing grants, recovery clone или receive в карантин, проверка, backup текущего состояния, смена binding generation, reauthorize |
| Soft delete | Подтверждение прав, `Deleting/Trash`, запрет новых grants, final save и fence активных, скрытие проекта; retention timer по policy |
| Purge | Отдельное подтверждение владельца с project ID/operation scope; удалить live dataset, states, clones/holds и управляемые snapshots по dependency graph, оформить удаление backup согласно политике |

Provisioning не атомарен с ZFS: reconciliation сверяет operation journal/метки/GUID, завершает недостающее либо карантинирует orphan. Автоматический recursive destroy по клиентскому prefix запрещён. Purge не объявляется полным, пока backup retention/holds и ключевые копии не позволяют это подтвердить. Если резервная копия неизменяема до срока, показать дату фактического завершения; согласие на удаление не обходится молча.

Переименование проекта не переименовывает dataset. Перемещение папок внутри dataset — обычная разрешённая rename с проверкой locks, grant boundaries и ETags. Передача проекта другому владельцу меняет ACL и обе StorageBindings согласованно; physical rename под другим `<user-id>` — отдельная maintenance-операция, не обязательная часть UI rename. Межсерверный перенос: quiesce/fence → incremental final send/receive → verify → atomically switch binding → повторная авторизация; исходник удерживать read-only до окончания проверок. Общего RW dataset на двух Storage Server нет.

## 9. Snapshots & Backup Architecture

### 9.1. Кандидат политики для согласования

| Защита Планируется | Начальная политика | Ограничение |
|---|---|---|
| Автоматические snapshots проекта | Каждые 15 минут / 24 часа; часовые / 7 дней; дневные / 30 дней | Кандидат, не SLA; удалить дубликаты retention-классов |
| Pre-risk snapshot | Перед массовой заменой, restore, миграцией | Только после квотной проверки; ограниченный срок, например 7 дней |
| Session generations | Последние 3 committed + pinned recovery generations; snapshot states часовой / 7 дней и дневной / 30 дней | Удаление каталога не удаляет байты в snapshots; бюджет общий по проекту |
| External backup | Кандидат каждые 60 минут; дневные / 30 дней, недельные / 8 недель | Проверить WAN, change rate и допустимый RPO |

Live snapshots — filesystem-consistent, не обязательно application-consistent. Для crash-consistent снимков работающих файлов явно ставить label; для строгой recovery pair — барьер раздела 7.3. Snapshot не сохраняет открытые процессы и не является полным checkpoint исполнения контейнера.

Начальная цель для обсуждения: live snapshot RPO до 15 минут при успешном scheduler; внешняя копия RPO до 60 минут только при завершённой передаче обоих datasets/catalog. RTO не обещается: измерить full project/file/session restore для фактических объёмов. Backup lag выше цели — alarm и явный degraded статус.

Большие binaries: мониторить changed bytes и history cost, предупреждать перед полной перезаписью; ограничить history budget и pre-risk retention. Не обещать эффективную дельту для перезаписанных ZIP/Office/video. Ретенция по бюджету не должна удалять последний проверенный recovery point или единственный replication base без разрешённой процедуры. При нехватке места — ограничение новых тяжёлых записей/сессий и операторское решение; не отключать sync и не удалять все snapshots автоматически.

### 9.2. Независимая репликация

Отдельный физический сервер и административный контур, желательно другая площадка/питание. Backup-сторона инициирует pull либо получает ограниченный поток, production credential не имеет права уничтожать резервную историю. Полномочия retention controller не выдаются Backend или Node. Передача зашифрована; raw encrypted send — кандидат для хранения без plaintext keys на получателе, с отдельно проверенным key escrow и совместимостью features. Репликация не равна автоматическому HA.

Для каждого dataset: initial full stream, затем incrementals по проверенной базе, holds/bookmarks по выбранной стратегии, resumable receive при обрыве. Snapshot GUID и manifest поколения связывают пару project/state и backup catalog. Частичный receive не публикуется как восстановимая копия; исходные базы не удаляются до durable ACK и проверки receiver. Для восстановления Metadata DB нужна отдельная внешняя копия: project/state/catalog snapshots не заменяют Session UUID, locks и права Backend. Locks после disaster restore не оживляются; выдаются только новые epochs после fencing прежнего контура.

ZFS поддерживает full/incremental send, resumable streams и encrypted raw send; конкретный feature set обоих серверов закрепить до реализации. [OpenZFS zfs-send](https://openzfs.github.io/openzfs-docs/man/master/8/zfs-send.8.html).

Проверки: регулярный scrub обоих pools; контроль receive errors, checksum errors, key availability и backup age; ежемесячное пробное восстановление выбранного проекта/сессии, ежеквартальная полная disaster rehearsal как кандидат регламента. Scrub выявляет ошибки блоков и может исправлять при наличии здоровой избыточной копии, но не доказывает логическую корректность backup. Проверять hashes manifests и реальный `resume` без подключения к production credentials/сети.

Отдельный файл: read-only snapshot/временный clone → проверка прав → preview → File API restore с ожидаемой текущей revision. Весь проект: эксклюзивный maintenance, восстановление в новый dataset, проверка и switch binding; destructive rollback не основной пользовательский путь, поскольку затрагивает новые файлы/историю. Копию состояния сессий выбирать явно, не откатывать все чаты неявно вместе с файлами.

## 10. Контракты API — Планируется

Это логические контракты, не окончательные HTTP endpoints. Все mutations требуют actor, operation ID/idempotency key, policy version, expected binding/epoch и audit correlation ID. Backend получает ID объектов; низкоуровневые dataset/path вычисляет доверенная сторона. Ошибки: `Unauthorized`, `Forbidden`, `NotFound` без утечки чужих ID, `LockConflict`, `StaleEpoch`, `RevisionConflict`, `QuotaExceeded`, `StorageUnavailable`, `IncompatibleState`, `PartialFailure`. Retry допустим по operation ID; сомнительный результат сначала проверяется через `GetOperation`.

| Операция | Инициатор / исполнитель Планируется | Вход → результат / инвариант |
|---|---|---|
| CreateProjectStorage | Backend → локальный storage executor | Project ID, owner, policy → operation/binding; idempotent Provisioning→Ready |
| SetStoragePolicy | Backend → executor | Binding version, quota/encryption policy → применённая версия; не пользовательский произвольный property |
| Delete/PurgeProjectStorage | Backend → executor | Project ID, lifecycle version, подтверждение → staged deletion/status; проверка grants/holds |
| Read/List/Stat | Browser → Backend File Service | Project/directory/file ID → bytes/metadata/revision; права на каждый объект |
| Write/Upload/Rename/Delete | Browser → Backend File Service | IDs, expected revision, editor epoch → committed revision; текущий writer phase |
| GrantWorkspace | Runtime Backend → storage grant registry | Session, directory, node, epoch, rights → grant/ref/expiry; атомарная связь с lock |
| PrepareMount/Start | Backend → Node Agent | Command ID, scoped grant, state generation, image digest → mount/container status; Node не расширяет grant |
| Revoke/DrainWorkspace | Backend → gateway; затем Node | Grant+epoch → серверный fence barrier; запрет commit старого epoch |
| Unmount/Stop | Backend → Node Agent | Session+epoch, command ID → writers stopped/handles closed; callback не заменяет storage fence |
| CreateSnapshot | Backend → executor | Binding, reason, consistency intent → snapshot refs/level; preconditions/quota |
| RestoreProject/File | Backend → executor/File Service | Recovery ref, expected binding/revision, confirmation → новая generation/revision; maintenance для проекта |
| UploadCheckpoint | Node → Backend storage module | Session+epoch, upload ID, manifest, content → prepared generation; лимиты и validation |
| CommitCheckpoint | Node/Runtime → Backend | Generation, epoch, expected previous → committed ref через CAS; ACK после durable storage |
| RestoreSessionState | Backend → Node | Committed ref, новый epoch → private staging + verified receipt; без общего RW к states |
| GetOperation/Reconcile | Backend/operator | Operation ID → конечное или partial состояние; повтор не создаёт другой ресурс |

File API write: проверить ACL/phase/revision на сервере → записать temp в том же dataset → flush/fsync → повторная проверка epoch/revision под serialization lock → atomic rename → fsync каталога → commit revision/audit. Metadata DB и FS не одна транзакция: журнал intent/result и reconciliation устраняют разрыв; неизвестный результат не повторяется как новая запись. При прямом агентском NFS Backend не видит каждую запись: после barier пересчитать актуальные revisions и инвалидировать кэш. Нельзя опираться только на размер+mtime или frontend ETag.

Node Agent не выполняет `CreateDataset`, `Destroy`, `Snapshot`, не выбирает произвольные UID для серверной авторизации и не держит резервные ключи. Backend не вызывает удалённый Docker API. Storage administrator executor не принимает пользовательские shell-строки.

## 11. Security Model / threat model

Активы: файлы tenant, конфиги, session history, credentials, ключи, snapshots/backup, права и locks. Недоверенные стороны: браузер, содержимое проекта, harness/его subprocesses, архив состояния; Node может быть скомпрометирован. Backend, Storage Server и независимый backup control plane входят в доверенную базу. Компрометация Backend/storage root выходит за гарантию directory confinement; backup должен уменьшать ущерб.

| Угроза | Контроль Планируется | Остаточный риск / проверка |
|---|---|---|
| `../`, абсолютный путь, encoded traversal | Object IDs, однократное декодирование/валидация, относительное разрешение от root handle, reject escape | Fuzz File API и checkpoint extraction |
| Symlink, magiclink, TOCTOU, смена inode | Серверные directory FDs, `openat2` с ограничением resolve; операции относительно закреплённых FDs; повтор policy/epoch перед commit | Одного realpath+open недостаточно; проверить create/rename races |
| Rename locked root/предков | Backend/gateway запрещает topology mutation, затрагивающую locks/grants | Прямой NFS обход требует доверия Node и OS policy |
| Hardlink к соседнему файлу | Запрет cross-grant link/rename; MVP запретить пользовательское создание hardlinks, импорт проверять/разворачивать | Уже существующие aliases внутри одного dataset обходят путь; нужен scan/quarantine при импорте |
| NFS UID spoof, root | Нет общего export в strict mode; в NFS `root_squash` + узкая auth policy | Root squash не защита от root Node с чужим UID |
| Cross-tenant | Проверка owner/project/grant на каждой операции, разные roots, отсутствие клиентских storage paths | Нужны negative tests, включая metadata и ошибки |
| Node compromise | Scoped server checks, mTLS, минимальные grants, no management route | Все активные grants этого Node скомпрометированы; cached bytes не отозвать |
| Контейнер видит соседей | Private namespace, scoped workspace, отдельные RO projections, нет host mounts/socket/caps | Kernel escape даёт Node privileges; оценить stronger sandbox до SaaS |
| Секреты в state/logs | Отдельный Credentials Store, краткоживущая инъекция, manifest без секретов, sensitive backup ACL | Harness может сохранять токены; адаптер исключает только доказанно ненужные auth-файлы, остальное считать чувствительным |
| Случайное/вредоносное удаление | Подтверждение purge, soft delete, snapshots, независимая retention | Удалённые данные сохраняются до срока; стоимость/приватность согласовать |
| Повреждение блоков/состояния | Избыточность pool, scrub, manifests, restore drills | Checksums не устраняют логическую порчу и вредоносную запись |
| Одновременная запись/split brain | Атомарные hierarchical locks, epochs и data-plane fencing, turn barriers | NFS не проверяет app epoch; без внешнего fencing fail closed |
| DoS/small-file storm | CPU/memory/PID/tmp/size/count limits, quotas, rate limiting | Quota bytes не ограничивает все metadata/IO затраты |
| Snapshot escape | Не выдавать `.zfs/snapshot` через grant; проверять pseudo paths, restore только Backend | `snapdir=hidden` сам по себе не access control |

`openat2` позволяет ограничивать разрешение путей относительно directory fd, включая symlinks/magiclinks и выход за root; это механизм для реализации, а не готовое доказательство всей политики. `RESOLVE_NO_XDEV` применять с учётом допустимых mount boundaries. [openat2(2)](https://man7.org/linux/man-pages/man2/openat2.2.html).

Запрет hardlinks в MVP — дополнительная рекомендация, влияющая на совместимость инструментов. Без неё простой path-based grant не доказывает отсутствие алиасов снаружи. Идентичность каталога не кодируется одним переиспользуемым inode: directory ID привязан к dataset generation и проверенному объекту. При импорте arbitrary filesystem trees необходима отдельная admission validation.

## 12. Сквозные сценарии

### Новая сессия в Backend/API

Проверить actor/project/directory → атомарно взять Directory Lock и session ownership → подобрать Node → закрепить directory identity/config revision → создать scoped grant → создать private mounts/staging → новый контейнер → начать turn только после editor save barrier. Ошибка prepare: revoke/drain, остановка контейнера, cleanup; Lock освобождать только после доказанного отсутствия writers. Схема: [sequence.mmd](../../diagrams/sequence.mmd).

### Браузер и отдельный turn

Backend переводит область в `LOCKING`, закрывает admission новых browser writes, позволяет только заранее учтённые saves участвующих редакторов; все вкладки завершают save по expected revision. Unsaved/offline tab или timeout — turn не стартует до разрешения конфликта. После durable save barrier разрешить agent writer phase. После turn остановить/freeze все workspace writers, drain/fsync, invalidation ревизий/кэша, reload редакторов, затем открыть browser phase. Простое событие `turn.completed` не доказывает отсутствие фонового процесса. Для gateway каждое изменение требует текущей writer phase; для NFS Node должен enforce остановку writers и cache flush, гарантия зависит от доверия Node. Между turn Directory Lock сохраняется.

### Завершение и resume

Завершить writers → final checkpoint/ACK → revoke/drain → закрыть mounts/контейнер → Saved и release lock. Новая машина восстанавливает committed generation по новому epoch; native ID и `/workspace` сохраняют логическую идентичность, PID и фоновые процессы не восстанавливаются. Если файлы изменились после сохранения чата, показать это пользователю и не обещать прежнее состояние исполнения.

### Восстановление после удаления/порчи

Выбрать проверенный backup pair или snapshot → fence active sessions → restore в recovery dataset без внешнего экспорта → validate files/state/keys → preview/подтверждение → switch binding и пересчёт revisions → reauthorize. Snapshot pair может быть crash-consistent; показывать consistency label. Для одного файла не менять binding проекта и не откатывать другие файлы.

## 13. Отказоустойчивость и масштабирование

| Сбой Планируется | Поведение |
|---|---|
| Node/network partition | Не выдавать конкурирующий writer до server fence; восстановление последнего committed state |
| Storage Server недоступен | Новые операции и durable ACK запрещены; при NFS hard mount процессы могут зависнуть, Node прекращает запуск turn; не превращать I/O error в успех |
| Backend/БД недоступна | Авторизация/выдача grants и writes fail closed; действующие grants прекращают mutations при потере проверки состояния; чтение по отдельной политике |
| Потерян checkpoint ACK | Query operation + повтор с тем же ID; поколение не дублирует session commit |
| ENOSPC/quota | Незавершённый upload не становится current, старое поколение остаётся; final save failure виден, staging сохраняется |
| Backup недоступен | Live работа по согласованной degraded policy, backup lag alert, RPO не считается выполненным |
| Полная потеря Storage Server | Ручное promote проверенной внешней копии с ключами/metadata, fencing старого primary и новыми epochs; RTO измеряется |

Pool topology пока открыта: mirrors vs RAIDZ, число дисков, spare, ECC/UPS/PLP, ARC/RAM, NIC и failure domain требуют бюджета и workload. Избыточный pool уменьшает риск дискового отказа, но не заменяет второй сервер. MVP рекомендуется single storage writer с независимым backup, без обещания автоматического active-active HA. Автоматическое переключение потребует отдельного quorum/fencing design.

Масштабирование: Backend выбирает `storage_server_id` по проекту, все операции проекта идут к одному владельцу dataset. Дополнительные Agent Nodes используют scoped grants и локальный state staging. Добавление Storage Server — распределение проектов и контролируемый transfer, не общий многопишущий ZFS pool. Размер control plane оценивать по datasets, snapshots, generations, активным grants и числу мелких файлов; предусмотреть limits и очереди административных операций, не очередь конфликтующих агентских запусков.

Observability: pool health/capacity/fragmentation, latency p95/p99 metadata и fsync, quota rejects, checkpoint lag/failures, incomplete uploads, lock age, fence duration, backup lag, scrub и restore duration. Логи не содержат file contents, tokens и полные чувствительные native state.

## 14. Диаграммы

Редактируемые источники и встраивания размещены в [архитектурных представлениях](../../architecture.md): System Overview, запуск с ошибкой подготовки и концептуальная ER-модель. Основные представления теперь отражают реальный v0.1; прежние целевые схемы сохранены отдельно с суффиксом -planned. Диаграмма классов показывает реализованные Python-типы. Mermaid sources являются единственными источниками; их render и поддержка `.mmd` в Obsidian проверяются отдельно от чтения текста.

## 15. Решения, риски и вопросы до реализации

Утверждённые решения — раздел 2. Рекомендации этого проекта: sibling session dataset на проект; immutable generations и local staging; строгий scoped gateway через модуль Backend; single storage writer и независимый backup; restore через новую storage generation. Они ждут согласования. ADR не создаётся: существующего формата ADR в пустой рабочей папке нет; таблицы вариантов здесь сохраняют аргументацию.

| Вопрос на согласование | Почему блокирует реализацию |
|---|---|
| Допускается ли доверять root Agent Node? Принять D или ограниченный NFS pilot? | Определяет data plane, fencing и реальную границу безопасности |
| Согласовать sibling session dataset на проект и квотные бюджеты | Retention, deletion и backup unit |
| Где работает Backend/File Service и узкий ZFS executor? | Локальные права, сеть и trusted computing base |
| Какой POSIX subset нужен git/build/harness? Допустим запрет hardlinks? | Проверка scoped filesystem и стоимости gateway |
| Какие версии трёх harness и что именно называют DeepSeek Harness? | Нельзя обещать конкретную файловую структуру и resume без выбранного продукта/версии |
| Размеры/количество проектов, file count, binaries, активные сессии, WAN? | Pool layout, CPU/RAM, recordsize и throughput |
| RPO/RTO для файлов, session history и полного disaster? | Политика checkpoint, backup и стоимость |
| Срок soft delete, резервная ретенция, требования полного удаления? | Purge нельзя обещать раньше expiry независимых копий |
| KMS/key escrow, ротация и владельцы восстановления? | Потеря ключей может сделать backup бесполезным |
| Несколько редакторских вкладок и фоновые writers harness? | Нужен исполнимый server save/stop barrier |
| Выбор metadata DB и восстановление grants/epochs после disaster? | Без сериализации и fencing single-writer не доказан |
| Политика utilities/plugins/credentials и egress? | Произвольный пользовательский код и возможные токены в native state |

Ключевые технические риски: scope escape через aliases/TOCTOU, доверие NFS UID, ложный fencing после lease expiry, расхождение workspace/state, live-copy SQLite, задержки metadata gateway, рост snapshot history от бинарников, ENOSPC во время final save, компрометация production backup credentials, потеря encryption keys, несовместимость harness resume. Для промышленной реализации требуется согласовать границу доверия и выполнить оставшиеся эксперименты из [verification.md](../../verification.md). Подмножество проверок безопасности лабораторного прототипа уже выполнено — см. [отчёт](../../test-report.md); промышленные нагрузочные испытания не подтверждены.
