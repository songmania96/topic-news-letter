// Loaded only by the personal live reader.
const maxFileMiB = 64;
const stylesheet = document.createElement('link');
stylesheet.rel = 'stylesheet';
stylesheet.href = '/static/paper-chat.css';
document.head.append(stylesheet);

const panel = document.createElement('dialog');
panel.id = 'paper-chat';
panel.setAttribute('aria-labelledby', 'paper-chat-title');
panel.innerHTML = `
  <header class="pc-header">
    <div class="pc-title-row">
      <div><p class="eyebrow">PAPER Q&amp;A</p><h2 id="paper-chat-title" tabindex="-1">논문에 질문하기</h2></div>
      <button type="button" class="icon-btn pc-close" aria-label="질문 패널 닫기">×</button>
    </div>
    <p class="pc-paper"></p><a class="pc-doi" target="_blank" rel="noopener noreferrer"></a>
  </header>
  <div class="pc-settings">
    <label class="pc-model">답변 모델 <select aria-label="답변 모델"></select></label>
    <label class="pc-model pc-effort">추론 강도 <select aria-label="추론 강도"></select></label>
    <label class="pc-context"><input type="checkbox"> 내 연구 맥락 포함</label>
    <button class="secondary-btn pc-docs-open" type="button" aria-controls="pc-docs">논문 파일 관리</button>
  </div>
  <section id="pc-docs" aria-labelledby="pc-docs-title" hidden>
    <button class="secondary-btn pc-docs-back" type="button">← 대화로 돌아가기</button>
    <h3 id="pc-docs-title" tabindex="-1">이 논문의 파일</h3>
    <p>파일은 뉴스 앱을 실행하는 PC에 저장됩니다. 휴대폰에서도 같은 논문을 열면 저장된 파일을 사용할 수 있습니다.</p>
    <p>질문을 보내면 첨부 자료에서 추출한 텍스트가 선택한 Claude 모델(이 PC의 Claude 로그인)에 전달됩니다. ‘내 연구 맥락 포함’은 별도로 선택합니다.</p>
    <div class="pc-doc-group">
      <h4>논문 본문 <small>PDF 한 개</small></h4>
      <ul class="pc-doc-list" data-role="main" aria-label="저장된 논문 본문"></ul>
      <button class="secondary-btn pc-add-main" type="button">본문 PDF 추가</button>
    </div>
    <div class="pc-doc-group">
      <h4>보충자료 <small>PDF · DOCX, 최대 8개</small></h4>
      <ul class="pc-doc-list" data-role="supplement" aria-label="저장된 보충자료"></ul>
      <button class="secondary-btn pc-add-supplement" type="button">보충자료 추가</button>
    </div>
    <input class="pc-doc-picker" type="file" hidden>
    <p class="pc-doc-limit">파일당 최대 ${maxFileMiB} MiB · 한 번에 한 파일씩 추가</p>
    <p class="pc-doc-status" role="status"></p>
    <button class="secondary-btn pc-doc-refresh" type="button">파일 목록 새로고침</button>
  </section>
  <section class="pc-log" tabindex="0" aria-label="이 논문의 대화"></section>
  <form class="pc-form">
    <p class="pc-status" role="status"></p>
    <label for="pc-question">질문</label>
    <textarea id="pc-question" rows="2" maxlength="2000" placeholder="이 논문에서 궁금한 점을 적어 주세요."></textarea>
    <div class="pc-actions">
      <button class="secondary-btn pc-clear-history" type="button">대화 기록 삭제</button>
      <button class="pc-send" type="submit">질문 보내기</button>
    </div>
    <small class="pc-storage-note">최근 대화는 이 브라우저에 저장됩니다.</small>
    <button class="pc-retry secondary-btn" type="button" hidden>모델 목록 다시 불러오기</button>
  </form>`;
document.body.append(panel);
const field = selector => panel.querySelector(selector);
const model = field('.pc-model select');
const effort = field('.pc-effort select');
const context = field('.pc-context input');
const docsView = field('#pc-docs');
const docsOpen = field('.pc-docs-open');
const picker = field('.pc-doc-picker');
const question = field('textarea');
const log = field('.pc-log');
const status = field('.pc-status');
const send = field('.pc-send');
const retry = field('.pc-retry');
const form = field('form');
const narrow = matchMedia('(max-width: 760px)');
const legacyStorageKey = 'research-news.paper-chat.v1';
const legacyClaimKey = legacyStorageKey + '.archive-owner';
let archiveId = null;
let archiveReady = false;
let archiveTask = null;
let archiveError = '';
let storageKey = null;
let sessionPrefix = null;
const maxThreads = 16;
const maxMessages = 16;
let active = null;
let options = null;
let optionsTask = null;
let optionsError = '';
let composing = false;
let picking = null;
const selectedEfforts = new Map();
const documentWrites = new Set();
const historyDeletes = new Set();

