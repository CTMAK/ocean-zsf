# Проверки Ocean Backend

11.11.2026 на Windows выполнены миграция `upgrade head` и откат `downgrade base`
на PostgreSQL 18.6. На Python 3.15.2 прошло 21 испытание. Wheel собран, JSON
примеров разобран, OpenAPI 3.1 сверена с 16 путями приложения.

## Локальное воспроизведение

`OCEAN_TEST_DSN` указывает на выделенную тестовую PostgreSQL 18.6. Роль теста
создаёт и удаляет собственные уникальные схемы. Тесты запускают миграцию и
работают через реальные транзакции, отдельные соединения и HTTP entry points.
В тестах process crash дочерний процесс реально завершается до отправки либо
после записи внешнего эффекта в fixture и до локального ACK.

```bash
python -m pip install -e '.[test]'
python -m pytest -q
```

Локальная проверка клиента использует TLS 1.3 и временные сертификаты двух
ролей. Поведение Storage и Node в сценариях lifecycle моделируется fixtures.
Проверка процесса и PostgreSQL реальна. В этом прогоне OpenZFS, Docker и FUSE
не участвовали.

| ID | Проверка |
|---|---|
| A01 | `test_ownership_idempotency_and_cas` и `test_clerk_claims_and_signature` |
| A02 | `test_real_postgres_contention[True]` и `test_path_and_timing` |
| A03 | `test_real_postgres_contention[False]` |
| A04 | `test_ownership_idempotency_and_cas` |
| A05 | `test_lost_acks_and_full_restore` и `test_storage_restart_and_node_outage_keep_locks` |
| A06 | `test_ownership_idempotency_and_cas` и `test_unknown_autosave_keeps_writer_barrier` |
| A07 | `test_lost_acks_and_full_restore` повторяет потерянный turn ACK с тем же ID |
| A08 | `test_renewal_ack_retries_and_expiry`, `test_storage_only_renewal_cannot_revive_expired_node` и сценарий на VM ниже |
| A09 | `test_renewal_ack_retries_and_expiry` и отдельный сценарий на VM ниже |
| A10 | `test_process_crash_grant_intent_and_reservation` в двух границах сбоя |
| A11 | `test_process_crash_between_save_stages` и `test_lost_acks_and_full_restore` |
| A12 | `test_lost_acks_and_full_restore` и `tests.smoke_vm` |
| A13 | `test_lost_acks_and_full_restore` и `tests.smoke_vm` |
| A14 | `test_save_failed_recovery_preserves_slot`, `test_unknown_autosave_keeps_writer_barrier`, `test_storage_restart_and_node_outage_keep_locks` |
| A15 | `test_lost_acks_and_full_restore`, `test_encrypted_envelopes_are_bound_to_record` и `test_tls_transport_wire_contract` |
| A16 | `test_no_podman_fallback` и `test_tls_transport_wire_contract` |

## Воспроизведение на VM

1. Подготовьте экземпляр Backend по [README](../README.md) на доверенном
   хосте. Используйте выделенную БД и отдельные fixtures. Проверка начинается
   с успешных `/live` и `/ready`. Для smoke передайте короткоживущий тестовый
   Clerk Bearer в `OCEAN_TEST_BEARER` и сразу запустите команду ниже.

   ```bash
   python -m tests.smoke_vm --url http://127.0.0.1:8080 --quota test
   ```

   Ожидаются два различных epoch, успешный turn в обоих, два разных поколения
   checkpoint, cleanup и fencing. Сопоставьте идентификаторы с Node inventory
   и журналами runtime. Fixture-проект сохраняется.

2. Для проверки пропавшего ответа создайте отдельный проект с именем
   `backend-vm-...`. Штатно остановите исполнитель Backend этого стенда и
   запустите вместо него команду ниже. Дождитесь `/ready`, затем создайте
   сессию в fixture-проекте. `ignore_ack` один раз игнорирует успешный ответ
   Storage. Сверьте неизменный ID в marker и двух попытках `grant.create`, один
   grant и одну reservation. Это игнорирование результата приложением.

   ```bash
   python -m tests.vm_fault_worker grant.create ignore_ack \
     --fixture-project "$FIXTURE_PROJECT" --marker ./grant-ack.fixture
   ```

3. Для проверки перезапуска используйте эту команду с отдельной fixture и
   `before_send`, затем с `after_effect`. В обоих случаях после кода выхода 72
   запустите штатный `python -m ocean_backend.cli worker`. Повторите для
   `session.checkpoint`, `session.finish` и `grant.revoke`, указав
   `--fixture-session`. Используйте свежий marker для каждого прогона. Пока
   исполнитель остановлен, проверьте polling операции, сохранённую стадию и
   удержание lock/reservation. После запуска проверьте прежний RPC ID, отсутствие
   повторного эффекта и публикацию `Finished` после последнего подтверждения.

4. Для renewal настройте тестовое окно TTL в пределах валидируемого бюджета.
   На новой Running сессии зафиксируйте первоначальный срок из журнала grant.
   Дождитесь `grant.renew` и `session.lease_update`. После первоначального срока
   запустите turn и save. Повторите с `ignore_ack` отдельно для `grant.renew` и
   `session.lease_update`; каждый шаг должен повторить собственный ID.
   В отдельном прогоне запустите `grant.renew after_effect`, дождитесь
   первоначального Node deadline с остановленным Backend, затем запустите
   штатный исполнитель. Ожидаются остановка writers, recovery и удержание lock.
   Случай revoke проверяется отзывом только grant своей fixture через
   административный Storage API до повторного запуска Backend. Проверьте
   `RecoveryRequired` и отсутствие нового writer. Часы VM оставьте штатными.

Реальный обрыв TCP во время ACK — отдельное испытание. Для него нужен
изолированный управляемый транспорт стенда. `ignore_ack` и `after_effect`
моделируют потерю результата на уровне приложения и не дают такого результата.

## Фактический результат VM

Из текущей среды TCP-подключение к Storage `192.168.1.90:8443`, Node
`192.168.1.92:9443` и SSH обеих VM не установилось. Стендовые проверки Backend
и реальный обрыв TCP ACK остаются невыполненными. Отчёты Storage и Node
от 05.11.2026 использованы при сверке контрактов.
