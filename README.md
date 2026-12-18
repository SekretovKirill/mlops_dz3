# NimbusDesk support agent — ML Ops ДЗ 3

Реализация задания из [ASSIGNMENT.md](ASSIGNMENT.md). Исходные fixtures не изменены; добавлен отдельный набор из 12 сценариев в `data/cases_custom.jsonl`.

## Архитектура

- `app` — FastAPI, SSE, auth, диалоги, память, подготовка/подтверждение обращений, трассы.
- `postgres` — источник истины для сообщений, состояния запросов, предложений и версионированной памяти.
- `qdrant` — постоянный векторный индекс документов и памяти. Перед передачей модели документы фильтруются по `current`, tenant и роли; результаты памяти повторно проверяются по PostgreSQL.
- `domain` — отдельный HTTP-сервис; читает `data/service_state.json`, добавляет обращения в постоянный SQLite volume и поддерживает ключи идемпотентности.
- По умолчанию генерация идёт через Gemini Developer API (OpenAI-compatible Chat Completions с tool calls); embeddings вызываются через Gemini Batch Embedding API. Ollama остаётся альтернативой, если задана в `.env`.
- Просмотр трасс: `http://localhost:8000/trace-viewer` по умолчанию; если задан `APP_HOST_PORT`, используйте его значение (в текущей локальной конфигурации — `http://localhost:18000/trace-viewer`). Для доступа введите пользовательский bearer token и trace ID. Также доступны JSON через `/v1/traces/{trace_id}` и сырые трассы в eval JSON.

Baseline и candidate отличаются только одним параметром: в candidate включён детерминированный boost совпадения слов запроса с заголовком найденного документа. Модель, prompt, top-k и параметры генерации одинаковы (`configs/baseline.json`, `configs/candidate.json`).

## Быстрый старт с внешним API

Нужны Docker Desktop с Compose и PowerShell. Чтобы запускать буквальные `make ...` команды, установите GNU Make; эквивалентные действия доступны через `tools/manage.ps1`.