async function migrateLegacy(config) {
  if (config.chat_legacy_migration !== true) return;
  const migrate = () => {
    try {
      const owner = localStorage.getItem(legacyClaimKey);
      if (owner && owner !== archiveId) return;
      const migrationKey = storageKey + '.legacy-migrated';
      if (localStorage.getItem(migrationKey)) return;
      if (!owner) localStorage.setItem(legacyClaimKey, archiveId);
      // Mark the attempt before copying. Deleting a migrated conversation must
      // never restore it from the retained v1 backup on a later page load.
      const existing = localStorage.getItem(storageKey);
      const legacy = localStorage.getItem(legacyStorageKey);
      localStorage.setItem(migrationKey, '1');
      if (existing !== null || !legacy) return;
      const items = JSON.parse(legacy);
      if (Array.isArray(items)) localStorage.setItem(storageKey, JSON.stringify(items.slice(-maxThreads)));
    } catch {
      field('.pc-storage-note').textContent = '기존 대화는 원래 저장소에 남아 있습니다. 브라우저 저장소 제한으로 이전하지 못할 수 있습니다.';
    }
  };
  // A first claim requires an origin-wide lock. Never race another archive for
  // unowned legacy data in browsers that cannot provide one.
  if (navigator.locks?.request) {
    try {
      await navigator.locks.request(legacyClaimKey, migrate);
    } catch {
      field('.pc-storage-note').textContent = '기존 대화는 원래 저장소에 보존됩니다. 브라우저 제한으로 자동 이전하지 못했습니다.';
    }
  } else {
    try {
      const owner = localStorage.getItem(legacyClaimKey);
      if (owner === archiveId) migrate();
      else if (!owner && localStorage.getItem(legacyStorageKey)) {
        field('.pc-storage-note').textContent = '기존 대화는 원래 저장소에 보존됩니다. 자동 이전에는 최신 Chrome 또는 Edge가 필요합니다.';
      }
    } catch {
      // The confirmed archive can still use its isolated in-memory threads.
    }
  }
}

async function loadArchive(refresh = false) {
  if (archiveTask) return archiveTask;
  if (archiveReady && !refresh) return true;
  archiveError = '';
  archiveTask = (async () => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch('/api/config', {cache: 'no-store', mode: 'same-origin',
        redirect: 'error', signal: controller.signal});
      const config = await response.json();
      if (!response.ok || typeof config?.archive_id !== 'string' || !/^[a-f0-9]{64}$/.test(config.archive_id)) {
        throw new Error('보관함 정보를 확인하지 못했습니다. 뉴스 앱을 다시 실행한 뒤 재시도해 주세요.');
      }
      if (archiveId && archiveId !== config.archive_id) {
        throw new Error('연결된 보관함이 바뀌었습니다. 페이지를 새로고침한 뒤 다시 열어 주세요.');
      }
      if (!archiveId) {
        archiveId = config.archive_id;
        storageKey = 'research-news.paper-chat.v2.' + archiveId;
        sessionPrefix = storageKey + '.session.';
        await migrateLegacy(config);
      }
      archiveReady = true;
      return true;
    } catch (error) {
      archiveReady = false;
      archiveError = error.name === 'AbortError' || error instanceof TypeError
        ? '보관함에 연결하지 못했습니다. PC의 뉴스 앱과 연결 상태를 확인한 뒤 재시도해 주세요.' : error.message;
      if (active) {
        active.identityReady = false;
        active.thread = null;
        active.files = null;
        active.fileError = true;
        active.fileNotice = archiveError;
        log.replaceChildren();
        question.value = '';
        paintDocuments(active);
      }
      return false;
    } finally {
      clearTimeout(timer);
    }
  })().finally(() => {
    archiveTask = null;
    paintControls();
  });
  paintControls();
  return archiveTask;
}

function clip(text, limit) {
  return text.length <= limit ? text : Array.from(text).slice(0, limit).join('');
}

function readSource(receipt, scopes) {
  if (!scopes.includes(receipt?.scope)
      || typeof receipt.scope_label !== 'string' || !receipt.scope_label.trim()) return null;
  if (receipt.scope.startsWith('attached_')) {
    if (receipt.origin !== 'local' || typeof receipt.filename !== 'string' || !receipt.filename.trim()) return null;
    return {scope: receipt.scope, scope_label: clip(receipt.scope_label, 1500),
      origin: 'local', filename: clip(receipt.filename, 250)};
  }
  try {
    const url = new URL(receipt.url);
    if (url.protocol === 'https:' && !url.username && !url.password) {
      return {scope: receipt.scope, scope_label: clip(receipt.scope_label, 200), url: url.href};
    }
  } catch {
    // Old or invalid browser records have no usable reading scope.
  }
  return null;
}

