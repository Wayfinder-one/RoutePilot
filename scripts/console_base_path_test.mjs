import test from 'node:test';
import assert from 'node:assert/strict';

globalThis.window = { location: new URL('https://console.test/console/index.html') };

const { adminUrl, api, consoleHref, consoleUrl } = await import('../router/console/api.js');

function useLocation(value) {
  window.location = new URL(value);
}

function fetchResponse(body, { status = 200, headers = {} } = {}) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    text: async () => text,
  };
}

test('adminUrl supports standalone and mounted console paths', () => {
  useLocation('https://console.test/console/index.html');
  assert.equal(adminUrl('/admin/trees'), 'https://console.test/admin/trees');
  useLocation('https://console.test/routepilot/console/index.html');
  assert.equal(adminUrl('/admin/trees'), 'https://console.test/routepilot/admin/trees');
  useLocation('https://console.test/ai-admin/routepilot/console/index.html');
  assert.equal(adminUrl('/admin/trees?full=1'), 'https://console.test/ai-admin/routepilot/admin/trees?full=1');
});

test('consoleUrl preserves replay query and encoded decision id', () => {
  useLocation('https://console.test/routepilot/console/logs.html');
  assert.equal(
    consoleUrl('/console/routing.html?request=id%20with%2Fspace%3F#trace'),
    'https://console.test/routepilot/console/routing.html?request=id%20with%2Fspace%3F#trace'
  );
});

test('consoleHref keeps embed mode and resolves the mounted prefix', () => {
  /* 页面内导航（JEV 列表/详情/返回）必须走这里：embed=1 是页面级模式，
     原始相对地址会丢掉查询串并在 iframe 里重新长出独立部署的顶栏。 */
  useLocation('https://console.test/console/jev.html?embed=1');
  assert.equal(
    consoleHref('jev-detail.html?id=svc'),
    'https://console.test/console/jev-detail.html?id=svc&embed=1'
  );
  useLocation('https://console.test/routepilot/console/jev-detail.html?id=svc&embed=1');
  assert.equal(
    consoleHref('jev.html'),
    'https://console.test/routepilot/console/jev.html?embed=1'
  );
  useLocation('https://console.test/routepilot/console/jev.html');
  assert.equal(consoleHref('jev-detail.html'), 'jev-detail.html');
});

test('api sends credentials and resolved admin URL', async () => {
  useLocation('https://console.test/ai-admin/routepilot/console/index.html');
  const originalFetch = globalThis.fetch;
  let captured;
  globalThis.fetch = async (url, init) => {
    captured = { url, init };
    return fetchResponse({ trees: [] });
  };
  try {
    await api.get('/admin/trees');
    assert.equal(captured.url, 'https://console.test/ai-admin/routepilot/admin/trees');
    assert.equal(captured.init.credentials, 'same-origin');
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('embedded 401 notifies parent once and 403 stays local', async () => {
  useLocation('https://console.test/routepilot/console/index.html?embed=1');
  const messages = [];
  window.parent = {
    postMessage: (body, origin) => messages.push({ body, origin }),
  };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => fetchResponse(
    { detail: 'unauthorized' }, { status: 401 }
  );
  try {
    await assert.rejects(api.get('/admin/trees'), error => error.status === 401);
    assert.deepEqual(messages, [{
      body: { type: 'routepilot:session-expired' },
      origin: 'https://console.test',
    }]);
    globalThis.fetch = async () => fetchResponse(
      { detail: 'forbidden' }, { status: 403 }
    );
    await assert.rejects(api.get('/admin/trees'), error => error.status === 403);
    assert.equal(messages.length, 1);
  } finally {
    globalThis.fetch = originalFetch;
    window.parent = window;
  }
});

test('api.text returns the raw body and response headers', async () => {
  useLocation('https://console.test/console/logs.html');
  const originalFetch = globalThis.fetch;
  let captured;
  const line = '{"_time":"2026-12-03T08:15:00Z","_msg":"{}","event_type":"routepilot.decision","event_id":"a"}\n';
  globalThis.fetch = async (url, init) => {
    captured = { url, init };
    return fetchResponse(line, {
      headers: {
        'Content-Type': 'application/x-ndjson; charset=utf-8',
        'X-RoutePilot-Event-Count': '1',
      },
    });
  };
  try {
    const result = await api.text(
      'POST', '/admin/requests/export', { ids: ['a'] }, { timeoutMs: 60000 }
    );
    assert.equal(result.text, line);
    assert.equal(result.headers.get('X-RoutePilot-Event-Count'), '1');
    assert.equal(captured.init.body, JSON.stringify({ ids: ['a'] }));
    assert.equal(captured.init.headers['Content-Type'], 'application/json');
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('api.req reuses response text for errors and keeps invalid success JSON compatible', async () => {
  useLocation('https://console.test/console/logs.html');
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => fetchResponse('upstream export unavailable', {
      status: 502,
    });
    await assert.rejects(
      api.get('/admin/requests/export'),
      error => error.status === 502 && error.detail === 'upstream export unavailable'
    );

    globalThis.fetch = async () => fetchResponse('{not json');
    assert.deepEqual(await api.get('/admin/trees'), {});
  } finally {
    globalThis.fetch = originalFetch;
  }
});
