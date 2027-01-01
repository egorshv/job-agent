# job-agent

## Job Search Engine

Для работы над кодом начните с [правил для агентов](AGENTS.md) и [настройки окружения](DEVELOPMENT.md).

В [защищённом сервисе](ops/README.md#аккаунты-и-вход) доступны [вход по JWT, личные настройки, сохранённые поиски и MCP](docs/job-search-engine/contracts/accounts.md). У каждого пользователя собственные данные. Обычный стенд Demo/Live запускается отдельно без входа.

**[Подключить модель через MCP](docs/job-search-engine/mcp.md)** можно по stdio или Streamable HTTP. По умолчанию `search_jobs` ищет по синтетическим вакансиям Demo в памяти. Для [локального Live](docs/job-search-engine/mcp.md#live-для-локального-hermes) нужны stdio, запущенный стенд и отдельный допуск на передачу по каждому источнику.

Запустите стенд из корня проекта с установленным Docker Compose v2.

```sh
docker compose up
```

Откройте [поиск вакансий](http://127.0.0.1:8765). **Demo** сразу покажет пять тестовых вакансий. В **Live** отметьте один или несколько источников, например Telegram и Himalayas. Выберите рынок или «Все» и при необходимости ограничьте поиск последними 24 часами, 48 часами или неделей.

**[Greenhouse, Lever и Ashby](docs/job-search-engine/local-stand.md#карьерные-api)** позволяют искать вакансии выбранных компаний без ключа и подписки Hirify. Для каждой платформы укажите только список компаний `boards` в отдельном локальном файле. Запустите поиск в Live.

Для [удалённой работы по всему миру или из стран СНГ](docs/job-search-engine/remote-employers.md) есть три дополнительных шаблона на 24 компании. В подборке указаны страны и ссылки на примеры вакансий. У одной компании могут быть разные условия найма.

Himalayas доступен сразу. Для **[Hirify](docs/job-search-engine/local-stand.md#hirify)** настройте ключ Agent API и разрешённые группы карьерных сайтов в `.search-access/hirify.json`. Для Remote-job.ru нужна согласованная XML-выгрузка, для HeadHunter — уведомления автопоиска в выделенном Gmail. Для **[Remocate](docs/job-search-engine/local-stand.md#remocate)** выберите каталог или еженедельный дайджест Gmail в `.search-access/remocate.json`. Для **[Telegram](docs/job-search-engine/local-stand.md#telegram)** укажите публичные каналы в локальном файле `.search-access/telegram.json`. Бот, токен и вход в аккаунт не нужны. Временная база очищается при остановке. Используйте стенд только на своём компьютере.

**[GeekJob](docs/job-search-engine/local-stand.md#geekjob)** читает каталог отдельно от канала `@geekjobs`. Для подключения укажите основание и срок доступа в `.search-access/geekjob.json`. Поиск по заголовкам выполняется на компьютере.

**[Remote OK](docs/job-search-engine/local-stand.md#remote-ok)** загружает ленту и фильтрует заголовки локально. Для подключения укажите основание и срок доступа в `.search-access/remoteok.json`.

[Инструкция и проверка Live](docs/job-search-engine/local-stand.md) · [Передача работы следующему агенту](docs/job-search-engine/handoff.md)

[Архитектура v1.0](docs/job-search-engine/README.md) · [Реестр ADR](docs/job-search-engine/adr/README.md) · [План параллельной разработки](docs/job-search-engine/plan.md)

Новые ветки создавайте от проверенного коммита `main`. Изменения в `main` вносите только через PR после отдельного согласования с владельцем. [Порядок интеграции](docs/job-search-engine/adr/0018-main.md).

Локальный поиск, очередь, защищённая выдача и стенд Compose реализованы и проверены. Производственные подключения выключены.

[Запуск и тесты](DEVELOPMENT.md) · [Протоколы проверок](docs/job-search-engine/progress.md) · [Условия подключения](config/providers/README.md)

[Отдельный стенд с TLS](ops/README.md) · [Нагрузочный тест](tests/performance/results.json) · [Клиенты источников](config/providers/clients.md)