function readEvidence(receipt) {
  const primary = readSource(receipt, ['full', 'excerpt', 'partial', 'abstract', 'metadata',
    'attached_full', 'attached_partial', 'attached_excerpt']);
  if (primary && Array.isArray(receipt.supplements)) {
    primary.supplements = receipt.supplements.map(item => readSource(item, ['supplement', 'attached_supplement'])).filter(Boolean);
  }
  return primary;
}

function readSaved(strict = false) {
  if (!archiveReady || !storageKey) return [];
  try {
    const data = JSON.parse(localStorage.getItem(storageKey) || '[]');
    return Array.isArray(data) ? data.slice(-maxThreads) : [];
  } catch (error) {
    if (strict) throw error;
    return [];
  }
}

const threads = new Map();
function emptyThread(messages = [], session = null) {
  return {messages, session, unsaved: [], draft: '', pending: '', error: '', controller: null};
}

function threadKey(doi, includeResearch) {
  return JSON.stringify([doi, includeResearch]);
}

function savedMessages(items, key) {
  const saved = items.find(item => item?.key === key);
  const session = chatSession(JSON.parse(key)[0]);
  // Older v2 records have no epoch, including records with an old session token.
  // They remain readable until an explicit new deletion tombstone is published.
  if (saved?.session ? saved.session !== session : session?.startsWith('deleted:')) return [];
  return Array.isArray(saved?.messages) ? saved.messages.filter(
    m => m && ['user', 'assistant'].includes(m.role) && typeof m.content === 'string'
  ).slice(-maxMessages).map(m => ({role: m.role, content: clip(m.content, 24000),
    evidence: readEvidence(m.evidence), ...(typeof m.id === 'string' ? {id: m.id} : {})})) : [];
}

function mergeMessages(saved, added) {
  const ids = new Set(saved.map(message => message.id).filter(Boolean));
  return [...saved, ...added.filter(message => {
    if (message.id && ids.has(message.id)) return false;
    if (message.id) ids.add(message.id);
    return true;
  })].slice(-maxMessages);
}

function refreshThread(key, items = readSaved()) {
  const previous = threads.get(key);
  const session = chatSession(JSON.parse(key)[0]);
  const messages = savedMessages(items, key);
  if (!previous || previous.session !== session) {
    previous?.controller?.abort();
    const thread = emptyThread(messages, session);
    threads.set(key, thread);
    return thread;
  }
  previous.messages = mergeMessages(messages, previous.unsaved);
  return previous;
}

function threadFor(key) {
  if (!archiveReady) return null;
  const thread = threads.get(key) || refreshThread(key);
  threads.delete(key);
  threads.set(key, thread);
  for (const [oldKey, oldThread] of threads) {
    if (threads.size <= maxThreads) break;
    if (oldKey !== key && !oldThread.pending) threads.delete(oldKey);
  }
  return thread;
}

async function historyLock(callback) {
  if (!archiveReady || !storageKey) return false;
  // Without an origin-wide lock, even a fresh read/merge/write can overwrite
  // another tab. Keep new answers in memory instead of risking saved history.
  if (!navigator.locks?.request) return false;
  try {
    return await navigator.locks.request(storageKey, callback);
  } catch {
    return false;
  }
}

async function save(key, thread) {
  return historyLock(() => {
    if (!thread.session || threads.get(key) !== thread || chatSession(JSON.parse(key)[0]) !== thread.session) return false;
    const saved = readSaved(true);
    const messages = mergeMessages(savedMessages(saved, key), thread.unsaved);
    const items = saved.filter(item => item?.key !== key).slice(1 - maxThreads);
    items.push({key, session: thread.session, messages});
    while (items.length) {
      try {
        localStorage.setItem(storageKey, JSON.stringify(items));
        thread.messages = messages;
        thread.unsaved = [];
        return true;
      } catch (error) {
        if (error.name !== 'QuotaExceededError' || items.length === 1) return false;
        items.shift();
      }
    }
  });
}

function chooseThread() {
  if (!active?.identityReady || !archiveReady) return;
  active.key = threadKey(active.fileKey, context.checked);
  active.thread = threadFor(active.key);
  renderMessages();
  question.value = active.thread.draft;
  paintControls();
}

