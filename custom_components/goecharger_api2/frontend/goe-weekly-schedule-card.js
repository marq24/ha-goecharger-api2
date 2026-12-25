import { LANGUAGES, translate } from './translations/index.js';

const CARD_TYPE = 'goe-weekly-schedule-card';
const DAYS = [2, 4, 8, 16, 32, 64, 1];
const names = ['sunday','monday','tuesday','wednesday','thursday','friday','saturday'];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const time = value => {
  if (typeof value === 'number') return value;
  if (typeof value === 'string') {
    const m = /^(\d{1,2}):(\d{2})(?::\d{2})?$/.exec(value);
    return m ? Number(m[1]) * 60 + Number(m[2]) : NaN;
  }
  if (value && typeof value === 'object') return Number(value.hour) * 60 + Number(value.minute);
  return NaN;
};
const maskFor = rule => {
  const nums = Array.isArray(rule.days_in_week) ? rule.days_in_week.map(Number)
    : Array.isArray(rule.days) ? rule.days.map(d => { const i=names.indexOf(String(d).toLowerCase()); return i === 0 ? 7 : i; }) : null;
  if (nums) return nums.reduce((m, n) => Number.isInteger(n) && n >= 1 && n <= 7 ? m | (1 << (n % 7)) : m, 0);
  return Number(rule.day_mask ?? rule.weekdays ?? 0);
};
function schedule(rules, disabled = false) {
  const days = Array.from({length:7}, () => []);
  for (const rule of rules) {
    if (!rule || (rule.enabled === false || rule.enabled === 0) !== disabled) continue;
    const behavior = String(rule.behavior ?? '').toLowerCase();
    if (behavior !== 'allow' && behavior !== 'block') continue;
    const begin = time(rule.start), end = time(rule.end), mask = maskFor(rule);
    if (!Number.isFinite(begin) || !Number.isFinite(end) || begin < 0 || begin >= 1440 || end < 0 || end > 1440 || begin === end) continue;
    const surplus = rule.pv_surplus === true;
    for (let d=0; d<7; d++) if (mask & DAYS[d]) {
      if (end > begin) days[d].push({begin,end,behavior,surplus});
      else {
        days[d].push({begin,end:1440,behavior,surplus});
        if (end > 0) days[(d+1)%7].push({begin:0,end,behavior,surplus});
      }
    }
  }
  return days;
}
function segments(rules) {
  const edges = [...new Set([0,1440,...rules.flatMap(r=>[r.begin,r.end])])].sort((a,b)=>a-b);
  const blockRules = rules.filter(r=>r.behavior==='block');
  const hasBlock = blockRules.length > 0;
  const blockBaseline = blockRules.some(r=>!r.surplus) ? 'active' : 'surplus';
  const result=[];
  for(let i=0;i<edges.length-1;i++) {
    const begin=edges[i],end=edges[i+1];
    if(end<=begin) continue;
    const active=rules.filter(r=>r.begin<end && r.end>begin);
    // A blocking rule creates an active full-day baseline, except in blocked periods.
    // Block wins when rules overlap; allow intervals add availability otherwise.
    const blocked=active.some(r=>r.behavior==='block');
    const allowed=active.filter(r=>r.behavior==='allow');
    const kind=blocked ? 'inactive' : allowed.length ? (allowed.some(r=>!r.surplus) ? 'active' : 'surplus') : hasBlock ? blockBaseline : 'inactive';
    if(result.length && result[result.length-1].kind===kind && result[result.length-1].end===begin) result[result.length-1].end=end;
    else result.push({begin,end,kind});
  }
  return result;
}
class GoeWeeklyScheduleCard extends HTMLElement {
  setConfig(config) {
    this.config = { title: 'go-e Weekly Schedule', ...config };
    if (!this.shadowRoot) this.attachShadow({mode:'open'});
  }
  set hass(hass) { this._hass=hass; this.render(); }
  getCardSize() { return 5; }
  static getStubConfig(hass, entities=[], entitiesFallback=[]) {
    const valid = id => typeof id==='string' && id.startsWith('sensor.') && Array.isArray(hass?.states?.[id]?.attributes?.rules);
    const ids = items => (Array.isArray(items)?items:[]).map(x=>typeof x==='string'?x:x?.entity_id).filter(Boolean);
    const selected=[...ids(entities),...ids(entitiesFallback)].find(valid);
    const available=Object.keys(hass?.states||{}).filter(valid);
    return {entity:selected||(available.length===1?available[0]:''),title:'go-e Weekly Schedule'};
  }
  getConfigElement() { return document.createElement('goe-weekly-schedule-card-editor'); }
  render() {
    if(!this.shadowRoot || !this._hass || !this.config)return;
    const t=translate(this.config.language||this._hass.language);
    const state=this._hass.states[this.config.entity];
    const css=`<style>:host{display:block}ha-card{padding:16px;color:var(--primary-text-color);background:var(--ha-card-background,var(--card-background-color,#fff))}h2{font-size:18px;font-weight:500;margin:0 0 14px}.axis,.day{display:grid;grid-template-columns:38px minmax(0,1fr);align-items:center;gap:6px}.axis{font-size:11px;color:var(--secondary-text-color);margin-bottom:6px}.ticks{display:flex;justify-content:space-between}.day{margin:7px 0;font-size:12px}.track{height:24px;position:relative;background:var(--secondary-background-color,#ddd);border-radius:4px;overflow:hidden}.segment{position:absolute;top:0;height:100%}.disabled{opacity:0.4}.active{background:#2e9e65}.surplus{background:#2ec865}.now{position:absolute;top:0;bottom:0;width:2px;background:var(--primary-text-color,#222);z-index:2}.legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;margin-top:14px}.dot{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px}.error{color:var(--error-color,#b00020)}</style>`;
    let html=css+`<ha-card><h2>${esc(this.config.title)}</h2>`;
    if(!state) {this.shadowRoot.innerHTML=html+`<p class="error">${esc(t.unavailable)}</p></ha-card>`;return;}
    let rules=state.attributes.rules;
    if(typeof rules==='string') {try{rules=JSON.parse(rules)}catch{rules=null}}
    if(!Array.isArray(rules)) {this.shadowRoot.innerHTML=html+`<p class="error">${esc(t.invalid)}</p></ha-card>`;return;}
    const week=schedule(rules), disabledWeek=schedule(rules, true), now=new Date(), today=(now.getDay()+6)%7, minute=now.getHours()*60+now.getMinutes();
    html+='<div class="axis"><span></span><div class="ticks"><span>00</span><span>06</span><span>12</span><span>18</span><span>24</span></div></div>';
    for(let d=0;d<7;d++) {
      // Disabled rules are a visual preview only, never part of the active calculation.
      // Draw them first so enabled intervals remain visually dominant.
      const ghost=segments(disabledWeek[d]).filter(s=>s.kind!=='inactive').map(s=>
        `<div class="segment ${s.kind} disabled" style="left:${s.begin/14.4}%;width:${(s.end-s.begin)/14.4}%" title="${esc(t.disabled)}"></div>`).join('');
      const bars=segments(week[d]).filter(s=>s.kind!=='inactive').map(s=>`<div class="segment ${s.kind}" style="left:${s.begin/14.4}%;width:${(s.end-s.begin)/14.4}%" title="${esc(t[s.kind])}"></div>`).join('');
      html+=`<div class="day"><strong>${esc(t.days[d])}</strong><div class="track">${ghost}${bars}${d===today?`<div class="now" style="left:${minute/14.4}%"></div>`:''}</div></div>`;
    }
    html+=`<div class="legend"><span><i class="dot active"></i>${esc(t.active)}</span><span><i class="dot surplus"></i>${esc(t.surplus)}</span><span><i class="dot active disabled"></i>${esc(t.disabled)} · ${esc(t.active)}</span><span><i class="dot surplus disabled"></i>${esc(t.disabled)} · ${esc(t.surplus)}</span><span><i class="dot" style="background:var(--secondary-background-color,#ddd);border:1px solid #999"></i>${esc(t.blocked)}</span></div></ha-card>`;
    this.shadowRoot.innerHTML=html;
  }
}
customElements.define(CARD_TYPE,GoeWeeklyScheduleCard);
window.customCards=window.customCards||[];
window.customCards.push({type:CARD_TYPE,name:'go-e Weekly Schedule',description:'Weekly charging rule visualization'});
class GoeWeeklyScheduleCardEditor extends HTMLElement {
  setConfig(config) {this._config={...config};this.draw();}
  set hass(hass) {this._hass=hass;this.draw();}
  draw() {
    if(!this._config||!this._hass)return;
    if(!this.shadowRoot)this.attachShadow({mode:'open'});
    const t=translate(this._config.language||this._hass.language);
    const options=Object.entries(LANGUAGES).map(([key,value])=>`<option value="${key}">${esc(value.name)}</option>`).join('');
    const entities=Object.keys(this._hass.states).filter(id=>id.startsWith('sensor.')&&Array.isArray(this._hass.states[id].attributes.rules)).sort();
    this.shadowRoot.innerHTML=`<style>label{display:block;margin:12px 0}input,select{width:100%;box-sizing:border-box;padding:8px;border:1px solid var(--divider-color,#aaa);border-radius:4px;background:var(--card-background-color,#fff);color:var(--primary-text-color,#222)}</style><label>${esc(t.sensor)}<select id="entity"><option value="">${esc(t.select)}</option>${entities.map(id=>`<option value="${esc(id)}" ${this._config.entity===id?'selected':''}>${esc(id)}</option>`).join('')}</select></label><label>${esc(t.title)}<input id="title" value="${esc(this._config.title||'go-e Weekly Schedule')}"></label><label>${esc(t.language)}<select id="language"><option value="auto">${esc(t.automatic)}</option>${options}</select></label>`;
    this.shadowRoot.querySelector('#language').value=this._config.language||'auto';
    for(const id of ['entity','title','language'])this.shadowRoot.querySelector('#'+id).addEventListener('change',e=>{
      this._config={...this._config,[id]:e.target.value};
      if(id==='language'&&e.target.value==='auto')delete this._config.language;
      this.dispatchEvent(new CustomEvent('config-changed',{detail:{config:this._config},bubbles:true,composed:true}));
    });
  }
}
customElements.define('goe-weekly-schedule-card-editor',GoeWeeklyScheduleCardEditor);
