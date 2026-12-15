# Server runbook

## Install and operate

Follow the [quick start](../../README.md). The bootstrap script checks out the SHA in `.jobnavigator-revision` under the ignored `.jobnavigator/` directory. Docker copies its backend and MIT license. Keep the checkout clean. To change revisions, preserve any edits, review upstream migrations and dependencies, and deliberately update the pin and lock together.

PostgreSQL uses the internal Compose network. The API also has outbound access in the standard configuration. A fixed nginx gateway binds to loopback. Change `JOB_AGENT_PORT` before starting if port 8000 is occupied. Use a new database volume for development. Never connect the test stack to an installation with personal data. Keep the database, its backups and the original install key private. The PDF column stores the original bytes unencrypted. Use encrypted storage where appropriate.

- On a new database the install key is required. The database retains this value across restarts. Changing the environment variable alone does not rotate an existing key. Use the original key with that database.
- The configured user is the JobNavigator owner on a fresh single-account installation. The agent honors signed upstream account tokens for existing accounts. Every write requires the owner. Do not expose this development service on the public internet.
- Stop the gateway and API with `docker compose stop gateway api`. Use `docker compose down` to stop the stack while retaining PostgreSQL data. There is no active submission channel to pause or reconcile.

If a managed Docker builder does not trust your organization's TLS certificate chain, supply its approved public CA bundle as an optional build secret. This preserves certificate verification. For the default Compose project on Linux, the following commands use the host bundle.

```bash
docker build --secret id=ca_bundle,src=/etc/ssl/certs/ca-certificates.crt -t job-agent-api .
docker compose up --no-build --wait
```

## Сбор и рассылка на сервере

- В режиме `dry_run` сервер читает источники и может отправлять подборку единственному получателю из `JOB_AGENT_OWNER_EMAIL`. Адрес и пароль берутся только из окружения сервера. Отклики, отправка резюме и внешние модели выключены.
- Для чистой установки выполните `bash scripts/start_server.sh`. При повторном запуске скрипт использует существующую конфигурацию и снова включает доставку после проверки. Для обычного обновления с сохранением паузы используйте `docker compose up -d --build --wait`. После изменения `.env` пересоздайте контейнер через Compose. Команда `restart` оставляет старое окружение.
- Для собственной почты скопируйте [пример](../../.env.example) в новый файл `.env` с правами `0600`. Заполните адрес владельца, хосты, порты, пользователей и отдельные пароли IMAP и SMTP. Допустимые значения `JOB_AGENT_SMTP_SECURITY` равны `ssl` или `starttls`. Пароль приложения Gmail автоматически используется только для стандартных имён серверов Google. Скрипт запуска сгенерирует недостающие ключи API и PostgreSQL.
- Не передавайте секреты через API, аргументы программы или сообщения. Доступ к Docker и резервным копиям равносилен доступу к данным приложения. Перед обновлением сделайте резервную копию базы. Миграция 002 сохраняет предыдущие версии профиля и переносит время выпуска на 09:00. На уже настроенной базе проверьте остальные фильтры вручную.
- В режиме `demo` агент принимает загруженные файлы локально. Для изоляции используйте отдельную базу и файл настроек только с новыми случайными `POSTGRES_PASSWORD`, `INITIAL_API_KEY` и другим `JOB_AGENT_PORT`. Пример запуска приведён ниже.

```bash
docker compose -p job-agent-demo --env-file .env.demo -f compose.yaml -f compose.demo.yaml up -d --build --wait
```

### Интервалы и диагностика

Планировщик проверяет задания при запуске и в начале каждой минуты. Источники опрашиваются независимо, по умолчанию каждые 60 минут. Параметр `JOB_AGENT_INTERVAL_MINUTES` принимает значения от 15 до 1440. Внеочередной запуск через `POST /api/agent/runs` возвращает идентификатор для `GET /api/agent/runs/{id}`. Передайте тот же заголовок `Idempotency-Key` при повторе запроса. Зависший сбор доступен для повторного запуска через 15 минут.

