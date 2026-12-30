/* Fixed opening-window gauge, separate from rolling-15-minute performance. */
(()=>{
'use strict';
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pct=x=>x==null||!Number.isFinite(Number(x))?'—':Number(x).toFixed(1)+'%';
const integer=x=>Number.isFinite(Number(x))?Math.max(0,Math.trunc(Number(x||0))):0;
const names={all:'כל הדגימות',positive_momentum:'מומנטום חיובי',moderate_momentum:'עלייה מוקדמת 0.2%–1.5%',momentum_liquid:'מומנטום מתון + מחזור כספי',near_high:'מומנטום מתון + קרוב לשיא'};
let busy=false, data=null, failed=false;
function mount(){
 if(!document.getElementById('opening15-css')){
  const s=document.createElement('style');s.id='opening15-css';s.textContent='.o15{direction:rtl;margin:14px 0;padding:16px}.o15 h3{margin:0;font-size:19px}.o15-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}.o15-main{display:flex;align-items:center;flex-wrap:wrap;gap:18px;margin-top:16px}.o15-ring{width:120px;height:120px;border-radius:50%;display:grid;place-items:center;background:conic-gradient(#49cca2 var(--p),var(--line,#34434a) 0);position:relative;flex:none}.o15-ring:before{content:"";position:absolute;inset:9px;border-radius:50%;background:var(--card,#14212a)}.o15-ring b{position:relative;font-size:27px;direction:ltr}.o15-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(115px,1fr));gap:9px;flex:1;min-width:165px}.o15-kpi{border:1px solid var(--line,#34434a);border-radius:11px;padding:10px}.o15-kpi b{display:block;font-size:22px}.o15-kpi small,.o15-note{color:var(--muted,#a2adb7);font-size:12px;line-height:1.6}.o15-note{margin:9px 0}.o15 details{margin-top:12px}.o15 summary{cursor:pointer;font-weight:600}.o15 table{width:100%;font-size:12px;border-collapse:collapse;margin-top:9px}.o15 td,.o15 th{text-align:right;padding:7px 5px;border-bottom:1px solid var(--line,#34434a);white-space:normal}.o15-scroll{overflow-x:auto}.o15-bars{display:flex;align-items:center;gap:5px;overflow-x:auto;min-height:76px;padding:5px 0}.o15-bar{display:flex;flex-direction:column;align-items:center;min-width:28px;gap:4px;flex:1}.o15-bar i{width:14px;background:#49cca2;border-radius:4px 4px 0 0;display:block}.o15-bar small{font-size:9px;color:var(--muted,#a2adb7)}';document.head.append(s);
 }
 for(const page of ['home','day']){
  const host=document.getElementById('page-'+page);
  if(!host||document.getElementById('opening15-'+page))continue;
  const panel=document.createElement('section');panel.id='opening15-'+page;panel.className='card o15';
  panel.innerHTML='<div class="o15-head"><h3>הצלחה ב־15 הדקות הראשונות</h3><button type="button" class="btn btn-secondary">רענון</button></div><p class="o15-note">09:30–09:45 ניו יורק · לפי שעון הבורסה</p><div class="o15-body" aria-live="polite">טוען מחקר פתיחה…</div>';
  panel.querySelector('button').addEventListener('click',refresh);
  const after=page==='home'?(host.querySelector('#marketIndexGrid')||host.querySelector('.section-head')):host.querySelector('.section-head');
  if(after)after.after(panel);else host.prepend(panel);
 }
}
function kpi(label,m){return '<div class="o15-kpi"><small>'+esc(label)+'</small><b>'+pct(m?.success_pct)+'</b><small>'+integer(m?.wins)+' / '+integer(m?.samples)+' נמדדו</small></div>';}
function display(){
 for(const el of document.querySelectorAll('.o15-body')){
  if(!data?.available){el.textContent=failed?'מחקר הפתיחה אינו זמין כרגע; לא מוצג ערך לא מאומת.':'טוען מחקר פתיחה…';continue;}
  const useSip=Number(data.sip?.metric?.samples)>0, main=useSip?data.sip:data;
  const m=main.metric||{},r=data.research||{},days=main.daily||[];
  const value=m.success_pct==null?0:Math.max(0,Math.min(100,Number(m.success_pct)));
  const bars=days.slice(-15).map(d=>{const p=d.cumulative?.success_pct;return '<div class="o15-bar" title="'+esc(d.date)+' · '+pct(p)+' · '+integer(d.cumulative?.samples)+' מדידות"><i style="height:'+(p==null?0:Math.max(2,Number(p)*.55))+'px;opacity:'+(p==null?0:1)+'"></i><small>'+esc(String(d.date).slice(5))+'</small></div>'}).join('');
  const candidates=data.latest_candidates||[];
  const latestDate=candidates[0]?.trade_date;
  const shortlist=candidates.filter(c=>c.trade_date===latestDate);
  el.innerHTML='<div class="o15-main"><div class="o15-ring" role="img" aria-label="אחוז הצלחה ברבע הראשון '+pct(m.success_pct)+'" style="--p:'+value+'%"><b>'+pct(m.success_pct)+'</b></div><div class="o15-kpis">'+kpi('רשימות לפני פתיחה · '+(useSip?'SIP':'IEX'),m)+kpi('עלייה של 1% לפחות',{...m,success_pct:m.target1_pct,wins:m.target1_hits})+kpi('אותות חיזוי בלבד',main.predictive)+'</div></div>'+
   '<div class="o15-note">נבדקו '+integer(m.samples)+' מתוך '+integer(m.signals)+' מועמדויות ב־'+integer(main.measured_sessions)+' ימי מסחר (מתוך '+integer(main.sessions)+' עם רשימה שמורה). '+integer(main.pending_rows)+' ממתינים להשלמה, '+integer(main.missing_exact_rows)+' ללא מחיר מדידה מדויק. הצלחה = מחיר סיום הרבע גבוה ממחיר פתיחת הרבע, לפני עלויות. רשימות מעקב אינן פקודות מסחר.</div>'+
   (bars?'<div class="o15-note">עקומת הצלחה מצטברת · עד 15 ימי תצפית אחרונים</div><div class="o15-bars">'+bars+'</div>':'')+
   '<div class="o15-note">'+(data.processing?.last_error?'עדכון נתוני שוק נכשל זמנית; המדידות הקיימות נשמרו.':data.processing?.sip_error?'SIP לא זמין כרגע; מדידות IEX מוצגות בנפרד.':data.processing?.processing?'מתבצעת השלמת נתונים היסטוריים…':'מקור המדידה: '+(useSip?'SIP מאוחד (היסטורי)':'IEX')+' · '+integer(data.lookback_calendar_days)+' ימים קלנדריים')+'</div>'+
   '<details><summary>מחקר הפתיחה והשוואת תנאים</summary><div class="o15-kpis">'+kpi('רשימת 09:25',main.preopen_0925)+kpi('גיבוי רשימת 08:00',main.fallback_0800)+kpi('רשימות מעקב',main.watch)+kpi('השוואה מול IEX (זמין בזמן אמת)',data.metric)+'</div>'+
   '<p class="o15-note">השוואה היסטורית על IEX (כמו המקור החי): מידע עד 09:35, מחיר כניסה ב־09:37, יציאה ב־09:45; אומדן עלות הלוך־חזור 0.20%. חלוקה לפי תאריכים: '+integer(r.train_days?.length)+' ימי אימון ו־'+integer(r.holdout_days?.length)+' ימי אימות. המחקר לא משנה את השיטה הפעילה ולא מבטיח ביצועים.</p>'+
   '<div class="o15-scroll"><table><thead><tr><th>תנאי</th><th>אימון</th><th>אימות (מדידות)</th><th>ממוצע באימות</th></tr></thead><tbody>'+((r.rules||[]).map(q=>'<tr><td>'+esc(names[q.rule]||q.rule)+'</td><td>'+pct(q.train?.success_pct)+'</td><td>'+pct(q.holdout?.success_pct)+' ('+integer(q.holdout?.samples)+')</td><td>'+pct(q.holdout?.mean_return_pct)+'</td></tr>').join(''))+'</tbody></table></div>'+
   '<p class="o15-note">מועמדות שננעלו בזמן אמת בחלון הפתיחה: '+integer(data.live?.samples)+' מדידות, '+pct(data.live?.success_pct)+' אחרי אומדן עלות. '+(shortlist.length?'תצפית אחרונה '+esc(latestDate)+': '+shortlist.map(c=>esc(c.ticker)).join(', '):'לא קיימת עדיין רשימת איתות מוקדם שמורה.')+'</p>'+
   '<div class="o15-scroll"><table><thead><tr><th>מניה מובילה ברבע הראשון ('+(useSip?'SIP':'IEX')+')</th><th>תאריך</th><th>עלייה</th></tr></thead><tbody>'+(((main.research||r).top_opening_gainers||[]).map(x=>'<tr><td>'+esc(x.ticker)+'</td><td>'+esc(x.trade_date)+'</td><td>'+pct(x.opening_return_pct)+'</td></tr>').join(''))+'</tbody></table></div></details>';
 }
}
async function refresh(){
 if(busy)return;busy=true;mount();
 try{const response=await fetch('/api/learning/opening15',{cache:'no-store'});if(!response.ok)throw new Error(String(response.status));data=await response.json();failed=!data.available;}
 catch{data=null;failed=true}finally{busy=false;display()}
}
function start(){mount();refresh();setInterval(()=>{if(document.visibilityState==='visible')refresh()},60000);}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
})();
