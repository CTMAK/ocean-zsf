# Источники и проверка Ocean ZFS

Срез интеграции на 15.11.2026: Backend .93/PostgreSQL и Node .92/Docker
реализованы отдельно; дубли исходников Backend удалены. Storage RPC и schema
этой актуализацией не менялись. Текущая регрессия — 33 unit tests; датированные
VM/ZFS результаты ниже не объявляются повторно выполненными.

Дата: 04.11.2026. Ниже сохранена **историческая проверка архитектурного этапа** до реализации. Актуальная реализация: [implementation.md](implementation.md), проверки прототипа на VM: [test-report.md](test-report.md). Исторические записи об отсутствии кода/Git не описывают текущее состояние.

## Основания

- Задание пользователя от 04.11.2026: dataset на проект, Node Agent для MVP, архитектура без реализации.
- Успешно прочитанный через Obsidian MCP `Projects/Linux/Ocean/Ocean_Architecture_Context.md`, версия 0.1 от 03.11.2026. Изменения решений отмечены в основном документе.
- [OpenZFS zfsprops](https://openzfs.github.io/openzfs-docs/man/master/7/zfsprops.7.html): значения и смысл свойств. Документация master не означает выбора версии master для production; версии нужно закрепить отдельно.
- [OpenZFS zfs-send](https://openzfs.github.io/openzfs-docs/man/master/8/zfs-send.8.html): возможности резервной передачи.
- [Linux exports(5)](https://man7.org/linux/man-pages/man5/exports.5.html): ограничения NFS exports и security flavors.
- [Linux openat2(2)](https://man7.org/linux/man-pages/man2/openat2.2.html): примитивы ограниченного разрешения путей.
- [SQLite WAL](https://www.sqlite.org/wal.html) и [SQLite Backup API](https://www.sqlite.org/backup.html): ограничения сетевой работы и согласованная копия БД.

Рекомендованные интервалы, свойства, dataset layout и API — предложения Ocean, а не предписания источников. Точные форматы и поддержка resume трёх harness не проверялись: неизвестны закреплённые версии, для DeepSeek не указан конкретный продукт.

## Актуальная проверка прототипа v0.1

Подготовительный этап опубликован в Git: Storage `ddf0958`, Node `2136101`.
Storage 33 и Node 43 локальных теста прошли перед push. Полный test-v1 lifecycle,
restore и короткие lease renewal/expiry/revoke проверены на VM отдельными fixtures.
Подробные границы и сохранённые ресурсы: [test-report.md](test-report.md).

Основные архитектурные схемы показывают текущий код; целевые модели сохранены
отдельно и помечены «Планируется». Git PNG обоих проектов обновляется по реальным
refs/status. Рендеринг Mermaid и отображение .mmd-встраиваний в Obsidian не
подтверждены; успешное текстовое чтение не является рендерингом.

## Первичная проверка архитектурного этапа (история)

| Уровень | Результат и граница |
|---|---|
| Repository first | Рабочая папка пуста до создания документов; исходного кода, ADR и sync-state нет. Существующие исходники не изменялись |
| Контекст | Прочитан через MCP; принятое в новом задании решение Node Agent имеет приоритет над старой рекомендацией |
| Согласованность | Ручная сверка ролей, dataset/state refs, основного и ошибочного пути, ER-кратностей и nullable полей; схема концептуальная |
| Ссылки | Локальные Markdown-ссылки автоматически проверены на наличие файлов. Полные wikilinks указывают на целевой Obsidian-префикс |
| Mermaid | Проверены декларации и отсутствие Markdown-обёрток/wikilinks внутри `.mmd`; это не parser validation. Локальные mermaid/mermaid-cli отсутствуют, автоматический синтаксический разбор и render не выполнены |
| Obsidian rendering | Чтение `.mmd` не подтверждает отображение. Поддержка embed соответствующим плагином и визуальный render не подтверждены; формат автоматически не менялся |
| Git | `git status` сообщает отсутствие Git-репозитория; `.git` — пустой каталог среды только для чтения. Git PNG неприменим, фиктивная история/картинка не создавалась |
| GitHub | Попытка `gh repo create CTMAK/ocean-zsf --private` завершилась `error connecting to api.github.com`; auth status также сообщил invalid token. Не установлено, относится ли auth-диагноз к credentials или сетевой недоступности; remote создание не подтверждено. Private выбран как консервативный вариант видимости |
| Публикация | Цель `Projects/Linux/Ocean/ocean-zfs/`, с учётом переноса пользователем в Projects/Linux/Ocean. Полнота текстовой синхронизации подтверждается только итоговым read-back/hash отчётом текущего запуска |

## Эксперименты до согласования реализации

1. Scoped filesystem: git checkout/build, npm/pip, много мелких файлов, большие binaries, rename, hardlink policy, symlink escape, mmap, locks, fsync, cache invalidation. Сравнить с NFS на реальном NIC/pool, latency p50/p95/p99 и throughput.
2. Adversarial scope: root Node с чужими UID/filehandles, traversal и archive paths, symlink/rename races, inode reuse, `.zfs/snapshot`, соседний tenant, cross-grant aliases. Для NFS-варианта честно показать разрешённый host-level blast radius.
3. Fencing: partition старого Node, старые handles/in-flight writes, истечение lease, replay старого grant, crash Backend между FS и DB commit. Новый writer не стартует до проверенного server fence.
4. Harness каждой закреплённой версии: start → turn → quiesce → checkpoint → новый Node/container → resume native ID. SQLite WAL/busy, JSONL tail, ancillary files, plugin compatibility, credentials и абсолютные пути проверяются отдельно.
5. Editor barrier: две вкладки, несохранённый offline буфер, конфликт revisions, фоновый subprocess после turn, сетевой обрыв при сохранении. Отсутствие потери буфера и конкурентной записи подтвердить на сервере.
6. Backup/disaster: оборванный incremental receive, потеря базы, нет ключа, restore files + session + metadata DB, fencing старого primary, фактические RPO/RTO. Scrub не заменяет эти испытания.
7. Ёмкость: ENOSPC во время checkpoint, quota live/history/state, массовая замена Office/binaries, snapshot count и dataset count. Сравнить lz4/zstd и recordsize на репрезентативных данных.

Во время первичного проектирования эти эксперименты не выполнялись. Впоследствии пользователь разрешил реализацию и установку. Подтверждённое подмножество перечислено в актуальном test-report; остальные пункты не считать пройденными.