Каждый выпуск охватывает полуоткрытый интервал от предыдущих 09:00 до текущих 09:00 МСК. Используется момент первого сохранения, поэтому объявление, найденное ровно в 09:00, попадёт в следующий выпуск. После простоя агент восстанавливает по одному пропущенному выпуску в минуту за период непрерывно включённой рассылки. Вакансии, впервые полученные после простоя, относятся к новому интервалу. Гарантии получения всех публикаций за простой нет.

| Состояние | Что проверить |
|---|---|
| `NOT_CONFIGURED` | Реквизиты почты или имя ленты в настройках сервера |
| `MAIL_ACCESS_ERROR`, `FOLDER_NOT_FOUND` | Пароль приложения, IMAP и доступность выбранной папки |
| `NETWORK_ERROR`, `RATE_LIMITED` | Доступ с сервера и лимиты провайдера. Остальные источники продолжат работу |
| `PARSER_CHANGED` | Формат входных данных. Повреждённые письма учитываются отдельно. Исправленный разбор старого письма можно запустить через ручной импорт |
| `OK` и ноль записей | Проверка выполнена, новых записей в ответе нет. Для HH и Хабра проверьте наличие активных подписок |
| `PREVIEW` | Снимок ещё не зафиксирован. Запрос отчёта не отправляет письмо |
| `SENDING`, `ACCEPTED` | Отправка начата либо сервер SMTP подтвердил приём. Попадание во входящие проверяется отдельно |
| `FAILED` | Соединение не установлено или SMTP явно отказал. Всего до трёх попыток с паузой 15 минут |
| `UNKNOWN` | Подтверждения не было. Проверьте папку отправленных по `Message-ID`. Повтор автоматически заблокирован |

Почтовые источники используют IMAP в режиме чтения. По умолчанию во входящих проверяются отправитель HH или Хабра и тема уведомления. Агент забирает до 50 писем на источник за проход. Для отдельной папки с уведомлениями укажите в профиле `sources.hh_notifications.mailbox_label` или `sources.habr_notifications.mailbox_label`. Допустимы латиница, цифры, пробелы, дефис, точка, косая черта и подчёркивание. В отдельной папке агент доверяет её назначению и проверяет только домен отправителя.

Для добавления RSS или Atom задайте в `.env` параметр вида `JOB_AGENT_RSS_FEEDS='{"team":"https://example.org/jobs.rss"}'` с реальным публичным HTTPS-адресом. Пересоздайте контейнер и добавьте `team` к `sources.publisher_feeds` через API. Адрес выбирает только администратор сервера. Встроенная лента имеет имя `wwr`. Международный API Himalayas запрашивает Python и читает до пяти страниц по 20 записей за проход.

## Exercise the API

The examples use Bash, curl and jq. Run in the repository root with the generated `.env`. Use a synthetic, text-based PDF. Keep the API key out of shell history.

```bash
base=http://127.0.0.1:8000/api/agent
key=$(sed -n 's/^INITIAL_API_KEY=//p' .env)
agent_request() {
  curl --fail-with-body --silent --show-error -H "X-API-Key: $key" "$@"
}

agent_request "$base/profile" | jq
agent_request "$base/sources" | jq
agent_request "$base/jobs?decision=MATCH" | jq
agent_request "$base/jobs?decision=REVIEW" | jq
issue=$(TZ=Europe/Moscow date +%F)
# Use a specific Moscow issue date for preview or delivery history.
agent_request "$base/reports/$issue" | jq
```

PUT replaces the complete profile. Include the version returned by GET to detect stale edits (409). Omitting fields resets them to defaults. The next collection uses current source switches. The API and unsent reports classify jobs under the current criteria. The following optional change restores the owner's requested search while preserving source settings, blocked employers and the delivery switch.

```bash
agent_request "$base/profile" |
  jq '.roles=["python"] | .queries={} | .excluded_roles=[] | .required_skills=[] |
      .markets=["ru","international"] | .salary.minimum=0 | .remote_only=true | .work_from_country="RU"' |
  agent_request -X PUT -H 'Content-Type: application/json' --data-binary @- "$base/profile"
```

### Optional résumé storage

```bash
id=$(agent_request -F language=en -F role=backend \
  -F 'file=@backend.pdf;type=application/pdf' "$base/resumes" | jq -er .id)
agent_request "$base/resumes/$id" | jq
agent_request "$base/resumes/$id/original" | sha256sum
sha256sum backend.pdf
```

