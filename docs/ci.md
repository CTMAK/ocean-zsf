# Проверки GitHub Actions

Workflow: `.github/workflows/ci.yml`, Python 3.12, ubuntu-latest.
Исходный шаблон: https://github.com/prog-time/workflows,
commit `8db7f377d9aa9147e12ed826f5cc1ed29a4ed394`.

CI запускается на push main/develop и pull requests в main/develop.
YAML lint и unit tests идут независимо; сборка wheel/sdist зависит от unit tests.
Python lint выполняется отдельно с текущим Ruff-конфигом. При исходном
подключении CI зафиксированы 87 нарушений (81 E501 и 6 E402); этот исторический
счётчик не объявляется новым прогоном. Ошибки исходников этой документационной
актуализацией не скрываются и не исправляются.

## Локальная проверка

```bash
python -m pip install -r requirements-ci.txt
make lint-yaml
python -W error::ResourceWarning -m unittest discover -v
python -m build
```

Unit tests используют локальные fixtures/подменённые службы. Они не подтверждают
реальный Docker/Podman/FUSE/ZFS, развёртывание VM и межрепозиторную совместимость.
VM runners остаются ручными; hosted CI не получает private lab credentials.

Автоматической доставки на VM нет. deploy/install.py устанавливает службу
на подготовленном хосте; transport/credentials и порядок обновления задаются
оператором. Последний push не означает автоматический deploy сервера.
Git-flow/rules-sync workflows не добавлены: develop и rules/sync.yml при исходной
настройке отсутствовали. Состояние GitHub Actions после нового push проверяется
отдельно, локальные tests не объявляются результатом hosted CI.
