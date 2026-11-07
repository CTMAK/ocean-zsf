# Локальные Git hooks

Hooks хранятся в `.githooks/`, общий код — `scripts/git_checks.py`.
Установка для каждой локальной копии (Python 3.12+):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-ci.txt
make hooks-install
```

`pre-commit` проверяет `git diff --cached --check` и изменённые YAML
из индекса, используя также staged-версию `.yamllint.yml`.
Предупреждения YAML считаются ошибками, как в CI. Неиндексированные
правки не подменяют проверяемое содержимое.

`pre-push` запускает unit-тесты текущего рабочего дерева с
`ResourceWarning` как ошибкой. Push только с удалениями refs пропускается.
Проверяется текущий checkout, а не содержимое всех отправляемых refs;
CI проверяет отправленный commit отдельно. Для точной локальной проверки
сначала сохраните изменения и переключитесь на отправляемую ветку.
Реальные VM/Docker/FUSE/ZFS runners автоматически не запускаются.

Python выбирается из переменной `PYTHON`, затем `.venv/bin/python`,
затем `python3`. Для ручной проверки:

```bash
.githooks/pre-commit
make test
```

`core.hooksPath` — локальная настройка Git, после нового clone повторите
`make hooks-install`. Проверка: `git config --get core.hooksPath`.
Отключение: `git config --local --unset core.hooksPath`.
Hooks не устанавливают зависимости и не форматируют файлы автоматически.
Ruff остаётся отдельной проверкой CI у Storage.
