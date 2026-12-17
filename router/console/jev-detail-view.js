/* 决策服务配置页（整页表单：`jev-detail.html?id=<服务>`，无 id 即新建）。
   ------------------------------------------------------------------
   与列表页同构于「决策组管理」：列表点行进入本页，返回列表用面包屑。

   交互：
   - 表单是唯一输入事实源（输入过程不重绘），保存/试连时整体取值；
   - Key 走凭据选择器（实际选中主/子 KEY），换 Key 立刻作废旧模型请求；
   - 模型只列该 Key 的 SystemOne 集合；
   - 保存被引用服务先弹影响确认，确认后同批次同步全部引用图；
   - 删除被引用服务展示引用图并拒绝；
   - 有未保存修改时返回/关闭页面先确认。

   纪律：所有服务名/令牌名/错误文本走 textContent 或 esc()；明文 Key 只在 Core
   内存里，本页永远看不到。
   ------------------------------------------------------------------ */
import { apiErrText, consoleHref, esc } from './api.js';
import {
  changeJevToken, credentialModelSource, emptyJevService, isDirty,
  nonSecretServiceBody, serviceDraft, validateJevService, changedJevFields,
} from './jev-form.js';
import { onLangChange, registerI18n, t, tf } from './i18n.js';

const DETAIL_I18N = {
  zh: {
    'jev.detailTitle': '决策服务配置',
    'jev.back': '‹ 决策服务',
    'jev.sec.basic': '基础信息',
    'jev.sec.runtime': '运行参数',
    'jev.sec.prompt': '请求模板',
    'jev.stateTemplateHelp': '每次请求都会用这个模板包成 state：{request} 会被替换成用户消息，必须且只能出现一次。\n这里只写上下文或标签；具体判断问题在决策组画布的 question 节点里配置。\n所有引用该服务的决策图共用这份模板；推荐只保留一行来源标签 + {request}。',
    'jev.sec.probe': '连接测试',
    'jev.source': '配置来源：Core 托管的 jev-services.json（Console 无持久状态）。',
    'jev.testHint': '点操作条里的「连接测试」，用当前表单的 Key 与模型发起一次真实调用；不写目录、不改图。',
    'jev.msgModelFail': 'SystemOne 模型拉取失败：{err}',
    'jev.msgTokenFail': 'Key 目录不可用：{err}',
    'jev.msgInvalid': '请修正：{fields}',
    'jev.changedFields': '变更字段：{fields}',
    'jev.fieldId': '服务 ID',
    'jev.fieldToken': 'Key',
    'jev.fieldModel': '模型',
    'jev.fieldTimeout': '超时',
    'jev.fieldWindow': '窗口',
    'jev.fieldTemplate': '请求模板',
    'jev.refs': '被 {count} 张决策图引用',
    'jev.refsNone': '未被任何决策图引用',
    'jev.missing': '目录里没有服务 {id}，可能已被删除。',
    'jev.dirtyLeave': '有未保存的修改，离开会丢失。继续？',
  },
  en: {
    'jev.detailTitle': 'Decision service',
    'jev.back': '‹ Decision services',
    'jev.sec.basic': 'Basics',
    'jev.sec.runtime': 'Runtime',
    'jev.sec.prompt': 'State template',
    'jev.stateTemplateHelp': 'Every request is wrapped into state with this template: {request} is replaced by the user message and must appear exactly once.\nUse it for context or labels only; the actual questions are configured on the decision graph\'s question nodes.\nEvery graph referencing this service shares this template; keeping one context label + {request} is recommended.',
    'jev.sec.probe': 'Connection test',
    'jev.source': 'Source: the Core-managed jev-services.json (the console keeps no state).',
    'jev.testHint': 'Use "Connection test" in the action bar to call the real service with this form\'s key and model; it writes nothing.',
    'jev.msgModelFail': 'Could not load SystemOne models: {err}',
    'jev.msgTokenFail': 'The key catalog is unavailable: {err}',
    'jev.msgInvalid': 'Fix: {fields}',
    'jev.changedFields': 'Changed fields: {fields}',
    'jev.fieldId': 'service id',
    'jev.fieldToken': 'key',
    'jev.fieldModel': 'model',
    'jev.fieldTimeout': 'timeout',
    'jev.fieldWindow': 'window',
    'jev.fieldTemplate': 'state template',
    'jev.refs': 'Referenced by {count} decision graphs',
    'jev.refsNone': 'Not referenced by any decision graph',
    'jev.missing': 'Service {id} is not in the catalog (it may have been deleted).',
    'jev.dirtyLeave': 'You have unsaved changes; leaving discards them. Continue?',
  },
};
registerI18n(DETAIL_I18N);

