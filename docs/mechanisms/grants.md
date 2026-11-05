# Grants: устойчивый результат и серверное fencing

Владелец механизма — Service; внешняя административная роль — Backend CN.
[Wire-контракт, ошибки и token protection](../backend-preparation.md) остаётся
ответственным документом для запросов клиента.

## Создание и граница транзакции

1. request берёт общий RLock и выполняет expire.
2. Для create с data.operation_id проверяет fingerprint существующей записи;
   совпадение возвращает grant_result, различие — OperationConflict.
3. create_grant проверяет проект, scope, конфликт каталогов и Node CN,
   закрепляет configuration и Tree корня.
4. BEGIN IMMEDIATE обновляет session epoch либо создаёт session, вставляет grant
   с hash token и grant_operations с приватным recoverable response.
5. COMMIT фиксирует обе записи. Затем Service публикует pinned root/configuration
   в памяти и monotonic deadline. При rollback закреплённый Tree закрывается.

До COMMIT ни grant, ни результат не считаются выданными. При crash после COMMIT
restart отзывает все grants; исторический UUID остаётся tombstone и не запускает
create заново. Само чтение старого результата не является reauthorization.

## Продление и отзыв

renew_operations хранит fingerprint и исходный expires. Повтор не добавляет TTL;
проверки активности и session/epoch выполняются до продления. Ошибка вставки
журнала откатывает expires. In-memory deadline ограничивает перевод часов назад.

revoke устанавливает active=0, логически очищает recoverable response и закрывает
pinned root под тем же RLock. ACK не может обогнать старую допущенную mutation.
Это не secure erase старых WAL/backup pages и не доказательство stop на Node.

Node читает grant.lease только своими scoped credentials. Локальный доступ
обновляет session.lease_update; успешный Storage renew без этого шага недостаточен.
При ошибке записи неизвестный исход требует сверки, staging нельзя удалять.

## Проверки и ограничения

[Новые проверки](../test-report.md) разделяют локальные subprocess crash boundaries
и реальные VM lifecycle/короткие lease tests. SQL FOREIGN KEY, общий operation
journal для всех RPC, GC tombstones, независимый HA и metadata migration не добавлены.
