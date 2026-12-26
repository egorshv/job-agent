# job-agent

## Job Search Engine

[Архитектура v1.0](docs/job-search-engine/README.md) · [17 ADR](docs/job-search-engine/adr/README.md) · [План параллельной разработки](docs/job-search-engine/plan.md)

Интеграционная ветка — `feature/search-engine`. Рабочие ветки агентов ответвляются от неё и возвращаются в неё. Локальный поиск, очередь, защищённая выдача и стенд Compose реализованы и проверены. Производственные подключения выключены.

[Запуск и тесты](DEVELOPMENT.md) · [Протоколы проверок](docs/job-search-engine/progress.md) · [Условия подключения](config/providers/README.md)

[Запуск Docker Compose](ops/README.md) · [Нагрузочный тест](tests/performance/results.json) · [Клиенты источников](config/providers/clients.md)
