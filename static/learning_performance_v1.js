/* Read-only actual forward results, independently refreshed across stock tabs. */
(()=>{
'use strict';
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pct=x=>x==null||!Number.isFinite(Number(x))?'—':Number(x).toFixed(1)+'%';
let data=null,loading=false,loaded=0,failed=false;
const modes=[['day','מסחר יומי'],['long','השקעות לטווח ארוך']];
function mount(){
  if(!document.getElementById('lp-style')){
    const style=document.createElement('style');style.id='lp-style';style.textContent=
      '.lp-panel{margin:12px 0 16px;padding:16px;direction:rtl}.lp-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:8px;margin:12px 0}.lp-kpi{padding:10px;border:1px solid var(--line,#34434a);border-radius:12px;min-width:0}.lp-kpi b{display:block;font-size:24px;color:var(--text,#ddd)}.lp-kpi small{display:block;color:var(--muted,#9aaab4);font-size:12px}.lp-chart{width:100%;height:235px;display:block}.lp-note{font-size:12px;color:var(--muted,#a8b5bc);line-height:1.6;margin:8px 0}.lp-legend{font-size:12px;display:flex;flex-wrap:wrap;gap:12px;margin:8px 0}.lp-panel h3{margin:0 0 8px}.lp-panel table{font-size:12px;width:100%;border-collapse:collapse}.lp-panel td,.lp-panel th{text-align:right;padding:6px;border-bottom:1px solid var(--line,#34434a)}.lp-detail{margin-top:8px}.lp-detail summary{cursor:pointer;font-weight:bold}.lp-refresh{font-size:12px;padding:5px 9px}.lp-head{display:flex;justify-content:space-between;align-items:center;gap:8px}.lp-chart text{font-size:10px;fill:#9aaab4}';
    document.head.append(style);
  }
  for(const [mode] of modes){
    const page=document.getElementById('page-'+mode);
    if(!page||document.getElementById('lp-'+mode))continue;
    const panel=document.createElement('section');panel.id='lp-'+mode;panel.className='card lp-panel';
    panel.innerHTML='<div class="lp-head"><h3>מדד הצלחת השיטה</h3><button class="btn btn-secondary lp-refresh" type="button">רענון</button></div><div class="lp-content" aria-live="polite"><div class="lp-note">טוען תוצאות שנשמרו…</div></div>';
    panel.querySelector('button').addEventListener('click',()=>refresh(true));
    const header=page.querySelector('.section-head');
    if(header)header.after(panel);else page.prepend(panel);
  }
}
function kpi(title,m,extra=''){
  return '<div class="lp-kpi"><small>'+esc(title)+'</small><b>'+pct(m?.success_pct)+'</b><small>'+Number(m?.samples||0)+' מתוך '+Number(m?.signals||0)+' שנמדדו'+(extra?' · '+esc(extra):'')+'</small></div>';
}
function chart(points,mode,target=true){
  const W=360,H=225,L=41,R=12,T=15,B=37,P=W-L-R,Q=H-T-B;
  const valid=points.filter(p=>p?.cumulative?.success_pct!=null);
  if(!valid.length)return '<div class="lp-note">אין עדיין תוצאות מאומתות לגרף. לא מוצג מידע מדומה.</div>';
  const x=i=>L+(points.length===1?P/2:P*i/(points.length-1)),y=value=>T+(100-value)*Q/100;
  let svg='<svg class="lp-chart" viewBox="0 0 '+W+' '+H+'" role="img" aria-label="גרף אחוז הצלחה לאורך זמן" xmlns="http://www.w3.org/2000/svg">';
  for(const v of [0,25,50,75,100])svg+='<line x1="'+L+'" y1="'+y(v)+'" x2="'+(W-R)+'" y2="'+y(v)+'" stroke="#77858c" opacity=".25"/><text x="'+(L-5)+'" y="'+(y(v)+3)+'" text-anchor="end">'+v+'%</text>';
  if(target)svg+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y(70)+'" y2="'+y(70)+'" stroke="#dca54b" stroke-dasharray="4 4"/>';
  const lanes=mode==='day'?[['cumulative','#6db9ff'],['rolling','#48d8a8']]:[['cumulative','#6db9ff']];
  for(const [key,color] of lanes){
    let d='',connected=false,last=null;
    points.forEach((p,i)=>{const v=p[key]?.success_pct;if(v==null||!Number.isFinite(Number(v))){connected=false;return}d+=(connected?' L':' M')+x(i)+' '+y(Number(v));connected=true;last=[x(i),y(Number(v)),p]});
    svg+='<path d="'+d+'" stroke="'+color+'" stroke-width="2.3" fill="none" stroke-linejoin="round"/>';
    if(last)svg+='<circle cx="'+last[0]+'" cy="'+last[1]+'" r="3.5" fill="'+color+'"><title>'+esc(last[2].date)+' · '+pct(last[2][key].success_pct)+' · '+last[2][key].samples+' מדידות</title></circle>';
  }
  for(const i of [...new Set([0,Math.floor((points.length-1)/2),points.length-1])]){
    svg+='<text x="'+x(i)+'" y="'+(H-12)+'" text-anchor="'+(i===0?'start':i===points.length-1?'end':'middle')+'">'+esc(points[i].date)+'</text>';
  }
  return svg+'</svg><div class="lp-legend"><span style="color:#6db9ff">● מצטבר</span>'+(mode==='day'?'<span style="color:#48d8a8">● 20 ימי תצפית אחרונים</span><span style="color:#dca54b">┄ יעד 70%</span>':'')+'</div>';
}
function render(mode){
  const el=document.querySelector('#lp-'+mode+' .lp-content');if(!el)return;
  if(!data?.available){el.innerHTML='<div class="lp-note">'+(failed?'נתוני הלמידה אינם זמינים כרגע. נסה לרענן.':'טוען תוצאות שנשמרו…')+'</div>';return;}
  if(mode==='long'){
    const info=data.long_daily||{};
    el.innerHTML='<div class="lp-kpis">'+kpi('דיוק כיוון התחזית היומית',info.metrics)+'</div>'+chart(info.curve||[],'long',false)+'<div class="lp-note">נמדד כיוון התחזית בסגירה היומית עבור מניות רשימת הטווח הארוך, לא תשואה של השקעה ארוכת טווח. הגרף מצטבר לפי תאריך התחזית.</div>';return;
  }
  const p=data.periods||{},policy=data.policy||{},s=data.segments||{};
  const labels={predictive:'אותות חיזוי',watch:'תצפיות בלבד',liquid:'נזילות ומרווח תקינים',other_liquidity:'נזילות / מרווח חריגים',opening:'לאחר הפתיחה',intraday:'בהמשך המסחר',adaptive:'כלל למידה שאושר',risk_on:'שוק עולה',risk_off:'שוק יורד',mixed_market:'שוק מעורב'};
  const policyLabel=({validated:'כלל עבר בדיקה נפרדת',holdout_failed:'כלל לא עבר בדיקה נפרדת',collecting:'נדרש מדגם נוסף',unavailable:'נתונים לא זמינים'})[policy.status]||'ממתין למדידה';
  el.innerHTML='<div class="lp-kpis">'+kpi('הצלחה לאחר 15 דקות',p['15m'])+kpi('עד סגירת היום',p.day)+kpi('שבוע',p.week)+kpi('חודש',p.month)+'</div>'+
    chart(data.curve||[],'day')+'<div class="lp-note">הצלחה = תשואה חיובית במחיר המדידה, לפני עלויות; לא תשואה ממומשת. המדד סופר את האות הראשון למניה ביום, רק בתום האופק המאומת. כיסוי מדידת 15 דקות: '+pct(p['15m']?.coverage_pct)+'. נתון חסר אינו כישלון ואינו הצלחה.</div>'+
    '<details class="lp-detail"><summary>למידה ושיפור אוטומטי · '+esc(policyLabel)+'</summary><div class="lp-note">אימון על עבר, אימות על תאריכים חדשים. מינימום '+(policy.train_min||50)+' באימון ו־'+(policy.test_min||30)+' באימות; כלל מופעל רק כאשר עומד ביעד ומשפר תוצאה מתוקנת למרווח. אינו פקודת קנייה.</div>'+
    (policy.test?'<div class="lp-kpis">'+kpi('כלל באימות (אומדן לאחר מרווח)',policy.test)+kpi('בסיס באימות',policy.baseline_test)+'</div>':'')+
    '<table><thead><tr><th>קבוצת אותות</th><th>הצלחה</th><th>מדידות</th><th>תשואה ממוצעת</th></tr></thead><tbody>'+Object.entries(labels).map(([key,label])=>'<tr><td>'+esc(label)+'</td><td>'+pct(s[key]?.success_pct)+'</td><td>'+Number(s[key]?.samples||0)+' / '+Number(s[key]?.signals||0)+'</td><td>'+pct(s[key]?.mean_return_pct)+'</td></tr>').join('')+'</tbody></table></details>';
}
async function refresh(force=false){
  if(loading||(!force&&Date.now()-loaded<60000))return;
  loading=true;
  try{const r=await fetch('/api/learning/performance',{cache:'no-store'});if(!r.ok)throw Error(r.status);data=await r.json();failed=!data.available;loaded=Date.now()}
  catch(e){data=null;failed=true;}finally{loading=false;for(const [mode] of modes)render(mode)}
}
function start(){mount();refresh();setInterval(()=>{if(document.visibilityState==='visible')refresh()},120000);document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refresh()});}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
})();
