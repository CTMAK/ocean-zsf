# Подготовительный контракт Backend — 05.11.2026

Контракт введён 05.11.2026 и остаётся действующим. На 15.11 Backend уже
реализован в отдельном ocean-backend; историческое название «подготовительный»
не означает отсутствие интеграции. Node/ZFS дубли исходников Backend удалены.

Реализован ограниченный этап в Storage и Node, без реализации Backend.
Основной runtime — Docker 9443; Podman trial 9444 не обновлялся и не является
вторым worker. Автоматического fallback нет.

## Трассировка и безопасные журналы

Необязательный `trace_id` — канонический UUID в верхнем уровне обоих RPC
конвертов v1. Старые запросы без поля поддерживаются. Trace объединяет сценарий;
`operation_id` обозначает одну операцию и сохраняется при её повторе. Trace не
входит в fingerprint Node и не меняет семантику повторов. Node передаёт trace и
operation ID в непосредственные scoped Storage RPC; отдельный FUSE process не
наследует контекст отдельного turn. Storage принимает необязательный верхний
`operation_id` только для диагностики: идемпотентность grant.create/renew задаётся
`data.operation_id`, а checkpoint — immutable generation/CAS.

JSON записи содержат UTC timestamp, level, service, event, duration_ms и code;
контекст содержит применимые IDs, epoch/generation и подтверждённые признаки.
Lifecycle, writer phase, fencing, retries, recovery, durable ACK и cleanup
имеют отдельные события. Ошибки консервативно показывают outcome_known=false;
Node показывает staging_preserved: true/false либо null при неизвестности. Это означает отсутствие разрешения на
cleanup, а не доказательство сохранности неподтверждённого dirty FUSE cache.
Tokens, credentials, private paths, prompts, file contents, payload и traceback
не сериализуются. Monitor/watchdog сообщения ограничены одним событием за 60 s;
ошибки конкретных RPC не скрываются. Logs не заменяют durable operation journal.

Чтение systemd журнала:

```bash
journalctl -u ocean-zfs -o cat --since today
journalctl -u ocean-node-agent -o cat -f
journalctl -u ocean-node-agent -o cat | jq -R 'fromjson? | select(.event != null)'
```

## Storage grant.create и результат

Backend обязан заранее сохранить полный intent и UUID `data.operation_id`.
Legacy create без operation_id сохранён для совместимости и не идемпотентен.
Для create с ID fingerprint включает весь data с точными типами/полями; порядок
ключей JSON не важен. Отсутствующие defaults и явно переданные defaults считаются
разными payload. ID применяется в namespace grant.create; renewal имеет свой
namespace. Рекомендуются глобально уникальные UUID для всех Backend intents.

Grant/session epoch и `grant_operations(id,fingerprint,grant_id,response)`
фиксируются одной SQLite WAL/FULL транзакцией. Потерянный ответ: повторить тот же
create или вызвать Backend-only `grant.result` с data={operation_id: UUID}.
Активный grant возвращает исходные grant_id/token/epoch/expires_at/generation;
второй grant не создаётся. Изменение payload даёт OperationConflict (409).
Node не имеет доступа к grant.result или grant administration.

Результат содержит recoverable token в приватной metadata БД (0600, включая
WAL/SHM), без отдельного шифрования приложения; защита диска/резервных копий и
доверие к OS Storage остаются обязательными. Таблица grants хранит только hash.
После revoke/expiry/restart результат логически очищается, fingerprint/tombstone
сохраняется без GC. Это не secure erase старых WAL/backup pages. Доступ к DB,
WAL, backup и диагностическим копиям должен оставаться административным.

Crash до commit не оставляет ни grant, ни запись результата; тот же ID допустим
для повтора. Crash после commit сохраняет связь ID с выданным grant. Как прежде,
restart Storage отзывает все прежние grants; token повторно не выдаётся, новый
writer требует нового intent/epoch и fencing/recovery. Старый результат никогда
не вызывает create и не оживляет grant. Scope, Node CN/token, epoch и общий
revoke/drain barrier сохранены.

Ошибки: OperationNotFound (404) — ID не зафиксирован; OperationConflict (409) —
другой payload; GrantUnavailable (409) — прежний grant больше нельзя выдавать.
Последняя ошибка сама по себе не подтверждает локальную остановку writers или
сохранность native state. Backend сохраняет lock до требуемых fencing/cleanup ACK.

## Согласованное продление lease

1. Backend сохраняет intent и вызывает grant.renew с data полями grant_id,
   session_id, epoch, operation_id и ttl_seconds (1..3600).
2. Storage проверяет активность, scope binding и expiry, атомарно обновляет срок
   и renew_operations. Идентичный повтор возвращает исторический expires_at без
   дополнительного продления; другой payload — OperationConflict. Legacy renew
   без operation_id сохраняет прежнюю семантику, его нельзя безопасно повторять.