Compare the two hashes and inspect the extracted summary before approving. The 10 MiB upload limit, PDF signature and readable-text checks run locally. A version contains the original bytes, SHA-256, role, language, immutable text snapshot and an upstream résumé ID. The summary contains verbatim PDF text. Structured experience extraction is pending.

```bash
agent_request -X POST "$base/resumes/$id/approve"
agent_request "$base/resumes"
# To withdraw this version permanently, run the following command.
agent_request -X POST "$base/resumes/$id/revoke"
```

Approval records the owner's review of this file. It grants no application permissions. Import a new version to replace a revoked file. The list omits raw bytes and extracted text. The original is always served as an authenticated download.

### Import a saved notification or feed page

```bash
printf 'Content-Type: text/plain; charset=utf-8\r\n\r\nPython engineer https://hh.ru/vacancy/123\r\n' |
  agent_request -F 'file=@-;filename=synthetic.eml' "$base/imports/hh_notifications"

agent_request "$base/jobs?market=ru" | jq
```

Repeat the same input to see `inserted=0` and `unchanged=1`. Each successful import creates a run. Further examples use saved files.

```bash
agent_request -F file=@habr.eml "$base/imports/habr_notifications"
run=$(agent_request -F file=@page.json "$base/imports/himalayas" | jq -er .id)
agent_request "$base/runs/$run"
agent_request "$base/jobs?source=himalayas&limit=20&offset=0"
agent_request "$base/jobs/$job_id"
```

Set `job_id` to an ID from the job list. The optional `since` filter uses the first observation time. A sample Himalayas page follows.

```json
{"jobs":[{"title":"Remote Python engineer","companyName":"Example","description":"<p>Build Python APIs.</p>","applicationLink":"https://himalayas.app/companies/example/jobs/python"}]}
```

- A page is limited to 2 MiB and 100 distinct listings. Use direct HTTPS vacancy links in plain text or HTML email bodies. Supported formats are `hh.ru/vacancy/<number>` (including regional hosts) and `career.habr.com/vacancies/<number>`. Himalayas uses the supplied HTTPS `applicationLink` or `guid`. Wrapped tracking redirects remain unsupported. The importer never opens mail links, images or attachments.
- An unrecognized notice or malformed page returns 422 with `PARSER_CHANGED`. An empty jobs array is a successful zero-result page. A disabled source or market rejects a valid page with 409. Imports are synchronous and retain no raw messages.
- A listing version increments when its parsed content changes. Run metadata retains the listing ID, hash, version and action. The job contains the latest text. This provides exact-source deduplication. Cross-board verification remains pending.

## Verify and recover

```bash
bash scripts/bootstrap.sh
bash scripts/verify_job_agent.sh baseline
bash scripts/verify_job_agent.sh stage 1
bash scripts/verify_job_agent.sh local
```

The baseline selects the pinned upstream non-live backend suite. It supplies one offline DNS record to the already mocked Levels.fyi tests. The stage-one suite includes actual PostgreSQL dump and restore, local model and Chromium checks. The local suite also runs the import and daily collection and delivery tests. Run `bash scripts/verify_job_agent.sh daily` for the latter suite on its own. Unimplemented gate commands fail explicitly. The tests isolate the environment and use private temporary PostgreSQL Unix sockets. Set `CHROMIUM_PATH` for a nonstandard Chromium installation.

For the local Compose database, back up into a private location and test restoration in a **new** database. The commands below assume the default service and role names. Choose a fresh restore database name for each rehearsal. A restore changes no running service configuration.

```bash
umask 077
mkdir -p .local
dump=".local/job-agent-$(date +%Y%m%d-%H%M%S).dump"
docker compose exec -T db pg_dump -Fc -U job_agent job_agent > "$dump"
restore_db="verify_$(date +%Y%m%d%H%M%S)"
docker compose exec -T db createdb -U job_agent "$restore_db" &&
  docker compose exec -T db pg_restore -U job_agent --exit-on-error -d "$restore_db" < "$dump"
docker compose exec -T db psql -U job_agent -d "$restore_db" \
  -c 'SELECT key, value FROM app_meta' -c 'SELECT count(*) FROM agent_resume_versions'
```