const FIELD_LABELS = {
  id: 'jev.fieldId', token_id: 'jev.fieldToken', model: 'jev.fieldModel',
  timeout_seconds: 'jev.fieldTimeout', input_tokens: 'jev.fieldWindow',
  context_tokens: 'jev.fieldWindow', state_template: 'jev.fieldTemplate',
};

let catalog = { services: [], revision: '' };
let tokens = [];
let tokenCatalog = { configured: false, baseUrl: '', error: null };
let serviceId = '';
let saved = null;
let draft = null;
let pendingSave = null;
let modelRequestSeq = 0;
let testSeq = 0;
let lastTest = { state: 'untested' };
let impactRows = [];
let impactMode = 'save';
let models = [];
let leaving = false;

const dom = {};

function $(id) {
  return document.getElementById(id);
}

function setStatus(text, tone = '') {
  if (!dom.status) return;
  dom.status.textContent = text || '';
  if (tone && dom.status.dataset) dom.status.dataset.tone = tone;
  else if (dom.status.dataset) delete dom.status.dataset.tone;
}

function setTestResult(state, text, raw, request) {
  lastTest = { state, text };
  if (dom.testResult) {
    dom.testResult.dataset.state = state;
    dom.testResult.textContent = text || '';
  }
  if (dom.testRaw) dom.testRaw.textContent = raw || '';
  if (dom.testRawDetails) {
    const show = Boolean(raw);
    dom.testRawDetails.hidden = !show;
    dom.testRawDetails.open = show;
  }
  if (dom.testRequest) dom.testRequest.textContent = request || '';
  if (dom.testRequestDetails) {
    const show = Boolean(request);
    dom.testRequestDetails.hidden = !show;
    dom.testRequestDetails.open = show;
  }
}

/* 三类答案压成一行：团队 / 是否紧急 / 严重度；完整 JSON 在请求与响应面板。 */
function probeSummary(result) {
  const answers = (result && result.answers) || {};
  const team = answers.routing_team || {};
  const urgent = answers.is_urgent || {};
  const severity = answers.severity || {};
  const yes = typeof urgent.yes === 'number' ? urgent.yes : 0;
  const severityValue = severity.value == null ? '—' : String(severity.value);
  return tf('jev.testSummary', {
    team: team.selected_label || team.selected_key || '—',
    teamTop: Math.round((team.p_top || 0) * 100),
    urgent: yes >= 0.5 ? t('jev.testUrgentYes') : t('jev.testUrgentNo'),
    urgentP: Math.round(yes * 100),
    severity: severity.label || severityValue,
    severityValue,
  });
}

function renderTokenButton() {
  if (!dom.tokenButton) return;
  const id = draft ? Number(draft.token_id) || 0 : 0;
  dom.tokenButton.dataset.tokenId = String(id);
  if (!id) {
    dom.tokenButton.textContent = t('jev.pickToken');
    return;
  }
  const row = tokens.find(item => Number(item.id) === id);
  dom.tokenButton.textContent = row
    ? (row.name ? `${row.name} (#${id})` : `#${id}`)
    : tf('jev.unavailableKey', { id });
}

