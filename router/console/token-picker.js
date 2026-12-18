/* RoutePilot console · 令牌单选弹层（两种语义）
   ------------------------------------------------------------------
   同一个弹层实现两种选择语义，DOM/键盘/Esc 逻辑只有一份：

   · **root 语义**（决策图画布）`openRootTokenPicker({ tokens, selected })`：
     只列主 KEY（`parent_id === 0 && token_type !== 4`），手工输入子 KEY 自动
     映射到主 KEY，目录里查不到的 ID 原样接受（未配置 token-factory 时的降级）。
   · **credential 语义**（决策服务目录）`openCredentialTokenPicker(...)`：
     列出目录内**全部**启用未过期的 KEY（含子 KEY），选择结果就是自身 ID，
     绝不把子 KEY 映射成主 KEY，也不要求 `auto` 权限。手工输入只接受正整数
     且必须能在目录里找到，找不到返回 `{ error: 'unavailable' }`（目录不可用
     时没有降级）。

   两者都返回：

     · 选中的令牌 id（数字）—— 用户点了「应用」，或手工输入了一个有效 ID；
     · `null` —— 用户取消 / Esc / 点遮罩 / 点关闭。

   组件不拉数据、不写草稿：调用方负责拉模型、写回草稿。全部动态文本走
   textContent，令牌名是外部输入。
   ------------------------------------------------------------------ */
import { t, tf } from './i18n.js';
import { toast as defaultToast } from './api.js';

/* token-factory 的令牌类型：0 通用 / 1 智能体 / 2 管理员主 KEY /
   3 用户主 KEY / 4 子 KEY（见 token-factory model/token.go）。 */
const TOKEN_TYPE_SUB = 4;

/* 画布「主 KEY」下拉的末项：选中它只打开令牌弹层手工输入 ID（目录里没有、
   未配置 token-factory 或跨实例导入时的降级入口，spec §8.1），不会被当成令牌 id。 */
export const MANUAL_ROOT_OPTION = '__manual__';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/* 主 KEY 资格：顶级（`parent_id === 0`）且不是子 KEY（`token_type !== 4`）。
   系统令牌 / 通用 KEY / 管理员主 KEY / 用户主 KEY 都是合法主 KEY；
   `token_type = 4` 的孤儿子 KEY 不列（spec §3 不变量 7）。 */
export function isSelectableRoot(token) {
  if (!token || token.id === undefined || token.id === null) return false;
  if (Number(token.parent_id)) return false;
  if (Number(token.token_type) === TOKEN_TYPE_SUB) return false;
  return true;
}

function tokenLabel(token) {
  const name = String(token.name || '').trim();
  const id = token.id;
  return name ? name + ' (#' + id + ')' : '#' + id;
}

function tokenKindLabel(token) {
  if (token.is_system) return t('cv.root.system');
  const type = Number(token.token_type);
  if (type === 2) return t('cv.root.adminMain');
  if (type === 3) return t('cv.root.userMain');
  if (type === 0 || Number.isNaN(type)) return t('cv.root.general');
  return t('cv.root.main');
}

/* 归属行：`所属用户 … · 所属部门 …`（token-factory 的 user_name/department）。
   同名令牌（多个 system_default）只看 name 无法区分，归属人是最直接的区分维度；
   部门为空时按 token-factory 列表的口径显示「未设置」。 */
function tokenOwner(token) {
  const userId = Number(token.user_id);
  const user = String(token.user_name || '').trim() ||
    (userId > 0 ? '#' + userId : t('cv.root.unset'));
  const department = String(token.department || '').trim() || t('cv.root.unset');
  return tf('cv.root.owner', { user: user, department: department });
}

/* 弹层行模型（纯函数，供 Node 直测）：只含可选主 KEY，`selected` 只标记一个。 */
export function buildRootPickerRows(tokens, selected) {
  const selectedId = Number(selected) || 0;
  return (tokens || []).filter(isSelectableRoot).map(token => {
    const id = Number(token.id);
    return {
      id,
      token,
      label: tokenLabel(token),
      meta: tokenKindLabel(token),
      owner: tokenOwner(token),
      selected: id === selectedId,
      search: tokenSearchText(token, id),
    };
  });
}

/* 手工输入解析（纯函数，供 Node 直测）：
   · `{ error: 'invalid' }` —— 不是正整数；
   · `{ error: 'orphan' }`  —— 目录里是孤儿子 KEY，没有 root 可映射；
   · `{ root, mapped: true }` —— 输入的是子 KEY，映射到它的主 KEY；
   · `{ root, unmapped: true }` —— 目录里查不到（未配置 / 缓存窗口），按 ID
     直收（降级路径，启用时由后端校验）。 */
