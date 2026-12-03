# Python_Autumn_2026

Backend-реализация лабораторных работ 1–4. ЛР 4 добавляет восстановление, повторы, диагностику, решения преподавателя и Compose-релиз.

- ЛР 1: приём, валидация и расширяемые анализаторы студенческих работ.
- ЛР 2: сервис сравнения сходства для backend-трека.
- ЛР 3: ограниченный асинхронный исполнитель, FastAPI, PostgreSQL и сохранение истории.
- ЛР 4: восстановление заданий, безопасные повторы, диагностика, решения преподавателя и контейнерный релиз.

**Статус ЛР 4:** backend-реализация выполнена. Протестированы сценарии надёжности, PostgreSQL и сквозной сценарий API в Docker Compose; результаты и ограничения приведены в `REPORT.md`.

## Что реализовано

- Python-пакеты `lab1_backend` и `lab3_backend` в `src`-layout.
- Pydantic-модели входных данных отдельно от immutable domain-моделей.
- In-memory репозиторий приёма работ с обработкой дублей и конфликтов.
- In-memory и JSONL-источники студенческих работ.
- Потоковые JSONL-итераторы для сравнения в ЛР 2.
- JSON-источник заданий.
- Реестр анализаторов с `LengthAnalyzer`, `TemplateAnalyzer` и `AIDeclarationAnalyzer`.
- Сервис сравнения для ЛР 2:
  - удаление комментариев и нормализация пробелов;
  - извлечение точных 3-грамм;
  - Jaccard similarity;
  - top-k похожих работ;
  - фильтрация по заданию и исключение self-match;
  - пометка повторных версий одного студента;
  - отделение разрешённых шаблонов;
  - стратегии `full_scan` и простой `ngram_index`;
  - кеш признаков по содержимому работы, шаблонам задания и конфигурации анализатора.
- Утилиты экспериментов для ЛР 2:
  - оценка качества по размеченным парам;
  - confusion matrix, precision, recall, F1;
  - доля uncertain-результатов;
  - benchmark wall time и peak memory на синтетическом нагрузочном корпусе.
- Тесты для intake, анализаторов, сравнения, streaming, поведения индекса и метрик.
- ЛР 3: API для сдач и отчётов, idempotency для запуска, ограничение конкурентных анализов, отмена и тайм-ауты.

## Структура проекта

ЛР 4 продолжает тот же сервис ЛР 3, поэтому отдельного пакета `lab4_backend` нет: новые возможности добавлены в `src/lab3_backend/`, чтобы использовать существующие API, модель данных и анализаторы без дублирования. Название пакета сохранено для совместимости с прежними командами и импортами.

```text
src/lab1_backend/
  analysis.py
  bootstrap.py
  comparison.py
  domain.py
  exceptions.py
  experiments.py
  intake.py
  protocols.py
src/lab3_backend/                # общий backend ЛР 3 и ЛР 4
  api.py                         # API, health checks и решения преподавателя
  durable.py                     # ЛР 4: попытки, повторы и восстановление
  models.py                      # модели заданий, отчётов и решений
  service.py                     # операции приёма и сохранения
  executor.py                    # исполнитель и контракты ЛР 3
alembic/versions/
  0001_lab3_persistence.py
  0002_lab4_reliability.py       # миграция ЛР 4
tests/
  test_lab4_*.py                 # сценарии ЛР 4
Dockerfile
compose.yaml
requirements-lock.txt
examples/
  assignments.json
  submissions.jsonl
  invalid_submissions.jsonl
  lab2_assignments.json
  lab2_submissions.jsonl
  lab2_labels.json
  generate_lab2_large_dataset.py
  lab2_large_submissions.jsonl
  lab2_large_labels.json
```

## Требования

- Python 3.11+; зафиксированное окружение и контейнер проверяются на Python 3.12.
- PostgreSQL 16 для API; в репозитории есть `compose.yaml`.
- Docker с Compose для контейнерного сценария.