/* 操作按钮只在初始化完成（data-ready=1）后启用：HTML 初始就是 disabled，
   异步的 token/目录/模型加载期间不能出现「草稿可删除」这类中间态。 */
function syncActions() {
  if (!dom.form) return;
  const configured = tokenCatalog.configured && !tokenCatalog.error;
  const ready = dom.form.dataset.ready === '1';
  dom.save.disabled = !ready || !configured;
  dom.delete.disabled = !ready || !saved;
  dom.test.disabled = !ready || !configured;
}

function renderModelOptions() {
  if (!dom.model) return;
  const current = draft ? String(draft.model || '') : '';
  const options = Array.isArray(models) ? models.slice() : [];
  if (current && !options.includes(current)) options.unshift(current);
  const placeholder = current ? '' :
    `<option value="">${esc(t('jev.modelHint'))}</option>`;
  dom.model.innerHTML = placeholder + options.map(id =>
    `<option value="${esc(id)}">${esc(id)}</option>`).join('');
  dom.model.value = current;
  dom.model.disabled = !options.length;
}

function renderHeader() {
  const refs = saved ? Number(saved.referenced_trees) || 0 : 0;
  dom.title.textContent = saved ? saved.id : t('jev.detailTitle');
  dom.refs.textContent = saved
    ? (refs ? tf('jev.refs', { count: refs }) : t('jev.refsNone'))
    : t('jev.draftLabel');
  const title = 'RoutePilot · ' + (saved ? saved.id : t('jev.new'));
  if (document.title !== title) document.title = title;
}

function renderForm() {
  if (!dom.form) return;
  const value = draft || emptyJevService();
  dom.serviceId.value = value.id == null ? '' : String(value.id);
  dom.serviceId.readOnly = Boolean(saved);
  dom.timeout.value = String(value.timeout_seconds);
  dom.inputTokens.value = String(value.input_tokens);
  dom.contextTokens.value = String(value.context_tokens);
  dom.stateTemplate.value = value.state_template == null ? '' : String(value.state_template);
  dom.baseUrl.value = tokenCatalog.baseUrl || (saved && saved.base_url) || '';
  renderHeader();
  renderTokenButton();
  renderModelOptions();
  syncActions();
}

function draftFromForm() {
  const value = { ...(draft || emptyJevService()) };
  value.id = dom.serviceId.value.trim();
  value.timeout_seconds = Number(dom.timeout.value);
  value.input_tokens = Number(dom.inputTokens.value);
  value.context_tokens = Number(dom.contextTokens.value);
  value.state_template = dom.stateTemplate.value;
  if (dom.model && dom.model.options.length && dom.model.value) {
    value.model = dom.model.value;
  }
  return value;
}

function currentDraft() {
  return draft ? draftFromForm() : null;
}

function hasUnsavedChanges() {
  if (!dom.form) return false;
  const current = currentDraft();
  if (!current) return false;
  const baseline = saved ? serviceDraft(saved) : emptyJevService();
  return isDirty(current, baseline);
}

/* 模型（SystemOne 集合）：先作废旧请求，无 Key 早退也作废。 */
async function refreshModels() {
  const seq = ++modelRequestSeq;
  if (!draft || !draft.token_id) {
    models = [];
    renderModelOptions();
    return;
  }
  const tokenId = draft.token_id;
  try {
    const payload = await actions.fetchTokenModels([tokenId], 'systemone');
    if (seq !== modelRequestSeq) return;
    const source = credentialModelSource(payload);
    if (!source.ok) {
      models = [];
      renderModelOptions();
      setStatus(source.reason === 'failures'
        ? tf('jev.msgModelFail', { err: apiErrText({
          detail: source.failures[0] && source.failures[0].code || 'failures' }) })
        : t('jev.modelHint'));
      return;
    }
    models = source.models.map(item => item.id);
    setStatus('');
  } catch (error) {
    if (seq !== modelRequestSeq) return;
    models = [];
    setStatus(tf('jev.msgModelFail', { err: apiErrText(error) }));
  }
  renderModelOptions();
}