export function manualInputRoot(value, tokens) {
  const id = Number(String(value == null ? '' : value).trim());
  if (!Number.isInteger(id) || id <= 0) return { error: 'invalid' };
  const row = (tokens || []).find(token => token && Number(token.id) === id);
  if (row) {
    if (Number(row.parent_id)) return { root: Number(row.parent_id), mapped: true };
    if (Number(row.token_type) === TOKEN_TYPE_SUB) return { error: 'orphan' };
    return { root: id };
  }
  return { root: id, unmapped: true };
}

/* 凭据选择行（纯函数）：目录里的每个启用未过期 KEY（含子 KEY）都可选。 */
export function buildCredentialPickerRows(tokens, selected) {
  const selectedId = Number(selected) || 0;
  return (tokens || []).filter(token => token && token.id !== undefined &&
    token.id !== null).map(token => {
    const id = Number(token.id);
    return {
      id,
      token,
      label: tokenLabel(token),
      meta: credentialMeta(token),
      owner: tokenOwner(token),
      selected: id === selectedId,
      search: tokenSearchText(token, id),
    };
  });
}

/* 搜索串：名称 / ID / 所属用户 / 部门（spec §8.4 的搜索维度 + 归属用户）。 */
function tokenSearchText(token, id) {
  return [String(token.name || ''), id, String(token.user_name || ''),
    String(token.department || '')].join(' ').toLowerCase();
}

function credentialMeta(token) {
  if (Number(token.parent_id)) {
    return tf('jev.cred.sub', { parent: Number(token.parent_id) });
  }
  return tokenKindLabel(token);
}

/* 手工输入（凭据语义，纯函数）：必须是目录里的正整数 ID。
   · `{ error: 'invalid' }`     —— 不是正整数；
   · `{ error: 'unavailable' }` —— 目录里找不到（删除/停用/过期/缓存窗口）。 */
export function manualInputCredential(value, tokens) {
  const id = Number(String(value == null ? '' : value).trim());
  if (!Number.isInteger(id) || id <= 0) return { error: 'invalid' };
  const row = (tokens || []).find(token => token && Number(token.id) === id);
  if (!row) return { error: 'unavailable' };
  return { credential: id, token: row };
}

export function openRootTokenPicker({ tokens, selected, toast } = {}) {
  return openTokenPicker({ tokens, selected, toast, mode: 'root' });
}

export function openCredentialTokenPicker({ tokens, selected, toast } = {}) {
  return openTokenPicker({ tokens, selected, toast, mode: 'credential' });
}

