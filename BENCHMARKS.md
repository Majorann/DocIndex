# DocIndex performance / Производительность DocIndex

## 1.1.0.dev0 · Indexing and retrieval / Индексация и поиск

Baseline / База для сравнения — [5dae4b0](https://github.com/Majorann/DocIndex/commit/5dae4b0383929a8621e2ca08ce0117004e35bea0).
Linux x86_64, Python 3.12.16, SQLite 3.55.0. Median wall time per call / Медиана времени на вызов.

| Scenario / Сценарий | 5dae4b0, ms | 1.1.0.dev0, ms | Samples per version / Замеров на версию |
| --- | ---: | ---: | ---: |
| Contract → act / От договора к акту, 2 000 TXT | 145.55 | 1.88 | 7 |
| Act → contract / От акта к договору, 2 000 TXT | 154.72 | 1.88 | 7 |
| Graph / Граф от договора, 2 000 TXT | 148.64 | 2.18 | 7 |
| Required act / Проверка наличия акта, 2 000 TXT | 146.06 | 1.26 | 7 |
| Required act, one party / Проверка акта при общем ИНН | 296.63 | 1.25 | 7 |
| All relations, one party / Все связи при общем ИНН | 293.19 | 108.39 | 7 |
| Graph, one party / Граф при общем ИНН | 322.97 | 141.72 | 7 |
| Initial fill, in-process / Заполнение в одном процессе, 2 000 TXT | 892.30 | 1 120.73 | 3 |
| Cold index with isolated workers / Первичная индексация с изоляцией, 12 разных TXT | 1 447.11 | 1 397.21 | 3 |
| Cold index, identical files / Первичная индексация, 12 копий | 124.88 | 125.86 | 3 |
| Unchanged update / Обновление без изменений | 170.79 | 169.37 | 15 |
| Update one file / Изменён один файл | 297.84 | 289.80 | 15 |
| Verify / Проверка хешей | 325.42 | 316.31 | 15 |
| Keyword search / Поиск по слову | 11.13 | 10.76 | 27 |
| Search + 4 quotes / Поиск и 4 цитаты | 6.93 | 6.31 | 15 |
| Vector scan / Перебор 50 000 векторов | 83.67 | 81.46 | 15 |

### Reproduction / Как повторить

Use the **same** [benchmark.py](doc-index/tests/benchmark.py) from this branch in both checkouts. Copy it into the baseline's `doc-index/tests` directory under a new name. The older harness patches the wrong modules after the parser and embedding code moved. Run the first command once per version and alternate the second command across versions in three pairs (AB, BA, AB). Pool the individual timings for each scenario.

Для обеих версий возьмите один и тот же [benchmark.py](doc-index/tests/benchmark.py) из этой ветки. В старом варианте подмена парсера и модели после разделения модулей не работает. Скопируйте скрипт в `doc-index/tests` старой версии под отдельным именем и укажите это имя при запуске. Первую команду выполните по разу для каждой версии. Вторую повторите тремя парами в порядке AB, BA, AB. Для медианы объедините отдельные замеры каждого сценария.

```sh
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
python doc-index/tests/benchmark.py --files 0 --cold 0 --links 2000 --shared-party 1000 --repeats 7
python doc-index/tests/benchmark.py --files 2000 --cold 12 --links 2001 --quotes --repeats 5 --vectors 50000
```

### Interpretation / Что показывают замеры

- Both versions found the act in the 2,000-file case. The seven link timings exclude a warm-up and CLI startup. This sparse archive contains one contract, one matching act added last and unrelated notes. At 2,001 files, the old forward scan flagged incomplete coverage and missed the act. The new index loaded two candidates and found it. SQLite page size × page count grew from 2,994,176 to 3,424,256 bytes (+14.4%) on that archive.
- In the shared-party archive, 1,000 contract/act pairs have the same organization and tax ID. Completeness checks loaded just the matching pair. Relations and graph still considered all 2,000 documents, returning 1,999 links and 2,002 edges respectively, including weak matches. Timings cover the first page with totals.
- In the separate 2,000-file update workload across 200 folders, the initial in-process fill cost 25.6% more to persist the relationships. It uses one batch and excludes isolated worker startups. Timed updates use normal workers. Small differences may reflect noise.
- All four files matched the exact phrase in both versions. With a separate 512-token estimate per file, the phrase appeared in 0/4 baseline excerpts and 4/4 new excerpts. Vector results matched in all ten positions using seeded 384-dimensional vectors and a precomputed query. These synthetic tests exclude OCR and model inference.

- На 2 000 файлах обе версии нашли акт. Первые семь строк измерены после прогрева без запуска CLI. В архиве один договор, один акт, добавленный последним, и посторонние записки. На 2 001 файле старый поиск от договора предупредил о неполном охвате и пропустил акт. Новый индекс загрузил двух кандидатов и нашёл акт. Размер базы по числу и размеру страниц SQLite вырос с 2 994 176 до 3 424 256 байт (+14,4%).
- В архиве с общим контрагентом у 1 000 пар «договор и акт» совпадают организация и ИНН. Для проверки комплекта загружены только два документа. Полный поиск связей и граф по-прежнему учитывают все 2 000 файлов, включая слабые совпадения. Найдены 1 999 связей и 2 002 ребра соответственно. Замер включает расчёт итогов и формирование первой страницы.
- В отдельном архиве из 2 000 TXT в 200 папках заполнение базы в одном процессе замедлилось на 25,6% из-за сохранения связей. Здесь использован один пакет без запуска отдельных процессов для парсера. Обновления измерялись в обычном режиме. Небольшие различия могут быть шумом.
- Оба поиска по точной фразе нашли все четыре файла. При отдельном бюджете в 512 оценочных токенов на файл фраза попала в 0 из 4 старых цитат и во все 4 новые. Для синтетических векторов размерности 384 и готового вектора запроса совпали все десять результатов и их порядок. Скорость OCR и работы моделей здесь не измерялась.

## 0.3.0 → 0.4.0 · Historical results / Предыдущие замеры

[English notes](#method) · [Методика на русском](#методика)

| Scenario / Сценарий | 0.3.0, ms | 0.4.0, ms | Speedup / Ускорение | Runs / Замеров |
| --- | ---: | ---: | ---: | ---: |
| Initial index, 24 distinct TXT / 24 разных файла | 8 274.44 | 7 886.44 | 1.05× | 1 |
| Initial index, 24 identical TXT / 24 копии | 8 371.11 | 532.66 | 15.72× | 1 |
| Unchanged update / Без изменений | 2 800.92 | 514.40 | 5.45× | 3 |
| One updated file / Изменён один файл | 3 089.61 | 838.59 | 3.68× | 3 |
| Verify all hashes / Проверка хешей | 3 969.15 | 1 646.19 | 2.41× | 3 |
| Pending folders / Очередь папок | 32.15 | 4.21 | 7.64× | 3 |
| Keyword + metadata / Поиск по словам и метаданным | 24.74 | 22.35 | 1.11× | 9 |
| Cached full text / Чтение из кеша | 7.19 | 4.04 | 1.78× | 9 |
| Exact vector scan / Перебор 50 000 векторов | 241.85 | 208.17 | 1.16× | 5 |
| Exact vector scan / Перебор 500 000 векторов | 2 115.74 | 1 969.94 | 1.07× | 5 |

## Run locally / Локальный запуск

```sh
python doc-index/tests/benchmark.py --files 2000 --cold 24 --repeats 3 --vectors 50000
python doc-index/tests/benchmark.py --files 0 --cold 0 --vectors 500000
```

## Method

Windows, AMD Ryzen 7 5700X, 32 GiB RAM, Python 3.12.14, SQLite 3.53.1. Timings are wall-clock medians from the same machine and Python environment. The two initial-index scenarios are single observations. Small changes can reflect measurement noise. The benchmark uses temporary directories and prints raw timings in milliseconds. Use the same benchmark script with each version of the two Python scripts. Omit `--vectors` to skip NumPy. Allow several GiB of temporary disk space for the larger run.

- Initial indexing includes database creation, worker startup, parsing and cache writes. The duplicate case had 23 cache hits in 0.4.0. Distinct files still launch independent workers.
- The incremental workload uses 2,000 short synthetic TXT files across 200 subfolders, plus the root. Initial preparation runs the parser in-process and is excluded. Measured updates use normal worker isolation and checkpoints every 25 files. One change includes writing the edit. The script checks counters, the search hit, cached content, FTS row count and SQLite quick check.
- Search and full-text latencies measure calls in a warm Python process. They exclude CLI startup. Full-text reads still verify the source hash. Search uses a unique reference with no stored embeddings.
- Vector measurements use seeded normalized 384-dimensional float32 vectors in SQLite and a precomputed query. They include retrieval, scoring and top-10 selection after a warm-up. Model loading and inference are excluded. Both versions returned the same ten chunk IDs in the same order at both sizes. Search cost remains linear. These numbers do not estimate OCR throughput or model quality.

## Методика

Замеры выполнены на одном компьютере с Windows, Ryzen 7 5700X, 32 ГиБ ОЗУ, Python 3.12.14 и SQLite 3.53.1. В таблице приведены медианы в миллисекундах. Для первых двух строк проведено по одному запуску. Небольшие различия могут объясняться колебаниями нагрузки. Для сравнения используйте один и тот же сценарий с обеими версиями скриптов. Все файлы создаются во временной папке. Для векторной части нужен NumPy, для большого запуска оставьте несколько гигабайт свободного места.

- Первичная индексация включает создание базы, запуск процессов, разбор и запись кеша. Из 24 копий в версии 0.4.0 повторно использованы 23 результата.
- Для обновления подготовлены 2 000 коротких TXT в 200 подпапках. Первичное заполнение базы идёт в одном процессе вне замера. Измеряемые обновления используют обычную изоляцию парсера и контрольные точки через 25 файлов. Время правки включает запись файла. Проверяются счётчики, результат поиска, текст из кеша, количество записей FTS и целостность SQLite.
- Поиск по уникальному идентификатору и чтение текста измерены внутри уже запущенного Python. При чтении кеша хеш исходника проверяется заново. В этом архиве нет векторов.
- Векторный поиск измерен отдельно на нормализованных синтетических векторах размерности 384 в SQLite. После прогрева измерены чтение, вычисление сходства и выбор десяти лучших результатов. Вектор запроса подготовлен заранее. Время загрузки модели и обработки запроса исключено. На обоих объёмах совпали все десять идентификаторов и их порядок. Стоимость поиска остаётся линейной. Скорость OCR и качество модели по этим цифрам оценивать нельзя.