3. Backend отправляет Node обычный session envelope с operation=session.lease_update
   и data={}. Node разрешает только Prepared/Running/Quiesced с прежним ещё живым
   local lease. Controller не передаёт новый deadline или token.
4. Node своими scoped credentials вызывает grant.lease. Storage проверяет token,
   CN и действующий grant и возвращает session_id/grant_id/project_id/epoch,
   expires_at, remaining_seconds. Остаток ограничен одновременно wall-clock и
   monotonic deadline Storage.
5. Node проверяет binding, прежний deadline до/после RPC и после durable local
   save. Новый deadline = monotonic время начала запроса + remaining_seconds:
   сетевой RTT вычитается консервативно. Оба сервиса останавливают admission по
   более раннему из wall expiry и monotonic deadline; перевод часов назад не
   увеличивает срок, вперёд может привести к раннему fail-closed expiry.

Потерянный renew ACK: тот же Storage ID/payload. Потерянный Node ACK: тот же
Node ID/envelope, результат исторический, текущую правду получать status/inventory.
Начинать renewal нужно заранее с запасом на RPC timeout и сохранение checkpoint.
Если Node update не был получен, Node останавливается по исходному сроку даже
при успешном Storage renew. Задержанный ответ не оживляет истёкшую сессию.
Ошибка/несовпадение ответа Storage после начала update переводит Node в
RecoveryRequired, останавливает writers и сохраняет staging. После expiry до
начала update команда отклоняется; watchdog/monitor обеспечивают stop.
Storage revoke может произойти сразу после lease ACK: серверное fencing уже
запрещает запись, Node monitor закрывает runtime. Локальный ACK не обещает
атомарной распределённой транзакции с последующим revoke.

Crash Node между local save и Done оставляет Pending/OutcomeUnknown. Restart
всегда требует recovery и не восстанавливает monotonic deadlines. Повтор Done
после restart может вернуть исторический ACK; это не reauthorization.
Heartbeat и inventory не продлевают доступ и не освобождают locks.

## Авторизованная инвентаризация

GET /v1/inventory требует ту же mTLS Backend CN, что ready и RPC. Возвращает
только собственные registry records: session/grant/epoch, state, generation,
durable, writers_stopped, reason, recovery_required. Также reconciled, accepting,
orphan_count, runtime class, test-v1 harness, отсутствие same-container resume,
lease_update, Storage protocol, configured endpoint/Node identity и статические
per-session CPU/RAM/PID limits. storage_compatibility=configured_not_probed не
является проверкой доступности или совместимости версии удалённого сервера.

Необязательный административный config max_sessions (1..1024, default 1)
ограничивает обычные незавершённые local sessions. Finished и RecoveryRequired
не занимают execution slot; их retained resources продолжают занимать диск.
Это статическая capacity, без scheduler, enrollment, heartbeat и disk accounting.
Inventory не возвращает token, credentials, host paths, container IDs или
необработанные runtime inspect payload. Snapshot может устареть сразу после
ответа: Backend сверяет intents и status, сохраняет locks и не назначает нового
writer без подтверждённого fencing.

## Интеграция и границы

Будущий Backend ведёт свою durable БД intents/reservations/locks и секретное
хранилище полученных tokens. Сначала intent → create/lookup → prepare/start;
затем заблаговременное двухшаговое renewal. После рестарта сверяет inventory,
Storage результаты и собственный journal; незнакомые ресурсы не удаляет.

Сохранён путь grant → prepare → start → turn → quiesce → checkpoint → finish →
revoke, затем новый grant/epoch/container → restore. Same-container resume,
реальные harness adapters, интерактивный writer barrier, recovery-import,
metadata migration и смена файлового транспорта остаются следующими работами.
Backend, scheduler и миграция основного runtime в этом этапе не реализуются.

## Дополнительные ошибки протокола

| Код | Значение и retry |
|---|---|
| InvalidTrace / InvalidOperationID | Неканонический UUID; исправить запрос до выполнения |
| EpochConflict | Session/grant/epoch не соответствует binding; не обходить новым ID |
| LeaseBindingMismatch / InvalidLease | Scoped ответ не соответствует сессии либо содержит недопустимый срок; Node требует recovery |
| GrantExpired / StaleGrant | Истёкший или отозванный доступ; update не оживляет writer |
| InvalidState | Lease update вне Prepared/Running/Quiesced; сверить status/inventory |
| OutcomeUnknown | Pending после прерывания; сверка и recovery, без слепого нового turn |
| CapacityExceeded | Обычные local execution slots заняты; не освобождать чужие locks автоматически |
| OperationFailed | Ошибка исполнения со скрытым текстом исключения; исход сверять, staging не удалять |

grant.result является историческим результатом create: в том числе его
expires_at/generation не обновляются последующим renew/checkpoint. Это не
актуальный session status. Ошибки валидации до grant transaction не фиксируют
результат create; Backend всё равно сохраняет неизменный intent для повторов.
