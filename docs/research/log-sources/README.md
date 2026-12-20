# Задача 1. Источники данных и контракты лога и журнала

**Для разработчика и тестировщика · 20.12.2026 · результат задачи 1 из [docs/task-log.md](../../task-log.md#9-задачи-для-выдачи-в-работу)**

База: пакет 2.1.3, [обёртка](../../../spk/package/yandex-disk) без изменений, rclone v1.74.3 (суммы из [build.sh](../../../build.sh)), Linux x86_64. Учётная запись Яндекса и пользовательские файлы не использовались.

Опыты раздела 2 повторены на стенде и расширены до 25 сценариев. Проверено, какие поля даёт штатный движок, что добавляет минимальное расширение rclone и что может собрать безопасный сборщик без сырых копий. Ниже: таблица полей с примерами, контракт события v1, решение о поставке движка и модуля, план замены зависимостей от `--log-file`.

[Как воспроизвести](#как-воспроизвести) · [Сценарии](#сценарии-и-наблюдения) · [Выводы](#главные-выводы) · [Поля](#поле--источник--пример--что-делать-при-отсутствии) · [Контракт v1](#контракт-события-v1) · [Поставка](#решение-о-поставке-движка-и-модуля) · [Замена `--log-file`](#план-замены-зависимостей-от---log-file) · [Не проверено](#что-не-проверено)

## Как воспроизвести

```sh
python3 docs/research/log-sources/lab.py check                  # всё: штатный и расширенный движок
python3 docs/research/log-sources/lab.py check --engine stock   # без сборки Go
python3 docs/research/log-sources/lab.py check --only s02-control-4-2-1
python3 docs/research/log-sources/lab.py update                 # переписать results/ после осознанного изменения
```

Нужны Linux x86_64, `python3`, `openssl`, `sh`, для расширенного движка ещё `git`, `curl`, `tar`. Сеть нужна один раз: скачать rclone (если архива нет в `downloads/`), Go 1.26.4, исходники rclone и модули. Всё скачанное и собранное лежит в кэше `$YD_LAB_CACHE` (по умолчанию `/tmp/yd-log-lab-cache`), проверяется по SHA-256 и в репозиторий не попадает. `check` завершается кодом 1 и печатает diff, если факты разошлись с `results/`. Полный прогон занимает около 5 минут.

**Почему результат не зависит от машины.** Каждый сценарий создаёт свой временный каталог, поднимает стенд и удаляет всё после себя. В `results/` записываются только нормализованные факты: коды, счётчики, множества путей, имена полей, образцы событий с метками вместо времени, trace-id и замеров. Значения, которые менялись между прогонами, найдены повторными `check` и исключены с объяснением в [lab.py](lab.py) (`VOLATILE_*`, `stable_code`, `sample_of`). Перед записью `lab.py` проверяет, что в фактах нет ни одной контрольной строки-секрета. Сводные выводы ниже не переписаны руками: их пересчитывает `results/summary.json`. Последний `check` прошёл по всем 52 файлам.

| Путь | Что это |
|---|---|
| [lab.py](lab.py) | Сценарии, запуск настоящей обёртки `yandex-disk sync` с `YD_*` и `RCLONE=<сборщик>`, извлечение фактов, `check`/`update` |
| [stand/fakeyandex.py](stand/fakeyandex.py) | HTTP-прокси с подменой TLS тестовым CA и поддельный API Диска (ресурсы, загрузка, скачивание, OAuth). Режимы прокси и правила сбоев. Ведёт «истину» — что реально пришло в сеть |
| [collector/ydcollect.py](collector/ydcollect.py) | Прототип сборщика: читает JSONL rclone и канал fd 3, пишет только события контракта v1. Эталон логики будущего модуля |
| [patch/rclone-v1.74.3-ydevents.patch](patch/rclone-v1.74.3-ydevents.patch) | Минимальное расширение движка: типизированные события HTTP, повторов и пауз в отдельный fd |
| [patch/build-ext.sh](patch/build-ext.sh) | Воспроизводимая сборка штатного и расширенного движка из исходников для amd64/arm64 и пробы модуля |
| [patch/module-probe](patch/module-probe) | Оценка размера будущего модуля по его зависимостям из стандартной библиотеки Go |
| `results/stock/*.json` | Штатный бинарник: режим `current` (пакет 2.1.3 как есть) и `collect` (тот же движок через сборщик) |
| `results/ext/*.json`, `results/ext/build.json` | Расширенный движок через сборщик; размеры, суммы и воспроизводимость сборки |
| `results/summary.json` | Сводка по всем сценариям: где счётчики 2.1.3 расходятся с подтверждёнными результатами, совпадает ли расширенный движок со штатным |

В режиме `current` сборщик только добавляет `--ca-cert` стенда и сразу передаёт управление rclone, поведение пакета 2.1.3 не меняется. В режиме `collect` он убирает `--log-file/--log-format`, добавляет `--use-json-log --color NEVER` и читает stderr, stdout и, у расширенного движка, fd 3. Сырой поток не сохраняется даже временно, контрольные строки в нём только подсчитываются в памяти (`secrets_seen_in_raw_stream`).

## Сценарии и наблюдения

«Истина» — запросы, которые стенд реально получил. Сокращения: Т — текущая версия 2.1.3, С — штатный движок через сборщик, Р — расширенный движок через сборщик.

| Сценарий | Что показали опыты |
|---|---|
| s01 первый запуск | Т: `sync.state` 0/0/0/0, хотя передано 4 файла. С: добавлено 3 NAS→Диск и 1 Диск→NAS, подтверждён 1 каталог на NAS, 2 каталога на Диске только запланированы |
| s02 контрольный 4/2/1 | Т: 5/3/2/1. С и Р: добавлено 3+1, обновлено 1+1, удалён 1 на Диске — ровно 4/2/1. Каталог `new` дважды получает «Making directory» |
| s03 без изменений | Все нули, 5 запросов списка. С: `engine.no_changes`, `stats.checks=14`, передач 0 |
| s04 500 ×2 на список | Т и С: следов нет, синхронизация успешна. Р: 2 `http.request` с 500, 2 `http.retry http.500`, пауза `http.backoff` |
| s05 429 + Retry-After | Т и С: следов нет. Р: `429` с `retry_after`, повтор и успех |
| s06 обрыв загрузки | Т: «отправлено 2» при одном переданном файле, автоматический `--resync`, **подписанный адрес загрузки 10 раз в `rclone.log`**. С: `net.closed` на `upload PUT`, 1 подтверждённое добавление. Р: 10 неудачных PUT, 10 повторов. Сборщик ничего секретного не сохранил |
| s07–s11 прокси 403, порт закрыт, 407, молчит, чужой CA | Т: везде `resync-failed` без причины. С и Р: `proxy.rejected`, `proxy.refused`, `proxy.auth_required`, `net.closed`, `tls.unknown_authority`. Отказ прокси отличается от ответа API: истина показывает отсутствие TLS и HTTP |
| s12 API 401 | `api.http_401` + `UnauthorizedError` |
| s13 API молчит | `net.timeout` на `api GET resources`. Число повторов до тайм-аута зависит от скорости машины |
| s14 OAuth `invalid_grant` | `oauth.invalid_grant`, узел `oauth`, `POST token`. Описание ошибки от сервера с контрольной строкой rclone не выводит даже в сырой поток |
| s15 нет refresh token | Т: `resync-failed` без причины в `sync.state`. С: `auth.no_refresh_token` (уровень critical) до сети |
| s16 нет конфигурации, s17 занята блокировка | Только обёртка: движок не запускался. Эти события должна писать сама обёртка (задача 3) |
| s18 файл против папки | `fs.is_dir_conflict`. Т: «отправлено 1» без передачи и автоматический `--resync` |
| s19 потеряна база bisync | Сигнал `engine.prior_listings_missing` из текущей попытки, обёртка восстановилась. Т: счётчики 0, хотя файл передан |
| s20 403 прокси в обычном запуске | `proxy.rejected` + `engine.listing_failed` + `engine.retryable_abort`, rc 7. Т: `rc=7` без причины |
| s21 на Диске изменилось только время | Т: «получено 3», хотя данных не передавалось (по истине скачиваний нет). С: 3 `object.result` с `action=mtime_update` и 0 байт, в добавления и обновления не входят |
| s22 `-vv --dump headers` | 195 отладочных строк, подписанный адрес 4 раза в сыром потоке. Повторы видны и у штатного движка, но этот режим запрещён без фильтра в памяти |
| s23 OAuth: обновление успешно | Т и С: следов нет. Р: `oauth POST token 200`. Новый access token нигде не сохранился |
| s24 имя прокси не разрешается | `proxy.dns` |
| s25 локальный файл без прав | `fs.permission`, второй файл передан. Т: «отправлено 2» и автоматический `--resync` |

## Главные выводы

1. **Счётчики 2.1.3 недостоверны.** Подсчёт по `Queue copy`/`Copied (replaced existing)` расходится с подтверждёнными результатами в 8 из 25 сценариев: s01, s02, s06, s18, s19, s21, s23, s25 (`summary.json`). Первый запуск всегда даёт нули, неудачная передача и конфликт считаются отправленными, изменение одного времени — полученным. Сборщик по подтверждениям `Copied (new)`, `Copied (replaced existing)`, `Deleted` даёт ровно 4/2/1 на контрольном наборе.
2. **Автовосстановление срабатывает шире, чем задумано.** rclone пишет «Must run --resync» при любом критическом прерывании. Поэтому 2.1.3 запускает `--resync` после обрыва сети (s06), конфликта (s18) и ошибки прав (s25). Второй `--resync` падает с той же ошибкой, а исходная причина в `sync.state` теряется.
3. **В `rclone.log` 2.1.3 попадают подписанные адреса загрузки** — при ошибке передачи на уровне INFO (s06). Сборщик их не сохраняет: в сохранённых событиях всех сценариев контрольных строк 0.
4. **Ошибки соединения различимы штатным движком.** Сборщик по тексту ошибки уровня ERROR определяет класс и узел (`proxy.*`, `tls.*`, `dns`, `net.*`, `oauth.*`, `api.http_NNN`), не сохраняя сам текст. Это закрывает исходную жалобу «ошибка была, а почему — непонятно».
5. **Успешные запросы, тайминги, повторы 5xx/429 и обновление токена штатный движок на INFO не показывает** (s04, s05, s23). Их даёт только расширение. `-vv` показывает повторы, но приносит в поток секреты и запрещён разделом 3.1.
6. **Подтверждение каталога на Диске отсутствует у обоих движков.** Yandex backend не пишет «Made directory with metadata». У расширенного движка видно `PUT resources 201`, но без пути. Поэтому каталоги на Диске пока `dir.planned` (не подтверждено).
7. **Фаза для событий fd 3 назначается по времени прихода**, а каналы читаются параллельно. Без фазы и пути в самих событиях движка надёжно связать запрос с объектом нельзя.
8. **Один и тот же обрыв виден то как RST, то как EOF.** В результатах они сведены к классу `net.closed`, в событиях коды остаются как есть.

## Поле → источник → пример → что делать при отсутствии

Источники: **О** — обёртка или CGI (задача 3), **Ш** — JSONL штатного rclone уровня INFO через сборщик, **Р** — канал fd 3 расширенного движка, **С** — вычисляет сборщик. Пример — файл в `results/` и путь внутри (`collect.steps[-1].collector.sample_events.<событие>`). Значения, отмеченные `<…>`, в фактах заменены метками.

| Поле | Источник | Пример из прототипа | При отсутствии |
|---|---|---|---|
| `schema_version`, `event`, `level`, `category` | С | `stock/s02`: `1`, `object.result`, `info`, `journal` | Всегда заполняет сборщик |
| `trace_id` | О → С | Во всех сценариях `one_trace_id=true`. В прототипе приходит из окружения | Запуск без trace-id не принимать. Импорт 2.1.3 — метка `legacy` |
| `related_trace_id` | О | Нет в прототипе | Пробел, закрывается задачей 3 |
| `seq` | С | `seq_strictly_increasing=true`, сквозной для всех попыток (s06, s19) | При обрыве записи — `incomplete=true` |
| `time` | Ш `time` → UTC мс; Р `time`; иначе часы сборщика | `time_format_ok=true` во всех сценариях | `observed_at` |
| `observed_at` | С | Во всех событиях | — |
| `duration_ms` | С, монотонные часы | `attempt.finished.duration_ms` | Запуск целиком — О |
| `source`, `actor` | О | Нет в прототипе | Пробел, задача 3. «Источник не указан» |
| `component` | С | `engine`. События обёртки будут `wrapper` | — |
| `stage` | Ш: фразы фаз bisync | `engine.stage`: `listing`, `compare`, `apply`, `resync_copy`, `listings_update` | Для событий fd 3 фаза ненадёжна (вывод 7). Задача 4: передавать фазу в движке или не указывать |
| `outcome` | Ш `Bisync successful`, rc; Ш результаты объектов | `attempt.finished.outcome=ok/error`, `object.result.outcome=ok` | — |
| `attempt`, `mode` | С | `stock/s06`: `[["normal",7],["resync",7]]` | Причину режима (первый запуск, исключения, восстановление) знает только О |
| `operation_id` | — | Нет у обоих движков | Пробел. Задача 4: id операции в патче (`operations.Copy/Delete`) или ключ `attempt+direction+path`. До этого повторные ошибки одного объекта не схлопываются: в s06 и s25 на один файл приходится 5 `object.error` за две попытки |
| `request_id` | Р `req_id` | `ext/s02` `http.request.request_id` | Штатный движок — «Нет данных» |
| `server_request_id` | Р, заголовок ответа | `ext/s02` | Имя заголовка у настоящего API не проверено (стенд отвечает `Yandex-Cloud-Request-ID`) |
| `retry`, `retry_max` | Р pacer | `ext/s04` `http.retry`: `retry 1`, `error_code http.500` | Штатный движок на INFO повторов не показывает |
| `error_code` | С: правила по тексту ERROR (Ш), тип ошибки Go (Р) | `proxy.rejected` s07, `proxy.refused` s08, `proxy.auth_required` s09, `net.closed` s10, `tls.unknown_authority` s11, `api.http_401` s12, `net.timeout` s13, `oauth.invalid_grant` s14, `auth.no_refresh_token` s15, `fs.is_dir_conflict` s18, `engine.prior_listings_missing` s19, `engine.listing_failed` s20, `proxy.dns` s24, `fs.permission` s25 | `unknown` и счётчик `unclassified`. Сам текст не сохранять |
| `api_error`, `http_status` ошибки API | Ш `[NNN - Name]`; Р `status` | `stock/s12`: `401`, `UnauthorizedError` | — |
| `cause_seq` | С | `engine.error engine.resync_required` ссылается на первичную ошибку (s06, s07) | null — первичная причина не наблюдалась |
| `rclone_rc` | С, `wait` дочернего процесса | `attempt.finished.rclone_rc` 0/1/7 | — |
| `wrapper_rc` | О | `wrapper_rc` в фактах (снаружи) | Задача 3 |
| `incomplete` | С | Счётчики `dropped`, `unclassified`, `debug_dropped` в `attempt.finished.counters` | — |
| `object_type`, `path` | Ш `object` (файлы), строковый `object` (каталоги) | `stock/s02` `object.result`: `file`, `r-new.txt` | Пути относительно корней. Неизвестный корень — `path_known=false` |
| `direction`, `side` | Ш `objectType` (`*local.Object` → NAS→Диск) и фаза «Do queued copies to» | `direction=disk_to_nas`, `direction_source=object_type` | Без обоих признаков — `unknown`, в итог не включать |
| `action` | Ш `Copied (new)`, `Copied (replaced existing)`, `Deleted`, `Made directory with metadata`, `Updated modification time in destination` | `add`, `update`, `delete`, `mkdir`, `mtime_update` | — |
| Подтверждение каталога | Ш только для NAS | `stock/s01`: `dir_created_confirmed_nas=1`, `dir_planned_unconfirmed_disk=2` | На Диске — `unconfirmed` (вывод 6). Задача 4: путь в событии mkdir расширения |
| `size_bytes` | Ш `size` | `stock/s02` `object.result.size_bytes=10` | — |
| `transferred_bytes` | Р `http.body.bytes_in`, `http.request.bytes_out` | `ext/s06` `http.body` | Связь с объектом — пробел (нет пути в Р) |
| `path_from`, `path_to` (конфликт) | Ш «Renaming Path2 copy» | `conflict.rename.path_to` | Проверено на коде сборщика, в 25 сценариях двустороннего конфликта нет |
| Обнаруженные изменения | Ш дельты bisync | `change.detected`: `side`, `change`, `change_detail=size,time,hash` | — |
| `host_role`, `method`, `endpoint` | Р всегда; Ш только из текста ошибки | `ext/s02` `http.request`: `api`, `GET`, `resources` | Успешные запросы штатного движка — «Нет данных» |
| `dns_ms`, `connect_ms`, `tls_ms`, `wrote_ms`, `ttfb_ms`, `headers_ms`, `body_ms` | Р httptrace | `timing_fields` в `ext/*` | Через прокси DNS цели не выполняется. При переиспользовании соединения — `*_skipped` (неустойчивы, в факты не входят) |
| `phase_failed`, `proxy` | Р | `ext/s07`: прокси, сбой до TLS | — |
| `retry_after`, `sleep_ms` | Р | `ext/s05` `http.request.retry_after`, `http.backoff.sleep_ms` | — |
| Итоговая статистика | Ш `stats` | `engine_stats_last`: `transfers`, `bytes`, `checks`, `deletes`, `errors`, `fatalError`, `retryError` | Накопительная, не суммировать (раздел 4.3) |
| Ранние отказы обёртки | О | `wrapper.not_configured` s16, `wrapper.skipped_busy` s17 — пока только stdout | Задача 3 |

Из обязательных полей раздела 4.2 пробелы остаются у `related_trace_id`, `source`, `actor` и `wrapper_rc` (их пишет обёртка, задача 3), у `operation_id`, связи HTTP-события с объектом, подтверждения каталога на Диске и фазы событий fd 3 (задача 4, расширение патча).

## Контракт события v1

Одна строка JSON — одно событие. Общие поля: `schema_version`, `event`, `level`, `category`, `trace_id`, `seq`, `time`, `observed_at`, `component`, `attempt`, `mode`, `stage`. Остальные поля добавляются по коду события, `null` не записывается.

| Группа | Коды |
|---|---|
| Попытка | `attempt.started`, `attempt.finished` (`rclone_rc`, `duration_ms`, `outcome`, `counters`, `recovery_signal`, `incomplete`) |
| Движок | `engine.stage`, `engine.copy_phase`, `engine.no_changes`, `engine.stats`, `engine.result`, `engine.error`, `engine.retry`, `engine.failed_summary`, `engine.delete_skipped`, `engine.stderr`, `engine.message` (неклассифицированное, без текста) |
| Изменения и объекты | `change.detected`, `change.summary`, `op.queued`, `object.result`, `object.error`, `dir.planned`, `dir.mtime_set`, `check.summary`, `check.difference`, `conflict.detected`, `conflict.winner`, `conflict.rename`, `conflict.keep` |
| Сеть (только Р) | `http.request`, `http.body`, `http.retry`, `http.backoff` |
| Сборщик | `collector.record_dropped` |

Коды ошибок: `auth.no_refresh_token`, `auth.token_unreadable`, `oauth.<error>`, `proxy.dns|refused|timeout|reset|rejected|auth_required|bad_gateway|connect`, `tls.unknown_authority|expired_or_not_yet_valid|hostname_mismatch|certificate_invalid|handshake`, `dns.lookup`, `tcp.refused`, `net.timeout|reset|eof`, `api.http_NNN` (+`api_error`), `http.NNN` и `transport` для повторов, `engine.prior_listings_missing|resync_required|retryable_abort|listing_failed|too_many_deletes|all_changed|aborted`, `fs.permission|no_space|is_dir_conflict|not_found`, `unknown`. Правила и порядок совпадений — `ERROR_RULES` в [ydcollect.py](collector/ydcollect.py) и `ydErrorCode` в патче.

## Решение о поставке движка и модуля

**Движок.** Предлагается поставлять расширенный rclone v1.74.3-ydevents, собранный из исходников. Это изменение поставляемого бинарника, сумм и контрактов проекта, поэтому решение согласует владелец. После согласования движок встраивается в сборку отдельной задачей 4а, до задачи 4 ([task-log.md](../../task-log.md#9-задачи-для-выдачи-в-работу)).

- Без расширения не выполняются требования раздела 5 и задачи пользователя: «статус подключения с таймингами», повторы, сетевые ограничения 429, обновление токена (выводы 5 и 7).
- Объём: 383 добавленные строки в 4 файлах (`fs/fshttp/http.go`, новый `fs/fshttp/ydtrace.go`, `fs/pacer.go`, новый `lib/ydevents`). Канал включается только переменной `RCLONE_YD_EVENTS_FD`. Без неё поведение штатное, к запросам Яндекса ничего не добавляется.
- Размер: +28 672 байт на amd64, на arm64 размер не изменился. Повторная сборка с пустым кэшем побайтно идентична (`results/ext/build.json`). Во всех 25 сценариях объекты, итоговые деревья, попытки и коды возврата у расширенного движка совпадают со штатным (`summary.json`, `ext_equals_stock`).
- Официальный бинарник не воспроизводится побайтно из тега: он собран с `-tags cmount` и отметкой `vcs.modified=true`. Поэтому контроль поставки — свои закреплённые суммы обеих архитектур, а не сравнение с официальными. В [build.sh](../../../build.sh) добавить: тег и коммит rclone, SHA-256 патча, Go 1.26.4 с суммой архива, `CGO_ENABLED=0 -trimpath`, суммы результатов. Обновить [check-rclone-contract.sh](../../../test/check-rclone-contract.sh).
- Резервный режим: если расширение не согласовано, первый этап работает на штатном движке через сборщик. Тогда пункты таблицы с источником «Р» показываются как «Нет данных», а полная диагностика соединения не принимается (раздел 3.1).

**Модуль.** Один статически собранный исполняемый файл на Go той же версией и с теми же флагами: `CGO_ENABLED=0`, без внешних зависимостей. Подкоманды: сбор попытки, запись событий, индексы, экспорт CSV/TXT, очистка по сроку, подсчёт места, блокировки. Оценка размера по зависимостям — около 2,2 МБ на amd64 и 2,1 МБ на arm64 (`module-probe` в `build.json`). Пиковую память и время измерить на DS124 в задаче 2. [ydcollect.py](collector/ydcollect.py) — эталон логики и источник тестовых примеров. На DSM Python не поставляется.

Ограничения сборщика, проверенные опытами: каналы дочитываются до конца до фиксации итога, исходный rc берётся через `wait`. Строка длиннее 64 КиБ отбрасывается с `collector.record_dropped`. Сообщения `debug` отбрасываются со счётчиком. Сигнал восстановления берётся только из ERROR текущей попытки.

## План замены зависимостей от `--log-file`

| Потребитель | Сейчас | Замена |
|---|---|---|
| `_bisync` в [yandex-disk](../../../spk/package/yandex-disk) | `--log-file "$RCLONE_LOG" --log-format date,time -v` | Запуск через модуль: `-v --use-json-log --color NEVER`, fd 3 для событий, stdout/stderr — сборщику. `--log-file` не использовать |
| `count_run_transfers`, `write_sync_state` | grep `Queue copy…` в хвосте `rclone.log` | Поля 4–7 `sync.state` из сводки запуска по подтверждённым результатам. Смена смысла счётчиков — согласовать как изменение контракта |
| Автовосстановление в `run_bisync` | grep «cannot find prior / Must run --resync» в выводе и `tail -n 100 rclone.log` | Сигнал `recovery_signal` текущей попытки из итога модуля (в прототипе — строка в stdout). По выводу 2 предложить сузить триггер до `engine.prior_listings_missing`, а при `engine.resync_required` после первичной сетевой или файловой ошибки не делать `--resync`. Это решение владельца |
| Заголовки `===== sync started/skipped`, `[exclude]`, `[auto-recover]` | Строки в `rclone.log` | События обёртки `wrapper.*` в лог и журнал (задача 3) |
| `sync_rclone_pids`, `stop_running_sync` в [common.sh](../../../spk/package/common.sh) | Поиск процесса по `bisync` + `--log-file <RCLONE_LOG>` в argv | Запись активного запуска: PID, время старта процесса из `/proc/<pid>/stat`, trace-id, попытка. Проверка под блокировкой (раздел 3.2) |
| `rotate_log`, [sync_log.cgi](../../../spk/package/ui/scripts/sync_log.cgi), [clear_log.cgi](../../../spk/package/ui/scripts/clear_log.cgi), комментарий `do_sync` в [settings.cgi](../../../spk/package/ui/scripts/settings.cgi), ссылки в UI | Хвост 300 строк, ротация 1 МиБ, очистка основного файла | Новые CGI и окна (задачи 6–7), перенос старого `rclone.log` (раздел «Переход с 2.1.3») |
| [check-rclone-contract.sh](../../../test/check-rclone-contract.sh), [fake-rclone](../../../test/fake-rclone), [run-hermetic.sh](../../../test/run-hermetic.sh), [mutate.sh](../../../test/mutate.sh), [test-on-nas-functional.sh](../../../test-on-nas-functional.sh) | Маркеры в бинарнике, текстовый лог, проверки содержимого `rclone.log` | Проверка версии расширения и кодов событий, `fake-rclone` выдаёт JSONL и fd 3 по образцам из `results/`, проверки по событиям. Изменения тестов и CI — отдельный PR |
| [CLAUDE.md](../../../CLAUDE.md), README, [docs/test.md](../../test.md), `design/spec.md` | Контракт маркеров и заголовка прогона | Новый контракт: события v1, сводка запуска, `sync.state` 7 полей с новым смыслом счётчиков |

Порядок: сначала модуль и сбор пишут события параллельно со старым `rclone.log` (обе ветки покрыты тестами), затем переключаются потребители, затем `--log-file` удаляется вместе с маркерами из контракта. Обновление само не вызывает `--resync`.

## Что не проверено

- Настоящий API Яндекса: имена заголовков, реальные тексты ошибок, редиректы при скачивании (стенд отвечает 200 без 302), 509 и квота, асинхронные операции. Проверить на выделенной тестовой папке перед выпуском (задача 8).
- DNS целевого узла без прокси. Отказ DNS проверен только для имени прокси.
- Локальное место на диске, база bisync на заполненном томе, параллельный запуск с изменением исключений.
- ARM64 и DS124: размеры arm64 получены сборкой, но сценарии запускались только на x86_64. Память и время сборщика не измерялись.
- Сценарии s25 и проверки прав нужно запускать не от root, иначе `chmod 000` не мешает чтению.
