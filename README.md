# job-agent

## Job Search Engine

Запустите стенд из корня проекта с установленным Docker Compose v2.

```sh
docker compose up
```

Откройте [поиск вакансий](http://127.0.0.1:8765). **Demo** сразу покажет пять тестовых вакансий. В **Live** отметьте один или несколько источников, например Telegram и Himalayas. Выберите рынок или «Все» и при необходимости ограничьте поиск последними 24 часами, 48 часами или неделей.

Himalayas доступен сразу. Для **[Hirify](docs/job-search-engine/local-stand.md#hirify)** настройте ключ Agent API и разрешённые группы карьерных сайтов в `.search-access/hirify.json`. Для Remote-job.ru нужна согласованная XML-выгрузка, для HeadHunter — уведомления автопоиска в выделенном Gmail. Для **[Remocate](docs/job-search-engine/local-stand.md#remocate)** выберите каталог или еженедельный дайджест Gmail в `.search-access/remocate.json`. Для **[Telegram](docs/job-search-engine/local-stand.md#telegram)** укажите публичные каналы в локальном файле `.search-access/telegram.json`. Бот, токен и вход в аккаунт не нужны. Временная база очищается при остановке. Используйте стенд только на своём компьютере.

[Инструкция и проверка Live](docs/job-search-engine/local-stand.md) · [Передача работы следующему агенту](docs/job-search-engine/handoff.md)

[Архитектура v1.0](docs/job-search-engine/README.md) · [17 ADR](docs/job-search-engine/adr/README.md) · [План параллельной разработки](docs/job-search-engine/plan.md)

Интеграционная ветка — `feature/search-engine`. Рабочие ветки агентов ответвляются от неё и возвращаются в неё. Локальный поиск, очередь, защищённая выдача и стенд Compose реализованы и проверены. Производственные подключения выключены.

[Запуск и тесты](DEVELOPMENT.md) · [Протоколы проверок](docs/job-search-engine/progress.md) · [Условия подключения](config/providers/README.md)

[Отдельный стенд с TLS](ops/README.md) · [Нагрузочный тест](tests/performance/results.json) · [Клиенты источников](config/providers/clients.md)
