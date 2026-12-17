/* 决策服务配置页入口（仅装配）。
   页面只有一个 `<script type="module">` 入口（jev-detail.html → 本文件）；
   列表页是另一个页面（jev.html → jev-list.js），两者互不 import。 */
import { initJevDetailView } from './jev-detail-view.js';
import * as jevApi from './jev-api.js';
import { fetchTokenModels, fetchTokens } from './token-factory.js';
import { openCredentialTokenPicker } from './token-picker.js';
import './nav.js';

export * from './jev-api.js';

initJevDetailView({
  listServices: jevApi.listServices,
  createService: jevApi.createService,
  updateService: jevApi.updateService,
  deleteService: jevApi.deleteService,
  testService: jevApi.testService,
  fetchTokens,
  fetchTokenModels,
  openTokenPicker: openCredentialTokenPicker,
});
