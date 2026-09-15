const state = { rules: [], records: [], settings: {}, lastRecordIds: new Set() };
const $ = (selector) => document.querySelector(selector);
const esc = (value = '') => String(value).replace(/[&<>'"]/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char]));

async function api(path, method = 'GET', body) {
  const response = await fetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '请求失败');
  return data;
}
function toast(message) { const node = $('#toast'); node.textContent = message; node.classList.add('show'); setTimeout(() => node.classList.remove('show'), 2600); }
function go(view) { document.querySelectorAll('.view').forEach(n => n.classList.toggle('active', n.id === view)); document.querySelectorAll('.nav-link').forEach(n => n.classList.toggle('active', n.dataset.view === view)); }
function formatPrice(value) { return `¥${Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 2 })}`; }

function render() {
  const rules = state.rules;
  const records = state.records;
  $('#rule-count').textContent = rules.length;
  $('#stat-enabled').textContent = rules.filter(r => r.enabled).length;
  $('#stat-today').textContent = records.filter(r => r.found_at?.startsWith(new Date().toLocaleDateString('sv-SE'))).length;
  const dates = rules.map(r => r.last_run_at).filter(Boolean).sort(); $('#stat-last').textContent = dates.at(-1) || '—';
  $('#recent-records').replaceWith(recordList(records.slice(0, 5), 'recent-records'));
  $('#all-records').replaceWith(recordList(records, 'all-records'));
  const box = $('#rules-list');
  box.innerHTML = rules.length ? rules.map(ruleCard).join('') : '<div class="record-list empty">还没有规则。新建一个规则开始监控。</div>';
  ['source_mode','page_wait_seconds','email_enabled','smtp_host','smtp_port','smtp_user','smtp_password','email_to'].forEach(key => { const node = $(`#${key}`); if (!node) return; if (node.type === 'checkbox') node.checked = Boolean(state.settings[key]); else node.value = state.settings[key] || ''; });
  const browser = state.browser || { ready: false, message: '尚未打开闲鱼登录浏览器' };
  $('#source-status').textContent = state.settings.source_mode === 'xianyu' ? '闲鱼浏览器会话' : '本地演示模式';
  $('#browser-state').textContent = browser.ready ? '闲鱼浏览器已连接' : '尚未连接浏览器';
  $('#browser-message').textContent = browser.message;
}
function recordList(records, id) {
  const node = document.createElement('div'); node.id = id; node.className = `record-list${records.length ? '' : ' empty'}`;
  node.innerHTML = records.length ? records.map(record => `<article class="record"><div class="record-icon">⌁</div><div class="record-main"><a href="${esc(record.url)}" target="_blank" rel="noreferrer">${esc(record.title)}</a><div class="record-meta">${esc(record.rule_name)} · ${esc(record.seller || '未知卖家')} · ${esc(record.published_text || '新发现')}</div></div><strong class="price">${formatPrice(record.price)}</strong><time class="record-time">${esc(record.found_at)}</time></article>`).join('') : (id === 'recent-records' ? '还没有命中记录。可在规则页点击“立即检查”验证流程。' : '暂无记录');
  return node;
}
function ruleCard(rule) {
  const query = rule.keyword || rule.search_url;
  const price = `${rule.min_price ?? '不限'} — ${rule.max_price ?? '不限'}`;
  return `<article class="rule-card ${rule.enabled ? '' : 'off'}"><div class="rule-head"><div><div class="rule-name">${esc(rule.name)}</div><div class="rule-query">${esc(query)}</div></div><span class="rule-state">${rule.enabled ? '运行中' : '已暂停'}</span></div><div class="rule-details"><div class="rule-detail"><span>价格范围</span><b>${esc(price)}</b></div><div class="rule-detail"><span>检查间隔</span><b>${esc(rule.interval_seconds)} 秒</b></div><div class="rule-detail"><span>必须词</span><b>${esc(rule.required_terms || '—')}</b></div><div class="rule-detail"><span>排除词</span><b>${esc(rule.excluded_terms || '—')}</b></div></div><div class="rule-status">${esc(rule.last_status || '等待检查')}</div><div class="rule-actions"><button class="small-button run" data-run="${rule.id}">立即检查</button><button class="small-button" data-edit="${rule.id}">编辑</button><button class="small-button" data-toggle="${rule.id}">${rule.enabled ? '暂停' : '启用'}</button><button class="small-button danger" data-delete="${rule.id}">删除</button></div></article>`;
}
async function refresh(notify = false) {
  try {
    const data = await api('/api/bootstrap');
    const nextIds = new Set(data.records.map(record => record.record_id));
    const newRecords = notify ? data.records.filter(record => !state.lastRecordIds.has(record.record_id)) : [];
    state.rules = data.rules; state.records = data.records; state.settings = data.settings; state.browser = data.browser; state.lastRecordIds = nextIds; render();
    newRecords.forEach(desktopNotify); return data;
  } catch (error) { $('#server-status').textContent = '连接服务失败'; toast(error.message); }
}
function desktopNotify(record) { if (Notification.permission === 'granted') new Notification(`命中：${record.title}`, { body: `${formatPrice(record.price)} · ${record.rule_name}` }); }
function openModal(rule) {
  const fields = ['id','name','keyword','search_url','min_price','max_price','required_terms','required_mode','excluded_terms','interval_seconds','enabled'];
  fields.forEach(key => { const node = $(`#${key === 'id' ? 'rule-id' : key}`); if (!node) return; if (node.type === 'checkbox') node.checked = rule ? Boolean(rule[key]) : true; else node.value = rule?.[key] ?? (key === 'interval_seconds' ? 300 : ''); });
  $('#modal-title').textContent = rule ? '编辑规则' : '新建规则'; $('#rule-modal').showModal();
}
function readRuleForm() { const pick = id => $(`#${id}`).value.trim(); return { name:pick('name'), keyword:pick('keyword'), search_url:pick('search_url'), min_price:pick('min_price'), max_price:pick('max_price'), required_terms:pick('required_terms'), required_mode:pick('required_mode'), excluded_terms:pick('excluded_terms'), interval_seconds:pick('interval_seconds'), enabled:$('#enabled').checked }; }

document.addEventListener('click', async event => {
  const btn = event.target.closest('button, [data-goto]'); if (!btn) return;
  if (btn.dataset.goto) return go(btn.dataset.goto);
  if (btn.matches('[data-close]')) return $('#rule-modal').close();
  if (btn.id === 'new-rule' || btn.id === 'new-rule-top') return openModal();
  const id = btn.dataset.run || btn.dataset.edit || btn.dataset.toggle || btn.dataset.delete; if (!id) return;
  const rule = state.rules.find(item => item.id === id);
  try {
    if (btn.dataset.edit) return openModal(rule);
    if (btn.dataset.delete) { if (!confirm(`删除规则“${rule.name}”？`)) return; await api(`/api/rules/${id}`, 'DELETE'); toast('规则已删除'); return refresh(); }
    if (btn.dataset.toggle) { await api(`/api/rules/${id}`, 'PUT', { ...rule, enabled: !rule.enabled }); toast(rule.enabled ? '规则已暂停' : '规则已启用'); return refresh(); }
    if (btn.dataset.run) { btn.disabled = true; const result = await api(`/api/rules/${id}/run`, 'POST', {}); toast(result.status); return refresh(true); }
  } catch (error) { toast(error.message); } finally { btn.disabled = false; }
});
document.querySelectorAll('.nav-link').forEach(link => link.addEventListener('click', event => { event.preventDefault(); go(link.dataset.view); }));
$('#rule-form').addEventListener('submit', async event => { event.preventDefault(); const id = $('#rule-id').value; try { await api(id ? `/api/rules/${id}` : '/api/rules', id ? 'PUT' : 'POST', readRuleForm()); $('#rule-modal').close(); toast(id ? '规则已更新' : '规则已创建'); await refresh(); go('rules'); } catch (error) { toast(error.message); } });
$('#settings-form').addEventListener('submit', async event => { event.preventDefault(); try { state.settings = await api('/api/settings', 'POST', { source_mode:$('#source_mode').value, page_wait_seconds:$('#page_wait_seconds').value, email_enabled:$('#email_enabled').checked, smtp_host:$('#smtp_host').value.trim(), smtp_port:$('#smtp_port').value.trim(), smtp_user:$('#smtp_user').value.trim(), smtp_password:$('#smtp_password').value, email_to:$('#email_to').value.trim() }); toast('通知设置已保存'); await refresh(); } catch (error) { toast(error.message); } });
$('#open-login').addEventListener('click', async () => { try { const result = await api('/api/browser/open-login', 'POST', {}); toast(result.message); await refresh(); } catch (error) { toast(error.message); } });
$('#notification-test').addEventListener('click', async () => { if (!('Notification' in window)) return toast('当前浏览器不支持桌面提醒'); if (Notification.permission !== 'granted') await Notification.requestPermission(); if (Notification.permission === 'granted') { new Notification('蹲货助手测试提醒', { body: '桌面提醒已开启，命中好价时会显示在这里。' }); toast('测试提醒已发送'); } else toast('请在浏览器设置中允许通知'); });
refresh().then(() => setInterval(() => refresh(true), 15000));