function invalidateAsync() {
  modelRequestSeq += 1;
  testSeq += 1;
  setTestResult('untested', t('jev.testEmpty'), '');
}

/* ── 保存（含影响确认） ───────────────────────────────────────────────── */
function paintImpact(rows) {
  if (!dom.impactList) return;
  dom.impactList.innerHTML = rows.map(row =>
    `<li><b>${esc(row.id)}</b> <span class="footnote">${esc(row.name || '')}</span>
      <span class="jev-impact-state">${row.enabled
      ? esc(t('jev.impactEnabled')) : esc(t('jev.impactDisabled'))}</span></li>`).join('');
}

function openImpact(detail) {
  pendingSave = {
    revision: detail.revision || catalog.revision,
    graphs: Object.fromEntries(
      (detail.graphs || []).map(row => [row.id, row.document_sha256])),
  };
  impactRows = detail.graphs || [];
  impactMode = 'save';
  paintImpact(impactRows);
  if (dom.impactFields) {
    const fields = changedJevFields(saved || {}, draft || {});
    dom.impactFields.textContent = fields.length
      ? tf('jev.changedFields', { fields: fields.map(labelOf).join(', ') })
      : '';
  }
  dom.impactConfirm.textContent = t('jev.impactConfirm');
  if (dom.impact && !dom.impact.open) dom.impact.showModal();
}

function openReferenced(detail) {
  pendingSave = null;
  impactRows = detail.graphs || [];
  impactMode = 'delete';
  paintImpact(impactRows);
  if (dom.impactFields) dom.impactFields.textContent = t('jev.impactReferenced');
  dom.impactConfirm.textContent = t('jev.impactCancel');
  if (dom.impact && !dom.impact.open) dom.impact.showModal();
}

function labelOf(field) {
  const key = FIELD_LABELS[field];
  return key ? t(key) : field;
}

/* 目录写入成功但快照没发布：必须告警（ready 只表示存在旧快照）。 */
function reportPublishState(result, okText) {
  const status = (result && result.graph_status) || {};
  const failure = result && result.publish_error;
  if (!failure && status.ready === true && status.stale === false) {
    setStatus(okText);
    return;
  }
  const reason = (failure && (failure.code ||
    (failure.issues && failure.issues[0] && failure.issues[0].code))) ||
    status.last_load_error || (status.stale ? 'stale' : 'not-ready');
  setStatus(tf('jev.msgSavedUnpublished', { err: reason, ok: okText }), 'warn');
}

async function applySave(confirmation) {
  const creating = !saved;
  const result = creating
    ? await actions.createService(draft, catalog.revision)
    : await actions.updateService(saved.id, draft, catalog.revision, confirmation);
  catalog.revision = String(result.revision || catalog.revision);
  if (creating) {
    /* 新建后不整页跳转：先在本页落编辑态，随后的 reportPublishState 才能像
       修改保存一样把「已保存但未发布」的 publish_error 显示出来。URL 只做
       replaceState（刷新/复制链接仍是该服务），返回列表行为不变。 */
    serviceId = (result.service && result.service.id) || serviceId;
    saved = result.service || { ...draft, id: serviceId };
    draft = serviceDraft(saved);
    window.history.replaceState(null, '',
      consoleHref('jev-detail.html?id=' + encodeURIComponent(serviceId)));
    renderForm();
  }
  await reloadCatalog(serviceId);
  reportPublishState(result, tf('jev.saved', {
    revision: catalog.revision.slice(0, 12) }));
}

async function saveFlow() {
  if (!draft) return;
  draft = draftFromForm();
  const errors = validateJevService(draft);
  if (errors.length) {
    setStatus(tf('jev.msgInvalid', { fields: errors.map(labelOf).join(', ') }));
    return;
  }
  try {
    await applySave(null);
  } catch (error) {
    const detail = error && error.detail;
    if (error && error.status === 409 && detail &&
        detail.code === 'jev_impact_confirmation_required') {
      openImpact(detail);
      return;
    }
    setStatus(apiErrText(error));
  }
}

