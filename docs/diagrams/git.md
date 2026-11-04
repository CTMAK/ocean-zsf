# Git Repository Overview

Ветка main отслеживает origin/main. В локальной истории есть пользовательский коммит e547ac4 (Ocean ZFS test server). PNG показывает фактические локальные refs и состояние рабочей папки; сетевой fetch автоматически не выполняется. Commit/push выполняет пользователь.

![Git Repository Overview](generated/git-overview.png)

Для обновления из корня репозитория:

```bash
python docs/scripts/render_git_overview.py
```

[Исходник генератора](../scripts/render_git_overview.py) · [Зависимость](../scripts/requirements-git-visualization.txt)
