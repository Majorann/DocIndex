<h1>
  <img src="./assets/logo.png" width="96" height="96" align="absmiddle" alt="">
  DocIndex
</h1>

[English](README.md) · [Справочник CLI](doc-index/references/cli.md) · [История изменений](CHANGELOG.md)

DocIndex ищет документы в локальной папке через командную строку или Codex. В результатах видны фрагмент текста, путь к файлу и место в источнике. Для поиска по словам используется SQLite FTS5. Дополнительно можно подключить распознавание сканов PDF и локальную модель для поиска по смыслу.

**Поддержка языков.** DocIndex оптимизирован для документов на русском и английском языках. Поиск по словам поддерживает текст Unicode и других языков, но для языков без разделителей слов (например, китайского и японского) поиск по отдельным словам ограничен. Морфологическое расширение рассчитано на русский и английский; оценка качества текста различает письменности, а не конкретные языки. По умолчанию OCR использует модели для кириллицы, а опциональный семантический поиск — многоязычную модель E5.

Скачайте wheel и SHA256SUMS из [релизов GitHub](https://github.com/Majorann/DocIndex/releases). Сверьте контрольную сумму и выполните `python -m pip install ./doc_index-1.0.1-py3-none-any.whl` в виртуальном окружении. Для примеров ниже понадобится копия репозитория.

**При обновлении с 1.0.0** запустите `doc-index --root ./documents update` в окружении с нужными для архива библиотеками и моделями OCR. Схема 2 сохраняется. При первом обновлении возможны повторное распознавание и создание новых файлов кэша. Проверьте вывод `cache-prune` перед применением `--apply`. Повторите сохранённые поисковые запросы, чтобы получить актуальные ссылки на фрагменты.

**Версия для разработки 1.1.0.dev0.** Карта архива, индекс связей, строгая проверка, Explore, Graph и Impact доступны в этой ветке. В релизе 1.0.1 их ещё нет. Перед проверкой на важном архиве сделайте резервную копию индекса. Запустите `doc-index --root ./documents update` один раз для построения связей из сохранённых фрагментов.

## Первый поиск

Понадобится Python 3.12 с поддержкой SQLite FTS5. Откройте терминал в корне проекта. Для двух примеров из репозитория не нужны сторонние библиотеки или модели.

```sh
python doc-index/scripts/doc_index.py --root examples/documents init --strict
python doc-index/scripts/doc_index.py --root examples/documents search "библиотеку" --json
```

В массиве `results` появится файл `поставка.txt`. Поле `source_locator` показывает диапазон строк найденного фрагмента. Для проверки английского примера найдите слово `library`.

Чтобы пользоваться короткой командой `doc-index`, установите проект из текущей папки в виртуальное окружение.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install .
doc-index --root examples/documents search "библиотеку"
```

В Linux и macOS активируйте окружение командой `source .venv/bin/activate`. Для установки могут понадобиться загрузки инструментов сборки.

## Работа со своими файлами

Замените `./documents` путём к существующей папке. При первом запуске DocIndex обходит вложенные папки и создаёт внутри выбранного каталога `.doc-index/`. Проверьте путь, чтобы случайно не проиндексировать всю домашнюю папку.

```sh
doc-index --root ./documents init --strict
doc-index --root ./documents update --strict
doc-index --root ./documents search "договор" --limit 5 --json
doc-index --root ./documents status --json
```

- Подставьте `file_id` из результатов в `get FILE_ID` для просмотра сведений или в `text FILE_ID` для чтения полного текста.
- После изменения документов запускайте `update`. Команда `verify` также обнаружит замену файла с сохранением размера и времени изменения.
- Если обработка завершилась частично, проверьте `status`, предупреждения поиска и поле `content_available`. С флагом `--strict` частичное обновление возвращает ненулевой код.
- Перед обновлением существующего индекса прочитайте [заметки о повторной обработке](CHANGELOG.md).

DocIndex отклоняет перенаправленные пути индекса, включая junction на месте `.doc-index`. После обновления версии запустите `update` для пересчёта строк внутри ZIP, затем `check --json`. Если кэш Markdown повреждён или создан без контрольной суммы, перед чтением через MCP восстановите его командой `text FILE_ID` из проверенного оригинала. Может потребоваться повторное распознавание текста. Подробнее в [инструкции по обслуживанию](doc-index/references/maintenance.md).

## Автоматическое обновление и история

Команда [watch](doc-index/references/watch.md) следит за уже проиндексированной папкой, пока открыт процесс. По умолчанию она проверяет папку каждые 10 секунд и ждёт 2 секунды стабильности перед обновлением. Для остановки нажмите Ctrl+C. Добавьте `--embed-limit 32`, чтобы считать эмбеддинги порциями до 32 фрагментов за цикл при наличии локальной модели.

```powershell
doc-index --root ./documents watch --once --strict
doc-index --root ./documents scans --limit 5
doc-index --root ./documents embedding-status
doc-index --root ./documents watch
```

В журнале `scans` хранятся счётчики по запускам. Для выборочного [пересчёта эмбеддингов](doc-index/references/embeddings.md) используйте `embed --file-id 1 --force`, подставив идентификатор файла. Лимит должен покрывать все его фрагменты.

Для нового индекса можно выбрать `init --chunk-strategy structured`. Этот [режим разбиения](doc-index/references/chunking.md) учитывает вложенные заголовки Markdown и границы абзацев. По умолчанию сохраняется `classic`. Смена режима в существующем индексе потребует повторной обработки документов.

## Несколько архивов

Для уже проиндексированных папок создайте общий список коллекций за их пределами. Каждый архив сохраняет свою конфигурацию и базу.

```powershell
doc-index --catalog ./collections.json collections add contracts ./contracts
doc-index --catalog ./collections.json collections add invoices ./invoices
doc-index --catalog ./collections.json search "поставка" --json
doc-index --catalog ./collections.json mcp --collection contracts --collection invoices
```

Для поиска в одной коллекции добавьте к поисковому запросу `--collection contracts`. Поле `document_id` объединяет имя коллекции и локальный номер файла. Проверяйте статусы в `collections`, если архив временно недоступен. [Управление коллекциями](doc-index/references/collections.md).

## Обновление и восстановление индекса

Версия 1.0 использует схему SQLite 2. Для существующего архива начните с диагностики.

```powershell
doc-index --root ./documents check --json
doc-index --root ./documents upgrade --json
doc-index --root ./documents backup ./snapshot
```

При статусе `current` обновление схемы не требуется. Для схемы 1 команда `upgrade --apply` создаёт резервную копию перед обновлением. При статусе `blocked` изучите список проблем. Команды `repair 12`, `restore ./snapshot` и `cache-prune` сначала показывают план. Для применения добавьте `--apply`.

Снимок содержит индекс и извлечённый текст. Оригиналы копируйте отдельно с сохранением относительных путей. Перед восстановлением остановите наблюдатель, MCP и другие процессы, работающие с целевым индексом. [Перенос и восстановление](doc-index/references/backup.md) · [Диагностика и ремонт](doc-index/references/maintenance.md).

## Реестры, аналитика и экспорт

Реестр читает сохранённые реквизиты из индекса. Если архив ещё не проходил извлечение или требуется распознать назначения сумм по новым правилам, выполните `doc-index --root ./documents update --extract`.

```powershell
doc-index --root ./documents registry --fields organizations,inn,amounts --all --save-query "Реестр сумм"
doc-index --root ./documents query "Реестр сумм" --export xlsx --output ./register.xlsx
doc-index --root ./documents registry --group-by organizations --sum amounts --all --export csv --output ./totals.csv
doc-index --root ./documents registry --missing inn
doc-index --root ./documents registry --conflict contract_numbers
doc-index --root ./documents stats --group-by folder --overview
```

Для каждой валюты и назначения выводится отдельный итог. Неопознанные назначения попадают в отдельную группу. Копии файлов учитываются отдельно. Несколько номеров в документе могут быть законными ссылками, поэтому проверяйте найденные расхождения по оригиналу.

Форматы выгрузки — JSON, JSONL, CSV, Markdown и XLSX. По умолчанию выгружается одна страница. Весь реестр можно выгрузить с `--all`, если он помещается в память. Файлы создаются без перезаписи. [Справка по запросам и экспорту](doc-index/references/cli.md#registries-and-exports).

## Связи и комплектность

Начните с `doc-index --root ./documents map --json`. Команда показывает файлы текущей папки и сводку по каждой вложенной папке. Открыть раздел можно через `map --folder Договоры`. Для MCP есть профиль `--profile lite` с семью инструментами чтения, включая `document_map` и `document_explore`.

Для проверки комплекта используйте `missing 12 --require act --strict`. Неоднозначные и противоречивые предположения не засчитываются. При пропусках или неполном охвате команда вернёт код 1. Дата в ссылке помогает различать одноимённые договоры. Для обхода до трёх переходов выполните `graph 12 --depth 3`. По умолчанию доступны два перехода, максимум пять.

В MCP вызовите [`document_explore`](doc-index/references/mcp.md#explore-a-linked-set), чтобы получить комплект с проверенными цитатами и списком пропусков. Команда [`graph 12`](doc-index/references/relations.md#типизированный-граф) покажет предполагаемые типы связей. Если в индексе есть две редакции, [`impact 12 19`](doc-index/references/impact.md) найдёт изменившиеся значения в документах, связанных с прежней редакцией.

Для договора с идентификатором 12 можно найти связанные документы, проверить даты и выяснить, хватает ли двух спецификаций и акта.

```powershell
doc-index --root ./documents relations 12
doc-index --root ./documents timeline 12
doc-index --root ./documents missing 12 --require specification:2 --require act
doc-index --root ./documents related --inn 1234567890
```

Проверяйте основания в `reasons`, расхождения в `conflicts` и охват в `coverage`. Команда `relation` сохраняет решение для двух конкретных редакций. [Правила и примеры](doc-index/references/relations.md).

## Копии, версии и сравнение

Возьмите идентификаторы файлов из результатов поиска. В примере файл 12 сравнивается с файлом 19.

```bash
doc-index --root ./documents duplicates
doc-index --root ./documents duplicates --similar --threshold 0.8
doc-index --root ./documents related 12
doc-index --root ./documents versions 12
doc-index --root ./documents compare 12 19 --mode fields --json
```

`duplicates` группирует копии по SHA-256 и оценивает объём повторных данных. Для старого индекса Windows выполните `update`, чтобы учесть жёсткие ссылки. С флагом `--similar` команда ищет совпадения текста в разных форматах. Проверяйте охват в `coverage`.

`versions` показывает возможные редакции среди активных файлов по времени изменения. Для проверки откройте сравнение по строкам (`lines`), разделам (`sections`) или реквизитам (`fields`). Сравнение проверяет оба оригинала и не изменяет их. [Описание команд](doc-index/references/cli.md#duplicates-and-revisions).

## Реквизиты, теги и ручные исправления

Команда `extract` показывает найденные значения, исходный текст и номера фрагментов. Добавьте `--save` для записи в индекс или используйте `update --extract` для всей папки. Подставьте идентификатор своего файла.

```powershell
doc-index --root ./documents extract 7 --json
doc-index --root ./documents update --extract --strict
doc-index --root ./documents list --category contract --where inn=0123456789
doc-index --root ./documents get 7 --json
```

В разделе [настройки извлечения](doc-index/references/entities.md) описаны пользовательские поля, правила классификации и ручная корректировка. Поле `effective` показывает значения, которые сейчас участвуют в фильтрации.

## Качество текста, OCR и таблицы

Начните с [проверки качества](doc-index/references/quality.md). Подставьте в команды идентификаторы документов и номера страниц из своего отчёта. Если в ответе есть `next_offset`, продолжите с `--offset`, даже если текущая порция не содержит замечаний.

```powershell
doc-index --root ./documents quality --issues-only --json
doc-index --root ./documents quality --file-id 7 --pages --json
doc-index --root ./documents pdf-review 7 2 --ocr --json
```

Для [сравнения текстового слоя с локальным OCR](doc-index/references/pdf-review.md) команда `pdf-review` повторно читает указанную страницу. Исходный файл и индекс остаются без изменений. Для автоматического распознавания проблемных страниц при индексации через pypdf предусмотрен отдельный параметр `pdf.selective_ocr`. Оценка качества основана на признаках повреждения текста и не гарантирует точность распознавания.

Команда [tables](doc-index/references/tables.md) читает таблицы из сохранённого текста CSV, Excel, Markdown и PDF с разметкой таблиц. Номера таблиц и столбцов начинаются с 1. Для выгрузки всех подходящих строк в стандартный вывод используйте `--csv`.

```powershell
doc-index --root ./documents tables 8 --json
doc-index --root ./documents tables 8 --table-id 1 --column 2 --contains "Москва" --csv
```

## Диагностика, ошибки и поиск

Команда [collect](doc-index/references/collect.md) сверяет файлы с индексом и возвращает цитаты с указанием источников. Бюджет оценивается по размеру JSON. Для чтения [раздела](doc-index/references/sections.md) подставьте `file_id` и `chunk_id` из выдачи вместо чисел в примере.

В JSON поле `matched_fields` показывает, где найдено совпадение. По имени можно найти документ, но для цитаты `collect` требуется совпадение по тексту или по смыслу. При проверке цитаты через MCP передавайте `source_hash` и `chunk_revision`. В CLI используйте `section FILE_ID CHUNK_ID --source-hash HASH --chunk-revision REVISION`. Если проверка не прошла, обновите индекс и повторите поиск.

```powershell
doc-index --root ./documents collect "оплата" --max-tokens 1500 --per-file 2
doc-index --root ./documents outline 1
doc-index --root ./documents section 1 3 --limit 1200
doc-index --root ./documents stats --group-by year --ext pdf
```

Для [сложных запросов](doc-index/references/cli.md#advanced-search) используйте `--expression`. Флаг `--morphology` подбирает похожие словоформы по окончаниям. Команда `list` выводит файлы по фильтрам без поисковой строки.

```powershell
doc-index --root ./documents search "(договор OR контракт) AND постав*" --expression --group-by-file
doc-index --root ./documents search "библиотека" --morphology --hide-duplicates
doc-index --root ./documents list --ext pdf --sort modified --desc
```

```sh
doc-index doctor
doc-index --root ./documents doctor
doc-index --root ./documents errors --format pdf
doc-index --root ./documents update --progress --strict
doc-index --root ./documents search "договор поставки" --exact --ext pdf --folder "Договоры"
doc-index --root ./documents search "оплата" --modified-from 2026-01-01 --inn 0123456789
```

Команда `doctor` проверяет окружение и индекс без скачивания моделей. В базовой установке предупреждения о недостающих дополнительных библиотеках ожидаемы. Команда `errors` показывает проблемные файлы и ошибки последнего сканирования. После исправления причины запустите `update`.

В терминале прогресс включается автоматически. Для журналов и JSON используйте `--progress`, для отключения — `--no-progress`. В поток ошибок выводятся путь, счётчик, скорость, примерное время до завершения и число ошибок. Это работает для `init`, `update`, `verify` и `embed`.

Повторяйте `--ext` для нескольких форматов. Режимы `--mode` включают `hybrid` (по умолчанию), `keyword`, `metadata` и `semantic`. Флаг `--exact` ищет последовательность слов в одном фрагменте. Фильтр `--inn` ищет 10 или 12 цифр в тексте файла.

После добавления метаданных доступны фильтры по организации, номеру, извлечённой дате и сумме. Например, `doc-index --root ./documents search "оплата" --org "Север" --amount-min 50000 --currency RUB`. Все параметры приведены в [справочнике](doc-index/references/cli.md#search-filters).

## Форматы и установка

| Возможность | Что потребуется |
| --- | --- |
| TXT, Markdown, CSV, текст и таблицы DOCX | Базовая версия |
| HTML, HTM, XML, EML | Базовая версия |
| PPTX, ODT, ODS | Базовая версия |
| ZIP | Зависит от форматов файлов внутри архива |
| DOC (Word 97–2003), RTF | olefile и striprtf |
| MSG (Outlook) | python-oxmsg |
| PNG, JPG, JPEG, TIF, TIFF | Pillow, Docling, RapidOCR и локальные модели |
| XLSX и XLS | openpyxl и xlrd |
| PDF с распознаванием сканов по умолчанию | Docling, RapidOCR и локальные модели |
| Текстовый PDF без OCR | pypdf и значение `pypdf` для `pdf.parser` в `.doc-index/config.json` |
| Поиск по смыслу | sentence-transformers и локальная многоязычная модель E5 |

**Если индекс уже создан**, он сохранит прежний список расширений. Выберите нужные форматы или подключите все сразу. Команда сохраняет выбор в `.doc-index/config.json` и обновляет индекс.

```powershell
doc-index --root ./documents update --add-format doc --add-format rtf
doc-index --root ./documents update --add-format all --progress
```

Новые индексы по умолчанию включают все форматы. При работе с закрытыми данными учитывайте, что в поиск попадают письма и документы внутри ZIP. Для старого Word извлекается основной текст документов 97–2003 без пароля. Поиск по письмам охватывает заголовки и тело. Вложения и вложенные ZIP пропускаются. Для результатов из архива сохраняется внутренний путь. Для многостраничного TIFF указывается номер кадра, для презентации — слайд, для ODS — лист и строки. [Ограничения форматов](doc-index/references/cli.md#formats-introduced-in-05).

**Полная установка для Windows** скачивает библиотеки и модели в отдельное окружение. Запускайте индексацию и поиск через один и тот же скрипт, чтобы использовать это окружение.

```powershell
powershell -File doc-index/scripts/setup-runtime.ps1
powershell -File doc-index/scripts/doc-index.ps1 --root ./documents init --strict
powershell -File doc-index/scripts/doc-index.ps1 --root ./documents embed --limit 1000 --json
powershell -File doc-index/scripts/doc-index.ps1 --root ./documents search "договор" --json
```

Повторяйте `embed`, пока `remaining` не станет равным нулю. Значение `semantic` в `channels` подтверждает, что результат найден по смыслу. На больших архивах поиск может занимать больше времени из-за полного перебора векторов.

Дополнительные функции можно установить отдельно. Например, `python -m pip install ".[office,pdf]"` добавит чтение офисных форматов и текстовых PDF. Для распознавания используйте `.[ocr]`, для поиска по смыслу — `.[semantic]`, для сервера — `.[mcp]`, для всех возможностей — `.[all]`. Допускаются совместимые исправления версий. Проверенные версии прямых зависимостей закреплены в [requirements.txt](doc-index/requirements.txt) и [requirements-mcp.txt](doc-index/requirements-mcp.txt). Модели нужно подготовить отдельно. Подробнее в [инструкции по окружению](doc-index/references/runtime.md).

## Подключение ИИ-клиентов по MCP

В корне репозитория установите сервер в виртуальное окружение и подготовьте папку с документами.

```sh
python -m pip install ".[mcp]"
doc-index --root examples/documents init
```

В [инструкции для Codex, Claude Desktop и VS Code](doc-index/references/mcp.md) выберите конфигурацию клиента и замените пути на абсолютные. Клиент сам запустит `doc-index-mcp --root <папка>` через stdio. Для проверки попросите его найти слово «библиотеку» и привести цитату с именем файла и номерами строк.

По умолчанию доступны поиск, чтение, диагностика и поиск дубликатов. Флаг `--allow-update` разрешает обновлять индекс и рассчитывать эмбеддинги. Клиент может передавать найденный текст своему провайдеру. Подключайте только папки, содержимое которых можно ему показывать.

## Codex и конфиденциальность

Для подключения [навыка Codex](doc-index/SKILL.md) скопируйте всю папку `doc-index/` в каталог навыков Codex. Установка CLI через pip оставляет файлы навыка в репозитории.

DocIndex читает исходники без изменений. Индекс может содержать полный текст, имена файлов, описания и векторы. Защищайте его так же, как оригиналы. После удаления документа запустите `update` и посмотрите список устаревших копий через `cache-prune`. Команда `cache-prune --apply` удалит перечисленные копии Markdown. Записи в базе и описания могут сохраниться.

Локальный разбор и поиск работают без облачной языковой модели. При создании описаний или пересортировке результатов через агента фрагменты могут передаваться его провайдеру. Учитывайте это при работе с закрытыми документами. Ограничения памяти и времени парсера не гарантируют изоляцию от вредоносных файлов.

## Разработка

[Результаты нагрузочного тестирования и команды для повторного запуска](BENCHMARKS.md)

Запустите `python -m unittest discover -s doc-index/tests -v`. Для проверок XLSX, DOC, RTF и MSG нужны соответствующие библиотеки из полного окружения. Отдельная проверка OCR требует Windows, полного окружения и шрифта Arial. Команды сборки и проверки приведены в [руководстве для участников](CONTRIBUTING.md).

Код DocIndex распространяется по [лицензии MIT](LICENSE). У сторонних библиотек и моделей свои условия.
