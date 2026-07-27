const $=s=>document.querySelector(s);let lastCandidateCount=0;
$('#capture-list').insertAdjacentHTML('beforebegin','<div class="comparison-controls"><label>現在画像<select id="science-capture"></select></label><label>参照画像<select id="reference-capture"></select></label><button id="compare-captures">WCS位置合わせ・差分生成</button><small>赤は現在画像で明るくなった箇所、青は参照画像で明るかった箇所です</small></div><div id="track-list"></div><div id="comparison-list"></div>');
setInterval(()=>{$('#clock').textContent=new Date().toISOString().slice(11,19)},1000);
async function api(path,options){const r=await fetch(path,options);const j=await r.json();if(!r.ok)throw Error(j.error||'Request failed');return j}
function updateAlp(s){
 const alp=s.alp||{online:false,connected:false,message:'状態不明',telemetry:{}},t=alp.telemetry||{};
 const status=$('#alp-status'),live=$('#live-image'),placeholder=$('#live-placeholder');
 status.textContent=`${alp.message}${alp.connected?` / DEVICE ${alp.device}`:''}`;
 status.className=`connection ${alp.connected?'connected':alp.online?'waiting':'demo'}`;
 $('#scope-state').textContent=alp.message;
 $('#capture-current').disabled=!alp.connected||t.is_stacking;
 $('#stop-capture').disabled=!alp.connected||!t.is_stacking;
 const solved=t.solved_ra_hours!=null&&t.solved_dec_deg!=null?`${Number(t.solved_ra_hours).toFixed(4)}h / ${Number(t.solved_dec_deg).toFixed(4)}°`:'—';
 $('#alp-telemetry').innerHTML=[
  ['対象',t.target||'—'],['追尾',t.tracking===true?'ON':t.tracking===false?'OFF':'—'],
  ['スタック',t.is_stacking?'撮影中':t.stack_state||'idle'],['採用',`${t.stacked_frames||0}枚`],
  ['除外',`${t.dropped_frames||0}枚`],['露出',t.exposure_seconds?`${t.exposure_seconds}秒`:'—'],
  ['実座標',solved],['最終画像',t.last_image||'—'],['状態',t.error||'正常']
 ].map(([k,v])=>`<span><small>${k}</small><b>${v}</b></span>`).join('');
 if(s.mode==='alp'&&alp.online){if(!live.src)live.src='/api/alp/live';live.hidden=false;placeholder.hidden=true}
 else{live.removeAttribute('src');live.hidden=true;placeholder.hidden=false}
}
async function refresh(){
 const [s,cs,es,ms,ks,captures,comparisons,tracks,tns]=await Promise.all([api('/api/state'),api('/api/candidates'),api('/api/events'),api('/api/missions'),api('/api/catalog'),api('/api/captures'),api('/api/comparisons'),api('/api/residual-tracks'),api('/api/catalog/status')]);
 $('#stage').textContent=s.stage;updateAlp(s);$('#progress').textContent=s.progress+'%';$('#bar').style.width=s.progress+'%';$('#run').disabled=s.running;$('#run').textContent=s.running?'観測シーケンス実行中…':'観測を開始 →';$('#mode').textContent=s.mode.toUpperCase();$('#found').textContent=cs.length;$('#review').textContent=s.counts.review||0;$('#observed').textContent=es.some(e=>e.title==='自動撮影'||e.title==='現在位置で撮影開始')?1:0;
 $('#events').innerHTML=es.slice(0,5).map(e=>`<div class="event"><time>${e.at.slice(11,19)}</time><div><b>${e.title}</b><small>${e.detail}</small></div></div>`).join('');
 $('#safety').innerHTML=s.safety.checks.map(c=>`<span class="${c.safe?'safe':'unsafe'}">${c.safe?'✓':'!'} ${c.name} ${c.detail}</span>`).join('');
 $('#last-mission').textContent=ms.length?`前回: ${ms[0].target} / ${ms[0].status}`:'観測履歴なし';
 $('#capture-list').innerHTML=captures.length?captures.map(c=>{const a=c.header._analysis||{};return `<article class="capture-card"><img src="${c.preview_url}" alt="${c.target||'Seestar'}のFITSプレビュー"><div><span class="candidate-id">DEVICE ${c.device}${c.is_reference?' / REFERENCE':''}</span><h4>${c.target||'名称未設定'}</h4><p>${c.width}×${c.height}・${c.channels}ch・${(c.bytes/1024/1024).toFixed(1)} MB・${c.header.STACKCNT||1}枚スタック</p><p>RA ${c.header.RA??'—'}° / Dec ${c.header.DEC??'—'}°・${c.header.EXPTIME??c.header.EXPOSURE??'—'}秒・${c.header.FILTER||'—'}</p><p>点源 ${a.sources??'—'}・線状候補 ${a.trail_candidates??'—'}・${a.usable===false?'品質注意':'解析可能'}</p><small>${c.captured_at}</small><small>${c.remote_path}</small><div class="capture-actions"><a class="fits-download" href="${c.fits_url}">元FITSをダウンロード</a>${c.is_reference?'<span class="chip">参照画像</span>':`<button onclick="setReference(${c.id})">参照に設定</button>${c.reference_capture_id?`<button onclick="compareReference(${c.id})">正式参照と差分</button>`:''}`}</div></div></article>`}).join(''):'<div class="empty"><span>▧</span><p>取り込み画像はありません</p></div>';
 const options=captures.map(c=>`<option value="${c.id}">#${c.id} ${c.target||'名称未設定'} / ${c.header.STACKCNT||1}枚</option>`).join('');
 if($('#science-capture').options.length!==captures.length)$('#science-capture').innerHTML=options;
 if($('#reference-capture').options.length!==captures.length){$('#reference-capture').innerHTML=options;if(captures.length>1)$('#reference-capture').selectedIndex=1}
 $('#compare-captures').disabled=captures.length<2;
 $('#comparison-list').innerHTML=comparisons.map(c=>{const m=c.metrics,k=m.classification_counts||{};return `<article class="comparison-card"><img src="${c.preview_url}" alt="WCS位置合わせ済み差分画像"><div><span class="candidate-id">DIFFERENCE #${c.id}</span><h4>${c.science_target||'現在画像'} − ${c.reference_target||'参照画像'}</h4><p>位置補正 X ${m.offset_x}px / Y ${m.offset_y}px・有効領域 ${(m.valid_fraction*100).toFixed(1)}%</p><p>未知点像 ${m.point_residuals??m.candidates}件・参照星残差 ${k.reference_source_residual||0}件・線状跡 ${k.linear_artifact||0}件・位置合わせ残差 ${k.subtraction_residual||0}件・単一画素 ${k.single_pixel||0}件</p><p>${m.review_eligible?`レビュー候補 ${m.candidates}件`:`レビュー対象外（現在画像が${m.stack_count||1}枚スタック）`}・残差ノイズ ${m.residual_noise}</p><small>${c.created_at}</small></div></article>`}).join('');
 const persistent=tracks.filter(t=>t.persistent);
 $('#track-list').innerHTML=`<div class="track-summary"><b>独立撮影での再現候補 ${persistent.length}件</b><span>追跡中 ${tracks.length}件</span><small>${persistent.length?'同じ座標で2回以上検出':'再現する未知点源はありません'}</small></div>`+persistent.map(t=>`<article class="residual-track"><b>RA ${t.ra}° / Dec ${t.dec>=0?'+':''}${t.dec}°</b><span>${t.observations}回で再現・最大S/N ${t.max_snr}</span><button onclick="promoteTrack(${t.reference_capture_id},${t.ra},${t.dec})">レビュー候補へ</button></article>`).join('');
 $('#catalog-list').innerHTML=ks.slice(0,8).map(k=>`<span>${k.name} · ${k.kind} · ${k.ra.toFixed(4)}°, ${k.dec.toFixed(4)}° · ${k.match_radius_arcsec}″</span>`).join('')||'<small>ローカルキャッシュは空です</small>';
 const last=tns.last_sync,lastText=!last?'同期履歴なし':last.status==='completed'?`最終同期 ${last.imported}件 · ${last.finished_at}`:last.status==='running'?'同期中':`最終同期失敗 · ${last.error||'詳細なし'}`;
 $('#tns-status').className=`tns-status ${tns.configured?'ready':'missing'} ${last?.status||''}`;
 $('#tns-status').innerHTML=`<span>● ${tns.configured?`TNS Bot接続設定済み · ${tns.bot_name}`:'TNS Bot未設定'}</span><small>${lastText}</small><b>報告自動送信 OFF</b>`;
 if(cs.length)$('#candidates').innerHTML=cs.map(c=>`<article class="candidate-card"><div class="candidate-top"><div><span class="candidate-id">${c.id}</span><h4>${c.target} 付近</h4><p>RA ${c.ra.toFixed(4)}° / Dec ${c.dec>=0?'+':''}${c.dec.toFixed(4)}° ・ ${c.magnitude>0?`${c.magnitude.toFixed(1)} mag`:'測光未実施'} ・ S/N ${c.snr>999?'>999':c.snr}</p></div><div class="score">${c.score}<small>/100</small></div></div><p>${c.reason}</p><div class="chips">${c.checks.map(x=>`<span class="chip ${x.state}">${x.name}: ${x.detail}</span>`).join('')}</div><div class="actions">${c.status==='review'?`${c.magnitude<=0?`<button onclick="photometry('${c.id}')">測光値を記録</button>`:`<button class="approve" onclick="review('${c.id}','approve')">承認する</button>`}<button onclick="review('${c.id}','hold')">保留</button><button onclick="review('${c.id}','reject')">除外</button>`:c.status==='approved'?`<button class="approve" onclick="report('${c.id}')">報告下書きを表示</button><span class="chip">承認済み</span>`:`<span class="chip warn">除外済み</span>`}</div></article>`).join('');
 lastCandidateCount=cs.length;
}
$('#run').onclick=async()=>{try{const plan={target:$('#target').value,ra:$('#ra').value,dec:$('#dec').value,exposure:$('#exposure').value,frames:$('#frames').value};await api('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(plan)});refresh()}catch(e){alert(e.message)}};
$('#capture-current').onclick=async()=>{try{await api('/api/alp/capture-current',{method:'POST'});refresh()}catch(e){alert(e.message)}};
$('#stop-capture').onclick=async()=>{try{await api('/api/alp/stop-capture',{method:'POST'});refresh()}catch(e){alert(e.message)}};
$('#import-last').onclick=async()=>{const button=$('#import-last');try{button.disabled=true;button.textContent='FITS取り込み中…';await api('/api/alp/import-last',{method:'POST'});await refresh()}catch(e){alert(e.message)}finally{button.disabled=false;button.textContent='最新FITSを取り込む'}};
$('#compare-captures').onclick=async()=>{const button=$('#compare-captures');try{button.disabled=true;button.textContent='差分生成中…';await api('/api/comparisons',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({science_id:$('#science-capture').value,reference_id:$('#reference-capture').value})});await refresh()}catch(e){alert(e.message)}finally{button.disabled=false;button.textContent='WCS位置合わせ・差分生成'}};
$('#add-catalog').onclick=async()=>{try{const value={name:$('#cat-name').value,kind:$('#cat-kind').value,ra:$('#cat-ra').value,dec:$('#cat-dec').value,match_radius_arcsec:$('#cat-radius').value};await api('/api/catalog',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(value)});$('#cat-name').value='';refresh()}catch(e){alert(e.message)}};
async function syncCatalog(source){try{const value={source,ra:$('#ra').value,dec:$('#dec').value,radius_arcmin:15};const result=await api('/api/catalog/sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(value)});alert(`${source.toUpperCase()}から${result.imported}件を同期しました`);refresh()}catch(e){alert(e.message)}}
async function review(id,action){await api(`/api/candidates/${id}/review`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action})});refresh()}
async function setReference(captureId){try{await api('/api/references',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({capture_id:captureId})});refresh()}catch(e){alert(e.message)}}
async function compareReference(captureId){try{await api(`/api/captures/${captureId}/compare-reference`,{method:'POST'});refresh()}catch(e){alert(e.message)}}
async function promoteTrack(referenceId,ra,dec){try{await api('/api/residual-tracks/promote',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reference_id:referenceId,ra,dec})});refresh()}catch(e){alert(e.message)}}
async function photometry(id){const value=prompt('測光値（mag）を入力してください。校正・測光系の確認が必要です。');if(value===null)return;try{await api(`/api/candidates/${id}/photometry`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({magnitude:value})});refresh()}catch(e){alert(e.message)}}
async function report(id){try{const j=await api(`/api/report/${id}`),p=j.preflight||{checks:[],blocking_count:0};$('#dialog-body').innerHTML=`<p class="eyebrow">TNS DISCOVERY REPORT — DRAFT ONLY</p><h3>提出前レビュー</h3><p class="preflight-summary">${p.ready?'提出準備完了':`不足項目 ${p.blocking_count}件 — 送信不可`}</p><div class="preflight-checks">${p.checks.map(c=>`<span class="${c.ready?'ready':'blocked'}">${c.ready?'✓':'!'} ${c.label}</span>`).join('')}</div><pre>${JSON.stringify(j,null,2)}</pre>`;$('#dialog').showModal()}catch(e){alert(e.message)}}
$('#live-image').onerror=()=>{const live=$('#live-image'),placeholder=$('#live-placeholder');live.hidden=true;placeholder.hidden=false;placeholder.querySelector('b').textContent='ライブ画像を取得できません'};
refresh();setInterval(refresh,1500);