/* ── 删除（被引用时展示图列表，不自动解除引用） ───────────────────────── */
async function deleteFlow() {
  if (!saved) return;
  const id = saved.id;
  try {
    await actions.deleteService(id, catalog.revision);
    leaving = true;
    window.location.href = consoleHref('jev.html');
  } catch (error) {
    const detail = error && error.detail;
    if (error && error.status === 409 && detail &&
        detail.code === 'jev_service_referenced') {
      openReferenced(detail);
      return;
    }
    setStatus(apiErrText(error));
  }
}

/* ── 草稿试连 ─────────────────────────────────────────────────────────── */
async function testFlow() {
  if (!draft) return;
  draft = draftFromForm();
  const errors = validateJevService(draft);
  if (errors.length) {
    setStatus(tf('jev.msgInvalid', { fields: errors.map(labelOf).join(', ') }));
    return;
  }
  const seq = ++testSeq;
  const tested = nonSecretServiceBody(draft);
  setTestResult('running', t('jev.testRunning'), '');
  try {
    const result = await actions.testService(tested, dom.testText ? dom.testText.value : '');
    if (seq !== testSeq) return;
    setTestResult(
      'pass',
      probeSummary(result),
      JSON.stringify(result, null, 2),
      result.request ? JSON.stringify(result.request, null, 2) : '');
  } catch (error) {
    if (seq !== testSeq) return;
    setTestResult('fail', tf('jev.testFailed', { err: apiErrText(error) }), '');
  }
}

/* ── 加载 ─────────────────────────────────────────────────────────────── */
async function reloadCatalog(nextId) {
  invalidateAsync();
  const body = await actions.listServices();
  catalog = { services: body.services || [], revision: body.revision || '' };
  const id = nextId && catalog.services.some(item => item.id === nextId)
    ? nextId : serviceId;
  const row = catalog.services.find(item => item.id === id) || null;
  saved = row;
  if (row) {
    serviceId = row.id;
    draft = serviceDraft(row);
  }
  renderForm();
  await refreshModels();
}

async function loadTokens() {
  try {
    const catalogBody = await actions.fetchTokens();
    tokenCatalog = {
      configured: catalogBody.configured !== false,
      baseUrl: catalogBody.baseUrl || '',
      error: null,
    };
    tokens = catalogBody.tokens || [];
  } catch (error) {
    tokenCatalog = {
      configured: true, baseUrl: '', error: apiErrText(error),
    };
    tokens = [];
    setStatus(tf('jev.msgTokenFail', { err: apiErrText(error) }));
  }
}

function confirmLeave() {
  if (leaving || !hasUnsavedChanges()) return true;
  return window.confirm(t('jev.dirtyLeave'));
}

/* ── 装配 ─────────────────────────────────────────────────────────────── */
let actions = {};