## Установка

Из корня проекта создайте окружение и установите пакет с dev-зависимостями. Установка включает FastAPI, SQLAlchemy asyncio, asyncpg, Alembic, Uvicorn, pytest, pytest-asyncio, httpx и aiosqlite:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[dev]"
```

Для API PostgreSQL должен быть доступен до миграции и старта сервера. По умолчанию приложение ожидает `postgresql+asyncpg://postgres:postgres@localhost:5432/lab3`. Для локального PostgreSQL создайте отдельную базу `lab3` и настройте пользователя/пароль согласно URI. Для готового Docker-сценария см. раздел ЛР 4 ниже.

Можно переопределить URI подключения через `DATABASE_URL`, например:

```bash
export DATABASE_URL='postgresql+asyncpg://postgres:postgres@localhost:5432/lab3'
```

## Запуск тестов

```bash
.venv/bin/python -m pytest
```

## Запуск Backend API ЛР 3

Перед первым стартом настройте `DATABASE_URL` на доступную PostgreSQL-базу (по умолчанию URI указан выше) и примените миграции Alembic из корня проекта:

```bash
.venv/bin/alembic upgrade head
```

API использует `API_TOKENS` для Bearer-аутентификации. Формат — список через запятую `token:user` или `token:user:role`; роль по умолчанию `student`. Для разработки можно явно задать токен, например:

```bash
export API_TOKENS='dev-token:student-1:student'
# Необязательная авторизация преподавателя: TEACHER_ASSIGNMENTS='teacher-1:lab-01'
```

Запуск из корня проекта:

```bash
.venv/bin/uvicorn lab3_backend.api:app --host 127.0.0.1 --port 8000
```

После запуска API доступен на `http://127.0.0.1:8000`; интерактивная схема — `/docs`. Пример последовательности запросов (токен должен совпадать с `API_TOKENS`, `student_id` — с пользователем токена):

```bash
curl http://127.0.0.1:8000/health

curl -X POST http://127.0.0.1:8000/submissions \
  -H 'Authorization: Bearer dev-token' \
  -H 'Content-Type: application/json' \
  -d '{"submission_id":"submission-001","assignment_id":"lab-01","student_id":"student-1","submitted_at":"2026-11-29T10:00:00Z","text_answer":"Example","code":"print(1 + 1)","language":"python","ai_declaration":{"used":false}}'

curl -X POST http://127.0.0.1:8000/submissions/submission-001/analysis \
  -H 'Authorization: Bearer dev-token' \
  -H 'Idempotency-Key: submission-001-basic-v1' \
  -H 'Content-Type: application/json' \
  -d '{"analyzer_id":"length"}'

# Вставьте job_id из ответа предыдущего запроса.
JOB_ID='замените-на-job-id'
curl "http://127.0.0.1:8000/jobs/$JOB_ID" \
  -H 'Authorization: Bearer dev-token'

curl http://127.0.0.1:8000/submissions/submission-001/reports \
  -H 'Authorization: Bearer dev-token'

curl -X POST "http://127.0.0.1:8000/jobs/$JOB_ID/cancel" \
  -H 'Authorization: Bearer dev-token'
```

`POST /submissions` создаёт сдачу, `POST .../analysis` возвращает job в состоянии выполнения/очереди; состояние и отчёты получаются отдельными GET-запросами. Для новых запросов непустой `config` отклоняется: встроенные анализаторы не умеют его применять. Точные схемы ответов доступны в OpenAPI `/docs`. Значения токенов в примере предназначены только для локальной разработки; храните секреты вне репозитория.

## ЛР 4: запуск и демонстрация

### Docker Compose

Из корня проекта (не добавляйте `.env` в Git):

```bash
cp .env.example .env
# Откройте .env и замените CHANGE_ME_* на свои значения.
docker compose up --build -d
docker compose ps
curl -f http://127.0.0.1:8000/live
curl -f http://127.0.0.1:8000/ready
```

