import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext as runVM } from 'node:vm';
import { NavigationGeneration, awaitingArticleRewrite, processingArticle, readableArticle, readyReprojectedSource } from './workshop/article-read.mjs';
import { pollOrder, purchaseConfiguration, quoteConfigurationLabel, readOrder, resumableCheckoutURL, sameScope, uuid, validQuote, validScope, validLibrary } from './workshop/commerce.mjs';
import { articlePresentation, articleSearchParams, displayArticleTitle, CatalogRequestError, configurationLabel, DEFAULT_COLLECTION_POLL_INTERVAL_MS, delay, filterArticles, legacyArticleBlocks, localImageURL, prioritizeReadableTitle, readCollection, requestArticleJSON, requestInitialYears, requestJSON, requestStoredSelector, selectedIndexSessionPreference, selectorLabel, startSavedSelectorReads, trimArticleSearch, vehicleSelectorPath } from './workshop/catalog.mjs';
import { loadModelVariants, matchesRetainedReaderSession, retainedReaderBodyComplete, workshopRole } from './workshop/catalog.mjs';
import { LOAD_STAGES, loadingProgress } from './workshop/progress.mjs';

const paidPagePreferences = 'workshop-index-pages, workshop-index-live-pages';

// The app sections below run without the module bootstrap. Model the ordinary
// paid path unless a test explicitly opts into the open demo.
function runInNewContext(code, context) {
  context.openDemo ??= false;
  context.selectPreview ??= null;
  context.resumableCheckoutURL ??= resumableCheckoutURL;
  context.sameScope ??= sameScope;
  context.validScope ??= validScope;
  context.delay ??= delay;
  context.matchesRetainedReaderSession ??= matchesRetainedReaderSession;
  context.retainedReaderBodyComplete ??= retainedReaderBodyComplete;
  context.demoPath ??= path => path;
  context.articleSearchParams ??= articleSearchParams;
  context.displayArticleTitle ??= displayArticleTitle;
  context.trimArticleSearch ??= trimArticleSearch;
  context.requestInitialYears ??= params => requestInitialYears(params, context.requestJSON);
  context.requestStoredSelector ??= requestStoredSelector;
  context.vehicleSelectorPath ??= vehicleSelectorPath;
  context.loadModelVariants ??= loadModelVariants;
  context.deferredArticleFigures ??= null;
  context.paidOrder ??= null;
  context.articleIndexOrigin ??= null;
  context.articleIndexHistorySession ??= null;
  context.articlePage ??= 0;
  context.articleCategory ??= '';
  context.articleCategories ??= [];
  context.indexCategory ??= '';
  context.articleIndexPagePreferences ??= paidPagePreferences;
  context.indexPage ??= null;
  context.pendingIndexPage ??= null;
  context.performance ??= performance;
  context.pickerStates ??= new Map();
  context.cancelPickerRefreshes ??= () => {};
  context.selectorCache ??= new Map();
  context.selectorCacheLifetime ??= 30_000;
  context.selectorCacheSize ??= 32;
  context.cachedSelector ??= () => null;
  context.selectorLabel ??= selectorLabel;
  context.merchant ??= null;
  context.merchantRequest ??= null;
  context.merchantReadFailed ??= false;
  context.purchaseRetrying ??= false;
  context.failedQuoteScope ??= null;
  context.purchaseConfigPath ??= '/workshop/purchase-config.json';
  context.checkoutModeReady ??= null;
  context.testStripeMode ??= false;
  return runVM(code, context);
}

test('loading progress uses fixed ordered stages and caps incomplete hydration', () => {
  assert.deepEqual(LOAD_STAGES.map(stage => stage.key), ['year', 'make', 'model', 'configuration', 'articles', 'article']);
  assert.equal(loadingProgress('make', { complete: true }).complete, true);
  const partial = loadingProgress('make', { attempt: 40, attempts: 40, hydrating: true });
  assert.equal(partial.step, 2);
  assert.equal(partial.total, 6);
  assert.equal(partial.percent, null);
});

test('selectable makes and models show just their names regardless of regional evidence', () => {
  assert.equal(selectorLabel('model', { name: 'Avanza', market_unverified: true }), 'Avanza');
  assert.equal(selectorLabel('model', { name: '4Runner' }), '4Runner');
  assert.equal(selectorLabel('make', { name: 'Toyota', market_unverified: true }), 'Toyota');
  assert.equal(selectorLabel('make', { id: 'bmw', name: 'Bmw' }), 'BMW');
  assert.equal(selectorLabel('year', { year: 2024 }), '2024');
  assert.equal(selectorLabel('configuration', { engine: '2.0' }), '2.0 L');
});

test('partial selector hydration expands until complete', async () => {
  const versions = [
    { items: [{ id: 'toyota' }], complete: false, hydrating: true },
    { items: [{ id: 'toyota' }, { id: 'ford' }], complete: true, hydrating: false },
  ];
  const updates = [];
  const attempts = [];
  const result = await readCollection(async () => versions.shift(), { onUpdate: (data, meta) => { updates.push(data.items.length); attempts.push(meta.attempt); }, wait: async () => {} });
  assert.deepEqual(updates, [1, 2]);
  assert.deepEqual(attempts, [1, 2]);
  assert.equal(result.complete, true);
});

test('persistent partial and empty scopes stop polling without claiming completeness', async () => {
  for (const items of [[], [{ id: 'partial' }]]) {
    let calls = 0;
    const result = await readCollection(async () => { calls++; return { items, complete: false, hydrating: true }; }, { attempts: 3, wait: async () => {} });
    assert.equal(calls, 3); assert.equal(result.timedOut, true); assert.equal(result.complete, false);
  }
});

test('a transient refresh preserves an already visible list in the current scope', async () => {
  const first = { items: [{ id: 'stored' }], complete: false, hydrating: true };
  const unavailable = new CatalogRequestError('Refresh unavailable', { status: 503 });
  for (const error of [unavailable, new CatalogRequestError('Network unavailable')]) {
    const updates = [];
    const result = await readCollection(async () => {
      if (updates.length) throw error;
      return first;
    }, { onUpdate: data => updates.push(data), wait: async () => {} });
    assert.deepEqual(updates, [first]);
    assert.deepEqual(result, { ...first, refreshFailed: true });
  }
  await assert.rejects(readCollection(async () => { throw unavailable; }), unavailable);
});

test('access and rate limit responses retain their status when the error body times out', async () => {
  const keepAlive = setTimeout(() => {}, 1000);
  try {
    for (const status of [401, 403, 404, 410, 429]) {
      await assert.rejects(requestJSON('/articles', {
        timeout: 10,
        fetcher: async (_path, { signal }) => ({
          ok: false,
          status,
          headers: new Headers(status === 429 ? { 'Retry-After': '2' } : {}),
          json: () => new Promise((_, reject) => {
            signal.addEventListener('abort', () => reject(signal.reason), { once: true });
          }),
        }),
      }), error => error instanceof CatalogRequestError && error.status === status &&
        error.retryAfterSeconds === (status === 429 ? 2 : 0));
    }
  } finally {
    clearTimeout(keepAlive);
  }
});

test('a denied refresh reaches the authorization handler after a visible list', async () => {
  for (const status of [401, 403, 404, 410]) {
    const denial = new CatalogRequestError('Access unavailable', { status });
    let attempts = 0;
    const opening = readCollection(async () => {
      if (attempts++) throw denial;
      return { items: [{ id: 'stored' }], complete: false, hydrating: true };
    }, { wait: async () => {} });
    await assert.rejects(opening, denial);
  }
});

for (const readyAtProbe of [true, false]) {
  test(`one stored probe ${readyAtProbe ? 'opens available choices early' : 'keeps ordinary polling deadlines'}`, async () => {
    const pending = { items: [], complete: false, hydrating: true };
    const ready = { items: [{ year: 2024 }], complete: true, hydrating: false };
    const normalReads = [], earlyReads = [];
    let clock = 0;
    const result = await readCollection(async () => {
      normalReads.push(clock);
      clock += 180;
      return normalReads.length === 1 ? pending : ready;
    }, {
      now: () => clock,
      wait: async ms => { clock += ms; },
      emptyProbe: async timeout => {
        earlyReads.push({ at: clock, timeout });
        clock += 180;
        return readyAtProbe ? ready : pending;
      },
    });
    assert.deepEqual(result, ready);
    assert.deepEqual(earlyReads, [{ at: 530, timeout: 500 }]);
    assert.deepEqual(normalReads, readyAtProbe ? [0] : [0, 1680]);
  });
}

test('a partial list with visible choices keeps the normal polling cadence', async () => {
  const partial = { items: [{ id: 'first' }], complete: false, hydrating: true };
  const ready = { ...partial, complete: true, hydrating: false };
  const steps = [partial, ready];
  const waits = [];
  await readCollection(async () => steps.shift(), {
    wait: async ms => { waits.push(ms); },
    emptyProbe: async () => assert.fail('a nonempty picker should not probe early'),
  });
  assert.deepEqual(waits, [1500]);
});

test('a second early check of an empty owned index keeps the regular poll', async () => {
  const pending = { items: [], complete: false, hydrating: true };
  const partial = { ...pending, items: [{ id: 'first' }] };
  const complete = { ...partial, complete: true, hydrating: false };
  let clock = 0;
  const normal = [], early = [], updates = [];
  const result = await readCollection(async () => {
    normal.push(clock);
    return normal.length === 1 ? pending : complete;
  }, {
    now: () => clock,
    wait: async ms => { clock += ms; },
    emptyProbeDelays: [350, 900],
    emptyProbe: async () => {
      early.push(clock);
      return early.length === 1 ? pending : partial;
    },
    onUpdate: response => { updates.push([clock, response.items.length]); },
  });
  assert.equal(result, complete);
  assert.deepEqual(early, [350, 900]);
  assert.deepEqual(normal, [0, 1500]);
  assert.deepEqual(updates, [[0, 0], [900, 1], [1500, 1]]);
});

test('visible selector choices back off within the one-minute window', async () => {
  const partial = { items: [{ id: 'envision-awd' }], complete: false, hydrating: true };
  let clock = 0;
  const reads = [];
  const timeouts = [];
  const result = await readCollection(async timeout => {
    reads.push(clock);
    timeouts.push(timeout);
    clock += 150;
    return partial;
  }, {
    backoffWithChoices: true,
    now: () => clock,
    wait: async ms => { clock += ms; },
  });
  assert.deepEqual(reads, [0, 1650, 3300, 4950, 6600, 8250, 11400, 17550, 29700, 41850, 54000]);
  assert.equal(timeouts.at(-1), 6000);
  assert.ok(reads.at(-1) < 60_000);
  assert.equal(result.timedOut, true);
  assert.equal(result.complete, false);
  assert.deepEqual(result.items, partial.items);
});

test('a selector awaiting its first rows reduces polling after the initial window', async () => {
  const pending = { items: [], complete: false, hydrating: true };
  const reads = [];
  let clock = 0;
  const result = await readCollection(async () => {
    reads.push(clock);
    return pending;
  }, {
    backoffWithChoices: true, backoffWithoutChoices: true,
    now: () => clock, wait: async ms => { clock += ms; },
  });
  assert.deepEqual(reads, [0, 1500, 3000, 4500, 6000, 7500, 9000, 12000, 18000, 30000, 42000, 54000]);
  assert.deepEqual(result, { ...pending, timedOut: true });
});

test('a make or model picker waiting for its first choice keeps the fast cadence through a supplier job', async () => {
  const pending = { items: [], complete: false, hydrating: true };
  const first = { ...pending, items: [{ id: 'enclave-awd' }] };
  let clock = 0;
  const result = await readCollection(async () => clock >= 16_000 ? first : pending, {
    backoffWithChoices: true, backoffWithoutChoices: true, stopWithChoices: true,
    now: () => clock, wait: async ms => { clock += ms; },
  });
  assert.equal(clock, 16_500);
  assert.deepEqual(result, first);
});

test('a second supplier can publish choices within the original picker cadence', async () => {
  let clock = 0;
  const rows = [{ id: 'first' }];
  const later = { items: [...rows, { id: 'second' }], complete: true, hydrating: false };
  const result = await readCollection(async () =>
    clock >= 6500 ? later : { items: rows, complete: false, hydrating: true }, {
    backoffWithChoices: true, now: () => clock, wait: async ms => { clock += ms; },
  });
  assert.equal(clock, 7500);
  assert.deepEqual(result, later);
});

test('a saved choice missing from a partial list keeps the normal polling cadence', async () => {
  const partial = { items: [{ id: 'other' }], complete: false, hydrating: true };
  const found = { ...partial, items: [{ id: 'saved' }] };
  const replies = [partial, partial, found];
  const waits = [];
  const result = await readCollection(async () => replies.shift(), {
    desired: 'saved', backoffWithChoices: true, wait: async ms => { waits.push(ms); },
  });
  assert.deepEqual(waits, [1500, 1500]);
  assert.deepEqual(result, found);
});

test('obsolete requests never publish their result after vehicle selection changes', async () => {
  const controller = new AbortController();
  let resolveRead, updates = 0;
  const read = readCollection(() => new Promise(resolve => { resolveRead = resolve; }), { signal: controller.signal, onUpdate: () => updates++ });
  controller.abort(); resolveRead({ items: [{ id: 'old-vehicle' }], complete: true });
  await assert.rejects(read, { name: 'AbortError' }); assert.equal(updates, 0);
});

test('a saved choice can resume from a partially hydrated list', async () => {
  let calls = 0;
  const result = await readCollection(async () => { calls++; return { items: [{ id: 'saved' }], complete: false, hydrating: true }; }, { desired: 'saved' });
  assert.equal(calls, 1); assert.equal(result.complete, false);
});

test('transport errors, malformed payloads and authentication failures remain failures', async () => {
  await assert.rejects(readCollection(async () => ({ items: null })), /unreadable list/);
  await assert.rejects(requestJSON('/x', { fetcher: async () => new Response('{}', { status: 404 }) }), /could not be found/);
  await assert.rejects(requestJSON('/x', { fetcher: async () => new Response('{}', { status: 401 }) }), /cannot access/);
  await assert.rejects(requestJSON('/x', { fetcher: async () => new Response('invalid') }), /unreadable response/);
});

const selectorOrigin = 'https://autodata.curtis.click';
const makePath = '/v1/catalog/years/2024/makes?region=US';
const modelPath = '/v1/catalog/years/2024/makes/buick-truck/models?region=US';
const enginePath = '/v1/catalog/years/2024/makes/buick-truck/models/envision-awd/configurations?region=US';

function usePublicSelectorEntry(t) {
  const original = Object.getOwnPropertyDescriptors(globalThis);
  const entry = { dataset: { publicSelectors: 'true', directSelectorOrigin: selectorOrigin } };
  const storage = new Map();
  Object.defineProperties(globalThis, {
    location: { configurable: true, value: { origin: 'https://autodata.cars.tk' } },
    document: { configurable: true, value: { getElementById: () => entry } },
    sessionStorage: { configurable: true, value: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) } },
  });
  t.after(() => {
    for (const name of ['location', 'document', 'sessionStorage']) {
      if (original[name]) Object.defineProperty(globalThis, name, original[name]);
      else Reflect.deleteProperty(globalThis, name);
    }
  });
  return entry;
}

test('the direct connection sends eligible public US selector reads without credentials', async t => {
  const entry = usePublicSelectorEntry(t);
  const deadlines = [];
  const schedule = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (callback, delay, ...args) => {
    deadlines.push(delay);
    return schedule(callback, delay, ...args);
  });
  const payload = { items: [{ id: 'envision-awd' }], complete: false, hydrating: true };
  for (const path of [makePath, modelPath, enginePath, modelPath + '&stored_only=1']) {
    const data = await requestJSON(path, { cache: 'default', fetcher: async (url, request) => {
      assert.equal(url, selectorOrigin + path);
      assert.equal(request.credentials, 'omit');
      assert.equal(request.redirect, 'error');
      assert.equal(request.referrerPolicy, 'no-referrer');
      assert.equal(request.cache, 'default');
      return Response.json(payload);
    } });
    assert.deepEqual(data, payload);
  }
  assert.deepEqual(deadlines, [175, 1500, 200, 1500, 400, 1500, 200, 1500]);
  const sameOrigin = path => async (url, request) => {
    assert.equal(url, path);
    assert.equal(request.credentials, 'same-origin');
    return Response.json(payload);
  };
  for (const path of ['/v1/catalog/years', makePath + '&stored_only=1', makePath.replace('US', 'CA'), '/v1/workshop/library',
    '/v1/workshop/checkout', '/v1/catalog/vehicles/a/articles/b', modelPath.replace('US', 'CA')]) {
    await requestJSON(path, { fetcher: sameOrigin(path) });
  }
  await requestJSON(modelPath, { headers: { Authorization: 'fixture-only' }, fetcher: sameOrigin(modelPath) });
  await requestJSON(enginePath, { preferSameOrigin: true, fetcher: sameOrigin(enginePath) });
  entry.dataset.publicSelectors = 'false';
  await requestJSON(modelPath, { fetcher: sameOrigin(modelPath) });
});

test('the direct selector transport honors cancellation and rate limits before falling back on a failed connection', async t => {
  usePublicSelectorEntry(t);
  const { requestJSON: read } = await import('./workshop/catalog.mjs?direct-selector-fallback');
  const calls = [];
  const navigation = new AbortController();
  await assert.rejects(read(modelPath, { signal: navigation.signal, fetcher: async url => {
    calls.push(url);
    navigation.abort();
    throw navigation.signal.reason;
  } }), { name: 'AbortError' });
  assert.deepEqual(calls.splice(0), [selectorOrigin + modelPath]);
  await assert.rejects(read(modelPath, { fetcher: async url => {
    calls.push(url);
    return Response.json({ error: { code: 'RATE_LIMITED' } }, { status: 429, headers: { 'Retry-After': '8' } });
  } }), error => error.status === 429 && error.retryAfterSeconds === 8);
  assert.deepEqual(calls.splice(0), [selectorOrigin + modelPath]);

  const payload = { items: [{ id: 'envision-awd' }], complete: true };
  const interruptedRequests = [];
  const fetcher = async (url, { signal }) => {
    calls.push(url);
    if (url.startsWith(selectorOrigin)) {
      interruptedRequests.push(signal);
      return new Promise(() => {});
    }
    return Response.json(payload);
  };
  assert.deepEqual(await read(makePath, { fetcher }), payload);
  assert.deepEqual(await read(modelPath, { fetcher: async url => {
    calls.push(url);
    return Response.json(payload);
  } }), payload);
  assert.deepEqual(calls.splice(0), [selectorOrigin + makePath, makePath, selectorOrigin + modelPath]);
  assert.deepEqual(await read(makePath, { fetcher }), payload);
  assert.deepEqual(calls.splice(0), [makePath]);
  assert.deepEqual(await read(modelPath, { fetcher }), payload);
  assert.deepEqual(await read(enginePath, { fetcher }), payload);
  assert.deepEqual(calls, [selectorOrigin + modelPath, modelPath, enginePath]);
  assert.deepEqual(interruptedRequests.map(signal => signal.aborted), [true, true]);
});

test('the cold same-origin make read stays on that route for a repeat of the same year', async t => {
  usePublicSelectorEntry(t);
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const { rememberSameOriginMake } = await import('./workshop/catalog.mjs?remember-origin');
  rememberSameOriginMake(makePath);
  const { requestJSON: reopened } = await import('./workshop/catalog.mjs?reopened-origin');
  const complete = { items: [{ id: 'buick-truck' }], complete: true };
  const send = expected => async url => {
    assert.equal(url, expected);
    return Response.json(complete);
  };
  await reopened(makePath, { fetcher: send(makePath) });
  const anotherYear = makePath.replace('2024', '2023');
  await reopened(anotherYear, { fetcher: send(selectorOrigin + anotherYear) });
  await reopened(modelPath, { fetcher: send(selectorOrigin + modelPath) });
  now += 30001;
  await reopened(makePath, { fetcher: send(selectorOrigin + makePath) });
});

test('procedure order and illustrations are retained; empty legacy steps use full text', () => {
  const steps = [{ number: 9, heading: 'Remove', instructions: ['Keep original instruction'], image_ids: ['image-1'] }, { number: 2, instructions: ['Install'] }];
  assert.deepEqual(articlePresentation({ steps }).steps, steps);
  const old = articlePresentation({ steps: [{ number: 1, instructions: [] }], body: 'Retained full text' });
  assert.equal(old.legacy, true); assert.equal(old.body, 'Retained full text'); assert.deepEqual(old.steps, []);
  assert.deepEqual(articlePresentation({ steps: [steps[0], {}], body: 'All instructions' }).steps, []);
});

test('ordered document blocks are preferred over compatibility steps', () => {
  const presentation = articlePresentation({
    steps: [{ number: 1, instructions: ['legacy projection'] }],
    document: { blocks: [
      { type: 'heading', text: 'REMOVAL', source_order: 1 },
      { type: 'image', image_id: 'figure-1', source_order: 2 },
      { type: 'paragraph', text: 'Remove the seal.', source_order: 3 },
    ] },
  });
  assert.deepEqual(presentation.documentBlocks.map(block => block.type), ['heading', 'image', 'paragraph']);
  assert.deepEqual(presentation.steps, [{ number: 1, instructions: ['legacy projection'] }]);
  assert.deepEqual(presentation.blocks, []);
});

test('flattened legacy article text becomes ordered readable blocks', () => {
  const blocks = legacyArticleBlocks('SERVICE PROCEDURE 1.Remove the cover. 2.Install the gasket. NOTE: Tighten evenly.');
  assert.deepEqual(blocks.map(block => block.type), ['heading', 'step', 'step']);
  assert.equal(blocks[1].number, 1);
  assert.equal(blocks[1].parts[0].text, 'Remove the cover.');
  assert.equal(blocks[2].parts[0].text, 'Install the gasket.');
  assert.deepEqual(blocks[2].parts[1], { type: 'callout', label: 'NOTE', text: 'Tighten evenly.' });
  assert.deepEqual(legacyArticleBlocks('CIRCUIT DESCRIPTION If the ECU detects trouble.').map(block => block.type), ['heading', 'paragraph']);
});

test('article paragraph boundaries remain visible to the reader', () => {
  const blocks = legacyArticleBlocks('ACCELERATION TYPE\n\nRemote sensors are mounted in the vehicle.\n\nThey cannot be repaired.');
  assert.deepEqual(blocks.map(block => block.type), ['heading', 'paragraph', 'paragraph']);
  assert.equal(blocks[1].text, 'Remote sensors are mounted in the vehicle.');
  assert.equal(blocks[2].text, 'They cannot be repaired.');
});

test('legacy descriptions get readable paragraph breaks without changing text order', () => {
  const body = 'First sentence explains the system. Second sentence identifies the location. Third sentence describes the connector. Fourth sentence explains the service limit.';
  const blocks = legacyArticleBlocks(body);
  assert.deepEqual(blocks.map(block => block.type), ['paragraph', 'paragraph']);
  assert.equal(`${blocks[0].text} ${blocks[1].text}`, body);
});

test('image rendering does not contact original providers or accept script URLs', () => {
  assert.equal(localImageURL('/images/a.png', 'http://localhost:8080'), null);
  assert.equal(localImageURL('/v1/catalog/images/v2.opaque', 'http://localhost:8080'), 'http://localhost:8080/v1/catalog/images/v2.opaque');
  for (const url of ['https://provider.example/a.png', '//provider.example/a.png', 'javascript:alert(1)', 'data:image/svg+xml,<svg/>', 'artifact://missing']) assert.equal(localImageURL(url, 'http://localhost:8080'), null);
  assert.equal(localImageURL('data:image/png;base64,YQ==', 'http://localhost:8080', { compatibility: true }), 'data:image/png;base64,YQ==');
});

test('search matches all words without changing catalog order or IDs', () => {
  const articles = [{ id: 'one', title: 'Oil Pump Removal', kind: 'procedure' }, { id: 'two', title: 'Water Pump' }, { id: 'three', title: 'Oil Pump Installation' }];
  assert.deepEqual(filterArticles(articles, ' PUMP oil ').map(a => a.id), ['one', 'three']);
  assert.deepEqual(filterArticles(articles, ''), articles);
  assert.equal(configurationLabel({ engine: '2.0', trim: 'Base' }), '2.0 L / Base');
  assert.equal(configurationLabel({ engine: '2.0 L', trim: 'Sport' }), '2.0 L / Sport');
  assert.equal(configurationLabel({ engine: 'Hybrid' }), 'Hybrid');
  assert.equal(configurationLabel({ engine: '6.0', engine_variant: 'CNG', trim: 'Base' }), '6.0 L CNG / Base');
  assert.equal(configurationLabel({ engine_variant: 'LPG' }), 'LPG');
  assert.equal(configurationLabel({}), 'Base configuration');
});

const longArticleTitle = 'Rear axle (A+B) [R.*] alignment and torque specifications after replacing the right side drive shaft';

test('search switches to exact title beyond the protected keyword bounds', () => {
  const eight = 'one two three four five six seven eight';
  const nine = `${eight}\u0085nine`;
  assert.deepEqual(articleSearchParams(`\u0085${eight}\u00a0`), { q: eight });
  assert.deepEqual(articleSearchParams(nine), { title: nine });
  assert.deepEqual(articleSearchParams('𐐀'.repeat(120)), { q: '𐐀'.repeat(120) });
  assert.deepEqual(articleSearchParams('𐐀'.repeat(121)), { title: '𐐀'.repeat(121) });
  assert.deepEqual(articleSearchParams('𐐀'.repeat(1000)), { title: '𐐀'.repeat(1000) });
});

test('local exact title matching trims and folds the whole literal title', () => {
  const query = `ς ${longArticleTitle.toLowerCase()}`;
  const exact = { id: 'exact', title: `\u0085Σ ${longArticleTitle}\u00a0` };
  const extended = { id: 'extended', title: `${query} update` };
  const component = { id: 'component', title: 'Other article', component: query };
  const spacing = { id: 'spacing', title: query.replace('alignment and', 'alignment  and') };
  assert.deepEqual(filterArticles([extended, component, exact, spacing], ` ${query} `), [exact]);
});

test('copied component headings use exact scoped lookup across the eight-word cutoff', () => {
  for (const [component, title] of [
    ['Water Pump', 'Parts and Labor'],
    ['Left Rear Wheel Speed', 'Specifications Quick Reference'],
    ['Right Rear Wheel Speed Sensor', 'Specifications Quick Reference'],
    ['Pump · Rear (A+B)', 'Procedures (Service and Repair)'],
  ]) {
    const article = { id: 'exact', component, title, availability: 'available' };
    const other = { ...article, id: 'other', component: component + ' Cover' };
    const label = displayArticleTitle(title, component);
    const query = label.toLowerCase();
    assert.deepEqual(articleSearchParams(' ' + query + ' '), { title: query });
    assert.deepEqual(filterArticles([other, article], query), [article]);
    assert.deepEqual(prioritizeReadableTitle([other, article], query), [article, other]);
    assert.deepEqual(filterArticles([other, article], title), [other, article]);
  }
});

test('unrelated middle dots stay literal in keyword and exact title searches', () => {
  const short = 'Pump · Installation';
  const long = 'Pump · Installation after replacing the front cover and seal';
  const items = [{ title: 'Installation', component: 'Pump' }, { title: short }, { title: long }];
  assert.deepEqual(articleSearchParams(short), { q: short });
  assert.deepEqual(filterArticles(items, short), items.slice(1));
  assert.deepEqual(filterArticles(items, long), [items[2]]);
  assert.deepEqual(filterArticles([{ title: 'Pump · Index' }], 'Pump · Index'), [{ title: 'Pump · Index' }]);
});

const scope = { configuration_id: '11111111-1111-4111-8111-111111111111', region: 'US' };
const orderID = '22222222-2222-4222-8222-222222222222';
const quote = { version: 'v1', ...scope, product_key: 'workshop-configuration-v1', configuration_label: '2005 Toyota / 2.4L / US', amount_minor: 2000, currency: 'USD', purchase_terms_version: 'workshop-v1', purchasable: true };
test('quote requires server price and exact configuration/region', async () => {
  const { validQuote } = await import('./workshop/commerce.mjs');
  assert.equal(validQuote(quote, scope), true);
  for (const change of [{ amount_minor: 1 }, { region: 'CA' }, { purchase_terms_version: 'unknown' }, { configuration_id: orderID }, { purchasable: false }]) assert.equal(validQuote({ ...quote, ...change }, scope), false);
});
test('checkout URL validation preserves opaque fragment and rejects ambiguous hosts', async () => {
  const { hostedCheckoutURL } = await import('./workshop/commerce.mjs');
  const url = 'https://checkout.stripe.com/c/pay/cs_test_123#opaque%2Ffragment';
  assert.equal(hostedCheckoutURL(url), url);
  for (const value of ['https://checkout.stripe.com:443/c/pay/x', 'https://checkout.stripe.com.evil/c/pay/x', 'https://user@checkout.stripe.com/c/pay/x', 'https://checkout.stripe.com/c/pay/', 'https://checkout.stripe.com/c/pay/x\n', '//checkout.stripe.com/c/pay/x']) assert.equal(hostedCheckoutURL(value), null);
});
test('order discriminants cannot grant access or create automatic replacement', async () => {
  const { validOrder } = await import('./workshop/commerce.mjs');
  assert.equal(validOrder({ version: 'v1', ...scope, order_id: orderID, state: 'paid', retry_disposition: 'do_not_repay' }, orderID), true);
  assert.equal(validOrder({ version: 'v1', ...scope, order_id: orderID, state: 'paid', retry_disposition: 'new_key' }, orderID), false);
});

function orderPollFixture(responses, options = {}) {
  let elapsed = 0;
  const reads = [];
  const updates = [];
  const result = pollOrder(orderID, {
    earlyCheckoutCheck: true,
    ...options,
    now: () => elapsed,
    async wait(duration, signal) {
      elapsed += duration;
      options.afterWait?.(elapsed);
      signal?.throwIfAborted();
    },
    async request(path, { signal, timeout, onResponseDate }) {
      assert.equal(path, `/v1/workshop/orders/${orderID}`);
      assert.equal(signal, options.signal);
      reads.push({ time: elapsed, timeout });
      const response = responses.shift();
      assert.notEqual(response, undefined, 'unexpected extra order read');
      if (response instanceof Error) {
        elapsed += response.elapsed || 0;
        throw response;
      }
      onResponseDate?.(options.responseDate ?? new Date().toUTCString());
      if (typeof response !== 'string') return response;
      return { version: 'v1', ...scope, order_id: orderID, state: response,
        retry_disposition: ['expired', 'canceled'].includes(response) ? 'new_key' : 'do_not_repay' };
    },
    onUpdate: order => updates.push(order.state),
  });
  return { result, reads, updates, times: () => reads.map(read => read.time) };
}

test('checkout return checks once at 350 ms after an ordinary pending response', async () => {
  for (const state of ['open', 'processing']) {
    const probe = orderPollFixture([state, 'paid']);
    const result = await probe.result;
    assert.deepEqual(probe.times(), [0, 350]);
    assert.equal(probe.reads[1].timeout, 650);
    assert.deepEqual(probe.updates, [state, 'paid']);
    assert.equal(result.state, 'paid');
    assert.equal(result.timedOut, false);
  }
});

test('a matching hosted checkout return can check early without moving either fallback', async () => {
  const returnedCheckout = { ...scope, order_id: orderID,
    provider_expires_at: new Date(Date.now() + 60_000).toISOString() };
  const timeout = Object.assign(new TypeError('Probe timed out'), { elapsed: 100 });
  const lateTimeout = Object.assign(new TypeError('Later check timed out'), { elapsed: 400 });
  const busy = Object.assign(new Error('Try again'), { status: 429, retryable: true, retryAfterSeconds: 2 });
  const resumable = {
    ...returnedCheckout, version: 'v1', state: 'open', retry_disposition: 'do_not_repay',
    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_fixture',
  };
  const nearExpiry = {
    ...resumable, provider_expires_at: new Date(Date.now() + 1000).toISOString(),
  };
  for (const [label, responses, starts] of [
    ['early payment', ['open', 'paid'], [0, 250]],
    ['miss until the short fallback', ['open', 'processing', 'paid'], [0, 250, 350]],
    ['payment between the early and ordinary checks', ['open', 'open', 'processing', 'paid'], [0, 250, 350, 600]],
    ['a server-confirmed open checkout', ['open', 'open', resumable, 'paid'], [0, 250, 350, 600]],
    ['an open checkout near expiry on the server clock', ['open', 'open', nearExpiry, 'paid'], [0, 250, 350, 1000]],
    ['open without an active checkout link', ['open', 'open', 'open', 'paid'], [0, 250, 350, 1000]],
    ['miss until the regular fallback', ['open', 'open', 'processing', 'processing', 'paid'], [0, 250, 350, 600, 1000]],
    ['timeout at the short fallback', ['open', timeout, 'paid'], [0, 250, 350]],
    ['later check times out at the regular fallback', ['open', 'open', 'processing', lateTimeout, 'paid'], [0, 250, 350, 600, 1000]],
    ['overload', ['open', busy, 'paid'], [0, 250, 2250]],
    ['overload at the later check', ['open', 'processing', 'processing', busy, 'paid'], [0, 250, 350, 600, 2600]],
    ['provider reconciliation', ['open', 'reconciliation_required', 'paid'], [0, 250, 1250]],
    ['revoked', ['open', 'revoked'], [0, 250]],
  ]) {
    const probe = orderPollFixture(responses, { returnedCheckout });
    assert.equal((await probe.result).state, label === 'revoked' ? 'revoked' : 'paid', label);
    assert.deepEqual(probe.times(), starts, label);
    assert.equal(probe.reads[1].timeout, 100, label);
    if (starts.includes(600)) assert.equal(probe.reads[3].timeout, 400, label);
  }
});

test('the extra checkout return check requires current receipt scope and expiry', async () => {
  const returnedCheckout = { ...scope, order_id: orderID,
    provider_expires_at: new Date(Date.now() + 60_000).toISOString() };
  for (const [receipt, earlyCheckoutCheck] of [
    [{ ...returnedCheckout, order_id: scope.configuration_id }, true],
    [{ ...returnedCheckout, configuration_id: orderID }, true],
    [{ ...returnedCheckout, region: 'CA' }, true],
    [{ ...returnedCheckout, provider_expires_at: new Date(Date.now() + 500).toISOString() }, true],
    [{ ...returnedCheckout, provider_expires_at: 'invalid' }, true],
    [returnedCheckout, false],
  ]) {
    const probe = orderPollFixture(['open', 'paid'], { returnedCheckout: receipt, earlyCheckoutCheck });
    assert.equal((await probe.result).state, 'paid');
    assert.deepEqual(probe.times(), [0, earlyCheckoutCheck ? 350 : 1000]);
  }
});

test('checkout confirmation clean miss keeps the original schedule and adds one read', async () => {
  const probe = orderPollFixture(['open', 'open', 'processing', 'processing', 'paid']);
  assert.equal((await probe.result).state, 'paid');
  assert.deepEqual(probe.times(), [0, 350, 1000, 3000, 7000]);
});

test('ordinary order checks and reconciliation retain their first delay', async () => {
  for (const [state, earlyCheckoutCheck] of [['open', false], ['reconciliation_required', true], ['creating', true]]) {
    const probe = orderPollFixture([state, 'paid'], { earlyCheckoutCheck });
    assert.equal((await probe.result).state, 'paid');
    assert.deepEqual(probe.times(), [0, 1000]);
  }
});

test('checkout confirmation keeps terminal, invalid, and denied order responses terminal', async () => {
  for (const state of ['paid', 'expired', 'canceled', 'revoked']) {
    const probe = orderPollFixture([state]);
    assert.equal((await probe.result).state, state);
    assert.deepEqual(probe.times(), [0]);
  }
  const wrongOrder = { version: 'v1', ...scope, order_id: scope.configuration_id,
    state: 'open', retry_disposition: 'do_not_repay' };
  const wrong = orderPollFixture([wrongOrder]);
  await assert.rejects(wrong.result, /Payment status is unavailable/);
  assert.deepEqual(wrong.times(), [0]);
  const denied = orderPollFixture(['open', Object.assign(new Error('Order is unavailable'), { status: 404 })]);
  await assert.rejects(denied.result, /Order is unavailable/);
  assert.deepEqual(denied.times(), [0, 350]);
});

test('checkout confirmation respects failure backoff and retry hints', async () => {
  const retryable = (status, retryAfterSeconds) => Object.assign(new Error('Please retry'), { status, retryable: true, retryAfterSeconds });
  for (const [responses, times, outages] of [
    [[retryable(503, 2), 'open', 'paid'], [0, 2000, 4000], 1],
    [['open', retryable(429, 3), 'paid'], [0, 350, 3350], 1],
    [['open', retryable(503), 'paid'], [0, 350, 1350], 1],
    [['open', retryable(503), 'open', retryable(503), 'paid'], [0, 350, 1350, 3350, 7350], 2],
    [['open', 'reconciliation_required', 'paid'], [0, 350, 1350], 0],
    [['open', new TypeError('network unavailable'), 'paid'], [0, 350, 1000], 0],
  ]) {
    let announced = 0;
    const probe = orderPollFixture(responses, { onUnavailable: () => announced++ });
    assert.equal((await probe.result).state, 'paid');
    assert.deepEqual(probe.times(), times);
    assert.equal(announced, outages);
  }
});

test('checkout confirmation respects cancellation and absolute budget', async () => {
  const controller = new AbortController();
  const aborted = orderPollFixture(['open'], { signal: controller.signal, afterWait: () => controller.abort() });
  await assert.rejects(aborted.result, { name: 'AbortError' });
  assert.deepEqual(aborted.times(), [0]);
  const short = orderPollFixture(['open'], { budgetMs: 900 });
  assert.equal((await short.result).timedOut, true);
  assert.deepEqual(short.reads, [{ time: 0, timeout: 900 }]);
  const tight = orderPollFixture(['open', 'open', 'open'], { budgetMs: 1100 });
  assert.equal((await tight.result).timedOut, true);
  assert.deepEqual(tight.reads, [{ time: 0, timeout: 1100 }, { time: 350, timeout: 650 }, { time: 1000, timeout: 100 }]);
});

test('library requires nullable cursor and accepts revoked never-granted tombstone', async () => {
  const { validLibrary } = await import('./workshop/commerce.mjs');
  const item = { ...scope, library_item_id: orderID, label: 'Vehicle', access_state: 'revoked', granted_at: null };
  for (const next_cursor of [null, '', 'opaque+/=']) assert.equal(validLibrary({ version: 'v1', items: [item], next_cursor }), true);
  for (const bad of [{ version: 'v1', items: [] }, { version: 'v1', items: [], next_cursor: 4 }, { version: 'v1', items: [{ ...item, access_state: 'paid' }], next_cursor: null }]) assert.equal(validLibrary(bad), false);
});
test('library accepts a confirmed empty catalog for an owned available configuration', async () => {
  const { validLibrary } = await import('./workshop/commerce.mjs');
  const item = { ...scope, library_item_id: orderID, label: 'Vehicle', access_state: 'paid',
    granted_at: '2026-11-16T00:00:00Z', catalog_empty: true };
  const valid = item => validLibrary({ version: 'v1', items: [item], next_cursor: null });
  assert.equal(valid(item), true);
  for (const access_state of ['preparing', 'viewable', 'revoked']) {
    assert.equal(valid({ ...item, access_state }), false);
  }
  for (const value of [false, null, 'true']) assert.equal(valid({ ...item, catalog_empty: value }), false);
  assert.equal(valid({ ...item, catalog_available: false }), false);
});
test('checkout attempt shares one in-flight request and retries the same key/body', async () => {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  const values = new Map(), calls = []; let release;
  const storage = { getItem: k => values.get(k) ?? null, setItem: (k,v) => values.set(k,v), removeItem: k => values.delete(k) };
  const checkout = createCheckout({ storage, uuid: () => orderID, request: (path, options) => { calls.push(options); return new Promise(resolve => { release = resolve; }); } });
  const a = checkout.start(scope, 'csrf'); const b = checkout.start(scope, 'csrf');
  assert.equal(calls.length, 1);
  release({ version: 'v1', ...scope, order_id: orderID, state: 'processing' });
  await Promise.all([a,b]);
  const c = checkout.start(scope, 'fresh-csrf');
  release({ version: 'v1', ...scope, order_id: orderID, state: 'processing' }); await c;
  assert.equal(calls[0].headers['Idempotency-Key'], calls[1].headers['Idempotency-Key']);
  assert.deepEqual(calls[0].body, calls[1].body);
  assert.ok(![...values.values()].join('').includes('csrf'));
});
test('main Workshop simulation sends an explicit mode and refuses a Stripe redirect', async () => {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  const calls = [];
  const checkout = createCheckout({ uuid: () => orderID, request: async (path, options) => {
    assert.equal(options.headers.Prefer, 'workshop-checkout-article-index');
    calls.push([path, options.body]);
    return calls.length === 1
      ? { version: 'v1', ...scope, order_id: orderID, state: 'owned', library_item_id: orderID }
      : { version: 'v1', ...scope, order_id: orderID, state: 'checkout',
          checkout_url: 'https://checkout.stripe.com/c/pay/test', provider_expires_at: '2027-01-01T00:00:00Z' };
  } });
  assert.equal((await checkout.start(scope, 'csrf', { mode: 'simulation' })).state, 'owned');
  await assert.rejects(checkout.start(scope, 'csrf', { mode: 'simulation' }), /Purchase status is unavailable/);
  assert.deepEqual(calls.map(([path, body]) => [path, body.expected_mode]), [
    ['/v1/workshop/checkout-sessions', 'simulation'], ['/v1/workshop/checkout-sessions', 'simulation'],
  ]);
});

test('banner-bearing test tab asserts test mode on each checkout request', async () => {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  const calls = [];
  const storage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
  const checkout = createCheckout({ expectedMode: 'stripe_test', storage, uuid: () => orderID,
    request: async (path, options) => { calls.push([path, options]); return { version: 'v1', ...scope, order_id: orderID, state: 'processing' }; } });
  await checkout.start(scope, 'csrf');
  await checkout.start(scope, 'csrf');
  assert.equal(calls.length, 2);
  for (const [path, options] of calls) {
    assert.equal(path, '/v1/workshop/checkout-sessions');
    assert.equal(options.body.expected_mode, 'stripe_test');
  }
});
test('checkout attempt for a new configuration or region waits and uses its own response and key', async () => {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  for (const nextScope of [
    { configuration_id: '55555555-5555-4555-8555-555555555555', region: 'US' },
    { ...scope, region: 'CA' },
  ]) {
    const nextOrder = '88888888-8888-4888-8888-888888888888';
    const keys = ['66666666-6666-4666-8666-666666666666', '77777777-7777-4777-8777-777777777777'];
    const values = new Map(), calls = [], releases = [];
    const storage = { getItem: k => values.get(k) ?? null, setItem: (k,v) => values.set(k,v), removeItem: k => values.delete(k) };
    const checkout = createCheckout({ storage, uuid: () => keys.shift(), request: (_path, options) => {
      calls.push(options);
      return new Promise(resolve => releases.push(resolve));
    } });
    const first = checkout.start(scope, 'csrf');
    const second = checkout.start(nextScope, 'csrf');
    assert.notStrictEqual(second, first);
    assert.equal(calls.length, 1);
    releases[0]({ version: 'v1', ...scope, order_id: orderID, state: 'processing' });
    const firstResult = await first;
    assert.equal(firstResult.configuration_id, scope.configuration_id);
    assert.equal(firstResult.region, scope.region);
    await new Promise(setImmediate);
    assert.equal(calls.length, 2);
    assert.equal(calls[1].body.configuration_id, nextScope.configuration_id);
    assert.equal(calls[1].body.region, nextScope.region);
    assert.notEqual(calls[0].headers['Idempotency-Key'], calls[1].headers['Idempotency-Key']);
    releases[1]({ version: 'v1', ...nextScope, order_id: nextOrder, state: 'processing' });
    const result = await second;
    assert.equal(result.configuration_id, nextScope.configuration_id);
    assert.equal(result.region, nextScope.region);
    const savedAttempt = JSON.parse([...values.values()][0]);
    assert.equal(savedAttempt.configuration_id, nextScope.configuration_id);
    assert.equal(savedAttempt.region, nextScope.region);
  }
});
test('aborted queued checkout attempt does not send another vehicle request', async () => {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  const nextScope = { configuration_id: '55555555-5555-4555-8555-555555555555', region: 'US' };
  const calls = []; let release;
  const storage = new Map();
  const checkout = createCheckout({ storage: {
    getItem: k => storage.get(k) ?? null,
    setItem: (k,v) => storage.set(k,v),
    removeItem: k => storage.delete(k),
  }, uuid: () => '66666666-6666-4666-8666-666666666666', request: (_path, options) => {
    calls.push(options);
    return new Promise(resolve => { release = resolve; });
  } });
  const first = checkout.start(scope, 'csrf');
  const controller = new AbortController();
  const queued = checkout.start(nextScope, 'csrf', { signal: controller.signal });
  controller.abort();
  release({ version: 'v1', ...scope, order_id: orderID, state: 'processing' });
  await first;
  await assert.rejects(queued, { name: 'AbortError' });
  assert.equal(calls.length, 1);
});
test('checkout attempt restarts same vehicle after the old navigation aborts', async () => {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  const values = new Map(), calls = [], releases = [];
  const checkout = createCheckout({ storage: {
    getItem: k => values.get(k) ?? null,
    setItem: (k,v) => values.set(k,v),
    removeItem: k => values.delete(k),
  }, uuid: () => '66666666-6666-4666-8666-666666666666', request: (_path, options) => {
    calls.push(options);
    return new Promise(resolve => releases.push(resolve));
  } });
  const old = new AbortController();
  const first = checkout.start(scope, 'csrf', { signal: old.signal });
  const firstRejected = assert.rejects(first, { name: 'AbortError' });
  old.abort();
  const replacement = checkout.start(scope, 'fresh-csrf', { signal: new AbortController().signal });
  releases[0]({ version: 'v1', ...scope, order_id: orderID, state: 'processing' });
  await firstRejected;
  await new Promise(setImmediate);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].headers['Idempotency-Key'], calls[1].headers['Idempotency-Key']);
  releases[1]({ version: 'v1', ...scope, order_id: orderID, state: 'processing' });
  assert.equal((await replacement).order_id, orderID);
});
test('reader is sequential, retains source during transient failure and stops at terminal canonical', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const updates = [], waits = []; let now = 0, calls = 0;
  const versions = [{ status: 200, data: { article: { body: 'source', processing: { job_id: 'job', state: 'fetching' } } } }, new TypeError('network'), { status: 200, data: { article: { document: { blocks: [{ type: 'paragraph', text: 'canonical' }] }, processing: { job_id: 'job', state: 'completed' } } } }];
  const result = await readArticle(async () => { calls++; const value=versions.shift();if(value instanceof Error)throw value;return value; }, { now: () => now, wait: async ms => { waits.push(ms);now += ms; }, onUpdate: r => updates.push(r.data.article) });
  assert.equal(calls,3);assert.equal(updates.length,2);assert.deepEqual(waits,[1000,2000]);assert.equal(result.timedOut,false);
});
test('reader shows pinned stored source while the rewrite is waiting for its model', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const article = {
    body: 'Stored fixture source.',
    content_origin: 'source',
    source_revision_id: 'fixture-source',
    processing: { job_id: 'fixture-job', state: 'failed', retryable: true, error_code: 'CATALOG_REWRITE_PENDING' },
  };
  let reads = 0;
  const result = await readArticle(async () => {
    reads++;
    return { status: 200, data: { article } };
  }, { wait: async () => assert.fail('readable source must stop polling while its model is unavailable') });
  assert.equal(reads, 1);
  assert.equal(result.data.article, article);
  assert.equal(result.timedOut, false);
  assert.equal(processingArticle({ ...article, source_revision_id: null }), true);
  assert.equal(processingArticle({
    ...article, processing: { ...article.processing, error_code: 'CAPTURE_DEADLINE' },
  }), true);
});
test('reader offers one early cold confirmation and keeps the regular second check', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const pending = {
    status: 202,
    retryAfterSeconds: 1,
    data: { article: { processing: { job_id: 'same-job', state: 'fetching_source' } } },
  };
  const complete = { status: 200, data: { article: { body: 'Published procedure' } } };
  for (const [name, middle, expected] of [
    ['source takes a second longer', [pending, pending], [1000, 1000, 2000]],
    ['change of job', [{ ...pending, data: { article: { processing: { job_id: 'new-job', state: 'queued' } } } }], [1000, 2000]],
    ['retryable overload', [Object.assign(new Error('service busy'), { status: 503, retryable: true, retryAfterSeconds: 7 })], [1000, 7000]],
    ['readable source', [{ status: 200, retryAfterSeconds: 2, data: { article: {
      body: 'Stored procedure', processing: { job_id: 'same-job', state: 'rewriting' },
    } } }], [1000, 2000]],
  ]) {
    let now = 0;
    const responses = [pending, ...middle, complete], waits = [];
    const result = await readArticle(async () => {
      const next = responses.shift();
      if (next instanceof Error) throw next;
      return next;
    }, { now: () => now, wait: async ms => { waits.push(ms); now += ms; } });
    assert.deepEqual(waits, expected, name);
    assert.equal(result.data.article.body, 'Published procedure', name);
  }
});
test('reader counts time spent preparing toward the first short source check', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const pending = { status: 202, shortSourceCheck: true, data: {
    article: { processing: { job_id: 'job', state: 'fetching_source' } },
  } };
  const replacement = { ...pending, data: {
    article: { processing: { job_id: 'replacement', state: 'fetching_source' } },
  } };
  const timedOut = Symbol('advanced response timed out');
  const stored = { status: 200, data: { article: { body: 'Stored procedure' } } };
  for (const [elapsed, initial, replies, expected] of [
    [49, pending, [stored], [49, 199]],
    [50, pending, [stored], [50, 150]],
    [74, pending, [stored], [74, 150]],
    [95, pending, [pending, stored], [95, 150, 245]],
    [95, pending, [replacement, stored], [95, 150, 245]],
    [95, pending, [timedOut, stored], [95, 150, 245]],
    [175, pending, [pending, stored], [175, 175, 325]],
    [95, { ...pending, retryAfterSeconds: 3 }, [stored], [95, 3095]],
  ]) {
    let now = elapsed;
    const starts = [];
    const responses = [initial, ...replies];
    const result = await readArticle(async ({ timeout, readableBodyTimeout }) => {
      starts.push(now);
      const response = responses.shift();
      if (response === timedOut) {
        assert.equal(timeout, 95);
        assert.equal(readableBodyTimeout, 95);
        now += timeout;
        throw new TypeError('Probe timed out');
      }
      return response;
    }, { initialReadStartedAt: 0, now: () => now, wait: async ms => { now += ms; } });
    assert.deepEqual(starts, expected);
    assert.equal(result.data.article.body, 'Stored procedure');
  }
});

test('reader checks negotiated cold source early and preserves scheduled reads on a miss', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const prepare = { status: 202, shortSourceCheck: true, data: {
    article: { processing: { job_id: 'job', state: 'queued' } },
  } };
  const pending = { status: 202, retryAfterSeconds: 1, data: prepare.data };
  const fetching = { ...prepare, data: { article: { processing: { job_id: 'job', state: 'fetching_source' } } } };
  const stored = { status: 200, retryAfterSeconds: 1, data: { article: {
    body: 'Stored procedure', content_origin: 'source', processing: { job_id: 'job', state: 'rewriting' },
  } } };
  const complete = { status: 200, data: { article: { body: 'Published procedure' } } };
  const overload = Object.assign(new Error('Busy'), { status: 429, retryable: true, retryAfterSeconds: 5 });
  const unhintedOverload = Object.assign(new Error('Busy'), { status: 503, retryable: true });
  const invalidResponse = Object.assign(new Error('Unreadable reply'), { code: 'INVALID_RESPONSE' });
  const networkFailure = new TypeError('Network failed');
  const timedOut = Symbol('timed out');
  const delayedFetching = Symbol('fetching response after the third probe slot');

  for (const [label, responses, expectedStarts] of [
    ['source ready before the original first probe', [prepare, stored, complete], [0, 150, 1150]],
    ['initial timeout preserves the original first probe', [prepare, timedOut, stored, complete], [0, 150, 250, 1250]],
    ['initial transient catalog failure preserves the original first probe', [prepare, unhintedOverload, stored, complete], [0, 150, 250, 1250]],
    ['initial unreadable reply preserves the original first probe', [prepare, invalidResponse, stored, complete], [0, 150, 250, 1250]],
    ['initial overload respects a retry hint', [prepare, overload, complete], [0, 150, 5150]],
    ['initial failure honors server retry hint', [prepare, pending, stored, complete], [0, 150, 1150, 2150]],
    ['source ready at the original first probe', [prepare, stored, complete], [0, 250, 1250]],
    ['source ready at second probe', [prepare, prepare, stored, complete], [0, 250, 500, 1500]],
    ['active capture can finish before the half-second slot', [prepare, fetching, stored, complete], [0, 250, 375, 1375]],
    ['active capture still pending at the extra check', [prepare, fetching, fetching, fetching, stored, complete], [0, 250, 375, 500, 750, 1750]],
    ['extra check timeout preserves the remaining reads', [prepare, fetching, timedOut, fetching, stored, complete], [0, 250, 375, 500, 750, 1750]],
    ['extra check honors server retry hint', [prepare, fetching, pending, complete], [0, 250, 375, 1375]],
    ['extra check honors overload', [prepare, fetching, overload, complete], [0, 250, 375, 5375]],
    ['a replacement job at the extra check rejoins the regular cadence',
      [prepare, fetching, { ...fetching, data: { article: { processing: { job_id: 'next-job', state: 'fetching_source' } } } }, complete],
      [0, 250, 375, 1000]],
    ['source ready at third probe', [prepare, prepare, fetching, stored, complete], [0, 250, 500, 750, 1750]],
    ['pending at both probes', [prepare, prepare, prepare, pending, stored, complete], [0, 250, 500, 1000, 2000, 3000]],
    ['third miss retains the ordinary read', [prepare, prepare, fetching, fetching, complete], [0, 250, 500, 750, 1000]],
    ['a slow second response rejoins the ordinary read', [prepare, prepare, delayedFetching, complete], [0, 250, 500, 1000]],
    ['same capture finishes just after the ordinary read',
      [prepare, fetching, fetching, fetching, fetching, fetching, stored, complete], [0, 250, 375, 500, 750, 1000, 1250, 2250]],
    ['late miss retains the next ordinary read',
      [prepare, fetching, fetching, fetching, fetching, fetching, fetching, complete], [0, 250, 375, 500, 750, 1000, 1250, 2000]],
    ['late timeout retains the next ordinary read',
      [prepare, fetching, fetching, fetching, fetching, fetching, timedOut, complete], [0, 250, 375, 500, 750, 1000, 1250, 2000]],
    ['late check honors overload',
      [prepare, fetching, fetching, fetching, fetching, fetching, overload, complete], [0, 250, 375, 500, 750, 1000, 1250, 6250]],
    ['ordinary read with explicit delay cannot add a late check',
      [prepare, fetching, fetching, fetching, fetching, { ...fetching, retryAfterSeconds: 4 }, complete], [0, 250, 375, 500, 750, 1000, 5000]],
    ['third probe honors overload', [prepare, prepare, fetching, overload, complete], [0, 250, 500, 750, 5750]],
    ['retry hint at first probe', [prepare, pending, pending, stored, complete], [0, 250, 1250, 2250, 3250]],
    ['retry hint at second probe', [prepare, prepare, pending, complete], [0, 250, 500, 1500]],
    ['network failure at first probe', [prepare, networkFailure, stored, complete], [0, 250, 500, 1500]],
    ['network failure at first probe prevents a third', [prepare, networkFailure, fetching, complete], [0, 250, 500, 1000]],
    ['network failure at second probe prevents a third', [prepare, prepare, networkFailure, complete], [0, 250, 500, 1000]],
    ['first probe cannot delay second probe', [prepare, timedOut, stored, complete], [0, 250, 500, 1500]],
    ['overload applies to subsequent reads', [prepare, overload, pending, complete], [0, 250, 5250, 6250]],
    ['overload without a hint skips the second probe', [prepare, unhintedOverload, complete], [0, 250, 1000]],
    ['a replacement job rejoins the regular check', [prepare, { ...prepare, data: { article: { processing: { job_id: 'next-job', state: 'queued' } } } }, complete], [0, 250, 1000]],
    ['a replacement job at the second probe prevents a third', [prepare, prepare, { ...prepare, data: { article: { processing: { job_id: 'next-job', state: 'fetching_source' } } } }, complete], [0, 250, 500, 1000]],
    ['explicit wait overrides the preference', [{ ...prepare, retryAfterSeconds: 4 }, complete], [0, 4000]],
  ]) {
    let now = 0;
    const actual = [];
    const addsPendingInitialCheck = responses[0] === prepare && expectedStarts[1] !== 150;
    const queuedResponses = addsPendingInitialCheck ? [prepare, ...responses] : responses;
    const expected = addsPendingInitialCheck ? [0, 150, ...expectedStarts.slice(1)] : expectedStarts;
    const result = await readArticle(async ({ timeout, readableBodyTimeout, preferShortSourceCheck }) => {
      actual.push(now);
      const headerBudget = { 150: 100, 250: 250, 375: 125, 500: 500, 750: 250 };
      const bodyBudget = { 150: 850, 250: 750, 375: 625, 500: 750, 750: 500 };
      const confirmedAtOrdinaryRead = now === 1000 && [
        'pending at both probes',
        'third miss retains the ordinary read',
        'a slow second response rejoins the ordinary read',
        'same capture finishes just after the ordinary read',
        'late miss retains the next ordinary read',
        'late timeout retains the next ordinary read',
        'late check honors overload',
        'ordinary read with explicit delay cannot add a late check',
      ].includes(label);
      const late = now === 1250 && expectedStarts.includes(750) && expectedStarts.includes(1000);
      assert.equal(preferShortSourceCheck, now in headerBudget || confirmedAtOrdinaryRead || late, label);
      if (now in headerBudget) assert.equal(timeout, headerBudget[now], label);
      if (late) assert.equal(timeout, 750, label);
      assert.equal(readableBodyTimeout, late ? 1000 : bodyBudget[now], label);
      const next = queuedResponses.shift();
      if (next === timedOut) {
        now += timeout;
        throw networkFailure;
      }
      if (next === delayedFetching) {
        now += 300;
        return fetching;
      }
      if (next instanceof Error) throw next;
      return next;
    }, { now: () => now, wait: async ms => { now += ms; } });
    assert.deepEqual(actual, expected, label);
    assert.equal(result.data.article.body, 'Published procedure', label);
  }
});
test('reader credits time spent awaiting the prepared response before polling', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const prepared = { status: 202, shortSourceCheck: true, data: {
    article: { processing: { job_id: 'job', state: 'queued' } },
  } };
  const complete = { status: 200, data: { article: { body: 'Stored procedure' } } };
  const stalledBody = Symbol('stalled body');
  for (const [elapsed, responses, expectedStarts] of [
    [12, [prepared, complete], [12, 162]],
    [150, [prepared, complete], [150, 150]],
    [164, [prepared, prepared, complete], [164, 164, 314]],
    [164, [prepared, stalledBody, complete], [164, 164, 314]],
    [164, [prepared, prepared, prepared, complete], [164, 164, 314, 414]],
    [164, [prepared, { ...prepared, retryAfterSeconds: 2 }, complete], [164, 164, 2164]],
    [164, [{ ...prepared, retryAfterSeconds: 2 }, complete], [164, 2164]],
  ]) {
    let now = elapsed;
    const starts = [];
    const result = await readArticle(async ({ readableBodyTimeout }) => {
      starts.push(now);
      const next = responses.shift();
      assert.ok(next);
      if (next === stalledBody) {
        now += readableBodyTimeout;
        throw new TypeError('The response body did not arrive');
      }
      return next;
    }, {
      initialReadStartedAt: 0,
      now: () => now,
      wait: async (milliseconds) => { now += milliseconds; },
    });
    assert.deepEqual(starts, expectedStarts);
    assert.equal(result.data.article.body, 'Stored procedure');
  }
});
test('reader checks an active, slow first capture without delaying its regular read', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  for (const [sourceReadyAt, expectedVisibleAt, expectedLateStarts] of [
    [5056, 5622, [5502]],
    [5950, 6622, [5502, 6502]],
    [7800, 8622, [5502, 6502, 8502]],
    [9700, 10742, [5502, 6502, 8502, 10622]],
    [11600, 12742, [5502, 6502, 8502, 10622, 12622]],
  ]) {
    let now = 142;
    let visibleAt;
    const lateStarts = [];
    await readArticle(async ({ preferShortSourceCheck, timeout, readableBodyTimeout }) => {
      const initial = now === 142;
      if (now > 5000 && visibleAt === undefined) lateStarts.push(now);
      if (now === 5502 || now === 10622) {
        const budget = now === 5502 ? 1000 : 2000;
        assert.equal(timeout, budget);
        assert.equal(readableBodyTimeout, budget);
        assert.equal(preferShortSourceCheck, true);
      }
      if (now === 6502) assert.equal(timeout, 2000);
      if (!initial) now += 120;
      if (visibleAt !== undefined) return { status: 200, data: { article: { body: 'Published article' } } };
      const processing = { job_id: 'job', state: initial ? 'queued' : 'fetching_source' };
      if (now >= sourceReadyAt) return { status: 200, retryAfterSeconds: 1, data: { article: {
        content_origin: 'source', body: 'Stored source preview', processing,
      } } };
      const short = initial || preferShortSourceCheck;
      return { status: 202, shortSourceCheck: short, retryAfterSeconds: short ? 0 : 1, data: { article: { processing } } };
    }, {
      initialReadStartedAt: 0,
      now: () => now,
      wait: async milliseconds => { now += milliseconds; },
      onUpdate(response) {
        if (response.data.article.content_origin === 'source') visibleAt = now;
      },
    });
    assert.equal(visibleAt, expectedVisibleAt);
    assert.deepEqual(lateStarts, expectedLateStarts);
  }
});

test('the first ordinary read can confirm a capture that was queued during the short checks', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  for (const outcome of ['stored', 'preview', 'retry-after']) {
    let now = 0;
    const starts = [];
    const shown = [];
    const retryAfterSeconds = outcome === 'retry-after' ? 2 : 0;
    const result = await readArticle(async ({ preferShortSourceCheck, timeout }) => {
      starts.push(now);
      if (now === 1600 && outcome === 'preview') {
        assert.equal(timeout, 400);
        return { status: 200, previewSourceCheck: true, data: { article: {
          content_origin: 'source', source_body_preview: true, source_revision_id: null, body: 'Supplier preview',
          processing: { job_id: 'same-capture', state: 'fetching_source' },
        } } };
      }
      if (now >= 1550) {
        if (now === 1600) assert.equal(timeout, 400);
        return { status: 200, data: { article: { body: 'Stored supplier text' } } };
      }
      if (now === 1000) assert.equal(preferShortSourceCheck, true);
      return {
        status: 202, shortSourceCheck: now < 1000 || !retryAfterSeconds,
        retryAfterSeconds: now < 1000 ? 0 : retryAfterSeconds,
        data: { article: { processing: { job_id: 'same-capture', state: now < 1000 ? 'queued' : 'fetching_source' } } },
      };
    }, {
      now: () => now, wait: async ms => { now += ms; },
      onUpdate: ({ data }) => { if (data.article.body) shown.push(data.article.body); },
    });
    assert.equal(result.data.article.body, 'Stored supplier text');
    assert.deepEqual(starts, [0, 150, 250, 500, 1000, ...{
      stored: [1600], preview: [1600, 2000], 'retry-after': [3000],
    }[outcome]]);
    assert.deepEqual(shown, outcome === 'preview' ? ['Supplier preview', 'Stored supplier text'] : ['Stored supplier text']);
  }
});

test('a confirmed rewrite gets one compact follow-up after a supplier preview', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const article = { id: 'a', source_revision_id: 'source', content_origin: 'source',
    body: 'Stored article', processing: { job_id: 'job', state: 'rewriting' } };
  const stored = { status: 200, retryAfterSeconds: 1, publicationCheckSupported: true, data: { article } };
  const preview = { status: 200, retryAfterSeconds: 1, data: { article: {
    ...article, source_revision_id: null, source_body_preview: true, processing: { job_id: 'job', state: 'fetching_source' },
  } } };
  const canonical = { status: 200, data: { article: { id: 'a', content_origin: 'canonical', body: 'Published article' } } };
  for (const outcome of ['published', 'pending', 'mismatch', 'retry-after']) {
    let now = 0;
    const starts = [];
    const read = await readArticle(async ({ publicationCheck }) => {
      starts.push(now);
      if (now === 0) return preview;
      if (now === 1000 || now === 3000) return stored;
      if (now >= 7000 || now === 6000 && outcome === 'published') return canonical;
      assert.deepEqual(publicationCheck, { articleId: 'a', sourceRevisionId: 'source', jobId: 'job' });
      return { status: 200, publicationStatus: true, data: {
        version: 'v1', article_id: 'a', job_id: 'job', state: 'rewriting',
        source_revision_id: outcome === 'mismatch' ? 'other' : 'source',
        ...(outcome === 'retry-after' ? { retry_after_seconds: 3 } : {}),
      } };
    }, { now: () => now, wait: async ms => { now += ms; } });
    assert.equal(read.data.article.body, 'Published article', outcome);
    assert.deepEqual(starts, {
      published: [0, 1000, 3000, 5000, 6000],
      pending: [0, 1000, 3000, 5000, 6000, 7000],
      mismatch: [0, 1000, 3000, 5000, 7000],
      'retry-after': [0, 1000, 3000, 5000, 8000],
    }[outcome]);
  }
});

test('the added cold capture check keeps the midpoint, retry floor, and access denial', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const processing = { job_id: 'same-job', state: 'fetching_source' };
  const pending = { status: 202, retryAfterSeconds: 1, data: { article: { processing } } };
  const done = { status: 200, data: { article: { content_origin: 'source', body: 'Stored procedure' } } };
  const denied = Object.assign(new Error('Access revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
  const retry = Object.assign(new Error('Rate limited'), { status: 429, retryable: true, retryAfterSeconds: 4 });
  const invalid = Object.assign(new Error('Invalid response'), { code: 'INVALID_RESPONSE' });
  for (const [error, nextRead] of [[invalid, 6000], [new TypeError('Network error'), 6000], [retry, 9000], [denied, undefined]]) {
    let now = 0;
    const starts = [];
    const read = readArticle(async () => {
      starts.push(now);
      if (now === 5000) throw error;
      return now >= 5600 ? done : pending;
    }, { now: () => now, wait: async ms => { now += ms; } });
    if (nextRead === undefined) await assert.rejects(read, error);
    else assert.equal((await read).data.article.body, 'Stored procedure');
    assert.deepEqual(starts, [0, 1000, 2000, 4000, 5000, ...(nextRead === undefined ? [] : [nextRead])]);
  }
});

test('an opted-in preview gets a bounded follow-up only for the confirmed capture', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const processing = { job_id: 'capture-job', state: 'fetching_source' };
  const pending = { status: 202, shortSourceCheck: true, data: { article: { processing } } };
  const preview = { status: 200, previewSourceCheck: true, data: { article: {
    id: 'article', content_origin: 'source', source_body_preview: true, source_revision_id: null,
    body: 'Readable preview', processing,
  } } };
  const stored = { status: 200, data: { article: {
    content_origin: 'source', source_revision_id: 'stored-revision', body: 'Stored source',
  } } };
  const busy = Object.assign(new Error('Too many requests'), { status: 429, retryable: true, retryAfterSeconds: 4 });
  const denied = Object.assign(new Error('Access revoked'), { status: 403 });
  const replacement = { ...preview, data: { article: { ...preview.data.article,
    processing: { ...processing, job_id: 'another-capture' },
  } } };
  const timedHint = { ...preview, retryAfterSeconds: 3 };
  for (const [label, firstPreview, early, expected, followUp = stored] of [
    ['stored source ready', preview, stored, [0, 150, 400]],
    ['same preview', preview, preview, [0, 150, 400, 650]],
    ['repeat preview keeps the regular read', preview, preview, [0, 150, 400, 650, 1150], preview],
    ['replacement capture', preview, replacement, [0, 150, 400, 1150]],
    ['hint on confirmation', preview, timedHint, [0, 150, 400, 3400]],
    ['hint on follow-up', preview, preview, [0, 150, 400, 650, 3650], timedHint],
    ['follow-up revoked grant', preview, preview, [0, 150, 400, 650], denied],
    ['transient error', preview, new TypeError('Network failed'), [0, 150, 400, 1150]],
    ['rate limit', preview, busy, [0, 150, 400, 4400]],
    ['revoked grant', preview, denied, [0, 150, 400]],
    ['no negotiation', { ...preview, retryAfterSeconds: 1, previewSourceCheck: false }, null, [0, 150, 1150]],
    ['explicit hint', { ...preview, retryAfterSeconds: 3 }, null, [0, 150, 3150]],
  ]) {
    let now = 0;
    const starts = [], shown = [];
    const reading = readArticle(async (options) => {
      starts.push(now);
      if (now === 0) return pending;
      if (now === 150) return firstPreview;
      if (now === 400) {
        assert.equal(options.timeout, 750, label);
        assert.equal(options.readableBodyTimeout, 750, label);
        if (early instanceof Error) throw early;
        return early;
      }
      if (now === 650) {
        assert.equal(options.timeout, 500, label);
        assert.equal(options.readableBodyTimeout, 500, label);
        if (followUp instanceof Error) throw followUp;
        return followUp;
      }
      return stored;
    }, {
      now: () => now,
      wait: async ms => { now += ms; },
      onUpdate: response => shown.push(response.data.article.body),
    });
    if (early === denied || followUp === denied) await assert.rejects(reading, denied);
    else assert.equal((await reading).data.article.source_revision_id, 'stored-revision', label);
    assert.equal(shown[1], 'Readable preview', label);
    assert.deepEqual(starts, expected, label);
  }
});

test('the preview source preference is offered on reads only', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  for (const method of ['GET', 'POST']) {
    const preference = 'workshop-preview-source-check';
    const response = await requestArticleJSON('/article', {
      method, preferShortSourceCheck: true, preferPreviewSourceCheck: true,
      fetcher: async (_, options) => {
        const expected = method === 'GET' ? `workshop-short-source-check, ${preference}` : 'workshop-short-source-check';
        assert.equal(options.headers.Prefer, expected);
        return new Response('{"article":{"id":"a"}}', { headers: { 'Preference-Applied': preference } });
      },
    });
    assert.equal(response.previewSourceCheck, method === 'GET' ? true : undefined);
  }
});

test('readable capture previews can show newer source before scheduled reads', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const processing = { job_id: 'job', state: 'fetching_source', retry_after_seconds: 1 };
  const wrapper = { status: 200, data: { article: {
    content_origin: 'source', source_body_preview: true, source_revision_id: null,
    view_revision: 'wrapper', document: { blocks: [{ type: 'paragraph', text: 'Attachment label.' }] }, processing,
  } } };
  const linked = { ...wrapper, data: { article: {
    ...wrapper.data.article, view_revision: 'linked',
    document: { blocks: [{ type: 'paragraph', text: 'Linked document text.' }] },
  } } };
  const original = { ...wrapper, data: { article: {
    ...linked.data.article, source_body_preview: false, source_revision_id: 'source',
    view_revision: 'original', processing: { ...processing, state: 'rewriting' },
  } } };
  const done = { ...original, data: { article: {
    ...original.data.article, view_revision: 'published', processing: { ...processing, state: 'completed' },
  } } };
  let now = 0;
  const starts = [], firstVisible = new Map();
  await readArticle(async (options) => {
    starts.push(now);
    if (now === 4000) {
      assert.equal(options.timeout, 1000);
      assert.equal(options.readableBodyTimeout, 1000);
    }
    if (now <= 3500) return wrapper;
    if (now === 5000 || now === 11000) {
      const budget = now === 5000 ? 2000 : 4000;
      assert.equal(options.timeout, budget);
      assert.equal(options.readableBodyTimeout, budget);
    }
    if (now <= 7100) return linked;
    if (now < 15000) return original;
    return done;
  }, {
    now: () => now, wait: async ms => { now += ms; },
    onUpdate(response) {
      const view = response.data.article.view_revision;
      if (!firstVisible.has(view)) firstVisible.set(view, now);
    },
  });
  assert.deepEqual(starts, [0, 1000, 3000, 4000, 5000, 7000, 11000, 15000]);
  assert.deepEqual([...firstVisible], [['wrapper', 0], ['linked', 4000], ['original', 11000], ['published', 15000]]);
});

test('a first capture preview at a midpoint preserves the scheduled Original read', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const pending = { status: 202, retryAfterSeconds: 1, data: { article: {
    processing: { job_id: 'job', state: 'fetching_source' },
  } } };
  const stored = { status: 200, data: { article: {
    content_origin: 'source', source_revision_id: 'revision', body: 'Stored Original',
  } } };
  const busy = Object.assign(new Error('Busy'), { status: 503, retryable: true, retryAfterSeconds: 4 });
  const slowDownload = Symbol('slow Original download');
  for (const [job, storedAt, confirmation, expectedStarts] of [
    ['job', 6900, null, [0, 1000, 2000, 4000, 5000, 6000, 7000]],
    ['job', 6900, slowDownload, [0, 1000, 2000, 4000, 5000, 6000, 7000]],
    ['job', 7800, null, [0, 1000, 2000, 4000, 5000, 6000, 7000, 8000]],
    ['job', 7800, busy, [0, 1000, 2000, 4000, 5000, 6000, 7000, 11000]],
    ['job', 10500, null, [0, 1000, 2000, 4000, 5000, 6000, 7000, 8000, 14000]],
    ['other-job', 7800, null, [0, 1000, 2000, 4000, 5000, 6000, 7000, 14000]],
  ]) {
    let now = 0;
    const starts = [], previews = [];
    const preview = { status: 200, retryAfterSeconds: 1, data: { article: {
      content_origin: 'source', source_body_preview: true, source_revision_id: null,
      body: 'Readable attachment preview', processing: { job_id: job, state: 'fetching_source' },
    } } };
    const result = await readArticle(async ({ timeout, readableBodyTimeout, preferShortSourceCheck }) => {
      starts.push(now);
      if (now === 7000 && job === 'job') {
        assert.equal(timeout, 7000);
        assert.equal(readableBodyTimeout, undefined);
        assert.equal(preferShortSourceCheck, false);
        if (confirmation === slowDownload) now += 1100;
        else if (confirmation) throw confirmation;
      }
      if (now >= storedAt) return stored;
      if (now < 5900) return pending;
      return preview;
    }, {
      now: () => now,
      wait: async milliseconds => { now += milliseconds; },
      onUpdate(response) {
        if (response.data.article.source_body_preview) previews.push(now);
      },
    });
    assert.equal(previews.at(0), 6000);
    assert.deepEqual(starts, expectedStarts);
    assert.equal(result.data.article.source_revision_id, 'revision');
  }
});

test('capture preview checks preserve retry floors, access errors and cancellation', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const article = {
    content_origin: 'source', source_body_preview: true, source_revision_id: null, body: 'Preview',
    processing: { job_id: 'job', state: 'fetching_source' },
  };
  const done = { status: 200, data: { article: { body: 'Stored procedure' } } };
  const busy = Object.assign(new Error('Busy'), { status: 503, retryable: true, retryAfterSeconds: 4 });
  const denied = Object.assign(new Error('Access revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
  const ordinary = [0, 1000, 3000, 7000, 15000, 25000];
  const probed = [0, 1000, 3000, 4000, 5000, 7000, 11000, 15000, 25000];
  for (const [label, data, retryAfterSeconds, outcome, starts] of [
    ['steady capture', article, 1, null, probed],
    ['transient transport failure', article, 1, new TypeError('Network failed'), probed],
    ['explicit retry floor', article, 1, busy, [0, 1000, 3000, 4000, 5000, 9000, 13000, 17000, 27000]],
    ['revoked grant', article, 1, denied, [0, 1000, 3000, 4000, 5000]],
    ['aborted preview check', article, 1, 'abort', [0, 1000, 3000, 4000, 5000]],
    ['no preview contract', { ...article, source_body_preview: undefined }, 1, null, ordinary],
    ['stored revision', { ...article, source_revision_id: 'source' }, 1, null, ordinary],
    ['no retry hint', article, 0, null, ordinary],
  ]) {
    let now = 0;
    const actual = [], shown = [];
    const controller = new AbortController();
    const reading = readArticle(async ({ signal }) => {
      assert.equal(signal, controller.signal);
      actual.push(now);
      if (now === 5000 && outcome instanceof Error) throw outcome;
      if (now === 5000 && outcome === 'abort') controller.abort();
      if (now >= 25000) return done;
      return { status: 200, retryAfterSeconds, data: { article: data } };
    }, {
      signal: controller.signal, now: () => now, wait: async ms => { now += ms; },
      onUpdate() { shown.push(now); },
    });
    if (outcome === 'abort' || outcome === denied) {
      await assert.rejects(reading, outcome === 'abort' ? { name: 'AbortError' } : denied);
      assert.deepEqual(shown, [0, 1000, 3000, 4000]);
    } else {
      assert.equal((await reading).data.article.body, 'Stored procedure', label);
    }
    assert.deepEqual(actual, starts, label);
  }
});

test('an active source preview checks for retained media during the longest backoff', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const preview = { status: 200, previewSourceCheck: true, data: { article: {
    id: 'article', content_origin: 'source', source_body_preview: true, source_revision_id: null,
    body: 'Readable source preview', processing: { job_id: 'job', state: 'fetching_source' },
  } } };
  const stored = { status: 200, data: { article: {
    content_origin: 'source', source_revision_id: 'revision',
    body: 'Stored procedure', images: [{ id: 'retained-figure' }],
  } } };
  const busier = Object.assign(new Error('Busy'), { status: 503, retryable: true, retryAfterSeconds: 7 });
  const initial = [0, 250, 500, 1000, 3000, 4000, 5000, 7000, 11000, 15000];
  for (const [storedAt, probeError, lateReads] of [
    [15100, null, [20000]],
    [20100, null, [20000, 25000]],
    [15100, busier, [20000, 27000]],
  ]) {
    let now = 0;
    const reads = [], visible = [];
    const result = await readArticle(async ({ timeout, readableBodyTimeout }) => {
      reads.push(now);
      if (now === 20000) {
        assert.equal(timeout, 5000);
        assert.equal(readableBodyTimeout, 5000);
        if (probeError) throw probeError;
      }
      return now < storedAt ? preview : stored;
    }, {
      now: () => now, wait: async ms => { now += ms; },
      onUpdate(response) {
        if (response.data.article.images?.length) visible.push(now);
      },
    });
    assert.deepEqual(reads, [...initial, ...lateReads]);
    assert.deepEqual(visible, [lateReads.at(-1)]);
    assert.equal(result.data.article.source_revision_id, 'revision');
  }
});

test('reader confirms newly visible source once before resuming publication backoff', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const pending = { status: 202, retryAfterSeconds: 1, data: {
    article: { processing: { job_id: 'job', state: 'fetching_source' } },
  } };
  const stored = { status: 200, data: { article: {
    content_origin: 'source', body: 'Stored source',
    processing: { job_id: 'job', state: 'rewriting', retry_after_seconds: 1 },
  } } };
  const refresh = { status: 200, retryAfterSeconds: 2, data: { article: {
    ...stored.data.article, content_origin: 'canonical',
    processing: { job_id: 'job', state: 'rewriting' },
  } } };
  const complete = { status: 200, data: { article: { content_origin: 'canonical', body: 'Ready' } } };
  const overloaded = Object.assign(new Error('busy'), { status: 503, retryable: true, retryAfterSeconds: 7 });
  for (const [label, responsePrefix, expectedWaits] of [
    ['finish at the earlier probe', [pending, stored], [1000, 1000]],
    ['resume the regular second and third waits', [pending, stored, stored, stored], [1000, 1000, 1000, 4000]],
    ['one early probe even after several cold reads', [pending, pending, stored, stored, stored], [1000, 1000, 1000, 1000, 4000]],
    ['initially readable source needs no extra probe', [stored, stored, stored], [1000, 2000, 4000]],
    ['published refresh preserves its backoff', [refresh, refresh], [2000, 2000]],
    ['a longer HTTP hint takes precedence', [pending, { ...stored, retryAfterSeconds: 6 }], [1000, 6000]],
    ['overload on the early read honors the hint', [pending, stored, overloaded], [1000, 1000, 7000]],
    ['a transient error on the early read still makes the regular check', [pending, stored, new TypeError('network')], [1000, 1000, 1000]],
  ]) {
    let now = 0;
    const responses = [...responsePrefix, complete];
    const waits = [];
    const result = await readArticle(async () => {
      const next = responses.shift();
      if (next instanceof Error) throw next;
      return next;
    }, { now: () => now, wait: async ms => { waits.push(ms); now += ms; } });
    assert.deepEqual(waits, expectedWaits, label);
    assert.equal(result.data.article.body, 'Ready', label);
    assert.equal(result.timedOut, false, label);
  }

  // The early confirmation cannot consume time reserved for the regular read.
  let now = 0;
  const starts = [];
  const responses = [pending, stored, overloaded, complete];
  await readArticle(async ({ timeout }) => {
    starts.push(now);
    const next = responses.shift();
    if (next === overloaded) {
      assert.equal(timeout, 1000);
      now += timeout;
      throw new TypeError('network');
    }
    return next;
  }, { now: () => now, wait: async ms => { now += ms; } });
  assert.deepEqual(starts, [0, 1000, 2000, 3000]);
});

test('reader checks for first publication early and preserves the regular read on a miss', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const pending = { status: 202, shortSourceCheck: true, data: {
    article: { processing: { job_id: 'job', state: 'queued' } },
  } };
  const source = { status: 200, shortPublicationCheck: true, data: {
    article: { body: 'Stored', content_origin: 'source', processing: { job_id: 'job', state: 'rewriting' } },
  } };
  const timed = { ...source, shortPublicationCheck: false, retryAfterSeconds: 1 };
  const changedJob = { ...source, data: {
    article: { ...source.data.article, processing: { ...source.data.article.processing, job_id: 'different-job' } },
  } };
  const ready = { status: 200, data: { article: { body: 'Published', content_origin: 'canonical' } } };
  const busy = Object.assign(new Error('Busy'), { status: 503, retryable: true, retryAfterSeconds: 7 });

  for (const [label, responses, expected] of [
    ['publication already ready for the probe', [pending, source, ready], [0, 150, 650]],
    ['publication ready after the first probe', [source, source, ready], [0, 500, 750]],
    ['regular read preserved', [pending, source, source, source, timed, ready], [0, 150, 650, 900, 1150, 2150]],
    ['initially readable article', [source, source, source, timed, ready], [0, 500, 750, 1000, 3000]],
    ['job changed during the first probe', [source, changedJob, ready], [0, 500, 1000]],
    ['short read no longer offered', [source, timed, ready], [0, 500, 1500]],
    ['first probe returned after the second probe would start', [source, source, ready], [0, 500, 1000]],
    ['network failure rejoins regular read', [source, new TypeError('Network failed'), ready], [0, 500, 1000]],
    ['second probe timeout rejoins regular read', [source, source, new TypeError('Network failed'), ready], [0, 500, 750, 1000]],
    ['overload wins over the regular read', [source, busy, ready], [0, 500, 7500]],
    ['second probe overload', [source, source, busy, ready], [0, 500, 750, 7750]],
    ['explicit server delay wins', [{ ...source, retryAfterSeconds: 6 }, ready], [0, 6000]],
  ]) {
    let now = 0;
    const starts = [], qualifiers = [];
    const result = await readArticle(async ({ timeout, preferShortPublicationCheck, finishPublishedBody, readableBodyTimeout }) => {
      starts.push(now);
      qualifiers.push(preferShortPublicationCheck);
      if (label === 'initially readable article') {
        assert.equal(Boolean(finishPublishedBody), now === 500 || now === 750);
        assert.equal(readableBodyTimeout, now === 500 || now === 750 ? 10000 : undefined);
      }
      const next = responses.shift();
      if (label === 'network failure rejoins regular read' && next instanceof TypeError) {
        assert.equal(timeout, 500);
        now += timeout;
      }
      if (label === 'second probe timeout rejoins regular read' && next instanceof TypeError) {
        assert.equal(timeout, 250);
        now += timeout;
      }
      if (label === 'first probe returned after the second probe would start' && now === 500) now += 300;
      if (next instanceof Error) throw next;
      return next;
    }, { now: () => now, wait: async ms => { now += ms; } });
    assert.deepEqual(starts, expected, label);
    assert.equal(qualifiers[0], true, label);
    if (label === 'initially readable article') assert.deepEqual(qualifiers, [true, true, true, false, false]);
    assert.equal(result.data.article.body, 'Published', label);
  }
});

test('a ready body gets the ordinary read time within the remaining reader budget', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  let now = 0;
  let reads = 0;
  const result = await readArticle(async (options) => {
    if (++reads === 1) {
      return { status: 200, shortPublicationCheck: true, data: {
        article: { body: 'Stored', content_origin: 'source', processing: { job_id: 'job', state: 'rewriting' } },
      } };
    }
    assert.equal(now, 500);
    assert.equal(options.timeout, 500);
    assert.equal(options.finishPublishedBody, true);
    assert.equal(options.readableBodyTimeout, 1500);
    now += 1200;
    return { status: 200, data: { article: { body: 'Published', content_origin: 'canonical' } } };
  }, { now: () => now, wait: async ms => { now += ms; }, budgetMs: 2000 });
  assert.equal(reads, 2);
  assert.equal(result.data.article.body, 'Published');
});

test('early publication reads keep the displayed source with a negotiated pending reply', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const article = {
    id: 'article', content_origin: 'source', source_revision_id: 'source', body: 'Stored',
    processing: { job_id: 'job', state: 'rewriting' },
  };
  const source = { status: 200, shortPublicationCheck: true, publicationCheckSupported: true, data: { article } };
  const ready = { status: 200, data: { article: { body: 'Published' } } };
  const pending = { status: 200, publicationStatus: true, data: {
    version: 'v1', article_id: 'article', job_id: 'job', source_revision_id: 'source', state: 'validating',
  } };
  const wrongSource = { ...pending, data: { ...pending.data, source_revision_id: 'other', retry_after_seconds: 6 } };
  const serverDelay = { ...pending, retryAfterSeconds: 6 };
  const changed = { ...source, shortPublicationCheck: false, data: {
    article: { ...article, body: 'New source', source_revision_id: 'new', processing: { job_id: 'new-job', state: 'validating' } },
  } };
  for (const [label, responses, expectedTimes, expectedUpdates] of [
    ['ready by the extra check', [source, ready], [0, 250], ['Stored', 'Published']],
    ['ready on the original first check', [source, pending, ready], [0, 250, 500], ['Stored', 'Published']],
    ['ready on the original second check', [source, pending, pending, ready], [0, 250, 500, 750], ['Stored', 'Published']],
    ['still processing', [source, pending, pending, pending, ready], [0, 250, 500, 750, 1000], ['Stored', 'Published']],
    ['mismatched extra reply preserves the original first check', [source, wrongSource, ready], [0, 250, 500], ['Stored', 'Published']],
    ['mismatched original reply', [source, pending, wrongSource, ready], [0, 250, 500, 1000], ['Stored', 'Published']],
    ['network failure preserves the original checks', [source, new TypeError('Network failed'), pending, ready], [0, 250, 500, 750], ['Stored', 'Published']],
    ['real server delay', [source, serverDelay, ready], [0, 250, 6250], ['Stored', 'Published']],
    ['changed source renders the full response', [source, pending, changed, ready], [0, 250, 500, 1000], ['Stored', 'New source', 'Published']],
  ]) {
    let now = 0;
    const starts = [], selected = [], rendered = [];
    const result = await readArticle(async (options) => {
      starts.push(now);
      if (now === 250 || now === 500 || now === 750) {
        assert.deepEqual(options.publicationCheck, { articleId: 'article', sourceRevisionId: 'source', jobId: 'job' }, label);
        assert.equal(options.finishPublishedBody, true, label);
        assert.equal(options.timeout, (now === 250 ? 500 : 1000) - now, label);
      } else {
        assert.equal(options.publicationCheck, undefined, label);
      }
      const next = responses.shift();
      if (next instanceof Error) throw next;
      return next;
    }, {
      now: () => now, wait: async ms => { now += ms; },
      selectResponse(response) { selected.push(response.data.article.body); return response; },
      onUpdate(response) { rendered.push(response.data.article.body); },
    });
    assert.deepEqual(starts, expectedTimes, label);
    assert.deepEqual(selected, expectedUpdates, label);
    assert.deepEqual(rendered, expectedUpdates, label);
    assert.equal(result.data.article.body, 'Published', label);
  }
  const captureQueued = { status: 202, shortSourceCheck: true, data: {
    article: { processing: { job_id: 'job', state: 'queued' } },
  } };
  for (const [confirmation, midpoint, regularAt] of [
    [pending, ready],
    [pending, pending, 2150],
    [pending, new TypeError('Network failed'), 2150],
    [pending, serverDelay, 7650],
    [wrongSource, null, 2150],
  ]) {
    const responses = [captureQueued, source, pending, pending, pending, confirmation];
    const expectedTimes = [0, 150, 400, 650, 900, 1150];
    const expectedProbes = [[400, 250], [650, 500], [900, 250], [1150, 1000]];
    if (midpoint) {
      expectedTimes.push(1650);
      expectedProbes.push([1650, 500]);
      responses.push(midpoint);
    }
    if (regularAt) {
      expectedTimes.push(regularAt);
      responses.push(ready);
    }
    let now = 0;
    const optionsByRead = [];
    const result = await readArticle(async ({ publicationCheck, timeout }) => {
      optionsByRead.push({ time: now, check: publicationCheck, timeout });
      const response = responses.shift();
      if (response instanceof Error) throw response;
      return response;
    }, { now: () => now, wait: async ms => { now += ms; } });
    assert.deepEqual(optionsByRead.map(({ time }) => time), expectedTimes);
    assert.deepEqual(optionsByRead.filter(({ check }) => check).map(({ time, timeout }) => [time, timeout]), expectedProbes);
    assert.equal(result.data.article.body, 'Published');
  }

  const controller = new AbortController();
  let reads = 0;
  await assert.rejects(readArticle(async () => {
    reads++;
    return source;
  }, {
    signal: controller.signal,
    wait: async (delay) => {
      assert.equal(delay, 250);
      controller.abort();
    },
  }), { name: 'AbortError' });
  assert.equal(reads, 1);
});

test('negotiated publication checks can open ready text and keep ordinary deadlines on a miss', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const source = {
    status: 200, publicationCheckSupported: true, data: { article: {
      id: 'article', content_origin: 'source', source_revision_id: 'source', body: 'Stored',
      processing: { job_id: 'job', state: 'rewriting' },
    } },
  };
  const ready = { status: 200, data: { article: { body: 'Published' } } };
  const compact = { status: 200, publicationStatus: true, data: {
    version: 'v1', article_id: 'article', job_id: 'job', source_revision_id: 'source', state: 'validating',
  } };
  const denied = Object.assign(new Error('Denied'), { status: 403 });
  const badJSON = Object.assign(new Error('Incomplete'), { code: 'INVALID_RESPONSE' });
  for (const [label, response, lastAt, expectedProbe] of [
    ['ready', ready, 5000, true],
    ['matching pending checks again in the long wait', compact, 15000, true],
    ['ready during the long wait', [compact, ready], 9000, true],
    ['late body timeout preserves the ordinary read', [compact, badJSON], 15000, true],
    ['changed source requires another confirmation', compact, 15000, true],
    ['retry hint', { ...compact, data: { ...compact.data, retry_after_seconds: 6 } }, 11000, true],
    ['mismatched anchor cannot supply a body retry hint', { ...compact, data: { ...compact.data, job_id: 'other', retry_after_seconds: 6 } }, 7000, true],
    ['network loss', new TypeError('Disconnected'), 7000, true],
    ['incomplete response', badJSON, 7000, true],
    ['full response fallback', source, 7000, true],
    ['access revoked', denied, 5000, true],
    ['old server', null, 7000, false],
    ['explicit source wait', 6, 9000, false],
  ]) {
    let now = 0;
    const starts = [], probes = [], shown = [];
    const result = readArticle(async (options) => {
      starts.push(now);
      if (options.publicationCheck) {
        probes.push(now);
        assert.deepEqual(options.publicationCheck, { articleId: 'article', sourceRevisionId: 'source', jobId: 'job' });
        assert.equal(options.timeout, 2000);
        assert.equal(options.readableBodyTimeout, probes.length === 1 ? 10000 : 6000);
        assert.equal(options.finishPublishedBody, true);
        const probeResponse = Array.isArray(response) ? response[probes.length - 1] : response;
        if (probeResponse instanceof Error) {
          if (probes.length === 2) now += options.readableBodyTimeout;
          throw probeResponse;
        }
        return probeResponse;
      }
      if (now === lastAt) return ready;
      if (label === 'changed source requires another confirmation' && now >= 7000) {
        return { ...source, data: { article: { ...source.data.article, source_revision_id: 'source-2' } } };
      }
      if (response === null) return { ...source, publicationCheckSupported: false };
      if (response === 6 && now === 3000) return { ...source, retryAfterSeconds: 6 };
      if (now === 0 || response === ready && now === 3000) return { ...source, retryAfterSeconds: 1 };
      return source;
    }, { now: () => now, wait: async ms => { now += ms; }, onUpdate: ({ data }) => shown.push(data.article.body) });
    if (response === denied) await assert.rejects(result, error => error === denied);
    else assert.equal((await result).data.article.body, 'Published');
    const lateProbe = Array.isArray(response) || label === 'matching pending checks again in the long wait';
    assert.deepEqual(probes, lateProbe ? [5000, 9000] : expectedProbe ? [5000] : [], label);
    assert.equal(starts.at(-1), lastAt, label);
    assert.equal(shown.filter(item => item === 'Stored').length,
      lateProbe || label === 'full response fallback' || label === 'changed source requires another confirmation' ? 4 : 3,
      label);
  }
});

test('article transport negotiates publication status with exact retained source and job headers', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const checked = await requestArticleJSON('/article', {
    publicationCheck: { jobId: 'job', sourceRevisionId: 'source' },
    finishPublishedBody: true,
    fetcher: async (url, { method, headers }) => {
      assert.equal(url, '/article');
      assert.equal(method, 'GET');
      assert.equal(headers.Prefer, 'workshop-finish-published-body, workshop-publication-status');
      assert.equal(headers['X-Workshop-Publication-Job'], 'job');
      assert.equal(headers['X-Workshop-Source-Revision'], 'source');
      return new Response(JSON.stringify({ version: 'v1', job_id: 'job' }), {
        headers: { 'Preference-Applied': 'workshop-publication-status', 'Retry-After': '4' },
      });
    },
  });
  assert.equal(checked.publicationStatus, true);
  assert.equal(checked.retryAfterSeconds, 4);
  await assert.rejects(requestArticleJSON('/article', {
    publicationCheck: { jobId: 'job', sourceRevisionId: 'source' },
    fetcher: async () => new Response('{', { headers: { 'Retry-After': '12' } }),
  }), (error) => error.code === 'INVALID_RESPONSE' && error.retryAfterSeconds === 12);
  const offered = await requestArticleJSON('/article', {
    fetcher: async () => new Response(JSON.stringify({ article: {} }), {
      headers: { 'Workshop-Publication-Check': 'supported' },
    }),
  });
  assert.equal(offered.publicationCheckSupported, true);
});

test('only a confirmed published response can finish streaming past the early header deadline', async (t) => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const preference = 'workshop-finish-published-body';
  const deadlines = [];
  t.mock.method(AbortSignal, 'timeout', (duration) => {
    const controller = new AbortController();
    deadlines.push({ duration, controller });
    return controller.signal;
  });
  for (const [status, applied, hint, expire, aborted] of [
    [200, preference, '', 'short', false],
    [200, preference, '', 'body', true],
    [200, preference, '', 'navigation', true],
    [200, 'workshop-short-publication-check', '', 'short', true],
    [200, '', '', 'short', true],
    [200, preference, '7', 'short', true],
    [202, preference, '', 'short', true],
  ]) {
    deadlines.length = 0;
    const navigation = new AbortController();
    const started = deferredAuthOperation();
    let release, requestSignal;
    const result = requestArticleJSON('/article', {
      timeout: 500, readableBodyTimeout: 1000, finishPublishedBody: true,
      preferShortPublicationCheck: true, signal: navigation.signal,
      fetcher: async (_url, { signal, headers }) => {
        assert.equal(headers.Prefer, `workshop-short-publication-check, ${preference}`);
        requestSignal = signal;
        return {
          status, ok: true, headers: new Headers({
            ...(applied ? { 'Preference-Applied': applied } : {}),
            ...(hint ? { 'Retry-After': hint } : {}),
          }),
          json: () => new Promise((resolve, reject) => {
            release = resolve;
            signal.addEventListener('abort', () => reject(signal.reason), { once: true });
            started.resolve();
          }),
        };
      },
    });
    const outcome = result.catch(error => error);
    await Promise.race([started.promise, outcome.then(error => { throw error; })]);
    assert.deepEqual(deadlines.map(({ duration }) => duration), [500, 1000]);
    if (expire === 'navigation') navigation.abort(new Error('Scope changed'));
    else deadlines[expire === 'short' ? 0 : 1].controller.abort();
    assert.equal(requestSignal.aborted, aborted);
    if (!aborted) release({ article: { body: 'Published' } });
    if (expire === 'navigation') assert.equal(await outcome, navigation.signal.reason);
    else if (aborted) assert.equal((await outcome).code, 'NETWORK_UNAVAILABLE');
    else assert.equal((await outcome).data.article.body, 'Published');
  }
});

test('an article body interrupted by its deadline remains retryable', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  await assert.rejects(requestArticleJSON('/article', {
    timeout: 10,
    fetcher: async (_url, { signal }) => ({
      status: 200, ok: true, headers: new Headers(),
      json: () => new Promise((_resolve, reject) => {
        const guard = setTimeout(() => reject(new Error('test timeout')), 500);
        signal.addEventListener('abort', () => {
          clearTimeout(guard);
          reject(signal.reason);
        }, { once: true });
      }),
    }),
  }), { code: 'NETWORK_UNAVAILABLE', retryable: true });
});
test('a short source read can finish a successful body by the regular deadline', async (t) => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const deadlines = [];
  t.mock.method(AbortSignal, 'timeout', (duration) => {
    const controller = new AbortController();
    deadlines.push({ duration, controller });
    return controller.signal;
  });
  for (const [status, expire, cancels, retryAfter] of [
    [200, 0, false],
    [202, 0, true],
    [undefined, 0, true],
    [200, 1, true],
    [200, 'navigation', true],
    [503, undefined, false, '7'],
    [503, 0, true, '7'],
    [503, 'navigation', true, '7'],
  ]) {
    deadlines.length = 0;
    const navigation = new AbortController();
    let release, requestSignal, started;
    const bodyStarted = new Promise(resolve => { started = resolve; });
    const waitForBody = () => new Promise((resolve, reject) => {
      requestSignal.addEventListener('abort', () => reject(requestSignal.reason), { once: true });
      release = resolve;
      started();
    });
    const response = requestArticleJSON('/article', {
      timeout: 250, readableBodyTimeout: 750, signal: navigation.signal,
      fetcher: async (_url, { signal }) => {
        requestSignal = signal;
        if (!status) return waitForBody();
        return {
          status, ok: status < 400, json: waitForBody,
          headers: new Headers(retryAfter ? { 'Retry-After': retryAfter } : {}),
        };
      },
    });
    await bodyStarted;
    assert.deepEqual(deadlines.map(({ duration }) => duration), [250, 750]);
    if (expire === 'navigation') navigation.abort(new Error('Scope changed'));
    else deadlines[expire]?.controller.abort();
    assert.equal(requestSignal.aborted, cancels);
    if (!cancels) release({ article: { body: 'Stored procedure' }, error: { retryable: true } });
    if (expire === 'navigation') await assert.rejects(response, navigation.signal.reason);
    else if (cancels) await assert.rejects(response, { code: 'NETWORK_UNAVAILABLE', retryable: true, retryAfterSeconds: retryAfter ? 7 : 0 });
    else if (retryAfter) await assert.rejects(response, { status: 503, retryAfterSeconds: 7, retryable: true });
    else assert.equal((await response).data.article.body, 'Stored procedure');
  }
});
test('reader retries failed jobs until canonical without losing source', async () => {
  const { readArticle, processingArticle, readableArticle } = await import('./workshop/article-read.mjs');
  let now = 0, reads = 0, inFlight = 0, maxInFlight = 0;
  const waits = [], updates = [];
  const source = {
    content_origin: 'source', body: 'Stored source remains readable',
    processing: { job_id: 'job', state: 'failed', retryable: true, retry_after_seconds: 3 },
  };
  const responses = [source,
    { ...source, processing: { job_id: 'job', state: 'queued' } },
    { ...source, processing: { job_id: 'job', state: 'rewriting' } },
    { content_origin: 'canonical', body: 'Published canonical', processing: { job_id: 'job', state: 'completed', retryable: false } },
  ];
  const result = await readArticle(async () => {
    reads++; inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);
    try {
      await Promise.resolve();
      assert.ok(responses.length, 'must stop after canonical completion');
      return { status: 200, data: { article: responses.shift() } };
    } finally { inFlight--; }
  }, {
    now: () => now,
    wait: async ms => { waits.push(ms); now += ms; },
    onUpdate: response => updates.push(response.data.article),
  });
  assert.equal(processingArticle(source), true);
  assert.equal(reads, 4);
  assert.equal(maxInFlight, 1);
  assert.deepEqual(waits, [3000, 2000, 4000]);
  assert.equal(updates.length, 4);
  assert.ok(updates.slice(0, 3).every(readableArticle));
  assert.ok(updates.slice(0, 3).every(article => article.body === source.body));
  assert.equal(updates.filter(article => article.content_origin === 'canonical').length, 1);
  assert.equal(result.data.article.content_origin, 'canonical');
  assert.equal(result.timedOut, false);
});
test('reader keeps nonretryable failures and completed outcomes terminal', async () => {
  const { readArticle, processingArticle } = await import('./workshop/article-read.mjs');
  for (const processing of [
    { job_id: 'job', state: 'failed', retryable: false },
    { job_id: 'job', state: 'failed' },
    { job_id: 'job', state: 'failed', retryable: 'true' },
    ...['completed', 'needs_review', 'withdrawn'].map(state => ({ job_id: 'job', state, retryable: true })),
    { state: 'failed', retryable: true },
  ]) {
    const source = { content_origin: 'source', body: 'Retained source', processing };
    let reads = 0;
    const updates = [];
    const result = await readArticle(async () => {
      reads++;
      return { status: 200, data: { article: source } };
    }, {
      now: () => 0,
      wait: async () => assert.fail('terminal outcomes must not wait for another read'),
      onUpdate: response => updates.push(response.data.article),
    });
    assert.equal(processingArticle(source), false);
    assert.equal(reads, 1);
    assert.deepEqual(updates, [source]);
    assert.equal(result.data.article, source);
    assert.equal(result.timedOut, false);
  }
});
test('reader shows stored source during the handoff to an automatic correction', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const source = {
    content_origin: 'source', source_revision_id: 'source-revision', body: 'Stored source',
    processing: { job_id: 'first-draft', state: 'failed', retryable: false, check_for_correction: true },
  };
  const correcting = { ...source, processing: { job_id: 'correction', state: 'rewriting' } };
  const canonical = {
    ...source, content_origin: 'canonical', body: 'Corrected article',
    processing: { job_id: 'correction', state: 'completed' },
  };
  const responses = [source, source, correcting, canonical];
  let now = 0, reads = 0;
  const waits = [], updates = [];
  const result = await readArticle(async ({ timeout }) => {
    assert.equal(timeout, [10000, 3500, 1500, 10000][reads]);
    return { status: 200, data: { article: responses[reads++] } };
  }, {
    now: () => now,
    wait: async ms => { waits.push(ms); now += ms; },
    onUpdate: response => updates.push(response.data.article.body),
  });
  assert.deepEqual(waits, [1000, 2000, 1000]);
  assert.deepEqual(updates, ['Stored source', 'Stored source', 'Stored source', 'Corrected article']);
  assert.equal(result.data.article, canonical);
  assert.equal(result.timedOut, false);
});
test('reader bounds the correction handoff and honors throttling', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const source = {
    content_origin: 'source', source_revision_id: 'source-revision', body: 'Stored source',
    processing: { job_id: 'first-draft', state: 'failed', retryable: false, check_for_correction: true },
  };
  const unavailable = Object.assign(new Error('Unavailable'), { status: 503, retryable: true });
  for (const [article, retryAfterSeconds, expectedWaits, transientFailure] of [
    [source, 0, [1000, 2000], false],
    [source, 0, [1000, 2000], true],
    [source, 5, [], false],
    [{ ...source, source_revision_id: null }, 0, [], false],
    [{ ...source, body: '' }, 0, [], false],
    [{ ...source, processing: { ...source.processing, job_id: '' } }, 0, [], false],
  ]) {
    let now = 0, reads = 0;
    const waits = [];
    const result = await readArticle(async () => {
      reads++;
      if (transientFailure && reads === 2) throw unavailable;
      return { status: 200, data: { article }, retryAfterSeconds };
    }, {
      now: () => now,
      wait: async ms => { waits.push(ms); now += ms; },
    });
    assert.deepEqual(waits, expectedWaits);
    assert.equal(reads, 1 + expectedWaits.length);
    assert.equal(result.data.article, article);
    assert.equal(result.timedOut, false);
  }
});
test('reader stops correction checks when access is denied or navigation changes', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const navigation = new NavigationGeneration();
  const generation = navigation.next();
  const denial = Object.assign(new Error('Access denied'), { status: 403 });
  const source = {
    content_origin: 'source', source_revision_id: 'source-revision', body: 'Stored source',
    processing: { job_id: 'first-draft', state: 'failed', retryable: false, check_for_correction: true },
  };
  for (const cancel of [false, true]) {
    let now = 0, reads = 0;
    await assert.rejects(readArticle(async () => {
      if (reads++) throw denial;
      return { status: 200, data: { article: source } };
    }, {
      signal: generation.signal, now: () => now,
      wait: async ms => {
        now += ms;
        if (cancel) navigation.next();
      },
    }), error => cancel ? error.name === 'AbortError' : error === denial);
    assert.equal(reads, cancel ? 1 : 2);
  }
});
test('reader retains retryable failed source when the absolute budget expires', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const source = {
    content_origin: 'source', body: 'Retained source',
    processing: { job_id: 'job', state: 'failed', retryable: true, retry_after_seconds: 9 },
  };
  let now = 0, reads = 0;
  const waits = [], updates = [];
  const result = await readArticle(async () => {
    reads++;
    return { status: 200, data: { article: source } };
  }, {
    budgetMs: 5000, now: () => now,
    wait: async ms => { waits.push(ms); now += ms; },
    onUpdate: response => updates.push(response.data.article),
  });
  assert.equal(reads, 1);
  assert.equal(now, 5000);
  assert.deepEqual(waits, [5000]);
  assert.deepEqual(updates, [source]);
  assert.equal(result.data.article, source);
  assert.equal(result.timedOut, true);
});
test('reader navigation abort during retryable failure backoff prevents later reads and updates', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const navigation = new NavigationGeneration();
  const generation = navigation.next();
  const source = {
    content_origin: 'source', body: 'Retained source',
    processing: { job_id: 'job', state: 'failed', retryable: true, retry_after_seconds: 3 },
  };
  let reads = 0, waits = 0;
  const updates = [];
  await assert.rejects(readArticle(async () => {
    reads++;
    return { status: 200, data: { article: source } };
  }, {
    signal: generation.signal, now: () => 0,
    wait: async (ms, signal) => {
      waits++;
      assert.equal(ms, 3000);
      assert.equal(signal, generation.signal);
      navigation.clear();
      signal.throwIfAborted();
    },
    onUpdate: response => updates.push(response.data.article),
  }), { name: 'AbortError' });
  assert.equal(reads, 1);
  assert.equal(waits, 1);
  assert.deepEqual(updates, [source]);
  assert.equal(generation.current(), false);
  const later = navigation.next();
  assert.equal(later.current(), true);
  assert.equal(later.signal.aborted, false);
});
test('reader honors retry-after and absolute budget without extra request', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs'); let now=0,calls=0;
  const result = await readArticle(async () => {calls++;return {status:202,data:{article:{processing:{job_id:'job',state:'queued'}}},retryAfterSeconds:9};}, {budgetMs:5000,now:()=>now,wait:async ms=>{now+=ms;}});
  assert.equal(calls,1);assert.equal(now,5000);assert.equal(result.timedOut,true);
});
test('generation invalidation aborts every old callback', async () => {
  const { NavigationGeneration } = await import('./workshop/article-read.mjs');
  const g = new NavigationGeneration();const a=g.next();const b=g.next();assert.equal(a.signal.aborted,true);assert.equal(a.current(),false);assert.equal(b.current(),true);g.clear();assert.equal(b.current(),false);
});
test('initial session bootstrap consumes the prestarted account reads once', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  const config = { version: 'v1', mode: 'firebase', login_available: true, providers: ['google.com'],
    firebase: { apiKey: 'fixture', authDomain: 'fixture-project.firebaseapp.com', projectId: 'fixture-project', appId: '1:123:web:abc' } };
  const active = { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'initial-claim' };
  const requests = [];
  const account = createSession({ request: async path => {
    requests.push(path);
    return path === '/auth/config' ? config : { ...active, csrf_token: 'current-claim' };
  } });
  const initial = Promise.allSettled([Promise.resolve(config), Promise.resolve(active)]);
  await account.bootstrap({ initial });
  assert.deepEqual(requests, []);
  assert.equal(account.state.authenticated, true);
  assert.equal(account.state.csrf, 'initial-claim');
  await account.bootstrap();
  assert.deepEqual(requests, ['/auth/config', '/auth/session']);
  assert.equal(account.state.csrf, 'current-claim');
});

test('prestarted account results cannot reopen a canceled or signed-out session', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  const initial = deferredAuthOperation();
  const account = createSession({ request: async () => { throw new Error('unexpected duplicate account request'); } });
  const pending = account.bootstrap({ initial: initial.promise });
  account.clear();
  initial.resolve([
    { status: 'fulfilled', value: { mode: 'firebase' } },
    { status: 'fulfilled', value: { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'stale' } },
  ]);
  await pending;
  assert.equal(account.state.authenticated, false);
  assert.equal(account.state.csrf, '');
});

test('session bootstrap validates cookie authority and never loads SDK for existing session', async () => {
  const { createSession } = await import('./workshop/auth.mjs'); let sdkLoads=0;const calls=[];
  const session=createSession({request:async path=>{calls.push(path);return path==='/auth/config'?{version:'v1',mode:'firebase',login_available:true,providers:['google.com'],firebase:{apiKey:'fixture',authDomain:'fixture-project.firebaseapp.com',projectId:'fixture-project',appId:'1:123:web:abc'}}:{authenticated:true,roles:['dataset_viewer'],expires_at:'2099-01-01T00:00:00Z',csrf_token:'memory-only'};},loadSDK:async()=>{sdkLoads++;}});
  await session.bootstrap();assert.equal(session.state.authenticated,true);assert.equal(sdkLoads,0);assert.deepEqual(calls,['/auth/config','/auth/session']);
});
test('session validation starts while login configuration is in flight', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  let release;
  const calls = [];
  const session = createSession({
    request: async path => {
      calls.push(path);
      if (path === '/auth/config') return new Promise(resolve => { release = resolve; });
      return { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'fixture' };
    },
  });
  const pending = session.bootstrap();
  assert.deepEqual(calls, ['/auth/config', '/auth/session']);
  assert.equal(session.state.authenticated, false);
  release({ mode: 'local' });
  await pending;
  assert.equal(session.state.authenticated, true);
  assert.equal(session.state.mode, 'local');
});

test('a verified Firebase session opens before public login configuration and reuses it for sign-out', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  const settings = deferredAuthOperation();
  const calls = [];
  const sdk = {
    GoogleAuthProvider: class {},
    initializeApp: () => ({}), initializeAuth: () => ({}), setPersistence: async () => {},
  };
  const session = createSession({
    loadSDK: async () => { calls.push('sdk'); return sdk; },
    request: async (path, options) => {
      calls.push(path);
      if (path === '/auth/config') return settings.promise;
      if (path === '/auth/logout') {
        assert.equal(options.headers['X-CSRF-Token'], 'verified');
        return null;
      }
      assert.equal(path, '/auth/session');
      return { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z',
        csrf_token: 'verified', ...(options.headers?.Prefer === 'workshop-session-mode' ? { mode: 'firebase' } : {}) };
    },
  });
  const pending = session.bootstrap();
  try {
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(session.state.authenticated, true);
    assert.equal(session.state.mode, 'firebase');
    assert.equal(session.state.csrf, 'verified');
    assert.deepEqual(calls, ['/auth/config', '/auth/session']);
    const logout = session.logout();
    assert.equal(session.state.authenticated, false);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(session.state.message, 'Signed out.');
    assert.equal(session.state.ready, false);
    settings.resolve({ version: 'v1', mode: 'firebase', login_available: true, providers: ['google.com'],
      firebase: { apiKey: 'fixture', authDomain: 'fixture-project.firebaseapp.com',
        projectId: 'fixture-project', appId: '1:123:web:abc' } });
    assert.equal(await logout, true);
    assert.equal(session.state.ready, true);
    assert.equal(session.state.csrf, '');
    assert.deepEqual(calls, ['/auth/config', '/auth/session', '/auth/logout', 'sdk']);
  } finally {
    settings.resolve(null);
    await pending;
  }
});

test('saved Library startup requests its first page with the verified Firebase session', async () => {
  const { createSession, readSessionBootstrap } = await import('./workshop/auth.mjs');
  const library = { version: 'v1', items: [], next_cursor: null };
  const calls = [];
  const request = async (path, options) => {
    calls.push([path, options.headers?.Prefer]);
    if (path === '/auth/config') return new Promise(() => {});
    return { mode: 'firebase', authenticated: true, roles: ['dataset_viewer'],
      expires_at: '2099-01-01T00:00:00Z', csrf_token: 'verified', workshop_library: library };
  };
  const session = createSession({ request });
  assert.equal(await session.bootstrap({ initial: readSessionBootstrap(request, { includeLibrary: true }) }), library);
  assert.equal(session.state.authenticated, true);
  assert.deepEqual(calls, [
    ['/auth/config', undefined],
    ['/auth/session', 'workshop-session-mode, workshop-session-library'],
  ]);
  calls.length = 0;
  assert.equal(await session.bootstrap({
    initial: readSessionBootstrap(request, { includeLibrary: true, libraryLimit: 42 }),
  }), library);
  assert.deepEqual(calls, [
    ['/auth/config', undefined],
    ['/auth/session?limit=42', 'workshop-session-mode, workshop-session-library'],
  ]);
});

test('only exact saved index startup requests an index with the verified session', async () => {
  const { createSession, readSessionBootstrap } = await import('./workshop/auth.mjs');
  const selection = `configuration=${routeConfiguration}&region=US`;
  const index = { version: 'v1', configuration: { id: routeConfiguration, region: 'US' }, items: [{ id: routeArticle }] };
  for (const [route, wantsIndex] of [
    [selection, true], [selection + '&year=2024', false], [selection + '&order=return', false],
    [selection + '&year=2013&make=mazda&model=3', true],
    [selection + '&year=2013&make=mazda&model=3&year=2014', false],
    [selection + '&year=2013&make=mazda&model=3&q=oil', false],
    [selection + '&year=2013&make=mazda&model=3&category=engine', false],
    [selection + '&year=2013&make=mazda&model=3&article=' + routeArticle, false],
    [selection + '&article=reader', false], [selection + '&q=oil', false],
    [selection + '&region=CA', false], [selection.replace('US', 'us'), false],
  ]) {
    const calls = [];
    const request = async (path, options) => {
      calls.push([path, options.headers?.Prefer]);
      if (path === '/auth/config') return new Promise(() => {});
      return { mode: 'firebase', authenticated: true, roles: ['dataset_viewer'], csrf_token: 'verified',
        expires_at: '2099-01-01T00:00:00Z', ...(wantsIndex ? { workshop_article_index: index } : {}) };
    };
    const session = createSession({ request });
    const initial = readSessionBootstrap(request, { route: new URLSearchParams(route) });
    assert.equal(await session.bootstrap({ initial }), wantsIndex ? index : undefined);
    assert.equal(session.state.csrf, 'verified');
    assert.deepEqual(calls, [
      ['/auth/config', undefined],
      wantsIndex ? [`/auth/session?configuration_id=${routeConfiguration}&region=US`,
        'workshop-session-mode, workshop-session-article-index'] : ['/auth/session', 'workshop-session-mode'],
    ]);
  }
});

test('session mode cannot accelerate a missing dataset role, CSRF token or unexpired session', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  for (const invalid of [{ roles: [] }, { csrf_token: '' }, { expires_at: '2000-01-01T00:00:00Z' }]) {
    const settings = deferredAuthOperation();
    const session = createSession({ request: async path => path === '/auth/config' ? settings.promise : {
      authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z',
      csrf_token: 'verified', mode: 'firebase', ...invalid,
    } });
    const pending = session.bootstrap();
    try {
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(session.state.mode, null);
      assert.equal(session.state.authenticated, false);
    } finally {
      settings.resolve({ mode: 'firebase' });
      await pending;
    }
    assert.equal(session.state.authenticated, false);
    assert.equal(session.state.csrf, '');
  }
});

test('Firebase persistence is awaited before popup and token exchange clears SDK user', async () => {
  const { createSession }=await import('./workshop/auth.mjs');const calls=[];let release;
  const user={}; const sdk={initializeApp:()=>({}),initializeAuth:(_,options)=>{assert.equal(options.persistence,'NONE');return {};},inMemoryPersistence:'NONE',browserPopupRedirectResolver:{},setPersistence:()=>new Promise(resolve=>{release=resolve;}),GoogleAuthProvider:class{},signInWithPopup:async()=>{calls.push('popup');return{user};},getIdTokenResult:async()=>({token:'synthetic-token',authTime:new Date().toISOString()}),signOut:async()=>{calls.push('sdk-signout');}};
  let loggedIn=false;const session=createSession({loadSDK:async()=>sdk,request:async(path,options)=>{if(path==='/auth/config')return{version:'v1',mode:'firebase',login_available:true,providers:['google.com'],firebase:{apiKey:'fixture',authDomain:'fixture-project.firebaseapp.com',projectId:'fixture-project',appId:'1:123:web:abc'}};if(path==='/auth/session'){if(!loggedIn){const error=new Error();error.status=401;throw error;}return{authenticated:true,roles:['dataset_viewer'],expires_at:'2099-01-01T00:00:00Z',csrf_token:'csrf'};}assert.equal(path,'/auth/firebase/session');assert.equal(options.body.id_token,'synthetic-token');assert.equal(options.headers['X-Autodata-Session-Exchange'],'1');loggedIn=true;calls.push('exchange');}});
  const bootstrap=session.bootstrap();await new Promise(resolve=>setImmediate(resolve));assert.equal(session.state.ready,false);release();await bootstrap;await session.signIn();assert.deepEqual(calls,['popup','exchange','sdk-signout']);assert.equal(session.state.authenticated,true);
});
test('cookie transport sends JSON/CSRF without bearer, honors response status and safe retry metadata', async () => {
  const { requestArticleJSON, CatalogRequestError } = await import('./workshop/catalog.mjs');
  let options;
  const result = await requestArticleJSON('/v1/catalog/vehicles/a/articles/b/prepare', { method:'POST',body:{},headers:{'X-CSRF-Token':'csrf'},fetcher:async(_,o)=>{options=o;return new Response('{"article":{"id":"b"}}',{status:202,headers:{'Retry-After':'3'}});} });
  assert.equal(options.credentials,'same-origin');assert.equal(options.cache,'no-store');assert.equal(options.body,'{}');assert.equal(options.headers.Authorization,undefined);assert.equal(result.status,202);assert.equal(result.retryAfterSeconds,3);
  await assert.rejects(requestJSON('/x',{fetcher:async()=>new Response('{"error":{"code":"ENTITLEMENT_REQUIRED","message":"PRIVATE SECRET","retryable":false,"request_id":"safe-id"}}',{status:403})}),e=>e instanceof CatalogRequestError&&e.code==='ENTITLEMENT_REQUIRED'&&!e.message.includes('PRIVATE'));
});
test('selected index transport limits receipt handling to acknowledged private responses and disallows redirects', async () => {
  const expiresAt = '2099-01-01T00:00:00Z';
  const responses = [
    new Response(null, { status: 204, headers: {
      'Preference-Applied': selectedIndexSessionPreference, 'X-CSRF-Token': 'exchanged-csrf',
    } }),
    new Response('{"error":{"code":"ENTITLEMENT_REQUIRED"}}', { status: 403, headers: {
      'Preference-Applied': `workshop-purchase-quote, ${selectedIndexSessionPreference}`,
      'Workshop-Session-Expires': expiresAt,
    } }),
    new Response('{"error":{"code":"UNAUTHENTICATED"}}', { status: 401, headers: {
      'Preference-Applied': selectedIndexSessionPreference, 'Workshop-Session-Expires': expiresAt,
    } }),
    new Response('{"items":[]}', { status: 200, headers: { 'Workshop-Session-Expires': expiresAt } }),
  ];
  const proofs = [];
  const options = {
    onSelectedIndexSession: proof => proofs.push(proof),
    fetcher: async (_path, request) => {
      assert.equal(request.redirect, 'error');
      assert.equal(request.credentials, 'same-origin');
      assert.equal(request.cache, 'no-store');
      return responses.shift();
    },
  };
  assert.equal(await requestJSON('/auth/firebase/session', options), null);
  await assert.rejects(requestJSON('/articles', options), error => error.code === 'ENTITLEMENT_REQUIRED');
  await assert.rejects(requestJSON('/articles', options), error => error.status === 401);
  assert.deepEqual(await requestJSON('/articles', options), { items: [] });
  assert.deepEqual(proofs, [{ exchangeCSRF: 'exchanged-csrf', expiresAt: null }, { exchangeCSRF: null, expiresAt }]);
});
test('indeterminate stage progress does not derive percentages from retries', () => {
  assert.equal(loadingProgress('make',{attempt:2,attempts:40,hydrating:true}).percent,null);
  assert.equal(loadingProgress('make',{attempt:39,attempts:40,hydrating:true}).percent,null);
});
test('sign-out confirmation failure never reports revocation and allows same-CSRF retry', async()=>{
  const {createSession}=await import('./workshop/auth.mjs');let logoutCalls=0;
  const s=createSession({request:async(path,options)=>{if(path==='/auth/config')return{login_available:false};if(path==='/auth/session')return{authenticated:true,roles:['dataset_viewer'],expires_at:'2099-01-01T00:00:00Z',csrf_token:'csrf'};assert.equal(options.headers['X-CSRF-Token'],'csrf');if(++logoutCalls===1)throw new TypeError('network');}});
  await s.bootstrap();assert.equal(await s.logout(),false);assert.equal(s.state.authenticated,false);assert.match(s.state.message,/could not be confirmed/);assert.equal(await s.logout(),true);
});
test('cookie recheck after invalidation reuses the initialized memory SDK and enables explicit login',async()=>{
  const {createSession}=await import('./workshop/auth.mjs');let initialized=0;
  const sdk={initializeApp:()=>({}),initializeAuth:()=>{initialized++;return{};},inMemoryPersistence:'NONE',browserPopupRedirectResolver:{},setPersistence:async()=>{},GoogleAuthProvider:class{}};
  const s=createSession({loadSDK:async()=>sdk,request:async path=>{if(path==='/auth/config')return{version:'v1',mode:'firebase',login_available:true,providers:['google.com'],firebase:{apiKey:'fixture',authDomain:'fixture-project.firebaseapp.com',projectId:'fixture-project',appId:'1:123:web:abc'}};const e=new Error();e.status=401;throw e;}});
  await s.bootstrap();assert.equal(s.state.ready,true);s.clear();await s.bootstrap();assert.equal(s.state.ready,true);assert.equal(initialized,1);
});

test('confirmed cookie-only logout prepares memory-only SDK for the next explicit sign-in', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  let loaded = 0;
  const sdk = { initializeApp: () => ({}), initializeAuth: () => ({}), setPersistence: async () => {}, inMemoryPersistence: {}, browserPopupRedirectResolver: {}, GoogleAuthProvider: class {}, signOut: async () => {} };
  const account = createSession({ request: async path => path === '/auth/config' ? {version:'v1',mode:'firebase',login_available:true,providers:['google.com'],firebase:{apiKey:'fixture',authDomain:'fixture-project.firebaseapp.com',projectId:'fixture-project',appId:'1:123:web:abc'}} : path === '/auth/session' ? {authenticated:true,roles:['dataset_viewer'],expires_at:'2099-01-01T00:00:00Z',csrf_token:'csrf'} : null, loadSDK: async () => { loaded++; return sdk; } });
  await account.bootstrap();
  assert.equal(loaded, 0);
  assert.equal(await account.logout(), true);
  assert.equal(account.state.ready, true);
  assert.equal(loaded, 1);
});

// Keep SDK/browser transport external while exercising the real session state machine.
function deferredAuthOperation() {
  let resolve, reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

test('session confirmation checks the same cookie proof without replacing client sign-in state', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  const calls = [];
  const snapshot = { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'first' };
  const pending = deferredAuthOperation();
  const session = createSession({ request: async path => {
    calls.push(path);
    if (path === '/auth/config') return { mode: 'firebase' };
    return calls.length === 5 ? pending.promise : snapshot;
  } });
  await session.bootstrap();
  assert.equal(await session.matchesCurrentSession(), true);
  snapshot.csrf_token = 'different';
  assert.equal(await session.matchesCurrentSession(), false);
  assert.equal(session.state.csrf, 'first');
  const beforeClear = session.matchesCurrentSession();
  session.clear();
  pending.resolve({ ...snapshot, csrf_token: 'first' });
  assert.equal(await beforeClear, false);
  assert.deepEqual(calls, ['/auth/config', '/auth/session', '/auth/session', '/auth/session', '/auth/session']);
});

async function sessionPreparationHarness({
  authenticated = false, persistence = async () => {}, constructProvider = () => {}, popup,
  sdkSignOut = async () => {}, serverLogout = async () => {},
  exchangeCSRF = null, sessionCSRF = 'cookie-csrf',
  tokenResult = () => {
    const time = new Date().toISOString();
    return { token: 'synthetic-token', authTime: time, issuedAtTime: time };
  },
} = {}) {
  const { createSession } = await import('./workshop/auth.mjs');
  const calls = { loads: 0, initializations: 0, providers: 0, persistence: 0, popups: 0, signouts: 0, exchanges: 0, sessionReads: 0, tokenRefreshes: [] };
  const changes = [], user = {}, auth = {};
  let provider;
  const sdk = {
    initializeApp: () => ({}),
    initializeAuth: (_app, options) => {
      assert.equal(options.persistence, sdk.inMemoryPersistence);
      assert.equal(options.popupRedirectResolver, sdk.browserPopupRedirectResolver);
      calls.initializations++;
      return auth;
    },
    inMemoryPersistence: {}, browserPopupRedirectResolver: {},
    setPersistence: (actualAuth, value) => {
      assert.equal(actualAuth, auth);
      assert.equal(value, sdk.inMemoryPersistence);
      return persistence(++calls.persistence);
    },
    GoogleAuthProvider: class {
      constructor() { constructProvider(++calls.providers); provider = this; }
    },
    signInWithPopup: (actualAuth, actualProvider) => {
      calls.popups++;
      assert.equal(actualAuth, auth);
      assert.ok(actualProvider instanceof sdk.GoogleAuthProvider);
      assert.equal(actualProvider, provider);
      return popup ? popup(user) : Promise.resolve({ user });
    },
    getIdTokenResult: async (actualUser, forceRefresh) => {
      assert.equal(actualUser, user);
      calls.tokenRefreshes.push(Boolean(forceRefresh));
      return tokenResult(forceRefresh);
    },
    signOut: async actualAuth => { assert.equal(actualAuth, auth); await sdkSignOut(++calls.signouts); },
  };
  const session = createSession({
    loadSDK: async () => { calls.loads++; return sdk; },
    onChange: state => changes.push({ ...state, providerPresent: provider !== undefined }),
    request: async (path, options) => {
      if (path === '/auth/config') return { version: 'v1', mode: 'firebase', login_available: true, providers: ['google.com'], firebase: { apiKey: 'fixture', authDomain: 'fixture-project.firebaseapp.com', projectId: 'fixture-project', appId: '1:123:web:abc' } };
      if (path === '/auth/session') {
        calls.sessionReads++;
        if (!authenticated) throw Object.assign(new Error('signed out'), { status: 401 });
        return { authenticated: true, roles: ['dataset_viewer'], csrf_token: sessionCSRF, expires_at: '2099-01-01T00:00:00Z' };
      }
      if (path === '/auth/logout') {
        assert.equal(options.headers['X-CSRF-Token'], 'cookie-csrf');
        await serverLogout();
        authenticated = false;
        return null;
      }
      assert.equal(path, '/auth/firebase/session');
      assert.equal(options.method, 'POST');
      assert.deepEqual(options.body, { id_token: 'synthetic-token' });
      assert.deepEqual(options.headers, {
        'X-Autodata-Session-Exchange': '1',
        ...(options.onSelectedIndexSession ? { Prefer: selectedIndexSessionPreference } : {}),
      });
      if (exchangeCSRF) options.onSelectedIndexSession({ exchangeCSRF });
      calls.exchanges++;
      authenticated = true;
      return null;
    },
  });
  return { session, calls, changes };
}

test('a session recheck disables sign-in until the account is ready again', async () => {
  const { session, changes } = await sessionPreparationHarness();
  await session.bootstrap();
  assert.equal(changes.at(-1).ready, true);

  const initial = deferredAuthOperation();
  const recheck = session.bootstrap({ initial: initial.promise });
  const readyDuringRecheck = changes.at(-1).ready;
  initial.resolve(null);
  await recheck;

  assert.equal(readyDuringRecheck, false);
  assert.equal(changes.at(-1).ready, true);
});

test('reopening Google sign-in ignores a result from the previous popup', async () => {
  const windows = [deferredAuthOperation(), deferredAuthOperation()];
  let opened = 0;
  const { session, calls } = await sessionPreparationHarness({
    popup: user => windows[opened++].promise.then(() => ({ user })),
  });
  await session.bootstrap();
  const first = session.signIn();
  assert.equal(session.state.popupPending, true);
  assert.equal(session.state.ready, false);
  const reopened = session.signIn();
  assert.equal(calls.popups, 2);
  windows[0].resolve();
  await first;
  assert.equal(calls.exchanges, 0);
  assert.equal(calls.signouts, 0);
  assert.equal(session.state.popupPending, true);
  windows[1].resolve();
  await reopened;
  assert.equal(calls.exchanges, 1);
  assert.equal(session.state.popupPending, false);
  assert.equal(session.state.authenticated, true);
});

test('selected index checks the exchanged cookie after SDK sign-out', async () => {
  const cleanupStarted = deferredAuthOperation();
  const cleanup = deferredAuthOperation();
  const { session, calls } = await sessionPreparationHarness({
    exchangeCSRF: 'cookie-csrf',
    sdkSignOut() { cleanupStarted.resolve(); return cleanup.promise; },
  });
  await session.bootstrap();
  const index = { value: { items: [] } };
  let indexReads = 0;
  const signingIn = session.signIn({
    confirmSelectedIndex(csrf, signal) {
      assert.equal(csrf, 'cookie-csrf');
      assert.equal(signal.aborted, false);
      assert.equal(calls.signouts, 1);
      indexReads++;
      return { expiresAt: '2099-01-01T00:00:00Z', firstIndex: index };
    },
  });
  await cleanupStarted.promise;
  assert.equal(indexReads, 0);
  assert.equal(session.state.authenticated, false);
  cleanup.resolve();
  assert.equal(await signingIn, index);
  assert.equal(indexReads, 1);
  assert.equal(session.state.authenticated, true);
  assert.equal(session.state.csrf, 'cookie-csrf');
  assert.equal(calls.sessionReads, 1);
});

test('a cookie replaced during SDK sign-out cannot provide a selected index', async () => {
  const cleanupStarted = deferredAuthOperation();
  const cleanup = deferredAuthOperation();
  let browserCSRF = 'cookie-csrf';
  const { session, calls } = await sessionPreparationHarness({
    exchangeCSRF: 'cookie-csrf',
    sessionCSRF: 'other-cookie',
    sdkSignOut() { cleanupStarted.resolve(); return cleanup.promise; },
  });
  await session.bootstrap();
  const signingIn = session.signIn({
    confirmSelectedIndex(csrf) {
      return browserCSRF === csrf
        ? { expiresAt: '2099-01-01T00:00:00Z', firstIndex: { value: { items: ['old account'] } } }
        : null;
    },
  });
  await cleanupStarted.promise;
  browserCSRF = 'other-cookie';
  cleanup.resolve();
  assert.equal(await signingIn, undefined);
  assert.equal(session.state.authenticated, false);
  assert.equal(calls.sessionReads, 2);
});

test('selected index negotiation falls back to the cookie read and rejects a different cookie', async t => {
  for (const [name, exchangeCSRF, sessionCSRF, confirmed] of [
    ['older exchange', null, 'cookie-csrf', true],
    ['older index', 'cookie-csrf', 'cookie-csrf', true],
    ['replaced cookie', 'cookie-csrf', 'other-cookie', false],
  ]) {
    await t.test(name, async () => {
      const { session, calls } = await sessionPreparationHarness({ exchangeCSRF, sessionCSRF });
      await session.bootstrap();
      let indexes = 0;
      assert.equal(await session.signIn({
        confirmSelectedIndex() {
          indexes++;
          return { firstIndex: { value: { items: ['discarded'] } } };
        },
      }), undefined);
      assert.equal(indexes, exchangeCSRF ? 1 : 0);
      assert.equal(calls.sessionReads, 2);
      assert.equal(session.state.authenticated, confirmed);
    });
  }
});

test('auth generation change aborts an in-flight selected index', async () => {
  const started = deferredAuthOperation();
  const { session, calls } = await sessionPreparationHarness({ exchangeCSRF: 'cookie-csrf' });
  await session.bootstrap();
  const signingIn = session.signIn({
    confirmSelectedIndex(_csrf, signal) {
      started.resolve(signal);
      return new Promise(resolve => signal.addEventListener('abort', () => resolve(null), { once: true }));
    },
  });
  const signal = await started.promise;
  session.clear();
  assert.equal(signal.aborted, true);
  assert.equal(await signingIn, undefined);
  assert.equal(session.state.authenticated, false);
  assert.equal(calls.sessionReads, 1);
});

test('Firebase sign-in reuses recent popup tokens and refreshes older or unreadable issuance', async t => {
  for (const [name, issuedAt, expected] of [
    ['recent', new Date().toISOString(), [false]],
    ['older', new Date(Date.now() - 245_000).toISOString(), [false, true]],
    ['unreadable', undefined, [false, true]],
    ['future', new Date(Date.now() + 90_000).toISOString(), [false, true]],
  ]) {
    await t.test(name, async () => {
      const { session, calls } = await sessionPreparationHarness({
        tokenResult(forceRefresh) {
          const time = new Date().toISOString();
          return { token: 'synthetic-token', authTime: time, issuedAtTime: forceRefresh ? time : issuedAt };
        },
      });
      await session.bootstrap();
      await session.signIn();
      assert.deepEqual(calls.tokenRefreshes, expected);
      assert.equal(calls.exchanges, 1);
      assert.equal(calls.signouts, 1);
      assert.equal(session.state.authenticated, true);
      assert.equal(session.state.csrf, 'cookie-csrf');
    });
  }
});

test('server revocation starts while Firebase logout is pending', async () => {
  const sdkStarted = deferredAuthOperation();
  const sdkFinished = deferredAuthOperation();
  const serverFinished = deferredAuthOperation();
  let serverStarted = false;
  const { session } = await sessionPreparationHarness({
    sdkSignOut(attempt) {
      if (attempt === 2) {
        sdkStarted.resolve();
        return sdkFinished.promise;
      }
    },
    serverLogout() {
      serverStarted = true;
      return serverFinished.promise;
    },
  });
  await session.bootstrap();
  await session.signIn();
  const logout = session.logout();
  await sdkStarted.promise;
  try {
    assert.equal(serverStarted, true);
    assert.equal(session.state.authenticated, false);
    assert.equal(session.state.message, 'Signing out…');
  } finally {
    sdkFinished.resolve();
    serverFinished.resolve();
    assert.equal(await logout, true);
  }
  assert.equal(session.state.message, 'Signed out.');
});

test('logout preparation preserves provider readiness across an epoch-changing bootstrap', async () => {
  const started = deferredAuthOperation(), firstPersistence = deferredAuthOperation();
  const { session, calls, changes } = await sessionPreparationHarness({
    authenticated: true,
    persistence: attempt => {
      if (attempt === 1) { started.resolve(); return firstPersistence.promise; }
      return Promise.resolve();
    },
  });
  await session.bootstrap();
  assert.equal(calls.loads, 0, 'cookie authority needs no SDK recovery');
  const logout = session.logout();
  await started.promise;
  assert.equal(session.state.ready, false);
  try {
    await session.bootstrap();
    assert.equal(session.state.ready, true);
    assert.equal(calls.providers, 1, 'ready must include a Google provider');
  } finally {
    firstPersistence.resolve();
    assert.equal(await logout, true);
  }
  assert.ok(changes.filter(state => state.ready).every(state => state.providerPresent));
  const signingIn = session.signIn();
  assert.equal(calls.popups, 1, 'popup starts before yielding');
  await signingIn;
  assert.equal(calls.initializations, 1);
  assert.equal(calls.providers, 1);
  assert.equal(calls.exchanges, 1);
  assert.equal(session.state.authenticated, true);
  assert.equal(session.state.csrf, 'cookie-csrf');
});

test('provider constructor failures stay unavailable until an existing-auth retry succeeds', async () => {
  const { session, calls, changes } = await sessionPreparationHarness({
    constructProvider: attempt => { if (attempt <= 2) throw new Error('private constructor detail'); },
  });
  for (let attempt = 1; attempt <= 2; attempt++) {
    await assert.doesNotReject(session.bootstrap());
    assert.equal(session.state.ready, false);
    assert.equal(session.state.message, 'Google sign-in is unavailable. You can keep browsing.');
    await assert.rejects(session.signIn(), /Sign-in is unavailable/);
    assert.equal(calls.popups, 0);
  }
  await session.bootstrap();
  assert.equal(session.state.ready, true);
  assert.equal(calls.initializations, 1);
  assert.equal(calls.providers, 3);
  assert.ok(changes.filter(state => state.ready).every(state => state.providerPresent));
  await session.signIn();
  assert.equal(session.state.authenticated, true);
  assert.equal(calls.exchanges, 1);
});

test('existing-auth persistence failure stays unavailable and permits a later retry', async () => {
  const { session, calls } = await sessionPreparationHarness({
    persistence: async attempt => { if (attempt === 2) throw new Error('private persistence detail'); },
  });
  await session.bootstrap();
  assert.equal(session.state.ready, true);
  await assert.doesNotReject(session.bootstrap());
  assert.equal(session.state.ready, false);
  assert.equal(session.state.message, 'Google sign-in is unavailable. You can keep browsing.');
  await assert.rejects(session.signIn(), /Sign-in is unavailable/);
  assert.equal(calls.popups, 0);
  await session.bootstrap();
  assert.equal(session.state.ready, true);
  await session.signIn();
  assert.equal(session.state.authenticated, true);
});

for (const pausedAttempt of [1, 2]) {
  test(`stale ${pausedAttempt === 1 ? 'initial' : 'existing-auth'} preparation failure cannot overwrite current readiness`, async () => {
    const started = deferredAuthOperation(), pendingPersistence = deferredAuthOperation();
    const { session, changes } = await sessionPreparationHarness({
      persistence: attempt => {
        if (attempt === pausedAttempt) { started.resolve(); return pendingPersistence.promise; }
        return Promise.resolve();
      },
    });
    if (pausedAttempt === 2) await session.bootstrap();
    const staleBootstrap = session.bootstrap();
    await started.promise;
    await session.bootstrap();
    assert.equal(session.state.ready, true);
    const currentState = { ...session.state }, changeCount = changes.length;
    pendingPersistence.reject(new Error('private stale failure'));
    await assert.doesNotReject(staleBootstrap);
    assert.deepEqual(session.state, currentState);
    assert.equal(changes.length, changeCount);
    await session.signIn();
    assert.equal(session.state.authenticated, true);
  });
}

for (const mode of ['synchronous popup invocation', 'asynchronous popup rejection']) {
  test(`${mode} failure restores readiness without deferring the popup`, async () => {
    const error = Object.assign(new Error('private popup detail'), { code: 'auth/internal-error' });
    const { session, calls } = await sessionPreparationHarness({
      popup: () => { if (mode === 'synchronous popup invocation') throw error; return Promise.reject(error); },
    });
    await session.bootstrap();
    let signingIn;
    assert.doesNotThrow(() => { signingIn = session.signIn(); });
    assert.ok(signingIn instanceof Promise);
    assert.equal(calls.popups, 1, 'popup starts before yielding');
    assert.equal(session.state.ready, false);
    await assert.doesNotReject(signingIn);
    assert.equal(session.state.ready, true);
    assert.equal(session.state.authenticated, false);
    assert.equal(session.state.csrf, '');
    assert.equal(session.state.message, 'Google sign-in is unavailable. You can keep browsing.');
    assert.equal(calls.signouts, 1);
    assert.equal(calls.exchanges, 0);
  });
}

// Execute production app boundaries without starting its browser bootstrap.
function appSection(start, end, filename = 'app.mjs') {
  const source = readFileSync(new URL('./workshop/' + filename, import.meta.url), 'utf8');
  assert.equal(source.split(start).length, 2, `unique app boundary: ${start}`);
  assert.equal(source.split(end).length, 2, `unique app boundary: ${end}`);
  const first = source.indexOf(start), last = source.indexOf(end);
  assert.ok(last > first, 'app boundaries are ordered');
  return source.slice(first, last);
}

function installArticleRequestPath(context) {
  context.URLSearchParams = URLSearchParams;
  context.demoPath ??= (path) => path;
  runInNewContext(appSection('function articleRequestPath(', 'function status('), context);
}

const routeConfiguration = '11111111-1111-4111-8111-111111111111';
const routeArticle = '22222222-2222-4222-8222-222222222222';
const routeOrder = '33333333-3333-4333-8333-333333333333';
const previousConfiguration = '44444444-4444-4444-8444-444444444444';

function loginRouteHarness(search, { authenticate = true, signInError = null, login = null, library = null, selectorRead = null, confirmSelectedIndex = null } = {}) {
  const navigation = new NavigationGeneration();
  const calls = { signIns: 0, checkoutClears: 0, checkouts: 0, routes: 0,
    selections: [], selectionOptions: [], libraries: 0, orders: [], options: [], selectorReads: [], invalidations: 0 };
  const elements = new Map();
  const element = name => {
    if (!elements.has(name)) elements.set(name, { value: '', disabled: false, children: [],
      get options() { return this.children; },
      replaceChildren(...children) { this.children = children; this.value = ''; } });
    return elements.get(name);
  };
  const configuration = { id: routeConfiguration, region: 'US' };
  const context = {
    URLSearchParams, AbortSignal, uuid, validScope, configurationLabel, selectedIndexSessionPreference, validQuote,
    history: { state: null },
    Option: function(text, value) { return { text, value }; },
    location: { pathname: '/workshop/', search }, signingIn: false, sessionRequest: null, viewGeneration: navigation.next(),
    vehicle: { id: previousConfiguration, region: 'US' }, quote: null,
    merchant: { enabled: true }, merchantRequest: null,
    names: ['year', 'make', 'model', 'configuration'],
    rows: { configuration: [configuration] }, $: element,
    checkout: { read: () => null, clear() { calls.checkoutClears++; }, start() { calls.checkouts++; } },
    session: { state: { authenticated: false, mode: 'firebase' }, async signIn(options) {
      calls.signIns++;
      if (login) await login();
      if (signInError) throw signInError;
      const result = await confirmSelectedIndex?.(options);
      context.session.state.authenticated = authenticate;
      return result;
    } },
    scope: () => ({ configuration_id: context.vehicle?.id, region: context.vehicle?.region }),
    articleRequestPath: () => `/v1/catalog/vehicles/${context.vehicle.id}/articles?region=${context.vehicle.region}`,
    purchaseConfigured: () => true,
    invalidate() { calls.invalidations++; navigation.clear(); },
    show() {}, status() {}, renderPurchase() {},
    async operation(work) { calls.routes++; return work(navigation.next()); },
    async library(g) {
      assert.equal(g.current(), true);
      calls.libraries++;
      if (library) await library();
    },
    async checkOrder(g, id) {
      assert.equal(g.current(), true);
      calls.orders.push(id);
    },
    async selectVehicle(g, article = '', options) {
      assert.equal(g.current(), true);
      calls.selections.push({ configuration: context.vehicle.id, region: context.vehicle.region, article });
      calls.selectionOptions.push(options);
    },
    async requestJSON(path, options = {}) {
      calls.selectorReads.push({ path, signal: options.signal });
      return selectorRead?.(path, options);
    },
    async loadOptions(name, g, desired, initial) {
      assert.equal(g.current(), true);
      calls.options.push({ name, desired });
      const response = await initial;
      if (!g.current()) return;
      if (response) {
        if (desired && !response.items.some(item => String(item.id ?? item.year) === desired)) throw new Error('Unavailable choice');
        return context.populate(name, response.items, desired);
      }
      context.populate(name, name === 'configuration' ? [configuration] :
        [name === 'year' ? { year: Number(desired) || 2026 } : { id: desired || 'choice', name: desired }], desired);
    },
  };
  runInNewContext(
    appSection('function populate(', 'async function loadOptions(') +
    appSection('function retryPicker(', 'function renderPurchase(') +
    appSection('async function signIn() {', 'export async function bootstrap(') +
    appSection('function retryablePurchaseRead(', 'function checkAccount(') +
    appSection('const structuredArticleHeaders', 'function articleDetailOrder(') +
    appSection('async function confirmedSavedYear(', 'for (const [index, name] of names.entries())'),
    context,
  );
  return { context, calls, element };
}

test('the startup year hands an open Make menu to the app without disabling it or replacing its options', async () => {
  const snapshot = { items: [{ year: 2021 }], complete: true };
  const makes = { items: [{ id: 'bmw', name: 'Bmw' }], complete: true };
  const models = { items: [{ id: '430i', name: '430i' }], complete: true };
  const refreshed = { items: [{ id: 'jeep', name: 'Jeep' }], complete: true };
  for (const state of ['open', 'selected', 'expired', 'other year', 'private', 'stale selection']) {
    const { context, calls, element } = loginRouteHarness('', { selectorRead: () => refreshed });
    const statuses = [];
    Object.assign(context, {
      readCollection, performance: { now: () => 100 }, stage() {}, updateURL() {},
      status(text, options) { statuses.push({ text, ...options }); },
    });
    runInNewContext(appSection('async function loadOptions(', 'function retryPicker('), context);
    element('workshop-catalog-module').dataset = { publicSelectors: String(state !== 'private') };
    const selectedMake = state === 'selected' ? 'bmw' : '';
    context.populate('year', snapshot.items, '2021');
    context.populate('make', makes.items, selectedMake);
    const make = element('make');
    const option = make.options[1];
    if (state === 'stale selection') make.value = 'bmw';
    const changes = [];
    let disabled = make.disabled;
    Object.defineProperty(make, 'disabled', {
      get() { return disabled; },
      set(value) { if (disabled !== value) changes.push(value); disabled = value; },
    });
    await context.restoreRoute(null, { initialYearPicker: {
      snapshot, selectedMake, makeSnapshotExpires: state === 'expired' ? 100 : 30000,
      makeSnapshots: new Map([[state === 'other year' ? '2020' : '2021', makes]]),
      modelRead: selectedMake ? { response: Promise.resolve(models), abort() {} } : null,
    } });
    assert.equal(element('year').value, '2021');
    assert.equal(make.value, selectedMake, state);
    assert.equal(make.disabled, false, state);
    if (state === 'open' || state === 'selected') {
      assert.deepEqual(changes, [], state);
      assert.equal(make.options[1], option, state);
      assert.equal(option.text, 'BMW');
      assert.equal(context.pickerStates.get('make').path, '/v1/catalog/years/2021/makes?region=US');
      assert.equal(element('model').disabled, !selectedMake);
      assert.deepEqual(calls.selectorReads, []);
    } else if (state !== 'stale selection') {
      assert.equal(make.options[1].value, 'jeep', state);
      assert.equal(calls.selectorReads.length, 1, state);
    }
    assert.deepEqual(statuses.at(-1), { text: 'Choose your vehicle to continue.', announceOnly: true });
  }
});

test('the engine picker opens only once a selectable configuration arrives', () => {
  const h = loginRouteHarness('');
  const select = h.element('configuration');
  const pending = { id: previousConfiguration, configuration_unresolved: true };
  h.context.populate('configuration', [pending]);
  assert.equal(select.disabled, true);
  assert.equal(select.value, '');

  const resolved = { id: routeConfiguration, engine: '6.2' };
  h.context.populate('configuration', [pending, resolved]);
  assert.equal(select.disabled, false);
  assert.equal(select.options[1].disabled, true);
  assert.equal(select.options[2].disabled, false);
  assert.equal(select.options[1].hidden, true);
  assert.equal(select.options[2].hidden, false);
  assert.equal(select.options[2].text, '6.2 L');
});

test('the engine picker distinguishes configurations that share a displacement and trim', () => {
  const h = loginRouteHarness('');
  const shared = { engine: '2.0', trim: 'Sport' };
  const variants = [
    { ...shared, id: routeConfiguration, body_style: 'Coupe', drivetrain: '2WD' },
    { ...shared, id: previousConfiguration, body_style: 'Sedan', drivetrain: 'AWD' },
  ];
  h.context.populate('configuration', variants, previousConfiguration);
  assert.deepEqual(Array.from(h.element('configuration').options.slice(1), ({ text, value }) => [text, value]), [
    ['2.0 L / Sport / Coupe / 2WD', routeConfiguration],
    ['2.0 L / Sport / Sedan / AWD', previousConfiguration],
  ]);
  assert.equal(h.element('configuration').value, previousConfiguration);
});

test('the engine picker displays an unverified variant without allowing selection', () => {
  const h = loginRouteHarness('');
  const common = { engine: '6.0', trim: 'Base' };
  const legacy = { ...common, id: routeConfiguration };
  const variant = { ...common, id: previousConfiguration, engine_variant: 'CNG' };
  h.context.populate('configuration', [legacy, { ...variant, engine_variant_market_unverified: true }], previousConfiguration);
  const select = h.element('configuration');
  assert.deepEqual(Array.from(select.options.slice(1), ({ text, value, disabled }) => [text, value, disabled]), [
    ['6.0 L / Base', routeConfiguration, false],
    ['6.0 L CNG / Base · Unavailable', previousConfiguration, true],
  ]);
  assert.equal(select.value, '');
  h.context.populate('configuration', [legacy, variant], previousConfiguration);
  assert.equal(select.options[2].text, '6.0 L CNG / Base');
  assert.equal(select.options[2].disabled, false);
  assert.equal(select.value, previousConfiguration);
});

test('checkout return checks sooner only for the matching, unexpired checkout', async () => {
  const future = new Date(Date.now() + 60_000).toISOString();
  const past = new Date(Date.now() - 60_000).toISOString();
  for (const [attempt, expected] of [
    [{ order_id: routeOrder, provider_expires_at: future }, true],
    [{ order_id: routeOrder, provider_expires_at: past }, false],
    [{ order_id: routeOrder }, false],
    [{ order_id: previousConfiguration, provider_expires_at: future }, false],
    [null, false],
  ]) {
    const h = loginRouteHarness(`?order=${routeOrder}`);
    h.context.session.state.authenticated = true;
    h.context.checkout.read = () => attempt;
    const checks = [];
    h.context.checkOrder = async (_g, id, { earlyCheckoutCheck, returnedCheckout }) =>
      checks.push([id, earlyCheckoutCheck, returnedCheckout]);
    await h.context.restoreRoute();
    assert.deepEqual(checks, [[routeOrder, expected, expected ? attempt : undefined]]);
  }
});

test('checkout return waits for the initial account check and drops a canceled navigation', async () => {
  for (const canceled of [false, true]) {
    const h = loginRouteHarness(`?order=${routeOrder}`);
    const account = deferredAuthOperation();
    h.context.sessionRequest = account.promise;
    const loading = h.context.restoreRoute();
    assert.deepEqual(h.calls.orders, []);
    if (canceled) h.context.invalidate();
    h.context.session.state.authenticated = true;
    account.resolve();
    await loading;
    assert.deepEqual(h.calls.orders, canceled ? [] : [routeOrder]);
  }
});

test('an owned Firebase saved search can restore its exact scope without the selector hierarchy', async () => {
  const query = `?year=2020&make=toyota&model=rav4&configuration=${routeConfiguration}&region=US&q=oil+pump`;
  const h = loginRouteHarness(query);
  h.context.session.state.authenticated = true;
  h.context.session.state.mode = 'firebase';
  await h.context.restoreRoute();
  assert.equal(h.element('search').value, 'oil pump');
  assert.deepEqual(h.calls.options, []);
  assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: '' }]);
});

const loginRoutes = [
  { name: 'My vehicles instead of a prior selected configuration', query: '?view=library',
    libraries: 1, orders: [], selections: [], options: [] },
  { name: 'the exact article in a direct configuration link',
    query: `?configuration=${routeConfiguration}&region=US&article=${routeArticle}`,
    libraries: 0, orders: [],
    selections: [{ configuration: routeConfiguration, region: 'US', article: routeArticle }], options: [] },
  { name: 'the article and search in a saved selector hierarchy',
    query: `?year=2020&make=toyota&model=rav4&configuration=${routeConfiguration}&region=US&article=${routeArticle}&q=brakes`,
    libraries: 0, orders: [], options: [],
    selections: [{ configuration: routeConfiguration, region: 'US', article: routeArticle }] },
  { name: 'the order return before the library or prior configuration',
    query: `?order=${routeOrder}&view=library&configuration=${routeConfiguration}&region=US&article=${routeArticle}`,
    libraries: 0, orders: [routeOrder], selections: [], options: [] },
];
for (const route of loginRoutes) {
  test(`login route resumes ${route.name} without checkout replay`, async () => {
    const h = loginRouteHarness(route.query);
    await h.context.signIn();
    assert.equal(h.calls.libraries, route.libraries);
    assert.deepEqual(h.calls.orders, route.orders);
    assert.deepEqual(h.calls.selections, route.selections);
    assert.deepEqual(h.calls.options, route.options);
    assert.equal(h.calls.routes, 1);
    assert.equal(h.calls.invalidations, 1);
    assert.equal(h.calls.signIns, 1);
    assert.equal(h.calls.checkoutClears, 1);
    assert.equal(h.calls.checkouts, 0);
    assert.equal(h.context.signingIn, false);
    if (route.query.includes('q=brakes')) assert.equal(h.element('search').value, 'brakes');
  });
}

const selectedCheckoutRoute = `?year=2020&make=toyota&model=rav4&configuration=${routeConfiguration}&region=US`;

function selectedCheckoutHarness(options) {
  const h = loginRouteHarness(selectedCheckoutRoute, options);
  h.context.vehicle = { id: routeConfiguration, region: 'US' };
  ['2020', 'toyota', 'rav4', routeConfiguration].forEach((value, index) => {
    const name = h.context.names[index];
    const item = name === 'year' ? { year: 2020 } : { id: value, name: value };
    h.context.populate(name, [item], value);
  });
  return h;
}

test('sign-in rechecks paid access for the displayed selection without reloading selector choices', async () => {
  const h = selectedCheckoutHarness();
  const before = h.context.names.map(name => h.element(name).children);
  await h.context.signIn();
  assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: '' }]);
  assert.equal(h.calls.selectionOptions[0]?.reuseQuote, true);
  assert.deepEqual(h.calls.options, []);
  assert.equal(h.calls.invalidations, 1);
  assert.equal(h.calls.checkoutClears, 1);
  assert.equal(h.calls.checkouts, 0);
  assert.equal(h.calls.selectorReads.length, 0, 'known regular purchase config does not need a refresh');
  h.context.names.forEach((name, index) => assert.equal(h.element(name).children, before[index]));
});

test('sign-in refreshes unknown purchase config without letting a guest reply replace it', async t => {
  for (const guestStatus of ['pending', 'failed', 'from entry']) {
    await t.test(guestStatus, async () => {
      const h = selectedCheckoutHarness();
      const guest = deferredAuthOperation(), owner = deferredAuthOperation();
      const reads = [];
      h.context.requestJSON = path => {
        assert.equal(path, '/workshop/purchase-config.json');
        const signedIn = h.context.session.state.authenticated;
        reads.push(signedIn ? 'owner' : 'guest');
        return signedIn ? owner.promise : guest.promise;
      };
      h.context.loadPurchaseConfiguration(guestStatus === 'from entry' ? guest.promise : undefined);
      const guestRequest = h.context.merchantRequest;
      if (guestStatus === 'failed') {
        guest.reject(new Error('Purchase configuration unavailable'));
        await guestRequest;
      }
      assert.equal(h.context.merchant, null);

      await h.context.signIn();
      assert.deepEqual(reads, guestStatus === 'from entry' ? ['owner'] : ['guest', 'owner']);
      const ownerConfig = { enabled: true, checkout_mode: 'simulation' };
      owner.resolve(ownerConfig);
      await h.context.merchantRequest;
      if (guestStatus !== 'failed') {
        guest.resolve({ enabled: false, checkout_mode: 'simulation' });
        await guestRequest;
      }
      assert.equal(h.context.merchant, ownerConfig);
      assert.equal(h.context.merchantRequest, null);
    });
  }
});

test('selected sign-in hands off the exact negotiated index and purchase quote error once', async () => {
  const revoked = Object.assign(new Error('Revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
  const h = selectedCheckoutHarness({
    async confirmSelectedIndex(options) {
      const { expiresAt, firstIndex } = await options.confirmSelectedIndex('exchange-csrf', new AbortController().signal);
      assert.equal(expiresAt, '2099-01-01T00:00:00Z');
      return firstIndex;
    },
    selectorRead(path, options) {
      assert.equal(path, `/v1/catalog/vehicles/${routeConfiguration}/articles?region=US`);
      assert.equal(options.headers.Prefer, `workshop-confirm-session, workshop-purchase-quote, ${paidPagePreferences}`);
      assert.equal(options.headers['X-CSRF-Token'], 'exchange-csrf');
      options.onSelectedIndexSession({ expiresAt: '2099-01-01T00:00:00Z' });
      throw revoked;
    },
  });
  h.context.quote = { ...scopedQuoteFixture(), configuration_id: routeConfiguration, region: 'US' };
  await h.context.signIn();
  assert.equal(h.calls.selectionOptions[0].firstIndex.error, revoked);
  assert.equal(h.calls.selectorReads.length, 1);
});

test('buffered index success needs a matching stored configuration and usable list', async t => {
  const exact = { id: routeConfiguration, region: 'US' };
  for (const [name, response, accepted] of [
    ['exact', { configuration: exact, items: [] }, true],
    ['other configuration', { configuration: { ...exact, id: previousConfiguration }, items: [] }, false],
    ['other region', { configuration: { ...exact, region: 'CA' }, items: [] }, false],
    ['missing metadata', { items: [] }, false],
    ['malformed list', { configuration: exact }, false],
  ]) {
    await t.test(name, async () => {
      const h = selectedCheckoutHarness({
        async confirmSelectedIndex(options) {
          const result = await options.confirmSelectedIndex('exchange-csrf', new AbortController().signal);
          assert.equal(result.expiresAt, '2099-01-01T00:00:00Z');
          return result.firstIndex;
        },
        selectorRead(_path, options) {
          options.onSelectedIndexSession({ expiresAt: '2099-01-01T00:00:00Z' });
          return response;
        },
      });
      await h.context.signIn();
      const firstIndex = h.calls.selectionOptions[0].firstIndex;
      if (accepted) assert.equal(firstIndex.value, response);
      else assert.equal(firstIndex, null);
    });
  }
});

test('superseding the picker generation aborts the early index even if the route returns to the same vehicle', async () => {
  const started = deferredAuthOperation();
  const h = selectedCheckoutHarness({
    async confirmSelectedIndex(options) {
      assert.equal(await options.confirmSelectedIndex('exchange-csrf', new AbortController().signal), null);
    },
    selectorRead(_path, { signal }) {
      started.resolve(signal);
      return new Promise(resolve => signal.addEventListener('abort', () => resolve({ items: [] }), { once: true }));
    },
  });
  const signingIn = h.context.signIn();
  const signal = await started.promise;
  h.context.invalidate();
  assert.equal(signal.aborted, true);
  await signingIn;
  assert.equal(h.calls.selectionOptions[0].firstIndex, null);
});

for (const change of ['URL', 'selector', 'region']) {
  test(`sign-in falls back to full restoration when the checkout ${change} changes`, async () => {
    const pending = deferredAuthOperation();
    const h = selectedCheckoutHarness({ login: () => pending.promise });
    const signIn = h.context.signIn();
    if (change === 'URL') h.context.location.search = '?view=library';
    if (change === 'selector') h.element('model').value = 'different-model';
    if (change === 'region') h.context.vehicle.region = 'CA';
    pending.resolve();
    await signIn;
    if (change === 'URL') {
      assert.equal(h.calls.libraries, 1);
      assert.deepEqual(h.calls.selections, []);
    } else {
      assert.equal(h.calls.options.length, 4);
      assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: '' }]);
    }
    assert.equal(h.calls.checkouts, 0);
  });
}

function seedPriorRoute(h) {
  for (const name of h.context.names) {
    h.context.populate(name, [name === 'year' ? { year: 1999 } : { id: 'prior', name: 'Prior vehicle' }]);
    h.element(name).value = 'prior';
  }
  h.element('search').value = 'old vehicle only';
  h.context.quote = { configuration_label: 'Prior vehicle' };
}

for (const query of ['', '&q=brake+pads']) {
  test(`direct article route restores its own query ${query || '(empty)'} and clears prior selector options`, async () => {
    const h = loginRouteHarness(`?configuration=${routeConfiguration}&region=US&article=${routeArticle}${query}`);
    seedPriorRoute(h);
    await h.context.restoreRoute();
    assert.equal(h.element('search').value, query ? 'brake pads' : '');
    for (const name of h.context.names) {
      assert.equal(h.element(name).value, '');
      assert.equal(h.element(name).disabled, true);
      assert.equal(h.element(name).children.length, 1);
      assert.equal(h.context.rows[name].length, 0);
    }
    assert.equal(h.context.quote, null);
    assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: routeArticle }]);
  });
}

test('restoring a previously readable history entry passes its readiness to the exact reader', async () => {
  const h = loginRouteHarness(`?configuration=${routeConfiguration}&region=US&article=${routeArticle}`);
  h.context.history.state = { workshopArticleReadable: true };
  await h.context.restoreRoute();
  assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: routeArticle }]);
  assert.equal(h.calls.selectionOptions[0].preferRetained, true);
});

test('saved vehicle restores the index only when the current verified session supplies the exact first page', async () => {
  const index = { version: 'v1', configuration: { id: routeConfiguration, region: 'US' }, items: [{ id: routeArticle }] };
  for (const [result, authenticated, accepted] of [
    [index, true, true], [index, false, false], [undefined, true, false],
    [{ ...index, configuration: { ...index.configuration, region: 'CA' } }, true, false],
    [{ ...index, items: [] }, true, false], [{ ...index, page: null }, true, false],
  ]) {
    const h = loginRouteHarness(`?configuration=${routeConfiguration}&region=US`);
    runInNewContext(appSection('function indexResponsePage(', 'async function loadArticles('), h.context);
    const account = deferredAuthOperation();
    h.context.sessionRequest = account.promise;
    let selected = false;
    h.context.selectVehicle = async (_g, article, options) => {
      selected = true;
      assert.equal(article, '');
      assert.equal(options.firstIndex?.value, accepted ? result : undefined);
      assert.equal(options.quoteMode, accepted ? 'if-needed' : undefined);
    };
    const opening = h.context.restoreRoute(null, { initialAccountCheck: account.promise });
    assert.equal(selected, false);
    h.context.session.state.authenticated = authenticated;
    h.context.session.state.mode = 'firebase';
    account.resolve(result);
    await opening;
    assert.equal(selected, true);
  }
});

test('the entry starts an exact saved article and session while app assets load', async () => {
  const html = readFileSync(new URL('./workshop/index.html', import.meta.url), 'utf8');
  const script = html.match(/<!-- Workshop initial years -->\s*<script>([\s\S]*?)<\/script>/)[1];
  const query = new URLSearchParams({ configuration: routeConfiguration, region: 'US', article: routeArticle });
  const detail = `/v1/catalog/vehicles/${routeConfiguration}/articles/${routeArticle}?region=US`;
  for (const suffix of ['', '&region=CA', '&view=library', `&order=${routeOrder}`]) {
    const fetches = [];
    const context = {
      URL, URLSearchParams, AbortController, AbortSignal,
      location: new URL(`https://autodata.cars.tk/workshop?${query}${suffix}`),
      document: {
        getElementById: () => ({ href: 'https://autodata.cars.tk/workshop/catalog.mjs', dataset: {} }),
        createElement: () => ({}), head: { append() {} },
      },
      async fetch(path, options) {
        fetches.push({ path, options });
        return new Response('{}', { status: 401 });
      },
    };
    runVM(script, context);
    if (suffix === '&view=library') {
      assert.deepEqual(fetches.map(({ path }) => path),
        ['/auth/config', '/auth/session', '/workshop/purchase-config.json']);
      assert.equal(fetches[1].options.headers.Prefer, 'workshop-session-mode, workshop-session-library');
      assert.equal(context.workshopPickerStartup.retainedReader, undefined);
      continue;
    }
    if (suffix) {
      assert.deepEqual(fetches, []);
      continue;
    }
    assert.deepEqual(fetches.map(({ path }) => path),
      ['/auth/config', '/auth/session', '/workshop/purchase-config.json', detail]);
    assert.equal(fetches[3].options.headers.Prefer,
      'workshop-short-publication-check, workshop-retained-reader-session');
    assert.equal(fetches[3].options.headers['X-Workshop-Article-Projection'], 'document');
    assert.equal(fetches[3].options.credentials, 'same-origin');
    assert.equal(fetches[3].options.cache, 'no-store');
    assert.equal(fetches[3].options.redirect, 'error');
    const startup = context.workshopPickerStartup.retainedReader;
    assert.equal(startup.path, detail);
    assert.equal((await startup.response).status, 401);
  }
});

test('a saved route consumes its matching startup response and discards an old route', async () => {
  const search = `?configuration=${routeConfiguration}&region=US&article=${routeArticle}`;
  const detail = `/v1/catalog/vehicles/${routeConfiguration}/articles/${routeArticle}?region=US`;
  for (const sameRoute of [true, false]) {
    const h = loginRouteHarness(search);
    const account = deferredAuthOperation();
    const old = new AbortController();
    const body = { article: { id: routeArticle } };
    h.context.sessionRequest = account.promise;
    h.context.AbortController = AbortController;
    h.context.articleRequestPath = () => detail;
    let networkCalls = 0;
    h.context.requestArticleJSON = requestArticleJSON;
    h.context.fetch = async () => {
      networkCalls++;
      return new Response(JSON.stringify(body));
    };
    h.context.selectVehicle = async (_g, _article, options) => {
      await account.promise;
      assert.deepEqual((await options.initialRetainedReader()).data, body);
    };
    const opening = h.context.restoreRoute(null, { initialReaderRequest: {
      route: sameRoute ? search.slice(1) : '', path: detail,
      response: Promise.resolve(new Response(JSON.stringify(body))), controller: old,
    } });
    account.resolve();
    await opening;
    assert.equal(old.signal.aborted, true);
    assert.equal(networkCalls, sameRoute ? 0 : 1);
  }
});

for (const previouslyRead of [true, false]) {
  test(`an exact saved article starts its scoped GET during account restoration (history: ${previouslyRead})`, async () => {
    const h = loginRouteHarness(`?configuration=${routeConfiguration}&region=US&article=${routeArticle}`);
    const account = deferredAuthOperation();
    const detail = deferredAuthOperation();
    h.context.history.state = previouslyRead ? { workshopArticleReadable: true } : null;
    h.context.sessionRequest = account.promise;
    h.context.AbortController = AbortController;
    h.context.delay = delay;
    h.context.articleRequestPath = id => `/v1/catalog/vehicles/${routeConfiguration}/articles/${id}?region=US`;
    let signal;
    h.context.requestArticleJSON = (path, options) => {
      assert.equal(path, h.context.articleRequestPath(routeArticle));
      assert.equal(options.retainedReaderSession, true);
      assert.equal(options.headers['X-Workshop-Article-Projection'], 'document');
      signal = options.signal;
      return detail.promise;
    };
    h.context.selectVehicle = async (_g, article, options) => {
      assert.equal(article, routeArticle);
      assert.equal(options.preferRetained, previouslyRead);
      assert.equal(signal.aborted, false);
      await h.context.sessionRequest;
      assert.equal(await options.initialRetainedReader(), null);
    };
    const opening = h.context.restoreRoute();
    assert.ok(signal);
    detail.reject(new Error('transport failure'));
    account.resolve();
    await opening;
    assert.equal(signal.aborted, true);
  });
}

test('a slow saved link can reuse its pending read until route work finishes', async () => {
  const h = loginRouteHarness(`?configuration=${routeConfiguration}&region=US&article=${routeArticle}`);
  const account = deferredAuthOperation();
  const grace = deferredAuthOperation();
  h.context.sessionRequest = account.promise;
  h.context.AbortController = AbortController;
  let signal, pending, startedGrace = false;
  h.context.requestArticleJSON = (_path, options) => {
    signal = options.signal;
    return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
  };
  h.context.delay = (ms, receivedSignal) => {
    assert.equal(ms, 100);
    assert.equal(receivedSignal, signal);
    startedGrace = true;
    return grace.promise;
  };
  h.context.selectVehicle = async (_g, _article, options) => {
    await account.promise;
    assert.equal(await options.initialRetainedReader(read => { pending = read; }), null);
    assert.equal(signal.aborted, false);
    assert.ok(pending);
  };
  const opening = h.context.restoreRoute();
  assert.equal(startedGrace, false);
  assert.equal(signal.aborted, false);
  account.resolve();
  await account.promise;
  assert.equal(startedGrace, true);
  grace.resolve();
  await opening;
  assert.equal(signal.aborted, true);
  assert.equal(await pending, null);
});

for (const query of ['?view=library', `?order=${routeOrder}`]) {
  test(`non-selector route ${query} drops prior vehicle context and query`, async () => {
    const h = loginRouteHarness(query);
    seedPriorRoute(h);
    await h.context.restoreRoute();
    assert.equal(h.context.vehicle, null);
    assert.equal(h.context.quote, null);
    assert.equal(h.element('search').value, '');
    for (const name of h.context.names) {
      assert.equal(h.element(name).value, '');
      assert.equal(h.element(name).disabled, true);
      assert.equal(h.context.rows[name].length, 0);
    }
  });
}

test('partial saved hierarchy clears stale descendants before restoring its chosen year', async () => {
  const h = loginRouteHarness('?year=2020&q=oil');
  seedPriorRoute(h);
  await h.context.restoreRoute();
  assert.equal(h.element('year').value, '2020');
  assert.equal(h.element('make').value, '');
  assert.equal(h.element('model').disabled, true);
  assert.equal(h.element('configuration').disabled, true);
  assert.equal(h.context.vehicle, null);
  assert.equal(h.element('search').value, 'oil');
  assert.deepEqual(h.calls.options, [{ name: 'year', desired: '2020' }, { name: 'make', desired: '' }]);
});

test('returning to the displayed year and make overlaps reads but hides models until the parents are checked', async () => {
  const year = deferredAuthOperation();
  const h = selectedCheckoutHarness({ selectorRead(path) {
    if (path.endsWith('/years')) return year.promise;
    if (path.includes('/models?')) return { items: [{ id: 'rav4', name: 'RAV4' }] };
    return { items: [{ id: 'toyota', name: 'Toyota' }] };
  } });
  h.context.location.search = '?year=2020&make=toyota';
  const opening = h.context.restoreRoute();
  assert.deepEqual(h.calls.selectorReads.map(({ path }) => path), [
    '/v1/catalog/years', '/v1/catalog/years/2020/makes?region=US&stored_only=1',
    '/v1/catalog/years/2020/makes/toyota/models?region=US&stored_only=1',
  ]);
  assert.equal(h.calls.selectorReads[0].signal, undefined);
  assert.equal(new Set(h.calls.selectorReads.slice(1).map(({ signal }) => signal)).size, 1);
  assert.equal(h.element('model').disabled, true);
  assert.equal(h.element('configuration').disabled, true);
  assert.equal(h.context.vehicle, null);
  year.resolve({ items: [{ year: 2020 }] });
  await opening;
  assert.deepEqual(h.context.names.map(name => h.element(name).value), ['2020', 'toyota', '', '']);
  assert.equal(h.element('model').disabled, false);
  assert.equal(h.element('configuration').disabled, true);
  assert.deepEqual(h.calls.selections, []);
});

test('history only previews stored descendants until the new parent is validated', async () => {
  const h = selectedCheckoutHarness({ selectorRead(path) {
    if (path.endsWith('/years')) return { items: [{ year: 2020 }] };
    return { items: [{ id: 'different', name: 'Different make' }] };
  } });
  h.context.location.search = '?year=2020&make=different';
  await h.context.restoreRoute();
  assert.deepEqual(h.calls.selectorReads.map(({ path }) => path), [
    '/v1/catalog/years', '/v1/catalog/years/2020/makes?region=US&stored_only=1',
    '/v1/catalog/years/2020/makes/different/models?region=US&stored_only=1',
  ]);
  assert.deepEqual(h.calls.selections, []);
});

test('saved hierarchy restores all exact vehicle choices and query over prior state', async () => {
  const h = loginRouteHarness(`?year=2020&make=toyota&model=rav4&configuration=${routeConfiguration}&region=US&q=pump`);
  seedPriorRoute(h);
  await h.context.restoreRoute();
  assert.deepEqual(h.context.names.map(name => h.element(name).value), ['2020', 'toyota', 'rav4', routeConfiguration]);
  assert.equal(h.element('search').value, 'pump');
  assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: '' }]);
});

const savedPickerRoute = '?year=2024&make=buick-truck&model=envision-awd';
const savedPickerPaths = [
  '/v1/catalog/years',
  '/v1/catalog/years/2024/makes?region=US&stored_only=1',
  '/v1/catalog/years/2024/makes/buick-truck/models?region=US&stored_only=1',
  '/v1/catalog/years/2024/makes/buick-truck/models/envision-awd/configurations?region=US&stored_only=1',
];
const savedPickerRows = [
  { items: [{ year: 2024 }], complete: true },
  { items: [{ id: 'buick-truck', name: 'Buick Truck' }], complete: true },
  { items: [{ id: 'envision-awd', name: 'Envision AWD' }], complete: true },
  { items: [{ id: routeConfiguration, region: 'US', engine: '2.0' }], complete: true },
];

test('startup starts each saved picker read once and restores the hierarchy in parent order', async () => {
  const year = deferredAuthOperation();
  const earlyCalls = [];
  const initialSelectors = startSavedSelectorReads(new URLSearchParams(savedPickerRoute), async (path, { signal } = {}) => {
    const index = earlyCalls.push({ path, signal }) - 1;
    return index === 0 ? year.promise : savedPickerRows[index];
  });
  assert.deepEqual(earlyCalls.map(({ path }) => path), savedPickerPaths);
  assert.equal(earlyCalls[0].signal, undefined);
  assert.equal(new Set(earlyCalls.slice(1).map(({ signal }) => signal)).size, 1);
  const h = loginRouteHarness(savedPickerRoute);
  h.context.rows.configuration = [];
  h.element('configuration').disabled = true;
  const loading = h.context.restoreRoute(null, { initialSelectors });
  await new Promise(setImmediate);
  assert.equal(h.element('configuration').disabled, true);
  assert.deepEqual(h.calls.selectorReads, []);
  year.resolve(savedPickerRows[0]);
  await loading;
  assert.deepEqual(h.calls.selectorReads, []);
  assert.deepEqual(h.context.names.map(name => h.element(name).value), ['2024', 'buick-truck', 'envision-awd', '']);
  assert.equal(h.element('configuration').disabled, false);
  assert.equal(h.context.rows.configuration[0].id, routeConfiguration);
  assert.equal(earlyCalls[1].signal.aborted, true);
});

const storedPickerConfiguration = {
  id: routeConfiguration, year: 2024, make: 'Buick Truck', model: 'Envision AWD',
  region: 'US', engine: '2.0', complete: true,
};
const fullPickerYears = { items: [{ year: 2024 }, { year: 2022 }, { year: 2026 }], complete: true };

function setupSlowSavedYears(route, configuration = storedPickerConfiguration, makes = savedPickerRows[1]) {
  const year = deferredAuthOperation();
  const response = { items: [configuration], complete: true };
  const initialSelectors = startSavedSelectorReads(new URLSearchParams(route), async path => {
    const index = savedPickerPaths.indexOf(path);
    if (index === 0) return year.promise;
    if (index === 1) return makes;
    return index === 3 ? response : savedPickerRows[index];
  });
  const h = loginRouteHarness(route);
  const opening = h.context.restoreRoute(null, { initialSelectors });
  return { ...h, opening, year, initialSelectors };
}

for (const hasMake of [false, true]) {
  test(`saved ${hasMake ? 'year and make' : 'year'} opens its stored choices while the full year list loads`, async () => {
    const route = hasMake ? '?year=2024&make=buick-truck' : '?year=2024';
    const h = setupSlowSavedYears(route);
    await new Promise(setImmediate);
    const expected = ['2024', hasMake ? 'buick-truck' : '', '', ''];
    assert.deepEqual(h.context.names.map(name => h.element(name).value), expected);
    assert.equal(h.element('year').disabled, false);
    assert.equal(h.element('make').disabled, false);
    assert.equal(h.element('model').disabled, !hasMake);
    assert.equal(h.element('configuration').disabled, true);
    assert.deepEqual(h.calls.selections, []);

    h.year.resolve(fullPickerYears);
    await h.opening;
    assert.deepEqual(h.context.names.map(name => h.element(name).value), expected);
    assert.deepEqual(h.element('year').children.slice(1).map(option => option.value), ['2026', '2024', '2022']);
    assert.deepEqual(h.calls.selectorReads, []);
  });
}

test('a saved model preview cannot establish the year when the requested make is missing', async () => {
  const makes = { items: [{ id: 'ford', name: 'Ford' }], complete: true };
  const h = setupSlowSavedYears('?year=2024&make=buick-truck', undefined, makes);
  const rejected = assert.rejects(h.opening, /Unavailable choice/);
  await new Promise(setImmediate);
  assert.equal(h.element('year').disabled, true);
  assert.equal(h.element('model').disabled, true);
  assert.deepEqual(h.calls.selections, []);

  h.year.resolve(fullPickerYears);
  await rejected;
  assert.equal(h.element('year').value, '2024');
  assert.equal(h.element('model').disabled, true);
});

for (const exact of [false, true]) {
  test(`a verified saved ${exact ? 'configuration' : 'model'} is usable before its full year list`, async () => {
    const route = exact ? `${savedPickerRoute}&configuration=${routeConfiguration}&region=US` : savedPickerRoute;
    const h = setupSlowSavedYears(route);
    await new Promise(setImmediate);
    const expected = ['2024', 'buick-truck', 'envision-awd', exact ? routeConfiguration : ''];
    assert.deepEqual(h.context.names.map(name => h.element(name).value), expected);
    assert.equal(h.element('configuration').disabled, false);
    assert.equal(h.element('year').children.length, 2);
    assert.deepEqual(h.calls.selections, exact ? [{ configuration: routeConfiguration, region: 'US', article: '' }] : []);

    h.year.resolve(fullPickerYears);
    await h.opening;
    assert.deepEqual(h.context.names.map(name => h.element(name).value), expected);
    assert.deepEqual(h.element('year').children.slice(1).map(option => option.value), ['2026', '2024', '2022']);
    assert.deepEqual(h.calls.selectorReads, []);
  });
}

test('an inconsistent saved configuration cannot establish the year early', async () => {
  const route = `${savedPickerRoute}&configuration=${routeConfiguration}&region=US`;
  const h = setupSlowSavedYears(route, { ...storedPickerConfiguration, region: 'CA' });
  const rejected = assert.rejects(h.opening, /unavailable in the selected region/);
  await new Promise(setImmediate);
  assert.equal(h.element('configuration').disabled, true);
  assert.deepEqual(h.calls.selections, []);
  h.year.resolve(fullPickerYears);
  await rejected;
  assert.deepEqual(h.calls.selections, []);
});

test('a late year list cannot update a superseded saved picker', async () => {
  const h = setupSlowSavedYears(savedPickerRoute);
  await new Promise(setImmediate);
  assert.equal(h.element('configuration').disabled, false);
  h.context.invalidate();
  h.context.populate('year', [{ year: 2001 }], '2001');
  h.year.resolve(null);
  await h.opening;
  assert.deepEqual(h.element('year').children.slice(1).map(option => option.value), ['2001']);
  assert.equal(h.element('year').value, '2001');
  assert.deepEqual(h.calls.selectorReads, []);
});

test('the saved year list finishes after choosing an engine', async () => {
  const h = setupSlowSavedYears(savedPickerRoute);
  await new Promise(setImmediate);
  assert.equal(h.element('configuration').disabled, false);
  h.context.invalidate();
  h.element('configuration').value = routeConfiguration;

  h.year.resolve(fullPickerYears);
  await h.opening;
  assert.deepEqual(h.element('year').children.slice(1).map(option => option.value), ['2026', '2024', '2022']);
  assert.deepEqual(h.context.names.map(name => h.element(name).value), ['2024', 'buick-truck', 'envision-awd', routeConfiguration]);
  assert.deepEqual(h.calls.selectorReads, []);
});

test('the pending saved year list owns the dropdown refresh until its rows arrive', async () => {
  const h = setupSlowSavedYears(savedPickerRoute);
  const picker = { path: '/v1/catalog/years', incomplete: true };
  h.context.pickerStates.set('year', picker);
  await new Promise(setImmediate);
  assert.equal(h.element('year').disabled, false);
  assert.equal(picker.loading.current(), true);
  await h.context.refreshPicker('year');
  assert.deepEqual(h.calls.selectorReads, []);
  h.year.resolve(fullPickerYears);
  await h.opening;
  assert.equal(picker.loading, null);
  assert.equal(picker.incomplete, false);
});

test('early saved selectors skip independent or session-dependent routes', () => {
  for (const search of [
    '', '?year=upcoming&make=buick-truck', '?year=1700',
    ...['sample=1', 'demo=1', 'view=library', `order=${routeOrder}`, `configuration=${routeConfiguration}&q=brakes`,
      `configuration=${routeConfiguration}&region=US&article=${routeArticle}`].map(suffix => `${savedPickerRoute}&${suffix}`),
  ]) {
    assert.equal(startSavedSelectorReads(new URLSearchParams(search), async () => assert.fail(search)), null, search);
  }
});

test('early reads stop at the first unresolved selector and keep incomplete year rows', async () => {
  const calls = [];
  const partial = { items: [{ year: 2023 }], complete: false, hydrating: true };
  const initial = startSavedSelectorReads(new URLSearchParams('?year=2024&model=envision-awd'), async path => {
    calls.push(path);
    return partial;
  });
  assert.deepEqual(calls, savedPickerPaths.slice(0, 2));
  assert.equal(await initial.reads.year, partial);
  initial.abort();
});

test('the first incomplete year read can restore the saved choice without a second request', async () => {
  const partial = { ...savedPickerRows[0], complete: false, hydrating: true };
  const initialSelectors = startSavedSelectorReads(new URLSearchParams('?year=2024'), async path => {
    if (path === '/v1/catalog/years') return partial;
    assert.equal(path, savedPickerPaths[1]);
    return savedPickerRows[1];
  });
  const h = selectorOptionsHarness(() => assert.fail('the saved year is already available'));
  h.context.selectorPath = () => '/v1/catalog/years';
  await h.load('2024', undefined, initialSelectors.reads.year, 'year');
  assert.deepEqual(h.requests, []);
  assert.deepEqual(h.displayed, [partial.items]);
  assert.equal(h.$('year').value, '2024');
  initialSelectors.abort();
});

test('other stored years are visible while waiting for a missing saved year', async () => {
  const partial = { items: [{ year: 2023 }], complete: false, hydrating: true };
  const complete = { items: [...partial.items, { year: 2024 }], complete: true };
  const pending = deferredAuthOperation();
  const h = selectorOptionsHarness(() => pending.promise);
  h.context.selectorPath = () => '/v1/catalog/years';
  const opening = h.load('2024', undefined, Promise.resolve(partial), 'year');
  await new Promise(setImmediate);
  assert.deepEqual(h.displayed, [partial.items]);
  assert.equal(h.$('year').disabled, false);
  assert.equal(h.$('year').value, '');
  assert.deepEqual(h.requests, ['/v1/catalog/years']);
  pending.resolve(complete);
  await opening;
  assert.deepEqual(h.displayed, [partial.items, complete.items]);
  assert.equal(h.$('year').value, '2024');
});

test('superseding a saved picker restore aborts early descendant requests and leaves stale choices hidden', async () => {
  const response = deferredAuthOperation();
  let signal;
  const initialSelectors = startSavedSelectorReads(new URLSearchParams(savedPickerRoute), async (_path, options) => {
    if (options?.signal) signal = options.signal;
    return response.promise;
  });
  const h = loginRouteHarness(savedPickerRoute);
  const loading = h.context.restoreRoute(null, { initialSelectors });
  h.context.invalidate();
  assert.equal(signal.aborted, true);
  response.resolve(savedPickerRows[0]);
  await loading;
  assert.equal(h.element('year').disabled, true);
  assert.equal(h.element('configuration').disabled, true);
  assert.deepEqual(h.calls.selectorReads, []);
});

test('a changed startup route discards early selector rows and reads only its own hierarchy', async () => {
  let signal;
  const initialSelectors = startSavedSelectorReads(new URLSearchParams(savedPickerRoute), async (_path, options) => {
    if (options?.signal) signal = options.signal;
    return null;
  });
  const h = loginRouteHarness('?year=2025', { selectorRead(path) {
    if (path.endsWith('/years')) return { items: [{ year: 2025 }] };
    return { items: [{ id: 'toyota', name: 'Toyota' }] };
  } });
  await h.context.restoreRoute(null, { initialSelectors });
  assert.equal(signal.aborted, true);
  assert.deepEqual(h.calls.selectorReads.map(({ path }) => path), [
    '/v1/catalog/years', '/v1/catalog/years/2025/makes?region=US&stored_only=1',
  ]);
  assert.deepEqual(h.context.names.map(name => h.element(name).value), ['2025', '', '', '']);
});

test('browser Back revalidates a purchased index independently of the public vehicle picker', async () => {
  for (const scenario of ['current', 'retry', 'account', 'during sign-in', 'marker', 'local', 'deep link']) {
    const h = loginRouteHarness(selectedCheckoutRoute + '&category=brakes', { selectorRead: () => ({ items: [] }) });
    const { context, calls } = h;
    context.location = new URL(context.location.search, 'https://cars.example/workshop');
    context.session.state = { mode: 'firebase', authenticated: true, csrf: 'fixture-current' };
    context.articleIndexHistorySession = { marker: 'tab', csrf: 'fixture-current', positions: new Map() };
    context.history.state = { workshopArticleIndex: {
      marker: scenario === 'marker' ? 'expired' : 'tab', indexURL: context.location.href, articleID: routeArticle,
    } };
    runInNewContext(appSection('function rememberIndexArticleReadiness(', '$("reader-sections")?.addEventListener'), context);
    if (scenario === 'account') context.session.state.csrf = 'replacement';
    if (scenario === 'local') context.session.state.mode = 'local';
    if (scenario === 'during sign-in')
      context.sessionRequest = Promise.resolve().then(() => { context.session.state.csrf = 'replacement'; });
    let retry;
    const operation = context.operation;
    context.operation = (work, action) => {
      retry = action;
      return operation(work);
    };
    const restore = scenario === 'deep link' ? context.restoreRoute() : context.restoreHistoryEntry();
    if (scenario !== 'current' && scenario !== 'retry') {
      await assert.rejects(restore, /Unavailable choice/, scenario);
      assert.equal(calls.selectorReads.length, 4, scenario);
      assert.equal(calls.selections.length, 0);
      continue;
    }
    await restore;
    if (scenario === 'retry') await retry();
    assert.equal(calls.selections.length, scenario === 'retry' ? 2 : 1);
    for (const [i, options] of calls.selectionOptions.entries()) {
      assert.equal(options.focusArticle, routeArticle);
      assert.equal(options.indexAnchor, routeArticle);
      assert.equal(options.quoteMode, 'if-needed');
      assert.deepEqual(calls.selections[i], { configuration: routeConfiguration, region: 'US', article: '' });
    }
    assert.equal(context.articleCategory, 'brakes');
    assert.equal(calls.selectorReads.length, 0);
    context.session.state.csrf = 'replacement';
    await assert.rejects(retry(), /Unavailable choice/);
  }
});

test('a complete saved vehicle overlaps public reads but validates parents before opening the exact scope', async () => {
  const year = deferredAuthOperation();
  const h = loginRouteHarness(selectedCheckoutRoute, { selectorRead(path) {
    if (path.endsWith('/years')) return year.promise;
    if (path.includes('/configurations?')) return { items: [{ id: routeConfiguration, region: 'US', engine: '2.0' }] };
    if (path.includes('/models?')) return { items: [{ id: 'rav4', name: 'RAV4' }] };
    return { items: [{ id: 'toyota', name: 'Toyota' }] };
  } });
  const restored = h.context.restoreRoute();
  assert.deepEqual(h.calls.selectorReads.map(({ path }) => path), [
    '/v1/catalog/years', '/v1/catalog/years/2020/makes?region=US&stored_only=1',
    '/v1/catalog/years/2020/makes/toyota/models?region=US&stored_only=1',
    '/v1/catalog/years/2020/makes/toyota/models/rav4/configurations?region=US&stored_only=1',
  ]);
  assert.equal(h.calls.selectorReads[0].signal, undefined);
  assert.equal(new Set(h.calls.selectorReads.slice(1).map(({ signal }) => signal)).size, 1);
  await new Promise(setImmediate);
  assert.deepEqual(h.calls.selections, []);
  assert.equal(h.element('configuration').disabled, true);
  year.resolve({ items: [{ year: 2020 }] });
  await restored;
  assert.deepEqual(h.calls.selections, [{ configuration: routeConfiguration, region: 'US', article: '' }]);
});

test('a saved hierarchy uses the first account page only after confirming the same selection and session', async () => {
  for (const scenario of ['exact', 'other vehicle', 'other region', 'account changed', 'signed out', 'superseded']) {
    const years = deferredAuthOperation();
    const h = loginRouteHarness(selectedCheckoutRoute, { selectorRead(path) {
      if (path.endsWith('/years')) return years.promise;
    } });
    runInNewContext(appSection('function indexResponsePage(', 'async function loadArticles('), h.context);
    const configuration = { id: routeConfiguration, region: 'US' };
    if (scenario === 'other vehicle') configuration.id = previousConfiguration;
    if (scenario === 'other region') configuration.region = 'CA';
    const index = { version: 'v1', configuration, items: [{ id: routeArticle }] };
    Object.assign(h.context.session.state, { authenticated: true, csrf: 'first' });
    const loading = h.context.restoreRoute(null, { initialAccountCheck: Promise.resolve(index) });
    await new Promise(setImmediate);
    assert.deepEqual(h.calls.selections, []);
    if (scenario === 'account changed') h.context.session.state.csrf = 'second';
    if (scenario === 'signed out') h.context.session.state.authenticated = false;
    if (scenario === 'superseded') h.context.invalidate();
    years.resolve({ items: [{ year: 2020 }] });
    await loading;
    assert.equal(h.calls.selections.length, scenario === 'superseded' ? 0 : 1);
    const options = h.calls.selectionOptions[0];
    assert.equal(options?.firstIndex?.value, scenario === 'exact' ? index : undefined, scenario);
    assert.equal(options?.quoteMode, scenario === 'exact' ? 'if-needed' : undefined, scenario);
  }
});

test('a saved selector never opens a different region or falls through a missing parent', async () => {
  const wrongRegion = loginRouteHarness(selectedCheckoutRoute.replace('region=US', 'region=CA'));
  const notices = [];
  wrongRegion.context.status = (message, options) => notices.push({ message, options });
  await wrongRegion.context.restoreRoute();
  assert.match(notices.at(-1)?.message, /unavailable in the selected region.*Choose an available U\.S\. engine or trim/);
  assert.equal(notices.at(-1)?.options.error, true);
  assert.equal(notices.at(-1)?.options.retry, undefined);
  assert.equal(wrongRegion.element('configuration').value, '');
  assert.equal(wrongRegion.element('configuration').disabled, false);
  assert.ok(wrongRegion.element('configuration').options.some(option => option.value === routeConfiguration));
  assert.deepEqual(wrongRegion.calls.selections, []);
  assert.equal(wrongRegion.context.vehicle, null);

  const missingParent = loginRouteHarness(selectedCheckoutRoute, { selectorRead(path) {
    if (path.endsWith('/years')) return { items: [] };
    throw new Error('A prefetched descendant can fail independently');
  } });
  await assert.rejects(missingParent.context.restoreRoute(), /Unavailable choice/);
  assert.deepEqual(missingParent.calls.selections, []);
  assert.equal(missingParent.element('configuration').disabled, true);
});

test('My vehicles activation clears the previous vehicle search and selector options in its saved URL', async () => {
  const h = loginRouteHarness('?view=library');
  const location = { pathname: '/workshop/', search: '?view=library&q=old+vehicle+only' };
  seedPriorRoute(h);
  const makeElement = (tag, text) => ({
    tag, textContent: text, children: [], dataset: {}, events: {},
    append(...nodes) { this.children.push(...nodes); },
    addEventListener(name, callback) { this.events[name] = callback; },
  });
  const list = makeElement('ul');
  list.replaceChildren = () => { list.children = []; };
  const get = h.context.$;
  get('library-more').removeAttribute = () => {};
  h.context.$ = id => id === 'library-items' ? list : get(id);
  Object.assign(h.context, {
    location, URLSearchParams, validLibrary, element: makeElement,
    history: {
      pushState(_state, _title, url) { location.search = new URL(url, 'https://workshop.example').search; },
      replaceState(state) { this.state = state; },
    },
    currentOrder: '', libraryPageRequest: null, libraryCursor: null, clearReader() {},
    session: { state: { authenticated: true } },
    async requestJSON(path, options) {
      assert.equal(path, '/v1/workshop/library?limit=20');
      assert.equal(options.headers.Prefer, 'workshop-library-catalog-empty');
      return { version: 'v1', next_cursor: null, items: [{
        configuration_id: routeConfiguration, region: 'US', library_item_id: routeOrder,
        label: 'Purchased vehicle', access_state: 'viewable', granted_at: '2026-11-16T00:00:00Z',
      }, {
        configuration_id: '44444444-4444-4444-8444-444444444444', region: 'CA',
        library_item_id: '55555555-5555-4555-8555-555555555555', label: 'Other purchased vehicle',
        access_state: 'paid', granted_at: '2026-11-16T00:00:00Z', catalog_available: false,
      }, {
        configuration_id: '66666666-6666-4666-8666-666666666666', region: 'US',
        library_item_id: '77777777-7777-4777-8777-777777777777', label: 'Revoked vehicle',
        access_state: 'revoked', granted_at: null,
      }, {
        configuration_id: '99999999-9999-4999-8999-999999999999', region: 'US',
        library_item_id: '88888888-8888-4888-8888-888888888888', label: 'Empty catalog vehicle',
        access_state: 'paid', granted_at: '2026-11-16T00:00:00Z', catalog_empty: true,
      }] };
    },
  });
  runInNewContext(appSection('function updateURL(', 'function rememberOrderRoute(') +
    appSection('function clearLibrary(', 'function resetReaderContent(') +
    appSection('async function library(', 'function clearReader('), h.context);
  await h.context.library({ signal: new AbortController().signal, current: () => true });
  assert.equal(list.children[0].children[1].textContent, 'Articles available');
  assert.equal(list.children[1].children[0].textContent, 'Other purchased vehicle / CA');
  assert.equal(list.children[1].children[1].textContent, 'Owned. Service information is currently unavailable.');
  assert.equal(list.children[1].children.length, 2);
  assert.equal(list.children[2].children[1].textContent, 'Access revoked. Contact support.');
  assert.equal(list.children[2].children.length, 2);
  assert.equal(list.children[3].children[1].textContent, 'Owned. No articles are currently available for this vehicle.');
  assert.equal(list.children[3].children[2].textContent, 'Check article availability');
  list.children[0].children[2].events.click();
  assert.equal(h.element('search').value, '');
  const route = new URLSearchParams(location.search);
  assert.equal(route.get('configuration'), routeConfiguration);
  assert.equal(route.get('region'), 'US');
  for (const name of ['year', 'make', 'model', 'q', 'view']) assert.equal(route.has(name), false);
  for (const name of h.context.names) {
    assert.equal(h.context.rows[name].length, 0);
    assert.equal(h.element(name).disabled, true);
  }
  list.children[3].children[2].events.click();
  assert.deepEqual(h.calls.selections, [
    { configuration: routeConfiguration, region: 'US', article: '' },
    { configuration: '99999999-9999-4999-8999-999999999999', region: 'US', article: '' },
  ]);
});

for (const outcome of ['canceled', 'failed']) {
  test(`login route stays put after ${outcome} sign-in without checkout replay`, async () => {
    const h = loginRouteHarness('?view=library', { authenticate: false });
    await h.context.signIn();
    assert.equal(h.calls.signIns, 1);
    assert.equal(h.calls.routes, 0);
    assert.equal(h.calls.invalidations, 0);
    assert.equal(h.calls.libraries, 0);
    assert.deepEqual(h.calls.selections, []);
    assert.deepEqual(h.calls.orders, []);
    assert.deepEqual(h.calls.options, []);
    assert.equal(h.calls.checkouts, 0);
    assert.equal(h.context.signingIn, false);
  });
}

test('login route preserves a rejected sign-in and resets its guard without restoring', async () => {
  const error = new Error('Sign-in transport unavailable');
  const h = loginRouteHarness('?view=library', { signInError: error });
  await assert.rejects(h.context.signIn(), received => received === error);
  assert.equal(h.calls.signIns, 1);
  assert.equal(h.calls.routes, 0);
  assert.equal(h.calls.invalidations, 0);
  assert.equal(h.calls.libraries, 0);
  assert.equal(h.calls.checkouts, 0);
  assert.equal(h.context.signingIn, false);
});

test('login route shares the existing sign-in guard rather than starting another popup', async () => {
  let finish;
  const login = new Promise(resolve => { finish = resolve; });
  const h = loginRouteHarness('?view=library', { login: () => login });
  const first = h.context.signIn();
  assert.ok(h.context.signingIn);
  await h.context.signIn();
  assert.equal(h.calls.signIns, 1);
  assert.equal(h.calls.checkoutClears, 1);
  assert.equal(h.calls.routes, 0);
  finish();
  await first;
  assert.equal(h.calls.libraries, 1);
  assert.equal(h.calls.routes, 1);
  assert.equal(h.calls.checkouts, 0);
  assert.equal(h.context.signingIn, false);
});

test('login route awaits restoration completion before signIn resolves', async () => {
  let finish;
  const library = new Promise(resolve => { finish = resolve; });
  const h = loginRouteHarness('?view=library', { library: () => library });
  let completed = false;
  const pending = h.context.signIn().then(() => { completed = true; });
  await new Promise(setImmediate);
  assert.equal(h.calls.libraries, 1);
  assert.equal(completed, false);
  finish();
  await pending;
  assert.equal(completed, true);
  assert.equal(h.calls.checkouts, 0);
});

test('navigation invalidation clears prior order status', () => {
  const button = { hidden: false };
  const context = {
    currentOrder: '11111111-1111-4111-8111-111111111111',
    navigation: { clear() {} },
    clearProtected() {},
    $: id => { assert.equal(id, 'check-order'); return button; },
  };
  runInNewContext(appSection('function invalidate(', 'async function operation('), context);
  context.invalidate();
  assert.equal(button.hidden, true);
  assert.equal(context.currentOrder, '');
});

function orderStatusHarness(response, { selectionError = null } = {}) {
  const nodes = {
    'check-order': { hidden: true },
    'purchase-message': { textContent: '' },
  };
  let checkoutClears = 0;
  let selectionCalls = 0;
  const statuses = [];
  const context = {
    document: {},
    currentOrder: '', paidOrder: '', unconfirmedOrder: null, vehicle: null, quote: null, merchant: null, access: 'missing',
    URLSearchParams, location: { pathname: '/workshop/', search: `?order=${orderID}` },
    history: { replaceState() { assert.fail('the known order route should not need rewriting'); } },
    $: id => nodes[id],
    validScope, scope: () => ({ configuration_id: context.vehicle?.id, region: context.vehicle?.region }),
    validQuote: () => false, purchaseConfiguration: () => false,
    navigation: { clear() {} }, clearProtected() {}, clearOrderRoute() {},
    status(message) { statuses.push(message); }, renderPurchase() {}, show() {}, async selectVehicle() {
      const error = Array.isArray(selectionError) ? selectionError[selectionCalls] : selectionError;
      selectionCalls++;
      if (error) throw error;
    },
    checkout: { clear() { checkoutClears++; } },
    async pollOrder(id, { onUpdate }) {
      assert.equal(id, orderID);
      if (response instanceof Error) throw response;
      onUpdate(response);
      return response;
    },
  };
  runInNewContext(
    appSection('function invalidate(', 'async function operation(') +
    appSection('function rememberOrderRoute(', 'function clearOrderRoute(') +
    appSection('async function checkOrder(', 'async function purchase()'),
    context,
  );
  return {
    context, button: nodes['check-order'], statuses,
    checkoutClears: () => checkoutClears,
    check: () => context.checkOrder({ current: () => true, signal: {} }, orderID),
  };
}

for (const state of ['paid', 'expired', 'canceled', 'revoked']) {
  test(`order status clears terminal action after ${state}`, async () => {
    const response = {
      version: 'v1', order_id: orderID, ...scope, state,
      retry_disposition: ['expired', 'canceled'].includes(state) ? 'new_key' : 'do_not_repay',
      timedOut: false,
    };
    const h = orderStatusHarness(response);
    await h.check();
    assert.equal(h.context.currentOrder, '');
    assert.equal(h.button.hidden, true);
    assert.equal(h.checkoutClears(), ['expired', 'canceled'].includes(state) ? 1 : 0);
  });
}

test('order status clears missing action on current 404', async () => {
  const error = Object.assign(new Error('Order not found'), { status: 404 });
  const h = orderStatusHarness(error);
  await assert.rejects(h.check(), received => received === error);
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.button.hidden, true);
  assert.equal(h.checkoutClears(), 1);
});

test('paid article 404 keeps the settled order and offers status recheck, not purchase retry', async () => {
  const error = Object.assign(new Error('Article index not found'), { status: 404 });
  const h = orderStatusHarness({
    version: 'v1', order_id: orderID, ...scope, state: 'paid',
    retry_disposition: 'do_not_repay', timedOut: false,
  }, { selectionError: error });
  await h.check();
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.button.hidden, false);
  assert.equal(h.checkoutClears(), 0);
  assert.equal(h.context.access, 'pending');
  assert.match(h.statuses.at(-1), /do not pay again/);
});

test('paid access missing keeps status action without inviting repayment', async () => {
  const error = Object.assign(new Error('Access not ready'), {
    status: 403, code: 'ENTITLEMENT_REQUIRED',
  });
  const h = orderStatusHarness({
    version: 'v1', order_id: orderID, ...scope, state: 'paid',
    retry_disposition: 'do_not_repay', timedOut: false,
  }, { selectionError: [error, null] });
  await h.check();
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.button.hidden, false);
  assert.equal(h.context.access, 'pending');
  assert.equal(h.checkoutClears(), 0);
  assert.match(h.statuses.at(-1), /Payment received.*do not pay again/);
  await h.check();
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.button.hidden, true);
});

function paidPurchaseLifecycleHarness(selectionErrors, { realArticleIndex = false, afterPartial = null, articleReadResponses = null, articleOpenError = null, orderResponses = null } = {}) {
  const navigation = new NavigationGeneration();
  const searchNavigation = new NavigationGeneration();
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) {
      const attributes = new Map();
      const listeners = new Map();
      nodes.set(id, {
        hidden: false, disabled: false, checked: id === 'agreement', value: '',
        textContent: '', dataset: {}, children: [],
        get options() { return this.children; },
        querySelectorAll(selector) { assert.equal(selector, 'img'); return []; },
        replaceChildren(...children) { this.children = children; this.value = ''; },
        append(...children) { this.children.push(...children); },
        setAttribute(name, value) { attributes.set(name, value); },
        getAttribute(name) { return attributes.get(name) ?? null; },
        removeAttribute(name) { attributes.delete(name); },
        addEventListener(type, listener) { listeners.set(type, listener); },
        click() { return listeners.get('click')({ currentTarget: this }); },
        focus() { context.document.activeElement = this; },
      });
    }
    return nodes.get(id);
  };
  const location = {
    pathname: '/workshop/',
    search: `?configuration=${scope.configuration_id}&region=${scope.region}`,
    assign() { throw new Error('Unexpected hosted checkout'); },
  };
  const history = {
    replaceState(_state, _unused, url) { location.search = new URL(url, 'https://workshop.example').search; },
    pushState(_state, _unused, url) { location.search = new URL(url, 'https://workshop.example').search; },
  };
  const statuses = [];
  let checkoutStarts = 0, orderReads = 0, selections = 0;
  const nextOrder = (id) => {
    assert.equal(id, orderID);
    orderReads++;
    const paid = { version: 'v1', ...scope, order_id: orderID, state: 'paid', retry_disposition: 'do_not_repay' };
    const response = orderResponses ? orderResponses.shift() : paid;
    if (response instanceof Error) throw response;
    return response;
  };
  const context = {
    $, location, history, URLSearchParams, URL, uuid, validScope, validQuote,
    purchaseConfiguration, configurationLabel, navigation, searchNavigation, rows: {},
    Option: function(text, value) { return { text, value }; },
    document: { title: '', body: { dataset: {} }, visibilityState: 'visible', createTextNode: text => ({ textContent: text }) },
    element: (tag, text) => ({ tag, textContent: text }),
    names: ['year', 'make', 'model', 'configuration'],
    vehicle: { id: scope.configuration_id, region: scope.region }, quote,
    merchant: merchantFixture(), merchantRequest: null, access: 'missing', currentOrder: '', paidOrder: null, unconfirmedOrder: null,
    articles: [], demoIndexedCount: null, indexCatalogEmpty: false, searchItems: null, searchQuery: '', searchPending: false,
    searchComplete: false, searchError: false, searchTimer: null,
    clearTimeout() {},
    sessionEstablished: true, sessionRequest: null, signingIn: false,
    session: { state: { authenticated: true, ready: true, csrf: 'test-csrf' },
      async bootstrap() {}, clear() {
        context.session.state.authenticated = false;
        context.session.state.ready = false;
        context.renderPurchase();
      } },
    scope: () => ({ configuration_id: context.vehicle?.id, region: context.vehicle?.region }),
    checkout: { read: () => null, async start() {
      checkoutStarts++;
      return { version: 'v1', ...scope, order_id: orderID, state: 'processing' };
    }, clear() {} },
    readOrder: (id, { signal }) => readOrder(id, { signal, request: async () => nextOrder(id) }),
    async pollOrder(id, { onUpdate }) {
      const response = nextOrder(id);
      onUpdate(response);
      return response;
    },
    async selectVehicle() {
      const error = selectionErrors[selections++];
      if (error) throw error;
      context.access = 'owned';
    },
    clearProtected() { context.access = 'unknown'; },
    show() {},
    status(message, options = {}) { statuses.push({ message, options }); },
    stage() {}, articlePath: () => `/v1/catalog/vehicles/${scope.configuration_id}/articles`,
    filterArticles, prioritizeReadableTitle,
    renderArticleLinks(items) { $('articles').replaceChildren(...items.map(item => ({ id: item.id }))); },
    async loadArticle() { if (articleOpenError) throw articleOpenError; },
    readCollection: (read, options) => readCollection(read, {
      ...options, wait: async () => { if (afterPartial) await afterPartial(context); },
    }),
    async requestJSON(path) {
      if (!realArticleIndex) return merchantFixture();
      if (path.startsWith('/v1/workshop/quote')) return quote;
      if (path.includes('/articles')) {
        if (articleReadResponses) {
          const response = articleReadResponses.shift();
          if (response instanceof Error) throw response;
          return response;
        }
        if (!context.articles.length) return { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false };
        throw selectionErrors[0];
      }
      return merchantFixture();
    },
  };
  installArticleRequestPath(context);
  runInNewContext(
    (realArticleIndex ? appSection('function show(', 'function clearProtected()') : '') +
    (realArticleIndex ? appSection('function clearProtected()', 'function invalidate()') : '') +
    appSection('function invalidate(', 'function updateURL(') +
    appSection('function updateURL(', 'function selectorPath(') +
    appSection('function renderPurchase(', 'async function selectVehicle(') +
    (realArticleIndex ? appSection('async function selectVehicle(', 'function renderArticleLinks(') : '') +
    (realArticleIndex ? appSection('function renderArticles(', 'const assetID =') : '') +
    (articleOpenError ? appSection('function openArticle(', 'function recentMediaURLs(') : '') +
    appSection('async function checkOrder(', 'async function signIn()') +
    appSection('$("check-order").addEventListener', '$("search").addEventListener("input"') +
    appSection('async function bootstrap(', 'for (const [index, name] of names.entries())') +
    appSection('let lifecycleCheck = null;', 'window.addEventListener("pageshow"'),
    context,
  );
  return { context, $, location, statuses,
    checkoutStarts: () => checkoutStarts, orderReads: () => orderReads };
}

test('loopback TEST notices allow Buy and a deliberate retry after cancellation', async () => {
  const canceled = {
    version: 'v1', order_id: orderID, ...scope, state: 'canceled',
    retry_disposition: 'new_key',
  };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [canceled, canceled] });
  h.location.origin = 'http://localhost:3013';
  h.$('test-banner').hidden = false;
  h.context.testStripeMode = true;
  const start = h.context.checkout.start;
  h.context.checkout.start = (selection, csrf, options) => {
    assert.equal(options.mode, 'stripe_test');
    return start(selection, csrf, options);
  };
  for (const key of ['terms_url', 'privacy_url', 'refund_url', 'contact_url'])
    h.context.merchant[key] = `${h.location.origin}/workshop/test-notices/${key.slice(0, -4)}`;

  h.context.renderPurchase();
  assert.equal(h.$('purchase-action').disabled, false);
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.orderReads(), 1);
  assert.equal(h.$('purchase-action').disabled, false);
  assert.match(h.statuses.at(-1).message, /Choose Buy again/);
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 2);
  assert.equal(h.orderReads(), 2);
});

test('purchase consent is reserved for an actionable quote and still requires agreement', async () => {
  const h = paidPurchaseLifecycleHarness([]);
  h.context.session.state.authenticated = false;
  h.context.renderPurchase();
  assert.equal(h.$('purchase-action').textContent, 'Sign in with Google');
  assert.equal(h.$('purchase-consent').hidden, true);
  assert.equal(h.$('agreement').disabled, true);
  assert.equal(h.$('purchase-terms').hidden, false);

  h.context.session.state.authenticated = true;
  h.context.renderPurchase();
  assert.equal(h.$('purchase-action').disabled, false);
  assert.equal(h.$('purchase-consent').hidden, false);
  assert.equal(h.$('agreement').disabled, false);
  h.$('agreement').checked = false;
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 0);
  assert.equal(h.context.document.activeElement, h.$('agreement'));
  assert.equal(h.$('agreement').getAttribute('aria-invalid'), 'true');
  assert.match(h.$('agreement-error').textContent, /Agree to the purchase terms/);

  const held = deferredAuthOperation();
  const start = h.context.checkout.start;
  h.context.checkout.start = async (...args) => {
    await held.promise;
    return start(...args);
  };
  h.$('agreement').checked = true;
  const submitting = h.context.purchase();
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-consent').hidden, true);
  assert.equal(h.$('agreement').disabled, true);
  assert.equal(h.$('agreement').getAttribute('aria-invalid'), null);
  held.resolve();
  await submitting;
  assert.equal(h.checkoutStarts(), 1);
});

test('paid catalog withdrawal through purchase never invites repayment or a no-op purchase retry', async () => {
  const withdrawn = Object.assign(new Error('Catalog withdrawn'), { status: 410, code: 'CATALOG_WITHDRAWN' });
  const h = paidPurchaseLifecycleHarness([withdrawn]);
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.context.access, 'pending');
  assert.match(h.$('purchase-message').textContent, /Payment received.*do not pay again/);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-consent').hidden, true);
  assert.equal(h.$('agreement').disabled, true);
  assert.equal(h.$('purchase-terms').hidden, false);
  assert.equal(h.$('policy-links').children.filter(node => node.tag === 'a').length, 4);
  assert.equal(h.$('tax-notice').textContent, h.context.merchant.tax_notice);
  assert.match(h.statuses.at(-1).message, /do not pay again/);
  assert.equal(h.statuses.at(-1).options.retry, undefined);
});

test('paid return preserves confirmed payment while the entitled index is still opening', async () => {
  const index = deferredAuthOperation();
  const h = paidPurchaseLifecycleHarness([], { realArticleIndex: true, articleReadResponses: [index.promise] });
  h.location.search = `?order=${orderID}`;
  const opening = h.context.restoreRoute();
  await new Promise(setImmediate);
  assert.equal(h.context.access, 'unknown', 'payment confirmation does not grant article access');
  assert.equal(h.$('purchase-action').textContent, 'Payment received');
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-price').hidden, true);
  assert.match(h.$('purchase-message').textContent, /Payment received.*do not pay again/);
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.equal(h.$('articles').children.length, 0);

  index.resolve({ items: [{ id: routeArticle, title: 'Private article' }], complete: true, hydrating: false });
  await opening;
  assert.equal(h.context.access, 'owned');
  assert.equal(h.$('purchase-action').textContent, 'Open articles');
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
  assert.equal(h.checkoutStarts(), 0);
});

test('paid partial article index is cleared when a later poll withdraws the catalog', async () => {
  const withdrawn = Object.assign(new Error('Catalog withdrawn'), { status: 410, code: 'CATALOG_WITHDRAWN' });
  const h = paidPurchaseLifecycleHarness([withdrawn], { realArticleIndex: true });
  await h.context.purchase();
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.context.access, 'pending');
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.context.articles.length, 0);
  assert.equal(h.$('articles').children.length, 0);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
});

test('search during a partial paid index keeps its order resume route after withdrawal', async () => {
  const withdrawn = Object.assign(new Error('Catalog withdrawn'), { status: 410, code: 'CATALOG_WITHDRAWN' });
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([withdrawn], {
    realArticleIndex: true,
    articleReadResponses: [
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
      withdrawn, required,
    ],
    afterPartial(context) {
      context.$('search').value = 'pump';
      context.updateURL({ replace: true });
    },
  });
  await h.context.purchase();
  assert.equal(h.context.access, 'pending');
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.equal(h.$('articles').children.length, 0);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
  await h.context.recheck();
  assert.equal(h.orderReads(), 2);
  assert.equal(h.context.access, 'pending');
  assert.equal(h.context.currentOrder, orderID);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
});

test('a useful partial paid index can save and restore the exact reader before hydration finishes', async () => {
  let partialReads = 0;
  const restored = [];
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true,
    articleReadResponses: [
      { items: [], hydrating: true, complete: false },
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
    ],
    async afterPartial(context) {
      const params = new URLSearchParams(h.location.search);
      if (++partialReads === 1) {
        assert.equal(params.get('order'), orderID);
        return;
      }
      assert.equal(params.has('order'), false);
      assert.equal(params.get('configuration'), scope.configuration_id);
      assert.equal(params.get('region'), scope.region);
      assert.equal(context.paidOrder?.id, orderID);
      context.updateURL({ article: routeArticle });
      assert.equal(new URLSearchParams(h.location.search).has('order'), false);
      await context.restoreRoute();
    },
  });
  h.location.search = `?order=${orderID}`;
  h.context.session.state.mode = 'firebase';
  h.context.loadArticle = async (id, _g, options) => {
    restored.push({ id, configuration: h.context.vehicle.id, region: h.context.vehicle.region, savedLink: options.savedLink });
    return true;
  };
  await h.context.restoreRoute();
  assert.equal(partialReads, 2);
  assert.equal(h.orderReads(), 1);
  assert.equal(h.checkoutStarts(), 0);
  assert.deepEqual(restored, [{ id: routeArticle, configuration: scope.configuration_id, region: scope.region, savedLink: true }]);
});

test('opening a partial paid article cannot turn its entitlement error into Buy', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true,
    articleReadResponses: [
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
    ],
    articleOpenError: required,
    async afterPartial(context) {
      assert.equal(context.$('articles').children.length, 1);
      context.openArticle(routeArticle);
      await new Promise(setImmediate);
    },
  });
  await h.context.purchase();
  assert.equal(h.orderReads(), 1);
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.equal(h.context.access, 'pending');
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.$('articles').children.length, 0);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
  assert.equal(h.$('purchase-action').disabled, true);
});

for (const [label, statusCode] of [['not found', 404], ['withdrawn', 410], ['unavailable', 503]]) {
  test(`opening a partial paid article that is ${label} keeps no-repay pending UI`, async () => {
    const error = Object.assign(new Error(`Article ${label}`), { status: statusCode, code: 'HTTP_ERROR' });
    const h = paidPurchaseLifecycleHarness([], {
      realArticleIndex: true,
      articleReadResponses: [
        { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
      ],
      articleOpenError: error,
      async afterPartial(context) {
        context.openArticle(routeArticle);
        await new Promise(setImmediate);
      },
    });
    await h.context.purchase();
    assert.equal(h.context.access, 'pending');
    assert.equal(h.context.currentOrder, orderID);
    assert.equal(h.context.paidOrder?.id, orderID);
    assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
    assert.equal(h.$('check-order').hidden, false);
    assert.equal(h.$('articles').children.length, 0);
    assert.match(h.$('purchase-message').textContent, /do not pay again/);
    assert.doesNotMatch(h.$('purchase-action').textContent, /Buy|Open articles/);
    assert.equal(h.$('purchase-action').disabled, true);
  });
}

test('revoked partial paid article clears terminal order action and resume route', async () => {
  const revoked = Object.assign(new Error('Access revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true,
    articleReadResponses: [
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
    ],
    articleOpenError: revoked,
    async afterPartial(context) {
      context.openArticle(routeArticle);
      await new Promise(setImmediate);
    },
  });
  await h.context.purchase();
  assert.equal(h.context.access, 'revoked');
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.context.paidOrder, null);
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(h.$('articles').children.length, 0);
  assert.match(h.$('purchase-message').textContent, /Access revoked/);
});

test('unauthorized partial paid article requires sign-in and retains owner-only order recovery', async () => {
  const unauthorized = Object.assign(new Error('Sign in again'), { status: 401 });
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true,
    articleReadResponses: [
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: false, complete: true },
    ],
    articleOpenError: unauthorized,
    async afterPartial(context) {
      context.openArticle(routeArticle);
      await new Promise(setImmediate);
    },
  });
  await h.context.purchase();
  assert.equal(h.context.session.state.authenticated, false);
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.equal(h.$('articles').children.length, 0);
  assert.match(h.$('purchase-action').textContent, /Sign in/);
  h.context.session.state.authenticated = true;
  h.context.session.state.ready = true;
  await h.context.restoreRoute();
  assert.equal(h.orderReads(), 2);
  assert.equal(h.context.access, 'owned');
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
});

test('order 404 on status recheck after partial paid index clears private rows without inviting repayment', async () => {
  const missingOrder = Object.assign(new Error('Order not found'), { status: 404 });
  const paid = { version: 'v1', ...scope, order_id: orderID, state: 'paid', retry_disposition: 'do_not_repay' };
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true,
    orderResponses: [paid, missingOrder],
    articleReadResponses: [
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
    ],
    async afterPartial(context) {
      assert.equal(context.$('articles').children.length, 1);
      await context.operation(g => context.checkOrder(g, orderID));
    },
  });
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.orderReads(), 2);
  assert.equal(h.context.access, 'pending');
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.$('welcome').hidden, false);
  assert.match(h.$('purchase-message').textContent, /do not pay again/);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
  assert.equal(h.$('purchase-action').disabled, true);
});

test('revoked order on status recheck after partial paid index shows terminal guidance', async () => {
  const paid = { version: 'v1', ...scope, order_id: orderID, state: 'paid', retry_disposition: 'do_not_repay' };
  const revoked = { version: 'v1', ...scope, order_id: orderID, state: 'revoked', retry_disposition: 'do_not_repay' };
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true,
    orderResponses: [paid, revoked],
    articleReadResponses: [
      { items: [{ id: routeArticle, title: 'Private article' }], hydrating: true, complete: false },
    ],
    async afterPartial(context) {
      assert.equal(context.$('articles').children.length, 1);
      await context.operation(g => context.checkOrder(g, orderID));
    },
  });
  await h.context.purchase();
  assert.equal(h.orderReads(), 2);
  assert.equal(h.context.access, 'revoked');
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.context.paidOrder, null);
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.$('welcome').hidden, false);
  assert.equal(h.$('catalog').hidden, true);
  assert.match(h.$('purchase-message').textContent, /Access revoked/);
});

test('processing order alone does not claim confirmed paid access on an entitlement error', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([]);
  h.context.currentOrder = orderID;
  await h.context.operation(async () => { throw required; });
  assert.equal(h.context.access, 'missing');
});

test('the authorized owned vehicle shows its article action without purchase pricing', () => {
  const { context, $ } = paidPurchaseLifecycleHarness([]);
  for (const availableQuote of [null, quote]) {
    context.quote = availableQuote;
    context.access = 'owned';
    context.renderPurchase();
    assert.equal($('purchase-price').hidden, true);
    assert.equal($('purchase-price').textContent, '');
    assert.equal($('purchase-action').textContent, 'Open articles');
    assert.equal($('purchase-action').disabled, false);
    assert.match($('purchase-message').textContent, /Owned/);

    context.access = 'missing';
    context.renderPurchase();
    assert.equal($('purchase-price').hidden, !availableQuote);
    assert.equal($('purchase-price').textContent, availableQuote ? '$20 USD · one-time' : '');
    assert.equal($('purchase-action').hidden, !availableQuote);
    assert.equal($('purchase-action').disabled, !availableQuote);
  }
});

test('purchase availability status reports unavailable without a quote', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([]);
  h.context.quote = null;
  await h.context.operation(async () => { throw required; });
  assert.equal(h.context.access, 'missing');
  assert.equal(h.$('purchase-action').disabled, true);
  assert.match(h.$('purchase-message').textContent, /Purchasing is currently unavailable/);
  assert.match(h.statuses.at(-1).message, /Purchasing is currently unavailable/);
});

test('purchase availability status reports unavailable without merchant configuration', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([]);
  h.context.merchant = { enabled: false };
  await h.context.operation(async () => { throw required; });
  assert.equal(h.$('purchase-action').hidden, true);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-price').hidden, true);
  assert.equal(h.$('purchase-price').textContent, '');
  assert.match(h.statuses.at(-1).message, /Purchasing is currently unavailable/);
});

test('purchase availability status keeps valid quote invitation', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([]);
  await h.context.operation(async () => { throw required; });
  assert.equal(h.$('purchase-action').disabled, false);
  assert.equal(h.statuses.at(-1).message, 'This vehicle is available to purchase.');
});

test('purchase availability status requests sign-in instead of inviting purchase', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([]);
  h.context.session.state.authenticated = false;
  await h.context.operation(async () => { throw required; });
  assert.equal(h.$('purchase-action').textContent, 'Sign in with Google');
  assert.equal(h.$('purchase-action').disabled, false);
  assert.match(h.statuses.at(-1).message, /Sign in to check access and purchase/);
});

test('purchase availability status keeps validated processing order no-repay guidance', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const processing = { version: 'v1', order_id: orderID, ...scope, state: 'processing', retry_disposition: 'do_not_repay', timedOut: true };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing] });
  await h.context.operation(g => h.context.checkOrder(g, orderID));
  assert.equal(h.context.unconfirmedOrder?.id, orderID);
  await h.context.operation(async () => { throw required; });
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-action').textContent, 'Payment pending');
  assert.match(h.statuses.at(-1).message, /confirmation is pending.*do not pay again/i);
});

test('an order-only return shows the pending vehicle and status without a purchase price', async () => {
  const label = '2024 Example Car 2.0 L';
  const open = { version: 'v1', order_id: orderID, ...scope, state: 'open', configuration_label: label,
    retry_disposition: 'do_not_repay', timedOut: true };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [open] });
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  assert.equal(h.$('purchase-selection').textContent, `${label} / ${scope.region}`);
  assert.equal(h.$('purchase-price').hidden, true);
  assert.equal(h.$('purchase-price').textContent, '');
  assert.equal(h.$('purchase-action').textContent, 'Checkout open');
  assert.match(h.$('purchase-message').textContent, /Checkout is open/);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.checkoutStarts(), 0);
});

test('resuming a returned checkout rechecks the exact order and opens its original session', async () => {
  const checkoutURL = 'https://checkout.stripe.com/c/pay/cs_test_original';
  const open = { version: 'v1', order_id: orderID, ...scope, state: 'open',
    retry_disposition: 'do_not_repay', checkout_url: checkoutURL, provider_expires_at: '2099-01-01T00:00:00Z' };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [open, open] });
  const destinations = [];
  h.location.assign = url => destinations.push(url);
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  assert.equal(h.$('purchase-action').textContent, 'Continue checkout');
  assert.equal(h.$('purchase-action').disabled, false);
  assert.equal(h.$('purchase-consent').hidden, true);
  assert.equal(h.context.quote, null);
  assert.equal(h.context.unconfirmedOrder.checkout_url, undefined);
  await h.context.purchase();
  assert.equal(h.orderReads(), 2);
  assert.deepEqual(destinations, [checkoutURL]);
  assert.equal(h.checkoutStarts(), 0);
});

for (const [name, response] of [
  ['expired', { state: 'expired', retry_disposition: 'new_key' }],
  ['processing', { state: 'processing', retry_disposition: 'do_not_repay' }],
  ['other region', { state: 'open', retry_disposition: 'do_not_repay', region: 'GB',
    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_other', provider_expires_at: '2099-01-01T00:00:00Z' }],
  ['other order', { state: 'open', retry_disposition: 'do_not_repay', order_id: '00000000-0000-4000-8000-000000000094',
    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_other', provider_expires_at: '2099-01-01T00:00:00Z' }],
  ['untrusted link', { state: 'open', retry_disposition: 'do_not_repay',
    checkout_url: 'https://payments.example.invalid/c/pay/fixture', provider_expires_at: '2099-01-01T00:00:00Z' }],
  ['incomplete link', { state: 'open', retry_disposition: 'do_not_repay',
    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_old' }],
]) {
  test(`checkout continuation stays on the Workshop when the fresh response is ${name}`, async () => {
    const base = { version: 'v1', order_id: orderID, ...scope, retry_disposition: 'do_not_repay' };
    const open = { ...base, state: 'open', checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_original',
      provider_expires_at: '2099-01-01T00:00:00Z' };
    const h = paidPurchaseLifecycleHarness([], { orderResponses: [open, { ...base, ...response }] });
    const destinations = [];
    h.location.assign = url => destinations.push(url);
    h.location.search = `?order=${orderID}`;
    await h.context.restoreRoute();
    await h.context.purchase();
    assert.deepEqual(destinations, []);
    assert.equal(h.orderReads(), 2);
    assert.equal(h.checkoutStarts(), 0);
    assert.equal(h.context.vehicle.region, scope.region);
  });
}

test('retrying an unavailable continuation only checks the original order', async () => {
  const open = { version: 'v1', order_id: orderID, ...scope, state: 'open', retry_disposition: 'do_not_repay',
    checkout_url: 'https://checkout.stripe.com/c/pay/cs_test_original', provider_expires_at: '2099-01-01T00:00:00Z' };
  const missing = Object.assign(new Error('Order not found'), { status: 404 });
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [open, missing, missing, missing] });
  await h.context.purchase();
  assert.equal(h.$('purchase-action').textContent, 'Continue checkout');
  assert.equal(h.checkoutStarts(), 1);
  await h.context.purchase();
  assert.equal(h.orderReads(), 2);
  assert.equal(h.$('purchase-action').textContent, 'Checkout status unavailable');
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-consent').hidden, true);
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 1);
  await h.statuses.at(-1).options.retry();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.orderReads(), 3);
  await h.context.operation(g => h.context.checkOrder(g, orderID));
  assert.equal(h.orderReads(), 4);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('check-order').hidden, false);
});

test('processing checkout timeout keeps status check without an enabled Buy action', async () => {
  const processing = {
    version: 'v1', order_id: orderID, ...scope, state: 'processing',
    retry_disposition: 'do_not_repay', timedOut: true,
  };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing, processing] });
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.context.access, 'missing');
  assert.match(h.$('purchase-message').textContent, /confirmation.*do not pay again/i);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy|Payment received/);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.equal(h.$('purchase-consent').hidden, true);
  assert.equal(h.$('agreement').disabled, true);
  await h.context.purchase(); // Direct activation must not start a second checkout.
  assert.equal(h.checkoutStarts(), 1);
});

test('owner-only processing route recovery keeps a scoped confirmation-pending action', async () => {
  const processing = {
    version: 'v1', order_id: orderID, ...scope, state: 'processing',
    retry_disposition: 'do_not_repay', timedOut: true,
  };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing] });
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  assert.equal(h.checkoutStarts(), 0);
  assert.equal(h.orderReads(), 1);
  assert.equal(h.context.unconfirmedOrder?.id, orderID);
  assert.equal(h.context.access, 'unknown'); // Route restoration invalidates prior access.
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy|Payment received/);
  h.context.vehicle = { id: previousConfiguration, region: scope.region };
  h.context.quote = { ...quote, configuration_id: previousConfiguration };
  h.context.access = 'missing'; // A separate access check found the other scope purchasable.
  h.context.renderPurchase();
  assert.equal(h.$('purchase-action').disabled, false);
  assert.match(h.$('purchase-action').textContent, /Buy for \$20 USD/);
});

test('fresh order-only return reveals Check payment status after owner validation', async () => {
  const processing = {
    version: 'v1', order_id: orderID, ...scope, state: 'processing',
    retry_disposition: 'do_not_repay', timedOut: true,
    configuration_label: '2005 Toyota 2.4 L XLE',
  };
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing] });
  h.context.vehicle = null;
  h.context.quote = null;
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  assert.equal(h.context.vehicle?.id, scope.configuration_id);
  assert.equal(h.context.vehicle?.region, scope.region);
  assert.equal(h.$('purchase-selection').textContent, '2005 Toyota 2.4 L XLE / US');
  assert.equal(h.$('purchase').hidden, false);
  assert.equal(h.$('check-order').hidden, false);
  assert.equal(h.$('purchase-action').disabled, true);
  assert.match(h.$('purchase-message').textContent, /confirmation.*do not pay again/i);
  assert.equal(h.checkoutStarts(), 0);
});

for (const state of ['creating', 'open', 'reconciliation_required']) {
  test(`unresolved ${state} order keeps a validated no-repay action`, async () => {
    const processing = {
      version: 'v1', order_id: orderID, ...scope, state: 'processing',
      retry_disposition: 'do_not_repay', timedOut: true,
    };
    const unresolved = { ...processing, state };
    const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing, unresolved] });
    await h.context.purchase();
    await h.context.operation(g => h.context.checkOrder(g, orderID));
    assert.equal(h.context.currentOrder, orderID);
    assert.equal(h.context.unconfirmedOrder?.id, orderID);
    assert.equal(h.$('check-order').hidden, false);
    assert.equal(h.$('purchase-action').disabled, true);
    assert.doesNotMatch(h.$('purchase-action').textContent, /Buy|Payment received/);
    await h.context.purchase();
    assert.equal(h.checkoutStarts(), 1);
  });
}

test('a URL-only missing order never claims pending confirmation', async () => {
  const missing = Object.assign(new Error('Order not found'), { status: 404 });
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [missing] });
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  assert.equal(h.checkoutStarts(), 0);
  assert.equal(h.context.unconfirmedOrder, null);
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.$('check-order').hidden, true);
  assert.doesNotMatch(h.$('purchase-message').textContent, /Payment confirmation is pending|Payment received/);
});

test('a missing processing order clears the pending action and allows a fresh purchase', async () => {
  const processing = {
    version: 'v1', order_id: orderID, ...scope, state: 'processing',
    retry_disposition: 'do_not_repay', timedOut: true,
  };
  const missing = Object.assign(new Error('Order not found'), { status: 404 });
  const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing, missing] });
  await h.context.purchase();
  assert.equal(h.$('purchase-action').disabled, true);
  await h.context.operation(g => h.context.checkOrder(g, orderID));
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.context.unconfirmedOrder, null);
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(h.$('purchase-action').disabled, false);
  assert.match(h.$('purchase-action').textContent, /Buy for \$20 USD/);
});

for (const state of ['expired', 'canceled', 'revoked', 'paid']) {
  test(`processing order resolving as ${state} does not retain a stale pending action`, async () => {
    const processing = {
      version: 'v1', order_id: orderID, ...scope, state: 'processing',
      retry_disposition: 'do_not_repay', timedOut: true,
    };
    const resolved = {
      version: 'v1', order_id: orderID, ...scope, state,
      retry_disposition: ['expired', 'canceled'].includes(state) ? 'new_key' : 'do_not_repay',
    };
    const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing, resolved] });
    await h.context.purchase();
    await h.context.operation(g => h.context.checkOrder(g, orderID));
    assert.equal(h.context.unconfirmedOrder, null);
    assert.equal(h.context.currentOrder, '');
    assert.equal(h.$('check-order').hidden, true);
    if (['expired', 'canceled'].includes(state)) {
      assert.equal(h.$('purchase-action').disabled, false);
      assert.equal(h.$('purchase-consent').hidden, false);
      assert.equal(h.$('agreement').disabled, false);
      assert.match(h.$('purchase-action').textContent, /Buy for \$20 USD/);
      assert.match(h.statuses.at(-1).message, /Choose Buy again/);
    } else if (state === 'revoked') {
      assert.equal(h.context.access, 'revoked');
      assert.equal(h.$('purchase-action').disabled, true);
      assert.match(h.$('purchase-message').textContent, /Access revoked/);
    } else {
      assert.equal(h.context.access, 'owned');
      h.context.renderPurchase(); // The harness selectVehicle stub does not render its success path.
      assert.match(h.$('purchase-action').textContent, /Open articles/);
      assert.equal(h.$('purchase-consent').hidden, true);
      assert.equal(h.$('agreement').disabled, true);
      assert.equal(h.$('purchase-terms').hidden, false);
    }
  });
}

for (const state of ['expired', 'canceled']) {
  test(`fresh order-only ${state} result gives a usable next step`, async () => {
    const processing = {
      version: 'v1', order_id: orderID, ...scope, state: 'processing',
      retry_disposition: 'do_not_repay', timedOut: true,
    };
    const terminal = { ...processing, state, retry_disposition: 'new_key' };
    const h = paidPurchaseLifecycleHarness([], { orderResponses: [processing, terminal] });
    h.context.vehicle = null;
    h.context.quote = null;
    h.location.search = `?order=${orderID}`;
    await h.context.restoreRoute();
    await h.context.operation(g => h.context.checkOrder(g, orderID));
    assert.equal(h.context.currentOrder, '');
    assert.equal(h.context.unconfirmedOrder, null);
    assert.equal(h.$('purchase-action').disabled, true);
    assert.match(h.statuses.at(-1).message, /select.*vehicle.*check access/i);
    assert.doesNotMatch(h.statuses.at(-1).message, /Choose Buy again/);
  });
}

test('confirmed paid marker for another vehicle does not mask missing access', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([]);
  h.context.currentOrder = orderID;
  h.context.paidOrder = { id: orderID, ...scope };
  h.context.vehicle = { id: previousConfiguration, region: scope.region };
  await h.context.operation(async () => { throw required; });
  assert.equal(h.context.access, 'missing');
});

test('a confirmed payment marker cannot describe another scope, a signed-out viewer, or revoked access', () => {
  const h = paidPurchaseLifecycleHarness([]);
  h.context.currentOrder = orderID;
  h.context.paidOrder = { id: orderID, ...scope };
  for (const [vehicle, authenticated, access] of [
    [{ id: previousConfiguration, region: scope.region }, true, 'unknown'],
    [{ id: scope.configuration_id, region: 'CA' }, true, 'unknown'],
    [{ id: scope.configuration_id, region: scope.region }, false, 'unknown'],
    [{ id: scope.configuration_id, region: scope.region }, true, 'revoked'],
  ]) {
    h.context.vehicle = vehicle;
    h.context.session.state.authenticated = authenticated;
    h.context.access = access;
    h.context.renderPurchase();
    assert.doesNotMatch(h.$('purchase-message').textContent, /Payment received/);
    if (access === 'revoked') assert.match(h.$('purchase-message').textContent, /Access revoked/);
  }
});

test('paid processing checkout survives focus recheck without a second Buy invitation', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([required, required]);
  await h.context.purchase();
  assert.equal(h.orderReads(), 1);
  assert.equal(h.context.access, 'pending');
  await h.context.recheck();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.orderReads(), 2);
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.context.access, 'pending');
  assert.equal(h.$('check-order').hidden, false);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
  assert.match(h.$('purchase-message').textContent, /do not pay again/);
});

test('confirmed article access replaces the resumed order route with its vehicle route', async () => {
  const required = Object.assign(new Error('Access not ready'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = paidPurchaseLifecycleHarness([required, null]);
  await h.context.purchase();
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  await h.context.recheck();
  const route = new URLSearchParams(h.location.search);
  assert.equal(route.has('order'), false);
  assert.equal(route.get('configuration'), scope.configuration_id);
  assert.equal(route.get('region'), scope.region);
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(h.context.access, 'owned');
});

const ownedCheckout = { version: 'v1', ...scope, order_id: orderID, library_item_id: orderID, state: 'owned' };
const checkoutPaidOrder = { version: 'v1', ...scope, order_id: orderID, state: 'paid', retry_disposition: 'do_not_repay' };
const checkoutReadyIndex = { items: [{ id: routeArticle, title: 'Purchased article' }], complete: true, hydrating: false };
const checkoutPost = ['POST', '/v1/workshop/checkout-sessions'];
const checkoutOrderGet = ['GET', `/v1/workshop/orders/${orderID}`];
const checkoutIndexGet = ['GET', `/v1/catalog/vehicles/${scope.configuration_id}/articles?region=${scope.region}`];

test('an explicit payment check ignores repeat clicks and focuses the recovered index', async () => {
  const unavailable = Object.assign(new Error('Index unavailable'), { status: 503 });
  const h = paidPurchaseLifecycleHarness([], {
    realArticleIndex: true, articleReadResponses: [unavailable, checkoutReadyIndex],
  });
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  const response = deferredAuthOperation();
  let checks = 0;
  h.context.pollOrder = () => { checks++; return response.promise; };
  const button = h.$('check-order');
  button.focus();
  button.click();
  button.click();
  assert.equal(checks, 1);
  assert.equal(button.getAttribute('aria-disabled'), 'true');
  assert.equal(h.context.document.activeElement, button);
  response.resolve(checkoutPaidOrder);
  await new Promise(setImmediate);
  assert.equal(button.hidden, true);
  assert.equal(button.getAttribute('aria-disabled'), null);
  assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  assert.equal(h.location.search, `?configuration=${scope.configuration_id}&region=${scope.region}`);
  assert.equal(h.checkoutStarts(), 0);
});

test('navigation unlocks an explicit status check and stale completion cannot unlock a newer check', async () => {
  const unavailable = Object.assign(new Error('Index unavailable'), { status: 503 });
  const h = paidPurchaseLifecycleHarness([unavailable]);
  h.location.search = `?order=${orderID}`;
  await h.context.restoreRoute();
  const oldResponse = deferredAuthOperation();
  const newResponse = deferredAuthOperation();
  const pendingChecks = [oldResponse, newResponse];
  h.context.pollOrder = () => pendingChecks.shift().promise;
  const button = h.$('check-order');
  button.click();
  assert.equal(button.getAttribute('aria-disabled'), 'true');
  h.context.navigation.clear();
  assert.equal(button.getAttribute('aria-disabled'), null);
  button.click();
  h.$('my-vehicles').focus();
  oldResponse.resolve(checkoutPaidOrder);
  await new Promise(setImmediate);
  assert.equal(button.getAttribute('aria-disabled'), 'true');
  newResponse.resolve(checkoutPaidOrder);
  await new Promise(setImmediate);
  assert.equal(button.hidden, true);
  assert.equal(button.getAttribute('aria-disabled'), null);
  assert.equal(h.context.document.activeElement, h.$('my-vehicles'));
});

async function ownedCheckoutHarness(indexResponses, { checkoutResponse = ownedCheckout, orderResponses = [] } = {}) {
  const { createCheckout } = await import('./workshop/commerce.mjs');
  const h = paidPurchaseLifecycleHarness([], { realArticleIndex: true, articleReadResponses: indexResponses });
  const requests = [];
  const storage = new Map();
  Object.assign(h.context, { indexLoaded: false, indexComplete: false, indexCatalogEmpty: false, indexHydrating: false, indexFailed: false });
  h.$('check-order').hidden = true;
  h.context.checkout = createCheckout({
    storage: {
      getItem: key => storage.get(key),
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    uuid: () => 'bc32b7a1-1111-4111-8111-111111111111',
    request: async (path, options) => {
      requests.push([options.method, path]);
      assert.deepEqual(options.body, { ...scope, terms_version: 'workshop-v1' });
      return checkoutResponse;
    },
  });
  const requestJSON = h.context.requestJSON;
  h.context.requestJSON = async (path, options) => {
    requests.push(['GET', path]);
    return requestJSON(path, options);
  };
  h.context.pollOrder = (id, options) => pollOrder(id, {
    ...options,
    request: async path => {
      requests.push(['GET', path]);
      const next = orderResponses.shift();
      assert.ok(next, 'unexpected order status read');
      if (next instanceof Error) throw next;
      return next;
    },
  });
  return { ...h, requests };
}

for (const [known, message, feedback] of [
  ['paid', /Payment was received.*order status is unavailable.*do not pay again/,
    'Payment received. Status check is temporarily unavailable. Checking again…'],
  ['pending', /^Payment was pending at the last check\. The current status is unavailable\./,
    'Payment was pending at the last check. Status check is temporarily unavailable. Checking again…'],
  ['unknown', /^Payment status is temporarily unavailable\. Try again\.$/,
    'Payment status is temporarily unavailable. Checking again…'],
]) {
  test(`order status timeout describes ${known} payment accurately and can recover`, async () => {
    const previouslyPaid = known === 'paid';
    const label = 'Fixture selected XLE 2.4 L';
    const indexError = Object.assign(new Error('Index unavailable'), { status: 503, code: 'CATALOG_UNAVAILABLE' });
    const h = await ownedCheckoutHarness(previouslyPaid ? [indexError, checkoutReadyIndex] : [checkoutReadyIndex]);
    if (previouslyPaid) {
      h.context.quote = { ...h.context.quote, configuration_label: label };
      await h.context.purchase();
    } else {
      h.location.search = `?order=${orderID}`;
    }
    const readsAt = [];
    const feedbackAt = [];
    let now = 0;
    let recovered = false;
    const recordStatus = h.context.status;
    h.context.status = (text, options) => {
      if (text.endsWith('Checking again…')) feedbackAt.push([now, text, options.busy]);
      recordStatus(text, options);
    };
    h.context.pollOrder = (id, options) => pollOrder(id, {
      ...options,
      now: () => now,
      wait: async elapsed => { now += elapsed; },
      request: (path, readOptions) => requestJSON(path, {
        ...readOptions,
        fetcher: async () => {
          assert.equal(path, checkoutOrderGet[1]);
          h.requests.push(checkoutOrderGet);
          readsAt.push(now);
          if (recovered) return new Response(JSON.stringify(checkoutPaidOrder));
          if (known === 'pending' && readsAt.length === 1) {
            return new Response(JSON.stringify({ ...checkoutPaidOrder, state: 'processing', configuration_label: label }));
          }
          return new Response(JSON.stringify({ error: { code: 'COMMERCE_UNAVAILABLE', retryable: true } }), { status: 503 });
        },
      }),
    });
    if (previouslyPaid) await h.context.operation(g => h.context.checkOrder(g, orderID));
    else await h.context.restoreRoute();

    const attempts = [0, 1000, 3000, 7000, 15000, 25000, 35000, 45000, 55000, 65000, 75000, 85000, 95000, 105000, 115000];
    const initial = previouslyPaid ? [checkoutPost, checkoutIndexGet] : [];
    assert.deepEqual(feedbackAt, [[known === 'pending' ? 1000 : 0, feedback, true]]);
    assert.deepEqual(readsAt, attempts);
    assert.equal(now, 120000);
    assert.deepEqual(h.requests, [...initial, ...attempts.map(() => checkoutOrderGet)]);
    const status = h.statuses.at(-1);
    assert.match(status.message, message);
    assert.equal(Boolean(status.options.error), true);
    assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
    assert.equal(h.context.paidOrder?.id, previouslyPaid ? orderID : undefined);
    assert.equal(h.context.unconfirmedOrder?.id, known === 'pending' ? orderID : undefined);
    assert.equal(h.context.access, previouslyPaid ? 'pending' : 'unknown');
    assert.equal(h.$('purchase').hidden, known === 'unknown');
    assert.equal(h.$('purchase-action').disabled, true);
    if (known !== 'unknown') {
      assert.equal(h.$('purchase-selection').textContent, `${label} / ${scope.region}`);
      assert.equal(h.$('check-order').hidden, false);
      assert.match(h.$('purchase-message').textContent, /do not pay again/i);
    }

    recovered = true;
    await status.options.retry();
    assert.deepEqual(h.requests, [...initial, ...attempts.map(() => checkoutOrderGet), checkoutOrderGet, checkoutIndexGet]);
    assert.equal(h.context.access, 'owned');
    assert.equal(h.$('check-order').hidden, true);
    assert.equal(h.location.search, `?configuration=${scope.configuration_id}&region=${scope.region}`);
  });
}

test('a checkout returning owned opens the exact index directly', async () => {
  const h = await ownedCheckoutHarness([checkoutReadyIndex]);
  await h.context.purchase();
  assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet]);
  assert.equal(h.context.access, 'owned');
  assert.equal(h.$('articles').children.length, 1);
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(h.context.paidOrder, null);
  assert.equal(h.location.search, `?configuration=${scope.configuration_id}&region=${scope.region}`);
});

test('a confirmed empty owned checkout offers one scoped availability check', async () => {
  const empty = indexResponse('completed', { complete: true });
  const h = await ownedCheckoutHarness([empty, checkoutReadyIndex]);
  await h.context.purchase();
  assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet]);
  assert.equal(h.$('purchase-message').textContent, 'Owned.');
  assert.equal(h.$('purchase-action').textContent, 'Check article availability');
  assert.equal(h.$('purchase-action').disabled, false);
  assert.equal(h.$('catalog-count').textContent, '0 articles');
  assert.equal(h.statuses.at(-1).options.announceOnly, true);
  assert.equal(h.$('article-search').hidden, true);
  assert.equal(h.$('article-list-heading').hidden, true);
  assert.equal(h.$('no-results').hidden, false);

  await h.context.purchase();
  assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet, checkoutIndexGet]);
  assert.equal(h.$('purchase-action').textContent, 'Open articles');
  assert.equal(h.$('catalog-count').textContent, '1 article');
  assert.equal(Boolean(h.statuses.at(-1).options.announceOnly), false);
  assert.equal(h.$('article-search').hidden, false);
  assert.equal(h.$('article-list-heading').hidden, false);
});

test('an owned checkout keeps the confirmed payment on scoped index failures and can recheck', async () => {
  for (const [status, code] of [[503, 'CATALOG_UNAVAILABLE'], [403, 'ENTITLEMENT_REQUIRED']]) {
    const error = Object.assign(new Error('Index unavailable'), { status, code });
    const h = await ownedCheckoutHarness([error, checkoutReadyIndex], { orderResponses: [checkoutPaidOrder] });
    h.context.vehicle = { id: scope.configuration_id, region: scope.region };
    const purchaseLabel = '2005 Toyota / 2.4 L';
    h.context.quote = { ...h.context.quote, configuration_label: purchaseLabel };
    await h.context.purchase();
    assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet]);
    assert.equal(h.context.access, 'pending');
    assert.equal(h.context.paidOrder?.id, orderID);
    assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
    assert.equal(h.$('purchase-action').disabled, true);
    assert.equal(h.$('purchase-selection').textContent, `${purchaseLabel} / ${scope.region}`);
    assert.equal(h.$('check-order').hidden, false);
    assert.match(h.statuses.at(-1).message, /Payment received.*do not pay again/);
    assert.equal(h.statuses.at(-1).options.retry, undefined);
    await h.context.purchase();
    await h.context.operation(g => h.context.checkOrder(g, orderID));
    assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet, checkoutOrderGet, checkoutIndexGet]);
    assert.equal(h.context.access, 'owned');
    assert.equal(h.$('check-order').hidden, true);
    assert.equal(h.location.search, `?configuration=${scope.configuration_id}&region=${scope.region}`);
  }
});

test('the owned checkout handoff keeps an owner-only recovery route for signing in again', async () => {
  const unauthorized = Object.assign(new Error('Sign in again'), { status: 401 });
  const h = await ownedCheckoutHarness([unauthorized, checkoutReadyIndex], { orderResponses: [checkoutPaidOrder] });
  await h.context.purchase();
  assert.equal(h.context.session.state.authenticated, false);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.match(h.$('purchase-action').textContent, /Sign in/);
  h.context.session.state.authenticated = true;
  h.context.session.state.ready = true;
  await h.context.restoreRoute();
  assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet, checkoutOrderGet, checkoutIndexGet]);
  assert.equal(h.context.access, 'owned');
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
});

test('the owned checkout stays confirmed on a missing status read and honors terminal revocation', async () => {
  const unavailable = Object.assign(new Error('Index unavailable'), { status: 503 });
  const missing = Object.assign(new Error('Order not found'), { status: 404 });
  const revoked = { ...checkoutPaidOrder, state: 'revoked' };
  const h = await ownedCheckoutHarness([unavailable], { orderResponses: [missing, revoked] });
  await h.context.purchase();
  await h.context.operation(g => h.context.checkOrder(g, orderID));
  assert.equal(h.context.access, 'pending');
  assert.equal(h.context.paidOrder?.id, orderID);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.match(h.statuses.at(-1).message, /Payment was received.*do not pay again/);
  await h.context.operation(g => h.context.checkOrder(g, orderID));
  assert.deepEqual(h.requests, [checkoutPost, checkoutIndexGet, checkoutOrderGet, checkoutOrderGet]);
  assert.equal(h.context.access, 'revoked');
  assert.equal(h.context.paidOrder, null);
  assert.equal(h.$('check-order').hidden, true);
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
});

test('malformed or differently scoped owned checkout replies cannot establish a paid handoff', async () => {
  for (const response of [{ ...ownedCheckout, library_item_id: undefined }, { ...ownedCheckout, region: 'CA' }]) {
    const h = await ownedCheckoutHarness([], { checkoutResponse: response });
    await h.context.purchase();
    assert.deepEqual(h.requests, [checkoutPost]);
    assert.equal(h.context.paidOrder, null);
    assert.equal(h.$('check-order').hidden, true);
    assert.equal(new URLSearchParams(h.location.search).has('order'), false);
    assert.match(h.statuses.at(-1).message, /Payment status|Purchase status/);
  }
});

test('a superseded owned checkout or article-index read cannot restore the previous payment route', async () => {
  for (const phase of ['checkout', 'index']) {
    const delayed = deferredAuthOperation();
    const h = await ownedCheckoutHarness(
      [phase === 'index' ? delayed.promise : checkoutReadyIndex],
      { checkoutResponse: phase === 'checkout' ? delayed.promise : ownedCheckout },
    );
    const payment = h.context.purchase();
    await new Promise(setImmediate);
    assert.deepEqual(h.requests, phase === 'checkout' ? [checkoutPost] : [checkoutPost, checkoutIndexGet]);
    h.context.invalidate();
    h.context.vehicle = { id: previousConfiguration, region: 'CA' };
    h.context.quote = null;
    h.context.updateURL();
    const selectedRoute = `?configuration=${previousConfiguration}&region=CA`;
    delayed.resolve(phase === 'checkout' ? ownedCheckout : checkoutReadyIndex);
    await payment;
    assert.equal(h.location.search, selectedRoute);
    assert.equal(h.context.paidOrder, null);
    assert.equal(h.$('check-order').hidden, true);
    assert.equal(h.$('articles').children.length, 0);
    assert.deepEqual(h.requests, phase === 'checkout' ? [checkoutPost] : [checkoutPost, checkoutIndexGet]);
  }
});

test('paid article authentication failure retains order route for sign-in recovery', async () => {
  const unauthorized = Object.assign(new Error('Sign in again'), { status: 401 });
  const h = paidPurchaseLifecycleHarness([unauthorized, null]);
  await h.context.purchase();
  assert.equal(h.checkoutStarts(), 1);
  assert.equal(h.orderReads(), 1);
  assert.equal(h.context.session.state.authenticated, false);
  assert.equal(new URLSearchParams(h.location.search).get('order'), orderID);
  assert.doesNotMatch(h.$('purchase-action').textContent, /Buy/);
  h.context.session.state.authenticated = true;
  await h.context.restoreRoute();
  assert.equal(h.orderReads(), 2);
  assert.equal(h.context.access, 'owned');
  assert.equal(new URLSearchParams(h.location.search).has('order'), false);
});

test('order status retains pending action when confirmation times out', async () => {
  const h = orderStatusHarness({
    version: 'v1', order_id: orderID, ...scope, state: 'processing',
    retry_disposition: 'do_not_repay', timedOut: true,
  });
  await h.check();
  assert.equal(h.context.currentOrder, orderID);
  assert.equal(h.button.hidden, false);
  assert.equal(h.checkoutClears(), 0);
});

test('stale order status 404 does not clear newer checkout or action', async () => {
  let rejectOrder;
  let current = true;
  let checkoutClears = 0;
  const button = { hidden: true };
  const context = {
    currentOrder: '', paidOrder: '', unconfirmedOrder: null, $: () => button, status() {},
    pollOrder: () => new Promise((_, reject) => { rejectOrder = reject; }),
    checkout: { clear() { checkoutClears++; } },
  };
  runInNewContext(appSection('async function checkOrder(', 'async function purchase()'), context);
  const pending = context.checkOrder({ current: () => current, signal: {} }, orderID);
  const newerOrder = '55555555-5555-4555-8555-555555555555';
  context.currentOrder = newerOrder;
  current = false;
  const error = Object.assign(new Error('Old order not found'), { status: 404 });
  rejectOrder(error);
  await assert.rejects(pending, received => received === error);
  assert.equal(context.currentOrder, newerOrder);
  assert.equal(button.hidden, false);
  assert.equal(checkoutClears, 0);
});

function installActivityText(nodes) {
  for (const id of ['activity-text', 'activity-message', 'critical-error']) nodes.set(id, new ArticleMediaNode('span'));
  nodes.get('activity-text').append(nodes.get('activity-message'), nodes.get('critical-error'));
}

function articleIndexHarness(responses, { wait = async () => {}, now = () => performance.now(), openDemo = false, attempts = 3 } = {}) {
  const navigation = new NavigationGeneration();
  const searchNavigation = new NavigationGeneration();
  const nodes = new Map();
  const document = { title: '', body: { dataset: {} }, activeElement: null };
  function element(tag, text = '', className = '') {
    return { tag, textContent: text, className, hidden: false, value: '', dataset: {}, attributes: {}, children: [], events: {}, parent: null,
      get firstElementChild() { return this.children[0] || null; },
      get parentElement() { return this.parent; },
      get nextElementSibling() {
        return this.parent?.children[this.parent.children.indexOf(this) + 1] || null;
      },
      querySelectorAll(selector) { assert.equal(selector, 'img'); return []; },
      contains(node) { return node === this || this.children.some(child => child.contains(node)); },
      remove() {
        if (!this.parent) return;
        if (this.contains(document.activeElement)) document.activeElement = document.body;
        this.parent.children.splice(this.parent.children.indexOf(this), 1);
        this.parent = null;
      },
      insertBefore(child, reference) {
        child.remove();
        this.children.splice(reference ? this.children.indexOf(reference) : this.children.length, 0, child);
        child.parent = this;
      },
      append(...children) { for (const child of children) this.insertBefore(child, null); },
      replaceChildren(...children) {
        for (const child of [...this.children]) child.remove();
        this.append(...children);
      },
      focus(options) { this.focusOptions = options; document.activeElement = this; },
      getBoundingClientRect() { return { top: 0, bottom: 0 }; },
      scrollIntoView(options) { this.scrollOptions = options; },
      addEventListener(name, callback) { this.events[name] = callback; },
      setAttribute(name, value) { this.attributes[name] = String(value); },
      getAttribute(name) { return this.attributes[name] ?? this[name] ?? null; },
      removeAttribute() {},
    };
  }
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, element('div'));
    return nodes.get(id);
  };
  installActivityText(nodes);
  const statuses = [], updates = [], opened = [], requests = [], results = [], shown = [], clearedOrders = [];
  const context = {
    $, element, URL, uuid, readableArticle, openDemo, window: { innerHeight: 800 },
    articleIndexHistorySession: null,
    demoPath: path => openDemo ? `${path}${path.includes('?') ? '&' : '?'}demo=1` : path,
    location: { href: `https://cars.example/workshop?vehicle=B${openDemo ? '&demo=1' : ''}` },
    document,
    navigation, quote: null, vehicle: { id: 'B', region: 'US' }, articles: [], demoIndexedCount: null, indexLoaded: false, indexComplete: false, indexCatalogEmpty: false, indexHydrating: false, indexFailed: false, access: '', retryAction: null, filterArticles, prioritizeReadableTitle,
    searchNavigation, searchItems: null, searchQuery: '', searchPending: false, searchComplete: false, searchError: false, searchTimer: null,
    currentArticle: null, renderedRevision: '',
    articleImageRefresh: null, libraryPageRequest: null, libraryCursor: null,
    currentOrder: '', paidOrder: null, unconfirmedOrder: null, viewGeneration: null,
    clearOrderRoute(id) { clearedOrders.push(id); },
    session: { state: { mode: 'firebase' }, clear() {}, async bootstrap() {} },
    setTimeout(callback) { callback(); return 1; }, clearTimeout() {}, updateURL() {},
    stage() {}, renderPurchase() {}, show(id) { shown.push(id); },
    articlePath: () => `/v1/catalog/vehicles/${context.vehicle.id}/articles`,
    scope: () => ({ configuration_id: context.vehicle.id, region: context.vehicle.region }),
    requestJSON(path, options) {
      requests.push({ path, signal: options.signal, prefer: options.headers?.Prefer, timeout: options.timeout });
      const response = responses[Math.min(requests.length - 1, responses.length - 1)];
      return typeof response === 'function' ? response() : Promise.resolve(response);
    },
    async readCollection(read, options) {
      const result = await readCollection(read, {
        ...options, attempts, wait, now,
        onUpdate(data, meta) {
          options.onUpdate(data, meta);
          updates.push({ complete: data.complete, count: $('articles').children[0]?.children.length ?? 0,
            completion: $('completion-status').textContent,
            link: $('articles').children[0]?.children[0]?.children[0] });
        },
      });
      results.push(result);
      return result;
    },
    loadArticle: async (id, generation) => opened.push({ id, generation }),
    openArticle: id => opened.push({ id }),
    recordStatus: (text, options) => statuses.push({ text, ...options }),
  };
  installArticleRequestPath(context);
  runInNewContext(
    appSection('function status(', 'function stage(') +
    appSection('function clearProtected()', 'function updateURL(') +
    appSection('function hasSettledPartialSearch(', 'const assetID =') +
    appSection('function clearReader()', 'async function checkOrder(') +
    appSection('$("search").addEventListener("input"', '$("retry").addEventListener') +
    appSection('function rememberIndexArticleReadiness(', '$("print").addEventListener') +
    '\nconst actualStatus = status; status = (text, options = {}) => { recordStatus(text, options); actualStatus(text, options); };',
    context,
  );
  return { context, $, navigation, statuses, updates, opened, requests, results, shown, clearedOrders,
    load: (article = '', generation = navigation.next()) => context.loadArticles(generation, article) };
}

const indexResponse = (status, { complete = false, retryable = false, hydrating = false, items = [] } = {}) =>
  ({ items, complete, hydrating, progress: status ? { status, retryable } : null });

for (const inputType of ['insertFromPaste', 'insertFromDrop', 'insertReplacementText']) {
  test(`committed Workshop search input ${inputType} starts one protected search immediately`, async () => {
    const hit = { id: 'second-page', title: 'Oil pump' };
    const h = articleIndexHarness([
      indexResponse('completed', { complete: true, items: [{ id: 'first-page', title: 'Brakes' }] }),
      indexResponse('completed', { complete: true, items: [hit] }),
    ]);
    await h.load();
    h.context.setTimeout = () => assert.fail('a committed search must not wait for typing');
    const search = h.$('search');
    search.value = hit.title;
    search.events.input({ inputType });
    assert.equal(h.requests[1]?.path, '/v1/catalog/vehicles/B/articles?q=Oil+pump&region=US');
    await new Promise(setImmediate);
    assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, hit.id);
  });
}

test('Enter flushes a pending typed Workshop search exactly once', async () => {
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'first-page', title: 'Brakes' }] }),
    indexResponse('completed', { complete: true, items: [{ id: 'second-page', title: 'Oil pump' }] }),
  ]);
  await h.load();
  const pending = new Map();
  let nextTimer = 0;
  h.context.setTimeout = (callback, delay) => {
    assert.equal(delay, 150);
    pending.set(++nextTimer, callback);
    return nextTimer;
  };
  h.context.clearTimeout = id => pending.delete(id);
  const search = h.$('search');
  for (const value of ['oil', 'oil pump']) {
    search.value = value;
    search.events.input({ inputType: 'insertText' });
    assert.equal(pending.size, 1);
    assert.equal(h.requests.length, 1);
  }
  search.events.keydown({ key: 'Enter', isComposing: true, preventDefault: () => assert.fail('IME Enter was consumed') });
  assert.equal(h.requests.length, 1);
  let prevented = 0;
  const enter = { key: 'Enter', preventDefault: () => { prevented++; } };
  search.events.keydown(enter);
  search.events.keydown(enter);
  assert.equal(pending.size, 0);
  assert.equal(prevented, 1);
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[1].path, '/v1/catalog/vehicles/B/articles?q=oil+pump&region=US');
  await new Promise(setImmediate);
});

test('IME edits cancel unfinished searches and commit once even when the final input is composing', async () => {
  const result = indexResponse('completed', { complete: true, items: [{ id: 'pump', title: 'Pump' }] });
  const old = deferredAuthOperation();
  const h = articleIndexHarness([result, () => old.promise, result]);
  await h.load();
  const search = h.$('search');
  let timer;
  h.context.setTimeout = callback => { timer = callback; return 1; };
  h.context.clearTimeout = () => { timer = null; };
  search.value = 'unfinished';
  search.events.input({ inputType: 'insertText' });
  assert.ok(timer);
  search.events.compositionstart();
  assert.equal(timer, null);
  for (const value of ['p', 'pu', 'pump']) {
    search.value = value;
    search.events.input({ inputType: 'insertCompositionText', isComposing: true });
    assert.equal(timer, null);
  }
  assert.equal(h.requests.length, 1);
  search.events.compositionend({ type: 'compositionend' });
  search.events.input({ inputType: 'insertText' });
  assert.equal(h.requests.length, 2);
  search.events.compositionstart();
  assert.equal(h.requests[1].signal.aborted, true);
  search.value = 'pump cover';
  search.events.compositionend({ type: 'compositionend' });
  await new Promise(setImmediate);
  old.resolve(indexResponse('completed', { complete: true, items: [] }));
  await new Promise(setImmediate);
  assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, 'pump');
  search.events.compositionstart();
  search.events.compositionend({ type: 'compositionend' });
  assert.equal(h.requests.length, 3, 'canceling composition keeps the settled result');
  assert.match(h.requests[2].path, /q=pump\+cover/);
});

test('unchanged trimmed search text keeps in-flight and visible off-page results', async () => {
  const remote = deferredAuthOperation();
  const hit = { id: 'second-page', title: 'Oil pump' };
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'first-page', title: 'Brakes' }] }),
    () => remote.promise,
  ]);
  await h.load();
  const search = h.$('search');
  search.value = 'oil pump';
  search.events.input({ inputType: 'insertFromPaste' });
  const initialRequest = h.requests[1];
  search.value += ' ';
  search.events.input({ inputType: 'insertText' });
  assert.equal(initialRequest.signal.aborted, false);
  assert.equal(h.requests.length, 2);

  remote.resolve(indexResponse('completed', { complete: true, items: [hit] }));
  await new Promise(setImmediate);
  const row = h.$('articles').firstElementChild.firstElementChild;
  assert.equal(row.dataset.articleId, hit.id);
  search.value = `  ${search.value}`;
  search.events.input({ inputType: 'insertText' });
  assert.equal(h.$('articles').firstElementChild.firstElementChild, row);
  assert.equal(h.requests.length, 2);
});

test('returning from a direct reader focuses the first partial index without moving focus at completion', async () => {
  const article = { id: 'first', title: 'First procedure' };
  const completion = deferredAuthOperation();
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: [article] }),
    () => completion.promise,
  ]);
  const routes = [];
  h.context.updateURL = (options) => routes.push(options.replace);
  const returned = h.$('back').events.click();
  await new Promise(setImmediate);
  assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  assert.deepEqual(routes, [true]);
  assert.equal(h.updates[0].count, 1);
  h.$('search').focus();
  completion.resolve(indexResponse('completed', { complete: true, items: [article, { id: 'added' }] }));
  await returned;
  assert.equal(h.context.document.activeElement, h.$('search'));
  assert.equal(h.updates.at(-1).count, 2);
});

test('returning to an interrupted partial index reuses the rows and resumes the scoped read', async () => {
  const article = { id: 'first', title: 'First procedure' };
  const nextPoll = deferredAuthOperation();
  const completion = deferredAuthOperation();
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: [article] }),
    () => completion.promise,
  ], { wait: () => nextPoll.promise });
  const loading = h.load();
  await new Promise(setImmediate);
  h.navigation.next();
  nextPoll.resolve();
  await assert.rejects(loading, { name: 'AbortError' });

  const returned = h.$('back').events.click();
  assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  assert.equal(h.$('articles').firstElementChild.children.length, 1);
  assert.deepEqual(h.requests.map(request => request.path), [
    '/v1/catalog/vehicles/B/articles?region=US', '/v1/catalog/vehicles/B/articles?region=US',
  ]);
  assert.notEqual(h.requests[1].signal, h.requests[0].signal);
  completion.resolve(indexResponse('completed', { complete: true, items: [article, { id: 'added' }] }));
  await returned;
  assert.equal(h.updates.at(-1).count, 2);
  assert.equal(h.statuses.at(-1).text, 'Article index ready.');
});

async function openedIndexHistory(responses, { next = false, onRestore, openDemo = false, query = '', category = '' } = {}) {
  const article = { id: 'first', title: 'First procedure' };
  const h = articleIndexHarness(responses ?? [indexResponse('completed', { complete: true, items: [article] })], { openDemo });
  const params = new URLSearchParams({ configuration: scope.configuration_id, region: scope.region });
  if (query) params.set('q', query);
  if (category) params.set('category', category);
  const indexURL = `https://cars.example/workshop?${params}`;
  h.context.location.href = indexURL;
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  h.context.scope = () => ({ configuration_id: h.context.vehicle.id, region: h.context.vehicle.region });
  h.context.session.state = openDemo ? { authenticated: false } : { authenticated: true, csrf: 'fixture-current' };
  const routes = [], back = [], restores = [];
  h.context.updateURL = ({ article = '', replace = false } = {}) => {
    routes.push({ article, replace });
    h.context.location.href = article ? `${indexURL}&article=${article}` : indexURL;
  };
  h.context.crypto = { randomUUID: () => 'test-tab-session' };
  h.context.history = {
    state: null,
    back() { back.push(true); },
    replaceState(state) { this.state = state; },
  };
  h.context.restoreRoute = (_years, { focusArticle = '', indexAnchor = '' } = {}) => {
    restores.push({ focusArticle, ...(indexAnchor ? { indexAnchor } : {}) });
    return onRestore?.(h, { focusArticle, indexAnchor });
  };
  runInNewContext(appSection('function openArticle(', 'function recentMediaURLs('), h.context);
  if (query) {
    h.$('search').value = query;
    h.context.articleCategory = category;
    assert.equal(await h.context.loadSavedSearch(h.navigation.next(), query), true);
  } else await h.load();
  if (next) await h.context.moveArticlePage(1);
  const link = h.$('articles').firstElementChild.firstElementChild.firstElementChild;
  link.events.click({ button: 0, preventDefault() {} });
  const returnToIndex = () => {
    h.context.location.href = indexURL;
    return h.context.restoreHistoryEntry();
  };
  return { ...h, link, routes, back, restores, returnToIndex };
}

test('in-app Back traverses the original index entry once and focuses its article link', async () => {
  const h = await openedIndexHistory();
  h.$('back').events.click();
  h.$('back').events.click();
  assert.deepEqual(h.back, [true]);
  h.returnToIndex();
  assert.deepEqual(h.routes, [{ article: 'first', replace: false }]);
  assert.equal(h.context.document.activeElement, h.link);
  assert.equal(h.link.focusOptions?.preventScroll, true);
  assert.equal(h.link.scrollOptions?.behavior, 'instant');
  assert.equal(h.link.scrollOptions?.block, 'center');
  assert.deepEqual(h.restores, []);
  assert.equal(h.requests.length, 1);
});

test('a reloaded index can refocus the original row after related navigation in demo and paid readers', async () => {
  const row = { id: routeArticle, title: 'Private index label', availability: 'available' };
  for (const openDemo of [true, false]) {
    const responses = [indexResponse('completed', { complete: true, items: [row] })];
    const h = await openedIndexHistory(responses, { openDemo });
    assert.deepEqual(Object.keys(h.context.history.state), ['workshopPosition']);
    h.context.clearProtected();
    await h.returnToIndex();
    assert.deepEqual(h.restores, [{ focusArticle: row.id }]);
    if (!openDemo) {
      h.context.session.state.csrf = 'next-session';
      await h.returnToIndex();
      assert.deepEqual(h.restores.at(-1), { focusArticle: '' });
    }
  }
});

test('Back to articles from a linked reader refocuses its parent row within the current vehicle only', async () => {
  const row = { id: routeArticle, title: 'Original procedure', availability: 'available' };
  const target = '11111111-1111-4111-8111-111111111111';
  for (const region of ['US', 'CA']) {
    const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [row] })], { openDemo: true });
    await h.load();
    h.context.vehicle = { id: routeConfiguration, region: 'US' };
    h.context.location = new URL('https://cars.example/workshop?demo=1&configuration=' +
      routeConfiguration + '&region=' + region + '&article=' + target);
    h.context.history = { state: { workshopRelatedFrom: routeArticle } };
    h.context.currentArticle = { id: target };
    runInNewContext(appSection('function canReturnToRelatedArticle(', 'async function loadArticleView('), h.context);
    h.$('back').events.click();
    assert.equal(h.context.document.activeElement,
      region === 'US' ? h.context.articleIndexLink(row.id) : h.$('catalog-title'));
  }
});

function nestedIndexHarness(responses, { openDemo = false } = {}) {
  const h = articleIndexHarness(responses, { openDemo });
  const { context } = h;
  context.names = [];
  context.location = new URL('https://cars.example/workshop');
  context.vehicle = responses[0].configuration;
  context.session.state = { authenticated: !openDemo, csrf: 'fixture-current', mode: 'firebase' };
  context.crypto = { randomUUID: () => 'tab-key' };
  context.history = {
    state: null,
    replaceState(state, _, path) {
      this.state = state;
      if (path) context.location = new URL(path, context.location);
    },
    pushState(state, _, path) { this.replaceState(state, _, path); },
  };
  runInNewContext(
    appSection('function updateURL(', 'function rememberOrderRoute(') +
    appSection('function openArticle(', 'function recentMediaURLs(') +
    appSection('function canReturnToRelatedArticle(', 'async function loadArticleView('),
    context,
  );
  return h;
}

test('linked readers reuse only scoped readiness and keep newly available index rows on Back', async () => {
  for (const scenario of ['canonical', 'source', 'preview', 'pending', 'off page', 'account', 'region', 'marker', 'no marker', 'stale']) {
    const root = { id: routeArticle, title: 'Pump', availability: 'pending' };
    const child = { id: routeOrder, title: 'Cover', availability: 'available', content_origin: 'canonical',
      canonical_revision_id: routeArticle };
    if (scenario === 'source' || scenario === 'preview') Object.assign(child, {
      content_origin: 'source', canonical_revision_id: null, source_body_preview: scenario === 'preview',
      source_revision_id: scenario === 'source' ? routeArticle : null,
    });
    if (scenario === 'pending') child.availability = 'pending';
    const h = nestedIndexHarness([{
      ...indexResponse('completed', { complete: true, items: scenario === 'off page' ? [root] : [root, child] }),
      configuration: { id: routeConfiguration, region: 'US' },
    }]);
    const { context, $ } = h;
    if (scenario === 'no marker') context.crypto = {};
    const opens = [];
    context.loadArticle = async (id, g, options) => opens.push({ id, options });
    context.updateURL();
    await h.load();
    const row = context.articleIndexLink(root.id);
    row.events.click({ button: 0, preventDefault() {} });
    const markReady = article => {
      context.currentArticle = { ...article, availability: 'available', content_origin: 'canonical',
        source_body_preview: false, canonical_revision_id: routeOrder,
        document: { blocks: [{ type: 'paragraph', text: 'Checked body.' }] } };
      context.rememberIndexArticleReadiness(
        { status: 200, data: { configuration: context.vehicle, article: context.currentArticle } }, context.viewGeneration,
      );
    };
    markReady(root);
    if (scenario === 'account') context.session.state.csrf = 'different';
    if (scenario === 'region') context.vehicle.region = 'CA';
    if (scenario === 'marker') context.history.state.workshopIndexRow.marker = 'different';
    if (scenario === 'stale') h.navigation.clear();
    context.openArticle(child.id, null, { referenceTitle: 'Cover instructions' });
    const { id, options } = opens[1];
    assert.equal(id, child.id);
    const retained = ['canonical', 'source'].includes(scenario);
    const eligible = retained || scenario === 'preview' || scenario === 'pending';
    assert.equal(options.preferRetained, retained, scenario);
    assert.equal(options.indexedArticle?.id, eligible ? child.id : undefined, scenario);
    if (eligible) {
      const detail = mediaArticle([{ type: 'paragraph', text: 'Cover instructions.' }], [], { id });
      const reader = retainedReaderHarness(() => ({ status: 200, data: { article: detail, configuration: reader.configuration } }));
      reader.context.access = 'owned';
      assert.equal(await reader.context.loadArticle(id, reader.g, options), true);
      assert.deepEqual(reader.calls.map(call => call.method || 'GET'), [scenario === 'pending' ? 'POST' : 'GET'], scenario);
    }
    if (!eligible && scenario !== 'off page') {
      assert.equal(root.availability, 'pending', scenario);
      continue;
    }
    markReady(child);
    await $('back').events.click();
    assert.equal(h.requests.length, 1);
    assert.equal(context.document.activeElement, row);
    assert.equal(row.dataset.retained, 'true', scenario);
    if (eligible) assert.equal(context.articleIndexLink(child.id).dataset.retained, 'true', scenario);
    for (const item of context.articles) assert.equal(item.document, undefined);
  }
});

test('Back to articles keeps the filtered index row across nested readers, history and reloads', async () => {
  const root = { id: routeArticle, title: 'Disc pads', category: 'brakes', availability: 'available' };
  const child = { id: routeOrder, title: 'Wheel', category: 'wheels', availability: 'available' };
  const other = { ...root, id: '44444444-4444-4444-8444-444444444444', title: 'Disc inspection' };
  const leaf = '55555555-5555-4555-8555-555555555555';
  const index = items => ({
    ...indexResponse('completed', { complete: true, items }),
    configuration: { id: scope.configuration_id, region: scope.region },
  });
  for (const change of ['cached', 'previous', 'reload', 'paged', 'paged reload', 'removed', 'category', 'query', 'vehicle', 'session']) {
    const fresh = index(change === 'removed' ? [other] : [other, root, child]);
    const h = nestedIndexHarness([index([root, other, child]), fresh], { openDemo: change === 'reload' });
    const { context, $ } = h;
    const paged = change.startsWith('paged');
    if (!paged) $('search').value = 'disc';
    context.articleCategory = 'brakes';
    context.updateURL();
    if (paged) await h.load();
    else await context.loadSavedSearch(h.navigation.next(), 'disc');
    const row = context.articleIndexLink(root.id);
    row.events.click({ button: 0, preventDefault() {} });
    context.currentArticle = root;
    context.openArticle(child.id, null, { referenceTitle: child.title, referenceFigure: '12A' });
    assert.equal(context.location.hash, '#workshop-reference-12A');
    context.currentArticle = child;
    const previous = { url: context.location, state: context.history.state };
    context.openArticle(leaf, null, { referenceTitle: 'Lifting' });
    assert.equal(context.location.hash, '');
    context.currentArticle = { id: leaf };
    assert.equal(context.history.state.workshopRelatedFrom, child.id, change);
    assert.equal(JSON.stringify(context.history.state).includes('fixture-current'), false);

    if (change === 'previous') {
      context.location = previous.url;
      context.history.state = previous.state;
      context.currentArticle = child;
    }
    if (paged || ['previous', 'reload', 'removed'].includes(change)) {
      context.clearProtected();
      context.access = 'owned';
      if (change.endsWith('reload')) context.articleIndexHistorySession = null;
    }
    if (change === 'category') context.articleCategory = '';
    if (change === 'query') $('search').value = 'disc pads';
    if (change === 'vehicle') context.vehicle = { ...context.vehicle, region: 'CA' };
    if (change === 'session') context.session.state.csrf = 'new-session';
    await $('back').events.click();
    await new Promise(setImmediate);
    if (paged || ['cached', 'previous', 'reload'].includes(change)) {
      assert.equal(context.document.activeElement?.parentElement?.dataset.articleId, root.id, change);
      if (paged) {
        const params = new URL(h.requests.at(-1).path, context.location).searchParams;
        assert.equal(params.get('anchor'), change === 'paged' ? root.id : null, change);
      } else assert.equal(context.location.searchParams.get('q'), 'disc');
      assert.equal(context.location.searchParams.get('category'), 'brakes');
      if (change === 'cached') {
        assert.equal(context.document.activeElement, row);
        assert.equal(h.requests.length, 1);
      }
    } else assert.equal(context.document.activeElement, $('catalog-title'), change);
  }
});

test('Back reuses exact readiness from the first readable source or publication', async t => {
  for (const origin of ['source', 'canonical']) {
    await t.test(origin, async () => {
      const h = await openedIndexHistory();
      assert.equal(h.link.dataset.retained, 'false');
      const article = { id: 'first', availability: 'available', content_origin: origin,
        document: { blocks: [{ type: 'paragraph', text: 'Protected article body.' }] },
        source_revision_id: routeConfiguration,
        canonical_revision_id: origin === 'canonical' ? routeArticle : null };
      h.context.currentArticle = article;
      h.context.searchItems = [{ id: 'first', title: 'Search result title' }];
      h.context.rememberIndexArticleReadiness(
        { status: 200, data: { configuration: h.context.vehicle, article } }, h.context.viewGeneration,
      );
      h.$('back').events.click();
      h.returnToIndex();
      assert.equal(h.link.dataset.retained, 'true');
      assert.equal(h.context.document.activeElement, h.link);
      assert.equal(h.context.currentArticle, null);
      assert.equal(h.requests.length, 1);
      assert.equal(h.context.articles[0].document, undefined);
      assert.equal(h.context.searchItems[0].document, undefined);
      assert.equal(h.context.searchItems[0].source_revision_id, routeConfiguration);
      assert.equal(h.context.searchItems[0].title, 'Search result title');
      let reopened;
      h.context.openArticle = (id, _link, options) => { reopened = { id, preferRetained: options.preferRetained }; };
      h.link.events.click({ button: 0, preventDefault() {} });
      assert.deepEqual(reopened, { id: 'first', preferRetained: true });
    });
  }
});

test('Back follows a newly readable search hit across pages with and without a category filter', async () => {
  for (const category of ['', 'engine']) {
    const items = Array.from({ length: 101 }, (_, i) => ({
      id: i === 100 ? routeArticle : `engine-${i}`, title: `Oil pump ${i}`, category: 'engine', availability: 'pending',
    }));
    const categories = [{ id: 'engine', label: 'Engine', count: items.length }];
    if (category) {
      items.unshift(...Array.from({ length: 100 }, (_, i) => ({
        id: `brakes-${i}`, title: `Brake pump ${i}`, category: 'brakes', availability: 'available',
      })));
      categories.push({ id: 'brakes', label: 'Brakes', count: 100 });
    }
    const h = await openedIndexHistory([{
      ...indexResponse('completed', { complete: true, items }), categories,
      configuration: { id: scope.configuration_id, region: scope.region },
    }], { next: true, query: 'pump', category });
    assert.equal(h.$('article-page-range').textContent, '101–101 of 101');
    assert.equal(h.context.articleIndexLink(routeArticle), h.link);
    const article = {
      id: routeArticle, availability: 'available', content_origin: 'source', source_revision_id: routeOrder,
      document: { blocks: [{ type: 'paragraph', text: 'Now available.' }] },
    };
    h.context.currentArticle = article;
    h.context.rememberIndexArticleReadiness(
      { status: 200, data: { configuration: h.context.vehicle, article } }, h.context.viewGeneration,
    );
    h.$('back').events.click();
    await h.returnToIndex();
    assert.equal(h.$('article-page-range').textContent, '1–100 of 101');
    assert.equal(h.context.document.activeElement, h.link);
    assert.equal(h.context.articleIndexLink(routeArticle), h.link);
    assert.equal(h.link.scrollOptions.block, 'center');
    assert.equal(h.link.dataset.retained, 'true');
    assert.equal(h.$('search').value, 'pump');
    assert.equal(h.context.articleCategory, category);
    assert.equal(h.requests.length, 1);
    assert.deepEqual(h.restores, []);
  }
});

test('Back restores a local match moved to another page by a late search response', async () => {
  const descriptors = pageFixtureArticles.slice(0, 101).map((item, index) => ({
    ...item, availability: index === 0 ? 'pending' : 'available',
  }));
  const [pending, ...ready] = descriptors;
  for (const removed of [false, true]) {
    const search = deferredAuthOperation();
    const h = nestedIndexHarness([pagedIndexResponse(0, { descriptors }), () => search.promise]);
    const { context, $ } = h;
    context.updateURL();
    await h.load();
    $('search').value = 'service';
    $('search').events.input({ inputType: 'insertFromPaste' });
    const original = context.articleIndexLink(pending.id);
    const indexURL = context.location;
    context.history.back = () => {
      context.location = indexURL;
      context.restoreHistoryEntry();
    };
    original.events.click({ button: 0, preventDefault() {} });
    $('article-title').focus();
    search.resolve(indexResponse('completed', { complete: true, items: removed ? ready : descriptors }));
    await new Promise(setImmediate);
    assert.equal(context.articleIndexLink(pending.id)?.href, undefined);

    $('back').events.click();
    assert.equal(h.requests.length, 2);
    if (removed) {
      assert.ok(context.document.activeElement === $('catalog-title'));
    } else {
      const restored = context.articleIndexLink(pending.id);
      assert.equal($('article-page-range').textContent, '101–101 of 101');
      assert.ok(restored && restored !== original);
      assert.equal(context.document.activeElement.parentElement?.dataset.articleId, pending.id);
      assert.equal(restored.scrollOptions.block, 'center');
    }
  }
});

test('a late search keeps a visible focused result onscreen without pulling readers back', async () => {
  for (const top of [220, -180, 940]) {
    const search = deferredAuthOperation();
    const descriptors = pageFixtureArticles.slice(0, 200).map((item, index) => ({
      ...item, availability: index === 0 ? 'pending' : 'available',
    }));
    const initial = descriptors.map(item => ({ ...item, availability: 'pending' }));
    const h = nestedIndexHarness([pagedIndexResponse(0, { descriptors: initial }), () => search.promise]);
    h.context.updateURL();
    await h.load();
    h.$('search').value = 'service';
    h.$('search').events.input({ inputType: 'insertFromPaste' });
    const link = h.context.articleIndexLink(descriptors[0].id);
    assert.ok(link.parentElement === h.$('articles').firstElementChild.firstElementChild);
    link.focus();
    link.getBoundingClientRect = () => {
      const moved = link.parentElement === h.$('articles').firstElementChild.children[99];
      const y = moved ? 7500 : top;
      return { top: y, bottom: y + 60 };
    };
    search.resolve(indexResponse('completed', { complete: true, items: descriptors }));
    await new Promise(setImmediate);
    assert.equal(h.context.document.activeElement, link);
    assert.equal(h.$('article-page-range').textContent, '101–200 of 200');
    assert.equal(link.scrollOptions?.block, top === 220 ? 'center' : undefined);
  }
});

test('an incomplete list and a failed search keep title-only articles distinct from readable results', async () => {
  const item = { id: 'first', title: 'Oil pump', availability: 'unavailable', content_status: 'list_only' };
  const delayed = deferredAuthOperation();
  const h = articleIndexHarness([indexResponse('failed', { items: [item] }), () => delayed.promise]);
  await h.load();
  assert.match(h.$('catalog-count').textContent, /1 article listed so far\. Select a title/);
  assert.match(h.$('activity-text').textContent, /browse the titles/);
  const badge = h.context.articleIndexLink(item.id).children[1].children[1];
  h.$('search').value = 'pump';
  h.$('search').events.input();
  assert.equal(badge.hidden, false);
  assert.equal(badge.textContent, 'Check availability');
  delayed.reject(new Error('Search failed'));
  await new Promise(setImmediate);
  assert.match(h.$('catalog-count').textContent, /could not refresh/);
  assert.equal(badge.hidden, false);
});

test('a requested title shows its pending state on Back without copying job or article data', async () => {
  const row = { id: 'first', title: 'Oil pump', availability: 'unavailable', content_status: 'list_only' };
  const second = { ...row, id: 'second', title: 'Pump cover' };
  const h = await openedIndexHistory([indexResponse('completed', { complete: true, items: [row, second] })]);
  assert.match(h.$('catalog-count').textContent, /2 articles\. Select a title to check availability/);
  assert.equal(h.link.children[1].children[1].hidden, true);
  const article = { ...row, processing: { job_id: 'private', state: 'queued' } };
  h.context.currentArticle = article;
  h.context.rememberIndexArticleReadiness(
    { status: 202, data: { configuration: h.context.vehicle, article } }, h.context.viewGeneration,
  );
  h.$('back').events.click();
  await h.returnToIndex();
  assert.equal(h.$('catalog-count').textContent, '2 articles');
  assert.equal(h.link.children[1].children[1].textContent, 'Preparing');
  assert.equal(h.link.children[1].children[1].className, 'article-pending');
  assert.equal(h.context.articleIndexLink('second').children[1].children[1].textContent, 'Check availability');
  assert.equal(row.processing, undefined);
  assert.equal(h.requests.length, 1);
  assert.equal(h.context.document.activeElement, h.link);
});

test('Back updates only the originating rows after a pending article shows its supplier preview', async () => {
  const h = await openedIndexHistory();
  const other = { id: 'other', title: 'First procedure', availability: 'pending' };
  h.context.articles.push(other);
  h.context.searchItems = [{ id: 'first', title: 'Exact search hit', availability: 'pending' }];
  const badge = h.link.children[1].children[1];
  assert.equal(badge.hidden, true);
  const article = { id: 'first', availability: 'available', content_origin: 'source',
    content_status: 'content_partial', source_body_preview: true, source_revision_id: null,
    canonical_revision_id: null, document: { blocks: [{ type: 'paragraph', text: 'Licensed fixture body.' }] },
    images: [{ url: '/v1/catalog/images/fixture' }],
  };
  h.context.currentArticle = article;
  h.context.rememberIndexArticleReadiness(
    { status: 200, data: { configuration: h.context.vehicle, article } }, h.context.viewGeneration,
  );
  h.$('back').events.click();
  h.returnToIndex();
  assert.equal(h.requests.length, 1);
  assert.equal(h.context.document.activeElement, h.link);
  assert.equal(h.context.currentArticle, null);
  assert.equal(badge.hidden, false);
  assert.equal(badge.textContent, 'Preview available');
  assert.equal(h.link.dataset.retained, 'false');
  for (const item of [h.context.articles[0], h.context.searchItems[0]]) {
    assert.equal(item.availability, 'available');
    assert.equal(item.source_body_preview, true);
    assert.equal(item.document, undefined);
    assert.equal(item.images, undefined);
  }
  assert.equal(h.context.searchItems[0].title, 'Exact search hit');
  assert.equal(other.availability, 'pending');
  assert.equal(other.source_body_preview, undefined);
});

test('Back ignores an invalid preview, mismatched scope, or obsolete index response', async t => {
  for (const scenario of ['preview with a revision', 'wrong vehicle', 'wrong article', 'wrong account', 'old navigation']) {
    await t.test(scenario, async () => {
      const h = await openedIndexHistory();
      const article = { id: 'first', availability: 'available', content_origin: 'source',
        source_revision_id: scenario === 'preview with a revision' ? routeConfiguration : null,
        source_body_preview: true, body: 'Protected source.' };
      h.context.currentArticle = article;
      const configuration = { ...h.context.vehicle };
      const generation = scenario === 'old navigation' ? new NavigationGeneration().next() : h.context.viewGeneration;
      if (scenario === 'wrong vehicle') configuration.region = 'CA';
      if (scenario === 'wrong article') article.id = 'different';
      const stamp = h.context.session.state.csrf;
      if (scenario === 'wrong account') h.context.session.state.csrf = 'replaced';
      h.context.rememberIndexArticleReadiness({ status: 200, data: { configuration, article } }, generation);
      h.context.session.state.csrf = stamp;
      h.$('back').events.click();
      h.returnToIndex();
      assert.equal(h.link.dataset.retained, 'false');
      assert.equal(h.link.children[1].children[1].hidden, true);
      assert.equal(h.requests.length, 1);
    });
  }
});

test('a captured supplier preview has its own index label until the article is stored', async () => {
  const preview = { id: 'first', title: 'First procedure', availability: 'available',
    content_origin: 'source', content_status: 'content_partial', source_body_preview: true };
  const h = await openedIndexHistory([indexResponse('completed', { complete: true, items: [preview] })]);
  const badge = h.link.children[1].children[1];
  assert.equal(badge.hidden, false);
  assert.equal(badge.textContent, 'Preview available');
  const article = { ...preview, source_body_preview: undefined, source_revision_id: routeConfiguration,
    body: 'Stored source' };
  h.context.currentArticle = article;
  h.context.rememberIndexArticleReadiness(
    { status: 200, data: { configuration: h.context.vehicle, article } }, h.context.viewGeneration,
  );
  h.$('back').events.click();
  h.returnToIndex();
  assert.equal(badge.textContent, 'Ready to read');
  assert.equal(h.link.dataset.retained, 'true');
  assert.equal(h.context.articles[0].body, undefined);
});

test('in-app Back falls back to its index heading when the prior link is gone', async () => {
  const h = await openedIndexHistory();
  h.$('articles').replaceChildren();
  h.$('back').events.click();
  h.returnToIndex();
  assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  assert.equal(h.$('catalog-title').scrollOptions?.behavior, 'instant');
  assert.equal(h.$('catalog-title').scrollOptions?.block, 'nearest');
  assert.deepEqual(h.restores, []);
});

test('browser Back revalidates the index and only carries the originating article for the exact current session and scope', async () => {
  for (const change of ['browser', 'account', 'region']) {
    const h = await openedIndexHistory();
    if (change !== 'browser') {
      h.$('back').events.click();
      if (change === 'account') h.context.session.state.csrf = 'fixture-replaced';
      else h.context.vehicle.region = 'CA';
    }
    h.returnToIndex();
    assert.deepEqual(h.restores, [{ focusArticle: change === 'browser' ? 'first' : '' }], change);
    assert.notEqual(h.context.document.activeElement, h.link, change);
  }
});

test('a history return focuses the same authorized article after revalidation or the heading if removed', async () => {
  const wanted = { id: 'original-id', title: 'Original pump procedure' };
  const other = { id: 'alternate-id', title: wanted.title };
  for (const retained of [true, false]) {
    const held = deferredAuthOperation();
    const h = articleIndexHarness([() => held.promise]);
    const opening = h.context.loadArticles(h.navigation.next(), '', { focusArticle: wanted.id });
    assert.equal(h.context.document.activeElement, null);
    assert.equal(h.$('articles').children.length, 0);
    held.resolve(indexResponse('completed', { complete: true, items: retained ? [other, wanted] : [other] }));
    await opening;
    assert.equal(h.context.document.activeElement, retained
      ? h.$('articles').firstElementChild.children[1].firstElementChild
      : h.$('catalog-title'));
    if (retained) {
      assert.match(h.context.document.activeElement.href, /article=original-id/);
      assert.equal(h.context.document.activeElement.scrollOptions.behavior, 'instant');
      assert.equal(h.context.document.activeElement.scrollOptions.block, 'center');
    }
    assert.deepEqual(h.requests.map(request => request.path), ['/v1/catalog/vehicles/B/articles?region=US']);
  }
});

test('a revalidated search return focuses its exact originating hit', async () => {
  const wanted = { id: 'original-id', title: 'Oil pump' };
  const h = articleIndexHarness([{
    ...indexResponse('completed', { complete: true, items: [wanted] }),
    configuration: { id: 'B', region: 'US' },
  }]);
  h.$('search').value = 'pump';
  await h.context.loadSavedSearch(h.navigation.next(), 'pump', wanted.id);
  assert.equal(h.context.document.activeElement, h.$('articles').firstElementChild.firstElementChild.firstElementChild);
  assert.deepEqual(h.requests.map(request => request.path), ['/v1/catalog/vehicles/B/articles?q=pump&region=US']);
});

test('a history return shows loaded matches and restores focus after the protected search responds', async () => {
  const wanted = { id: 'original-id', title: 'Oil pump' };
  const other = { id: 'other-id', title: wanted.title };
  const configuration = { id: 'B', region: 'US' };
  for (const outcome of ['retained', 'removed', 'user moved focus']) {
    const search = deferredAuthOperation();
    const h = articleIndexHarness([
      () => Promise.reject(Object.assign(new Error('Temporarily unavailable'), { status: 503 })),
      { ...indexResponse('completed', { complete: true, items: [other, wanted] }), configuration },
      () => search.promise,
    ]);
    h.$('search').value = 'pump';
    const generation = h.navigation.next();
    h.$('article-title').focus();
    assert.equal(await h.context.loadSavedSearch(generation, 'pump', wanted.id), false);
    await h.context.loadArticles(generation, '', { focusArticle: wanted.id });
    assert.deepEqual(h.$('articles').firstElementChild.children.map(row => row.dataset.articleId), [other.id, wanted.id]);
    if (outcome === 'user moved focus') h.$('search').focus();
    else if (h.context.document.activeElement === h.$('article-title'))
      h.context.document.activeElement = h.context.document.body;
    search.resolve({ ...indexResponse('completed', { complete: true,
      items: outcome === 'removed' ? [other] : [other, wanted] }), configuration });
    await new Promise(setImmediate);
    const exactLink = h.$('articles').firstElementChild.children[1]?.firstElementChild;
    assert.equal(h.context.document.activeElement, outcome === 'retained' ? exactLink :
      outcome === 'removed' ? h.$('catalog-title') : h.$('search'), outcome);
    if (outcome === 'retained') {
      assert.match(exactLink.href, /article=original-id/);
      assert.equal(exactLink.scrollOptions.behavior, 'instant');
    }
    assert.deepEqual(h.requests.map(({ path }) => path), [
      '/v1/catalog/vehicles/B/articles?q=pump&region=US', '/v1/catalog/vehicles/B/articles?region=US',
      '/v1/catalog/vehicles/B/articles?q=pump&region=US',
    ]);
  }
});

test('complete saved search uses its scoped response and loads the full index only when cleared', async () => {
  const configuration = { id: 'B', region: 'US', year: 2024, make: 'Fixture', model: 'Touring' };
  const hit = { id: 'only-match', title: 'Oil pump repair' };
  const h = articleIndexHarness([
    { ...indexResponse('completed', { complete: true, items: [hit] }), configuration },
    { ...indexResponse('completed', { complete: true, items: [hit, { id: 'different', title: 'Brake pads' }] }), configuration },
  ]);
  h.$('search').value = 'pump';
  assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'pump'), true);
  assert.deepEqual(h.requests.map(({ path }) => path), ['/v1/catalog/vehicles/B/articles?q=pump&region=US']);
  assert.equal(h.context.vehicle.model, 'Touring');
  assert.equal(h.context.indexLoaded, false);
  assert.equal(h.context.access, 'owned');
  assert.equal(h.$('catalog-count').textContent, '1 article');
  assert.equal(h.$('articles').children[0].children.length, 1);
  assert.match(h.$('completion-status').textContent, /search ready/i);

  h.$('search').value = '';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.deepEqual(h.requests.map(({ path }) => path), [
    '/v1/catalog/vehicles/B/articles?q=pump&region=US', '/v1/catalog/vehicles/B/articles?region=US',
  ]);
  assert.equal(h.context.indexLoaded, true);
  assert.equal(h.$('articles').children[0].children.length, 2);
});

test('a saved demo search and the return from its reader load only scoped, readable matches until cleared', async () => {
  const configuration = { id: routeConfiguration, region: 'US' };
  const match = { id: routeArticle, title: 'Relay test', category: 'electrical', availability: 'available' };
  const missing = { ...match, id: routeOrder, availability: 'unavailable' };
  const result = { ...indexResponse('completed', { complete: true, items: [missing, match] }), configuration };
  const h = articleIndexHarness([result, result, result], { openDemo: true });
  const { context, $, navigation } = h;
  Object.assign(context, {
    vehicle: configuration, validScope, sessionRequest: null, articleCategory: 'electrical',
    location: new URL('https://cars.example/workshop?demo=1&q=relay&category=electrical&region=US&configuration=' + configuration.id),
  });
  runInNewContext(appSection('async function selectVehicle(', 'function hasSettledPartialSearch('), context);
  $('search').value = 'relay';
  await context.selectVehicle(navigation.next(), '', { savedLink: true, quoteMode: 'skip' });
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].path, '/v1/catalog/vehicles/' + configuration.id + '/articles?q=relay&region=US&demo=1');
  assert.equal(context.indexLoaded, false);
  assert.equal($('articles').firstElementChild.children.length, 1);
  const link = new URL(context.articleIndexLink(match.id).href, context.location);
  for (const key of ['demo', 'q', 'category', 'region', 'configuration'])
    assert.equal(link.searchParams.get(key), context.location.searchParams.get(key));
  context.clearProtected();
  context.access = 'owned';
  await context.showReturnedArticleIndex(null, match.id);
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[1].path, h.requests[0].path);
  assert.equal(context.document.activeElement, context.articleIndexLink(match.id));
  $('search').value = '';
  $('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.requests.length, 3);
  assert.equal(h.requests[2].path, '/v1/catalog/vehicles/' + configuration.id + '/articles?region=US&demo=1');
});

test('Back from a paid reader restores a saved search and category before loading the index', async () => {
  const configuration = { id: 'B', region: 'US' };
  const hit = { id: routeArticle, title: 'Relay test', category: 'electrical', availability: 'available' };
  const other = { ...hit, id: routeOrder, category: 'engine' };
  const results = { ...indexResponse('completed', { complete: true, items: [other, hit] }), configuration };
  const h = articleIndexHarness([results, { ...results, items: [hit], category: 'electrical' }]);
  const { context, $ } = h;
  context.session.state.authenticated = true;
  context.access = 'owned';
  context.articleCategory = 'electrical';
  $('search').value = 'relay';
  await context.showReturnedArticleIndex(null, hit.id);
  assert.deepEqual(h.requests.map(r => r.path), ['/v1/catalog/vehicles/B/articles?q=relay&region=US']);
  assert.equal(context.indexLoaded, false);
  assert.equal($('articles').firstElementChild.children.length, 1);
  assert.equal(context.document.activeElement, context.articleIndexLink(hit.id));

  $('search').value = '';
  $('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[1].path, '/v1/catalog/vehicles/B/articles?category=electrical&region=US');
  assert.equal(h.requests[1].prefer, paidPagePreferences);
  assert.equal(context.indexLoaded, true);
});

test('Back from a paid reader falls back to the index only for a recoverable search failure', async () => {
  const hit = { id: routeArticle, title: 'Relay test', availability: 'available' };
  const result = { ...indexResponse('completed', { complete: true, items: [hit] }), configuration: { id: 'B', region: 'US' } };
  for (const status of [401, 403, 410, 503]) {
    const h = articleIndexHarness([() => Promise.reject(Object.assign(new Error('Search failed'), { status })), result, result]);
    h.context.session.state.authenticated = true;
    h.context.access = 'owned';
    h.$('search').value = 'relay';
    await h.context.showReturnedArticleIndex(null, hit.id);
    await new Promise(setImmediate);
    const scoped = '/v1/catalog/vehicles/B/articles?q=relay&region=US';
    if (status === 503) {
      assert.deepEqual(h.requests.map(r => r.path), [scoped, '/v1/catalog/vehicles/B/articles?region=US', scoped]);
      assert.equal(h.context.document.activeElement, h.context.articleIndexLink(hit.id));
    } else {
      assert.deepEqual(h.requests.map(r => r.path), [scoped]);
      assert.equal(h.shown.at(-1), 'welcome');
      assert.equal(h.context.access, 'unknown');
      assert.equal(h.context.searchItems, null);
    }
  }
});

test('leaving a paid reader return cancels the saved search without moving focus or loading the index', async () => {
  const response = deferredAuthOperation();
  const h = articleIndexHarness([() => response.promise]);
  h.context.session.state.authenticated = true;
  h.context.access = 'owned';
  h.$('search').value = 'relay';
  const pending = h.context.showReturnedArticleIndex();
  h.navigation.next();
  h.$('year').focus();
  response.resolve({ ...indexResponse('completed', { complete: true }), configuration: { id: 'B', region: 'US' } });
  await pending;
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].path, '/v1/catalog/vehicles/B/articles?q=relay&region=US');
  assert.equal(h.requests[0].signal.aborted, true);
  assert.equal(h.context.searchItems, null);
  assert.deepEqual(h.shown, []);
  assert.equal(h.context.document.activeElement, h.$('year'));
});

test('refreshing demo search rejects results for another vehicle or region', async () => {
  for (const configuration of [{ id: 'B', region: 'CA' }, { id: 'C', region: 'US' }]) {
    const item = { id: 'other', title: 'Relay', availability: 'available' };
    const h = articleIndexHarness([
      indexResponse('completed', { complete: true, items: [{ ...item, id: 'current', title: 'Pump' }] }),
      { ...indexResponse('completed', { complete: true, items: [item] }), configuration },
    ], { openDemo: true });
    await h.load();
    h.$('search').value = 'relay';
    h.$('search').events.input({ inputType: 'insertFromPaste' });
    await new Promise(setImmediate);
    assert.equal(h.context.searchItems, null);
    assert.equal(h.context.searchError, true);
    assert.equal(h.context.articleIndexLink(item.id), undefined);
  }
});

test('saved search only shows results from a current exact-scope response', async () => {
  for (const configuration of [null, { id: 'B', region: 'CA' }, { id: 'C', region: 'US' }]) {
    const h = articleIndexHarness([{ ...indexResponse('completed', { complete: true }), configuration }]);
    assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'pump'), false);
    assert.equal(h.context.access, '');
    assert.deepEqual(h.shown, []);
  }
  const response = deferredAuthOperation();
  const h = articleIndexHarness([() => response.promise]);
  const opening = h.context.loadSavedSearch(h.navigation.next(), 'pump');
  h.navigation.clear();
  response.resolve({ ...indexResponse('completed', { complete: true }), configuration: { id: 'B', region: 'US' } });
  assert.equal(await opening, true);
  assert.equal(h.context.searchItems, null);
  assert.deepEqual(h.shown, []);
});

test('saved search still treats a grant denial as an authorization error', async () => {
  const denial = Object.assign(new Error('Access required'), { status: 403, code: 'ENTITLEMENT_REQUIRED' });
  const h = articleIndexHarness([() => Promise.reject(denial)]);
  await assert.rejects(h.context.loadSavedSearch(h.navigation.next(), 'pump'), denial);
  assert.deepEqual(h.shown, []);
});

test('a saved long title uses one protected exact search and retains its article link', async () => {
  const title = { id: 'long-title', title: longArticleTitle };
  const h = articleIndexHarness([{
    ...indexResponse('completed', { complete: true, items: [title] }),
    configuration: { id: 'B', region: 'US' },
  }]);
  h.context.location = new URL(`https://cars.example/workshop/?configuration=B&region=US&q=${encodeURIComponent(longArticleTitle)}`);
  h.$('search').value = h.context.location.searchParams.get('q');
  const generation = h.navigation.next();
  assert.equal(await h.context.loadSavedSearch(generation, h.$('search').value, title.id), true);
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].signal, generation.signal);
  assert.deepEqual(Object.fromEntries(new URL(h.requests[0].path, h.context.location).searchParams), {
    title: longArticleTitle, region: 'US',
  });
  assert.equal(h.context.indexLoaded, false);
  const link = h.context.document.activeElement;
  const route = new URL(link.href, h.context.location).searchParams;
  assert.equal(route.get('article'), title.id);
  assert.equal(route.get('q'), longArticleTitle);
  assert.equal(route.has('title'), false);
});

test('complete saved search can show an exact no-match result before the full index', async () => {
  const h = articleIndexHarness([{
    ...indexResponse('completed', { complete: true }), configuration: { id: 'B', region: 'US' },
  }]);
  h.$('search').value = 'alternator';
  assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'alternator'), true);
  assert.match(h.$('no-results').textContent, /no articles match this search/i);
  assert.equal(h.requests.length, 1);
});

test('a saved search on a confirmed empty catalog shows availability without another read', async () => {
  const empty = indexResponse('completed', { complete: true });
  const h = articleIndexHarness([{
    ...empty, configuration: { id: 'B', region: 'US' }, progress: { ...empty.progress, catalog_empty: true },
  }]);
  h.$('search').value = 'alternator';
  assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'alternator'), true);
  assert.equal(h.$('no-results').textContent, 'No articles are currently available for this vehicle.');
  assert.equal(h.$('completion-status').textContent, 'No articles are currently available for this vehicle.');
  assert.equal(h.$('activity').hidden, true);
  assert.equal(h.$('article-search').hidden, true);
  h.$('search').value = 'starter';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.$('catalog-count').textContent, '0 articles');
  assert.equal(h.$('no-results').textContent, 'No articles are currently available for this vehicle.');
  assert.equal(h.requests.length, 1);
});

test('partial saved search displays matches while waiting for the full index', async () => {
  const configuration = { id: 'B', region: 'US' };
  const hit = { id: 'a', title: 'Pump repair', availability: 'available', source_revision_id: 'first' };
  const full = deferredAuthOperation();
  const response = { ...indexResponse('completed', { complete: true, items: [hit] }), configuration };
  const h = articleIndexHarness([
    { ...indexResponse('running', { hydrating: true, items: [hit] }), configuration },
    () => full.promise,
    response,
  ]);
  h.$('search').value = 'pump';
  const opening = h.context.loadSavedSearch(h.navigation.next(), 'pump');
  await new Promise(setImmediate);
  assert.equal(h.$('articles').children[0].children.length, 1);
  assert.match(h.$('catalog-count').textContent, /^1 article so far\.$/);
  assert.equal(h.context.indexLoaded, false);
  full.resolve(response);
  assert.equal(await opening, true);
  assert.equal(h.context.indexLoaded, true);
  assert.deepEqual(h.requests.map(({ path }) => path), [
    '/v1/catalog/vehicles/B/articles?q=pump&region=US',
    '/v1/catalog/vehicles/B/articles?region=US',
    '/v1/catalog/vehicles/B/articles?q=pump&region=US',
  ]);
});

test('a saved search on a settled partial index loads the full index only when cleared', async () => {
  const configuration = { id: 'B', region: 'US' };
  const hit = { id: 'a', title: 'Pump repair', availability: 'available' };
  const failed = { status: 'failed', processed: 1, total: 2, retryable: false };
  for (const items of [[hit], []]) {
    const h = articleIndexHarness([
      { ...indexResponse('failed', { items }), progress: failed, configuration },
      { ...indexResponse('failed', { items: [hit] }), progress: failed, configuration },
    ]);
    h.$('search').value = 'pump';
    assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'pump'), true);
    assert.equal(h.context.indexLoaded, false);
    assert.equal(h.context.indexFailed, true);
    assert.deepEqual(h.requests.map(({ path }) => path), ['/v1/catalog/vehicles/B/articles?q=pump&region=US']);
    assert.match(h.$('catalog-count').textContent, /available so far/);
    if (!items.length) {
      assert.equal(h.$('no-results').textContent, 'No available articles match this search.');
      assert.match(h.statuses.at(-1).text, /Some articles could not be loaded/);
    }

    h.$('search').value = '';
    h.$('search').events.input();
    await new Promise(setImmediate);
    assert.equal(h.context.indexLoaded, true);
    assert.equal(h.$('articles').children[0].children.length, 1);
    assert.deepEqual(h.requests.map(({ path }) => path), [
      '/v1/catalog/vehicles/B/articles?q=pump&region=US',
      '/v1/catalog/vehicles/B/articles?region=US',
    ]);
  }
});

test('article category controls filter the readable demo and search matches together', async () => {
  const brakes = { id: 'a', title: 'Brake pads', availability: 'available', category: 'brakes' };
  const engine = { id: 'b', title: 'Oil pump', availability: 'available', category: 'engine' };
  const unavailable = { ...engine, id: 'c', availability: 'unavailable' };
  const categories = [{ id: 'brakes', label: 'Brakes', count: 1 }, { id: 'engine', label: 'Engine', count: 1 }];
  const h = articleIndexHarness([
    { ...indexResponse('completed', { complete: true, items: [brakes, engine, unavailable] }), categories },
    indexResponse('completed', { complete: true, items: [engine, unavailable] }),
  ], { openDemo: true });
  await h.load();
  const buttons = h.$('category-list').children;
  const select = h.$('article-category');
  const rows = h.$('articles').firstElementChild;
  assert.deepEqual(select.children.map(option => option.textContent), ['All articles (2)', 'Brakes (1)', 'Engine (1)']);
  buttons[1].events.click();
  assert.equal(select.value, 'brakes');
  assert.equal(buttons[1].getAttribute('aria-pressed'), 'true');
  assert.equal(rows.children.length, 1);
  assert.equal(rows.firstElementChild.firstElementChild.children[1].firstElementChild.textContent, 'Brakes');
  assert.equal(h.requests.length, 1);
  h.$('search').value = 'oil';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(rows.children.length, 0);
  assert.match(h.$('no-results').textContent, /All articles/);
  assert.deepEqual(select.children.map(option => option.textContent), ['All articles (1)', 'Brakes (0)', 'Engine (1)']);
  select.value = 'engine';
  select.events.change();
  assert.equal(rows.firstElementChild.dataset.articleId, engine.id);
  assert.equal(rows.children.length, 1);
  assert.equal(h.requests.length, 2);
  h.context.invalidate();
  assert.equal(h.context.articleCategory, '');
  assert.equal(h.$('category-list').children.length, 0);
  assert.equal(select.children.length, 0);
  assert.equal(h.$('article-categories').hidden, true);
});

test('article categories use the whole paid index before paging and restore after search', async () => {
  const descriptors = pageFixtureArticles.map((article, i) => ({ ...article, category: i < 102 ? 'engine' : 'brakes' }));
  const brakes = descriptors.slice(102);
  const categories = [{ id: 'brakes', label: 'Brakes', count: 103 }, { id: 'engine', label: 'Engine', count: 102 }];
  const page = (offset, items) => ({ ...pagedIndexResponse(offset, { descriptors: items }), categories });
  const h = articleIndexHarness([
    page(0, descriptors), page(0, brakes), page(100, brakes),
    indexResponse('completed', { complete: true, items: [descriptors[0], brakes[0]] }),
    page(0, descriptors.slice(0, 102)), page(0, descriptors),
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  const rows = h.$('articles').firstElementChild;
  assert.equal(h.$('article-category').children[1].textContent, 'Brakes (103)');
  await h.context.chooseArticleCategory('brakes');
  assert.equal(h.requests[1].path.split('?')[1], 'category=brakes&region=US');
  assert.equal(h.$('article-page-range').textContent, '1–100 of 103');
  assert.equal(rows.firstElementChild.dataset.articleId, brakes[0].id);
  await h.context.moveArticlePage(1);
  assert.equal(h.requests[2].path.split('?')[1], 'offset=100&category=brakes&region=US');
  assert.equal(rows.children.length, 3);
  h.$('search').value = 'service';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(rows.firstElementChild.dataset.articleId, brakes[0].id);
  await h.context.chooseArticleCategory('engine');
  assert.equal(rows.firstElementChild.dataset.articleId, descriptors[0].id);
  h.$('search').value = '';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.requests[4].path.split('?')[1], 'category=engine&region=US');
  assert.equal(h.$('article-page-range').textContent, '1–100 of 102');
  await h.context.chooseArticleCategory('');
  assert.equal(h.requests[5].path.split('?')[1], 'region=US');
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
});

test('a saved article category skips the unfiltered bundle and ignores a superseded category read', async () => {
  const configuration = { id: 'B', region: 'US' };
  const stale = deferredAuthOperation();
  const categories = [{ id: 'brakes', label: 'Brakes', count: 1 }, { id: 'engine', label: 'Engine', count: 1 }];
  const response = (category) => ({
    ...indexResponse('completed', { complete: true, items: [{ id: category, title: category, category }] }),
    configuration, categories,
  });
  const h = articleIndexHarness([response('brakes'), () => stale.promise, response('brakes')]);
  h.context.articleCategory = 'brakes';
  await h.context.loadArticles(h.navigation.next(), '', { firstIndex: { value: response('engine') } });
  assert.equal(h.requests[0].path.split('?')[1], 'category=brakes&region=US');
  const pending = h.context.chooseArticleCategory('engine');
  await h.context.chooseArticleCategory('brakes');
  stale.resolve(response('engine'));
  await pending;
  assert.equal(h.requests[1].signal.aborted, true);
  assert.equal(h.$('article-category').value, 'brakes');
  assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, 'brakes');
});

test('an unavailable category read discards the previous protected index', async () => {
  const h = articleIndexHarness([
    { ...pagedIndexResponse(0), categories: [{ id: 'engine', label: 'Engine', count: 205 }] },
    () => Promise.reject(new CatalogRequestError('Vehicle unavailable', { status: 404 })),
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  await h.context.chooseArticleCategory('engine');
  assert.equal(h.context.access, 'unknown');
  assert.equal(h.context.articles.length, 0);
  assert.equal(h.$('article-categories').hidden, true);
  assert.equal(h.shown.at(-1), 'welcome');
});

test('open demo requests the real index and shows only readable articles', async () => {
  const ready = { id: 'ready', title: 'Stored procedure', availability: 'available' };
  const waiting = { id: 'waiting', title: 'Index only', availability: 'unavailable' };
  for (const snapshot of [
    { items: [ready, waiting] },
    { items: [ready], indexed_count: 2 },
  ]) {
    const h = articleIndexHarness([{
      ...indexResponse('completed', { complete: true }), ...snapshot,
    }], { openDemo: true });
    await h.load();
    assert.equal(h.requests[0].path, '/v1/catalog/vehicles/B/articles?region=US&demo=1');
    assert.equal(h.requests[0].prefer, 'workshop-demo-readable-index');
    assert.equal(h.$('articles').firstElementChild.children.length, 1);
    assert.equal(h.$('catalog-count').textContent, '1 available article');
    assert.equal(h.$('article-search').hidden, false);
    assert.equal(h.$('no-results').hidden, true);
  }
});

test('an empty public preview hands off the exact vehicle without polling or carrying demo state into Workshop', async () => {
  const complete = indexResponse('completed', { complete: true });
  for (const [snapshot, count] of [
    [{ complete: true, hydrating: false, items: [], indexed_count: 0 }, ''],
    [{ ...complete, indexed_count: 1 }, '1 article indexed for this vehicle.'],
    [{ ...complete, indexed_count: 1234 }, '1,234 articles indexed for this vehicle.'],
  ]) {
    const h = articleIndexHarness([snapshot], { openDemo: true });
    const selection = 'year=2013&make=mazda&model=3&configuration=B&region=US';
    h.context.location = new URL(`https://cars.example/workshop?demo=1&${selection}&category=brakes&q=caliper#figure`);
    h.$('search').value = 'caliper';
    await h.load();
    assert.equal(h.requests.length, 1);
    for (const id of ['article-search', 'article-categories', 'loading-progress', 'activity', 'cancel', 'retry'])
      assert.equal(h.$(id).hidden, true, id);
    assert.equal(h.$('catalog-count').textContent, count);
    assert.equal(h.$('no-results').hidden, false);
    assert.match(h.$('no-results').textContent, /No public previews/);
    assert.match(h.$('completion-status').textContent, /No public previews/);
    const link = h.$('no-results').children.find(child => child.tag === 'a');
    assert.equal(link.href, '/workshop?' + selection);
    assert.match(link.textContent, /Open this vehicle in Workshop/);
  }
});

test('a settled partial index with articles and no previews keeps the exact Workshop link', async () => {
  const configuration = { id: 'B', region: 'US' };
  const failed = { ...indexResponse('failed'), configuration, progress: { status: 'failed', processed: 1, retryable: false } };
  const snapshot = { ...failed, indexed_count: 4568 };
  for (const saved of [false, true]) {
    const h = articleIndexHarness(saved ? [failed, snapshot] : [snapshot], { openDemo: true });
    if (saved) {
      h.$('search').value = 'oil';
      assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'oil'), true);
    } else await h.load();
    assert.equal(h.requests.length, saved ? 2 : 1);
    assert.equal(h.context.indexComplete, false);
    assert.equal(h.$('activity').hidden, true);
    assert.equal(h.$('article-search').hidden, true);
    assert.equal(h.$('catalog-count').textContent, '4,568 articles indexed for this vehicle.');
    assert.match(h.$('no-results').textContent, /No public previews/);
    assert.equal(h.$('no-results').children.find(child => child.tag === 'a').href, '/workshop?configuration=B&region=US');
  }
  const empty = articleIndexHarness([{ ...failed, indexed_count: 0 }], { openDemo: true });
  await empty.load();
  assert.match(empty.$('activity-text').textContent, /could not be prepared/);
  const wrong = articleIndexHarness([{ ...snapshot, configuration: { id: 'A', region: 'US' } }], { openDemo: true });
  await assert.rejects(wrong.load(), /wrong vehicle/);
});

test('a settled partial preview miss with readable articles can be cleared without another request', async () => {
  const configuration = { id: 'B', region: 'US' };
  const failed = { ...indexResponse('failed'), configuration, progress: { status: 'failed', processed: 1, retryable: false } };
  const items = [{ id: 'a', title: 'Brake pads', availability: 'available' }];
  const h = articleIndexHarness([failed, { ...failed, indexed_count: 3699, items }], { openDemo: true });
  h.$('search').value = 'oil';
  assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'oil'), true);
  assert.equal(h.$('article-search').hidden, false);
  assert.equal(h.$('no-results').textContent, 'No available articles match this search.');
  assert.equal(h.$('catalog-count').textContent, '');
  h.$('search').value = '';
  h.$('search').events.input();
  assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, 'a');
  assert.equal(h.requests.length, 2);
});

test('a saved search with no readable matches checks for public previews before suggesting another query', async () => {
  const configuration = { id: 'B', region: 'US' };
  const selection = 'year=2013&make=mazda&model=3&configuration=B&region=US';
  const index = { ...indexResponse('completed', { complete: true }), configuration, indexed_count: 3525 };
  const missing = { id: 'missing', title: 'Oil pump', availability: 'unavailable' };
  for (const items of [[], [missing]]) {
    const preview = deferredAuthOperation();
    const h = articleIndexHarness([
      { ...indexResponse('completed', { complete: true, items }), configuration },
      () => preview.promise,
    ], { openDemo: true });
    h.context.location = new URL(`https://cars.example/workshop?demo=1&${selection}&q=oil&category=engine`);
    h.$('search').value = 'oil';
    const generation = h.navigation.next();
    const opening = h.context.loadSavedSearch(generation, 'oil', missing.id);
    await new Promise(setImmediate);
    assert.deepEqual(h.shown, []);
    assert.equal(h.requests[1].signal, generation.signal);
    assert.equal(h.requests[1].prefer, 'workshop-demo-readable-index');
    preview.resolve(index);
    assert.equal(await opening, true);
    assert.deepEqual(h.requests.map(({ path }) => path), [
      '/v1/catalog/vehicles/B/articles?q=oil&region=US&demo=1',
      '/v1/catalog/vehicles/B/articles?region=US&demo=1',
    ]);
    assert.equal(h.$('article-search').hidden, true);
    assert.equal(h.$('catalog-count').textContent, '3,525 articles indexed for this vehicle.');
    assert.match(h.$('no-results').textContent, /No public previews/);
    assert.equal(h.$('no-results').children.find(child => child.tag === 'a').href, '/workshop?' + selection);
    assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  }
});

test('a real saved preview miss keeps search available and reuses the index when cleared', async () => {
  const configuration = { id: 'B', region: 'US' };
  const available = { id: 'a', title: 'Brake pads', availability: 'available' };
  const miss = { ...indexResponse('completed', { complete: true }), configuration };
  const h = articleIndexHarness([miss, { ...miss, indexed_count: 3525, items: [available] }], { openDemo: true });
  h.$('search').value = 'oil';
  await h.context.loadSavedSearch(h.navigation.next(), 'oil');
  assert.equal(h.requests.length, 2);
  assert.equal(h.context.indexLoaded, true);
  assert.equal(h.$('article-search').hidden, false);
  assert.match(h.$('no-results').textContent, /No articles match this search/);
  assert.equal(h.$('no-results').children.length, 0);
  h.$('search').value = '';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.requests.length, 2);
  assert.equal(h.$('catalog-count').textContent, '1 available article');
  assert.ok(h.context.articleIndexLink(available.id));
});

test('a saved preview miss ignores a cancelled lookup and rejects an index for another vehicle or region', async () => {
  const miss = { ...indexResponse('completed', { complete: true }), configuration: { id: 'B', region: 'US' } };
  for (const configuration of [miss.configuration, { id: 'C', region: 'US' }, { id: 'B', region: 'CA' }]) {
    const preview = deferredAuthOperation();
    const h = articleIndexHarness([miss, () => preview.promise], { openDemo: true });
    h.$('search').value = 'oil';
    const opening = h.context.loadSavedSearch(h.navigation.next(), 'oil');
    await new Promise(setImmediate);
    const cancelled = configuration === miss.configuration;
    if (cancelled) h.navigation.clear();
    preview.resolve({ ...miss, configuration, indexed_count: 3525 });
    await assert.rejects(opening, cancelled ? { name: 'AbortError' } : /wrong vehicle/);
    assert.deepEqual(h.shown, []);
    assert.equal(h.context.demoIndexedCount, null);
    assert.equal(h.context.indexLoaded, false);
  }
});

test('a saved preview search with no active index opens the unfiltered empty preview once', async () => {
  const h = articleIndexHarness([
    { ...indexResponse('pending', { hydrating: true }), configuration: { id: 'B', region: 'US' } },
    { complete: true, hydrating: false, items: [], indexed_count: 0 },
  ], { openDemo: true });
  h.context.location = new URL('https://cars.example/workshop?demo=1&configuration=B&region=US&q=caliper');
  h.$('search').value = 'caliper';
  assert.equal(await h.context.loadSavedSearch(h.navigation.next(), 'caliper'), true);
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[1].prefer, 'workshop-demo-readable-index');
  assert.equal(h.$('article-search').hidden, true);
  assert.equal(h.$('no-results').children.find(child => child.tag === 'a').href, '/workshop?configuration=B&region=US');
});

test('an active public preview still updates when readable articles arrive', async () => {
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true }),
    indexResponse('completed', { complete: true, items: [{ id: 'ready', title: 'Cooling', availability: 'available' }] }),
  ], { openDemo: true });
  await h.load();
  assert.equal(h.requests.length, 2);
  assert.equal(h.$('articles').firstElementChild.children.length, 1);
  assert.equal(h.$('article-search').hidden, false);
  assert.equal(h.$('no-results').hidden, true);
});

test('generic reference headings identify the same component in the index, search and reader', async () => {
  const items = ['Water Pump', 'Oil Pan'].map((component, index) => ({
    id: String(index), title: 'Parts and Labor', component, availability: 'available',
  }));
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items })]);
  await h.load();
  const titles = h.$('articles').firstElementChild.children.map(row => row.firstElementChild.children[0].textContent);
  assert.deepEqual(titles, ['Water Pump · Parts and Labor', 'Oil Pan · Parts and Labor']);
  assert.deepEqual(filterArticles(items, 'pump labor'), [items[0]]);
  const reader = articleMediaHarness();
  reader.render(mediaArticle([{ type: 'table', rows: [['Seal', '101']] }], [], items[1]));
  assert.equal(reader.nodes.get('article-title').textContent, titles[1]);
  assert.equal(reader.context.document.title, titles[1] + ' | AutoData');
  assert.equal(items[1].title, 'Parts and Labor');
  assert.equal(displayArticleTitle('Specifications Quick Reference', ' Axle '), 'Axle · Specifications Quick Reference');
  for (const component of [null, '  ', 'Parts and Labor', 'https://supplier.invalid/item'])
    assert.equal(displayArticleTitle('Parts and Labor', component), 'Parts and Labor');
  assert.equal(displayArticleTitle('Replace the seal', 'Water Pump'), 'Replace the seal');
  assert.equal(displayArticleTitle('10000 Miles', 'Engine'), '10,000 miles');
});

test('pasting the visible index heading keeps the same component before and after search resolves', async () => {
  const items = ['Water Pump Cover', 'Water Pump'].map((component, index) => ({
    id: String(index), title: 'Parts and Labor', component, availability: 'available',
  }));
  const response = deferredAuthOperation();
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items }),
    () => response.promise,
  ]);
  await h.load();
  const list = h.$('articles').firstElementChild;
  const copied = list.children[1].firstElementChild.children[0].textContent;
  h.$('search').value = copied;
  h.$('search').events.input();
  assert.deepEqual(list.children.map(row => row.dataset.articleId), [items[1].id]);
  assert.deepEqual(Object.fromEntries(new URL(h.requests[1].path, 'https://cars.example').searchParams),
    { title: copied, region: 'US' });
  response.resolve(indexResponse('completed', { complete: true, items: [items[1]] }));
  await new Promise(setImmediate);
  assert.deepEqual(list.children.map(row => row.dataset.articleId), [items[1].id]);
});

test('the index and search distinguish authored service schedules with a shared title', async () => {
  const common = { title: '105000 Miles or 168000 Kilometers', availability: 'available' };
  const normal = { ...common, id: 'normal', service_schedule: 'Normal Service' };
  const severe = { ...common, id: 'severe', service_schedule: 'Severe Service' };
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [normal, severe] })]);
  await h.load();
  assert.deepEqual(h.$('articles').firstElementChild.children.map(row => {
    const [title, metadata] = row.firstElementChild.children;
    const [type, ready] = metadata.children;
    return [title.textContent, type.textContent, ready.hidden, ready.textContent];
  }), [
    ['105,000 miles or 168,000 kilometers', 'Normal Service', false, 'Ready to read'],
    ['105,000 miles or 168,000 kilometers', 'Severe Service', false, 'Ready to read'],
  ]);
  for (const query of ['105,000', '105000', '168,000 kilometers', '105,000 miles or 168,000 kilometers'])
    assert.deepEqual(filterArticles([normal, severe], query), [normal, severe]);
  assert.deepEqual(articleSearchParams('105,000 miles'), { q: '105000 miles' });
  assert.deepEqual(articleSearchParams('DTC P1,005'), { q: 'DTC P1,005' });
  assert.equal(displayArticleTitle('12 Volt Battery'), '12 Volt Battery');
  assert.deepEqual(filterArticles([normal, severe], 'severe service'), [severe]);
});

test('the saved demo fallback can still open a readable article from its index', async () => {
  const ready = { id: 'ready', title: 'Stored source', availability: 'available' };
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [ready] })], { openDemo: true });
  await h.load(ready.id);
  assert.deepEqual(h.opened.map(({ id }) => id), [ready.id]);
  assert.deepEqual(h.requests.map(({ prefer }) => prefer), [undefined]);
});

test('a demo link to an unreadable article uses one full index to confirm its status', async () => {
  const waiting = { id: 'waiting', title: 'Index only', availability: 'unavailable' };
  const full = indexResponse('completed', { complete: true, items: [waiting] });
  const h = articleIndexHarness([full], { openDemo: true });
  await h.load(waiting.id);
  assert.equal(h.opened.length, 0);
  assert.deepEqual(h.requests.map(({ prefer }) => prefer), [undefined]);
  assert.equal(h.$('activity-text').textContent, 'This article is currently unavailable. Choose another article.');
});

test('a prefetched demo detail waits for the matching available index row', async () => {
  for (const outcome of ['available', 'unavailable', 'canceled']) {
    const pendingIndex = deferredAuthOperation();
    const h = articleIndexHarness([() => pendingIndex.promise], { openDemo: true });
    const detail = { path: '/v1/catalog/vehicles/B/articles/saved?region=US&demo=1', response: Promise.resolve({ ok: true }) };
    const request = new AbortController();
    const generation = h.navigation.next();
    const opened = [];
    h.context.loadArticle = async (...args) => opened.push(args);
    const opening = h.context.loadArticles(generation, 'saved', {
      initialDemoIndex: { detail, abort: () => request.abort() },
    });
    assert.equal(opened.length, 0);
    if (outcome === 'canceled') h.navigation.next();
    const row = { id: 'saved', title: 'Stored procedure', availability: outcome === 'unavailable' ? outcome : 'available' };
    pendingIndex.resolve(indexResponse('completed', { complete: true, items: [row] }));
    if (outcome === 'canceled') {
      await assert.rejects(opening, error => error.name === 'AbortError');
      assert.equal(request.signal.aborted, true);
    } else await opening;
    assert.equal(opened.length, Number(outcome === 'available'));
    if (opened.length) {
      assert.equal(opened[0][2].initialDemoDetail, detail);
      assert.equal(opened[0][2].indexedArticle, row);
    }
  }
});

test('actual article index flow polls until explicit current completion', async () => {
  for (const responses of [
    [indexResponse('pending', { hydrating: true }), indexResponse('running', { hydrating: true }), indexResponse('completed', { complete: true })],
    [indexResponse('failed', { retryable: true, hydrating: true }), indexResponse('completed', { complete: true })],
  ]) {
    const h = articleIndexHarness(responses);
    await h.load();
    assert.equal(h.requests.length, responses.length);
    assert.equal(h.statuses.filter(s => s.complete === true).length, 1);
    assert.equal(h.updates.slice(0, -1).every(u => u.completion === ''), true);
    assert.equal(h.$('completion-status').textContent, 'No articles are currently available for this vehicle.');
  }
});

test('actual article index flow keeps terminal, timed out, and nonhydrating outcomes incomplete', async () => {
  for (const [response, reads, text] of [
    [indexResponse('failed'), 1, /could not be prepared/],
    [indexResponse('pending', { hydrating: true }), 5, /still being prepared/],
    [indexResponse('pending'), 1, /still being prepared/],
    [indexResponse(null), 1, /still being prepared/],
  ]) {
    const h = articleIndexHarness([response]);
    await h.load();
    assert.equal(h.requests.length, reads);
    assert.equal(h.statuses.some(s => s.complete === true), false);
    assert.match(h.$('activity-text').textContent, text);
    assert.equal(h.$('completion-status').textContent, '');
    assert.equal(h.results[0].timedOut === true, response.hydrating === true);
    assert.equal(typeof h.context.retryAction, response.progress?.status === 'failed' ? 'object' : 'function');
  }
});

test('an empty first index read announces loading once and keeps search and cancel available', async () => {
  const waiting = deferredAuthOperation();
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true }),
    indexResponse('completed', { complete: true, items: [{ id: 'first', title: 'Oil pump' }] }),
  ], { wait: () => waiting.promise });
  const opening = h.load();
  await new Promise(setImmediate);
  assert.equal(h.$('activity-text').textContent, 'Opening your article index…');
  assert.equal(h.$('cancel').hidden, false);
  assert.equal(h.$('article-search').hidden, false);
  assert.equal(h.$('catalog-count').textContent, '');
  assert.equal(h.$('no-results').hidden, true);
  waiting.resolve();
  await opening;
  assert.equal(h.$('catalog-count').textContent, '1 article');
  assert.equal(h.$('cancel').hidden, true);
});

test('a search can show the first matching title while the owned index is still empty', async () => {
  const firstPage = deferredAuthOperation();
  const pending = {
    ...indexResponse('running', { hydrating: true }),
    progress: { status: 'running', phase: 'indexing', processed: 0, total: 2 },
  };
  const hit = { id: routeArticle, title: 'Oil pump', availability: 'unavailable', content_status: 'list_only' };
  const ready = indexResponse('completed', { complete: true, items: [hit] });
  const h = articleIndexHarness([pending, pending, { ...pending, items: [hit] }, ready, ready],
    { wait: () => firstPage.promise });
  const { context, $ } = h;
  const opening = h.load();
  await new Promise(setImmediate);
  $('search').value = 'oil filter';
  $('search').events.input({ inputType: 'insertFromPaste' });
  await new Promise(setImmediate);
  assert.equal($('activity-text').textContent, 'Finding articles for this vehicle…');
  assert.equal($('catalog-count').textContent, '');
  assert.equal($('no-results').hidden, true);
  assert.equal($('cancel').hidden, false);

  $('search').value = 'oil pump';
  $('search').events.input({ inputType: 'insertFromPaste' });
  await new Promise(setImmediate);
  assert.equal(context.articles.length, 0);
  assert.ok(context.articleIndexLink(hit.id));
  assert.equal($('loading-progress').hidden, true);
  assert.equal(context.document.body.dataset.busy, 'false');
  assert.equal($('cancel').hidden, false);
  assert.match($('catalog-count').textContent, /1 article so far/);
  firstPage.resolve();
  await opening;
  assert.equal($('cancel').hidden, true);
  assert.ok(context.articleIndexLink(hit.id));
});

test('a cold saved search waits for a page and keeps off-page matches during refresh', async () => {
  const page = pagedIndexResponse(0, { hydrating: true });
  const empty = { ...indexResponse('running', { hydrating: true }), configuration: page.configuration };
  const hit = pageFixtureArticles.at(-1);
  for (const clear of [false, true]) {
    const poll = deferredAuthOperation();
    const refresh = deferredAuthOperation();
    const h = articleIndexHarness([
      empty, empty, page, { ...empty, items: [hit] }, pagedIndexResponse(0), () => refresh.promise,
    ], { wait: () => poll.promise });
    const { context, $ } = h;
    context.vehicle = page.configuration;
    const request = context.requestJSON;
    context.requestJSON = (path, options) => {
      if (h.requests.length === 1)
        options.onResponseStatus?.(200, new Headers({ 'Workshop-Index-Wait': '1' }));
      return request(path, options);
    };
    $('search').value = hit.title;
    const opening = context.loadSavedSearch(h.navigation.next(), hit.title);
    await new Promise(setImmediate);
    assert.equal(h.requests[1].prefer, paidPagePreferences);
    assert.equal(h.requests[2].prefer, paidPagePreferences + ', workshop-index-wait-for-first-rows');
    assert.equal(h.requests[3].path, h.requests[0].path);
    assert.equal(context.articles.length, 100);
    assert.equal($('loading-progress').hidden, true);
    const link = context.articleIndexLink(hit.id);
    assert.ok(link);
    poll.resolve();
    await opening;
    assert.equal(h.requests[4].prefer, paidPagePreferences);
    assert.equal(h.requests[5].path, h.requests[0].path);
    assert.ok(context.articleIndexLink(hit.id) === link);
    assert.doesNotMatch($('catalog-count').textContent, /loaded page/);
    if (clear) {
      $('search').value = '';
      $('search').events.input();
      assert.equal(h.requests[5].signal.aborted, true);
      assert.equal($('article-page-range').textContent, '1–100 of 205');
    }
    refresh.resolve(indexResponse('completed', { complete: true, items: clear ? [hit] : [] }));
    await new Promise(setImmediate);
    assert.equal(context.articleIndexLink(hit.id)?.href, undefined);
    assert.equal(h.requests.length, 6);
    if (!clear) assert.match($('no-results').textContent, /No articles match/);
  }
});

test('the first owned index reports changes in real progress without repeating the same announcement', async () => {
  const snapshot = (status, processed = 0) => ({
    ...indexResponse(status, { hydrating: true }),
    progress: { status, phase: 'indexing', processed, total: 2, retryable: status === 'failed' },
  });
  const h = articleIndexHarness([
    snapshot('pending'), snapshot('pending'), snapshot('pending'), snapshot('running', 1), snapshot('failed', 1),
  ]);
  await h.load();
  assert.deepEqual(h.statuses.filter(entry => entry.busy).map(entry => entry.text), [
    'Opening your article index…', 'Waiting for your vehicle’s article list…',
    'Checking for more articles for this vehicle…',
    'Trying again to load your articles…',
  ]);
  assert.equal(h.$('retry').hidden, false);
  assert.equal(h.$('catalog-count').textContent, '');
  const running = articleIndexHarness([snapshot('running')]);
  await running.load();
  assert.equal(running.statuses.filter(entry => entry.text === 'Finding articles for this vehicle…').length, 1);
});

test('ordinary page reads respect the time remaining after a slow poll', async () => {
  let clock = 0;
  const items = [{ id: 'first', title: 'Oil pump' }];
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items }),
    indexResponse('completed', { complete: true, items }),
  ], { now: () => clock, wait: async () => { clock = 59_500; } });
  await h.load();
  assert.deepEqual(h.requests.map(request => request.timeout), [10000, 500]);
  assert.equal(h.$('catalog-count').textContent, '1 article');
});

test('the first rows of an empty owned index appear on a short authenticated check', async () => {
  const empty = indexResponse('running', { hydrating: true });
  const first = { id: 'first-article', title: 'Oil pump repair' };
  const partial = indexResponse('running', { hydrating: true, items: [first] });
  const waitAfterFirstRows = deferredAuthOperation();
  let clock = 0;
  const h = articleIndexHarness([empty, partial, indexResponse('completed', { complete: true, items: [first] })], {
    now: () => clock,
    wait(ms) {
      clock += ms;
      if (ms === 1150) return waitAfterFirstRows.promise;
    },
  });
  const opening = h.load();
  await new Promise(setImmediate);
  assert.deepEqual(h.updates.map(update => update.count), [0, 1]);
  assert.equal(h.$('catalog').hidden, false);
  assert.equal(h.$('loading-progress').hidden, true);
  assert.match(h.$('activity-text').textContent, /browse the list while more articles load/i);
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[0].path, h.requests[1].path);
  assert.equal(h.requests[0].signal, h.requests[1].signal);
  assert.equal(h.requests[0].prefer, paidPagePreferences);
  assert.equal(h.requests[1].prefer, paidPagePreferences);
  assert.equal(h.requests[1].timeout, 500);
  waitAfterFirstRows.resolve();
  await opening;
  assert.equal(h.requests.length, 3);
  assert.equal(h.$('completion-status').textContent, 'Article index ready.');
});

test('the index does not announce links for filtered or unreadable results', async () => {
  const configuration = { id: 'B', region: 'US' };
  const article = { id: 'first', title: 'Oil pump repair', availability: 'unavailable' };
  const partial = { ...indexResponse('running', { hydrating: true, items: [article] }), configuration };
  const final = { ...indexResponse('completed', { complete: true, items: [article] }), configuration };
  const noMatches = { ...indexResponse('running', { hydrating: true }), configuration };
  const openDemo = articleIndexHarness([partial, final], { openDemo: true });
  await openDemo.load();
  assert.equal(openDemo.statuses.some(status => status.text.includes('open the articles below')), false);

  const finish = deferredAuthOperation();
  const filtered = articleIndexHarness([partial, noMatches, final, noMatches], { wait: () => finish.promise });
  filtered.$('search').value = 'cylinder';
  const opening = filtered.load();
  await new Promise(setImmediate);
  assert.equal(filtered.$('catalog-count').textContent, 'No matches yet.');
  assert.equal(filtered.$('no-results').hidden, true);
  assert.equal(filtered.$('loading-progress').hidden, true);
  finish.resolve();
  await opening;
  assert.equal(filtered.statuses.some(status => status.text.includes('open the articles below')), false);
  assert.equal(filtered.$('articles').firstElementChild.children.length, 0);
});

test('a timed-out empty owned-index check keeps the ordinary polling deadline', async () => {
  const empty = indexResponse('running', { hydrating: true });
  const done = indexResponse('completed', { complete: true });
  let clock = 0;
  const reads = [];
  const h = articleIndexHarness([
    () => { reads.push(clock); return empty; },
    () => { reads.push(clock); clock += 500; throw new CatalogRequestError('Timed out'); },
    () => { reads.push(clock); return done; },
  ], { now: () => clock, wait: async (ms) => { clock += ms; } });
  await h.load();
  assert.deepEqual(reads, [0, 350, 1500]);
  assert.equal(h.requests[1].timeout, 500);
  assert.equal(h.$('completion-status').textContent, 'No articles are currently available for this vehicle.');
});

test('an empty owned-index check propagates access denial immediately', async () => {
  for (const status of [401, 403, 404, 410, 429]) {
    const denied = new CatalogRequestError('Access unavailable', { status });
    const h = articleIndexHarness([
      indexResponse('running', { hydrating: true }),
      () => { throw denied; },
    ]);
    await assert.rejects(h.load(), denied);
    assert.equal(h.requests.length, 2);
    assert.equal(h.updates.every(update => update.count === 0), true);
  }
});

test('partial index rows remain clickable during preparation and saved articles open immediately', async () => {
  const partial = indexResponse('running', { hydrating: true, items: [{ id: 'saved/article', title: 'Pump' }] });
  const h = articleIndexHarness([partial]);
  await h.load();
  assert.equal(h.requests.length, 3);
  assert.equal(h.updates[0].count, 1);
  const link = h.updates[0].link;
  assert.equal(new URL(link.href, 'https://cars.example').searchParams.get('article'), 'saved/article');
  let prevented = false;
  link.events.click({ preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(h.opened[0].id, 'saved/article');
  const saved = articleIndexHarness([partial]);
  await saved.load('saved/article');
  assert.equal(saved.requests.length, 1);
  assert.equal(saved.opened[0].id, 'saved/article');
  assert.equal(saved.statuses.some(s => s.complete === true), false);
});

test('slow saved, focused and filtered indexes share one minute across reads and waits', async () => {
  const pump = { id: 'pump', title: 'Oil pump' };
  const saved = { id: 'saved', title: 'Cooling fan' };
  for (const route of ['saved', 'focus', 'search']) {
    let clock = 0;
    const pending = indexResponse('running', { hydrating: true, items: route === 'saved' ? [] : [pump] });
    const h = articleIndexHarness([async () => {
      const { path, timeout } = h.requests.at(-1);
      if (path.includes('q=pump')) return pending;
      if (clock >= 60_000) return indexResponse('completed', { complete: true, items: [pump, saved] });
      clock += Math.min(9500, timeout);
      if (timeout < 9500) throw new CatalogRequestError('Read timed out.', { retryable: true });
      return pending;
    }], { attempts: 10, now: () => clock, wait: async ms => { clock += ms; } });
    if (route === 'search') h.$('search').value = 'pump';
    await h.context.loadArticles(h.navigation.next(), route === 'saved' ? saved.id : '', {
      focusArticle: route === 'focus' ? pump.id : '',
    });
    assert.equal(clock, 60_000, route);
    assert.equal(h.requests.at(-1).timeout, 5000);
    assert.equal(h.results[0].timedOut, true);
    assert.equal(h.$('retry').hidden, false);
    assert.equal(h.$('cancel').hidden, true);
    assert.equal(h.$('completion-status').textContent, '');
    if (route === 'saved') {
      assert.equal(h.$('catalog-count').textContent, '');
      assert.equal(h.opened.length, 0);
      await h.context.retryAction();
      assert.equal(h.requests.at(-1).timeout, 10_000);
      assert.equal(h.opened[0].id, saved.id);
    } else {
      const link = h.context.articleIndexLink(pump.id);
      assert.ok(link);
      if (route === 'focus') assert.equal(h.context.document.activeElement, link);
    }
  }
});

test('the last first-page wait uses only the remaining index budget', async () => {
  let clock = 0;
  const pending = indexResponse('running', { hydrating: true });
  const h = articleIndexHarness([pending], {
    attempts: 20, now: () => clock, wait: async ms => { clock += ms; },
  });
  const request = h.context.requestJSON;
  h.context.requestJSON = (path, options) => {
    options.onResponseStatus(200, new Headers({ 'Workshop-Index-Wait': '1' }));
    clock += clock === 0 ? 9700 : options.timeout;
    return request(path, options);
  };
  await h.load();
  assert.equal(clock, 60_000);
  assert.match(h.requests.at(-1).prefer, /workshop-index-wait-for-first-rows/);
  assert.equal(h.requests.at(-1).timeout, 2300);
  assert.equal(h.results[0].timedOut, true);
  assert.equal(h.$('retry').hidden, false);
  assert.equal(h.$('catalog-count').textContent, '');
});

test('saved article link survives an incomplete index and retries the same article', async () => {
  const pending = indexResponse('pending', { hydrating: true, items: [] });
  const ready = indexResponse('completed', { complete: true, items: [
    { id: 'saved/article', title: 'Oil pump', kind: 'procedure' },
  ] });
  const h = articleIndexHarness([pending, pending, pending, ready]);
  await h.load('saved/article');
  assert.equal(h.requests.length, 3);
  assert.equal(h.opened.length, 0);
  assert.match(h.$('activity-text').textContent, /still being prepared/i);
  assert.equal(h.$('retry').hidden, false);
  await h.context.retryAction();
  assert.equal(h.requests.length, 4);
  assert.equal(h.opened[0]?.id, 'saved/article');
});

test('saved article link missing from a complete index is unavailable', async () => {
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [] })]);
  await assert.rejects(h.load('saved/article'), /unavailable for the selected vehicle/i);
  assert.equal(h.opened.length, 0);
});

test('saved article link missing from a failed index reports index failure', async () => {
  const h = articleIndexHarness([indexResponse('failed', { items: [] })]);
  await h.load('saved/article');
  assert.match(h.$('activity-text').textContent, /could not be prepared/i);
  assert.equal(h.$('retry').hidden, true);
  assert.equal(h.opened.length, 0);
});

test('nonempty explicit completed article index is ready after one read', async () => {
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [{ id: 'saved', title: 'Pump' }] })]);
  await h.load();
  assert.equal(h.requests.length, 1);
  assert.equal(h.$('completion-status').textContent, 'Article index ready.');
});

test('a failed supplier index still shows articles returned by the available source', async () => {
  const h = articleIndexHarness([indexResponse('failed', { items: [{ id: 'oil-pump', title: 'Oil Pump' }] })]);
  await h.load();
  assert.equal(h.$('catalog-count').textContent, '1 article available so far.');
  assert.equal(h.$('articles').firstElementChild.children[0].dataset.articleId, 'oil-pump');
  assert.equal(h.$('no-results').hidden, true);
  assert.match(h.$('activity-text').textContent, /open the articles below/i);
});

test('an unavailable poll keeps the authorized article links open and the index retryable', async () => {
  const item = { id: 'oil-pump', title: 'Oil Pump' };
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: [item] }),
    () => Promise.reject(new CatalogRequestError('Refresh unavailable', { status: 503 })),
    indexResponse('completed', { complete: true, items: [item] }),
  ]);
  await h.load();
  assert.equal(h.context.access, 'owned');
  assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, item.id);
  assert.match(h.$('activity-text').textContent, /open the articles below/i);
  assert.equal(h.$('retry').hidden, false);
  await h.context.retryAction();
  assert.equal(h.$('completion-status').textContent, 'Article index ready.');
});

test('hydration reuses article rows and keeps keyboard focus on the same article ID', async () => {
  const polls = [deferredAuthOperation(), deferredAuthOperation()];
  const releases = [...polls];
  const first = { id: 'first/article', title: 'Pump service', kind: 'procedure' };
  const second = { ...first, id: 'second/article' };
  const added = { ...first, id: 'added/article' };
  const initial = indexResponse('running', { hydrating: true, items: [second, first] });
  const h = articleIndexHarness([initial, initial,
    indexResponse('completed', { complete: true, items: [first, second, added] })],
  { wait: () => polls.shift().promise });
  const loading = h.load();
  await new Promise(setImmediate);
  const list = h.$('articles').firstElementChild;
  const oldRows = [...list.children];
  const focused = oldRows[1].firstElementChild;
  focused.focus();
  releases[0].resolve();
  await new Promise(setImmediate);
  assert.equal(h.$('articles').firstElementChild, list);
  assert.equal(list.children[1].firstElementChild, focused);
  assert.equal(h.context.document.activeElement, focused);
  releases[1].resolve();
  await loading;
  assert.equal(h.$('articles').firstElementChild, list);
  assert.equal(list.children[0], oldRows[1]);
  assert.equal(list.children[1], oldRows[0]);
  assert.equal(h.context.document.activeElement, focused);
  assert.equal(new URL(focused.href, 'https://cars.example').searchParams.get('article'), first.id);
  for (const flags of [{button:1}, {ctrlKey:true}, {metaKey:true}, {altKey:true}, {shiftKey:true}]) {
    focused.events.click({ ...flags, preventDefault: () => assert.fail('modified click must stay native') });
  }
  assert.deepEqual(h.opened, []);
  focused.events.click({ preventDefault() {} });
  assert.deepEqual(h.opened, [{ id: first.id }]);

  h.context.articles = [second, added];
  h.context.renderArticles();
  assert.equal(focused.parent.parent, null);
  assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  assert.equal(h.$('articles').firstElementChild.children[0], oldRows[0]);
});

test('article index shows article types and marks only readable rows as ready', async () => {
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [
    { id: 'source/procedure', title: 'Replace oil pump', kind: 'procedure', availability: 'available' },
    { id: 'source/bulletin', title: 'Oil pressure notice', kind: 'technical_service_bulletin', availability: 'pending' },
    { id: 'source/other', title: 'Legacy entry', kind: 'legacy-content' },
  ] })]);
  await h.load();
  const list = h.$('articles').children[0];
  assert.equal(list.tag, 'ul');
  assert.equal(list.attributes.role, 'list');
  assert.deepEqual(list.children.map(row => {
    const [title, metadata] = row.firstElementChild.children;
    const [type, ready] = metadata.children;
    return [title.textContent, type.textContent, ready.hidden];
  }), [
    ['Replace oil pump', 'Procedure', false],
    ['Oil pressure notice', 'Technical service bulletin', true],
    ['Legacy entry', 'Legacy content', true],
  ]);
  assert.equal(new URL(list.children[0].children[0].href, 'https://cars.example').searchParams.get('article'), 'source/procedure');
});

test('owned search puts readable exact titles first and keeps entries without a body below readable results', () => {
  const h = articleIndexHarness([]);
  const indexed = { id: 'index', title: 'Pump installation', availability: 'unavailable' };
  const source = { id: 'source', title: 'Pump seal inspection', availability: 'available' };
  const published = { id: 'publication', title: 'Pump installation', availability: 'available' };
  h.context.searchQuery = 'pump';
  h.context.searchItems = [indexed, source, published];
  assert.deepEqual(Array.from(h.context.articleIndexItems('pump'), row => row.id), ['source', 'publication', 'index']);
  h.context.searchQuery = 'pUmP iNstallation';
  assert.deepEqual(Array.from(h.context.articleIndexItems(h.context.searchQuery), row => row.id), ['publication', 'source', 'index']);
  assert.deepEqual(h.context.searchItems.map(row => row.id), ['index', 'source', 'publication']);
});

test('large article indexes page stored descriptors and search beyond the visible page', async () => {
  const articles = Array.from({ length: 205 }, (_, index) => ({
    id: `article-${index + 1}`, title: `Service article ${index + 1}`,
  }));
  const [last] = articles.slice(-1);
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: articles }),
    indexResponse('completed', { complete: true, items: [last] }),
  ]);
  await h.load();
  const list = h.$('articles').firstElementChild;
  assert.equal(h.$('catalog-count').textContent, '205 articles');
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  assert.equal(h.$('article-prev').disabled, true);
  assert.equal(list.children.length, 100);

  h.context.moveArticlePage(1);
  assert.equal(h.$('article-page-range').textContent, '101–200 of 205');
  assert.equal(list.firstElementChild.dataset.articleId, articles[100].id);
  h.context.focusArticleIndex(last.id);
  assert.equal(h.$('article-page-range').textContent, '201–205 of 205');
  assert.equal(h.$('article-next').disabled, true);
  assert.equal(h.context.document.activeElement.parent.dataset.articleId, last.id);
  h.context.moveArticlePage(-1);
  assert.equal(list.firstElementChild.dataset.articleId, articles[100].id);
  assert.equal(h.requests.length, 1);

  h.$('search').value = last.title;
  h.$('search').events.input();
  assert.equal(list.firstElementChild.dataset.articleId, last.id);
  await new Promise(setImmediate);
  assert.equal(h.$('article-pages').hidden, true);
  assert.equal(h.requests.length, 2);
  h.$('search').value = '';
  h.$('search').events.input();
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  assert.equal(list.firstElementChild.dataset.articleId, articles[0].id);
  assert.equal(h.requests.length, 2);
  const focused = list.children[99].firstElementChild;
  focused.focus();
  h.context.articles = [{ id: 'new', title: 'New article' }, ...articles];
  h.context.renderArticles();
  assert.equal(h.$('article-page-range').textContent, '101–200 of 206');
  assert.equal(list.firstElementChild.firstElementChild, focused);
  assert.equal(h.context.document.activeElement, focused);
  h.$('article-next').focus();
  h.context.articles = articles.slice(0, 10);
  h.context.renderArticles();
  assert.equal(h.$('article-pages').hidden, true);
  assert.equal(h.context.document.activeElement, h.$('catalog-title'));
  h.context.articles = articles;
  h.context.renderArticles();
  assert.equal(h.$('article-pages').hidden, false);
  h.context.clearProtected();
  assert.equal(h.$('article-pages').hidden, true);
  assert.equal(h.$('article-page-range').textContent, '');
  assert.equal(h.$('article-prev').disabled, true);
  assert.equal(h.$('article-next').disabled, true);
});

const pageFixtureArticles = Array.from({ length: 205 }, (_, index) => ({
  id: `22222222-2222-4222-8222-${String(index + 1).padStart(12, '0')}`,
  title: `Service article ${index + 1}`,
}));
function pagedIndexResponse(offset, {
  descriptors = pageFixtureArticles, failed = false, hydrating = false, revision = 'a'.repeat(64),
} = {}) {
  return {
    ...indexResponse(hydrating ? 'running' : failed ? 'failed' : 'completed', {
      complete: !failed && !hydrating, hydrating, items: descriptors.slice(offset, offset + 100),
    }),
    configuration: { id: scope.configuration_id, region: scope.region },
    page: { offset, total: descriptors.length, revision },
  };
}

test('negotiated paid index reads one requested page and searches the whole terminal partial index', async () => {
  const hit = pageFixtureArticles[154];
  const h = articleIndexHarness([
    pagedIndexResponse(0, { failed: true }),
    pagedIndexResponse(100, { failed: true }),
    pagedIndexResponse(200, { failed: true }),
    indexResponse('failed', { items: [hit] }),
    indexResponse('failed'),
    pagedIndexResponse(100, { failed: true }),
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  const rows = h.$('articles').firstElementChild;
  assert.equal(rows.children.length, 100);
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  assert.equal(h.$('catalog-count').textContent, '205 articles available so far.');
  assert.equal(h.$('article-prev').disabled, true);
  assert.equal(h.requests[0].path.split('?')[1], 'region=US');
  assert.equal(h.requests[0].prefer, paidPagePreferences);
  await h.context.moveArticlePage(1);
  assert.equal(rows.firstElementChild.dataset.articleId, pageFixtureArticles[100].id);
  assert.equal(h.$('article-page-range').textContent, '101–200 of 205');
  await h.context.moveArticlePage(1);
  assert.equal(rows.children.length, 5);
  assert.equal(h.$('article-page-range').textContent, '201–205 of 205');
  assert.equal(h.$('article-next').disabled, true);
  h.$('search').value = hit.title;
  h.$('search').events.input();
  assert.equal(rows.children.length, 0);
  await new Promise(setImmediate);
  assert.equal(rows.firstElementChild.dataset.articleId, hit.id);
  h.$('search').value = 'Alternator';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.$('catalog-count').textContent, '0 articles available so far.');
  h.$('search').value = '';
  h.$('search').events.input();
  assert.equal(rows.firstElementChild.dataset.articleId, pageFixtureArticles[200].id);
  assert.equal(h.$('article-page-range').textContent, '201–205 of 205');
  await h.context.moveArticlePage(-1);
  assert.deepEqual(h.requests.map(({ path, prefer }) => [path.split('?')[1], prefer]), [
    ['region=US', paidPagePreferences],
    ['offset=100&region=US', paidPagePreferences],
    ['offset=200&region=US', paidPagePreferences],
    ['q=Service+article+155&region=US', undefined],
    ['q=Alternator&region=US', undefined],
    ['offset=100&region=US', paidPagePreferences],
  ]);
});

test('a paid index remains immediately pageable while another provider runs', async () => {
  const polls = Array.from({ length: 4 }, () => deferredAuthOperation());
  let nextPoll = 0;
  const added = {
    id: '99999999-9999-4999-8999-999999999999', title: 'New supplier procedure', availability: 'available',
  };
  const finished = pagedIndexResponse(200, {
    descriptors: [...pageFixtureArticles, added], revision: 'b'.repeat(64),
  });
  const h = articleIndexHarness([
    { ...indexResponse('running', { hydrating: true, items: pageFixtureArticles.slice(0, 1) }),
      configuration: { id: scope.configuration_id, region: scope.region } },
    pagedIndexResponse(0, { hydrating: true }),
    pagedIndexResponse(100, { hydrating: true }),
    pagedIndexResponse(200, { hydrating: true }),
    finished,
  ], { wait: () => polls[nextPoll++].promise });
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  // Start with one available descriptor, then allow the active snapshot to grow.
  const opening = h.load();
  await new Promise(setImmediate);
  assert.equal(h.$('articles').firstElementChild.children.length, 1);
  polls[0].resolve();
  await new Promise(setImmediate);
  assert.equal(h.requests[1].prefer, paidPagePreferences);
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  assert.match(h.$('activity-text').textContent, /while more articles load/);
  const second = h.context.moveArticlePage(1);
  const canceled = assert.rejects(opening, { name: 'AbortError' });
  await new Promise(setImmediate);
  assert.equal(h.requests[1].signal.aborted, true);
  assert.equal(h.$('article-page-range').textContent, '101–200 of 205');
  const third = h.context.moveArticlePage(1);
  await new Promise(setImmediate);
  assert.equal(h.requests[2].signal.aborted, true);
  assert.equal(h.$('article-page-range').textContent, '201–205 of 205');
  for (const poll of polls.slice(1)) poll.resolve();
  await Promise.all([second, third, canceled]);
  assert.equal(h.$('article-page-range').textContent, '201–206 of 206');
  assert.equal(h.$('articles').firstElementChild.children.at(-1).dataset.articleId, added.id);
  assert.deepEqual(h.requests.map(({ path }) => new URL(path, 'https://cars.example').searchParams.get('offset')),
    [null, null, '100', '200', '200']);
});

test('browser Back still checks the exact index grant and clears a revoked vehicle', async () => {
  const h = articleIndexHarness([() => {
    throw Object.assign(new Error('Revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
  }]);
  const { context } = h;
  const location = new URL(selectedCheckoutRoute + '&category=brakes', 'https://cars.example/workshop');
  Object.assign(context, {
    location, names: [], sessionRequest: null, access: 'owned',
    vehicle: { id: routeConfiguration, region: 'US' }, articles: [{ id: routeArticle }],
    currentArticle: { id: routeArticle, body: 'Old body' },
    articleIndexHistorySession: { marker: 'tab', csrf: 'current', positions: new Map() },
    history: { state: { workshopArticleIndex: { marker: 'tab', indexURL: location.href, articleID: routeArticle } } },
    articlePath: () => '/v1/catalog/vehicles/' + context.vehicle.id + '/articles',
  });
  context.session.state = { mode: 'firebase', authenticated: true, csrf: 'current' };
  runInNewContext(
    appSection('async function selectVehicle(', 'function hasSettledPartialSearch(') +
    appSection('async function restoreRoute(', 'for (const [index, name] of names.entries())'),
    context,
  );
  await context.restoreHistoryEntry();
  assert.deepEqual(h.requests.map(r => r.path),
    [`/v1/catalog/vehicles/${routeConfiguration}/articles?anchor=${routeArticle}&category=brakes&region=US`]);
  assert.equal(context.access, 'revoked');
  assert.equal(context.articles.length, 0);
  assert.equal(context.currentArticle, null);
  assert.equal(h.shown.at(-1), 'welcome');
});

test('paged reader Back reuses its index in-app and anchors a fresh browser history read', async () => {
  const anchor = pageFixtureArticles[100];
  const initial = [pagedIndexResponse(0), pagedIndexResponse(100)];
  const inApp = await openedIndexHistory(initial, { next: true });
  inApp.$('back').events.click();
  inApp.returnToIndex();
  assert.equal(inApp.context.document.activeElement, inApp.link);
  assert.equal(inApp.requests.length, 2);

  for (const retained of [true, false]) {
    const remaining = pageFixtureArticles.filter(item => item.id !== anchor.id);
    const descriptors = retained ? [...remaining, anchor] : remaining;
    const changed = pagedIndexResponse(retained ? 200 : 0, { descriptors, revision: 'b'.repeat(64) });
    const browser = await openedIndexHistory([...initial, changed], {
      next: true,
      onRestore({ context, navigation }, options) {
        context.clearProtected();
        return context.loadArticles(navigation.next(), '', options);
      },
    });
    await browser.returnToIndex();
    assert.deepEqual(browser.restores, [{ focusArticle: anchor.id, indexAnchor: anchor.id }]);
    assert.equal(browser.requests[2].path.split('?')[1], `anchor=${anchor.id}&region=US`);
    if (retained) {
      assert.equal(browser.$('article-page-range').textContent, '201–205 of 205');
      assert.equal(browser.context.document.activeElement.parent.dataset.articleId, anchor.id);
    } else {
      assert.equal(browser.$('article-page-range').textContent, '1–100 of 204');
      assert.equal(browser.context.document.activeElement, browser.$('catalog-title'));
    }
    assert.equal(browser.requests.length, 3);
  }
});

test('Back to articles after browser Forward traverses only a direct same-tab index entry', async () => {
  for (const scenario of ['paged', 'complete', 'demo', 'pending', 'reload', 'account', 'marker', 'vehicle', 'deep link']) {
    const paged = scenario === 'paged';
    const row = { ...pageFixtureArticles[0], availability: 'available' };
    const response = paged ? pagedIndexResponse(0) : {
      ...indexResponse('completed', { complete: true, items: [row] }),
      configuration: { id: scope.configuration_id, region: scope.region },
    };
    const h = nestedIndexHarness([response], { openDemo: scenario === 'demo' });
    const { context, $, navigation } = h;
    context.updateURL();
    await h.load();
    const history = context.history;
    let index, traversals = 0;
    history.back = () => { traversals++; };
    history.pushState = function (state, _, path) {
      index = { location: context.location, state: this.state };
      this.replaceState(state, _, path);
    };
    context.articleIndexLink(row.id).events.click({ button: 0, preventDefault() {} });
    const reader = { location: context.location, state: history.state };
    const restore = async entry => {
      context.location = entry.location;
      history.state = entry.state;
      await context.restoreHistoryEntry();
    };
    context.restoreRoute = async (_, options) => {
      context.clearProtected();
      context.viewGeneration = navigation.next();
      if (context.location.searchParams.has('article')) {
        context.currentArticle = scenario === 'pending' ? null : row;
        context.access = scenario === 'pending' ? 'unknown' : 'owned';
      } else {
        await context.loadArticles(context.viewGeneration, '', options);
      }
    };

    await restore(index);
    await restore(reader);
    assert.equal(h.requests.length, 2);
    const active = context.viewGeneration;
    if (scenario === 'reload') context.articleIndexHistorySession = null;
    if (scenario === 'account') context.session.state.csrf = 'other-session';
    if (scenario === 'marker') history.state.workshopIndexRow.marker = 'another-tab';
    if (scenario === 'vehicle') context.vehicle = { ...context.vehicle, region: 'CA' };
    if (scenario === 'deep link') history.state = null;

    await $('back').events.click();
    if (['reload', 'account', 'marker', 'vehicle', 'deep link'].includes(scenario)) {
      assert.equal(traversals, 0, scenario);
      assert.equal(context.location.searchParams.has('article'), false, scenario);
      continue;
    }
    await $('back').events.click();
    assert.equal(traversals, 1, scenario);
    assert.equal(context.location, reader.location, scenario);
    assert.equal(history.state, reader.state, scenario);
    assert.equal(active.signal.aborted, true);
    assert.equal(h.requests.length, 2);
    await restore(index);
    assert.equal(h.requests.length, 3);
    const query = new URL(h.requests.at(-1).path, context.location).searchParams;
    assert.equal(query.get('anchor'), paged ? row.id : null);
    assert.equal(context.document.activeElement, context.articleIndexLink(row.id));
    await restore(reader);
    await $('back').events.click();
    assert.equal(traversals, 2, scenario);
  }
});

test('repeated paged history returns anchor only for the same signed-in session', async () => {
  const article = pageFixtureArticles[100].id;
  for (const changeAccount of [false, true]) {
    const browser = await openedIndexHistory([pagedIndexResponse(0), pagedIndexResponse(100)], { next: true });
    const { context } = browser;
    // A Forward navigation clears the original live view and leaves the history entry.
    context.clearProtected();
    if (changeAccount) context.session.state.csrf = 'replacement-session';
    await browser.returnToIndex();
    assert.deepEqual(browser.restores, [changeAccount
      ? { focusArticle: '' }
      : { focusArticle: article, indexAnchor: article }]);
    assert.equal(context.history.state.workshopArticleIndex.articleID, article);
    assert.equal(context.history.state.workshopArticleIndex.marker, 'test-tab-session');
    assert.equal(JSON.stringify(context.history.state).includes('fixture-current'), false);
  }
});

test('navigation and search discard a pending page and a denied page scrubs counts and rows', async () => {
  const late = deferredAuthOperation();
  const hit = pageFixtureArticles[154];
  const denial = new CatalogRequestError('Access revoked', { status: 403, code: 'ENTITLEMENT_REVOKED' });
  const h = articleIndexHarness([
    pagedIndexResponse(0),
    () => late.promise,
    indexResponse('completed', { complete: true, items: [hit] }),
    () => Promise.reject(denial),
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  const pending = h.context.moveArticlePage(1);
  assert.equal(h.context.moveArticlePage(1), undefined);
  assert.equal(h.requests.length, 2);
  h.$('search').value = hit.title;
  h.$('search').events.input();
  assert.equal(h.requests[1].signal.aborted, true);
  late.resolve(pagedIndexResponse(100));
  await pending;
  await new Promise(setImmediate);
  assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, hit.id);
  h.$('search').value = '';
  h.$('search').events.input();
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  await h.context.moveArticlePage(1);
  assert.equal(h.context.access, 'revoked');
  assert.equal(h.context.indexPage, null);
  assert.equal(h.$('catalog-count').textContent, '');
  assert.equal(h.$('article-page-range').textContent, '');
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.shown.at(-1), 'welcome');
});

test('refocusing a paid category reuses only a matching current-session page and keeps its anchor', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  const descriptors = pageFixtureArticles.slice(0, 103).map(item => ({ ...item, category: 'brakes' }));
  const categories = [{ id: 'brakes', label: 'Brakes', count: 103 }, { id: 'engine', label: 'Engine', count: 102 }];
  const page = { ...pagedIndexResponse(100, { descriptors }), version: 'v1', category: 'brakes', categories };
  const refreshed = { ...page, items: page.items.map(item => ({ ...item, title: 'Updated brake procedure' })) };
  const empty = { ...indexResponse('completed', { complete: true }), version: 'v1',
    configuration: page.configuration, category: 'brakes', categories: categories.slice(1) };
  for (const [scenario, bundle, fallback] of [
    ['offset', refreshed, false],
    ['anchor', refreshed, false],
    ['removed', empty, false],
    ['legacy', { ...page, category: undefined }, true],
    ['wrong region', { ...page, configuration: { ...page.configuration, region: 'CA' } }, true],
    ['wrong count', { ...page, categories: categories.slice(1) }, true],
    ['wrong rows', { ...page, items: page.items.map(item => ({ ...item, category: 'engine' })) }, true],
    ['changed session', refreshed, false],
  ]) {
    const calls = [];
    const session = createSession({ request: async (path, options) => {
      calls.push([path, options.headers.Prefer]);
      return { mode: 'firebase', authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z',
        csrf_token: scenario === 'changed session' ? 'other' : 'verified', workshop_article_index: bundle };
    } });
    Object.assign(session.state, { mode: 'firebase', authenticated: true, csrf: 'verified' });
    const h = articleIndexHarness([refreshed]);
    let bootstraps = 0;
    Object.assign(h.context, {
      session, sessionRequest: null, vehicle: page.configuration, articleCategory: 'brakes', URLSearchParams,
      location: new URL('https://cars.example/workshop?configuration=' + scope.configuration_id + '&region=US&category=brakes'),
      bootstrap() { bootstraps++; },
    });
    h.$('catalog').append(h.$('articles'));
    runInNewContext(appSection('function show(id)', 'function clearProtected()') +
      appSection('function refreshOwnedIndex()', 'function refreshLibrary()'), h.context);
    await h.context.loadArticles(h.navigation.next(), '', { offset: 100, firstIndex: { value: page } });
    const row = h.$('articles').firstElementChild.firstElementChild;
    if (scenario === 'anchor') {
      row.firstElementChild.closest = () => row;
      row.firstElementChild.focus();
    }
    const pending = h.context.refreshOwnedIndex();
    assert.equal(h.$('articles').children.length, 0, scenario);
    await pending;
    const position = scenario === 'anchor' ? 'anchor=' + row.dataset.articleId : 'offset=100';
    assert.deepEqual(calls, [[`/auth/session?configuration_id=${scope.configuration_id}&region=US&${position}&category=brakes`,
      'workshop-session-mode, workshop-session-article-index']], scenario);
    assert.deepEqual(h.requests.map(r => r.path), fallback
      ? [`/v1/catalog/vehicles/${scope.configuration_id}/articles?offset=100&category=brakes&region=US`] : [], scenario);
    assert.equal(bootstraps, scenario === 'changed session' ? 1 : 0, scenario);
    if (scenario === 'changed session') {
      assert.equal(h.$('articles').children.length, 0);
    } else if (scenario === 'removed') {
      assert.equal(h.$('no-results').textContent, 'No articles in this category. Try All articles.');
    } else {
      assert.equal(h.$('article-page-range').textContent, '101–103 of 103', scenario);
      assert.equal(h.$('article-category').children[0].textContent, 'All articles (205)', scenario);
      assert.equal(h.context.articles[0].title, refreshed.items[0].title, scenario);
      if (scenario === 'anchor') assert.equal(h.context.document.activeElement.parentElement.dataset.articleId, row.dataset.articleId);
    }
  }
});

test('a buffered paid page is rendered without another index request', async () => {
  const h = articleIndexHarness([]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.context.loadArticles(h.navigation.next(), '', { firstIndex: { value: pagedIndexResponse(0) } });
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  assert.equal(h.requests.length, 0);
});

test('a legacy hydrating index keeps its local page when the index settles', async () => {
  const finish = deferredAuthOperation();
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: pageFixtureArticles }),
    indexResponse('completed', { complete: true, items: pageFixtureArticles }),
  ], { wait: () => finish.promise });
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  const opening = h.load();
  await new Promise(setImmediate);
  h.context.moveArticlePage(1);
  const focused = h.$('articles').firstElementChild.firstElementChild.firstElementChild;
  focused.focus();
  finish.resolve();
  await opening;
  assert.deepEqual(h.requests.map(({ path, prefer }) => [path.split('?')[1], prefer]), [
    ['region=US', paidPagePreferences],
    ['region=US', undefined],
  ]);
  assert.equal(h.$('article-page-range').textContent, '101–200 of 205');
  assert.equal(h.context.document.activeElement, focused);
});

test('a missing exact scope during a page read clears previously visible rows', async () => {
  const h = articleIndexHarness([
    pagedIndexResponse(0),
    () => Promise.reject(new CatalogRequestError('Missing vehicle', { status: 404, code: 'CATALOG_NOT_FOUND' })),
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  await h.context.moveArticlePage(1);
  assert.equal(h.context.indexPage, null);
  assert.equal(h.$('catalog-count').textContent, '');
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.shown.at(-1), 'welcome');
});

test('paged search shows current-page matches during wait or transport failure', async () => {
  const failure = deferredAuthOperation();
  const h = articleIndexHarness([
    pagedIndexResponse(0), () => failure.promise,
    () => Promise.reject(new CatalogRequestError('Unavailable', { status: 503 })),
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  h.$('search').value = 'Service article 100';
  h.$('search').events.input();
  const rows = h.$('articles').firstElementChild;
  assert.equal(rows.firstElementChild.dataset.articleId, pageFixtureArticles[99].id);
  assert.equal(h.$('catalog-count').textContent, '1 article from the loaded page. Searching…');
  failure.reject(new CatalogRequestError('Unavailable', { status: 503 }));
  await new Promise(setImmediate);
  assert.equal(rows.firstElementChild.dataset.articleId, pageFixtureArticles[99].id);
  assert.equal(h.$('catalog-count').textContent, '1 article from the loaded page. Search could not refresh.');
  h.$('search').value = 'No local matches';
  h.$('search').events.input();
  assert.equal(h.$('catalog-count').textContent, 'Searching articles…');
  await new Promise(setImmediate);
  assert.equal(h.$('catalog-count').textContent, 'Article search is unavailable. Try again.');
});

test('page refresh discards an in-flight search and accepts a fresh off-page result', async () => {
  for (const changed of ['revision', 'completeness']) {
    const page = deferredAuthOperation();
    const old = deferredAuthOperation();
    const fresh = deferredAuthOperation();
    const offPage = pageFixtureArticles[101];
    const h = articleIndexHarness([
      pagedIndexResponse(0, { failed: changed === 'completeness' }),
      () => page.promise, () => old.promise, () => fresh.promise,
    ]);
    h.context.vehicle = { id: scope.configuration_id, region: scope.region };
    await h.load();
    const updating = h.load();
    h.$('search').value = 'Procedure reference';
    h.$('search').events.input();
    page.resolve(pagedIndexResponse(0, { revision: (changed === 'revision' ? 'b' : 'a').repeat(64) }));
    await updating;
    assert.equal(h.requests[2].signal.aborted, true);
    old.resolve(indexResponse('completed', { complete: true, items: [pageFixtureArticles[102]] }));
    await new Promise(setImmediate);
    assert.equal(h.$('catalog-count').textContent, 'Searching articles…');
    fresh.resolve(indexResponse('completed', { complete: true, items: [offPage] }));
    await new Promise(setImmediate);
    assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, offPage.id);
    assert.equal(h.requests.length, 4);
  }
});

test('paid page negotiation rejects malformed shape and preserves an unpaged smaller fallback', async () => {
  const right = pagedIndexResponse(0);
  for (const response of [
    { ...right, configuration: { ...right.configuration, region: 'CA' } },
    { ...right, page: { ...right.page, revision: 'not-a-revision' } },
    { ...right, page: { ...right.page, offset: 100 } },
    { ...right, progress: null },
  ]) {
    const h = articleIndexHarness([response]);
    h.context.vehicle = { id: scope.configuration_id, region: scope.region };
    await assert.rejects(h.load(), /unreadable page/);
    assert.equal(h.$('articles').children.length, 0);
  }
  const h = articleIndexHarness([
    right,
    {
      ...indexResponse('completed', { complete: true, items: pageFixtureArticles.slice(0, 20) }),
      configuration: right.configuration,
    },
  ]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  await h.context.moveArticlePage(1);
  assert.equal(h.$('article-page-range').textContent, '');
  assert.equal(h.$('article-pages').hidden, true);
  assert.equal(h.$('catalog-count').textContent, '20 articles');
  assert.equal(h.requests.length, 2);
});

test('a paid page still displays stored rows when progress cannot be read', async () => {
  const h = articleIndexHarness([{ ...pagedIndexResponse(0), complete: false, progress: null }]);
  h.context.vehicle = { id: scope.configuration_id, region: scope.region };
  await h.load();
  assert.equal(h.$('articles').firstElementChild.children.length, 100);
  assert.equal(h.$('article-page-range').textContent, '1–100 of 205');
  assert.match(h.$('activity-text').textContent, /index update couldn’t load/);
  assert.equal(h.context.indexComplete, false);
});

test('a zero-match search keeps a failed partial index usable', async () => {
  const item = { id: 'one', title: 'Oil pump' };
  const h = articleIndexHarness([
    indexResponse('failed', { items: [item] }),
    indexResponse('failed'),
  ]);
  await h.load();
  assert.equal(h.$('catalog-count').textContent, '1 article available so far.');
  h.$('search').value = 'Alternator';
  h.$('search').events.input();
  await new Promise(setImmediate);
  assert.equal(h.$('catalog-count').textContent, '0 articles available so far.');
  assert.equal(h.$('no-results').textContent, 'No available articles match this search.');
  h.$('search').value = '';
  h.$('search').events.input();
  assert.equal(h.$('articles').firstElementChild.firstElementChild.dataset.articleId, item.id);
});

test('article index empty states distinguish pending, completed empty and no search matches', async () => {
  const pending = articleIndexHarness([indexResponse('pending', { items: [] })]);
  await pending.load();
  assert.equal(pending.$('no-results').hidden, false);
  assert.match(pending.$('no-results').textContent, /still being prepared/i);

  const empty = articleIndexHarness([indexResponse('completed', { complete: true, items: [] })]);
  await empty.load();
  assert.equal(empty.$('no-results').hidden, false);
  assert.match(empty.$('no-results').textContent, /no articles are currently available/i);

  const search = articleIndexHarness([indexResponse('completed', { complete: true, items: [
    { id: 'source/pump', title: 'Oil pump', kind: 'procedure' },
  ] })]);
  await search.load();
  search.$('search').value = 'alternator';
  search.context.renderArticles();
  assert.equal(search.$('no-results').hidden, false);
  assert.match(search.$('no-results').textContent, /no articles match this search/i);
});

test('Workshop input searches owned article content through protected index query', async () => {
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'title-only', title: 'Service notes' }] }),
    indexResponse('completed', { complete: true, items: [{ id: 'content-hit', title: 'Service notes', kind: 'procedure' }] }),
  ]);
  await h.load();
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));

  assert.equal(h.requests[1].path, '/v1/catalog/vehicles/B/articles?q=ground+strap&region=US');
  const list = h.$('articles').children[0];
  assert.deepEqual(list.children.map(row => row.children[0].children[0].textContent), ['Service notes']);
  assert.equal(new URL(list.children[0].children[0].href, 'https://cars.example').searchParams.get('article'), 'content-hit');
  assert.equal(h.$('catalog-count').textContent, '1 article');
});

test('pasting a long title immediately finds only its exact off-page match', async () => {
  const article = { id: 'exact-title', title: longArticleTitle };
  const others = Array.from({ length: 101 }, (_, index) => ({ id: `other-${index}`, title: `Service article ${index}` }));
  others[0].title = `${longArticleTitle} supplement`;
  others[1].component = longArticleTitle;
  const response = deferredAuthOperation();
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [...others, article] }),
    () => response.promise,
  ]);
  h.context.location = new URL('https://cars.example/workshop/?configuration=B&region=US');
  h.context.names = [];
  h.context.history = { replaceState(_state, _title, url) { h.context.location = new URL(url, h.context.location); } };
  runInNewContext(appSection('function updateURL(', 'function rememberOrderRoute('), h.context);
  await h.load();
  assert.equal(h.$('article-page-range').textContent, '1–100 of 102');
  const paste = ` ${longArticleTitle.toLowerCase()} `;
  h.$('search').value = paste;
  h.$('search').events.input();
  const list = h.$('articles').firstElementChild;
  assert.deepEqual(list.children.map(row => row.dataset.articleId), [article.id]);
  assert.equal(h.$('article-pages').hidden, true);
  assert.equal(h.context.location.searchParams.get('q'), paste);
  assert.equal(h.context.location.searchParams.has('title'), false);
  assert.deepEqual(Object.fromEntries(new URL(h.requests[1].path, h.context.location).searchParams), {
    title: paste.trim(), region: 'US',
  });
  response.resolve(indexResponse('completed', { complete: true, items: [article] }));
  await new Promise(setImmediate);
  assert.deepEqual(list.children.map(row => row.dataset.articleId), [article.id]);
  assert.equal(h.requests.length, 2);
  h.$('search').value = '';
  h.$('search').events.input();
  assert.equal(h.$('article-page-range').textContent, '1–100 of 102');
  assert.equal(h.requests.length, 2);
});

test('open demo content search keeps its access marker and excludes unreadable hits', async () => {
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [
      { id: 'ready', title: 'Service notes', availability: 'available' },
      { id: 'waiting', title: 'Index only', availability: 'unavailable' },
    ] }),
    indexResponse('completed', { complete: true, items: [
      { id: 'ready', title: 'Service notes', availability: 'available' },
      { id: 'waiting', title: 'Index only', availability: 'unavailable' },
    ] }),
  ], { openDemo: true });
  await h.load();
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests[1].path, '/v1/catalog/vehicles/B/articles?q=ground+strap&region=US&demo=1');
  assert.equal(h.$('articles').children[0].children.length, 1);
});

test('changing hydration coalesces an in-flight query and only keeps current matching descriptors', async () => {
  const first = deferredAuthOperation(), followUp = deferredAuthOperation();
  const polls = [deferredAuthOperation(), deferredAuthOperation()];
  const same = { id: 'same', title: 'Pump service', availability: 'available', source_revision_id: 'rev-1' };
  const removed = { ...same, id: 'removed' };
  const changed = { ...same, id: 'changed' };
  const updated = { ...changed, source_revision_id: 'rev-2' };
  const added = { ...same, id: 'added' };
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: [same, removed, changed] }),
    () => first.promise,
    indexResponse('running', { hydrating: true, items: [same, updated] }),
    indexResponse('completed', { complete: true, items: [same, updated, added] }),
    () => followUp.promise,
  ], { wait: () => polls.shift().promise });
  const releasePolls = [...polls];
  const timers = [];
  h.context.setTimeout = (callback, delay) => { timers.push(delay); callback(); return timers.length; };
  h.$('search').value = 'pump';
  const loading = h.load();
  await new Promise(setImmediate);
  const firstRequest = h.requests[1];
  assert.match(firstRequest.path, /\?q=pump&region=US$/);
  releasePolls[0].resolve();
  await new Promise(setImmediate);
  assert.equal(firstRequest.signal.aborted, false);
  releasePolls[1].resolve();
  await loading;
  assert.equal(h.requests.filter(request => request.path.includes('q=')).length, 1);
  first.resolve(indexResponse('running', { items: [same, removed, changed] }));
  await new Promise(setImmediate);
  assert.deepEqual(h.context.searchItems.map(item => item.id), ['same']);
  assert.equal(h.$('articles').children[0].children.length, 1);
  assert.equal(h.context.searchPending, true);
  assert.equal(h.requests.filter(request => request.path.includes('q=')).length, 2);
  followUp.resolve(indexResponse('completed', { complete: true, items: [same, added] }));
  await new Promise(setImmediate);
  assert.deepEqual(h.context.searchItems.map(item => item.id), ['same', 'added']);
  assert.equal(h.context.searchPending, false);
  assert.equal(h.$('catalog-count').textContent, '2 articles');
  assert.deepEqual(timers, []);
});

test('same-query hydration keeps settled hits and new queries show loaded matches during debounce', async () => {
  const poll = deferredAuthOperation(), refresh = deferredAuthOperation();
  const hit = { id: 'same', title: 'Pump service', availability: 'available', source_revision_id: 'rev-1' };
  const extra = { ...hit, id: 'other', title: 'More service notes' };
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: [hit] }),
    indexResponse('running', { items: [hit] }),
    indexResponse('completed', { complete: true, items: [hit, extra] }),
    () => refresh.promise,
    indexResponse('completed', { complete: true, items: [extra] }),
  ], { wait: () => poll.promise });
  const typed = [];
  h.context.setTimeout = (callback, delay) => { typed.push({ callback, delay }); return typed.length; };
  h.$('search').value = 'pump';
  const loading = h.load();
  await new Promise(setImmediate);
  assert.equal(h.$('articles').children[0].children.length, 1);
  poll.resolve();
  await loading;
  assert.equal(h.$('articles').children[0].children.length, 1);
  assert.equal(h.context.searchPending, true);
  assert.deepEqual(typed, []);
  const refreshing = h.requests[3];
  h.$('search').value = 'notes';
  h.$('search').events.input();
  assert.equal(refreshing.signal.aborted, true);
  assert.deepEqual(h.$('articles').children[0].children.map(row => row.dataset.articleId), [extra.id]);
  assert.match(h.$('catalog-count').textContent, /loaded index.*searching/i);
  assert.deepEqual(typed.map(timer => timer.delay), [150]);
  typed[0].callback();
  refresh.resolve(indexResponse('completed', { complete: true, items: [hit] }));
  await new Promise(setImmediate);
  assert.deepEqual(h.context.searchItems.map(item => item.id), ['other']);
});

test('hydrating index polls do not restart a settled owned-content search', async () => {
  let releasePoll;
  const gate = new Promise(resolve => { releasePoll = resolve; });
  const pending = indexResponse('running', { hydrating: true, items: [{ id: 'index', title: 'Service notes' }] });
  const h = articleIndexHarness([
    pending,
    indexResponse('running', { items: [{ id: 'content-hit', title: 'Ground strap service' }] }),
    pending,
    pending,
  ], { wait: () => gate });
  const loading = h.load();
  await new Promise(resolve => setImmediate(resolve));
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.$('articles').children[0].children[0].children[0].children[0].textContent, 'Ground strap service');
  releasePoll();
  await loading;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.filter(request => request.path.includes('?q=')).length, 1);
  assert.equal(h.$('articles').children[0].children[0].children[0].children[0].textContent, 'Ground strap service');
});

test('a completed index refreshes a formerly partial content search once', async () => {
  let releasePoll;
  const gate = new Promise(resolve => { releasePoll = resolve; });
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true, items: [{ id: 'index', title: 'Service notes' }] }),
    indexResponse('running', { items: [{ id: 'first', title: 'Ground strap service' }] }),
    indexResponse('completed', { complete: true, items: [{ id: 'index', title: 'Service notes' }, { id: 'new', title: 'More service notes' }] }),
    indexResponse('completed', { complete: true, items: [
      { id: 'first', title: 'Ground strap service' }, { id: 'new', title: 'New ground strap notes' },
    ] }),
  ], { wait: () => gate });
  const loading = h.load();
  await new Promise(resolve => setImmediate(resolve));
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.context.searchComplete, false);
  releasePoll();
  await loading;
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.filter(request => request.path.includes('?q=')).length, 2);
  assert.equal(h.context.searchComplete, true);
  assert.deepEqual(h.$('articles').children[0].children.map(row => row.children[0].children[0].textContent), [
    'Ground strap service', 'New ground strap notes',
  ]);
});

test('reopening an owned index removes a withdrawn content-search result', async () => {
  const privateItem = { id: 'private', title: 'Service notes', source_revision_id: 'source-1' };
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [privateItem] }),
    indexResponse('completed', { complete: true, items: [privateItem] }),
    indexResponse('completed', { complete: true, items: [] }),
  ]);
  await h.load();
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.$('articles').children[0].children.length, 1);
  await h.load();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.filter(request => request.path.includes('?q=')).length, 1);
  assert.equal(h.requests.length, 3);
  assert.equal(h.$('articles').children[0].children.length, 0);
});

test('reopening an owned index refreshes content search after article revision changes', async () => {
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'article', title: 'Service notes', source_revision_id: 'source-1' }] }),
    indexResponse('completed', { complete: true, items: [{ id: 'article', title: 'Service notes', source_revision_id: 'source-1' }] }),
    indexResponse('completed', { complete: true, items: [{ id: 'article', title: 'Service notes', source_revision_id: 'source-2' }] }),
    indexResponse('completed', { complete: true, items: [] }),
  ]);
  await h.load();
  h.$('search').value = 'old procedure';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.$('articles').children[0].children.length, 1);
  await h.load();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.filter(request => request.path.includes('?q=')).length, 2);
  assert.equal(h.$('articles').children[0].children.length, 0);
});

test('a complete index becoming incomplete retracts a definitive search no-match', async () => {
  const descriptor = { id: 'article', title: 'Service notes', source_revision_id: 'source-1' };
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [descriptor] }),
    indexResponse('completed', { complete: true, items: [] }),
    indexResponse('running', { items: [descriptor] }),
    indexResponse('running', { items: [] }),
  ]);
  await h.load();
  h.$('search').value = 'alternator';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(h.$('no-results').textContent, /no articles match/i);
  await h.load();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.filter(request => request.path.includes('?q=')).length, 2);
  assert.match(h.$('no-results').textContent, /still being prepared/i);
  assert.doesNotMatch(h.$('no-results').textContent, /no articles match/i);
});

test('Workshop aborts a stale exact title search after a newer keyword query', async () => {
  let resolveOld;
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'index', title: 'Service notes' }] }),
    () => new Promise(resolve => { resolveOld = resolve; }),
    indexResponse('completed', { complete: true, items: [{ id: 'new', title: 'Battery service' }] }),
  ]);
  await h.load();
  h.$('search').value = longArticleTitle;
  h.$('search').events.input();
  h.$('search').value = 'battery';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests[1].signal.aborted, true);
  assert.equal(new URL(h.requests[1].path, 'https://cars.example').searchParams.get('title'), longArticleTitle);
  assert.equal(h.requests[2].path, '/v1/catalog/vehicles/B/articles?q=battery&region=US');
  assert.equal(h.$('articles').children[0].children[0].children[0].children[0].textContent, 'Battery service');
  resolveOld(indexResponse('completed', { complete: true, items: [{ id: 'old', title: 'Old result' }] }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.$('articles').children[0].children[0].children[0].children[0].textContent, 'Battery service');
});

test('Workshop content search cannot publish after selected vehicle changes', async () => {
  let resolveOld;
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'private-b', title: 'Vehicle B repair' }] }),
    () => new Promise(resolve => { resolveOld = resolve; }),
  ]);
  await h.load();
  h.$('search').value = 'repair';
  h.$('search').events.input();
  h.context.vehicle = { id: 'C', region: 'US' };
  h.context.clearProtected();
  resolveOld(indexResponse('completed', { complete: true, items: [{ id: 'private-b', title: 'Vehicle B repair' }] }));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests[1].signal.aborted, true);
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.context.searchItems, null);
});

test('Workshop exact title search revocation clears private rows and returns to welcome', async () => {
  const denied = Object.assign(new Error('Grant revoked'), { status: 403 });
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'private', title: longArticleTitle }] }),
    () => Promise.reject(denied),
  ]);
  await h.load();
  h.$('search').value = longArticleTitle;
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.context.articles.length, 0);
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.$('catalog-count').textContent, '');
  assert.equal(h.shown.at(-1), 'welcome');
  assert.match(h.statuses.at(-1).text, /Grant revoked/i);
});

test('Workshop search grant revocation keeps a paid buyer out of a second checkout', async () => {
  const revoked = Object.assign(new Error('Grant revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'private', title: 'Private repair' }] }),
    () => Promise.reject(revoked),
  ]);
  await h.load();
  h.context.currentOrder = 'paid-order';
  h.context.paidOrder = { id: 'paid-order', configuration_id: 'B', region: 'US' };
  h.$('search').value = 'repair';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.context.access, 'revoked');
  assert.equal(h.context.currentOrder, '');
  assert.equal(h.context.paidOrder, null);
  assert.deepEqual(h.clearedOrders, ['paid-order']);
  assert.equal(h.$('articles').children.length, 0);
  assert.match(h.statuses.at(-1).text, /revoked.*support/i);
});

test('Workshop content search partial response never claims no matches', async () => {
  const h = articleIndexHarness([
    indexResponse('pending', { items: [{ id: 'index', title: 'Service notes' }] }),
    indexResponse('pending', { items: [] }),
  ]);
  await h.load();
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(h.$('no-results').textContent, /still being prepared/i);
  assert.doesNotMatch(h.$('no-results').textContent, /no articles match/i);
  assert.match(h.$('catalog-count').textContent, /still being prepared/i);
});

test('search can share an exact paid reader before the unfiltered index has articles', async () => {
  const refresh = deferredAuthOperation();
  const descriptor = { id: routeArticle, title: 'Oil pump' };
  const h = articleIndexHarness([
    indexResponse('running', { hydrating: true }),
    indexResponse('running', { hydrating: true, items: [descriptor] }),
  ], { wait: () => refresh.promise });
  const { context } = h;
  context.vehicle = { id: scope.configuration_id, region: scope.region };
  context.location = new URL(`https://cars.example/workshop/?order=${orderID}&q=pump`);
  context.URLSearchParams = URLSearchParams;
  context.validScope = validScope;
  context.scope = () => ({ configuration_id: context.vehicle.id, region: context.vehicle.region });
  context.history = { replaceState(_state, _unused, url) { context.location.href = new URL(url, context.location).href; } };
  context.currentOrder = orderID;
  context.paidOrder = { id: orderID, ...scope };
  runInNewContext(
    appSection('function clearOrderRoute(', 'function populate(') +
    appSection('function clearPaidOrderAction(', 'function completePaidOrder('),
    context,
  );
  const loading = h.load();
  try {
    await new Promise(setImmediate);
    assert.equal(context.location.searchParams.get('order'), orderID);
    h.$('search').value = 'pump';
    h.$('search').events.input();
    await new Promise(setImmediate);
    assert.equal(h.requests.length, 2);
    assert.equal(context.articles.length, 0);
    const link = h.$('articles').children[0].children[0].children[0];
    const params = new URL(link.href, context.location).searchParams;
    assert.equal(params.has('order'), false);
    assert.equal(params.get('configuration'), scope.configuration_id);
    assert.equal(params.get('region'), scope.region);
    assert.equal(params.get('article'), routeArticle);
    assert.equal(params.get('q'), 'pump');
    assert.equal(h.$('check-order').hidden, true);
    assert.equal(context.paidOrder.id, orderID);
  } finally {
    h.navigation.clear();
    refresh.resolve();
    await assert.rejects(loading, { name: 'AbortError' });
  }
});

test('Workshop search failure is announced in the polite result status', async () => {
  const h = articleIndexHarness([
    indexResponse('completed', { complete: true, items: [{ id: 'index', title: 'Service notes' }] }),
    () => Promise.reject(Object.assign(new Error('temporary outage'), { status: 503 })),
  ]);
  await h.load();
  h.$('search').value = 'ground strap';
  h.$('search').events.input();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(h.$('catalog-count').textContent, /search is unavailable/i);
  assert.match(h.$('no-results').textContent, /search is unavailable/i);
});

test('completed empty article index stays empty when a saved search query is present', async () => {
  const h = articleIndexHarness([indexResponse('completed', { complete: true, items: [] })]);
  h.$('search').value = 'alternator';
  await h.load();
  assert.equal(h.$('no-results').hidden, false);
  assert.match(h.$('no-results').textContent, /no articles are currently available/i);
});

test('article index terminal failure does not claim it is still being prepared', async () => {
  const h = articleIndexHarness([indexResponse('failed', { items: [] })]);
  await h.load();
  assert.equal(h.$('no-results').hidden, false);
  assert.match(h.$('no-results').textContent, /could not be prepared/i);
});

test('actual status DOM clears vehicle A completion immediately before vehicle B pending or terminal read resolves', async () => {
  for (const result of [indexResponse('pending', { hydrating: true }), indexResponse('failed')]) {
    let resolve;
    const h = articleIndexHarness([() => new Promise(done => { resolve = done; }), result]);
    h.context.status('Article index ready for vehicle A.', { complete: true });
    const loading = h.load();
    assert.equal(h.requests.length, 1);
    assert.equal(h.$('completion-status').textContent, '', 'clear A completion before awaiting B');
    resolve(result);
    await loading;
    assert.equal(h.$('completion-status').textContent, '');
  }
});

test('obsolete article index loads cannot clear or publish current navigation state', async () => {
  const h = articleIndexHarness([indexResponse('completed', { complete: true })]);
  const stale = h.navigation.next();
  h.navigation.next();
  h.context.status('Current vehicle is ready.', { complete: true });
  await h.load('', stale);
  assert.equal(h.requests.length, 0);
  assert.equal(h.$('completion-status').textContent, 'Current vehicle is ready.');

  let resolve;
  const inFlight = articleIndexHarness([() => new Promise(done => { resolve = done; })]);
  const loading = inFlight.load();
  inFlight.navigation.next();
  resolve(indexResponse('completed', { complete: true, items: [{ id: 'obsolete' }] }));
  await assert.rejects(loading, { name: 'AbortError' });
  assert.equal(inFlight.updates.length, 0);
  assert.equal(inFlight.statuses.some(s => s.complete === true), false);
});

test('generation changes without abort suppress in-flight article index rendering and ready copy', async () => {
  let resolve, current = true;
  const h = articleIndexHarness([() => new Promise(done => { resolve = done; })]);
  const generation = { signal: new AbortController().signal, current: () => current };
  const loading = h.load('', generation);
  current = false;
  resolve(indexResponse('completed', { complete: true, items: [{ id: 'obsolete' }] }));
  await loading;
  assert.equal(h.requests.length, 1);
  assert.equal(h.$('articles').children.length, 0);
  assert.equal(h.$('completion-status').textContent, '');
  assert.equal(h.statuses.some(s => s.complete === true), false);
});

const merchantFixture = () => ({
  enabled: true,
  terms_version: 'workshop-v1',
  terms_url: 'https://merchant.example/terms',
  privacy_url: 'https://merchant.example/privacy',
  refund_url: 'https://merchant.example/refunds',
  contact_url: 'https://merchant.example/contact',
  tax_notice: 'Synthetic fixture notice.',
});
const quoteTermsFixture = () => ({ purchase_terms_version: 'workshop-v1' });

test('paid access pending renders a non-Buy action even without merchant configuration', () => {
  for (const merchant of [merchantFixture(), null]) {
    const nodes = new Map();
    const $ = id => {
      if (!nodes.has(id)) nodes.set(id, {
        hidden: false, disabled: false, textContent: '', dataset: {},
        replaceChildren() {}, append() {}, removeAttribute() {},
      });
      return nodes.get(id);
    };
    const context = {
      $, validScope, validQuote, purchaseConfiguration, configurationLabel,
      scope: () => scope, quote, merchant, access: 'pending', currentOrder: '', unconfirmedOrder: null,
      vehicle: { id: scope.configuration_id, region: scope.region },
      session: { state: { authenticated: true, ready: true } },
      document: { createTextNode: text => ({ textContent: text }) },
      element: (tag, text) => ({ tag, textContent: text }),
    };
    runInNewContext(appSection('function renderPurchase(', 'async function selectVehicle('), context);
    context.renderPurchase();
    assert.match($('purchase-message').textContent, /Payment received.*do not pay again/);
    assert.equal($('purchase-action').disabled, true);
    assert.doesNotMatch($('purchase-action').textContent, /Buy/);
  }
});

test('checkout remains disabled while purchase settings are loading', () => {
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, { dataset: {}, replaceChildren() {}, append() {}, removeAttribute() {} });
    return nodes.get(id);
  };
  const context = {
    $, validScope, validQuote, purchaseConfiguration, configurationLabel,
    scope: () => scope, quote: scopedQuoteFixture(), merchant: null,
    merchantRequest: Promise.resolve(), access: 'missing', currentOrder: '', unconfirmedOrder: null,
    vehicle: { id: scope.configuration_id, region: scope.region },
    session: { state: { authenticated: true, ready: true } },
    document: { createTextNode: text => ({ textContent: text }) },
    element: (tag, text) => ({ tag, textContent: text }),
  };
  runInNewContext(appSection('function renderPurchase(', 'async function selectVehicle('), context);
  context.renderPurchase();
  assert.equal($('purchase-message').textContent, 'Checking purchase availability…');
  assert.equal($('purchase-action').disabled, true);
  assert.equal($('purchase-terms').hidden, true);
  context.merchant = merchantFixture();
  context.merchantRequest = null;
  context.renderPurchase();
  assert.equal($('purchase-action').disabled, false);
  assert.equal($('purchase-terms').hidden, false);
});

test('purchase readiness requires the supported terms contract', async t => {
  assert.equal(purchaseConfiguration(merchantFixture(), quoteTermsFixture()), true);
  for (const [label, version] of [
    ['missing', undefined], ['null', null], ['empty', ''], ['unsupported', 'workshop-v2'],
  ]) {
    await t.test(`matching ${label} terms remain unavailable`, () => {
      const config = { ...merchantFixture(), terms_version: version };
      const quote = { purchase_terms_version: version };
      assert.equal(purchaseConfiguration(config, quote), false);
    });
  }
  assert.equal(purchaseConfiguration(merchantFixture(), { purchase_terms_version: 'workshop-v2' }), false);
  assert.equal(purchaseConfiguration(merchantFixture(), {}), false);
  assert.equal(purchaseConfiguration(merchantFixture(), null), false);
  assert.equal(purchaseConfiguration(null, quoteTermsFixture()), false);
});

test('purchase readiness accepts only exact loopback TEST notice links', () => {
  const origin = 'http://localhost:3013';
  const config = merchantFixture();
  for (const key of ['terms_url', 'privacy_url', 'refund_url', 'contact_url'])
    config[key] = `${origin}/workshop/test-notices/${key.slice(0, -4)}`;
  const quote = quoteTermsFixture();
  assert.equal(purchaseConfiguration(config, quote), false);
  assert.equal(purchaseConfiguration(config, quote, { testCheckout: false, origin }), false);
  assert.equal(purchaseConfiguration(config, quote, { testCheckout: true, origin }), true);
  for (const badOrigin of ['http://localhost:3014', 'http://localhost',
    'http://localhost:3013/', 'http://localhost:3013.evil.test',
    'http://127.0.0.2:3013', 'https://localhost:3013'])
    assert.equal(purchaseConfiguration(config, quote, { testCheckout: true, origin: badOrigin }), false, badOrigin);
  for (const key of ['terms_url', 'privacy_url', 'refund_url', 'contact_url']) {
    for (const suffix of ['?x=1', '/', '#fragment', '-other'])
      assert.equal(purchaseConfiguration({ ...config, [key]: config[key] + suffix }, quote,
        { testCheckout: true, origin }), false, key + suffix);
  }
});

test('purchase readiness fails closed for unavailable merchant fields', () => {
  for (const enabled of [false, null, undefined, 'true', 1])
    assert.equal(purchaseConfiguration({ ...merchantFixture(), enabled }, quoteTermsFixture()), false);
  for (const tax_notice of [null, undefined, '', ' \n\t', 0])
    assert.equal(purchaseConfiguration({ ...merchantFixture(), tax_notice }, quoteTermsFixture()), false);
  for (const key of ['terms_url', 'privacy_url', 'refund_url', 'contact_url']) {
    for (const value of [null, undefined, '', '/terms', '//merchant.example/terms',
      'http://merchant.example/terms', 'javascript:alert(1)', 'data:text/plain,x',
      'https://user:pass@merchant.example/terms', 'https://merchant.example/has space',
      'https://merchant.example/line\nfeed', 'https://']) {
      assert.equal(purchaseConfiguration({ ...merchantFixture(), [key]: value }, quoteTermsFixture()), false, `${key}: ${String(value)}`);
    }
  }
});


// A deliberately bounded DOM model: production renderers/helpers run unchanged.
// This observes DOM/state contracts, not browser layout or accessibility trees.
class ArticleMediaNode {
  constructor(tagName) {
    this.tagName = tagName;
    this.style = { setProperty(name, value) { this[name] = value; } };
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = new Map();
    this.handlers = new Map();
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this._text = '';
  }
  focus() { this.focusCalls = (this.focusCalls || 0) + 1; }
  scrollIntoView(options) { this.lastScroll = options; }
  getBoundingClientRect() { return { top: 0 }; }
  get textContent() { return this._text + this.children.map(n => n.textContent).join(''); }
  set textContent(value) { this.replaceChildren(); this._text = String(value); }
  get isConnected() { return this.tagName === 'body' || Boolean(this.parentNode?.isConnected); }
  contains(node) { return node === this || Boolean(node?.parentNode && this.contains(node.parentNode)); }
  matches(selector) {
    return selector.startsWith('.') ? this.className === selector.slice(1) : this.tagName === selector;
  }
  get previousElementSibling() {
    const siblings = this.parentNode?.children || [];
    return siblings[siblings.indexOf(this) - 1] || null;
  }
  get nextSibling() {
    const siblings = this.parentNode?.children || [];
    return siblings[siblings.indexOf(this) + 1] || null;
  }
  remove() {
    if (this.parentNode) {
      const siblings = this.parentNode.children;
      siblings.splice(siblings.indexOf(this), 1);
      this.parentNode = null;
    }
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node.tagName === '#fragment') this.append(...node.children);
      else { node.remove(); node.parentNode = this; this.children.push(node); }
    }
  }
  replaceChildren(...nodes) {
    for (const child of [...this.children]) child.remove();
    this._text = '';
    this.append(...nodes);
  }
  before(node) {
    if (!this.parentNode) return;
    node.remove();
    node.parentNode = this.parentNode;
    const siblings = this.parentNode.children;
    siblings.splice(siblings.indexOf(this), 0, node);
  }
  replaceWith(node) {
    if (!this.parentNode) return;
    if (typeof node === 'string') {
      const text = new ArticleMediaNode('#text');
      text.textContent = node;
      node = text;
    }
    const parent = this.parentNode, index = parent.children.indexOf(this);
    node.remove(); this.remove(); node.parentNode = parent;
    parent.children.splice(index, 0, node);
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  removeAttribute(name) { this.attributes.delete(name); delete this[name]; }
  addEventListener(name, handler) {
    const handlers = this.handlers.get(name) || [];
    handlers.push(handler); this.handlers.set(name, handlers);
  }
  removeEventListener(name, handler) {
    this.handlers.set(name, (this.handlers.get(name) || []).filter(value => value !== handler));
  }
  dispatch(name, event = {}) { for (const handler of this.handlers.get(name) || []) handler(event); }
  dispatchEvent(event) { this.dispatch(event.type, event); }
  querySelector(tag) {
    if (tag === '.figure-viewport')
      return mediaDescendants(this, 'div').find(node => node.matches(tag)) || null;
    return mediaDescendants(this, tag)[0] || null;
  }
  querySelectorAll(selector) {
    if (selector === 'a[data-article-target]')
      return mediaDescendants(this, 'a').filter(link => link.dataset.articleTarget);
    if (selector === ':scope > h3.article-heading')
      return this.children.filter(node => node.tagName === 'h3' && node.className === 'article-heading');
    if (selector === '[data-pending-source-image]')
      return mediaDescendants(this, 'p').filter(node => 'pendingSourceImage' in node.dataset);
    if (selector === 'img') return mediaDescendants(this, 'img');
    assert.equal(selector, 'figure');
    return mediaDescendants(this, 'figure');
  }
}
function mediaDescendants(node, tag) {
  return node.children.flatMap(child => [
    ...(child.tagName === tag ? [child] : []), ...mediaDescendants(child, tag),
  ]);
}
const mediaTags = node => node.children.map(n => n.tagName);
const mediaIDs = node => mediaDescendants(node, 'img').map(n => n.dataset.assetId);
const mediaURL = token => `/v1/catalog/images/v2.${token}`;
const mediaSourceURL = '/v1/catalog/vehicles/v/articles/a/source?source_revision_id=11111111-1111-4111-8111-111111111111';
function mediaArticle(blocks, images = [], changes = {}) {
  return { id: 'a', title: 'Pump service', content_origin: 'source', view_revision: 'view-1',
    source_revision_id: '11111111-1111-4111-8111-111111111111',
    document: { blocks }, images, ...changes };
}
function articleMediaHarness(overrides = {}) {
  const body = new ArticleMediaNode('body'), nodes = new Map();
  const ids = ['articles', 'article-content', 'library-items',
    'article-title', 'catalog-count', 'article-pages', 'article-page-range', 'article-prev', 'article-next',
    'article-categories', 'category-list', 'article-category',
    'print', 'print-status', 'reader-sections',
    'welcome', 'reader', 'catalog', 'library', 'reader-vehicle', 'reader-engine', 'purchase', 'purchase-selection',
    'article-kind', 'article-limits', 'check-order',
    'library-more', 'library-message', 'library-title', 'back-related'];
  for (const id of ids) { const node = new ArticleMediaNode('div'); nodes.set(id, node); body.append(node); }
  const navigation = new NavigationGeneration(), searchNavigation = new NavigationGeneration(), g = navigation.next();
  const shows = [], statuses = [];
  const context = {
    URL, URLSearchParams, AbortController, AbortSignal, Event, uuid, articlePresentation, workshopRole, configurationLabel, localImageURL,
    awaitingArticleRewrite, processingArticle, readableArticle, readyReprojectedSource,
    session: { state: { mode: null } }, sessionRequest: null,
    document: { body, title: '', createElement: tag => new ArticleMediaNode(tag),
      createDocumentFragment: () => new ArticleMediaNode('#fragment') },
    window: new EventTarget(),
    requestAnimationFrame() {},
    location: { origin: 'https://cars.example' },
    history: {},
    $: id => { assert.ok(nodes.has(id), `known DOM node ${id}`); return nodes.get(id); },
    navigation, searchNavigation, searchItems: null, searchQuery: '', searchPending: false,
    searchComplete: false, searchError: false, searchTimer: null, clearTimeout() {},
    currentArticle: null, articleIndexOrigin: null, renderedRevision: '',
    articleImageRefresh: null, articles: [],
    libraryCursor: null, libraryPageRequest: null,
    currentOrder: '',
    access: 'granted', quote: { configuration_label: '2005 Toyota' }, vehicle: { region: 'US' },
    articlePath: id => `/v1/catalog/vehicles/v/articles/${id}`,
    requestArticleJSON: () => assert.fail('unexpected article request'),
    requestJSON: () => assert.fail('unexpected source request'),
    show: id => shows.push(id), status: (message, options) => statuses.push({ message, options }),
    ...overrides,
  };
  installArticleRequestPath(context);
  runInNewContext([
    appSection('const element =', 'const session ='),
    appSection('function clearProtected(', 'async function operation('),
    appSection('function vehicleIdentityLabel(', 'function purchaseConfigured('),
    appSection('function hasRetainedArticleRevision(', 'function renderArticleLinks('),
    appSection('const assetID =', 'async function loadArticle('),
    appSection('function rememberIndexArticleReadiness(', 'function returnToArticleIndex('),
    appSection('$("reader-sections")?.addEventListener(', '$("back").addEventListener('),
    appSection('function recentMediaURLs(', 'async function library('),
  ].join('\n'), context);
  return { context, g, nodes, navigation, shows, statuses,
    render(article) { context.renderArticle(article, g); return nodes.get('article-content'); },
    content(article) { const parent = new ArticleMediaNode('div'); body.append(parent); context.renderContent(parent, article, g); return parent; },
  };
}

test('3D offers use the specific part illustration, including mixed galleries and single component locations', () => {
  const { context } = articleMediaHarness();
  const kind = (article, alt, media_type, single = true) => context.partRenderKind(article, {
    image: {}, reference: { alt },
  }, { media_type }, single);
  const location = { title: 'Electric Fuel Pump', part_diagram: true };
  assert.equal(kind(location, 'Image'), 'pump');
  // An electric pump article and a fuel injector article share a rail illustration.
  const rail = { content_sha256: 'a34d27b7ad287d16741c15b704a0c9df0a1a64ada61b657258261a80afce4b6c' };
  const diagram = { reference: { alt: 'Article illustration' }, image: rail };
  assert.equal(context.partRenderKind(location, diagram, {}, true), 'rail');
  assert.equal(context.partRenderKind(location, diagram, { media_type: 'schematic' }, true), null);
  const exploded = { media_type: 'exploded_view', callouts: [
    { label: '1', description: 'Direct rail' }, { label: '5', description: 'Solenoid valve injectors' },
  ] };
  assert.equal(context.partRenderKind(location, { ...diagram, image: {} }, exploded, true), 'rail');
  assert.equal(context.partRenderKind(location, { ...diagram, image: {} }, {
    ...exploded, callouts: [{ label: 'Fuel pump' }, { label: 'Fuel level sensor' }],
  }, false), 'pump');
  assert.equal(kind({}, 'Oil pump assembly'), 'oil');
  assert.equal(kind({}, 'Fuel filler flap'), 'door');
  assert.equal(kind({ ...location, title: 'Fuel Injector' }, 'Article illustration'), 'rail');
  assert.equal(kind({ ...location, title: 'Fuel Door' }, 'Image'), 'door');
  assert.equal(kind({}, 'Exploded view of the assembly'), 'relief');
  assert.equal(kind({}, 'Wheel hub assembly'), 'hub');
  assert.equal(kind({}, 'Electric fuel pump'), 'pump');
  assert.equal(kind({}, 'Wheel bearing exploded parts view'), 'relief');
  assert.equal(kind({}, 'Remove the fuel pump assembly'), null);
  assert.equal(kind(location, 'Fuel pump relay'), 'relief');
  assert.equal(kind(location, 'Fuel rail pressure sensor'), 'relief');
  assert.equal(kind({}, 'Figure 1', 'exploded_view'), 'relief');
  assert.equal(kind({}, 'Image'), null);
  assert.equal(kind({ title: 'Fuel Pump Replacement' }, 'Seal', undefined, false), null);
  assert.equal(kind({ title: 'Fuel Pump Replacement' }, 'Wheel hub', undefined, false), 'hub');
  for (const label of ['Wiring diagram', 'Connector pinout', 'Circuit legend', 'Table 1', 'Photo', 'Page 1 of 2'])
    assert.equal(kind(location, label), null);
  for (const type of ['schematic', 'location_photo', 'scope_capture', 'table'])
    assert.equal(kind(location, 'Fuel pump assembly', type), null);
});

test('the lazy preview loads and every illustrated group is visible, pickable and rotatable', async () => {
  const { showPartRender } = await import('./workshop/part-render.mjs');
  const { createPartModel } = await import('./workshop/part-models.mjs');
  assert.equal(typeof showPartRender, 'function');
  const canvas = { width: 400, height: 320 };
  let frame;
  const context = {
    canvas, getTransform: () => ({ a: 1 }),
    createImageData: (width, height) => ({ width, height, data: new Uint8ClampedArray(width * height * 4) }),
    putImageData(image) { frame = image.data; },
  };
  for (const [kind, count] of Object.entries({ pump: 5, rail: 7, door: 5, hub: 1, oil: 4 })) {
    const model = createPartModel(kind);
    assert.equal(model.parts.length, count);
    if (kind === 'rail') assert.equal(model.parts[4].anchors.length, 4);
    if (kind === 'pump') {
      assert.match(model.parts[1].name, /5-pin/);
      assert.match(model.parts[3].name, /8-pin/);
    }
    const draw = options => {
      model.draw(context, { ...canvas, labels: false, ...options });
      return Buffer.from(frame);
    };
    const front = draw({});
    const visible = new Set();
    for (let y = 0; y < canvas.height; y++) {
      for (let x = 0; x < canvas.width; x++) {
        const part = model.hit(x, y);
        if (part !== -1) visible.add(part);
      }
    }
    assert.deepEqual(visible, new Set(model.parts.keys()), kind);
    assert.ok(!front.equals(draw({ mode: 'blueprint' })), kind + ' blueprint');
    assert.ok(!front.equals(draw({ mode: 'shaded' })), kind + ' shaded');
    assert.ok(!front.equals(draw({ yaw: 1 })), kind + ' rotate');
    assert.ok(front.equals(draw({})), kind + ' reset');
  }
});

test('part render buttons follow bound media, image availability and the current viewer figure', () => {
  const reader = articleMediaHarness();
  const refs = ['a', 'b', 'c'].map(id => ({ type: 'image', block_id: id, asset_id: id, alt: 'Image' }));
  const article = universalFixture({
    media: [{ ref_id: 'a', media_type: 'exploded_view' }, { ref_id: 'b', media_type: 'schematic' },
      { ref_id: 'c', media_type: 'exploded_view' }],
  }, refs, ['a', 'b'].map(id => ({ id, url: mediaURL(id) })));
  const figures = reader.render(article).querySelectorAll('figure');
  const offer = figure => mediaDescendants(figure, 'button').find(node => node.className === 'part-render-button');
  const first = figures[0], img = first.querySelector('img'), button = offer(first);
  assert.equal(button.hidden, true);
  assert.equal(button.getAttribute('aria-haspopup'), 'dialog');
  assert.equal(offer(figures[1]), undefined);
  assert.equal(offer(figures[2]), undefined);
  assert.equal(reader.context.partRenderButton(figures[1]), null);
  img.naturalWidth = 100;
  img.dispatch('load');
  assert.equal(button.hidden, false);
  assert.equal(button.textContent, 'Buy 3D render');
  const expanded = reader.context.partRenderButton(first);
  assert.notEqual(expanded, button);
  assert.equal(expanded.textContent, button.textContent);
  img.dispatch('figureunavailable');
  assert.equal(button.hidden, true);
});

function universalFixture(data, source = [{ type: 'paragraph', text: 'Ordered instructions' }], images = []) {
  const article = mediaArticle(source, images, { content_origin: 'canonical' });
  article.document.universal_article = {
    schema_version: '1.0', doc_type: 'procedure', title: 'Clean the seal', ...data,
  };
  return article;
}

test('universal procedures show specifications before numbered actions, optional alerts and a bound illustration once', () => {
  const article = universalFixture({
    summary: 'Clean the seat and reinstall the seal.',
    safety_and_alerts: [{ severity: 'warning', scope: 'installation', text: 'Allow the housing to cool.' }],
    specifications: { torque: [{ fastener: 'Seat nut', value: '30 N·m', notes: 'Use a new nut.' }] },
    tools_and_materials: { special_tools: [{ tool_id: 'T10', name: 'Socket' }], one_time_use_parts: ['Seal'] },
    prerequisites: ['Remove the cover.'],
    service_procedures: [{ phase: 'installation', heading: 'Fit the seal', steps: [
      { step: 2, action: 'Use T10 to tighten the nut to 30 N·m.', inline_specs: ['30 N·m'], tool_refs: ['T10'],
        caution: 'Keep the seal dry.', media_ref: 'plate' },
    ] }],
    media: [{ ref_id: 'plate', caption: 'Figure 2. Seal seat', callouts: [{ label: 'A', description: 'Nut' }] }],
    post_service_verification: ['Check for leaks.'],
  }, [{ type: 'image', block_id: 'plate', asset_id: 'seal' }], [{ id: 'seal', url: mediaURL('seal') }]);
  const original = structuredClone(article);
  const reader = articleMediaHarness(), content = reader.render(article);
  assert.equal(reader.nodes.get('article-title').textContent, 'Clean the seal');
  assert.equal(content.children[0].dataset.layout, 'summary');
  assert.equal(content.children[1].dataset.safety, '');
  const toggle = content.children[1].querySelector('button');
  assert.equal(toggle.textContent, 'Warning · installation');
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  toggle.dispatch('click');
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(content.children[1].querySelector('div').textContent, 'Allow the housing to cool.');
  toggle.dispatch('click');
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  const [torque] = mediaDescendants(content, 'table');
  assert.deepEqual(mediaDescendants(torque, 'th').map(node => node.textContent), ['Fastener', 'Torque', 'Notes']);
  const section = content.querySelector('section');
  assert.equal(section.dataset.serviceStep, '');
  assert.equal(section.children[0].textContent, '2.');
  assert.equal(section.querySelector('aside').textContent, 'CautionKeep the seal dry.');
  assert.equal(section.textContent.match(/30 N·m/g).length, 1);
  assert.equal(section.textContent.match(/T10/g).length, 1);
  assert.equal(section.nextSibling.tagName, 'figure');
  assert.deepEqual(mediaIDs(content), ['seal']);
  assert.equal(content.querySelector('figcaption').textContent, 'Figure 2. Seal seat');
  assert.ok(content.textContent.indexOf('Seat nut') < content.textContent.indexOf('Fit the seal'));
  assert.ok(content.textContent.endsWith('Check for leaks.'));
  assert.deepEqual(article, original);
});

test('universal diagnostic steps keep normal readings and failure paths with their test and pinout', () => {
  const article = universalFixture({
    doc_type: 'diagnostic', identifiers: { dtcs: ['U0100'], system_category: 'Electrical' },
    specifications: { electrical_and_testing: [{ parameter: 'Supply', expected_value: '12 V', conditions: 'Ignition on' }] },
    pinouts_and_circuits: [{ connector_name: 'X1', pins: [{ pin: '14', wire_color: 'VT/WH', circuit: 'Bus' }] }],
    diagnostic_workflows: [{ heading: 'Check supply', setup: 'Key on.', decision_notes: ['Repeat the test.'],
      steps: [{ step: 1, action: 'Measure voltage.', expected_normal: '12 V', if_abnormal: 'Check the fuse.' }] }],
  });
  const content = articleMediaHarness().render(article);
  assert.match(content.textContent, /U0100/);
  assert.match(content.textContent, /14VT\/WHBus/);
  assert.match(content.querySelector('section').textContent, /Measure voltage\.Expected12 VIf abnormalCheck the fuse\./);
  assert.ok(content.textContent.endsWith('Repeat the test.'));
});

test('universal bulletin applicability, specification sheets, theory and maintenance use only populated modules', () => {
  for (const [doc_type, data, expected] of [
    ['tsb', { applicability: { years: '2020 to 2022', vin_ranges: ['VIN001–VIN125'] },
      identifiers: { bulletin_number: 'B-12' }, tsb_context: { customer_concern: 'Noise', root_cause: 'Wear',
        affected_parts: [{ old_part_number: 'A-7', new_part_number: 'A-8' }] } }, /B-12.*2020 to 2022.*VIN001–VIN125.*Noise.*Wear.*A-7.*A-8/],
    ['theory', { system_theory: [{ topic: 'Motor', points: ['<relay> starts the motor.'] }] }, /Motor<relay> starts the motor\./],
    ['specification', { specifications: { mechanical_and_fluids: [{ parameter: 'Oil', value: '6.4 L' }] } }, /Oil6\.4 L/],
    ['maintenance', { post_service_verification: ['Reset the oil life indicator.'] }, /Reset the oil life indicator\./],
  ]) {
    const content = articleMediaHarness().render(universalFixture({ doc_type, ...data }));
    assert.match(content.textContent, expected, doc_type);
    assert.doesNotMatch(content.textContent, /undefined|null|Ordered instructions|Special tools|Before you start/);
    assert.equal(content.querySelector('relay'), null);
  }
});

test('universal instructions keep approved article links on their exact action or use the ordered document', () => {
  const link = { label: 'Seal service', target_article_id: '55555555-5555-4555-8555-555555555555' };
  const action = 'See Seal service first.';
  const article = universalFixture({ service_procedures: [{ heading: 'Disassemble', steps: [{ step: 1, action }] }] },
    [{ type: 'paragraph', text: action, article_links: [link] }]);
  const reader = articleMediaHarness({ openDemo: true, vehicle: { id: routeConfiguration, region: 'US' },
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }) });
  assert.equal(reader.content(article).querySelector('section').querySelector('a').dataset.articleTarget, link.target_article_id);
  article.document.universal_article.service_procedures[0].steps[0].action = 'Inspect the seal.';
  const fallback = reader.content(article);
  assert.equal(fallback.querySelector('section'), null);
  assert.equal(fallback.querySelector('a').dataset.articleTarget, link.target_article_id);
});

test('invalid universal data, unsupported placements and source previews use the ordered document', () => {
  const data = { prerequisites: ['Remove cap.'] };
  for (const change of [
    { schema_version: '2.0' }, { doc_type: 'other' }, { media: [{ ref_id: 'unknown' }] },
    { service_procedures: [{ steps: [{ step: 1, action: null }] }] }, { tools_and_materials: { standard_tools: 5 } },
  ]) assert.equal(articleMediaHarness().content(universalFixture({ ...data, ...change })).textContent, 'Ordered instructions');
  const preview = universalFixture(data);
  preview.content_origin = 'source';
  assert.equal(articleMediaHarness().content(preview).textContent, 'Ordered instructions');
  const richTable = universalFixture(data, [{ type: 'table', rows: [[{ colspan: 2, text: 'Two pins' }]] }]);
  assert.equal(articleMediaHarness().content(richTable).querySelector('td').colSpan, 2);
});

test('universal specifications keep the component title and accept plain paragraphs in table cells', () => {
  const value = { type: 'paragraph', text: '6.1 L' };
  const article = universalFixture({
    doc_type: 'specification', title: 'Specifications',
    specifications: { mechanical_and_fluids: [{ parameter: 'Coolant', value: '6.1 L' }] },
  }, [{ type: 'table', columns: ['Parameter', 'Value'], rows: [['Coolant', { blocks: [value] }]] }]);
  article.component = 'Cooling system';
  const reader = articleMediaHarness(), content = reader.render(article);
  assert.equal(reader.nodes.get('article-title').textContent, 'Cooling system · Specifications');
  assert.equal(content.querySelector('caption').textContent, 'Mechanical and fluid specifications');
  assert.equal(content.textContent.match(/6\.1 L/g).length, 1);
  value.article_links = [{ label: '6.1 L', target_article_id: '55555555-5555-4555-8555-555555555555' }];
  assert.equal(articlePresentation(article).documentBlocks[0].rows[0][1].blocks[0], value);
});

test('universal reader preserves unbound figure order and cleans private-use PDF markers', () => {
  const image = { type: 'image', asset_id: 'cover', block_id: 'a' };
  const article = universalFixture({ system_theory: [{ topic: 'Seal', points: ['\uf0b7 Inspect the lip.'] }],
    media: [{ ref_id: 'a' }] }, [image, { type: 'paragraph', text: 'Keep below the drawing.' }],
  [{ id: 'cover', url: mediaURL('cover') }]);
  const reader = articleMediaHarness();
  const ordered = reader.content(article);
  assert.deepEqual(mediaTags(ordered), ['figure', 'p']);
  assert.ok(ordered.textContent.endsWith('Keep below the drawing.'));
  article.document.blocks.reverse();
  const semantic = reader.content(article);
  assert.deepEqual(mediaTags(semantic), ['h3', 'p', 'figure']);
  assert.equal(semantic.querySelector('p').textContent, '• Inspect the lip.');
  assert.deepEqual(mediaIDs(semantic), ['cover']);
});

test('Workshop layout follows the visible blocks through filtering and procedure conversions', () => {
  const blocks = [
    { type: 'heading', text: 'Pump service' },
    { type: 'paragraph', text: 'Keep the connector dry during this repair.' },
    { type: 'paragraph', text: 'Installation procedure' },
    { type: 'paragraph', text: 'Work on a level surface.' },
    { type: 'table', rows: [['4.', 'Front Cover - Install']] },
    { type: 'table', rows: [[{ text: '', images: [{ asset_id: 'cover' }] }, '']] },
    { type: 'paragraph', text: 'Warning: Switch off the ignition.' },
    { type: 'heading', text: 'Inspection' },
    { type: 'step', number: 5, text: 'Check the clearance.' },
    { type: 'ordered_list', start: 6, items: ['Fit the cover.', { number: 9, text: 'Check the seal.' }] },
    { type: 'unordered_list', items: ['Seal', 'Cover'] },
    { type: 'callout', label: 'Caution', text: 'Keep the pump dry.' },
    { type: 'image', asset_id: 'cover', caption: 'Bolt locations' },
    { type: 'table', label: 'Fasteners', rows: [['Cover', '15 N·m']] },
    { type: 'link', text: 'Pump removal' },
    { type: 'paragraph', text: 'Unstyled text' },
  ];
  const roles = ['section', 'summary', 'reading', 'reading', 'grid', 'grid', 'reading', 'section', 'instruction',
    'sequence', 'checklist', 'notice', 'diagram', 'grid', 'reference', ''];
  const article = mediaArticle(blocks, [{ id: 'cover', url: mediaURL('cover') }], { content_origin: 'canonical' });
  const legacy = articleMediaHarness().render(article);
  article.document.workshop_layout = roles;
  const original = structuredClone(article);
  const reader = articleMediaHarness();
  const content = reader.render(article);
  assert.deepEqual(content.children.map(node => node.dataset.layout),
    ['summary', 'section', 'reading', 'sequence', 'notice', 'section', 'instruction', 'sequence',
      'checklist', 'notice', 'diagram', 'grid', 'reference', undefined]);
  assert.deepEqual(content.children.map(node => node.textContent), legacy.children.map(node => node.textContent));
  assert.equal(reader.nodes.get('reader-sections').hidden, false);
  assert.equal(content.children[3].getAttribute('start'), '4');
  assert.equal(content.children[4].dataset.safety, '');
  assert.equal(content.children[7].children[1].getAttribute('value'), '9');
  assert.equal(content.children[9].dataset.safety, '');
  assert.equal(content.children[11].getAttribute('aria-label'), 'Fasteners');
  assert.deepEqual(mediaIDs(content), ['cover', 'cover']);
  assert.deepEqual(article, original);
});

test('Workshop layout ignores incomplete, incompatible and unrecognized roles', () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Check the seal.' }, { type: 'heading', text: 'Refitting' }]);
  for (const roles of [undefined, ['reading'], ['notice', '<script>'], ['section', 'reading'], 'reading']) {
    article.document.workshop_layout = roles;
    const content = articleMediaHarness().render(article);
    assert.deepEqual(content.children.map(node => node.dataset.layout), [undefined, undefined]);
    assert.equal(content.textContent, 'Check the seal.Refitting');
  }
});

const longDescription = [
  'The controller compares the front sensor signal with the rear sensor signal while the vehicle is moving at a steady speed.',
  'Each reading includes the direction of rotation and the time elapsed since the last complete turn of the wheel.',
  'The gap shown in Fig. 2 is 0.25–0.50 mm at the reference mark on the hub and remains constant throughout the measurement.',
  'The connector marked No. A carries both sensor signals through separate terminals on the lower side of the mounting bracket.',
  'Before the next reading, the controller checks that both wheels have completed the same number of turns in the same direction.',
  'If the signals differ, the controller records the difference and stores a separate reading for each wheel for later comparison.',
].join('  ');

test('long Workshop prose renders in shorter paragraphs with its exact wording, figures and measurements', () => {
  for (const content_origin of ['source', 'canonical']) {
    const article = mediaArticle([
      { type: 'paragraph', text: longDescription, block_id: 'description', source_order: 1 },
      { type: 'image', asset_id: 'drawing', caption: 'Figure 2: Sensor gap' },
    ], [{ id: 'drawing', url: mediaURL('drawing') }], { content_origin });
    article.document.workshop_layout = ['reading', 'diagram'];
    const original = structuredClone(article);
    const h = articleMediaHarness();
    const content = h.render(article);
    assert.deepEqual(mediaTags(content), ['p', 'p', 'p', 'figure']);
    const paragraphs = mediaDescendants(content, 'p');
    assert.ok(paragraphs.every(p => p.dataset.layout === 'reading' && p.textContent.length < 350));
    assert.equal(paragraphs.map(p => p.textContent).join(''), longDescription);
    assert.match(paragraphs[1].textContent, /Fig\. 2 .*No\. A/);
    assert.deepEqual(mediaDescendants(content, 'span').filter(span => span.className === 'service-value')
      .map(span => span.textContent), ['0.25–0.50 mm']);
    assert.deepEqual(mediaIDs(content), ['drawing']);
    assert.deepEqual(article, original);
  }
});

test('paragraph breaks preserve authored links, notices, attached images and ambiguous technical text', () => {
  const h = articleMediaHarness({ openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }) });
  const article = (changes, role = 'reading') => {
    const value = mediaArticle([{ type: 'paragraph', text: longDescription, ...changes }],
      [{ id: 'drawing', url: mediaURL('drawing') }]);
    value.document.workshop_layout = [role];
    return value;
  };
  const label = 'front sensor signal';
  const linked = h.content(article({ article_links: [{ label, target_article_id: routeArticle }] }));
  assert.deepEqual(mediaTags(linked), ['p']);
  assert.equal(mediaDescendants(linked, 'a')[0].dataset.articleTarget, routeArticle);
  assert.equal(linked.textContent, longDescription);
  const warning = h.content(article({ text: 'Warning: ' + longDescription }));
  assert.deepEqual(mediaTags(warning), ['p']);
  assert.equal(warning.children[0].dataset.safety, '');
  assert.deepEqual(mediaTags(h.content(article({ images: [{ asset_id: 'drawing' }] }))), ['p', 'figure']);
  for (const value of [
    article({}, 'summary'), article({}, ''), article({ target_article_id: routeArticle }),
    article({ text: longDescription.replace('The gap', 'Important: The gap') }),
    article({ text: longDescription.replace('The gap', '\nThe gap') }),
    article({ text: 'Figure 2: ' + longDescription }), article({ items: ['Technical note'] }),
    article({ text: longDescription.replace('The gap', '(First test. The gap').replace('measurement.', 'measurement.)') }),
    article({ text: longDescription.replace('The gap', '“First test. The gap').replace('measurement.', 'measurement.”') }),
    article({ text: 'Measure approx. Adjust temp. Check assy. Repeat with spec. A. '.repeat(12) }),
    article({ text: 'Check ref. A and part No. B in Fig. 2 at 12.5 mm. '.repeat(14) }),
    article({ text: 'Inspect the sensor. Repeat the test. Compare the signals. Record the result.' }),
  ]) assert.deepEqual(mediaTags(h.content(value)), ['p']);
});

test('reader removes introductory duplicates without dropping technical content or illustrations', () => {
  const title = 'Cover inspection';
  const blocks = [
    { type: 'paragraph', text: 'This article describes the service information that follows.' },
    { type: 'heading', text: 'COVER INSPECTION' },
    { type: 'paragraph', text: 'Steps for removal' },
    { type: 'paragraph', text: 'Caution: Allow 15 minutes before opening.' },
    { type: 'table', rows: [['Check pin (2) (CLICK HERE).', '5 ± 0.5 mm']] },
    { type: 'heading', text: title, images: [{ asset_id: 'cover' }] },
  ];
  const article = mediaArticle(blocks, [{ id: 'cover', url: mediaURL('cover') }], { title });
  const original = JSON.stringify(article);
  const content = articleMediaHarness().render(article);
  assert.deepEqual(mediaTags(content), ['h3', 'p', 'div', 'h3', 'figure']);
  assert.equal(content.children[1].dataset.safety, '');
  assert.equal(content.children[1].textContent, blocks[3].text);
  assert.deepEqual(mediaDescendants(content, 'td').map(cell => cell.textContent), ['Check pin (2).', '5 ± 0.5 mm']);
  assert.equal(JSON.stringify(article), original);

  const summary = { type: 'paragraph', text: 'Replaces bulletin 14. Applies only to covers with two pins.' };
  const titled = { type: 'paragraph', text: title, images: [{ asset_id: 'cover' }] };
  const shown = articlePresentation({ title, document: { blocks: [summary, titled] } });
  assert.deepEqual(shown.documentBlocks, [summary, titled]);
});

test('procedure summaries, section labels and required actions are concise without changing scope or references', () => {
  const summary = { type: 'paragraph', block_id: 'full-prose:introduction:1',
    text: 'This document provides the procedure for removing the cover, including steps for lifting the cover.' };
  const link = { label: 'Cover fitting', target_article_id: routeArticle };
  const items = [
    'The cover (1) and bolts (2) must be removed.',
    { text: 'The new cap must be installed. See Cover fitting.', article_links: [link] },
    'The cap must not be installed.',
    'The cover should be fitted.',
    'The part that must be removed is shown below.',
    'The pin must be tightened to 10 N·m.',
    'Take off the wire cover.',
    'Bring the vehicle down.',
    { text: 'The cover must be removed.', article_links: [{ ...link, label: 'The cover' }] },
  ];
  const blocks = [summary, { type: 'paragraph', text: 'Procedure for removal' },
    { type: 'ordered_list', start: 3, items }, { type: 'heading', level: 3, text: 'Installation Procedure' }];
  const present = blocks => articlePresentation({ document: { blocks } }).documentBlocks;
  const shown = present(blocks);
  assert.deepEqual(shown.map(item => item.text), ['Removal', undefined, 'Installation']);
  assert.equal(shown[1].start, 3);
  assert.deepEqual(shown[1].items, ['Remove the cover (1) and bolts (2).',
    { text: 'Install the new cap. See Cover fitting.', article_links: [link] },
    ...items.slice(2, 5), 'Tighten the pin to 10 N·m.', 'Take off the wire cover.', 'Lower the vehicle.', items[8]]);
  assert.equal(items[0], 'The cover (1) and bolts (2) must be removed.');
  assert.deepEqual(present(blocks.slice(1)), blocks.slice(1));
  for (const suffix of [' for equipped vehicles.', ' at 40 °C.', ' only if needed.', '. Read the safety notice.']) {
    const lead = { ...summary, text: summary.text.slice(0, -1) + suffix };
    assert.deepEqual(present([lead, ...blocks.slice(1)])[0], lead);
  }
});

test('publishing canonical procedures preserves the rewritten steps in the reader', () => {
  const original = ['Lower the vehicle.', 'Remove the cover.', 'Inspect the pump.', 'Install the cap.'];
  const rewritten = ['Bring the vehicle down.', 'The cover must be removed.', 'The pump must be inspected.', 'The cap must be installed.'];
  const reference = { label: 'Lifting and Jacking Instructions', target_article_id: routeArticle };
  const linked = { text: 'Lift and secure the vehicle, then consult Lifting and Jacking Instructions.', article_links: [reference] };
  const intro = { type: 'paragraph', block_id: 'full-prose:introduction:1',
    text: 'This article covers the procedure for servicing the pump.' };
  for (const review_status of ['UNREVIEWED', 'APPROVED']) {
    const reader = articleMediaHarness({
      openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
    });
    const source = reader.render(mediaArticle([{ type: 'ordered_list', items: original }]));
    assert.deepEqual(mediaDescendants(source, 'li').map(node => node.textContent), original);
    const article = mediaArticle([
      intro, { type: 'ordered_list', items: rewritten },
      { type: 'step', number: 5, text: 'The pin must be tightened to 10 N·m. (CLICK HERE)' },
      { type: 'ordered_list', start: 6, items: [linked] },
    ], [], { content_origin: 'canonical', canonical_revision_id: routeOrder, view_revision: 'published', review_status });
    article.document.workshop_layout = ['summary', 'sequence', 'instruction', 'sequence'];
    const content = reader.render(article);
    assert.deepEqual(mediaTags(content), ['ol', 'section', 'ol']);
    const [list, step, related] = content.children;
    assert.deepEqual(list.children.map(node => node.textContent), rewritten);
    assert.equal(list.dataset.layout, 'sequence');
    assert.equal(step.querySelector('p').textContent, 'The pin must be tightened to 10 N·m.');
    assert.equal(related.textContent, linked.text);
    assert.equal(related.querySelector('a').dataset.articleTarget, routeArticle);
  }
});

function splitStepArticle() {
  const blocks = [
    { type: 'paragraph', text: 'Shaft assembly components.' },
    { type: 'step', number: 11, text: 'Fit the components in this order:' },
    { type: 'step', number: 11, text: '1.The fixture shaft spacer' },
    { type: 'paragraph', text: '11.2. The fixture shaft bearing' },
    { type: 'paragraph', text: '11.3. The fixture shaft wheel' },
    { type: 'paragraph', text: '11.4. The large washer and seal' },
    { type: 'step', number: 12, text: 'Inspect the fixture.' },
  ].map((block, index) => ({
    ...block, block_id: index ? 'fixture:block:' + index : 'full-prose:introduction:fixture',
    source_order: index + 1, evidence_ids: ['fixture'],
  }));
  const article = mediaArticle(blocks, [], { content_origin: 'canonical', canonical_revision_id: routeOrder,
    complete: true, content_status: 'content_complete' });
  article.document.workshop_layout = ['summary', 'instruction', 'instruction', 'reading', 'reading', 'reading', 'instruction'];
  return article;
}

test('the reader and print view display a split first substep with its numbered siblings', () => {
  for (const cue of ['in this order', 'in this sequence', 'as follows']) {
    const article = splitStepArticle();
    article.document.blocks[1].text = 'Fit the components ' + cue + ':';
    const original = structuredClone(article);
    const shown = articlePresentation(article).documentBlocks;
    const { number, ...first } = original.document.blocks[2];
    assert.equal(number, 11);
    assert.deepEqual(shown[2], { ...first, type: 'paragraph', text: '11.1. The fixture shaft spacer', [workshopRole]: 'reading' });
    const content = articleMediaHarness().render(article);
    assert.deepEqual(mediaTags(content), ['p', 'section', 'p', 'p', 'p', 'p', 'section']);
    assert.deepEqual(mediaDescendants(content, 'section').map(section => section.children[0].textContent), ['11.', '12.']);
    assert.deepEqual(content.children.slice(2, 6).map(node => node.textContent), [
      '11.1. The fixture shaft spacer', '11.2. The fixture shaft bearing',
      '11.3. The fixture shaft wheel', '11.4. The large washer and seal',
    ]);
    assert.equal(content.children[2].dataset.layout, 'reading');
    assert.deepEqual(article, original);
  }
});

test('authentic repeated steps, numbering gaps and attached content survive substep detection', () => {
  function unchanged(change) {
    const article = splitStepArticle();
    change(article.document.blocks, article);
    assert.deepEqual(structuredClone(articlePresentation(article).documentBlocks), article.document.blocks);
  }

  for (const parent of ['Fit the components in this order.', 'Install the following parts:', 'Inspect the fixture.'])
    unchanged(blocks => { blocks[1].text = parent; });
  for (const first of ['Inspect the shaft.', '1. The shaft spacer', '1.5 mm washer', '1.The shaft must be clean.'])
    unchanged(blocks => { blocks[2].text = first; });
  for (const number of ['11', 10, 11.5, 0])
    unchanged(blocks => { blocks[2].number = number; });
  unchanged(blocks => { blocks[2].source_order = 20; });
  unchanged(blocks => { blocks[3].text = '11.3. The fixture shaft bearing'; });
  unchanged(blocks => { blocks[4].text = '12.3. The fixture shaft wheel'; });
  unchanged(blocks => { blocks[4].type = 'heading'; });
  unchanged((blocks, article) => {
    delete blocks[2].number;
    blocks[2].type = 'paragraph';
    article.document.workshop_layout[2] = 'reading';
    blocks[2].text = '4.1. The fixture shaft spacer';
    blocks[3].text = '4.3. The fixture shaft bearing';
  });
  unchanged((blocks, article) => { article.content_origin = 'source'; });
  unchanged((blocks, article) => { delete article.document.workshop_layout; });
  unchanged((blocks, article) => { article.document.workshop_layout[2] = 'reading'; });
  for (const detail of [
    { action: 'Fit the spacer' }, { instructions: ['Inspect the spacer.'] }, { images: [{ asset_id: 'fixture' }] },
    { href: '/guide' }, { article_links: [{ label: 'fixture', target_article_id: routeArticle }] },
  ]) {
    for (const index of [1, 2, 3, 4]) unchanged(blocks => Object.assign(blocks[index], detail));
  }
});

test('procedure layout tables become numbered tasks with substeps and one figure per image placement', () => {
  const layout = (...rows) => ({ type: 'table', rows });
  const diagram = { asset_id: 'cover', status: 'available', alt: 'Clip positions' };
  const nested = { text: '', blocks: [
    layout(['', '1.', 'Release the two clips (A).'], [{ colspan: 2 }, 'NOTE: Keep both clips.']),
    layout(['', '2.', 'Set the cover aside.']),
  ] };
  const blocks = [
    layout(['NOTE: Work on a level surface.']),
    layout(['4.', 'Lower Cover - Remove (CLICK HERE)']),
    layout([{ text: '', images: [diagram, { ...diagram }] }, nested]),
    layout(['5.', 'All Removed Parts - Install']),
    layout([{ text: '', images: [diagram, { ...diagram, caption: 'Back' }] }, '']),
    layout(['Torque', '15 Nm']),
  ];
  const article = mediaArticle(blocks, [{ id: 'cover', url: mediaURL('cover') }]);
  const original = JSON.stringify(article);
  const content = articleMediaHarness().render(article);
  assert.deepEqual(mediaTags(content), ['p', 'ol', 'ol', 'div']);
  assert.deepEqual(mediaDescendants(content, 'ol').map(list => list.getAttribute('start')), ['4', '1', '2', '5']);
  assert.deepEqual(mediaIDs(content), ['cover', 'cover', 'cover']);
  assert.match(content.textContent, /Remove the lower cover\./);
  assert.match(content.textContent, /Keep both clips\./);
  assert.match(content.textContent, /Reinstall all removed parts\./);
  assert.doesNotMatch(content.textContent, /CLICK HERE/);
  assert.deepEqual(mediaDescendants(content, 'td').map(cell => cell.textContent), ['Torque', '15 Nm']);
  assert.equal(JSON.stringify(article), original);
});

test('inline notes and bullet tables stay with their step, including separate safety instructions', () => {
  const block = { type: 'ordered_list', items: [
    { text: 'Unclip the connector. NOTE:', blocks: [
      { type: 'table', rows: [['•', 'Support the wiring.'], ['•', 'Check the clip.']] },
    ] },
    'Reconnect the lead. NOTICE: Check polarity.',
  ] };
  const content = articleMediaHarness().render(mediaArticle([block]));
  const [step, reconnect] = content.children[0].children;
  assert.deepEqual(mediaTags(step), ['p', 'p', 'ul']);
  assert.equal(mediaDescendants(step, 'li').length, 2);
  assert.equal(reconnect.children[0].textContent, 'Reconnect the lead.');
  assert.equal(reconnect.children[1].textContent, 'NOTICE: Check polarity.');
  assert.equal(reconnect.children[1].dataset.safety, '');
});

test('service bullets present duplicate navigation labels once and keep warnings and values intact', () => {
  const path = 'Powertrain, Sensors/Switches > Component testing and information';
  const paragraph = text => ({ type: 'paragraph', text });
  const blocks = [
    paragraph('^ WARNING: Disconnect power.'), paragraph('^ Leave a 5 mm gap.'),
    paragraph('Check the following parts.'),
    paragraph('^ Pump relay See: ' + path + ' > Pump relay'),
    paragraph('^ Starter switch See: ' + path + ' > Starter switch'),
  ];
  const article = mediaArticle(blocks);
  article.document.workshop_layout = blocks.map(() => 'reading');
  const original = JSON.stringify(article);
  const content = articleMediaHarness().render(article);
  assert.deepEqual(mediaTags(content), ['ul', 'p', 'ul']);
  assert.equal(content.children[2].dataset.layout, 'checklist');
  assert.deepEqual(mediaDescendants(content, 'li').map(item => item.textContent),
    ['WARNING: Disconnect power.', 'Leave a 5 mm gap.', 'Pump relay', 'Starter switch']);
  assert.equal(mediaDescendants(content, 'p')[0].dataset.safety, '');
  assert.equal(mediaDescendants(content, 'span').some(part => part.textContent === '5 mm'), true);
  assert.equal(mediaDescendants(content, 'a').length, 0);
  assert.equal(JSON.stringify(article), original);
});

test('a marked tools heading groups contiguous J labels before the illustration', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const tools = ['J 12345 Fixture', 'J 23456-17 1st/2nd gear adapter', 'J 34567'];
  const blocks = [paragraph('^ Tools Required'), ...tools.map(text => paragraph('- ' + text)),
    { type: 'image', asset_id: 'fixture', caption: 'Figure 2: Fixture position' }, paragraph('- J 45678 Gauge')];
  for (const content_origin of ['source', 'canonical']) {
    const article = mediaArticle(blocks, [{ id: 'fixture', url: mediaURL('fixture') }], { content_origin });
    article.document.workshop_layout = ['reading', 'reading', 'reading', 'reading', 'diagram', 'reading'];
    const original = structuredClone(article);
    const content = articleMediaHarness().render(article);
    assert.deepEqual(mediaTags(content), ['h3', 'ul', 'figure', 'p']);
    assert.equal(content.children[0].textContent, 'Tools required');
    assert.equal(content.children[0].dataset.layout, 'section');
    assert.equal(content.children[1].dataset.layout, 'checklist');
    assert.deepEqual(mediaDescendants(content, 'li').map(item => item.textContent), tools);
    assert.deepEqual(mediaIDs(content), ['fixture']);
    assert.equal(mediaDescendants(content, 'figcaption')[0].textContent, blocks[4].caption);
    assert.equal(content.children[3].textContent, blocks[5].text);
    assert.deepEqual(article, original);
  }
});

test('a single marked conditional stays in place as canonical reading text', () => {
  const condition = 'If the gauge reads below 0.5 mm, replace the spacer.';
  const blocks = [{ type: 'step', number: 1, text: 'Measure the clearance.' },
    { type: 'paragraph', text: '^ ' + condition }, { type: 'paragraph', text: 'Warning: Keep hands clear.' }];
  const article = mediaArticle(blocks, [], { content_origin: 'canonical' });
  article.document.workshop_layout = ['instruction', 'reading', 'reading'];
  const original = structuredClone(article);
  const content = articleMediaHarness().render(article);
  assert.deepEqual(content.children.map(node => node.dataset.layout), ['instruction', 'reading', 'notice']);
  assert.deepEqual(content.children.slice(1).map(node => node.textContent), [condition, blocks[2].text]);
  assert.deepEqual(article, original);
});

test('tool lists and single conditionals require plain, complete, unambiguous text', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const heading = paragraph('^ Tools Required'), tool = paragraph('- J 12345 Socket');
  const second = paragraph('- J 23456-17 Wrench'), condition = paragraph('^ If the seal leaks, replace it.');
  const unchanged = (blocks, roles = blocks.map(() => 'reading'), origin = 'canonical') => {
    const article = mediaArticle(blocks, [], { content_origin: origin });
    article.document.workshop_layout = roles;
    assert.deepEqual(structuredClone(articlePresentation(article).documentBlocks), blocks);
  };
  unchanged([heading, tool]);
  unchanged([tool, second]);
  unchanged([heading, tool, paragraph('- J 123456 Gauge')]);
  unchanged([heading, tool, paragraph('- J 23456 Warning: Use a shield.')]);
  unchanged([heading, tool, second], ['reading', 'summary', 'reading']);
  unchanged([condition], ['summary']);
  unchanged([condition], []);
  unchanged([condition], ['reading'], 'source');
  for (const text of ['^ Inspect the seal.', '^ If the seal leaks.', '^ If the seal leaks, replace it',
    '^ If the seal leaks, replace it. Check again.', '^ If needed, Warning: Use a shield.']) unchanged([paragraph(text)]);
  for (const detail of [{ images: [{ asset_id: 'seal' }] }, { asset_id: 'seal' }, { caption: 'Figure 1' },
    { href: '/guide' }, { target_article_id: routeArticle }, { type: 'callout', label: 'Warning' },
    { article_links: [{ label: 'seal', target_article_id: routeArticle }] }]) {
    unchanged([{ ...heading, ...detail }, tool, second]);
    unchanged([heading, tool, { ...second, ...detail }]);
    unchanged([{ ...condition, ...detail }]);
  }
});

test('interleaved Inspect bullets form one checklist separate from the symptom references', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const checks = ['Inspect the pedal for damage.', 'Inspect the pivot for wear.',
    'Inspect the linkage for free movement.', 'Inspect the seal for leaks.'];
  const references = ['Clutch drag', 'Clutch judder', 'Clutch slip', 'Clutch noise',
    'Pedal travel', 'Pedal return', 'Pedal effort', 'Pedal vibration'];
  const blocks = [
    paragraph('Visual and physical checks'),
    paragraph('^ ' + checks[0]), paragraph(checks[1]), paragraph('^ ' + checks[2]), paragraph(checks[3]),
    { type: 'heading', text: 'Occasional symptoms' }, paragraph('Verify the reported condition.'),
    { type: 'heading', text: 'Symptoms' }, paragraph('Select the applicable symptom.'),
    ...references.map(text => paragraph('^ ' + text)),
  ];
  for (const variant of [{ source_body_preview: true, source_revision_id: null }, { content_origin: 'canonical' }]) {
    const article = mediaArticle(blocks, [], variant);
    article.document.workshop_layout = blocks.map(block => block.type === 'heading' ? 'section' : 'reading');
    const original = structuredClone(article);
    const content = articleMediaHarness().render(article);
    assert.deepEqual(mediaTags(content), ['p', 'ul', 'h3', 'p', 'h3', 'p', 'ul']);
    const lists = mediaDescendants(content, 'ul');
    assert.deepEqual(lists.map(list => list.dataset.layout), ['checklist', 'checklist']);
    assert.deepEqual(lists.map(list => mediaDescendants(list, 'li').map(item => item.textContent)), [checks, references]);
    assert.deepEqual(content.children.filter(node => !lists.includes(node)).map(node => node.textContent),
      ['Visual and physical checks', 'Occasional symptoms', 'Verify the reported condition.', 'Symptoms',
        'Select the applicable symptom.']);
    assert.deepEqual(article, original);
  }
});

test('incomplete inspection lists require repeated markers within a single run of plain instructions', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const first = paragraph('^ Inspect the seal.');
  const middle = paragraph('Inspect the pedal.');
  const last = paragraph('^ Inspect the linkage.');
  for (const boundary of [
    paragraph('Check the pedal.'), paragraph('Inspection of the pedal.'), paragraph('Warning: Disconnect power.'),
    paragraph('Inspect the pedal. Warning: Disconnect power.'),
    { ...middle, type: 'heading' }, { ...middle, type: 'callout', label: 'Caution' },
    { ...middle, href: '/guide' }, { ...middle, target_article_id: routeArticle },
    { ...middle, article_links: [{ label: 'pedal', target_article_id: routeArticle }] },
    { ...middle, images: [{ asset_id: 'pedal' }] }, { ...middle, asset_id: 'pedal' },
  ]) {
    const blocks = [first, boundary, last];
    assert.deepEqual(articlePresentation(mediaArticle(blocks)).documentBlocks, blocks);
  }
  for (const blocks of [[first, middle], [middle, first, middle],
    [paragraph('^ Check the seal.'), paragraph('Check the pedal.'), paragraph('^ Check the linkage.')]]) {
    assert.deepEqual(articlePresentation(mediaArticle(blocks)).documentBlocks, blocks);
  }
  const adjacent = articlePresentation(mediaArticle([first, last, middle])).documentBlocks;
  assert.deepEqual(adjacent[0].items, ['Inspect the seal.', 'Inspect the linkage.']);
  assert.equal(adjacent[1], middle);
  const joined = articlePresentation(mediaArticle([first, middle, last, paragraph('^ Pedal travel')])).documentBlocks;
  assert.deepEqual(joined.slice(0, 2), [first, middle]);
  assert.deepEqual(joined[2].items, ['Inspect the linkage.', 'Pedal travel']);
  const summary = mediaArticle([first, middle, last]);
  summary.document.workshop_layout = ['reading', 'summary', 'reading'];
  assert.deepEqual(articlePresentation(summary).documentBlocks.map(block => block.text),
    [first.text, middle.text, last.text]);
});

test('service lists preserve different paths, qualifiers, bound links, media, and standalone carets', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const first = '^ Switch See: Body, Sensors/Switches > Component testing > Switch';
  const second = '^ Relay See: Body, Sensors/Switches > Component testing > Relay';
  for (const other of [second + ' (except hybrid)', second.replace('Body', 'Cabin'),
    second.replace('> Relay', '> Harness'), second.replace('Component testing', 'Models after 2022')]) {
    const [list] = articlePresentation(mediaArticle([paragraph(first), paragraph(other)])).documentBlocks;
    assert.deepEqual(list.items, [first.slice(2), other.slice(2)]);
  }
  const scoped = [first, second].map(text => text.replace('Component testing', 'Only with alarm'));
  const [qualified] = articlePresentation(mediaArticle(scoped.map(paragraph))).documentBlocks;
  assert.deepEqual(qualified.items, scoped.map(text => text.slice(2)));
  const blocks = [
    paragraph(first),
    { ...paragraph(second), article_links: [{ label: 'Relay', target_article_id: 'a' }] },
    paragraph('^ 2'), { ...paragraph('^ Diagram'), images: [{ asset_id: 'wire' }] },
    paragraph('^ Disconnect'), paragraph('^4 mm'),
  ];
  assert.deepEqual(articlePresentation(mediaArticle(blocks)).documentBlocks, blocks);
});

test('bulletin search metadata stays out of the guide while technical text and references remain visible', () => {
  const header = { type: 'paragraph', text: 'Additional SI Keywords' };
  const terms = { type: 'paragraph', text: 'trim noise clicking intermittent dash buzz rattle passenger' };
  const note = { type: 'paragraph', text: 'Confirm the noise before removal.' };
  const end = { type: 'table', rows: [['Revision', '2']] };
  const show = blocks => articlePresentation(mediaArticle(blocks)).documentBlocks;
  assert.deepEqual(show([note, header, terms, end]), [note, end]);
  assert.deepEqual(show([note, header, terms]), [note]);
  assert.deepEqual(show([header, terms]), [header, terms]);
  for (const value of [note, { ...terms, text: 'Do not remove the insulation before checking for noise' },
    { ...terms, text: 'Check for 15 mm clearance between the panels' },
    { ...terms, images: [{ asset_id: 'wire' }] }, { ...terms, target_article_id: 'next' },
    { ...terms, article_links: [{ label: 'trim', target_article_id: 'next' }] }]) {
    const input = [note, header, value, end];
    assert.deepEqual(show(input), input);
  }
});

test('bulletin labels and publication marks are removed only from plain text, keeping restricted fitment tables', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const grid = { type: 'table', rows: [
    ['Brand:', 'Model:', 'Model Year:', 'VIN:', 'Engine:', 'Transmission:'],
    ['from', 'to', 'from', 'to'],
    ['All', 'All', { text: '2008 - 2012', colspan: 2 }, 'All', 'All', 'All', 'All'],
  ] };
  const age = { ...paragraph('Page 1 of 1'), images: [{ asset_id: 'page' }] };
  const blocks = [paragraph('Document ID: 710'), paragraph('Topic:'), paragraph('Hose inspection'),
    grid, paragraph('Condition/Concern'), paragraph('Inspect after overheating.'), paragraph('Page 1 of 1'), age];
  const show = () => articlePresentation({ document: { blocks } }).documentBlocks;
  const shown = show();
  assert.deepEqual(shown.map(block => block.text), ['Hose inspection', 'Model years 2008–2012.',
    'Symptoms', 'Inspect after overheating.', 'Page 1 of 1']);
  assert.equal(shown[2].type, 'heading');
  assert.equal(shown.at(-1), age);
  grid.rows[2][3] = 'A0001';
  assert.equal(show()[1], grid);
  assert.deepEqual(articlePresentation({ document: { blocks: [blocks[0]] } }).documentBlocks, [blocks[0]]);
});

test('reader hides standalone document numbers while preserving numbered instructions, links and media', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const marks = ['Document number: 7654321', 'Document number 7654321.', 'DOCUMENT NUMBER:7654321.'].map(paragraph);
  const meaningful = [
    paragraph('Refer to document number 7654321.'), paragraph('Document number 7654321. Check the seal.'),
    paragraph('Document number: 7654321-A'), paragraph('Page 2 of 3: Figure 9.'),
    { ...marks[0], article_links: [{ label: '7654321', target_article_id: routeArticle }] },
    { ...marks[0], href: '/guide' }, { ...marks[0], target_article_id: routeArticle },
    { ...marks[1], images: [{ asset_id: 'drawing' }] }, { ...marks[1], type: 'heading' },
  ];
  const input = mediaArticle([...marks, ...meaningful], [], { content_origin: 'canonical' });
  const original = structuredClone(input);
  assert.deepEqual(articlePresentation(input).documentBlocks, meaningful);
  assert.deepEqual(input, original);
  assert.deepEqual(articlePresentation(mediaArticle(marks)).documentBlocks, marks);
});

test('reader hides standalone document ID sentences only in plain paragraphs with other content', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const marks = [
    'The ID for this document is 1234567.', 'The identifier of this document is 1234567',
    'The document number is 1234567.', 'This document’s ID is 1234567.', 'Document ID is\u00a01234567.',
  ].map(paragraph);
  const meaningful = [
    paragraph('Refer to the service bulletin if the ID for this document is 1234567.'),
    paragraph('The ID for this document is 1234567. Inspect the seal.'),
    paragraph('The ID for this document is 1234567-A.'), paragraph('The ID for this document is 1234567 kPa.'),
    paragraph('The ID for this control module is 1234567.'), paragraph('Electronic ID is 1234567.'),
    paragraph('Warning: The ID for this document is 1234567.'),
    { ...marks[0], type: 'callout', label: 'Warning' }, { ...marks[0], type: 'heading' },
    { ...marks[0], href: '/guide' }, { ...marks[0], target_article_id: routeArticle },
    { ...marks[0], article_links: [{ label: '1234567', target_article_id: routeArticle }] },
    { ...marks[0], images: [{ asset_id: 'drawing' }] }, { ...marks[0], asset_id: 'drawing' },
    { ...marks[0], image_id: 'drawing' },
  ];
  for (const variant of [{}, { source_body_preview: true, source_revision_id: null }, { content_origin: 'canonical' }]) {
    const input = mediaArticle([...marks, ...meaningful], [], variant);
    const original = structuredClone(input);
    assert.deepEqual(articlePresentation(input).documentBlocks, meaningful);
    assert.deepEqual(input, original);
  }
  assert.deepEqual(articlePresentation(mediaArticle(marks)).documentBlocks, marks);
  const preview = { source_body_preview: true, body: marks[0].text + '\nInspect the seal.' };
  assert.deepEqual(articlePresentation(preview).blocks, [paragraph('Inspect the seal.')]);
});

test('document ID labels stay out of articles without hiding service references or summaries', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const labels = ['ID of this document: 1234567', 'Document identifier: 1234567', 'Identifier for document: 1234567.'];
  const keep = [
    ...['Record identifier', 'Record number', 'Reference number', 'Article identifier'].map(name => paragraph(name + ': 1234567')),
    paragraph('Document identifier: 1234567-A'), paragraph('Document identifier: 1234567. Inspect the lead.'),
    paragraph('Warning: ID of this document: 1234567'), { ...paragraph(labels[0]), caption: 'Figure 1' },
    { ...paragraph(labels[1]), images: [{ asset_id: 'lead' }] },
    { ...paragraph(labels[2]), article_links: [{ label: '1234567', target_article_id: routeArticle }] },
  ];
  const blocks = [paragraph(labels[0]), ...labels.map(paragraph), ...keep];
  const article = mediaArticle(blocks, [], { content_origin: 'canonical' });
  article.document.workshop_layout = blocks.map((_, index) => index ? 'reading' : 'summary');
  assert.deepEqual(structuredClone(articlePresentation(article).documentBlocks), [blocks[0], ...keep]);
  assert.deepEqual(articlePresentation(mediaArticle(labels.map(paragraph))).documentBlocks, labels.map(paragraph));
});

test('plain notes repair the joined sentence and reset typo without changing warnings or linked wording', () => {
  const text = 'Note: A delay can cause dissatisfaction.Not all parts need replacement, and a reset procedure in not necessary.';
  const note = { type: 'paragraph', text };
  const warning = { ...note, text: text.replace('Note:', 'Warning:') };
  const keep = [warning, { ...note, type: 'callout', label: 'Caution' }, { ...note, images: [{ asset_id: 'tool' }] },
    { ...note, article_links: [{ label: 'reset procedure', target_article_id: routeArticle }] },
    { ...note, text: 'Note: A reset procedure is necessary.' }, { ...note, text: 'Note: Check connector A.Notch 2.' }];
  const article = mediaArticle([note, ...keep], [], { content_origin: 'canonical' });
  const original = structuredClone(article);
  const [corrected, ...preserved] = articlePresentation(article).documentBlocks;
  assert.equal(corrected.text, 'Note: A delay can cause dissatisfaction. Not all parts need replacement, and a reset procedure is not necessary.');
  assert.deepEqual(preserved, keep);
  const content = articleMediaHarness().render(article);
  assert.equal(content.children[0].className, 'notice');
  assert.equal(content.children[0].textContent, corrected.text);
  assert.equal(content.children[1].dataset.safety, '');
  assert.equal(content.children[1].textContent, warning.text);
  assert.deepEqual(article, original);
});

test('PDF bullets render as readable text without breaking notices, figure captions or linked procedures', () => {
  const reader = articleMediaHarness({
    openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const target = '55555555-5555-4555-8555-555555555555';
  const paragraph = text => ({ type: 'paragraph', text });
  const ref = label => ({ label, target_article_id: target });
  const page = { asset_id: 'pump', status: 'available', alt: 'Figure from page 2' };
  const follow = '\uf0b7See seal replacement.';
  const article = mediaArticle([
    paragraph('Document number 7654321.'), paragraph('\uf0b7   Check the pump.'),
    paragraph(' \uf0b7\u00a0Warning: Allow the engine to cool.'),
    paragraph('The ID for this document is 1234567.'),
    { ...paragraph('\uf0b7 Figure 12A: Pump'), images: [page] },
    { ...paragraph('\uf0b7 Figure 14: Relay diagram'), article_links: [ref('Relay diagram')] },
    { ...paragraph(follow), article_links: [ref(follow)] },
    { ...paragraph('\uf0b7 See Pump service.'), article_links: [ref('Pump service')] },
  ], [{ id: 'pump', url: mediaURL('pump') }], {
    id: routeArticle, content_origin: 'canonical', availability: 'available', canonical_revision_id: routeOrder,
  });
  const original = structuredClone(article);
  const content = reader.render(article);
  assert.doesNotMatch(content.textContent, /Document number|ID for this document|\uf0b7/i);
  assert.match(content.textContent, /• Check the pump\./);
  assert.equal(content.children[1].className, 'notice');
  assert.deepEqual(mediaIDs(content), ['pump']);
  assert.equal(reader.context.linkedDiagram(article, '12A').url, reader.context.location.origin + mediaURL('pump'));
  assert.equal(reader.context.linkedDiagram(article, '14'), null);
  assert.deepEqual(mediaDescendants(content, 'a').map(link => link.textContent),
    ['Figure 14: Relay diagram', '• See seal replacement.', 'Pump service']);
  assert.deepEqual(article, original);
  const literal = [paragraph('Code A\uf0b7 at terminal 3.'), paragraph('\uf0b7'), paragraph('\uf0b8 Check the seal.')];
  assert.deepEqual(articlePresentation(mediaArticle(literal)).documentBlocks, literal);
});

test('PDF links follow their leading marker through whitespace and warning styling', () => {
  const reader = articleMediaHarness({
    openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const target = '55555555-5555-4555-8555-555555555555';
  const linked = (text, label) => ({ type: 'paragraph', text, article_links: [{ label, target_article_id: target }] });
  const article = mediaArticle([
    linked(' \uf0fc\u00a0Pump test', '\uf0fc\u00a0Pump test'),
    linked('\t\uf0b7See pump test. Keep dry.', '\uf0b7See pump test.'),
    linked('\uf0fc Warning: Disconnect the pump.', '\uf0fc Warning: Disconnect the pump.'),
    linked(' \uf0b7 Caution: Inspect the relay.', '\uf0b7 Caution: Inspect the relay.'),
    linked('\uf0fc Note: See the seal test.', 'seal test'),
  ], [], { id: routeArticle });
  const original = structuredClone(article);
  const content = reader.render(article);
  const links = mediaDescendants(content, 'a');
  assert.deepEqual(links.map(node => node.textContent), [
    '✓ Pump test', '• See pump test.', 'Disconnect the pump.', 'Inspect the relay.', 'seal test',
  ]);
  for (const link of links) {
    const url = new URL(link.href, reader.context.location.origin);
    assert.equal(url.searchParams.get('article'), target);
  }
  assert.equal(content.children[1].textContent, '• See pump test. Keep dry.');
  const warning = content.children[2];
  assert.equal(warning.dataset.safety, '');
  assert.equal(warning.children[0].tagName, 'strong');
  assert.equal(warning.textContent, 'Warning: Disconnect the pump.');
  assert.deepEqual(article, original);
});

test('PDF marker cleanup does not assign a repeated, mismatched or competing label to a new destination', () => {
  const reader = articleMediaHarness({
    openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const ref = (label, target = routeArticle) => ({ label, target_article_id: target });
  const repeated = '\uf0fc Check the pump.';
  const warning = '\uf0b7 Warning: Replace the seal.';
  const content = reader.render(mediaArticle([
    { type: 'paragraph', text: repeated + ' ' + repeated, article_links: [ref(repeated)] },
    { type: 'paragraph', text: '\uf0fc Check. ✓ Seal service.', article_links: [ref('\uf0fc Seal service.')] },
    { type: 'paragraph', text: warning, article_links: [ref(warning), ref(warning, routeOrder)] },
    { type: 'paragraph', text: warning, article_links: [ref(warning), ref('seal', routeOrder)] },
    { type: 'paragraph', text: '\uf0fc Danger:', article_links: [ref('\uf0fc Danger:')] },
  ]));
  assert.equal(mediaDescendants(content, 'a').length, 0);
});

test('PDF check marks keep their meaning in role lists, steps and linked text', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const linked = label => ({ ...paragraph(label), article_links: [{ label, target_article_id: routeArticle }] });
  const literal = [paragraph('Terminal 2\uf0fc'), paragraph('\uf0fc'), paragraph('\uf0fb Diagnosis')];
  const input = mediaArticle([
    paragraph(' \uf0fc\u00a0SERVICE ADVISOR'), paragraph('\uf0fcInspect the wiring.'),
    linked('\uf0fc See pin tests.'), paragraph('\uf0fc Caution: Let the unit cool.'), ...literal,
  ]);
  const original = structuredClone(input);
  assert.deepEqual(articlePresentation(input).documentBlocks, [
    paragraph('✓ SERVICE ADVISOR'), paragraph('✓ Inspect the wiring.'),
    linked('✓ See pin tests.'), paragraph('Caution: Let the unit cool.'), ...literal,
  ]);
  assert.deepEqual(input, original);
});

test('printed bulletin pages keep one numbered title, the final copyright and all service content', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const copyright = 'Copyright ©2025 Example of North America, Inc.';
  for (const prefix of ['about:blank ', '']) {
    const stamp = prefix ? '12/12/25, 9:48 AM' : '1/2/25, 9:48 PM';
    const header = stamp + ' 01 02 03_EXAMPLE REPAIR CHECK';
    const pages = prefix ? 3 : 4;
    const content = [paragraph('12/12/25'), paragraph('1/2'), paragraph('Check the connector.')];
    const blocks = [];
    for (let page = 1; page <= pages; page++) {
      blocks.push({ ...paragraph(header), block_id: 'header' + page }, paragraph(prefix + page + '/' + pages));
      if (page === 1) blocks.push(...content);
      if (!prefix && page > 1) blocks.push(paragraph('Service step ' + page + '.'));
      blocks.push({ ...paragraph(copyright), block_id: 'footer' + page });
    }
    const original = structuredClone(blocks);
    const article = mediaArticle(blocks);
    const shown = articlePresentation(article).documentBlocks;
    const instructions = prefix ? content : [...content, ...[2, 3, 4].map(page => paragraph('Service step ' + page + '.'))];
    assert.deepEqual(shown, [
      { ...blocks[0], text: '01 02 03 · EXAMPLE REPAIR CHECK' }, ...instructions, blocks.at(-1),
    ]);
    const rendered = articleMediaHarness().render({ ...article, title: 'EXAMPLE REPAIR CHECK' });
    assert.deepEqual(rendered.children.map(node => node.textContent),
      ['Bulletin 01 02 03', ...instructions.map(item => item.text), copyright]);
    assert.deepEqual(blocks, original);
  }
});

test('printed and newly imported bulletins show the SIB number and article title once', () => {
  const title = 'EXAMPLE REPAIR CHECK';
  const paragraph = text => ({ type: 'paragraph', text });
  const header = paragraph('1/2/25, 9:48 AM 01 02 03_' + title);
  const code = { type: 'heading', text: 'SIB 01 02 03' };
  const heading = { type: 'heading', text: title };
  const service = [paragraph('1/2/25'), { type: 'step', text: 'Inspect the pump.' }];
  const footer = paragraph('Copyright ©2025 Example of North America, Inc.');
  const printed = (toolbar, name = heading) => [
    header, paragraph('1/2'), toolbar, code, name, ...service, footer, header, paragraph('2/2'), footer,
  ];
  const icons = paragraph('arrow_back print share star_border');
  for (const blocks of [printed(icons), printed(paragraph('arrow_backprintsharestar_border')),
    [code, heading, ...service, footer]]) {
    const reader = articleMediaHarness();
    const content = reader.render(mediaArticle(blocks, [], { title }));
    assert.equal(reader.nodes.get('article-title').textContent, title);
    assert.deepEqual(content.children.map(node => node.textContent),
      [code.text, service[0].text, service[1].text, footer.text]);
  }
  const show = blocks => articlePresentation(mediaArticle(blocks, [], { title })).documentBlocks;
  const linked = { ...heading, article_links: [{ label: title, target_article_id: routeArticle }] };
  assert.deepEqual(show(printed(icons, linked)), [code, linked, ...service, footer]);
  const attached = { ...icons, images: [{ asset_id: 'diagram' }] };
  assert.ok(show(printed(attached)).includes(attached));
  assert.deepEqual(show([code, heading, ...service, icons]), [code, ...service, icons]);
});

test('printed bulletin cleanup requires a complete sequence of identical plain page headers', () => {
  const paragraph = text => ({ type: 'paragraph', text });
  const header = paragraph('1/2/25, 9:48 AM 01 02 03_EXAMPLE REPAIR CHECK');
  const first = paragraph('1/2'), second = paragraph('2/2');
  const date = paragraph('1/2/25, 9:48 AM Service interval starts here.');
  const step = paragraph('Check all hoses.');
  const show = blocks => articlePresentation(mediaArticle(blocks)).documentBlocks;
  for (const blocks of [
    [header, first, step], [header, first, step, header, first], [date, first, step, date, second],
    [header, first, step, header, paragraph('about:blank 2/2')],
    [header, first, step, { ...header, target_article_id: routeArticle }, second],
    [header, first, step, header, { ...second, images: [{ asset_id: 'drawing' }] }],
    [header, { ...first, href: 'service' }, step, header, second],
    [header, first, step, { ...header, article_links: [{ label: 'CHECK', target_article_id: routeArticle }] }, second],
  ]) assert.deepEqual(show(blocks), blocks);
  const copyright = paragraph('Copyright ©2025 Example of North America, LLC.');
  const attached = { ...copyright, images: [{ asset_id: 'drawing' }] };
  assert.deepEqual(show([header, first, step, attached, header, second, copyright]),
    [paragraph('01 02 03 · EXAMPLE REPAIR CHECK'), step, attached, copyright]);
});

test('reader keeps exact tool sizes and ranges together without changing instructions or referral links', () => {
  const linked = 'Use a 10 mm socket. See Seal removal. Tighten to 27 N⋅m (20 lb ft).';
  const text = 'Check 5 ± 0.5 mm at −12 °C. Wait 15 seconds.';
  const remaining = 'Inspect (2) and (3). Measure 3/8-inch and 4–7 mm. Check P0300 and 2 in the diagram.';
  const article = mediaArticle([
    { type: 'ordered_list', items: [
      { text: linked, article_links: [{ label: 'Seal removal', target_article_id: routeArticle }] },
      'Warning: Keep clear.',
    ] },
    { type: 'step', number: 3, instructions: ['Caution: ' + text] },
    { type: 'paragraph', text: remaining },
  ]);
  const content = articleMediaHarness({
    openDemo: true, scope: () => scope, validScope, vehicle: { id: routeConfiguration, region: 'US' },
  }).render(article);
  const [first, second] = mediaDescendants(content, 'li');
  assert.equal(first.textContent, linked);
  assert.equal(second.textContent, 'Warning: Keep clear.');
  assert.equal(second.children[0].dataset.safety, '');
  assert.equal(mediaDescendants(content, 'section')[0].children[1].dataset.safety, '');
  assert.equal(content.children.at(-1).textContent, remaining);
  assert.deepEqual(mediaDescendants(first, 'a').map(link => link.textContent), ['Seal removal']);
  const measurements = mediaDescendants(content, 'span').filter(span => span.className === 'service-value');
  assert.deepEqual(measurements.map(span => span.textContent),
    ['10 mm', '27 N⋅m', '20 lb ft', '5 ± 0.5 mm', '−12 °C', '15 seconds', '3/8-inch', '4–7 mm']);
});

test('service schedules keep intervals, qualifiers, warranty and linked procedures while removing catalog IDs', () => {
  const title = '60000 Miles';
  const blocks = [
    { type: 'paragraph', text: 'At 60000 miles inspect (81) belt (42) and check bolt (3).' },
    { type: 'heading', text: title, level: 1 },
    { type: 'heading', text: 'Inspect (81)', level: 2 },
    { type: 'heading', text: 'Belt (42)', level: 3 },
    { type: 'callout', label: 'Notes', text: 'Check' },
    { type: 'link', text: 'tension' },
    { type: 'callout', label: 'Notes', text: ', inspect' },
    { type: 'link', text: 'fasteners' },
    { type: 'callout', label: 'Notes', text: 'every 12 months.' },
    { type: 'callout', label: 'Qualifier', text: 'With A/C only' },
    { type: 'callout', label: 'Warranty', text: 'E' },
    { type: 'link', target_article_id: routeArticle, text: 'Belt removal' },
  ];
  const article = mediaArticle(blocks, [], { title, service_schedule: 'Severe Service' });
  const before = JSON.stringify(article);
  const shown = articlePresentation(article).documentBlocks;
  assert.deepEqual(shown.map(block => block.text), [
    'At 60,000 miles inspect belt and check bolt (3).', 'Inspect', 'Belt',
    'Check tension, inspect fasteners every 12 months.', 'With A/C only', 'E', 'Belt removal',
  ]);
  assert.equal(shown.at(-1).target_article_id, routeArticle);
  assert.equal(JSON.stringify(article), before);
  const ordinary = articlePresentation({ ...article, service_schedule: undefined });
  assert.equal(ordinary.documentBlocks[2].text, 'Belt (42)');
});

test('service schedules expand only the warranty codes defined by the accompanying legend', () => {
  const warranty = text => ({ type: 'callout', label: 'Warranty', text });
  const footnote = text => ({ type: 'callout', label: 'Footnote', text });
  const service = '(S) = Service Warranty Requirement';
  const emissions = '(E) = Emission WarrantyRequirement';
  const combined = '(B) Both Service and Emissions Warranty Requirements.';
  const legend = footnote(service + '<br/>' + emissions + '\n' + combined);
  const schedule = blocks => mediaArticle(blocks, [], { service_schedule: 'Normal Service' });
  const show = blocks => articlePresentation(schedule(blocks)).documentBlocks.map(block => block.text);
  assert.deepEqual(show([{ type: 'paragraph', text: 'At 11250 miles or 18000 kilometers, check every 3,750 miles.' }]),
    ['At 11,250 miles or 18,000 kilometers, check every 3,750 miles.']);
  const blocks = [warranty('S'), warranty('E'), warranty('B'), legend];
  const before = JSON.stringify(blocks);
  assert.deepEqual(show(blocks), ['Service warranty requirement', 'Emissions warranty requirement',
    'Service and emissions warranty requirement']);
  assert.equal(JSON.stringify(blocks), before);
  assert.deepEqual(show([warranty('E'), footnote(service)]), ['E', service]);
  const conflict = footnote(service + '<br>(S) = Emissions warranty requirement');
  assert.deepEqual(show([warranty('S'), conflict]), ['S', conflict.text]);
  const additional = footnote(emissions + '<br>Keep all service records.');
  assert.deepEqual(show([warranty('E'), additional]), ['Emissions warranty requirement', additional.text]);
  assert.deepEqual(show([{ ...warranty('E'), images: [{ asset_id: 'detail' }] }, legend]), ['E', legend.text]);
  assert.deepEqual(show([legend]), [legend.text]);
  const rendered = articleMediaHarness().render(schedule([
    { type: 'heading', level: 2, text: 'Inspect (12)' },
    { type: 'heading', level: 3, text: 'Belt (34)' },
    { type: 'callout', label: 'Notes', text: 'Check the belt.' },
    { type: 'callout', label: 'Qualifier', text: 'With A/C only' },
    warranty('S'), legend,
  ]));
  assert.deepEqual(mediaDescendants(rendered, 'aside').map(row => row.textContent),
    ['Check the belt.', 'Condition With A/C only', 'Service warranty requirement']);
  const ordinary = articleMediaHarness().render(mediaArticle([{ type: 'callout', label: 'Notes', text: 'Keep dry.' }]));
  assert.equal(ordinary.textContent, 'Notes Keep dry.');
});

test('single-step lists continue past diagrams and respect a new section or explicit start', () => {
  const step = { type: 'ordered_list', items: ['Check clearance.'] };
  const content = articleMediaHarness().render(mediaArticle([
    step, step, { type: 'image', asset_id: 'detail' }, step,
    { type: 'heading', text: 'Installation' }, step, { ...step, start: 7 },
  ], [{ id: 'detail', url: mediaURL('detail') }]));
  assert.deepEqual(mediaDescendants(content, 'ol').map(list => list.getAttribute('start') ?? '1'),
    ['1', '2', '3', '1', '7']);
});

test('the reader shows the procedure and service schedule without citations or processing details', () => {
  for (const content_origin of ['source', 'canonical']) {
    const h = articleMediaHarness();
    const content = h.render(mediaArticle([
      { type: 'paragraph', text: 'Check the seal.', evidence_ids: ['page-1'], source_locator: 'body[3]' },
      { type: 'table', columns: ['Part', 'Torque'], rows: [['Cover bolt', '12 Nm']] },
    ], [], {
      content_origin, service_schedule: 'Severe Service', review_status: 'UNREVIEWED',
      processing: { job_id: 'private-job', state: 'rewriting' },
      source_review: { available: true, url: mediaSourceURL, content_sha256: 'a'.repeat(64) },
      original_source_review: { available: true, url: mediaSourceURL.replace('11111111-', '22222222-'), content_sha256: 'b'.repeat(64) },
    }));
    assert.equal(h.nodes.get('article-title').textContent, 'Pump service');
    assert.equal(h.nodes.get('article-kind').textContent, 'Severe Service');
    assert.equal(content.children[0].textContent, 'Check the seal.');
    assert.deepEqual(mediaDescendants(content, 'td').map(cell => cell.textContent), ['Cover bolt', '12 Nm']);
    assert.deepEqual(mediaDescendants(h.context.document.body, 'a'), []);
    assert.doesNotMatch(h.context.document.body.textContent, /source|original|review|rewrite|private-job|SHA-256|a{64}|b{64}|page-1|body\[3\]/i);
  }
});

test('authored article links use the protected reader even when the target is off the index page', () => {
  const target = '11111111-1111-4111-8111-111111111111';
  const parent = routeArticle;
  const selected = { id: routeConfiguration, region: 'US' };
  const calls = [];
  const route = new URL(`https://cars.example/workshop?configuration=${selected.id}&region=US&article=${parent}`);
  let traversals = 0;
  const h = articleMediaHarness({
    session: { state: { authenticated: true, mode: 'firebase', csrf: 'fixture' } },
    vehicle: selected,
    location: route, names: [],
    history: {
      state: null,
      pushState(state, _, path) {
        this.state = state;
        h.context.location = new URL(path, route);
      },
      back() { traversals++; },
    },
    scope: () => ({ configuration_id: h.context.vehicle.id, region: h.context.vehicle.region }),
    operation(work) { return work(h.navigation.next()); },
    loadArticle(id, generation, { referenceTitle }) { calls.push([id, generation.current(), referenceTitle]); },
  });
  h.nodes.set('search', { value: '' });
  runInNewContext([
    appSection('function updateURL(', 'function rememberOrderRoute('),
    appSection('function openArticle(', 'function recentMediaURLs('),
    appSection('function canReturnToRelatedArticle(', 'async function loadArticleView('),
    appSection('$("back-related").addEventListener', 'async function printArticle('),
  ].join('\n'), h.context);
  h.context.currentArticle = { id: parent };
  h.context.articles = [{ id: parent }];
  const source = h.content(mediaArticle([
    { type: 'link', text: 'Supplier reference', href: 'https://provider.invalid/private' },
    { type: 'link', text: 'Pump cover', target_article_id: target },
    { type: 'table', rows: [[{ blocks: [
      { type: 'link', text: 'Nested reference', target_article_id: target, href: 'javascript:alert(1)' },
      { type: 'link', text: 'Malformed', target_article_id: '../other' },
    ] }]] },
  ]));
  const links = mediaDescendants(source, 'a');
  assert.deepEqual(links.map(link => link.textContent), ['Pump cover', 'Nested reference']);
  for (const link of links) {
    const url = new URL(link.href, h.context.location.origin);
    assert.equal(url.pathname, '/workshop');
    assert.deepEqual([...url.searchParams], [
      ['configuration', selected.id], ['region', selected.region], ['article', target],
    ]);
  }
  assert.match(source.textContent, /Supplier reference/);
  assert.match(source.textContent, /Malformed/);

  let prevented = 0;
  const click = { button: 0, preventDefault() { prevented++; } };
  links[1].dispatch('click', { ...click, ctrlKey: true });
  assert.equal(prevented, 0);
  assert.deepEqual(calls, []);
  links[1].dispatch('click', click);
  assert.deepEqual(calls, [[target, true, 'Nested reference']]);
  assert.equal(h.context.location.searchParams.get('article'), target);
  assert.equal(h.context.history.state.workshopRelatedFrom, parent);
  assert.equal(h.context.articleIndexOrigin, null);
  assert.equal(h.g.current(), false);
  links[0].dispatch('click', click);
  assert.deepEqual(calls, [[target, true, 'Nested reference']], 'stale DOM cannot open another reader');
  const back = h.nodes.get('back-related');
  assert.equal(h.context.canReturnToRelatedArticle(target), true);
  h.context.vehicle.region = 'CA';
  back.dispatch('click');
  h.context.vehicle.region = 'US';
  h.context.session.state.authenticated = false;
  back.dispatch('click');
  assert.equal(traversals, 0);
  h.context.session.state.authenticated = true;
  back.dispatch('click');
  back.dispatch('click');
  assert.equal(traversals, 1);
});

test('returning to a repeated article reference restores only its matching, authorized rendered occurrence', () => {
  const target = '11111111-1111-4111-8111-111111111111';
  const source = mediaArticle([
    { type: 'link', text: 'Cover removal', target_article_id: target },
    { type: 'paragraph', text: 'See Cover removal.', article_links: [{ label: 'Cover removal', target_article_id: target }] },
  ], [], { id: routeArticle, view_revision: 'v1' });
  const location = new URL('https://cars.example/workshop?configuration=' + routeConfiguration + '&region=US&article=' + routeArticle);
  const h = articleMediaHarness({
    location, vehicle: { id: routeConfiguration, region: 'US' },
    session: { state: { authenticated: true, csrf: 'fixture-current' } },
    scope: () => ({ configuration_id: h.context.vehicle.id, region: h.context.vehicle.region }),
    crypto: { randomUUID: () => 'entry-key' },
    history: { state: { workshopArticleReadable: true }, replaceState(state) { this.state = state; } },
    openArticle(id) { assert.equal(id, target); },
  });
  const clicked = mediaDescendants(h.render(source), 'a')[1];
  clicked.getBoundingClientRect = () => ({ top: 310 });
  clicked.dispatch('click', { button: 0, preventDefault() {} });
  assert.deepEqual({ ...h.context.history.state }, { workshopArticleReadable: true, workshopPosition: 'entry-key' });
  h.context.resetReaderContent();
  const [first, restored] = mediaDescendants(h.render(source), 'a');
  assert.notEqual(restored, clicked);
  restored.getBoundingClientRect = () => ({ top: 1200, height: 22 });
  const scrolls = [];
  h.context.window.innerHeight = 800;
  h.context.window.scrollBy = options => scrolls.push(options.top);
  assert.equal(h.context.restoreArticleReference(routeArticle), true);
  assert.equal(restored.focusCalls, 1);
  assert.equal(first.focusCalls, undefined);
  assert.deepEqual(scrolls, [890]);

  for (const [object, key, replacement] of [
    [h.context, 'renderedRevision', 'v2'], [h.context.vehicle, 'region', 'CA'],
    [h.context.session.state, 'csrf', 'another-session'], [h.context.session.state, 'authenticated', false],
    [restored.dataset, 'articleTarget', routeArticle], [location, 'search', '?region=US'],
  ]) {
    const previous = object[key];
    object[key] = replacement;
    assert.equal(h.context.restoreArticleReference(routeArticle), false, key);
    object[key] = previous;
  }
  assert.equal(restored.focusCalls, 1);
  assert.deepEqual(scrolls, [890]);
});

test('Back follows a unique article link through publication of the same source until the reader takes over', () => {
  const reference = { type: 'link', text: 'Figure 8: Pump', target_article_id: '55555555-5555-4555-8555-555555555555' };
  const other = { ...reference, text: 'Figure 9: Pump' };
  for (const change of ['early', 'late', 'duplicate source', 'duplicate published', 'different figure',
    'different source', 'missing source', 'other draft', 'wheel', 'touchmove', 'blur', 'focus', 'session']) {
    const h = articleMediaHarness({
      vehicle: { id: routeConfiguration, region: 'US' },
      session: { state: { authenticated: true, csrf: 'current', mode: 'firebase' } },
      location: new URL('https://cars.example/workshop?configuration=' + routeConfiguration + '&region=US&article=' + routeArticle),
      scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
      crypto: { randomUUID: () => 'entry-key' },
      history: { replaceState(state) { this.state = state; } },
    });
    let top = 310;
    h.context.document.createElement = tag => {
      const node = new ArticleMediaNode(tag);
      if (tag === 'a') {
        node.getBoundingClientRect = () => ({ top, height: 22 });
        node.focus = () => { h.context.document.activeElement = node; };
      }
      return node;
    };
    h.context.window.innerHeight = 800;
    h.context.window.scrollBy = delta => { top -= delta.top; };
    const source = mediaArticle(change === 'duplicate source' ? [reference, reference] : [reference],
      [], { id: routeArticle });
    if (change === 'missing source') source.source_revision_id = null;
    const published = mediaArticle([other, { ...reference, text: 'Figure 8: Water pump' }], [],
      { id: routeArticle, content_origin: 'canonical', view_revision: 'published' });
    if (change === 'duplicate published') published.document.blocks.push(reference);
    if (change === 'different figure') published.document.blocks.pop();
    if (change === 'different source') published.source_revision_id = routeOrder;
    if (change === 'other draft') published.content_origin = 'source';
    const clicked = h.render(source).querySelector('a');
    h.context.rememberArticlePosition(routeArticle, clicked);
    h.context.resetReaderContent();
    const late = ['late', 'wheel', 'touchmove', 'blur', 'focus', 'session'].includes(change);
    if (late) {
      const returned = h.render(source).querySelector('a');
      assert.equal(h.context.restoreArticleReference(routeArticle, h.g), true);
      assert.equal(h.context.document.activeElement, returned);
      if (change === 'wheel' || change === 'touchmove') h.context.window.dispatchEvent(new Event(change));
      if (change === 'blur') returned.dispatch('blur');
      if (change === 'focus') h.context.document.activeElement = h.nodes.get('print');
      if (change === 'session') h.context.session.state.csrf = 'another';
    }
    top = 1600;
    const links = mediaDescendants(h.render(published), 'a');
    const restored = change === 'early' || change === 'late';
    if (!late)
      assert.equal(h.context.restoreArticleReference(routeArticle, h.g), restored, change);
    assert.equal(top, restored ? 310 : 1600, change);
    if (restored) assert.equal(h.context.document.activeElement, links[1], change);
    else assert.equal(links.includes(h.context.document.activeElement), false, change);
  }
});

test('returning from a diagram restores nested table scroll and recenters a clipped link after resize', () => {
  const h = articleMediaHarness({
    openDemo: true, vehicle: { id: routeConfiguration, region: 'US' },
    location: new URL('https://cars.example/workshop?demo=1&article=' + routeArticle),
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
    crypto: { randomUUID: () => 'table-key' },
    history: { replaceState(state) { this.state = state; } },
  });
  const link = { type: 'link', text: 'Figure 8: Pump', target_article_id: '55555555-5555-4555-8555-555555555555' };
  const table = block => ({ type: 'table', rows: [[{ blocks: [block] }]] });
  const source = mediaArticle([table(table(link))], [], { id: routeArticle });
  const original = h.render(source);
  const [outer, inner] = mediaDescendants(original, 'table').map(table => table.parentNode);
  outer.scrollLeft = 210;
  inner.scrollLeft = 480;
  const [clicked] = mediaDescendants(original, 'a');
  clicked.getBoundingClientRect = () => ({ top: 72 });
  h.context.rememberArticlePosition(routeArticle, clicked);
  h.context.resetReaderContent();
  const content = h.render(source);
  const [restored] = mediaDescendants(content, 'a');
  const [wide, nested] = mediaDescendants(content, 'table').map(table => table.parentNode);
  wide.getBoundingClientRect = () => ({ left: 10, right: 350 });
  nested.getBoundingClientRect = () => ({ left: 20, right: 340 });
  restored.getBoundingClientRect = () => ({ left: 515 - nested.scrollLeft, right: 590 - nested.scrollLeft, top: 900, height: 30 });
  h.context.window.innerHeight = 800;
  const nav = new ArticleMediaNode('nav');
  h.nodes.get('reader').querySelector = selector => selector === '.reader-nav' ? nav : null;
  nav.getBoundingClientRect = () => ({ height: 61 });
  h.context.window.scrollBy = options => assert.equal(options.top, 828);
  assert.equal(h.context.restoreArticleReference(routeArticle), true);
  assert.deepEqual([wide.scrollLeft, nested.scrollLeft], [210, 480]);

  restored.getBoundingClientRect = () => ({ left: 765 - nested.scrollLeft, right: 875 - nested.scrollLeft, top: 900, height: 30 });
  assert.equal(h.context.restoreArticleReference(routeArticle), true);
  assert.deepEqual([wide.scrollLeft, nested.scrollLeft], [210, 640]);
  assert.equal(restored.focusCalls, 2);

  // Rotation stacks Previous article on a second row. Zoom can also put
  // the saved line outside the visible part of the layout viewport.
  h.context.window.scrollBy = () => assert.fail('the saved offset would hide the link');
  for (const [height, viewport] of [[105, null], [61, { offsetTop: 90, height: 400 }], [61, { offsetTop: 0, height: 96 }]]) {
    nav.getBoundingClientRect = () => ({ height });
    h.context.window.visualViewport = viewport;
    restored.lastScroll = null;
    assert.equal(h.context.restoreArticleReference(routeArticle), true);
    assert.equal(restored.lastScroll?.block, 'center');
    assert.deepEqual([wide.scrollLeft, nested.scrollLeft], [210, 640]);
  }
});

test('returning to an article link holds its place while earlier drawings load until the user scrolls', () => {
  let resized, disconnected = false;
  const h = articleMediaHarness({
    openDemo: true, vehicle: { id: routeConfiguration, region: 'US' },
    location: new URL('https://cars.example/workshop?demo=1&article=' + routeArticle),
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
    crypto: { randomUUID: () => 'entry-key' },
    history: { replaceState(state) { this.state = state; } },
    ResizeObserver: class {
      constructor(callback) { resized = callback; }
      observe(target) { assert.equal(target, h.nodes.get('article-content')); }
      disconnect() { disconnected = true; }
    },
  });
  const source = mediaArticle([
    { type: 'image', asset_id: 'wiring' },
    { type: 'link', text: 'Figure 8: Pump', target_article_id: '55555555-5555-4555-8555-555555555555' },
  ], [{ id: 'wiring', url: mediaURL('wiring') }], { id: routeArticle });
  const [clicked] = mediaDescendants(h.render(source), 'a');
  clicked.getBoundingClientRect = () => ({ top: 425 });
  h.context.rememberArticlePosition(routeArticle, clicked);
  h.context.resetReaderContent();
  const [returned] = mediaDescendants(h.render(source), 'a');
  let top = 1250;
  returned.getBoundingClientRect = () => ({ top, height: 22 });
  returned.focus = () => { h.context.document.activeElement = returned; };
  h.context.window.innerHeight = 850;
  h.context.window.scrollBy = delta => { top -= delta.top; };
  assert.equal(h.context.restoreArticleReference(routeArticle), true);
  assert.equal(top, 425);
  top += 490;
  resized();
  assert.equal(top, 425);
  h.context.window.dispatchEvent(new Event('wheel'));
  assert.equal(disconnected, true);
  top += 140;
  resized();
  assert.equal(top, 565);
});

test('keyboard history restoration focuses the reference without reloading its linked preview', () => {
  const target = '55555555-5555-4555-8555-555555555555';
  const h = articleMediaHarness({
    openDemo: true, vehicle: { id: routeConfiguration, region: 'US' },
    location: new URL('https://cars.example/workshop?demo=1&article=' + routeArticle),
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
    crypto: { randomUUID: () => 'tab-key' },
    history: { replaceState(state) { this.state = state; } },
    requestAnimationFrame(callback) { callback(); },
  });
  const source = mediaArticle([{ type: 'link', text: 'Figure 8: Pump', target_article_id: target }],
    [], { id: routeArticle });
  const [original] = mediaDescendants(h.render(source), 'a');
  original.getBoundingClientRect = () => ({ top: 0 });
  h.context.rememberArticlePosition(routeArticle, original);
  h.context.resetReaderContent();
  const [restored] = mediaDescendants(h.render(source), 'a');
  restored.getBoundingClientRect = () => ({ top: 900, height: 35 });
  restored.matches = selector => selector === ':focus-visible';
  restored.focus = () => {
    h.context.document.activeElement = restored;
    restored.dispatch('focus');
  };
  let previews = 0;
  h.context.showLinkedFigurePreview = () => previews++;
  assert.equal(h.context.restoreArticleReference(routeArticle), true);
  assert.equal(h.context.document.activeElement, restored);
  assert.equal(previews, 0);
  restored.dispatch('focus');
  assert.equal(previews, 1, 'deliberately tabbing to the link still opens a preview');
});

test('printing in the illustration viewer restores the underlying reader position', () => {
  const window = new EventTarget();
  const moves = [];
  window.scrollTo = position => moves.push({ ...position });
  runInNewContext(appSection('let readerScroll', 'listen(window, "pagehide"', 'figure-viewer.mjs'), {
    window, listen: (node, type, handler) => node.addEventListener(type, handler),
  });
  for (const top of [4275, 5361]) {
    window.scrollY = top;
    window.scrollX = 0;
    window.dispatchEvent(new Event('beforeprint'));
    window.scrollY = 0;
    window.dispatchEvent(new Event('afterprint'));
    window.dispatchEvent(new Event('afterprint'));
  }
  assert.deepEqual(moves, [4275, 5361].map(top => ({ top, left: 0, behavior: 'instant' })));

  // At 2× zoom Chromium can change the viewport offset during print while
  // keeping the same visible point. Restoring scrollY alone would move it again.
  window.scrollY = 102;
  window.visualViewport = { pageLeft: 59, pageTop: 230, offsetLeft: 59, offsetTop: 128 };
  window.dispatchEvent(new Event('beforeprint'));
  window.scrollY = 0;
  window.visualViewport.offsetTop = 230;
  window.dispatchEvent(new Event('afterprint'));
  assert.deepEqual(moves.at(-1), { top: 0, left: 0, behavior: 'instant' });
});

test('closing a viewer after reflow reveals only an offscreen opener and preserves inline pan', () => {
  function closeAt(bounds, { fullSize = false, aborted = false, connected = true, visualViewport } = {}) {
    const opener = new ArticleMediaNode(fullSize ? 'img' : 'a');
    const frame = new ArticleMediaNode('div');
    if (connected) new ArticleMediaNode('body').append(frame);
    frame.append(opener);
    frame.getBoundingClientRect = () => bounds;
    opener.closest = selector => fullSize && selector === '.figure-viewport[data-full-size]' ? frame : null;
    opener.getBoundingClientRect = () => fullSize ? { top: -600, bottom: 340 } : bounds;
    const context = {
      controls: new AbortController(), observer: { disconnect() {} }, surface: {},
      signal: { aborted }, dialog: { close() {}, remove() {} }, restore: null, onClose() {},
      returnTo: opener, window: { innerWidth: 844, innerHeight: 390, visualViewport },
      document: { querySelector: () => ({ getBoundingClientRect: () => ({ bottom: 60 }) }) },
    };
    runInNewContext(appSection('function close()', 'function pinchPosition()', 'figure-viewer.mjs'), context);
    context.close();
    assert.equal(opener.focusCalls || 0, connected && !aborted ? 1 : 0);
    if (fullSize) assert.equal(opener.lastScroll, undefined);
    return (fullSize ? frame : opener).lastScroll?.block;
  }
  assert.equal(closeAt({ top: 150, bottom: 180 }), undefined);
  assert.equal(closeAt({ top: -300, bottom: 125 }, { fullSize: true }), undefined);
  assert.equal(closeAt({ top: -1053, bottom: -562 }, { fullSize: true }), 'center');
  assert.equal(closeAt({ top: 1285, bottom: 1625 }), 'center');
  assert.equal(closeAt({ top: 20, bottom: 45 }), 'center');
  const visualViewport = { offsetLeft: 210, offsetTop: 100, width: 422, height: 195 };
  assert.equal(closeAt({ top: 160, bottom: 180, left: 80, right: 140 }, { visualViewport }), 'center');
  assert.equal(closeAt({ top: 160, bottom: 180, left: 340, right: 390 }, { visualViewport }), undefined);
  assert.equal(closeAt({ top: 600, bottom: 620 }, { aborted: true }), undefined);
  assert.equal(closeAt({ top: 600, bottom: 620 }, { connected: false }), undefined);
});

test('held Enter and Space activate a figure once across the change in focus to the viewer', () => {
  const h = articleMediaHarness();
  const content = h.render(mediaArticle([{ type: 'image', asset_id: 'diagram' }], [{ id: 'diagram', url: mediaURL('diagram') }]));
  const [image] = mediaDescendants(content, 'img');
  let opens = 0;
  h.context.inspectFigure = () => { opens++; };
  const dialog = new ArticleMediaNode('dialog');
  const dismiss = new ArticleMediaNode('button');
  let steps = 0;
  runInNewContext(appSection('listen(dialog, "keydown",', 'listen(document, "fullscreenchange",', 'figure-viewer.mjs'), {
    document: { querySelector: () => null }, dialog, dismiss, scale: 1,
    plus: {}, out: {}, fit: {}, previous: {}, next: { click() { steps++; } },
    listen(node, type, handler) { node.addEventListener(type, handler); },
  });
  function keydown(target, key, repeat = false) {
    let prevented = false;
    target.dispatch('keydown', { key, repeat, target: target === dialog ? dismiss : image,
      preventDefault() { prevented = true; } });
    return prevented;
  }
  for (const key of ['Enter', ' ']) {
    const before = opens;
    assert.equal(keydown(image, key), true);
    assert.equal(keydown(dialog, key, true), true, 'holding the opener must not activate Close');
    assert.equal(keydown(dialog, key), false, 'a fresh press activates the focused button');
    assert.equal(keydown(image, key, true), true, 'holding Close must not reopen the viewer');
    assert.equal(opens, before + 1);
  }
  assert.equal(keydown(dialog, 'Escape'), false);
  assert.equal(keydown(dialog, 'ArrowRight', true), true);
  assert.equal(steps, 1);
  image.parentNode.dispatch('click');
  assert.equal(opens, 3);
});

function figureGestureHarness() {
  let reflow;
  const print = { matches: false };
  const stage = new ArticleMediaNode('div');
  Object.assign(stage, {
    clientWidth: 400, clientHeight: 400, scrollLeft: 200, scrollTop: 200,
    getBoundingClientRect: () => ({ left: 20, top: 60 }),
    setPointerCapture() {}, classList: { toggle() {} },
    scrollBy(dx, dy) { this.scrollLeft += Math.round(dx); this.scrollTop += Math.round(dy); },
  });
  const sheet = {
    style: { width: '800px', height: '800px' }, offsetLeft: 0, offsetTop: 0,
    get offsetWidth() { return parseFloat(this.style.width); },
    get offsetHeight() { return parseFloat(this.style.height); },
  };
  const context = {
    stage, sheet, ready: true, ratio: 1, scale: 2, naturalWidth: 1600, plus: {}, out: {}, fit: {},
    document: { querySelector: () => null },
    window: { matchMedia: () => print }, dialog: new ArticleMediaNode('dialog'),
    dismiss: new ArticleMediaNode('button'), previous: {}, next: {},
    ResizeObserver: class { constructor(callback) { reflow = callback; } },
    listen(node, type, handler) { node.addEventListener(type, handler); },
  };
  runInNewContext(
    appSection('const pointers = new Map()', 'function select(position)', 'figure-viewer.mjs') +
    appSection('function pinchPosition()', 'listen(document, "fullscreenchange"', 'figure-viewer.mjs') +
    appSection('const observer = new ResizeObserver(', 'document.body.append(dialog)', 'figure-viewer.mjs'), context,
  );
  const point = (event, pointerId, x, y) =>
    stage.dispatch(event, { pointerId, button: 0, clientX: x + 20, clientY: y + 60 });
  return { context, stage, sheet, point, print, reflow };
}

function figureSelectionHarness(loadStates, partButton) {
  const { context, stage } = figureGestureHarness();
  const figures = loadStates.map(loaded => {
    const viewport = new ArticleMediaNode('div');
    viewport.getBoundingClientRect = () => ({ height: 400 });
    viewport.style.removeProperty = name => { delete viewport.style[name]; };
    const img = new ArticleMediaNode('img');
    Object.assign(img, { complete: loaded, naturalWidth: 400, naturalHeight: 400, closest: () => null });
    viewport.append(img);
    return { querySelector: selector => selector === '.figure-viewport' ? viewport : null };
  });
  const sheet = new ArticleMediaNode('div');
  Object.assign(sheet, { offsetLeft: 0, offsetTop: 0, offsetWidth: 400, offsetHeight: 400 });
  Object.assign(context, {
    figures, sheet, toolbar: new ArticleMediaNode('div'), partButton,
    AbortController, watchImage: () => () => {}, index: 0, restore: null,
    title: {}, article: 'Test procedure', printArticle: {}, print: {}, counter: {}, message: {},
  });
  context.previous.click = () => context.select(context.index - 1);
  context.next.click = () => context.select(context.index + 1);
  stage.classList.toggle = (name, enabled) => { stage[name] = enabled; };
  runInNewContext(appSection('function select(position)', 'function close()', 'figure-viewer.mjs'), context);
  return context;
}

test('viewer offers a render only for the current loaded parts diagram and yields keys to its dialog', () => {
  const clicks = [];
  const context = figureSelectionHarness([true, false, true], figure => {
    if (figure === context.figures[2]) return null;
    const button = new ArticleMediaNode('button');
    button.addEventListener('click', () => clicks.push(figure));
    return button;
  });
  const { dialog, document, figures, toolbar } = context;
  const right = () => dialog.dispatch('keydown', { key: 'ArrowRight', preventDefault() {} });
  context.select(0);
  const first = toolbar.querySelector('button');
  document.activeElement = first;
  first.dispatch('click');
  const purchase = new ArticleMediaNode('dialog');
  document.querySelector = () => purchase;
  right();
  assert.equal(context.index, 0);
  document.querySelector = () => null;
  right();
  assert.equal(context.dismiss.focusCalls, 1);
  assert.equal(toolbar.children.length, 0);
  const pending = figures[1].querySelector('.figure-viewport').querySelector('img');
  pending.complete = true;
  pending.dispatch('load');
  assert.equal(toolbar.children.length, 1);
  toolbar.querySelector('button').dispatch('click');
  assert.deepEqual(clicks, figures.slice(0, 2));
  right();
  assert.equal(toolbar.children.length, 0);
  context.previous.click();
  assert.equal(toolbar.children.length, 1);
  context.restore();
  assert.equal(toolbar.children.length, 0);
});

test('leaving a zoomed drawing allows arrow navigation and blocks printing while the next drawing loads or fails', () => {
  for (const failed of [false, true]) {
    const context = figureSelectionHarness([true, false]);
    const { figures, sheet, stage } = context;

    function printPrevented(modifiers) {
      const event = Object.assign(new Event('keydown', { cancelable: true }), { key: 'p' }, modifiers);
      context.dialog.dispatchEvent(event);
      return event.defaultPrevented;
    }

    context.select(0);
    const original = sheet.querySelector('img');
    context.resize(1.5);
    assert.equal(context.fit.textContent, '150%');
    context.select(1);
    if (failed) figures[1].querySelector('.figure-viewport').querySelector('img').dispatch('figureunavailable');
    assert.equal(context.message.textContent, failed ? 'Illustration unavailable.' : 'Loading illustration…');
    assert.equal(context.fit.disabled, true);
    assert.equal(context.fit.textContent, 'Fit');
    assert.equal(stage.magnified, false);
    assert.equal(printPrevented({ ctrlKey: true }), true);
    assert.equal(printPrevented({ metaKey: true, key: 'P' }), true);
    assert.equal(printPrevented({ ctrlKey: true, shiftKey: true }), false);
    assert.equal(printPrevented({ metaKey: true, altKey: true }), false);
    assert.equal(printPrevented({ ctrlKey: true, key: 's' }), false);
    context.dialog.dispatch('keydown', { key: 'ArrowLeft', preventDefault() {} });
    assert.equal(context.counter.textContent, '1 / 2');
    assert.equal(sheet.querySelector('img'), original);
    assert.equal(context.fit.disabled, false);
    assert.equal(printPrevented({ ctrlKey: true }), false);
    assert.equal(printPrevented({ metaKey: true }), false);
  }
});

test('a zoomed diagram keeps its focal point across rotation, print and hidden layout', () => {
  const { context, stage, sheet, point, print, reflow } = figureGestureHarness();
  context.resize(3);
  point('pointerdown', 1, 100, 220);
  point('pointermove', 1, 220, 80);
  stage.dispatch('pointerup', { pointerId: 1 });
  context.dialog.dispatch('keydown', { key: 'ArrowUp', preventDefault() {} });
  const position = () => [sheet.offsetWidth, Math.round(stage.scrollLeft), Math.round(stage.scrollTop)];
  assert.deepEqual(position(), [1200, 280, 460]);

  // The browser can clamp both offsets before delivering a resize.
  Object.assign(stage, { clientWidth: 600, clientHeight: 300, scrollLeft: 0, scrollTop: 0 });
  reflow();
  assert.deepEqual(position(), [900, 60, 345]);
  print.matches = true;
  Object.assign(stage, { clientWidth: 800, clientHeight: 1000 });
  reflow();
  assert.deepEqual(position(), [900, 60, 345]);
  print.matches = false;
  stage.clientHeight = 0;
  reflow();
  assert.deepEqual(position(), [900, 60, 345]);
  Object.assign(stage, { clientWidth: 400, clientHeight: 400 });
  reflow();
  assert.deepEqual(position(), [1200, 280, 460]);
});

test('the zoom limit follows the fitted drawing across rotation without losing the current magnification', () => {
  const { context, stage, sheet, reflow } = figureGestureHarness();
  context.ratio = 0.3;
  context.naturalWidth = 840;
  Object.assign(stage, { clientWidth: 390, clientHeight: 700 });
  context.resize(20);
  assert.equal(context.scale, 8);
  assert.equal(sheet.offsetWidth, 1680);
  assert.equal(context.plus.disabled, true);

  // This tall wiring sheet fits at 84px wide after rotating to landscape.
  Object.assign(stage, { clientWidth: 840, clientHeight: 280 });
  reflow();
  assert.equal(context.plus.disabled, false);
  context.resize(20);
  assert.equal(context.scale, 16);
  assert.equal(sheet.offsetWidth, 1344);
  assert.equal(context.plus.disabled, true);

  Object.assign(stage, { clientWidth: 390, clientHeight: 700 });
  reflow();
  assert.equal(context.scale, 16);
  assert.equal(context.plus.disabled, true);
  context.resize(15);
  assert.equal(context.scale, 15);
  context.resize(1);
  assert.equal(context.plus.disabled, false);
  context.resize(20);
  assert.equal(context.scale, 8);
});

test('a drawing pan consumes the native scroll gesture before a toolbar tap', () => {
  const { context, stage, point } = figureGestureHarness();
  let prevented = false;
  point('pointerdown', 1, 210, 140);
  point('pointermove', 1, 130, 140);
  stage.dispatch('touchmove', { cancelable: true, preventDefault() { prevented = true; } });
  point('pointerup', 1, 130, 140);
  assert.equal(prevented, true);
  assert.equal(stage.scrollLeft, 280);
  assert.equal(context.scale, 2);
  stage.dispatch('touchmove', { cancelable: false, preventDefault() { assert.fail('not cancelable'); } });
});

test('a moving pinch keeps the same diagram point under the two fingers', () => {
  const { context, stage, point } = figureGestureHarness();
  point('pointerdown', 1, 120, 200);
  point('pointerdown', 2, 280, 200);
  point('pointermove', 2, 360, 200);
  assert.deepEqual([context.scale, stage.scrollLeft, stage.scrollTop], [3, 360, 400]);
  point('pointermove', 1, 200, 200);
  assert.deepEqual([context.scale, stage.scrollLeft, stage.scrollTop], [2, 120, 200]);
  stage.dispatch('pointerup', { pointerId: 2 });
  for (let i = 1; i <= 100; i++) point('pointermove', 1, 200, 200 + i * 0.4);
  assert.deepEqual([context.scale, stage.scrollLeft, stage.scrollTop], [2, 120, 160]);
});

test('inline figure links preview on hover, touch and keyboard after focus settles', () => {
  const target = '11111111-1111-4111-8111-111111111111';
  const pending = [];
  const h = articleMediaHarness({
    session: { state: { authenticated: true, mode: 'firebase', csrf: 'fixture' } },
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
    requestAnimationFrame(callback) { pending.push(callback); },
  });
  const calls = [];
  h.context.showLinkedFigurePreview = (link, id, number, generation, modal) => calls.push([id, number, modal]);
  const article = mediaArticle([{
    type: 'paragraph', text: 'Inspect Figure 8 before removing the cover.',
    article_links: [{ label: 'Figure 8', target_article_id: target }],
  }], [], { id: routeArticle });
  const [link] = mediaDescendants(h.render(article), 'a');
  link.dispatch('pointerenter', { pointerType: 'mouse' });
  link.dispatch('click', { button: 0, pointerType: 'touch', preventDefault() {} });
  assert.deepEqual(calls, [[target, '8', false], [target, '8', true]]);
  link.matches = selector => selector === ':focus-visible';
  h.context.document.activeElement = link;
  link.dispatch('focus');
  assert.equal(calls.length, 2);
  pending.pop()();
  assert.deepEqual(calls[2], [target, '8', false]);
  link.dispatch('focus');
  h.context.document.activeElement = null;
  pending.pop()();
  assert.equal(calls.length, 3);
});

test('circuit tables link only the supplied numbers within the selected vehicle', () => {
  const h = articleMediaHarness({
    session: { state: { authenticated: true, mode: 'firebase' } },
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const labels = ['30', ...Array.from({ length: 12 }, (_, i) => String(301 + i))];
  const text = labels.join(', ');
  const article_links = labels.filter(label => label !== '311').map(label => ({
    label, target_article_id: '11111111-1111-4111-8111-111111111' + label.padStart(3, '0'),
  }));
  const row = ['Fuse', { text, article_links }];
  const article = mediaArticle([{ type: 'table', rows: [row] }], [], { id: routeArticle });
  const cell = mediaDescendants(h.render(article), 'td')[1];
  assert.equal(cell.textContent, text);
  const links = mediaDescendants(cell, 'a');
  assert.deepEqual(links.map(a => a.textContent), article_links.map(ref => ref.label));
  for (const [i, link] of links.entries()) {
    const url = new URL(link.href, h.context.location.origin);
    assert.equal(url.origin, h.context.location.origin);
    assert.equal(url.pathname, '/workshop');
    assert.deepEqual([...url.searchParams], [
      ['configuration', routeConfiguration], ['region', 'US'], ['article', article_links[i].target_article_id],
    ]);
  }
});

test('standalone charts use the displayed title only for missing descriptions', () => {
  const chart = { type: 'image', asset_id: 'chart', status: 'available' };
  const image = { id: 'chart', url: mediaURL('chart'), alt: 'image' };
  const title = '12000 miles';
  for (const [placement, manifest, expected, captions] of [
    [{ alt: 'image' }, {}, '12,000 miles', []],
    [{ alt: 'Article illustration' }, { alt: 'Service illustration' }, '12,000 miles', []],
    [{}, { alt: 'Mileage by month' }, 'Mileage by month', []],
    [{ alt: 'image', caption: 'Intervals' }, {}, 'Intervals', ['Intervals']],
    [{ alt: 'Intervals' }, {}, 'Intervals', ['Intervals']],
  ]) {
    const article = mediaArticle([{ ...chart, ...placement }], [{ ...image, ...manifest }], { title });
    const original = structuredClone(article);
    const root = articleMediaHarness().render(article);
    assert.equal(mediaDescendants(root, 'img')[0].alt, expected);
    assert.deepEqual(mediaDescendants(root, 'figcaption').map(node => node.textContent), captions);
    assert.deepEqual(article, original);
  }
});

test('complete diagram pages identify each sheet in its figure caption and image description', () => {
  const title = 'Rear lighting circuit';
  const heading = { type: 'heading', text: title };
  const marker = text => ({ type: 'paragraph', text });
  const image = id => ({ type: 'image', asset_id: id, status: 'available', alt: 'Article illustration' });
  const images = ['front', 'rear'].map(id => ({ id, url: mediaURL(id), alt: 'Article illustration' }));
  const blocks = [heading, marker('Page 1 of 2'), image('front'), marker('Page 2 of 2'), image('rear')];
  const captions = root => mediaDescendants(root, 'figcaption').map(node => node.textContent);
  for (const content_origin of ['source', 'canonical']) {
    const article = mediaArticle(blocks, images, { title, content_origin });
    const before = structuredClone(article);
    const shown = articleMediaHarness().render(article);
    assert.deepEqual(mediaTags(shown), ['figure', 'figure']);
    assert.deepEqual(mediaIDs(shown), ['front', 'rear']);
    assert.deepEqual(captions(shown), ['Diagram sheet 1 of 2', 'Diagram sheet 2 of 2']);
    assert.deepEqual(mediaDescendants(shown, 'img').map(node => node.alt), captions(shown));
    assert.deepEqual(article, before);
  }
  const single = [heading, marker('Page 1 of 1'), { ...image('rear'), alt: 'Service illustration' }];
  assert.deepEqual(captions(articleMediaHarness().content(mediaArticle(single, images, { title }))), [title]);
  const titled = [heading, marker('Page 1 of 2'), { ...image('front'), caption: 'Front harness' },
    marker('Page 2 of 2'), { ...image('rear'), alt: 'Ground location' }];
  const manifest = [images[0], { ...images[1], caption: 'Rear harness' }];
  const shown = articleMediaHarness().content(mediaArticle(titled, manifest, { title }));
  assert.deepEqual(captions(shown), ['Front harness', 'Rear harness']);
  assert.equal(mediaDescendants(shown, 'img')[1].alt, 'Ground location');
});

test('page footers, mixed procedures and partial diagrams do not relabel illustrations', () => {
  const heading = { type: 'heading', text: 'Equipment with a trailer connector' };
  const marker = { type: 'paragraph', text: 'Page 1 of 1' };
  const image = { type: 'image', status: 'available', image_id: 'sheet', alt: 'Service illustration' };
  const linked = { ...marker, article_links: [{ label: marker.text, target_article_id: routeArticle }] };
  const first = { ...marker, text: 'Page 1 of 2' };
  const render = blocks => articlePresentation(mediaArticle(blocks)).documentBlocks;
  assert.deepEqual(render([heading, marker, image]), [heading, image]);
  assert.deepEqual(render([linked, image]), [linked, image]);
  assert.deepEqual(render([image, marker]), [image]);
  assert.deepEqual(render([first, image]), [image]);
  assert.deepEqual(render([first, image, first, image]), [image, image]);
  const missing = { ...image, status: 'unavailable' };
  assert.deepEqual(render([first, image, { ...marker, text: 'Page 2 of 2' }, missing]), [image, missing]);
  const warning = { type: 'paragraph', text: 'Disconnect the battery.' };
  assert.deepEqual(render([marker, image, warning]), [image, warning]);
});

test('diagram keys collapse exact repeats while preserving different meanings and any mixed prose', () => {
  const image = { type: 'image', asset_id: 'sheet', status: 'available' };
  const labels = ['(G1) Front Ground', '(K2) Relay', '(G1) Front Ground', '(G1) Rear Ground']
    .map(text => ({ type: 'paragraph', text }));
  const render = blocks => articleMediaHarness().render(mediaArticle(blocks, [{ id: 'sheet', url: mediaURL('sheet') }]));
  const content = render([image, ...labels]);
  assert.deepEqual(mediaIDs(content), ['sheet']);
  assert.equal(mediaDescendants(content, 'caption')[0].textContent, 'Diagram key');
  assert.deepEqual(mediaDescendants(content, 'td').map(cell => cell.textContent),
    ['G1', 'Front Ground', 'K2', 'Relay', 'G1', 'Rear Ground']);
  for (const blocks of [
    [image, ...labels, { type: 'paragraph', text: 'Inspect the ground connection.' }],
    [{ ...image, status: 'unavailable' }, ...labels],
  ]) assert.deepEqual(articlePresentation(mediaArticle(blocks)).documentBlocks, blocks);
});

test('diagram links include a standalone figure prefix and preserve protected article navigation', () => {
  const targets = ['55555555-5555-4555-8555-555555555555', '66666666-6666-4666-8666-666666666666'];
  const selected = { id: routeConfiguration, region: 'US' };
  const previews = [], opened = [];
  const h = articleMediaHarness({
    vehicle: selected, session: { state: { authenticated: true, mode: 'firebase', csrf: 'first' } },
    scope: () => ({ configuration_id: selected.id, region: selected.region }),
    openArticle(id, origin, { referenceTitle, referenceFigure }) {
      opened.push([id, referenceTitle, referenceFigure]);
    },
  });
  h.context.showLinkedFigurePreview = (link, id, number, generation, modal) => {
    previews.push([id, number, modal]);
  };
  const labels = ['Diagram (without module)', 'Diagram (with module)'];
  const paragraphs = labels.map((label, index) => ({
    type: 'paragraph', text: 'Figure ' + (index + 1) + ': ' + label,
    article_links: [{ label, target_article_id: targets[index] }],
  }));
  const content = h.render(mediaArticle([
    { type: 'paragraph', text: 'Document ID: 0000000' }, ...paragraphs,
    { type: 'link', text: 'Fig. 3: Service plug', target_article_id: targets[0] },
    { ...paragraphs[0], text: 'See ' + paragraphs[0].text },
    { ...paragraphs[1], text: 'Figure 2: Check the label. See ' + labels[1] },
  ], [], { id: routeArticle, title: 'Diagrams' }));
  const links = mediaDescendants(content, 'a');
  assert.deepEqual(links.map(link => link.textContent),
    [paragraphs[0].text, paragraphs[1].text, 'Fig. 3: Service plug', ...labels]);
  assert.doesNotMatch(content.textContent, /Document ID/);
  assert.deepEqual(previews, []);
  for (const link of links) link.dispatch('pointerenter', { pointerType: 'mouse' });
  const tap = { button: 0, pointerType: 'touch', preventDefault() {} };
  links[1].dispatch('click', tap);
  assert.deepEqual(previews, [[targets[0], '1', false], [targets[1], '2', false],
    [targets[0], '3', false], [targets[1], '2', true]]);
  assert.deepEqual(opened, []);
  links[0].dispatch('click', { ...tap, pointerType: 'mouse' });
  assert.deepEqual(opened, [[targets[0], paragraphs[0].text, '1']]);
  assert.deepEqual(links.map(link => new URL(link.href, h.context.location.origin).hash),
    ['#workshop-reference-1', '#workshop-reference-2', '#workshop-reference-3', '', '']);
  selected.region = 'CA';
  links[0].dispatch('click', tap);
  selected.region = 'US';
  h.context.session.state.csrf = 'second';
  links[1].dispatch('pointerenter', { pointerType: 'mouse' });
  assert.equal(previews.length, 4);
  assert.equal(opened.length, 1);
});

test('dash figure titles keep the complete authorized link, printed text and preview number', () => {
  const target = '55555555-5555-4555-8555-555555555555';
  const h = articleMediaHarness({
    openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const previews = [];
  h.context.showLinkedFigurePreview = (link, id, number, generation, modal) => previews.push([id, number, modal]);
  const linked = (text, label) => ({ type: 'paragraph', text, article_links: [{ label, target_article_id: target }] });
  const rows = [
    linked('Fig. 4a – Seal position', 'Seal position'),
    linked('Figure 5 - Left socket', 'Figure 5 - Left socket'),
    { type: 'link', text: 'Figure 6 — Pump harness wiring', target_article_id: target },
    linked('Figure 7 – Rear relay', 'relay'),
    linked('Figure 8 – Inspect the relay', 'relay'),
    linked('See Figure 9 – Rear relay', 'Rear relay'),
  ];
  const content = h.render(mediaArticle(rows, [], { id: routeArticle }));
  const links = mediaDescendants(content, 'a');
  assert.deepEqual(content.children.map(row => row.textContent), rows.map(row => row.text));
  assert.deepEqual(links.map(link => link.textContent),
    [...rows.slice(0, 3).map(row => row.text), 'relay', 'relay', 'Rear relay']);
  assert.deepEqual(links.map(link => new URL(link.href, h.context.location.origin).hash),
    ['#workshop-reference-4A', '#workshop-reference-5', '#workshop-reference-6', '', '', '']);
  for (const link of links) link.dispatch('pointerenter', { pointerType: 'mouse' });
  links[0].dispatch('click', { pointerType: 'touch', preventDefault() {} });
  assert.deepEqual(previews, [[target, '4A', false], [target, '5', false], [target, '6', false], [target, '4A', true]]);
});

test('generic service images use the preceding printed figure label for local and linked previews', () => {
  const h = articleMediaHarness({ NodeFilter: { SHOW_TEXT: 4 } });
  const images = ['other', 'sheet'].map(id => ({ id, alt: 'image', url: mediaURL(id) }));
  const sheet = { type: 'image', asset_id: 'sheet', alt: 'image' };
  for (const label of ['Fig.104', 'Fig.104 Pump Cover', 'Figure 104A Oil Seal Location']) {
    const number = label.endsWith('Location') ? '104A' : '104';
    const article = mediaArticle([
      { type: 'paragraph', text: label }, sheet, { type: 'paragraph', text: 'See Fig. ' + number + '.' },
    ], images, { availability: 'available' });
    const before = structuredClone(article);
    const content = h.content(article);
    const links = [];
    const nodes = mediaDescendants(content, 'p').map(p => ({
      data: p.textContent, parentElement: { closest: () => null },
      replaceWith(...parts) { links.push(...parts.filter(part => typeof part !== 'string')); },
    }));
    h.context.document.createTreeWalker = () => ({
      nextNode() { this.currentNode = nodes.shift(); return this.currentNode; },
    });
    h.context.linkFigureReferences(content, h.g);
    const [figure] = content.querySelectorAll('figure');
    assert.equal(figure.querySelector('img').alt, label);
    assert.deepEqual(links.map(link => link.href), ['#workshop-figure-1', '#workshop-figure-1']);
    links[1].dispatch('click', { pointerType: 'mouse', preventDefault() {} });
    assert.equal(figure.focusCalls, 1);
    assert.equal(h.context.figureFromFragment(content, '#workshop-reference-' + number), figure);
    assert.equal(h.context.linkedDiagram(article, number).url, h.context.location.origin + mediaURL('sheet'));
    assert.equal(h.context.linkedDiagram(article, '1'), null);
    assert.deepEqual(article, before);
  }
});

test('service captions reject ambiguous numbers, authored links, instructions and competing labels', () => {
  const h = articleMediaHarness({ openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }) });
  const images = ['first', 'second'].map(id => ({ id, alt: 'image', url: mediaURL(id) }));
  const sheet = { type: 'image', asset_id: 'first', alt: 'image' };
  const label = { type: 'paragraph', text: 'Fig.4' };
  const other = { type: 'image', asset_id: 'second' };
  const check = blocks => {
    const article = mediaArticle(blocks, images, { availability: 'available' });
    assert.ok(!h.context.figureTargets(h.content(article)).get('4'));
    assert.equal(h.context.linkedDiagram(article, '4'), null);
  };
  for (const text of [
    'Fig.4–5', 'Fig.4.1', 'Figures 4 and 5', 'Fig.4 20 mm', 'Fig.4 Remove Cover', 'Fig.4 – Warning',
    'Fig.4 Column Is Hot', 'Fig.4 shows the pump', 'Fig.4 Cover and Fig.6', 'Fig.4: Rotate the handle',
  ]) check([{ ...label, text }, sheet]);
  check([{ ...label, type: 'link', target_article_id: routeArticle }, sheet]);
  check([{ ...label, article_links: [{ label: 'Fig.4', target_article_id: routeArticle }] }, sheet]);
  check([label, sheet, label, other]);
  check([label, { ...sheet, caption: 'Figure 8' }]);
  check([label, { ...sheet, alt: 'Other component' }, other]);
  check([label, { type: 'paragraph', text: 'Intervening text' }, sheet, other]);
});

test('a standalone PDF dash caption identifies the same sheet in previews, jumps and local links', () => {
  const h = articleMediaHarness({ openDemo: true, NodeFilter: { SHOW_TEXT: 4 },
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }) });
  h.context.document.createTreeWalker = () => ({ nextNode() { return false; } });
  const images = ['other', 'sheet'].map(id => ({ id, url: mediaURL(id) }));
  const pdf = { type: 'image', asset_id: 'sheet', alt: 'Figure from page 3' };
  const photo = { type: 'image', asset_id: 'other', alt: 'Fixture' };
  const reference = { type: 'link', text: 'Fig. 4a – Seal position', target_article_id: routeArticle };
  for (const separator of [' - ', ' – ', ' — ', ': ', '. ']) {
    const caption = { type: 'paragraph', text: 'Figure 4A' + separator + 'Seal position' };
    const article = mediaArticle([reference, photo, caption, pdf], images, {
      id: routeArticle, availability: 'available', view_revision: 'fixture-' + separator,
    });
    const original = structuredClone(article);
    const shown = h.render(article);
    const sheet = shown.querySelectorAll('figure')[1];
    assert.equal(h.context.linkedDiagram(article, '4A').url, h.context.location.origin + mediaURL('sheet'));
    assert.equal(h.context.figureFromFragment(shown, '#workshop-reference-4A'), sheet);
    assert.equal(h.context.figureFromFragment(shown, '#workshop-reference-3'), undefined);
    const [local] = mediaDescendants(shown, 'a');
    assert.equal(local.href, '#workshop-figure-2');
    local.dispatch('click', { pointerType: 'mouse', preventDefault() {} });
    assert.equal(sheet.focusCalls, 1);
    assert.deepEqual(article, original);

    const one = mediaArticle([caption, pdf], images, { availability: 'available' });
    assert.equal(h.context.linkedDiagram(one, '4A').url, h.context.location.origin + mediaURL('sheet'));
    assert.equal(h.context.linkedDiagram(one, '7'), null);
  }
});

test('ranges, part codes, prose and ambiguous PDF captions do not select a dash figure', () => {
  const h = articleMediaHarness();
  const images = ['left', 'right'].map(id => ({ id, url: mediaURL(id) }));
  const pdf = { type: 'image', asset_id: 'left', alt: 'Figure from page 2' };
  const caption = { type: 'paragraph', text: 'Figure 7 – Relay' };
  const other = '55555555-5555-4555-8555-555555555555';
  const check = blocks => {
    const article = mediaArticle(blocks, images, { availability: 'available' });
    const content = h.content(article);
    for (const number of ['7', '8']) {
      assert.ok(!h.context.figureTargets(content).get(number));
      assert.equal(h.context.linkedDiagram(article, number), null);
      assert.ok(!h.context.figureFromFragment(content, '#workshop-reference-' + number));
    }
  };
  for (const text of [
    'Figure 7 – 9', 'Figure 7-9', 'Fig. 7 - 3.5 Nm', 'Figure 7.2 – Seal', 'Figure 7-Pump',
    'Figure 7 – Relay K10', 'Figure 7 – Part number', 'Figure 7 — Reinstall the plug', 'Fig. #7 – 8',
    'Figure 7 – Check the relay', 'Figure 7 — Read the value', 'Fig. 7 – Rear harness 20 mm',
    'Figure 7 – Warning: hot surface', 'Figure 7 - Disconnect the pump', 'Figure 7 – Torque bolts to 12 Nm',
    'Figure 7 – Pump. Remove the cover', 'Figure 7 – Pump must be cold', 'Figure 7 – Relay and Figure 8',
  ]) {
    assert.equal(h.context.figureLabel(text, true), '', text);
    check([{ type: 'paragraph', text }, pdf]);
  }
  check([{ ...caption, type: 'link', target_article_id: other }, pdf]);
  check([{ ...caption, article_links: [{ label: 'Relay', target_article_id: other }] }, pdf]);
  check([caption, pdf, { ...caption, text: 'Fig. 7 - Other relay' }, { ...pdf, asset_id: 'right' }]);
  check([caption, { ...pdf, caption: 'Figure 8: Other relay' }]);
});

test('published diagram rows keep the full reference target alongside ordinary inline links', () => {
  const reader = articleMediaHarness({
    openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const label = 'Motor wiring diagram';
  const article_links = [{ label, target_article_id: '55555555-5555-4555-8555-555555555555' }];
  const article = mediaArticle([
    { type: 'paragraph', text: 'Figure 16: ' + label, article_links },
    { type: 'paragraph', text: 'Figure 17: ' + label, article_links },
    { type: 'paragraph', text: 'See ' + label, article_links },
  ], [], { id: routeArticle, content_origin: 'canonical' });
  article.document.workshop_layout = ['summary', 'reading', 'reading'];
  const content = reader.render(article);
  assert.deepEqual(content.children.map(node => node.dataset.layout), ['reference', 'reference', 'reading']);
  assert.deepEqual(mediaDescendants(content, 'a').map(link => link.textContent),
    ['Figure 16: ' + label, 'Figure 17: ' + label, label]);
});

test('table and callout diagram captions keep the figure number with the linked description', () => {
  const target = '55555555-5555-4555-8555-555555555555';
  const h = articleMediaHarness({
    openDemo: true, scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
  });
  const label = 'Motor wiring diagram';
  const reference = { text: 'Figure 16: ' + label, article_links: [{ label, target_article_id: target }] };
  const content = h.render(mediaArticle([
    { type: 'table', columns: [reference], rows: [[reference]] },
    { type: 'callout', label: 'Note', ...reference },
    { type: 'paragraph', ...reference, text: 'Caution: ' + reference.text },
    { type: 'table', rows: [[{ ...reference, text: 'Figure 16: Remove plug. See ' + label }]] },
  ], [], { id: routeArticle }));
  const links = mediaDescendants(content, 'a');
  const previews = [];
  h.context.showLinkedFigurePreview = (link, id, number, generation, modal) => previews.push([id, number, modal]);
  assert.deepEqual(links.map(link => link.textContent), Array(4).fill(reference.text).concat(label));
  for (const link of links.slice(0, 4)) {
    assert.ok(link.href.endsWith('#workshop-reference-16'));
    link.dispatch('pointerenter', { pointerType: 'mouse' });
    link.dispatch('click', { button: 0, pointerType: 'touch', preventDefault() {} });
  }
  assert.deepEqual(previews, Array(4).fill([[target, '16', false], [target, '16', true]]).flat());
  assert.equal(new URL(links.at(-1).href, h.context.location.origin).hash, '');
});

test('authored figure links to the current article reuse the placed drawing without a new reader', () => {
  const child = '55555555-5555-4555-8555-555555555555';
  const h = articleMediaHarness({
    openDemo: true, NodeFilter: { SHOW_TEXT: 4 },
    scope: () => ({ configuration_id: routeConfiguration, region: 'US' }),
    openArticle() { assert.fail('local figure link opened a new reader'); },
  });
  h.context.document.createTreeWalker = () => ({ nextNode() { return false; } });
  const previews = [];
  h.context.showFigurePreview = (link, target, generation, modal) => previews.push([target.figure, modal]);
  const link = { type: 'link', text: 'Figure 7: Wiring', target_article_id: routeArticle };
  const drawing = { type: 'image', asset_id: 'sheet', caption: 'Figure 7: Harness' };
  const images = [{ id: 'sheet', url: mediaURL('sheet') }];
  const content = h.render(mediaArticle([
    link, { ...link, target_article_id: child }, { ...link, text: 'Fig. 8: Relay' },
    { type: 'table', rows: [[{ blocks: [drawing] }]] },
  ], images, { id: routeArticle }));
  const [local, other] = mediaDescendants(content, 'a');
  const [figure] = content.querySelectorAll('figure');
  assert.equal(local.textContent, link.text);
  assert.equal(local.href, '#workshop-figure-1');
  assert.deepEqual(content.querySelectorAll('a[data-article-target]'), [other]);
  assert.equal(other.dataset.articleTarget, child);
  assert.match(content.textContent, /Fig\. 8: Relay/);
  local.dispatch('pointerenter', { pointerType: 'mouse' });
  local.dispatch('click', { button: 0, pointerType: 'touch', preventDefault() {} });
  assert.deepEqual(previews, [[figure, false], [figure, true]]);
  local.dispatch('click', { button: 0, pointerType: 'mouse', preventDefault() {} });
  assert.equal(figure.focusCalls, 1);
  assert.equal(figure.lastScroll.block, 'start');
  figure.querySelector('img').dispatch('figureunavailable');
  assert.deepEqual(mediaDescendants(content, 'a'), [other]);
  for (const blocks of [[link], [link, drawing, drawing]]) {
    const ambiguous = h.content(mediaArticle(blocks, images, { id: routeArticle }));
    h.context.linkFigureReferences(ambiguous, h.g, routeArticle);
    assert.deepEqual(mediaDescendants(ambiguous, 'a'), []);
    assert.match(ambiguous.textContent, /Figure 7: Wiring/);
  }
});

test('a linked diagram uses a unique, placed, authorized child drawing', () => {
  const { context } = articleMediaHarness();
  const drawing = { type: 'image', asset_id: 'sheet' };
  const images = [{ id: 'unused', url: mediaURL('other') }, { image_id: 'sheet', url: mediaURL('sheet') }];
  const published = mediaArticle([drawing, { type: 'paragraph', text: '1. Ground' }], images,
    { availability: 'available', content_origin: 'canonical', canonical_revision_id: routeArticle });
  const preview = (change = {}) => context.linkedDiagram({ ...published, ...change }, '2');
  assert.equal(preview().url, 'https://cars.example' + mediaURL('sheet'));
  assert.equal(preview({ content_origin: 'source', canonical_revision_id: null }).url, preview().url);
  const other = { type: 'image', asset_id: 'unused', caption: 'Figure 1' };
  const named = { ...drawing, caption: 'Figure 2', figure_layout: { labels: [] } };
  assert.equal(preview({ document: { blocks: [other, named] } }).layout, named.figure_layout);
  for (const blocks of [[], [other], [drawing, other], [named, named], [{ ...drawing, status: 'unavailable' }]])
    assert.equal(preview({ document: { blocks } }), null);
  for (const change of [
    { availability: 'pending' }, { source_body_preview: true }, { canonical_revision_id: null },
    { images: [images[0]] }, { images: [{ ...images[1], status: 'unavailable' }] },
    { images: [{ ...images[1], url: 'https://example.invalid/private' }] },
  ]) assert.equal(preview(change), null);
});

test('linked previews resolve rendered list, step, table and PDF placements without starting other images', () => {
  const { context } = articleMediaHarness();
  const created = [];
  const create = context.document.createElement;
  context.document.createElement = tag => {
    const node = create(tag);
    if (['img', 'button', 'a'].includes(tag)) created.push(tag);
    return node;
  };
  const photo = { type: 'image', asset_id: 'photo', alt: 'Engine bay' };
  const sheet = { type: 'image', asset_id: 'sheet', caption: 'Figure 12a: Harness' };
  const pdf = { type: 'image', asset_id: 'sheet', alt: 'Figure from page 3' };
  const images = ['photo', 'sheet'].map(id => ({ id, url: mediaURL(id) }));
  const preview = blocks => context.linkedDiagram(mediaArticle(blocks, images, { availability: 'available' }), '12A');
  const table = { type: 'table', rows: [{ cells: [{ blocks: [sheet] }] }], images: [sheet] };
  for (const block of [
    table,
    { type: 'table', columns: [{ images: [sheet] }], rows: [] },
    { type: 'ordered_list', items: [{ blocks: [table] }] },
    { type: 'unordered_list', items: [sheet] },
    { type: 'step', instructions: ['Verify the fuse.'], images: [sheet] },
    { type: 'link', text: 'Figure 2: Other view', target_article_id: routeArticle, images: [sheet] },
    { type: 'paragraph', text: 'Figure 12A: Harness', images: [pdf] },
  ]) assert.equal(preview([photo, block]).url, context.location.origin + mediaURL('sheet'));
  assert.equal(preview([table, sheet]), null);
  assert.equal(preview([photo, { ...sheet, caption: 'Harness' }]), null);
  assert.equal(preview([{ type: 'paragraph', text: 'Figure 3: Harness' }, pdf]), null);
  assert.equal(preview([table, { ...sheet, status: 'unavailable' }]), null);
  assert.equal(preview([table, { ...sheet, alt: 'Fig. 2' }]), null);
  assert.deepEqual(created, [], 'placement lookup should skip controls and image elements');
});

function linkedPreviewHarness() {
  const vehicle = { id: routeConfiguration, region: 'US' };
  const image = { id: 'sheet', url: mediaURL('first'), content_sha256: 'a'.repeat(64) };
  const article = mediaArticle([{ type: 'image', asset_id: image.id }], [image], {
    id: routeArticle, availability: 'available',
  });
  const response = { status: 200, data: { configuration: { ...vehicle }, article } };
  const reads = [], decodes = [];
  const h = articleMediaHarness({
    vehicle, openDemo: true,
    requestArticleJSON: async path => { reads.push(path); return response; },
    performance: { getEntriesByName: () => [] },
  });
  const create = h.context.document.createElement;
  h.context.document.createElement = tag => {
    const node = create(tag);
    if (tag === 'img') node.decode = async () => {
      decodes.push(node.src);
      await h.decode?.();
    };
    return node;
  };
  h.context.previewDrawing = () => create('canvas');
  let dialog;
  async function open() {
    dialog?.abort();
    dialog = new AbortController();
    const body = create('button');
    h.context.createFigurePreview = () => ({ body, signal: dialog.signal });
    await h.context.showLinkedFigurePreview({ textContent: 'Figure 1: Pump' }, routeArticle, '1',
      h.g, true, () => {}, h.g.current);
    return body;
  }
  return Object.assign(h, { open, close: () => dialog.abort(), reads, decodes, response, image, article });
}

test('a rejected printed figure label never becomes an unlabeled single drawing', () => {
  const h = articleMediaHarness();
  const sheet = { type: 'image', asset_id: 'sheet' };
  const image = { id: 'sheet', url: mediaURL('sheet') };
  const check = (blocks, asset = image) => {
    const article = mediaArticle(blocks, [asset], { availability: 'available' });
    const content = h.content(article);
    for (const number of ['2', '9']) {
      assert.ok(!h.context.figureTargets(content).get(number));
      assert.equal(h.context.linkedDiagram(article, number), null);
      assert.ok(!h.context.figureFromFragment(content, '#workshop-reference-' + number));
    }
  };
  const pdf = { ...sheet, alt: 'Figure from page 2' };
  for (const text of ['Figures 2 and 3', 'Figure 2–3: Pins', 'Figure 2.1: Pins', 'Fig. 2/3', 'Fig. 2 and Fig. 3']) {
    for (const field of ['caption', 'alt']) {
      check([{ ...sheet, [field]: text }]);
      check([sheet], { ...image, [field]: text });
    }
    check([{ type: 'paragraph', text }, pdf]);
  }
  const text = 'Figure 2: Relay';
  check([{ type: 'link', text, target_article_id: routeArticle }, pdf]);
  check([{ type: 'paragraph', text, article_links: [{ label: 'Relay', target_article_id: routeArticle }] }, pdf]);
  for (const alt of ['Figure from page 2', 'image', 'Relay']) {
    const article = mediaArticle([{ ...sheet, alt }], [image], { availability: 'available' });
    assert.equal(h.context.linkedDiagram(article, '9').url, h.context.location.origin + image.url);
  }
});

test('linked figure hover, tap and navigation agree on the printed label', async () => {
  for (const [alt, matches] of [['Figure 2–3: Pins', false], ['2018 GMT900 Fig. 2: Pins', false],
    ['2018 GMT900 Fig. 9: Pins', true], ['Figure from page 2', true]]) {
    const h = linkedPreviewHarness();
    h.article.document.blocks[0].alt = alt;
    if (alt === '2018 GMT900 Fig. 9: Pins') {
      h.article.document.blocks.push({ type: 'image', asset_id: 'other', caption: 'Figure 2: Lamp' });
      h.article.images.push({ id: 'other', url: mediaURL('other') });
    }
    h.context.scope = () => ({ configuration_id: routeConfiguration, region: 'US' });
    h.context.delay = async () => {};
    const previews = [];
    h.context.createFigurePreview = (link, title, g, modal) => {
      const body = new ArticleMediaNode('button');
      previews.push({ body, modal });
      return { body, signal: g.signal, waitForPointer() {} };
    };
    const [link] = mediaDescendants(h.render(mediaArticle([
      { type: 'link', text: 'Figure 9: Ground', target_article_id: routeArticle },
    ])), 'a');
    for (const pointerType of ['mouse', 'touch']) {
      const touch = pointerType === 'touch';
      link.dispatch(touch ? 'click' : 'pointerenter', { pointerType, preventDefault() {} });
      await new Promise(setImmediate);
      const { body, modal } = previews.at(-1);
      assert.equal(modal, touch);
      if (matches) assert.ok(body.querySelector('canvas'), alt);
      else assert.equal(body.textContent, 'Illustration unavailable.', alt);
    }
    assert.equal(h.reads.length, 2, alt);
    assert.equal(h.decodes.length, matches ? 1 : 0, alt);
    let requested;
    h.context.openArticle = (id, origin, { referenceFigure }) => { requested = [id, referenceFigure]; };
    link.dispatch('click', { pointerType: 'mouse', preventDefault() {} });
    assert.deepEqual(requested, [routeArticle, '9']);
    const content = h.content(h.article);
    const target = h.context.figureFromFragment(content, new URL(link.href, h.context.location.origin).hash);
    if (target) h.context.jumpToFigure(target);
    assert.equal(content.querySelector('figure').lastScroll?.block, matches ? 'start' : undefined, alt);
  }
});

test('pinch-zoomed previews use the visible part of the page for keyboard, mouse and touch', () => {
  const h = articleMediaHarness();
  const viewport = Object.assign(new EventTarget(), { width: 410, height: 550, offsetLeft: 160, offsetTop: 180 });
  h.context.window.visualViewport = viewport;
  Object.assign(h.context, { innerWidth: 820, innerHeight: 1100 });
  runInNewContext(appSection('function fitFigureDialog(', 'export function openFigureViewer(', 'figure-viewer.mjs'), h.context);
  h.context.document.addEventListener = () => {};
  const create = h.context.document.createElement;
  h.context.document.createElement = tag => {
    const node = create(tag);
    if (tag === 'div') node.offsetWidth = 386;
    if (tag === 'dialog') node.showModal = () => {
      // The browser scrolls the autofocus button into view as soon as the dialog opens.
      assert.equal(node.style['--visual-left'], '160px');
      assert.equal(node.style['--visual-top'], '180px');
      assert.equal(node.style['--visual-width'], '410px');
      assert.equal(node.style['--visual-height'], '550px');
    };
    return node;
  };
  const link = new ArticleMediaNode('a');
  link.closest = () => null;
  link.getBoundingClientRect = () => ({ top: 540, bottom: 560, left: 175, right: 235, width: 60 });
  h.context.document.body.append(link);
  const preview = modal => h.context.createFigurePreview(link, 'Test', h.g, modal, () => {});
  const hover = preview(false);
  const box = hover.body.parentNode;
  assert.equal(box.style.bottom, '568px', 'there is more visible space above the link');
  assert.equal(box.style.left, '172px');
  assert.equal(box.style.maxWidth, '386px');
  viewport.dispatchEvent(new Event('scroll'));
  assert.equal(hover.signal.aborted, false);
  viewport.offsetTop += 20;
  viewport.dispatchEvent(new Event('scroll'));
  assert.equal(hover.signal.aborted, true);
  viewport.offsetTop = 180;

  const dialog = preview(true).body.parentNode;
  assert.equal(dialog.style['--figure-control-scale'], '1');
  Object.assign(viewport, { width: 320 / 3, height: 568 / 3, scale: 3 });
  viewport.dispatchEvent(new Event('resize'));
  const portrait = Number(dialog.style['--figure-control-scale']);
  assert.ok(Math.abs(320 * portrait - viewport.width) < 0.01, 'fit the toolbar in the visible width');
  Object.assign(viewport, { width: 844 / 4, height: 390 / 4, scale: 4 });
  viewport.dispatchEvent(new Event('resize'));
  const zoom = Number(dialog.style['--figure-control-scale']);
  assert.ok(viewport.height - 2 * 56 * zoom > viewport.height / 2, 'leave room between both toolbars');
  assert.ok(44 * zoom * viewport.scale >= 44, 'keep the touch targets large enough');
  viewport.offsetLeft = 40;
  viewport.dispatchEvent(new Event('scroll'));
  assert.equal(dialog.style['--visual-left'], '40px');
  Object.assign(viewport, { width: 550, height: 410, scale: 1 });
  viewport.dispatchEvent(new Event('resize'));
  assert.equal(dialog.style['--figure-control-scale'], '1');
  assert.equal(dialog.style['--visual-height'], '410px');
  h.navigation.clear();
  viewport.height = 600;
  viewport.dispatchEvent(new Event('resize'));
  assert.equal(dialog.style['--visual-height'], '410px');
});

test('a queued scroll notification keeps a new hover open until the link moves', async () => {
  for (const axis of ['top', 'left']) {
    const h = linkedPreviewHarness();
    Object.assign(h.context, { innerWidth: 1280, innerHeight: 800, delay: async () => {} });
    h.context.document.addEventListener = () => {};
    const link = new ArticleMediaNode('a');
    link.closest = () => null;
    h.context.document.body.append(link);
    const bounds = { top: 220, bottom: 250, right: 220, left: 120, width: 100 };
    link.getBoundingClientRect = () => ({ ...bounds });
    const opening = h.context.showLinkedFigurePreview(link, routeArticle, '1', h.g, false, () => {}, h.g.current);
    const box = h.context.document.body.children.at(-1);
    // Chromium can deliver the scroll that exposed the link just after pointerenter.
    h.context.window.dispatchEvent(new Event('scroll'));
    await opening;
    assert.equal(h.decodes.length, 1);
    assert.ok(h.context.document.body.children.includes(box));
    bounds[axis] -= 40;
    h.context.window.dispatchEvent(new Event('scroll'));
    assert.ok(!h.context.document.body.children.includes(box));
    h.navigation.clear();
  }
});

test('crossing a diagram link skips the read unless the pointer reaches the preview or returns', async () => {
  for (const destination of ['away', 'preview', 'link']) {
    const h = linkedPreviewHarness();
    let close;
    Object.assign(h.context, {
      innerWidth: 1280, innerHeight: 800, delay: async () => {},
      setTimeout(callback) { close = callback; return 1; },
      clearTimeout() { close = null; },
    });
    h.context.document.addEventListener = () => {};
    const link = new ArticleMediaNode('a');
    link.closest = () => null;
    link.getBoundingClientRect = () => ({ top: 220, bottom: 250, right: 220, left: 120, width: 100 });
    const opening = h.context.showLinkedFigurePreview(link, routeArticle, '1', h.g, false, () => {}, h.g.current);
    const box = h.context.document.body.children.at(-1);
    link.dispatch('pointerleave');
    await new Promise(setImmediate);
    assert.equal(h.reads.length, 0);
    if (destination === 'away') close();
    else (destination === 'preview' ? box : link).dispatch('pointerenter');
    await opening;
    assert.equal(h.reads.length, destination === 'away' ? 0 : 1);
    assert.equal(h.decodes.length, h.reads.length);
    assert.equal(close, null);
    h.navigation.clear();
  }
});

test('reopening a diagram revalidates access and reuses only the same placed image and revision', async () => {
  const h = linkedPreviewHarness();
  const [first] = (await h.open()).children;
  assert.equal(first.tagName, 'canvas');
  h.image.url = mediaURL('second');
  assert.equal((await h.open()).children[0], first);
  assert.equal(h.reads.length, 2);
  assert.equal(h.decodes.length, 1);
  h.image.content_sha256 = 'b'.repeat(64);
  assert.notEqual((await h.open()).children[0], first);
  h.article.view_revision = 'view-2';
  await h.open();
  assert.equal(h.decodes.length, 3);
  h.response.data.configuration.region = 'CA';
  assert.match((await h.open()).textContent, /unavailable/);
  h.response.data.configuration.region = 'US';
  h.response.status = 403;
  assert.match((await h.open()).textContent, /unavailable/);
  assert.equal(h.decodes.length, 3);
});

test('linked diagram failures retry once with a fresh placement, a raster or the interrupted URL', async () => {
  for (const status of [200, 404, 502, 403]) {
    const h = linkedPreviewHarness();
    h.context.performance.getEntriesByName = () => [{ responseStatus: status, contentType: 'image/svg+xml' }];
    h.decode = () => {
      if (h.decodes.length === 1) {
        h.image.url = mediaURL('renewed');
        throw new Error('fixture image unavailable');
      }
    };
    const body = await h.open();
    assert.equal(h.reads.length, status === 404 ? 2 : 1);
    if (status === 403) {
      assert.equal(h.decodes.length, 1);
      assert.match(body.textContent, /unavailable/);
    } else {
      const retry = { 200: 'first?format=raster', 404: 'renewed', 502: 'first' }[status];
      assert.deepEqual(h.decodes, ['first', retry].map(token => 'https://cars.example' + mediaURL(token)));
      assert.equal(body.children[0].tagName, 'canvas');
    }
  }
});

test('closing a linked diagram cancels recovery and prevents caching its late image', async () => {
  const h = linkedPreviewHarness();
  h.context.performance.getEntriesByName = () => [{ responseStatus: 404 }];
  h.decode = () => { h.close(); throw new Error('closed'); };
  assert.equal((await h.open()).children.length, 0);
  assert.equal(h.reads.length, 1);
  h.decode = undefined;
  assert.equal((await h.open()).children[0].tagName, 'canvas');
  assert.equal(h.decodes.length, 2);
});

test('an authored link is inert after its vehicle or session changes', () => {
  for (const change of ['region', 'sign-out', 'account']) {
    const h = articleMediaHarness({
      session: { state: { authenticated: true, mode: 'firebase', csrf: 'first' } },
      vehicle: { id: routeConfiguration, region: 'US' },
      scope: () => ({ configuration_id: h.context.vehicle.id, region: h.context.vehicle.region }),
      openArticle() { assert.fail('stale link opened an article'); },
    });
    const source = h.content(mediaArticle([
      { type: 'link', text: 'Related procedure', target_article_id: '11111111-1111-4111-8111-111111111111' },
    ]));
    const [link] = mediaDescendants(source, 'a');
    if (change === 'region') h.context.vehicle.region = 'CA';
    else if (change === 'sign-out') h.context.session.state.authenticated = false;
    else h.context.session.state.csrf = 'second';
    link.dispatch('click', { button: 0, preventDefault() {} });
  }
});

test('an inline article reference preserves its sentence and the authorized demo scope', () => {
  const target = '11111111-1111-4111-8111-111111111111';
  const calls = [];
  for (const openDemo of [false, true]) {
    const h = articleMediaHarness({
      openDemo, session: { state: { authenticated: false, mode: 'firebase' } },
      vehicle: { id: routeConfiguration, region: 'US' },
      location: { origin: 'https://cars.example' },
      scope: () => ({ configuration_id: h.context.vehicle.id, region: h.context.vehicle.region }),
      openArticle(id) { calls.push(id); },
    });
    const label = 'Cover Removal';
    const text = `Refer to ${label}.`;
    const article_links = [{ label, target_article_id: target }];
    const root = h.content(mediaArticle([
      { type: 'paragraph', text, article_links },
      { type: 'ordered_list', items: [{ text, article_links, number: 8 }] },
      { type: 'paragraph', text: `${label} and ${label}`, article_links },
    ]));
    const links = mediaDescendants(root, 'a');
    assert.equal(links.length, openDemo ? 2 : 0);
    const list = mediaDescendants(root, 'li')[0];
    assert.equal(list.textContent, text);
    assert.equal(list.getAttribute('value'), '8');
    if (openDemo) {
      assert.deepEqual(links.map(link => link.textContent), [label, label]);
      const url = new URL(links[1].href, h.context.location.origin);
      assert.equal(url.searchParams.get('demo'), '1');
      assert.equal(url.searchParams.get('configuration'), routeConfiguration);
      assert.equal(url.searchParams.get('article'), target);
      links[1].dispatch('click', { button: 0, preventDefault() {} });
      h.context.vehicle.region = 'CA';
      links[0].dispatch('click', { button: 0, preventDefault() {} });
    }
  }
  assert.deepEqual(calls, [target]);
});

function warmFigureHarness({ count = 7, origin = 'canonical', repeated = false } = {}) {
  const timeout = deferredAuthOperation(), printed = [];
  const timers = new Map();
  let timerID = 0;
  const window = Object.assign(new EventTarget(), { print() { printed.push(true); } });
  const h = articleMediaHarness({
    session: { state: { authenticated: true, mode: 'firebase' } }, window,
    setTimeout(callback, ms) {
      assert.equal(ms, 2_000);
      timers.set(++timerID, callback);
      return timerID;
    },
    clearTimeout(id) { timers.delete(id); },
    delay(ms, signal) {
      assert.equal(ms, 15_000);
      signal.addEventListener('abort', () => timeout.reject(signal.reason), { once: true });
      return timeout.promise;
    },
  });
  h.context.viewGeneration = h.g;
  const assets = Array.from({ length: count }, (_, index) => ({ id: `figure-${index}`, url: mediaURL(repeated ? 'repeat' : index) }));
  const blocks = assets.map(({ id }) => ({ type: 'image', asset_id: id }));
  const content = h.render(mediaArticle(blocks, assets, { content_origin: origin }));
  const images = mediaDescendants(content, 'img');
  h.context.document.querySelector = selector => {
    assert.equal(selector, '.figure-viewer[open]');
    return null;
  };
  runInNewContext(appSection('async function printArticle()', 'window.addEventListener("popstate"'), h.context);
  return { ...h, window, timeout, printed, images, timers };
}

function tracePrintHarness(count, contextFor = canvas => ({ drawImage(...args) { canvas.drawn = args; } })) {
  const h = warmFigureHarness({ count });
  const entries = new Map(), canvases = [];
  const trace = { serverTiming: [{ name: 'workshop-figure-trace' }] };
  for (const [index, img] of h.images.entries()) {
    // A retained drawing can still display a previously issued URL.
    img.currentSrc = new URL(mediaURL('loaded-' + index), h.context.location.origin).href;
    img.complete = true;
    img.naturalWidth = 1200;
    img.naturalHeight = 750;
    img.alt = 'Illustration ' + (index + 1);
    img.dispatch('load');
    entries.set(img.currentSrc, [trace]);
  }
  h.context.performance = { getEntriesByName: (url, type) => type === 'resource' ? entries.get(url) || [] : [] };
  const create = h.context.document.createElement;
  h.context.document.createElement = tag => {
    const node = create(tag);
    if (tag === 'canvas') {
      canvases.push(node);
      node.getContext = type => {
        const ctx = type === '2d' && contextFor(node);
        if (!ctx) return null;
        return {
          getImageData(...bounds) { return { bounds }; },
          putImageData(pixels, x, y) { node.written = [pixels.bounds, x, y]; },
          ...ctx,
        };
      };
    }
    return node;
  };
  return { ...h, entries, trace, canvases, beforePrint: () => h.window.dispatchEvent(new Event('beforeprint')) };
}

test('article print draws only the latest successful traces at full size beside their original images', () => {
  const { images, entries, trace, canvases, beforePrint } = tracePrintHarness(8);
  const svg = { contentType: 'image/svg+xml', serverTiming: [{ name: 'workshop-figure-svg' }] };
  const raster = { contentType: 'image/png' };
  const transfers = [
    [raster, { ...trace, responseStatus: 200 }], [trace], [svg], [raster],
    [trace, svg], [{ ...trace, responseStatus: 503 }], [{ ...trace, responseStatus: 0 }], [],
  ];
  for (const [index, img] of images.entries()) entries.set(img.currentSrc, transfers[index]);
  const originals = images.map(img => img.src);
  assert.equal(canvases.length, 0);
  beforePrint();
  beforePrint();
  assert.equal(canvases.length, 2);
  for (const [index, canvas] of canvases.entries()) {
    const img = images[index];
    assert.equal(img.previousElementSibling, canvas);
    assert.equal(canvas.className, 'print-trace');
    assert.equal(canvas.getAttribute('role'), 'img');
    assert.equal(canvas.getAttribute('aria-label'), img.alt);
    assert.deepEqual([canvas.width, canvas.height], [img.naturalWidth, img.naturalHeight]);
    assert.deepEqual(canvas.drawn, [img, 0, 0]);
    assert.deepEqual(canvas.written, [[0, 0, img.naturalWidth, img.naturalHeight], 0, 0]);
  }
  assert.ok(images.every(img => img.isConnected));
  assert.deepEqual(images.map(img => img.src), originals);
});

test('print skips traces for a nonprintable or incomplete article, an empty viewer and missing timing data', () => {
  const { context, images, canvases, beforePrint } = tracePrintHarness(2);
  context.document.body.dataset.printable = 'false';
  beforePrint();
  context.document.body.dataset.printable = 'true';
  context.document.querySelector = () => new ArticleMediaNode('dialog');
  beforePrint();
  context.document.querySelector = () => null;
  images[1].complete = false;
  beforePrint();
  images[1].complete = true;
  context.performance = {};
  beforePrint();
  assert.equal(canvases.length, 0);
});

test('viewer print converts only the open trace even when another drawing is pending', () => {
  const { context, images, canvases, beforePrint, window } = tracePrintHarness(3);
  const viewer = new ArticleMediaNode('dialog');
  const placement = new ArticleMediaNode('div');
  context.document.body.append(viewer);
  context.document.querySelector = () => viewer;
  viewer.append(placement);
  const [hidden, selected, pending] = images;
  placement.append(selected);
  for (const [index, complete] of [false, true].entries()) {
    pending.complete = complete;
    beforePrint();
    beforePrint();
    assert.equal(canvases.length, index + 1);
    const canvas = canvases.at(-1);
    assert.equal(selected.previousElementSibling, canvas);
    assert.deepEqual(canvas.drawn, [selected, 0, 0]);
    assert.equal(hidden.previousElementSibling, null);
    assert.equal(pending.previousElementSibling, null);
    window.dispatchEvent(new Event('afterprint'));
    window.dispatchEvent(new Event('afterprint'));
    assert.deepEqual(placement.children, [selected]);
    assert.deepEqual([canvas.width, canvas.height], [0, 0]);
  }
});

test('trace printing caps each side and fits whole drawings within the shared pixel budget', () => {
  const sizes = [[8193, 1], [1, 8193], [4001, 4000], [8192, 1000], [8000, 1000], [7808, 1000], [1, 1]];
  const { images, canvases, beforePrint } = tracePrintHarness(sizes.length);
  for (const [index, img] of images.entries()) [img.naturalWidth, img.naturalHeight] = sizes[index];
  beforePrint();
  assert.deepEqual(canvases.map(canvas => [canvas.width, canvas.height]), [[8192, 1000], [7808, 1000]]);
});

test('compact wiring sheets fit a longer print job and still stop at the shared ceiling', () => {
  const { images, canvases, beforePrint } = tracePrintHarness(17);
  for (const img of images) {
    img.naturalWidth = 1250;
    img.naturalHeight = 1000;
  }
  beforePrint();
  assert.equal(canvases.length, 16);
  for (const img of images.slice(0, 16)) {
    const canvas = img.previousElementSibling;
    assert.deepEqual(canvas.written, [[0, 0, 1250, 1000], 0, 0]);
  }
  assert.ok(images.at(-1).isConnected);
});

test('failed trace canvases release their storage and leave the remaining drawings printable', () => {
  const contexts = [
    null,
    { drawImage() { throw new Error('decode failed'); } },
    { drawImage() {}, isContextLost: () => true },
    { drawImage() {}, getImageData() { throw new Error('readback failed'); } },
    { drawImage() {} },
  ];
  const { images, canvases, beforePrint } = tracePrintHarness(contexts.length, () => contexts.shift());
  beforePrint();
  assert.equal(canvases.length, 5);
  for (const canvas of canvases.slice(0, 4)) {
    assert.equal(canvas.parentNode, null);
    assert.deepEqual([canvas.width, canvas.height], [0, 0]);
  }
  assert.ok(images.every(img => img.isConnected));
  assert.equal(images[4].previousElementSibling, canvases[4]);
});

test('trace canvases are detached and zeroed after printing, navigating away or replacing the article', () => {
  for (const finish of ['afterprint', 'navigate', 'rerender']) {
    const h = tracePrintHarness(2);
    h.beforePrint();
    assert.equal(h.canvases.length, 2);
    if (finish === 'afterprint') h.window.dispatchEvent(new Event('afterprint'));
    else if (finish === 'navigate') h.navigation.clear();
    else h.render(mediaArticle([{ type: 'paragraph', text: 'New procedure' }], [], { view_revision: 'new' }));
    for (const canvas of h.canvases) {
      assert.equal(canvas.parentNode, null, finish);
      assert.deepEqual([canvas.width, canvas.height], [0, 0], finish);
    }
    h.beforePrint();
    assert.equal(h.canvases.length, finish === 'afterprint' ? 4 : 2, finish);
  }
});

test('leaving the reader cancels pending drawings and keeps completed ones intact', () => {
  for (const count of [6, 7]) {
    const h = warmFigureHarness({ count });
    const [loaded, ...pending] = h.images;
    const url = loaded.src;
    loaded.complete = true;
    assert.ok(pending.every(img => img.src));
    h.navigation.clear();
    h.context.resetReaderContent();
    assert.equal(loaded.src, url);
    assert.ok(pending.every(img => !img.src));
    assert.ok(h.images.every(img => !img.isConnected));
  }

  const legacy = articleMediaHarness();
  const content = legacy.render(mediaArticle([], [], {
    steps: [{ action: 'Check the relay.', images: [{ id: 'relay', url: mediaURL('relay') }] }],
  }));
  const [img] = mediaDescendants(content, 'img');
  assert.ok(img.src);
  legacy.context.clearProtected();
  assert.ok(!img.src);
});

function viewportHarness(count = 6) {
  const observers = [];
  const h = articleMediaHarness({
    session: { state: { mode: 'firebase', authenticated: true } },
    IntersectionObserver: class {
      constructor(callback, options) {
        this.callback = callback;
        this.options = options;
        this.targets = new Set();
        observers.push(this);
      }
      observe(img) { this.targets.add(img); }
      unobserve(img) { this.targets.delete(img); }
      disconnect() { this.targets.clear(); }
      enter(target) { this.callback([{ target, isIntersecting: true, boundingClientRect: { top: 0 } }]); }
    },
    setTimeout: () => 1,
  });
  const assets = Array.from({ length: count }, (_, i) => ({
    id: 'part-' + i, url: mediaURL('part-' + i), raster_dimensions: { width: 638, height: 435 },
  }));
  const root = h.render(mediaArticle(assets.map(a => ({ type: 'image', asset_id: a.id })), assets));
  const images = mediaDescendants(root, 'img');
  return {
    ...h, images, view: runInNewContext('deferredArticleFigures', h.context),
    near: observers.find(o => o.options?.rootMargin),
    visible: observers.find(o => !o.options?.rootMargin),
  };
}

test('viewport queue reserves the original dimensions and starts only requested drawings', () => {
  for (const count of [3, 6, 9]) {
    const { images, near, visible, context, view } = viewportHarness(count);
    const [first, second, third] = images;
    assert.ok(first.src.endsWith(mediaURL('part-0')));
    assert.ok(images.slice(1).every(img => !img.src && img.width === 638 && img.height === 435));
    assert.equal(near.targets.size, count - 1);
    near.enter(second);
    assert.ok(second.src.endsWith(mediaURL('part-1')));
    assert.equal(near.targets.has(second), false);
    assert.ok(!third.src);
    visible.enter(third);
    assert.ok(third.src.endsWith(mediaURL('part-2')));
    context.releaseArticleFigures(view);
    assert.ok(images.every(img => img.src && img.loading !== 'lazy'));
    assert.equal(near.targets.size, 0);
  }
  assert.ok(viewportHarness(2).images.every(img => img.src));
});

test('viewport queue honors previews, renewed URLs, and navigation away from a drawing', () => {
  const { context, images, view, near, navigation } = viewportHarness();
  const [, preview, renewed, abandoned] = images;
  context.watchVisibleFigure(preview)();
  assert.ok(preview.src.endsWith(mediaURL('part-1')));
  assert.equal(preview.loading, 'eager');
  view.imagesRefreshedAt = 0;
  renewed.complete = true; // An img without a src reports complete before its first request.
  const fresh = new Map([['part-2', { url: mediaURL('fresh') }]]);
  assert.ok(context.refreshPendingFigures(view, fresh, preview));
  assert.ok(!renewed.src);
  near.enter(renewed);
  assert.ok(renewed.src.endsWith(mediaURL('fresh')));
  navigation.clear();
  near.enter(abandoned);
  assert.ok(!abandoned.src);
  assert.equal(near.targets.size, 0);
});

test('a verified reader refocus refreshes queued drawings before preview and print without restarting downloads', async () => {
  const h = viewportHarness(7);
  const { context, images, near, view } = h;
  const [decoded, downloading, preview, print] = images;
  const configuration = { id: routeConfiguration, region: 'US' };
  const article = {
    ...context.currentArticle,
    images: context.currentArticle.images.map(image => ({ ...image, url: mediaURL('fresh-' + image.id) })),
  };
  let reads = 0;
  context.session.matchesCurrentSession = async () => true;
  Object.assign(context, {
    vehicle: configuration,
    scope: () => ({ configuration_id: configuration.id, region: configuration.region }),
    Date: { now: () => Date.now() + 301_000 },
    renderPurchase() {},
    show(id) { h.nodes.get('reader').hidden = id !== 'reader'; },
    async requestArticleJSON() {
      reads++;
      return { status: 200, data: { configuration, article } };
    },
  });
  runInNewContext(appSection('let lifecycleCheck = null;', 'window.addEventListener("pageshow"'), context);
  decoded.style.removeProperty = () => {};
  decoded.complete = true;
  decoded.naturalWidth = 638;
  decoded.dispatch('load');
  near.enter(downloading);
  await context.recheckReader(h.g);

  assert.equal(context.currentArticle, article);
  assert.ok(decoded.src.endsWith(mediaURL('part-0')));
  assert.ok(downloading.src.endsWith(mediaURL('part-1')));
  assert.ok(images.slice(2).every(img => !img.src));
  context.watchVisibleFigure(preview)();
  assert.ok(preview.src.endsWith(mediaURL('fresh-part-2')));
  context.releaseArticleFigures(view);
  assert.ok(print.src.endsWith(mediaURL('fresh-part-3')));
  assert.equal(reads, 1);
});

test('queued drawings ignore missing fitment, a different vehicle or region, and external URLs', () => {
  const { context, g, images, near, view } = viewportHarness();
  const vehicle = { id: routeConfiguration, region: 'US' };
  context.vehicle = vehicle;
  view.imagesRefreshedAt = 0;
  const article = {
    ...context.currentArticle,
    images: context.currentArticle.images.map(image => ({ ...image, url: mediaURL('other-' + image.id) })),
  };
  for (const configuration of [undefined, { ...vehicle, id: previousConfiguration }, { ...vehicle, region: 'CA' }])
    context.renderArticle(article, g, { configuration });
  near.enter(images[1]);
  assert.ok(images[1].src.endsWith(mediaURL('part-1')));
  article.images[2].url = 'https://other.example' + mediaURL('external');
  context.renderArticle(article, g, { configuration: vehicle });
  near.enter(images[2]);
  assert.ok(images[2].src.endsWith(mediaURL('part-2')));
  near.enter(images[3]);
  assert.ok(images[3].src.endsWith(mediaURL('other-part-3')));
});

test('viewport queue measures signed media lifetime from issue through a late preview', () => {
  const { context, images, near } = viewportHarness();
  const time = Date.now();
  context.Date = { now: () => time + 301_000 };
  const requests = [];
  context.renewMedia = (g, img, reason) => requests.push([img, reason]);
  const target = images[4];
  near.enter(target);
  assert.equal(requests.length, 0);
  const stop = context.watchVisibleFigure(target);
  assert.deepEqual(requests, [[target, 'expiry']]);
  stop();
  context.watchVisibleFigure(target)();
  assert.equal(requests.length, 1);
});

test('large paid documents eagerly load the first figure and keep placeholders until decode', () => {
  for (const origin of ['canonical', 'source']) {
    const h = warmFigureHarness({ origin });
    assert.equal(h.images[0].loading, 'eager');
    assert.ok(h.images.slice(1).every(image => image.loading === 'lazy'));
    assert.ok(h.images.every(image => image.src && Object.hasOwn(image.dataset, 'figurePending')));
    h.images[0].dispatch('load');
    assert.equal(Object.hasOwn(h.images[0].dataset, 'figurePending'), false);
    assert.ok(Object.hasOwn(h.images[1].dataset, 'figurePending'));
    h.window.dispatchEvent(new Event('beforeprint'));
    assert.ok(h.images.every(image => image.loading === 'eager'));
  }
  for (const options of [{ count: 6 }, { repeated: true }]) {
    const h = warmFigureHarness(options);
    assert.ok(h.images.every(image => image.src && image.loading !== 'lazy' && !Object.hasOwn(image.dataset, 'figurePending')));
  }
});

test('print shortcuts wait for every illustration and leave ready articles to the browser', async () => {
  for (const modifier of ['ctrlKey', 'metaKey']) {
    const h = warmFigureHarness();
    const shortcut = (overrides = {}) => h.window.dispatchEvent(Object.assign(
      new Event('keydown', { cancelable: true }), { key: 'p', [modifier]: true }, overrides,
    ));
    assert.ok(shortcut({ shiftKey: true }));
    assert.ok(shortcut({ altKey: true }));
    assert.ok(shortcut({ key: 's' }));
    assert.ok(h.images.some(img => img.loading === 'lazy'));
    assert.equal(shortcut(), false);
    assert.equal(shortcut({ repeat: true }), false);
    assert.ok(h.images.every(img => img.loading === 'eager'));
    assert.deepEqual(h.printed, []);
    for (const img of h.images) {
      img.complete = true;
      img.naturalWidth = 200;
      img.dispatch('load');
    }
    await new Promise(setImmediate);
    assert.deepEqual(h.printed, [true]);
    assert.ok(shortcut());
    h.window.dispatchEvent(new Event('beforeprint'));
    assert.equal(h.nodes.get('reader').dataset.printIncomplete, undefined);
  }
});

test('native print handles incomplete articles separately from an open illustration', async () => {
  const h = warmFigureHarness();
  const reader = h.nodes.get('reader');
  let viewer = new ArticleMediaNode('dialog');
  h.context.document.querySelector = () => viewer;
  const urls = h.images.map(img => img.src);
  h.images[1].currentSrc = urls[1];
  h.images[2].complete = true;
  h.window.dispatchEvent(new Event('beforeprint'));
  assert.equal(reader.dataset.printIncomplete, undefined);
  assert.deepEqual(h.images.slice(0, 3).map(img => img.src), urls.slice(0, 3));
  assert.ok(h.images.slice(3).every(img => !img.src));
  h.images[3].src = mediaURL('renewed');
  h.window.dispatchEvent(new Event('afterprint'));
  urls[3] = mediaURL('renewed');
  assert.deepEqual(h.images.map(img => img.src), urls);
  assert.ok(h.window.dispatchEvent(Object.assign(new Event('keydown', { cancelable: true }), { key: 'p', ctrlKey: true })));
  viewer = null;
  h.window.dispatchEvent(new Event('beforeprint'));
  assert.equal(reader.dataset.printIncomplete, '');
  assert.ok(h.images.every(img => img.loading === 'eager'));
  h.window.dispatchEvent(new Event('afterprint'));
  assert.equal(reader.dataset.printIncomplete, undefined);
  const pending = h.context.printArticle();
  viewer = new ArticleMediaNode('dialog');
  for (const img of h.images) {
    img.complete = true;
    img.naturalWidth = 200;
    img.dispatch('load');
  }
  await pending;
  assert.deepEqual(h.printed, []);
});

test('reader Print releases offscreen images and blocks printing when a requested illustration fails', async () => {
  for (const finish of ['loaded', 'renewed', 'marked unavailable', 'timeout', 'navigate', 'rerender']) {
    const h = warmFigureHarness();
    if (finish === 'renewed') h.images[0].complete = true;
    const printing = h.context.printArticle();
    assert.ok(h.images.every(image => image.loading === 'eager'), finish);
    assert.deepEqual(h.printed, [], finish);
    assert.match(h.nodes.get('print-status').textContent, /Loading illustrations/, finish);
    if (finish === 'navigate') h.navigation.clear();
    else if (finish === 'rerender') h.render(mediaArticle([{ type: 'paragraph', text: 'Another article' }], [],
      { view_revision: 'new-projection' }));
    else if (finish === 'timeout') h.timeout.resolve();
    else {
      if (finish === 'renewed') {
        await new Promise(setImmediate);
        assert.deepEqual(h.printed, []);
        assert.match(h.nodes.get('print-status').textContent, /Loading illustrations/);
      }
      for (const [index, image] of h.images.entries()) {
        image.complete = true;
        if (index === 0 && finish === 'marked unavailable') h.context.showUnavailableImage(image);
        else {
          image.naturalWidth = 200;
          image.dispatch('load');
        }
      }
    }
    await printing;
    assert.equal(h.timers.size, 0, finish);
    const ready = ['loaded', 'renewed'].includes(finish);
    assert.deepEqual(h.printed, ready ? [true] : [], finish);
    if (finish !== 'navigate') assert.equal(h.nodes.get('print-status').hidden, ready || finish === 'rerender', finish);
  }
});

test('a failed SVG decode requests the original once and Print waits for that image', async () => {
  for (const metadata of [
    { contentType: 'image/svg+xml', responseStatus: 200 },
    { serverTiming: [{ name: 'workshop-figure-svg' }] },
  ]) {
    const h = warmFigureHarness({ count: 1 });
    const [img] = h.images;
    const url = img.src;
    h.context.performance = { getEntriesByName: () => [metadata] };
    if (metadata.serverTiming) img.dataset.replacement = '1';
    const printing = h.context.printArticle();
    img.dispatch('error', { isTrusted: true });
    assert.equal(img.src, url + '?format=raster');
    assert.deepEqual(h.printed, []);
    img.complete = true;
    img.naturalWidth = 300;
    img.dispatch('load');
    await printing;
    assert.deepEqual(h.printed, [true]);
  }
});

test('the failed raster retry leaves a placeholder and prevents a later incomplete print', async () => {
  const h = warmFigureHarness({ count: 1 });
  const [img] = h.images;
  const url = img.src;
  h.context.performance = { getEntriesByName: () => [{ contentType: 'image/svg+xml', responseStatus: 200 }] };
  img.dispatch('error', { isTrusted: true });
  assert.equal(img.src, url + '?format=raster');
  img.dispatch('error', { isTrusted: true });
  assert.equal(img.isConnected, false);
  assert.match(h.nodes.get('article-content').textContent, /Illustration unavailable/);
  await h.context.printArticle();
  assert.deepEqual(h.printed, []);
  assert.match(h.nodes.get('print-status').textContent, /illustrations are still unavailable/);
});

test('printing renews only unfinished figures after a quiet interval', async () => {
  const h = warmFigureHarness();
  const renewals = [];
  h.context.renewMedia = (g, image, cause) => {
    assert.equal(g, h.g);
    assert.equal(cause, 'timeout');
    renewals.push(image);
  };
  const printing = h.context.printArticle();
  const first = [...h.timers.keys()][0];
  const [stalled, replacing, ...loaded] = h.images;
  replacing.dataset.replacement = '1';
  for (const image of loaded) {
    image.complete = true;
    image.naturalWidth = 200;
    image.dispatch('load');
  }
  assert.equal(h.timers.has(first), false);
  const [[idle, delayed]] = h.timers;
  h.timers.delete(idle);
  delayed();
  assert.deepEqual(renewals, [stalled]);
  assert.deepEqual(h.printed, []);
  for (const image of [stalled, replacing]) {
    image.complete = true;
    image.naturalWidth = 200;
    image.dispatch('load');
  }
  await printing;
  assert.equal(h.timers.size, 0);
  assert.deepEqual(h.printed, [true]);
});

test('reader refocus verifies the selected article and account before restoring focus and printing', async () => {
  const configuration = { id: routeConfiguration, region: 'US' };
  const article = mediaArticle([{ type: 'paragraph', text: 'Authorized article' }], [], {
    id: routeArticle,
    content_origin: 'canonical',
    source_review: { available: true, url: `/v1/catalog/vehicles/v/articles/${routeArticle}/source?source_revision_id=${routeOrder}` },
  });
  const account = deferredAuthOperation(), detail = deferredAuthOperation();
  const calls = [];
  const h = articleMediaHarness({
    vehicle: configuration,
    scope: () => ({ configuration_id: configuration.id, region: configuration.region }),
    session: { state: { authenticated: true, mode: 'firebase' }, matchesCurrentSession: () => {
      calls.push('session'); return account.promise;
    } },
    requestArticleJSON(path, options) {
      assert.equal(path, `/v1/catalog/vehicles/v/articles/${routeArticle}?region=US`);
      assert.equal(options.signal, h.g.signal);
      assert.equal(options.retainedReaderSession, true);
      calls.push('article'); return detail.promise;
    },
    renderPurchase() {},
    show(id) { h.nodes.get('reader').hidden = id !== 'reader'; },
  });
  h.context.document.visibilityState = 'visible';
  const content = h.render(article), main = content.children[0];
  const focusTarget = h.nodes.get('print');
  h.nodes.get('reader').append(focusTarget);
  focusTarget.focus = () => {
    if (focusTarget.disabled) return;
    focusTarget.focusCalls = (focusTarget.focusCalls || 0) + 1;
    h.context.document.activeElement = focusTarget;
  };
  h.context.document.activeElement = focusTarget;
  runInNewContext(appSection('let lifecycleCheck = null;', 'window.addEventListener("pageshow"'), h.context);
  const checked = h.context.recheckReader(h.g);
  assert.deepEqual(calls, ['article']);
  assert.equal(h.nodes.get('reader').hidden, true);
  assert.equal(h.context.document.body.dataset.printable, 'false');
  h.context.document.activeElement = h.context.document.body;
  detail.resolve({ status: 200, data: { configuration, article } });
  await new Promise(setImmediate);
  assert.deepEqual(calls, ['article', 'session']);
  assert.equal(h.nodes.get('reader').hidden, true);
  account.resolve(true);
  await checked;
  assert.equal(h.nodes.get('reader').hidden, false);
  assert.equal(h.context.document.body.dataset.printable, 'true');
  assert.equal(content.children[0], main);
  assert.equal(h.context.document.activeElement, focusTarget);
  assert.equal(focusTarget.disabled, false);
  assert.equal(focusTarget.focusCalls, 1);
});

test('opening My vehicles hides the previous purchase panel while Library is loading', async () => {
  const response = deferredAuthOperation();
  const h = articleMediaHarness({
    session: { state: { authenticated: true } }, validLibrary, clearReader() {},
    requestJSON: () => response.promise,
  });
  const purchase = h.nodes.get('purchase');
  purchase.hidden = false;
  runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
  const opening = h.context.library(h.g);
  assert.equal(purchase.hidden, true);
  response.resolve({ version: 'v1', next_cursor: null, items: [] });
  await opening;
  assert.equal(purchase.hidden, true);
});

test('a bundled first Library page is used only for the current signed-in route', async () => {
  const card = { configuration_id: routeConfiguration, library_item_id: routeOrder, label: 'Exact owned vehicle',
    region: 'US', access_state: 'viewable', granted_at: '2026-11-16T00:00:00Z' };
  const first = { version: 'v1', next_cursor: 'more', items: [card] };
  for (const scenario of ['valid', 'legacy', 'invalid', 'navigated', 'signed-out']) {
    const pending = deferredAuthOperation(), requests = [];
    const h = articleMediaHarness({
      session: { state: { authenticated: scenario !== 'signed-out' } }, validLibrary, clearReader() {},
      requestJSON: async path => { requests.push(path); return first; },
    });
    runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
    const opening = h.context.library(h.g, false, { initialAccountCheck: pending.promise });
    if (scenario === 'navigated') h.navigation.next();
    const bundled = scenario === 'invalid' ? { ...first, items: [{ ...card, region: '' }] }
      : scenario === 'legacy' ? undefined : first;
    pending.resolve(bundled);
    await opening;
    assert.deepEqual(requests, ['legacy', 'invalid'].includes(scenario) ? ['/v1/workshop/library?limit=20'] : []);
    const list = h.nodes.get('library-items');
    if (['navigated', 'signed-out'].includes(scenario)) assert.equal(list.children.length, 0);
    else assert.match(list.children[0].textContent, /Exact owned vehicle \/ US/);
  }
});

test('Library Load more makes one cursor request and keeps prior cards mounted', async () => {
  const page = (items, next_cursor) => ({ version: 'v1', items, next_cursor });
  const row = (configuration_id, library_item_id, label, access_state = 'viewable') => ({
    configuration_id, library_item_id, label, access_state, region: 'US',
    granted_at: access_state === 'revoked' ? null : '2026-11-16T00:00:00Z',
  });
  const first = row(routeConfiguration, routeOrder, 'Vehicle on page one');
  const second = row('22222222-2222-4222-8222-222222222222',
    '33333333-3333-4333-8333-333333333333', 'Vehicle on page two', 'revoked');
  const pending = deferredAuthOperation(), calls = [];
  const h = articleMediaHarness({
    session: { state: { authenticated: true } }, validLibrary, clearReader() {},
    requestJSON(path) {
      calls.push(path);
      return calls.length === 1 ? Promise.resolve(page([first], 'page/2')) : pending.promise;
    },
  });
  runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
  const list = h.nodes.get('library-items'), more = h.nodes.get('library-more');
  await h.context.library(h.g);
  const originalCard = list.children[0];
  h.context.document.activeElement = more;
  const next = h.context.library(h.g, true);
  const duplicate = h.context.library(h.g, true);
  const busy = more.getAttribute('aria-disabled');
  pending.resolve(page([second], null));
  await Promise.all([next, duplicate]);
  assert.deepEqual(calls, ['/v1/workshop/library?limit=20', '/v1/workshop/library?limit=20&cursor=page%2F2']);
  assert.equal(busy, 'true');
  assert.equal(list.children[0], originalCard);
  assert.equal(list.children[1].children[0].focusCalls, 1);
  assert.match(list.children[1].textContent, /Vehicle on page two.*Access revoked/);
  assert.equal(mediaDescendants(list.children[1], 'button').length, 0);
  assert.equal(more.hidden, true);
  assert.equal(more.getAttribute('aria-disabled'), null);
});

test('an explicit Library open focuses and scrolls to the authorized cards after they render', async () => {
  const item = { configuration_id: routeConfiguration, library_item_id: routeOrder, label: 'Purchased engine',
    access_state: 'viewable', region: 'US', granted_at: '2026-11-16T00:00:00Z' };
  const h = articleMediaHarness({
    session: { state: { authenticated: true } }, validLibrary, clearReader() {},
    requestJSON: async () => ({ version: 'v1', next_cursor: null, items: [item] }),
  });
  const title = new ArticleMediaNode('h2');
  const scrolls = [];
  title.scrollIntoView = options => {
    assert.equal(h.nodes.get('library-items').children.length, 1);
    scrolls.push([options.behavior, options.block]);
  };
  h.nodes.set('library-title', title);
  runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
  await h.context.library(h.g);
  assert.equal(title.focusCalls ?? 0, 0);
  assert.deepEqual(scrolls, []);
  await h.context.library(h.navigation.next(), false, { focusOnShow: true });
  assert.equal(title.focusCalls, 1);
  assert.deepEqual(scrolls, [['instant', 'start']]);
});

test('a Library card retries the same exact vehicle and focuses its first article index', async () => {
  const item = { configuration_id: routeConfiguration, library_item_id: routeOrder, label: 'Purchased engine',
    access_state: 'viewable', region: 'CA', granted_at: '2026-11-16T00:00:00Z' };
  const attempts = [];
  const saved = [];
  let retryAction;
  const h = articleMediaHarness({
    session: { state: { authenticated: true } }, validLibrary, clearReader() {},
    history: { replaceState(state) { saved.push(state); } },
    names: ['year', 'make', 'model', 'configuration'], populate() {}, updateURL() {},
    requestJSON: async () => ({ version: 'v1', next_cursor: '', items: [item] }),
    async selectVehicle(_g, _article, { quoteMode, focusOnShow }) {
      attempts.push({ ...h.context.vehicle, quoteMode, focusOnShow });
      if (attempts.length === 1) throw Object.assign(new Error('Unavailable'), { status: 503 });
    },
    operation(work, retry) {
      retryAction = retry;
      return work(h.navigation.next()).catch(() => {});
    },
  });
  h.nodes.set('search', new ArticleMediaNode('input'));
  runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
  await h.context.library(h.g);
  h.nodes.get('library-items').children[0].children[2].dispatch('click');
  await new Promise(setImmediate);
  assert.equal(typeof retryAction, 'function');
  assert.equal(h.shows.at(-1), 'welcome');
  await retryAction();
  const expected = { id: item.configuration_id, region: item.region, engine: item.label,
    quoteMode: 'if-needed', focusOnShow: true };
  assert.deepEqual(attempts, [expected, expected]);
  assert.deepEqual(JSON.parse(JSON.stringify(saved)), [{ workshopLibrary: { visible: 1, selected: routeOrder } }]);
});

test('Library cards distinguish preparation review, temporary failure, and readable articles', async () => {
  const summaries = [
    ['preparing', 'CATALOG_PREPARATION_REVIEW', 'Some articles are currently unavailable.'],
    ['preparing', 'CATALOG_PREPARATION_UNAVAILABLE', 'Articles are temporarily unavailable.'],
    ['preparing', 'CATALOG_SOURCE_UNAVAILABLE', 'Articles are temporarily unavailable.'],
    ['preparing', '', 'Preparing articles'],
    ['viewable', '', 'Articles available'],
    ['viewable', 'CATALOG_PREPARATION_REVIEW', 'Articles available. Some service information may be missing.'],
    ['revoked', 'CATALOG_PREPARATION_UNAVAILABLE', 'Access revoked. Contact support.'],
  ];
  const h = articleMediaHarness({
    session: { state: { authenticated: true } }, validLibrary, clearReader() {},
    requestJSON: async () => ({ version: 'v1', next_cursor: '', items: summaries.map(([access_state, content_error_code], i) => ({
      configuration_id: routeConfiguration,
      library_item_id: String(i + 1) + '1111111-1111-4111-8111-111111111111',
      label: 'Fixture vehicle', region: 'US', access_state, content_error_code,
      granted_at: '2026-11-16T00:00:00Z',
    })) }),
  });
  runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
  await h.context.library(h.g);
  const cards = h.nodes.get('library-items').children;
  assert.deepEqual(cards.map(card => card.children[1].textContent), summaries.map(row => row[2]));
  assert.deepEqual(cards.map(card => mediaDescendants(card, 'button').length), [1, 1, 1, 1, 1, 1, 0]);
});

test('opening Library again clears the last empty result while waiting for a fresh page', async () => {
  const pending = deferredAuthOperation();
  const empty = { version: 'v1', next_cursor: '', items: [] };
  let reads = 0;
  const h = articleMediaHarness({
    session: { state: { authenticated: true } }, validLibrary, clearReader() {},
    requestJSON: () => ++reads === 1 ? Promise.resolve(empty) : pending.promise,
  });
  runInNewContext(appSection('async function library(', 'function clearReader('), h.context);
  await h.context.library(h.g);
  assert.match(h.nodes.get('library-message').textContent, /No vehicles purchased/);
  const reloading = h.context.library(h.navigation.next());
  assert.equal(h.nodes.get('library-message').textContent, '');
  const card = { library_item_id: routeOrder, configuration_id: routeConfiguration, region: 'US', label: 'New purchase',
    access_state: 'preparing', granted_at: '2026-11-16T00:00:00Z' };
  pending.resolve({ ...empty, items: [card] });
  await reloading;
  assert.match(h.nodes.get('library-items').textContent, /New purchase/);
});

test('clearing protected state also clears an earlier Library message and Load more cursor', () => {
  const h = articleMediaHarness();
  const more = h.nodes.get('library-more'), message = h.nodes.get('library-message');
  more.hidden = false;
  more.setAttribute('aria-disabled', 'true');
  message.textContent = 'No vehicles purchased yet.';
  h.context.libraryCursor = 'old-page';
  h.context.libraryPageRequest = Promise.resolve();
  h.context.clearProtected();
  assert.equal(h.context.libraryCursor, null);
  assert.equal(h.context.libraryPageRequest, null);
  assert.equal(more.hidden, true);
  assert.equal(more.getAttribute('aria-disabled'), null);
  assert.equal(message.textContent, '');
});

test('ordered bulletin scans use the page menu and never turn a mixed article into pages', () => {
  const h = articleMediaHarness();
  const menu = h.nodes.get('reader-sections');
  const images = ['first', 'last'].map(id => ({ id, url: mediaURL(id) }));
  const blocks = images.map(({ id }, index) => ({
    type: 'image', asset_id: id, caption: `Page ${index + 1} of 2`,
  }));
  const content = h.render(mediaArticle(blocks, images));
  assert.equal(menu.hidden, false);
  assert.equal(menu.getAttribute('aria-label'), 'Jump to page');
  assert.deepEqual(menu.children.map(node => node.textContent), ['Pages', 'Page 1 of 2', 'Page 2 of 2']);
  menu.selectedIndex = 2;
  menu.dispatch('change');
  assert.equal(content.children[1].focusCalls, 1);
  assert.equal(content.children[1].lastScroll.block, 'start');
  assert.equal(menu.selectedIndex, 0);

  for (const changed of [blocks.toReversed(), [...blocks, { type: 'paragraph', text: 'Check the seal.' }]]) {
    h.render(mediaArticle(changed, images, { view_revision: 'changed-' + changed.length }));
    assert.equal(menu.hidden, true);
    assert.ok(content.children.every(node => !node.dataset.page));
  }
  h.render(mediaArticle([{ type: 'heading', text: 'Inspection' }, { type: 'heading', text: 'Service' }],
    [], { view_revision: 'prose' }));
  assert.equal(menu.getAttribute('aria-label'), 'Jump to article section');
});

test('reader sections jump to top-level headings and clear on article replacement or access loss', () => {
  for (const openDemo of [false, true]) {
    const h = articleMediaHarness({ openDemo });
    const sections = h.nodes.get('reader-sections');
    const article = mediaArticle([
      { type: 'heading', text: ' Inspection ', level: 1 },
      { type: 'heading', text: 'Fasteners', level: 2 },
      { type: 'heading', text: '  ', level: 1 },
      { type: 'ordered_list', items: [{ blocks: [{ type: 'heading', text: 'Inside a list', level: 1 }] }] },
      { type: 'paragraph', text: 'Installation procedure' },
    ]);
    const content = h.render(article);
    assert.equal(sections.hidden, false);
    assert.deepEqual(sections.children.map(option => option.textContent), ['Sections', 'Inspection', 'Installation procedure']);
    sections.selectedIndex = 2;
    sections.dispatch('change');
    const heading = content.children.at(-1);
    assert.equal(heading.tabIndex, -1);
    assert.equal(heading.focusCalls, 1);
    assert.equal(heading.lastScroll.behavior, 'instant');
    assert.equal(heading.lastScroll.block, 'start');
    assert.equal(sections.selectedIndex, 0);

    h.render(mediaArticle([{ type: 'heading', text: 'Only section' }], [], { view_revision: 'view-2' }));
    assert.equal(sections.hidden, true);
    assert.equal(sections.children.length, 0);
    h.render(article);
    assert.equal(sections.hidden, false);
    h.context.clearProtected();
    assert.equal(sections.hidden, true);
    assert.equal(sections.children.length, 0);
  }
});

test('the retained Ford heading outline stays hierarchical in the reader', () => {
  const authoredLevels = [1, 2, 3, 3, 2, 3, 3];
  const blocks = authoredLevels.map((level, index) => ({ type: 'heading', level, text: `Section ${index + 1}` }));
  for (const content_origin of ['source', 'canonical']) {
    const content = articleMediaHarness().render(mediaArticle(blocks, [], { content_origin }));
    assert.deepEqual(mediaTags(content), ['h3', 'h4', 'h5', 'h5', 'h4', 'h5', 'h5']);
    assert.deepEqual(content.children.map(node => node.dataset.headingStyle), Array(7).fill('3'));
    assert.deepEqual(content.children.map(node => node.textContent), blocks.map(block => block.text));
  }
});

test('nested article headings share the document outline and preserve the associated figure', () => {
  const deep = { type: 'heading', level: 6, block_id: 'deep', text: 'Final checks' };
  const blocks = [
    { type: 'heading', level: 4, text: 'Components' },
    { type: 'ordered_list', items: [{ blocks: [{
      type: 'table',
      columns: [{ blocks: [{ type: 'heading', level: 1, text: 'Service instructions' }] }],
      rows: [{ cells: [{ blocks: [deep, { type: 'image', asset_id: 'drawing' }] }] }],
    }] }] },
  ];
  const images = [{ id: 'drawing', url: mediaURL('drawing') }];
  const h = articleMediaHarness();
  const published = h.render(mediaArticle(blocks, images, { content_origin: 'canonical' }));
  assert.deepEqual(mediaTags(published), ['h6', 'ol']);
  assert.deepEqual(mediaTags(mediaDescendants(published, 'th')[0]), ['h3']);
  const publishedCell = mediaDescendants(published, 'td')[0];
  assert.deepEqual(mediaTags(publishedCell), ['div', 'figure']);
  assert.equal(publishedCell.children[0].getAttribute('role'), 'heading');
  assert.equal(publishedCell.children[0].getAttribute('aria-level'), '8');
  assert.equal(publishedCell.children[0].dataset.headingStyle, '6');
  assert.deepEqual(mediaIDs(publishedCell), ['drawing']);
});

test('headings without an authored level use the reader base without changing known ranks', () => {
  const blocks = [
    { type: 'heading', text: 'Unnumbered heading' },
    { type: 'heading', level: 4, text: 'Authored section' },
    { type: 'heading', level: 6, text: 'Authored detail' },
    { type: 'heading', level: 99, text: 'Invalid heading level' },
  ];
  const h = articleMediaHarness();
  const published = h.render(mediaArticle(blocks, [], { content_origin: 'canonical' }));
  assert.deepEqual(mediaTags(published), ['h3', 'h3', 'h5', 'h3']);
});

test('heading and paragraph illustrations keep their order, alt text, and caption', () => {
  const h = articleMediaHarness();
  const content = h.content(mediaArticle([
    { type: 'heading', level: 3, text: 'Locate the bracket', images: [{ asset_id: 'valid', alt: 'Bracket location', caption: 'View from above' }] },
    { type: 'paragraph', text: 'Check the alignment mark.', images: [{ asset_id: 'valid', alt: 'Alignment mark' }] },
    { type: 'step', text: 'Remove the bracket.' },
  ], [{ asset_id: 'valid', url: '/v1/catalog/images/v2.inline' }]));
  assert.deepEqual(content.children.slice(0, 5).map(node => node.tagName), ['h3', 'figure', 'p', 'figure', 'section']);
  assert.equal(mediaDescendants(content.children[1], 'img')[0].alt, 'Bracket location');
  assert.equal(mediaDescendants(content.children[1], 'figcaption')[0].textContent, 'View from above');
  assert.equal(mediaDescendants(content.children[3], 'img')[0].alt, 'Alignment mark');
});

test('full-size inspection uses the loaded figure and yields its keyboard scroll area', () => {
  const h = articleMediaHarness();
  const content = h.content(mediaArticle([
    { type: 'image', asset_id: 'ready', alt: 'Bolt locations', caption: 'Bracket fasteners' },
    { type: 'image', status: 'unavailable', unavailable_reason: 'SOURCE_NOT_FOUND', caption: 'Missing view' },
  ], [{ id: 'ready', url: mediaURL('ready') }]));
  const [button] = mediaDescendants(content, 'button');
  assert.equal(mediaDescendants(content, 'button').length, 1);
  const [img] = mediaDescendants(content, 'img');
  const viewport = img.parentNode;
  const src = img.src;
  assert.equal(button.hidden, true);
  button.dispatch('click');
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  img.naturalWidth = 1100;
  img.dispatch('load');
  assert.equal(button.hidden, false);
  button.dispatch('click');
  assert.equal(button.getAttribute('aria-pressed'), 'true');
  assert.equal(viewport.getAttribute('tabindex'), '0');
  assert.equal(viewport.getAttribute('aria-label'), 'Bolt locations');
  assert.equal(img.src, src);
  assert.equal(img.parentNode, viewport);
  assert.equal(mediaDescendants(content, 'figcaption')[0].textContent, 'Bracket fasteners');
  viewport.scrollLeft = 105;
  button.dispatch('click');
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.equal(viewport.getAttribute('tabindex'), null);
  assert.equal(viewport.scrollLeft, 0);
  button.dispatch('click');
  img.dispatch('error');
  assert.equal(button.hidden, true);
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.equal(viewport.getAttribute('tabindex'), null);
  img.dispatch('load');
  h.navigation.clear();
  button.dispatch('click');
  assert.equal(button.getAttribute('aria-pressed'), 'false');
  assert.equal(img.src, src);
});

test('figure aliases keep the first available match and independent placement text', () => {
  const h = articleMediaHarness();
  const content = h.content(mediaArticle([
    { type: 'image', asset_id: 'shared', alt: 'First placement' },
    { type: 'table', rows: [[{ blocks: [{ type: 'image', asset_id: 'shared', alt: 'Nested placement' }] }]] },
  ], [
    { id: 'missing', asset_id: 'shared', status: 'unavailable' },
    { id: 'matched', image_id: 'shared', url: mediaURL('matched') },
    { id: 'shared', url: mediaURL('later') },
  ]));
  const images = mediaDescendants(content, 'img');
  assert.deepEqual(images.map(image => image.alt), ['First placement', 'Nested placement']);
  assert.deepEqual(images.map(image => image.src), Array(2).fill('https://cars.example' + mediaURL('matched')));
});

test('unavailable blocks hide internal reasons and preserve authored text', () => {
  const h = articleMediaHarness();
  const content = h.content(mediaArticle([{ type: 'unavailable', text: '', unavailable_reason: 'Wiring diagram pending source review' }]));
  assert.equal(content.textContent, 'Part of this article is unavailable.');
  const sourced = h.content(mediaArticle([{ type: 'unavailable', text: 'See the fuse diagram.', unavailable_reason: 'Hidden source reason' }]));
  assert.match(sourced.textContent, /See the fuse diagram/);
  assert.doesNotMatch(sourced.textContent, /Hidden source reason/);
});

test('article tab title clears when protected content is invalidated', () => {
  const h = articleMediaHarness();
  h.render(mediaArticle([{ type: 'paragraph', text: 'Check pump.' }]));
  assert.equal(h.context.document.title, 'Pump service | AutoData');
  h.context.clearProtected();
  assert.equal(h.context.document.title, 'AutoData — The workshop reference');
});

test('article tab title clears on catalog and library navigation', () => {
  const nodes = Object.fromEntries(['welcome', 'catalog', 'reader', 'library']
    .map(id => [id, { hidden: true }]));
  const context = { document: { title: 'Pump service | AutoData' }, $: id => nodes[id] };
  runInNewContext(appSection('function show(', 'function clearProtected('), context);
  context.show('catalog');
  assert.equal(context.document.title, 'AutoData — The workshop reference');
  assert.equal(nodes.catalog.hidden, false);
  assert.equal(nodes.library.hidden, true);
  context.document.title = 'Other private article | AutoData';
  context.show('library');
  assert.equal(context.document.title, 'AutoData — The workshop reference');
  assert.equal(nodes.library.hidden, false);
  assert.equal(nodes.catalog.hidden, true);
});

test('article navigation focuses its visible heading once before preparation and preserves focus during updates', async () => {
  let resolvePrepare;
  const article = mediaArticle([{ type: 'paragraph', text: 'Ready content.' }]);
  const h = articleMediaHarness({
    session: { state: { authenticated: true, csrf: 'csrf' } },
    vehicle: { year: 2023, make: 'Buick Truck', model: 'Encore GX FWD', engine: '1.2 L', region: 'US' },
    stage: () => {},
    requestArticleJSON: () => new Promise(resolve => { resolvePrepare = resolve; }),
    readArticle: async (read, { onUpdate }) => {
      const response = await read();
      onUpdate(response);
      h.nodes.get('print').focus();
      onUpdate(response);
      return response;
    },
  });
  runInNewContext([
    appSection('function show(', 'function clearProtected('),
    appSection('async function loadArticle(', 'function openArticle('),
  ].join('\n'), h.context);
  const pending = h.context.loadArticle('a', h.g, { indexedArticle: { id: 'a', title: 'Indexed pump service' } });
  const title = h.nodes.get('article-title');
  assert.equal(h.nodes.get('reader').hidden, false);
  assert.equal(h.nodes.get('catalog').hidden, true);
  assert.equal(title.textContent, 'Indexed pump service');
  assert.equal(h.context.document.title, 'Indexed pump service | AutoData');
  assert.equal(h.nodes.get('reader-vehicle').textContent, '2023 Buick Truck Encore GX FWD · 1.2 L');
  assert.equal(h.nodes.get('reader-engine').textContent, 'US');
  assert.equal(h.nodes.get('article-content').textContent, '');
  assert.equal(h.nodes.get('print').disabled, true);
  assert.equal(h.nodes.get('back-related').hidden, true);
  assert.equal(title.focusCalls, 1, 'focus must enter the reader while preparation is pending');
  resolvePrepare({ data: { article } });
  await pending;
  assert.equal(title.textContent, 'Pump service');
  assert.equal(title.focusCalls, 1, 'prepare and polling updates must not reclaim focus');
  assert.equal(h.nodes.get('print').focusCalls, 1);
});

test('a fresh article aligns its focused heading once unless the reader has already moved', async () => {
  for (const interruption of ['', 'heading below viewport', 'focus', 'past heading', 'wheel', 'navigation']) {
    const frames = [], alignments = [];
    const stored = { data: { article: mediaArticle([{ type: 'paragraph', text: 'Stored steps.' }]) } };
    const canonical = { data: { article: mediaArticle([{ type: 'paragraph', text: 'Published steps.' }], [],
      { content_origin: 'canonical', view_revision: 'view-2' }) } };
    const h = articleMediaHarness({
      window: new EventTarget(),
      session: { state: { authenticated: true, csrf: 'csrf' } },
      stage() {},
      requestAnimationFrame(callback) { frames.push(callback); },
      requestArticleJSON: async () => stored,
      async readArticle(read, { onUpdate }) {
        onUpdate(await read());
        onUpdate(canonical);
        return canonical;
      },
    });
    const heading = h.nodes.get('article-title');
    h.context.document.activeElement = heading;
    heading.getBoundingClientRect = () => ({
      bottom: interruption === 'past heading' ? -10 : interruption === 'heading below viewport' ? 1200 : 510,
    });
    h.nodes.get('reader').scrollIntoView = options => alignments.push(options.block);
    runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
    await h.context.loadArticle('a', h.g);
    assert.equal(frames.length, 1, interruption);
    if (interruption === 'focus') h.context.document.activeElement = h.nodes.get('print');
    if (interruption === 'wheel') h.context.window.dispatchEvent(new Event('wheel'));
    if (interruption === 'navigation') h.navigation.clear();
    frames[0]();
    const shouldAlign = !interruption || interruption === 'heading below viewport';
    assert.deepEqual(alignments, shouldAlign ? ['start'] : [], interruption);
  }
});

test('a figure URL aligns only the requested figure in the current untouched reader', async () => {
  const hash = '#workshop-figure-2';
  const article = mediaArticle([{ type: 'image', asset_id: 'pump', caption: 'Figure 2' }],
    [{ id: 'pump', url: mediaURL('pump') }]);
  for (const change of ['valid', 'missing', 'malformed', 'other article', 'reference', 'focus', 'wheel', 'touchmove', 'navigation',
    'authored', 'ambiguous', 'wrong label', 'bad label', 'interrupted', 'restored', 'scrolled past', 'before drawing']) {
    const frames = [];
    const h = articleMediaHarness({
      location: new URL('https://cars.example/workshop?article=a' + hash),
      session: { state: { authenticated: true, csrf: 'fixture' } },
      stage() {},
      requestAnimationFrame(callback) { frames.push(callback); },
      requestArticleJSON: async () => ({ data: { article } }),
      async readArticle(read, { onUpdate }) {
        const result = await read();
        onUpdate(result);
        return result;
      },
    });
    const heading = h.nodes.get('article-title');
    h.context.document.activeElement = heading;
    heading.getBoundingClientRect = () => ({ bottom: 180 });
    const content = h.nodes.get('article-content');
    const reader = h.nodes.get('reader');
    const printed = ['authored', 'ambiguous', 'wrong label', 'bad label', 'interrupted'].includes(change);
    if (printed) {
      const sheet = { type: 'image', asset_id: 'pump', caption: 'Figure 12a: Pump' };
      const child = mediaArticle([
        { ...sheet, caption: change === 'ambiguous' ? sheet.caption : 'Engine bay' },
        { type: 'table', rows: [[{ blocks: [sheet] }]], images: [sheet] },
      ], article.images, { availability: 'available' });
      h.context.requestArticleJSON = async () => ({ data: { article: child } });
      h.context.location.hash = '#workshop-reference-' +
        (change === 'wrong label' ? '3' : change === 'bad label' ? '12A,button' : '12A');
    }
    runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
    await h.context.loadArticle('a', h.g);
    const figures = content.querySelectorAll('figure');
    const figure = figures.at(-1);
    content.querySelector = selector => {
      assert.equal(selector, 'figure' + hash);
      return change === 'missing' ? null : figure;
    };
    if (change === 'malformed') h.context.location.hash += ',button';
    if (change === 'other article') h.context.location.search = '?article=b';
    if (change === 'reference') h.context.restoreArticleReference = () => true;
    const restoredTops = { restored: 130, 'scrolled past': -200, 'before drawing': 900 };
    if (change in restoredTops) {
      heading.getBoundingClientRect = () => ({ bottom: -200 });
      figure.getBoundingClientRect = () => ({ top: restoredTops[change] });
      h.context.window.innerHeight = 800;
      h.context.window.scrollBy = ({ top }) => assert.equal(top, 0);
    }
    if (change === 'focus') h.context.document.activeElement = h.nodes.get('print');
    if (change === 'wheel' || change === 'touchmove') h.context.window.dispatchEvent(new Event(change));
    if (change === 'interrupted') h.context.window.dispatchEvent(new Event('wheel'));
    if (change === 'navigation') h.navigation.clear();
    assert.equal(frames.length, 1);
    frames[0]();
    if (printed) assert.equal(figures[0].focusCalls, undefined);
    const aligned = change === 'valid' || change === 'authored';
    assert.equal(figure.focusCalls, aligned || change === 'restored' ? 1 : undefined, change);
    assert.equal(figure.lastScroll?.block, aligned ? 'start' : undefined, change);
    const fallback = ['missing', 'malformed', 'other article', 'ambiguous', 'wrong label', 'bad label'].includes(change);
    assert.equal(reader.lastScroll?.block, fallback ? 'start' : undefined, change);
  }
});

test('publishing the open source keeps an uninterrupted figure jump on the same drawing', async () => {
  const changes = ['published', 'before frame', 'unlabelled', 'pending', 'pending scroll', 'scroll', 'wheel', 'touchmove',
    'pointerdown', 'keydown', 'beforeprint', 'blur', 'focus', 'navigation', 'source', 'label', 'ambiguous',
    'digest', 'missing digest'];
  for (const change of changes) {
    const figure = { type: 'image', asset_id: 'drawing', caption: change === 'unlabelled' ? 'Panel' : 'Figure 3: Panel' };
    const image = { id: 'drawing', url: mediaURL('first'), content_sha256: 'a'.repeat(64) };
    const pending = change.startsWith('pending');
    const source = pending ? mediaArticle([
      { ...figure, status: 'unavailable', unavailable_reason: 'SOURCE_MEDIA_PENDING' },
    ], [], { source_body_preview: true, source_revision_id: null, processing: { job_id: 'fetch', state: 'fetching_source' } })
      : mediaArticle([figure], [image], { processing: { job_id: 'rewrite', state: 'rewriting' } });
    const moved = { ...figure };
    if (change === 'label') moved.caption = 'Figure 4: Panel';
    const blocks = [{ type: 'paragraph', text: 'Read the instructions first.' }, moved];
    if (change === 'ambiguous') blocks.push({ ...figure });
    const updated = { ...image, url: mediaURL('second') };
    if (change === 'digest') updated.content_sha256 = 'b'.repeat(64);
    if (change === 'missing digest') delete updated.content_sha256;
    const canonical = mediaArticle(blocks, [updated], { content_origin: 'canonical', view_revision: 'published' });
    if (change === 'source') canonical.source_revision_id = routeOrder;
    const available = deferredAuthOperation(), publish = deferredAuthOperation();
    const frames = [];
    const h = articleMediaHarness({
      openDemo: true, stage() {},
      location: new URL('https://cars.example/workshop?demo=1&article=a#workshop-reference-3'),
      requestAnimationFrame(callback) { frames.push(callback); },
      requestArticleJSON: async () => ({ data: { article: source } }),
      async readArticle(read, { onUpdate }) {
        onUpdate(await read());
        available.resolve();
        await publish.promise;
        const result = { data: { article: canonical } };
        onUpdate(result);
        return result;
      },
    });
    const heading = h.nodes.get('article-title');
    heading.getBoundingClientRect = () => ({ bottom: 180 });
    h.context.document.activeElement = heading;
    runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
    const opened = h.context.loadArticle('a', h.g);
    await available.promise;
    const content = h.nodes.get('article-content');
    const target = content.querySelector('figure');
    h.context.window.scrollY = 400;
    target.getBoundingClientRect = () => ({ top: 486 - h.context.window.scrollY });
    target.focus = () => { h.context.document.activeElement = target; };
    if (change !== 'before frame') {
      frames.shift()();
      assert.equal(target.lastScroll?.block, pending ? undefined : 'start', change);
    }
    if (change === 'scroll') {
      h.context.window.scrollY = 20;
      h.context.window.dispatchEvent(new Event('scroll'));
    }
    if (change === 'pending scroll') h.context.window.dispatchEvent(new Event('wheel'));
    if (change === 'blur') target.dispatch('blur');
    if (change === 'focus') h.context.document.activeElement = h.nodes.get('print');
    if (change === 'navigation') h.navigation.clear();
    if (['wheel', 'touchmove', 'pointerdown', 'keydown', 'beforeprint'].includes(change))
      h.context.window.dispatchEvent(new Event(change));
    publish.resolve();
    await opened;
    if (change === 'before frame' || pending) frames.shift()();
    if (change === 'navigation') {
      assert.equal(content.querySelector('figure'), target);
      continue;
    }
    assert.equal(target.isConnected, false);
    const restored = ['published', 'before frame', 'unlabelled', 'pending'].includes(change);
    const [replacement] = content.querySelectorAll('figure');
    assert.equal(replacement.focusCalls, restored ? 1 : undefined, change);
    assert.equal(replacement.lastScroll?.block, restored ? 'start' : undefined, change);
  }
});

test('a published article waits for the expanded drawing and restores its opener only in the same reader', () => {
  for (const change of ['published', 'newer', 'navigation', 'revocation', 'session', 'vehicle', 'recheck',
    'source', 'ambiguous', 'removed', 'changed', 'withdrawn', 'different configuration']) {
    const vehicle = { id: routeConfiguration, region: 'US' };
    const session = { state: { mode: 'firebase', authenticated: true, csrf: 'initial' } };
    let dismiss, closes = 0;
    const h = articleMediaHarness({
      vehicle, session,
      openFigureViewer({ signal, onClose }) {
        dismiss = () => { closes++; onClose(); };
        signal.addEventListener('abort', dismiss, { once: true });
        return { close: dismiss };
      },
    });
    const blocks = ['Pump', 'Seal'].map((id, i) => ({ type: 'image', asset_id: id, caption: 'Figure ' + (i + 1) + ': ' + id }));
    const images = blocks.map(({ asset_id: id }, i) => ({ id, url: mediaURL(id), content_sha256: String(i).repeat(64) }));
    const source = mediaArticle(blocks, images, { id: routeArticle, availability: 'available' });
    const content = h.render(source);
    const opener = content.querySelector('img');
    opener.parentNode.dispatch('click');
    let canonical = structuredClone(source);
    canonical.content_origin = 'canonical';
    canonical.view_revision = 'view-2';
    canonical.canonical_revision_id = routeOrder;
    canonical.document.blocks.reverse();
    canonical.document.blocks.unshift({ type: 'paragraph', text: 'Inspect the pump.' });
    const publish = (configuration = vehicle) => h.context.renderArticle(canonical, h.g, { configuration });
    publish();
    assert.equal(closes, 0, change);
    assert.equal(h.context.currentArticle, source, change);
    assert.equal(opener.isConnected, true, change);

    if (change === 'navigation') h.navigation.clear();
    else if (change === 'revocation') h.context.clearUnavailableArticle();
    else if (['session', 'vehicle', 'recheck', 'published', 'newer'].includes(change)) {
      if (change === 'session') session.state.csrf = 'replacement';
      if (change === 'vehicle') h.context.vehicle = { ...vehicle, region: 'CA' };
      if (change === 'recheck') h.nodes.get('reader').dataset.rechecking = '';
      if (change === 'newer') {
        canonical = structuredClone(canonical);
        canonical.view_revision = 'view-3';
        canonical.document.blocks[0].text = 'Inspect the replacement pump.';
        publish();
      }
      dismiss();
    } else {
      canonical = structuredClone(canonical);
      if (change === 'source') canonical.source_revision_id = previousConfiguration;
      if (change === 'ambiguous') canonical.document.blocks.push(blocks[0]);
      if (change === 'removed') canonical.document.blocks.splice(1, 1);
      if (change === 'changed') canonical.images[0].content_sha256 = 'f'.repeat(64);
      if (change === 'withdrawn') canonical.availability = 'unavailable';
      publish(change === 'different configuration' ? { ...vehicle, region: 'CA' } : vehicle);
    }
    assert.equal(closes, 1, change);
    if (['navigation', 'revocation', 'session', 'vehicle', 'recheck'].includes(change)) {
      assert.doesNotMatch(content.textContent, /Inspect/, change);
      continue;
    }
    if (change === 'different configuration') continue;
    assert.equal(h.context.currentArticle, canonical, change);
    assert.match(content.textContent, change === 'newer' ? /replacement pump/ : /Inspect the pump/, change);
    assert.equal(opener.isConnected, false, change);
    const replacement = content.querySelectorAll('img').at(-1);
    const restored = ['published', 'newer'].includes(change);
    assert.equal(replacement.focusCalls, restored ? 1 : undefined, change);
    assert.equal(replacement.lastScroll?.block, restored ? 'center' : undefined, change);
  }
});

test('a magnified figure jump reveals the drawing below the caption and keeps focus on its figure', () => {
  const h = articleMediaHarness({ openDemo: true });
  const image = { id: 'drawing', url: mediaURL('drawing') };
  const content = h.render(mediaArticle([{ type: 'image', asset_id: image.id, caption: 'Figure 1: Harness' }], [image]));
  const figure = content.querySelector('figure');
  h.context.window.visualViewport = { scale: 4, height: 97.5 };
  h.context.jumpToFigure(figure);
  assert.equal(figure.focusCalls, 1);
  assert.equal(figure.lastScroll, undefined);
  const drawing = figure.querySelector('.figure-viewport');
  assert.equal(drawing.lastScroll.block, 'start');
  assert.equal(drawing.lastScroll.inline, 'center');
});

test('a drawing stays aligned while preceding images load until the reader moves on', () => {
  for (const interruption of ['scroll', 'resize before scroll', 'wheel', 'touchmove', 'pointerdown', 'keydown', 'blur', 'beforeprint', 'navigation']) {
    let resize, disconnected = false;
    const h = articleMediaHarness({
      openDemo: true,
      ResizeObserver: class {
        constructor(callback) { resize = callback; }
        observe(target) { assert.equal(target, h.nodes.get('article-content')); }
        disconnect() { disconnected = true; }
      },
    });
    const images = ['first', 'target'].map(id => ({ id, url: mediaURL(id) }));
    const content = h.render(mediaArticle(images.map(image => ({ type: 'image', asset_id: image.id })), images));
    const figure = content.querySelectorAll('figure')[1];
    let top = 1600, moves = 0;
    figure.getBoundingClientRect = () => ({ top });
    figure.focus = () => { h.context.document.activeElement = figure; };
    figure.scrollIntoView = () => { moves++; top = 86; };
    const win = h.context.window;
    win.scrollY = 400;
    h.context.jumpToFigure(figure);
    resize();
    assert.equal(moves, 1);
    top = 1200;
    resize();
    assert.equal(top, 86);
    // Scroll anchoring can offset an image resize without moving the figure.
    win.scrollY += 200;
    win.dispatchEvent(new Event('scroll'));
    resize();
    assert.equal(moves, 2);
    assert.equal(disconnected, false);
    if (interruption === 'scroll' || interruption === 'resize before scroll') {
      // Scrolling back to another reference can leave the old figure focused.
      win.scrollY -= 300;
      top += 300;
      if (interruption === 'scroll') win.dispatchEvent(new Event('scroll'));
      else resize();
      assert.equal(top, 386);
    } else if (interruption === 'navigation') h.navigation.clear();
    else if (interruption === 'blur') figure.dispatch('blur');
    else h.context.window.dispatchEvent(new Event(interruption));
    assert.equal(disconnected, true, interruption);
    top = 1500;
    resize();
    assert.equal(moves, 2, interruption);
  }
});

test('readable source ends the opening progress while the rewrite continues', async () => {
  const source = mediaArticle([{ type: 'paragraph', text: 'Original procedure.' }], [], {
    processing: { job_id: 'rewrite', state: 'rewriting' },
  });
  const canonical = mediaArticle([{ type: 'paragraph', text: 'Rewritten procedure.' }], [], {
    content_origin: 'canonical', view_revision: 'published', review_status: 'UNREVIEWED',
  });
  const available = deferredAuthOperation(), published = deferredAuthOperation();
  const h = articleMediaHarness({
    session: { state: { authenticated: true, csrf: 'csrf' } }, stage() {}, openDemo: false,
    requestArticleJSON: async () => ({ data: { article: source } }),
    async readArticle(read, { onUpdate }) {
      onUpdate(await read());
      onUpdate({ data: { article: source } });
      available.resolve();
      await published.promise;
      const response = { data: { article: canonical } };
      onUpdate(response);
      return response;
    },
  });
  runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
  const opening = h.context.loadArticle('a', h.g);
  await available.promise;
  assert.deepEqual(h.statuses.map(({ message }) => message), ['Opening article…', 'Article ready.']);
  assert.equal(h.statuses.at(-1).options.busy, undefined);
  assert.equal(h.statuses.at(-1).options.cancelable, true);
  assert.equal(h.nodes.get('print').disabled, false);
  assert.equal(h.nodes.get('article-content').textContent, 'Original procedure.');
  published.resolve();
  await opening;
  assert.equal(h.statuses.at(-1).message, 'Article ready.');
  assert.equal(h.nodes.get('article-content').textContent, 'Rewritten procedure.');
});

test('the reader displays supplier text before the original figures finish', async () => {
  const first = mediaArticle([
    { type: 'paragraph', text: 'Remove the retaining bolts.' },
    { type: 'image', status: 'unavailable', unavailable_reason: 'SOURCE_MEDIA_PENDING', caption: 'Retaining bolt locations' },
  ], [], {
    source_body_preview: true, source_revision_id: null, view_revision: 'supplier-body',
    processing: { job_id: 'capture', state: 'fetching_source' },
  });
  const full = mediaArticle([{ type: 'paragraph', text: 'Remove the retaining bolts.' }], [], {
    view_revision: 'stored-source',
  });
  const seen = deferredAuthOperation(), release = deferredAuthOperation();
  const h = articleMediaHarness({
    session: { state: { authenticated: true, csrf: 'csrf' } }, stage() {}, openDemo: false,
    requestArticleJSON: async () => ({ status: 200, data: { article: first } }),
    async readArticle(read, { onUpdate }) {
      for (const state of ['queued', 'fetching_source']) {
        const pending = mediaArticle([], [], {
          source_revision_id: null, view_revision: 'pending-source',
          processing: { job_id: 'capture', state },
        });
        onUpdate({ status: 202, data: { article: pending } });
      }
      onUpdate(await read());
      seen.resolve();
      await release.promise;
      const result = { status: 200, data: { article: full } };
      onUpdate(result);
      return result;
    },
  });
  runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
  const opening = h.context.loadArticle('a', h.g);
  await seen.promise;
  assert.equal(h.nodes.get('article-kind').textContent, '');
  assert.match(h.nodes.get('article-content').textContent, /Remove the retaining bolts/);
  assert.match(h.nodes.get('article-content').textContent, /Preparing illustration…Retaining bolt locations/);
  assert.equal(h.nodes.get('article-limits').hidden, false);
  assert.equal(h.statuses[0].message, 'Opening article…');
  assert.equal(h.statuses.at(-1).message, 'Article ready.');
  for (const { message } of h.statuses) assert.doesNotMatch(message, /supplier|source|review|rewrite/i);
  release.resolve();
  await opening;
  assert.equal(h.nodes.get('article-content').textContent, 'Remove the retaining bolts.');
  assert.doesNotMatch(h.nodes.get('article-content').textContent, /Preparing illustration/);
  assert.equal(h.nodes.get('article-limits').hidden, true);
});

test('same-revision supplier preview keeps its position when figure preparation fails', () => {
  const preview = mediaArticle([
    { type: 'paragraph', text: 'Remove the retaining bolts.' },
    { type: 'image', status: 'unavailable', unavailable_reason: 'SOURCE_MEDIA_PENDING', caption: 'Retaining bolt locations' },
    { type: 'image', asset_id: 'ready', caption: 'Released bolts' },
    { type: 'image', status: 'unavailable', unavailable_reason: 'SOURCE_NOT_FOUND', caption: 'Missing view' },
    { type: 'paragraph', text: 'Continue after the figures.' },
  ], [{ id: 'ready', url: mediaURL('ready') }], {
    source_body_preview: true, source_revision_id: null, view_revision: 'supplier-body',
    processing: { job_id: 'capture', state: 'fetching_source' },
  });
  const h = articleMediaHarness();
  const content = h.render(preview);
  const mounted = [...content.children];
  const [body, pending, prepared, unavailable] = mounted;
  const [placeholder, caption] = pending.children;
  const [image] = mediaDescendants(prepared, 'img');
  h.context.document.activeElement = h.nodes.get('print');
  const update = retryable => h.render({ ...preview, processing: { ...preview.processing, state: 'failed', retryable } });

  assert.equal(placeholder.textContent, 'Preparing illustration…');
  update(true);
  assert.equal(placeholder.textContent, 'Preparing illustration…');
  update(false);
  assert.equal(placeholder.textContent, 'Illustration unavailable.');
  assert.equal(content.children.length, mounted.length);
  for (const [index, node] of mounted.entries()) assert.equal(content.children[index], node);
  assert.equal(pending.children[0], placeholder);
  assert.equal(pending.children[1], caption);
  assert.equal(caption.textContent, 'Retaining bolt locations');
  assert.equal(body.textContent, 'Remove the retaining bolts.');
  assert.equal(mediaDescendants(prepared, 'img')[0], image);
  assert.equal(image.src, 'https://cars.example' + mediaURL('ready'));
  assert.equal(unavailable.children[0].textContent, 'Illustration unavailable.');
  assert.equal(h.context.document.activeElement, h.nodes.get('print'));

  const terminal = articleMediaHarness().render({ ...preview, processing: { ...preview.processing, state: 'failed', retryable: false } });
  assert.match(terminal.textContent, /Illustration unavailable\.Retaining bolt locations/);
  assert.doesNotMatch(terminal.textContent, /Preparing illustration/);
});

test('authoritative article not-found clears previously readable source and printing', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const { readArticle } = await import('./workshop/article-read.mjs');
  const source = mediaArticle([{ type: 'paragraph', text: 'Previously readable pump procedure.' }], [], {
    processing: { job_id: 'rewrite', state: 'rewriting' },
  });
  for (const status of [404, 503]) {
    let calls = 0, elapsed = 0;
    const h = articleMediaHarness({
      session: { state: { authenticated: true, csrf: 'fixture' } }, stage() {},
      viewGeneration: null, paidOrder: null, access: 'owned', articles: [{ id: 'another-article' }],
      requestArticleJSON(path, options) {
        return requestArticleJSON(path, { ...options, fetcher: async () => {
          if (calls++ === 0) return new Response(JSON.stringify({ article: source }));
          assert.match(h.nodes.get('article-content').textContent, /Previously readable pump procedure/);
          assert.equal(h.nodes.get('print').disabled, false);
          return new Response(JSON.stringify({ error: {
            code: status === 404 ? 'CATALOG_NOT_FOUND' : 'CATALOG_UNAVAILABLE', retryable: status === 503,
          } }), { status });
        } });
      },
      readArticle: (read, options) => readArticle(read, { ...options, now: () => elapsed,
        wait: async duration => { elapsed += duration; }, budgetMs: 2000 }),
    });
    for (const id of ['cancel', 'loading-progress']) h.nodes.set(id, new ArticleMediaNode('div'));
    runInNewContext(appSection('async function operation(', 'function updateURL(') +
      appSection('async function loadArticle(', 'function openArticle('), h.context);
    await h.context.operation(g => h.context.loadArticle('a', g));
    assert.equal(calls, 2);
    assert.equal(h.context.access, 'owned');
    assert.equal(h.context.articles.length, 1);
    if (status === 404) {
      assert.equal(h.nodes.get('article-content').textContent, '');
      assert.equal(h.nodes.get('print').disabled, true);
      assert.equal(h.context.document.body.dataset.printable, 'false');
      assert.equal(h.nodes.get('article-title').textContent, 'Article unavailable');
      assert.match(h.statuses.at(-1).message, /could not be found/);
    } else {
      assert.match(h.nodes.get('article-content').textContent, /Previously readable pump procedure/);
      assert.equal(h.nodes.get('print').disabled, false);
      assert.equal(h.statuses.at(-1).message, 'Article ready.');
    }
  }
});

test('article detail not-found during image renewal invalidates only that reader', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const h = articleMediaHarness({
    session: { state: { authenticated: true, mode: 'firebase' } }, access: 'owned',
    requestArticleJSON: (path, options) => requestArticleJSON(path, { ...options, fetcher: async () =>
      new Response(JSON.stringify({ error: { code: 'CATALOG_NOT_FOUND' } }), { status: 404 }) }),
  });
  h.render(mediaArticle([{ type: 'image', asset_id: 'fixture' }, { type: 'paragraph', text: 'Readable procedure.' }],
    [{ id: 'fixture', url: mediaURL('fixture') }]));
  const image = mediaDescendants(h.nodes.get('article-content'), 'img')[0];
  await h.context.renewMedia(h.g, image);
  assert.equal(h.context.access, 'owned');
  assert.equal(h.g.current(), false);
  assert.equal(h.nodes.get('article-content').textContent, '');
  assert.equal(h.nodes.get('print').disabled, true);
  assert.match(h.statuses.at(-1).message, /could not be found/);
});

test('obsolete article navigation leaves current heading and focus alone', async () => {
  const h = articleMediaHarness({ session: { state: { authenticated: true } } });
  runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
  h.nodes.get('article-title').textContent = 'Current article';
  h.navigation.clear();
  await h.context.loadArticle('obsolete', h.g);
  assert.equal(h.nodes.get('article-title').textContent, 'Current article');
  assert.equal(h.nodes.get('article-title').focusCalls, undefined);
  assert.deepEqual(h.shows, []);
});

test('retrying a visible article keeps its source and tab title while preparation fails', async () => {
  let rejectPrepare;
  const h = articleMediaHarness({
    session: { state: { authenticated: true, csrf: 'csrf' } },
    stage: () => {},
    requestArticleJSON: () => new Promise((_, reject) => { rejectPrepare = reject; }),
  });
  h.render(mediaArticle([{ type: 'paragraph', text: 'Check pump.' }]));
  runInNewContext([
    appSection('function show(', 'function clearProtected('),
    appSection('async function loadArticle(', 'function openArticle('),
  ].join('\n'), h.context);
  const retry = h.context.loadArticle('a', h.g);
  assert.equal(h.nodes.get('article-title').textContent, 'Pump service');
  assert.equal(h.context.document.title, 'Pump service | AutoData');
  assert.equal(h.nodes.get('article-content').textContent, 'Check pump.');
  rejectPrepare(new Error('temporarily unavailable'));
  await assert.rejects(retry, /temporarily unavailable/);
  assert.equal(h.context.document.title, 'Pump service | AutoData');
  assert.equal(h.nodes.get('article-content').textContent, 'Check pump.');
});

function visibleReaderRefreshHarness() {
  const requests = [];
  const h = articleRouteHarness('firebase', (path, options) => {
    const pending = deferredAuthOperation();
    requests.push({ ...pending, path, ...options });
    return pending.promise;
  });
  const configuration = { id: routeConfiguration, region: 'US' };
  const url = new URL('https://cars.example/workshop');
  url.search = new URLSearchParams({ configuration: configuration.id, region: 'US', article: routeArticle });
  for (const id of ['cancel', 'loading-progress', 'search']) h.nodes.set(id, new ArticleMediaNode('div'));
  Object.assign(h.context, {
    vehicle: configuration, location: url, viewGeneration: h.g, names: [], access: 'owned',
    articlePath: id => '/v1/catalog/vehicles/' + configuration.id + '/articles/' + id,
    scope: () => ({ configuration_id: configuration.id, region: configuration.region }),
    renderPurchase() {}, retryOnCancelAction: null,
  });
  runInNewContext([
    appSection('async function operation(', 'function rememberOrderRoute('),
    appSection('function openArticle(', 'function recentMediaURLs('),
    appSection('$("cancel").addEventListener(', 'function rememberIndexArticleReadiness('),
  ].join('\n'), h.context);
  const source = mediaArticle([
    { type: 'paragraph', text: 'Inspect the seal.' },
    { type: 'link', text: 'Pump cover', target_article_id: routeOrder },
    { type: 'image', asset_id: 'figure', caption: 'Figure 1: Seal location' },
  ], [{ id: 'figure', url: mediaURL('original') }], { id: routeArticle });
  const body = h.render(source);
  const [img] = mediaDescendants(body, 'img');
  const [size] = mediaDescendants(body, 'button');
  img.complete = true;
  img.naturalWidth = 1100;
  img.dispatch('load');
  h.context.showArticleReadStatus(routeArticle, source);
  const { retryText, retry: refresh } = h.statuses.at(-1).options;
  assert.equal(retryText, 'Check for an update');
  const reply = changes => ({ status: 200, data: { configuration, article: { ...source, ...changes } } });
  return { ...h, body, img, size, refresh, requests, reply };
}

test('Check for an update keeps figure controls and references live through a network failure', async () => {
  const h = visibleReaderRefreshHarness();
  const pending = h.refresh();
  const [request] = h.requests;
  assert.equal(request.method ?? 'GET', 'GET');
  assert.equal(request.path, '/v1/catalog/vehicles/' + routeConfiguration + '/articles/' + routeArticle + '?region=US');
  h.size.dispatch('click');
  assert.equal(h.size.getAttribute('aria-pressed'), 'true');
  request.reject(new CatalogRequestError('Connection lost.', { status: 0, code: 'NETWORK_UNAVAILABLE' }));
  await pending;
  assert.equal(h.statuses.at(-1).message, 'Connection lost.');
  assert.equal(h.img.isConnected, true);
  h.size.dispatch('click');
  assert.equal(h.size.getAttribute('aria-pressed'), 'false');
  const actions = [];
  h.context.openFigureViewer = ({ first }) => { actions.push(first); };
  h.img.parentNode.dispatch('click');
  h.context.openArticle = id => actions.push(id);
  mediaDescendants(h.body, 'a')[0].dispatch('click', { button: 0, preventDefault() {} });
  assert.deepEqual(actions, [mediaDescendants(h.body, 'figure')[0], routeOrder]);
});

test('a manual update reuses loaded drawings until a different article revision arrives', async () => {
  const h = visibleReaderRefreshHarness();
  const first = h.refresh();
  h.requests[0].resolve(h.reply({ images: [{ id: 'figure', url: mediaURL('fresh') }] }));
  await first;
  assert.equal(mediaDescendants(h.body, 'img')[0], h.img);
  assert.equal(h.img.src, 'https://cars.example' + mediaURL('original'));
  const next = h.statuses.at(-1).options.retry();
  h.requests[1].resolve(h.reply({ view_revision: 'published', content_origin: 'canonical',
    document: { blocks: [{ type: 'paragraph', text: 'Check the new seal.' }, { type: 'image', asset_id: 'figure' }] } }));
  await next;
  assert.equal(h.img.isConnected, false);
  assert.match(h.body.textContent, /Check the new seal/);
  const [replacement] = mediaDescendants(h.body, 'img');
  replacement.naturalWidth = 900;
  replacement.dispatch('load');
  const [size] = mediaDescendants(h.body, 'button');
  size.dispatch('click');
  assert.equal(size.getAttribute('aria-pressed'), 'true');
});

test('a manual update retries a missing image even on the same article revision', async () => {
  const h = visibleReaderRefreshHarness();
  h.context.showUnavailableImage(h.img);
  assert.match(h.body.textContent, /Illustration unavailable/);
  const pending = h.refresh();
  h.requests[0].resolve(h.reply({ images: [{ id: 'figure', url: mediaURL('fresh') }] }));
  await pending;
  assert.doesNotMatch(h.body.textContent, /Illustration unavailable/);
  assert.equal(mediaDescendants(h.body, 'img')[0].src, 'https://cars.example' + mediaURL('fresh'));
});

test('an access denial during a manual update clears the article and printing', async () => {
  const h = visibleReaderRefreshHarness();
  const pending = h.refresh();
  h.requests[0].reject(new CatalogRequestError('Access revoked.', { status: 403, code: 'ENTITLEMENT_REVOKED' }));
  await pending;
  assert.equal(h.g.signal.aborted, true);
  assert.equal(h.body.textContent, '');
  assert.equal(h.nodes.get('reader').hidden, true);
  assert.equal(h.nodes.get('print').disabled, true);
  assert.equal(h.context.access, 'revoked');
});

test('a manual update ends on navigation and cannot restore the old article', async () => {
  const h = visibleReaderRefreshHarness();
  const pending = h.refresh();
  const next = h.navigation.next();
  h.context.renderArticle(mediaArticle([{ type: 'paragraph', text: 'Other procedure.' }]), next);
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[0].resolve(h.reply({ view_revision: 'late' }));
  await pending;
  assert.equal(h.body.textContent, 'Other procedure.');
});

test('superseding or canceling an update stops only the pending reader request', async () => {
  const h = visibleReaderRefreshHarness();
  const first = h.refresh();
  const second = h.refresh();
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[0].resolve(h.reply({ view_revision: 'stale' }));
  await first;
  assert.equal(h.context.renderedRevision, 'view-1');
  assert.equal(h.requests[1].signal.aborted, false);
  h.nodes.get('cancel').dispatch('click');
  assert.equal(h.requests[1].signal.aborted, true);
  h.requests[1].reject(new Error('Canceled.'));
  await second;
  assert.equal(h.g.current(), true);
  assert.equal(h.statuses.at(-1).options.retryText, 'Check for an update');
  h.size.dispatch('click');
  assert.equal(h.size.getAttribute('aria-pressed'), 'true');
});

test('opening another article clears the previous procedure and disables printing until it loads', async () => {
  let resolvePrepare;
  const h = articleRouteHarness('firebase', path => {
    assert.equal(path, '/v1/catalog/vehicles/v/articles/b/prepare?region=US');
    return new Promise(resolve => { resolvePrepare = resolve; });
  });
  const previousArticle = mediaArticle([{ type: 'paragraph', text: 'Old procedure.' }], [], {
    review_status: 'UNREVIEWED', source_review: { available: true, url: mediaSourceURL },
  });
  h.render(previousArticle);
  assert.equal(h.nodes.get('article-content').textContent, 'Old procedure.');
  assert.equal(h.context.document.body.dataset.printable, 'true');

  const pending = h.context.loadArticle('b', h.navigation.next());
  assert.equal(h.nodes.get('article-title').textContent, 'Opening article…');
  assert.equal(h.context.document.title, 'AutoData — The workshop reference');
  assert.equal(h.context.currentArticle, null);
  assert.equal(h.nodes.get('article-kind').textContent, '');
  assert.equal(h.nodes.get('article-content').textContent, '');
  assert.equal(h.context.document.body.dataset.printable, 'false');

  const nextArticle = mediaArticle([{ type: 'paragraph', text: 'Next procedure.' }], [], {
    id: 'b', title: 'Seal service', view_revision: 'view-2',
  });
  resolvePrepare({ data: { article: nextArticle } });
  await pending;
  assert.equal(h.nodes.get('article-title').textContent, 'Seal service');
  assert.equal(h.nodes.get('article-content').textContent, 'Next procedure.');
  assert.equal(h.context.document.body.dataset.printable, 'true');
});

for (const [type, tag] of [['ordered_list', 'ol'], ['unordered_list', 'ul']]) {
  test(`article block media ${type} keeps normalized items and retained sibling figure order`, () => {
    const h = articleMediaHarness();
    const parent = h.content(mediaArticle([
      { type: 'paragraph', text: 'Before' },
      { type, items: ['Check pump.', 'Install seal.'], images: [{ asset_id: 'direct' }, { image_id: 'flattened' }] },
      { type: 'paragraph', text: 'After' },
    ], [{ id: 'unrelated', url: mediaURL('unused') }, { id: 'flattened', url: mediaURL('flat') }, { id: 'direct', url: mediaURL('direct') }]));
    assert.equal(mediaDescendants(parent, 'figure').length, 2, 'retained list block images must produce two figures');
    assert.deepEqual(mediaTags(parent), ['p', tag, 'figure', 'figure', 'p']);
    assert.deepEqual(mediaTags(parent.children[1]), ['li', 'li']);
    assert.deepEqual(parent.children[1].children.map(n => n.textContent), ['Check pump.', 'Install seal.']);
    assert.deepEqual(mediaIDs(parent), ['direct', 'flattened']);
    assert.deepEqual(mediaDescendants(parent, 'img').map(n => n.src), ['https://cars.example/v1/catalog/images/v2.direct', 'https://cars.example/v1/catalog/images/v2.flat']);
    assert.equal(parent.children[0].textContent, 'Before');
    assert.equal(parent.children.at(-1).textContent, 'After');
  });
}
for (const label of ['Warning', 'Note']) {
  test(`article block media ${label} callout groups text and direct/flattened figures in its second child`, () => {
    const h = articleMediaHarness();
    const parent = h.content(mediaArticle([
      { type: 'paragraph', text: 'Before' },
      { type: 'callout', label, text: 'Keep clear.', images: [{ asset_id: 'direct' }, { asset_id: 'flattened' }], evidence_ids: ['e-7'], source_locator: 'body[3]' },
      { type: 'paragraph', text: 'After' },
    ], [{ id: 'flattened', url: mediaURL('flat') }, { id: 'direct', url: mediaURL('direct') }], { source_review: { available: true, url: mediaSourceURL } }));
    const aside = parent.children[1];
    assert.equal(mediaDescendants(aside, 'figure').length, 2, 'retained callout images must produce two figures');
    assert.deepEqual(mediaTags(parent), ['p', 'aside', 'p']);
    assert.equal(aside.className, 'article-callout');
    assert.deepEqual(mediaTags(aside), ['strong', 'div']);
    assert.equal(aside.children[0].textContent, label);
    assert.deepEqual(mediaTags(aside.children[1]), ['span', 'figure', 'figure']);
    assert.equal(aside.children[1].children[0].textContent, 'Keep clear.');
    assert.deepEqual(mediaTags(aside.children[1].children[0]), []);
    assert.deepEqual(mediaIDs(aside), ['direct', 'flattened']);
    assert.equal(parent.children[2].textContent, 'After');
  });
}

test('article block media mixed document preserves each contextual placement and supported consumers', () => {
  const h = articleMediaHarness();
  const parent = h.content(mediaArticle([
    { type: 'ordered_list', items: ['First'], images: [{ asset_id: 'shared' }] },
    { type: 'callout', text: 'Careful', images: [{ asset_id: 'callout' }] },
    { type: 'step', number: 3, instructions: ['Remove'], images: [{ asset_id: 'step' }] },
    { type: 'table', columns: ['Part'], rows: [[{ text: 'Seal', images: [{ asset_id: 'cell' }] }]] },
    { type: 'image', asset_id: 'shared' },
  ], ['cell', 'step', 'callout', 'shared', 'unused'].map(id => ({ id, url: mediaURL(id) }))));
  assert.deepEqual(mediaIDs(parent), ['shared', 'callout', 'step', 'cell', 'shared']);
  assert.deepEqual(mediaTags(parent), ['ol', 'figure', 'aside', 'section', 'div', 'figure']);
  assert.deepEqual(mediaIDs(parent.children[3]), ['step']);
  assert.deepEqual(mediaIDs(mediaDescendants(parent, 'td')[0]), ['cell']);
});

for (const origin of ['source', 'canonical']) {
  test(`article table block image stays beside the semantic table in the ${origin} reader`, () => {
    const h = articleMediaHarness();
    const parent = h.render(mediaArticle([
      { type: 'table', caption: 'Torque values', columns: ['Part', 'Torque'], rows: [['Bolt', '30 Nm']],
        images: [{ asset_id: 'row-image', alt: 'Bolt orientation', url: 'https://provider.example/untrusted.png' }] },
      { type: 'paragraph', text: 'Continue after the table.' },
    ], [{ id: 'row-image', url: mediaURL('row'), alt: 'Pool description' }],
    { content_origin: origin, complete: origin === 'canonical' }));
    assert.deepEqual(mediaTags(parent), ['div', 'figure', 'p']);
    assert.deepEqual(mediaTags(parent.children[0]), ['table']);
    assert.equal(mediaDescendants(parent, 'caption')[0].textContent, 'Torque values');
    assert.deepEqual(mediaDescendants(parent, 'th').map(n => n.scope), ['col', 'col']);
    assert.deepEqual(mediaDescendants(parent, 'td').map(n => n.textContent), ['Bolt', '30 Nm']);
    assert.deepEqual(mediaIDs(parent), ['row-image']);
    const image = mediaDescendants(parent, 'img')[0];
    assert.equal(image.src, 'https://cars.example/v1/catalog/images/v2.row');
    assert.equal(image.alt, 'Bolt orientation');
    assert.equal(image.referrerPolicy, 'no-referrer');
    assert.equal(mediaDescendants(parent, 'figcaption')[0].textContent, 'Bolt orientation');
    assert.equal(parent.children[2].textContent, 'Continue after the table.');
  });
}

for (const [name, ref, pool] of [
  ['missing ID', { unavailable_reason: 'missing source image reference' }, { id: 'unrelated', url: mediaURL('unrelated') }],
  ['missing pool mapping', { asset_id: 'missing', url: mediaURL('untrusted') }, { id: 'unrelated', url: mediaURL('unrelated') }],
]) {
  test(`article table block image ${name} never borrows unrelated pool media`, () => {
    const h = articleMediaHarness();
    const parent = h.content(mediaArticle([
      { type: 'table', rows: [['Bolt']], images: [ref] },
    ], [pool]));
    assert.deepEqual(mediaIDs(parent), []);
    assert.deepEqual(mediaTags(parent), ['div', 'figure']);
    assert.deepEqual(mediaTags(parent.children[1]), ['p']);
    assert.equal(parent.children[1].textContent, 'Illustration unavailable.');
  });
}

test('article table cell image missing an ID never borrows unrelated pool media', () => {
  const h = articleMediaHarness();
  const parent = h.content(mediaArticle([
    { type: 'table', rows: [[{ text: 'Bolt', images: [{ status: 'unavailable' }] }]] },
  ], [{ id: 'unrelated', url: mediaURL('unrelated') }]));
  assert.deepEqual(mediaIDs(parent), []);
  const cell = mediaDescendants(parent, 'td')[0];
  assert.deepEqual(mediaTags(cell), ['span', 'figure']);
  assert.equal(cell.children[1].textContent, 'Illustration unavailable.');
});

test('article table block image already shown in a cell is not repeated', () => {
  const h = articleMediaHarness();
  const parent = h.content(mediaArticle([
    { type: 'table', rows: [[{ text: 'Bolt', images: [{ asset_id: 'shared' }] }]],
      images: [{ image_id: 'shared', caption: 'Summary description' }, { asset_id: 'row-only' }] },
  ], [{ id: 'shared', url: mediaURL('shared') }, { id: 'row-only', url: mediaURL('row-only') }]));
  assert.deepEqual(mediaIDs(parent), ['shared', 'row-only']);
  assert.deepEqual(mediaIDs(mediaDescendants(parent, 'td')[0]), ['shared']);
  assert.deepEqual(mediaTags(parent), ['div', 'figure']);
  assert.ok(!parent.textContent.includes('Summary description'));
});

test('unavailable chart captions stay at their authored positions across stored and rewritten views', () => {
  const h = articleMediaHarness();
  const caption = 'Pressure at <2,000> rpm & warm';
  const unavailable = { status: 'unavailable', unavailable_reason: 'SOURCE_NOT_FOUND' };
  const chart = { type: 'image', asset_id: 'chart', caption, alt: 'Pressure chart', ...unavailable };
  const detached = { ...chart, caption: 'Apply the outlet correction at altitude.' };
  const noCaption = { type: 'image', asset_id: 'no-caption', caption: '', alt: 'Alt only', ...unavailable };
  const inline = { asset_id: 'inline', caption: 'Inline figure caption', ...unavailable };
  const denied = { asset_id: 'denied', caption: 'Hidden denied caption', status: 'unavailable', unavailable_reason: 'FORBIDDEN' };
  const images = ['chart', 'no-caption', 'inline', 'denied', 'unrelated'].map(id => ({ id, url: mediaURL(id) }));
  for (const origin of ['source', 'canonical']) {
    const parent = h.render(mediaArticle([{
      type: 'table',
      columns: [
        { blocks: [
          { type: 'paragraph', text: 'Check the pressure scale.' },
          chart,
          { type: 'paragraph', text: 'Read the upper line.' },
        ] },
        { blocks: [noCaption] },
        inline,
      ],
      rows: [['Supply', '500 kPa', denied]],
      images: [chart, detached, inline, noCaption],
    }, { type: 'paragraph', text: 'Continue after the table.' }], images, { content_origin: origin, view_revision: origin }));
    assert.deepEqual(mediaTags(parent), ['div', 'figure', 'p']);
    assert.deepEqual(mediaIDs(parent), []);
    assert.equal(mediaDescendants(parent, 'figure').length, 5);
    const [ordered, unlabelled, inlineCell] = mediaDescendants(parent, 'th');
    assert.deepEqual(mediaTags(ordered), ['p', 'figure', 'p']);
    assert.equal(ordered.children[0].textContent, 'Check the pressure scale.');
    assert.equal(ordered.children[2].textContent, 'Read the upper line.');
    const captioned = ordered.children[1];
    assert.deepEqual(mediaTags(captioned), ['p', 'figcaption']);
    assert.equal(captioned.children[0].textContent, 'Illustration unavailable.');
    assert.equal(captioned.children[1].textContent, caption);
    assert.deepEqual(captioned.children[1].children, []);
    const [plain] = unlabelled.children;
    assert.deepEqual(mediaTags(plain), ['p']);
    assert.equal(plain.children[0].textContent, 'Illustration unavailable.');
    assert.equal(mediaDescendants(inlineCell, 'figcaption')[0].textContent, inline.caption);
    assert.deepEqual(mediaTags(parent.children[1]), ['p', 'figcaption']);
    assert.equal(parent.children[1].children[1].textContent, detached.caption);
    assert.equal(parent.children[2].textContent, 'Continue after the table.');
    assert.equal(mediaDescendants(parent, 'figcaption').length, 3);
    assert.ok(!parent.textContent.includes(denied.caption));
  }
});

for (const type of ['ordered_list', 'unordered_list', 'callout']) {
  for (const [name, ref] of [
    ['missing IDs', { status: 'unavailable', unavailable_reason: 'source image reference is missing' }],
    ['empty IDs', { asset_id: '', image_id: '' }],
  ]) {
    for (const origin of [undefined, 'source', 'canonical']) {
      test(`article block media ${type} rejects ${name} with a valid unrelated pool in ${origin || 'renderContent'}`, () => {
        const h = articleMediaHarness();
        const article = mediaArticle([{ type, items: ['Check'], text: 'Note', images: [ref] }],
          [{ id: 'unrelated', url: mediaURL('unrelated') }], origin ? { content_origin: origin } : {});
        const parent = origin ? h.render(article) : h.content(article);
        assert.equal(mediaDescendants(parent, 'img').length, 0, 'ID-less references must not render an unrelated pool image');
        const figures = mediaDescendants(parent, 'figure');
        assert.equal(figures.length, 1);
        assert.deepEqual(mediaTags(figures[0]), ['p']);
        assert.equal(figures[0].textContent, 'Illustration unavailable.');
        assert.equal(figures[0].children[0].className, 'image-missing');
        assert.equal(mediaDescendants(parent, 'figcaption').length, 0);
      });
    }
  }
}

for (const type of ['ordered_list', 'unordered_list', 'callout']) {
  for (const refKey of ['asset_id', 'image_id']) for (const poolKey of ['id', 'image_id', 'asset_id']) {
    test(`article block media ${type} resolves ${refKey} through pool ${poolKey} and ignores inline URL`, () => {
      const h = articleMediaHarness();
      const parent = h.content(mediaArticle([{ type, items: ['Check'], text: 'Note', images: [{ [refKey]: 'mapped', url: 'https://provider.example/inline' }] }],
        [{ [poolKey]: 'mapped', url: mediaURL('authorized') }]));
      assert.deepEqual(mediaIDs(parent), ['mapped']);
      const img = mediaDescendants(parent, 'img')[0];
      assert.equal(img.src, 'https://cars.example/v1/catalog/images/v2.authorized');
      assert.equal(img.referrerPolicy, 'no-referrer');
    });
  }
  const unavailable = [
    ['missing mapping', { asset_id: 'absent', url: mediaURL('inline') }, []],
    ['absent ID', { url: mediaURL('inline') }, [{ id: 'unrelated', url: mediaURL('safe') }]],
    ['missing URL', { asset_id: 'a' }, [{ id: 'a' }]],
    ['unavailable asset', { asset_id: 'a' }, [{ id: 'a', unavailable: true }]],
    ...['https://provider.example/image.png', 'javascript:alert(1)', 'data:image/png;base64,YQ==',
      '/images/unsafe.png', '/v1/catalog/images/notopaque', '//provider.example/v1/catalog/images/v2.a',
      'https://user:pass@cars.example/v1/catalog/images/v2.a', '/v1/catalog/images/v2.a?token=x', '/v1/catalog/images/v2.a#x']
      .map(url => [url, { asset_id: 'a' }, [{ id: 'a', url }]]),
  ];
  for (const [name, ref, images] of unavailable) {
    test(`article block media ${type} renders unavailable figure for ${name}`, () => {
      const h = articleMediaHarness(), parent = h.content(mediaArticle([{ type, items: ['Check'], text: 'Note', images: [ref] }], images));
      const figures = mediaDescendants(parent, 'figure');
      assert.equal(figures.length, 1);
      assert.deepEqual(mediaTags(figures[0]), ['p']);
      assert.equal(figures[0].children[0].textContent, 'Illustration unavailable.');
      assert.equal(figures[0].children[0].className, 'image-missing');
      assert.deepEqual(mediaIDs(parent), []);
      assert.equal(mediaDescendants(parent, 'figcaption').length, 0);
    });
  }
  for (const [name, refAlt, poolAlt, expectedAlt, captions] of [
    ['reference alt', '<b>Pump orientation</b>', 'Pool alt', '<b>Pump orientation</b>', ['<b>Pump orientation</b>']],
    ['absent reference alt', undefined, 'Pool alt', 'Pool alt', []],
    ['empty reference alt', '', 'Pool alt', 'Pool alt', []],
    ['default alt', undefined, undefined, 'Article illustration', []],
  ]) {
    test(`article block media ${type} keeps exact ${name} and caption policy`, () => {
      const h = articleMediaHarness(), parent = h.content(mediaArticle([{ type, items: ['Check'], text: 'Note', images: [{ asset_id: 'a', alt: refAlt }] }],
        [{ id: 'a', url: mediaURL('a'), alt: poolAlt }]));
      assert.equal(mediaDescendants(parent, 'img').length, 1);
      assert.equal(mediaDescendants(parent, 'img')[0].alt, expectedAlt);
      const renderedCaptions = mediaDescendants(parent, 'figcaption');
      assert.deepEqual(renderedCaptions.map(n => n.textContent), captions);
      assert.ok(renderedCaptions.every(n => n.children.length === 0), 'HTML-like caption stays inert text');
    });
  }
}

test('ordered article lists retain authored starts and item numbers as native attributes', () => {
  const h = articleMediaHarness();
  const parent = h.content(mediaArticle([
    { type: 'ordered_list', start: 0, items: [
      'Remove',
      { text: 'Inspect', number: -3, blocks: [
        { type: 'ordered_list', start: -2147483648, items: [{ text: 'Nested', number: 2147483647 }] },
      ] },
      'Fit',
      { text: 'Zero', number: 0 },
      { text: 'Fraction', number: 1.5 },
      { text: 'Out of range', number: 2147483648 },
      { text: 'String ordinal', number: '9' },
    ] },
    { type: 'ordered_list', items: ['Legacy sequence'] },
    { type: 'unordered_list', start: 6, items: [{ text: 'Bullet', number: 8 }] },
    { type: 'ordered_list', start: 2147483648, items: ['Invalid start'] },
  ]));
  assert.deepEqual(mediaTags(parent), ['ol', 'ol', 'ul', 'ol']);
  const [ordered, legacy, bullet, invalid] = parent.children;
  assert.equal(ordered.getAttribute('start'), '0');
  assert.deepEqual(ordered.children.map(item => item.getAttribute('value')), [null, '-3', null, '0', null, null, null]);
  const [nested] = mediaDescendants(ordered, 'ol');
  assert.equal(nested.getAttribute('start'), '-2147483648');
  assert.equal(nested.children[0].getAttribute('value'), '2147483647');
  assert.deepEqual([legacy, bullet, invalid].map(list => list.getAttribute('start')), [null, null, null]);
  assert.deepEqual([legacy, bullet, invalid].map(list => list.children[0].getAttribute('value')), [null, null, null]);
  assert.equal(legacy.textContent, 'Legacy sequence');
});

test('article block media object list item retains its own image alongside block sibling', () => {
  const h = articleMediaHarness(), parent = h.content(mediaArticle([
    { type: 'ordered_list', items: [{ text: 'Check', images: [{ asset_id: 'item' }] }], images: [{ asset_id: 'block' }] },
  ], [{ id: 'block', url: mediaURL('block') }, { id: 'item', url: mediaURL('item') }]));
  assert.deepEqual(mediaTags(parent), ['ol', 'figure']);
  assert.deepEqual(mediaTags(parent.children[0]), ['li']);
  assert.deepEqual(mediaIDs(parent.children[0].children[0]), ['item']);
  assert.deepEqual(mediaIDs(parent), ['item', 'block']);
});
for (const images of [undefined, []]) {
  test(`article block media empty ${images ? 'array' : 'absent'} media preserves text and native structure`, () => {
    const h = articleMediaHarness(), parent = h.content(mediaArticle([
      { type: 'ordered_list', items: ['Check'], images },
      { type: 'unordered_list', items: ['Install'], images },
      { type: 'callout', text: 'Keep clear.', images },
    ], [{ id: 'unused', url: mediaURL('unused') }]));
    assert.deepEqual(mediaTags(parent), ['ol', 'ul', 'aside']);
    assert.deepEqual(mediaIDs(parent), []);
    const aside = parent.children[2];
    assert.deepEqual(mediaTags(aside), ['strong', 'div']);
    assert.deepEqual(mediaTags(aside.children[1]), ['span']);
    assert.equal(aside.children[0].textContent, 'Note');
    assert.equal(aside.children[1].textContent, 'Keep clear.');
  });
}

for (const [origin, state, retryable] of [
  ['source', 'fetching', false], ['source', 'failed', true],
  ['source', 'failed', false], ['source', 'needs_review', false], ['canonical', 'completed', false],
]) {
  test(`article block media actual renderArticle retains ${origin}/${state}/${retryable} UI policy`, () => {
    const h = articleMediaHarness();
    h.render(mediaArticle([{ type: 'paragraph', text: 'Old view' }], [], { view_revision: 'old' }));
    const article = mediaArticle([
      { type: 'ordered_list', items: ['Check'], images: [{ asset_id: 'list' }] },
      { type: 'callout', label: 'Warning', text: 'Keep clear.', images: [{ asset_id: 'callout' }] },
    ], [{ id: 'callout', url: mediaURL('callout') }, { id: 'list', url: mediaURL('list') }], {
      content_origin: origin, processing: { job_id: 'job', state, retryable }, complete: origin === 'canonical',
      source_review: { available: true, url: mediaSourceURL },
      steps: [{ instructions: ['Conflicting legacy step'], images: [{ id: 'legacy', url: mediaURL('legacy') }] }], body: 'Conflicting body',
    });
    const before = JSON.stringify(article), parent = h.render(article);
    assert.deepEqual(mediaIDs(parent), ['list', 'callout']);
    assert.deepEqual(mediaTags(parent), ['ol', 'figure', 'aside']);
    assert.equal(parent.textContent.includes('Conflicting'), false);
    assert.equal(h.nodes.get('article-kind').textContent, '');
    assert.equal(h.nodes.get('article-limits').hidden, article.complete);
    assert.doesNotMatch(h.context.document.body.textContent, /source|update|review|processing|rewrite/i);
    assert.equal(h.nodes.get('print').disabled, false);
    assert.equal(h.context.document.body.dataset.printable, 'true');
    assert.equal(JSON.stringify(article), before, 'rendering cannot change origin or completion');
    h.render(mediaArticle([], [], { view_revision: 'unreadable' }));
    assert.equal(h.nodes.get('print').disabled, true);
    assert.equal(h.context.document.body.dataset.printable, 'false');
  });
}

test('nested figures remain in place without inline evidence links', () => {
  const figure = { type: 'image', block_id: 'article:figure:2', asset_id: 'drawing', evidence_ids: ['page-1'] };
  const blocks = [{ type: 'table', rows: [[{ blocks: [{ ...figure, block_id: 'article:figure:1' }, figure] }]] }];
  const images = [{ id: 'drawing', url: mediaURL('figure') }];
  const h = articleMediaHarness();
  const content = h.render(mediaArticle([
    { type: 'paragraph', block_id: 'article:introduction', text: 'Rewritten introduction' },
    ...blocks,
  ], images, { content_origin: 'canonical', source_review: { available: true, url: mediaSourceURL } }));
  assert.deepEqual(mediaDescendants(content, 'a'), []);
  assert.deepEqual(mediaIDs(mediaDescendants(content, 'td')[0]), ['drawing', 'drawing']);
});

test('schedule footnote breaks stay readable without interpreting other markup', () => {
  const first = '(S) Service warranty requirement.';
  const second = '(E) Emissions warranty requirement.';
  const last = '(B) Both requirements. <em>Preserve other markup as text.</em>';
  const text = `${first}<br/>${second}<br />${last}`;
  const blocks = [
    { type: 'callout', label: 'Footnote', text },
    { type: 'callout', label: 'Note', text: 'Keep this literal <br/> in a regular note.' },
  ];
  const h = articleMediaHarness();
  const content = h.render(mediaArticle(blocks, [], {
    content_origin: 'canonical',
    service_schedule: 'Severe Service',
    source_review: { available: true, url: mediaSourceURL },
  }));
  assert.equal(h.nodes.get('article-kind').textContent, 'Severe Service');
  const [footnote, note] = mediaDescendants(content, 'aside');
  assert.equal(mediaDescendants(footnote, 'br').length, 2);
  assert.equal(mediaDescendants(footnote, 'em').length, 0);
  assert.equal(mediaDescendants(footnote, 'div')[0].textContent, first + second + last);
  assert.equal(mediaDescendants(note, 'br').length, 0);
  assert.match(note.textContent, /literal <br\/>/);
});

for (const type of ['ordered_list', 'unordered_list', 'callout']) {
  test(`article block media ${type} omits evidence links and retries figures only for the current generation`, async () => {
    const renewals = [];
    const h = articleMediaHarness();
    h.context.renewMedia = (g, img) => renewals.push({ g, img });
    const parent = h.content(mediaArticle([
      { type, items: ['Check'], text: 'Careful', images: [{ asset_id: 'a' }], evidence_ids: ['e-7'], source_locator: 'body[3]' },
      { type: 'paragraph', text: 'After' },
    ], [{ id: 'a', url: mediaURL('a') }], { source_review: { url: mediaSourceURL } }));
    assert.deepEqual(mediaTags(parent), type === 'callout' ? ['aside', 'p'] : [type === 'ordered_list' ? 'ol' : 'ul', 'figure', 'p']);
    assert.deepEqual(mediaDescendants(parent, 'a'), []);
    const [img] = mediaDescendants(parent, 'img');
    assert.ok(img, 'new block figure must expose the existing error handler');
    img.dispatch('error');
    await Promise.resolve();
    assert.equal(renewals.length, 1); assert.equal(renewals[0].img, img); assert.equal(renewals[0].g, h.g);
    h.navigation.next();
    img.dispatch('error');
    assert.equal(renewals.length, 1);
  });
}

function renewalFixture() {
  return mediaArticle([
    { type: 'ordered_list', items: ['Check'], images: [{ asset_id: 'list' }] },
    { type: 'callout', text: 'Careful', images: [{ asset_id: 'callout' }] },
  ], [{ id: 'list', url: mediaURL('old-list') }, { id: 'callout', url: mediaURL('old-callout') }]);
}
const renewedArticle = () => ({ data: { article: { ...renewalFixture(), images: [
  { id: 'list', url: mediaURL('new-list') }, { id: 'callout', url: mediaURL('new-callout') },
] } } });

test('unchanged article polls keep decoded and in-flight figures on their current requests', () => {
  const h = articleMediaHarness();
  const parent = h.render(renewalFixture());
  const [loaded, pending] = mediaDescendants(parent, 'img');
  Object.assign(loaded, { complete: true, naturalWidth: 24 });
  Object.assign(pending, { complete: false, naturalWidth: 0 });
  const originals = [loaded.src, pending.src];
  const incoming = renewedArticle().data.article;
  h.render({ ...incoming, processing: { job_id: 'workshop-reader', state: 'rewriting' } });
  assert.deepEqual(mediaDescendants(parent, 'img'), [loaded, pending]);
  assert.deepEqual([loaded.src, pending.src], originals);
  assert.deepEqual([loaded.dataset.replacement, pending.dataset.replacement], [undefined, undefined]);
  assert.doesNotMatch(h.context.document.body.textContent, /rewrite/i);

  h.render({ ...incoming, view_revision: 'published-view' });
  const [nextLoaded, nextPending] = mediaDescendants(parent, 'img');
  assert.notEqual(nextLoaded, loaded);
  assert.notEqual(nextPending, pending);
  assert.deepEqual([nextLoaded.src, nextPending.src], [
    'https://cars.example/v1/catalog/images/v2.new-list',
    'https://cars.example/v1/catalog/images/v2.new-callout',
  ]);
});

test('article block media actual renewal shares one request and reconciles both shapes once per revision', async () => {
  const pending = deferredAuthOperation(), calls = [];
  const h = articleMediaHarness({ requestArticleJSON: (path, options) => { calls.push({ path, options }); return pending.promise; } });
  const parent = h.render(renewalFixture()), images = mediaDescendants(parent, 'img');
  assert.equal(images.length, 2);
  const renewal = Promise.all(images.map(img => h.context.renewMedia(h.g, img)));
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/v1/catalog/vehicles/v/articles/a?region=US'); assert.equal(calls[0].options.signal, h.g.signal);
  pending.resolve(renewedArticle()); await renewal;
  assert.deepEqual(mediaDescendants(parent, 'img'), images, 'stable revision retains image nodes');
  assert.deepEqual(images.map(n => n.src), ['https://cars.example/v1/catalog/images/v2.new-list', 'https://cars.example/v1/catalog/images/v2.new-callout']);
  assert.deepEqual(images.map(n => n.dataset.replacement), ['1', '1']);
  images[0].dispatch('error'); images[1].dispatch('error');
  assert.equal(calls.length, 1);
  assert.deepEqual(mediaIDs(parent), []);
  assert.equal(mediaDescendants(parent, 'figure')[0].textContent, 'Illustration unavailable. Refresh this article to try again.');
});

for (const race of ['same revision metadata', 'canonical publication', 'withdrawal', 'detail not found']) {
  test(`concurrent article detail responses preserve ${race}`, async () => {
    const { requestArticleJSON } = await import('./workshop/catalog.mjs');
    const { readArticle } = await import('./workshop/article-read.mjs');
    const id = '33333333-3333-4333-8333-333333333333';
    const vehicle = { id: '11111111-1111-4111-8111-111111111111', region: 'US' };
    const detail = `/v1/catalog/vehicles/${vehicle.id}/articles/${id}`;
    const source = mediaArticle([
      { type: 'paragraph', text: 'Synthetic retained procedure' },
      { type: 'image', asset_id: 'figure' },
    ], [{ id: 'figure', url: mediaURL('fixture-expired') }], {
      id, view_revision: 'fixture-source-view',
      processing: { job_id: 'fixture-job', state: 'rewriting' },
    });
    const needsReview = { ...source, processing: { job_id: 'fixture-job', state: 'needs_review' } };
    const renewal = { ...source, images: [{ id: 'figure', url: mediaURL('fixture-fresh') }] };
    const published = { ...renewal, view_revision: 'fixture-canonical-view', content_origin: 'canonical',
      document: { blocks: [{ type: 'paragraph', text: 'Synthetic published procedure' }, { type: 'image', asset_id: 'figure' }] },
      processing: { job_id: 'fixture-job', state: 'completed' } };
    const wire = article => new Response(JSON.stringify({ version: 'v1', configuration: vehicle, article }));
    const firstWait = deferredAuthOperation(), allowPoll = deferredAuthOperation();
    const secondStarted = deferredAuthOperation(), older = deferredAuthOperation();
    const requests = [];
    let clock = 0;
    const h = articleMediaHarness({
      session: { state: { authenticated: true, mode: 'firebase', csrf: 'fixture' } },
      vehicle, articlePath: () => detail, stage() {},
      requestArticleJSON: (path, options) => requestArticleJSON(path, {
        ...options, fetcher: async (_url, { method }) => {
          requests.push([method, path]);
          assert.equal(options.signal, h.g.signal);
          if (requests.length === 1) return wire(source);
          if (requests.length === 2) {
            secondStarted.resolve();
            return older.promise;
          }
          if (requests.length === 3) return wire(race === 'same revision metadata' ? needsReview : published);
          assert.equal(race, 'canonical publication');
          assert.equal(requests.length, 4);
          return wire(needsReview);
        },
      }),
      readArticle: (read, options) => readArticle(read, {
        ...options, now: () => clock,
        async wait(ms) { clock += ms; firstWait.resolve(); await allowPoll.promise; },
      }),
    });
    runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
    const opening = h.context.loadArticle(id, h.g);
    await firstWait.promise;
    const body = h.nodes.get('article-content');
    const failed = mediaDescendants(body, 'img')[0];
    const expected = [['POST', detail + '/prepare?region=US'], ['GET', detail + '?region=US'], ['GET', detail + '?region=US']];
    if (race === 'canonical publication' || race === 'detail not found') {
      allowPoll.resolve();
      await secondStarted.promise;
      await h.context.renewMedia(h.g, failed);
      assert.equal(body.textContent, 'Synthetic published procedure');
      if (race === 'detail not found') {
        older.resolve(new Response(JSON.stringify({ error: { code: 'CATALOG_NOT_FOUND' } }), { status: 404 }));
        await assert.rejects(opening, { status: 404, code: 'CATALOG_NOT_FOUND' });
        assert.equal(body.textContent, '');
        assert.equal(h.nodes.get('print').disabled, true);
        assert.equal(h.nodes.get('article-title').textContent, 'Article unavailable');
      } else {
        older.resolve(wire(needsReview));
        await opening;
        assert.equal(body.textContent, 'Synthetic published procedure');
        assert.equal(h.context.currentArticle.processing.state, 'completed');
        assert.equal(h.statuses.at(-1).message, 'Article ready.');
        assert.deepEqual(requests, expected);

        await h.context.renewMedia(h.g, mediaDescendants(body, 'img')[0]);
        assert.equal(body.textContent, 'Synthetic retained procedure');
        assert.equal(h.context.currentArticle.processing.state, 'needs_review');
        expected.push(['GET', detail + '?region=US']);
      }
    } else {
      const refreshing = h.context.renewMedia(h.g, failed);
      await secondStarted.promise;
      allowPoll.resolve();
      await opening;
      if (race === 'same revision metadata') {
        assert.equal(h.context.currentArticle.processing.state, 'needs_review');
        older.resolve(wire(renewal));
        await refreshing;
        assert.equal(h.context.currentArticle.processing.state, 'needs_review');
        assert.equal(h.statuses.at(-1).message, 'Article ready.');
        assert.equal(failed.src, 'https://cars.example/v1/catalog/images/v2.fixture-fresh');
      } else {
        assert.equal(body.textContent, 'Synthetic published procedure');
        older.resolve(new Response(JSON.stringify({ error: { code: 'CATALOG_WITHDRAWN' } }), { status: 410 }));
        await refreshing;
        assert.equal(body.textContent, '');
        assert.equal(h.nodes.get('print').disabled, true);
        assert.equal(h.g.current(), false);
        assert.equal(h.shows.at(-1), 'welcome');
      }
    }
    assert.deepEqual(requests, expected);
  });
}

test('a superseded article response still contributes its retry delay to an active read', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const current = { status: 200, data: { article: mediaArticle([], [], {
    processing: { job_id: 'fixture-job', state: 'rewriting' },
  }) } };
  const older = { ...current, retryAfterSeconds: 4 };
  const finished = { data: { article: mediaArticle([{ type: 'paragraph', text: 'Ready' }]) } };
  const responses = [older, finished], updates = [], waits = [];
  let clock = 0;
  await readArticle(async () => responses.shift(), {
    now: () => clock,
    async wait(ms) { waits.push(ms); clock += ms; },
    selectResponse: response => response === older ? current : response,
    onUpdate: response => updates.push(response),
  });
  assert.deepEqual(updates, [current, finished]);
  assert.deepEqual(waits, [4000]);
});

test('a figure that fails later reuses the refreshed article links', async () => {
  let requests = 0;
  const h = articleMediaHarness({ requestArticleJSON: async () => { requests++; return renewedArticle(); } });
  const [first, later] = mediaDescendants(h.render(renewalFixture()), 'img');
  await h.context.renewMedia(h.g, first);
  assert.equal(first.src, 'https://cars.example/v1/catalog/images/v2.new-list');
  assert.equal(later.src, 'https://cars.example/v1/catalog/images/v2.old-callout');
  await h.context.renewMedia(h.g, later);
  assert.equal(later.src, 'https://cars.example/v1/catalog/images/v2.new-callout');
  assert.equal(later.isConnected, true);
  assert.equal(requests, 1);
});

test('only a matching article detail can renew failed or unloaded figures', async t => {
  const blocks = Array.from({ length: 7 }, (_, n) => ({ type: 'image', asset_id: `figure-${n}` }));
  const images = suffix => blocks.map(({ asset_id: id }) => ({ id, url: mediaURL(`${id}-${suffix}`) }));
  for (const region of ['US', 'CA']) {
    await t.test(region, async () => {
      let now = 1000, reads = 0;
      const vehicle = { id: routeConfiguration, region: 'US' };
      const h = articleMediaHarness({
        Date: { now: () => now }, vehicle,
        session: { state: { authenticated: true, mode: 'firebase' } },
        async requestArticleJSON() {
          reads++;
          return { status: 200, data: { configuration: { ...vehicle, region }, article: mediaArticle(blocks, images('new')) } };
        },
      });
      const content = h.render(mediaArticle(blocks, images('old')));
      const figures = mediaDescendants(content, 'img');
      const [decoded, failed] = figures, deferred = figures.at(-1);
      decoded.dispatch('load');
      failed.complete = true;
      now += 301_000;
      await h.context.renewMedia(h.g, failed);

      assert.equal(reads, 1);
      assert.ok(decoded.src.endsWith('figure-0-old'));
      assert.equal(deferred.dataset.replacement, undefined);
      if (region === 'US') {
        assert.deepEqual(mediaDescendants(content, 'img'), figures);
        assert.ok(failed.src.endsWith('figure-1-new'));
        assert.equal(failed.dataset.replacement, '1');
        assert.ok(deferred.src.endsWith('figure-6-new'));
      } else {
        assert.equal(failed.isConnected, false);
        assert.match(content.textContent, /Illustration unavailable/);
        assert.ok(figures.every(img => img.src.endsWith('-old')));
      }
    });
  }
});

for (const content_origin of ['source', 'canonical']) {
  test(`a delayed ${content_origin} article figure renews expired media with a fresh scoped read`, async () => {
    let now = 1000, reads = 0;
    function nextImages() {
      const revision = ++reads;
      return ['list', 'callout'].map(id => ({ id, url: mediaURL(`${id}-${revision}`) }));
    }
    const article = { ...renewalFixture(), content_origin };
    const h = articleMediaHarness({
      Date: { now: () => now },
      requestArticleJSON: async () => ({ status: 200, data: { article: { ...article, images: nextImages() } } }),
    });
    const body = h.render(article);
    const [first, late] = mediaDescendants(body, 'img');
    await h.context.renewMedia(h.g, first);
    assert.ok(first.src.endsWith('list-1'));
    now += 301_000;
    await h.context.renewMedia(h.g, late);
    assert.equal(reads, 2);
    assert.ok(late.src.endsWith('callout-2'));
    assert.ok(late.isConnected);
  });
}

test('same-navigation publication prevents an outstanding media renewal from restoring the old revision', async () => {
  const pending = deferredAuthOperation();
  const h = articleMediaHarness({ requestArticleJSON: () => pending.promise });
  const parent = h.render(renewalFixture());
  const first = mediaDescendants(parent, 'img')[0];
  const renewal = h.context.renewMedia(h.g, first);
  const published = { ...renewedArticle().data.article, content_origin: 'canonical', view_revision: 'publication' };
  h.render(published);
  const next = mediaDescendants(parent, 'img')[0];
  assert.notEqual(next, first);
  pending.resolve({ data: { article: renewalFixture() } });
  await renewal;
  assert.equal(h.context.currentArticle.view_revision, 'publication');
  assert.equal(mediaDescendants(parent, 'img')[0], next);
  assert.equal(h.context.articleImageRefresh, null);
});

test('media renewal replaces only failed figures', async () => {
  const h = articleMediaHarness({ requestArticleJSON: async () => renewedArticle() });
  const article = h.render(renewalFixture());
  const [failed, healthy] = mediaDescendants(article, 'img');
  await h.context.renewMedia(h.g, failed);
  assert.equal(failed.src, 'https://cars.example/v1/catalog/images/v2.new-list');
  assert.equal(failed.dataset.replacement, '1');
  assert.equal(healthy.src, 'https://cars.example/v1/catalog/images/v2.old-callout');
  assert.equal(healthy.dataset.replacement, undefined);
});

test('a stalled visible figure renews once and then shows an unavailable message', async () => {
  const timers = new Map();
  let observe, nextTimer = 0, reads = 0, disconnected = 0;
  const h = articleMediaHarness({
    session: { state: { mode: 'firebase', authenticated: true } },
    IntersectionObserver: class {
      constructor(callback) { observe = callback; }
      observe() {}
      disconnect() { disconnected++; }
    },
    setTimeout(callback, delay) {
      assert.equal(delay, 8000);
      timers.set(++nextTimer, callback);
      return nextTimer;
    },
    clearTimeout: id => timers.delete(id),
    requestArticleJSON: async () => { reads++; return renewedArticle(); },
  });
  const parent = h.render(renewalFixture());
  const [near, far] = mediaDescendants(parent, 'img');
  const expire = async () => {
    assert.equal(timers.size, 1);
    const [id, callback] = [...timers][0];
    timers.delete(id);
    callback();
    await new Promise(setImmediate);
  };
  observe([{ target: far, isIntersecting: false }, { target: near, isIntersecting: true }]);
  await expire();
  assert.equal(reads, 1);
  assert.equal(near.dataset.replacement, '1');
  assert.match(near.src, /new-list/);
  assert.match(far.src, /old-callout/);
  await expire();
  assert.equal(reads, 1);
  assert.match(parent.textContent, /Illustration unavailable/);
  observe([{ target: far, isIntersecting: true }]);
  assert.equal(timers.size, 1);
  far.complete = true;
  far.naturalWidth = 600;
  far.dispatch('load');
  assert.equal(timers.size, 0);
  h.navigation.clear();
  h.context.resetReaderContent();
  assert.equal(disconnected, 1);
});

for (const status of [401, 403, 410]) {
  test(`article block media actual renewal ${status} invalidates protected content and generation`, async () => {
    const h = articleMediaHarness({ requestArticleJSON: async () => { throw Object.assign(new Error('Access unavailable'), { status }); } });
    h.render(renewalFixture());
    for (const id of ['articles', 'library-items']) h.nodes.get(id).textContent = 'Protected';
    const image = mediaDescendants(h.nodes.get('article-content'), 'img')[0];
    assert.ok(image); await h.context.renewMedia(h.g, image);
    assert.equal(h.g.current(), false);
    assert.equal(h.g.signal.aborted, true);
    for (const id of ['articles', 'article-content', 'library-items']) assert.equal(h.nodes.get(id).textContent, '', id);
    assert.equal(h.context.currentArticle, null);
    assert.equal(h.context.articleImageRefresh, null);
    assert.equal(h.nodes.get('print').disabled, true);
    assert.equal(h.context.document.body.dataset.printable, 'false');
    assert.deepEqual(h.shows, ['welcome']); assert.equal(h.statuses[0].message, 'Access unavailable'); assert.equal(h.statuses[0].options.error, true);
  });
}
for (const outcome of ['resolve', 'reject']) {
  test(`article block media actual renewal stale ${outcome} preserves newly selected content`, async () => {
    const pending = deferredAuthOperation();
    const h = articleMediaHarness({ requestArticleJSON: () => pending.promise });
    h.render(renewalFixture());
    const image = mediaDescendants(h.nodes.get('article-content'), 'img')[0];
    assert.ok(image); const renewal = h.context.renewMedia(h.g, image);
    h.context.invalidate(); const next = h.navigation.next();
    h.context.renderArticle(mediaArticle([{ type: 'paragraph', text: 'New selected article' }], [], { id: 'b', view_revision: 'view-b' }), next);
    if (outcome === 'resolve') pending.resolve(renewedArticle());
    else pending.reject(Object.assign(new Error('Stale denial'), { status: 403 }));
    await renewal;
    assert.equal(h.nodes.get('article-content').textContent, 'New selected article');
    assert.equal(h.context.currentArticle.id, 'b'); assert.equal(next.current(), true);
    assert.deepEqual(h.shows, []); assert.deepEqual(h.statuses, []);
  });
}

function selectorOptionsHarness(response) {
 const nodes = new Map();
 installActivityText(nodes);
 const $ = id => {
   if (!nodes.has(id)) nodes.set(id, {
     value:'', disabled:false, hidden:true, textContent:'', dataset:{}, options:[], children:[],
     append(...choices) { this.options.push(...choices); this.children.push(...choices); },
     replaceChildren(...children) { this.children = children; },
     addEventListener(event, listener) { this[event] = listener; },
   });
   return nodes.get(id);
 };
 $('workshop-catalog-module').dataset.publicSelectors = 'true';
 class PickerOption {
   constructor(text, value) { Object.assign(this, {text, value}); }
 }
 const statuses=[], displayed=[];
 const requests=[], waits=[];
 let clock = 0;
 const context={ $, rows:{ model: [] }, Option:PickerOption, AbortController, navigation:new NavigationGeneration(),
  DEFAULT_COLLECTION_POLL_INTERVAL_MS, delay: () => new Promise(() => {}),
  document:{ body:{dataset:{}}, createElement:() => ({ addEventListener() {} }) },
  retryAction:null, currentOrder:'', paidOrder:'', stage(){}, selectorPath:()=>'/choices',
  async requestJSON(path, options) {
    requests.push(path);
    if (response instanceof Error) throw response;
    return typeof response === 'function' ? response(path, options) : response;
  },
  session:{ state:{mode:'firebase'} },
  readCollection:(read,options)=>readCollection(read,{
    ...options, attempts:options.attempts ?? 3, now:() => clock,
    async wait(ms) { waits.push(ms); clock += ms; },
  }),
  populate(name,items,desired='') {
    const select = $(name);
    const selected = desired || select.value;
    context.rows[name] = items;
    displayed.push(items);
    select.disabled = !context.pickerHasChoices(name, items);
    select.options = items.map(item => context.pickerOption(context.pickerChoice(name, item)));
    select.value = select.options.some(option => option.value === selected && !option.disabled) ? selected : '';
  },
  recordStatus:(text,options={})=>statuses.push({text,...options}), restoreRoute(){},
 };
 runInNewContext(appSection('function status(', 'function stage(')+appSection('async function operation(', 'function updateURL(')+
  appSection('function pickerChoice(', 'function selectorPath(')+appSection('function canCachePublicSelectors(', 'function renderPurchase(')+
  'const actualStatus = status; status = (text, options = {}) => { recordStatus(text, options); actualStatus(text, options); };',context);
 return {context,$,statuses,displayed,requests,waits,
  load:(desired='',current,initial=null,name='configuration',options)=>context.operation(
    g=>context.loadOptions(name,current?{...g,current}:g,desired,initial,options),()=>context.restoreRoute())};
}

test('the early live make response keeps usable partial rows without scheduling a duplicate read', async () => {
  const items = [{ id: 'buick-truck', make: 'Buick Truck' }];
  const h = selectorOptionsHarness(() => assert.fail('duplicate make request'));
  await h.load('', undefined, Promise.resolve({ items, complete: false }), 'make', { initialIsLive: true });
  assert.equal(h.$('make').disabled, false);
  assert.deepEqual(h.displayed, [items]);
  assert.deepEqual(h.requests, []);
});

test('retrying a model picker after a make change leaves its parent selectors alone', async () => {
  const choices = [{ id: 'available', name: 'Available model' }];
  let discoveryReads = 0;
  const h = selectorOptionsHarness(path => {
    assert.equal(path, '/2010/buick-truck/models');
    if (++discoveryReads === 1) return { items: [], complete: false, hydrating: false };
    return { items: choices, complete: true, hydrating: false };
  });
  h.$('year').value = '2010';
  h.$('make').value = 'buick-truck';
  const { operation } = h.context;
  let pending;
  Object.assign(h.context, {
    names: ['year', 'make', 'model', 'configuration'],
    operation(...args) { return pending = operation(...args); },
    selectorPath(name) {
      assert.equal(name, 'model');
      return `/${h.$('year').value}/${h.$('make').value}/models`;
    },
    invalidate() { h.context.navigation.clear(); },
    show() {}, updateURL() {},
    restoreRoute() { assert.fail('The model retry reloaded the full vehicle route'); },
  });
  runInNewContext(appSection('for (const [index, name] of names.entries())', '$("signin").addEventListener'), h.context);
  h.$('make').change();
  await pending;
  assert.equal(h.$('retry').hidden, false);
  const retry = h.context.retryAction;
  await retry();
  assert.equal(h.$('year').value, '2010');
  assert.equal(h.$('make').value, 'buick-truck');
  assert.deepEqual(h.context.rows.model, choices);
  assert.equal(h.$('retry').hidden, true);
  h.$('make').value = 'cadillac-truck';
  await retry();
  assert.deepEqual(h.requests, ['/2010/buick-truck/models', '/2010/buick-truck/models']);
});

test('Buick Envision offers only eligible engines from the matching truck model and year', async () => {
  const selection = { year: '2024', make: 'buick', model: 'envision' };
  const base = '/v1/catalog/years/2024/makes/buick-truck/models';
  const engine = {
    id: '228f3733-070f-5a76-a853-0ac676a5ea27', year: 2024, region: 'US',
    make: 'Buick Truck', model: 'Envision Awd', engine: '2.0', complete: true,
  };
  const ineligible = [
    { year: 2023 }, { region: 'CA' }, { make: 'Buick' }, { model: 'Envision FWD' },
    { complete: false }, { engine: '' }, { configuration_unresolved: true },
    { engine_variant: 'CNG', engine_variant_market_unverified: true },
  ].map((change, index) => ({ ...engine, id: `00000000-0000-4000-8000-00000000000${index}`, ...change }));
  const requests = [], choices = [];
  await loadModelVariants(selection, {
    makes: [{ id: 'buick' }, { id: 'buick-truck' }], models: [{ id: 'envision' }],
    signal: new AbortController().signal, onChoices: rows => choices.push(...rows),
    async request(path) {
      requests.push(path);
      const items = path === base + '?region=US&stored_only=1'
        ? [{ id: 'envision-awd' }, { id: 'envista' }]
        : [...ineligible, engine, engine];
      return { items, complete: false, hydrating: false };
    },
  });
  assert.deepEqual(requests, [base + '?region=US&stored_only=1', base + '/envision-awd/configurations?region=US&stored_only=1']);
  assert.deepEqual(choices, [{ ...engine, selector: { year: '2024', make: 'buick-truck', model: 'envision-awd' } }]);
  const option = selectorOptionsHarness().context.pickerChoice('configuration', choices[0]);
  assert.equal(option.value, engine.id);
  assert.equal(option.disabled, false);
  assert.match(option.label, /2\.0 L/);
  assert.match(option.label, /AWD/);
});

test('reviewed US trims offer each confirmed body or drive with its own service configuration', async () => {
  const cases = [
    ['1995', 'toyota', 'camry-le', 'toyota', ['camry-coupe-2-door', 'camry-sedan-4-door', 'camry-wagon'], ['2.2', '3.0']],
    ['2007', 'honda', 'odyssey-ex-l', 'honda-truck', ['odyssey'], ['3.5']],
    ['2004', 'hyundai', 'elantra-gt', 'hyundai', ['elantra'], ['2.0']],
    ['2015', 'mazda', 'cx-5-touring', 'mazda-truck', ['cx-5-awd', 'cx-5-fwd'], ['2.5']],
    ['2010', 'honda', 'cr-v-ex-l', 'honda-truck', ['cr-v-2wd', 'cr-v-4wd'], ['2.4']],
    ['2011', 'toyota', 'prius-base', 'toyota', ['prius'], ['1.8']],
    ['2018', 'fiat', '500-ff', 'fiat', ['500'], ['1.4']],
    ['2018', 'subaru', 'outback-2-5i-limited', 'subaru', ['outback'], ['2.5']],
  ];
  for (const [year, make, model, serviceMake, serviceModels, engines] of cases) {
    const base = '/v1/catalog/years/' + year + '/makes/' + serviceMake + '/models';
    const suffix = '?region=US&stored_only=1';
    const configurations = new Map();
    const expected = [];
    const serviceRows = [...serviceModels, 'other-model'].map(id => ({ id }));
    const serviceNames = {
      'camry-coupe-2-door': 'Camry Coupe 2-Door', 'camry-sedan-4-door': 'Camry Sedan 4-Door',
      'camry-wagon': 'Camry Wagon', 'cx-5-awd': 'CX-5 AWD', 'cx-5-fwd': 'CX-5 FWD',
      odyssey: 'Odyssey', elantra: 'Elantra', prius: 'Prius', outback: 'Outback', '500': '500',
      'cr-v-2wd': 'CR-V 2WD', 'cr-v-4wd': 'CR-V 4WD',
    };
    const otherEngine = { mazda: '2.0', subaru: '3.6' };
    for (const target of serviceModels) {
      const valid = engines.map(engine => {
        const id = '00000000-0000-4000-8000-' + String(expected.length + 1).padStart(12, '0');
        expected.push({ id, target, label: engine + ' L · ' + serviceNames[target] });
        return { id, year: Number(year), region: 'US', make: serviceMake, model: serviceNames[target], engine, complete: true };
      });
      const invalid = [
        { year: Number(year) + 1 }, { make: 'other' }, { region: 'CA' }, { model: 'Other' },
        { engine: otherEngine[make] ?? '4.0' }, { trim: 'Other' }, { drivetrain: '4WD' },
        { body_style: 'Convertible' }, { engine_variant: 'DIESEL' }, { configuration_unresolved: true },
        { market_unverified: true }, { engine_variant_market_unverified: true }, { complete: false },
      ].map((change, index) => ({
        ...valid[0], id: '00000000-0000-4000-8001-' + String(index).padStart(12, '0'), ...change,
      }));
      configurations.set(base + '/' + target + '/configurations' + suffix, [...invalid, ...valid]);
    }
    const h = selectorOptionsHarness(path => {
      if (path === '/choices' && make === 'toyota') return { items: [], complete: false, hydrating: false };
      if (path === '/choices') return { items: [{ id: 'unresolved', configuration_unresolved: true }], complete: true };
      if (path === base + suffix) return { items: serviceRows, complete: true };
      return { items: configurations.get(path) ?? [], complete: true };
    });
    h.$('year').value = year;
    h.$('make').value = make;
    h.$('model').value = model;
    h.context.rows.make = [{ id: make }, { id: make + '-truck' }];
    h.context.rows.model = [{ id: model }, ...serviceRows];
    await h.load();
    assert.deepEqual(h.requests, ['/choices', ...(make === serviceMake ? [] : [base + suffix]), ...configurations.keys()]);
    const picker = h.$('configuration');
    assert.equal(picker.disabled, false);
    assert.equal(picker.value, '');
    assert.deepEqual(Array.from(picker.options, option => option.text), expected.map(row => row.label));
    assert.deepEqual(Array.from(picker.options, option => option.value), expected.map(row => row.id));
    for (const [i, choice] of h.context.rows.configuration.entries())
      assert.deepEqual(choice.selector, { year, make: serviceMake, model: expected[i].target });
  }
});

test('2021 BMW 430i Base requires a body choice and keeps xDrive on its own coupe', async () => {
  const models = new Map([
    ['430i-coupe-g22', '430i Coupe G22'],
    ['430i-convertible-g23', '430i Convertible G23'],
    ['430i-xdrive-coupe-g22', '430i Xdrive Coupe G22'],
    ['430i-xdrive-convertible-g23', '430i Xdrive Convertible G23'],
    ['430i-gran-coupe-f36', '430i Gran Coupe F36'],
  ]);
  for (const [model, expected] of [
    ['430i-base', ['430i-coupe-g22', '430i-convertible-g23']],
    ['430i-xdrive-base', ['430i-xdrive-coupe-g22']],
  ]) {
    const h = selectorOptionsHarness(path => {
      if (path === '/choices') return { items: [{ id: 'base', configuration_unresolved: true }], complete: true };
      const target = path.split('/').at(-2);
      const row = { year: 2021, make: 'Bmw', model: models.get(target), region: 'US', complete: true, engine: '2.0' };
      return { items: [{ ...row, id: target + '-other', engine: '3.0' }, { ...row, id: target + '-2.0' }], complete: true };
    });
    h.$('year').value = '2021';
    h.$('make').value = 'bmw';
    h.$('model').value = model;
    h.context.rows.make = [{ id: 'bmw' }];
    h.context.rows.model = [...models.keys()].map(id => ({ id }));
    await h.load();
    const picker = h.$('configuration');
    assert.equal(picker.disabled, false);
    assert.equal(picker.value, '');
    assert.deepEqual(Array.from(picker.options, item => item.value), expected.map(id => id + '-2.0'));
    assert.deepEqual(Array.from(picker.options, item => item.text), model === '430i-base'
      ? ['2.0 L · 430i Coupe (G22)', '2.0 L · 430i Convertible (G23)']
      : ['2.0 L · 430i xDrive Coupe (G22)']);
    for (const [i, row] of h.context.rows.configuration.entries()) {
      assert.deepEqual(row.selector, { year: '2021', make: 'bmw', model: expected[i] });
      assert.equal(row.model, selectorLabel('model', { name: models.get(expected[i]) }));
    }
  }
});

test('2018 Grand Cherokee WK keeps each US engine on the correct drive', async () => {
  const selected = { year: '2018', make: 'jeep', model: 'grand-cherokee-wk' };
  const engineChoices = [];
  await loadModelVariants(selected, {
    makes: [{ id: 'jeep-truck' }], models: [], signal: new AbortController().signal,
    onChoices: choices => engineChoices.push(...choices),
    async request(path) {
      if (path.includes('/configurations?')) {
        const drive = path.includes('-2wd/') ? '2wd' : '4wd';
        const items = ['3.0', '3.6', '5.7', '6.2', '6.4'].map(engine => ({
          id: drive + '/' + engine, region: 'US', year: 2018, make: 'Jeep Truck',
          model: 'Grand Cherokee ' + drive, engine, complete: true,
        }));
        return { items, complete: false };
      }
      return { items: [{ id: 'grand-cherokee-2wd' }, { id: 'grand-cherokee-4wd' }], complete: true };
    },
  });
  assert.deepEqual(engineChoices.map(choice => choice.id), [
    '2wd/3.0', '2wd/3.6', '4wd/3.0', '4wd/3.6', '4wd/5.7', '4wd/6.2', '4wd/6.4',
  ]);
  for (const choice of engineChoices) {
    const drive = choice.id.slice(0, 3);
    assert.equal(choice.selector.model, 'grand-cherokee-' + drive);
    assert.equal(choice.model, 'Grand Cherokee ' + drive.toUpperCase());
  }
});

test('direct Grand Cherokee 2WD selection excludes the 2018 US 5.7 L while saved IDs still restore', () => {
  const { pickerChoice } = selectorOptionsHarness().context;
  const row = { year: 2018, id: 'existing', region: 'US', make: 'Jeep Truck', model: 'Grand Cherokee 2wd', engine: '5.7' };
  assert.ok(pickerChoice('configuration', row).hidden);
  assert.ok(pickerChoice('configuration', row).disabled);
  assert.equal(pickerChoice('configuration', row, 'existing').disabled, false);
  for (const change of [{ year: 2017 }, { region: 'CA' }, { engine: '3.6' }, { model: 'Grand Cherokee 4wd' }]) {
    assert.equal(pickerChoice('configuration', { ...row, ...change }).disabled, false);
  }
});

test('saved CR-V and CX-5 service rows retain their model and drive lettering', () => {
  for (const [name, expected] of [['Cr V 2wd', 'CR-V 2WD'], ['Cr V 4wd', 'CR-V 4WD'], ['Cx 5 Awd', 'CX-5 AWD']]) {
    assert.equal(selectorLabel('model', { name }), expected);
    const h = articleMediaHarness({ vehicle: { year: 2010, model: name, region: 'US' } });
    assert.equal(h.context.vehicleIdentityLabel(), '2010 ' + expected);
  }
});

test('reviewed service choices are scoped to an exact year, make and trim', async () => {
  for (const [year, make, model] of [
    ['2017', 'fiat', '500-ff'], ['2018', 'fiat', '500c-ff'], ['2018', 'fiat', '500e-battery-electric-ff'],
    ['2018', 'fiat', '500-abarth'], ['2018', 'fiat', '500l-bg'], ['2018', 'fiat', '500x-fb'],
    ['1996', 'toyota', 'camry-le'], ['1995', 'other', 'camry-le'], ['1995', 'toyota', 'camry-se'],
    ['2010', 'honda', 'cr-v-lx'], ['2011', 'toyota', 'prius-v'], ['2018', 'subaru', 'outback-3-6r-limited'],
    ['2008', 'honda', 'odyssey-ex-l'], ['2015', 'mazda', 'cx-5-sport'], ['2004', 'hyundai', 'elantra-gls'],
  ]) {
    const requested = [];
    const models = ['500', 'camry-wagon', 'odyssey', 'cx-5-awd', 'elantra', 'cr-v-4wd', 'prius', 'outback'].map(id => ({ id }));
    await loadModelVariants({ year, make, model }, {
      makes: [{ id: make + '-truck' }], models, signal: new AbortController().signal,
      onChoices: () => assert.fail('unexpected service choice'),
      async request(path) {
        requested.push(path);
        return { items: models, complete: true };
      },
    });
    assert.equal(requested.some(path => path.includes('/configurations?')), false);
  }
});

const fiatEngine = {
  id: routeConfiguration, year: 2018, make: 'Fiat', model: '500', region: 'US', engine: '1.4', complete: true,
};
const fiatDirect = { ...fiatEngine, id: 'direct-ff', model: '500 (FF)' };

function fiatPicker(directRead, service = { items: [fiatEngine, fiatEngine], complete: false }) {
  const h = selectorOptionsHarness(path => path.startsWith('/choices') ? directRead(path) : service);
  h.$('year').value = '2018';
  h.$('make').value = 'fiat';
  h.$('model').value = '500-ff';
  h.context.rows.make = [{ id: 'fiat' }];
  h.context.rows.model = ['500-ff', '500', '500-abarth', '500c', '500e', '500x-fwd'].map(id => ({ id }));
  return h;
}

test('2018 Fiat 500 (FF) keeps an existing direct engine without fetching the service model', async () => {
  const h = fiatPicker(() => ({ items: [fiatDirect], complete: true }));
  await h.load();
  assert.deepEqual(h.requests, ['/choices']);
  assert.deepEqual(Array.from(h.$('configuration').options, option => option.value), [fiatDirect.id]);
});

test('2018 Fiat 500 (FF) uses the exact fallback ID for the saved URL, price and article index', async () => {
  const h = fiatPicker(() => ({ items: [], complete: false }));
  await h.load();
  assert.deepEqual(h.requests, ['/choices', '/v1/catalog/years/2018/makes/fiat/models/500/configurations?region=US&stored_only=1']);
  const picker = h.$('configuration');
  assert.deepEqual(Array.from(picker.options, option => option.value), [fiatEngine.id]);
  picker.value = fiatEngine.id;
  let link;
  Object.assign(h.context, {
    names: ['year', 'make', 'model', 'configuration'], vehicle: h.context.rows.configuration[0],
    URLSearchParams, location: { pathname: '/workshop', search: '' },
    history: { pushState(state, title, path) { link = path; } },
  });
  runInNewContext(appSection('const scope = () =>', 'function status(') +
    appSection('function updateURL(', 'function rememberOrderRoute(') +
    'updateURL(); this.priceScope = scope(); this.indexURL = articleRequestPath();', h.context);
  assert.equal(link, '/workshop?year=2018&make=fiat&model=500&configuration=' + fiatEngine.id + '&region=US');
  assert.deepEqual({ ...h.context.priceScope }, { configuration_id: fiatEngine.id, region: 'US' });
  assert.equal(h.context.indexURL, '/v1/catalog/vehicles/' + fiatEngine.id + '/articles?region=US');
});

test('an outstanding Fiat service lookup cannot replace an available direct engine', async () => {
  const service = deferredAuthOperation();
  const h = fiatPicker(path => path === '/choices'
    ? { items: [], complete: false, hydrating: true }
    : { items: [fiatDirect], complete: true }, service.promise);
  await h.load();
  const picker = h.$('configuration');
  picker.value = fiatDirect.id;
  service.resolve({ items: [fiatEngine], complete: true });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(Array.from(picker.options, option => option.value), [fiatDirect.id]);
  assert.equal(picker.value, fiatDirect.id);
});

test('2018 Fiat 500 (FF) gets one choice when the direct engine arrives during discovery or on reopen', async () => {
  for (const reopen of [false, true]) {
    for (const selected of [false, true]) {
      const later = deferredAuthOperation();
      const h = fiatPicker(path => path === '/choices' ? { items: [], complete: false, hydrating: !reopen } : later.promise);
      const loading = h.load();
      if (reopen) await loading;
      else await new Promise(resolve => setImmediate(resolve));
      const picker = h.$('configuration');
      assert.deepEqual(Array.from(picker.options, option => option.value), [fiatEngine.id]);
      if (selected) picker.value = fiatEngine.id;
      later.resolve({ items: [fiatDirect], complete: true });
      if (reopen) await h.context.refreshPicker('configuration');
      else await loading;
      assert.deepEqual(Array.from(picker.options, option => option.value), [selected ? fiatEngine.id : fiatDirect.id]);
      assert.equal(picker.value, selected ? fiatEngine.id : '');
    }
  }
});

test('2016 Cruze VIN entries offer only the matching generation’s US service configurations', async () => {
  const models = ['cruze', 'cruze-limited', 'cruze-gen-ii-vin-b', 'cruze-vin-p'].map(id => ({ id }));
  for (const [model, target, label, expected] of [
    ['cruze-gen-ii-vin-b', 'cruze', 'Cruze', ['1.4']],
    ['cruze-vin-p', 'cruze-limited', 'Cruze Limited', ['1.4', '1.8']],
  ]) {
    const row = { year: 2016, make: 'Chevrolet', model: label, region: 'US', complete: true, engine: '1.4' };
    const candidates = [
      {}, { engine: '1.8' }, { engine: '2.0' }, { year: 2015 }, { region: 'CA' },
      { model: target === 'cruze' ? 'Cruze Limited' : 'Cruze' }, { configuration_unresolved: true },
      { engine_variant_market_unverified: true }, { complete: false },
    ].map((change, index) => ({ ...row, ...change, id: target + '-' + index }));
    const h = selectorOptionsHarness(path => ({
      items: path === '/choices' ? [{ id: 'placeholder', configuration_unresolved: true }] : candidates,
      complete: true,
    }));
    h.$('year').value = '2016';
    h.$('make').value = 'chevrolet';
    h.$('model').value = model;
    h.context.rows.make = [{ id: 'chevrolet' }, { id: 'chevy-truck' }];
    h.context.rows.model = models;
    await h.load();
    assert.deepEqual(h.requests, ['/choices',
      '/v1/catalog/years/2016/makes/chevrolet/models/' + target + '/configurations?region=US&stored_only=1']);
    const picker = h.$('configuration');
    assert.equal(picker.disabled, false);
    assert.deepEqual(Array.from(picker.options, option => option.text), expected.map(engine => engine + ' L · ' + label));
    assert.deepEqual(Array.from(picker.options, option => option.value), expected.map((_, index) => target + '-' + index));
    for (const choice of h.context.rows.configuration)
      assert.deepEqual(choice.selector, { year: '2016', make: 'chevrolet', model: target });
  }
});

test('Cruze service aliases stay scoped to the 2016 Chevrolet VIN entries', async () => {
  for (const [year, make, model] of [
    ['2015', 'chevrolet', 'cruze-vin-p'], ['2017', 'chevrolet', 'cruze-gen-ii-vin-b'],
    ['2016', 'other', 'cruze-vin-p'], ['2016', 'chevrolet', 'cruze-vin-b'],
  ]) {
    const requests = [];
    await loadModelVariants({ year, make, model }, {
      makes: [], models: [{ id: 'cruze' }, { id: 'cruze-limited' }], signal: new AbortController().signal,
      onChoices: () => assert.fail('unexpected alias'),
      async request(path) {
        requests.push(path);
        return { items: [], complete: true };
      },
    });
    assert.deepEqual(requests, []);
  }
});

test('2022 Defender V8 trims replace unresolved options with the exact wheelbase and P525 configuration', async () => {
  const vehicles = [
    { wheelbase: '110', id: '998fb0f9-4ba8-5d44-8c44-164569bc4471' },
    { wheelbase: '90', id: 'be8f9e4d-6b1a-526a-9601-b4bea7dad556' },
  ];
  for (const { wheelbase, id } of vehicles) {
    const canonical = `defender-${wheelbase}-p525-l663`;
    const engine = {
      id, year: 2022, make: 'Land Rover', model: `Defender ${wheelbase} P525 L663`,
      engine: '5.0', region: 'US', complete: true,
    };
    for (const carpathian of [true, false]) {
      const model = `defender-${wheelbase}-v8` + (carpathian ? '-carpathian-edition' : '');
      const h = selectorOptionsHarness(path => {
        const placeholder = { id: 'unresolved', complete: true, configuration_unresolved: true };
        return { items: [path === '/choices' ? placeholder : engine], complete: true };
      });
      h.$('year').value = '2022';
      h.$('make').value = 'land-rover';
      h.$('model').value = model;
      h.context.rows.make = [{ id: 'land-rover' }];
      h.context.rows.model = [model, 'defender-110-p525-l663', 'defender-90-p525-l663',
        `defender-${wheelbase}-p300-l663`, `defender-${wheelbase}-p400-l663`].map(id => ({ id }));
      await h.load();
      assert.deepEqual(h.requests, ['/choices',
        `/v1/catalog/years/2022/makes/land-rover/models/${canonical}/configurations?region=US&stored_only=1`]);
      const picker = h.$('configuration');
      assert.equal(picker.disabled, false);
      assert.equal(picker.options.length, 1);
      assert.equal(picker.options[0].value, id);
      assert.equal(picker.options[0].disabled, false);
      const trim = carpathian ? ' / Carpathian Edition' : '';
      assert.equal(picker.options[0].text, `5.0 L V8${trim} · ${engine.model}`);
      assert.deepEqual(h.context.rows.configuration[0].selector, { year: '2022', make: 'land-rover', model: canonical });
    }
  }
});

test('2022 Defender V8 rejects mismatched P525 engines and limits the alias to the verified year and trim', async () => {
  const selection = { year: '2022', make: 'land-rover', model: 'defender-110-v8-carpathian-edition' };
  const engine = {
    year: 2022, make: 'Land Rover', model: 'Defender 110 P525 L663', engine: '5.0', region: 'US', complete: true,
  };
  const items = [
    { engine: '3.0' }, { engine_variant: 'V6' }, { model: 'Defender 90 P525 L663' },
    { model: 'Defender 110 P400 L663' }, { year: 2023 }, { region: 'CA' }, { configuration_unresolved: true },
  ].map((mismatch, index) => ({ ...engine, id: `mismatch-${index}`, ...mismatch }));
  const requests = [], choices = [];
  for (const change of [{}, { year: '2023' }, { model: 'defender-110-x' }, { make: 'other' }]) {
    await loadModelVariants({ ...selection, ...change }, {
      makes: [], models: [{ id: 'defender-110-p525-l663' }],
      signal: new AbortController().signal, onChoices: rows => choices.push(...rows),
      async request(path) {
        requests.push(path);
        return { items, complete: true };
      },
    });
  }
  assert.deepEqual(requests, [
    '/v1/catalog/years/2022/makes/land-rover/models/defender-110-p525-l663/configurations?region=US&stored_only=1',
  ]);
  assert.deepEqual(choices, []);
});

test('only missing models and unresolved engines schedule additional supplier work', async () => {
  const base = '/v1/catalog/years/2022/makes/cadillac-truck/models';
  const engines = base + '/xt4-awd/configurations?region=US';
  const requests = [], choices = [];
  const row = {
    id: routeConfiguration, year: 2022, region: 'US', make: 'Cadillac Truck', model: 'XT4 AWD',
    engine: '2.0', complete: true,
  };
  await loadModelVariants({ year: '2022', make: 'cadillac', model: 'xt4' }, {
    makes: [{ id: 'cadillac-truck' }], models: [{ id: 'xt4' }],
    signal: new AbortController().signal, onChoices: items => choices.push(...items),
    async request(path) {
      requests.push(path);
      if (path === base + '?region=US&stored_only=1') return { items: [{ id: 'xt6-awd' }], complete: false };
      if (path === base + '?region=US') return { items: [{ id: 'xt4-awd' }], complete: false };
      if (path === engines + '&stored_only=1') return { items: [{ ...row, configuration_unresolved: true }], complete: false };
      return { items: [row], complete: true };
    },
  });
  assert.deepEqual(requests, [base + '?region=US&stored_only=1', base + '?region=US', engines + '&stored_only=1', engines]);
  assert.deepEqual(choices.map(item => item.id), [row.id]);
});

test('an active variant lookup shares the existing work until its engine arrives', async () => {
  const requests = [], choices = [];
  await loadModelVariants({ year: '2015', make: 'cadillac', model: 'ats' }, {
    makes: [{ id: 'cadillac' }], models: [{ id: 'ats-sedan-rwd' }],
    signal: new AbortController().signal, onChoices: items => choices.push(...items),
    async request(path) {
      requests.push(path);
      if (requests.length === 1) return { items: [], hydrating: true, complete: false };
      return { items: [{
        id: routeConfiguration, year: 2015, make: 'Cadillac', model: 'ATS Sedan RWD',
        region: 'US', engine: '2.5', complete: true,
      }], complete: true };
    },
  });
  assert.equal(requests.length, 2);
  assert.ok(requests.every(path => path.endsWith('&stored_only=1')));
  assert.deepEqual(choices.map(item => item.id), [routeConfiguration]);
});

test('Cadillac ATS keeps coupe and sedan drives distinct without including other model lines', async () => {
  const requests = [], choices = [];
  const models = ['ats', 'ats-coupe-rwd', 'ats-sedan-awd', 'ats-v-sedan-awd', 'cts-sedan-awd'];
  await loadModelVariants({ year: '2015', make: 'cadillac', model: 'ats' }, {
    makes: [{ id: 'cadillac' }], models: models.map(id => ({ id })),
    signal: new AbortController().signal, onChoices: rows => choices.push(...rows),
    async request(path) {
      requests.push(path);
      const coupe = path.includes('/ats-coupe-rwd/');
      const row = {
        id: coupe ? routeConfiguration : '3429997f-e7e7-59c7-869a-6f577e6a6ee7',
        year: 2015, make: 'Cadillac', model: coupe ? 'ATS Coupe RWD' : 'ATS Sedan AWD',
        engine: '3.6', region: 'US', complete: true,
      };
      return { items: [row], complete: true };
    },
  });
  const expected = ['ats-coupe-rwd', 'ats-sedan-awd'];
  assert.deepEqual(requests.sort(), expected.map(id =>
    `/v1/catalog/years/2015/makes/cadillac/models/${id}/configurations?region=US&stored_only=1`));
  assert.deepEqual(choices.map(row => row.selector.model).sort(), expected);
});

test('an unresolved sibling still allows a separately labelled Escalade drive from the truck catalog', async () => {
  const choices = [];
  await loadModelVariants({ year: '2018', make: 'cadillac', model: 'escalade-4wd' }, {
    makes: [{ id: 'cadillac' }, { id: 'cadillac-truck' }],
    models: [{ id: 'escalade-4wd' }, { id: 'escalade-awd' }],
    signal: new AbortController().signal, onChoices: rows => choices.push(...rows),
    async request(path) {
      if (path.includes('/cadillac/')) {
        return { items: [{ configuration_unresolved: true }], complete: true };
      }
      if (path.endsWith('/models?region=US&stored_only=1')) {
        return { items: ['escalade-awd', 'escalade-esv-awd', 'escalade-rwd'].map(id => ({ id })), complete: true };
      }
      return { items: [{
        id: routeConfiguration, year: 2018, region: 'US', make: 'Cadillac Truck',
        model: 'Escalade Awd', engine: '6.2', complete: true,
      }], complete: true };
    },
  });
  assert.equal(choices.length, 1);
  assert.equal(selectorLabel('configuration', choices[0]), '6.2 L · Escalade AWD');
  assert.equal(choices[0].selector.model, 'escalade-awd');
});

test('a stored Ford base engine keeps both drives available on a repeat visit', async () => {
  const direct = { id: 'direct', engine: '5.0', complete: true };
  const h = selectorOptionsHarness(path => {
    if (path === '/choices') return { items: [direct], complete: true };
    if (path.endsWith('/models?region=US&stored_only=1')) {
      return { items: [{ id: 'f-150-2wd' }, { id: 'f-150-4wd' }] };
    }
    const drive = path.includes('2wd') ? '2WD' : '4WD';
    return { items: [{
      id: drive, engine: '3.5', year: 2020, make: 'Ford Truck', model: 'F-150 ' + drive, region: 'US', complete: true,
    }] };
  });
  h.$('year').value = '2020';
  h.$('make').value = 'ford';
  h.$('model').value = 'f-150';
  h.context.rows.make = [{ id: 'ford' }, { id: 'ford-truck' }];
  h.context.rows.model = [{ id: 'f-150' }];
  await h.load();
  await new Promise(setImmediate);
  assert.deepEqual(Array.from(h.$('configuration').options, option => option.text),
    ['5.0 L', '3.5 L · F-150 2WD', '3.5 L · F-150 4WD']);
  assert.ok(h.requests.slice(1).every(path => path.endsWith('&stored_only=1')));
});

test('changing vehicles discards a late Ford F-150 engine and skips Raptor and F-250 lookups', async () => {
  const controller = new AbortController();
  const pending = deferredAuthOperation();
  const requests = [], choices = [];
  const base = '/v1/catalog/years/2020/makes/ford-truck/models';
  const loading = loadModelVariants({ year: '2020', make: 'ford', model: 'f-150' }, {
    makes: [{ id: 'ford' }, { id: 'ford-truck' }], models: [{ id: 'f-150' }],
    signal: controller.signal, onChoices: rows => choices.push(...rows),
    async request(path) {
      requests.push(path);
      if (path === base + '?region=US&stored_only=1') {
        const items = ['f-150-4wd', 'f-150-4wd-raptor', 'f-250-4wd'].map(id => ({ id }));
        return { items, complete: true };
      }
      return pending.promise;
    },
  });
  await new Promise(setImmediate);
  controller.abort();
  pending.resolve({ items: [{
    id: routeConfiguration, year: 2020, region: 'US', make: 'Ford Truck',
    model: 'F-150 4WD', engine: '3.5', complete: true,
  }], complete: true });
  await loading;
  assert.deepEqual(requests, [base + '?region=US&stored_only=1', base + '/f-150-4wd/configurations?region=US&stored_only=1']);
  assert.deepEqual(choices, []);
});

test('a delayed unverified engine variant appends disabled and keeps the exact selected option', async () => {
  const first = { id: 'engine-a', engine: '6.0', complete: true };
  const sibling = {
    ...first, id: 'engine-b', engine_variant: 'CNG', engine_variant_market_unverified: true,
  };
  const pending = deferredAuthOperation();
  const h = selectorOptionsHarness(path => path.includes('stored_only') ? pending.promise
    : { items: [first], complete: false });
  await h.load();
  const select = h.$('configuration');
  select.value = first.id;
  const option = select.options[0];
  const statuses = h.statuses.length;
  const reopening = h.context.refreshPicker('configuration');
  await h.context.refreshPicker('configuration');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  assert.equal(select.disabled, false);
  assert.equal(select.value, first.id);
  assert.deepEqual(select.options, [option]);
  pending.resolve({ items: [first, sibling], complete: true });
  await reopening;
  assert.deepEqual(select.options.map(choice => choice.value), [first.id, sibling.id]);
  assert.equal(select.options[0], option);
  assert.equal(select.options[1].text, '6.0 L CNG · Unavailable');
  assert.equal(select.options[1].disabled, true);
  assert.equal(select.value, first.id);
  assert.equal(h.statuses.length, statuses);
  await h.context.refreshPicker('configuration');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
});

test('a picker refresh enables the same engine variant when its market is verified', async () => {
  const first = { id: 'engine-a', engine: '6.0', complete: true };
  const variant = { ...first, id: 'engine-b', engine_variant: 'CNG' };
  const h = selectorOptionsHarness(path => path.includes('stored_only')
    ? { items: [first, variant], complete: true }
    : { items: [first, { ...variant, engine_variant_market_unverified: true }], complete: false });
  await h.load();
  const select = h.$('configuration');
  select.value = first.id;
  const originalOption = select.options[1];

  assert.equal(originalOption.text, '6.0 L CNG · Unavailable');
  await h.context.refreshPicker('configuration');

  assert.equal(select.value, first.id);
  assert.equal(select.options.length, 2);
  assert.equal(select.options[1], originalOption);
  assert.equal(originalOption.text, '6.0 L CNG');
  assert.equal(originalOption.disabled, false);
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
});

test('a placeholder stays hidden until verified and keeps the selected exact engine', async () => {
  const exact = { id: 'exact-engine', engine: '3.5', complete: true };
  const base = { id: 'base', complete: true };
  const unresolved = { ...base, configuration_unresolved: true };
  const h = selectorOptionsHarness(path => path.includes('stored_only')
    ? { items: [exact, base], complete: true }
    : { items: [exact, unresolved], complete: false });
  await h.load(exact.id);
  const select = h.$('configuration');
  const option = select.options[1];
  assert.equal(option.hidden, true);
  assert.equal(option.disabled, true);
  assert.equal(select.value, exact.id);

  await h.context.refreshPicker('configuration');
  assert.equal(select.value, exact.id);
  assert.equal(select.options[1], option);
  assert.equal(option.text, 'Base configuration');
  assert.equal(option.disabled, false);
  assert.equal(option.hidden, false);
});

test('a retired engine link keeps the model and asks for an exact engine without choosing one', async () => {
  const items = ['MZR', 'SKYACTIVG'].map(trim => ({ id: trim, engine: '2.0', trim, complete: true }));
  const h = selectorOptionsHarness({ items, complete: true });
  await h.load('old-2.0');
  const picker = h.$('configuration');
  assert.equal(picker.value, '');
  assert.equal(picker.disabled, false);
  assert.deepEqual(Array.from(picker.options, option => option.text), ['2.0 L / MZR', '2.0 L / SKYACTIV-G']);
  assert.match(h.statuses.at(-1).text, /Choose an engine or trim/);
});

test('an unavailable saved base choice stays unselected and offers an alternative', async () => {
  const unresolved = { id: 'base', configuration_unresolved: true, complete: true };
  const h = selectorOptionsHarness({ items: [unresolved], complete: true });
  await h.load(unresolved.id);
  assert.equal(h.$('configuration').value, '');
  assert.equal(h.$('configuration').options[0].disabled, true);
  assert.match(h.statuses.at(-1).text, /saved engine or trim is unavailable/);
});

test('raw engine choices render while one discovery request looks for a verified option', async () => {
  const unresolved = { id: 'base', configuration_unresolved: true, complete: true };
  const verified = { id: 'exact', engine: '2.0', complete: true };
  const preview = { items: [unresolved], complete: false, discovery_instance: 'scheduler' };
  let h;
  h = selectorOptionsHarness(path => {
    const current = h.$('configuration').options;
    assert.equal(current.length, 1);
    assert.equal(current[0].text, 'Base configuration · Unavailable');
    assert.equal(current[0].disabled, true);
    if (path.includes('stored_only')) return { items: [unresolved, verified], complete: true };
    return { ...preview, hydrating: true };
  });
  await h.load('', undefined, Promise.resolve(preview));
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [350]);
  assert.ok(h.statuses.some(entry => entry.text === 'Checking available engines and trims…'));
  assert.ok(!h.statuses.some(entry => entry.text.includes('You can choose an available option')));
  assert.equal(h.$('configuration').options[1].disabled, false);
});

test('a completed empty provider check keeps a raw-only picker visible without retrying', async () => {
  const unresolved = { id: 'base', configuration_unresolved: true, complete: true };
  const h = selectorOptionsHarness(path => ({
    items: [unresolved], complete: path.includes('stored_only'), hydrating: !path.includes('stored_only'),
  }));
  await h.load();
  await h.context.refreshPicker('configuration');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  assert.equal(h.$('configuration').options[0].disabled, true);
  assert.match(h.statuses.at(-1).text, /Repair coverage is unavailable for this vehicle/);
});

test('an engine reopen follows existing discovery through an idle peer using stored reads', async () => {
  const first = { id: 'engine-a', engine: '3.5', complete: true };
  const second = { id: 'engine-b', engine: '2.7', complete: true };
  const partial = { items: [first], complete: false, discovery_instance: 'scheduler', discovering: true };
  const reads = [
    partial,
    { items: [first], complete: false, discovery_instance: 'peer' },
    { items: [first, second], complete: true },
  ];
  const h = selectorOptionsHarness(() => reads.shift());
  await h.load(first.id);
  await h.context.refreshPicker('configuration');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [4000]);
  assert.equal(h.$('configuration').value, first.id);
  assert.equal(h.$('configuration').options[1].value, second.id);
});

test('a stale reopen is canceled on parent change and never enters the new scope', async () => {
  const first = { id: 'engine-a', engine: '3.5' };
  const pending = deferredAuthOperation();
  let staleSignal;
  let path = '/old-parent';
  const h = selectorOptionsHarness((readPath, { signal }) => {
    if (readPath === '/old-parent?stored_only=1') {
      staleSignal = signal;
      return pending.promise;
    }
    return readPath === '/old-parent' ? { items: [first], complete: false }
      : { items: [{ id: 'current', engine: '5.0' }], complete: true };
  });
  h.context.selectorPath = () => path;
  await h.load();
  const opening = h.context.refreshPicker('configuration');
  h.context.cancelPickerRefreshes();
  path = '/new-parent';
  await h.load();
  pending.resolve({ items: [first, { id: 'stale', engine: '2.7' }], complete: true });
  await opening;
  assert.equal(staleSignal.aborted, true);
  assert.deepEqual(h.$('configuration').options.map(choice => choice.value), ['current']);
  await h.context.refreshPicker('configuration');
  assert.deepEqual(h.requests, ['/old-parent', '/old-parent?stored_only=1', '/new-parent']);
});

test('reopening an incomplete idle model picker checks storage once', async () => {
  const first = { id: 'original', name: 'Original' };
  const sibling = { id: 'new', name: 'New' };
  const h = selectorOptionsHarness(path => path.includes('stored_only')
    ? { items: [first, sibling], complete: false, hydrating: true }
    : { items: [first], complete: false, hydrating: false });
  await h.load('', null, null, 'model');
  assert.deepEqual(h.requests, ['/choices']);
  assert.equal(h.statuses.at(-1).text, 'Choose your vehicle to continue.');
  await h.context.refreshPicker('model');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, []);
  assert.deepEqual(h.$('model').options.map(choice => choice.value), [first.id, sibling.id]);
});

test('a model picker follows active discovery while keeping its first option available', async () => {
  const first = { id: 'enclave-fwd' };
  const late = { id: 'enclave-awd' };
  const partial = { items: [first], complete: false, hydrating: true, discovery_instance: 'current' };
  const active = deferredAuthOperation();
  const stored = [partial, { items: [first, late], complete: true }];
  const h = selectorOptionsHarness(path => path === '/choices' ? partial : stored.shift());
  h.context.delay = (ms) => {
    assert.equal(ms, DEFAULT_COLLECTION_POLL_INTERVAL_MS);
    return active.promise;
  };
  await h.load('', null, null, 'model');
  const select = h.$('model');
  const option = select.options[0];
  select.value = first.id;
  assert.deepEqual(h.requests, ['/choices']);
  assert.equal(select.disabled, false);

  active.resolve();
  await new Promise(setImmediate);
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.equal(select.options[0], option);
  assert.equal(select.value, first.id);
  assert.deepEqual(select.options.map(choice => choice.value), [first.id, late.id]);
  assert.equal(h.context.pickerStates.get('model').incomplete, false);
});

test('a model picker refreshes stored choices only while that make is still selected', async () => {
  const first = { id: 'aura' };
  const late = { id: 'sky' };
  for (const leaveBeforeRefresh of [true, false]) {
    const refreshDelay = deferredAuthOperation();
    const reads = [];
    const h = selectorOptionsHarness((_path, options) => {
      reads.push([options.deferModelRefresh === true, options.optionalModelRefresh === true]);
      return reads.length === 1
        ? { items: [first], complete: false, refresh_deferred: true }
        : { items: [first, late], complete: true };
    });
    h.context.delay = ms => {
      assert.equal(ms, DEFAULT_COLLECTION_POLL_INTERVAL_MS);
      return refreshDelay.promise;
    };
    await h.load('', null, null, 'model');
    assert.deepEqual(reads, [[true, false]]);
    assert.equal(h.$('model').disabled, false);

    if (leaveBeforeRefresh) h.context.cancelPickerRefreshes();
    refreshDelay.resolve();
    await new Promise(setImmediate);
    assert.deepEqual(reads, leaveBeforeRefresh ? [[true, false]] : [[true, false], [false, true]]);
    assert.deepEqual(h.$('model').options.map(option => option.value),
      leaveBeforeRefresh ? [first.id] : [first.id, late.id]);
  }
});

test('a make or model keeps its name and selection when regional evidence changes', async () => {
  for (const [name, id, label] of [
    ['make', 'buick-truck', 'Buick Truck'],
    ['model', 'encore-gx-fwd', 'Encore GX FWD'],
  ]) {
    const choice = { id, name: label };
    const pending = deferredAuthOperation();
    const h = selectorOptionsHarness(path => path.includes('stored_only') ? pending.promise
      : { items: [{ ...choice, market_unverified: true }], complete: false });
    await h.load('', null, null, name);
    const select = h.$(name);
    select.value = id;
    const option = select.options[0];
    assert.equal(option.text, label);
    assert.equal(option.disabled, false);

    const reopening = h.context.refreshPicker(name);
    assert.equal(select.disabled, false);
    pending.resolve({ items: [choice, { id: 'other', name: 'Other' }], complete: true });
    await reopening;

    assert.equal(select.value, id);
    assert.equal(select.options[0], option);
    assert.equal(option.text, label);
    assert.equal(option.disabled, false);
    assert.deepEqual(select.options.map(item => item.value), [id, 'other']);
    assert.equal(h.context.rows[name][0], choice);
    await h.context.refreshPicker(name);
    assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  }
});

test('reselecting a make or model scope renders its incomplete choices before stored refresh finishes', async () => {
  for (const name of ['make', 'model']) {
    const first = { id: 'first' };
    const sibling = { id: 'sibling' };
    const original = { items: [first], complete: false, hydrating: true };
    const pending = deferredAuthOperation();
    const h = selectorOptionsHarness(path => path.includes('stored_only') ? pending.promise : original);
    await h.load('', null, null, name);
    assert.deepEqual(h.requests, ['/choices']);

    await h.load('', null, null, name);
    const select = h.$(name);
    select.value = first.id;
    const option = select.options[0];
    assert.equal(select.disabled, false);
    assert.equal(h.context.pickerStates.get(name).incomplete, true);
    await h.context.refreshPicker(name);
    assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);

    pending.resolve({ items: [first, sibling], complete: false });
    await new Promise(setImmediate);
    assert.equal(select.value, first.id);
    assert.equal(select.options[0], option);
    assert.deepEqual(select.options.map(choice => choice.value), [first.id, sibling.id]);
    assert.equal(h.context.cachedSelector('/choices').complete, false);
  }
});

test('a stale partial-cache refresh cannot add models to another parent or region', async () => {
  const first = { id: 'first' };
  const other = { id: 'other' };
  const pending = deferredAuthOperation();
  let refreshSignal;
  let path = '/first?region=US';
  const h = selectorOptionsHarness((url, { signal }) => {
    if (url === '/first?region=US&stored_only=1') {
      refreshSignal = signal;
      return pending.promise;
    }
    return url.startsWith('/first') ? { items: [first], complete: false, hydrating: true }
      : { items: [other], complete: true };
  });
  h.context.selectorPath = () => path;
  await h.load('', null, null, 'model');
  await h.load('', null, null, 'model');
  h.context.cancelPickerRefreshes();
  path = '/other?region=CA';
  await h.load('', null, null, 'model');

  pending.resolve({ items: [first, { id: 'late' }], complete: true });
  await new Promise(setImmediate);
  assert.equal(refreshSignal.aborted, true);
  assert.deepEqual(h.$('model').options.map(choice => choice.value), [other.id]);
  assert.deepEqual(h.requests, ['/first?region=US', '/first?region=US&stored_only=1', '/other?region=CA']);
  assert.equal(h.context.cachedSelector('/first?region=US').complete, false);
});

test('an incomplete model cache miss still reads normally for a saved choice', async () => {
  const partial = { items: [{ id: 'first' }], complete: false, hydrating: true };
  const missing = new CatalogRequestError('Models temporarily unavailable', { status: 503 });
  const responses = [partial, missing];
  const h = selectorOptionsHarness(() => {
    const response = responses.shift();
    if (response instanceof Error) throw response;
    return response;
  });
  await h.load('', null, null, 'model');
  assert.equal(h.context.cachedSelector('/choices', 'first').complete, false);
  assert.equal(h.context.cachedSelector('/choices', 'missing'), null);
  await h.load('missing', null, null, 'model');
  assert.deepEqual(h.requests, ['/choices', '/choices']);
  assert.equal(h.$('model').value, '');
  assert.equal(h.statuses.at(-1).error, true);
  assert.equal(h.statuses.at(-1).text, missing.message);
});

test('an unpinned year or make stays usable with its first rows', async () => {
  for (const [name, item] of [['year', { year: 2024 }], ['make', { id: 'buick-truck' }]]) {
    const partial = { items: [item], complete: false, hydrating: true };
    const h = selectorOptionsHarness(partial);
    await h.load('', null, name === 'year' ? Promise.resolve(partial) : null, name);
    assert.deepEqual(h.requests, name === 'year' ? [] : ['/choices']);
    assert.deepEqual(h.waits, []);
    assert.deepEqual(h.displayed, [[item]]);
    assert.equal(h.$(name).disabled, false);
    assert.equal(h.$('retry').hidden, true);
  }
});

test('an empty model still polls and settles as soon as stored rows become usable', async () => {
  const empty = { items: [], complete: false, hydrating: true };
  const partial = { ...empty, items: [{ id: 'available' }] };
  const responses = [empty, empty, partial];
  const h = selectorOptionsHarness(() => responses.shift());
  await h.load('', null, null, 'model');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [350, 450]);
  assert.deepEqual(h.displayed, [[], partial.items]);
  assert.equal(h.$('model').disabled, false);
  assert.equal(h.$('retry').hidden, true);
});

test('an empty make or model stops at the first stored probe when discovery has ended', async () => {
  for (const name of ['make', 'model']) {
    const pending = { items: [], complete: false, hydrating: true, discovery_instance: 'one' };
    const h = selectorOptionsHarness(path => path.includes('stored_only') ? { ...pending, hydrating: false } : pending);
    await h.load('', null, null, name);
    assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
    assert.deepEqual(h.waits, [350]);
    assert.equal(h.$(name).disabled, true);
    assert.equal(h.$('retry').hidden, false);
  }
});

test('a live prefetch is the only discovery request when a model list stays empty', async () => {
  const pending = { items: [], complete: false, hydrating: true, discovery_instance: 'one' };
  const replies = [
    { ...pending, hydrating: false, discovery_instance: 'peer' },
    { ...pending, hydrating: false },
  ];
  const h = selectorOptionsHarness(() => replies.shift());
  await h.load('', null, Promise.resolve(pending), 'model', { initialIsLive: true });
  assert.deepEqual(h.requests, ['/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [350, 450]);
  assert.equal(h.$('retry').hidden, false);
});

test('an alternate model keeps polling for a missing saved model', async () => {
  const alternate = { id: 'alternate' };
  const wanted = { id: 'selected' };
  const partial = { items: [alternate], complete: false, hydrating: true };
  const responses = [partial, partial, { ...partial, items: [alternate, wanted] }];
  const h = selectorOptionsHarness(() => responses.shift());
  await h.load(wanted.id, null, null, 'model');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [1500, 1500]);
  assert.equal(h.$('model').value, wanted.id);
});

test('identical hydration snapshots preserve existing option nodes and the selected make', () => {
  const harness = loginRouteHarness('');
  const rows = [{ id: 'toyota', name: 'Toyota' }];
  harness.context.populate('make', rows, 'toyota');
  const first = harness.element('make').options[1];
  harness.context.populate('make', structuredClone(rows));
  assert.equal(harness.element('make').options[1], first);
  assert.equal(harness.element('make').value, 'toyota');
});

test('a failed engine lookup clears the earlier prompt and announces the error only once', async () => {
  const h = selectorOptionsHarness({ items: [], complete: false, hydrating: false });
  h.context.status('Choose your vehicle to continue.', { announceOnly: true });
  await h.load();
  assert.equal(h.$('configuration').disabled, true);
  assert.equal(h.$('completion-status').textContent, '');
  assert.equal(h.$('critical-error').textContent, 'Engines and trims could not be loaded for this model.');
  assert.equal(h.$('activity-text').textContent, h.$('critical-error').textContent);
  assert.equal(h.$('activity-message').textContent, '');
  assert.notEqual(h.$('activity-text').ariaHidden, 'true');
  assert.equal(h.$('retry').textContent, 'Try again');
  assert.equal(h.$('retry').hidden, false);

  h.context.status('Loading engine / trim choices…', { busy: true });
  assert.equal(h.$('critical-error').textContent, '');
  assert.equal(h.$('activity-message').ariaHidden, 'false');
  assert.equal(h.$('retry').hidden, true);
});

test('a partial engine list keeps its coverage check after discovery stops', async () => {
  const items = [{ id: 'v6', engine: '3.6', complete: true }, { id: 'v8', engine: '5.7', complete: true }];
  const h = selectorOptionsHarness(path => ({ items, complete: false, discovering: !path.includes('stored_only') }));
  h.context.rows.model = [{ id: '300-rwd', market_unverified: true }];
  h.$('model').value = '300-rwd';
  await h.load();
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  assert.equal(h.$('configuration').disabled, false);
  assert.deepEqual(h.$('configuration').options.map(option => option.text), ['3.6 L', '5.7 L']);
  assert.match(h.$('activity-text').textContent, /check U.S. repair coverage/);
  assert.equal(h.$('critical-error').textContent, '');
  assert.equal(h.$('retry').textContent, 'Check for more engines');
});

test('settled incomplete engine choices remain selectable and retry schedules once again', async () => {
  const h = selectorOptionsHarness({
    items: [{ id: 'engine', complete: true }], hydrating: false, discovering: false, complete: false,
  });
  h.context.restoreRoute = () => h.load();
  await h.load();
  assert.equal(h.$('configuration').disabled, false);
  assert.match(h.statuses.at(-1).text, /Choose an available engine/);
  assert.equal(h.statuses.some(status => status.error), false);
  assert.equal(h.$('retry').hidden, false);
  assert.equal(h.$('retry').textContent, 'Check for more engines');
  assert.equal(h.$('activity-text').textContent, 'Choose an available engine or trim.');
  assert.equal(h.$('completion-status').textContent, h.$('activity-text').textContent);
  assert.equal(h.$('activity-message').ariaHidden, 'true');
  assert.deepEqual(h.requests, ['/choices']);
  assert.deepEqual(h.waits, []);
  await h.context.retryAction();
  assert.deepEqual(h.requests, ['/choices', '/choices']);
});

test('selectable engine choices expand after one scheduling read and slower storage-only polls', async () => {
  const first = { id: 'engine-a', complete: true };
  const second = { id: 'engine-b', complete: true };
  const partial = { items: [first], hydrating: false, discovering: true, complete: false };
  let checks = 0;
  const h = selectorOptionsHarness(() => {
    if (++checks > 1) {
      assert.equal(h.$('configuration').disabled, false);
      assert.match(h.statuses.at(-1).text, /More engine \/ trim choices are loading/);
    }
    return checks < 3 ? partial : { items: [first, second], hydrating: false, complete: true };
  });
  await h.load();
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [4000, 4000]);
  assert.deepEqual(h.displayed, [[first], [first], [first, second]]);
  assert.equal(h.statuses.at(-1).text, 'Choose your vehicle to continue.');
});

test('a missing saved engine keeps the fast storage-only cadence until its row arrives', async () => {
  const alternate = { id: 'alternate', complete: true };
  const saved = { id: 'saved', complete: true };
  let checks = 0;
  const h = selectorOptionsHarness(() => ({
    items: ++checks < 3 ? [alternate] : [alternate, saved],
    hydrating: false, discovering: true, complete: false,
  }));
  await h.load('saved');
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [1500, 1500]);
  assert.equal(h.$('configuration').value, 'saved');
  assert.equal(h.$('retry').hidden, true);
});

test('an idle peer does not end discovery started by another API instance', async () => {
  const first = { id: 'engine-a', complete: true };
  const second = { id: 'engine-b', complete: true };
  const responses = [
    { items: [first], discovering: true, complete: false, discovery_instance: 'one' },
    { items: [first], complete: false, discovery_instance: 'two' },
    { items: [first, second], complete: false, discovery_instance: 'one' },
  ];
  const h = selectorOptionsHarness(() => responses.shift());
  await h.load();
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1', '/choices?stored_only=1']);
  assert.deepEqual(h.waits, [4000, 4000]);
  assert.deepEqual(h.displayed.at(-1), [first, second]);
  assert.equal(h.$('configuration').disabled, false);
  assert.equal(h.$('retry').hidden, false);
});

test('usable prefetched engine choices appear while the verified-parent scheduling response is pending', async () => {
  const first = { id: 'engine-a', complete: true };
  const second = { id: 'engine-b', complete: true };
  const scheduled = deferredAuthOperation();
  const prefetched = { items: [first], hydrating: false, discovering: false, complete: false };
  const h = selectorOptionsHarness(path => path === '/choices'
    ? scheduled.promise
    : { items: [first, second], hydrating: false, complete: true });
  const load = h.load('', null, Promise.resolve(prefetched));
  try {
    await new Promise(setImmediate);
    assert.deepEqual(h.requests, ['/choices']);
    assert.deepEqual(h.displayed, [[first]]);
    assert.equal(h.$('configuration').disabled, false);
  } finally {
    scheduled.resolve({ ...prefetched, discovering: true });
    await load;
  }
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
  assert.equal(h.displayed.at(-1).length, 2);
  assert.equal(h.$('retry').hidden, true);
});

test('stored make and model choices are selectable before normal discovery replies', async () => {
  for (const [name, id] of [['make', 'buick-truck'], ['model', 'envision-awd']]) {
    const first = { id };
    const stored = { items: [first], complete: false, hydrating: false };
    const discovery = deferredAuthOperation();
    const h = selectorOptionsHarness(() => discovery.promise);
    const loading = h.load('', null, Promise.resolve(stored), name);
    try {
      await new Promise(setImmediate);
      assert.deepEqual(h.requests, ['/choices']);
      assert.deepEqual(h.displayed, [[first]]);
      assert.equal(h.$(name).disabled, false);
      assert.equal(h.context.document.body.dataset.busy, 'false');
    } finally {
      discovery.resolve({ ...stored, hydrating: true, items: [first, { id: 'another' }] });
      await loading;
    }
    assert.deepEqual(h.requests, ['/choices']);
    assert.deepEqual(h.waits, []);
    assert.equal(h.displayed.at(-1).length, 2);
  }
});

test('switching vehicles aborts an in-flight storage-only engine read and ignores its choices', async () => {
  const first = { id: 'engine-a', complete: true };
  const second = { id: 'engine-b', complete: true };
  const stored = deferredAuthOperation();
  let storedSignal;
  const h = selectorOptionsHarness((path, { signal }) => {
    if (path === '/choices') return { items: [first], discovering: true, complete: false };
    storedSignal = signal;
    return stored.promise;
  });
  const load = h.load();
  try {
    await new Promise(setImmediate);
    assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
    assert.deepEqual(h.displayed, [[first]]);
    assert.equal(storedSignal.aborted, false);
  } finally {
    h.context.navigation.clear();
    stored.resolve({ items: [first, second], complete: true });
    await load;
  }
  assert.equal(storedSignal.aborted, true);
  assert.deepEqual(h.displayed, [[first]]);
  assert.deepEqual(h.requests, ['/choices', '/choices?stored_only=1']);
});

test('complete picker rows are reused only in their own scope and within their freshness window', async () => {
  const h = selectorOptionsHarness({ items: [{ id: 'engine' }], hydrating: false, complete: true });
  let time = 0;
  let scope = '/first';
  h.context.performance = { now: () => time };
  h.context.selectorPath = () => scope;
  await h.load();
  await h.load();
  scope = '/second';
  await h.load();
  time = 30_001;
  scope = '/first';
  await h.load();
  assert.deepEqual(h.requests, ['/first', '/second', '/first']);
});

test('explicitly public picker rows are reusable while sign-in settings are pending', async () => {
  for (const [name, item] of [
    ['year', { year: 2024 }],
    ['make', { id: 'buick-truck' }],
    ['model', { id: 'envision-awd' }],
    ['configuration', { id: 'engine', engine: '2.0', complete: true }],
  ]) {
    const h = selectorOptionsHarness({ items: [item], complete: true });
    h.context.session.state.mode = null;
    await h.load('', null, null, name);
    await h.load('', null, null, name);
    assert.deepEqual(h.requests, ['/choices'], name);
    assert.deepEqual(h.displayed, [[item], [item]]);
    assert.equal(h.$(name).options[0].value, String(item.id ?? item.year));
  }
});

test('only public live selector reads can reuse the HTTP cache', async () => {
  const cacheModes = [];
  const h = selectorOptionsHarness((path, options) => {
    cacheModes.push([path, options?.cache]);
    return { items: [{ id: 'engine', complete: true }], complete: true };
  });
  await h.load();
  h.context.session.state.mode = 'local';
  await h.load();
  h.context.session.state.mode = 'firebase';
  h.$('workshop-catalog-module').dataset.publicSelectors = 'false';
  await h.load();
  await h.context.readStoredSelector('/choices', new AbortController().signal, 1000);
  assert.deepEqual(cacheModes, [
    ['/choices', 'default'], ['/choices', 'no-store'], ['/choices', 'no-store'],
    ['/choices?stored_only=1', undefined],
  ]);
});

test('local mode and a private picker shell never use cached selector rows', async () => {
  const h = selectorOptionsHarness({ items: [{ id: 'engine' }], complete: true });
  await h.load();
  h.context.session.state.mode = 'local';
  await h.load();
  await h.load();
  h.$('workshop-catalog-module').dataset.publicSelectors = 'false';
  h.context.session.state.mode = null;
  await h.load();
  h.context.session.state.mode = 'firebase';
  await h.load();
  assert.deepEqual(h.requests, ['/choices', '/choices', '/choices', '/choices', '/choices']);
});

test('a picker shell without a public marker keeps selector reads uncached', async () => {
  const h = selectorOptionsHarness({ items: [{ id: 'engine' }], complete: true });
  delete h.$('workshop-catalog-module').dataset.publicSelectors;
  await h.load();
  await h.load();
  assert.deepEqual(h.requests, ['/choices', '/choices']);
});

test('a prefetched selector miss is checked again after the parent was validated', async () => {
  const h = selectorOptionsHarness({ items: [{ id: 'selected' }], complete: true });
  await h.load('selected', null, Promise.resolve({ items: [], complete: true }));
  assert.deepEqual(h.requests, ['/choices']);
  assert.equal(h.$('configuration').value, 'selected');
});

test('saved rows reuse active discovery and start idle discovery', async () => {
  for (const [state, requests] of [
    [{ hydrating: true }, []],
    [{ discovering: true }, []],
    [{}, ['/choices']],
  ]) {
    const partial = { items: [{ id: 'selected' }], complete: false, ...state };
    for (const name of ['make', 'model', 'configuration']) {
      const discovery = deferredAuthOperation();
      const h = selectorOptionsHarness(() => discovery.promise);
      const restored = h.load('selected', null, Promise.resolve(partial), name);
      try {
        await new Promise(setImmediate);
        assert.equal(h.$(name).disabled, false);
        assert.equal(h.$(name).value, 'selected');
        assert.deepEqual(h.requests, requests);
      } finally {
        discovery.resolve(partial);
        await restored;
      }
    }
  }
});

test('a saved partial route uses stored make and model choices while discovery is active', async () => {
  for (const state of [{ hydrating: true }, { discovering: true }]) {
    const stored = { items: [{ id: 'available' }], complete: false, ...state };
    for (const name of ['make', 'model']) {
      const h = selectorOptionsHarness(stored);
      await h.load('', null, Promise.resolve(stored), name);
      assert.equal(h.$(name).disabled, false);
      assert.deepEqual(h.displayed.at(-1), stored.items);
      assert.deepEqual(h.requests, [], name);
    }
  }
});

test('a missing saved year reports the existing error without repeating the top-level read', async () => {
  const h = selectorOptionsHarness({ items: [{ year: 2020 }], complete: true });
  await h.load('2020', null, Promise.resolve({ items: [{ year: 2021 }], complete: true }), 'year');
  assert.deepEqual(h.requests, []);
  assert.equal(h.statuses.at(-1).error, true);
  assert.match(h.statuses.at(-1).text, /saved vehicle choice is unavailable/);
});

test('canceling a prefetched selector skips its fallback read', async () => {
  const h = selectorOptionsHarness({ items: [{ id: 'selected' }], complete: true });
  const held = deferredAuthOperation();
  const selected = h.load('selected', null, held.promise);
  h.context.navigation.clear();
  held.resolve(null);
  await selected;
  assert.deepEqual(h.requests, []);
  assert.deepEqual(h.displayed, []);
});

test('a selector timeout keeps populated choices usable and offers a retry', async()=>{
 for(const items of [[],[{id:'cfg-1',engine:'2.0L',complete:true}]]) {
  const h=selectorOptionsHarness({items,complete:false,hydrating:true});
  await h.load();
  const last=h.statuses.at(-1);
  assert.equal(Boolean(last.error), !items.length);
  assert.match(last.text, items.length ? /Choose an available engine/ : /loading|load/i);
  assert.doesNotMatch(last.text,/No choices|Choose your vehicle/);
  assert.equal(typeof last.retry,'function');
  assert.equal(h.$('retry').hidden,false);
  assert.equal(typeof h.context.retryAction,'function');
  assert.deepEqual(h.displayed.at(-1),items);
  assert.equal(h.$('configuration').disabled,!items.length);
 }
});
test('actual selector incomplete nonhydrating scope does not claim empty completion',async()=>{
 const h=selectorOptionsHarness({items:[],complete:false,hydrating:false});await h.load();
 assert.equal(h.statuses.at(-1).error,true);assert.equal(typeof h.statuses.at(-1).retry,'function');
 assert.equal(h.$('retry').hidden,false);assert.equal(typeof h.context.retryAction,'function');
});
test('an unavailable grouped model offers the separate choices already in its picker', async () => {
  const group = { id: 'sl1-sc1-sw1', name: 'SL1/SC1/SW1' };
  const separate = ['Sl1', 'Sc1', 'Sw1'].map(name => ({ id: name.toLowerCase(), name }));
  for (const [items, complete, models, expectedAlternatives] of [
    [[], false, separate, ['SL1', 'SC1', 'SW1']],
    [[], true, separate, ['SL1', 'SC1', 'SW1']],
    [[{ id: 'unresolved', configuration_unresolved: true }], true, separate, ['SL1', 'SC1', 'SW1']],
    [[], false, separate.slice(0, 2), ['SL1', 'SC1']],
    [[], true, [{ id: 'sl', name: 'SL' }], []],
    [[{ id: 'verified' }], true, separate, []],
  ]) {
    const h = selectorOptionsHarness({ items, complete });
    h.context.rows.model = [group, ...models];
    h.$('model').value = group.id;
    await h.load();
    assert.equal(h.$('model-alternatives').hidden, expectedAlternatives.length === 0);
    if (expectedAlternatives.length) {
      assert.match(h.statuses.at(-1).text, /Choose an individual model/);
      assert.deepEqual(h.$('model-alternatives').children.map(button => button.textContent), expectedAlternatives);
    }
    assert.equal(h.$('model').value, group.id);
    assert.equal(h.$('configuration').value, '');
    assert.equal(h.$('retry').hidden, complete);
    assert.deepEqual(h.requests, ['/choices']);
  }
});
test('selector success hides retry for completed and saved partial choices',async()=>{
 for(const [response,desired] of [
  [{items:[{id:'cfg-1',complete:true}],complete:true,hydrating:false},''],
  [{items:[],complete:true,hydrating:false},''],
  [{items:[{id:'cfg-1',complete:true}],complete:false,hydrating:true},'cfg-1'],
 ]) {
  const h=selectorOptionsHarness(response);await h.load(desired);
  assert.notEqual(h.statuses.at(-1).error,true);
  assert.equal(h.$('retry').hidden,true);
  assert.equal(h.context.retryAction,null);
 }
});
test('actual selector completed empty scope reports no choices without a loading failure',async()=>{
 const h=selectorOptionsHarness({items:[],complete:true,hydrating:false});await h.load();
 assert.match(h.statuses.at(-1).text,/No .*choices/i);assert.notEqual(h.statuses.at(-1).error,true);
});
test('missing saved selector is not declared unavailable until the scope completes',async()=>{
 const h=selectorOptionsHarness({items:[],complete:false,hydrating:true});await h.load('missing');
 assert.equal(h.statuses.at(-1).error,true);assert.doesNotMatch(h.statuses.at(-1).text,/saved.*unavailable/i);
 const complete=selectorOptionsHarness({items:[],complete:true,hydrating:false});
 await complete.load('missing');assert.match(complete.statuses.at(-1).text,/saved vehicle choice is unavailable/);
});
test('actual selector still resumes a saved row before background hydration completes',async()=>{
 const h=selectorOptionsHarness({items:[{id:'cfg-1',complete:true}],complete:false,hydrating:true});await h.load('cfg-1');
 assert.notEqual(h.statuses.at(-1).error,true);assert.equal(h.$('configuration').value,'cfg-1');
});
test('actual selector ignores results after generation changes',async()=>{
 const h=selectorOptionsHarness({items:[],complete:true,hydrating:false});await h.load('',()=>false);
 assert.equal(h.displayed.length,0);assert.equal(h.statuses.length,1);
});

test('actual selector source request failure retains its retry action',async()=>{
 const h=selectorOptionsHarness(new Error('Cannot reach AutoData. Try again.'));await h.load();
 assert.equal(h.statuses.at(-1).error,true);assert.match(h.statuses.at(-1).text,/Cannot reach/);
 assert.equal(typeof h.statuses.at(-1).retry,'function');
 assert.equal(h.$('retry').hidden,false);assert.equal(typeof h.context.retryAction,'function');
});
test('legacy selector responses without completion metadata remain usable',async()=>{
 const h=selectorOptionsHarness({items:[{year:2024}]});await h.load();
 assert.notEqual(h.statuses.at(-1).error,true);assert.match(h.statuses.at(-1).text,/Choose your vehicle/);
});

test('both Stripe hosted path forms preserve opaque tokens with strict authority', async () => {
 const { hostedCheckoutURL } = await import('./workshop/commerce.mjs');
 for (const prefix of ['c','g']) {
  const hosted = `https://checkout.stripe.com/${prefix}/pay/opaque_Checkout42#opaque%2Ffragment`;
  assert.equal(hostedCheckoutURL(hosted), hosted);
  for (const invalid of [hosted.replace('https:', 'http:'), hosted.replace('checkout.stripe.com', 'checkout.stripe.com.evil'), hosted.replace('checkout.stripe.com', 'user@checkout.stripe.com'), hosted.replace('checkout.stripe.com', 'checkout.stripe.com:443'), `https://checkout.stripe.com/${prefix}/pay/`, hosted+' ', hosted+'\u0000']) assert.equal(hostedCheckoutURL(invalid), null);
 }
 for (const invalid of ['https://checkout.stripe.com/pay/opaque','https://checkout.stripe.com/x/pay/opaque']) assert.equal(hostedCheckoutURL(invalid),null);
});

// These transports are local doubles; production session and route-selection code runs unchanged.
test('session exposes only explicit known config modes and resets mode when authority is cleared', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  for (const mode of ['local', 'firebase', undefined, null, 'LOCAL', 'other', true]) {
    let config = { mode };
    const session = createSession({ request: async path => {
      if (path === '/auth/config') return config;
      return { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'csrf' };
    }, loadSDK: () => assert.fail('an existing session needs no SDK') });
    assert.equal(session.state.mode, null);
    await session.bootstrap();
    assert.equal(session.state.authenticated, true);
    assert.equal(session.state.mode, ['local', 'firebase'].includes(mode) ? mode : null);
    session.clear();
    assert.equal(session.state.mode, null);
    assert.equal(session.state.authenticated, false);
    config = null;
    await session.bootstrap();
    assert.equal(session.state.mode, null);
  }
});

test('an explicit local config mode cannot authenticate an invalid session or enable Google login', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  const session = createSession({ request: async path => path === '/auth/config'
    ? { mode: 'local' }
    : { authenticated: true, roles: [], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'csrf' },
    loadSDK: () => assert.fail('local configuration must not initialize Firebase') });
  await session.bootstrap();
  assert.equal(session.state.mode, 'local');
  assert.equal(session.state.authenticated, false);
  assert.equal(session.state.csrf, '');
  assert.equal(session.state.available, false);
  assert.equal(session.state.ready, false);
});

test('failed or obsolete configuration reads cannot preserve or restore local session mode', async () => {
  const { createSession } = await import('./workshop/auth.mjs');
  let readConfig = async () => ({ mode: 'local' });
  const session = createSession({ request: async path => path === '/auth/config'
    ? readConfig()
    : { authenticated: true, roles: ['dataset_viewer'], expires_at: '2099-01-01T00:00:00Z', csrf_token: 'csrf' } });
  await session.bootstrap();
  assert.equal(session.state.mode, 'local');
  let release;
  readConfig = () => new Promise(resolve => { release = resolve; });
  const obsolete = session.bootstrap();
  assert.equal(session.state.mode, null, 'bootstrap must clear old mode before its first await');
  readConfig = async () => ({ mode: 'firebase' });
  await session.bootstrap();
  release({ mode: 'local' });
  await obsolete;
  assert.equal(session.state.mode, 'firebase');
  readConfig = async () => { throw new TypeError('offline'); };
  await session.bootstrap();
  assert.equal(session.state.mode, null);
  const controller = new AbortController();
  readConfig = async () => { controller.abort(); return { mode: 'local' }; };
  await session.bootstrap({ signal: controller.signal });
  assert.equal(session.state.mode, null);
});

const scopedQuoteFixture = () => ({
  ...scope, version: 'v1', product_key: 'workshop-configuration-v1',
  configuration_label: '2024 Example Car', amount_minor: 2000, currency: 'USD',
  purchase_terms_version: 'workshop-v1', purchasable: true,
});

function selectionQuoteHarness(merchant, { authenticated = true, openDemo = false, request = async () => scopedQuoteFixture() } = {}) {
  const navigation = new NavigationGeneration(), generation = navigation.next(), calls = [], opened = [], nodes = new Map();
  const shown = [];
  const context = {
    merchant, merchantRequest: null, openDemo, quote: null, access: "unknown", validScope, validQuote, uuid, configurationLabel,
    quoteConfigurationLabel,
    vehicle: { id: scope.configuration_id, region: scope.region },
    scope: () => ({ configuration_id: context.vehicle.id, region: context.vehicle.region }),
    session: { state: { authenticated } }, sessionRequest: null,
    clearProtected() {}, renderPurchase() {}, show: id => shown.push(id), status() {}, purchaseConfigured: () => context.merchant?.enabled === true,
    $: id => { if (!nodes.has(id)) nodes.set(id, {}); return nodes.get(id); },
    requestJSON: async (path, options) => { calls.push({ path, options }); return request(path, options); },
    loadArticles: async (g, id) => opened.push({ g, id }),
  };
  runInNewContext(appSection('function vehicleIdentityLabel(', 'function purchaseConfigured('), context);
  runInNewContext(appSection('function retryablePurchaseRead(', 'function loadPurchaseConfiguration(') +
    appSection('async function reopenVehiclePicker(', 'async function loadArticles('), context);
  return { context, navigation, generation, calls, opened, shown };
}

test('an unnamed guest saved scope shows its public label while purchase configuration is pending', async () => {
  const config = deferredAuthOperation(), pending = deferredAuthOperation();
  const h = selectionQuoteHarness(null, { authenticated: false, request: () => pending.promise });
  h.context.merchantRequest = config.promise;
  const loading = h.context.selectVehicle(h.generation, '', { savedLink: true });
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].path, `/v1/workshop/quote?configuration_id=${scope.configuration_id}&region=${scope.region}`);
  assert.equal(h.calls[0].options.signal, h.generation.signal);
  assert.deepEqual(h.shown, ['welcome']);
  pending.resolve({ ...scopedQuoteFixture(), purchasable: false });
  await new Promise(setImmediate);
  assert.equal(h.context.vehicleIdentityLabel(), '2024 Example Car');
  assert.equal(h.context.quote, null);
  h.context.merchant = { enabled: false };
  h.context.merchantRequest = null;
  config.resolve();
  await loading;
  assert.equal(h.calls.length, 1);
  assert.equal(h.opened.length, 0);
});

test('a retired vehicle or article link reopens Year without picking a replacement', async () => {
  for (const [authenticated, article] of [[false, ''], [true, ''], [true, routeArticle]]) {
    const h = selectionQuoteHarness({ enabled: false }, { authenticated, request: async () => {
      throw new CatalogRequestError('Gone', { status: 404, code: 'CONFIGURATION_NOT_FOUND' });
    } });
    const labels = [], choices = [];
    if (article) h.context.session.state.mode = 'firebase';
    Object.assign(h.context, {
      indexLoaded: false,
      loadArticle: async () => false,
      loadArticles: async () => { throw new CatalogRequestError('Gone', { status: 404, code: 'CATALOG_NOT_FOUND' }); },
      updateURL({ replace }) {
        assert.equal(replace, true);
        assert.equal(h.context.vehicle, null);
        assert.equal(h.context.$('search').value, '');
        assert.equal(h.context.articleCategory, '');
      },
      articleCategory: 'engine',
      status: (text, options) => labels.push({ text, ...options }),
      loadOptions: async (name, g) => {
        assert.equal(g.current(), true);
        choices.push(name);
        h.context.$(name).disabled = false;
      },
    });
    h.context.$('search').value = 'oil pump';
    h.context.$('year').disabled = true;
    await h.context.selectVehicle(h.generation, article, { savedLink: true });
    assert.deepEqual(choices, ['year']);
    assert.equal(h.context.$('year').disabled, false);
    assert.equal(h.shown.at(-1), 'welcome');
    assert.match(labels.at(-1).text, /saved vehicle choice is unavailable/);
    assert.equal(labels.at(-1).error, true);
    assert.equal(h.context.vehicle, null);
  }
});

test('a missing article cannot retire a saved vehicle whose index still exists', async () => {
  for (const duringIndex of [false, true]) {
    const h = selectionQuoteHarness({ enabled: false });
    h.context.session.state.mode = 'firebase';
    const missing = new CatalogRequestError('Missing article', { status: 404, code: 'CATALOG_NOT_FOUND' });
    Object.assign(h.context, {
      indexLoaded: false,
      loadArticle: async () => {
        if (!duringIndex) throw missing;
        return false;
      },
      loadArticles: async () => {
        h.context.indexLoaded = true;
        throw missing;
      },
    });
    await assert.rejects(h.context.selectVehicle(h.generation, routeArticle, { savedLink: true }), missing);
    assert.equal(h.context.vehicle.id, scope.configuration_id);
  }
});

test('the saved guest quote rejects a wrong or superseded scope and leaves known labels alone', async () => {
  for (const scenario of ['wrong region', 'wrong configuration', 'abort', 'new selection', 'known label']) {
    const pending = deferredAuthOperation();
    const h = selectionQuoteHarness({ enabled: false }, { authenticated: false, request: () => pending.promise });
    if (scenario === 'known label') h.context.vehicle.make = 'Known';
    const loading = h.context.selectVehicle(h.generation, '', { savedLink: true });
    assert.equal(h.calls.length, scenario === 'known label' ? 0 : 1, scenario);
    if (scenario === 'abort') h.navigation.next();
    if (scenario === 'new selection') h.context.vehicle = { ...h.context.vehicle, region: 'CA' };
    const response = { ...scopedQuoteFixture(), purchasable: false };
    if (scenario === 'wrong region') response.region = 'CA';
    if (scenario === 'wrong configuration') response.configuration_id = '22222222-2222-4222-8222-222222222222';
    pending.resolve(response);
    await loading;
    assert.equal(h.context.vehicleIdentityLabel(), scenario === 'known label' ? 'Known' : '', scenario);
    assert.equal(h.context.quote, null, scenario);
    assert.equal(h.opened.length, 0, scenario);
    assert.equal(h.generation.signal.aborted, scenario === 'abort', scenario);
  }
});

test('one saved guest quote can still supply an eligible price for an enabled merchant', async () => {
  const h = selectionQuoteHarness({ enabled: true }, { authenticated: false });
  await h.context.selectVehicle(h.generation, '', { savedLink: true });
  assert.equal(h.calls.length, 1);
  assert.equal(h.context.vehicleIdentityLabel(), '2024 Example Car');
  assert.ok(validQuote(h.context.quote, scope));
  assert.equal(h.opened.length, 0);
});

test('saved guest selection tolerates a commerce module without public label validation', async () => {
  for (const enabled of [false, true]) {
    const h = selectionQuoteHarness({ enabled }, { authenticated: false });
    h.context.quoteConfigurationLabel = undefined;
    await h.context.selectVehicle(h.generation, '', { savedLink: true });
    assert.deepEqual(h.shown, ['welcome']);
    assert.equal(h.calls.length, enabled ? 1 : 0);
    assert.equal(h.context.vehicleIdentityLabel(), '');
    assert.equal(validQuote(h.context.quote, scope), enabled);
    assert.equal(h.opened.length, 0);
  }
});

test('same-selection sign-in keeps the public price visible and uses the current quote returned with paid access', async () => {
  const h = selectionQuoteHarness({ enabled: true }, { authenticated: false });
  await h.context.selectVehicle(h.generation);
  const prior = h.context.quote;
  assert.equal(h.calls.length, 1);
  assert.equal(h.opened.length, 0);

  h.context.session.state.authenticated = true;
  h.context.$('agreement').checked = true;
  const current = { ...prior, configuration_label: '2024 Example Car 2.0 L' };
  const required = Object.assign(new Error('Purchase required'), { code: 'ENTITLEMENT_REQUIRED', purchaseQuote: current });
  h.context.loadArticles = async (_g, _id, options) => {
    assert.equal(options.includePurchaseQuote, true);
    assert.equal(h.context.quote, prior);
    h.opened.push(true);
    throw required;
  };
  await assert.rejects(h.context.selectVehicle(h.navigation.next(), '', { reuseQuote: true }), required);
  assert.equal(h.context.quote, current);
  assert.equal(h.context.$('agreement').checked, false);
  assert.equal(h.calls.length, 1);
  assert.equal(h.opened.length, 1);
});

test('sign-in stops using the old quote after an authoritative unavailable result or falls back for an older API', async () => {
  for (const [value, fetches, available] of [
    [null, 0, false],
    [{ ...scopedQuoteFixture(), region: 'CA' }, 0, false],
    [undefined, 1, true],
  ]) {
    const h = selectionQuoteHarness({ enabled: true });
    h.context.quote = scopedQuoteFixture();
    const required = Object.assign(new Error('Purchase required'), { code: 'ENTITLEMENT_REQUIRED', purchaseQuote: value });
    h.context.loadArticles = async () => { throw required; };
    await assert.rejects(h.context.selectVehicle(h.generation, '', { reuseQuote: true }), required);
    assert.equal(h.calls.length, fetches);
    assert.equal(validQuote(h.context.quote, scope), available);
  }
});

test('only a paid entitlement-required response can attach purchase quote details', async () => {
  for (const [status, code, value, expected] of [
    [403, 'ENTITLEMENT_REQUIRED', scopedQuoteFixture(), scopedQuoteFixture()],
    [403, 'ENTITLEMENT_REQUIRED', null, null],
    [401, 'ENTITLEMENT_REQUIRED', scopedQuoteFixture(), undefined],
    [403, 'ENTITLEMENT_REVOKED', scopedQuoteFixture(), undefined],
  ]) {
    await assert.rejects(requestJSON('/articles', { fetcher: async () => new Response(JSON.stringify({
      error: { code, details: { purchase_quote: value } },
    }), { status }) }), (error) => {
      assert.deepEqual(error.purchaseQuote, expected);
      return true;
    });
  }
});

test('a superseded region or disabled merchant cannot reuse a public quote after sign-in', async () => {
  for (const [merchant, prior, requests] of [
    [{ enabled: true }, { ...scopedQuoteFixture(), region: 'CA' }, 1],
    [{ enabled: false }, scopedQuoteFixture(), 0],
  ]) {
    const h = selectionQuoteHarness(merchant);
    h.context.quote = prior;
    await h.context.selectVehicle(h.generation, '', { reuseQuote: true });
    assert.notEqual(h.context.quote, prior);
    assert.equal(h.calls.length, requests);
    assert.equal(h.opened.length, 1);
  }
});

test('known-owned handoffs skip the quote and Library fetches a price only if access is missing', async () => {
  for (const quoteMode of ['skip', 'if-needed']) {
    const h = selectionQuoteHarness({ enabled: true });
    await h.context.selectVehicle(h.generation, '', { quoteMode });
    assert.equal(h.opened.length, 1);
    assert.equal(h.calls.length, 0);

    const required = Object.assign(new Error('Access required'), { code: 'ENTITLEMENT_REQUIRED' });
    h.context.loadArticles = async () => { throw required; };
    await assert.rejects(h.context.selectVehicle(h.generation, '', { quoteMode }), required);
    assert.equal(h.calls.length, quoteMode === 'if-needed' ? 1 : 0);
  }
});

test('saved exact Firebase and demo links try the article before fetching index or quote', async () => {
  for (const [mode, openDemo, supported, index] of [
    ['firebase', false, true, false], ['firebase', false, false, true],
    ['local', false, true, true], ['firebase', true, true, false], ['firebase', true, false, true],
  ]) {
    const h = selectionQuoteHarness({ enabled: true }, { openDemo });
    h.context.session.state.mode = mode;
    const direct = [];
    h.context.loadArticle = async (id, generation, options) => {
      assert.equal(id, routeArticle);
      assert.equal(generation, h.generation);
      assert.equal(options.savedLink, true);
      direct.push(id);
      return supported;
    };
    await h.context.selectVehicle(h.generation, routeArticle, { savedLink: true });
    assert.equal(h.opened.length, Number(index));
    assert.equal(direct.length, Number(mode === 'firebase'));
    assert.equal(h.calls.length, Number(mode === 'local'));
  }
});

test('cold selection waits for confirmed authentication and leaves superseded choices alone', async () => {
  for (const canceled of [false, true]) {
    const h = selectionQuoteHarness({ enabled: true }, { authenticated: false });
    const account = deferredAuthOperation();
    h.context.sessionRequest = account.promise;
    const selecting = h.context.selectVehicle(h.generation);
    assert.equal(h.calls.length, 0);
    assert.equal(h.opened.length, 0);
    if (canceled) h.navigation.clear();
    h.context.session.state.authenticated = true;
    account.resolve();
    await selecting;
    assert.equal(h.opened.length, canceled ? 0 : 1);
    assert.equal(h.calls.length, canceled ? 0 : 1);
  }
});

test('open demo selects a vehicle without login, quote, or purchase', async () => {
  const h = selectionQuoteHarness({ enabled: true }, {
    authenticated: false, openDemo: true,
    request: () => assert.fail('open demo must not request a quote'),
  });
  await h.context.selectVehicle(h.generation, 'article-a');
  assert.equal(h.calls.length, 0);
  assert.equal(h.opened.length, 1);
  assert.equal(h.opened[0].id, 'article-a');
});

for (const merchant of [{ enabled: false }, null, {}, { enabled: 'true' }]) {
  test(`selection skips unusable quote for config ${JSON.stringify(merchant)} and still opens authorized articles`, async () => {
    const h = selectionQuoteHarness(merchant, { request: () => assert.fail('disabled quote must never be requested') });
    await h.context.selectVehicle(h.generation, 'article-a');
    assert.equal(h.calls.length, 0);
    assert.equal(h.context.quote, null);
    assert.equal(h.opened.length, 1);
    assert.equal(h.opened[0].id, 'article-a');
  });
}

test('disabled quote selection retains signed-out and obsolete-navigation boundaries', async () => {
  const signedOut = selectionQuoteHarness({ enabled: false }, { authenticated: false });
  await signedOut.context.selectVehicle(signedOut.generation);
  assert.equal(signedOut.calls.length, 0);
  assert.equal(signedOut.opened.length, 0);
  const stale = selectionQuoteHarness({ enabled: false });
  stale.navigation.clear();
  await stale.context.selectVehicle(stale.generation);
  assert.equal(stale.calls.length, 0);
  assert.equal(stale.opened.length, 0);
});

test('enabled purchasing keeps scoped quote validation, tolerated unavailable quote, and article reads', async () => {
  for (const result of [scopedQuoteFixture(), { ...scopedQuoteFixture(), amount_minor: 1 }, new Error('503')]) {
    const h = selectionQuoteHarness({ enabled: true }, { request: async () => {
      if (result instanceof Error) throw result;
      return result;
    } });
    await h.context.selectVehicle(h.generation, 'article-a');
    assert.equal(h.calls.length, 1);
    assert.equal(h.calls[0].path, `/v1/workshop/quote?configuration_id=${scope.configuration_id}&region=${scope.region}`);
    assert.equal(h.calls[0].options.signal, h.generation.signal);
    assert.equal(h.context.quote, validQuote(result, scope) ? result : null);
    assert.equal(h.opened.length, 1);
  }
});

test('startup restores an authenticated route before purchase configuration settles', async () => {
  let finishMerchant;
  const opened = [];
  const config = { enabled: true };
  const context = {
    URLSearchParams, location: { search: '?view=library' }, openDemo: false,
    merchant: null, merchantRequest: null, sessionEstablished: false, sessionRequest: null,
    session: { async bootstrap() {} }, invalidate() {}, renderPurchase() {},
    requestJSON(path) {
      assert.equal(path, '/workshop/purchase-config.json');
      return new Promise(resolve => { finishMerchant = resolve; });
    },
    async restoreRoute() { opened.push('library'); },
  };
  runInNewContext(appSection('async function bootstrap(', 'async function restoreRoute('), context);
  const booted = context.bootstrap();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(opened, ['library']);
  assert.equal(context.sessionEstablished, true);
  assert.equal(context.merchant, null);
  finishMerchant(config);
  await booted;
  await context.merchantRequest;
  assert.equal(context.merchant, config);
});

test('cold startup exposes the prefetched public years during the account check', async () => {
  const account = deferredAuthOperation();
  const requests = [], routes = [];
  const years = { items: [{ year: 2024 }] };
  const context = {
    URLSearchParams, location: { search: '' }, openDemo: false,
    merchant: null, merchantRequest: null, sessionEstablished: false, sessionRequest: null,
    session: { bootstrap: () => account.promise }, invalidate() {},
    async requestJSON(path) {
      requests.push(path);
      return path === '/v1/catalog/years' ? years : { enabled: false };
    },
    async restoreRoute(initialYears) { routes.push(await initialYears); },
  };
  runInNewContext(appSection('async function bootstrap(', 'async function restoreRoute('), context);
  const booted = context.bootstrap();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(routes, [years]);
  assert.deepEqual(requests, ['/v1/catalog/years', '/workshop/purchase-config.json']);
  assert.equal(context.sessionEstablished, false);
  account.resolve();
  await booted;
  assert.deepEqual(routes, [years]);
  assert.equal(context.sessionRequest, null);
  assert.equal(context.sessionEstablished, true);
});

test('the first selector renders while checkout mode confirmation is pending', async () => {
  const mode = deferredAuthOperation();
  const routes = [];
  const config = { enabled: true };
  const years = { items: [{ year: 2024 }] };
  const banner = { hidden: true };
  const context = {
    URLSearchParams, location: { search: '' }, openDemo: false, $: () => banner,
    merchant: null, merchantRequest: null, sessionEstablished: false, sessionRequest: null,
    session: { async bootstrap() {} }, invalidate() {},
    requestJSON: async () => config,
    async restoreRoute(initialYears) { routes.push(await initialYears); },
  };
  runInNewContext(appSection('async function bootstrap(', 'async function restoreRoute('), context);
  await context.bootstrap(Promise.resolve(years), null, { testCheckout: mode.promise });
  assert.deepEqual(routes, [years]);
  assert.equal(context.merchant, null);
  assert.equal(context.testStripeMode, false);
  assert.equal(banner.hidden, true);
  mode.resolve(true);
  await context.merchantRequest;
  assert.equal(context.merchant, config);
  assert.equal(context.testStripeMode, true);
  assert.equal(banner.hidden, false);
});

test('simulation purchase settings are usable while the separate demo mode read is pending', async () => {
  const mode = deferredAuthOperation();
  const config = { enabled: true, checkout_mode: 'simulation' };
  const context = {
    URLSearchParams, location: { search: '?view=library' }, openDemo: false,
    merchant: null, merchantRequest: null, sessionEstablished: false, sessionRequest: null,
    session: { async bootstrap() {} }, invalidate() {}, async restoreRoute() {},
    requestJSON: async () => config,
  };
  runInNewContext(appSection('async function bootstrap(', 'async function restoreRoute('), context);
  await context.bootstrap(null, null, { testCheckout: mode.promise });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(context.merchant, config);
  assert.equal(context.merchantRequest, null);
});

test('a late purchase configuration response cannot overwrite a newer refresh', async () => {
  const replies = [];
  const context = {
    URLSearchParams, location: { search: '?view=library' }, openDemo: false,
    merchant: null, merchantRequest: null, sessionEstablished: false, sessionRequest: null,
    session: { async bootstrap() {} }, invalidate() {}, async restoreRoute() {},
    requestJSON(path) {
      assert.equal(path, '/workshop/purchase-config.json');
      return new Promise(resolve => replies.push(resolve));
    },
  };
  runInNewContext(appSection('async function bootstrap(', 'async function restoreRoute('), context);
  await context.bootstrap();
  const first = context.merchantRequest;
  await context.bootstrap();
  const latest = context.merchantRequest;
  const disabled = { enabled: false };
  replies[1](disabled);
  await latest;
  replies[0]({ enabled: true });
  await first;
  assert.equal(context.merchant, disabled);
  assert.equal(context.merchantRequest, null);
});

test('owned articles can open before the purchase settings and scoped quote arrive', async () => {
  let finishMerchant;
  const h = selectionQuoteHarness(null);
  h.context.merchantRequest = new Promise(resolve => { finishMerchant = resolve; });
  await h.context.selectVehicle(h.generation, 'article-a');
  assert.equal(h.opened[0]?.id, 'article-a');
  assert.equal(h.calls.length, 0);
  h.context.merchant = { enabled: true };
  finishMerchant();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.calls.length, 1);
  assert.equal(validQuote(h.context.quote, scope), true);
});

test('an obsolete vehicle cannot request a quote when purchase settings arrive', async () => {
  let finishMerchant;
  const h = selectionQuoteHarness(null);
  h.context.merchantRequest = new Promise(resolve => { finishMerchant = resolve; });
  await h.context.selectVehicle(h.generation, 'article-a');
  h.navigation.clear();
  h.context.merchant = { enabled: true };
  finishMerchant();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.calls.length, 0);
  assert.equal(h.context.quote, null);
});

test('owned articles open while a scoped quote is still in flight', async () => {
  let release;
  const h = selectionQuoteHarness({ enabled: true }, {
    request: () => new Promise(resolve => { release = resolve; }),
  });
  await h.context.selectVehicle(h.generation, 'article-a');
  assert.equal(h.calls.length, 1);
  assert.equal(h.opened[0]?.id, 'article-a');
  assert.equal(h.context.quote, null);
  h.context.access = 'owned';
  const identity = '2024 / Example / Car / 2.0 L';
  h.context.$('reader-vehicle').textContent = identity;
  h.context.renderPurchase = () => {
    h.context.$('purchase-selection').textContent = `${h.context.quote.configuration_label} / ${h.context.quote.region}`;
  };
  release(scopedQuoteFixture());
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(validQuote(h.context.quote, scope), true);
  assert.equal(h.context.$('vehicle-caption').textContent, h.context.$('purchase-selection').textContent);
  assert.equal(h.context.$('reader-vehicle').textContent, identity);
});

test('obsolete quote cannot publish after selection is canceled', async () => {
  for (const reject of [false, true]) {
    let resolveRequest, rejectRequest;
    const h = selectionQuoteHarness({ enabled: true }, { request: () => new Promise((resolve, fail) => { resolveRequest = resolve; rejectRequest = fail; }) });
    await h.context.selectVehicle(h.generation);
    assert.equal(h.opened.length, 1);
    h.navigation.clear();
    if (reject) rejectRequest(new DOMException('canceled', 'AbortError'));
    else resolveRequest(scopedQuoteFixture());
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.context.quote, null);
  }
});

function articleRouteHarness(mode, request, authenticated = true, openDemo = false) {
  const h = articleMediaHarness({
    session: { state: { mode, authenticated, csrf: 'csrf' } }, stage() {}, requestArticleJSON: request,
    readArticle: async (read, options) => {
      const { readArticle } = await import('./workshop/article-read.mjs');
      return readArticle(read, { ...options, wait: async () => {} });
    },
  });
  h.context.openDemo = openDemo;
  h.context.demoPath = path => openDemo ? `${path}${path.includes('?') ? '&' : '?'}demo=1` : path;
  runInNewContext(appSection('async function loadArticle(', 'function openArticle('), h.context);
  return h;
}

function retainedReaderHarness(request) {
  const configuration = { id: routeConfiguration, region: 'US', engine: '3.5' };
  const gracePeriod = deferredAuthOperation();
  const calls = [];
  let probeSignal;
  const h = articleRouteHarness('firebase', (path, options) => {
    calls.push({ path, ...options });
    return request(path, options);
  });
  h.context.vehicle = configuration;
  h.context.articlePath = id => `/v1/catalog/vehicles/${configuration.id}/articles/${id}`;
  h.context.renderPurchase = () => {};
  h.context.delay = (ms, signal) => {
    if (probeSignal) return delay(ms, signal);
    assert.equal(ms, 250);
    probeSignal = signal;
    signal.addEventListener('abort', () => gracePeriod.reject(signal.reason), { once: true });
    return gracePeriod.promise;
  };
  return { ...h, configuration, calls, gracePeriod,
    get probeSignal() { return probeSignal; } };
}

function refocusingStoredSource({ ended = false } = {}) {
  const source = mediaArticle([
    { type: 'paragraph', text: 'Stored Ford procedure.' },
    { type: 'image', asset_id: 'figure' },
  ], [{ id: 'figure', url: mediaURL('refocus') }], {
    id: routeArticle, processing: { job_id: routeOrder, state: 'rewriting' },
  });
  const published = { ...source, content_origin: 'canonical', view_revision: 'published',
    processing: { ...source.processing, state: 'completed' } };
  const account = deferredAuthOperation(), detail = deferredAuthOperation();
  const waiting = deferredAuthOperation(), releasePoll = deferredAuthOperation();
  const checked = deferredAuthOperation();
  const accountReads = [];
  let getReads = 0, bootstraps = 0, polls = 0, time = 1000;
  const h = retainedReaderHarness(async (_path, options) => {
    if (options.method === 'POST') return { status: 200, data: { configuration: h.configuration, article: source } };
    if (++getReads === 1) return detail.promise;
    return { status: 200, data: { configuration: h.configuration, article: published } };
  });
  for (const id of ['cancel', 'loading-progress']) h.nodes.set(id, new ArticleMediaNode('div'));
  Object.assign(h.context, {
    viewGeneration: h.g, sessionEstablished: true, signingIn: false, currentOrder: '',
    scope: () => ({ configuration_id: h.configuration.id, region: h.configuration.region }),
    bootstrap() {
      bootstraps++;
      h.context.invalidate();
    },
    show(id) { h.nodes.get('reader').hidden = id !== 'reader'; },
    performance: { now: () => time },
    async readArticle(read, options) {
      const { readArticle } = await import('./workshop/article-read.mjs');
      const run = ++polls;
      const result = await readArticle(read, {
        ...options,
        now: () => time,
        async wait(milliseconds, signal) {
          if (ended && run === 1) {
            time += 120_000;
            return;
          }
          waiting.resolve();
          await releasePoll.promise;
          signal?.throwIfAborted();
          time += milliseconds;
        },
      });
      if (result.data?.article?.view_revision === 'published') checked.resolve();
      return result;
    },
  });
  h.context.document.visibilityState = 'visible';
  h.context.location.search = '?' + new URLSearchParams({
    configuration: h.configuration.id, region: h.configuration.region, article: routeArticle,
  });
  h.context.session.matchesCurrentSession = ({ signal }) => {
    accountReads.push(signal);
    return account.promise;
  };
  runInNewContext(appSection('async function operation(', 'function updateURL(') +
    appSection('let lifecycleCheck = null;', 'const channel ='), h.context);
  const opening = h.context.loadArticle(routeArticle, h.g).catch(error => {
    if (h.g.current()) throw error;
  });
  const ready = ended ? opening : waiting.promise;
  return { ...h, account, accountReads, detail, source, ready, releasePoll, checked,
    bootstraps: () => bootstraps, polls: () => polls,
    focus() { h.context.window.dispatchEvent(new Event('focus')); },
    methods() { return h.calls.map(call => call.method || 'GET'); },
    async dispose() {
      h.navigation.clear();
      releasePoll.resolve();
      account.resolve(false);
      detail.resolve(null);
      await opening;
    },
  };
}

test('refocusing a stored article reuses its authorized figure DOM while rewriting', async t => {
  for (const ended of [false, true]) {
    await t.test(ended ? 'resumes an ended poll' : 'keeps an active poll', async () => {
      const h = refocusingStoredSource({ ended });
      try {
        await h.ready;
        const content = h.nodes.get('article-content'), reader = h.nodes.get('reader');
        const [figure] = mediaDescendants(content, 'img');
        assert.ok(figure?.src);
        assert.deepEqual(h.methods(), ['POST']);
        h.focus();
        h.focus();
        assert.equal(h.bootstraps(), 0);
        assert.equal(h.g.current(), true);
        assert.deepEqual(h.accountReads, []);
        assert.deepEqual(h.methods(), ['POST', 'GET']);
        assert.equal(h.calls[1].path,
          `/v1/catalog/vehicles/${h.configuration.id}/articles/${routeArticle}?region=US`);
        assert.equal(reader.hidden, true);
        assert.equal(h.context.document.body.dataset.printable, 'false');
        assert.equal(mediaDescendants(content, 'img')[0], figure);
        h.detail.resolve({ status: 200, data: { configuration: h.configuration, article: h.source } });
        await new Promise(setImmediate);
        assert.deepEqual(h.accountReads, [h.g.signal]);
        assert.equal(reader.hidden, true);
        h.account.resolve(true);
        await new Promise(setImmediate);
        assert.equal(reader.hidden, false);
        assert.equal(h.context.document.body.dataset.printable, 'true');
        assert.match(content.textContent, /Stored Ford procedure/);
        assert.equal(mediaDescendants(content, 'img')[0], figure);
        assert.equal(h.polls(), ended ? 2 : 1);
        assert.deepEqual(h.methods(), ['POST', 'GET']);
        h.releasePoll.resolve();
        await h.checked.promise;
        assert.equal(h.context.currentArticle.content_origin, 'canonical');
        assert.deepEqual(h.methods(), ['POST', 'GET', 'GET']);
      } finally {
        await h.dispose();
      }
    });
  }
});

test('refocusing a stored article clears held text and figures on exact access denial', async () => {
  const h = refocusingStoredSource();
  try {
    await h.ready;
    h.focus();
    assert.equal(h.bootstraps(), 0);
    assert.deepEqual(h.methods(), ['POST', 'GET']);
    h.account.resolve(true);
    h.detail.reject(Object.assign(new Error('Article access was revoked'), { status: 403, code: 'ENTITLEMENT_REVOKED' }));
    await new Promise(setImmediate);
    const content = h.nodes.get('article-content');
    assert.equal(h.g.current(), false);
    assert.equal(h.nodes.get('reader').hidden, true);
    assert.equal(h.context.document.body.dataset.printable, 'false');
    assert.equal(content.textContent, '');
    assert.deepEqual(mediaDescendants(content, 'img'), []);
    assert.equal(h.bootstraps(), 0);
  } finally {
    await h.dispose();
  }
});

test('publication during refocus keeps the reader unavailable for printing until access is verified', async () => {
  const h = refocusingStoredSource();
  try {
    await h.ready;
    const content = h.nodes.get('article-content'), reader = h.nodes.get('reader');
    const [figure] = mediaDescendants(content, 'img');
    h.focus();
    h.releasePoll.resolve();
    await h.checked.promise;
    assert.equal(reader.hidden, true);
    assert.equal(h.context.document.body.dataset.printable, 'false');
    assert.equal(mediaDescendants(content, 'img')[0], figure);
    h.detail.resolve({ status: 200, data: { configuration: h.configuration, article: h.source } });
    h.account.resolve(true);
    await new Promise(setImmediate);
    assert.equal(reader.hidden, false);
    assert.equal(h.context.document.body.dataset.printable, 'true');
    assert.equal(h.context.currentArticle.content_origin, 'canonical');
    assert.deepEqual(h.methods(), ['POST', 'GET', 'GET']);
  } finally {
    await h.dispose();
  }
});

test('a slow paid prepare opens retained text before the POST finishes on saved and regular entries', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  for (const savedLink of [true, false]) {
    const prepare = deferredAuthOperation(), poll = deferredAuthOperation(), polling = deferredAuthOperation();
    const source = mediaArticle([{ type: 'paragraph', text: 'Stored Ford procedure.' }], [], {
      source_body_preview: true, source_revision_id: null,
    });
    const published = mediaArticle([{ type: 'paragraph', text: 'Published Ford procedure.' }], [], {
      content_origin: 'canonical', view_revision: 'published',
    });
    const h = retainedReaderHarness((_path, options) => {
      if (options.method === 'POST') return prepare.promise;
      return { status: 200, data: { article: h.calls.length === 2 ? source : published, configuration: h.configuration } };
    });
    h.context.readArticle = (read, options) => readArticle(read, {
      ...options, wait: ms => { assert.equal(ms, 2000); polling.resolve(); return poll.promise; },
    });
    const opening = h.context.loadArticle('a', h.g, { savedLink });
    assert.deepEqual(h.calls.map(call => call.method), ['POST']);
    assert.equal(h.calls[0].headers['X-CSRF-Token'], 'csrf');
    assert.equal(h.calls[0].preferEarlySourceCheck, undefined);
    assert.equal(h.nodes.get('article-content').textContent, '');
    h.gracePeriod.resolve();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.nodes.get('article-content').textContent, 'Stored Ford procedure.');
    assert.equal(h.nodes.get('print').disabled, false);
    assert.equal(h.statuses.at(-1).message, 'Article ready.');
    assert.equal(h.nodes.get('reader-engine').textContent, 'US');
    assert.equal(h.calls.length, 2);
    assert.equal(h.calls[1].path, `/v1/catalog/vehicles/${h.configuration.id}/articles/a?region=US`);
    assert.equal(h.calls[1].headers['X-Workshop-Article-Projection'], 'document');
    assert.equal(h.calls[1].preferEarlySourceCheck, true);
    prepare.resolve({ status: 202, retryAfterSeconds: 2, data: { configuration: h.configuration,
      article: { id: 'a', processing: { job_id: 'queued', state: 'fetching_source' } },
    } });
    await polling.promise;
    assert.equal(h.nodes.get('article-content').textContent, 'Stored Ford procedure.');
    assert.equal(h.calls.length, 2);
    poll.resolve();
    assert.equal(await opening, true);
    assert.equal(h.nodes.get('article-content').textContent, 'Published Ford procedure.');
    assert.equal(h.calls[2].preferEarlySourceCheck, undefined);
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET', 'GET']);
  }
});

test('a cold reader explains the queue and active preparation before a readable article arrives', async () => {
  const states = ['queued', 'queued', 'fetching_source'];
  const h = retainedReaderHarness(() => {
    const state = states.shift();
    const article = state
      ? { id: 'a', title: 'Oil pump', processing: { job_id: 'private', state } }
      : mediaArticle([{ type: 'paragraph', text: 'Procedure ready.' }]);
    return { status: state ? 202 : 200, data: { article, configuration: h.configuration } };
  });
  assert.equal(await h.context.loadArticle('a', h.g), true);
  assert.deepEqual(h.statuses.map(entry => entry.message), [
    'Opening article…', 'Article requested. You can return to the list while you wait.',
    'Preparing your article…', 'Article ready.',
  ]);
  assert.equal(h.nodes.get('print').disabled, false);
  assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET', 'GET', 'GET']);
});

test('Check status reads the existing job first and recovers if it has expired', async () => {
  for (const state of ['queued', 'fetching_source']) {
    const h = retainedReaderHarness(() => {
      if (state === 'queued' && h.calls.length === 1)
        throw new CatalogRequestError('Job ended.', { status: 503, code: 'CATALOG_SOURCE_UNAVAILABLE', retryable: true });
      const article = mediaArticle([{ type: 'paragraph', text: 'Ready.' }]);
      return { status: 200, data: { article, configuration: h.configuration } };
    });
    h.context.access = 'owned';
    h.context.openArticle = (id, link, options) => h.context.loadArticle(id, h.g, options);
    const article = { id: 'a', title: 'Pump', processing: { state, job_id: 'private' } };
    h.context.showArticleReadStatus('a', article, true);
    const { message, options } = h.statuses.at(-1);
    assert.match(message, state === 'queued' ? /still queued/ : /still being prepared/);
    assert.doesNotMatch(message, /private|fetching_source/);
    assert.equal(options.retryText, 'Check status');
    await options.retry();
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), state === 'queued' ? ['GET', 'POST'] : ['GET']);
    assert.equal(h.nodes.get('article-content').textContent, 'Ready.');
  }
});

test('a fast paid prepare cancels the optional check without adding a GET', async () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Ready Ford procedure.' }]);
  const h = retainedReaderHarness((_path, options) => {
    assert.equal(options.method, 'POST');
    return { status: 200, data: { article, configuration: h.configuration } };
  });
  assert.equal(await h.context.loadArticle('a', h.g, { savedLink: true }), true);
  assert.equal(h.probeSignal.aborted, true);
  assert.equal(h.calls.length, 1);
  assert.equal(h.nodes.get('article-content').textContent, 'Ready Ford procedure.');
});

test('a retained paid index entry opens through one fresh scoped GET', async () => {
  const detail = deferredAuthOperation();
  const article = mediaArticle([{ type: 'paragraph', text: 'Checked Ford procedure.' }], [], {
    content_origin: 'canonical',
  });
  const h = retainedReaderHarness(() => detail.promise);
  h.context.access = 'owned';
  const opening = h.context.loadArticle('a', h.g, { preferRetained: true });
  assert.equal(h.nodes.get('article-content').textContent, '');
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].method, undefined);
  assert.equal(h.calls[0].path, `/v1/catalog/vehicles/${h.configuration.id}/articles/a?region=US`);
  detail.resolve({ status: 200, data: { article, configuration: h.configuration } });
  assert.equal(await opening, true);
  assert.equal(h.calls.length, 1);
  assert.equal(h.nodes.get('article-content').textContent, 'Checked Ford procedure.');
});

test('a pending title checks the existing request first and can recover a missing job', async () => {
  for (const pending of [true, false]) {
    const indexedArticle = { id: 'a', availability: 'pending', content_status: 'list_only', title: 'Pump' };
    const h = retainedReaderHarness(() => {
      if (h.calls.length === 1) {
        if (!pending) throw Object.assign(new Error('Job ended'), {
          status: 503, code: 'CATALOG_SOURCE_UNAVAILABLE', retryable: true,
        });
        const article = { ...indexedArticle, processing: { job_id: 'existing', state: 'queued' } };
        return { status: 202, data: { configuration: h.configuration, article } };
      }
      const article = mediaArticle([{ type: 'paragraph', text: 'Pump ready.' }]);
      return { status: 200, data: { configuration: h.configuration, article } };
    });
    h.context.access = 'owned';
    assert.equal(await h.context.loadArticle('a', h.g, { indexedArticle }), true);
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['GET', pending ? 'GET' : 'POST']);
    assert.equal(h.nodes.get('article-content').textContent, 'Pump ready.');
  }
});

test('a supplier preview row starts with an authorized scoped GET', async () => {
  const preview = mediaArticle([{ type: 'paragraph', text: 'Available supplier preview.' }], [], {
    content_origin: 'source', availability: 'available', source_revision_id: null,
    source_body_preview: true,
  });
  const h = retainedReaderHarness(() => ({
    status: 200, data: { article: preview, configuration: h.configuration },
  }));
  h.context.access = 'owned';
  const indexedArticle = { id: 'a', availability: 'available', content_origin: 'source',
    source_body_preview: true, source_revision_id: null, canonical_revision_id: null };
  assert.equal(await h.context.loadArticle('a', h.g, { indexedArticle }), true);
  assert.deepEqual(h.calls.map(({ method, path }) => [method || 'GET', path]),
    [['GET', `/v1/catalog/vehicles/${h.configuration.id}/articles/a?region=US`]]);
  assert.equal(h.nodes.get('article-content').textContent, 'Available supplier preview.');
});

test('a readable history entry stores only readiness and has to open again with current access', async t => {
  const stored = mediaArticle([{ type: 'paragraph', text: 'Stored source procedure.' }], [], {
    id: routeArticle, availability: 'available',
  });
  for (const outcome of ['readable', 'revoked', 'stale', 'missing']) {
    await t.test(outcome, async () => {
      const h = retainedReaderHarness((_path, options) => {
        if (options.method === 'POST') {
          return { status: 200, data: { article: stored, configuration: h.configuration } };
        }
        if (outcome === 'revoked') throw new CatalogRequestError('Access revoked.', { status: 403, code: 'ENTITLEMENT_REVOKED' });
        if (outcome === 'missing') throw new CatalogRequestError('Article missing.', { status: 404, code: 'CATALOG_NOT_FOUND' });
        if (outcome === 'stale') {
          throw new CatalogRequestError('Source pending.', { status: 503, code: 'CATALOG_SOURCE_UNAVAILABLE', retryable: true });
        }
        return { status: 200, data: { article: stored, configuration: h.configuration } };
      });
      h.context.location.search = `?configuration=${h.configuration.id}&region=US&article=${routeArticle}`;
      h.context.history = { state: null, replaceState(state) { this.state = state; } };
      assert.equal(await h.context.loadArticle(routeArticle, h.g, { savedLink: true }), true);
      assert.deepEqual({ ...h.context.history.state }, { workshopArticleReadable: true });
      const g = h.navigation.next();
      h.context.resetReaderContent();
      h.context.access = 'unknown';
      const loading = h.context.loadArticle(routeArticle, g, {
        savedLink: true, preferRetained: h.context.history.state.workshopArticleReadable,
      });
      assert.equal(h.nodes.get('article-content').textContent, '');
      if (outcome === 'revoked') await assert.rejects(loading, { code: 'ENTITLEMENT_REVOKED' });
      else assert.equal(await loading, outcome !== 'missing');
      assert.deepEqual(h.calls.map(call => call.method || 'GET'),
        outcome === 'stale' ? ['POST', 'GET', 'POST'] : ['POST', 'GET']);
      assert.equal(h.nodes.get('article-content').textContent,
        ['readable', 'stale'].includes(outcome) ? 'Stored source procedure.' : '');
    });
  }
});

test('a stale retained index entry can start preparation once', async t => {
  const ready = mediaArticle([{ type: 'paragraph', text: 'Newly available Ford source.' }]);
  for (const failure of [null, { status: 503, code: 'CATALOG_SOURCE_UNAVAILABLE', retryable: true }]) {
    await t.test(failure?.code || 'readable body is absent', async () => {
      const h = retainedReaderHarness((_path, options) => {
        if (options.method === 'POST') return { status: 200, data: { article: ready, configuration: h.configuration } };
        if (failure) throw Object.assign(new Error('Stored article is unavailable.'), failure);
        return { status: 200, data: { article: { id: 'a' }, configuration: h.configuration } };
      });
      h.context.access = 'owned';
      assert.equal(await h.context.loadArticle('a', h.g, { preferRetained: true }), true);
      assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['GET', 'POST']);
      assert.equal(h.calls[1].headers['X-CSRF-Token'], 'csrf');
      assert.equal(h.nodes.get('article-content').textContent, 'Newly available Ford source.');
    });
  }
});

test('a first article open cannot show a different procedure, vehicle or market', async () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Unrelated procedure.' }]);
  const selected = { id: routeConfiguration, region: 'US' };
  for (const data of [
    { article: { ...article, id: 'b' }, configuration: selected },
    { article, configuration: { ...selected, id: 'other' } },
    { article, configuration: { ...selected, region: 'CA' } },
  ]) {
    const h = retainedReaderHarness(() => ({ status: 200, data }));
    await assert.rejects(h.context.loadArticle('a', h.g), /does not match/);
    assert.equal(h.nodes.get('article-content').textContent, '');
    assert.equal(h.nodes.get('print').disabled, true);
  }
});

test('a retained index read respects revocation, response identity, and navigation', async t => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Protected Ford source.' }]);
  for (const scenario of ['revoked', 'different configuration', 'different article', 'navigated away']) {
    await t.test(scenario, async () => {
      const h = retainedReaderHarness(() => {
        if (scenario === 'revoked') throw Object.assign(new Error('Access was revoked.'), { status: 403, code: 'ENTITLEMENT_REVOKED' });
        if (scenario === 'navigated away') h.navigation.clear();
        return { status: 200, data: {
          article: scenario === 'different article' ? { ...article, id: routeArticle } : article,
          configuration: scenario === 'different configuration' ? { ...h.configuration, region: 'CA' } : h.configuration,
        } };
      });
      h.context.access = 'owned';
      const opening = h.context.loadArticle('a', h.g, { preferRetained: true });
      if (scenario === 'navigated away') await opening;
      else await assert.rejects(opening, scenario === 'revoked' ? /revoked/ : /does not match/);
      assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['GET']);
      assert.equal(h.nodes.get('article-content').textContent, '');
    });
  }
});

test('terminal article failures stop preparation and leave a way back to the list', async () => {
  for (const [code, pending] of [['CATALOG_PROCESSING_FAILED', true], ['CATALOG_REVIEW_REQUIRED', false]]) {
    const h = retainedReaderHarness(() => {
      if (pending && h.calls.length === 1) return {
        status: 202, data: { configuration: h.configuration, article: {
          id: 'a', title: 'Oil pump', processing: { state: 'queued', job_id: 'private' },
        } },
      };
      throw new CatalogRequestError('Internal failure', { status: 409, code });
    });
    assert.equal(await h.context.loadArticle('a', h.g, { savedLink: !pending }), true);
    assert.equal(h.statuses.at(-1).message, 'This article is unavailable. Choose another title from the list.');
    assert.equal(h.statuses.at(-1).options.retry, undefined);
    assert.equal(h.nodes.get('article-title').textContent, pending ? 'Oil pump' : 'Article unavailable');
    assert.equal(h.nodes.get('print').disabled, true);
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), pending ? ['POST', 'GET'] : ['POST']);
  }
});

test('an unavailable Parts and Labor article keeps the selected component and shows one alert', async () => {
  const h = retainedReaderHarness(() => {
    throw new CatalogRequestError('Internal failure', { status: 409, code: 'CATALOG_PROCESSING_FAILED' });
  });
  installActivityText(h.nodes);
  for (const id of ['activity', 'model-alternatives', 'completion-status', 'cancel', 'retry', 'loading-progress'])
    h.nodes.set(id, new ArticleMediaNode('div'));
  runInNewContext(appSection('function status(', 'function stage('), h.context);

  const indexedArticle = { id: 'a', title: 'Parts and Labor', component: 'Oil Pump' };
  const opening = h.context.loadArticle('a', h.g, { indexedArticle });
  const { $ } = h.context;
  assert.equal($('article-title').textContent, 'Oil Pump · Parts and Labor');
  assert.equal($('activity-text').textContent, 'Opening article…');
  await opening;
  assert.equal($('article-title').textContent, 'Oil Pump · Parts and Labor');
  assert.equal(h.context.document.title, 'Oil Pump · Parts and Labor | AutoData');
  assert.equal($('critical-error').textContent, 'This article is unavailable. Choose another title from the list.');
  assert.equal($('activity-text').textContent, $('critical-error').textContent);
  assert.equal($('completion-status').textContent, '');
  assert.notEqual($('activity-text').ariaHidden, 'true');
});

test('a terminal update keeps an already readable procedure and its print action', async () => {
  const h = retainedReaderHarness(() => {
    throw new CatalogRequestError('Internal failure', { status: 409, code: 'CATALOG_REVIEW_REQUIRED' });
  });
  const article = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }]);
  h.context.renderArticle(article, h.g);
  assert.equal(await h.context.loadArticle('a', h.g, { refreshOnly: true }), true);
  assert.equal(h.nodes.get('article-content').textContent, 'Stored procedure.');
  assert.equal(h.nodes.get('print').disabled, false);
  assert.equal(h.statuses.at(-1).options.retry, undefined);
});

test('a retryable conflict still reaches the normal article retry handler', async () => {
  const conflict = new CatalogRequestError('Transient failure', {
    status: 409, code: 'CATALOG_PROCESSING_FAILED', retryable: true,
  });
  const h = retainedReaderHarness(() => { throw conflict; });
  await assert.rejects(h.context.loadArticle('a', h.g), error => error === conflict);
});

test('an unreadable article offers a retry without exposing job or review details', () => {
  for (const [timedOut, message] of [
    [true, 'This article is taking longer to load. Try again.'],
    [false, 'This article is currently unavailable.'],
  ]) {
    const h = articleMediaHarness();
    const article = mediaArticle([], [], {
      processing: { state: 'needs_review', job_id: 'private-job', error_code: 'CATALOG_SOURCE_UNAVAILABLE' },
    });
    h.render(article);
    h.context.showArticleReadStatus(article.id, article, timedOut);
    const status = h.statuses.at(-1);
    assert.equal(status.message, message);
    assert.equal(typeof status.options.retry, 'function');
    assert.equal(h.nodes.get('print').disabled, true);
  }
});

test('readable diagrams stay printable and only offer updates when needed', () => {
  for (const code of ['CATALOG_SOURCE_REPROJECTED', 'CATALOG_SOURCE_UNAVAILABLE']) {
    const h = articleMediaHarness();
    const article = mediaArticle([{ type: 'image', asset_id: 'figure' }], [{ id: 'figure', url: mediaURL('exact') }], {
      review_status: 'UNREVIEWED', processing: { state: 'needs_review', error_code: code, retryable: false },
    });
    const reprojected = code === 'CATALOG_SOURCE_REPROJECTED';
    h.context.session.state.mode = 'firebase';
    h.context.renderArticle(article, h.g);
    h.context.showArticleReadStatus('a', article);
    assert.deepEqual(mediaIDs(h.nodes.get('article-content')), ['figure']);
    assert.equal(h.nodes.get('print').disabled, false);
    assert.equal(h.statuses.at(-1).options.complete, true);
    assert.equal(h.statuses.at(-1).message, 'Article ready.');
    assert.equal(Boolean(h.statuses.at(-1).options.retry), !reprojected);
    assert.equal(h.statuses.at(-1).options.announceOnly, reprojected);
  }
});

test('a saved cold article reuses a started GET after its prepare returns 202', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const { readArticle } = await import('./workshop/article-read.mjs');
  const prepare = deferredAuthOperation(), early = deferredAuthOperation(), getStarted = deferredAuthOperation();
  const waiting = deferredAuthOperation(), wait = deferredAuthOperation();
  const stored = mediaArticle([{ type: 'paragraph', text: 'Retained procedure.' }]);
  let aborted = false;
  const h = retainedReaderHarness((path, options) => requestArticleJSON(path, {
    ...options,
    async fetcher(_url, { method, signal, headers }) {
      const marked = headers.Prefer.split(', ').includes('workshop-early-source-check');
      if (method === 'POST') {
        assert.equal(marked, false);
        return prepare.promise;
      }
      assert.equal(marked, true);
      if (h.calls.length !== 2) assert.fail('the ordinary poll should reuse the first GET');
      signal.addEventListener('abort', () => { aborted = true; early.reject(signal.reason); }, { once: true });
      getStarted.resolve();
      return early.promise;
    },
  }));
  h.context.readArticle = (read, options) => readArticle(read, {
    ...options, wait: ms => { assert.equal(ms, 2000); waiting.resolve(); return wait.promise; },
  });
  const loading = h.context.loadArticle('a', h.g, { savedLink: true });
  h.gracePeriod.resolve();
  await getStarted.promise;
  prepare.resolve(new Response(JSON.stringify({ configuration: h.configuration,
    article: { id: 'a', processing: { job_id: 'durable', state: 'fetching_source' } },
  }), { status: 202, headers: { 'Retry-After': '2' } }));
  await waiting.promise;
  assert.equal(h.probeSignal.aborted, false);
  assert.equal(aborted, false);
  early.resolve(new Response(JSON.stringify({ configuration: h.configuration, article: stored })));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.nodes.get('article-content').textContent, 'Retained procedure.');
  assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
  wait.resolve();
  assert.equal(await loading, true);
  assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
});

test('HTTP 200 headers suppress a second download while the prepare body is still streaming', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const article = mediaArticle([{ type: 'paragraph', text: 'Retained Ford procedure.' }]);
  for (const interruptBody of [false, true]) {
    const headers = deferredAuthOperation();
    let body;
    const h = retainedReaderHarness((path, options) => requestArticleJSON(path, {
      ...options,
      onResponseStatus(status) {
        options.onResponseStatus?.(status);
        headers.resolve(status);
      },
      fetcher: async (_url, { method }) => method === 'POST'
        ? new Response(new ReadableStream({ start(controller) { body = controller; } }))
        : new Response(JSON.stringify({ configuration: h.configuration, article })),
    }));
    const loading = h.context.loadArticle('a', h.g, { savedLink: true });
    assert.equal(await headers.promise, 200);
    assert.equal(h.probeSignal.aborted, true);
    h.gracePeriod.resolve();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST']);
    if (interruptBody) body.error(new TypeError('Connection closed while reading the body'));
    else {
      body.enqueue(new TextEncoder().encode(JSON.stringify({ configuration: h.configuration, article })));
      body.close();
    }
    assert.equal(await loading, true);
    assert.equal(h.nodes.get('article-content').textContent, 'Retained Ford procedure.');
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), interruptBody ? ['POST', 'GET'] : ['POST']);
  }
});

test('an older readable prepare response cannot replace a newer exact article', async () => {
  const prepare = deferredAuthOperation();
  const oldArticle = mediaArticle([{ type: 'paragraph', text: 'Earlier source.' }]);
  const published = mediaArticle([{ type: 'paragraph', text: 'Newer publication.' }], [], {
    content_origin: 'canonical', view_revision: 'published',
  });
  const h = retainedReaderHarness((_path, options) => options.method === 'POST'
    ? prepare.promise
    : { status: 200, data: { article: published, configuration: h.configuration } });
  const opening = h.context.loadArticle('a', h.g, { savedLink: true });
  h.gracePeriod.resolve();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.nodes.get('article-content').textContent, 'Newer publication.');
  prepare.resolve({ status: 200, data: { article: oldArticle, configuration: h.configuration } });
  assert.equal(await opening, true);
  assert.equal(h.nodes.get('article-content').textContent, 'Newer publication.');
  assert.equal(h.context.currentArticle.view_revision, 'published');
  assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
});

test('a readable prepare response cancels an unfinished optional read without waiting', async () => {
  const prepare = deferredAuthOperation(), detail = deferredAuthOperation(), reading = deferredAuthOperation();
  const article = mediaArticle([{ type: 'paragraph', text: 'Ready Ford procedure.' }]);
  const h = retainedReaderHarness((_path, options) => {
    if (options.method === 'POST') return prepare.promise;
    reading.resolve(options.signal);
    return detail.promise;
  });
  const opening = h.context.loadArticle('a', h.g);
  h.gracePeriod.resolve();
  const signal = await reading.promise;
  prepare.resolve({ status: 200, data: { article, configuration: h.configuration } });
  assert.equal(await opening, true);
  assert.equal(signal.aborted, true);
  detail.resolve({ status: 200, data: { article: { ...article, title: 'Late duplicate' }, configuration: h.configuration } });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.nodes.get('article-title').textContent, article.title);
  assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
});

test('verified scheduling failures reuse a pending exact read and can recover without issuing a second POST', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const article = mediaArticle([{ type: 'paragraph', text: 'Stored Ford procedure.' }]);
  for (const slow of [false, true]) {
    const prepare = deferredAuthOperation(), detail = deferredAuthOperation(), reading = deferredAuthOperation();
    const h = retainedReaderHarness((path, options) => requestArticleJSON(path, {
      ...options,
      fetcher: async (_url, { method, headers }) => {
        const marked = headers.Prefer.split(', ').includes('workshop-early-source-check');
        if (method === 'POST') {
          assert.equal(marked, false);
          return prepare.promise;
        }
        assert.equal(marked, slow);
        reading.resolve();
        return detail.promise;
      },
    }));
    const opening = h.context.loadArticle('a', h.g, { savedLink: true });
    if (slow) {
      h.gracePeriod.resolve();
      await reading.promise;
    }
    prepare.resolve(new Response(JSON.stringify({ error: { code: 'CATALOG_SCHEDULING_UNAVAILABLE', retryable: true } }), { status: 503 }));
    await reading.promise;
    detail.resolve(new Response(JSON.stringify({ article, configuration: h.configuration })));
    assert.equal(await opening, true);
    assert.equal(h.probeSignal.aborted, true);
    assert.equal(h.nodes.get('article-content').textContent, 'Stored Ford procedure.');
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
  }
  const h = retainedReaderHarness(async (_path, options) => {
    assert.equal(options.method, 'POST');
    throw new CatalogRequestError('Preparation denied.', { status: 503, code: 'CATALOG_SCHEDULING_UNAVAILABLE' });
  });
  await assert.rejects(h.context.loadArticle('a', h.g), { status: 503 });
  assert.equal(h.calls.length, 1);
});

test('a fast paid prepare outage opens the exact stored source and its figure', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const source = mediaArticle([
    { type: 'paragraph', text: 'Stored Ford procedure.' },
    { type: 'image', asset_id: 'figure' },
  ], [{ id: 'figure', url: mediaURL('stored') }]);
  const outages = [
    [503, JSON.stringify({ error: { code: 'CATALOG_UNAVAILABLE', retryable: true } })],
    [502, '<html>Bad Gateway</html>'],
    [503, '<html>Service Unavailable</html>'],
    [504, '<html>Gateway Timeout</html>'],
  ];
  for (const savedLink of [false, true]) {
    for (const [status, body] of outages) {
      const h = retainedReaderHarness((path, options) => requestArticleJSON(path, {
        ...options,
        fetcher: async (_url, { method }) => method === 'POST'
          ? new Response(body, { status })
          : new Response(JSON.stringify({ article: source, configuration: h.configuration })),
      }));
      assert.equal(await h.context.loadArticle('a', h.g, { savedLink }), true);
      const detailPath = `/v1/catalog/vehicles/${h.configuration.id}/articles/a`;
      assert.deepEqual(h.calls.map(call => [call.method || 'GET', call.path]), [
        ['POST', `${detailPath}/prepare?region=US`], ['GET', `${detailPath}?region=US`],
      ]);
      assert.equal(h.probeSignal.aborted, true);
      const content = h.nodes.get('article-content');
      assert.match(content.textContent, /Stored Ford procedure/);
      assert.deepEqual(mediaIDs(content), ['figure']);
    }
  }
});

test('a paid prepare outage keeps exact read denials and ignores another article or vehicle', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const source = mediaArticle([{ type: 'paragraph', text: 'Protected procedure.' }]);
  for (const result of ['revoked', 'other article', 'other vehicle', 'other region']) {
    const h = retainedReaderHarness((path, options) => requestArticleJSON(path, {
      ...options,
      fetcher: async (_url, { method }) => {
        if (method === 'POST') {
          return new Response(JSON.stringify({ error: { code: 'CATALOG_UNAVAILABLE', retryable: true } }), { status: 503 });
        }
        if (result === 'revoked') {
          return new Response(JSON.stringify({ error: { code: 'ENTITLEMENT_REVOKED' } }), { status: 403 });
        }
        return new Response(JSON.stringify({
          article: result === 'other article' ? { ...source, id: 'b' } : source,
          configuration: {
            ...h.configuration,
            id: result === 'other vehicle' ? routeOrder : h.configuration.id,
            region: result === 'other region' ? 'CA' : h.configuration.region,
          },
        }));
      },
    }));
    const expected = result === 'revoked'
      ? { status: 403, code: 'ENTITLEMENT_REVOKED' }
      : { status: 503, code: 'CATALOG_UNAVAILABLE' };
    await assert.rejects(h.context.loadArticle('a', h.g), expected);
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
    assert.equal(h.nodes.get('article-content').textContent, '');
    assert.equal(h.nodes.get('print').disabled, true);
  }
});

test('the optional prepare read ignores wrong articles and vehicles', async () => {
  const source = mediaArticle([{ type: 'paragraph', text: 'Protected text.' }]);
  for (const wrong of ['article', 'region', 'configuration']) {
    const prepare = deferredAuthOperation();
    const h = retainedReaderHarness((_path, options) => {
      if (options.method === 'POST') return prepare.promise;
      const article = wrong === 'article' ? { ...source, id: 'b' } : source;
      const configuration = { ...h.configuration,
        ...(wrong === 'region' ? { region: 'CA' } : wrong === 'configuration' ? { id: routeOrder } : {}),
      };
      return { status: 200, data: { article, configuration } };
    });
    const opening = h.context.loadArticle('a', h.g);
    h.gracePeriod.resolve();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.calls.length, 2);
    assert.equal(h.nodes.get('article-content').textContent, '');
    prepare.resolve({ status: 200, data: { article: source, configuration: h.configuration } });
    assert.equal(await opening, true);
  }
});

test('a terminal denial suppresses the optional prepare read and clears any provisional article', async () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Protected text.' }]);
  for (const denyingRequest of ['GET', 'POST']) {
    for (const status of [401, 403, 410]) {
      const prepare = deferredAuthOperation();
      const denial = new CatalogRequestError('Article denied.', { status });
      const h = retainedReaderHarness((_path, options) => {
        if (options.method === 'POST') return prepare.promise;
        if (denyingRequest === 'GET') throw denial;
        return { status: 200, data: { article, configuration: h.configuration } };
      });
      const opening = h.context.loadArticle('a', h.g, { savedLink: true });
      const denied = assert.rejects(opening, error => error === denial);
      h.gracePeriod.resolve();
      if (denyingRequest === 'POST') {
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(h.nodes.get('article-content').textContent, 'Protected text.');
        prepare.reject(denial);
      }
      await denied;
      assert.equal(h.nodes.get('article-content').textContent, '');
      assert.equal(h.nodes.get('print').disabled, true);
      if (denyingRequest === 'GET') {
        prepare.resolve({ status: 200, data: { article, configuration: h.configuration } });
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(h.nodes.get('article-content').textContent, '');
      }
      assert.deepEqual(h.calls.map(call => call.method || 'GET'), ['POST', 'GET']);
    }
  }
});

test('navigation cancels the optional prepare read before or during its GET', async () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Stale text.' }]);
  for (const duringRead of [false, true]) {
    const prepare = deferredAuthOperation(), detail = deferredAuthOperation(), reading = deferredAuthOperation();
    const h = retainedReaderHarness((_path, options) => {
      if (options.method === 'POST') return prepare.promise;
      reading.resolve();
      return detail.promise;
    });
    const opening = h.context.loadArticle('a', h.g, { savedLink: true });
    if (duringRead) {
      h.gracePeriod.resolve();
      await reading.promise;
    }
    h.navigation.next();
    assert.equal(h.probeSignal.aborted, true);
    if (duringRead) detail.resolve({ status: 200, data: { article, configuration: h.configuration } });
    prepare.resolve({ status: 200, data: { article, configuration: h.configuration } });
    await opening;
    assert.equal(h.nodes.get('article-content').textContent, '');
    assert.deepEqual(h.calls.map(call => call.method || 'GET'), duringRead ? ['POST', 'GET'] : ['POST']);
  }
});

for (const [reason, processing] of [
  ['needs review', { job_id: 'old', state: 'needs_review', retryable: false }],
  ['rewrite queued', { job_id: 'old', state: 'failed', retryable: true, error_code: 'CATALOG_REWRITE_PENDING' }],
]) {
  test(`a retained original can check for a later rewrite without hiding the source or preparing it again (${reason})`, async () => {
    const original = mediaArticle([{ type: 'paragraph', text: 'Remove the cover.' }], [], { processing });
    const published = mediaArticle([{ type: 'paragraph', text: 'Take off the cover.' }], [], {
      content_origin: 'canonical', view_revision: 'view-published',
    });
    const authorized = deferredAuthOperation();
    const reads = [];
    const h = articleRouteHarness('firebase', (path, options) => {
      reads.push([path, options.method || 'GET']);
      return reads.length === 1 ? { status: 200, data: { article: original } } : authorized.promise;
    });
    h.context.openArticle = (id, link, options) => {
      assert.equal(link, null);
      return h.context.loadArticle(id, h.navigation.next(), options);
    };
    await h.context.loadArticle('a', h.g);
    const ready = h.statuses.at(-1);
    assert.equal(ready.options.retryText, 'Check for an update');
    const checking = ready.options.retry();
    assert.equal(h.nodes.get('article-content').textContent, 'Remove the cover.');
    assert.equal(h.nodes.get('print').disabled, false);
    assert.deepEqual(reads, [
      ['/v1/catalog/vehicles/v/articles/a/prepare?region=US', 'POST'],
      ['/v1/catalog/vehicles/v/articles/a?region=US', 'GET'],
    ]);
    authorized.resolve({ status: 200, data: { article: published } });
    await checking;
    assert.equal(h.nodes.get('article-content').textContent, 'Take off the cover.');
    assert.equal(h.statuses.at(-1).options.retry, null);
  });
}

test('the saved reader uses the authorized configuration and can fall back on an older response', async () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }]);
  const configuration = { id: routeConfiguration, region: 'US', year: 2024, make: 'Example', model: 'Car', engine: '2.0', trim: 'Sport' };
  const identity = '2024 / Example / Car / 2.0 L / Sport';
  for (const [scopeFromResponse, rendered] of [[configuration, true], [undefined, false],
    [{ ...configuration, region: 'CA' }, false]]) {
    const h = articleRouteHarness('firebase', async () => ({ data: { article, configuration: scopeFromResponse } }));
    h.context.vehicle = { id: routeConfiguration, region: 'US' };
    h.context.quote = null;
    h.context.access = 'unknown';
    h.context.renderPurchase = () => { h.nodes.get('purchase-selection').textContent = `${identity} / US`; };
    assert.equal(await h.context.loadArticle('a', h.g, { savedLink: true }), rendered);
    assert.equal(h.context.currentArticle, rendered ? article : null);
    assert.equal(h.context.access, rendered ? 'owned' : 'unknown');
    if (rendered) {
      assert.equal(h.nodes.get('reader-vehicle').textContent, '2024 Example Car · 2.0 L / Sport');
      assert.equal(h.nodes.get('reader-engine').textContent, 'US');
      assert.equal(h.nodes.get('purchase-selection').textContent, `${identity} / US`);
    }
  }
  for (const status of [404, 403]) {
    const error = Object.assign(new Error('Unavailable'), { status });
    const h = articleRouteHarness('firebase', async () => { throw error; });
    h.context.vehicle = { id: routeConfiguration, region: 'US' };
    const direct = h.context.loadArticle('a', h.g, { savedLink: true });
    if (status === 404) assert.equal(await direct, false);
    else await assert.rejects(direct, error);
    assert.equal(h.context.currentArticle, null);
  }
});

test('a prefetched reader is accepted only with the restored session and exact article scope', async () => {
  const { createHash } = await import('node:crypto');
  for (const change of ['none', 'session', 'configuration', 'article', 'legacy', 'preview', 'pending', 'absent']) {
    const retained = mediaArticle([{ type: 'paragraph', text: 'Overlapped procedure.' }], [],
      { id: routeArticle, availability: 'available' });
    const fresh = mediaArticle([{ type: 'paragraph', text: 'Current authorized procedure.' }], [],
      { id: routeArticle, availability: 'available' });
    const h = retainedReaderHarness(async () => ({
      status: 200, data: { configuration: h.configuration, article: fresh },
    }));
    const readerSession = createHash('sha256').update(change === 'session' ? 'old' : 'csrf').digest('hex');
    const result = await h.context.loadArticle(routeArticle, h.g, {
      savedLink: true,
      initialRetainedReader: async () => change === 'absent' ? null : ({
        status: change === 'pending' ? 202 : 200,
        readerSession: change === 'legacy' ? null : readerSession,
        data: {
          configuration: change === 'configuration' ? { ...h.configuration, region: 'CA' } : h.configuration,
          article: {
            ...retained,
            id: change === 'article' ? routeOrder : routeArticle,
            source_body_preview: change === 'preview',
          },
        },
      }),
    });
    assert.equal(result, true, change);
    assert.deepEqual(h.calls.map(call => call.method), change === 'none' ? [] : ['POST'], change);
    assert.equal(h.context.currentArticle.document.blocks[0].text,
      change === 'none' ? 'Overlapped procedure.' : 'Current authorized procedure.', change);
  }
});

test('a rate limit on the early reader GET does not start another GET', async () => {
  const h = retainedReaderHarness(() => assert.fail('duplicate rate-limited request'));
  const throttled = Object.assign(new Error('Try again later.'), { status: 429, retryAfterSeconds: 5 });
  await assert.rejects(h.context.loadArticle(routeArticle, h.g, {
    savedLink: true, initialRetainedReader: async () => ({ failure: throttled }),
  }), throttled);
  assert.equal(h.context.currentArticle, null);
});

test('the same vehicle identity remains visible after its stored article is published', () => {
  const vehicle = {
    id: routeConfiguration, region: 'CA', year: 2025, make: 'Example', model: 'Wagon',
    engine: '3.0 L', trim: 'Touring', body_style: 'Estate', drivetrain: 'AWD',
  };
  const h = articleMediaHarness({ vehicle, quote: null });
  const source = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }]);
  const identity = '2025 / Example / Wagon / 3.0 L / Touring / Estate / AWD';
  const quotedIdentity = '2025 Example Wagon Touring 3.0 L Estate AWD';
  h.nodes.get('purchase-selection').textContent = `${identity} / CA`;
  h.render(source);
  const sourceLabel = h.nodes.get('reader-vehicle').textContent;
  h.context.quote = { ...scopedQuoteFixture(), configuration_id: vehicle.id, region: vehicle.region, configuration_label: quotedIdentity };
  h.nodes.get('purchase-selection').textContent = `${quotedIdentity} / CA`;
  h.render({ ...source, content_origin: 'canonical', view_revision: 'published' });
  assert.equal(sourceLabel, '2025 Example Wagon · 3.0 L / Touring / Estate / AWD');
  assert.equal(h.nodes.get('reader-vehicle').textContent, sourceLabel);
  assert.equal(h.nodes.get('reader-engine').textContent, 'CA');
  assert.equal(h.nodes.get('purchase-selection').textContent, `${quotedIdentity} / CA`);
});

test('a legacy reader keeps the selected paid order label when configuration fields are absent', async () => {
  const article = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }]);
  const h = articleRouteHarness('firebase', async () => ({ status: 200, data: { article } }));
  h.context.vehicle = { id: routeConfiguration, region: 'CA' };
  runInNewContext(appSection('function selectOrderVehicle(', 'async function openPaidOrder('), h.context);
  h.context.selectOrderVehicle({
    configuration_id: routeConfiguration, region: 'CA', configuration_label: '2025 Example Wagon Touring 3.0 L',
  });
  assert.equal(await h.context.loadArticle('a', h.g), true);
  assert.equal(h.nodes.get('reader-vehicle').textContent, '2025 Example Wagon Touring 3.0 L');
  assert.equal(h.nodes.get('reader-engine').textContent, 'CA');
});

test('a completed simulation opens only its own valid bundled index', async () => {
  const configuration = { id: routeConfiguration, region: 'US' };
  const index = { version: 'v1', configuration, items: [{ id: routeArticle }] };
  for (const [candidate, used] of [[index, true], [undefined, false],
    [{ ...index, configuration: { ...configuration, region: 'CA' } }, false],
    [{ ...index, page: { offset: -1 } }, false]]) {
    const h = loginRouteHarness('');
    h.context.clearProtected = () => {};
    h.context.rememberOrderRoute = () => {};
    h.context.trimArticleSearch = value => value.trim();
    runInNewContext(appSection('function indexResponsePage(', 'async function loadArticles('), h.context);
    runInNewContext(appSection('function selectOrderVehicle(', 'async function purchase('), h.context);
    h.context.completePaidOrder = () => {};
    await h.context.openPaidOrder(h.context.viewGeneration, {
      configuration_id: configuration.id, region: configuration.region, order_id: routeOrder, article_index: candidate,
    });
    const options = h.calls.selectionOptions[0];
    assert.equal(options.quoteMode, 'skip');
    assert.equal(options.firstIndex?.value, used ? index : undefined);
  }
});

test('lost paid prepare recovers stored source or a durable job with scoped GETs only', async () => {
  const { readArticle } = await import('./workshop/article-read.mjs');
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const configuration = { id: routeConfiguration, region: 'CA', engine: 'Synthetic 2.0 L' };
  const ready = mediaArticle([{ type: 'paragraph', text: 'Retained procedure.' }]);
  const pending = { id: 'a', processing: { job_id: 'committed-job', state: 'fetching_source' } };
  for (const [savedLink, detailReplies] of [
    [false, [{ article: ready }]],
    [true, [{ article: ready, configuration }]],
    [true, [{ article: pending, configuration }, { article: ready, configuration }]],
  ]) {
    const calls = [];
    let now = 0;
    const h = articleRouteHarness('firebase', (path, options) => requestArticleJSON(path, {
      ...options,
      fetcher: async (_url, { method, headers }) => {
        calls.push({ path, method, headers, signal: options.signal, startedAt: now });
        if (method === 'POST') {
          now += 300;
          throw new TypeError('The connection was reset after prepare');
        }
        const data = detailReplies.shift();
        assert.ok(data, 'only the initial recovery and durable job polling may read');
        now += 2;
        const response = data.article === pending
          ? { status: 202, headers: { 'Preference-Applied': 'workshop-short-source-check' } }
          : { status: 200 };
        return new Response(JSON.stringify(data), response);
      },
    }));
    const expectedCalls = detailReplies.length + 1;
    h.context.performance = { now: () => now };
    h.context.readArticle = (read, options) => readArticle(read, {
      ...options, now: () => now, wait: async (milliseconds) => { now += milliseconds; },
    });
    h.context.articlePath = id => `/v1/catalog/vehicles/${routeConfiguration}/articles/${id}`;
    h.context.vehicle = { id: routeConfiguration, region: 'CA' };
    h.context.quote = null;
    h.context.access = 'unknown';
    h.context.renderPurchase = () => { h.nodes.get('purchase-selection').textContent = h.context.vehicle.engine; };
    assert.equal(await h.context.loadArticle('a', h.g, { savedLink }), true);
    assert.equal(calls.length, expectedCalls);
    assert.deepEqual(calls.map(({ method }) => method), ['POST', ...Array(expectedCalls - 1).fill('GET')]);
    assert.deepEqual(calls.map(({ startedAt }) => startedAt), expectedCalls === 3 ? [0, 300, 452] : [0, 300]);
    assert.equal(calls[0].path, `/v1/catalog/vehicles/${routeConfiguration}/articles/a/prepare?region=CA`);
    assert.equal(calls[0].headers['X-CSRF-Token'], 'csrf');
    for (const call of calls.slice(1)) {
      assert.equal(call.path, `/v1/catalog/vehicles/${routeConfiguration}/articles/a?region=CA`);
      assert.equal(call.headers['X-CSRF-Token'], undefined);
    }
    assert.ok(calls.every(({ signal }) => signal === h.g.signal));
    assert.equal(h.nodes.get('article-content').textContent, 'Retained procedure.');
    if (savedLink) {
      assert.equal(h.context.access, 'owned');
      assert.equal(h.nodes.get('reader-vehicle').textContent, configuration.engine);
    }
  }
});

test('an interrupted prepare body can recover after success without a retry delay', async () => {
  const { requestArticleJSON } = await import('./workshop/catalog.mjs');
  const configuration = { id: routeConfiguration, region: 'US' };
  const article = mediaArticle([{ type: 'paragraph', text: 'Retained procedure.' }]);
  for (const [status, malformed, retryAfter, expected] of [
    [200, false, 0, null],
    [202, false, 0, null],
    [202, false, 7, { status: 0, code: 'INVALID_RESPONSE' }],
    [200, true, 0, { status: 0, code: 'INVALID_RESPONSE' }],
    [401, false, 0, { status: 401 }],
    [403, false, 0, { status: 403 }],
    [410, false, 0, { status: 410 }],
    [429, false, 7, { status: 429, retryAfterSeconds: 7 }],
    [503, false, 7, { status: 503, retryAfterSeconds: 7 }],
  ]) {
    const calls = [];
    const h = articleRouteHarness('firebase', (path, options) => requestArticleJSON(path, {
      ...options,
      fetcher: async (_url, { method }) => {
        calls.push([method, path]);
        if (method === 'GET') return new Response(JSON.stringify({ configuration, article }));
        const interruptedBody = malformed ? '{"article":' : new ReadableStream({
          start(controller) { controller.error(new TypeError('The response was truncated')); },
        });
        return new Response(interruptedBody, { status, headers: retryAfter ? { 'Retry-After': String(retryAfter) } : {} });
      },
    }));
    h.context.vehicle = configuration;
    h.context.renderPurchase = () => {};
    const loading = h.context.loadArticle('a', h.g, { savedLink: true });
    if (expected) await assert.rejects(loading, expected);
    else assert.equal(await loading, true);
    const prepare = ['POST', '/v1/catalog/vehicles/v/articles/a/prepare?region=US'];
    const detail = ['GET', '/v1/catalog/vehicles/v/articles/a?region=US'];
    assert.deepEqual(calls, expected ? [prepare] : [prepare, detail]);
    assert.equal(Boolean(h.context.currentArticle), !expected);
  }
});

test('paid prepare recovery requires a usable exact article and honors authoritative denial', async () => {
  const lost = Object.assign(new Error('Cannot reach AutoData.'), { status: 0, code: 'NETWORK_UNAVAILABLE' });
  const configuration = { id: routeConfiguration, region: 'US' };
  const article = mediaArticle([{ type: 'paragraph', text: 'Protected procedure.' }]);
  const detailError = status => Object.assign(new Error('Detail unavailable'), {
    status, code: status === 404 ? 'CATALOG_NOT_FOUND' : 'HTTP_ERROR',
  });
  for (const detail of [
    ...[401, 403, 410, 404, 429, 503].map(detailError),
    { status: 200, data: { article } },
    { status: 200, data: { article, configuration: { ...configuration, region: 'CA' } } },
    { status: 200, data: { article, configuration: { ...configuration, id: routeOrder } } },
    { status: 200, data: { article: { ...article, id: 'b' }, configuration } },
    { status: 200, data: { article: { id: 'a' }, configuration } },
    { status: 202, data: { article: { id: 'a' }, configuration } },
  ]) {
    let calls = 0;
    const h = articleRouteHarness('firebase', async () => {
      if (++calls === 1) throw lost;
      if (detail instanceof Error) throw detail;
      return detail;
    });
    h.context.vehicle = configuration;
    const expected = [401, 403, 404, 410].includes(detail.status) ? detail : lost;
    await assert.rejects(h.context.loadArticle('a', h.g, { savedLink: true }), error => error === expected);
    assert.equal(calls, 2);
    assert.equal(h.context.currentArticle, null);
    assert.equal(h.nodes.get('print').disabled, true);
    if (detail.status === 404) assert.equal(h.nodes.get('article-title').textContent, 'Article unavailable');
  }
});

test('only a current paid transport failure can start a prepare recovery GET', async () => {
  const lost = Object.assign(new Error('Cannot reach AutoData.'), { status: 0, code: 'NETWORK_UNAVAILABLE' });
  for (const [mode, demo, error] of [
    ['local', false, lost], ['firebase', true, lost],
    ...[401, 403, 410, 429, 503].map(status => ['firebase', false, Object.assign(new Error('Prepare unavailable'),
      { status, code: 'NETWORK_UNAVAILABLE' })]),
  ]) {
    let calls = 0;
    const h = articleRouteHarness(mode, async () => { calls++; throw error; }, !demo, demo);
    await assert.rejects(h.context.loadArticle('a', h.g), failure => failure === error);
    assert.equal(calls, 1);
  }
  for (const duringRecovery of [false, true]) {
    const inflight = deferredAuthOperation(), detailStarted = deferredAuthOperation();
    const methods = [];
    const h = articleRouteHarness('firebase', async (_path, options) => {
      methods.push(options.method || 'GET');
      if (!duringRecovery) return inflight.promise;
      if (options.method === 'POST') throw lost;
      detailStarted.resolve();
      return inflight.promise;
    });
    const opening = h.context.loadArticle('a', h.g);
    if (duringRecovery) await detailStarted.promise;
    h.navigation.next();
    if (duringRecovery) {
      inflight.resolve({ status: 200, data: { article: mediaArticle([{ type: 'paragraph', text: 'Obsolete.' }]) } });
      await opening;
    } else {
      inflight.reject(lost);
      await assert.rejects(opening, error => error === lost);
    }
    assert.equal(h.g.signal.aborted, true);
    assert.equal(h.context.currentArticle, null);
    assert.deepEqual(methods, duringRecovery ? ['POST', 'GET'] : ['POST']);
  }
});

test('open demo reads an article with GET and no session or checkout', async () => {
  const calls = [], article = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }]);
  const h = articleRouteHarness('firebase', async (path, options) => {
    calls.push({ path, options });
    return { data: { article } };
  }, false, true);
  await h.context.loadArticle('a', h.g);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/v1/catalog/vehicles/v/articles/a?region=US&demo=1');
  assert.equal(calls[0].options.method, undefined);
});

test('a directly opened demo article requires a readable body and its exact fitment', async () => {
  const path = '/v1/catalog/vehicles/v/articles/a?region=US&demo=1';
  const article = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }], [], { content_origin: 'source' });
  for (const scenario of ['ready', 'wrong-fitment', 'wrong-region', 'wrong-article', 'legacy', 'waiting']) {
    let configuration = { id: 'v', region: 'US', make: 'Example', model: 'Car' };
    if (scenario === 'wrong-fitment') configuration.id = 'other';
    if (scenario === 'wrong-region') configuration.region = 'CA';
    if (scenario === 'legacy') configuration = undefined;
    const data = { configuration, article: scenario === 'wrong-article' ? { ...article, id: 'other' } : article };
    const reply = new Response(JSON.stringify(data), { status: scenario === 'waiting' ? 202 : 200 });
    const calls = [];
    const h = articleRouteHarness('firebase', (resource, options) => {
      calls.push({ resource, prefer: options.headers.Prefer });
      assert.equal(options.method, undefined);
      return requestArticleJSON(resource, options);
    }, false, true);
    h.context.vehicle.id = 'v';
    h.context.renderPurchase = () => {};
    const opened = await h.context.loadArticle('a', h.g, {
      savedLink: true, initialDemoDetail: { path, response: Promise.resolve(reply) },
    });
    assert.equal(opened, scenario === 'ready', scenario);
    assert.equal(h.context.currentArticle?.id, scenario === 'ready' ? 'a' : undefined, scenario);
    assert.deepEqual(calls, [{ resource: path, prefer: 'workshop-short-publication-check, workshop-demo-fitment' }]);
  }
});

test('the demo reader consumes a matching detail once and rereads a stale or failed prefetch', async () => {
  const path = '/v1/catalog/vehicles/v/articles/a?region=US&demo=1';
  const current = mediaArticle([{ type: 'paragraph', text: 'Current procedure.' }], [], {
    source_revision_id: 'current-source', canonical_revision_id: 'current-draft',
  });
  for (const scenario of ['current', 'old-source', 'old-draft', 'wrong-id', 'missing', 'truncated']) {
    const prefetched = {
      ...current,
      ...(scenario === 'old-source' ? { source_revision_id: 'older-source' } : {}),
      ...(scenario === 'old-draft' ? { canonical_revision_id: null } : {}),
      ...(scenario === 'wrong-id' ? { id: 'other' } : {}),
    };
    const reply = scenario === 'missing' ? null : new Response(
      scenario === 'truncated' ? '{' : JSON.stringify({ article: prefetched }),
    );
    const freshReads = [];
    const h = articleRouteHarness('firebase', (path, options) => requestArticleJSON(path, {
      ...options,
      fetcher: options.fetcher ?? (async (_path, request) => {
        freshReads.push(request.method);
        return new Response(JSON.stringify({ article: current }));
      }),
    }), false, true);
    await h.context.loadArticle('a', h.g, {
      initialDemoDetail: { path, response: Promise.resolve(reply) },
      indexedArticle: current,
    });
    assert.deepEqual(freshReads, scenario === 'current' ? [] : ['GET'], scenario);
    assert.equal(h.context.currentArticle.id, current.id);
    assert.equal(h.context.currentArticle.source_revision_id, current.source_revision_id);
    assert.equal(h.context.currentArticle.canonical_revision_id, current.canonical_revision_id);
  }
});

for (const mode of ['local', 'firebase', undefined, null, 'LOCAL', 'other']) {
  test(`article opening mode ${String(mode)} uses only its authorized real route`, async () => {
    const calls = [], article = mediaArticle([{ type: 'paragraph', text: 'Stored procedure.' }]);
    const h = articleRouteHarness(mode, async (path, options) => { calls.push({ path, options }); return { data: { article } }; });
    h.context.vehicle = { ...h.context.vehicle, make: 'Example', model: 'Car', engine: '2.0 L' };
    await h.context.loadArticle('a', h.g);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].path, mode === 'local' ? '/v1/catalog/vehicles/v/articles/a?region=US' : '/v1/catalog/vehicles/v/articles/a/prepare?region=US');
    assert.equal(calls[0].options.method || 'GET', mode === 'local' ? 'GET' : 'POST');
    assert.equal(calls[0].options.signal, h.g.signal);
    if (mode === 'local') {
      assert.equal(calls[0].options.body, undefined);
      assert.equal(calls[0].options.headers['X-Workshop-Article-Projection'], 'document');
    } else {
      assert.deepEqual(Object.keys(calls[0].options.body), []);
      assert.equal(calls[0].options.headers['X-CSRF-Token'], 'csrf');
    }
    assert.match(h.nodes.get('article-content').textContent, /Stored procedure/);
    assert.equal(h.context.currentArticle, article);
    assert.equal(h.nodes.get('reader-vehicle').textContent, 'Example Car · 2.0 L');
    assert.equal(h.nodes.get('reader-engine').textContent, 'US');
  });
}

test('local mode preserves actual GET polling responses and session authorization', async () => {
  const calls = [], ready = mediaArticle([{ type: 'paragraph', text: 'Stored result.' }]);
  const h = articleRouteHarness('local', async (path, options) => {
    calls.push({ path, options });
    return { data: { article: calls.length === 1 ? { ...ready, processing: { job_id: 'job', state: 'running' } } : ready } };
  });
  await h.context.loadArticle('a', h.g);
  assert.equal(calls.length, 2);
  assert.ok(calls.every(c => c.path === '/v1/catalog/vehicles/v/articles/a?region=US' && !c.options.method));
  assert.equal(h.context.currentArticle, ready);
  const signedOut = articleRouteHarness('local', () => assert.fail('local mode does not grant a session'), false);
  await signedOut.context.loadArticle('a', signedOut.g);
  assert.equal(signedOut.context.currentArticle, null);
});

for (const mode of ['local', 'firebase']) {
  test(`article ${mode} route rejects canceled reads and cannot publish obsolete responses`, async () => {
    for (const reject of [false, true]) {
      let resolveRead, rejectRead;
      const h = articleRouteHarness(mode, () => new Promise((resolve, fail) => { resolveRead = resolve; rejectRead = fail; }));
      const pending = h.context.loadArticle('a', h.g);
      h.navigation.clear();
      if (reject) rejectRead(new DOMException('canceled', 'AbortError'));
      else resolveRead({ data: { article: mediaArticle([{ type: 'paragraph', text: 'Obsolete content.' }]) } });
      if (reject) await assert.rejects(pending, { name: 'AbortError' });
      else await pending;
      assert.equal(h.context.currentArticle, null);
      assert.doesNotMatch(h.nodes.get('article-content').textContent, /Obsolete/);
    }
  });
}

const legacyIntroSteps = [
  { number: 1, heading: 'Set the marker', instructions: ['Turn the blue training dial to the square marker.'], image_ids: ['owned-diagram'] },
  { number: 2, heading: 'Confirm the marker', instructions: ['Check that the orange marker sits beside the blue square.'] },
];
const legacyIntroText = 'Wholly authored synthetic training instructions for a fictional bench. This fixture describes no real vehicle.';
function legacyIntroArticle(body, changes = {}) {
  return mediaArticle([], [{ id: 'owned-diagram', url: mediaURL('owned'), alt: 'Authored training diagram' }], {
    body, steps: structuredClone(legacyIntroSteps), ...changes,
  });
}
const occurrences = (text, part) => text.split(part).length - 1;

test('legacy introduction stays visible once before ordered usable steps and their image', () => {
  const article = legacyIntroArticle(legacyIntroText), before = JSON.stringify(article);
  const h = articleMediaHarness(), parent = h.content(article), text = parent.textContent;
  assert.equal(occurrences(text, legacyIntroText), 1);
  assert.ok(text.indexOf(legacyIntroText) < text.indexOf(legacyIntroSteps[0].heading));
  assert.ok(text.indexOf(legacyIntroSteps[0].instructions[0]) < text.indexOf(legacyIntroSteps[1].heading));
  for (const step of legacyIntroSteps) {
    assert.equal(occurrences(text, step.heading), 1);
    assert.equal(occurrences(text, step.instructions[0]), 1);
  }
  assert.deepEqual(mediaTags(parent), ['p', 'section', 'section']);
  assert.deepEqual(mediaIDs(parent), ['owned-diagram']);
  assert.equal(JSON.stringify(article), before, 'presentation cannot change retained source or projections');
});

test('legacy numbered replay retains leading headings and callouts without repeated steps', () => {
  const body = 'TRAINING\n\nAuthored introductory note.\n\nNOTE: Keep the bench clear. 1.Set the marker Turn the blue training dial to the square marker. 2.Confirm the marker Check that the orange marker sits beside the blue square.';
  const parent = articleMediaHarness().content(legacyIntroArticle(body));
  assert.deepEqual(mediaTags(parent), ['h3', 'p', 'aside', 'section', 'section']);
  assert.match(parent.textContent, /TRAININGAuthored introductory note\.NoteKeep the bench clear\./i);
  for (const step of legacyIntroSteps) assert.equal(occurrences(parent.textContent, step.instructions[0]), 1);
  assert.deepEqual(mediaIDs(parent), ['owned-diagram']);
});

for (const instructionsOnly of [false, true]) {
  for (const intro of ['', legacyIntroText]) {
    test(`legacy unnumbered complete replay ${instructionsOnly ? 'instructions' : 'headings'} keeps only ${intro ? 'distinct intro' : 'steps'}`, () => {
      const replay = legacyIntroSteps.flatMap(step => [...(instructionsOnly ? [] : [step.heading]), ...step.instructions]).join('\n');
      const article = legacyIntroArticle([intro, replay].filter(Boolean).join('\n\n'));
      const presentation = articlePresentation(article), parent = articleMediaHarness().content(article);
      assert.equal(presentation.introBlocks.length, intro ? 1 : 0);
      if (intro) assert.equal(occurrences(parent.textContent, intro), 1);
      for (const step of legacyIntroSteps) {
        assert.equal(occurrences(parent.textContent, step.heading), 1);
        assert.equal(occurrences(parent.textContent, step.instructions[0]), 1);
      }
    });
  }
}

test('legacy whitespace-only replay differences normalize without changing retained introduction', () => {
  const replay = legacyIntroSteps.flatMap(step => [step.heading, ...step.instructions]).join('\t\r\n');
  const presentation = articlePresentation(legacyIntroArticle('Distinct intro.\n\n'+replay.replaceAll(' ', '\u00a0')));
  assert.deepEqual(presentation.introBlocks, [{ type: 'paragraph', text: 'Distinct intro.' }]);
});

test('legacy numbered step projections from normalization do not create an introduction', () => {
  const steps = [{ action: 'Set the marker', instructions: ['Turn the blue dial.'] }, { action: 'Confirm the marker', instructions: ['Observe the orange marker.'] }];
  const body = steps.map((step, i) => `${i + 1}. ${step.action}\n${step.instructions.join('\n')}`).join('\n');
  assert.deepEqual(articlePresentation({ body, steps }).introBlocks, []);
});

test('legacy partial or differently punctuated unnumbered overlap is preserved without fuzzy deletion', () => {
  for (const body of ['Turn the blue training dial to the square marker.', 'turn the blue training dial to the square marker. Check that the orange marker sits beside the blue square.', 'Turn the blue training dial to the square marker! Check that the orange marker sits beside the blue square.']) {
    const presentation = articlePresentation(legacyIntroArticle(body));
    assert.equal(presentation.introBlocks.map(block => block.text).join(' '), body);
  }
});

test('legacy intro decimals and unrelated numbers remain text; action wins over stale heading in replay', () => {
  const steps = [{ action: 'Set marker', heading: 'Old heading', instructions: ['Use 1.5 turns.'] }];
  assert.deepEqual(articlePresentation({ body: 'Model CTX1.5 reference. Set marker Use 1.5 turns.', steps }).introBlocks,
    [{ type: 'paragraph', text: 'Model CTX1.5 reference.' }]);
  assert.equal(articlePresentation({ body: 'Old heading Use 1.5 turns.', steps }).introBlocks[0].text, 'Old heading', 'distinct stale heading is retained while exact instruction replay is removed');
});

test('legacy introduction never overrides document authority or changes partial-step and empty-body fallbacks', () => {
  const article = legacyIntroArticle(legacyIntroText, { document: { blocks: [{ type: 'paragraph', text: 'Authoritative ordered text.' }] } });
  assert.deepEqual(articlePresentation(article).introBlocks, []);
  const authoritative = articleMediaHarness().content(article);
  assert.equal(authoritative.textContent, 'Authoritative ordered text.');
  assert.deepEqual(mediaIDs(authoritative), []);
  const incomplete = articlePresentation({ body: 'Retain entire fallback.', steps: [legacyIntroSteps[0], {}] });
  assert.deepEqual(incomplete.introBlocks, []);
  assert.deepEqual(incomplete.steps, []);
  assert.deepEqual(incomplete.blocks, [{ type: 'paragraph', text: 'Retain entire fallback.' }]);
  const empty = articleMediaHarness().content(legacyIntroArticle(''));
  assert.deepEqual(mediaTags(empty), ['section', 'section']);
});

test('legacy introduction HTML-like text is inert through actual DOM construction', () => {
  const attack = '<img src=x onerror="globalThis.introExecuted=true"> Authored note.';
  const parent = articleMediaHarness().content(legacyIntroArticle(attack));
  assert.equal(parent.children[0].tagName, 'p');
  assert.equal(parent.children[0].textContent, attack);
  assert.equal(parent.children[0].children.length, 0);
  assert.deepEqual(mediaIDs(parent), ['owned-diagram'], 'only the real structured-step illustration is present');
  assert.equal(globalThis.introExecuted, undefined);
});

for (const [name, body] of [
  ['unrelated warranty list', 'Owned reference. 1. Warranty covers the fictional dial. 2. Storage requires a dry training bench.'],
  ['partial procedure', 'Owned reference. 1. Set the marker Turn the blue training dial to the square marker.'],
  ['changed ordinal', 'Owned reference. 7. Set the marker Turn the blue training dial to the square marker. 8. Confirm the marker Check that the orange marker sits beside the blue square.'],
  ['reordered procedure', 'Owned reference. 2. Confirm the marker Check that the orange marker sits beside the blue square. 1. Set the marker Turn the blue training dial to the square marker.'],
  ['changed instruction', 'Owned reference. 1. Set the marker Turn the blue training dial to a different marker. 2. Confirm the marker Check that the orange marker sits beside the blue square.'],
]) {
  test(`legacy unmatched numbered ${name} retains complete text and ordinals in actual renderer`, () => {
    const article = legacyIntroArticle(body), before = JSON.stringify(article);
    const intro = articlePresentation(article).introBlocks;
    assert.ok(intro.every(block => block.type !== 'step'), 'parts-only legacy steps cannot reach structured renderBlocks');
    const parent = articleMediaHarness().content(article), text = parent.textContent;
    assert.ok(text.includes(body), 'all unmatched numbered body text remains visible verbatim');
    assert.ok(text.indexOf(body) < text.lastIndexOf(legacyIntroSteps[0].heading));
    assert.equal(parent.children.filter(node => node.tagName === 'section').length, 2, 'only actual structured steps become procedure sections');
    assert.equal(JSON.stringify(article), before);
  });
}

test('legacy numbered instructions-only exact replay retains introduction and renders instructions once', () => {
  const body = `${legacyIntroText} 1. ${legacyIntroSteps[0].instructions[0]} 2. ${legacyIntroSteps[1].instructions[0]}`;
  const parent = articleMediaHarness().content(legacyIntroArticle(body));
  assert.equal(occurrences(parent.textContent, legacyIntroText), 1);
  for (const step of legacyIntroSteps) assert.equal(occurrences(parent.textContent, step.instructions[0]), 1);
});

const localOpaqueImagePath = token => `/v1/catalog/images/${token}`;
const localOpaqueImageToken = 'AbCd0123_-'.repeat(15);
test('local opaque image URLs require explicit local mode and retain strict URL boundaries', () => {
  const origin = 'https://cars.example', path = localOpaqueImagePath(localOpaqueImageToken);
  assert.equal(localImageURL(path, origin, { authMode: 'local' }), origin + path);
  for (const authMode of [undefined, null, 'firebase', 'LOCAL', true])
    assert.equal(localImageURL(path, origin, { authMode }), null);
  for (const authMode of ['local', 'firebase', undefined]) {
    assert.equal(localImageURL('/v1/catalog/images/v2.opaque', origin, { authMode }), origin + '/v1/catalog/images/v2.opaque');
    for (const value of [
      'https://cars.example.attacker.test' + path, 'https://other.cars.example' + path,
      'http://cars.example' + path, 'https://cars.example:444' + path,
      'https://user:pass@cars.example' + path, path + '?src=external', path + '#fragment',
      '/other/' + localOpaqueImageToken, path + '/extra', path + '.png', path + '=',
      '/v1/catalog/images/' + 'a'.repeat(37), '/v1/catalog/images/' + 'a'.repeat(41),
      '/v1/catalog/images/' + 'a'.repeat(6001), '/v1/catalog/images/%41' + localOpaqueImageToken,
      'data:image/png;base64,YQ==', 'javascript:alert(1)', path + '\n',
    ]) assert.equal(localImageURL(value, origin, { authMode }), null, value);
  }
});

test('local referenced step images render and retry with opaque tokens without broad compatibility', () => {
  const image = { id: 'local-image', url: localOpaqueImagePath(localOpaqueImageToken), alt: 'Stored diagram' };
  const article = mediaArticle([], [image], { steps: [{ number: 1, action: 'Inspect', instructions: ['Inspect the stored diagram.'], image_ids: ['local-image'] }] });
  for (const mode of ['local', 'firebase', undefined]) {
    const h = articleMediaHarness({ session: { state: { mode } } });
    const parent = h.render(article);
    const images = mediaDescendants(parent, 'img');
    assert.equal(images.length, mode === 'local' ? 1 : 0);
    if (mode === 'local') {
      assert.equal(images[0].src, 'https://cars.example' + image.url);
      assert.equal(images[0].referrerPolicy, 'no-referrer');
      const replacement = localOpaqueImagePath('ZyXw9876_-'.repeat(15));
      assert.equal(h.context.retryImage(images[0], [{ ...image, url: replacement }]), true);
      assert.equal(images[0].src, 'https://cars.example' + replacement);
      h.navigation.clear();
      void h.context.renewMedia(h.g, images[0]);
      assert.equal(images[0].src, 'https://cars.example' + replacement);
    }
  }
});

// Shared with Go search tests; these are hand-authored visible/hidden terms,
// checked against current articlePresentation and the actual reader DOM harness.
const searchRendererFixtures = JSON.parse(readFileSync(new URL('./testdata/workshop-search-renderer.json', import.meta.url), 'utf8'));
for (const fixture of searchRendererFixtures) test(`search renderer fixture: ${fixture.name}`, () => {
  const article = mediaArticle([], [], fixture.article);
  const presentation = articlePresentation(article);
  assert.equal(presentation.introBlocks.length > 0, fixture.has_intro);
  const parent = articleMediaHarness().render(article);
  const rendered = parent.textContent;
  const lower = rendered.toLowerCase();
  const imageAlt = mediaDescendants(parent, 'img').map(image => image.alt).join(' ').toLowerCase();
  for (const query of fixture.visible_queries) {
    for (const word of query.toLowerCase().split(/\s+/)) assert.ok(lower.includes(word), `${query} is visible`);
  }
  for (const query of fixture.accessible_queries || []) assert.ok(imageAlt.includes(query.toLowerCase()), `${query} is an image alternative`);
  for (const query of fixture.hidden_queries) assert.ok(!lower.includes(query.toLowerCase()) && !imageAlt.includes(query.toLowerCase()), `${query} remains hidden`);
  for (const phrase of fixture.once) assert.equal(rendered.split(phrase).length - 1, 1, `${phrase} renders once`);
});

test('source and canonical viewers retain nested list and table cell content', () => {
  for (const origin of ['source', 'canonical']) {
    const h = articleMediaHarness();
    const parent = h.render(mediaArticle([
      { type: 'unordered_list', items: ['Legacy item', { text: 'Inspect', blocks: [
        { type: 'ordered_list', items: ['Nested operation'] },
        { type: 'image', asset_id: 'list', alt: 'Inspect', caption: 'List detail' },
      ] }] },
      { type: 'table', caption: 'Table title', columns: [{ text: 'Diagram' }],
        rows: [{ cells: [{ text: 'Cell detail', blocks: [
          { type: 'image', asset_id: 'cell', alt: 'View', caption: 'Cell view' },
          { type: 'paragraph', text: 'Nested cell instruction' },
        ] }] }], images: [{ asset_id: 'cell' }] },
      { type: 'link', text: 'Related manual', href: 'https://provider.invalid/private.pdf' },
    ], ['cell', 'list'].map(id => ({ id, url: mediaURL(id) })), { content_origin: origin }));
    assert.deepEqual(mediaIDs(parent), ['list', 'cell']);
    assert.deepEqual(mediaIDs(mediaDescendants(parent, 'td')[0]), ['cell']);
    assert.equal(mediaDescendants(parent, 'ol')[0].textContent, 'Nested operation');
    assert.deepEqual(mediaDescendants(parent, 'figcaption').map(node => node.textContent), ['List detail', 'Cell view']);
    assert.equal(mediaDescendants(parent, 'th')[0].textContent, 'Diagram');
    assert.match(parent.textContent, /Nested cell instruction/);
    assert.match(parent.textContent, /Related manual/);
    assert.equal(mediaDescendants(parent, 'a').length, 0);
  }
});

test('figure links use verified captions and avoid ambiguous numbers, measurements and other links', () => {
  const h = articleMediaHarness({ NodeFilter: { SHOW_TEXT: 4 } });
  const images = [
    { id: 'left', caption: 'Fig. 2a' }, { id: 'right' }, { id: 'clip' }, { id: 'page' },
  ].map(img => ({ ...img, url: mediaURL(img.id) }));
  const content = h.content(mediaArticle([
    { type: 'image', asset_id: 'left', alt: 'Cover' },
    { type: 'image', asset_id: 'right', caption: 'Fig. 3' },
    { type: 'image', asset_id: 'clip', caption: 'Figure 3. Clips' },
    { type: 'image', asset_id: 'page', alt: 'Figure from page 4' },
  ], images));
  const figures = mediaDescendants(content, 'figure');
  const links = [];
  const text = (data, excluded = false) => ({
    data, parentElement: { closest: () => excluded },
    replaceWith(...parts) {
      for (const part of parts) if (typeof part !== 'string') links.push(part);
    },
  });
  const nodes = [
    text('Compare Figure\u00a02A to Fig. 2a. See Fig. 3 and Fig. 4.'),
    text('Fig. 2a.3, Fig. 2a–3 and Fig. 2a-3 use 12 mm bolts.'),
    text('Fig. 2a', true),
  ];
  h.context.document.createTreeWalker = () => ({
    nextNode() { this.currentNode = nodes.shift(); return this.currentNode; },
  });
  h.context.linkFigureReferences(content, h.g);
  assert.deepEqual(links.map(link => link.textContent), ['Figure\u00a02A', 'Fig. 2a']);
  assert.ok(links.every(link => link.href === '#' + figures[0].id));
  assert.equal(mediaDescendants(figures[0], 'figcaption')[0].textContent, 'Fig. 2a');
  links[1].dispatch('click', { pointerType: 'mouse', preventDefault() {} });
  assert.equal(figures[0].focusCalls, 1);
  assert.equal(figures[0].lastScroll.block, 'start');
});

test('grouped figure links use the printed labels and retain separators and preview actions', () => {
  const h = articleMediaHarness({ NodeFilter: { SHOW_TEXT: 4 } });
  const labels = ['3', '1', '4B', '7', '7', '12', '2020'];
  const images = labels.map((label, index) => ({ id: 'sheet-' + index, url: mediaURL('sheet-' + index) }));
  const content = h.content(mediaArticle(images.map(({ id }, index) =>
    ({ type: 'image', asset_id: id, caption: 'Figure ' + labels[index] + ': Service drawing' })), images));
  const figures = mediaDescendants(content, 'figure');
  const rows = [
    ['Compare Figures 1 and 3 before removal.', [1, 0]],
    ['See Figs. 1, 3 and 4b to locate the shields.', [1, 0, 2]],
    ['Figures #4B, #3, and #1 show the cover. See Fig. 3 and 1.', [2, 0, 1, 0, 1]],
    ['(Figs.\u00a01 & 3) or Figures 4b or 1.', [1, 0, 2, 1]],
    ['Figures 4B, 1, 3.', [2, 1, 0]],
    ['See Figures 1, 7 and 3.', [1, 0]], // Two different drawings carry label 7.
    ['Compare Figure 3 and Figure 1.', [0, 1]],
    ['Figure 3 and 12 bolts. See Fig. 1, 3 mm.', [0, 1]],
    ['Fig. 1 and 3.5 mm. Fig. 1 and 3/4 inch. Fig. 1 and 3-4.', [1, 1, 1]],
    ['Figure 1 and 2020. Figure 1 and 3,000 rpm.', [1, 1]],
    ['Figure 1 and 3 in. bolts. Figures 2020 and 3. Figs. 1 and 3 to 4.', [1]],
    ['Figures 1 and 3 in the illustration.', [1, 0]],
    ['Figures 1–3, Figures 1 to 3 and Figures 1, 3 through 4.', []],
    ['Figs. 1 and 3–4. Figures 1 and 3 mm. Figures 1 and 3 bolts.', []],
    ['Figures 1 and 3.', [], true],
  ];
  const links = [];
  const nodes = rows.map(([data, , excluded], index) => ({
    data, parentElement: { closest: () => excluded },
    replaceWith(...parts) {
      assert.equal(parts.map(part => typeof part === 'string' ? part : part.textContent).join(''), data);
      links[index] = parts.filter(part => typeof part !== 'string');
    },
  }));
  h.context.document.createTreeWalker = () => ({
    nextNode() { this.currentNode = nodes.shift(); return this.currentNode; },
  });
  h.context.linkFigureReferences(content, h.g);
  for (const [index, [data, expected]] of rows.entries())
    assert.deepEqual((links[index] || []).map(link => link.href), expected.map(i => '#' + figures[i].id), data);

  const last = links[1].at(-1);
  assert.equal(last.textContent, '4b');
  assert.equal(last.getAttribute('aria-label'), 'Figure 4b');
  const previews = [];
  h.context.showFigurePreview = (_link, target, _g, modal) => previews.push([target.figure, modal]);
  last.dispatch('pointerenter', { pointerType: 'mouse' });
  last.dispatch('click', { pointerType: 'touch', preventDefault() {} });
  assert.deepEqual(previews, [[figures[2], false], [figures[2], true]]);
  last.dispatch('click', { pointerType: 'mouse', preventDefault() {} });
  assert.equal(figures[2].focusCalls, 1);
  assert.equal(figures[2].lastScroll.block, 'start');
});

test('source and published viewers place each occurrence of a shared retained PDF figure', () => {
  const diagrams = [{ id: 'shared', url: mediaURL('shared-pdf') }];
  const blocks = [
    { type: 'paragraph', text: 'Open the pump cover.' },
    { type: 'image', block_id: 'page-1-figure', asset_id: 'shared', alt: 'Figure from page 1' },
    { type: 'paragraph', text: 'Inspect the seal.' },
    { type: 'image', block_id: 'page-2-figure', asset_id: 'shared', alt: 'Figure from page 2' },
    { type: 'paragraph', text: 'Install the replacement.' },
  ];
  for (const content_origin of ['source', 'canonical']) {
    const parent = articleMediaHarness().content(mediaArticle(blocks, diagrams, { content_origin }));
    assert.deepEqual(mediaTags(parent), ['p', 'figure', 'p', 'figure', 'p']);
    const occurrences = mediaDescendants(parent, 'img');
    assert.deepEqual(occurrences.map(image => image.alt), ['Figure from page 1', 'Figure from page 2']);
    assert.equal(occurrences[0].src, occurrences[1].src);
  }
});