function openTokenPicker({ tokens, selected, toast, mode = 'root' } = {}) {
  /* toast 只是测试/装配的替身缝：默认复用 api.js 的全局 toast。 */
  const notify = typeof toast === 'function' ? toast : message => defaultToast(message);
  const credential = mode === 'credential';
  return new Promise(resolve => {
    const rows = credential
      ? buildCredentialPickerRows(tokens, selected)
      : buildRootPickerRows(tokens, selected);
    /* 单选状态：0 = 未绑定（应用按钮禁用，取消不产生选择）。 */
    let current = Number(selected) || 0;

    const overlay = el('div', 'rpc-modal-overlay');
    const modal = el('div', 'rpc-modal rpc-token-picker');
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    const dialogTitle = credential ? t('jev.cred.dialogTitle') : t('cv.root.dialogTitle');
    modal.setAttribute('aria-label', dialogTitle);

    const head = el('div', 'rpc-modal-head');
    head.appendChild(el('h2', '', dialogTitle));
    const closeBtn = el('button', 'rpc-modal-close', '×');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', t('cv.root.close'));
    closeBtn.setAttribute('data-act', 'close');
    head.appendChild(closeBtn);

    const body = el('div', 'rpc-modal-body');
    const search = el('input', 'rpc-token-search');
    search.type = 'search';
    search.placeholder = t('cv.root.searchPlaceholder');
    search.setAttribute('aria-label', t('cv.root.searchPlaceholder'));
    body.appendChild(search);

    const listWrap = el('div', 'rpc-token-list');
    const list = el('ul', 'rpc-token-items');
    list.setAttribute('role', 'radiogroup');
    list.setAttribute('aria-label', dialogTitle);
    listWrap.appendChild(list);
    body.appendChild(listWrap);

    const empty = el('p', 'rtc-ins-note rpc-token-empty',
      t(credential ? 'jev.cred.empty' : 'cv.root.empty'));
    const noMatch = el('p', 'rtc-ins-note rpc-token-no-match',
      t(credential ? 'jev.cred.noMatch' : 'cv.root.noMatch'));
    body.append(empty, noMatch);

    /* 手工输入行：未配置 token-factory、或粘贴外部 ID 时的唯一入口。 */
    const manual = el('div', 'rpc-token-manual');
    const manualLabel = el('label', 'rpc-token-manual-label',
      t(credential ? 'jev.cred.manualLabel' : 'cv.root.manualLabel'));
    const manualInput = el('input', 'rpc-token-manual-input');
    manualInput.type = 'text';
    manualInput.setAttribute('inputmode', 'numeric');
    manualInput.setAttribute('aria-label',
      credential ? t('jev.cred.manualLabel') : t('cv.root.manualLabel'));
    const manualBtn = el('button', 'btn sm', t('cv.root.apply'));
    manualBtn.type = 'button';
    manualBtn.setAttribute('data-act', 'manual');
    manualLabel.appendChild(manualInput);
    manual.append(manualLabel, manualBtn);
    body.appendChild(manual);

    const foot = el('div', 'rpc-modal-foot');
    const hint = el('span', 'rtc-ins-note',
      t(credential ? 'jev.cred.hint' : 'cv.root.hint'));
    const cancel = el('button', 'btn sm', t('cv.root.cancel'));
    cancel.type = 'button';
    cancel.setAttribute('data-act', 'cancel');
    const apply = el('button', 'btn sm pri', t('cv.root.apply'));
    apply.type = 'button';
    apply.setAttribute('data-act', 'apply');
    foot.append(hint, cancel, apply);

    modal.append(head, body, foot);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);

    const rowNodes = rows.map(row => {
      const node = el('li', 'rpc-token-item');
      node.setAttribute('data-token-id', row.id);
      node.setAttribute('data-search', row.search);
      /* 单选用原生 radio：浏览器负责组内互斥与键盘方向键切换；`.is-selected` 是
         routing.css 里的行级高亮类，同时作为 QA 的选中断言。 */
      const label = el('label', '');
      const box = el('input', '');
      box.type = 'radio';
      box.name = credential ? 'rpc-credential-token' : 'rpc-root-token';
      box.value = String(row.id);
      box.checked = row.selected;
      const text = el('span', 'rpc-token-text');
      text.appendChild(el('b', '', row.label));
      if (row.meta) text.appendChild(el('small', '', row.meta));
      if (row.owner) text.appendChild(el('small', 'rpc-token-owner', row.owner));
      label.append(box, text);
      node.appendChild(label);
      node.addEventListener('click', () => select(row.id));
      /* 键盘方向键在原生 radio 组内改 checked 时只派发 input/change，**不派发
         click**；只监听 click 会让可见选中与 current/「应用」目标脱节。 */
      box.addEventListener('change', () => {
        if (box.checked) select(row.id);
      });
      node.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          select(row.id);
        }
      });
      list.appendChild(node);
      return { node, box };
    });

    function select(id) {
      current = id;
      paint();
    }

    function paint() {
      const query = search.value.trim().toLowerCase();
      let visible = 0;
      rowNodes.forEach((entry, index) => {
        const hit = !query || rows[index].search.indexOf(query) >= 0;
        entry.node.hidden = !hit;
        if (hit) visible += 1;
        const isSelected = rows[index].id === current;
        entry.box.checked = isSelected;
        entry.node.className = 'rpc-token-item' + (isSelected ? ' is-selected' : '');
      });
      empty.hidden = rows.length > 0;
      listWrap.hidden = rows.length === 0;
      noMatch.hidden = rows.length === 0 || visible > 0;
      apply.disabled = !(current > 0);
    }

    function submitManual() {
      if (credential) {
        const picked = manualInputCredential(manualInput.value, tokens);
        if (picked.error === 'invalid') {
          notify(t('cv.root.manualInvalid'), 'error');
          manualInput.focus();
          return;
        }
        if (picked.error === 'unavailable') {
          notify(t('jev.cred.manualUnavailable'), 'error');
          manualInput.focus();
          return;
        }
        finish(picked.credential);
        return;
      }
      const result = manualInputRoot(manualInput.value, tokens);
      if (result.error === 'invalid') {
        notify(t('cv.root.manualInvalid'), 'error');
        manualInput.focus();
        return;
      }
      if (result.error === 'orphan') {
        notify(t('cv.root.orphanInvalid'), 'error');
        manualInput.focus();
        return;
      }
      if (result.mapped) notify(tf('cv.root.mappedToRoot', { id: result.root }));
      finish(result.root);
    }

    function finish(value) {
      document.removeEventListener('keydown', onKey, true);
      overlay.remove();
      resolve(value);
    }
    function onKey(event) {
      if (event.key === 'Escape') {
        event.stopPropagation();
        finish(null);
      }
    }

    closeBtn.addEventListener('click', () => finish(null));
    cancel.addEventListener('click', () => finish(null));
    overlay.addEventListener('click', event => {
      if (event.target === overlay) finish(null);
    });
    apply.addEventListener('click', () => {
      if (current > 0) finish(current);
    });
    search.addEventListener('input', paint);
    manualBtn.addEventListener('click', submitManual);
    manualInput.addEventListener('keydown', event => {
      if (event.key === 'Enter') {
        event.preventDefault();
        submitManual();
      }
    });
    document.addEventListener('keydown', onKey, true);
    paint();
    search.focus();
  });
}
