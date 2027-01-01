# Защищённый стенд Search Engine

Для интерактивного [поиска Demo и Live](../docs/job-search-engine/local-stand.md) служит корневой `compose.yaml`. Команды ниже используют `compose.secure.yaml` через `COMPOSE_FILE`. Выполняйте их в отдельном терминале.

Профиль Compose предназначен для Linux x86-64 с Python 3.12, uv, Docker Compose v2, GnuPG 2, Git и OpenSSL. Потребуются свободный порт на loopback и место для образов. Все команды выполнять из корня рабочей копии. Секреты создаются вне репозитория. Запускать под обычным пользователем. Образ собирается из выбранного коммита и зафиксированных зависимостей, его сборочная сеть отключена. Первый вызов uv и загрузка базовых образов могут потребовать доступа к реестрам.

```bash
export COMPOSE_FILE=compose.secure.yaml COMPOSE_PROJECT_NAME=searchdev SE_PORT=18443
export SE_IMAGE=search-engine:$(git rev-parse --short HEAD)
export SE_UID=$(id -u) SE_SECRETS="$HOME/.local/share/searchdev-secrets"
mkdir -p "$(dirname "$SE_SECRETS")"
ops/init
ops/build HEAD
docker compose up --wait --wait-timeout 120
python ops/probe.py ready
```

Инициализацию выполнять однократно. Скрипт не заменяет существующие ключи, пароли или журнал отзывов. Сертификат самоподписанный для локального теста, действует 30 дней. Проверка через HTTPS использует его как явное доверенное основание. Не отключать проверку сертификата. Нужен доверенный хост с шифрованием тома. Файл пароля PostgreSQL открыт на чтение внутри приватного каталога с режимом 0700 для поддержки прав локальных bind mounts. В рабочих условиях потребуется внешний менеджер секретов.

Внутренние сети изолируют базу данных и приложение от исходящих подключений. Единственный опубликованный порт принадлежит TLS-прокси на 127.0.0.1. API и worker используют общий образ и разные логины. Только процесс миграции получает логин владельца схемы. До готовности API он применяет миграции, устанавливает полномочия, читает автономный журнал отзывов и запускает очистку. В профиль не передаются ключи и разрешения реальных поставщиков.

## Аккаунты и вход

В новом защищённом проекте `ops/init` создаёт файл `jwt_signing_key` для API.
Для обновления прежнего проекта до запуска нового Compose сохраните копию БД,
остановите входящий трафик и процессы по [инструкции миграции](../migrations/README.md).
Создайте отсутствующий ключ в ранее настроенном каталоге секретов один раз.

```bash
(umask 077 && set -C && openssl rand -hex 32 > "$SE_SECRETS/jwt_signing_key")
```

Соберите новый образ и примените схему с правами. Для уже обновлённой или новой установки
достаточно команды назначения пароля ниже. Сервисы `api` и `worker` не могут его назначать.

```bash
export SE_IMAGE=search-engine:$(git rev-parse --short HEAD)
ops/build HEAD
docker compose up --wait --wait-timeout 120
```

Задайте пароль аккаунта `local` в интерактивном терминале. Для другого аккаунта
замените `local` его точным логином. Если такой `owner` уже существует, команда
даст доступ к его истории и отзовёт все его JWT. Сверьте имя до ввода пароля.

```bash
docker compose run --rm --no-deps -e SEARCH_DATABASE_URL_FILE=/run/secrets/db_owner_url migrate python -m search_engine.account local
```

Пароль вводится дважды, длина 12–1024 символа. Он не попадает в командную строку.
Клиенты со старыми `SEARCH_OPERATOR_TOKEN` и `SEARCH_RECIPIENT_TOKEN` должны
перейти на [вход и JWT](../docs/job-search-engine/contracts/accounts.md).
Защищённый прокси ограничивает частоту входа с одного адреса до 10 раз в минуту
с запасом на короткие серии. При 429 повторите запрос позже.

Следующая проверка читает профиль и перечень инструментов через HTTPS.
Ожидаются успешный вход и 11 инструментов. Токен остаётся в памяти клиента.

```bash
python3 - <<'CHECK'
import getpass
import http.client
import json
import os
import ssl
from pathlib import Path

tls = ssl.create_default_context(cafile=str(Path(os.environ["SE_SECRETS"]) / "cert"))
headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

def call(path, data=None):
    conn = http.client.HTTPSConnection("127.0.0.1", int(os.environ["SE_PORT"]), context=tls, timeout=10)
    try:
        conn.request("GET" if data is None else "POST", path,
                     body=json.dumps(data) if data is not None else None, headers=headers)
        response = conn.getresponse()
        if response.status not in (200, 202):
            raise SystemExit(response.status)
        if response.status == 200:
            return json.load(response)
    finally:
        conn.close()

token = call("/v1/auth/login", {"username": "local", "password": getpass.getpass()})
headers["Authorization"] = "Bearer " + token["access_token"]
assert call("/v1/me")["username"] == "local"
init = call("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "check", "version": "1"}
}})
headers["MCP-Protocol-Version"] = init["result"]["protocolVersion"]
call("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
tools = call("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
print("Login OK, tools", len(tools["result"]["tools"]))
CHECK
```

