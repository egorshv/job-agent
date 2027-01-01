'use strict';
const $ = id => document.getElementById(id);
const form = $('filtersForm');
const MAX_LIVE_TERMS = 10;
const MAX_HIRIFY_TERMS = 3;
const termHint = $('termHint').textContent;
const presets = {B:'Backend · Международный', A:'Python · Россия', C:'AI и LLM · Международный',
  D:'Tech Lead · Россия', E:'Дизайн · Россия', F:'Distributed Systems · Международный'};
const reasons = {MATCH:'Совпали', EXCLUDED:'Сработали исключения', NO_INCLUDE:'Нет ключевых фраз',
  OTHER_MARKET:'Другой рынок', MARKET_UNKNOWN:'Рынок неизвестен', STALE:'Устарели',
  LOCATION_RESTRICTED:'Отсеяно по локации',
  DATE_UNKNOWN:'Нет даты вакансии', OUTSIDE_PERIOD:'Вне периода',
  FRESHNESS_UNKNOWN:'Актуальность не подтверждена', CLOSED:'Закрыты'};
const errors = {
  UNSATISFIABLE:'Исключения перекрывают все поисковые фразы. Измените условия.',
  INVALID_TERM:'Добавьте фразу из букв или цифр.',
  INVALID_STRUCTURE:'Проверьте параметры запроса и количество слов.',
  HIRIFY_TOO_MANY_TERMS:`Если выбран Hirify, укажите не более ${MAX_HIRIFY_TERMS} поисковых фраз.`,
  TOO_MANY_TERMS:`В Live можно указать до ${MAX_LIVE_TERMS} поисковых фраз.`,
  NETWORK_ERROR:'Нет соединения с источником. Проверьте доступ по HTTPS и настройки прокси.',
  TIMEOUT:'Источник не ответил вовремя.', RATE_LIMITED:'Источник временно ограничил запросы.',
  BUDGET_EXHAUSTED:'Исчерпан лимит запросов. Повторите поиск позже.',
  ACCESS_DENIED:'Источник отклонил запрос.', UNAVAILABLE:'Источник временно недоступен.',
  SCHEMA_ERROR:'Формат данных источника изменился. Карточки не прошли проверку.',
  REFRESH_UNCONFIRMED:'Повторное обращение к источнику пока отложено. Повторите после интервала обновления.',
  SNAPSHOT_GONE:'Срок проверки результатов истёк. Запустите поиск снова.',
  CONFIG_REQUIRED:'Создайте локальный файл настроек источника и перезапустите приложение.',
  CONFIG_INVALID:'Проверьте поля файла настроек и права на его чтение.',
  RESTART_REQUIRED:'Настройки изменились. Выполните docker compose restart app и обновите страницу.',
  ACCESS_EXPIRED:'Срок разрешения истёк. Проверьте условия источника.',
  HIRIFY_BUDGET:'Не удалось проверить общую квоту Hirify. Сверьте request_budget_path в hirify.json с ответом /me.',
  ORIGIN_ISOLATION_REQUIRED:'Проверьте коды карьерных сайтов в hirify.json по справочнику фильтров Hirify.',
  HIRIFY_PAGE_LIMIT:'В Hirify есть ещё вакансии. Достигнут лимит страниц из hirify.json.',
  GMAIL_TOKEN_REQUIRED:'Требуется действующий токен Gmail с правом gmail.readonly в файле gmail.token.',
  LABEL_UNAVAILABLE:'Проверьте метку выбранного источника в выделенном ящике Gmail.',
  MAILBOX_MISMATCH:'Токен выдан другому ящику. Выберите выделенный ящик для автопоиска.',
  TEMPLATE_DRIFT:'В письме не распознаны карточки вакансий с прямыми ссылками. Синхронизация остановлена.',
  MAIL_SKIPPED:'Пропущены письма с неподтверждённым отправителем, другой меткой или датой вне окна.',
  NO_NEW_MAIL:'Нет новых подходящих писем в выбранной метке за период поиска.',
  GEEKJOB_FORMAT:'Не удалось распознать вакансии в каталоге GeekJob. Проверьте разметку страницы.',
  GEEKJOB_PAGINATION:'В GeekJob повторилась страница или изменилась ссылка на следующую. Загрузка остановлена.',
  GEEKJOB_PAGE_LIMIT:'В каталоге GeekJob есть ещё вакансии. Достигнут лимит страниц из geekjob.json.',
  REMOCATE_FORMAT:'В каталоге Remocate не распознаны карточки вакансий. Проверьте категорию и формат страницы.',
  REMOCATE_PAGINATION:'Страницы Remocate повторяются или ссылка на следующую страницу изменилась. Загрузка остановлена.',
  REMOCATE_PAGE_LIMIT:'В каталоге есть ещё вакансии. Достигнут лимит страниц из remocate.json.',
  REMOTEOK_FORMAT:'В ленте Remote OK не удалось распознать вакансии. Проверьте формат ответа API.',
  TELEGRAM_FORMAT:'Не удалось разобрать страницу Telegram. Проверьте название канала и доступность публичного предпросмотра.',
  NO_RECENT_POSTS:'На просмотренных страницах нет свежих распознанных вакансий.',
  DIGEST_LINK_ONLY:'Письмо содержит ссылку на подборку без карточек вакансий.',
  HISTORY_RECOVERED:'История Gmail истекла. Повторно проверены письма за период поиска.',
  NOT_MODIFIED:'XML с прошлого запроса не изменился. Срок свежести сохранён.',
  FEED_SCHEMA:'Проверьте структуру XML, ссылки и уникальность идентификаторов вакансий.',
  INVALID_XML:'Не удалось прочитать XML. Проверьте целостность файла и кодировку.',
  FEED_TIMESTAMP:'Проверьте дату создания XML и часовой пояс. Нужна выгрузка за последние 12 часов.',
  FEED_INCOMPLETE:'В выгрузке нет вакансий. Предыдущая версия сохранена.',
  BODY_LIMIT:'Ответ превышает лимит 8 МиБ.',
  INVALID_CONTENT_TYPE:'Получен неожиданный тип документа. Проверьте адрес и условия доступа.',
  REDIRECT_BLOCKED:'Перенаправления отключены. Проверьте доступность источника по заданному адресу.',
  BLOCKED:'Доступ к поиску закрыт. Перезапустите локальный стенд.',
};
let settings, live = false, sequence = 0, expiry;
const words = {include:[], exclude:[]};
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
  const use = document.createElementNS(svg.namespaceURI,'use');
  use.setAttribute('href','#'+name);
  svg.append(use);
  return svg;
}
function pair(key, value) {
  const row = el('div','row');
  row.append(el('span',null,key), el('b',null,value));
  return row;
}
function validation(message='') {
  $('validation').textContent = message;
  $('validation').hidden = !message;
}
function drawTerms(id) {
  const input = $(id);
  const parent = input.parentNode;
  parent.querySelectorAll('.chip').forEach(n => n.remove());
  words[id].forEach((term,i) => {
    const chip = el('span','chip',term);
    const button = el('button');
    button.type = 'button';
    button.ariaLabel = 'Удалить '+term;
    button.append(icon('close'));
    button.onclick = () => {
      words[id].splice(i,1);
      changed();
      drawTerms(id);
      input.focus();
    };
    chip.append(button);
    parent.insertBefore(chip,input);
  });
}
function changed() {
  $('preset').value='';
  validation();
}
function add(id) {
  const input = $(id);
  const terms = input.value.split(/[,\n]/).map(t=>t.trim()).filter(Boolean);
  if (terms.length) {
    words[id] = [...new Set([...words[id], ...terms])];
    changed();
    drawTerms(id);
  }
  input.value = '';
}
for (const id of Object.keys(words)) {
  const input = $(id);
  input.parentNode.onclick = () => input.focus();
  input.onblur = e => {
    // search() adds the pending phrases. Rendering them here can move the button mid-click.
    if (live && id === 'include' && e.relatedTarget === $('submit')) return;
    add(id);
  };
  input.onkeydown = e => {
    if (e.isComposing) return;
    if (e.key === ',' || (e.key === 'Enter' && input.value)) {
      e.preventDefault();
      add(id);
    } else if (e.key === 'Backspace' && !input.value) {
      words[id].pop();
      changed();
      drawTerms(id);
    }
  };
}
function selected() {
  return [...form.querySelectorAll('[name=source]:checked')].map(b=>b.value);
}
function providerName(id) {return settings.live[id]?.name || settings.sources[id];}
function configure(key) {
  const example = live ? settings.live.P12 : settings.cases[key];
  $('preset').value = key;
  form.elements.market.value = live ? 'ALL' : example.market;
  $('period').value = '';
  words.include = [...example.title_keywords];
  words.exclude = [...(example.exclude_keywords || [])];
  for (const id of Object.keys(words)) {
    $(id).value = '';
    drawTerms(id);
  }
  $('sources').replaceChildren();
  $('issues').replaceChildren();
  for (const id of Object.keys(live ? settings.live : settings.sources)) {
    const spec = live && settings.live[id];
    const label = el('label');
    const box = el('input');
    Object.assign(box,{type:'checkbox',name:'source',value:id,checked:!live || id==='P12',disabled:Boolean(spec.issue)});
    label.append(box,providerName(id));
    if (spec.issue) {
      label.title = errors[spec.issue];
      $('issues').append(el('p',null,spec.name+' · '+errors[spec.issue]+' Файл .search-access/'+spec.config_file+'.'));
    }
    $('sources').append(label);
  }
  $('setup').hidden = !$('issues').childElementCount;
  $('setup').open = false;
  updateSources();
  validation();
}
function dateHint() {
  const ids = selected();
  const hints = [];
  if (live && $('period').value) {
    if (ids.includes('P12')) hints.push('Для Himalayas учитываем дату обновления.');
    if (ids.includes('ROK')) hints.push('Для Remote OK учитываем дату публикации.');
    if (ids.includes('P16')) hints.push('Для Greenhouse учитываем дату обновления.');
    if (ids.includes('P17')) hints.push('Если Lever не передал дату, вакансия видна только без ограничения по времени.');
    if (ids.includes('P02')) hints.push('В карточках Hirify нет даты публикации. Снимите ограничение по времени, чтобы их увидеть.');
    if (ids.includes('P03')) hints.push('Для HeadHunter учитываем дату письма.');
    if (ids.includes('P04')) hints.push('Для вакансий GeekJob без точного времени публикации выберите «Без ограничения».');
    if (ids.includes('P13')) hints.push(settings.live.P13.channel==='EMAIL'
      ? 'Для Remocate учитываем дату письма.'
      : 'В каталоге Remocate нет дат вакансий. Снимите ограничение по времени, чтобы их увидеть.');
    if (ids.includes('P14')) hints.push('У Remote-job.ru нет дат вакансий. Снимите ограничение по времени, чтобы их увидеть.');
  }
  if (live && ids.includes('P04') && form.elements.market.value !== 'ALL') {
    hints.push('Выберите рынок «Все», чтобы вакансии GeekJob без подтверждённой страны найма попали в основной список.');
  }
  $('dateHint').textContent = hints.join(' ');
  $('dateHint').hidden = !hints.length;
}
function updateSources() {
  const ids = selected();
  const limit = ids.includes('P02') ? MAX_HIRIFY_TERMS : MAX_LIVE_TERMS;
  $('termHint').textContent = live ? `До ${limit} фраз. ${termHint}` : termHint;
  for (const radio of form.elements.market) {
    radio.disabled = live && radio.value !== 'ALL' &&
      ids.some(id=>!settings.live[id].selectable_market && settings.live[id].market!==radio.value);
    if (radio.disabled && radio.checked) form.elements.market.value='ALL';
  }
  dateHint();
  $('disclosure').hidden = !live;
  if (!live) return;
  $('disclosure').textContent = ids.map(id=>settings.live[id].info).join(' ');
  $('scope').textContent = ids.length===1 ? providerName(ids[0])+' · Live' : 'Live';
  $('submit').disabled = !ids.length;
  clearTimeout(expiry);
  sequence++;
  message(ids.length ? ids.map(providerName).join(' + ') : 'Выберите источник',
    'Отметьте одну или несколько площадок и нажмите «Найти вакансии».','globe');
}
function message(title, body, symbol='help') {
  $('output').hidden = true;
  $('cards').replaceChildren();
  $('unknownCards').replaceChildren();
  $('restrictedCards').replaceChildren();
  $('feedback').hidden = false;
  $('feedback').classList.toggle('loading',symbol==='refresh');
  const tile = el('div','tile');
  tile.append(icon(symbol));
  $('feedback').replaceChildren(tile,el('h2',null,title),el('p',null,body));
}
function mode(isLive) {
  if (!settings) return;
  clearTimeout(expiry);
  sequence++;
  live = isLive;
  document.body.classList.toggle('live',live);
  $('demo').setAttribute('aria-pressed',String(!live));
  $('live').setAttribute('aria-pressed',String(live));
  $('scope').textContent = 'Демо-данные';
  $('presets').hidden = live;
  configure('B');
  if (!live) search(false);
}
async function api(path, body) {
  const options = {headers:{'X-Search-Stand':'1'},signal:AbortSignal.timeout(10000)};
  if (body) {
    options.method = 'POST';
    options.headers['Content-Type']='application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch('/api/'+path,options);
  const result = await response.json();
  if (!response.ok) throw new Error(errors[result.code] || 'Сервис недоступен. Обновите страницу.');
  return result;
}
const marks = {
  northstar:'M18 1 21 14 34 18 21 21 18 35 14 21 1 18 14 14Z M27 3l1 4 4 1-4 1-1 4-1-4-4-1 4-1Z',
  orbit:'M4 24 16 6h7L11 24Zm9 6L25 12h7L20 30Z',
  forma:'M4 4h28a14 14 0 0 1-14 14H4Zm0 16h14A14 14 0 0 1 4 34Z',
  layers:'M2 11 18 3l16 8-16 8Zm0 7 5-2.5L18 21l11-5.5 5 2.5-16 8Zm0 7 5-2.5L18 28l11-5.5 5 2.5-16 8Z',
  tandem:'M4 6h27v8H21v17h-8V14H4Z'
};
function logo(name) {
  const key = (name||'').split(' ')[0].toLowerCase();
  const node = el('div','logo');
  node.setAttribute('aria-hidden','true');
  if (!live && Object.hasOwn(marks,key)) {
    node.classList.add(key);
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('viewBox','0 0 36 36');
    const path = document.createElementNS(svg.namespaceURI,'path');
    path.setAttribute('d',marks[key]);
    svg.append(path);
    node.append(svg);
  } else node.textContent = (name || '?')[0].toUpperCase();
  return node;
}
function link(title,url) {
  const a = el('a',null,title);
  a.href = url;
  a.target = '_blank';
  a.rel = 'noopener noreferrer';
  a.append(icon('external'));
  return a;
}
const markets = {ALL:'Все',RU:'Россия',INTERNATIONAL:'Международный'};
const dates = {published:'Опубликовано',updated:'Обновлено',received:'Письмо получено'};
function locationLabel(locations) {
  if (!locations) return 'Локация не указана';
  if (!locations.length) return 'Любая страна';
  const more = locations.length > 2 ? ' +'+(locations.length-2) : '';
  return 'Только '+locations.slice(0,2).join(', ')+more;
}
function job(item) {
  const container = el('details','panel');
  const summary = el('summary','job');
  const title = el('div','title');
  const meta = el('div','meta');
  const telegram = live && item.sources[0] === 'TG';
  const channel = telegram ? '@'+item.attribution.split('/').pop() : '';
  meta.append(el('span',null,item.company || 'Компания не указана'));
  const himalayas = live && item.sources[0] === 'P12';
  const locations = item.location_requirements;
  const label = himalayas ? locationLabel(locations) : item.markets.map(m=>markets[m]).join(' / ') || 'Рынок не указан';
  meta.append(el('span',null,label));
  if (item.date) {
    const stamp = new Date(item.date).toLocaleString('ru',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
    meta.append(el('span',null,dates[item.date_kind]+' '+stamp));
  }
  const format = {REMOTE:'Удалённо',HYBRID:'Гибрид',ONSITE:'В офисе'}[item.work_format];
  if (format) meta.append(el('span',null,format));
  if (item.relocation_required) meta.append(el('span',null,'Переезд'));
  if (item.job_location) meta.append(el('span',null,item.job_location));
  const tags = el('div','tags');
  for (const term of item.matched) {
    const tag = el('span','tag');
    tag.append(icon('check'),term);
    tags.append(tag);
  }
  title.append(el('h3',null,item.title),meta,tags);
  const sources = el('div','sources');
  item.sources.forEach(id=>sources.append(el('div','source',channel || providerName(id))));
  summary.append(logo(item.company || providerName(item.sources[0])),title,sources,icon('down'));
  const extra = el('div','details');
  extra.append(pair('Совпало в названии',item.matched.join(', ')),pair('Публикаций',item.titles.length));
  if (item.conflict) extra.append(pair('Варианты названия',item.titles.join(' / ')));
  container.append(summary,extra);
  if (live) {
    if (himalayas) extra.append(pair('Требования к локации',
      locations ? locations.join(', ') || 'Кандидаты из любой страны' : 'Не указаны'));
    const dateLabel = {
      P02:'Получено',P12:'Проверено',P14:'Выгрузка создана',P04:'В каталоге на',P13:item.date ? null : 'В каталоге на',
      ROK:'Получено из ленты',P16:'В каталоге на',P17:'В каталоге на',P18:'В каталоге на'
    }[item.sources[0]];
    if (dateLabel) extra.append(pair(dateLabel,new Date(item.checked_at).toLocaleString('ru')));
    const links = el('div','links');
    links.append(link(telegram ? 'Канал · '+channel : 'Источник · '+providerName(item.sources[0]),item.attribution),
      link(telegram ? 'Открыть пост' : 'Открыть вакансию',item.url));
    const wrap = el('article','panel');
    container.classList.remove('panel');
    wrap.append(container,links);
    return wrap;
  }
  return container;
}
function sourceNotice(id, {stats, status, warnings}) {
  const notes = [];
  const warning = warnings.find(w=>Object.hasOwn(errors,w));
  if (['FAILED','BLOCKED','CANCELLED'].includes(status)) {
    notes.push(errors[warning] || 'Поиск не завершён. Попробуйте позже.');
  } else {
    if (!stats.attempts && warning!=='RATE_LIMITED') notes.push('Результат из кеша. Интервал обновления — '+settings.live[id].minutes+' мин.');
    else if (stats.unique > stats.verified_now) notes.push('Часть вакансий из кеша.');
    if (warning && (stats.attempts || warning !== 'REFRESH_UNCONFIRMED')) notes.push(errors[warning]);
    if (!warning && warnings.includes('TRUNCATED') && !warnings.includes('PAGE_LIMIT')) notes.push('Получена только часть данных.');
    if (warnings.includes('PAGE_LIMIT')) notes.push('Проверена первая страница по каждой фразе.');
    if (warnings.includes('BOARD_PAGE_LIMIT')) notes.push('Для части компаний проверены только первые 300 вакансий.');
    if (warnings.includes('STATUS_UNKNOWN')) notes.push('Вакансии с неизвестным статусом исключены.');
    if (warnings.includes('STATUS_LIMIT')) notes.push('Достигнут лимит в 12 проверок статуса.');
    if (warnings.includes('INVALID_CARD')) notes.push('Часть карточек не прошла проверку формата.');
    if (warnings.includes('STATUS_NOT_FOUND')) notes.push('Часть вакансий больше недоступна.');
  }
  const skipped = warnings.filter(w=>w.startsWith('TG_SKIPPED_')).map(w=>Number(w.slice(11))).sort((a,b)=>a-b);
  if (skipped.length) notes.push('Пропущены каналы № '+skipped.join(', ')+' из telegram.json.');
  const boards = warnings.filter(w=>w.startsWith('BOARD_SKIPPED_')).map(w=>Number(w.slice(14))).sort((a,b)=>a-b);
  if (boards.length) notes.push('Пропущены компании № '+boards.join(', ')+' из '+settings.live[id].config_file+'.');
  if (['P16','P17','P18'].includes(id) && warnings.includes('ACCESS_DENIED')) {
    notes.push('Площадка отказала в доступе. Запросы с этим списком компаний остановлены. Уточните у площадки условия чтения.');
  }
  return notes.length ? providerName(id)+' · '+notes.join(' ') : '';
}
function render(result, path, token) {
  const s = result.stats;
  const details = result.details || (live ? {[result.source]:result} : {});
  const notices = Object.entries(details).map(([id,part])=>sourceNotice(id,part)).filter(Boolean);
  if (!result.items) {
    message('Поиск не завершён',notices.join(' ') || errors[result.status] || 'Повторите поиск.');
    return;
  }
  const unknown = result.unknown_market_items || [];
  const restricted = result.location_restricted_items || [];
  const visible = [...result.items, ...unknown, ...restricted];
  $('feedback').hidden = true;
  $('output').hidden = false;
  $('count').textContent = s.snapshot;
  $('hits').textContent = s.MATCH;
  $('dupes').textContent = s.duplicates;
  $('unique').textContent = $('total').textContent = s.unique;
  $('elapsed').textContent = s.duration_seconds.toLocaleString('ru',{maximumFractionDigits:2})+' с';
  const audit = $('breakdown');
  audit.replaceChildren(pair('Поисковые фразы',result.request.title_keywords.join(', ')),
    pair('Исключения',result.request.exclude_keywords.join(', ') || '—'),
    pair('Рынок',markets[result.request.market]),
    pair('Период',result.request.published_within_hours ? result.request.published_within_hours+' ч' : 'Без ограничения'));
  if (live) audit.append(pair('Запросов к источнику',s.attempts),pair('Получено от источника',s.received),
    pair('Не принято при загрузке',s.invalid),pair('Получено в этом поиске',s.verified_now));
  const windowDays = details.P13?.stats?.window_days;
  if (windowDays) audit.append(pair('Период дайджеста Remocate',windowDays+' дней'));
  for (const [code,label] of Object.entries(reasons)) {
    if (code in s.reasons) audit.append(pair(label,s.reasons[code]));
  }
  const states = {success:'Готово',degraded:'Частично',failed:'Ошибка'};
  for (const [id,state] of Object.entries(result.providers)) {
    const count = state==='failed' ? 0 : details[id]?.stats?.unique;
    audit.append(pair(providerName(id),states[state]+(count===undefined ? '' : ' · '+count)));
  }
  if (live) {
    if (visible.some(i=>i.status==='LISTED')) notices.push('Для вакансий без подтверждения статуса проверьте ссылку на источник.');
    if (!visible.length && s.reasons.MARKET_UNKNOWN) notices.push('Часть вакансий исключена без подтверждения рынка найма.');
    if (s.reasons.DATE_UNKNOWN) notices.push('Вакансии без индивидуальной даты исключены. Чтобы увидеть их, снимите ограничение по времени.');
    if (visible.length) {
      const end = Math.min(...visible.map(i=>Date.parse(i.valid_until)));
      expiry = setTimeout(()=>message('Обновите поиск',errors.SNAPSHOT_GONE),Math.max(0,end-Date.now()));
    }
  }
  $('notice').hidden = !notices.length;
  $('notice').replaceChildren(...notices.map(n=>el('p',null,n)));
  $('cards').replaceChildren(...result.items.map(job));
  if (!s.unique) {
    const hint = restricted.length ? 'Подходящие по названию вакансии с ограничениями по локации показаны ниже.'
      : unknown.length ? 'Для выбранного рынка совпадений нет.'
      : 'Совпадений нет. Попробуйте сократить фразу или убрать часть исключений.';
    $('cards').append(el('div','panel empty',hint));
  }
  $('unknownMarket').hidden = !unknown.length;
  $('unknownTotal').textContent = unknown.length;
  $('unknownCards').replaceChildren(...unknown.map(job));
  $('locationRestricted').hidden = !restricted.length;
  $('locationRestricted').open = false;
  $('restrictedTotal').textContent = restricted.length;
  $('restrictedCards').replaceChildren(...restricted.map(job));
  $('save').hidden = live && result.source !== 'P12';
  $('save').onclick = null;
  if ($('save').hidden) return;
  $('save').onclick = async () => {
    try {
      const fresh = await api(path);
      if (token !== sequence) return;
      const file = URL.createObjectURL(new Blob([JSON.stringify(fresh,null,2)], {type:'application/json'}));
      const a = el('a');
      a.download = 'vacancies-'+(fresh.source || fresh.mode)+'-'+fresh.id+'.json';
      a.href = file;
      a.click();
      setTimeout(()=>URL.revokeObjectURL(file),1000);
    } catch (error) {
      if (token === sequence) message('Не удалось скачать JSON',error.message);
    }
  };
}
async function search(scroll=true) {
  add('include');
  add('exclude');
  const sources = selected();
  if (!sources.length) return validation('Выберите хотя бы один источник.');
  if (!words.include.length) return validation('Добавьте слово или фразу для поиска.');
  if (live && sources.includes('P02') && words.include.length > MAX_HIRIFY_TERMS) {
    return validation(errors.HIRIFY_TOO_MANY_TERMS);
  }
  if (live && words.include.length > MAX_LIVE_TERMS) return validation(errors.TOO_MANY_TERMS);
  if (words.include.length > 12 || words.exclude.length > 12) return validation('Не больше 12 фраз в каждом поле.');
  validation();
  const token = ++sequence;
  clearTimeout(expiry);
  const prefix = (live?'live':'demo')+'/runs';
  $('submit').disabled = true;
  message('Ищем вакансии',live?'Проверяем публикации · '+sources.map(providerName).join(' + '):'Проверяем тестовые публикации…','refresh');
  if (scroll && window.innerWidth <= 760) $('feedback').scrollIntoView();
  try {
    const run = await api(prefix,{market:form.elements.market.value,title_keywords:words.include,
      published_within_hours:Number($('period').value) || null,
      exclude_keywords:words.exclude,sources,public_read:live && sources.includes('P12'),
      private_read:live && sources.some(id=>id!=='P12') });
    const path = run.path;
    const end = Date.now()+110000;
    while (token === sequence && Date.now() < end) {
      await new Promise(resolve=>setTimeout(resolve,live?500:180));
      if (token !== sequence) return;
      const result = await api(path);
      if (token !== sequence) return;
      if (['COMPLETED','PARTIAL','BLOCKED','FAILED','CANCELLED'].includes(result.status)) {
        render(result,path,token);
        return;
      }
    }
    throw new Error('Истекло время ожидания поиска.');
  } catch (error) {
    if (token === sequence) message('Поиск не завершён',error.message);
  } finally {
    if (token === sequence) $('submit').disabled = false;
  }
}
$('demo').onclick = () => live && mode(false);
$('live').onclick = () => !live && mode(true);
$('reset').onclick = () => mode(live);
$('about').onclick = () => $('guide').showModal();
$('dismiss').onclick = () => $('guide').close();
$('preset').onchange = e => configure(e.target.value);
form.addEventListener('change', e => {
  if (['market','source','period'].includes(e.target.name)) changed();
  if (e.target.name==='source') updateSources();
  if (e.target.name==='period' || e.target.name==='market') dateHint();
});
form.onsubmit = e => {e.preventDefault();search();};
$('preset').add(new Option('Свои параметры',''));
$('preset').options[0].disabled = true;
for (const [key,label] of Object.entries(presets)) $('preset').add(new Option(label,key));
api('settings').then(data=>{
  settings=data;
  mode(false);
}).catch(()=>message('Стенд недоступен','Обновите страницу после запуска контейнеров.'));