Пароль PostgreSQL в примере должен состоять из URL-безопасных букв и цифр, без `@`, `:`, `/` и пробелов. `API_TOKENS` содержит записи `token:user:role`, разделённые запятыми; используйте свои непредсказуемые токены. Не размещайте реальные секреты в `.env.example`. Приложение при старте контейнера применяет миграции и только после их успеха запускает Uvicorn. Данные PostgreSQL хранятся в томе `postgres_data`. Обычный `docker compose down` не удаляет том; не используйте `down -v`, если данные нужно сохранить. При смене пароля после первого старта существующий том сохраняет прежние учётные данные PostgreSQL.

Если нужен локальный Python вместо API-контейнера, создайте отдельную PostgreSQL-базу, задайте `DATABASE_URL`, `API_TOKENS`, `TEACHER_ASSIGNMENTS`, установите зависимости и выполните:

```bash
.venv/bin/python -m pip install -r requirements-lock.txt
.venv/bin/alembic upgrade head
.venv/bin/uvicorn lab3_backend.api:app --host 127.0.0.1 --port 8000 --workers 1
```

Для локального запуска без установки пакета используйте `PYTHONPATH=src`. В логах сервиса не должны быть код работы, токены или сообщения исключений. API по умолчанию не выдаёт доступ без настроенного `API_TOKENS`.

### Сквозной сценарий

Ниже `STUDENT_TOKEN` и `TEACHER_TOKEN` — ваши значения из `.env`, не сами строки `CHANGE_ME_*`; `TEACHER_ASSIGNMENTS` должен содержать `teacher-1:lab-01`. Команды используют только синтетический текст:

```bash
STUDENT_TOKEN='ваш_токен_студента'
TEACHER_TOKEN='ваш_токен_преподавателя'
curl -sS -X POST http://127.0.0.1:8000/submissions \
  -H "Authorization: Bearer $STUDENT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"submission_id":"demo-001","assignment_id":"lab-01","student_id":"student-1","submitted_at":"2026-12-03T10:00:00Z","text_answer":"Пример решения","code":"print(1)","language":"python","ai_declaration":{"used":true,"details":"Консультация по структуре"}}'
curl -sS -X POST http://127.0.0.1:8000/submissions/demo-001/analysis \
  -H "Authorization: Bearer $STUDENT_TOKEN" -H 'Idempotency-Key: demo-001-template' \
  -H 'Content-Type: application/json' -d '{"analyzer_id":"template"}'
# Скопируйте job_id из ответа; повтор того же запроса вернёт тот же job_id.
JOB_ID='сюда_job_id'
curl -sS "http://127.0.0.1:8000/jobs/$JOB_ID" -H "Authorization: Bearer $STUDENT_TOKEN"
curl -sS http://127.0.0.1:8000/submissions/demo-001/reports -H "Authorization: Bearer $TEACHER_TOKEN"
# После succeeded скопируйте report_id, изучите feedback и evidence.
REPORT_ID='сюда_report_id'
curl -sS -X POST "http://127.0.0.1:8000/reports/$REPORT_ID/decisions" \
  -H "Authorization: Bearer $TEACHER_TOKEN" -H 'Content-Type: application/json' \
  -d '{"outcome":"needs_clarification","rationale":"Поясните использование шаблона"}'
curl -sS "http://127.0.0.1:8000/reports/$REPORT_ID/decisions" -H "Authorization: Bearer $STUDENT_TOKEN"
curl -sS http://127.0.0.1:8000/summary -H "Authorization: Bearer $TEACHER_TOKEN"
```

`policy_violation` допускается только с непустым `rationale`; оценка анализатора не подставляет объяснение. Каждый POST добавляет отдельное решение; ответ студенту включает `outcome`, `rationale`, `teacher_id` и время. Чужому студенту или неназначенному преподавателю возвращается 404. Повтор POST решения без отдельного ключа создаёт ещё одну запись: безопасной дедупликации решений пока нет.

