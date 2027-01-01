# Удалённая работа по всему миру или из стран СНГ

В трёх профилях собраны 24 компании. Для каждой есть пример вакансии с явным разрешением работать удалённо по всему миру или хотя бы из одной страны СНГ. Ссылки ведут на объявления работодателей, проверенные по публичным страницам 29 декабря 2026 года. Объявления могут закрываться, а условия других вакансий той же компании могут отличаться.

## Как подключить подборку

1. Выберите платформы и проверьте [условия чтения и хранения](../../config/providers/README.md) для нужных компаний. Для первого запуска выполните из корня проекта команды для выбранных платформ. Ключ `-n` сохраняет существующие файлы.

   ```sh
   cp -n ops/examples/greenhouse-remote.json .search-access/greenhouse.json
   cp -n ops/examples/lever-remote.json .search-access/lever.json
   cp -n ops/examples/ashby-remote.json .search-access/ashby.json
   ```

2. Если профиль уже существует, перенесите в его `boards` нужные пары из шаблона вручную. Можно сочетать эту подборку с [исходными списками](local-stand.md#карьерные-api). Оставьте от одной до восьми компаний на платформу. Стенд читает файлы без суффикса `-remote`.
3. Запустите `docker compose up -d --build --wait`. Если поменяли только списки на работающем стенде, выполните `docker compose restart app`, дождитесь готовности и обновите страницу.
4. В **Live** отметьте нужные площадки. Для поиска только по ним снимите флажок Himalayas. Выберите **Рынок → Все** и **Дата публикации → Без ограничения**, введите слова из названия позиции, например `Engineer`, и нажмите **Найти вакансии**.

Профили выбирают работодателей. В выдаче могут быть офисные позиции и вакансии для других стран. Сверяйте формат работы, допустимую страну проживания и рабочие часы в объявлении. Пометка `Remote` сама по себе не подтверждает страну найма. При выборе отдельного рынка такие результаты могут оказаться среди вакансий с неизвестной географией.

Номер в таблице соответствует `BOARD_SKIPPED_N` для неизменённого шаблона. После правок ориентируйтесь на порядок в своём файле. Чтобы вернуться к прежнему списку, восстановите его в профиле и перезапустите приложение.

## Greenhouse

[Шаблон greenhouse-remote.json](../../ops/examples/greenhouse-remote.json)

| № | Компания и пример вакансии | Откуда можно работать в этом примере |
|---|---|---|
| 1 | [INFATICA LTD](https://job-boards.greenhouse.io/infaticaltd/jobs/5041245101) | Армения |
| 2 | [EXANTE](https://job-boards.greenhouse.io/xntltd/jobs/5044283101) | Армения и Казахстан, работа по европейскому времени |
| 3 | [MEMX](https://job-boards.greenhouse.io/memx/jobs/4474788008) | Узбекистан |
| 4 | [INFUSE](https://job-boards.greenhouse.io/infuse/jobs/4748050005) | Армения, контракт |
| 5 | [OKX](https://job-boards.greenhouse.io/okx/jobs/8242868003) | Казахстан |
| 6 | [Boosta](https://job-boards.greenhouse.io/boosta/jobs/5026038101) | По всему миру |
| 7 | [Meridial](https://job-boards.greenhouse.io/agency/jobs/4684461101) | По всему миру, проектный контракт |
| 8 | [Enveritas](https://job-boards.greenhouse.io/enveritas/jobs/5512281008) | По всему миру, условия оплаты зависят от страны |

## Lever

[Шаблон lever-remote.json](../../ops/examples/lever-remote.json)

| № | Компания и пример вакансии | Откуда можно работать в этом примере |
|---|---|---|
| 1 | [Xsolla](https://jobs.lever.co/xsolla/d00d0e70-7c03-4fe9-8ebe-884721476c10) | СНГ, в том числе Россия (Пермь), Казахстан (Алматы), Армения и Азербайджан (Баку) |
| 2 | [Provectus](https://jobs.lever.co/provectus/86d4f89a-ebb3-4027-8581-3b3b6217ff74) | Армения (Ереван) |
| 3 | [Planner 5D](https://jobs.lever.co/planner5d/323ec23b-5df8-43c7-96ec-66661b1fe264) | Армения (Ереван), контракт |
| 4 | [RWS TrainAI](https://jobs.lever.co/rws/0ab32a8b-fd9f-4104-8355-c022a9517481) | Узбекистан, требуется кыргызский язык |
| 5 | [Collabora](https://jobs.lever.co/collabora/1d10fee4-5504-4abb-a623-276c926aad03) | По всему миру |
| 6 | [Metabase](https://jobs.lever.co/metabase/85f454d8-e795-4978-8a2b-4b8bfa7d7c37) | По всему миру |
| 7 | [VRChat](https://jobs.lever.co/vrchat/93875494-9d42-446d-a069-9c14296e46ed) | По всему миру, нужны общие часы с командой |
| 8 | [Nibiru](https://jobs.lever.co/nibiru/388b4a9c-708a-443c-889c-a8ce8d7e93a3) | По всему миру |

## Ashby

[Шаблон ashby-remote.json](../../ops/examples/ashby-remote.json)

| № | Компания и пример вакансии | Откуда можно работать в этом примере |
|---|---|---|
| 1 | [EverAI](https://jobs.ashbyhq.com/everai/f2170211-6b14-424b-af21-9cffbd347e5d) | Армения |
| 2 | [Salmon Group](https://jobs.ashbyhq.com/salmon-group/287a2044-924b-481a-8171-8c097cea4b07) | Казахстан, общие часы с 12 до 18 по времени Манилы (UTC+8) |
| 3 | [Sensor Tower](https://jobs.ashbyhq.com/sensor-tower/3e089033-58a3-4716-a153-2cd7c4ba40bb) | Казахстан (Алматы) |
| 4 | [GR8 Tech](https://jobs.ashbyhq.com/gr8-tech/fe9be3cf-e315-4dfd-bea3-d5d2973c9cc0) | Армения |
| 5 | [Pragmatike](https://jobs.ashbyhq.com/pragmatike/3d477712-531b-461d-b8a5-90a355ef6873) | Армения, работа по европейскому времени |
| 6 | [Railway](https://jobs.ashbyhq.com/railway/b8072f95-043f-404d-a313-f0bdf8dd3c81) | По всему миру |
| 7 | [Inferact](https://jobs.ashbyhq.com/inferact/ef7198da-ad0a-4c02-963f-6250a15e3534) | По всему миру, нужны общие часы с командой по тихоокеанскому времени |
| 8 | [Flipper](https://jobs.ashbyhq.com/flipper/d3b95f16-3200-4487-99ed-1bc5ca18a556) | По всему миру, требуется русский язык |
