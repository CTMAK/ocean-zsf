# Ocean Backend

Первый интеграционный этап Ocean. Авторизованный API управляет проектами Ocean
ZFS и сессиями `ocean-test/test-v1` на Ocean Node Agent. Для продолжения
сохранённой сессии Backend получает новый grant и запускает новый контейнер.

## Запуск

Нужны Python 3.15.2, PostgreSQL 18.6, доступ к Clerk и два комплекта mTLS.
Скопируйте [пример конфигурации](examples/config.json) в закрытый каталог и
укажите фактические issuer, разрешённые origins и ссылки на сертификаты.
Передайте через окружение процесса:

- `OCEAN_CONFIG` — путь к JSON конфигурации.
- `OCEAN_DATABASE_URL` — PostgreSQL URL с отдельной ролью и отдельной БД Backend.
- `OCEAN_SECRET_KEY_FILE` — путь к файлу из 32 случайных байтов, доступному
  учётной записи Backend. При восстановлении БД нужен соответствующий ключ.

```bash
python3.15 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
alembic upgrade head
python -m ocean_backend.cli registry examples/registry.json
python -m ocean_backend.cli admin user_REPLACE_WITH_CLERK_SUBJECT
```

Запустите два процесса под одной конфигурацией:

```bash
python -m ocean_backend.cli worker
uvicorn ocean_backend.api:create_app --factory --host 127.0.0.1 --port 8080 --no-access-log
```

HTTP слушает loopback. Для доступа с другой машины используйте доверенный HTTPS
прокси. Передавайте Clerk session JWT в `Authorization: Bearer …`. Параметр
`clerk.audience` нужен, если токены выпускаются с заданной для Backend аудиторией.
Для каждого изменения передавайте `Idempotency-Key`. После `202 Accepted`
опрашивайте URL из заголовка `Location`. Для файлов используйте Base64 и
`expected_revision` в запросе записи. `null` разрешает создать новый файл.

## Документация

- [ADR](docs/decisions/0001-backend.md)
- [Механизмы, структура и эксплуатация](docs/operations.md)
- [OpenAPI](docs/openapi.json)
- [Отчёт о проверках](docs/test-report.md)
