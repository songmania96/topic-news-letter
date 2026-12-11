/* No CDN, framework, analytics, API key or external network request. */
(() => {
  'use strict';
  const embedded = window.CO2_EMBEDDED || null;
  const isGeneral = (item={}) => item.kind === 'general';
  const generalProfile = () => isGeneral(state.config.profile);
  const originalProfile = () => !generalProfile() && state.config.profile?.name === '내 관심 분야 뉴스';
  const state = { issues: [], warnings: [], config: {}, status: {}, query: '', route: '', refreshTask: null, pendingDeletion: null, deleting: false, ready: false };
  const $ = s => document.querySelector(s);
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const safeURL = u => { try {const p=new URL(u); return p.protocol==='https:' && !p.username && !p.password ? p.href : '';} catch {return '';}};
  const link = (label, url, cls='') => {
    const u=safeURL(url); return u ? `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer" class="${esc(cls)}">${esc(label)}</a>` : esc(label);
  };
  function inline(raw) {
    // Raw HTML is never rendered. Only this small Markdown subset is supported.
    const kept=[];
    let t=String(raw).replace(/`([^`]+)`/g, (_,x)=>`\u0001${kept.push(`<code>${esc(x)}</code>`)-1}\u0001`);
    t=t.replace(/\[([^\]]+)\]\((https:\/\/[^\s)]+)\)/g,(_,label,url)=>`\u0001${kept.push(link(label,url))-1}\u0001`);
    t=esc(t).replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>').replace(/\*([^*]+)\*/g,'<em>$1</em>');
    return t.replace(/\u0001(\d+)\u0001/g,(_,n)=>kept[Number(n)] || '');
  }
  function markdown(raw) {
    const lines=String(raw||'').replace(/\r\n/g,'\n').split('\n'); let out='', i=0;
    const isSpecial = line => /^\s*$|^#{1,6} |^\s*[-*] |^\d+\. |^\|.*\|\s*$|^```|^---+\s*$|^>/.test(line);
    while(i<lines.length) {
      const l=lines[i];
      if(!l.trim()){i++;continue;}
      if(/^```/.test(l)){let body=[]; i++;while(i<lines.length&&!/^```/.test(lines[i]))body.push(lines[i++]);i++;out+=`<pre><code>${esc(body.join('\n'))}</code></pre>`;continue;}
      if(/^---+\s*$/.test(l)){out+='<hr>';i++;continue;}
      const h=l.match(/^(#{1,6})\s+(.*)$/); if(h){const level=Math.max(2,Math.min(4,h[1].length));out+=`<h${level}>${inline(h[2])}</h${level}>`;i++;continue;}
      if(/^\|/.test(l)&&i+1<lines.length&&/^\|[\s:|-]+\|\s*$/.test(lines[i+1])) {
        const cells=x=>x.trim().replace(/^\||\|$/g,'').split('|').map(t=>t.trim());
        out+='<div class="table-wrap"><table><thead><tr>'+cells(l).map(c=>`<th>${inline(c)}</th>`).join('')+'</tr></thead><tbody>';i+=2;
        while(i<lines.length&&/^\|/.test(lines[i])){out+='<tr>'+cells(lines[i++]).map(c=>`<td>${inline(c)}</td>`).join('')+'</tr>';}
        out+='</tbody></table></div>';continue;
      }
      const ordered=/^\d+\. /.test(l), unordered=/^\s*[-*] /.test(l);
      if(ordered||unordered){const tag=ordered?'ol':'ul', re=ordered?/^\d+\. /:/^\s*[-*] /;out+=`<${tag}>`;
        while(i<lines.length){if(!lines[i].trim()&&i+1<lines.length&&re.test(lines[i+1])){i++;continue;}if(!re.test(lines[i]))break;out+='<li>'+inline(lines[i++].replace(re,''))+'</li>';}
        out+=`</${tag}>`;continue;}
      if(/^>/.test(l)){let p=[];while(i<lines.length&&/^>/.test(lines[i]))p.push(lines[i++].replace(/^>\s?/,''));out+='<blockquote>'+inline(p.join(' '))+'</blockquote>';continue;}
      let p=[l];i++;while(i<lines.length&&!isSpecial(lines[i]))p.push(lines[i++]);out+='<p>'+inline(p.join(' '))+'</p>';
    }
    return out;
  }
  function dateLabel(date){return date.replace(/-/g,'.');}
  function weekday(date){return ['일요일','월요일','화요일','수요일','목요일','금요일','토요일'][new Date(date+'T12:00:00Z').getUTCDay()];}
  function toast(text){const n=$('#toast');n.textContent=text;n.hidden=false;clearTimeout(toast.timer);toast.timer=setTimeout(()=>n.hidden=true,6500);}
  async function getJSON(path){const r=await fetch(path,{cache:'no-store'});let body;try{body=await r.json();}catch{throw new Error('서버 응답을 읽지 못했습니다. 실행 창을 확인하세요.');}if(!r.ok)throw new Error(body.error||'요청 실패');return body;}
  function formatTime(value){
    const date=new Date(value), zone=state.config.calendar?.timezone||'Asia/Seoul';
    return value&&!Number.isNaN(date.valueOf())?new Intl.DateTimeFormat('ko-KR',{timeZone:zone,dateStyle:'medium',timeStyle:'short'}).format(date)+' '+(zone==='Asia/Seoul'?'KST':zone):'기록 없음';
  }
  function renderStatus(error){
    const box=$('#update-status');if(!box)return;
    const s=state.status;
    const labels={idle:s.last_success_at?'기존 뉴스 저장 기록이 있습니다':'아직 자동 작성 기록이 없습니다',queued:'뉴스 조사 시작을 기다리고 있습니다',cancelling:'뉴스 작성을 취소하고 있습니다',cancelled:'뉴스 작성을 취소했습니다',already_exists:'오늘 뉴스는 이미 발행했습니다',running:'새 뉴스를 조사·작성하고 있습니다',success:'최근 뉴스 저장 완료',failed:'최근 뉴스 작성 실패',interrupted:'뉴스 작성 중단 확인 필요',saved_with_warning:'뉴스는 저장됨 · 후속 점검 필요'};
    box.classList.toggle('status-warning',!!error||['failed','interrupted','saved_with_warning'].includes(s.status));
    box.innerHTML=embedded?'읽기 전용 보관본 · 생성 이후 업데이트는 포함되지 않습니다.':`<div><strong>${esc(error?'보관함 연결 실패':labels[s.status]||'업데이트 상태 확인 중')}</strong><span>마지막 저장 성공: ${esc(formatTime(s.last_success_at))}</span></div><p>${esc(error||s.message||'저장된 새 뉴스는 15초마다 자동으로 확인합니다.')}</p><small>${s.schedule?.registered?'로컬 예약 등록 기록 있음':'로컬 예약 등록 기록 없음'}${s.last_attempt_at?' · 마지막 시도: '+esc(formatTime(s.last_attempt_at)):''}</small>`;
  }
  function applyProfile(){
    const p=state.config.profile||{};
    const cal=state.config.calendar;
    if(cal){
      $('#cadence-days').textContent=cal.weekdays.map(d=>'월화수목금토일'[d]).join(' · ');
      $('#cadence-time').textContent=[cal.hour,cal.minute].map(n=>String(n).padStart(2,'0')).join(':');
      $('#cadence-zone').textContent=cal.timezone==='Asia/Seoul'?'KST':cal.timezone;
    }
    if(p.name){$('#brand-name').textContent=p.name;$('#brand-link').setAttribute('aria-label',p.name+' 홈');}
    if(Array.isArray(p.focus_tags))$('#focus-tags').innerHTML=p.focus_tags.map(t=>`<span>${esc(t)}</span>`).join('');
    if(p.journal_note)$('#journal-note').textContent=p.journal_note;
    if(p.kind==='general'){
      $('.brand-mark').textContent='N';$('.brand small').textContent='PERSONAL NEWS JOURNAL';
      $('.side-section .eyebrow').textContent='NEWS FOCUS';$('.side-note .mini-label').textContent='READ → UNDERSTAND → CONNECT';
      $('.side-note>p').textContent='관심 주제의 소식을 모으고, 변화의 맥락을 읽습니다.';
    }else{
      if(originalProfile())$('.brand-mark').innerHTML='RN';else $('.brand-mark').textContent='R';
      $('.brand small').textContent='PERSONAL RESEARCH JOURNAL';
      $('.side-section .eyebrow').textContent='RESEARCH FOCUS';$('.side-note .mini-label').textContent='READ → QUESTION → EXPERIMENT';
      $('.side-note>p').innerHTML='좋은 논문을 모으는 곳에서,<br>다음 실험을 고르는 곳으로.';
    }
    if(!originalProfile()){
      $('#help-title').textContent=p.kind==='general'?'내 뉴스 보관함':'내 연구 뉴스 보관함';
      $('#help-reading').textContent='날짜 슬롯을 누른 뒤, 기사 제목을 누르면 그 아래에 본문과 설명 그림이 펼쳐집니다. 제목을 다시 누르면 접힙니다.';
      $('#help-sources').textContent=p.kind==='general'?'기사마다 원 출처, 공개 시점, 실제 읽은 범위를 표시합니다. 설명 그림은 원 출처의 사진이나 관측 자료가 아닙니다. 원문 링크에서 근거를 확인하세요.':'기사마다 논문, 공개 시점, 실제 읽은 범위를 표시합니다. 개념도는 설명용이며 논문의 원본 그림이나 실측 데이터가 아닙니다. DOI와 원문에서 근거를 확인하세요.';
      $('#help-article-count').textContent='기사 수는 호마다 0~3개를 지원합니다. 적합한 자료가 부족한 날에는 화면을 채우기 위해 기사를 만들지 않습니다.';
      $('#figure-dialog-title').textContent=p.kind==='general'?'설명 그림 크게 보기':'개념도 크게 보기';
    }
  }
  async function refresh(){
    if(state.refreshTask)return state.refreshTask;
    state.refreshTask=refreshData();
    try{return await state.refreshTask;}finally{state.refreshTask=null;}
  }
  async function refreshData(){
    if(embedded){state.issues=embedded.summaries;state.warnings=embedded.warnings||[];state.config={data_dir:'읽기 전용 HTML · 생성 시점의 보관본',profile:embedded.profile,calendar:embedded.calendar};}
    else {const [lib,cfg,status]=await Promise.all([getJSON('/api/issues'),getJSON('/api/config'),getJSON('/api/status')]);state.issues=lib.issues;state.warnings=lib.warnings;state.config=cfg;state.status=status;}
    $('#side-count').textContent=state.issues.length;$('#storage-path').textContent=state.config.storage_label||state.config.data_dir||'';
    applyProfile();renderStatus();
    if(embedded){$('#storage-label').textContent='오프라인 미리보기';$('#import-button').disabled=true;$('#import-button').textContent='읽기 전용 보관본';}
    if(state.config.read_only){
      $('#storage-label').textContent='휴대폰 뉴스 열람';$('#import-button').hidden=true;
      $('#help-new-issue').textContent='PC에 새 뉴스가 저장되면 열려 있는 목록은 15초마다, 창으로 돌아왔을 때도 자동 갱신합니다. 날짜와 기사 제목을 눌러 읽으세요.';
      $('#help-mobile').hidden=false;
    }
  }
  async function pollUpdates(){
    // Before the first load finishes there is nothing to compare: a focus event during page load
    // would otherwise report the initial archive as "updated".
    if(embedded||document.hidden||!state.ready)return;
    const before=JSON.stringify([state.issues,state.warnings]);
    try{
      await refresh();
      if(before!==JSON.stringify([state.issues,state.warnings])){
        if($('#archive-list')){
          const focused=document.activeElement?.id,selection=$('#search-input')?.selectionStart;
          const scroll=window.scrollY;renderHome();window.scrollTo(0,scroll);
          if(focused==='search-input'){$('#search-input').focus({preventScroll:true});if(selection!==null)$('#search-input').setSelectionRange(selection,selection);}
        }
        toast('보관함이 갱신되었습니다. 전체 날짜에서 새 뉴스를 읽으세요.');
      }
    }catch(e){renderStatus(e.message+(state.config.read_only?' PC의 열람 프로그램과 Tailscale 연결을 확인하세요.':' 실행 아이콘을 다시 열면 연결할 수 있습니다.'));}
  }
  function card(item,index){return `<a href="#/issue/${esc(item.date)}" class="date-card ${index===0?'latest':''}"><div class="date-stamp"><span class="day">${dateLabel(item.date)}</span><span class="weekday">${weekday(item.date)}${index===0?'<span class="latest-label">LATEST</span>':''}</span></div><div class="card-copy"><h3>${esc(item.summary)}</h3><p>${item.count}편의 ${isGeneral(item)||generalProfile()?'뉴스':'연구'} 기사 · 제목을 눌러 읽는 뉴스레터</p><div class="card-tags">${item.tags.slice(0,3).map(t=>`<span>${esc(t)}</span>`).join('')}</div></div><span class="card-arrow" aria-hidden="true">↗</span></a>`;}
  function renderCards(){
    const q=state.query.trim().toLocaleLowerCase();
    const results=state.issues.filter(i=>!q||(i.search_text+' '+dateLabel(i.date)).toLocaleLowerCase().includes(q));
    $('#archive-list').innerHTML=results.length?results.map(item=>card(item,state.issues.indexOf(item))).join(''):`<div class="empty">${state.issues.length?(generalProfile()?'검색 결과가 없습니다. 날짜, 제목 또는 출처로 다시 찾아보세요.':'검색 결과가 없습니다. 날짜, 제목, 저널 또는 DOI로 다시 찾아보세요.'):state.config.read_only?'아직 저장된 뉴스가 없습니다. PC에서 새 뉴스가 저장되면 여기에 나타납니다.':originalProfile()?'저장된 뉴스가 없습니다. 뉴스 파일을 가져오면 날짜 슬롯이 생깁니다.':'아직 저장된 뉴스가 없습니다. 조사가 끝나고 저장되면 날짜별 뉴스가 여기에 나타납니다.'}</div>`;
    $('#result-count').textContent=q?`${results.length}개 호 검색됨`:'날짜별 뉴스';
  }
  function renderHome(){
    document.title=state.config.profile?.name||'내 관심 분야 뉴스';
    const count=state.issues.reduce((s,i)=>s+i.count,0),images=state.issues.reduce((s,i)=>s+i.illustration_count,0);
    $('#main').innerHTML=`<section class="hero"><div><p class="eyebrow">PERSONAL RESEARCH ARCHIVE</p><h1>다음 실험을 위한,<br><em>축적되는 질문들.</em></h1><p class="description">관심 분야 뉴스레터<br>날짜를 고르고, 논문을 읽고, 다음 질문을 남깁니다.</p></div><span class="hero-index" aria-hidden="true">RN</span></section><div class="stats-strip"><div class="stat"><strong>${String(state.issues.length).padStart(2,'0')}</strong><span>보관된 뉴스</span></div><div class="stat"><strong>${String(count).padStart(2,'0')}</strong><span>연구 기사</span></div><div class="stat"><strong>${String(images).padStart(2,'0')}</strong><span>과학 개념도</span></div><span class="stat-tail">나만의 연구 라이브러리</span></div>${state.warnings.length?`<div class="warning">${esc(state.warnings.join('\n'))}</div>`:''}<div class="section-toolbar"><h2 id="result-count">날짜별 뉴스</h2><div class="tool-group"><label class="search"><span aria-hidden="true">⌕</span><input id="search-input" type="search" aria-label="뉴스 검색" placeholder="날짜, 제목, 저널, DOI 검색" value="${esc(state.query)}"></label><button id="refresh-button" class="text-btn">↻ 새로고침</button><button id="mobile-import" class="text-btn">가져오기</button></div></div><div id="archive-list" class="archive-list"></div><footer class="archive-foot"><span>기존 뉴스의 내용과 확인 범위를 보존합니다.<br>설명용 개념도는 논문 원본 그림이나 실측 데이터를 대신하지 않습니다.</span><strong>${embedded?'OFFLINE SNAPSHOT':'LOCAL-FIRST ARCHIVE'} ↗</strong></footer>`;
    renderCards();
    if(state.config.profile?.description)$('#main .description').textContent=state.config.profile.description;
    const topic=state.config.profile?.topic || (!originalProfile()?state.config.profile?.description:'');
    if(topic && !originalProfile()){
      $('#main .hero h1').innerHTML=`${esc(topic)}<br><em>${generalProfile()?'축적되는 이야기들.':'축적되는 질문들.'}</em>`;
    }
    if(!originalProfile())$('#main .hero-index').textContent=generalProfile()?'NEWS':'READ';
    if(generalProfile()){
      if(!topic)$('#main .hero h1').innerHTML='관심 주제의 변화,<br><em>쌓여 가는 맥락.</em>';
      $('#main .hero .eyebrow').textContent='PERSONAL NEWS ARCHIVE';
      $('#main .stats-strip .stat:nth-child(2) span').textContent='뉴스 기사';
      $('#main .stats-strip .stat:nth-child(3) span').textContent='설명 그림';
      $('#main .stat-tail').textContent='나만의 뉴스 라이브러리';
      $('#search-input').placeholder='날짜, 제목, 출처 검색';
      $('#main .archive-foot>span').innerHTML='기존 뉴스의 내용과 확인 범위를 보존합니다.<br>설명 그림은 원 출처의 사진이나 관측 자료를 대신하지 않습니다.';
    }
    $('#search-input').addEventListener('input',e=>{state.query=e.target.value;renderCards();});
    $('#refresh-button').addEventListener('click',async()=>{try{await refresh();renderHome();toast(embedded?'이 HTML은 생성 시점의 보관본입니다. 새 호는 Python 앱에서 확인하세요.':'보관 폴더를 다시 읽었습니다.');}catch(e){toast(e.message);}});
    $('#mobile-import').hidden=!!state.config.read_only;
    $('#mobile-import').addEventListener('click',chooseImport);
    window.dispatchEvent(new CustomEvent('news-rendered',{detail:{page:'home'}}));
  }
  function imageMarkup(date,a,general=false){
    const label=general?'설명 그림':'개념도';
    if(!a.illustration)return `<div class="figure figure-missing">이 기사의 ${label}${general?'은':'는'} 아직 저장되지 않았습니다.</div>`;
    const key=date+'/'+a.illustration;
    const src=embedded?embedded.media[key]:'/media/'+key.split('/').map(encodeURIComponent).join('/');
    if(!src)return '<div class="figure figure-missing">그림 파일을 찾을 수 없습니다.</div>';
    return `<figure class="figure"><button type="button" class="figure-open" aria-label="${esc(a.title+' — '+label+' 크게 보기')}"><img src="${esc(src)}" alt="${esc(a.illustration_alt||a.title+' — 설명용 '+label)}" loading="lazy"></button><figcaption>${esc(a.illustration_caption||(general?'이해를 돕는 설명 그림 · 원 출처의 사진이나 관측 자료가 아닙니다.':'설명용 개념도 · 논문 원본 그림, 실측 데이터 또는 검증된 반응 경로를 뜻하지 않습니다.'))} <span class="figure-hint">그림을 누르면 크게 볼 수 있습니다.</span></figcaption></figure>`;
  }
  function eligibilityMarkup(a){
    const e=a.journal_eligibility;
    if(!e||e.route!=='recent_high_impact'||!e.impact_factor)return '';
    const f=e.impact_factor;
    return `<div class="paper-meta"><p class="paper-title">최근 3년 · 우선 저널 밖 관련 연구</p><dl><div class="meta-row"><dt>최초 온라인 공개</dt><dd>${esc(e.first_online_date)} · ${link('공개일 출처',e.publication_date_source_url)}</dd></div><div class="meta-row"><dt>저널 지표</dt><dd>${esc(f.year)}년 Journal Impact Factor ${esc(f.value)} · ${link('공식 지표 출처',f.source_url)} · 확인 ${esc(f.checked_at)}</dd></div><div class="meta-row"><dt>검색을 넓힌 이유</dt><dd>${esc(e.priority_search_note)}</dd></div><div class="meta-row"><dt>연구 관련성</dt><dd>${esc(e.relevance_note)}</dd></div></dl><p class="small">IF는 저널 단위 지표입니다. 이 논문의 정확성이나 적용 가능성을 보장하지 않습니다.</p></div>`;
  }
  function articleMarkup(date,a,index,legacy,generalIssue=false){
    const general=isGeneral(a)||generalIssue, doiURL=!general&&a.doi?'https://doi.org/'+a.doi:'';
    const source=a.publisher||a.source_name||a.journal||'';
    const sourceTitle=a.source_title||a.paper_title||'';
    const deleteControl=canDeleteArticles()?`<button type="button" class="article-delete" data-article-id="${esc(a.id)}" aria-label="${esc(a.title+' 삭제')}">삭제</button>`:'';
    return `<details class="article" id="article-${esc(a.id)}"><summary><span class="article-num">${String(index+1).padStart(2,'0')}</span><div class="article-heading"><span class="article-kicker">${esc(a.category||(general?'뉴스 기사':index===2?'혹시 보셨나요?':'연구 기사'))}</span><h2>${esc(a.title)}</h2><span class="article-journal">${esc(source)}</span></div><span class="article-actions">${deleteControl}<span class="expander" aria-hidden="true"></span></span></summary><div class="article-content"><div class="paper-meta">${sourceTitle?`<p class="paper-title">${esc(sourceTitle)}</p>`:''}<dl>${general?`<div class="meta-row"><dt>출처</dt><dd>${esc(source)}</dd></div>`:''}<div class="meta-row"><dt>공개 시점</dt><dd>${esc(a.published)}</dd></div><div class="meta-row"><dt>${legacy?'당시 확인 범위':general?'읽은 범위':'자료 확인 범위'}</dt><dd>${esc(a.read_scope)}</dd></div>${doiURL?`<div class="meta-row"><dt>DOI</dt><dd>${esc(a.doi)}</dd></div>`:''}</dl></div>${general?'':eligibilityMarkup(a)}${imageMarkup(date,a,general)}<div class="md">${markdown(a.body_md)}</div><div class="source-footer">${doiURL?link('원 논문 열기 ↗  '+a.doi,doiURL,'doi-button'):general&&a.source_url?link('원 출처 열기 ↗',a.source_url,'doi-button'):''}<div class="source-list">${(a.sources||[]).filter(s=>s.url!==doiURL).map(s=>link(s.label||'출처',s.url)).join('')}</div></div></div></details>`;
  }
  async function renderIssue(date){
    const routeAtStart=location.hash;
    const issue=embedded?embedded.issues.find(i=>i.date===date):await getJSON('/api/issue/'+encodeURIComponent(date));
    if(location.hash!==routeAtStart)return;
    if(!issue)throw new Error('해당 날짜의 뉴스가 없습니다.');
    const legacy=issue.provenance?.kind==='conversation_archive';
    const generalIssue=isGeneral(issue)||issue.articles.length>0&&issue.articles.every(isGeneral);
    const index=state.issues.findIndex(i=>i.date===date),older=state.issues[index+1],newer=state.issues[index-1];
    document.title=dateLabel(date)+' | '+(state.config.profile?.name||'내 관심 분야 뉴스');
    $('#main').innerHTML=`<nav class="breadcrumb"><a href="#/">← 뉴스 아카이브</a><span>/</span><span>${dateLabel(date)}</span></nav><header class="issue-head"><div><h1>${dateLabel(date)}</h1><p>${weekday(date)} · ${esc(issue.title)} · ${issue.articles.length}편</p></div><span class="edition-label">${generalIssue?'NEWS NOTES':'RESEARCH NOTES'}</span></header><section class="takeaway"><p class="eyebrow">${generalIssue?'TODAY’S KEY STORIES':'TODAY’S KEY QUESTION'}</p><div class="md">${markdown(issue.intro_md)}</div></section><p class="archive-notice">${legacy?'기존 대화 보관본 · 아래 확인 범위는 당시 뉴스의 기록이며, 앱 제작 과정에서 논문을 재검증하지 않았습니다.':`자료 확인 범위는 작성자가 기록한 내용입니다. 앱의 형식 검사는 ${generalIssue?'출처와 주장':'논문·주장'}의 진위 검증이 아닙니다.`}</p><div class="issue-tools"><h2>이번 호의 ${generalIssue?'뉴스':'연구'} 기사</h2><div><button id="expand-all" class="text-btn">모두 펼치기</button><button id="collapse-all" class="text-btn">모두 접기</button></div></div><section class="articles">${issue.articles.map((a,i)=>articleMarkup(date,a,i,legacy,generalIssue)).join('')||`<p class="empty">이번 호는 선정 ${generalIssue?'기사':'논문'} 없이 점검 결과를 전합니다.</p>`}</section>${issue.closing_md?`<section class="closing"><p class="eyebrow">${generalIssue?'CONTEXT & NEXT QUESTIONS':'FROM READING TO RESEARCH'}</p><div class="md">${markdown(issue.closing_md)}</div></section>`:''}<nav class="issue-nav"><span>${older?`<a href="#/issue/${older.date}">← ${dateLabel(older.date)} 이전 뉴스</a>`:''}</span><a href="#/">전체 날짜</a><span>${newer?`<a href="#/issue/${newer.date}">${dateLabel(newer.date)} 다음 뉴스 →</a>`:''}</span></nav>`;
    $('#expand-all').addEventListener('click',()=>document.querySelectorAll('.article').forEach(n=>n.open=true));
    $('#collapse-all').addEventListener('click',()=>document.querySelectorAll('.article').forEach(n=>n.open=false));
    document.querySelectorAll('.article-delete').forEach(button=>button.addEventListener('click',event=>{
      event.preventDefault();event.stopPropagation();
      const article=issue.articles.find(a=>a.id===button.dataset.articleId);
      if(article)openArticleDeletion(date,article,issue.articles.length);
    }));
    if (!embedded && !generalIssue && state.config.paper_chat_enabled === true) {
      const articles = document.querySelector('.articles');
      import('/static/paper-chat.js').then(chat => {
        if (articles.isConnected && location.hash === routeAtStart) {
          chat.attach(articles, date, issue.articles.filter(a=>!isGeneral(a)), markdown);
        }
      }).catch(() => toast('논문 질문 기능을 불러오지 못했습니다. 화면을 새로고침해 주세요.'));
    }
    document.querySelectorAll('.figure-open').forEach(button=>button.addEventListener('click',()=>{
      const source=button.querySelector('img'),large=$('#large-figure');
      if(!source)return;
      large.src=source.src;large.alt=source.alt;
      $('#large-figure-caption').textContent=button.closest('figure').querySelector('figcaption').textContent;
      $('#figure-dialog').showModal();$('#figure-pan').scrollTo(0,0);
    }));
    document.querySelectorAll('.figure img').forEach(img=>img.addEventListener('error',()=>{img.parentElement.innerHTML='<div class="figure-missing">그림을 불러오지 못했습니다. 날짜 폴더의 이미지 경로를 확인하세요.</div>';}));
    window.dispatchEvent(new CustomEvent('news-rendered',{detail:{page:'issue',date}}));
  }
  async function route(){
    const hash=location.hash||'#/';state.route=hash;
    try{const match=hash.match(/^#\/issue\/(\d{4}-\d{2}-\d{2})$/);if(match)await renderIssue(match[1]);else renderHome();window.scrollTo(0,0);}
    catch(e){$('#main').innerHTML=`<div class="warning">${esc(e.message)}</div><a href="#/">← 뉴스 아카이브로 돌아가기</a>`;}
  }
  function articleDeletionAuth(){
    const token=state.config.article_delete_token;
    if(typeof token==='string'&&token.trim())return {'X-Article-Delete-Token':token};
    const legacy=state.config.import_token;
    // Older PC servers use the import token; mobile deletion requires its own token.
    if(!state.config.read_only&&typeof legacy==='string'&&legacy.trim())return {'X-Import-Token':legacy};
    return null;
  }
  function canDeleteArticles(){
    return !embedded && state.config.can_delete_articles===true && !!articleDeletionAuth();
  }
  function openArticleDeletion(date,article,count){
    if(!canDeleteArticles()||state.deleting)return;
    state.pendingDeletion={date,article_id:article.id,route:location.hash};
    $('#delete-article-name').textContent=article.title;
    $('#delete-article-description').textContent=dateLabel(date)+' 뉴스에서 이 기사를 삭제합니다.';
    $('#delete-article-impact').textContent=count===1?'이 날짜의 마지막 기사입니다. 삭제하면 날짜 슬롯도 사라집니다.':'나머지 '+(count-1)+'편과 날짜 슬롯은 그대로 남습니다.';
    $('#delete-article-error').textContent='';
    $('#delete-article-confirm').textContent=count===1?'기사와 날짜 슬롯 삭제':'기사 삭제';
    $('#delete-article-dialog').showModal();
    $('#delete-article-cancel').focus();
  }
  function bindArticleDeletion(){
    const dialog=$('#delete-article-dialog');
    $('#delete-article-cancel').addEventListener('click',()=>{if(!state.deleting)dialog.close();});
    dialog.addEventListener('cancel',event=>{if(state.deleting)event.preventDefault();});
    dialog.addEventListener('close',()=>{state.pendingDeletion=null;});
    $('#delete-article-confirm').addEventListener('click',confirmArticleDeletion);
  }
  async function confirmArticleDeletion(){
    const pending=state.pendingDeletion;
    if(!pending||state.deleting||!canDeleteArticles())return;
    state.deleting=true;
    const confirm=$('#delete-article-confirm'),cancel=$('#delete-article-cancel'),label=confirm.textContent;
    confirm.disabled=true;cancel.disabled=true;confirm.textContent='삭제 중…';
    $('#delete-article-error').textContent='';
    let result,committed=false;
    try{
      const response=await fetch('/api/articles/delete',{method:'POST',headers:{'Content-Type':'application/json',...articleDeletionAuth()},body:JSON.stringify({date:pending.date,article_id:pending.article_id})});
      result=await response.json();
      if(!response.ok)throw new Error(result.error||'기사를 삭제하지 못했습니다.');
      committed=true;
    }catch(error){
      $('#delete-article-error').textContent=error.message;
    }finally{
      state.deleting=false;confirm.disabled=false;cancel.disabled=false;confirm.textContent=label;
    }
    if(!committed)return;
    $('#delete-article-dialog').close();
    try{
      // Wait for any pre-deletion refresh before loading the committed archive.
      if(state.refreshTask)await state.refreshTask.catch(()=>{});
      await refresh();
      if(location.hash===pending.route){
        if(result.issue_deleted){location.hash='#/';await route();}
        else{
          const openIds=new Set([...document.querySelectorAll('.article[open]')].map(node=>node.id));
          const scroll=window.scrollY;
          await renderIssue(pending.date);
          document.querySelectorAll('.article').forEach(node=>{node.open=openIds.has(node.id);});
          window.scrollTo(0,scroll);
          $('#main').focus({preventScroll:true});
        }
      }
      toast([result.message||(result.issue_deleted?'기사와 날짜 슬롯을 삭제했습니다.':'기사를 삭제했습니다.'),result.warning].filter(Boolean).join(' '));
    }catch(error){toast('삭제는 완료됐지만 화면을 갱신하지 못했습니다. 새로고침해 주세요. '+error.message);}
  }
  function chooseImport(){if(state.config.read_only){toast('휴대폰에서는 저장된 뉴스와 그림을 읽을 수 있습니다.');return;}if(embedded){toast('미리보기는 읽기 전용입니다. Python 앱을 실행한 뒤 가져오기를 사용하세요.');return;}$('#import-file').click();}
  async function importFile(e){
    const file=e.target.files[0];e.target.value='';if(!file)return;
    if(state.config.read_only){toast('이 연결은 읽기 전용입니다.');return;}
    if(file.size>8*1024*1024){toast('파일 크기는 8 MB 이하여야 합니다.');return;}
    try{
      const text=await file.text(),data=JSON.parse(text.replace(/^\uFEFF/,''));
      const r=await fetch('/api/import',{method:'POST',headers:{'Content-Type':'application/json','X-Import-Token':state.config.import_token},body:JSON.stringify(data)});
      const body=await r.json();if(!r.ok)throw new Error(body.error||'가져오기에 실패했습니다.');
      await refresh();location.hash='#/issue/'+body.date;await route();toast(body.message);
    }catch(err){toast(err.message);}
  }
  async function boot(){
    bindArticleDeletion();
    $('#help-button').addEventListener('click',()=>$('#help-dialog').showModal());
    $('#close-help').addEventListener('click',()=>$('#help-dialog').close());
    $('#close-figure').addEventListener('click',()=>$('#figure-dialog').close());
    $('#help-dialog').addEventListener('click',e=>{if(e.target===$('#help-dialog')){const r=e.target.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)e.target.close();}});
    $('#import-button').addEventListener('click',chooseImport);$('#import-file').addEventListener('change',importFile);
    window.addEventListener('hashchange',route);
    window.addEventListener('news-refresh',async()=>{try{await refresh();await route();}catch(e){toast(e.message);}});
    if(!embedded){setInterval(pollUpdates,15000);window.addEventListener('focus',pollUpdates);document.addEventListener('visibilitychange',()=>{if(!document.hidden)pollUpdates();});}
    try{await refresh();await route();}catch(e){$('#main').innerHTML=`<div class="warning">보관함을 열지 못했습니다. ${esc(e.message)}<br>Python 실행 창이 열려 있는지 확인하세요.</div>`;}finally{state.ready=true;}
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',boot);else boot();
})();