// Deletion rotates this persistent epoch. Requests never create it, so two first
// requests cannot invalidate one another. A missing epoch is the legacy session.
function chatSession(doi) {
  if (!archiveReady || !sessionPrefix) return null;
  try {
    return localStorage.getItem(sessionPrefix + doi) || 'initial';
  } catch {
    return null;
  }
}

function resetThreads(doi, notice) {
  if (!archiveReady) return;
  for (const includeResearch of [false, true]) {
    const key = threadKey(doi, includeResearch);
    const thread = threads.get(key);
    if (!thread) continue;
    thread.controller?.abort();
    threads.set(key, emptyThread([], chatSession(doi)));
  }
  if (active?.fileKey === doi) {
    chooseThread();
    paintControls(notice);
  }
}

async function clearHistory() {
  if (!archiveReady || !active?.identityReady || !active.thread || historyDeletes.has(active.fileKey) || !confirm('이 브라우저에서 이 논문의 대화 기록을 삭제할까요?\n‘내 연구 맥락 포함’을 켠 대화와 끈 대화, 작성 중인 질문이 모두 삭제됩니다.')) return;
  const doi = active.fileKey;
  const keys = [threadKey(doi, false), threadKey(doi, true)];
  let notice = '이 논문의 대화 기록을 삭제했습니다.';
  historyDeletes.add(doi);
  paintControls();
  const removed = await historyLock(() => {
    const saved = readSaved(true);
    const kept = saved.filter(item => !keys.includes(item?.key));
    // Publish the tombstone before removing messages. A delayed completion must
    // fail closed even if the following storage write cannot finish.
    localStorage.setItem(sessionPrefix + doi, 'deleted:' + crypto.getRandomValues(new Uint32Array(4)).join('-'));
    if (kept.length !== saved.length) {
      if (kept.length) localStorage.setItem(storageKey, JSON.stringify(kept));
      else localStorage.removeItem(storageKey);
    }
    return true;
  });
  if (!removed) {
    notice = '이 화면의 대화를 지웠습니다. 브라우저 저장소의 기록은 삭제 여부를 확인할 수 없습니다.';
  }
  historyDeletes.delete(doi);
  resetThreads(doi, notice);
  question.focus({preventScroll: true});
}

window.addEventListener('storage', event => {
  if (!archiveReady || !sessionPrefix || (event.key !== null && event.key !== storageKey && !event.key?.startsWith(sessionPrefix))) return;
  const previous = active?.thread;
  const saved = readSaved();
  for (const key of threads.keys()) refreshThread(key, saved);
  if (!active?.identityReady) return;
  active.thread = threadFor(active.key);
  const deleted = previous && previous !== active.thread;
  if (deleted) question.value = active.thread.draft;
  renderMessages('answer');
  paintControls(deleted ? '다른 탭에서 이 논문의 대화 기록을 삭제했습니다.' : '');
});

function sourceLine(kind, source) {
  const line = document.createElement('span');
  if (source.origin === 'local') {
    line.textContent = kind + ' · 내 파일 ' + source.filename + ' · ' + source.scope_label;
    return line;
  }
  line.append(kind + ' · ' + source.scope_label + ' ');
  const link = document.createElement('a');
  link.href = source.url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = source.scope === 'metadata' ? '논문 DOI 열기' : '출처 열기';
  line.append(link);
  return line;
}

function addMessage(role, content, evidence) {
  const row = document.createElement('div');
  row.className = 'pc-message pc-' + role;
  const label = document.createElement('strong');
  label.textContent = role === 'user' ? '나의 질문' : '답변';
  row.append(label);
  const body = document.createElement('div');
  if (role === 'assistant') {
    const scope = document.createElement('small');
    scope.className = 'pc-evidence';
    if (evidence) {
      scope.append(sourceLine('논문', evidence));
      for (const item of evidence.supplements || []) scope.append(sourceLine('보충자료', item));
    } else {
      scope.textContent = '이 답변에는 자료 확인 범위가 기록되지 않았습니다.';
    }
    row.append(scope);
    body.className = 'md';
    // The archive renderer escapes raw HTML and permits credential-free HTTPS links only.
    body.innerHTML = active.markdown(content);
  } else {
    body.textContent = content;
  }
  row.append(body);
  log.append(row);
}

