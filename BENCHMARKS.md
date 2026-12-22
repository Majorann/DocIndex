# DocIndex performance / Производительность DocIndex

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
