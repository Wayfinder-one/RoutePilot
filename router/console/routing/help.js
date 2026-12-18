/* RTHelp · 画布页标题旁的 `?` 悬停说明
   ------------------------------------------------------------------
   页面只保留一个 fixed 定位的气泡（#cvHelpTip），所以不会被检查器的
   overflow:auto 裁切。按钮通过 data-help 指定 i18n key，显示瞬间才用
   tf() 取文案：切语言后下一次悬停即为新语言。
   悬停 120ms 显示；focus 立即显示；移出/blur/Esc/滚动/resize 隐藏。
   ------------------------------------------------------------------ */
import { t, tf } from '../i18n.js';

const TIP_ID = 'cvHelpTip';
const SHOW_DELAY = 120;

let bound = false;
let anchor = null;
let timer = 0;

const escAttr = value => String(value == null ? '' : value)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

function tipEl() {
  return document.getElementById(TIP_ID);
}

function helpVarsOf(node) {
  try { return JSON.parse(node.dataset.helpVars || '{}'); } catch (error) { return {}; }
}

function placeTip(node) {
  const tip = tipEl();
  if (!tip) return;
  const box = node.getBoundingClientRect();
  const width = tip.offsetWidth;
  const height = tip.offsetHeight;
  const maxLeft = Math.max(8, window.innerWidth - width - 8);
  const left = Math.min(Math.max(8, box.left + box.width / 2 - width / 2), maxLeft);
  const above = box.top - height - 8;
  const below = above < 8;
  const top = below
    ? Math.max(8, Math.min(box.bottom + 8, window.innerHeight - height - 8))
    : above;
  tip.style.left = left + 'px';
  tip.style.top = top + 'px';
  tip.classList.toggle('is-below', below);
  const arrow = Math.max(12, Math.min(box.left + box.width / 2 - left, width - 12));
  tip.style.setProperty('--tip-arrow', arrow + 'px');
}

function showTip(node) {
  clearTimeout(timer);
  const key = node && node.dataset ? node.dataset.help : '';
  const tip = tipEl();
  if (!key || !tip || !node.isConnected) return;
  const text = tf(key, helpVarsOf(node));
  if (!text) return;
  if (anchor && anchor !== node) anchor.removeAttribute('aria-describedby');
  tip.textContent = text;
  tip.hidden = false;
  anchor = node;
  node.setAttribute('aria-describedby', TIP_ID);
  placeTip(node);
}

function hideTip() {
  clearTimeout(timer);
  const tip = tipEl();
  if (tip) tip.hidden = true;
  if (anchor) anchor.removeAttribute('aria-describedby');
  anchor = null;
}

function anchorOf(event) {
  const target = event.target;
  return target && target.closest ? target.closest('.rtc-help') : null;
}

export function initHelp() {
  if (bound) return;
  bound = true;
  document.addEventListener('mouseover', event => {
    const node = anchorOf(event);
    if (!node) return;
    clearTimeout(timer);
    timer = setTimeout(() => showTip(node), SHOW_DELAY);
  });
  document.addEventListener('mouseout', event => {
    if (anchorOf(event)) hideTip();
  });
  document.addEventListener('focusin', event => {
    const node = anchorOf(event);
    if (node) showTip(node);
  });
  document.addEventListener('focusout', event => {
    if (anchorOf(event)) hideTip();
  });
  document.addEventListener('click', event => {
    const node = anchorOf(event);
    const tip = tipEl();
    if (node && tip && tip.hidden) showTip(node);
  });
  document.addEventListener('pointerdown', event => {
    if (anchor && !anchor.contains(event.target)) hideTip();
  }, true);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') hideTip();
  });
  window.addEventListener('scroll', hideTip, true);
  window.addEventListener('resize', hideTip);
}

export function helpButton(key) {
  return '<button type="button" class="rtc-help" data-help="' + escAttr(key) +
    '" aria-label="' + escAttr(t('cv.help')) + '">?</button>';
}