function renderMessages(scroll = 'bottom') {
  if (!archiveReady || !active?.identityReady || !active.thread) return;
  const {messages, pending} = active.thread;
  const oldTop = log.scrollTop;
  const wasAtBottom = log.scrollHeight - oldTop - log.clientHeight < 32;
  log.replaceChildren();
  if (!messages.length && !pending) {
    const note = document.createElement('p');
    note.className = 'pc-empty';
    note.textContent = context.checked
      ? '이 대화에서는 논문을 내 연구 조건과 연결해 질문할 수 있습니다.'
      : '논문에서 확인한 결과나 실험 방법에 대해 질문해 보세요.';
    log.append(note);
  }
  for (const m of messages) addMessage(m.role, m.content, m.evidence);
  if (pending) addMessage('user', pending);
  if (scroll === 'answer' && !wasAtBottom) log.scrollTop = oldTop;
  else if (scroll === 'answer' && log.lastElementChild) {
    log.scrollTop += log.lastElementChild.getBoundingClientRect().top - log.getBoundingClientRect().top - 12;
  } else log.scrollTop = log.scrollHeight;
}

function paintControls(notice = '') {
  if (!active) return;
  const thread = active.thread || emptyThread();
  const ready = archiveReady && active.identityReady && Boolean(active.thread);
  const message = archiveError || optionsError || thread.error || notice;
  status.textContent = message || (!ready ? '보관함을 확인하고 있습니다…' : thread.pending ? '논문 자료를 확인하고 답변을 작성하고 있습니다…' : optionsTask ? '모델을 불러오고 있습니다…' : '');
  status.classList.toggle('pc-error', Boolean(archiveError || optionsError || thread.error));
  retry.hidden = !archiveError && !optionsError;
  retry.textContent = archiveError ? '보관함 연결 다시 시도' : '모델 목록 다시 불러오기';
  context.disabled = !ready;
  field('.pc-clear-history').disabled = !ready || historyDeletes.has(active.fileKey);
  docsOpen.disabled = !ready;
  model.disabled = !ready || !options?.models.length || Boolean(thread.pending);
  effort.disabled = model.disabled || !effort.options.length;
  question.readOnly = !ready || Boolean(thread.pending);
  send.disabled = effort.disabled || !model.value || !effort.value || documentWrites.has(active.fileKey) || historyDeletes.has(active.fileKey) || !question.value.trim();
  send.textContent = thread.pending ? '답변 작성 중…' : '질문 보내기';
}

