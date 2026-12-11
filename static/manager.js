/* Shared archive settings; the server authorizes every change. */
(() => {
  'use strict';
  if (window.CO2_EMBEDDED) return;
  const $ = selector => document.querySelector(selector);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const days = ['월','화','수','목','금','토','일'];
  const state = {data:null, models:null, modelInfo:null, modelsTask:null, loading:null, editing:null, setupBriefHashes:new Map(), pending:new Set(), scheduleNotices:new Map(), connectionError:'', claudeError:'', claudeChecked:0, claudeTesting:false, directorySignature:'', switcherSignature:'', directoryError:'', dismissed:false};
  const homeRoute = () => !/^#\/issue\//.test(location.hash);
  const library = id => id === state.data?.current_id ? {...(state.data.libraries || []).find(item => item.id === id), ...state.data.current, id} : [...(state.data?.libraries || []),...(state.data?.trash || [])].find(item => item.id === id);
  const url = value => {try {const parsed = new URL(value, location.href); return ['http:','https:'].includes(parsed.protocol) && !parsed.username && !parsed.password ? parsed.href : '';} catch {return '';}};
  const statusText = value => typeof value === 'string' ? value : value?.message || value?.status || '';
  const textList = value => Array.isArray(value) ? value.join('\n') : String(value || '');
  const enabled = item => item?.schedule?.enabled === true;
  const stopped = item => item?.state === 'stopped';
  const lifecycleBusy = id => state.pending.has('lifecycle:'+id);
  const trashIcon = '<svg aria-hidden="true" width="17" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"/></svg>';
  function flash(message) {const box=$('#toast'); box.textContent=message; box.hidden=false; clearTimeout(flash.timer); flash.timer=setTimeout(() => box.hidden=true,7000);}
  async function request(path, body) {
    const response=await fetch('/api/manager'+path, body === undefined ? {cache:'no-store',credentials:'same-origin'} : {
      method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Manager-Token':state.data?.token || ''},body:JSON.stringify(body)
    });
    let result;
    try {result=await response.json();} catch {throw new Error('서버 응답을 읽지 못했습니다. PC의 보관함 프로그램을 확인하세요.');}
    if (!response.ok || result.ok === false) throw new Error(result.error || '설정을 저장하지 못했습니다.');
    return result;
  }
  function scheduleLabel(schedule) {
    if (!schedule) return '주기 미설정';
    const selected=(schedule.weekdays || []).map(day => days[day]).filter(Boolean).join(' · ');
    const time=[schedule.hour ?? 9,schedule.minute ?? 0].map(value => String(value).padStart(2,'0')).join(':');
    return `${selected || '요일 미선택'} ${time} · ${schedule.timezone || 'Asia/Seoul'}`;
  }
  function generationText(item, full=false) {
    const generation=item?.generation || {};
    const labels={idle:generation.last_success_at?'기존 뉴스 저장 기록 있음':'아직 작성 기록 없음',queued:'조사 대기',running:'조사·작성 중',cancelling:'작성 취소 중',cancelled:'작성 취소됨',already_exists:'오늘 발행 완료',success:'뉴스 저장 완료',failed:'작성 실패',interrupted:'작성 중단 확인 필요',saved_with_warning:'뉴스 저장됨 · 점검 필요'};
    const text=[labels[generation.status] || '작성 상태 미확인', generation.message].filter(Boolean).join(' · ');
    if(full)return text;
    const characters=Array.from(text.replace(/\s+/g,' ').trim());
    return characters.length>120?characters.slice(0,120).join('')+'…':characters.join('');
  }
  function localDate(value) {
    if (!value) return '';
    const parsed=new Date(value);
    if (Number.isNaN(parsed.valueOf())) return String(value);
    return new Intl.DateTimeFormat('ko-KR',{dateStyle:'medium',timeStyle:'short',timeZone:state.data?.current?.schedule?.timezone || 'Asia/Seoul'}).format(parsed);
  }
  function generationBusy(item) {return ['queued','running','cancelling'].includes(item?.generation?.status);}
  function canGenerate(item) {
    return !!item?.configured && (!item.state || item.state==='active') && !generationBusy(item) &&
      !item.lifecycle_pending && !item.lifecycle_error && !item.runtime_starting && !lifecycleBusy(item.id) &&
      item.availability?.can_generate!==false && !state.pending.has('generation:'+item.id);
  }
  function updateGenerationView() {
    const item=library(state.data?.current_id), button=$('#manager-generate'), cancel=$('#manager-cancel-generation');
    if(!item||!button||!cancel)return;
    button.disabled=!canGenerate(item);
    button.textContent=item.availability?.published?'오늘 뉴스 발행 완료':'지금 뉴스 만들기';
    cancel.hidden=!generationBusy(item);
    cancel.disabled=item.generation?.status==='cancelling'||state.pending.has('generation:'+item.id)||!item.generation?.id;
    cancel.textContent=item.generation?.status==='cancelling'?'작성 취소 중…':'작성 취소';
    const note=$('#manager-generation-note');
    if(note)note.textContent=(item.availability?.reason?item.availability.reason+' ':'')+'보관함별 하루 1회 발행 · 예약·수동 합산. 저장 전 취소·실패 시 다시 시도할 수 있습니다.';
  }
  function nextRunLabel(item) {
    if(stopped(item))return '보관함 중지됨';
    if(item?.scheduler_kind==='external')return '외부 예약에서 확인';
    if(!item?.configured)return '주제 설정 후 표시';
    if(!enabled(item))return '예약 꺼짐';
    if(!item.next_run_at)return '다음 시각 확인 필요';
    const date=new Date(item.next_run_at);
    if(Number.isNaN(date.valueOf()))return '다음 시각 확인 필요';
    try {
      const zone=item.schedule?.timezone || 'Asia/Seoul';
      return new Intl.DateTimeFormat('ko-KR',{year:'numeric',month:'numeric',day:'numeric',weekday:'short',hour:'2-digit',minute:'2-digit',hour12:false,timeZone:zone}).format(date)+' · '+zone;
    } catch {return '예약 시간대 확인 필요';}
  }
  function nextRunNote(item) {
    if(!item || stopped(item) || item.scheduler_kind==='external' || !item.configured)return '';
    return `<small>${enabled(item)?'조사 시작 예정 시각 · PC 전원과 인터넷 연결이 필요합니다.':'자동 조사가 꺼져 있습니다. 다시 켜면 이 일정으로 작성합니다.'}</small>`;
  }
  function syncHeaderCadence(item) {
    // The header chip shows the configured time; say so when this library will not run on its own.
    const chip=document.querySelector('.topbar .cadence');
    if(!chip||!item||item.scheduler_kind==='external')return;
    const off=stopped(item)||!item.configured||!enabled(item);
    let mark=chip.querySelector('em.cadence-state');
    if(!mark){mark=document.createElement('em');mark.className='cadence-state';chip.append(mark);}
    mark.textContent=stopped(item)?'중지됨':'꺼짐';
    mark.hidden=!off;
    chip.classList.toggle('cadence-off',off);
    chip.title=off?(stopped(item)?'보관함 중지됨 · 설정된 조사 시작 시각':'자동 조사 꺼짐 · 설정된 조사 시작 시각'):'설정된 조사 시작 시각';
  }
  function claudeView() {
    // The PC's Claude Code: installed and logged in (checked by the server), plus the last real answer test.
    const login=state.modelInfo?.login, test=state.modelInfo?.last_test, testing=state.claudeTesting;
    const unknown='Claude 로그인 상태를 확인하지 못했습니다. ‘Claude 연결 시험’으로 실제 응답을 확인해 보세요.';
    let badge='확인 필요', ready=false, note=unknown, warn=true;
    if(!login) {badge=state.claudeError?'확인 필요':'확인 중…';note=state.claudeError||'이 PC의 Claude Code 설치와 로그인 상태를 확인하고 있습니다.';warn=!!state.claudeError;}
    else if(login.installed===false) {badge='설치 필요';note=login.message||unknown;}
    else if(login.logged_in===false) {badge='로그인 필요';note=login.message||unknown;}
    else {
      ready=login.logged_in===true;
      if(ready)badge='로그인 확인됨';
      if(test) {note=`마지막 연결 시험 ${test.ok?'성공':'실패'} · ${localDate(test.at)} · ${test.message}${test.ok&&test.seconds?` (${Math.round(test.seconds)}초)`:''}`;warn=!test.ok;}
      else if(ready) {note='‘Claude 연결 시험’을 누르면 짧은 응답을 실제로 받아 봅니다. 작성 모델을 정한 보관함은 그 모델로 시험하며 사용량이 조금 듭니다.';warn=false;}
    }
    if(testing) {badge='시험 중…';ready=false;note='Claude에서 짧은 응답을 받아 보는 중입니다. 보통 10~30초 걸립니다.';warn=false;}
    return {badge,ready,note,warn,testing};
  }
  function claudeMarkup() {
    const view=claudeView(), stale=!!state.connectionError;
    return `<span class="manager-claude-state${view.ready&&!stale?' manager-claude-ready':''}"><i aria-hidden="true"></i>Claude 연결 <strong>${esc(stale?'확인 필요':view.badge)}</strong></span><span class="manager-claude-note${view.warn?' manager-claude-warn':''}">${esc(view.note)}</span>`;
  }
  function updateClaudeView() {
    // Outside the runtime section on purpose: it stays visible while the first setup form is open.
    const box=$('#manager-claude'), button=$('#manager-claude-test'), testing=state.claudeTesting;
    if(!box || !button)return;
    box.innerHTML=claudeMarkup();
    button.disabled=testing || !!state.connectionError;
    button.textContent=testing?'연결 시험 중…':'Claude 연결 시험';
  }
  function runtimeMarkup(item) {
    const runtime=item?.runtime || {}, stale=!!state.connectionError;
    const badge=(label,status) => {
      const value=stale?'unknown':status;
      const text={running:'실행 중',stopped:'중지됨',unavailable:'응답 확인 필요',unknown:'확인 필요'}[value] || '확인 필요';
      return `<span class="manager-runtime-item ${value==='running'?'manager-runtime-ready':''}"><i aria-hidden="true"></i>${label} <strong>${text}</strong></span>`;
    };
    const warning=state.scheduleNotices.get(item?.id) || (stale?'서버에 연결할 수 없어 마지막 확인 상태를 표시합니다. PC의 실행 프로그램과 연결을 확인하세요.':'');
    const recovery=state.data?.recovery, recoveryProblem=recovery?.sync_ok===false;
    const recoveryText=recovery?.enabled===true?[
      stale?'자동 복구 · 마지막 확인':'자동 복구',
      recovery.mode==='scheduled_window'?`홈 예약일·시각부터 ${recovery.interval_minutes}분마다 확인 · 복구 성공 후 당일 확인 종료`:'',
      recoveryProblem?'예약 연동 확인 필요':'',
      recoveryProblem?recovery.message:'',
    ].filter(Boolean).join(' · '):'';
    const recoveryMarkup=recoveryText?`<p class="manager-help manager-recovery-status${recoveryProblem?' manager-runtime-warning':''}" role="${recoveryProblem?'alert':'status'}">${esc(recoveryText)}</p>`:'';
    return `<div class="manager-runtime-servers">${badge('PC 서버',runtime.desktop)}${badge('모바일 서버',runtime.mobile)}${badge('예약 관리자',runtime.manager)}</div><div class="manager-next-run"><span>${stale?'다음 예약 · 마지막 확인':'다음 예약'}</span><strong>${esc(nextRunLabel(item))}</strong>${nextRunNote(item)}${recoveryMarkup}</div>${warning?`<p class="manager-runtime-warning" role="status">${esc(warning)}</p>`:''}`;
  }
  function updateRuntimeView() {
    const box=$('#manager-runtime');
    if(!box)return;
    box.hidden=!homeRoute() || !!state.editing;
    box.innerHTML=runtimeMarkup(library(state.data?.current_id));
  }
  function researchBriefMarkup(item) {
    const brief=item?.research_brief;
    if(brief?.error)return `<p class="manager-error" role="alert">${esc(brief.error)} 상세 기준을 확인하기 전에는 설정을 저장할 수 없습니다.</p>`;
    if(!brief || typeof brief.text!=='string')return '<p class="manager-help">상세 기준을 불러오지 못했습니다. 화면을 새로고침한 뒤 확인해 주세요.</p>';
    if(!brief.text.trim())return '<p class="manager-help">아래 설정을 저장하면 이 보관함의 상세 조사 기준이 만들어집니다.</p>';
    return `<section class="manager-research-brief" aria-label="현재 적용 중인 상세 기준"><strong>현재 적용 중인 상세 기준</strong><p class="manager-help">${brief.has_extra_instructions?'아래 연구 맥락 입력란과 별도로 저장된 상세 지침도 적용됩니다. 입력란이 비어 있어도 기존 연구 기준은 유지됩니다.':'저장된 주제와 작성 조건을 바탕으로 조사에 사용하는 기준입니다.'} 설정을 저장하기 전에 확인할 수 있습니다.</p><details><summary>상세 기준 전체 보기</summary><pre>${esc(brief.text)}</pre></details><p class="manager-help">이 내용은 열람용입니다. 문서가 다른 곳에서 수정되면 새 내용을 확인한 뒤 설정을 다시 저장하도록 안내합니다.</p></section>`;
  }
  function effortText(value) {
    return state.modelInfo?.effort_labels?.[value] || value;
  }
  function modelLabel(item) {
    const choice=item?.model_choice || {};
    if(!item?.configured)return '주제 설정 후 선택';
    if(!choice.model)return '작성 모델 미선택';
    if(choice.legacy)return '이전 GPT 모델 · Claude 모델 선택 필요';
    if(!choice.valid)return '사용할 수 없는 모델 · 다시 선택 필요';
    return `${choice.label} · ${choice.effort}`;
  }
  function modelNeedsChoice(item) {
    return !!item?.configured && item.model_choice?.valid===false;
  }
  function modelBlocked(item) {
    if(!item?.configured)return '먼저 ‘토픽·작성 설정’을 완료하면 작성 모델을 고를 수 있습니다.';
    if(item.scheduler_kind==='external')return '기존 외부 예약을 공통 관리자로 이관한 뒤 모델을 변경하세요.';
    if(generationBusy(item))return '뉴스 조사가 대기 중이거나 진행 중이라 모델은 끝난 뒤 바꿀 수 있습니다. 일정은 지금 저장할 수 있습니다.';
    if(state.pending.has('setup:'+item.id))return '주제 설정을 저장하고 있습니다. 저장이 끝난 뒤 모델을 바꿀 수 있습니다.';
    return '';
  }
  function loginLine(element) {
    const login=state.modelInfo?.login, ok=login?.logged_in===true;
    const text=!login?'Claude 로그인 상태를 확인하지 못했습니다.':ok?'이 PC의 Claude Code 로그인 확인됨':(login.message || 'Claude 로그인 상태를 확인하지 못했습니다.');
    element.className='manager-model-login '+(ok?'manager-login-ok':'manager-login-warn');
    element.innerHTML=`<i aria-hidden="true"></i><span>${esc(text)}</span><button type="button" class="manager-quiet" data-login-recheck>로그인 다시 확인</button>`;
  }
  function renderToolbar() {
    const box=$('#manager-toolbar'), data=state.data;
    if (!data?.enabled || !data.can_manage) {box.hidden=true; return;}
    const current=library(data.current_id), busy=state.pending.has('schedule:'+data.current_id)||stopped(current)||lifecycleBusy(data.current_id);
    box.hidden=false;
    syncHeaderCadence(current);
    updateRuntimeView();
    updateGenerationView();
    updateClaudeView();
    // Refresh availability even when focused controls keep their DOM nodes.
    for(const selector of ['#manager-edit-topic','#manager-edit-schedule','#manager-schedule-enabled']) {
      const control=$(selector);if(control)control.disabled=!!busy;
    }
    // A poll must not remove an active control while it is being operated.
    if (box.contains(document.activeElement) && box.childElementCount &&
        (document.activeElement.matches('input,select') || !state.pending.size && document.activeElement.matches('button,a'))) {
      return;
    }
    box.innerHTML=`<div class="manager-tools"><button type="button" class="manager-primary" id="manager-create" ${data.can_create?'':'hidden'}>＋ 새로운 뉴스 만들기</button><button type="button" class="manager-quiet" id="manager-edit-topic" ${busy?'disabled':''}>토픽·작성 설정</button><button type="button" class="manager-quiet" id="manager-generate" disabled>지금 뉴스 만들기</button><button type="button" class="manager-quiet" id="manager-cancel-generation" hidden>작성 취소</button><button type="button" class="manager-quiet" id="manager-claude-test" title="Claude에서 짧은 응답을 실제로 받아 연결을 확인합니다. 작성 모델을 정한 보관함은 그 모델로 시험하며 사용량이 조금 듭니다.">Claude 연결 시험</button></div><p id="manager-generation-note" class="manager-help" role="status"></p><p id="manager-claude" class="manager-claude"></p><div class="manager-cadence"><button type="button" class="manager-schedule-button" id="manager-edit-schedule" ${busy?'disabled':''} aria-label="현재 보관함의 예약 일정과 뉴스 작성 모델 설정"><span>예약 설정 · 일정과 작성 모델</span><strong>${esc(scheduleLabel(current?.schedule))}</strong><small class="${modelNeedsChoice(current)?'manager-model-warning':''}">작성 모델 · ${esc(modelLabel(current))}</small></button><label class="manager-switch"><input type="checkbox" id="manager-schedule-enabled" ${enabled(current)?'checked':''} ${busy?'disabled':''}><span>예약 ${enabled(current)?'켜짐':'꺼짐'}</span></label><small id="manager-schedule-status">${stopped(current)?'보관함 중지됨 · 예약 실행 일시 중지':esc(statusText(current?.schedule_status))}</small></div>`;
    box.insertAdjacentHTML('beforeend','<section id="manager-runtime" class="manager-runtime" aria-label="서버 상태와 다음 예약"></section>');
    updateRuntimeView();
    updateGenerationView();
    updateClaudeView();
    $('#manager-create').addEventListener('click',openCreate);
    $('#manager-edit-topic').addEventListener('click',() => openSetup(data.current_id));
    $('#manager-edit-schedule').addEventListener('click',() => openSchedule(data.current_id));
    $('#manager-generate').addEventListener('click',()=>generate());
    $('#manager-cancel-generation').addEventListener('click',cancelGeneration);
    $('#manager-claude-test').addEventListener('click',testClaude);
    $('#manager-schedule-enabled').addEventListener('change',async event => {
      const input=event.target, old=enabled(current); input.disabled=true;
      try {await saveSchedule(data.current_id,{...current.schedule,enabled:input.checked});}
      catch (error) {input.checked=old; flash(error.message);}
      finally {input.disabled=false; input.blur(); renderToolbar();}
    });
  }
  function switcherTarget(item) {
    // Every library keeps its own address: the PC opens the local one, a phone only an address confirmed for that library.
    if(state.data.can_create)return stopped(item)&&!item.is_primary?'':url(item.desktop_url);
    return item.mobile_enabled===true&&!stopped(item)?mobileAddress(item):'';
  }
  function switcherEntries() {
    const data=state.data, entries=[];
    for(const item of data.libraries || []) {
      const current=item.id===data.current_id, target=current?'':switcherTarget(item);
      // A phone cannot open a library without a mobile address of its own, so that library is left out there.
      if(!current&&!target&&!data.can_create)continue;
      entries.push({id:String(item.id),name:String(item.name || item.topic || '이름 없는 보관함'),topic:String(item.topic || ''),current,target,stopped:stopped(item)});
    }
    return entries;
  }
  function switcherMarkup(entries) {
    const tabs=entries.map(entry => {
      const hint=entry.topic&&entry.topic!==entry.name?` title="${esc(entry.topic)}"`:'';
      if(entry.current)return `<li><span class="manager-switcher-tab manager-switcher-current" aria-current="page"${hint}>${esc(entry.name)}</span></li>`;
      if(entry.target)return `<li><a class="manager-switcher-tab" href="${esc(entry.target)}"${hint}>${esc(entry.name)}</a></li>`;
      return `<li><span class="manager-switcher-tab manager-switcher-off" title="${entry.stopped?'중지된 보관함입니다. 아래 ‘내 뉴스 보관함’에서 다시 시작하면 열 수 있습니다.':'이 보관함의 PC 주소를 확인하지 못했습니다. 아래 ‘내 뉴스 보관함’에서 확인하세요.'}">${esc(entry.name)} <small>${entry.stopped?'중지됨':'주소 확인 필요'}</small></span></li>`;
    }).join('');
    return `<span class="manager-switcher-label" id="manager-switcher-label">내 보관함</span><ul class="manager-switcher-tabs" aria-labelledby="manager-switcher-label">${tabs}</ul><button type="button" class="manager-switcher-manage" id="manager-switcher-manage" title="보관함 주소·모바일 연결·예약·중지는 화면 아래 ‘내 뉴스 보관함’ 표에서 관리합니다.">보관함 관리 ↓</button>`;
  }
  function renderSwitcher() {
    const box=$('#manager-switcher'), data=state.data;
    if(!box)return;
    const entries=data?.enabled&&data.can_manage?switcherEntries():[];
    // One library has nothing to switch to; the table at the bottom still lists it.
    if(entries.length<2 || !entries.some(entry => entry.current)) {box.hidden=true;box.innerHTML='';state.switcherSignature='';return;}
    box.hidden=false;
    const signature=JSON.stringify(entries);
    // A poll must not rebuild the strip under a focused tab.
    if(signature===state.switcherSignature || box.contains(document.activeElement))return;
    state.switcherSignature=signature;
    box.innerHTML=switcherMarkup(entries);
    $('#manager-switcher-manage').addEventListener('click',() => {
      const target=$('#manager-directory');
      // Focus moves with the view, so the strip is free to refresh and the keyboard continues from the table.
      target.focus({preventScroll:true});target.scrollIntoView({block:'start',behavior:'smooth'});
    });
  }
  function archiveAddress(item) {
    const desktop=url(item.desktop_url);
    return desktop?`<small>PC에서 열기</small><a href="${esc(desktop)}">${esc(desktop)}</a>`:'<span>PC 주소 확인 필요</span>';
  }
  function mobileAddressCreated(item) {
    return item.mobile_address_created===undefined?!!item.mobile_enabled:item.mobile_address_created;
  }
  function mobileRequested(item) {
    return item.mobile_requested===undefined?!!item.mobile_enabled:!!item.mobile_requested;
  }
  function mobileAddress(item) {
    const address=url(item.mobile_url);
    return address.startsWith('https://')?address:'';
  }
  function mobileLabel(item) {
    const created=mobileAddressCreated(item), address=mobileAddress(item);
    if(created===null || created && !address)return '? · 주소 확인 필요';
    if(!created)return 'X · 독립 주소 없음';
    const port=new URL(address).port;
    return port?`O · 독립 주소 있음 (:${port})`:'O · 독립 주소 있음 (기본 주소)';
  }
  function mobileCell(item) {
    const created=mobileAddressCreated(item), requested=mobileRequested(item), address=created===true?mobileAddress(item):'';
    const paused=stopped(item), busy=state.pending.has('mobile:'+item.id)||paused||lifecycleBusy(item.id);
    return `<div class="manager-mobile-state ${created===true?'manager-mobile-created':created===null?'manager-mobile-unknown':'manager-mobile-absent'}">${esc(mobileLabel(item))}</div>${address?`<a class="manager-mobile-url" href="${esc(address)}" aria-label="${esc((item.name || item.topic || '보관함')+' 모바일 주소 열기')}">${esc(address)}</a>`:''}<small class="manager-mobile-health">${esc(statusText(item.mobile_status))}</small><label class="manager-mobile-select"><span class="manager-visually-hidden">${esc(item.topic || item.name)} 모바일 연결 설정</span><select data-mobile="${esc(item.id)}" ${busy?'disabled':''}><option value="false" ${requested?'':'selected'}>모바일 연결 끄기</option><option value="true" ${requested?'selected':''}>${requested?'모바일 연결 사용':'주소 만들고 연결'}</option>${requested&&!item.mobile_enabled?'<option value="retry">주소 다시 연결</option>':''}</select></label>`;
  }
  function lifecycleControls(item) {
    if (!state.data?.can_manage) return '';
    const paused=stopped(item), busy=lifecycleBusy(item.id), pending=!!item.lifecycle_pending, failed=!!item.lifecycle_error, name=item.name || item.topic || '이 보관함';
    const filesBlocked=!paused||busy||pending||failed;
    return `<div class="manager-lifecycle-actions">${paused&&failed&&!pending?`<button type="button" class="manager-small-button" data-lifecycle="stop" data-library-id="${esc(item.id)}" aria-label="${esc(name)} 중지 다시 확인" ${busy?'disabled':''}>중지 다시 확인</button>`:''}<button type="button" class="manager-small-button" data-lifecycle="${paused?'resume':'stop'}" data-library-id="${esc(item.id)}" aria-label="${esc(name)} ${paused?'다시 시작':'중지'}" ${busy||pending?'disabled':''}>${paused?'다시 시작':'중지'}</button>${item.can_lifecycle?`<button type="button" class="manager-small-button" data-lifecycle="move" data-library-id="${esc(item.id)}" aria-label="${esc(name)} 폴더 이동" ${filesBlocked?'disabled':''}>폴더 이동</button><button type="button" class="manager-trash-button" data-lifecycle="trash" data-library-id="${esc(item.id)}" aria-label="${esc(name)} 휴지통으로 이동" title="${pending||failed?'중지·파일 작업 확인이 필요합니다.':paused?'휴지통으로 이동':'먼저 보관함을 중지하세요'}" ${filesBlocked?'disabled':''}>${trashIcon}</button>`:''}</div><small class="manager-lifecycle-status ${paused?'manager-stopped':''}" role="status">${busy?'상태 변경 중…':pending?'이전 파일 작업 확인 필요':failed?'중지 완료 확인 필요':paused?'중지됨 · 다시 시작하면 예약·연결 재개':'사용 중'}</small>${item.is_primary?'<small>공통 관리자 폴더 · 이동·휴지통 제외</small>':item.can_lifecycle&&!paused?'<small>폴더 이동·휴지통은 먼저 중지하세요.</small>':''}${item.lifecycle_error?`<small class="manager-failed">${esc(item.lifecycle_error)}</small>`:''}`;
  }
  function directoryRow(item) {
    const paused=stopped(item), busy=lifecycleBusy(item.id);
    return `<tr${item.id===state.data.current_id?' class="manager-current-row"':''}><td data-label="뉴스 토픽"><button type="button" class="manager-topic-button" data-edit-topic="${esc(item.id)}" ${paused||busy?'disabled':''}>${esc(item.topic || item.name || '토픽 미설정')}</button>${item.id===state.data.current_id?'<span class="manager-current">현재</span>':''}<small>${esc(item.name || '')}</small><small class="manager-generation ${['failed','interrupted'].includes(item.generation?.status)?'manager-failed':''}" title="${esc(generationText(item,true))}">${esc(generationText(item))}</small>${item.generation?.last_success_at?`<small>마지막 저장: ${esc(localDate(item.generation.last_success_at))}</small>`:''}${lifecycleControls(item)}</td><td class="manager-address" data-label="보관함 주소">${archiveAddress(item)}${paused?`<small>${item.is_primary?'공통 PC 관리 화면은 계속 이용할 수 있습니다.':'다시 시작 후 보관함을 열 수 있습니다.'}</small>`:''}</td><td class="manager-mobile-cell" data-label="모바일 독립 연동 여부">${mobileCell(item)}</td><td data-label="예약 설정"><button type="button" class="manager-row-schedule" data-schedule="${esc(item.id)}" ${paused||busy?'disabled':''} aria-label="${esc((item.topic || item.name || '보관함')+' 예약 일정과 작성 모델 설정')}">${esc(scheduleLabel(item.schedule))}</button><small class="${modelNeedsChoice(item)?'manager-failed':''}">작성 모델 · ${esc(modelLabel(item))}</small><small>${paused?'중지됨 · 예약 실행 일시 중지':`${enabled(item)?'예약 켜짐':'예약 꺼짐'}${statusText(item.schedule_status)?' · '+esc(statusText(item.schedule_status)):''}`}</small>${state.scheduleNotices.has(item.id)?`<small class="manager-failed" role="status">${esc(state.scheduleNotices.get(item.id))}</small>`:''}</td></tr>`;
  }
  function renderDirectory() {
    const box=$('#manager-directory'), data=state.data;
    if (!data?.enabled || !data.can_manage) {box.hidden=true; return;}
    box.hidden=false;
    const signature=JSON.stringify([data.libraries,data.trash,data.current_id,data.can_lifecycle,Array.from(state.pending),Array.from(state.scheduleNotices),state.directoryError]);
    if (signature === state.directorySignature || box.contains(document.activeElement) && (document.activeElement.matches('input,select') || !state.pending.size && document.activeElement.matches('button,a'))) return;
    state.directorySignature=signature;
    box.innerHTML=`<div class="manager-directory-heading"><div><p class="eyebrow">MY NEWS LIBRARIES</p><h2 id="manager-directory-title">내 뉴스 보관함</h2></div><span>${(data.libraries || []).length}개의 독립 보관함</span></div><p class="manager-help">토픽과 예약 일정을 눌러 주제·일정·작성 모델을 수정할 수 있습니다.${data.can_create?'':' 새 보관 폴더는 PC에서 만들 수 있습니다.'}</p><p class="manager-help">모바일 독립 연동은 각 보관함 전용 모바일 주소의 생성 여부입니다. O는 주소 있음, X는 주소 없음이며 휴대폰의 접속 여부와는 다릅니다. 표시된 전체 주소를 휴대폰에서 여세요.</p><p class="manager-help manager-table-hint">각 카드에서 주소와 연결 상태, 예약 일정과 작성 모델을 확인할 수 있습니다.</p><div class="manager-table-scroll" tabindex="0" role="region" aria-label="전체 뉴스 보관함 목록"><table class="manager-table"><thead><tr><th scope="col">뉴스 토픽</th><th scope="col">보관함 주소</th><th scope="col">모바일 독립 연동 여부</th><th scope="col">예약 설정</th></tr></thead><tbody>${(data.libraries || []).map(directoryRow).join('')}</tbody></table></div><div class="manager-directory-footer"><p class="manager-help manager-directory-note">보관함마다 뉴스·토픽·주기를 따로 저장합니다. 중지는 예약과 연결을 멈추며 저장된 뉴스는 보존합니다. 공통 관리자 폴더는 다른 보관함을 관리하므로 이동하거나 휴지통에 넣을 수 없습니다.${data.can_lifecycle?'':' 폴더 이동과 휴지통 관리는 PC에서 이용하세요.'}</p>${data.can_lifecycle?`<button type="button" id="manager-open-trash" class="manager-small-button manager-trash-open">${trashIcon}<span>휴지통 (${(data.trash || []).length})</span></button>`:''}</div><p id="manager-directory-error" class="manager-error" role="alert" ${state.directoryError?'':'hidden'}>${esc(state.directoryError)}</p>`;
    box.querySelectorAll('[data-edit-topic]').forEach(button => button.addEventListener('click',() => openSetup(button.dataset.editTopic)));
    box.querySelectorAll('[data-schedule]').forEach(button => button.addEventListener('click',() => openSchedule(button.dataset.schedule)));
    box.querySelectorAll('[data-lifecycle]').forEach(button => button.addEventListener('click',() => openLifecycle(button.dataset.libraryId,button.dataset.lifecycle)));
    box.querySelector('#manager-open-trash')?.addEventListener('click',openTrash);
    box.querySelectorAll('[data-mobile]').forEach(select => select.addEventListener('change',() => saveMobile(select)));
  }
  async function refresh(force=false) {
    if (state.loading) {if(!force)return state.loading;await state.loading;}
    state.loading=(async () => {
      state.data=await request('');
      state.connectionError='';
      state.scheduleNotices.clear();
      if(state.directoryError.startsWith('보관함 관리 연결 실패:'))state.directoryError='';
      if (!state.data.enabled || !state.data.can_manage) {state.editing=null;$('#manager-setup').hidden=true;$('#main').hidden=false;}
      if (Array.isArray(state.data.models) && state.data.models.length) state.models=state.data.models;
      renderSwitcher(); renderToolbar(); renderDirectory(); syncRoute();
    })();
    try {await state.loading;}
    catch(error) {state.connectionError=error.message;updateRuntimeView();updateClaudeView();throw error;}
    finally {state.loading=null;}
  }
  async function poll() {
    if (document.hidden) return;
    checkClaude();
    try {await refresh();} catch (error) {
      const box=$('#manager-directory-error');
      if (box) {state.directoryError='보관함 관리 연결 실패: '+error.message;box.textContent=state.directoryError;box.hidden=false;}
    }
  }
  function closeSetup() {
    state.editing=null; state.dismissed=true; $('#manager-setup').hidden=true; $('#main').hidden=false;
    updateRuntimeView();
    if (location.hash === '#/settings') location.hash='#/';
  }
  function syncRoute() {
    if (!state.data?.enabled || !state.data.can_manage) return;
    updateRuntimeView();
    if(stopped(library(state.data.current_id))) {if(state.editing===state.data.current_id)closeSetup();return;}
    if (!homeRoute()) {$('#manager-setup').hidden=true;$('#main').hidden=false;return;}
    if (state.editing) {$('#manager-setup').hidden=false;$('#main').hidden=true;return;}
    if (location.hash === '#/settings' || (!state.data.current?.configured && !state.dismissed)) openSetup(state.data.current_id);
  }
  async function models(force=false, fresh=force) {
    // force asks the server again; fresh also makes the server re-run its own login check instead of its 5-minute cache.
    if (state.models && !force) return state.models;
    if (!state.modelsTask) state.modelsTask=request('/models'+(fresh?'?fresh=1':'')).then(result => {
      const list=Array.isArray(result)?result:result.models;
      if (!Array.isArray(list) || !list.length) throw new Error('Claude 모델 목록을 확인하지 못했습니다. 관리 프로그램 연결을 확인한 뒤 다시 불러오세요.');
      state.models=list;state.modelInfo=Array.isArray(result)?null:result;state.claudeError='';state.claudeChecked=Date.now();
      updateClaudeView();
      return list;
    }).finally(() => state.modelsTask=null);
    return state.modelsTask;
  }
  async function checkClaude(force=false) {
    // The top "Claude 연결" badge: shown without opening the schedule dialog, re-read when it is ten minutes old.
    if(!state.data?.enabled || !state.data.can_manage)return;
    if(!force && state.claudeChecked && Date.now()-state.claudeChecked<600000)return;
    state.claudeChecked=Date.now();
    try {await models(true,false);}
    catch(error) {
      // Try again after about a minute instead of waiting the full ten.
      state.claudeError='Claude 연결 상태를 확인하지 못했습니다. '+error.message;state.claudeChecked=Date.now()-540000;updateClaudeView();
    }
  }
  async function testClaude() {
    const id=state.data?.current_id;
    if(!id || state.claudeTesting)return;
    state.claudeTesting=true;updateClaudeView();
    try {
      const result=await request('/claude-test',{id});
      const previous=state.modelInfo || {};
      state.modelInfo={...previous,login:result.login || previous.login,last_test:result.test && result.test.kind!=='busy'?result.test:previous.last_test};
      state.claudeError='';state.claudeChecked=Date.now();
      flash(result.message || 'Claude 연결 시험을 마쳤습니다.');
    } catch(error) {flash('Claude 연결 시험을 마치지 못했습니다. '+error.message);}
    finally {
      state.claudeTesting=false;updateClaudeView();
      if(!document.activeElement || document.activeElement===document.body)$('#manager-claude-test')?.focus({preventScroll:true});
    }
  }
  function populateEfforts(preferred) {
    const model=$('#manager-model'), effort=$('#manager-effort');
    const entry=state.models?.find(item => item.id === model.value);
    const options=entry?.efforts || [];
    effort.innerHTML='<option value="" disabled selected>추론 수준을 선택하세요</option>'+options.map(value => `<option value="${esc(value)}">${esc(effortText(value))}</option>`).join('');
    effort.value='';
    if (options.includes(preferred)) effort.value=preferred;
    effort.disabled=!options.length;
    updateModelValidity();
  }
  function updateModelValidity() {
    const entry=state.models?.find(item => item.id === $('#manager-model').value);
    const item=library(state.editing), unreadable=item && !item.research_brief?.sha256;
    $('#manager-save-setup').disabled=!!unreadable || !entry?.efforts?.includes($('#manager-effort').value);
  }
  async function loadModelOptions(form, editingId) {
    const message=$('#manager-model-message');
    try {
      const list=await models();
      if (state.editing !== editingId || !$('#manager-model')) return;
      const selected=form.model || '';
      $('#manager-model').innerHTML='<option value="" disabled selected>작성 모델을 선택하세요</option>'+list.map(item => `<option value="${esc(item.id)}">${esc(item.name || item.id)}</option>`).join('');
      $('#manager-model').value='';
      if (list.some(item => item.id === selected)) $('#manager-model').value=selected;
      else if (selected) {
        $('#manager-model').insertAdjacentHTML('afterbegin',`<option value="" selected disabled>${/^(gpt-|o\d)/i.test(selected)?'이전 GPT 모델':'사용할 수 없는 모델'}: ${esc(selected)}</option>`);
      }
      $('#manager-model').disabled=false;
      message.textContent=!selected?'이 보관함에서 사용할 모델과 추론 수준을 직접 선택하세요.':list.some(item => item.id === selected)?'이 PC의 Claude Code 로그인으로 실행할 Claude 모델과 추론 수준입니다.':'저장된 모델은 이제 사용할 수 없습니다. Claude 모델과 추론 수준을 직접 선택하세요.';
      populateEfforts(form.effort);
    } catch (error) {
      if (state.editing !== editingId || !message.isConnected) return;
      message.textContent=error.message;
      $('#manager-model-retry').hidden=false;
    }
  }
  function updateKind() {
    const research=$('#manager-kind-research').checked;
    $('#manager-sources-label').textContent=research?'우선 조사할 저널명':'우선 조사할 매체·공식 출처의 URL';
    $('#manager-sources').placeholder=research?'예: Nature Energy\nJoule':'https://로 시작하는 매체·기관 주소를 한 줄에 하나씩 입력하세요.';
    $('#manager-sources-help').textContent=research?'정확한 저널명을 하나 이상, 한 줄에 하나씩 입력하세요. 출판사 URL 대신 저널명을 사용합니다.':'https://로 시작하는 출처 주소를 하나 이상, 한 줄에 하나씩 입력하세요.';
    $('#manager-context-label').textContent=research?'연구 맥락 (선택)':'읽는 목적과 배경 (선택)';
    $('#manager-expansion-field').hidden=!research;
  }
  function openSetup(id) {
    const item=library(id);
    if (!item) return;
    if(stopped(item)||lifecycleBusy(id)||state.pending.has('schedule:'+id)) {flash('진행 중인 변경을 마치고 보관함을 시작한 뒤 설정을 수정하세요.');return;}
    if (!item.form && id !== state.data.current_id) {
      const destination=url(state.data.can_create?item.desktop_url:item.mobile_url);
      if (destination) location.assign(destination.split('#')[0]+'#/settings');
      else flash('이 보관함의 설정을 불러올 수 없습니다. PC에서 해당 보관함을 열어 주세요.');
      return;
    }
    if (state.editing === id) {$('#manager-setup').hidden=false;$('#main').hidden=true;return;}
    state.editing=id;state.dismissed=false;
    state.setupBriefHashes.set(id,item.research_brief?.sha256);
    updateRuntimeView();
    const form=item.form || {}, box=$('#manager-setup');
    if (!homeRoute()) location.hash='#/';
    box.hidden=false;$('#main').hidden=true;
    const expansion=typeof form.expansion === 'object'?form.expansion.enabled:form.expansion;
    box.innerHTML=`<div class="manager-setup-head"><div><p class="eyebrow">YOUR NEWS, YOUR TOPIC</p><h1>${item.configured?'뉴스 보관함 설정':'어떤 뉴스를 모을까요?'}</h1><p>관심 주제와 읽는 목적을 정하면, 이 보관함에 맞는 뉴스를 조사해 저장합니다.</p></div><button type="button" id="manager-close-setup" class="manager-quiet">목록으로</button></div><form id="manager-setup-form" class="manager-form"><div class="manager-fields"><label class="manager-field"><span>보관함 이름</span><input name="name" required maxlength="80" value="${esc(form.name || item.name || '')}" placeholder="예: 배터리 연구 뉴스"></label><label class="manager-field"><span>뉴스 토픽</span><input name="topic" required maxlength="4000" value="${esc(form.topic || item.topic || '')}" placeholder="예: 전고체 배터리의 계면 안정성"></label></div><fieldset class="manager-kind"><legend>어떤 자료를 읽을까요?</legend><label><input id="manager-kind-research" type="radio" name="kind" value="research" ${form.kind==='general'?'':'checked'}><span><strong>학술 연구 뉴스</strong><small>논문·저널을 중심으로 발견과 연구 의미를 읽습니다.</small></span></label><label><input type="radio" name="kind" value="general" ${form.kind==='general'?'checked':''}><span><strong>일반 뉴스</strong><small>언론·공식 발표를 중심으로 사건과 맥락을 읽습니다.</small></span></label></fieldset><label class="manager-field"><span id="manager-sources-label">우선 조사할 저널 또는 출판사 URL</span><textarea id="manager-sources" name="sources" rows="4" required>${esc(textList(form.sources))}</textarea><small id="manager-sources-help">우선 조사할 출처를 하나 이상, 한 줄에 하나씩 입력하세요.</small></label><div class="manager-fields"><label class="manager-field"><span>포함할 세부 주제</span><textarea name="include" rows="3" placeholder="꼭 살펴볼 질문이나 키워드">${esc(textList(form.include))}</textarea></label><label class="manager-field"><span>제외할 주제</span><textarea name="exclude" rows="3" placeholder="다루지 않을 내용이나 범위">${esc(textList(form.exclude))}</textarea></label></div><label class="manager-field"><span id="manager-context-label">연구 맥락 (선택)</span><textarea name="context" rows="4" placeholder="현재 하는 일, 알고 싶은 문제, 배경 지식 등을 적어 주세요.">${esc(form.context || '')}</textarea></label><label id="manager-expansion-field" class="manager-check"><input name="expansion" type="checkbox" ${expansion?'checked':''}><span>우선 저널에 적합한 자료가 부족하면 최근 3년·공식 JIF 10 이상 저널까지 확장</span></label><div class="manager-fields"><label class="manager-field"><span>기사 언어</span><select name="language">${[['ko','한국어'],['en','English'],['ja','日本語'],['zh','中文']].map(([value,label]) => `<option value="${value}" ${(form.language || 'ko')===value?'selected':''}>${label}</option>`).join('')}</select></label><label class="manager-field"><span>목표 읽기 시간 (분)</span><input name="minutes" type="number" min="3" max="30" step="1" required value="${esc(form.minutes || 10)}"></label></div><div class="manager-fields"><label class="manager-field"><span>작성 모델 (Claude)</span><select id="manager-model" name="model" required disabled><option>사용 가능한 모델 확인 중…</option></select></label><label class="manager-field"><span>추론 수준</span><select id="manager-effort" name="effort" required disabled><option>모델 확인 중…</option></select></label></div><p id="manager-model-message" class="manager-help">사용할 수 있는 Claude 모델을 확인합니다.</p><p class="manager-help">이 모델은 뉴스 조사·작성·그림 검토에만 적용되며, 나중에 상단 ‘예약 설정’에서도 바꿀 수 있습니다. 논문 질문의 모델과 추론 수준은 질문창에서 따로 선택합니다.</p><button type="button" id="manager-model-retry" class="manager-quiet" hidden>모델 다시 불러오기</button><div class="manager-submit-area"><label class="manager-check"><input type="checkbox" name="generate" ${item.availability?.published || generationBusy(item) || (item.configured && item.availability?.can_generate===false)?'disabled':''}><span>${item.configured?'저장한 설정으로 지금 뉴스 만들기':'설정 후 첫 뉴스 조사·작성 시작'}</span></label><p class="manager-help">뉴스 생성은 선택 사항입니다. 선택하면 설정 저장 후 실행 확인창이 열립니다. 예약·수동을 합쳐 하루 한 번 발행하며, 저장 전에 취소할 수 있습니다.</p><p id="manager-setup-error" class="manager-error" role="alert" hidden></p><button type="submit" id="manager-save-setup" class="manager-primary" disabled>주제에 맞는 뉴스보관함 설정 완료</button></div></form>`;
    $('#manager-close-setup').addEventListener('click',closeSetup);
    $('#manager-setup-form').insertAdjacentHTML('afterbegin',researchBriefMarkup(item));
    $('#manager-setup-form').addEventListener('submit',saveSetup);
    box.querySelectorAll('[name="kind"]').forEach(radio => radio.addEventListener('change',updateKind));
    $('#manager-model').addEventListener('change',() => {populateEfforts('');$('#manager-model-message').textContent='이 PC의 Claude Code 로그인으로 실행할 Claude 모델과 추론 수준입니다.';});
    $('#manager-effort').addEventListener('change',updateModelValidity);
    $('#manager-model-retry').addEventListener('click',() => {$('#manager-model-retry').hidden=true;loadModelOptions(form,id);});
    updateKind();loadModelOptions(form,id);box.focus({preventScroll:true});box.scrollIntoView({block:'start',behavior:'smooth'});
  }
  async function saveSetup(event) {
    event.preventDefault();
    const form=event.currentTarget, data=new FormData(form), id=state.editing, button=$('#manager-save-setup'), errorBox=$('#manager-setup-error');
    if (!form.reportValidity() || state.pending.has('setup:'+id)) return;
    if(!state.setupBriefHashes.get(id)) {errorBox.textContent='상세 기준을 확인하지 못해 저장하지 않았습니다. 화면을 새로고침하고 설정을 다시 열어 주세요.';errorBox.hidden=false;return;}
    const payload={name:data.get('name').trim(),topic:data.get('topic').trim(),kind:data.get('kind'),sources:data.get('sources').split(/\r?\n/).map(value => value.trim()).filter(Boolean),include:data.get('include').trim(),exclude:data.get('exclude').trim(),context:data.get('context').trim(),language:data.get('language'),minutes:Number(data.get('minutes')),expansion:data.get('kind')==='research' && data.has('expansion'),model:data.get('model'),effort:data.get('effort')};
    if(payload.kind==='research' && payload.sources.some(source=>/^https?:\/\//i.test(source))){errorBox.textContent='학술 연구 출처에는 출판사 URL 대신 정확한 저널명을 입력하세요.';errorBox.hidden=false;errorBox.scrollIntoView({block:'nearest'});return;}
    state.pending.add('setup:'+id);button.disabled=true;button.textContent='설정 저장 중…';errorBox.hidden=true;
    try {
      const result=await request('/setup',{id,form:payload,generate:false,brief_sha256:state.setupBriefHashes.get(id)});
      closeSetup();
      try {await refresh(true);} catch(error) {
        flash('설정은 저장했습니다. 최신 목록을 읽지 못해 뉴스 생성을 시작하지 않았습니다. 화면을 새로고침해 주세요.');
        return;
      }
      window.dispatchEvent(new CustomEvent('news-refresh'));
      flash(result.message || '뉴스 보관함 설정을 저장했습니다.');
      if(data.has('generate'))generate(id);
    } catch (error) {errorBox.textContent=error.message;errorBox.hidden=false;errorBox.scrollIntoView({block:'nearest'});}
    finally {state.pending.delete('setup:'+id);button.disabled=false;button.textContent='주제에 맞는 뉴스보관함 설정 완료';}
  }
  function dialog(id, title, content) {
    document.getElementById(id)?.remove();
    const opener=document.activeElement;
    const element=document.createElement('dialog');element.id=id;element.className='manager-dialog';element.setAttribute('aria-labelledby',id+'-title');
    element.innerHTML=`<div class="dialog-head"><h2 id="${id}-title">${esc(title)}</h2><button type="button" class="icon-btn" data-close-dialog aria-label="닫기">×</button></div><p class="manager-help manager-dialog-busy" data-dialog-busy role="status" hidden>변경 사항을 적용하고 있습니다. 완료될 때까지 기다려 주세요.</p>${content}`;
    document.body.append(element);element.querySelector('[data-close-dialog]').addEventListener('click',() => element.close());
    element.addEventListener('close',() => {element.remove();if(opener?.isConnected)opener.focus();});
    element.addEventListener('cancel',event=>{if(element.dataset.busy==='true')event.preventDefault();});
    element.showModal();return element;
  }
  function inventoryMarkup(inventory={}) {
    const count=value=>Number.isSafeInteger(value)&&value>=0?value.toLocaleString('ko-KR'):'확인 필요';
    const bytes=Number(inventory.bytes), size=Number.isFinite(bytes)&&bytes>=0?(bytes<1024?`${bytes} B`:bytes<1024*1024?`${(bytes/1024).toLocaleString('ko-KR',{maximumFractionDigits:1})} KB`:`${(bytes/1024/1024).toLocaleString('ko-KR',{maximumFractionDigits:1})} MB`):'확인 필요';
    return `<div class="manager-inventory"><span>뉴스 <strong>${count(inventory.issue_count)}호</strong></span><span>기사 <strong>${count(inventory.article_count)}개</strong></span><span>첨부 <strong>${count(inventory.attachment_count)}개</strong></span><span>전체 <strong>${count(inventory.file_count)}개 파일 · ${size}</strong></span></div>`;
  }
  function previewMarkup(preview,action,item) {
    const typed=['trash','purge'].includes(action), name=preview.name || item.name || item.topic || '', labels={move:'이 위치로 이동',trash:'휴지통으로 이동',restore:'보관함 복원',purge:'영구 삭제'};
    const explanation={move:'뉴스·첨부·설정이 아래 새 위치로 함께 이동합니다. 이동 후에는 중지 상태를 유지하며, 다시 시작하면 기존 주소를 이용할 수 있습니다.',trash:'뉴스·첨부·설정을 휴지통으로 옮깁니다. 휴지통에서 복원하거나 별도로 영구 삭제할 수 있습니다.',restore:'휴지통에 있는 뉴스·첨부·설정을 원래 위치로 복원합니다. 복원 후 다시 시작하면 예약과 연결이 재개됩니다.',purge:'영구 삭제하면 아래 보관함의 뉴스·첨부·설정이 모두 삭제됩니다. 이 작업은 취소하거나 휴지통에서 복원할 수 없습니다.'};
    return `<p class="${action==='purge'?'manager-delete-warning':'manager-help'}">${explanation[action]}</p><h3 class="manager-preview-name">${esc(name)}</h3>${inventoryMarkup(preview.inventory)}<dl class="manager-paths"><dt>현재 위치</dt><dd>${esc(preview.source_root || item.root)}</dd>${preview.target_root?`<dt>${action==='restore'?'복원 위치':action==='trash'?'휴지통 위치':'이동 위치'}</dt><dd>${esc(preview.target_root)}</dd>`:''}</dl><form id="manager-lifecycle-form" class="manager-form">${typed?`<label class="manager-field"><span>확인을 위해 보관함 이름을 그대로 입력하세요.</span><strong class="manager-confirm-name">${esc(name)}</strong><input id="manager-confirm-name" name="typed_name" required autocomplete="off" spellcheck="false" aria-describedby="manager-confirm-help"><small id="manager-confirm-help">위 이름과 정확히 같아야 ${action==='purge'?'영구 삭제':'휴지통 이동'}할 수 있습니다.</small></label>`:''}<p class="manager-help">표시된 파일과 경로를 확인하세요. 파일이 변경되거나 확인 시간이 만료되면 다시 확인해야 합니다.</p><p id="manager-lifecycle-error" class="manager-error" role="alert" hidden></p><div class="manager-dialog-actions"><button type="button" class="secondary-btn" data-cancel-lifecycle>취소</button><button type="submit" class="${action==='purge'?'manager-danger':'manager-primary'}" ${typed?'disabled':''}>${labels[action]}</button></div></form>`;
  }
  function setLifecycleError(box,message) {
    const error=box.querySelector('#manager-lifecycle-error');
    error.textContent=message;error.hidden=false;
  }
  async function commitLifecycle(box,id,action,body={}) {
    if(lifecycleBusy(id))return;
    state.pending.add('lifecycle:'+id);renderDirectory();
    box.dataset ||= {};box.dataset.busy='true';box.setAttribute?.('aria-busy','true');
    box.querySelector('[data-dialog-busy]').hidden=false;
    box.querySelectorAll('button,input').forEach(control=>control.disabled=true);
    box.querySelector('#manager-lifecycle-error').hidden=true;
    try {
      const result=await request('/'+action,{id,...body});
      box.close();
      if(action==='stop'&&state.editing===id)closeSetup();
      const destination=id===state.data.current_id?url(result.url):'';
      if(destination) {location.assign(destination);return;}
      try {await refresh(true);window.dispatchEvent(new CustomEvent('news-refresh'));}
      catch(error) {state.directoryError='변경은 완료했지만 목록을 새로 읽지 못했습니다. 화면을 새로고침하세요. '+error.message;}
      flash(result.message || ({stop:'보관함을 중지했습니다.',resume:'보관함을 다시 시작했습니다.',move:'보관함 폴더를 이동했습니다.',trash:'보관함을 휴지통으로 옮겼습니다.',restore:'보관함을 복원했습니다. 다시 시작하면 예약과 연결이 재개됩니다.',purge:'보관함을 영구 삭제했습니다.'}[action]));
      if(['restore','purge'].includes(action))openTrash();
    } catch(error) {
      setLifecycleError(box,error.message);
      if(['stop','resume'].includes(action)) {
        try {await refresh(true);} catch {state.directorySignature='';}
      }
    }
    finally {
      state.pending.delete('lifecycle:'+id);renderDirectory();
      box.dataset.busy='false';box.setAttribute?.('aria-busy','false');
      box.querySelector('[data-dialog-busy]').hidden=true;
      if(box.isConnected)box.querySelectorAll('button,input').forEach(control=>control.disabled=false);
    }
  }
  function bindConfirmation(box,id,action,preview) {
    const form=box.querySelector('#manager-lifecycle-form'), input=box.querySelector('#manager-confirm-name'), button=form.querySelector('[type="submit"]');
    const name=preview.name || library(id)?.name || library(id)?.topic || '', typed=['trash','purge'].includes(action);
    const update=()=>button.disabled=lifecycleBusy(id)||(typed&&input.value!==name);
    if(typed)input.addEventListener('input',update);
    box.querySelector('[data-cancel-lifecycle]').addEventListener('click',()=>box.close());
    form.addEventListener('submit',async event=>{
      event.preventDefault();
      if(typed&&input.value!==name) {setLifecycleError(box,'보관함 이름을 위에 표시된 이름과 정확히 같게 입력하세요.');update();return;}
      if(!preview.confirmation_token) {setLifecycleError(box,'확인 정보를 받지 못했습니다. 창을 닫고 다시 확인하세요.');return;}
      await commitLifecycle(box,id,action,{confirmation_token:preview.confirmation_token,...(typed?{typed_name:input.value}:{}),...(action==='move'?preview.move_fields:{})});
      update();
    });
    update();
  }
  async function showLifecyclePreview(id,action,fields={}) {
    const item=library(id);if(!item)return;
    const box=dialog('manager-lifecycle-dialog',({move:'보관함 폴더 이동',trash:'휴지통으로 이동',restore:'보관함 복원',purge:'보관함 영구 삭제'})[action],'<p class="manager-help" role="status">파일 수와 실제 경로를 확인하고 있습니다…</p><p id="manager-lifecycle-error" class="manager-error" role="alert" hidden></p>');
    try {
      const preview=await request('/lifecycle-preview',{id,action,...fields});
      if(!box.isConnected)return;
      const confirmed=dialog('manager-lifecycle-dialog',({move:'보관함 폴더 이동',trash:'휴지통으로 이동',restore:'보관함 복원',purge:'보관함 영구 삭제'})[action],previewMarkup(preview,action,item));
      bindConfirmation(confirmed,id,action,{...preview,move_fields:fields});
    } catch(error) {if(box.isConnected)setLifecycleError(box,error.message);}
  }
  function openMove(item) {
    const root=String(item.root || ''), separator=root.includes('\\')?'\\':'/', parts=root.split(separator), folder=parts.pop(), parent=parts.join(separator);
    const box=dialog('manager-lifecycle-dialog','보관함 폴더 이동',`<p class="manager-help">${esc(item.name)}의 새 저장 위치를 선택한 뒤 파일 수와 경로를 확인합니다.</p><form id="manager-move-form" class="manager-form"><label class="manager-field"><span>새 상위 폴더</span><div class="manager-folder-picker"><input name="parent_path" id="manager-parent-path" required value="${esc(parent)}"><button type="button" id="manager-pick-folder" class="secondary-btn" aria-controls="manager-folder-browser" aria-expanded="false">폴더 선택</button></div></label><section id="manager-folder-browser" class="manager-folder-browser" aria-label="PC 저장 폴더 선택" hidden><div class="manager-folder-browser-head"><strong>이동할 상위 폴더 찾기</strong><button type="button" id="manager-close-folder-browser" class="manager-quiet">닫기</button></div><p id="manager-folder-loading" class="manager-help" role="status" hidden>폴더 목록을 읽고 있습니다…</p><div id="manager-folder-browser-body"></div><p id="manager-folder-error" class="manager-error" role="alert" hidden></p></section><label class="manager-field"><span>이동 후 폴더 이름</span><input name="folder_name" required maxlength="80" value="${esc(folder)}"></label><p class="manager-help">비어 있는 새 폴더 이름을 지정하세요. 기존 폴더를 덮어쓰지 않습니다.</p><div class="manager-dialog-actions"><button type="button" class="secondary-btn" data-cancel-lifecycle>취소</button><button type="submit" class="manager-primary">파일과 이동 경로 확인</button></div></form>`);
    attachFolderPicker(box,'#manager-move-form [type="submit"]');
    box.querySelector('[data-cancel-lifecycle]').addEventListener('click',()=>box.close());
    box.querySelector('#manager-move-form').addEventListener('submit',event=>{
      event.preventDefault();if(!event.currentTarget.reportValidity())return;
      const data=new FormData(event.currentTarget);
      showLifecyclePreview(item.id,'move',{parent_path:data.get('parent_path').trim(),folder_name:data.get('folder_name').trim()});
    });
  }
  function openLifecycle(id,action) {
    const item=library(id);if(!state.data?.can_manage||!item||lifecycleBusy(id))return;
    if(['move','trash','restore','purge'].includes(action)) {
      if(!state.data.can_lifecycle||item.is_primary||item.can_lifecycle===false)return;
      if(['move','trash'].includes(action)&&(item.lifecycle_error||item.lifecycle_pending)){flash('이전 중지·파일 작업을 먼저 확인하세요. 오류가 해결된 뒤 이동할 수 있습니다.');return;}
      if(['move','trash'].includes(action)&&!stopped(item)){flash('먼저 보관함을 중지한 뒤 다시 시도하세요.');return;}
      if(action==='move')openMove(item);else showLifecyclePreview(id,action);
      return;
    }
    if(!['stop','resume'].includes(action))return;
    if(action==='stop'&&id===state.data.current_id&&!state.data.can_stop_current) {
      const destination=url(state.data.controller_url);
      dialog('manager-lifecycle-dialog','공통 PC 관리 화면에서 중지',`<p class="manager-help">현재 열어 둔 보관함의 연결을 안전하게 닫으려면 공통 PC 관리 화면에서 이 보관함의 중지 버튼을 누르세요. 저장된 뉴스와 설정은 보존됩니다.</p>${destination?`${state.data.can_lifecycle?`<a class="manager-primary manager-controller-link" href="${esc(destination)}">공통 PC 관리 화면 열기</a>`:'<p class="manager-help manager-controller-address">모바일에서 이 PC 주소로 연결할 수는 없습니다. PC의 브라우저에서 아래 주소를 여세요.</p>'}<p class="manager-help manager-controller-address">PC 주소: ${esc(destination)}</p>`:'<p class="manager-error">공통 관리자 주소를 확인하지 못했습니다. PC에서 공통 뉴스 관리자를 열어 주세요.</p>'}`);
      return;
    }
    const box=dialog('manager-lifecycle-dialog',action==='stop'?'보관함 중지':'보관함 다시 시작',`<h3 class="manager-preview-name">${esc(item.name || item.topic)}</h3><p class="manager-help">${action==='stop'?'이 보관함의 예약 실행과 모바일 연결을 중지합니다. 뉴스와 설정은 보존하며, 진행 중인 작업이 있으면 중지할 수 없습니다.':'저장된 설정으로 보관함과 모바일 연결을 다시 시작합니다. 켜 둔 예약이 다시 실행 대상에 포함됩니다.'}${item.is_primary&&action==='stop'?' 공통 PC 관리 화면은 다른 보관함을 관리할 수 있도록 계속 열려 있습니다.':''}</p><p id="manager-lifecycle-error" class="manager-error" role="alert" hidden></p><div class="manager-dialog-actions"><button type="button" class="secondary-btn" data-cancel-lifecycle>취소</button><button type="button" class="manager-primary" data-commit-lifecycle>${action==='stop'?'중지':'다시 시작'}</button></div>`);
    box.querySelector('[data-cancel-lifecycle]').addEventListener('click',()=>box.close());
    box.querySelector('[data-commit-lifecycle]').addEventListener('click',()=>commitLifecycle(box,id,action));
  }
  function trashMarkup(items) {
    return `<p class="manager-help">휴지통의 보관함은 예약과 연결이 중지됩니다. 복원하거나 보관함 이름을 확인한 뒤 영구 삭제할 수 있습니다.</p><div class="manager-trash-list">${items.length?items.map(item=>`<article class="manager-trash-item"><h3>${esc(item.name || item.topic)}</h3>${item.inventory||item.trash_inventory?inventoryMarkup(item.inventory || item.trash_inventory):'<p class="manager-help">뉴스·첨부 수는 복원·영구 삭제 전 확인 화면에서 집계합니다.</p>'}<dl class="manager-paths"><dt>휴지통 위치</dt><dd>${esc(item.root)}</dd><dt>원래 위치</dt><dd>${esc(item.original_root || item.trash_original_root || '')}</dd></dl>${item.lifecycle_error?`<p class="manager-error">${esc(item.lifecycle_error)}</p>`:''}<div class="manager-dialog-actions"><button type="button" class="secondary-btn" data-trash-action="restore" data-library-id="${esc(item.id)}">복원</button><button type="button" class="manager-danger-outline" data-trash-action="purge" data-library-id="${esc(item.id)}">영구 삭제…</button></div></article>`).join(''):'<p class="manager-trash-empty">휴지통이 비어 있습니다.</p>'}</div>`;
  }
  function openTrash() {
    if(!state.data?.can_manage||!state.data.can_lifecycle)return;
    const items=state.data.trash || [], box=dialog('manager-trash-dialog',`휴지통 (${items.length})`,trashMarkup(items));
    box.querySelectorAll('[data-trash-action]').forEach(button=>button.addEventListener('click',()=>{box.close();openLifecycle(button.dataset.libraryId,button.dataset.trashAction);}));
  }
  function folderListing(data) {
    const roots=Array.isArray(data.roots)?data.roots:[], folders=Array.isArray(data.folders)?data.folders:[];
    return `<div class="manager-folder-roots" aria-label="빠른 위치">${roots.map(root=>`<button type="button" class="secondary-btn" data-folder-path="${esc(root.path)}">${esc(root.name)}</button>`).join('')}</div><div class="manager-folder-current"><button type="button" class="secondary-btn" data-folder-path="${esc(data.parent || '')}" ${data.parent?'':'disabled'}>↑ 상위 폴더</button><span>${esc(data.path)}</span></div><div class="manager-folder-list" role="group" aria-label="하위 폴더">${folders.length?folders.map(folder=>`<button type="button" data-folder-path="${esc(folder.path)}"><span aria-hidden="true">▱</span><span>${esc(folder.name)}</span><span aria-hidden="true">›</span></button>`).join(''):'<p class="manager-help">이 위치에는 표시할 하위 폴더가 없습니다.</p>'}</div>${data.truncated?'<p class="manager-help">폴더가 많아 일부만 표시합니다. 찾는 폴더가 없으면 위 입력란에 전체 경로를 직접 입력해 다시 여세요.</p>':''}<button type="button" class="manager-primary" data-select-folder>이 폴더 선택</button>`;
  }
  function attachFolderPicker(box,submitSelector='#manager-create-form [type="submit"]') {
    const field=selector=>box.querySelector(selector), opener=field('#manager-pick-folder'), panel=field('#manager-folder-browser'), body=field('#manager-folder-browser-body'), errorBox=field('#manager-folder-error'), loading=field('#manager-folder-loading'), submit=field(submitSelector);
    let sequence=0, selectedPath='';
    function closePicker() {sequence++;panel.hidden=true;opener.disabled=false;submit.disabled=false;opener.setAttribute('aria-expanded','false');}
    async function browse(path) {
      const current=++sequence;panel.hidden=false;panel.setAttribute('aria-busy','true');opener.setAttribute('aria-expanded','true');opener.disabled=true;submit.disabled=true;errorBox.hidden=true;loading.hidden=false;
      body.querySelectorAll('button').forEach(button=>button.disabled=true);
      try {
        const result=await request('/pick-folder',path?{path}:{});
        if(current!==sequence || !box.isConnected)return;
        if(typeof result.path!=='string' || !result.path)throw new Error('폴더 경로를 확인하지 못했습니다. 전체 경로를 직접 입력해 주세요.');
        selectedPath=result.path;body.innerHTML=folderListing(result);
        body.querySelectorAll('[data-folder-path]').forEach(button=>button.addEventListener('click',()=>browse(button.dataset.folderPath)));
        body.querySelector('[data-select-folder]').addEventListener('click',()=>{field('#manager-parent-path').value=selectedPath;closePicker();field('#manager-parent-path').focus();});
      }catch(error){
        if(current!==sequence || !box.isConnected)return;
        errorBox.textContent=error.message;errorBox.hidden=false;
        body.querySelectorAll('[data-folder-path]').forEach(button=>button.disabled=!button.dataset.folderPath);
        const select=body.querySelector('[data-select-folder]');if(select)select.disabled=false;
      }finally{
        if(current===sequence){opener.disabled=false;loading.hidden=true;panel.setAttribute('aria-busy','false');}
      }
    }
    opener.addEventListener('click',()=>browse(field('#manager-parent-path').value.trim()));
    field('#manager-close-folder-browser').addEventListener('click',()=>{closePicker();opener.focus();});
  }
  function openCreate() {
    if (!state.data.can_create) return;
    const box=dialog('manager-create-dialog','새로운 뉴스 만들기',`<p>새 보관함을 저장할 위치를 선택하세요. 새 폴더를 만든 뒤 빈 뉴스 홈이 열립니다.</p><form id="manager-create-form" class="manager-form"><label class="manager-field"><span>상위 폴더</span><div class="manager-folder-picker"><input name="parent_path" id="manager-parent-path" required placeholder="폴더를 선택하거나 전체 경로 입력"><button type="button" id="manager-pick-folder" class="secondary-btn" aria-controls="manager-folder-browser" aria-expanded="false">폴더 선택</button></div></label><section id="manager-folder-browser" class="manager-folder-browser" aria-label="PC 저장 폴더 선택" hidden><div class="manager-folder-browser-head"><strong>저장할 상위 폴더 찾기</strong><button type="button" id="manager-close-folder-browser" class="manager-quiet">닫기</button></div><p id="manager-folder-loading" class="manager-help" role="status" hidden>폴더 목록을 읽고 있습니다…</p><div id="manager-folder-browser-body"></div><p id="manager-folder-error" class="manager-error" role="alert" hidden></p></section><label class="manager-field"><span>새 보관 폴더 이름</span><input name="folder_name" required maxlength="80" placeholder="예: 배터리 뉴스" value="새 뉴스 보관함"></label><p id="manager-create-error" class="manager-error" role="alert" hidden></p><button type="submit" class="manager-primary">폴더 만들고 빈 홈 열기</button></form>`);
    const field=selector=>box.querySelector(selector);
    attachFolderPicker(box);
    field('#manager-create-form').addEventListener('submit',async event => {
      event.preventDefault();const form=event.currentTarget;if(!form.reportValidity())return;
      const button=form.querySelector('[type="submit"]'), data=new FormData(form);button.disabled=true;button.textContent='독립 보관함을 만드는 중…';field('#manager-create-error').hidden=true;
      try {
        const result=await request('/create',{parent_path:data.get('parent_path').trim(),folder_name:data.get('folder_name').trim()});
        const destination=url(result.url);if(!destination)throw new Error('보관함은 생성되었지만 주소를 확인하지 못했습니다. 목록을 새로고침하세요.');
        box.close();location.assign(destination);
      } catch (error) {field('#manager-create-error').textContent=error.message;field('#manager-create-error').hidden=false;}
      finally {button.disabled=false;button.textContent='폴더 만들고 빈 홈 열기';}
    });
  }
  function openSchedule(id) {
    const item=library(id);if(!item)return;
    if(stopped(item)||lifecycleBusy(id)) {flash('보관함을 다시 시작한 뒤 예약 설정을 수정하세요.');return;}
    const schedule=item.schedule || {weekdays:[0,2,4],hour:9,minute:0,timezone:'Asia/Seoul',enabled:false};
    const blocked=modelBlocked(item), choice=item.model_choice || {};
    const box=dialog('manager-schedule-dialog','예약 설정',`<p>‘${esc(item.name || item.topic || '이 보관함')}’ 보관함의 자동 조사 일정과 뉴스 작성 모델을 정합니다.</p><form id="manager-schedule-form" class="manager-form"><fieldset class="manager-weekdays"><legend>매주 조사할 요일</legend>${days.map((day,index) => `<label><input type="checkbox" name="weekdays" value="${index}" ${(schedule.weekdays || []).includes(index)?'checked':''}><span>${day}</span></label>`).join('')}</fieldset><div class="manager-fields"><label class="manager-field"><span>조사 시작 시각</span><input type="time" name="time" required value="${[schedule.hour,schedule.minute].map(value => String(value).padStart(2,'0')).join(':')}"></label><label class="manager-field"><span>시간대</span><input name="timezone" required list="manager-timezones" value="${esc(schedule.timezone || 'Asia/Seoul')}"><datalist id="manager-timezones"><option value="Asia/Seoul"><option value="UTC"></datalist></label></div><label class="manager-check"><input type="checkbox" name="enabled" ${schedule.enabled?'checked':''}><span>이 주기로 뉴스 자동 작성 켜기</span></label><div class="manager-model-section" role="group" aria-labelledby="manager-schedule-model-title"><strong id="manager-schedule-model-title">뉴스 작성 모델 (Claude)</strong><div class="manager-fields"><label class="manager-field"><span>작성 모델</span><select id="manager-schedule-model" disabled><option>모델 목록 확인 중…</option></select></label><label class="manager-field"><span>추론 수준</span><select id="manager-schedule-effort" disabled><option>모델 확인 중…</option></select></label></div><p id="manager-schedule-model-status" class="manager-help" role="status">Claude 모델 목록과 로그인 상태를 확인하고 있습니다…</p><p id="manager-schedule-login" class="manager-model-login" role="status" hidden></p><p class="manager-help">예약 실행과 ‘지금 뉴스 만들기’ 모두 이 모델로 조사·작성·그림 검토를 하며, 저장하면 다음 뉴스부터 적용됩니다. 선택한 모델을 쓸 수 없으면 다른 모델로 바꾸지 않고 실패로 기록합니다. 높은 추론 수준일수록 작성 시간이 길어집니다. 논문 질문 모델은 질문창에서 따로 고릅니다.</p></div><p class="manager-help">예약 시각에 PC가 켜져 있고 인터넷과 Claude 로그인이 유지되어야 합니다. 오늘의 조사 시작 시각이 지난 뒤에 저장하면 다음 예약일부터 시작합니다. 시간대는 Asia/Seoul(한국 시간) 또는 UTC를 입력합니다.</p><p id="manager-schedule-error" class="manager-error" role="alert" hidden></p><button type="submit" class="manager-primary">예약 설정 저장</button></form>`);
    const modelSelect=box.querySelector('#manager-schedule-model'), effortSelect=box.querySelector('#manager-schedule-effort');
    const status=box.querySelector('#manager-schedule-model-status'), login=box.querySelector('#manager-schedule-login');
    let ready=false;
    const baseNote=()=>blocked || (choice.legacy?`저장된 모델(${choice.model})은 이전 GPT 모델이라 실행할 수 없습니다. Claude 모델과 추론 수준을 선택하세요.`:
      !choice.model?'이 보관함의 작성 모델과 추론 수준을 선택하세요.':
      !choice.valid?`저장된 모델(${choice.model} · ${choice.effort})은 사용할 수 없습니다. 다시 선택하세요.`:'');
    const describe=()=>{
      if(!ready)return;
      const dirty=modelSelect.value!==choice.model||effortSelect.value!==choice.effort;
      status.textContent=!blocked&&dirty&&modelSelect.value&&effortSelect.value?'저장하면 다음 뉴스 작성부터 이 모델과 추론 수준을 사용합니다.':baseNote();
    };
    const fillEfforts=preferred=>{
      const entry=state.models?.find(candidate=>candidate.id===modelSelect.value), options=entry?.efforts || [];
      effortSelect.innerHTML='<option value="" disabled selected>추론 수준 선택</option>'+options.map(value=>`<option value="${esc(value)}">${esc(effortText(value))}</option>`).join('');
      effortSelect.value=options.includes(preferred)?preferred:'';
      effortSelect.disabled=!!blocked||!options.length;
    };
    const showLogin=()=>{
      if(!box.isConnected)return;
      loginLine(login);login.hidden=false;
      login.querySelector('[data-login-recheck]').addEventListener('click',async event=>{
        const button=event.currentTarget;button.disabled=true;button.textContent='확인 중…';
        try {await models(true);} catch {}
        showLogin();
      });
    };
    (async()=>{
      try {await models();}
      catch(error) {
        if(!box.isConnected)return;
        modelSelect.innerHTML='<option>모델 목록을 불러오지 못함</option>';effortSelect.innerHTML='<option>-</option>';
        status.textContent=error.message+' 이대로 저장하면 일정만 바뀝니다.';return;
      }
      if(!box.isConnected)return;
      const list=state.models, saved=list.some(candidate=>candidate.id===choice.model);
      modelSelect.innerHTML=(saved?'':'<option value="" disabled selected>작성 모델 선택</option>')+list.map(candidate=>`<option value="${esc(candidate.id)}">${esc(candidate.name || candidate.id)}</option>`).join('');
      modelSelect.value=saved?choice.model:'';modelSelect.disabled=!!blocked;
      fillEfforts(saved?choice.effort:'');
      ready=true;describe();showLogin();
    })();
    modelSelect.addEventListener('change',()=>{fillEfforts(effortSelect.value);describe();});
    effortSelect.addEventListener('change',describe);
    $('#manager-schedule-form').addEventListener('submit',async event => {
      event.preventDefault();const form=event.currentTarget;if(!form.reportValidity())return;
      const data=new FormData(form), weekdays=data.getAll('weekdays').map(Number), [hour,minute]=data.get('time').split(':').map(Number), errorBox=$('#manager-schedule-error'), button=form.querySelector('[type="submit"]');
      if(!weekdays.length){errorBox.textContent='조사할 요일을 하나 이상 선택하세요.';errorBox.hidden=false;return;}
      let selected=null;
      if(ready&&!blocked) {
        if(!modelSelect.value||!effortSelect.value){errorBox.textContent='작성 모델과 추론 수준을 선택하세요.';errorBox.hidden=false;modelSelect.focus();return;}
        selected={model:modelSelect.value,effort:effortSelect.value};
      }
      button.disabled=true;button.textContent='저장 중…';errorBox.hidden=true;
      try {await saveSchedule(id,{weekdays,hour,minute,timezone:data.get('timezone').trim(),enabled:data.has('enabled')},selected);box.close();}
      catch(error){errorBox.textContent=error.message;errorBox.hidden=false;}
      finally{button.disabled=false;button.textContent='예약 설정 저장';}
    });
  }
  async function saveSchedule(id,schedule,choice=null) {
    if(state.pending.has('schedule:'+id))return;
    state.pending.add('schedule:'+id);
    try {
      const result=await request(choice?'/schedule-settings':'/schedule',choice?{id,schedule,...choice}:{id,schedule});
      const committed=result.schedule || schedule;
      const applySaved=() => {
        for(const record of [...(state.data?.libraries || []),state.data?.current]) {
          if(record?.id!==id)continue;
          record.schedule={...committed};
          record.next_run_at=result.next_run_at ?? null;
          record.schedule_status=committed.enabled?'예약 켜짐 · 최신 상태 확인 필요':'자동 조사 꺼짐';
          if(result.form)record.form={...record.form,...result.form};
          if(result.model_choice)record.model_choice=result.model_choice;
          if(result.availability)record.availability=result.availability;
        }
      };
      applySaved();
      let message=result.message || '예약 설정을 저장했습니다.';
      try {await refresh(true);}
      catch(error) {
        // A saved setting must not be rolled back visually because a later GET fails.
        applySaved();
        message='예약 설정은 저장됐습니다. 최신 연결 상태를 확인하지 못했으며 저장된 설정을 표시합니다. '+error.message;
        state.scheduleNotices.set(id,message);
      }
      window.dispatchEvent(new CustomEvent('news-refresh'));flash(message);
    }
    finally {state.pending.delete('schedule:'+id);renderToolbar();renderDirectory();}
  }
  async function saveMobile(select) {
    const id=select.dataset.mobile, item=library(id), old=String(mobileRequested(item));select.disabled=true;state.pending.add('mobile:'+id);
    const errorBox=$('#manager-directory-error');state.directoryError='';errorBox.hidden=true;
    try {const result=await request('/mobile',{id,enabled:select.value==='true'||select.value==='retry'});await refresh(true);flash(result.message || '모바일 연결 설정을 저장했습니다.');}
    catch (error) {select.value=old;state.directoryError=error.message;errorBox.textContent=error.message;errorBox.hidden=false;}
    finally {select.disabled=false;select.blur();state.pending.delete('mobile:'+id);state.directorySignature='';renderDirectory();}
  }
  function generate(id=state.data?.current_id) {
    const item=library(id);
    if(!canGenerate(item))return;
    generationDialog(item,false);
  }
  function cancelGeneration() {
    const item=library(state.data?.current_id);
    if(!item?.generation?.id||!['queued','running'].includes(item.generation.status)||state.pending.has('generation:'+item.id))return;
    generationDialog(item,true);
  }
  function generationDialog(item,cancelling) {
    const jobId=cancelling?item.generation.id:null;
    const box=dialog('manager-generation-dialog',cancelling?'진행 중인 작성을 취소할까요?':'오늘 뉴스를 만들까요?',
      `<p class="manager-preview-name">${esc(item.name || item.topic)}</p><p class="manager-help">${cancelling?'저장 전이면 이번 조사·작성을 중단합니다. '+(item.form?.kind==='general'?'이번에 찾은 미발행 기사의 원출처는 중복 제외 이력에 추가되지 않으며, 나중에 다시 다룰 수 있습니다.':'이번에 찾은 미발행 논문은 중복 제외 이력에 추가되지 않으며, 나중에 다시 선택할 수 있습니다.')+' 이미 발행된 뉴스는 취소되지 않습니다.':`작성 모델 ${esc(modelLabel(item))}(이 PC의 Claude 로그인)로 자료 조사와 기사 작성을 시작합니다. 자료 검색과 원문 열람은 ego lite 브라우저로 진행합니다(설치되지 않은 PC는 Claude 웹 검색). 예약과 수동 실행을 합쳐 이 보관함은 하루 한 번 발행합니다. 저장 전에는 홈의 ‘작성 취소’로 중단할 수 있습니다.`}</p><p id="manager-generation-error" class="manager-error" role="alert" hidden></p><div class="manager-dialog-actions"><button type="button" class="secondary-btn" data-dismiss-generation>${cancelling?'계속 작성':'돌아가기'}</button><button type="button" class="manager-primary" data-confirm-generation>${cancelling?'작성 취소하기':'조사·작성 시작'}</button></div>`);
    box.querySelector('[data-dismiss-generation]').addEventListener('click',()=>{if(box.dataset.busy!=='true')box.close();});
    box.querySelector('[data-confirm-generation]').addEventListener('click',()=>submitGeneration(box,item.id,jobId));
  }
  async function submitGeneration(box,id,jobId) {
    if(state.pending.has('generation:'+id))return;
    state.pending.add('generation:'+id);box.dataset.busy='true';
    for(const selector of ['[data-confirm-generation]','[data-dismiss-generation]','[data-close-dialog]'])box.querySelector(selector).disabled=true;
    const errorBox=box.querySelector('#manager-generation-error');errorBox.hidden=true;updateGenerationView();
    const applyResult=result=>{
      for(const item of [...(state.data?.libraries || []),state.data?.current])if(item?.id===id) {
        if(result.job)item.generation={...item.generation,...result.job};
        if(result.availability)item.availability=result.availability;
      }
    };
    try {
      const result=await request(jobId?'/cancel-generation':'/generate',jobId?{id,job_id:jobId}:{id});
      applyResult(result);box.close();
      let message=result.message || result.job?.message || '작성 상태를 갱신했습니다.';
      try {await refresh(true);} catch(error) {applyResult(result);message+=' 최신 목록을 읽지 못했습니다. 새로고침해서 상태를 확인해 주세요.';}
      window.dispatchEvent(new CustomEvent('news-refresh'));flash(message);
    } catch(error) {errorBox.textContent=error.message;errorBox.hidden=false;}
    finally {
      state.pending.delete('generation:'+id);box.dataset.busy='false';
      for(const selector of ['[data-confirm-generation]','[data-dismiss-generation]','[data-close-dialog]'])box.querySelector(selector).disabled=false;
      renderToolbar();renderDirectory();
    }
  }
  async function boot() {
    if (!$('#manager-toolbar')) return;
    window.addEventListener('news-rendered',syncRoute);window.addEventListener('hashchange',syncRoute);
    window.addEventListener('focus',poll);document.addEventListener('visibilitychange',() => {if(!document.hidden)poll();});
    try {await refresh();checkClaude();} catch(error) {
      // Older archive servers do not expose manager routes.
      if(error.message && !/요청 실패|찾을 수 없|Not Found/i.test(error.message)) console.info('뉴스 보관함 관리:',error.message);
    }
    setInterval(poll,15000);
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot);else boot();
})();