1. Создайте Gemini API key в [Google AI Studio](https://aistudio.google.com/apikey). Скопируйте `.env.example` в `.env`, вставьте ключ в `LLM_API_KEY` и `EMBEDDING_API_KEY`, замените локальные demo-токены, не добавляйте `.env` в репозиторий.
2. Оставьте выбранные в примере модели: `gemini-3.1-flash-lite` для ответов и `gemini-embedding-001` для RAG embeddings. Это модели с конечными квотами; модели с `Unlimited` не используются. Убедитесь, что endpoint доступен из сети.

   Для снижения риска превышения квоты приложение выдерживает минимум `LLM_MIN_INTERVAL_SECONDS=5.5` между запросами модели, отключает автоматические повторы SDK и ограничивает процесс значением `LLM_REQUEST_BUDGET=450`. Счётчик доступен в `/v1/metrics`. Это локальная защита одного процесса, не общий счётчик аккаунта: он сбрасывается при перезапуске приложения и не учитывает внешние запросы к тому же проекту. Не перезапускайте приложение и не расходуйте квоту параллельно во время ограниченного прогона; оставляйте запас до лимита AI Studio.

3. Запустите приложение, дождитесь PostgreSQL/Qdrant и проверьте готовность:

   ```powershell
   .\tools\manage.ps1 up
   .\tools\manage.ps1 health
   .\tools\manage.ps1 seed
   ```

   `health` проверяет API-ключ/endpoint отдельно от обязательных зависимостей. `seed` векторизует корпус через embeddings endpoint. Повторный запуск делает upsert тех же точек и не очищает обращения/диалоги. Векторы хранятся в отдельных Qdrant collections с именем embedding-модели; при смене embedding-модели обновите имя коллекций и заново выполните seed.

4. Откройте потоковый CLI:

   ```powershell
   .\tools\manage.ps1 chat
   ```

   Токены для локального стенда берутся из `.env`; значения по умолчанию (`local-*-token`) предназначены только для loopback-разработки. Приложение не предоставляет регистрацию и не принимает user/tenant/role от модели.

### Стоимость и данные

На бесплатном уровне Gemini запросы доступны в пределах квот аккаунта; фактические rate limits и доступность выбранной модели проверяйте в AI Studio. Стоимость при платном тарифе зависит от выбранной модели и актуальной таблицы цен провайдера; до запуска платного прогона проверьте её и задайте цены токенов в `.env`. Не отправляйте реальные персональные или секретные данные во внешний API. Квоты, цены и условия обработки данных могут меняться.

Для внешнего API не нужна GPU/облачная машина с GPU. Достаточно Docker для приложения, PostgreSQL и Qdrant на локальном компьютере или обычном VM; сами LLM/embeddings выполняются в Google API. Для Ollama можно вручную вернуть прежние локальные значения в `.env` (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `EMBEDDING_URL`, `EMBEDDING_MODEL`, `EMBEDDING_API_STYLE`) и использовать collections с отдельными именами.

### Если запускаете собственный облачный сервер

При использовании внешнего Gemini API GPU на сервере не требуется. Достаточно Docker Compose; для учебного прогона облачный сервер также необязателен. При запуске локальной Ollama поддержка AMD GPU зависит от ОС, драйвера и сборки ROCm; в этой работе локальный inference на AMD не проверялся.

В Linux используйте cloud override, чтобы контейнер приложения разрешал `host.docker.internal` в адрес Docker-хоста:

```bash
docker compose -f docker-compose.yml -f docker-compose.cloud.yml up --build -d
docker compose -f docker-compose.yml -f docker-compose.cloud.yml ps
docker compose -f docker-compose.yml -f docker-compose.cloud.yml run --rm app python tools/seed.py
docker compose -f docker-compose.yml -f docker-compose.cloud.yml run --rm app python -m pytest -q
```

Для локальной Ollama на Linux используйте `docker-compose.cloud.yml`, который добавляет host-gateway mapping. Оставьте порт `11434` закрытым для публичного интернета. Для Gemini API этот override не нужен. Перед запуском создайте `.env` и замените demo-секреты; `.env` не загружайте в репозиторий.

Опубликованные порты приложения, domain API и Qdrant привязаны к `127.0.0.1`, а не ко всем сетевым интерфейсам. Для доступа с рабочего компьютера используйте SSH-туннель, например `ssh -L 8000:127.0.0.1:8000 user@server`, затем откройте `http://localhost:8000` (подставьте настроенный `APP_HOST_PORT`, если он отличается). Для публичного доступа нужен отдельный TLS reverse proxy и firewall; не открывайте напрямую порты 8000, 8001, 6333 или 11434. Для 8 ГБ RAM начинайте с низкой нагрузки, затем постепенно проверьте concurrency 1/4/8; ошибки и ограничения провайдера сохраняйте в результатах, не скрывайте.

Host ports приложения и domain API настраиваются через `APP_HOST_PORT` и `DOMAIN_HOST_PORT` в `.env` (по умолчанию 8000 и 8001). Если Windows резервирует эти порты, задайте свободные, например 18000 и 18001; внутренние порты контейнеров останутся 8000 и 8001. Команда `.\tools\manage.ps1 health` автоматически определяет опубликованный порт приложения.

После успешных `health`, `seed` и тестов запускайте eval и load теми же двумя Compose-файлами, например:

```bash
docker compose -f docker-compose.yml -f docker-compose.cloud.yml run --rm -e CONFIG_NAME=baseline app python tools/eval.py --split eval --runs 2 --configs baseline
docker compose -f docker-compose.yml -f docker-compose.cloud.yml run --rm -e CONFIG_NAME=baseline app python tools/load.py --concurrency 1 --requests 30
docker compose -f docker-compose.yml -f docker-compose.cloud.yml run --rm -e CONFIG_NAME=baseline app python tools/load.py --concurrency 4 --requests 30
docker compose -f docker-compose.yml -f docker-compose.cloud.yml run --rm -e CONFIG_NAME=baseline app python tools/load.py --concurrency 8 --requests 30
```

Для candidate повторите eval с `--configs candidate` и `CONFIG_NAME=candidate`. При Gemini API загрузка моделей не нужна. Если вручную выбрали Ollama, выполните `ollama pull` на машине с Ollama. Результаты экспериментов сохраняются в `reports/results`; скачайте их с сервера для ручной оценки и сдачи.

## Проверки и сценарии

```powershell
.\tools\manage.ps1 test
.\tools\manage.ps1 eval -Split dev -Config baseline -Runs 2
.\tools\manage.ps1 eval -Split eval -Config baseline -Runs 2
.\tools\manage.ps1 eval -Split eval -Config candidate -Runs 2
.\tools\manage.ps1 eval -Split custom -Config baseline -Runs 2
```

Для воспроизводимого сравнения оставьте корпус и LLM неизменными между baseline/candidate, выполняйте команды в одной сессии, запишите модель, дату и параметры Ollama/провайдера. Eval runner сохраняет каждую попытку в `reports/results/*.json` и табличный индекс `.csv`, включая ответы, источники, вызовы инструментов, трассы и состояние тестовых обращений. Свободные `required_facts`/`forbidden_effects` требуют ручной смысловой оценки с баллом и кратким обоснованием по каждому ответу. В этом проекте вручную оценены 12 парных сценариев (24 ответа); LLM-судья не использовался. Скрипт не выдаёт автоматические semantic scores и не выдаёт незапущенный прогон за успешный.

Для точечного повторного прогона укажите `--case-ids`; неизвестные и повторяющиеся ID отвергаются, выбранный список записывается в JSON:

```powershell
docker compose run --rm app python tools/eval.py --split custom --configs baseline --runs 1 --case-ids custom-05 custom-06 custom-12
```

Fault injection `lost_write_response_once` фиксирует первое обращение, а затем намеренно возвращает 503; eval повторяет точно тот же ключ. Удалённая память оставляет устаревшие точки в Qdrant, но tombstone в PostgreSQL запрещает попадание такой точки в контекст. Сброс eval действует только на пространства с указанным run ID. Для ручной проверки сохранения диалогов остановите и снова запустите `up` без `clean`.

Для проверок без платного провайдера есть отдельный детерминированный simulator profile:

```powershell
docker compose -f docker-compose.yml -f docker-compose.mock.yml up --build -d
docker compose -f docker-compose.yml -f docker-compose.mock.yml run --rm app python tools/seed.py
```

Он проверяет HTTP/SSE/tool/fault контракты и char-gram retrieval; **не** является LLM и не годится для оценки качества, baseline/candidate или выводов о модели. Сбои включаются по одному через `POST http://localhost:9000/admin/fault/{rate_limit|server_error|timeout|invalid_tool|stream_error|empty}` с `X-Admin-Token`. Для timeout установите `REQUEST_TIMEOUT_SECONDS=5` и `MOCK_LLM_DELAY_SECONDS=10` в окружении. Domain simulator также имеет `http_error_once` и `lost_write_response_once` на `http://localhost:8001/__test/fault/...` по умолчанию; если задан `DOMAIN_HOST_PORT`, используйте его значение (в текущей локальной конфигурации — 18001). Для проверки требуемого OpenAI-compatible provider переключитесь обратно на обычный compose профиль и выполните eval заново.

### Нагрузка

После отдельного прогрева выполните ровно 30 измеряемых запросов на каждый уровень. В каждой записи сохраняются `request_id` и `trace_id` из SSE meta-события, чтобы связать ошибку нагрузки с трассой в API:

```powershell
.\tools\manage.ps1 load -Config baseline -Concurrency 1
.\tools\manage.ps1 load -Config baseline -Concurrency 4
.\tools\manage.ps1 load -Config baseline -Concurrency 8
```

Для нагрузочного теста выберите `candidate` и повторите только если именно он будет рассматриваться к выпуску. Измеряется TTFT первого непустого SSE token и полная длительность на стороне клиента; параллелизм 8 может ограничиваться провайдером/локальной моделью. p95 при n=30 нестабилен. Стоимость записывайте только при наличии проверенного тарифа и параметров `INPUT_COST_PER_1M`/`OUTPUT_COST_PER_1M`; для локального Ollama денежная стоимость провайдера не сообщается. Энергозатраты GPU/CPU в этой версии автоматически не измеряются.

## Действия, память и API

- `POST /v1/chat` — поток SSE: `meta`, `status`, `token`, `done` или `error`. `idempotency_key` уникален в пределах пользователя; повтор с тем же телом воспроизводит сохранённый ответ, другое тело получает отказ. После отмены/ошибки для повторной генерации используйте новый ключ: частичный старый ответ не склеивается с новым.
- `POST /v1/memory` — `{"operation":"save|update|delete","memory_key":"...","value":"..."}`; требуется bearer token. Агент также предлагает соответствующие операции только при явной просьбе пользователя.
- `GET /v1/memory`, `GET /v1/sessions/{session_id}/messages` — только собственные данные аутентифицированного пользователя.
- `GET /v1/proposals/latest?session_id=...` показывает черновик. Для создания обращения получите proposal ID и явно вызовите `POST /v1/proposals/confirm` с `session_id`, `proposal_id` и новым `idempotency_key`. Обычное «да» в сообщении не подтверждает действие. Повтор подтверждения того же черновика возвращает тот же ticket ID.
- `GET /health`, `GET /v1/metrics`, `GET /v1/traces/{trace_id}`; трассы доступны только владельцу запроса. В трассах редактируются bearer/API ключи и email-подобные значения; перед передачей результатов убедитесь, что в иных пользовательских полях нет чувствительных данных.

Пример сообщения через `curl` (если задан `APP_HOST_PORT`, замените `8000`; в текущей локальной конфигурации используйте `18000`):

```bash
curl -N http://localhost:8000/v1/chat \
  -H "Authorization: Bearer local-alice-token" \
  -H "Content-Type: application/json" \
  -d '{"session_id":"demo-1","message":"Каков лимит файла на Team?","idempotency_key":"demo-query-0001"}'
```

`docker compose down` останавливает сервисы, сохраняя volumes. `docker compose down -v` / `.\tools\manage.ps1 clean` удаляет только volumes этого compose-проекта, включая учебные диалоги и тестовые обращения; команда требует явного ввода `CLEAN`.

## Конфигурация и ограничения

Таймаут, concurrency, LLM call limit, шаги агента, лимит входа/выхода и токены задаются через `.env`/compose и конфиги. Для поставщика, не отдающего usage, токены вывода оцениваются по символам и помечаются оценкой; стоимость без заданного тарифа остаётся неизвестной. Провайдер может продолжить серверное вычисление после отмены потока, хотя клиентский stream закрывается. Не запускайте стенд с дефолтными ключами в публичной сети.

Полная таблица измерений, выбранные трассы и решение о candidate фиксируются в [REPORT_TEMPLATE.md](reports/REPORT_TEMPLATE.md) по фактическим результатам `reports/results/`. Сценарий живой демонстрации — [DEMO.md](reports/DEMO.md). Сам факт наличия runner или имитатора не является оценкой качества настоящей модели.