async function request(path, init, timeoutMs, controller = new AbortController()) {
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch('/api/paper-chat/' + path, {
      cache: 'no-store', mode: 'same-origin', redirect: 'error', signal: controller.signal, ...init
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(typeof result.error === 'string' ? result.error : '서버가 요청을 처리하지 못했습니다.');
      error.status = response.status;
      throw error;
    }
    return result;
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('응답 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.');
    if (error instanceof TypeError) throw new Error('서버에 연결하지 못했습니다. PC의 뉴스 앱과 연결 상태를 확인해 주세요.');
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

function showEfforts() {
  const current = options?.models.find(item => item.id === model.value);
  const levels = current?.efforts || [];
  const names = options?.effort_labels || {};
  effort.replaceChildren(...levels.map(level => new Option(typeof names[level] === 'string' ? names[level] : level, level)));
  if (!current?.default_effort) {
    const placeholder = new Option('추론 강도 선택', '');
    placeholder.disabled = true;
    effort.prepend(placeholder);
  }
  const previous = selectedEfforts.get(model.value);
  effort.value = levels.includes(previous) ? previous : current?.default_effort || '';
}

async function loadOptions() {
  if (optionsTask) return optionsTask;
  optionsError = '';
  const selected = model.value;
  const view = active;
  optionsTask = loadArchive(true).then(ready => {
    if (!ready) throw new Error(archiveError);
    if (view && active === view && !view.identityReady) {
      view.identityReady = true;
      chooseThread();
    }
    return request('options', {}, 15000);
  }).then(result => {
    if (!Array.isArray(result.models) || !result.chat_token
      || !result.models.every(m => Array.isArray(m.efforts) && (!m.default_effort || m.efforts.includes(m.default_effort))
          && m.efforts.every(level => typeof level === 'string' && level.length))) {
      throw new Error('사용 가능한 모델 목록을 확인하지 못했습니다.');
    }
    options = result;
    const entries = result.models.map(m => new Option(m.label, m.id));
    const preferred = result.models.find(m => m.id === result.default_model && (!result.default_effort || m.efforts.includes(result.default_effort)));
    if (!preferred) {
      const placeholder = new Option('모델 선택', '');
      placeholder.disabled = true;
      entries.unshift(placeholder);
    }
    model.replaceChildren(...entries);
    model.value = result.models.some(m => m.id === selected) ? selected : preferred?.id || '';
    if (!result.models.length) optionsError = '사용 가능한 Claude 답변 모델이 없습니다. PC의 보관함 프로그램을 확인해 주세요.';
    showEfforts();
  }).catch(error => {
    options = null;
    optionsError = error.message;
    model.replaceChildren();
    effort.replaceChildren();
  }).finally(() => {
    optionsTask = null;
    paintControls();
  });
  paintControls();
  return optionsTask;
}

function showFileManager(show) {
  docsView.hidden = !show;
  for (const element of [field('.pc-settings'), log, form]) element.hidden = show;
  panel.classList.toggle('pc-managing', show);
}

function paintDocuments(view) {
  if (view !== active) return;
  const busy = documentWrites.has(view.fileKey);
  const available = Array.isArray(view.files);
  const disabled = !archiveReady || busy || view.reading || !available || !options;
  docsOpen.textContent = '논문 파일 관리' + (available ? ' (' + view.files.length + ')' : '');
  field('.pc-doc-refresh').disabled = busy || view.reading;
  const docStatus = field('.pc-doc-status');
  docStatus.textContent = busy ? '파일 변경 사항을 저장하고 있습니다…' : view.reading ? '파일 목록을 불러오고 있습니다…' : view.fileNotice;
  docStatus.classList.toggle('pc-error', view.fileError && !busy && !view.reading);
  for (const list of docsView.querySelectorAll('.pc-doc-list')) {
    const role = list.dataset.role;
    const files = (view.files || []).filter(item => item.role === role);
    const button = field('.pc-add-' + role);
    button.disabled = disabled || (role === 'supplement' && files.length >= 8);
    if (role === 'main') button.textContent = files.length ? '본문 PDF 교체' : '본문 PDF 추가';
    list.replaceChildren();
    for (const item of files) {
      const row = document.createElement('li');
      const name = document.createElement('span');
      name.textContent = item.filename;
      if (/\.pdf$/i.test(item.filename) && item.pages > 0) {
        const pages = document.createElement('small');
        pages.textContent = item.pages + '페이지';
        if (Number.isInteger(item.text_pages) && item.text_pages < item.pages) {
          pages.textContent += ' · 텍스트 추출 ' + item.text_pages + '페이지';
        }
        name.append(pages);
      }
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'secondary-btn pc-remove';
      remove.textContent = '삭제';
      remove.setAttribute('aria-label', item.filename + ' 삭제');
      remove.disabled = disabled;
      remove.addEventListener('click', () => {
        if (confirm('이 논문에 저장된 파일을 삭제할까요?\n' + item.filename)) {
          changeDocument(view, 'document/remove', JSON.stringify({date: view.date, article_id: view.article.id, id: item.id}), 'application/json');
        }
      });
      row.append(name, remove);
      list.append(row);
    }
    if (available && !files.length) {
      const empty = document.createElement('li');
      empty.textContent = '저장된 파일이 없습니다.';
      list.append(empty);
    }
  }
  paintControls();
}

function acceptDocuments(view, result) {
  if (!Array.isArray(result.documents)) throw new Error('서버에서 파일 목록을 받지 못했습니다.');
  view.files = result.documents;
}

async function loadDocuments(view, notice = '', failed = false) {
  if (view !== active || view.reading || documentWrites.has(view.fileKey)) return;
  view.reading = true;
  view.fileNotice = notice;
  view.fileError = failed;
  paintDocuments(view);
  try {
    if (!await loadArchive(true)) throw new Error(archiveError);
    if (view !== active) return;
    if (!options) await loadOptions();
    if (view !== active) return;
    if (!options) throw new Error(optionsError);
    const query = new URLSearchParams({date: view.date, article_id: view.article.id});
    acceptDocuments(view, await request('documents?' + query, {headers: {'X-Paper-Chat-Token': options.chat_token}}, 15000));
  } catch (error) {
    view.files = null;
    view.fileError = true;
    view.fileNotice = error.message;
    if (error.status === 403) {
      options = null;
      optionsError = error.message;
    }
  } finally {
    view.reading = false;
    paintDocuments(view);
  }
}

async function changeDocument(view, path, body, contentType) {
  if (!archiveReady || view !== active || !options || documentWrites.has(view.fileKey)) return;
  if (!await loadArchive(true) || view !== active || !options || documentWrites.has(view.fileKey)) return;
  documentWrites.add(view.fileKey);
  paintDocuments(view);
  let notice;
  let failed = false;
  try {
    const result = await request(path, {method: 'POST', body,
      headers: {'Content-Type': contentType, 'X-Paper-Chat-Token': options.chat_token}}, 180000);
    acceptDocuments(view, result);
    notice = path === 'document/remove' ? '파일을 삭제했습니다.' : '파일을 저장했습니다.';
  } catch (error) {
    notice = error.message;
    failed = true;
    if (error.status === 403) options = null;
  } finally {
    documentWrites.delete(view.fileKey);
    if (active?.fileKey === view.fileKey) {
      if (active !== view || failed) await loadDocuments(active, notice, failed);
      else {
        view.fileNotice = notice;
        view.fileError = false;
        paintDocuments(view);
      }
    }
  }
}

function pickFile(role) {
  const view = active;
  if (!view?.files || view.reading || documentWrites.has(view.fileKey)) return;
  picking = {view, role, previous: view.files.find(item => item.role === 'main')};
  picker.accept = role === 'main' ? '.pdf' : '.pdf,.docx';
  picker.value = '';
  picker.click();
}

picker.addEventListener('cancel', () => { picking = null; });
picker.addEventListener('change', () => {
  const selected = picking;
  const file = picker.files[0];
  picking = null;
  if (!file || selected?.view !== active || !active) return;
  const {view, role, previous} = selected;
  const allowed = role === 'main' ? /\.pdf$/i : /\.(pdf|docx)$/i;
  if (!allowed.test(file.name) || !file.size || file.size > maxFileMiB * 1024 * 1024) {
    view.fileError = true;
    view.fileNotice = file.size > maxFileMiB * 1024 * 1024
      ? '파일당 최대 ' + maxFileMiB + ' MiB까지 추가할 수 있습니다.'
      : '지원 형식을 확인해 주세요. 빈 파일은 추가할 수 없습니다.';
    paintDocuments(view);
    return;
  }
  const query = new URLSearchParams({date: view.date, article_id: view.article.id, role, filename: file.name});
  if (role === 'main') {
    if (previous && !confirm('기존 본문을 새 PDF로 교체할까요?\n' + previous.filename + ' → ' + file.name)) return;
    query.set('replace_id', previous?.id || '');
  }
  changeDocument(view, 'document?' + query, file, 'application/octet-stream');
});

async function submit(event) {
  event.preventDefault();
  if (!archiveReady || !active?.identityReady || !active.thread || !options) return;
  const view = active;
  if (!await loadArchive(true) || active !== view || !view.thread || !options) return;
  const {thread, key, date, article, fileKey} = active;
  const text = question.value.trim();
  if (!text || text.length > 2000 || thread.pending || !effort.value || documentWrites.has(active.fileKey) || historyDeletes.has(fileKey)) return;
  const payload = {date, article_id: article.id, model: model.value, effort: effort.value, include_research: context.checked, question: text};
  const isCurrent = () => archiveReady && threads.get(key) === thread && chatSession(fileKey) === thread.session;
  const requestId = crypto.getRandomValues(new Uint32Array(4)).join('-');
  thread.controller = new AbortController();
  thread.pending = text;
  thread.error = '';
  thread.draft = '';
  question.value = '';
  renderMessages();
  paintControls();
  let notice = '';
  try {
    await historyLock(() => {
      if (isCurrent()) thread.messages = mergeMessages(savedMessages(readSaved(true), key), thread.unsaved);
    });
    if (!isCurrent()) return;
    payload.history = thread.messages.slice(-8).map(m => ({role: m.role, content: clip(m.content, 8000)}));
    const result = await request('ask', {method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Paper-Chat-Token': options.chat_token},
      body: JSON.stringify(payload)}, 620000, thread.controller);  // the server stops a Claude answer at 600 s
    if (!isCurrent()) return;
    if (typeof result.answer !== 'string' || !result.answer.trim()) throw new Error('서버에서 답변을 받지 못했습니다.');
    thread.unsaved.push({id: requestId + ':user', role: 'user', content: text},
      {id: requestId + ':assistant', role: 'assistant', content: clip(result.answer, 24000), evidence: readEvidence(result.evidence)});
    thread.unsaved = thread.unsaved.slice(-maxMessages);
    thread.messages = mergeMessages(thread.messages, thread.unsaved);
    notice = await save(key, thread) ? '답변이 도착했습니다.' : '답변이 도착했습니다. 브라우저 저장소를 사용할 수 없어 이 화면에만 보관합니다.';
  } catch (error) {
    if (!isCurrent()) return;
    thread.error = error.message;
    thread.draft = text;
    if (error.status === 403) {
      options = null;
      loadOptions();
    }
  } finally {
    thread.controller = null;
    thread.pending = '';
    if (!isCurrent() && archiveReady && threads.get(key) === thread) {
      refreshThread(key);
      if (active?.thread === thread) chooseThread();
    }
    if (active?.thread === thread) {
      question.value = thread.draft;
      renderMessages(thread.error ? 'bottom' : 'answer');
      paintControls(notice);
    }
  }
}

function close(restoreFocus = true) {
  if (!active) return;
  const {opener} = active;
  opener.setAttribute('aria-expanded', 'false');
  active = null;
  picking = null;
  composing = false;
  panel.close();
  document.body.classList.remove('pc-open');
  if (restoreFocus && opener.isConnected) {
    const target = opener.closest('details')?.open ? opener : opener.closest('details')?.querySelector('summary');
    target?.focus({preventScroll: true});
  }
}

function showForViewport() {
  if (narrow.matches) panel.showModal();
  else panel.show();
}

async function open(date, article, opener, markdown) {
  if (active) close(false);
  active = {date, article, opener, markdown, fileKey: article.doi.toLowerCase(),
    identityReady: false, thread: null, files: null, reading: false, fileNotice: '', fileError: false};
  opener.setAttribute('aria-expanded', 'true');
  showFileManager(false);
  context.checked = false;
  log.replaceChildren();
  question.value = '';
  field('.pc-paper').textContent = article.title;
  const doi = field('.pc-doi');
  doi.href = 'https://doi.org/' + article.doi;
  doi.textContent = article.doi;
  document.body.classList.add('pc-open');
  showForViewport();
  paintDocuments(active);
  field('h2').focus({preventScroll: true});
  const view = active;
  if (await loadArchive(true) && active === view) {
    view.identityReady = true;
    chooseThread();
    await loadDocuments(view);
  }
}

form.addEventListener('submit', submit);
field('.pc-clear-history').addEventListener('click', clearHistory);
model.addEventListener('change', () => { showEfforts(); paintControls(); });
effort.addEventListener('change', () => { selectedEfforts.set(model.value, effort.value); paintControls(); });
docsOpen.addEventListener('click', () => {
  showFileManager(true);
  field('#pc-docs-title').focus({preventScroll: true});
  loadDocuments(active);
});
function returnToChat() {
  showFileManager(false);
  docsOpen.focus({preventScroll: true});
}
field('.pc-docs-back').addEventListener('click', returnToChat);
field('.pc-doc-refresh').addEventListener('click', () => loadDocuments(active));
for (const role of ['main', 'supplement']) field('.pc-add-' + role).addEventListener('click', () => pickFile(role));
document.addEventListener('visibilitychange', () => {
  if (active && !docsView.hidden && !picking && !document.hidden) loadDocuments(active);
});
question.addEventListener('input', () => {
  if (!archiveReady || !active?.identityReady || !active.thread) return;
  active.thread.draft = question.value;
  active.thread.error = '';
  paintControls();
});
question.addEventListener('compositionstart', () => { composing = true; });
question.addEventListener('compositionend', () => { composing = false; });
question.addEventListener('keydown', event => {
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !composing && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    form.requestSubmit();
  }
});
context.addEventListener('change', chooseThread);
retry.addEventListener('click', async () => {
  const view = active;
  await loadOptions();
  if (view && view === active && options) loadDocuments(view);
});
field('.pc-close').addEventListener('click', () => close());
panel.addEventListener('cancel', event => {
  event.preventDefault();
  if (!composing) docsView.hidden ? close() : returnToChat();
});
panel.addEventListener('click', event => {
  if (event.target !== panel || !narrow.matches) return;
  const rect = panel.getBoundingClientRect();
  if (event.clientY < rect.top || event.clientY > rect.bottom) close();
});
document.addEventListener('keydown', event => {
  if (!active || narrow.matches || event.key !== 'Escape' || composing || event.isComposing || event.keyCode === 229 || document.querySelector('dialog:modal')) return;
  event.preventDefault();
  docsView.hidden ? close() : returnToChat();
});
window.addEventListener('hashchange', () => close(false));
narrow.addEventListener('change', () => {
  if (!active) return;
  const focused = panel.contains(document.activeElement) ? document.activeElement : field('h2');
  panel.close();
  showForViewport();
  focused.focus({preventScroll: true});
});

export function attach(container, date, articles, markdown) {
  if (active && !active.opener.isConnected) close(false);
  for (const article of articles) {
    const details = document.getElementById('article-' + article.id);
    if (!details || !container.contains(details) || details.querySelector('.pc-open-button')) continue;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'secondary-btn pc-open-button';
    button.textContent = '이 논문에 질문하기';
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-controls', panel.id);
    button.setAttribute('aria-expanded', 'false');
    details.querySelector('.paper-meta').append(button);
    button.addEventListener('click', () => open(date, article, button, markdown));
    details.addEventListener('toggle', () => {
      if (!details.open && active?.opener === button) close();
    });
  }
}
