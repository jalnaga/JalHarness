"use strict";
const el = id => document.getElementById(id);
const labels = {
  research:"단위 변환 조사", export:"내보내기 구현", import:"가져오기 구현", idle:"배정 대기",
  license_wait:"라이선스 대기", verification:"검증 실행", assigned:"배정 · 시작 전",
  unknown:"호스트 연락 두절", unconfirmed:"호스트 확인 대기", host_completed:"호스트 종료",
  host_failed:"호스트 실패", cancelled:"배정 취소", superseded:"인계 완료", failed:"실패 보고",
  completed:"완료 보고", blocked:"차단 보고"
};
const demoGroups = ["research","export","import","idle","license_wait","verification"];
const colors = ["#a35337","#257455","#247068","#899585","#ba8624","#70569a"];
const roleName = role => ({research:"조사", implement:"구현", accept:"인수", verify:"검증"}[role] || role);
const label = id => labels[id] || (id.startsWith("task:") ? id.slice(5) : id);
const when = t => !t ? "미확인" : t.includes("T") ? new Date(t).toLocaleString("ko-KR") : t;
const text = (id, value) => {el(id).textContent = value};
function node(tag, value, cls) {
  const item = document.createElement(tag);
  if (value !== undefined) item.textContent = value;
  if (cls) item.className = cls;
  return item;
}
function details(title, value) {
  const item = node("details");
  item.append(node("summary",title),node("p",value));
  return item;
}
function options(select, values, labels = values) {
  const previous = select.value;
  select.replaceChildren(...values.map((v,i) => new Option(labels[i],v)));
  if (values.includes(previous)) select.value = previous;
}
let catalog = [], epoch = 0, navigation = 0, latest = null, shown = null;
let selected = "", following = true, playing = false, desired = null, playTimer;
let lastSuccess = "", connection = "", busy = false, historyBusy = false;
const dots = new Map();
let zones = new Map();
function status(message) {
  connection = message;
  text("connection", message + "　·　마지막 성공 " + (lastSuccess || "아직 없음"));
}
function choose(wid) {
  selected = wid;
  el("picker").value = wid;
  for (const [id,dot] of dots) dot.setAttribute("aria-pressed",String(id === wid));
  const w = shown.workers.find(w => w.worker_id === wid);
  if (!w) {text("trail","배정된 워커가 없습니다."); return}
  const summary = [wid, roleName(w.role), (w.name || "작업") + " (" + w.task_id + ")", label(w.group),
    "시도 " + (w.attempt_id || "예시 배정"), "호스트 확인 " + when(w.last_checked_at)];
  el("trail").replaceChildren(node("strong",summary.join(" · ")),
    node("div",w.history.map(h => when(h.time) + " " + label(h.group) +
      (h.attempt_id ? " · " + h.attempt_id : "")).join(" › ")));
  if (w.session_id) el("trail").append(node("div", [w.session_id, w.host_state || w.host_status].join(" · ")));
  if (w.progress) el("trail").append(node("div", [w.progress.stage, w.progress.time].filter(Boolean).join(" · ")));
  const related = shown.activity.filter(a => w.attempt_id && a.detail.includes(w.attempt_id));
  if (related.length) el("trail").append(details("관련 활동 " + related.length + "건",
    related.map(a => "#" + a.cursor + " " + a.title + " · " + a.detail).join(" / ")));
}
function layout(){
  for (const [id,{zone,ids}] of zones){
    const grid = !zone.querySelector(".hub");
    const width = zone.clientWidth, columns = Math.max(1,Math.floor((width-20)/18));
    zone.style.height = Math.max(142,grid ? 68+Math.ceil(ids.length/columns)*18 : 142)+"px";
    ids.forEach((wid,i) => {
      let x, y;
      if (grid){
        const rowLength = Math.min(columns,ids.length);
        x = width/2 + (i%columns-(rowLength-1)/2)*18;
        y = 55+Math.floor(i/columns)*18;
      } else {
        const ring = i < 8 ? 0 : 1, slots = ring ? 12 : 8;
        const angle = (i-(ring ? 8 : 0))*2*Math.PI/slots-Math.PI/2;
        x = width/2+Math.cos(angle)*(ring ? 35 : 21);
        y = zone.clientHeight*.61+Math.sin(angle)*(ring ? 35 : 21);
      }
      dots.get(wid).style.transform = "translate("+(zone.offsetLeft+x-9)+"px,"+(zone.offsetTop+y-9)+"px)";
    });
  }
}
new ResizeObserver(layout).observe(el("board"));
function renderMap(d){
  const groups = new Map((d.project === "demo" ? demoGroups : []).map(k=>[k,[]]));
  const roles = new Map();
  for (const w of d.workers){
    if (!groups.has(w.group)) groups.set(w.group,[]);
    groups.get(w.group).push(w.worker_id);
    const role = roleName(w.role);
    roles.set(role,(roles.get(role)||0)+1);
  }
  text("team",[d.goal_id,d.project==="demo" ? "리드 1명" : "리드 " + (d.lead || "미확인"),"워커 "+d.workers.length+"명",
    ...Array.from(roles,([k,v])=>k+" "+v+"명")].join(" · "));
  for (const {zone} of zones.values()) zone.remove();
  zones = new Map();
  const current = new Set(d.workers.map(w=>w.worker_id));
  for (const [wid,dot] of dots) if (!current.has(wid)){dot.remove(); dots.delete(wid)}
  for (const [id,ids] of groups){
    const zone = node("div",undefined,"zone");
    zone.dataset.id = id;
    const taskName = id.startsWith("task:") && d.workers.find(w => w.task_id === id.slice(5))?.name;
    const h = node("h3",taskName ? taskName + " (" + id.slice(5) + ")" : label(id)); h.append(node("output",ids.length+"명")); zone.append(h);
    if ((demoGroups.includes(id) || id.startsWith("task:")) && ids.length<=20 &&
        !["idle","license_wait"].includes(id)) zone.append(node("i",undefined,"hub"));
    el("board").append(zone); zones.set(id,{zone,ids});
    for (const wid of ids){
      let dot = dots.get(wid);
      if (!dot){
        dot = node("button",undefined,"agent"); dot.tabIndex = -1;
        dot.onclick = ()=>choose(wid); el("board").append(dot); dots.set(wid,dot);
      }
      dot.style.setProperty("--ink",colors[demoGroups.indexOf(id)] || "#276d5c");
      dot.title = wid + " · " + label(id); dot.setAttribute("aria-label",dot.title);
    }
  }
  options(el("picker"),[...current].sort());
  choose(current.has(selected) ? selected : el("picker").options[0]?.value || "");
  layout();
}
function drawChart(d){
  const chart = el("chart"), ns = "http://www.w3.org/2000/svg";
  chart.replaceChildren(); text("evidence","");
  function shape(tag,attrs) {
    const n = document.createElementNS(ns,tag);
    for (const [k,v] of Object.entries(attrs)) n.setAttribute(k,v);
    chart.append(n); return n;
  }
  shape("path",{d:"M12 10H388 M12 50H388 M12 90H388",stroke:"#dce6de",fill:"none"});
  const ceiling = Math.max(1,d.note_count,d.merged_pr_count);
  for (const key of ["pr","note"]){
    const pr = key === "pr", name = pr ? "PR 병합" : "작업 노트";
    const ink = pr ? "#327855" : "#987238";
    const xy = (p,i)=>[12+i*376/Math.max(1,d.chart.length-1),90-p[key]*75/ceiling];
    const points = [];
    d.chart.forEach((p,i)=>{
      if (!i || i===d.chart.length-1 || p[key]!==d.chart[i-1][key] || p[key]!==d.chart[i+1][key]) points.push(xy(p,i));
    });
    shape("polyline",{points:points.map(p=>p.join(",")).join(" "),stroke:ink,fill:"none","stroke-width":3,
      "stroke-dasharray":pr ? "none" : "5 3"});
    const receipts = [];
    d.chart.forEach((p,i)=>{
      if (p[key] <= (d.chart[i-1]?.[key] || 0)) return;
      receipts.push(d.activity[i].title+" · "+d.activity[i].detail);
      const evidence = receipts.join(" / "), caption = name+" "+p[key]+"건 · 사건 "+p.cursor;
      const [cx,cy] = xy(p,i);
      const dot = shape("circle",{cx,cy,r:5,fill:ink,tabindex:0,role:"button","aria-label":caption});
      dot.onclick = ()=>text("evidence",caption+"　"+evidence);
      dot.onkeydown = e=>{if (["Enter"," "].includes(e.key)){e.preventDefault(); dot.onclick()}};
    });
  }
}
function feed(){
  const filter = el("filter").value;
  const rows = shown.activity.filter(a=>filter === "전체" || a.kind === filter ||
    (filter === "PR 병합" && a.confirmed_merge));
  const list = el("feed");
  list.replaceChildren();
  rows.reverse();
  function page(start) {
    for (const a of rows.slice(start,start+100)) list.append(details(when(a.time)+" · "+a.kind+"　"+a.title,a.detail));
    if (start+100 < rows.length) {
      const more = node("button","이전 기록 더 보기");
      more.onclick=()=>{more.remove(); page(start+100)};
      list.append(more);
    }
  }
  page(0);
  if (!rows.length) text("feed","이 시점까지 해당 기록이 없습니다.");
}
function controls(){
  if (!shown) return;
  const w = shown.waits;
  const seconds = following ? w.oldest_lead_seconds : (w.event_lead_seconds ?? w.oldest_lead_seconds);
  text("queue","리드 판단 "+w.lead+"건 · 최장 "+Math.floor(seconds)+"초　환경 대기 "+
    w.environment+"명　사용자 응답 "+w.user+"건　연락 두절 "+w.unknown+"명");
  for (const review of shown.pr_materials || []) {
    if (review.review_id) {
      const status = {submitted: "검토 대기", held: "보류", changes_requested: "수정 요청", approved: "승인",
        applied: "작업 브랜치 반영", superseded: "새 검토 요청으로 교체"};
      el("queue").append(details(review.task_id + " · " + (status[review.status] || review.status),
        [review.target_ref, review.head_sha, review.candidate_sha].filter(Boolean).join(" · ")));
    } else if (review.url) {
      const link = node("a", review.pr_unit);
      link.href = review.url; el("queue").append(link);
    } else el("queue").append(details(review.pr_unit + " · 초안 게시 승인 대기",
      [review.base_sha, review.head_sha].filter(Boolean).join(" → ")));
  }
  for (const task of shown.waiting_tasks || [])
    el("queue").append(details(task.name + " (" + task.task_id + ")", task.reason + " · " + task.next_action));
  text("mode",(shown.project === "demo" ? "예시 · KST" : "실제 프로젝트")+" / "+
    (following ? "실시간" : playing ? "자동 재생" : "시점 고정"));
  text("live",following ? "실시간 정지" : "실시간 복귀");
  text("play",playing ? "재생 정지" : "자동 재생");
  el("time").max = latest?.latest || shown.latest;
  el("time").value = desired ?? shown.cursor;
  text("end","최신 #"+el("time").max);
  el("prev").disabled = Number(el("time").value)<=1;
  el("next").disabled = Number(el("time").value)>=Number(el("time").max);
}
function shortTitle(request){
  const sentences = request.trim().split(/(?:\n+|(?<=[.!?。])\s+)/).filter(Boolean);
  const action = /(?:주세요|하라|구현|수정|생성|작성|추가|만들|\b(?:build|create|fix|implement|update)\b)/i;
  const title = [...sentences].reverse().find(s => action.test(s)) || sentences[0] || request;
  const chars = Array.from(title.trim());
  return chars.length > 48 ? chars.slice(0,47).join("") + "…" : chars.join("");
}
function eventTime(time){
  if (/^\d{2}:\d{2}$/.test(time)){
    const [hour,minute] = time.split(":").map(Number);
    return (hour*60+minute)*60000;
  }
  return Date.parse(time);
}
function showElapsed(){
  if (!latest) return;
  const events = latest.activity;
  const closed = events.find(e => e.closed);
  const end = closed ? eventTime(closed.time) :
    latest.project === "demo" ? eventTime(events.at(-1).time) : Date.now();
  const seconds = Math.max(0,Math.floor((end-eventTime(events[0].time))/1000));
  text("elapsed","전체 경과시간 " + (seconds>=3600 ? Math.floor(seconds/3600) + "시간 " : "") +
    Math.floor(seconds/60)%60 + "분 " + seconds%60 + "초");
}
let reviewKey;
function renderKnowledge(d){
  const panel = el("knowledge");
  panel.hidden = !Array.isArray(d.knowledge_candidates);
  const key = JSON.stringify([d.project,d.goal_id,d.knowledge_candidates]);
  if (reviewKey === key) return;
  reviewKey = key;
  const list = el("candidates");
  list.replaceChildren();
  if (panel.hidden) return;
  if (!d.knowledge_candidates.length) list.append(node("p","검토할 후보가 없습니다."));
  for (const row of d.knowledge_candidates){
    const item = node("article");
    const mode = {local:"로컬 후보",central:"중앙 검토 후보",unknown:"범위 미확인"}[row.mode];
    item.append(node("h3",row.summary),node("p",mode + (row.reasons.length ? " · 보류 · "+row.reasons.join(" · ") : "")));
    if (row.conditions.length) item.append(node("p","적용 조건 · "+row.conditions.join(" · ")));
    if (row.evidence.length) item.append(node("p","근거 · "+row.evidence.join(" · ")));
    for (const source of row.sources){
      const entry = details("출처 "+source.id,source.body);
      if (source.task) entry.append(node("p","작성 작업 · "+source.task));
      for (const r of source.recipients || [])
        entry.append(node("p","수신 작업 · "+r.task+" · "+(r.response || "응답 대기")));
      item.append(entry);
    }
    list.append(item);
  }
}
function render(d){
  renderKnowledge(d);
  if (shown === d) {controls(); return}
  shown = d; el("workspace").hidden = false;
  const title = shortTitle(d.title);
  text("goalTag","GOAL / "+d.goal_id);
  text("title",title);
  document.title=title+" · JalHarness";
  text("original",d.title);
  showElapsed();
  text("target","통합 대상 "+d.target_ref+"　→　최종 "+d.final_ref);
  const a = d.activity.at(-1);
  text("stage","#"+d.cursor+"　"+when(a.time)+"　"+a.title);
  const progressPanel = el("goalProgress");
  const progress = d.progress;
  progressPanel.hidden = !progress;
  progressPanel.replaceChildren();
  if (progress) {
    const counts = progress.counts;
    const summary = [["완료",counts.completed],["진행",counts.running],["대기",counts.waiting],["보류",counts.held]]
      .map(([label,count]) => label+" "+count+"건").join(" · ");
    progressPanel.append(node("h2",`계획 ${progress.revision}차 · ${progress.status_label}`),
      node("p",`전체 ${counts.total}건 · ${summary}`));
    if (progress.current_tasks.length) progressPanel.append(node("p","현재 작업 " +
      progress.current_tasks.map(task => `${task.name} (${task.status_label})`).join(" · ")));
    if (progress.waiting_reason) progressPanel.append(node("p",progress.waiting_reason));
    if (progress.next_actor) progressPanel.append(node("p","다음 담당 " + progress.next_actor));
    progressPanel.append(node("small","마지막 갱신 " + new Date(progress.updated_at).toLocaleString("ko-KR")));
  }
  controls(); renderMap(d);
  const stats = [["충족된 기준",d.criteria_passed+" / "+d.criteria_total],["병합된 PR",d.merged_pr_count],
    ["작업 노트",d.note_count],["최종 대상",d.final_ref.replace(/^refs\/heads\//,"")]];
  el("stats").replaceChildren(...stats.map(([k,v])=>{
    const card=node(k==="작업 노트" ? "button" : "div",undefined,"card");
    if (k==="작업 노트"){
      const list = el("noteList");
      card.setAttribute("aria-controls",list.id);
      card.setAttribute("aria-expanded",String(!list.hidden));
      card.onclick=()=>{list.hidden=!list.hidden; card.setAttribute("aria-expanded",String(!list.hidden))};
      list.replaceChildren(...(d.notes || []).map(n=>{
        const entry=node("article");
        entry.append(node("strong",n.note_id),node("p",n.body));
        return entry;
      }));
      if (!d.notes?.length) list.textContent="작성된 노트가 없습니다.";
    }
    card.append(node("small",k),node("strong",v));return card;
  }));
  el("criteria").replaceChildren(...d.criteria.map(c=>details(c.title+"　"+c.status,c.evidence)));
  drawChart(d); feed();
}
function errMsg(code, statusCode){
  if (statusCode === 403 || code === "access_denied") return "권한 거부";
  if (code === "database_missing") return "목표 DB 미생성";
  if (code === "unsupported_schema_version") return "지원하지 않는 DB 버전";
  if (code === "collection_unavailable") return "수집 지연 · 재시도 중";
  return navigator.onLine ? "연결 중단 · 재연결 중" : "오프라인 · 연결 대기";
}
async function fetchView(cursor, token, nav){
  const project = el("project").value, goal = el("goal").value;
  const valid = ()=>token===epoch && (cursor===null || nav===navigation);
  const qs = new URLSearchParams({project,goal});
  const prefix = latest;
  const after = Math.min(cursor ?? Infinity, prefix?.cursor || 0);
  if (after && prefix.activity[after-1]?.event_id) {
    qs.set("after",after); qs.set("anchor",prefix.activity[after-1].event_id);
  }
  if (cursor!==null) qs.set("cursor",cursor);
  const slow = setTimeout(()=>{if(valid()) status("수집 지연 · 응답 대기")},900);
  try {
    const response = await fetch("/api/view?"+qs,{signal:AbortSignal.timeout(12000)});
    if (!response.ok){
      const body = await response.json().catch(()=>({}));
      throw new Error(errMsg(body.error,response.status));
    }
    const d = await response.json();
    if (!valid() || d.project!==project || d.goal_id!==goal) return;
    if (d.history_after) {
      d.activity = prefix.activity.slice(0,d.history_after).concat(d.activity);
      d.chart = prefix.chart.slice(0,d.history_after).concat(d.chart);
    }
    const recovered = lastSuccess && !connection.startsWith("연결 정상");
    lastSuccess = new Date().toLocaleTimeString("ko-KR");
    status(recovered ? "연결 정상 · 재연결됨" : "연결 정상");
    if (cursor===null){
      if (!latest || d.cursor>latest.cursor) latest=d;
      else if (d.cursor===latest.cursor && d.observed_at && (!latest.observed_at || d.observed_at>latest.observed_at)){
        latest.observed_at=d.observed_at;
        latest.waits=d.waits;
      }
      if (following) render(latest);
      else if (!historyBusy && desired!==null && desired!==shown?.cursor) seek(desired,playing);
      else controls();
    } else if (d.cursor===cursor) render(d);
  } catch(e){
    if (valid()) status(e instanceof TypeError || e.name==="TimeoutError" ? errMsg("",0) : e.message);
  } finally {clearTimeout(slow)}
}
async function poll(){
  if (busy || !el("goal").value) return;
  busy=true; const token=epoch;
  try {await fetchView(null,token,navigation)} finally {if(token===epoch) busy=false}
}
async function seek(cursor, auto=false){
  if (!shown) return;
  following=false; playing=auto; desired=Number(cursor); historyBusy=true;
  const nav=++navigation, token=epoch;
  controls();
  try {await fetchView(desired,token,nav)} finally {if(nav===navigation){historyBusy=false;controls()}}
}
function switchGoal(){
  epoch++; navigation++; busy=false; historyBusy=false; following=true; playing=false;
  clearTimeout(playTimer); el("noteList").hidden=true; el("request").open=false;
  document.title="JalHarness · 목표 워크스페이스";
  latest=null; shown=null; selected=""; desired=null; lastSuccess="";
  el("workspace").hidden=true; el("filter").value="전체";
  status("연결 중"); poll();
}
function switchProject(goal){
  const p=catalog.find(p=>p.project===el("project").value);
  options(el("goal"),p?.goals || []);
  if (p?.goals.includes(goal)) el("goal").value=goal;
  switchGoal();
  if (!p?.goals.length) status(p?.error ? errMsg(p.error,0) : "등록된 목표 없음");
}
let catalogBusy=false;
async function loadCatalog(){
  if (catalogBusy) return;
  catalogBusy=true;
  const selection=epoch;
  try {
    const response=await fetch("/api/projects",{signal:AbortSignal.timeout(30000)});
    if (!response.ok) throw new Error();
    const rows=await response.json();
    if (selection!==epoch) return;
    const previous=el("project").value, goal=el("goal").value;
    catalog=rows;
    portfolioViews(rows);
    el("sources").hidden=!rows.some(p=>"team_registered" in p || p.error==="registry_unavailable");
    el("sourceRows").replaceChildren(...rows.map(p=>{
      const origin=p.project==="demo" && !p.local_path ? "예시" :
        p.team_registered===true ? "중앙 등록" : p.team_registered===false ? "로컬 등록" : "직접 지정";
      const checked=p.last_checked_at ? " · 마지막 확인 "+when(p.last_checked_at) : "";
      const lookup=p.error ? p.error+" · 연결 복구 후 자동 재조회" : "목표 "+p.goals.length+"개";
      return node("p",p.project+" · "+origin+" · "+lookup+checked+(p.stale ? " · 캐시" : ""));
    }));
    if (previous && goal && rows.some(p=>p.project===previous && p.goals.includes(goal))){
      options(el("project"),rows.map(p=>p.project),rows.map(p=>p.name || p.project));
      options(el("goal"),rows.find(p=>p.project===previous).goals);
      return;
    }
    options(el("project"),catalog.map(p=>p.project),catalog.map(p=>p.name || p.project));
    const params=new URLSearchParams(location.search);
    const requested=previous || params.get("project");
    const project=catalog.some(p=>p.project===requested) ? requested : catalog.find(p=>p.goals.length)?.project;
    if (project) el("project").value=project;
    const target=project===params.get("project") ? params.get("goal") : null;
    const entry=catalog.find(p=>p.project===project);
    if (target && entry && !entry.goals.includes(target)){
      el("goal").replaceChildren();
      status(entry.error ? errMsg(entry.error,0) : "목표 등록 대기");
      return;
    }
    switchProject(target);
  } catch {status(errMsg("",0))} finally {catalogBusy=false}
}
el("project").onchange=()=>switchProject(); el("goal").onchange=switchGoal;
el("picker").onchange=e=>choose(e.target.value);
options(el("filter"),["전체","계획","노트","PR 병합","PR","외부 검증","지식","배정","실행","판단","기타"]);
el("filter").onchange=feed;
el("time").oninput=e=>seek(e.target.value);
el("next").onclick=()=>seek(Number(el("time").value)+1);
el("prev").onclick=()=>seek(Number(el("time").value)-1);
el("live").onclick=()=>{
  navigation++; historyBusy=false; playing=false; following=!following; desired=null;
  if(following && latest){render(latest);poll()} controls();
};
let replayEnd, autoStep, autoStart, firstCursor, intervalStart, remaining, rate;
function scheduleStep(reset){
  clearTimeout(playTimer);
  if (!playing || historyBusy) return;
  if (shown.cursor >= replayEnd){playing=false; controls(); return}
  const now = performance.now();
  const events = latest.activity;
  const gap = Math.max(0,eventTime(events[shown.cursor].time)-eventTime(events[shown.cursor-1].time));
  if (reset) remaining=gap;
  else remaining=Math.max(0,remaining-(now-intervalStart)*rate);
  intervalStart=now;
  const auto=el("speed").value==="auto";
  if (auto && !reset){autoStart=now; firstCursor=shown.cursor}
  const delay=auto ? Math.max(0,autoStart+(shown.cursor-firstCursor+1)*autoStep-now) :
    remaining/Number(el("speed").value);
  rate=auto ? remaining/Math.max(1,delay) : Number(el("speed").value);
  const nav=navigation;
  playTimer=setTimeout(async ()=>{
    if (!playing || navigation!==nav) return;
    if (delay>2147483647){scheduleStep(false); return}
    // 촘촘한 기록에서는 조회와 렌더링 중 흐른 시간까지 다음 표시 시점에 반영한다.
    let cursor=shown.cursor+1;
    if (auto){
      const due=firstCursor+Math.floor((performance.now()-autoStart)/autoStep);
      cursor=Math.min(replayEnd,Math.max(cursor,due));
    }
    await seek(cursor,true);
    if (playing && navigation===nav+1 && shown.cursor===cursor) scheduleStep(true);
    else if (navigation===nav+1){playing=false; desired=shown.cursor; controls()}
  },Math.min(delay,2147483647));
}
el("speed").onchange=()=>scheduleStep(false);
el("play").onclick=async ()=>{
  clearTimeout(playTimer);
  following=false;
  if(playing){
    navigation++; historyBusy=false; desired=shown.cursor; playing=false;
  } else {
    playing=true; replayEnd=latest.cursor;
    firstCursor=shown.cursor>=replayEnd ? 1 : shown.cursor;
    autoStart=performance.now();
    autoStep=Math.min(1500,24000/Math.max(1,replayEnd-1));
    const nav=navigation;
    if(shown.cursor!==firstCursor || historyBusy){
      await seek(firstCursor,true);
      if(navigation!==nav+1) return;
      if(shown.cursor!==firstCursor) playing=false;
    }
    scheduleStep(true);
  }
  controls();
};
setInterval(showElapsed,1000);
window.addEventListener("offline",()=>status("오프라인 · 연결 대기"));
window.addEventListener("online",()=>{status("재연결 중");poll()});
setInterval(poll,1500);
setInterval(loadCatalog,3000);
loadCatalog();
function portfolioViews(rows){
  const features=rows.flatMap(p=>p.portfolios || []);
  const visible=features.length || rows.some(p=>p.team_registered!==undefined || p.work?.length ||
    p.portfolio_error || p.archive_error || p.error && p.error!=="database_missing");
  el("portfolioViews").hidden=!visible;
  if (!visible) return;
  const byId=new Map(rows.map(p=>[p.registry_id || p.project,p]));
  const rowsNode=el("portfolioRows");
  const expanded=new Set([...rowsNode.querySelectorAll("details[open][data-note]")].map(d=>d.dataset.note));
  function noteRow(title,n,key){
    const panel=node("details",undefined,"portfolio-note");
    panel.dataset.note=key;
    panel.open=expanded.has(key);
    const source=[n.note_id,"v"+(n.version ?? "미확인"),n.actor || n.lead].filter(Boolean).join(" · ");
    const status=n.review_status || n.submission_status || n.status || "미확인";
    panel.append(node("summary",title+" · "+source+" · "+status));
    panel.append(node("p",n.observation || "본문 미확인"));
    const values=node("dl");
    const validation={fact:"검증 사실",hypothesis:"가설"}[n.validation];
    const fields=[["조건",n.conditions],["한계",n.limitations],["검증 구분",validation],
      [n.confirmed_at ? "확정 시각" : "작성 시각",n.confirmed_at || n.created_at],
      ["제출 시각",n.submitted_at],["중앙 후보 PR",n.url],["제출 커밋",n.submission_commit],
      ["연결 노트",n.delivery_note_id && (n.delivery_note_id+" · v"+(n.delivery_version ?? "미확인"))]];
    if (n.source_commit) fields.push(["원본 커밋",n.source_commit]);
    for (const [label,value] of fields){
      const datum=node("dd",value || "미확인");
      if (label==="중앙 후보 PR" && value){
        const link=node("a",value);
        link.href=value;
        datum.replaceChildren(link);
      }
      values.append(node("dt",label),datum);
    }
    panel.append(values);
    return panel;
  }
  function memberRow(f,m){
    const p=byId.get(m.project_id), work=p?.work?.find(w=>w.goal_id===m.goal_id);
    const delivered=work?.delivery, merge=f.merges[m.project_id] || {}, change=m.change;
    const archiveReason={codex_archive_permission_denied:"Codex 역할 세션에서 명령 실행 권한 거부",
      claude_archive_permission_denied:"Claude 역할 세션에서 명령 실행 권한 거부",
      native_archive_tool_result_unconfirmed:"배정 세션의 명령 실행 결과 미확인",
      native_archive_action_receipt_missing:"프로젝트 상태 변경 후 배정 세션의 실행 기록 미확인"};
    const stage=archiveReason[merge.reason] || merge.reason || (f.verification.status==="passed" ? "병합 대기" : "조합 검증");
    const box=node("section",undefined,"card");
    const a=m.authority;
    const authority={confirmed:"제품 PR 아카이빙 승인 확인",mismatch:"제품 PR 승인 또는 배정 불일치",unconfirmed:"제품 PR 승인 미확인"};
    box.append(node("h3",(work?.title || m.goal_id)+" · "+m.task_id),
      node("p",m.project_id+" · "+m.head_ref+" → "+change.target_ref+" · 리드 "+m.lead),
      node("p","제품 PR "+change.repository+" #"+change.pr_id+" · "+(merge.merge_sha || "병합 SHA 대기")),
      node("p",authority[a.approval]+" · 현재 상태 "+(a.status || "미확인")),
      node("p","조합 검증 "+f.verification.status+" · "+m.head_sha+" · "+(m.version || "")),
      node("p",merge.merge_sha ? "병합 확인 · "+merge.merge_sha : stage+(merge.session ? " · "+merge.session : "")));
    if (m.next) box.append(node("p",
      ["다음 행동 "+m.next.action,m.next.owner,m.next.reason,
        m.next.waiting_for?.length && "선행 반영 대기 "+m.next.waiting_for.join(", ")].filter(Boolean).join(" · ")));
    if (p?.goals?.includes(m.goal_id)) box.append(goalLink(p.project,m.goal_id));
    box.append(details("승인과 실행 근거",[
      "대상 기준 SHA "+(change.base_sha || "미확인"),
      "인수 SHA "+(a.accepted_sha || "미확인"),"독립 검증 SHA "+(a.verified_sha || "미확인"),
      "정리 "+(a.cleanup || merge.archive_status || "미확인"),a.pr_url].filter(Boolean).join(" · ")));
    const release=f.releases[m.project_id];
    box.append(node("p","패키지 "+release.status+" "+(release.version || "")+" "+(release.evidence_ref || "")));
    if (p?.error) box.append(node("p","조회 실패 · "+p.error+" · 연결 복구 후 재조회"));
    if (delivered?.completion_note?.note_id) box.append(noteRow("리드 완료 노트",delivered.completion_note,
      f.feature_id+"/"+m.project_id+"/"+delivered.completion_note.note_id));
    return box;
  }
  const grouping=el("groupBy").value;
  const items=[];
  function goalLink(project,goal){
    const link=node("a","목표 실행 기록");
    link.href="?"+new URLSearchParams({project,goal});
    return link;
  }
  if (grouping==="feature") {
    for (const f of features){
      items.push(node("h2",f.feature_id),node("p",f.contract+" · "+f.criteria.join(" / ")),
        node("p","의존 순서 "+f.members.map(m=>m.project_id).join(" → ")),
        node("p",[f.merge_status, f.owner,"정본 "+f.storage_project_id].filter(Boolean).join(" · ")));
      const owner=byId.get(f.owner_project_id);
      if (owner?.goals?.includes(f.owner_goal_id)) items.push(goalLink(owner.project,f.owner_goal_id));
      f.members.forEach(m=>items.push(memberRow(f,m)));
      (f.combination_notes || []).forEach(n=>items.push(noteRow("조합 노트",n,f.feature_id+"/"+n.note_id)));
    }
    if (!features.length) items.push(node("p","등록된 상위 기능 없음"));
  } else {
    for (const p of rows){
      items.push(node("h2",p.name || p.project));
      if (p.error && p.error!=="database_missing") items.push(node("p","조회 실패 · "+p.error));
      if (p.archive_error) items.push(node("p","작업 배정 조회 실패 · "+p.archive_error));
      if (p.portfolio_error) items.push(node("p","포트폴리오 조회 실패 · "+p.portfolio_error));
      for (const w of p.work || []){
        items.push(node("p",w.title+" · "+w.goal_id+" · "+(w.delivery?.feature_branch || w.branch || "브랜치 미기록")+
          " → "+(w.delivery?.target_branch || w.base || "대상 미기록")+
          " · 리드 "+(w.lead || w.archive_coordinator || "미기록")+" · "+(w.status || "진행 중")));
        if (p.goals.includes(w.goal_id)) items.push(goalLink(p.project,w.goal_id));
        if (w.assignment?.status==="review_required") items.push(node("p",
          ["배정 확인 필요",w.archive_coordinator,w.worktree,w.assignment.recorded_ref,w.assignment.observed_ref,
            ...w.assignment.conflicts].filter(Boolean).join(" · ")));
        if (w.last_result) items.push(node("p",
          ["마지막 기록",w.last_result.kind,w.last_result.occurred_at,
            w.last_result.target_sha || w.last_result.merge_sha].filter(Boolean).join(" · ")));
        for (const a of w.actions || []) items.push(node("p",
          ["다음 행동 "+a.action,a.owner,a.reason].filter(Boolean).join(" · ")));
        const product=w.delivery?.product_pr;
        if (product) items.push(node("p","제품 PR #"+product.number+" · "+product.status+
          " · "+(product.merge_sha || "병합 대기")+" "+(product.url || "")));
        if (!product && !w.changes.length) items.push(node("p","제품 PR 기록 없음"));
        const receipt=w.delivery?.verification_evidence;
        const verified=(receipt?.sha && receipt.exit_code===0 && receipt.sha===w.delivery?.verified_sha &&
          receipt.sha===product?.merge_sha && w.delivery?.verified_by) ||
          (w.archive?.verified_head && w.archive.verified_head===w.archive.integrated);
        if (verified) items.push(node("p","기록된 검증 SHA · "+(receipt?.sha || w.archive.verified_head)));
        const completion=w.delivery?.completion_note;
        if (completion?.note_id){
          items.push(noteRow("리드 완료 노트",{lead:w.lead,...completion},p.project+"/"+completion.note_id));
        }
        for (const c of w.changes) items.push(node("p","제품 PR "+c.repository+" #"+c.pr_id+" · "+c.status+" "+(c.merge_sha || "")));
        for (const n of w.worker_notes) items.push(details("워커 협업 노트 "+n.note_id,
          [n.actor,n.time,n.body].filter(Boolean).join(" · ")));
      }
      for (const a of p.archives || []){
        const w=p.work?.find(w=>w.goal_id===a.task_id);
        const direct=a.archive.integrated && !w?.delivery && !w?.changes?.length;
        items.push(node("p",[a.task_id,a.archive.state,a.archive.last_error,
          direct ? "직접 통합 · 제품 PR 없음" : "",a.archive.integrated,a.archive.knowledge_status].filter(Boolean).join(" · ")));
        if (a.archive.pending_candidates?.length) items.push(details("남은 지식 후보",
          a.archive.pending_candidates.map(c=>c.candidate_path+" "+c.candidate_sha256).join("\n")));
      }
      for (const f of features) for (const m of f.members) if (m.project_id===(p.registry_id || p.project)){
        items.push(node("h3","상위 기능 "+f.feature_id),memberRow(f,m));
      }
    }
  }
  rowsNode.replaceChildren(...items);
}
el("groupBy").onchange=()=>portfolioViews(catalog);