### Схема данных и переходы

- `submissions` хранит принятую работу и AI-декларацию; `analysis_jobs` — параметры, состояние, `correlation_id`, лимит, счётчик и время следующей попытки.
- `analysis_attempts` хранит историю `(job_id, attempt_no)`, время, безопасный код ошибки и версию; завершённые попытки не переиспользуются. При миграции старой БД прошлые детали, которых раньше не сохраняли, не выдумываются.
- `analysis_reports` содержит не более одного канонического отчёта на job (уникальность в БД). `teacher_decisions` отдельно хранит каждое решение человека и ссылку на отчёт.
- `queued → running → succeeded`; после временного сбоя `running → queued` с backoff, при исчерпании — `failed` или `timed_out`; пользователь может перевести `queued/running → cancelled`. После рестарта незавершённый `running` становится `interrupted` в истории и снова `queued`, если бюджет не исчерпан. Очередь считывается из БД порциями, даже если сохранённых заданий больше локального лимита.
- Начало попытки и её номер фиксируются транзакционно. Отчёт, завершение попытки и `succeeded` записываются одной транзакцией. Если подтверждение commit потеряно, сервис перечитывает БД. Повторное вычисление возможно, но второй канонический отчёт не создаётся.
- Постоянные ошибки и неизвестные исключения не повторяются. Явная `TransientAnalysisError`, `ConnectionError` и timeout повторяются до `ANALYSIS_MAX_ATTEMPTS` (включая первую попытку); задержка `ANALYSIS_BACKOFF_SECONDS * 2^(attempt_no-1) * (1+jitter)`. При восстановлении после сбоя попытка считается потраченной. Идентификатор job используется как `correlation_id`. Сводка `/summary` ограничена заданиями преподавателя; `duration_ms` — сумма длительностей завершённых попыток, `retries` — сумма `max(attempt_no-1, 0)`.
- `/live` (и прежний `/health`) проверяет живость процесса; `/ready` — готовность диспетчера и соединение/схему БД. 503 означает временную неготовность, 429 — переполнение лимита очереди. В JSON-журналы выводятся только фиксированные поля `correlation_id`, `job_id`, `attempt_no`, `status`, `duration_ms`, `error_code`, `analyzer_version`.

### Проверки и воспроизводимость

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider
# PostgreSQL-тест выполняйте ТОЛЬКО на новой одноразовой тестовой базе:
LAB4_TEST_DATABASE_URL='postgresql+asyncpg://USER:PASSWORD@127.0.0.1:PORT/EMPTY_TEST_DB' \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_lab4_postgres.py
```

PostgreSQL-тест применяет миграции и записывает синтетические данные; он не очищает базу. Без указанного URL тест явно пропускается. `.github/workflows/tests.yml` поднимает отдельную PostgreSQL в CI. Для независимой проверки другой человек запускает релиз по этому README в чистом окружении и записывает команды, версии, результат и дату в отчёт; это пока не заменяется утверждением автора.

**Ограничения.** Только один экземпляр API и один процесс Uvicorn; внутренние asyncio-worker выполняются с ограниченной конкурентностью. Это учебная модель со статическими токенами, не production-аутентификация. Python не умеет принудительно остановить синхронный поток: тайм-аут и завершение могут ждать его возврата, повтор не пересекается с прежним потоком в живом процессе. Анализаторы должны быть без побочных эффектов либо сами обеспечивать идемпотентность внешних операций. Код студента не исполняется, изоляции для безопасного исполнения нет. Сходство/результат анализатора — сигнал для проверки, а не доказательство нарушения; решение принимает человек.

## Запуск анализаторов ЛР 1

Запуск анализаторов по умолчанию:

```bash
.venv/bin/python -m lab1_backend analyze
```

Старая форма запуска без подкоманды тоже поддерживается:

```bash
.venv/bin/python -m lab1_backend
```

Запуск одного анализатора:

```bash
.venv/bin/python -m lab1_backend analyze --analyzer template
```

Свои входные файлы:

```bash
.venv/bin/python -m lab1_backend analyze \
  --assignments examples/assignments.json \
  --submissions examples/submissions.jsonl
