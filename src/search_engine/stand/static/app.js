'use strict';
const $ = id => document.getElementById(id);
const form = $('filtersForm');
const presets = {B:'Backend · Международный', A:'Python · Россия', C:'AI и LLM · Международный',
  D:'Tech Lead · Россия', E:'Дизайн · Россия', F:'Distributed Systems · Международный'};
const reasons = {MATCH:'Совпали', EXCLUDED:'Сработали исключения', NO_INCLUDE:'Нет ключевых фраз',
  OTHER_MARKET:'Другой рынок', MARKET_UNKNOWN:'Рынок неизвестен', STALE:'Устарели',
  FRESHNESS_UNKNOWN:'Актуальность не подтверждена', CLOSED:'Закрыты'};
const errors = {
  UNSATISFIABLE:'Исключения перекрывают все поисковые фразы. Измените условия.',
  INVALID_TERM:'Добавьте фразу из букв или цифр.',
  INVALID_STRUCTURE:'Проверьте параметры запроса и количество слов.',
  TOO_MANY_TERMS:'В Live можно указать до трёх фраз.',
  NETWORK_ERROR:'Нет соединения с himalayas.app. Проверьте доступ по HTTPS и настройки прокси.',
  TIMEOUT:'Источник не ответил вовремя.', RATE_LIMITED:'Himalayas временно ограничил запросы.',
  BUDGET_EXHAUSTED:'Исчерпан лимит запросов. Повторите поиск позже.',
  ACCESS_DENIED:'Himalayas отклонил запрос.', UNAVAILABLE:'Himalayas временно недоступен.',
  SCHEMA_ERROR:'Формат данных Himalayas изменился. Карточки не прошли проверку.',
  REFRESH_UNCONFIRMED:'Повторное обращение к источнику пока отложено. Повторите через 14 минут.',
  SNAPSHOT_GONE:'Срок проверки результатов истёк. Запустите поиск снова.',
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
  input.onblur = () => add(id);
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
function configure(key) {
  const example = live ? {market:'INTERNATIONAL',title_keywords:['Engineer'],exclude_keywords:['Intern','Junior']} : settings.cases[key];
  $('preset').value = key;
  form.elements.market.value = example.market;
  form.querySelector('[value="RU"]').disabled = live;
  words.include = [...example.title_keywords];
  words.exclude = [...(example.exclude_keywords || [])];
  for (const id of Object.keys(words)) {
    $(id).value = '';
    drawTerms(id);
  }
  $('sources').replaceChildren();
  for (const [id,name] of Object.entries(settings.sources)) {
    if (live && id !== 'P12') continue;
    const label = el('label');
    const box = el('input');
    Object.assign(box,{type:'checkbox',name:'source',value:id,checked:true,disabled:live});
    label.append(box,name);
    $('sources').append(label);
  }
  validation();
}
function message(title, body, symbol='help') {
  $('output').hidden = true;
  $('cards').replaceChildren();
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
  $('scope').textContent = live ? 'Himalayas · Live' : 'Демо-данные';
  $('presets').hidden = live;
  $('disclosure').hidden = !live;
  $('submit').disabled = false;
  $('submit').querySelector('span').textContent = live ? 'Искать в Himalayas' : 'Найти вакансии';
  configure('B');
  if (live) {
    message('Поиск в Himalayas','Нажмите «Искать в Himalayas», чтобы проверить реальные вакансии. Данные обрабатываются локально.','globe');
  } else search(false);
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
function job(item,market) {
  const container = el('details','panel');
  const summary = el('summary','job');
  const title = el('div','title');
  const meta = el('div','meta');
  meta.append(el('span',null,item.company),el('span',null,live?'Worldwide':market==='RU'?'Россия':'Международный'));
  const tags = el('div','tags');
  for (const term of item.matched) {
    const tag = el('span','tag');
    tag.append(icon('check'),term);
    tags.append(tag);
  }
  title.append(el('h3',null,item.title),meta,tags);
  const sources = el('div','sources');
  item.sources.forEach(id=>sources.append(el('div','source',settings.sources[id])));
  summary.append(logo(item.company),title,sources,icon('down'));
  const extra = el('div','details');
  extra.append(pair('Совпало в названии',item.matched.join(', ')),pair('Публикаций',item.titles.length));
  if (item.conflict) extra.append(pair('Варианты названия',item.titles.join(' / ')));
  container.append(summary,extra);
  if (live) {
    extra.append(pair('Проверено',new Date(item.checked_at).toLocaleString('ru')));
    const links = el('div','links');
    links.append(link('Источник · Himalayas',item.attribution),link('Открыть вакансию',item.url));
    const wrap = el('article','panel');
    container.classList.remove('panel');
    wrap.append(container,links);
    return wrap;
  }
  return container;
}
function render(result, path, token) {
  const s = result.stats;
  const warning = result.warnings.find(w=>Object.hasOwn(errors,w));
  if (!result.items) {
    const reason = warning || result.warnings[0] || result.status;
    message('Поиск не завершён', (errors[reason] || 'Источник не ответил. Попробуйте позже.')+' ('+reason+')');
    return;
  }
  $('feedback').hidden = true;
  $('output').hidden = false;
  $('count').textContent = s.snapshot;
  $('hits').textContent = s.MATCH;
  $('dupes').textContent = s.duplicates;
  $('unique').textContent = $('total').textContent = s.unique;
  $('elapsed').textContent = s.duration_seconds.toLocaleString('ru',{maximumFractionDigits:2})+' с';
  const audit = $('breakdown');
  audit.replaceChildren(pair('Поисковые фразы',result.request.title_keywords.join(', ')),
    pair('Исключения',result.request.exclude_keywords.join(', ') || '—'));
  if (live) audit.append(pair('Запросов к API',s.attempts),pair('Получено от API',s.received),
    pair('Не принято при загрузке',s.invalid),pair('Подтверждено в этом поиске',s.verified_now));
  for (const [code,label] of Object.entries(reasons)) audit.append(pair(label,s.reasons[code]));
  const states = {success:'Готово',degraded:'Частично',failed:'Ошибка'};
  for (const [id,state] of Object.entries(result.providers)) audit.append(pair(settings.sources[id],states[state]));
  const notices = [];
  if (live) {
    if (!s.attempts) notices.push('Результат из локального кеша.');
    else if (!warning && s.unique > s.verified_now) notices.push('Включены ранее проверенные вакансии из кеша.');
    else if (warning) notices.push(errors[warning]+' Показаны доступные данные из кеша.');
    else if (result.warnings.includes('TRUNCATED') && !result.warnings.includes('PAGE_LIMIT')) notices.push('Получена только часть данных.');
    if (!s.attempts && warning && warning !== 'REFRESH_UNCONFIRMED') notices.push(errors[warning]);
    if (result.warnings.includes('PAGE_LIMIT')) notices.push('Проверена первая страница по каждой фразе.');
    if (result.warnings.includes('STATUS_LIMIT')) notices.push('Достигнут лимит в 12 проверок статуса.');
    if (result.warnings.includes('INVALID_CARD')) notices.push('Часть карточек не прошла проверку формата.');
    if (result.warnings.includes('STATUS_NOT_FOUND')) notices.push('Часть вакансий больше недоступна.');
    if (result.items.length) {
      const end = Math.min(...result.items.map(i=>Date.parse(i.valid_until)));
      expiry = setTimeout(()=>message('Обновите поиск',errors.SNAPSHOT_GONE),Math.max(0,end-Date.now()));
    }
  }
  $('notice').hidden = !notices.length;
  $('notice').textContent = notices.join(' ');
  $('cards').replaceChildren(...result.items.map(i=>job(i,result.request.market)));
  if (!s.unique) $('cards').append(el('div','panel empty','Совпадений нет. Попробуйте сократить фразу или убрать часть исключений.'));
  $('save').onclick = async () => {
    try {
      const fresh = await api(path);
      if (token !== sequence) return;
      const file = URL.createObjectURL(new Blob([JSON.stringify(fresh,null,2)], {type:'application/json'}));
      const a = el('a');
      a.download = 'vacancies-'+fresh.mode+'-'+fresh.id+'.json';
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
  const sources = [...form.querySelectorAll('[name=source]:checked')].map(b=>b.value);
  if (!sources.length) return validation('Выберите хотя бы один источник.');
  if (!words.include.length) return validation('Добавьте слово или фразу для поиска.');
  if (live && words.include.length > 3) return validation(errors.TOO_MANY_TERMS);
  if (words.include.length > 12 || words.exclude.length > 12) return validation('Не больше 12 фраз в каждом поле.');
  validation();
  const token = ++sequence;
  clearTimeout(expiry);
  const prefix = (live?'live':'demo')+'/runs';
  $('submit').disabled = true;
  message('Ищем вакансии',live?'Получаем данные Himalayas и проверяем статус вакансий…':'Проверяем тестовые публикации…','refresh');
  if (scroll && window.innerWidth <= 760) $('feedback').scrollIntoView();
  try {
    const run = await api(prefix,{market:form.elements.market.value,title_keywords:words.include,
      exclude_keywords:words.exclude,sources,public_read:live});
    const path = prefix+'/'+run.id;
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
form.addEventListener('change', e => {if (['market','source'].includes(e.target.name)) changed();});
form.onsubmit = e => {e.preventDefault();search();};
$('preset').add(new Option('Свои параметры',''));
$('preset').options[0].disabled = true;
for (const [key,label] of Object.entries(presets)) $('preset').add(new Option(label,key));
api('settings').then(data=>{settings=data; mode(false);}).catch(()=>message('Стенд недоступен','Обновите страницу после запуска контейнеров.'));
