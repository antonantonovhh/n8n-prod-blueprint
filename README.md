# Self-Hosted n8n Production Blueprint — Queue Mode, LLM Intake & Error Ops

![n8n Queue Mode](https://img.shields.io/badge/n8n-Queue_Mode_(Main_%2B_Workers)-EA4B71?logo=n8n&logoColor=white)
![PostgreSQL + Redis](https://img.shields.io/badge/Data-PostgreSQL_16_%2B_Redis_7_AOF-336791?logo=postgresql&logoColor=white)
![Caddy HTTPS](https://img.shields.io/badge/Ingress-Caddy_TLS_%2B_SSE-1F88C0?logo=caddy&logoColor=white)
![Python Stdlib](https://img.shields.io/badge/Backup-Python_Stdlib_(0_deps)-3776AB?logo=python&logoColor=white)

Боевой шаблон развёртывания **self-hosted n8n в Queue Mode** на собственном Linux-сервере для команд ИИ-интеграции и автоматизации бизнеса: отказоустойчивая архитектура (`n8n-main` + масштабируемые `n8n-worker` + `PostgreSQL 16` + `Redis 7` + `Caddy HTTPS`), **2 готовых к импорту JSON-воркфлоу** (разбор PDF/текстовых заявок через LLM `JSON Schema` с Redis-дедупликацией и глобальный Error Handler с Dead-Letter Queue и алертами в Telegram) и **скрипт ночного бэкапа с SHA-256 проверкой целостности**.

> **Интерактивная песочница обоих воркфлоу (без регистрации):** [antonantonovhh.github.io/n8n-prod-blueprint](https://antonantonovhh.github.io/n8n-prod-blueprint/) *(исходник: [`docs/index.html`](docs/index.html) — живой прогон PDF/текст заявки, проверка SHA-256 дедупликации в Redis, симуляция сбоев 401/429 с очисткой токенов и Dead-Letter Queue).*

![Интерактивная веб-песочница n8n Queue Mode: живой прогон B2B-заявки, SHA-256 дедупликация в Redis и Node Inspector](docs/screenshots/sandbox_overview.png)

---

## Архитектура Queue Mode

```mermaid
flowchart LR
    Client["Webhook / Browser UI"] -->|HTTPS 443| Caddy["Caddy 2.8<br/>Auto-TLS · SSE · /metrics 403"]
    Caddy --> Main["n8n-main<br/>UI + Webhooks + Scheduler"]
    Main -->|BullMQ Jobs| Redis["Redis 7 (AOF + Auth)<br/>Queue · Dedupe · DLQ"]
    Redis --> W1["n8n-worker #1..N<br/>--concurrency=5"]
    Main --> PG["PostgreSQL 16<br/>Workflows & Executions"]
    W1 --> PG
    W1 -->|JSON Schema| LLM["OpenAI-compatible LLM"]
    W1 -->|Idempotency-Key| ERP["1C / CRM Webhook"]
    W1 -->|Alerts & Summaries| TG["Telegram Bot API"]
```

### Ключевые production-решения
* **Сетевая изоляция:** `PostgreSQL` и `Redis` работают только в закрытой сети `n8n_internal` без проброса портов на хост.
* **Безопасность Ingress (`caddy/Caddyfile`):** автоматический Let's Encrypt HTTPS, `flush_interval -1` для стабильного SSE в редакторе n8n, принудительная блокировка `/metrics*` (`403 Forbidden`) из внешней сети.
* **Защита от разрастания БД и логов:** включён авто-прунинг истории выполнений (`EXECUTIONS_DATA_PRUNE=true`, 7 дней / 10 000 записей) и ротация JSON-логов каждого контейнера.
* **Офлоад и горизонтальное масштабирование:** `OFFLOAD_MANUAL_EXECUTIONS_TO_WORKERS=true` + `QUEUE_HEALTH_CHECK_ACTIVE=true` позволяют масштабировать воркеры одной командой (`--scale n8n-worker=3`).

---

## Быстрый старт (5 минут)

```bash
cp .env.example .env
# Сгенерируйте уникальный ключ шифрования credentials (сохраните копию в офлайн-менеджере паролей!):
openssl rand -hex 32

# Заполните N8N_DOMAIN, пароли PostgreSQL/Redis и N8N_ENCRYPTION_KEY в .env, затем запустите стек:
docker compose up -d

# Масштабирование до 3 воркеров при росте нагрузки:
docker compose up -d --scale n8n-worker=3
```

---

## Два готовых к импорту бизнес-воркфлоу (`workflows/`)

Импортируйте оба файла через **Workflows → Import from File** в интерфейсе n8n и привяжите свои credentials (Redis, OpenAI-compatible API, ERP Header Auth, Telegram Bot):

### 1. [`workflows/01_intake_llm_json_dedupe.json`](workflows/01_intake_llm_json_dedupe.json) — Разбор входящей B2B-заявки (PDF/текст)
1. **Webhook (`POST /webhook/b2b-order-intake`)** с обязательной авторизацией `Header Auth` принимает текст или бинарный PDF.
2. **Ветвление PDF/текст** → извлечение текста (`Extract from File`) → нормализация пробелов.
3. **Защита от дублей (Идемпотентность):** встроенная нода `Crypto (SHA-256)` формирует ключ контента → проверка в **Redis** (`order_intake:<hash>`). Повторные заявки мгновенно получают `200 OK (status: duplicate)` **без повторного вызова LLM и без дублей в 1С/CRM**.
4. **Structured Output по строгой JSON Schema ([`schemas/order_intake.schema.json`](schemas/order_intake.schema.json)):** вызов OpenAI-совместимого API (`strict: true`, `temperature: 0`, 3 ретрая с паузой 2 сек).
5. **Жёсткая бизнес-валидация в JS (`Code`):** проверка формата ИНН (10/12 цифр), непустых позиций, расчёт итоговой суммы и авто-выставление флага `needs_human_review` при `confidence < 0.85` или отсутствии цены/ИНН.
6. **Передача в 1С/CRM** с заголовком `Idempotency-Key` (3 ретрая) → фиксация ключа в Redis на 7 дней → HTML-уведомление менеджеру в Telegram → ответ `201 Created`.

### 2. [`workflows/02_global_error_handler_telegram.json`](workflows/02_global_error_handler_telegram.json) — Глобальный Error Handler + Dead-Letter Queue
Указывается в настройках рабочего воркфлоу (`Settings → Error Workflow`):
1. **`Error Trigger`** ловит любой сбой в привязанных сценариях.
2. **Классификация и очистка секретов:** разделяет критичность (`CRITICAL` для 401/403/сбоев ERP vs `WARNING` для 429/timeout/ошибок валидации), **автоматически вырезает случайно попавшие токены** (`Bearer`, `sk-...`, `bot...`, `password=...`) и экранирует HTML.
3. **Dead-Letter Queue в Redis (`n8n:dead_letter_queue`):** сохраняет карточку инцидента для разбора и повторного запуска.
4. **Алерт в Telegram Ops-чат:** название воркфлоу, **точное имя упавшего узла**, ID запуска, очищенный текст ошибки, рекомендация по действию и прямая ссылка на execution в UI.

---

## Автоматический бэкап и проверка целостности (`scripts/n8n_backup.py`)

Скрипт на стандартной библиотеке Python 3 (0 сторонних зависимостей) сохраняет:
* `n8n_db.dump` — консистентный custom-format дамп PostgreSQL (`pg_dump -Fc`);
* `workflows.json` — JSON-экспорт всех воркфлоу;
* `credentials.enc.json` — зашифрованный экспорт credentials (**без `--decrypted`**);
* `manifest.json` — контрольные суммы `SHA-256`, размеры и 12-символьный fingerprint ключа `N8N_ENCRYPTION_KEY` (сам ключ в бэкап не пишется).

```bash
# Ручной запуск бэкапа с ротацией (хранить последние 14) и экспортом метрик для Prometheus:
python3 scripts/n8n_backup.py \
  --backup-root ./backups \
  --keep-last 14 \
  --metrics-out /var/lib/node_exporter/textfile_collector/n8n_backup.prom \
  --notify-telegram

# Проверка целостности существующего бэкапа по SHA-256:
python3 scripts/n8n_backup.py --verify-dir ./backups/n8n_20261221T033000Z
```

Для расписания на сервере используйте готовые юниты [`systemd/n8n-backup.service`](systemd/n8n-backup.service) и [`systemd/n8n-backup.timer`](systemd/n8n-backup.timer) (ежедневно в `03:30`).

---

## Проверки и CI (GitHub Actions)

Пайплайн [`.github/workflows/ci.yml`](.github/workflows/ci.yml) на каждый `push` запускает:
1. Юнит-тесты графа нод, синхронизации JSON Schema, бэкапа, проверки подмены SHA-256 и конфигов (`python -m unittest discover -s tests -v`).
2. Валидацию `docker-compose.yml` с `.env.example` (`docker compose config -q`).
3. Проверку `caddy/Caddyfile` официальным бинарём `caddy:2.8-alpine` (`caddy validate`).
4. Компиляцию и проверку синтаксиса JS внутри **всех `Code`-нод** обоих JSON-воркфлоу через `node` (`vm.Script`).