```

## Запуск сравнения ЛР 2

Сравнение полным перебором:

```bash
.venv/bin/python -m lab1_backend compare \
  --assignments examples/lab2_assignments.json \
  --submissions examples/lab2_large_submissions.jsonl \
  --submission-id large-0001 \
  --top-k 5 \
  --strategy full_scan
```

Фильтрация кандидатов через n-gram index:

```bash
.venv/bin/python -m lab1_backend compare \
  --assignments examples/lab2_assignments.json \
  --submissions examples/lab2_large_submissions.jsonl \
  --submission-id large-0001 \
  --top-k 5 \
  --strategy ngram_index
```

Вывод — JSON. Для каждого совпадения возвращаются:

- `submission_id` кандидата;
- `student_id`;
- `same_student`;
- Jaccard `similarity`;
- размеры intersection/union;
- `review_required`;
- `insufficient_data`;
- evidence с диапазонами строк;
- metadata метода.

Similarity используется только как сигнал для ручной проверки. Это не доказательство плагиата или нарушения.

## Эксперименты ЛР 2

Запуск метрик качества и измерений производительности:

```bash
.venv/bin/python -m lab1_backend experiment \
  --assignments examples/lab2_assignments.json \
  --submissions examples/lab2_large_submissions.jsonl \
  --labels examples/lab2_large_labels.json \
  --sizes 100 1000 5000 \
  --repeats 3 \
  --seed 42
```

Команда experiment использует:

- `examples/lab2_large_labels.json` для сгенерированных размеченных пар качества;
- детерминированное расширение корпуса для нагрузочных измерений.

Синтетический корпус используется только для измерения скорости и памяти. Метрики качества считаются на размеченных примерах. Для `ngram_index` построение индекса измеряется отдельно, а query latency считается по заранее построенному индексу — так же, как в backend-системе, где индекс готовится до обработки запросов.

## Данные для ЛР 2

- `examples/lab2_assignments.json` — metadata заданий и разрешённые шаблоны.
- `examples/lab2_submissions.jsonl` — компактный ручной корпус из 16 работ.
- `examples/lab2_labels.json` — компактные размеченные пары для оценки качества.
- `examples/generate_lab2_large_dataset.py` — детерминированный генератор большого датасета.
- `examples/lab2_large_submissions.jsonl` — сгенерированный корпус из 421 работы.
- `examples/lab2_large_labels.json` — сгенерированная разметка из 331 пары.

Перегенерировать большой датасет:

```bash
.venv/bin/python examples/generate_lab2_large_dataset.py
```

Запустить эксперименты на большом датасете:

```bash
.venv/bin/python -m lab1_backend experiment \
  --assignments examples/lab2_assignments.json \
  --submissions examples/lab2_large_submissions.jsonl \
  --labels examples/lab2_large_labels.json \
  --sizes 100 1000 5000 \
  --repeats 3 \
  --seed 42
```

Компактный ручной корпус покрывает:

- идентичный код;
- переименованные переменные;
- независимые решения;
- совпадение только по разрешённому шаблону;
- пустой ввод;
- ввод только из комментариев;
- `SyntaxError`;
- исключение self-match;
- повторные версии одного студента;
- фильтрацию между разными заданиями.

## Примечания

- Domain layer не читает `stdin`, не делает HTTP-вызовы и не выполняет пользовательский код.
- Отправленный код токенизируется как текст и никогда не исполняется.
- Совпадения только по шаблону отделяются от подозрительных 3-грамм.
- Пустые/comment-only работы возвращают `insufficient_data`, а не искусственный нулевой score.
- Full scan потоково читает кандидатов из JSONL, а n-gram index намеренно материализует inverted index и отдельно сообщает число кандидатов.