export async function initJevDetailView(api) {
  actions = api;
  dom.form = $('jevForm');
  dom.title = $('jevTitle');
  dom.refs = $('jevRefs');
  dom.back = $('jevBack');
  dom.serviceId = $('jevServiceId');
  dom.tokenButton = $('jevTokenButton');
  dom.model = $('jevModel');
  dom.baseUrl = $('jevBaseUrl');
  dom.timeout = $('jevTimeout');
  dom.inputTokens = $('jevInputTokens');
  dom.contextTokens = $('jevContextTokens');
  dom.stateTemplate = $('jevStateTemplate');
  dom.save = $('jevSave');
  dom.delete = $('jevDelete');
  dom.status = $('jevStatus');
  dom.test = $('jevTest');
  dom.testText = $('jevTestText');
  dom.testResult = $('jevTestResult');
  dom.testRaw = $('jevTestRaw');
  dom.testRawDetails = $('jevTestRawDetails');
  dom.testRequest = $('jevTestRequest');
  dom.testRequestDetails = $('jevTestRequestDetails');
  dom.impact = $('jevImpact');
  dom.impactList = $('jevImpactList');
  dom.impactFields = $('jevImpactFields');
  dom.impactConfirm = $('jevImpactConfirm');
  dom.impactCancel = $('jevImpactCancel');
  if (!dom.form || !dom.save) return;

  const params = new URLSearchParams(window.location.search);
  serviceId = (params.get('id') || '').trim();
  /* 新建页在第一次目录加载前就要有草稿：保存校验与「有未保存修改」确认都
     依赖 draft；否则只填了 ID/窗口/提示词就离开时静默丢掉输入。 */
  draft = emptyJevService();
  /* embed=1 是页面级模式：返回列表也必须带着它，否则 iframe 里会退回独立部署。 */
  dom.back.setAttribute('href', consoleHref('jev.html'));
  setTestResult('untested', t('jev.testEmpty'), '');
  if (dom.testText && !dom.testText.value.trim()) dom.testText.value = t('jev.testDefault');

  dom.model.addEventListener('change', () => {
    if (draft) draft.model = dom.model.value;
  });
  dom.tokenButton.addEventListener('click', async () => {
    if (!tokenCatalog.configured) {
      setStatus(t('jev.tfUnconfigured'));
      return;
    }
    const picked = await actions.openTokenPicker({
      tokens,
      selected: draft ? draft.token_id : 0,
    });
    if (picked == null) return;
    draft = changeJevToken(draft, picked);
    /* 换 Key 后旧的模型列表与试连结果都作废：迟到的响应不能落到新 Key 上。 */
    invalidateAsync();
    renderTokenButton();
    renderModelOptions();
    await refreshModels();
  });
  dom.save.addEventListener('click', saveFlow);
  dom.delete.addEventListener('click', deleteFlow);
  dom.test.addEventListener('click', testFlow);
  dom.back.addEventListener('click', event => {
    /* 即使链接在模块执行前被点中，也由这里统一走 consoleHref 保住 embed。 */
    event.preventDefault();
    if (!confirmLeave()) return;
    window.location.href = consoleHref('jev.html');
  });
  window.addEventListener('beforeunload', event => {
    if (leaving || !hasUnsavedChanges()) return;
    event.preventDefault();
    event.returnValue = '';
  });
  dom.impactConfirm.addEventListener('click', async () => {
    const confirmation = pendingSave;
    const mode = impactMode;
    dom.impact.close();
    if (mode === 'delete') return;
    if (!confirmation) return;
    try {
      await applySave(confirmation);
    } catch (error) {
      setStatus(apiErrText(error));
    }
  });
  dom.impactCancel.addEventListener('click', () => {
    pendingSave = null;
    dom.impact.close();
  });

  onLangChange(() => {
    renderHeader();
    renderTokenButton();
    if (lastTest.state === 'untested') setTestResult('untested', t('jev.testEmpty'), '');
  });

  await loadTokens();
  if (!tokenCatalog.configured) setStatus(t('jev.tfUnconfigured'));
  try {
    await reloadCatalog(serviceId);
    if (serviceId && !saved) {
      setStatus(tf('jev.missing', { id: serviceId }));
      draft = emptyJevService();
      serviceId = '';
      dom.serviceId.readOnly = false;
      renderHeader();
    }
  } catch (error) {
    draft = emptyJevService();
    renderForm();
    setStatus(tf('jev.msgLoadFail', { err: apiErrText(error) }));
    return;
  } finally {
    /* 初始化完成的唯一信号：按钮在 HTML 里就是 disabled，视图在这里之前
       绝不宣称可操作（QA 也等这个标记，而不是只等表单 DOM）。 */
    dom.form.dataset.ready = '1';
    dom.form.removeAttribute('aria-busy');
    syncActions();
  }
}

export const JEV_DETAIL_ENTRY = 'jev-detail.js';