В доверенном локальном клиенте используйте Streamable HTTP по адресу
`https://127.0.0.1:<SE_PORT>/mcp`. Клиент должен доверять сертификату сервиса
и поддерживать установку Bearer-заголовка. Сеанс и автоматическое продление
токена не требуются серверу. Через 30 минут повторите вход. Браузерные запросы
MCP с `Origin` закрыты. При утрате токена назначьте аккаунту новый пароль.

## Проверка очереди и состояния

```bash
docker compose stop worker
python ops/probe.py ready
run=$(python ops/probe.py enqueue)
docker compose exec -T db psql -X -U postgres -d search -c 'select status,count(*) from search_run group by status'
docker compose start worker
python ops/probe.py check "$run"
docker compose ps
docker compose logs --tail 20 api worker
docker stats --no-stream $(docker compose ps -q)
```

Проверки `enqueue` и `check` запрашивают пароль `local`. С остановленным worker тестовый локальный запрос остаётся QUEUED. После старта ожидается BLOCKED, поскольку реальные источники выключены. Для остановки всех процессов использовать `docker compose down`, сохранив том. Верификация состояния worker проверяет наличие процесса и доступ к таблице задач. О готовности обработчика свидетельствует прохождение задания через очередь.

## Зашифрованная копия и восстановление

Согласовать срок хранения, отдельное защищённое размещение ключа backup_key и независимый источник списка отзывов. Путь файла для резервирования должен находиться вне дерева проекта. Копия не содержит сервисных логинов PostgreSQL и секретов контейнеров. В ней хранятся хеши паролей, настройки и запросы. До открытия восстановленного сервиса замените ключ JWT и учтите изменения или отзыв паролей после создания копии. Состояние приложения в БД даже при закрытых источниках может быть чувствительным. Удалять резервные копии в пределах применимых сроков. Не включать рабочие источники без проверки условий резервирования.

```bash
backup="$HOME/searchdev-$(date -u +%Y%m%dT%H%M%SZ).gpg"
ops/backup "$backup"
export COMPOSE_PROJECT_NAME=searchrestore SE_PORT=18444
ops/restore "$backup"
docker compose exec -T db psql -X -U postgres -d search -c 'select version_num from alembic_version'
docker compose exec -T db psql -X -U postgres -d search -c 'select count(*) from purge_task where done_at is null'
```

Восстановление выполняется только в новом проекте и новом томе. Скрипт загружает проверенную GnuPG копию одной транзакцией и вызывает миграцию с перепроверкой отзывов. На этой стадии публичные процессы не стартуют. Перед восстановлением сверить не зависящий от выгрузки файл `$SE_SECRETS/revocations.json` с полным актуальным журналом. Для полностью отозванного тестового маршрута пример выглядит так.

```json
{"owner":"local","routes":[{"provider_id":"P14","channel":"XML","policy_revision":"fixture"}]}
```

После восстановления убедиться, что нет просроченных задач, отозванных наблюдений и связанных с ними версий, а разрешённые данные сохранены. Отсутствие или неполнота журнала, потеря ключа, нарушения сроков и сбой проверки содержимого требуют оставить сервис остановленным. При успешной проверке использовать `docker compose up --wait --wait-timeout 120` и повторить пробу очереди. Сбой восстановления требует повторения в другом новом проекте.

## Совместимое обновление и откат

Сохранить согласованный SHA и исходный тег образа. До обновления создать копию и испытать её восстановление. Обновлять только после остановки входящего трафика и завершения активных операций. Для отката указывать прежний тег, проверенный с той же версией схемы. Повторное выполнение миграции поддерживается. При несовместимой схеме не выполнять автоматический downgrade. Использовать отдельный восстановленный том, соответствующий образ и свежий журнал отзывов.

```bash
docker compose stop edge api worker
export SE_IMAGE=search-engine:previous-compatible
docker compose up --wait --wait-timeout 120
python ops/probe.py ready
```

Проверить обработку контрольного задания, состояние очереди, журнал отзывов и код миграции. Предыдущие тестовые тома содержат конфиденциальные данные. Их очищают по отдельному решению владельца среды.
