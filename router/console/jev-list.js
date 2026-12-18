/* 决策服务列表页入口（仅装配）。
   静态 import 视图层与数据层，把「拉目录 / 删服务」交给 initJevListView。

   页面只有一个 `<script type="module">` 入口（jev.html → 本文件）；配置页是
   另一个页面（jev-detail.html → jev-detail.js），两者互不 import。 */
import { initJevListView } from './jev-list-view.js';
import * as jevApi from './jev-api.js';
import './nav.js';

export * from './jev-api.js';

initJevListView({
  listServices: jevApi.listServices,
  deleteService: jevApi.deleteService,
});
