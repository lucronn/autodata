import * as catalog from "./catalog.mjs";
import { fitFigureDialog, openFigureViewer } from "./figure-viewer.mjs";
import { createSession } from "./auth.mjs";
import * as commerce from "./commerce.mjs";
import {
  NavigationGeneration,
  awaitingArticleRewrite,
  readyReprojectedSource,
  readArticle,
  readableArticle,
  processingArticle,
  recoverSavedDemoBody,
} from "./article-read.mjs";

const {
  articlePresentation,
  workshopRole,
  articleSearchParams,
  displayArticleTitle,
  configurationLabel,
  loadModelVariants,
  DEFAULT_COLLECTION_POLL_INTERVAL_MS,
  selectorLabel,
  delay,
  filterArticles,
  prioritizeReadableTitle,
  localImageURL,
  matchesRetainedReaderSession,
  retainedReaderBodyComplete,
  readCollection,
  requestJSON,
  requestArticleJSON,
  requestInitialYears,
  requestStoredSelector,
  selectedIndexSessionPreference,
  trimArticleSearch,
  vehicleSelectorPath,
} = catalog;
const {
  createCheckout,
  quoteConfigurationLabel,
  validQuote,
  validScope,
  validLibrary,
  purchaseConfiguration,
  pollOrder,
  readOrder,
  resumableCheckoutURL,
  sameScope,
  uuid,
} = commerce;

const $ = (id) => document.getElementById(id);
const openDemo = document.documentElement.dataset.workshopMode === 'open-demo';
if (openDemo) {
  for (const id of ['signin', 'signout', 'my-vehicles']) $(id).hidden = true;
  $('account-status').hidden = true;
  document.querySelector('.wordmark').href = '/workshop?demo=1';
}
const demoPath = (path) => {
  if (!openDemo) return path;
  const url = new URL(path, location.origin);
  url.searchParams.set('demo', '1');
  return url.pathname + url.search;
};
const names = ["year", "make", "model", "configuration"];
const purchaseConfigPath = "/workshop/purchase-config.json";
const loadingStages = [
  ["year", "Years"],
  ["make", "Makes"],
  ["model", "Models"],
  ["configuration", "Engine / trim"],
  ["articles", "Article catalog"],
  ["article", "Article"],
];
const rows = Object.fromEntries(names.map((name) => [name, []]));
const pickerStates = new Map();
const selectorCache = new Map();
const selectorCacheLifetime = 30_000;
// Keep the startup year list and its make snapshots alongside recent selections.
const selectorCacheSize = 96;
const navigation = new NavigationGeneration();
const searchNavigation = new NavigationGeneration();
const checkout = createCheckout();
let testStripeMode = $("test-banner").hidden === false;
let checkoutModeReady = null;
let selectPreview = null;
let vehicle = null,
  articles = [],
  demoIndexedCount = null,
  articlePage = 0,
  articleCategory = "",
  articleCategories = [],
  indexCategory = "",
  indexPage = null,
  pendingIndexPage = null,
  indexLoaded = false,
  indexComplete = false,
  indexCatalogEmpty = false,
  indexHydrating = false,
  indexFailed = false,
  searchItems = null,
  searchQuery = "",
  searchPending = false,
  searchRefreshPending = false,
  searchComplete = false,
  searchError = false,
  searchTimer = null,
  currentArticle = null,
  renderedRevision = "";
let quote = null,
  failedQuoteScope = null,
  merchant = null,
  merchantRequest = null,
  merchantReadFailed = false,
  purchaseRetrying = false,
  access = "unknown",
  libraryCursor = null,
  libraryPageRequest = null,
  currentOrder = "",
  paidOrder = null,
  unconfirmedOrder = null,
  retryAction = null,
  retryOnCancelAction = null,
  articleImageRefresh = null,
  deferredArticleFigures = null,
  viewGeneration = null,
  articleIndexOrigin = null,
  articleIndexHistorySession = null,
  sessionRequest = null,
  sessionEstablished = false,
  signingIn = false;
const element = (tag, text, className) => {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = String(text);
  if (className) n.className = className;
  return n;
};
const simulatedRenders = new Set();
let renderSession;
const session = createSession({
  onChange(state) {
    if (state.csrf !== renderSession || !state.authenticated) {
      if (renderSession) activePartRender?.abort();
      simulatedRenders.clear();
      renderSession = state.csrf;
    }
    if (!state.authenticated || state.csrf !== articleIndexHistorySession?.csrf)
      articleIndexHistorySession = null;
    const adminLink = $("admin-link");
    if (adminLink) adminLink.hidden = !state.authenticated || !state.admin;
    $("signin").hidden = state.authenticated;
    $("signin").disabled = !state.ready && !state.popupPending;
    $("signin").textContent = state.popupPending
      ? "Reopen Google sign-in"
      : state.confirm
      ? "Confirm Google sign-in"
      : "Sign in with Google";
    $("signout").hidden = !state.authenticated && !state.csrf;
    const accountStatus = $("account-status");
    accountStatus.dataset.signedIn = String(state.authenticated && state.message === "Signed in.");
    accountStatus.textContent = state.message;
    renderPurchase();
  },
});
const scope = () => ({
  configuration_id: vehicle?.id,
  region: vehicle?.region,
});
const articlePath = (id) =>
  `/v1/catalog/vehicles/${encodeURIComponent(vehicle.id)}/articles${id ? `/${encodeURIComponent(id)}` : ""}`;
function articleRequestPath(id, suffix = "", query) {
  const params = new URLSearchParams(query);
  params.set("region", vehicle.region);
  return demoPath(`${articlePath(id)}${suffix}?${params}`);
}
function status(
  text,
  { error = false, busy = false, retry = null, retryText = "Try again", complete = false, cancelable = busy,
    announceOnly = false, modelAlternatives = null, retryOnCancel = null } = {},
) {
  // Cached entry pages have a separate, visually hidden alert.
  const message = $("activity-message");
  const activityText = message ?? $("activity-text");
  activityText.ariaHidden = String(error || complete || announceOnly);
  activityText.textContent = error && message ? "" : text;
  const alternatives = $("model-alternatives");
  if (modelAlternatives) {
    const model = $("model");
    const group = model.value;
    const path = selectorPath("configuration");
    if (alternatives.hidden || alternatives.dataset.path !== path) {
      alternatives.replaceChildren();
      alternatives.dataset.path = path;
    }
    const remaining = new Map(modelAlternatives.map(({ id, name }) => [id, name]));
    for (const button of Array.from(alternatives.children)) {
      if (remaining.get(button.value) === button.textContent) remaining.delete(button.value);
      else button.remove();
    }
    for (const [id, name] of remaining) {
      const button = document.createElement("button");
      button.type = "button";
      button.value = id;
      button.className = "text-button";
      button.textContent = name;
      button.addEventListener("click", () => {
        if (model.disabled || model.value !== group || selectorPath("configuration") !== path ||
            !Array.from(model.options).some(option => option.value === id && !option.disabled)) return;
        model.value = id;
        model.focus();
        model.dispatchEvent(new Event("change", { bubbles: true }));
      });
      alternatives.append(button);
    }
  }
  if (alternatives) alternatives.hidden = !modelAlternatives;
  $("activity").dataset.tone = error ? "error" : busy ? "loading" : "ready";
  $("activity").hidden = announceOnly;
  $("critical-error").textContent = error ? text : "";
  $("completion-status").textContent = !error && (complete || announceOnly) ? text : "";
  $("cancel").hidden = !cancelable;
  $("retry").hidden = !retry;
  if (retry) $("retry").textContent = retryText;
  retryAction = retry;
  retryOnCancelAction = retryOnCancel;
  $("loading-progress").hidden = !busy;
  document.body.dataset.busy = String(busy);
}
function stage(key) {
  const index = Math.max(0, loadingStages.findIndex(([stageKey]) => stageKey === key));
  $("loading-progress-stage").textContent =
    `Step ${index + 1} of ${loadingStages.length} · ${loadingStages[index][1]}`;
  $("loading-progress-bar").removeAttribute("value");
}
function show(id) {
  if (id !== "reader") document.title = "AutoData — The workshop reference";
  for (const section of ["welcome", "catalog", "reader", "library"])
    $(section).hidden = section !== id;
}
function clearProtected() {
  document.title = "AutoData — The workshop reference";
  articleIndexOrigin = null;
  searchNavigation.clear();
  clearTimeout(searchTimer);
  searchItems = null;
  searchQuery = "";
  composingSearch = false;
  searchPending = false;
  searchRefreshPending = false;
  searchComplete = false;
  searchError = false;
  searchTimer = null;
  articles = [];
  demoIndexedCount = null;
  articlePage = 0;
  articleCategories = [];
  indexCategory = "";
  indexPage = null;
  pendingIndexPage = null;
  indexLoaded = false;
  indexComplete = false;
  indexCatalogEmpty = false;
  indexHydrating = false;
  indexFailed = false;
  resetReaderContent();
  $("articles").replaceChildren();
  $("article-categories").hidden = true;
  $("category-list").replaceChildren();
  $("article-category").replaceChildren();
  $("article-title").textContent = "";
  $("catalog-count").textContent = "";
  $("article-page-range").textContent = "";
  $("article-pages").hidden = true;
  $("article-prev").disabled = true;
  $("article-next").disabled = true;
  $("reader").hidden = true;
  $("catalog").hidden = true;
  clearLibrary();
  access = "unknown";
}
function clearLibrary() {
  $("library-items").replaceChildren();
  libraryCursor = null;
  libraryPageRequest = null;
  $("library-more").hidden = true;
  $("library-more").removeAttribute("aria-disabled");
  $("library-message").textContent = "";
}
let activeFigurePreview = null, activePartRender = null;
function resetReaderContent() {
  activePartRender?.abort();
  activeFigurePreview?.close();
  currentArticle = null;
  renderedRevision = "";
  articleImageRefresh = null;
  deferredArticleFigures?.stopWatching?.();
  deferredArticleFigures = null;
  // Detached images can keep downloading after navigation, including legacy step drawings.
  const content = $("article-content");
  for (const img of content.querySelectorAll("img")) {
    if (!img.complete) img.removeAttribute("src");
  }
  content.replaceChildren();
  renderReaderSections();
  $("article-kind").textContent = "";
  $("article-limits").hidden = true;
  $("reader-vehicle").textContent = "";
  $("reader-engine").textContent = "";
  $("print").disabled = true;
  $("print-status").hidden = true;
  document.body.dataset.printable = "false";
}
function readerSectionHeadings() {
  const content = $("article-content");
  if (content.children[0]?.dataset.page) return Array.from(content.children);
  const headings = content.querySelectorAll(":scope > h3.article-heading");
  return Array.from(headings).filter((heading) => heading.textContent.trim());
}
function renderReaderSections(headings = []) {
  const sections = $("reader-sections");
  if (!sections) return; // The previous entry page may still be cached during deployment.
  sections.replaceChildren();
  sections.hidden = headings.length < 2;
  if (sections.hidden) return;
  const pages = Boolean(headings[0].dataset.page);
  sections.setAttribute("aria-label", pages ? "Jump to page" : "Jump to article section");
  const prompt = element("option", pages ? "Pages" : "Sections");
  prompt.value = "";
  sections.append(prompt);
  for (const heading of headings)
    sections.append(element("option", heading.dataset.page || heading.textContent.trim()));
}
function clearUnavailableArticle() {
  resetReaderContent();
  $("article-title").textContent = "Article unavailable";
  document.title = "AutoData — The workshop reference";
}
function invalidate() {
  navigation.clear();
  articleCategory = "";
  failedQuoteScope = null;
  cancelPickerRefreshes();
  currentOrder = "";
  paidOrder = null;
  unconfirmedOrder = null;
  $("check-order").hidden = true;
  clearProtected();
}
async function operation(work, retry = null, request = null) {
  const g = request ?? navigation.next();
  if (!request) viewGeneration = g;
  try {
    await work(g);
  } catch (error) {
    if (!g.current()) return;
    const confirmedPaid = paidOrder?.id === currentOrder &&
      vehicle?.id === paidOrder.configuration_id &&
      vehicle?.region === paidOrder.region;
    if (confirmedPaid && error.code !== "ENTITLEMENT_REVOKED") rememberOrderRoute(currentOrder);
    if ([401, 403, 410].includes(error.status)) {
      // Denial on a child request also ends any concurrent reads for that view.
      if (request) navigation.clear();
      clearProtected();
      show("welcome");
      if (error.status === 401) {
        session.clear();
        void session.bootstrap();
      }
    }
    if (error.code === "ENTITLEMENT_REVOKED") {
      if (confirmedPaid) {
        const id = currentOrder;
        currentOrder = "";
        paidOrder = null;
        $("check-order").hidden = true;
        clearOrderRoute(id);
      }
      access = "revoked";
      show("welcome");
      renderPurchase();
      status("Access to this vehicle has been revoked. Contact support.", {
        error: true,
      });
    } else if (confirmedPaid && error.status !== 401) {
      clearProtected();
      access = "pending";
      show("welcome");
      renderPurchase();
      status(error.code === "ENTITLEMENT_REQUIRED"
        ? "Payment received. Access is not ready. Check payment status again; do not pay again."
        : "Payment received, but articles are unavailable. Check payment status again or contact support; do not pay again.", {
        error: true,
      });
    } else if (error.code === "ENTITLEMENT_REQUIRED") {
      access = "missing";
      show("welcome");
      renderPurchase();
      status(!$("purchase-action").disabled &&
        $("purchase-action").textContent === "Buy for $20 USD"
          ? "This vehicle is available to purchase."
          : $("purchase-message").textContent, { announceOnly: true });
    } else
      status(error.message || "AutoData is unavailable. Try again.", {
        error: true,
        retry,
      });
  } finally {
    if (g.current()) {
      $("cancel").hidden = true;
      $("loading-progress").hidden = true;
      document.body.dataset.busy = "false";
    }
  }
}
function updateURL({
  article = "", replace = false, library = false, previousArticle = "", indexRow = null, referenceFigure = "",
} = {}) {
  const p = new URLSearchParams();
  if (openDemo) p.set('demo', '1');
  for (const name of names) if ($(name).value) p.set(name, $(name).value);
  if (vehicle?.id) {
    if (vehicle.selector) {
      p.set("make", vehicle.selector.make);
      p.set("model", vehicle.selector.model);
    }
    p.set("configuration", vehicle.id);
    p.set("region", vehicle.region);
  }
  if (article) p.set("article", article);
  if ($("search").value) p.set("q", $("search").value);
  if (articleCategory && vehicle?.id && !library) p.set("category", articleCategory);
  if (library) p.set("view", "library");
  if (!article && currentOrder && new URLSearchParams(location.search).get("order") === currentOrder)
    p.set("order", currentOrder);
  const url = `${location.pathname}${p.size ? `?${p}` : ""}`;
  const fragment = referenceFigure ? "#workshop-reference-" + referenceFigure : "";
  if (url !== location.pathname + location.search || fragment && fragment !== location.hash) {
    const state = previousArticle || indexRow ? {} : null;
    if (previousArticle) state.workshopRelatedFrom = previousArticle;
    if (indexRow) {
      // A related article may itself link elsewhere. Keep the original index row
      // separate from the immediate parent used by Previous article.
      state.workshopIndexRow = { articleID: indexRow.articleID, marker: indexRow.marker, readerURL: url };
    }
    history[replace ? "replaceState" : "pushState"](state, "", url + fragment);
  }
}
function rememberOrderRoute(id) {
  const params = new URLSearchParams(location.search);
  params.delete("article");
  params.set("order", id);
  const query = `?${params}`;
  if (query !== location.search) history.replaceState(null, "", location.pathname + query);
  $("check-order").hidden = false;
}
function clearOrderRoute(id, keepVehicle = false) {
  const params = new URLSearchParams(location.search);
  if (params.get("order") !== id) return;
  params.delete("order");
  if (keepVehicle && validScope(scope())) {
    params.set("configuration", vehicle.id);
    params.set("region", vehicle.region);
  }
  history.replaceState(null, "", `${location.pathname}${params.size ? `?${params}` : ""}`);
}
function populate(name, items, desired = "", placeholder = "Select") {
  const select = $(name);
  const selected = desired || select.value;
  rows[name] = name === "year" ? [...items].sort((a, b) => b.year - a.year) : items;
  const options = rows[name].map((item) => pickerChoice(name, item, selected));
  const unchanged = select.options[0]?.text === placeholder &&
    select.options.length === options.length + 1 && options.every(({ value, label, disabled, hidden }, index) => {
    const option = select.options[index + 1];
    return option.value === value && option.text === label && option.disabled === disabled && option.hidden === hidden;
  });
  if (!unchanged) {
    select.replaceChildren(
      new Option(placeholder, ""),
      ...options.map(pickerOption),
    );
  }
  const nextValue = options.some(({ value, disabled }) => value === selected && !disabled) ? selected : "";
  if (select.value !== nextValue) select.value = nextValue;
  select.disabled = options.every(option => option.disabled);
  showPickerSelection(select);
}
function pickerChoice(name, item, selected = "") {
  // Some direct and alternate catalog paths include a 4WD-only engine under
  // 2WD. Exclude it from new selections while preserving existing saved IDs.
  const wrongDrive = name === "configuration" && item.id !== selected &&
    item.year === 2018 && item.region === "US" && /^Jeep(?: Truck)?$/i.test(item.make) &&
    /^Grand Cherokee 2WD$/i.test(item.model) && /^5\.7(?:\s*L)?$/i.test(item.engine);
  const disabled = name === "configuration" && (wrongDrive || configurationChoiceDisabled(item));
  const label = selectorLabel(name, item);
  return {
    value: String(item.id ?? item.year),
    // Keep placeholder nodes available for later updates while hiding them from the menu.
    hidden: name === "configuration" && (wrongDrive || item.configuration_unresolved === true),
    label: disabled ? `${label} · Unavailable` : label,
    disabled,
  };
}
function configurationChoiceDisabled(item) {
  return item.configuration_unresolved === true || item.engine_variant_market_unverified === true;
}
// Keep the platform picker, with room for multi-line model and trim names.
function showPickerSelection(select) {
  const field = select.closest?.(".select-field");
  if (!field) return;
  const label = select.value && select.selectedOptions[0]?.text;
  if (label) field.dataset.selection = label;
  else delete field.dataset.selection;
}
function pickerOption({ value, label, disabled, hidden }) {
  const option = new Option(label, value);
  option.disabled = disabled;
  option.hidden = hidden;
  return option;
}
function selectorPath(name, selection = { year: $("year").value, make: $("make").value, model: $("model").value }) {
  return vehicleSelectorPath(name, selection);
}
function canCachePublicSelectors() {
  // The server marks this shell using the policy that mounts the selector routes.
  return $("workshop-catalog-module")?.dataset?.publicSelectors === "true" && session.state.mode !== "local";
}
function cachedSelector(path, desired = "") {
  if (!canCachePublicSelectors()) return null;
  const entry = selectorCache.get(path);
  if (entry?.expires > performance.now()) {
    const response = entry.response;
    if (response.complete === false && desired &&
        !response.items.some(item => String(item.id ?? item.year) === desired)) return null;
    return response;
  }
  selectorCache.delete(path);
  return null;
}
function rememberSelector(path, name, response, expires) {
  if (!canCachePublicSelectors() || !response.items.length || response.refreshFailed || response.timedOut) return;
  const complete = !response.hydrating &&
    (response.complete === true || (name === "year" && response.complete === undefined));
  // Makes and models can be chosen while their provider coverage is incomplete.
  const partialChoices = (name === "make" || name === "model") && response.complete === false;
  if (!complete && !partialChoices) return;
  selectorCache.delete(path);
  selectorCache.set(path, { response, expires: expires ?? performance.now() + selectorCacheLifetime });
  if (selectorCache.size > selectorCacheSize) selectorCache.delete(selectorCache.keys().next().value);
}
function pickerHasChoices(name, items) {
  return name === "configuration"
    ? items.some(item => !configurationChoiceDisabled(item))
    : items.length > 0;
}
function usableEngineChoices(name, response) {
  return name === "configuration" && !response.hydrating && pickerHasChoices(name, response.items) &&
    response.items.every((item) => item.complete !== false);
}
function groupedModelNames() {
  const selected = $("model").value;
  const group = rows.model.find((item) => item.id === selected);
  const names = group?.name?.split("/").map((name) => name.trim());
  const keys = names?.map((name) => name.toLowerCase());
  if (!keys || keys.length < 2 || keys.includes("") || new Set(keys).size !== keys.length) return null;
  return names;
}
function groupedModelChoices(names) {
  if (!names) return null;
  const selected = $("model").value;
  const choices = names.flatMap((name) => {
    const model = rows.model.find((item) => item.id !== selected && item.name?.toLowerCase() === name.toLowerCase());
    return model ? [{ id: model.id, name }] : [];
  });
  return choices.length ? choices : null;
}
function drivetrainModelChoices() {
  const selected = $("model").value;
  const name = rows.model.find((item) => item.id === selected)?.name?.trim().toLowerCase();
  if (!name) return null;
  const choices = rows.model.flatMap((item) => {
    const sibling = item.name?.trim().match(/^(.+?)(?:\s*-\s*|\s+)(?:AWD|FWD|RWD|2WD|4WD|4x2|4x4)$/i);
    return item.id !== selected && sibling?.[1].trim().toLowerCase() === name
      ? [{ id: item.id, name: selectorLabel("model", item) }]
      : [];
  });
  return choices.length ? choices : null;
}
function readStoredSelector(path, signal, timeout) {
  return requestStoredSelector(path, { signal, timeout }, requestJSON);
}
function cancelPickerRefreshes() {
  for (const picker of pickerStates.values()) picker.refresh?.abort();
}
async function readStoredPicker(picker, name, signal, timeout, waitForHydration = false) {
  const path = waitForHydration ? `${picker.path}&wait_for_hydration=1` : picker.path;
  const stored = await readStoredSelector(path, signal, timeout);
  signal.throwIfAborted();
  if (name === "year" || stored.complete) return stored;
  if (stored.hydrating || stored.discovering) {
    picker.discoveryInstance = stored.discovery_instance;
  } else if (picker.discoveryInstance && stored.discovery_instance &&
      stored.discovery_instance !== picker.discoveryInstance) {
    // An idle peer cannot confirm that the scheduling instance has finished.
    const usable = usableEngineChoices(name, stored);
    return { ...stored, hydrating: !usable, discovering: usable };
  } else {
    picker.discoveryInstance = undefined;
  }
  return stored;
}
async function refreshPicker(name, { followDiscovery = false, waitForDiscovery = false, startDiscovery = false, onChoices } = {}) {
  const picker = pickerStates.get(name);
  const select = $(name);
  if (!picker?.incomplete || select.disabled || picker.path !== selectorPath(name) ||
      picker.loading?.current() || (picker.refresh && !picker.refresh.signal.aborted)) return;
  const refresh = new AbortController();
  picker.refresh = refresh;
  try {
    if (waitForDiscovery) await delay(DEFAULT_COLLECTION_POLL_INTERVAL_MS, refresh.signal);
    await readCollection(async (timeout) => {
      if (!startDiscovery) return readStoredPicker(picker, name, refresh.signal, timeout);
      startDiscovery = false;
      const data = await requestJSON(picker.path, { signal: refresh.signal, timeout, optionalModelRefresh: true });
      if (data.hydrating || data.discovering) picker.discoveryInstance = data.discovery_instance;
      return data;
    }, {
      signal: refresh.signal,
      // Reopening checks a partial list once. A discovery in progress can keep adding rows.
      attempts: followDiscovery || name === "configuration" ? undefined : 1,
      backoffWithChoices: true,
      hasChoices: data => pickerHasChoices(name, data.items),
      onUpdate(data) {
        if (pickerStates.get(name) !== picker || picker.path !== selectorPath(name) || select.disabled)
          return;
        if (!data.items.length) return;
        picker.incomplete = data.complete !== true;
        rememberSelector(picker.path, name, data);
        if (name === "configuration" && rows[name].some(item => item.serviceFallback)) {
          // Preserve the exact service ID once the driver has chosen it.
          if (!select.value && pickerHasChoices(name, data.items)) populate(name, data.items);
          return;
        }
        const refreshParentChoices = name === "make" || name === "model";
        if (refreshParentChoices || (name === "configuration" && rows[name].some(configurationChoiceDisabled))) {
          const refreshed = new Map(data.items.map((item) => [String(item.id), item]));
          const options = new Map(Array.from(select.options, (option) => [option.value, option]));
          rows[name] = rows[name].map((item) => {
            const current = refreshed.get(String(item.id));
            if (!current) return item;
            if (!refreshParentChoices &&
                (!configurationChoiceDisabled(item) || current.engine_variant !== item.engine_variant)) return item;
            const choice = pickerChoice(name, current);
            const option = options.get(choice.value);
            if (option) {
              if (option.text !== choice.label) option.text = choice.label;
              if (option.disabled !== choice.disabled) option.disabled = choice.disabled;
              if (option.hidden !== choice.hidden) option.hidden = choice.hidden;
            }
            return current;
          });
        }
        const known = new Set(rows[name].map((item) => String(item.id ?? item.year)));
        const additional = data.items.filter((item) => !known.has(String(item.id ?? item.year)));
        if (additional.length && name === "year") {
          populate(name, [...rows[name], ...additional]);
        } else if (additional.length) {
          rows[name] = [...rows[name], ...additional];
          select.append(...additional.map((item) => pickerOption(pickerChoice(name, item))));
        }
        showPickerSelection(select);
        onChoices?.();
        if (name === "model") pickerStates.get("configuration")?.onModelChoices?.();
      },
    });
  } catch {
    // Opening a picker can still use its existing choices if the optional read fails.
  } finally {
    if (picker.refresh === refresh) picker.refresh = null;
  }
}
async function loadOptions(name, g, desired = "", initial = null, {
  initialIsLive = false, initialRequest, retry = () => restoreRoute(),
} = {}) {
  const path = selectorPath(name);
  pickerStates.get(name)?.refresh?.abort();
  const picker = { path, incomplete: false, loading: g };
  pickerStates.set(name, picker);
  const cached = cachedSelector(path);
  const choice = (item) => String(item.id ?? item.year) === desired;
  const label = name === "configuration" ? "engine / trim" : name;
  const parentMarketUnverified = name === "configuration" && !desired && ["make", "model"].some(parent =>
    rows[parent]?.some(item => item.id === $(parent).value && item.market_unverified === true));
  const enginePrompt = "Choose an engine or trim to check U.S. repair coverage.";
  const stopWithChoices = name !== "configuration" && !desired;
  const groupNames = name === "configuration" && !desired ? groupedModelNames() : null;
  let modelAlternatives = groupedModelChoices(groupNames);
  const suggestDrivetrains = name === "configuration" && !desired && !groupNames;
  let loadingStatus = modelAlternatives
    ? "Checking engines for this group. You can choose an individual model."
    : `Loading ${label} choices…`;
  let requestedSelector = false;
  function nextHydrationRead(response, attempt) {
    // Preserve the early probe for quickly available and partially stored engines.
    if (!response.hydration_wait || (attempt === 0 && name === "configuration")) return undefined;
    return async timeout => {
      try {
        const budget = Math.min(DEFAULT_COLLECTION_POLL_INTERVAL_MS + 350, timeout);
        return await readStoredPicker(picker, name, g.signal, budget, true);
      } catch (error) {
        g.signal.throwIfAborted();
        if (!error.retryAfterSeconds && (error.status === 0 || error.status === 408 || error.status >= 500)) return null;
        throw error;
      }
    };
  }
  function trackDiscovery(response) {
    if (g.current() && (response.hydrating || response.discovering))
      picker.discoveryInstance = response.discovery_instance;
    return response;
  }
  const variantPrompt = "Choose the option that matches your engine, body style and drivetrain.";
  const variants = [];
  let variantLookup;
  let directItems;
  function engineOptions(items) {
    if (!variants.length) return items;
    const direct = pickerHasChoices(name, items) ? items : [];
    if (direct.length && variants[0].serviceFallback)
      return variants.some(item => item.id === $(name).value) ? variants : direct;
    return [...direct, ...variants];
  }
  function showChoices(data) {
    if (!g.current()) return;
    directItems = data.items;
    if (suggestDrivetrains && !variantLookup && rows.make?.length &&
        (directItems.length <= 1 || !pickerHasChoices(name, directItems))) {
      const selection = { year: $("year").value, make: $("make").value, model: $("model").value };
      variantLookup = loadModelVariants(selection, {
        makes: rows.make, models: rows.model, signal: g.signal, request: requestJSON,
        directAvailable: pickerHasChoices(name, directItems),
        // A recorded engine may cover just one trim. Keep the other stored
        // drives available on repeat visits without starting more discovery.
        storedOnly: directItems.some(item => !configurationChoiceDisabled(item) &&
          (item.engine || item.engine_variant || item.trim || item.drivetrain)),
        refreshModels(update) {
          void refreshPicker("model", {
            followDiscovery: true, startDiscovery: true, onChoices: () => update(rows.model),
          });
        },
        onChoices(items) {
          if (!g.current() || pickerStates.get(name) !== picker) return;
          if (items[0].serviceFallback && pickerHasChoices(name, directItems)) return;
          variants.push(...items);
          populate(name, engineOptions(directItems));
          status(variantPrompt);
        },
      });
    }
    picker.incomplete = data.complete === false ||
      (data.complete !== true && Boolean(data.hydrating || data.discovering));
    const options = engineOptions(data.items);
    const hasChoices = pickerHasChoices(name, options);
    const reference = name === "configuration" && !hasChoices ? data.vehicle_reference : null;
    populate(name, options, desired, reference?.powertrain);
    if (!(data.hydrating || data.discovering)) return;
    if (modelAlternatives && !hasChoices) return;
    const drivetrainChoices = !hasChoices && suggestDrivetrains ? drivetrainModelChoices() : null;
    let message = drivetrainChoices
      ? "Checking engines and trims. You can choose a drivetrain-specific model."
      : hasChoices ? `More ${label} choices are loading. You can choose an available option.`
      : reference ? "Checking repair coverage for this vehicle…"
      : data.items.length ? "Checking available engines and trims…" : `Loading ${label} choices…`;
    if (hasChoices && parentMarketUnverified) message = `More engine or trim choices are loading. ${enginePrompt}`;
    if (message === loadingStatus) return;
    loadingStatus = message;
    status(message, { busy: !data.items.length || Boolean(drivetrainChoices), cancelable: true,
      modelAlternatives: drivetrainChoices, retryOnCancel: retry });
  }
  status(loadingStatus, { busy: true, modelAlternatives, retryOnCancel: retry });
  stage(name);
  $(name).disabled = true;
  const result = await readCollection(
    async (timeout) => {
      if (cached && (!desired || cached.items.some(choice))) return trackDiscovery(cached);
      if (initial) {
        const response = await initial;
        initial = null;
        g.signal.throwIfAborted();
        if (Array.isArray(response?.items)) {
          if (initialIsLive) {
            requestedSelector = true;
            if (initialRequest?.sameOrigin && name === "model" && pickerHasChoices(name, response.items)) picker.sameOrigin = true;
            return trackDiscovery(response);
          }
          const discoveryActive = response.hydrating || response.discovering;
          const storedChoicesReady = desired
            ? response.items.some(choice)
            : response.complete === true || (stopWithChoices && discoveryActive && response.items.length > 0);
          if (name === "year" || storedChoicesReady) {
            // A stored read can only report discovery that has already started.
            if (name !== "year" && response.complete !== true && !discoveryActive)
              void requestJSON(path, { signal: g.signal, optionalModelRefresh: name === "model" })
                .then(trackDiscovery).catch(() => null);
            return trackDiscovery(response);
          }
          if (response.items.length) {
            // Make stored choices usable while the verified parent starts discovery.
            showChoices({ ...response, hydrating: true });
          }
        }
        // Stored descendants cannot start ingestion. A regular read can do so once the parent is valid.
      }
      if (name !== "year" && requestedSelector) return readStoredPicker(picker, name, g.signal, timeout);
      requestedSelector = true;
      const cache = canCachePublicSelectors() ? "default" : "no-store";
      const modelPicker = pickerStates.get("model");
      const preferSameOrigin = name === "configuration" && modelPicker?.sameOrigin && modelPicker.path === selectorPath("model");
      const response = await requestJSON(path, {
        signal: g.signal, timeout, cache, preferSameOrigin, deferModelRefresh: name === "model" && !desired,
        onStoredChoices: name === "model" || name === "configuration"
          ? data => showChoices({ ...data, complete: false, hydrating: true })
          : undefined,
      });
      return trackDiscovery(response);
    },
    {
      signal: g.signal,
      desired,
      backoffWithChoices: true,
      backoffWithoutChoices: name !== "year",
      retryEmptyTransientRead: name === "model",
      emptyProbeDelays: name === "model" || name === "configuration" ? [350, 800] : undefined,
      stopWithChoices,
      hasChoices: data => pickerHasChoices(name, data.items),
      nextEmptyRead: name === "make" || name === "configuration" ? nextHydrationRead : undefined,
      async emptyProbe(timeout) {
        try {
          return await readStoredPicker(picker, name, g.signal, timeout);
        } catch (error) {
          g.signal.throwIfAborted();
          if (error.status === 401 || error.status === 403) throw error;
          return null;
        }
      },
      onUpdate: showChoices,
    },
  ).finally(() => { picker.loading = null; });
  if (!g.current()) return;
  if (result !== cached) rememberSelector(path, name, result);
  if (variantLookup && !variants.length && !pickerHasChoices(name, result.items)) {
    await variantLookup;
    if (!g.current()) return;
  }
  if (variants.length && rows[name].some(item => item.selector)) {
    status(variantPrompt);
    return;
  }
  const selected = desired && result.items.some(choice);
  const choicesReady = stopWithChoices && result.items.length > 0;
  const incomplete = result.refreshFailed || result.timedOut || (result.complete === false && !choicesReady);
  if (groupNames && modelAlternatives?.length !== groupNames.length &&
      !pickerHasChoices(name, result.items) && pickerStates.get("model")?.incomplete) {
    let announcedChoices;
    const showAvailableModels = () => {
      if (!g.current()) return;
      modelAlternatives = groupedModelChoices(groupNames);
      const choices = modelAlternatives?.map(({ id }) => id).join("/") ?? "";
      if (announcedChoices === choices) return;
      announcedChoices = choices;
      const message = modelAlternatives
        ? "Checking for more individual models. You can choose an available model."
        : "Checking available models for this group…";
      status(message, { busy: true, modelAlternatives, retryOnCancel: retry });
    };
    showAvailableModels();
    // Choosing the group canceled the picker refresh. Resume stored reads if its engine list is empty.
    await refreshPicker("model", { followDiscovery: true, onChoices: showAvailableModels });
    if (!g.current()) return;
  }
  if (modelAlternatives && !pickerHasChoices(name, result.items)) {
    status("Choose an individual model to see available engines and trims.",
      { modelAlternatives, retry: incomplete ? retry : null });
    return;
  }
  if (suggestDrivetrains && !pickerHasChoices(name, result.items)) {
    picker.onModelChoices = () => {
      if (!g.current() || pickerHasChoices(name, rows[name])) return false;
      const choices = drivetrainModelChoices();
      if (!choices) return false;
      status("Choose a drivetrain-specific model to see its engines and trims.",
        { modelAlternatives: choices, retry: incomplete ? retry : null });
      return true;
    };
    const shown = picker.onModelChoices();
    if (pickerStates.get("model")?.incomplete) void refreshPicker("model", { followDiscovery: true });
    if (shown) return;
  }
  if (name === "configuration" && !desired && result.vehicle_reference && !pickerHasChoices(name, result.items)) {
    status(incomplete ? "Workshop could not verify repair coverage."
      : "Repair coverage is unavailable for this vehicle.", { complete: true, retry: incomplete ? retry : null });
    return;
  }
  if (!selected && incomplete) {
    if (!desired && name === "configuration") {
      if ($(name).disabled) throw new Error("Engines and trims could not be loaded for this model.");
      status(parentMarketUnverified ? enginePrompt : "Choose an available engine or trim.",
        { complete: true, retry, retryText: "Check for more engines" });
      return;
    }
    if (!desired && result.items.length) {
      status(`Choose an available ${label}. Some choices could not be loaded.`, { retry });
      return;
    }
    throw new Error(
      result.items.length
        ? "Some choices could not be loaded. Choose an available option or try again."
        : "These choices could not be loaded. Try again.",
    );
  }
  if (desired && !selected) {
    if (name === "configuration" && pickerHasChoices(name, result.items))
      throw new Error("The engine choices for this model have changed. Choose an engine or trim to continue.");
    throw new Error("This saved vehicle choice is unavailable. Choose another vehicle.");
  }
  if (name === "configuration") {
    const desiredChoice = desired && result.items.find(choice);
    if (desiredChoice && configurationChoiceDisabled(desiredChoice))
      throw new Error("This saved engine or trim is unavailable. Choose an available option.");
    if (result.items.length && result.items.every(configurationChoiceDisabled)) {
      status("Repair coverage is unavailable for this vehicle. Choose another vehicle.");
      return;
    }
    if (parentMarketUnverified && result.items.length) {
      status(enginePrompt);
      return;
    }
  }
  status(
    result.items.length
      ? "Choose your vehicle to continue."
      : "No choices are available for this selection. Choose another vehicle.",
    { announceOnly: result.items.length > 0 },
  );
  if (name === "model" && !desired && result.refresh_deferred) {
    // Let a new empty lookup start first when the customer can already choose a model.
    void refreshPicker(name, { followDiscovery: true, waitForDiscovery: true, startDiscovery: true });
  } else if (result === cached && picker.incomplete) {
    void refreshPicker(name, { followDiscovery: name === "model" && !desired });
  } else if ((name === "make" || name === "model") && !desired && result.hydrating) {
    void refreshPicker(name, { followDiscovery: true, waitForDiscovery: true });
  }
}
function retryPicker(name) {
  const path = selectorPath(name);
  const retry = () => {
    if (selectorPath(name) !== path) return;
    const button = $("retry");
    const restoreFocus = document.activeElement === button;
    const pending = operation((g) => loadOptions(name, g, "", null, { retry }), retry);
    const generation = viewGeneration;
    if (!restoreFocus) return pending;
    return pending.then(() => {
      if (!generation.current() || document.activeElement !== document.body) return;
      const select = $(name);
      const next = !select.disabled && pickerHasChoices(name, rows[name])
        ? select : button.hidden ? $("vehicle-picker") : button;
      next.focus({ preventScroll: true });
    });
  };
  return retry;
}
function renderPurchase() {
  if (!$("purchase")) return;
  const confirming = unconfirmedOrder?.id === currentOrder &&
    vehicle?.id === unconfirmedOrder.configuration_id &&
    vehicle?.region === unconfirmedOrder.region;
  const paymentReceived = session.state.authenticated && (access === "pending" ||
    (access === "unknown" && paidOrder !== null && paidOrder.id === currentOrder &&
      vehicle?.id === paidOrder.configuration_id && vehicle?.region === paidOrder.region));
  const priced = validQuote(quote, scope());
  const configured = !openDemo && priced && purchaseConfigured();
  const simulation = merchant?.checkout_mode === "simulation";
  const canPurchase = session.state.authenticated && access === "missing" && !confirming && configured;
  const canResume = Boolean(checkoutToResume());
  const offerRetry = validScope(scope()) && (merchantReadFailed || purchaseRetrying || sameScope(failedQuoteScope, scope())) &&
    !confirming && !canResume && !paymentReceived && ["unknown", "missing"].includes(access);
  const purchaseLabel = vehicle?.orderLabel || (priced ? quote.configuration_label : vehicleIdentityLabel());
  $("purchase").hidden = !validScope(scope());
  selectPreview?.(!session.state.authenticated && !currentOrder ? scope() : null);
  $("purchase-selection").textContent =
    [purchaseLabel, vehicle?.region].filter(Boolean).join(" / ");
  $("purchase-consent").hidden = !canPurchase;
  $("agreement").disabled = !canPurchase;
  if (openDemo) {
    $("purchase").hidden = true;
    $("purchase-terms").hidden = true;
    return;
  }
  const price = $("purchase-price");
  price.hidden = !configured || access === "owned" || paymentReceived || (confirming && session.state.authenticated);
  price.textContent = price.hidden ? "" : simulation ? "No charge · simulated $20 USD" : "$20 USD · one-time";
  $("purchase-terms").hidden = !configured;
  $("purchase-message").textContent =
    access === "revoked"
      ? "Access revoked. Contact the published support address."
      : access === "owned"
        ? indexCatalogEmpty
          ? "Owned."
          : "Owned. Open your articles without another purchase."
        : paymentReceived
          ? simulation
            ? "Simulated purchase complete. Article access is still being checked."
            : "Payment received. Article access is still being checked. Use Check payment status; do not pay again."
          : confirming && session.state.authenticated
            ? pendingOrderMessage(unconfirmedOrder.state, canResume)
            : merchantRequest || purchaseRetrying
              ? "Checking purchase availability…"
              : simulation && !session.state.authenticated && !offerRetry
                ? "Sign in with Google to simulate purchase. No payment is collected."
                : !configured
                  ? "Purchasing is currently unavailable. You can keep browsing."
                  : !session.state.authenticated
                    ? "Sign in to check access and purchase for your account."
                    : access === "missing"
                      ? simulation
                        ? "Simulate this purchase to add the selected vehicle to My vehicles. No card details are needed."
                        : "One purchase for this exact configuration and region. No renewal is required, subject to published terms and source availability."
                      : "Checking access. Try again if the service is unavailable.";
  const action = $("purchase-action");
  action.dataset.retryAvailability = String(offerRetry);
  if (offerRetry && purchaseRetrying) action.setAttribute("aria-disabled", "true");
  else action.removeAttribute("aria-disabled");
  action.hidden = !offerRetry && session.state.authenticated && access !== "owned" &&
    !paymentReceived && !canResume && !confirming && !canPurchase;
  action.textContent = offerRetry ? "Retry purchase availability" : action.hidden ? "" : !session.state.authenticated
    ? session.state.popupPending ? "Reopen Google sign-in" : "Sign in with Google"
    : access === "owned"
      ? (indexCatalogEmpty ? "Check article availability" : "Open articles")
      : paymentReceived
        ? (simulation ? "Simulation complete" : "Payment received")
        : canResume
          ? "Continue checkout"
          : confirming
            ? ({ open: "Checkout open", unavailable: "Checkout status unavailable" }[unconfirmedOrder.state] || "Payment pending")
            : (simulation ? "Simulate purchase" : "Buy for $20 USD");
  action.disabled = offerRetry ? false : !session.state.authenticated
    ? !session.state.ready && !session.state.popupPending
    : access === "owned"
      ? false
      : !canPurchase && !canResume;
  $("policy-links").replaceChildren();
  if (configured)
    for (const [field, label] of [
      ["terms_url", "Terms"],
      ["privacy_url", "Privacy"],
      ["refund_url", "Refund policy"],
      ["contact_url", "Contact"],
    ]) {
      const link = element("a", label);
      link.href = merchant[field];
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      $("policy-links").append(link);
    }
  $("tax-notice").textContent = configured ? merchant.tax_notice : "";
}
function checkoutToResume() {
  return unconfirmedOrder?.resumeUntil > Date.now() &&
    unconfirmedOrder.id === currentOrder && sameScope(unconfirmedOrder, scope()) &&
    session.state.authenticated && ["unknown", "missing"].includes(access) &&
    !openDemo ? unconfirmedOrder : null;
}
function pendingOrderMessage(state, canResume) {
  if (state === "open")
    return canResume
      ? "Checkout is open. Continue checkout for the same order or check payment status."
      : "Checkout is open. Check payment status before starting another payment.";
  if (state === "creating") return "Checkout is being prepared. Use Check payment status before starting another payment.";
  if (state === "reconciliation_required") return "Payment status needs verification. Use Check payment status. Do not pay again.";
  if (state === "unavailable") return "Checkout status is unavailable. Use Check payment status before starting another payment.";
  return "Payment confirmation is pending. Use Check payment status. Do not pay again.";
}
function vehicleIdentityLabel() {
  const details = (vehicle?.engine || vehicle?.engine_variant || vehicle?.trim || vehicle?.body_style || vehicle?.drivetrain) &&
    configurationLabel(vehicle);
  const displayModel = selectorLabel("model", { name: vehicle?.model });
  const model = [vehicle?.year, vehicle?.make, displayModel].filter(Boolean).join(" ");
  const name = model.replace(/\b(?:Gmc|Mdx|Awd|Fwd|Rwd|2wd|4wd|Bmw|Suv|Esv)\b/g, word => word.toUpperCase());
  return [name, details].filter(Boolean).join(" · ") || vehicle?.orderLabel || vehicle?.publicLabel || "";
}
function showReaderVehicle() {
  $("reader-vehicle").textContent = vehicleIdentityLabel();
  $("reader-engine").textContent = vehicle.region;
}
function purchaseConfigured() {
  return purchaseConfiguration(merchant, quote, {
    testCheckout: !$("test-banner").hidden || merchant?.checkout_mode === "simulation",
    origin: globalThis.location?.origin,
  });
}
async function reopenVehiclePicker(g) {
  // Direct links skip the public year list. Once the exact scope is gone,
  // clear its route and load the same choices as a fresh visit to Workshop.
  vehicle = null;
  quote = null;
  clearProtected();
  articleCategory = "";
  $("search").value = "";
  updateURL({ replace: true });
  renderPurchase();
  show("welcome");
  await loadOptions("year", g);
  if (g.current() && !$("year").disabled)
    status("This saved vehicle choice is unavailable in the selected region. Choose a year to start again.", { error: true });
}

async function loadPurchaseQuote(g, selected, needsPublicLabel = false, retry = true) {
  if (openDemo) return;
  const current = () => g.current() && sameScope(selected, scope()) &&
    (!needsPublicLabel || !session.state.authenticated);
  if (!needsPublicLabel && merchantRequest) await merchantRequest;
  if (!current()) return;
  if (!needsPublicLabel && merchant?.enabled !== true) {
    renderPurchase();
    return;
  }
  try {
    const q = await readPurchaseJSON(
      `/v1/workshop/quote?configuration_id=${selected.configuration_id}&region=${selected.region}`,
      { signal: g.signal, current, retry },
    );
    if (!current()) return;
    failedQuoteScope = null;
    if (needsPublicLabel) {
      const label = quoteConfigurationLabel(q, selected).trim();
      if (label) vehicle = { ...vehicle, publicLabel: label };
      if (merchantRequest) {
        renderPurchase();
        await merchantRequest;
        if (!current()) return;
      }
    }
    quote = merchant?.enabled === true && validQuote(q, selected) ? q : null;
    renderPurchase();
    if (access === "owned") {
      $("vehicle-caption").textContent = $("purchase-selection").textContent;
    }
  } catch (error) {
    if (!current()) return;
    failedQuoteScope = retryablePurchaseRead(error) ? selected : null;
    if (needsPublicLabel && error.code === "CONFIGURATION_NOT_FOUND")
      return reopenVehiclePicker(g);
    // The quote is optional for owned articles. Its absence keeps Buy disabled.
    renderPurchase();
  }
}
async function selectVehicle(g, articleID = "", {
  quoteMode = "eager", savedLink = false, reuseQuote = false, focusOnShow = false,
  focusArticle = "", indexAnchor = "", firstIndex = null, preferRetained = false, initialDemoIndex = null,
  initialRetainedReader = null,
} = {}) {
  if (!g.current()) return;
  // Keep the exact public price visible while paid access and purchase
  // availability are checked together for this same selection.
  const retainedQuote = reuseQuote && validQuote(quote, scope()) && purchaseConfigured() ? quote : null;
  clearProtected();
  failedQuoteScope = null;
  quote = retainedQuote;
  $("agreement").checked = false;
  renderPurchase();
  if (!validScope(scope())) return;
  if (sessionRequest) {
    status("Checking your account…", { busy: true });
    await sessionRequest;
    if (!g.current()) return;
  }
  const selected = scope();
  const authorizedLink = savedLink && !openDemo && session.state.authenticated &&
    session.state.mode === "firebase";
  const directArticle = authorizedLink && uuid(articleID);
  const savedQuery = !articleID && (authorizedLink || openDemo && savedLink)
    ? trimArticleSearch($("search").value) : "";
  const guest = !openDemo && !session.state.authenticated;
  // A navigation can load commerce from the prior release during rollout.
  const needsPublicLabel = guest && savedLink && typeof quoteConfigurationLabel === "function" && !vehicleIdentityLabel();
  const loadQuote = () => loadPurchaseQuote(g, selected, needsPublicLabel);
  const quoteRequest = !retainedQuote && quoteMode === "eager" && !directArticle && !savedQuery ? loadQuote() : null;
  if (guest) {
    show("welcome");
    status("Sign in to check access to your selected vehicle.", { announceOnly: true });
    if (!retainedQuote && quoteMode !== "skip") await (quoteRequest ?? loadQuote());
    return;
  }
  let openingSavedIndex = false;
  try {
    if (openDemo && savedLink && uuid(articleID)) {
      const detail = initialDemoIndex?.detail;
      if (detail) g.signal.addEventListener("abort", initialDemoIndex.abort, { once: true });
      if (await loadArticle(articleID, g, { savedLink: true, initialDemoDetail: detail })) return;
      if (detail) initialDemoIndex = { ...initialDemoIndex, detail: null };
    }
    if (directArticle && await loadArticle(articleID, g, { savedLink: true, preferRetained, initialRetainedReader })) return;
    if (savedQuery && await loadSavedSearch(g, savedQuery, focusArticle)) return;
    if (!g.current()) return;
    openingSavedIndex = savedLink;
    await loadArticles(g, articleID, {
      focusOnShow, focusArticle, indexAnchor, includePurchaseQuote: Boolean(retainedQuote), firstIndex, initialDemoIndex,
    });
  } catch (error) {
    // A missing article can fall back to a valid index. Only an absent
    // index itself means the saved vehicle needs to be selected again.
    if (g.current() && openingSavedIndex && error.status === 404 && error.code === "CATALOG_NOT_FOUND" && !indexLoaded)
      return reopenVehiclePicker(g);
    // When a purchase is required, present the price or its unavailable state
    // with the access result so the UI does not announce a false checkout failure.
    if (g.current() && error.code === "ENTITLEMENT_REQUIRED" && quoteMode !== "skip") {
      if (retainedQuote && error.purchaseQuote !== undefined) {
        quote = validQuote(error.purchaseQuote, selected) ? error.purchaseQuote : null;
      } else {
        if (retainedQuote) quote = null;
        await (quoteRequest ?? loadQuote());
      }
    }
    throw error;
  }
}

function hasSettledPartialSearch(result) {
  const progress = result.progress;
  return result.complete !== true && result.hydrating !== true && result.discovering !== true &&
    progress?.status === "failed" && progress.retryable === false &&
    Number.isSafeInteger(progress.processed) && progress.processed > 0;
}

async function loadSavedSearch(g, query, focusArticle = "") {
  $("completion-status").textContent = "";
  stage("articles");
  status("Searching your articles…", { busy: true });
  const result = await requestJSON(articleRequestPath(undefined, "", articleSearchParams(query)), { signal: g.signal })
    .catch((error) => {
      if ([401, 403, 410].includes(error.status)) throw error;
      // Let the ordinary index remain usable if standalone search is unavailable.
      return null;
    });
  if (!g.current()) return true;
  if (result?.configuration?.id !== vehicle.id || result.configuration.region !== vehicle.region ||
      !Array.isArray(result.items)) return false;
  vehicle = result.configuration;
  searchQuery = query;
  searchItems = result.items;
  articleCategories = result.categories ?? [];
  searchComplete = result.complete === true;
  indexComplete = searchComplete;
  indexCatalogEmpty = searchComplete && result.items.length === 0 && result.progress?.catalog_empty === true;
  indexFailed = hasSettledPartialSearch(result);
  indexHydrating = !searchComplete && !indexFailed;
  // A filtered miss cannot tell an empty public preview from an unrelated query.
  if (openDemo && (searchComplete || indexFailed) && !indexCatalogEmpty &&
      !searchItems.some((item) => item.availability === "available")) {
    await loadArticles(g, "", { focusArticle });
    return true;
  }
  access = "owned";
  renderPurchase();
  show("catalog");
  renderArticles();
  if (focusArticle) focusArticleIndex(focusArticle);
  if (searchComplete || indexFailed) showArticleIndexStatus();
  else await loadArticles(g);
  return true;
}

function indexResponsePage(result, requested, configuration, offset, anchor) {
  if (!Object.hasOwn(result, "page")) return null;
  const page = result.page;
  if (!requested || !page || (!result.progress && (result.complete || result.hydrating || result.discovering)) ||
      result.configuration?.id !== configuration.id ||
      result.configuration.region !== configuration.region ||
      !Number.isSafeInteger(page.total) || page.total <= articlePageSize ||
      !Number.isSafeInteger(page.offset) || page.offset < 0 || page.offset >= page.total ||
      page.offset % articlePageSize !== 0 ||
      typeof page.revision !== "string" || !/^[0-9a-f]{64}$/.test(page.revision) ||
      result.items.length !== Math.min(articlePageSize, page.total - page.offset) ||
      (anchor ? page.offset > 0 && !result.items.some((item) => item.id === anchor)
        : page.offset !== Math.min(offset ?? 0, Math.floor((page.total - 1) / articlePageSize) * articlePageSize))) {
    throw new Error("The catalog returned an unreadable page. Try again.");
  }
  return page;
}

function bundledIndexForVehicle(index, configuration, { offset = null, indexAnchor = "" } = {}) {
  if (index?.version !== "v1" || index.configuration?.id !== configuration.id ||
      index.configuration.region !== configuration.region || !Array.isArray(index.items)) return null;
  if (!index.items.length && !index.category) return null;
  try {
    const page = indexResponsePage(index, true, configuration, offset, indexAnchor);
    if (index.category) {
      if (!Array.isArray(index.categories)) return null;
      const selected = index.categories.find(({ id }) => id === index.category);
      if ((selected?.count ?? 0) !== (page?.total ?? index.items.length) ||
          index.items.some(item => item.category !== index.category)) return null;
    }
    return { value: index };
  } catch {
    // An unusable first page falls back to the ordinary authorized index read.
    return null;
  }
}

async function loadArticles(g, articleID = "", {
  focusOnShow = false, focusArticle = "", indexAnchor = "", offset = null,
  includePurchaseQuote = false, firstIndex = null, initialDemoIndex = null,
} = {}) {
  if (!g.current()) return;
  const selected = { id: vehicle.id, region: vehicle.region };
  const demoDetail = openDemo ? initialDemoIndex?.detail : null;
  if (demoDetail) g.signal.addEventListener("abort", initialDemoIndex.abort, { once: true });
  // A protected search reads all matches separately. Its background index only needs one page.
  const initialQuery = trimArticleSearch($("search").value);
  let offerPaging = !openDemo && !articleID && (!focusArticle || indexAnchor);
  // A saved-link fallback needs the requested descriptor even when its body is unavailable.
  const compactDemo = openDemo && !articleID;
  // Demo and search responses already contain all matches. A paid page
  // needs the category applied to the whole index before taking its slice.
  const requestedCategory = !openDemo && !articleID && !initialQuery ? articleCategory : "";
  // An older session endpoint may return an unfiltered page for a category request.
  if ((firstIndex?.value?.category ?? "") !== requestedCategory) firstIndex = null;
  let waitingMessage = "";
  const pageQuery = indexAnchor ? { anchor: indexAnchor } : offset !== null ? { offset } : undefined;
  const previousFocus = focusArticle ? document.activeElement : null;
  $("completion-status").textContent = "";
  stage("articles");
  const visibleRows = !$("catalog").hidden && (articles.length > 0 || searchItems?.length > 0);
  let retryIndexConnection = compactDemo && !visibleRows && !firstIndex;
  const waitingForOwnedRows = !visibleRows && !articleID && !openDemo && session.state.mode === "firebase";
  let indexCanWait = false;
  const loading = openDemo ? "Checking for public previews…"
    : visibleRows ? "Updating your article index…" : "Opening your article index…";
  status(loading, {
    busy: !visibleRows,
    cancelable: true,
  });
  const requestIndex = (timeout, waitForRows = false) => {
    const filters = offerPaging ? { ...pageQuery } : {};
    if (requestedCategory) filters.category = requestedCategory;
    const path = articleRequestPath(undefined, "", filters);
    const options = { signal: g.signal, timeout };
    const prefer = [
      includePurchaseQuote && "workshop-purchase-quote",
      offerPaging && articleIndexPagePreferences,
      compactDemo && "workshop-demo-readable-index",
      waitForRows && "workshop-index-wait-for-first-rows",
    ].filter(Boolean).join(", ");
    const startup = initialDemoIndex;
    initialDemoIndex = null;
    let fetcher;
    if (startup?.path === path && prefer === "workshop-demo-readable-index") {
      fetcher = async (_path, { signal }) => {
        signal.throwIfAborted();
        signal.addEventListener("abort", startup.abort, { once: true });
        const response = await startup.response;
        if (!response) throw new TypeError("The initial article index request did not return a response.");
        return response;
      };
    } else if (retryIndexConnection) {
      fetcher = async (url, init) => {
        try {
          return await fetch(url, init);
        } catch (error) {
          init.signal.throwIfAborted();
          if (!(error instanceof TypeError)) throw error;
          return fetch(url, init);
        }
      };
    }
    retryIndexConnection = false;
    return requestJSON(path, {
      ...options,
      fetcher,
      headers: prefer ? { Prefer: prefer } : undefined,
      onResponseStatus: waitingForOwnedRows && offerPaging && !pageQuery
        ? (status, headers) => { indexCanWait = status === 200 && headers?.get("Workshop-Index-Wait") === "1"; }
        : undefined,
    });
  };
  const probeIndex = async (timeout, waitForRows = false) => {
    try {
      return await requestIndex(timeout, waitForRows);
    } catch (error) {
      g.signal.throwIfAborted();
      if (error.status === 0 || error.status === 408 || error.status >= 500) return null;
      throw error;
    }
  };
  const waitForIndexRows = timeout => probeIndex(Math.min(4000, timeout), true);
  const indexRead = await readCollection(
    (remaining = 10000) => {
      if (firstIndex) {
        const result = firstIndex;
        firstIndex = null;
        if (Object.hasOwn(result, "error")) throw result.error;
        return result.value;
      }
      return requestIndex(Math.min(10000, remaining));
    },
    {
      signal: g.signal,
      desired: articleID,
      backoffWithChoices: Boolean(offerPaging) && !initialQuery,
      nextEmptyRead: () => indexCanWait ? waitForIndexRows : undefined,
      // Give the first owned page one more chance to appear during the initial poll interval.
      emptyProbeDelays: offerPaging ? [350, 900] : undefined,
      emptyProbe: waitingForOwnedRows ? probeIndex : undefined,
      onUpdate(result) {
        if (!g.current()) return;
        const confirmingPreview = compactDemo && !indexLoaded && (searchComplete || indexFailed);
        const partialPreview = compactDemo && hasSettledPartialSearch(result) &&
          Number.isSafeInteger(result.indexed_count) && result.indexed_count > 0;
        if ((pageQuery || requestedCategory || confirmingPreview || partialPreview) &&
            (result.configuration?.id !== selected.id || result.configuration.region !== selected.region))
          throw new Error("The catalog returned the wrong vehicle. Try again.");
        const page = indexResponsePage(result, offerPaging, selected, offset, indexAnchor);
        // A legacy server can deliver a large full index while another source
        // loads. Keep local pagination stable when that same read settles.
        if (!page && result.items.length > articlePageSize) offerPaging = false;
        const wasPaged = indexPage !== null;
        if (result.configuration?.id === vehicle.id &&
            result.configuration.region === vehicle.region)
          vehicle = result.configuration;
        const indexChanged = page?.revision !== indexPage?.revision || page?.offset !== indexPage?.offset ||
          result.items.length !== articles.length ||
          result.items.some((item, index) => !sameArticleDescriptor(item, articles[index]));
        const completenessChanged = indexComplete !== (result.complete === true);
        if (wasPaged && !page && requestedCategory === indexCategory)
          articlePage = (offset ?? indexPage.offset) / articlePageSize;
        indexCategory = requestedCategory;
        articleCategories = result.categories ?? [];
        indexPage = page;
        articles = result.items;
        demoIndexedCount = openDemo && Number.isSafeInteger(result.indexed_count) &&
          result.indexed_count >= articles.length ? result.indexed_count : null;
        indexLoaded = true;
        indexComplete = result.complete === true;
        // One completed source can supply an index even when another fails.
        indexCatalogEmpty = openDemo
          ? (indexComplete || partialPreview) && !articles.some((item) => item.availability === "available")
          : indexComplete && !articleCategories.length && !articles.length;
        indexHydrating = !indexComplete && result.hydrating === true;
        indexFailed =
          result.progress?.status === "failed" &&
          result.progress?.retryable !== true;
        access = "owned";
        renderPurchase();
        show("catalog");
        if (pendingIndexPage === g) pendingIndexPage = null;
        const query = trimArticleSearch($("search").value);
        if (waitingForOwnedRows && !articles.length && indexHydrating && !requestedCategory &&
            document.body.dataset.busy === "true" && result.progress?.phase === "indexing") {
          const progress = result.progress;
          let message = "Finding articles for this vehicle…";
          if (progress.status === "pending") message = "Waiting for your vehicle’s article list…";
          else if (progress.status === "failed" && progress.retryable) message = "Trying again to load your articles…";
          else if (progress.processed > 0 && progress.processed < progress.total)
            message = "Checking for more articles for this vehicle…";
          if (message !== waitingMessage) {
            waitingMessage = message;
            status(message, { busy: true, cancelable: true });
          }
        }
        if (query && (searchQuery !== query ||
          (!searchPending && searchItems === null && !searchError) ||
          // The first compact snapshot confirms availability without repeating a settled search.
          (indexChanged && !confirmingPreview) ||
          completenessChanged)) {
          if (searchQuery === query && (wasPaged || page || indexCategory)) {
            // Recheck the full query without dropping authorized hits beyond this page.
            searchNavigation.clear();
            searchPending = false;
            const retained = page && searchItems && searchHitsOnCurrentIndex(searchItems);
            searchItems = retained?.length ? retained : null;
          } else if (indexChanged && searchQuery === query && searchItems)
            searchItems = searchHitsOnCurrentIndex(searchItems);
          const origin = focusArticle;
          focusArticle = "";
          // Restore focus again when the protected search refreshes the rows.
          scheduleArticleSearch({ fromIndex: true, restoreFocus: origin ? () => {
            const active = document.activeElement;
            if (g.current() && (active === previousFocus || active === document.body))
              focusArticleIndex(origin);
          } : undefined });
        }
        else renderArticles();
        if (focusOnShow || focusArticle) {
          focusArticleIndex(focusArticle);
          focusArticle = "";
          focusOnShow = false;
        }
      },
    },
  );
  if (!g.current()) return;
  const requestedArticle = articles.find((item) => item.id === articleID);
  if (openDemo && requestedArticle && requestedArticle.availability !== 'available') {
    status('This article is currently unavailable. Choose another article.', { error: true });
  } else if (articleID && requestedArticle) {
    await loadArticle(articleID, g, { initialDemoDetail: demoDetail, indexedArticle: requestedArticle });
  } else if (articleID && indexComplete) {
    throw new Error("This article is unavailable for the selected vehicle.");
  } else {
    indexHydrating = false;
    showArticleIndexStatus(articleID, indexRead?.refreshFailed || (!indexRead?.progress && articles.length > 0));
  }
}

function showArticleIndexStatus(articleID = "", refreshFailed = false) {
  if (indexComplete || (openDemo && indexCatalogEmpty)) {
    const ready = indexCatalogEmpty ? emptyCatalogMessage() :
      !indexLoaded && searchItems ? "Article search ready." : "Article index ready.";
    status(ready, { complete: indexComplete, announceOnly: true });
  } else if (indexFailed) {
    let message = "Your article index could not be prepared.";
    if ((searchItems ?? articles).length)
      message = (searchItems ?? articles).some(item => item.content_status === "list_only" && item.availability !== "available")
        ? "You can browse the titles below. Some articles could not be loaded."
        : "You can open the articles below. Some articles could not be loaded.";
    else if (articles.length || (!indexLoaded && searchItems))
      message = "Some articles could not be loaded.";
    status(message, { complete: false, announceOnly: openDemo && articles.length > 0 });
  } else {
    status(refreshFailed
      ? "You can open the articles below. The index update couldn’t load."
      : "Your article index is still being prepared. Check again.", {
      complete: false,
      retry: () => operation((next) => loadArticles(next, articleID, { offset: indexPage?.offset ?? null })),
    });
  }
}

const articleDescriptorFields = [
  "id", "title", "kind", "component", "category", "service_schedule", "availability", "content_status",
  "source_revision_id", "canonical_revision_id", "view_revision", "review_status", "source_body_preview",
];

function sameArticleDescriptor(item, current) {
  return current && articleDescriptorFields.every((field) => item[field] === current[field]);
}

function searchHitsOnCurrentIndex(items) {
  const descriptors = new Map(articles.map((item) => [item.id, item]));
  return items.filter((item) => (indexPage && !descriptors.has(item.id)) ||
    sameArticleDescriptor(item, descriptors.get(item.id)));
}

let composingSearch = false;
function scheduleArticleSearch({ fromIndex = false, immediate = false, restoreFocus } = {}) {
  if (composingSearch) return;
  const query = trimArticleSearch($("search").value);
  const refresh = fromIndex && query === searchQuery;
  if (refresh && searchPending && !indexCatalogEmpty) {
    searchRefreshPending = true;
    renderArticles();
    return;
  }
  searchNavigation.clear();
  clearTimeout(searchTimer);
  searchTimer = null;
  searchQuery = query;
  searchRefreshPending = false;
  if (!refresh) {
    articlePage = 0;
    searchItems = null;
    searchComplete = false;
  }
  searchPending = Boolean(query && vehicle?.id && access === "owned" && !indexCatalogEmpty);
  searchError = false;
  renderArticles({ keepFocus: refresh });
  if (!searchPending) return;
  const generation = searchNavigation.next();
  const vehicleID = vehicle.id;
  const region = vehicle.region;
  const current = () => generation.current() && vehicle?.id === vehicleID &&
    vehicle?.region === region && trimArticleSearch($("search").value) === query;
  const startSearch = () => {
    searchTimer = null;
    searchRefreshPending = false;
    void requestJSON(articleRequestPath(undefined, "", articleSearchParams(query)), {
      signal: generation.signal,
    }).then((result) => {
      if (!current()) return;
      if (result.configuration && (result.configuration.id !== vehicleID || result.configuration.region !== region))
        throw new Error("The search results do not match the selected vehicle.");
      const items = Array.isArray(result.items) ? result.items : [];
      // A newer index may retire or replace results from the older search.
      searchItems = searchRefreshPending ? searchHitsOnCurrentIndex(items) : items;
      searchComplete = result.complete === true;
      if (!indexLoaded) {
        articleCategories = result.categories ?? [];
        const exact = result.configuration?.id === vehicleID && result.configuration.region === region;
        indexComplete = searchComplete;
        indexFailed = exact && hasSettledPartialSearch(result);
        indexHydrating = !searchComplete && result.hydrating === true;
        indexCatalogEmpty = searchComplete && items.length === 0 && result.progress?.catalog_empty === true &&
          exact;
        renderPurchase();
      }
      searchPending = false;
      if (searchRefreshPending) scheduleArticleSearch({ fromIndex: true, restoreFocus });
      else {
        renderArticles();
        if (!indexLoaded && (indexComplete || indexFailed)) showArticleIndexStatus();
        restoreFocus?.();
      }
    }).catch((error) => {
      if (!current()) return;
      if ([401, 403, 410].includes(error.status)) {
        // Reuse the paid purchase boundary: a changed grant must not expose
        // cached rows or turn an already-paid order into another Buy action.
        void operation(async () => { throw error; });
        return;
      }
      searchPending = false;
      searchRefreshPending = false;
      searchItems = null;
      searchError = true;
      renderArticles();
      restoreFocus?.();
    });
  };
  if (fromIndex || immediate) startSearch();
  else searchTimer = setTimeout(startSearch, 150);
}

function hasRetainedArticleRevision(article) {
  return article.availability === "available" &&
    (article.content_origin === "canonical" && uuid(article.canonical_revision_id) ||
      article.content_origin === "source" && uuid(article.source_revision_id));
}

function hasSupplierPreview(article) {
  return article.availability === "available" && article.content_origin === "source" &&
    article.source_body_preview === true && article.source_revision_id == null && article.canonical_revision_id == null;
}

function rememberRetainedReader(response) {
  const { article, configuration } = response.data;
  if (openDemo || session.state.mode !== "firebase" || !session.state.authenticated ||
      response.status !== 200 || !uuid(article.id) || article.source_body_preview ||
      !readableArticle(article) || !hasRetainedArticleRevision(article)) return;
  const params = new URLSearchParams(location.search);
  if (params.get("article") === article.id && params.get("configuration") === configuration?.id &&
      params.get("region") === configuration?.region && history.state?.workshopArticleReadable !== true) {
    // Remember readiness only. Every history entry still reloads the authorized body.
    history.replaceState({ ...history.state, workshopArticleReadable: true }, "");
  }
}

function articleIsTitleOnly(item) {
  return item.availability === "unavailable" && item.content_status === "list_only" &&
    !item.source_revision_id && !item.canonical_revision_id;
}

function articleLinkInView(link) {
  const bounds = link.getBoundingClientRect();
  const viewport = window.visualViewport;
  const top = viewport?.offsetTop ?? 0;
  return bounds.bottom > top && bounds.top < top + (viewport?.height ?? window.innerHeight);
}

function renderArticleLinks(items, allTitlesOnly = false) {
  const container = $("articles");
  const existingList = container.firstElementChild;
  const list = existingList || element("ul", undefined, "article-list");
  if (!existingList) list.setAttribute("role", "list");
  const active = document.activeElement;
  const focused = list.contains(active) ? active : null;
  const wasVisible = focused && articleLinkInView(focused);
  const previous = new Map(Array.from(list.children, (row) => [row.dataset.articleId, row]));
  const url = new URL(location.href);
  const rows = items.map((item) => {
    let row = previous.get(item.id);
    if (!row) {
      row = element("li");
      row.dataset.articleId = item.id;
      const link = element("a");
      const metadata = element("span", undefined, "article-metadata");
      metadata.append(element("span", undefined, "article-type"), element("span", "Ready to read", "article-ready"));
      link.append(element("span"), metadata);
      link.addEventListener("click", (event) => {
        if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        openArticle(item.id, link, { preferRetained: link.dataset.retained === "true" });
      });
      row.append(link);
    }
    previous.delete(item.id);
    const link = row.firstElementChild;
    const [type, ready] = link.children[1].children;
    link.dataset.retained = String(hasRetainedArticleRevision(item));
    const kind = typeof item.kind === "string"
      ? item.kind.trim().replace(/[_-]+/g, " ").replace(/\s+/g, " ")
      : "";
    const title = displayArticleTitle(item.title, item.component) || "Untitled article";
    const category = articleCategories.find(({ id }) => id === item.category);
    const label = item.service_schedule || category?.label || (kind ? kind[0].toUpperCase() + kind.slice(1) : "Article");
    if (link.children[0].textContent !== title) link.children[0].textContent = title;
    if (type.textContent !== label) type.textContent = label;
    const available = item.availability === "available";
    let readyLabel = "";
    if (available) readyLabel = item.source_body_preview ? "Preview available" : "Ready to read";
    else if (item.content_status === "list_only" && item.availability === "pending") readyLabel = "Preparing";
    else if (!allTitlesOnly && articleIsTitleOnly(item)) readyLabel = "Check availability";
    ready.hidden = openDemo || !readyLabel;
    ready.className = available ? "article-ready" : "article-pending";
    if (ready.textContent !== readyLabel) ready.textContent = readyLabel;
    url.searchParams.set("article", item.id);
    const href = url.pathname + url.search;
    if (link.getAttribute("href") !== href) link.href = href;
    return row;
  });
  for (const row of previous.values()) row.remove();
  let next = list.firstElementChild;
  for (const row of rows) {
    if (row === next) next = next.nextElementSibling;
    else list.insertBefore(row, next);
  }
  if (!existingList) container.append(list);
  // Moving a focused link can blur it. A removed result returns focus to the
  // index heading instead of activating an unrelated row at the same position.
  if (focused && focused !== document.activeElement) {
    const target = list.contains(focused) ? focused : $("catalog-title");
    target.focus({ preventScroll: true });
  }
  // A late search can insert a full page of results above the focused row.
  // Follow it only if the reader hadn't already scrolled away.
  if (wasVisible && list.contains(focused) && !articleLinkInView(focused))
    focused.scrollIntoView({ behavior: "instant", block: "center" });
}

function renderArticles({ keepFocus = true, focusLink = document.activeElement } = {}) {
  $("vehicle-caption").textContent = $("purchase-selection").textContent;
  const search = $("search");
  const query = trimArticleSearch(search.value);
  const focusedSearch = document.activeElement === search;
  $("article-search").hidden = indexCatalogEmpty;
  if (indexCatalogEmpty && focusedSearch) focusArticleIndex();
  const searching = Boolean(query && searchQuery === query);
  const localSearch = searching && searchItems === null;
  renderArticleCategories(searching && searchItems !== null);
  const changingCategory = !query && needsCategoryIndex();
  const page = query || changingCategory ? null : indexPage;
  const items = indexCatalogEmpty || changingCategory ? [] : articleIndexItems(query);
  // Either the page or the protected search can deliver the first titles.
  if (!openDemo && indexLoaded && indexHydrating && (articles.length || items.length) &&
      !$("catalog").hidden && document.body.dataset.busy === "true") {
    status(query ? "Checking for more articles…" : "You can browse the list while more articles load.",
      { cancelable: true });
  }
  if (items.length && !localSearch && access === "owned" && paidOrder?.id === currentOrder &&
      vehicle?.id === paidOrder.configuration_id && vehicle?.region === paidOrder.region) {
    clearPaidOrderAction(currentOrder);
  }
  const total = page?.total ?? items.length;
  const lastPage = Math.max(0, Math.ceil(total / articlePageSize) - 1);
  const focusedID = keepFocus && !page ? focusLink?.parentElement?.dataset.articleId : "";
  if (focusedID) {
    const focusedIndex = items.findIndex((item) => item.id === focusedID);
    if (focusedIndex >= 0) articlePage = Math.floor(focusedIndex / articlePageSize);
  }
  articlePage = Math.min(articlePage, lastPage);
  const start = page?.offset ?? articlePage * articlePageSize;
  const end = Math.min(start + articlePageSize, total);
  const visible = page ? items : items.slice(start, end);
  const allTitlesOnly = !openDemo && !searchPending && !searchError &&
    visible.length > 0 && visible.every(articleIsTitleOnly);
  renderArticleLinks(visible, allTitlesOnly);
  const pages = $("article-pages");
  const previous = $("article-prev");
  const next = $("article-next");
  const active = document.activeElement;
  pages.hidden = lastPage === 0;
  previous.disabled = start === 0;
  next.disabled = end === total;
  if ((active === previous || active === next) && (pages.hidden || active.disabled))
    focusArticleIndex();
  const range = lastPage > 0 ? `${start + 1}–${end} of ${total}` : "";
  if ($("article-page-range").textContent !== range) $("article-page-range").textContent = range;
  const articleNoun = total === 1 ? "article" : "articles";
  const articleCount = `${total} ${articleNoun}`;
  const resultsComplete = indexComplete && (indexCatalogEmpty || !searching || searchComplete);
  const indexedCount = demoIndexedCount ?? articles.length;
  const indexUnavailable = indexFailed && !articles.length && !articleCategories.length && (indexLoaded || !searchItems);
  const noPartialMatches = searching && indexFailed && !indexUnavailable && !items.length;
  const partialCount = total ? `${articleCount} so far.` : searching ? "Article index is still being prepared." : "";
  let countText = searching && searchPending
    ? "Searching articles…"
    : searching && searchError
      ? "Article search is unavailable. Try again."
      : indexUnavailable
        ? "Article index could not be prepared."
        : !resultsComplete
          ? partialCount
          : openDemo ? `${total} available ${articleNoun}` : articleCount;
  const localSearchSource = indexPage ? "loaded page" : "loaded index";
  if (items.length && searching && searchPending)
    countText = localSearch ? `${articleCount} from the ${localSearchSource}. Searching…`
      : `${articleCount} so far. Updating results…`;
  else if (items.length && searching && searchError)
    countText = `${articleCount} from the ${localSearchSource}. Search could not refresh.`;
  else if (items.length && (indexFailed || (!resultsComplete && !indexHydrating)))
    countText = !openDemo && visible.some(item => item.content_status === "list_only" && item.availability !== "available")
      ? `${articleCount} listed so far.`
      : `${articleCount} available so far.`;
  else if (noPartialMatches && !searchPending && !searchError)
    countText = openDemo ? "" : "0 articles available so far.";
  if (allTitlesOnly)
    countText += (countText.endsWith(".") ? " " : ". ") + "Select a title to check availability. New articles may take time to prepare.";
  if (changingCategory) countText = "Loading articles…";
  if (openDemo && indexCatalogEmpty) {
    const noun = indexedCount === 1 ? "article" : "articles";
    countText = indexedCount ? `${indexedCount.toLocaleString("en-US")} ${noun} indexed for this vehicle.` : "";
  }
  // The activity bar already announces the first load and offers Cancel.
  const waitingForFirstRows = indexHydrating && !indexFailed && !items.length &&
    (query ? !openDemo && !searchError : !articleCategory);
  if (waitingForFirstRows && !articles.length) countText = "";
  else if (waitingForFirstRows && searching && !searchPending) countText = "No matches yet.";
  // Avoid mutating the polite live region with the same pending text on every keystroke.
  if ($("catalog-count").textContent !== countText) $("catalog-count").textContent = countText;
  $("no-results").textContent = indexCatalogEmpty
    ? emptyCatalogMessage()
    : searching && searchError
      ? "Article search is unavailable. Try again."
      : searching && searchPending
        ? "Searching articles…"
        : openDemo && indexedCount > 0 && !articles.some((item) => item.availability === "available")
          ? "No articles are readable yet for this vehicle. Choose another vehicle or check back later."
          : indexUnavailable
            ? "This article index could not be prepared. Check the status above."
            : noPartialMatches
              ? "No available articles match this search."
              : !resultsComplete
                ? "This article index is still being prepared. Check again shortly."
                : query && (articles.length > 0 || !indexLoaded)
                  ? "No articles match this search. Try a component name or a shorter phrase."
                  : "No articles are currently available for this vehicle.";
  if (openDemo && indexCatalogEmpty)
    $("no-results").append(element("br"), workshopVehicleLink());
  else if (articleCategory && !items.length && !searchPending && !searchError && (resultsComplete || indexFailed) && articleCategories.length)
    $("no-results").textContent = query
      ? "No matches in this category. Try All articles or change your search."
      : "No articles in this category. Try All articles.";
  $("no-results").hidden = items.length > 0 || changingCategory || waitingForFirstRows;
  $("article-list-heading").hidden = items.length === 0;
}

function emptyCatalogMessage() {
  return openDemo ? "No public previews are available for this vehicle."
    : "No articles are currently available for this vehicle.";
}

function workshopVehicleLink() {
  const route = new URL(location.href).searchParams;
  const selection = new URLSearchParams();
  if (route.get("configuration") === vehicle.id && route.get("year") && route.get("make") && route.get("model")) {
    for (const key of ["year", "make", "model"]) selection.set(key, route.get(key));
  }
  selection.set("configuration", vehicle.id);
  selection.set("region", vehicle.region);
  const link = element("a", "Open this vehicle in Workshop");
  link.href = `/workshop?${selection}`;
  return link;
}

function articleIndexLink(id) {
  if (!id) return null;
  return Array.from($("articles").firstElementChild?.children || [])
    .find((item) => item.dataset.articleId === id)?.firstElementChild;
}
function focusArticleIndex(id) {
  const query = trimArticleSearch($("search").value);
  if (id && (!indexPage || query)) {
    const index = articleIndexItems(query).findIndex((item) => item.id === id);
    const page = Math.floor(index / articlePageSize);
    if (page >= 0 && page !== articlePage) {
      articlePage = page;
      renderArticles({ keepFocus: false });
    }
  }
  const link = articleIndexLink(id);
  const target = link || $("catalog-title");
  target.focus({ preventScroll: Boolean(link) });
  link?.scrollIntoView({ behavior: "instant", block: "center" });
}
const articlePageSize = 100;
const articleIndexPagePreferences = "workshop-index-pages, workshop-index-live-pages";
function renderArticleCategories(showMatches) {
  const nav = $("article-categories");
  nav.hidden = indexCatalogEmpty || (!articleCategories.length && !articleCategory);
  if (nav.hidden) return;
  const counts = new Map();
  if (showMatches) {
    for (const item of searchItems) {
      if (openDemo && item.availability !== "available") continue;
      counts.set(item.category, (counts.get(item.category) ?? 0) + 1);
    }
  }
  const options = articleCategories.map(({ id, label, count }) => ({
    id, label, count: showMatches ? counts.get(id) ?? 0 : count,
  }));
  if (articleCategory && !options.some(({ id }) => id === articleCategory))
    options.push({ id: articleCategory, label: "Selected category", count: 0 });
  const total = options.reduce((sum, category) => sum + category.count, 0);
  options.unshift({ id: "", label: "All articles", count: total });

  const buttons = $("category-list");
  const select = $("article-category");
  // Keep the active button in place while search counts change.
  if (buttons.children.length !== options.length ||
      options.some(({ id, label }, i) => buttons.children[i].value !== id || buttons.children[i].dataset.label !== label)) {
    const focused = buttons.contains(document.activeElement) ? document.activeElement.value : null;
    buttons.replaceChildren();
    select.replaceChildren();
    for (const { id, label } of options) {
      const button = element("button", label);
      button.type = "button";
      button.value = id;
      button.dataset.label = label;
      button.setAttribute("aria-controls", "articles");
      button.append(element("span"));
      button.addEventListener("click", () => chooseArticleCategory(id));
      buttons.append(button);
      const option = element("option");
      option.value = id;
      select.append(option);
    }
    if (focused !== null) {
      const index = options.findIndex(({ id }) => id === focused);
      buttons.children[Math.max(0, index)].focus({ preventScroll: true });
    }
  }
  options.forEach(({ id, label, count }, i) => {
    const button = buttons.children[i];
    button.setAttribute("aria-pressed", String(id === articleCategory));
    button.firstElementChild.textContent = String(count);
    select.children[i].textContent = `${label} (${count})`;
  });
  select.value = articleCategory;
}

function needsCategoryIndex() {
  return Boolean((indexPage || indexCategory) && indexCategory !== articleCategory);
}

function chooseArticleCategory(id) {
  if (articleCategory === id && (!needsCategoryIndex() || pendingIndexPage?.current())) return;
  articleCategory = id;
  articlePage = 0;
  revealArticleResults();
  updateURL({ replace: true });
  renderArticles({ keepFocus: false });
  if (trimArticleSearch($("search").value) || openDemo) return;
  if (needsCategoryIndex() || pendingIndexPage?.current() || indexHydrating)
    return loadIndexPage();
}

function loadIndexPage(offset = null, retry = () => restoreRoute()) {
  return operation(async (g) => {
    pendingIndexPage = g;
    try {
      await loadArticles(g, "", { offset });
    } catch (error) {
      if (g.current() && error.status === 404) {
        clearProtected();
        show("welcome");
        renderPurchase();
      }
      throw error;
    } finally {
      if (pendingIndexPage === g) {
        pendingIndexPage = null;
        if (needsCategoryIndex() && !trimArticleSearch($("search").value))
          $("catalog-count").textContent = "Couldn’t load this category. Try again.";
      }
    }
  }, retry);
}

function articleIndexItems(query) {
  const items = articleMatches(query);
  return articleCategory ? items.filter((item) => item.category === articleCategory) : items;
}

function articleMatches(query) {
  const visible = openDemo ? articles.filter((item) => item.availability === "available") : articles;
  if (!query) return visible;
  if (query === searchQuery && searchItems !== null) {
    const ready = searchItems.filter((item) => item.availability === "available");
    const ordered = prioritizeReadableTitle(ready, query);
    return openDemo ? ordered : [...ordered, ...searchItems.filter((item) => item.availability !== "available")];
  }
  return prioritizeReadableTitle(filterArticles(visible, query), query);
}
function revealArticleResults() {
  const catalog = $("catalog");
  if (catalog.getBoundingClientRect?.().top < 0)
    catalog.scrollIntoView({ block: "start", behavior: "instant" });
}

function moveArticlePage(direction) {
  revealArticleResults();
  if (indexPage && !trimArticleSearch($("search").value)) {
    const offset = indexPage.offset + direction * articlePageSize;
    const selected = scope();
    const load = () => {
      if (access !== "owned" || $("catalog").hidden || !sameScope(selected, scope()) ||
          trimArticleSearch($("search").value) || pendingIndexPage?.current() ||
          !indexPage || offset < 0 || offset >= indexPage.total) return;
      return loadIndexPage(offset, () => indexPage ? load() : restoreRoute());
    };
    return load();
  }
  articlePage = Math.max(0, articlePage + direction);
  renderArticles({ keepFocus: false });
}
const assetID = (image) =>
  image?.id || image?.image_id || image?.asset_id || "";
const imageReferenceID = (reference) =>
  reference?.asset_id || reference?.image_id || reference?.id || "";
const missingSourceImage = (reference) =>
  reference?.status === "unavailable" &&
  reference.unavailable_reason === "SOURCE_NOT_FOUND";
const missingImagePlacement = (id, caption) => JSON.stringify([id, caption || ""]);
const pendingSourceImageText = "Preparing illustration…";
const unavailableImageText = "Illustration unavailable.";
function imageMap(article) {
  return [
    ...(article?.images || []),
    ...(article?.steps || []).flatMap((step) => step.images || []),
  ];
}
function appendFigureLabels(parent, layout, positioned) {
  for (const { left, top, font_size: fontSize, lines } of layout.labels) {
    const label = element("span", lines.join("\n"), "figure-label");
    if (positioned) {
      label.style.left = `${100 * left / layout.width}%`;
      label.style.top = `${100 * top / layout.height}%`;
      label.style.fontSize = `${100 * fontSize / layout.width}cqw`;
    }
    parent.append(label);
  }
}

function illustrationLabel(text) {
  // The illustration library may prefix descriptions with a model-year/platform code.
  if (typeof text !== "string" || /^image$/i.test(text)) return "";
  return text.replace(/^(?:\d{2}|\d{4}) GMT\d{3}\s+(?=\S)/, "");
}

function positionDrawing(drawing, layout) {
  if (!layout) return drawing;
  const placement = element("div", undefined, "positioned-figure");
  placement.style.setProperty("--figure-width", `${layout.width}px`);
  placement.style.setProperty("--figure-ratio", String(layout.width / layout.height));
  placement.style.aspectRatio = `${layout.width} / ${layout.height}`;
  placement.append(drawing);
  appendFigureLabels(placement, layout, true);
  return placement;
}

// Keep authored labels available even when the reader shortens supplier codes.
const figurePlacements = new WeakMap();
function addImage(parent, image, reference, g, figures = null, useAltCaption = false) {
  const { figure_layout: layout } = reference || {};
  const caption = reference?.caption || image?.caption;
  const alt = illustrationLabel(reference?.alt);
  const figure = element("figure");
  if (reference?.[workshopRole] === "diagram") figure.dataset.layout = "diagram";
  const url = localImageURL(image?.url, location.origin, { authMode: session.state.mode }),
    id = assetID(image);
  const available = Boolean(url && id);
  figurePlacements.set(figure, { reference, image, url: available ? url : null });
  const missing = missingSourceImage(reference);
  const preparing = reference?.unavailable_reason === "SOURCE_MEDIA_PENDING";
  const visibleCaption = available && useAltCaption ? caption || alt : caption;
  if (available) {
    figure.dataset.assetId = id;
    // A detached placement scan only needs the id for table deduplication.
    if (g === null) return parent.append(figure);
    const img = element("img");
    img.dataset.assetId = id;
    const imageAlt = reference?.alt === undefined ? visibleCaption : alt;
    img.alt = imageAlt || illustrationLabel(image.alt) || visibleCaption || "Article illustration";
    img.decoding = "async";
    img.referrerPolicy = "no-referrer";
    const viewport = element("div", undefined, "figure-viewport");
    img.setAttribute("aria-haspopup", "dialog");
    img.title = "Expand illustration";
    img.tabIndex = 0;
    viewport.addEventListener("click", () => inspectFigure(figure, img, g));
    img.addEventListener("keydown", event => {
      if (!["Enter", " "].includes(event.key)) return;
      event.preventDefault();
      if (!event.repeat) inspectFigure(figure, img, g);
    });
    const dimensions = image.raster_dimensions;
    if (!layout && dimensions && [dimensions.width, dimensions.height].every(
      value => Number.isInteger(value) && value >= 1 && value <= 10000
    )) {
      img.width = dimensions.width;
      img.height = dimensions.height;
      img.dataset.rasterPending = "";
      img.style.setProperty("--figure-ratio", String(dimensions.width / dimensions.height));
      const settleGeometry = () => {
        img.style.removeProperty("--figure-ratio");
        delete img.dataset.rasterPending;
        img.removeAttribute("width");
        img.removeAttribute("height");
      };
      img.addEventListener("load", settleGeometry, { once: true });
      img.addEventListener("figureunavailable", settleGeometry, { once: true });
    }
    const size = element("button", undefined, "text-button figure-size");
    size.type = "button";
    size.hidden = true;
    size.setAttribute("aria-pressed", "false");
    const setFullSize = (fullSize) => {
      size.setAttribute("aria-pressed", String(fullSize));
      if (fullSize) {
        viewport.dataset.fullSize = "";
        viewport.setAttribute("tabindex", "0");
        viewport.setAttribute("role", "region");
        viewport.setAttribute("aria-label", img.alt);
      } else {
        delete viewport.dataset.fullSize;
        viewport.removeAttribute("tabindex");
        viewport.removeAttribute("role");
        viewport.removeAttribute("aria-label");
        viewport.scrollLeft = viewport.scrollTop = 0;
      }
    };
    size.addEventListener("click", () => {
      if (g.current() && !size.hidden) setFullSize(!("fullSize" in viewport.dataset));
    });
    img.addEventListener("load", () => {
      if (!g.current() || !img.naturalWidth) return;
      size.textContent = "Full size";
      size.hidden = false;
    });
    img.addEventListener("error", (event) => {
      size.hidden = true;
      size.textContent = "";
      if ("fullSize" in viewport.dataset) setFullSize(false);
      if (g.current() && !useIssuedFigureURL(img) && (!event.isTrusted || !retryFailedFigure(g, img)))
        void renewMedia(g, img);
    });
    if (figures) figures.push({
      img, url, digest: /^[a-f0-9]{64}$/.test(image.content_sha256) ? image.content_sha256 : null,
    });
    else img.src = url;
    viewport.append(positionDrawing(img, layout));
    figure.append(size, viewport);
  } else {
    const missingID = missing ? imageReferenceID(reference) : "";
    if (missingID) figure.dataset.missingImagePlacement = missingImagePlacement(missingID, caption);
    const placeholder = element("p", preparing ? pendingSourceImageText : unavailableImageText, "image-missing");
    if (preparing) placeholder.dataset.pendingSourceImage = "";
    figure.append(placeholder);
    if (layout) appendFigureLabels(figure, layout, false);
  }
  if ((available || missing || preparing) && visibleCaption)
    figure.append(element("figcaption", visibleCaption));
  parent.append(figure);
}
const figureWatches = new WeakMap();
const issuedFigureURLs = new WeakMap();
const figureLoadTimeout = 8_000;
const printFigureIdleTimeout = 2_000;
const protectedFigureLifetime = 300_000;
function useIssuedFigureURL(img) {
  const url = issuedFigureURLs.get(img);
  if (!url) return false;
  issuedFigureURLs.delete(img);
  img.src = url;
  figureWatches.get(img)?.arm();
  return true;
}

function rasterRetryURL(url, transfer) {
  // Some browsers report the server timing marker instead of the media type.
  const vector = transfer?.contentType === "image/svg+xml" ||
    transfer?.serverTiming?.some(metric => metric.name === "workshop-figure-svg");
  if (!vector || (transfer.responseStatus != null && transfer.responseStatus !== 200)) return null;
  const authorized = localImageURL(url, location.origin);
  return authorized && authorized + "?format=raster";
}

function retryFailedFigure(g, img) {
  if (!img.isConnected || !img.src || img.dataset.rasterFallback) return false;
  const url = img.src;
  const timings = globalThis.performance?.getEntriesByName?.(url, "resource");
  if (!timings) return false;
  const transfer = timings.at(-1);
  // A fresh article URL would negotiate the same SVG. Request the authorized
  // raster once, even if the failed vector was already a renewed URL.
  const raster = rasterRetryURL(url, transfer);
  if (raster) {
    img.dataset.rasterFallback = "1";
    img.dataset.replacement = "1";
    img.src = raster;
    requestAnimationFrame(() => figureWatches.get(img)?.arm());
    return true;
  }
  if (img.dataset.transportRetried || img.dataset.replacement) return false;
  // A gateway failure or short authorized response can retry the same URL.
  // For a successful response, use its expected size to detect a short body.
  if (transfer && transfer.responseStatus !== 0 && transfer.responseStatus !== 502) {
    if (transfer.responseStatus != null && transfer.responseStatus !== 200) return false;
    const expected = Number(transfer.serverTiming?.find(metric => metric.name === "workshop-figure-size")?.description);
    if (!Number.isSafeInteger(expected) || !(transfer.decodedBodySize < expected)) return false;
  }
  img.dataset.transportRetried = "1";
  img.removeAttribute("src");
  requestAnimationFrame(() => {
    if (!g.current() || !img.isConnected || img.src) return;
    img.src = url;
    figureWatches.get(img)?.arm();
  });
  return true;
}
function watchFigureLoads(figures, g, secondFigure = null) {
  if (typeof IntersectionObserver !== "function") return;
  // A browser can start native lazy images several screens in advance.
  // Only queue placements with a known footprint, so scrolling stays stable.
  const nearby = figures.some(({ img }) => !img.src) ? new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries)
      if (isIntersecting) figureWatches.get(target)?.start();
  }, { rootMargin: "600px 0px" }) : null;
  const firstImage = figures[0].img;
  const startedAt = Date.now();
  const observer = new IntersectionObserver((entries) => {
    for (const { target, isIntersecting, boundingClientRect } of entries) {
      const watch = figureWatches.get(target);
      if (watch) {
        watch.visible = isIntersecting;
        watch.arm();
      }
      if (target === firstImage && isIntersecting && secondFigure?.loading === "lazy" &&
          !secondFigure.complete && g.current() && Date.now() - startedAt < protectedFigureLifetime - 30_000) {
        const top = secondFigure.getBoundingClientRect().top;
        const viewport = window.innerHeight;
        if (top >= viewport && top - boundingClientRect.top > 2 * viewport) {
          secondFigure.fetchPriority = "low";
          secondFigure.loading = "eager";
          figureWatches.get(secondFigure)?.start();
        }
      }
    }
  });
  for (const { img, url } of figures) {
    let timer;
    let assignedURL = img.src || url, assignedAt = Date.now(), checkedExpiry = false;
    const clear = () => clearTimeout(timer);
    const watch = {
      visible: false,
      previewing: false,
      queuedURL: img.src ? "" : url,
      clear,
      start() {
        if (!watch.queuedURL || !g.current() || !img.isConnected) return;
        nearby.unobserve(img);
        img.src = watch.queuedURL;
        watch.queuedURL = "";
      },
      arm() {
        clear();
        if (watch.visible || watch.previewing) watch.start();
        const currentURL = watch.queuedURL || img.src;
        if (currentURL !== assignedURL) {
          assignedURL = currentURL;
          assignedAt = Date.now();
          checkedExpiry = false;
        }
        if ((!watch.visible && !watch.previewing) || !g.current() || !img.isConnected || img.complete) return;
        if (!checkedExpiry && !img.dataset.replacement && "figurePending" in img.dataset &&
            Date.now() - assignedAt >= protectedFigureLifetime &&
            !openDemo && session.state.mode === "firebase" && session.state.authenticated &&
            assignedURL.startsWith(location.origin + "/v1/catalog/images/v2.")) {
          // The browser may have started loading the old lazy URL already.
          // Start the scoped renewal before waiting for its response.
          checkedExpiry = true;
          void renewMedia(g, img, "expiry");
        }
        timer = setTimeout(() => {
          if (!img.complete && !useIssuedFigureURL(img)) void renewMedia(g, img, "timeout");
        }, figureLoadTimeout);
      },
    };
    figureWatches.set(img, watch);
    img.addEventListener("load", clear);
    img.addEventListener("error", clear);
    observer.observe(img);
    if (watch.queuedURL) nearby.observe(img);
  }
  let stopped = false;
  const stop = () => {
    if (stopped) return;
    stopped = true;
    observer.disconnect();
    nearby?.disconnect();
    for (const { img } of figures) {
      const watch = figureWatches.get(img);
      watch.clear();
      img.removeEventListener("load", watch.clear);
      img.removeEventListener("error", watch.clear);
      figureWatches.delete(img);
    }
    g.signal.removeEventListener("abort", stop);
  };
  g.signal.addEventListener("abort", stop, { once: true });
  return stop;
}

function loadedArticleFigureURLs(view, g) {
  const loaded = new Map();
  if (view?.signal === g.signal) {
    for (const { img, digest } of view.figures) {
      if (digest && img.isConnected && img.complete && img.naturalWidth && img.currentSrc)
        loaded.set(digest, img.currentSrc);
    }
  }
  return loaded;
}
function startArticleFigures(figures, g, loaded = null, { loadSecond = false } = {}) {
  if (!figures.length) return null;
  const distinct = new Set(figures.map(({ url }) => url)).size;
  const loadNearViewport = distinct >= 7;
  const queueDrawings = distinct >= 3 && typeof IntersectionObserver === "function";
  const [first, second] = figures;
  const secondFigure = loadNearViewport && loadSecond && first.url !== second.url ? second.img : null;
  for (const { img, url, digest } of figures) {
    const queue = queueDrawings && img !== first.img && "rasterPending" in img.dataset;
    if (loadNearViewport || queue) {
      img.loading = img === first.img ? "eager" : "lazy";
      img.dataset.figurePending = "";
      img.addEventListener("load", () => { delete img.dataset.figurePending; }, { once: true });
    }
    const previousURL = loaded?.get(digest);
    if (previousURL && previousURL !== url) {
      issuedFigureURLs.set(img, url);
      img.addEventListener("load", () => issuedFigureURLs.delete(img), { once: true });
    }
    if (!queue || previousURL) img.src = previousURL || url;
  }
  const stopWatching = watchFigureLoads(figures, g, secondFigure);
  return {
    figures, signal: g.signal, printing: null, imagesRefreshedAt: Date.now(),
    stopWatching() {
      stopWatching?.();
      this.printing?.abort();
      this.clearPrintTraces?.();
    },
  };
}
function releaseArticleFigures(group) {
  for (const { img } of group?.figures || []) {
    if (!img.isConnected || img.loading !== "lazy") continue;
    img.loading = "eager";
    figureWatches.get(img)?.start();
  }
}
async function waitForPrintFigures(pending, g, signal) {
  let timer, renewed = false;
  const watchForStall = () => {
    clearTimeout(timer);
    if (renewed || signal.aborted) return;
    timer = setTimeout(() => {
      renewed = true;
      if (signal.aborted) return;
      for (const { img } of pending)
        if (img.isConnected && !img.complete && img.dataset.replacement !== "1")
          void renewMedia(g, img, "timeout");
    }, printFigureIdleTimeout);
  };
  try {
    watchForStall();
    // Wait through failed URLs. Give offscreen requests the same renewal
    // opportunity as visible figures once the batch stops making progress.
    await Promise.race([
      Promise.all(pending.map(({ img }) => new Promise(resolve => {
        const settled = () => {
          watchForStall();
          resolve();
        };
        img.addEventListener("load", settled, { once: true, signal });
        img.addEventListener("figureunavailable", settled, { once: true, signal });
      }))),
      delay(15_000, signal),
    ]);
  } finally {
    clearTimeout(timer);
  }
}
function indexRenderableImages(images) {
  const imagesByID = new Map();
  for (const image of Array.isArray(images) ? images : []) {
    if (!image || image.status === "unavailable") continue;
    for (const id of [image.id, image.image_id, image.asset_id]) {
      if (id && !imagesByID.has(id)) imagesByID.set(id, image);
    }
  }
  return imagesByID;
}
function authoredHeadingLevel(level) {
  return Number.isInteger(level) && level >= 1 && level <= 6 ? level : null;
}
function articleHeadingOutline(blocks, base) {
  let lowest = 6;
  const pending = [blocks];
  const includeChildren = (values) => {
    for (const value of values || []) {
      if (Array.isArray(value?.blocks)) pending.push(value.blocks);
    }
  };
  while (pending.length && lowest > 1) {
    for (const block of pending.pop() || []) {
      if (block?.type === "heading") {
        lowest = Math.min(lowest, authoredHeadingLevel(block.level) ?? lowest);
        if (lowest === 1) break;
      } else if (block?.type === "ordered_list" || block?.type === "unordered_list")
        includeChildren(block.items);
      else if (block?.type === "table") {
        includeChildren(block.columns);
        for (const row of block.rows || [])
          includeChildren(Array.isArray(row) ? row : row?.cells);
      }
    }
  }
  return { base, offset: base - lowest };
}
function articleReferenceLink(text, target, g, figure = "") {
  if (!uuid(target) || (!openDemo && !session.state.authenticated)) return null;
  const selected = scope();
  if (!validScope(selected)) return null;
  const csrf = session.state.csrf;
  const url = new URL("/workshop", location.origin);
  url.searchParams.set("configuration", selected.configuration_id);
  url.searchParams.set("region", selected.region);
  url.searchParams.set("article", target);
  if (openDemo) url.searchParams.set("demo", "1");
  if (figure) url.hash = "workshop-reference-" + figure;
  const link = element("a", text);
  link.href = url.pathname + url.search + url.hash;
  link.dataset.articleTarget = target;
  const current = () => g.current() && link.isConnected && sameScope(selected, scope()) &&
    (openDemo || session.state.authenticated && session.state.csrf === csrf);
  const navigate = () => {
    if (!current()) return;
    if (currentArticle?.id !== target) rememberArticlePosition(currentArticle?.id, link);
    openArticle(target, null, { referenceTitle: typeof text === "string" ? text : "", referenceFigure: figure });
  };
  // Only the protected reader and demo have a read-only article GET.
  const readOnly = () => openDemo || session.state.mode === "firebase" && csrf;
  if (figure && readOnly()) {
    const canPreview = () => current() && readOnly() && !$("reader").hidden &&
      currentArticle && currentArticle.id !== target;
    bindReaderLink(link, navigate, modal => {
      if (canPreview()) void showLinkedFigurePreview(link, target, figure, g, modal, navigate, canPreview);
      else if (modal) navigate();
    });
  } else bindReaderLink(link, navigate);
  return link;
}

// A figure number is meaningful only within its article. Never infer it
// from a page number, a component callout or the position of an image.
const figureIdentifier = String.raw`(?:\.\s*|\s+)(?:#\s*)?(\d{1,5}[a-z]?|[a-z]{2}\d{2}[a-z]{3}\d{9})\b(?!\.\d|\s*[-–—/]\s*\d|[-/][a-z])`;
const figureMention = new RegExp(String.raw`\bfig(?:ure)?${figureIdentifier}`, "gi");
const proseFigureMention = new RegExp(String.raw`\bfig(?:ure)?(s?)${figureIdentifier}`, "gi");

// A bare number following a figure can also be a quantity or measurement.
// Accept a complete list only at punctuation or a clear return to prose.
function endsFigureList(rest) {
  if (/^(?:\s*$|[.,](?!\d)|[;:!?)\]])/.test(rest)) return true;
  if (/^\s+to\s+(?:#\s*)?\d/i.test(rest)) return false;
  return /^\s+(?:to|for|before|after|when|while|in\s+(?:the|this|that)|on|with|above|below|show|illustrate|identify|depict|indicate|are)\b/i.test(rest);
}

function proseFigureReferences(text) {
  const references = [];
  const modelYear = value => Number(value) >= 1886 && Number(value) <= 2100;
  const list = /(?:,\s+(?:#\s*)?\d{1,5}[a-z]?\b)*(?:,?\s+(?:and|or|&)\s+(?:#\s*)?\d{1,5}[a-z]?\b)?/iy;
  for (const match of text.matchAll(proseFigureMention)) {
    const [label, plural, number] = match;
    const first = { index: match.index, label, number };
    if (!plural) references.push(first);
    if (!/^\d/.test(number) || modelYear(number)) continue;

    const start = match.index + label.length;
    list.lastIndex = start;
    const tail = list.exec(text)[0];
    // A comma alone after a singular reference often introduces a separate value.
    if (!tail || (!plural && !/(?:and|or|&)/i.test(tail))) continue;
    if (!endsFigureList(text.slice(list.lastIndex))) continue;
    const entries = [...tail.matchAll(/(?:#\s*)?(\d{1,5}[a-z]?)/gi)];
    if (entries.some(([, value]) => modelYear(value))) continue;
    if (plural) references.push(first);
    for (const entry of entries)
      references.push({ index: start + entry.index, label: entry[0], number: entry[1] });
  }
  return references;
}

// A short heading above a drawing can identify it. An instruction cannot.
const captionAction = new RegExp(
  "^(?:note|caution|warning|danger|important|notice|do|never|always|avoid|keep|ensure|make|remove|replace|take|" +
  "lift|inspect|check|connect|reconnect|disconnect|attach|detach|install|reinstall|fit|refit|seat|tighten|loosen|" +
  "open|close|turn|switch|start|stop|use|apply|verify|refer|see|press|push|pull|rotate|hold|slide|release|insert|" +
  "torque|adjust|measure|clean|repeat|drain|fill|bleed|flush|place|position|set|wear|wait|support|raise|lower|" +
  "unplug|plug|secure|lock|unlock|isolate|align|discard|lubricate|wipe|test|confirm|then|if|when|while|once|" +
  "before|after|read|follow|locate|find|record|observe|select|move)\\b", "i",
);

function descriptiveFigureTitle(title) {
  return title && title.length <= 150 && !captionAction.test(title) &&
    !/\b(?:must|should|shall|is|are|was|were|will|can|may|part number)\b/i.test(title);
}

function descriptiveDashCaption(line) {
  const title = /^fig(?:ure)?\.?\s+\d{1,5}[a-z]?\s+[-–—]\s+([a-z]+(?: [a-z]+){0,7})$/i.exec(line)?.[1];
  return descriptiveFigureTitle(title);
}

function figureLabel(text = "", standalone = false) {
  const line = text.trim();
  const [match, other] = line.matchAll(figureMention);
  if (match?.index !== 0 || other) return "";
  if (standalone && !/^(?:[.:]|$)/.test(line.slice(match[0].length)) && !descriptiveDashCaption(line)) return "";
  return match[1].toUpperCase();
}

// A linked index entry describes its destination, even during a detached
// preview scan where the reader omits the interactive anchor.
const linkedParagraphs = new WeakSet();
const printedFigurePrefix = /^\s*fig(?:ure)?s?\.?\s*#?\s*\d/i;
function adjacentFigureCaption(figure) {
  const paragraph = figure.previousElementSibling;
  if (!paragraph?.matches("p")) return null;
  const text = paragraph.textContent.trim();
  const { reference, image } = figurePlacements.get(figure);
  const alt = illustrationLabel(reference?.alt) || illustrationLabel(image?.alt);
  if (/^Figure from page \d+$/i.test(alt)) {
    const number = linkedParagraphs.has(paragraph) ? "" : figureLabel(text, true);
    return number || printedFigurePrefix.test(text) ? { paragraph, number } : null;
  }

  // Some service manuals put the printed identifier in its own paragraph
  // and supply only "image" as the placement and asset descriptions.
  if (!printedFigurePrefix.test(text)) return null;
  if (reference?.caption || image?.caption || alt) return null;
  const [mention] = text.matchAll(figureMention);
  let number = "";
  if (mention?.index === 0 && !linkedParagraphs.has(paragraph)) {
    const rest = text.slice(mention[0].length);
    const title = /^\s+([A-Z][A-Za-z]*(?: [A-Z][A-Za-z]*){0,7})$/.exec(rest)?.[1];
    if (!rest || rest === "." || descriptiveFigureTitle(title)) number = mention[1].toUpperCase();
  }
  return { paragraph, number };
}

function figureTargets(content) {
  const targets = new Map();
  const figures = content.querySelectorAll("figure");
  for (const [index, figure] of figures.entries()) {
    const img = figure.querySelector("img");
    const adjacent = adjacentFigureCaption(figure);
    const labels = new Set(placementLabels(figure, adjacent) ?? []);
    const caption = figure.querySelector("figcaption") || (adjacent?.number ? adjacent.paragraph : null);
    for (const label of labels) {
      if (!img || labels.size > 1 || targets.has(label)) {
        targets.set(label, null);
        continue;
      }
      targets.set(label, { figure, img, caption, index, links: [] });
    }
  }
  return targets;
}

function figureFromFragment(content, hash) {
  if (/^#workshop-figure-[1-9]\d*$/.test(hash))
    return content.querySelector("figure" + hash);
  // Cross-article references carry the authored label, not a DOM ordinal.
  const number = /^#workshop-reference-(.+)$/.exec(hash)?.[1];
  if (!number || figureLabel("Figure " + number) !== number) return null;
  return linkedFigure(content, number)?.figure;
}

function cancelOnReaderInput(cancel, signal) {
  for (const type of ["wheel", "touchmove", "keydown", "pointerdown", "beforeprint"])
    window.addEventListener(type, cancel, { passive: true, signal });
}

function jumpToFigure(figure, { preservePosition = false } = {}) {
  // History can restore the figure's scroll position before the reader
  // aligns. Restore its focus only if the reader is still looking at it.
  const top = preservePosition ? figure.getBoundingClientRect().top : null;
  if (preservePosition && (top < 0 || top >= window.innerHeight)) return;
  activeFigurePreview?.close();
  // A linked article can have a single unnumbered drawing.
  figure.tabIndex = -1;
  figure.focus({ preventScroll: true });
  alignReaderTarget(figure, () => {
    if (preservePosition) {
      window.scrollBy({ top: figure.getBoundingClientRect().top - top, behavior: "instant" });
      return;
    }
    // At page zoom the caption and sticky-header margin can fill the entire
    // visible area. Keep keyboard focus on the figure but reveal its drawing.
    const drawing = window.visualViewport?.scale > 1 && figure.querySelector(".figure-viewport");
    if (drawing) drawing.scrollIntoView({ block: "start", inline: "center", behavior: "instant" });
    else figure.scrollIntoView({ block: "start", behavior: "instant" });
  });
}

// A source article can contain a return link without any deferred drawings.
const publicationJumps = new WeakMap();
function alignReaderTarget(target, align, readerSignal = deferredArticleFigures?.signal) {
  align();
  // Older images may have no dimensions until they decode. Keep the focused
  // drawing or link in place until loading ends or the reader takes over.
  if (!readerSignal) return;
  const watchPublication = currentArticle?.content_origin === "source" &&
    (figurePlacements.has(target) || target.dataset.articleTarget);
  const pending = typeof ResizeObserver === "function" &&
    deferredArticleFigures?.figures.some(({ img }) => !img.complete || "figurePending" in img.dataset);
  if (!watchPublication && !pending) return;
  const controller = new AbortController();
  const lifetime = AbortSignal.any([controller.signal, readerSignal]);
  const watching = pending && AbortSignal.any([lifetime, AbortSignal.timeout(figureLoadTimeout)]);
  // Publication can outlast image loading. Retain only an uninterrupted jump.
  const signal = watchPublication ? lifetime : watching;
  const cancel = () => controller.abort();
  cancelOnReaderInput(cancel, signal);
  target.addEventListener("blur", cancel, { signal });
  if (watchPublication) publicationJumps.set(target, { readerSignal, signal });
  let top = target.getBoundingClientRect().top;
  let scrollY = window.scrollY;
  // Scrollbar and programmatic scrolling can leave the old target focused.
  // If it stayed fixed in the document, yield to the new reading position.
  // Browser scroll anchoring instead keeps its position in the viewport.
  const checkPosition = () => {
    const shift = target.getBoundingClientRect().top - top;
    if (Math.abs(shift) < 1) {
      scrollY = window.scrollY;
      return false;
    }
    if (Math.abs(shift + window.scrollY - scrollY) < 1) {
      cancel();
      return false;
    }
    return true;
  };
  window.addEventListener("scroll", checkPosition, { passive: true, signal });
  if (!watching) return;
  const observer = new ResizeObserver(() => {
    if (watching.aborted || document.activeElement !== target || !checkPosition()) return;
    align();
    top = target.getBoundingClientRect().top;
    scrollY = window.scrollY;
  });
  watching.addEventListener("abort", () => observer.disconnect(), { once: true });
  observer.observe($("article-content"));
}

function linkFigureReferences(content, g, articleID) {
  if (!document.createTreeWalker) return;
  const targets = figureTargets(content);

  // Replace long supplier codes consistently in links and captions. Never
  // renumber an article that also uses printed figure numbers.
  const numbered = [...targets.keys()].some(key => /^\d/.test(key)) ||
    targets.size && /\bfig(?:ure)?s?\.?\s*#?\s*\d/i.test(content.textContent);
  let number = 0;
  for (const target of targets.values()) {
    if (!target) continue;
    const { figure, caption, img, index, links } = target;
    figure.id = "workshop-figure-" + (index + 1);
    figure.tabIndex = -1;
    if (caption?.matches("p") && img.alt === "Article illustration") img.alt = caption.textContent.trim();
    if (!numbered) {
      target.shortLabel = "Fig. " + (++number);
      if (caption?.tagName === "FIGCAPTION" && figureLabel(caption.textContent))
        caption.textContent = caption.textContent.replace(figureMention, target.shortLabel);
      if (figureLabel(img.alt)) img.alt = img.alt.replace(figureMention, target.shortLabel);
    }
    img.addEventListener("figureunavailable", () => {
      for (const link of links) link.replaceWith(link.textContent);
    }, { once: true });
  }

  const localLink = (text, target) => {
    const label = target.shortLabel ? text.replace(figureMention, target.shortLabel) : text;
    const link = element("a", label, "figure-reference");
    link.href = "#" + target.figure.id;
    target.links.push(link);
    bindReaderLink(link, () => {
      if (g.current()) jumpToFigure(target.figure);
    }, modal => showFigurePreview(link, target, g, modal));
    return link;
  };
  // An authored link can point back to this article. Resolve it against the
  // same unique placements as prose, preserving the full clickable caption.
  for (const link of content.querySelectorAll("a[data-article-target]")) {
    if (link.dataset.articleTarget !== articleID) continue;
    const label = figureLabel(link.textContent, true);
    if (!label) continue;
    const target = targets.get(label);
    link.replaceWith(target ? localLink(link.textContent, target) : link.textContent);
  }
  if (!targets.size) return;

  const walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (/fig/i.test(node.data) && !node.parentElement.closest(
      "figure, a, button, .service-value, .article-heading, h1, h2, h3, h4, h5, h6",
    )) nodes.push(node);
  }
  for (const node of nodes) {
    const parts = [];
    let start = 0;
    for (const { index, label, number } of proseFigureReferences(node.data)) {
      const target = targets.get(number.toUpperCase());
      if (!target) continue;
      const link = localLink(label, target);
      if (/^[#\d]/.test(label)) link.setAttribute("aria-label", "Figure " + number);
      parts.push(node.data.slice(start, index), link);
      start = index + label.length;
    }
    if (parts.length) node.replaceWith(...parts, node.data.slice(start));
  }
}

let restoringArticleLink = null;
function focusReaderOpener(link) {
  restoringArticleLink = link;
  try {
    link.focus({ preventScroll: true });
  } finally {
    restoringArticleLink = null;
  }
}
function bindReaderLink(link, navigate, showPreview = null) {
  if (showPreview) {
    const preview = () => {
      if (activeFigurePreview?.link !== link) showPreview(false);
    };
    link.addEventListener("pointerenter", event => {
      if (event.pointerType === "mouse") preview();
    });
    link.addEventListener("focus", () => {
      // History restores keyboard focus without requesting another preview.
      if (restoringArticleLink === link) return;
      // A dialog restores focus as it closes. Leave the preview dismissed.
      const previous = activeFigurePreview;
      if (!link.matches(":focus-visible") || (previous && (!previous.link || previous.link === link))) return;
      // Tabbing to an offscreen reference scrolls it into view first.
      requestAnimationFrame(() => {
        if (document.activeElement !== link || !link.isConnected) return;
        if (!activeFigurePreview || activeFigurePreview === previous) preview();
      });
    });
  }
  link.addEventListener("click", event => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const touch = showPreview && (event.pointerType ? event.pointerType === "touch" :
      event.detail > 0 && matchMedia("(hover: none)").matches);
    if (touch) showPreview(true);
    else navigate();
  });
}

// Draw the image already authorized for the reader. Replaying its signed URL
// could make another network request after that URL has expired.
function previewDrawing(img) {
  const canvas = element("canvas");
  const scale = Math.min(1, 1600 / Math.max(img.naturalWidth, img.naturalHeight));
  canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
  canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
  canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", img.alt);
  const placement = img.closest(".positioned-figure");
  if (!placement) return canvas;
  const drawing = placement.cloneNode(false);
  drawing.append(canvas);
  for (const label of placement.querySelectorAll(".figure-label")) drawing.append(label.cloneNode(true));
  return drawing;
}

function watchVisibleFigure(img) {
  const watch = figureWatches.get(img);
  if (img.complete && img.naturalWidth) return () => {};
  img.loading = "eager";
  if (watch) {
    watch.previewing = true;
    watch.arm();
  }
  return () => {
    if (watch) {
      watch.previewing = false;
      watch.arm();
    }
  };
}

// Classify each placement. The reader also displays scanned pages, wiring
// schematics and diagnostic charts using the same figure markup.
function partRenderKind(article, placement, media, single) {
  const { reference, image } = placement;
  if (media?.media_type && media.media_type !== "exploded_view") return null;
  const captions = [media?.caption, reference?.caption, reference?.alt, image.caption, image.alt]
    .filter(value => typeof value === "string" && value.trim()).map(value => value.trim());
  const subject = single ? [...captions, article.title].join(" ") : captions.join(" ");
  if (/\b(?:wir(?:e|ing)|schematic|harness|connector|pin[- ]?out|circuit|terminal|chart|graph|waveform|table|photo(?:graph)?|scope capture|page \d+ of \d+)\b/i.test(subject))
    return null;
  const drawing = /\b(?:exploded (?:parts? )?(?:view|diagram|drawing)|(?:parts?|assembly|component) (?:diagram|illustration|breakdown)|component location diagrams?)\b/i;
  // Older illustrated parts catalogues label a drawing with just the assembly name.
  const assembly = /\b(?:(?:pump|valve|hub|axle|strut|caliper|bearing|clutch|piston|knuckle|gear|shaft|pulley|tensioner|injector|brake|cylinder|engine|transmission|differential) assembly|wheel hub|fuel (?:pump|injectors?|rail|(?:filler )?(?:door|flap)))$/i;
  if (article.part_diagram !== true && media?.media_type !== "exploded_view" &&
      !drawing.test(subject) && !captions.some(text => assembly.test(text) && !/\b(?:remove|install|inspect|check|replace|tools?)\b/i.test(text)))
    return null;
  // A figure's own component legend is more specific than the article title.
  const callouts = Array.isArray(media?.callouts) ? media.callouts : [];
  const legend = callouts.map(item => [item?.label, item?.description].join(" ")).join(" ");
  if (/\b(?:direct|fuel) rail\b/i.test(legend) && /\binjectors?\b/i.test(legend)) return "rail";
  if (/\bfuel pump\b/i.test(legend) && /\bfuel level sensor\b/i.test(legend)) return "pump";
  if (/\bfuel filler flap\b/i.test(legend) && /\b(?:linkage|actuator)\b/i.test(legend)) return "door";
  // Both the pump and injector catalogues use this same illustrated rail.
  // Its seven numbered callouts belong to the image, regardless of the page title.
  if (image.content_sha256 === "a34d27b7ad287d16741c15b704a0c9df0a1a64ada61b657258261a80afce4b6c") return "rail";
  const specific = captions.find(text => !/^(?:image|(?:article|service) illustration|fig(?:ure)?\.? ?\d+|exploded view)$/i.test(text));
  const part = specific || (single ? article.title : "");
  if (/\b(?:relay|fuse|sensor|tool|seal|bracket|hose|bolt|gasket|filter|switch|controller)\b/i.test(part)) return "relief";
  if (/\b(?:fuel (?:filler )?(?:door|flap)|fuel fill door)\b/i.test(part)) return "door";
  if (/\bwheel hub\b/i.test(part)) return "hub";
  if (/\boil pump assembly\b/i.test(part)) return "oil";
  if (/\b(?:fuel (?:injectors?|injection rail|rail)|direct injection rail|high[- ]pressure fuel pump)\b/i.test(part)) return "rail";
  if (/\bfuel pump\b/i.test(part)) return "pump";
  return "relief";
}

function bindPartRenders(content, article, g) {
  const figures = content.querySelectorAll("figure");
  if (!figures.length) return;
  const media = article.document?.universal_article?.media;
  const byBlock = new Map();
  if (Array.isArray(media)) {
    for (const item of media) if (item?.ref_id) byBlock.set(item.ref_id, item);
  }
  for (const figure of figures) {
    const placement = figurePlacements.get(figure);
    if (!placement?.url || figure.dataset.page) continue;
    const img = figure.querySelector("img");
    if (!img) continue;
    const kind = partRenderKind(article, placement, byBlock.get(placement.reference?.block_id), figures.length === 1);
    if (!kind) continue;
    const { image } = placement;
    const key = JSON.stringify([vehicle.id, vehicle.region, article.id, assetID(image), image.content_sha256]);
    const offer = { img, kind, key, g, layout: placement.reference?.figure_layout };
    placement.offer = offer;
    const button = partRenderButton(figure);
    offer.inline = button;
    button.hidden = !(img.complete && img.naturalWidth);
    img.addEventListener("load", () => { button.hidden = !img.naturalWidth; });
    const hide = () => { button.hidden = true; };
    img.addEventListener("error", hide);
    img.addEventListener("figureunavailable", hide);
    figure.append(button);
  }
}

function partRenderButton(figure) {
  const offer = figurePlacements.get(figure)?.offer;
  if (!offer) return null;
  const { img, kind, key, g, layout } = offer;
  const button = element("button", simulatedRenders.has(key) ? "View 3D render" : "Buy 3D render", "part-render-button");
  button.type = "button";
  button.setAttribute("aria-haspopup", "dialog");
  const ignoreHeldKey = event => {
    if (event.repeat && ["Enter", " "].includes(event.key)) event.preventDefault();
  };
  button.addEventListener("keydown", ignoreHeldKey);
  button.addEventListener("click", async () => {
    if (activePartRender || !g.current() || !button.isConnected || $("reader").hidden ||
        !img.complete || !img.naturalWidth || (!openDemo && !session.state.authenticated)) return;
    const controller = new AbortController();
    const { signal } = controller;
    activePartRender = controller;
    const close = () => controller.abort();
    const dialog = element("dialog", undefined, "part-render-dialog");
    dialog.setAttribute("aria-labelledby", "part-render-title");
    const header = element("div", undefined, "part-render-heading");
    const title = element("h2", simulatedRenders.has(key) ? "3D render" : "Buy 3D render");
    title.id = "part-render-title";
    const dismiss = element("button", "×");
    dismiss.type = "button";
    dismiss.setAttribute("aria-label", "Close 3D render");
    dismiss.addEventListener("click", close);
    header.append(title, dismiss);
    const body = element("div", undefined, "part-render-body");
    const message = element("p", "Loading preview…", "part-render-message");
    message.setAttribute("role", "status");
    body.append(message);
    dialog.append(header, body);
    dialog.addEventListener("keydown", ignoreHeldKey);
    dialog.addEventListener("cancel", close);
    dialog.addEventListener("close", close);
    g.signal.addEventListener("abort", close, { signal });
    signal.addEventListener("abort", () => {
      activePartRender = null;
      dialog.close();
      dialog.remove();
      if (button.isConnected && g.current()) button.focus({ preventScroll: true });
    }, { once: true });
    document.body.append(dialog);
    fitFigureDialog(dialog, signal);
    dialog.showModal();
    try {
      const { showPartRender } = await import("./part-render.mjs");
      if (signal.aborted) return;
      const caption = figure.querySelector("figcaption")?.textContent || img.alt;
      const name = /^(?:image|(?:article|service) illustration)?$/i.test(caption) ? $("article-title").textContent : caption;
      showPartRender({
        dialog, body, title, img, name, kind, layout, signal, close, element,
        purchased: simulatedRenders.has(key),
        onPurchase() {
          simulatedRenders.add(key);
          button.textContent = "View 3D render";
          for (const target of $("article-content").querySelectorAll("figure")) {
            const other = figurePlacements.get(target)?.offer;
            if (other?.key === key) other.inline.textContent = button.textContent;
          }
        },
      });
    } catch {
      if (!signal.aborted) {
        message.textContent = "The 3D preview couldn’t load. Reload the page to try again.";
        body.replaceChildren(message);
      }
    }
  });
  return button;
}

function inspectFigure(first, returnTo, g) {
  if (!g.current() || !first.isConnected || $("reader").hidden) return;
  activeFigurePreview?.close();
  const csrf = session.state.csrf;
  const { id, region } = vehicle || {};
  const current = configuration => g.current() && first.isConnected && !$("reader").hidden &&
    !Object.hasOwn($("reader").dataset, "rechecking") &&
    (openDemo || session.state.mode === "firebase" && session.state.authenticated && session.state.csrf === csrf) &&
    id && configuration?.id === id && configuration.region === region &&
    vehicle?.id === id && vehicle.region === region;
  const viewer = openFigureViewer({
    first, returnTo, signal: g.signal, watchImage: watchVisibleFigure, partButton: partRenderButton,
    article: $("article-title").textContent,
    vehicle: [$("reader-vehicle").textContent, $("reader-engine").textContent].filter(Boolean).join(" · "),
    onClose() {
      activePartRender?.abort();
      const publication = activeFigurePreview?.publication;
      activeFigurePreview = null;
      if (!publication || !current(publication.configuration)) return;
      const { replacement } = publication;
      applyArticle(g, publication);
      // Prose may move, duplicate or drop the reference. Prefer the drawing
      // over guessing which of several links originally opened the viewer.
      let opener = replacement.querySelector("img");
      if (returnTo.matches(".figure-reference") && replacement.id) {
        const links = $("article-content").querySelectorAll(`a.figure-reference[href="#${replacement.id}"]`);
        if (links.length === 1) opener = links[0];
      }
      focusReaderOpener(opener);
      alignReaderTarget(opener, () => opener.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" }));
    },
  });
  if (viewer) activeFigurePreview = {
    first, current,
    close() {
      // A reader reset or access check must discard the unpublished DOM.
      this.publication = null;
      viewer.close();
    },
  };
}

function createFigurePreview(link, title, g, modal, navigate, expand = null) {
  activeFigurePreview?.close();
  const box = element(modal ? "dialog" : "div", undefined, "figure-preview");
  const header = element("div", undefined, "figure-preview-header");
  header.append(element("span", title));
  const body = element("button", pendingSourceImageText, "figure-preview-body");
  body.type = "button";
  body.setAttribute("aria-label", expand ? "Expand illustration" : "Open diagram");
  if (expand) body.setAttribute("aria-haspopup", "dialog");
  if (!modal) body.tabIndex = -1;
  body.addEventListener("click", expand || navigate);
  box.append(header, body);
  const controller = new AbortController();
  const { signal } = controller;
  const close = () => {
    if (signal.aborted) return;
    controller.abort();
    if (box.open) box.close();
    box.remove();
    activeFigurePreview = null;
  };
  activeFigurePreview = { link, close };
  g.signal.addEventListener("abort", close, { signal });
  for (const event of ["pagehide", "beforeprint"]) window.addEventListener(event, close, { signal });
  document.addEventListener("visibilitychange", close, { signal });
  document.body.append(box);
  let leaveTimer, resumeHover;
  const waitForPointer = () => {
    if (leaveTimer) return new Promise(resolve => { resumeHover = resolve; });
  };
  if (modal) {
    const dismiss = element("button", "×");
    dismiss.type = "button";
    dismiss.setAttribute("aria-label", "Close preview");
    dismiss.addEventListener("click", close);
    header.append(dismiss);
    const jump = element("button", expand ? "View in article" : "Open diagram", "figure-preview-jump");
    jump.type = "button";
    jump.addEventListener("click", navigate);
    box.append(jump);
    box.setAttribute("aria-label", title);
    box.addEventListener("click", event => {
      if (event.target === box) close();
    });
    box.addEventListener("close", close, { signal });
    fitFigureDialog(box, signal);
    box.showModal();
  } else {
    box.setAttribute("aria-hidden", "true");
    const rect = link.getBoundingClientRect();
    const row = link.closest('[data-layout="reference"]');
    const viewport = window.visualViewport;
    const leftEdge = viewport?.offsetLeft ?? 0;
    const topEdge = viewport?.offsetTop ?? 0;
    const rightEdge = leftEdge + (viewport?.width ?? innerWidth);
    const bottomEdge = topEdge + (viewport?.height ?? innerHeight);
    const room = rightEdge - rect.right - 20;
    if (row && room >= 260) {
      // A stacked diagram index needs all its links to stay under the pointer.
      const top = Math.max(topEdge + 12, Math.min(rect.top, bottomEdge - 530));
      box.style.width = Math.min(room, 440) + "px";
      box.style.left = rect.right + 8 + "px";
      box.style.top = top + "px";
      box.style.setProperty("--figure-height", Math.min(430, Math.max(60, bottomEdge - top - 100)) + "px");
    } else {
      const above = rect.top - topEdge, below = bottomEdge - rect.bottom;
      const next = row?.nextElementSibling?.matches('[data-layout="reference"]');
      const previous = row?.previousElementSibling?.matches('[data-layout="reference"]');
      let useBelow = below >= above;
      if (next && !previous && above >= 260) useBelow = false;
      if (previous && !next && below >= 260) useBelow = true;
      const space = useBelow ? below : above;
      box.style.setProperty("--figure-height", Math.min(430, Math.max(60, space - 100)) + "px");
      box.style[useBelow ? "top" : "bottom"] = (useBelow ? rect.bottom : innerHeight - rect.top) + 8 + "px";
      if (viewport) box.style.maxWidth = viewport.width - 24 + "px";
      const left = rect.left + (rect.width - box.offsetWidth) / 2;
      box.style.left = Math.max(leftEdge + 12, Math.min(left, rightEdge - box.offsetWidth - 12)) + "px";
    }
    const stay = () => {
      clearTimeout(leaveTimer);
      leaveTimer = null;
      resumeHover?.();
      resumeHover = null;
    };
    signal.addEventListener("abort", stay);
    for (const node of [link, box]) {
      node.addEventListener("pointerenter", stay, { signal });
      node.addEventListener("pointerleave", () => { leaveTimer = setTimeout(close, 140); }, { signal });
    }
    link.addEventListener("blur", event => {
      if (!box.contains(event.relatedTarget)) close();
    }, { signal });
    window.addEventListener("resize", close, { signal });
    const closeIfMoved = () => {
      // The scroll that revealed the link can arrive after pointerenter.
      const current = link.getBoundingClientRect();
      if (!link.isConnected || current.top !== rect.top || current.left !== rect.left ||
          (viewport && (viewport.offsetLeft !== leftEdge || viewport.offsetTop !== topEdge))) close();
    };
    window.addEventListener("scroll", closeIfMoved, { signal, capture: true });
    viewport?.addEventListener("scroll", closeIfMoved, { signal });
    viewport?.addEventListener("resize", close, { signal });
    window.addEventListener("keydown", event => {
      if (event.key === "Escape") close();
    }, { signal });
  }
  return { body, signal, waitForPointer };
}

function showFigurePreview(link, { figure, img, caption }, g, modal) {
  if (!g.current() || !img.isConnected) return;
  const title = figureLabel(caption?.textContent) ? caption.textContent : link.textContent;
  const { body, signal } = createFigurePreview(link, title, g, modal,
    () => jumpToFigure(figure), () => inspectFigure(figure, link, g));
  signal.addEventListener("abort", watchVisibleFigure(img), { once: true });
  const draw = () => body.replaceChildren(previewDrawing(img));
  if (img.complete && img.naturalWidth) draw();
  else {
    img.addEventListener("load", draw, { once: true, signal });
    img.addEventListener("figureunavailable", () => {
      body.textContent = unavailableImageText;
      body.disabled = true;
    }, { signal });
  }
}

// An empty list permits a single unnumbered drawing. An ambiguous printed
// identifier must never fall back to that drawing for an arbitrary number.
function placementLabels(figure, adjacent = adjacentFigureCaption(figure)) {
  const { reference, image } = figurePlacements.get(figure);
  const labels = [];
  for (const text of [reference?.caption, illustrationLabel(reference?.alt),
    image?.caption, illustrationLabel(image?.alt)]) {
    if (typeof text !== "string") continue;
    const label = figureLabel(text);
    if (label) labels.push(label);
    else if (printedFigurePrefix.test(text)) return null;
  }
  if (adjacent?.number) labels.push(adjacent.number);
  else if (!labels.length && adjacent) return null;
  return labels;
}

// Resolve a printed number against actual placements, including nested cells,
// lists and steps. A manifest entry alone cannot identify a drawing.
function linkedFigure(content, number) {
  const figures = content.querySelectorAll("figure");
  let match = null;
  for (const figure of figures) {
    const { reference, image, url } = figurePlacements.get(figure);
    const labels = placementLabels(figure);
    if (!labels) continue;
    if (labels.length ? !labels.includes(number) : figures.length !== 1) continue;
    if (match || !url || labels.some(label => label !== number)) return null;
    match = { figure, url, layout: reference?.figure_layout, digest: image.content_sha256 };
  }
  return match;
}

function publishedFigureTarget(fragment, target) {
  // The rewritten procedure can move a drawing. Require the same uniquely
  // identified placement and image rather than reusing its DOM ordinal.
  const labels = placementLabels(target);
  const digest = figurePlacements.get(target).image?.content_sha256;
  if (!labels || !/^[a-f0-9]{64}$/.test(digest) || labels.some(label => label !== labels[0])) return null;
  const match = linkedFigure(fragment, labels[0]);
  if (match?.digest !== digest || placementLabels(match.figure)[0] !== labels[0]) return null;
  return match.figure;
}

function linkedDiagram(article, number) {
  if (!Array.isArray(article?.document?.blocks) || article.source_body_preview || !hasRetainedArticleRevision(article))
    return null;
  const presentation = articlePresentation(article);
  if (!presentation.documentBlocks.length) return null;
  // Reuse table deduplication and adjacent captions. A null reader generation
  // builds placement markers without interactive controls or media requests.
  const content = document.createDocumentFragment();
  renderContent(content, article, null, [], presentation);
  const match = linkedFigure(content, number);
  if (!match) return null;
  return { url: match.url, layout: match.layout, digest: match.digest, revision: article.view_revision };
}

async function readLinkedDiagram(target, number, signal) {
  const headers = openDemo
    ? { ...structuredArticleHeaders, Prefer: "workshop-demo-fitment" } : structuredArticleHeaders;
  const response = await requestArticleJSON(articleRequestPath(target), { headers, signal, timeout: 5000 });
  const { article, configuration } = response.data;
  if (response.status !== 200 || article?.id !== target ||
      configuration?.id !== vehicle?.id || configuration?.region !== vehicle?.region) return null;
  return linkedDiagram(article, number);
}

async function decodeLinkedDiagram(drawing, target, number, signal, current) {
  const loading = AbortSignal.any([signal, AbortSignal.timeout(figureLoadTimeout)]);
  const img = element("img");
  img.referrerPolicy = "no-referrer";
  const cancel = () => img.removeAttribute("src");
  loading.addEventListener("abort", cancel, { once: true });
  try {
    img.src = drawing.url;
    try {
      await img.decode();
    } catch (error) {
      if (loading.aborted || !current()) throw error;
      const transfer = globalThis.performance?.getEntriesByName?.(drawing.url, "resource")?.at(-1);
      if (transfer?.responseStatus === 404) {
        // The revision or signed URL may have changed since the detail read.
        drawing = await readLinkedDiagram(target, number, loading);
        if (!drawing || loading.aborted || !current()) throw error;
        img.src = drawing.url;
      } else if (transfer?.responseStatus === 502) {
        img.src = drawing.url;
      } else {
        const raster = rasterRetryURL(drawing.url, transfer);
        if (!raster) throw error;
        img.src = raster;
      }
      await img.decode();
    }
    loading.throwIfAborted();
    return { drawing, canvas: previewDrawing(img) };
  } finally {
    loading.removeEventListener("abort", cancel);
  }
}

// Keep at most one preview canvas per open reader. Every hover or tap still
// rechecks the child article, vehicle, placement and current image access.
const lastLinkedPreview = new WeakMap();
async function showLinkedFigurePreview(link, target, number, g, modal, navigate, current) {
  const { body, signal, waitForPointer } = createFigurePreview(link, link.textContent, g, modal, navigate);
  try {
    if (!modal) {
      await delay(160, signal);
      // The pointer may still be crossing the gap to the preview when the delay ends.
      await waitForPointer();
    }
    if (signal.aborted || !current()) return;
    let drawing = await readLinkedDiagram(target, number, signal);
    if (signal.aborted || !current()) return;
    if (!drawing) {
      lastLinkedPreview.delete(g.signal);
      body.textContent = unavailableImageText;
      return;
    }
    const cached = lastLinkedPreview.get(g.signal);
    let canvas;
    if (cached?.target === target && cached.number === number &&
        cached.revision === drawing.revision && cached.digest === drawing.digest) {
      canvas = cached.canvas;
    } else {
      ({ drawing, canvas } = await decodeLinkedDiagram(drawing, target, number, signal, current));
      if (signal.aborted || !current()) return;
      const { revision, digest } = drawing;
      if (revision && /^[a-f0-9]{64}$/.test(digest))
        lastLinkedPreview.set(g.signal, { target, number, revision, digest, canvas });
    }
    canvas.setAttribute("aria-label", link.textContent);
    body.replaceChildren(positionDrawing(canvas, drawing.layout));
    signal.addEventListener("abort", () => canvas.remove(), { once: true });
  } catch {
    if (!signal.aborted && current()) {
      lastLinkedPreview.delete(g.signal);
      body.textContent = unavailableImageText;
    }
  }
}

function readerText(value) {
  return String(value ?? "")
    .replace(/\s*\(click here\)/gi, "")
    .replace(/[ \t]*\(https?:\/\/[^\s()]+\)/gi, "");
}

// Emphasize supplied values verbatim. Keep numeric ranges, tolerances and
// their units together, and leave referral text to the existing link renderer.
const quantity = String.raw`[+−-]?(?:\d+(?:[.,/]\d+)?|\.\d+)`;
const torqueUnit = String.raw`N[ .·⋅-]?m|(?:ft|in)[ ·⋅-]?lb[sf]?|lb[sf]?[ ·⋅-]?(?:ft|in)`;
const serviceUnit = String.raw`${torqueUnit}|mm|cm|-?inch(?:es)?|psi|kPa|MPa|°[CF]?|rpm|seconds?|minutes?`;
const serviceValue = new RegExp(
  String.raw`(?<![\w./])${quantity}(?:[ \t]*[–—±-][ \t]*${quantity})?[ \t\u00a0]*(?:${serviceUnit})(?!\w)`,
  "gi",
);
function measuredText(tag, text) {
  const wrapper = element(tag);
  let position = 0;
  for (const match of text.matchAll(serviceValue)) {
    if (match.index > position) wrapper.append(element("span", text.slice(position, match.index)));
    wrapper.append(element("span", match[0], "service-value"));
    position = match.index + match[0].length;
  }
  if (!position) wrapper.textContent = text;
  else if (position < text.length) wrapper.append(element("span", text.slice(position)));
  return wrapper;
}

function articleLinkText(value, tag, g) {
  const text = readerText(value.text);
  if (g === null) return element(tag, text);
  const links = Array.isArray(value.article_links) ? value.article_links : [];
  if (value.type !== "link" && !links.length) return measuredText(tag, text);
  const number = figureLabel(text, true);
  const only = number && links.length === 1 ? links[0] : null;
  // In some indexes only the description after “Figure 2:” was linked.
  const label = only?.label;
  const diagram = typeof label === "string" && label && text.endsWith(label) &&
    (text === label || /^[.:–—-]$/.test(text.slice(0, -label.length).replace(figureMention, "").trim()));
  if (value.type === "link" || diagram) {
    const target = value.type === "link" ? value.target_article_id : only.target_article_id;
    const link = articleReferenceLink(text, target, g, number);
    if (!link) return element(tag, text);
    const wrapper = element(tag);
    if (number) wrapper.dataset.layout = "reference";
    wrapper.append(link);
    return wrapper;
  }
  // In a circuit list, 10 and 101 refer to separate destinations.
  const circuits = new Map();
  if (tag === "span" && /^\d+(?: *, *\d+)+$/.test(text)) {
    for (const token of text.matchAll(/\d+/g))
      circuits.set(token[0], circuits.has(token[0]) ? -1 : token.index);
  }
  const matches = links.flatMap(reference => {
    const label = reference?.label;
    if (typeof label !== "string" || !label) return [];
    const start = circuits.size ? circuits.get(label) ?? -1 : text.indexOf(label);
    if (start < 0 || !circuits.size && text.lastIndexOf(label) !== start) return [];
    const link = articleReferenceLink(label, reference.target_article_id, g, figureLabel(label, true));
    return link ? [{ start, end: start + label.length, link }] : [];
  }).sort((a, b) => a.start - b.start);
  if (!matches.length || matches.some((match, i) => i && match.start < matches[i - 1].end))
    return measuredText(tag, text);
  const wrapper = element(tag);
  let position = 0;
  for (const { start, end, link } of matches) {
    if (start > position) wrapper.append(measuredText("span", text.slice(position, start)));
    wrapper.append(link);
    position = end;
  }
  if (position < text.length) wrapper.append(measuredText("span", text.slice(position)));
  return wrapper;
}
const safetyLabel = /^(warning|danger|caution|important|notice)$/i;
const procedureHeading = /^(?:steps for (?:removal|installation)|(?:removal|installation) procedure|procedure for (?:removal|installation)|(?:removal|installation|disconnection|reconnection)|(?:separating|reattaching) the battery cables)$/i;

function articleParagraph(block, g) {
  const notice = /^(warning|danger|caution|important|notice|note|hint):\s*/i.exec(block.text);
  if (!notice || block.type === "link") return articleLinkText(block, "p", g);
  const paragraph = element("p", undefined, "notice");
  if (safetyLabel.test(notice[1])) paragraph.dataset.safety = "";
  paragraph.append(element("strong", notice[0]));
  const remainder = block.text.slice(notice[0].length);
  if (!remainder) return paragraph;
  const content = { ...block, text: remainder };
  const links = block.article_links;
  // The notice prefix is already in the strong element. A whole-notice
  // reference overlaps any other link, so only carry it over when unique.
  if (Array.isArray(links) && links.some(link => link?.label === block.text))
    content.article_links = links.length === 1 ? [{ ...links[0], label: remainder }] : [];
  paragraph.append(articleLinkText(content, "span", g));
  return paragraph;
}

function serviceFacts(details, g) {
  const facts = element("dl", undefined, "service-facts");
  for (const { label, text } of details)
    facts.append(element("dt", label), articleLinkText({ text }, "dd", g));
  return facts;
}

function serviceAlert(block, g) {
  const aside = element("aside", undefined, "article-callout");
  if (safetyLabel.test(block.label)) aside.dataset.safety = "";
  const severity = block.label[0].toUpperCase() + block.label.slice(1);
  const title = block.scope ? severity + " · " + block.scope : severity;
  const button = element("button", title, "service-alert");
  button.type = "button";
  button.setAttribute("aria-expanded", "true");
  button.addEventListener("click", () => {
    button.setAttribute("aria-expanded", String(button.getAttribute("aria-expanded") !== "true"));
  });
  aside.append(button, articleLinkText(block, "div", g));
  return aside;
}

function renderBlocks(parent, blocks, imagesByID, g, figures = null,
  outline = articleHeadingOutline(blocks, 3)) {
  // Some procedures split a run of steps into single-item lists around
  // illustrations. Continue only implicit ordinals within the same run.
  let nextStep = 1;
  const isListNumber = value =>
    Number.isInteger(value) && value >= -2147483648 && value <= 2147483647;
  const find = (ref) => {
    const id = imageReferenceID(ref);
    return id && ref.status !== "unavailable"
      ? imagesByID.get(id)
      : undefined;
  };
  const addReference = (target, ref, useAltCaption = true) =>
    addImage(target, find(ref), ref, g, figures, useAltCaption);
  const renderInline = (target, value, textTag) => {
    if (!value || typeof value !== "object") {
      if (textTag === "p") target.append(articleParagraph({ text: value }, g));
      else target.textContent = readerText(value);
      return;
    }
    if (value.text != null)
      target.append(textTag === "p" ? articleParagraph(value, g) : articleLinkText(value, textTag, g));
    if (value.asset_id || value.image_id || value.status === "unavailable")
      addReference(target, value);
    for (const ref of value.images || []) addReference(target, ref);
    if (Array.isArray(value.blocks))
      renderBlocks(target, value.blocks, imagesByID, g, figures, outline);
  };
  for (const block of blocks || []) {
    if (!block || typeof block !== "object") continue;
    const type = block.type;
    const append = (node, role = block[workshopRole]) => {
      // A linked figure caption is a reference even when it arrived as a paragraph.
      if (block[workshopRole]) node.dataset.layout ??= role;
      parent.append(node);
    };
    if (type !== "ordered_list" && type !== "image") nextStep = 1;
    if (type === "heading" || type === "paragraph" || type === "link") {
      if (type === "heading" ||
          type === "paragraph" && !block.article_links?.length && procedureHeading.test(block.text)) {
        const authored = authoredHeadingLevel(block.level);
        const level = authored === null ? outline.base : authored + outline.offset;
        const heading = element(level <= 6 ? `h${level}` : "div", block.text ?? "", "article-heading");
        heading.dataset.headingStyle = String(Math.max(3, authored ?? 3));
        if (level > 6) {
          heading.setAttribute("role", "heading");
          heading.setAttribute("aria-level", String(level));
        }
        append(heading, "section");
      } else {
        const paragraph = articleParagraph(block, g);
        if (type === "link" || block.article_links?.length || block.target_article_id) linkedParagraphs.add(paragraph);
        append(paragraph, paragraph.className === "notice" ? "notice" : block[workshopRole]);
      }
      for (const ref of block.images || [])
        addReference(parent, ref, false);
    } else if (block[workshopRole] === "facts") {
      append(serviceFacts(block.details, g));
    } else if (block[workshopRole] === "alert") {
      append(serviceAlert(block, g), "notice");
    } else if (type === "callout") {
      const aside = element("aside", undefined, "article-callout");
      if (safetyLabel.test(block.label)) aside.dataset.safety = "";
      const scheduleDetail = ["Notes", "Maintenance note", "Warranty", "Warranty requirement", "Qualifier"].includes(block.label);
      if (scheduleDetail) aside.className += " schedule-detail";
      if (block.label === "Warranty requirement") aside.className += " warranty-requirement";
      const content = element("div");
      // A supplier schedule can carry its footnote line breaks as literal markup.
      const lines = block.label === "Footnote" && typeof block.text === "string"
        ? block.text.split(/<br\s*\/?>|\r?\n/i)
        : [block.text ?? ""];
      for (const [index, text] of lines.entries()) {
        if (index) content.append(element("br"));
        content.append(articleLinkText({ ...block, text }, "span", g));
      }
      for (const ref of block.images || []) addReference(content, ref);
      const label = block.label ?? "Note";
      if (label === "Maintenance note" || label === "Warranty requirement") aside.setAttribute("aria-label", label);
      else {
        const caption = label === "Qualifier" ? "Condition" : label;
        aside.append(element("strong", scheduleDetail ? caption + " " : caption));
      }
      aside.append(content);
      append(aside, "notice");
    } else if (type === "image")
      addReference(parent, block);
    else if (type === "step") {
      const section = element("section", undefined, "procedure-step");
      if (Number.isInteger(block.number))
        section.append(element("span", `${block.number}.`, "step-number"));
      const serviceStep = block[workshopRole] === "service-step";
      if (serviceStep) {
        section.dataset.serviceStep = "";
        if (block.caution) section.append(serviceAlert({ label: "caution", text: block.caution }, g));
      }
      if (block.text) section.append(articleParagraph(block, g));
      if (serviceStep && block.details.length) section.append(serviceFacts(block.details, g));
      if (block.action) section.append(element("h3", block.action));
      for (const text of block.instructions || [])
        section.append(articleParagraph({ text }, g));
      for (const ref of block.images || []) addReference(section, ref);
      append(section, serviceStep ? "instruction" : block[workshopRole]);
    } else if (type === "ordered_list" || type === "unordered_list") {
      const ordered = type === "ordered_list";
      const list = element(ordered ? "ol" : "ul");
      const implicitStep = ordered && block.start == null && block.items?.length === 1 && block.items[0]?.number == null;
      if (ordered && isListNumber(block.start)) list.setAttribute("start", String(block.start));
      else if (implicitStep && nextStep > 1) list.setAttribute("start", String(nextStep));
      nextStep = implicitStep ? nextStep + 1 : 1;
      for (const item of block.items || []) {
        const li = element("li");
        if (ordered && isListNumber(item?.number))
          li.setAttribute("value", String(item.number));
        renderInline(li, item, "p");
        list.append(li);
      }
      append(list);
      for (const ref of block.images || []) addReference(parent, ref);
    } else if (type === "table") {
      const table = element("table", undefined, "article-table");
      const cellImageIDs = new Set();
      const cellMissingImages = new Set();
      const trackCellImages = (cell) => {
        for (const figure of cell.querySelectorAll("figure")) {
          const { assetId, missingImagePlacement: placement } = figure.dataset;
          if (assetId) cellImageIDs.add(assetId);
          if (placement) cellMissingImages.add(placement);
        }
      };
      const renderCell = (cell, value, columnHeader = false) => {
        if (value?.table_header === true) {
          const scope = value.header_scope;
          if (["col", "row", "colgroup", "rowgroup"].includes(scope))
            cell.scope = scope;
        } else if (columnHeader) {
          cell.scope = "col";
        }
        const rowspan = value?.rowspan, colspan = value?.colspan;
        if (Number.isInteger(rowspan) && rowspan > 1 && rowspan <= 65534)
          cell.rowSpan = rowspan;
        if (Number.isInteger(colspan) && colspan > 1 && colspan <= 1000)
          cell.colSpan = colspan;
        renderInline(cell, value, "span");
        trackCellImages(cell);
      };
      if (block.label || block.caption)
        table.append(element("caption", block.label || block.caption));
      if (block.columns?.length) {
        const row = element("tr"),
          head = element("thead");
        for (const c of block.columns) {
          const th = element("th");
          renderCell(th, c, true);
          row.append(th);
        }
        head.append(row);
        table.append(head);
      }
      const body = element("tbody");
      for (const values of block.rows || []) {
        const cells = Array.isArray(values) ? values : values?.cells;
        if (!Array.isArray(cells)) continue;
        const row = element("tr");
        for (const value of cells) {
          const cell = element(value?.table_header === true ? "th" : "td");
          renderCell(cell, value);
          row.append(cell);
        }
        body.append(row);
      }
      table.append(body);
      const wrap = element("div", undefined, "table-scroll");
      if (block[workshopRole]) {
        wrap.tabIndex = 0;
        wrap.setAttribute("role", "region");
        wrap.setAttribute("aria-label", block.label || block.caption || "Article table");
      }
      wrap.append(table);
      append(wrap);
      for (const ref of block.images || []) {
        if (cellImageIDs.has(assetID(find(ref)))) continue;
        if (missingSourceImage(ref) &&
            cellMissingImages.has(missingImagePlacement(imageReferenceID(ref), ref.caption))) continue;
        addReference(parent, ref);
      }
    } else if (type === "break") parent.append(element("hr"));
    else
      parent.append(element("aside", block.text || "Part of this article is unavailable.", "article-callout"));
  }
}
function renderContent(parent, article, g, figures = null, presentation = articlePresentation(article)) {
  const images = imageMap(article),
    imagesByID = indexRenderableImages(images);
  const single = presentation.documentBlocks.length === 1 && presentation.documentBlocks[0];
  const standalone = single?.type === "image" && single.status !== "unavailable" &&
    imagesByID.get(imageReferenceID(single));
  const placeholder = text => typeof text !== "string" || /^(?:image|(?:article|service) illustration)?$/i.test(text.trim());
  if (standalone && placeholder(single.alt)) {
    // The article heading already labels this chart on the page. Give the
    // drawing a name in the viewer without repeating that heading beneath it.
    const alt = !placeholder(standalone.alt) ? standalone.alt :
      single.caption || standalone.caption || displayArticleTitle(article.title, article.component);
    addImage(parent, standalone, { ...single, alt }, g, figures);
  } else if (presentation.documentBlocks.length) {
    const blocks = presentation.documentBlocks;
    renderBlocks(parent, blocks, imagesByID, g, figures);
    // Only a complete, ordered scan is a paged document. Mixed procedures
    // keep their own section headings and inline figure placement.
    if (blocks.length > 1 && blocks.every((block, index) =>
      block?.type === "image" && block.status !== "unavailable" && block.caption === `Page ${index + 1} of ${blocks.length}`
    )) {
      blocks.forEach((block, index) => {
        parent.children[index].dataset.page = block.caption;
      });
    }
  } else if (presentation.steps.length) {
    renderBlocks(parent, presentation.introBlocks, imagesByID, g);
    for (const step of presentation.steps) {
      const section = element("section", undefined, "procedure-step");
      if (Number.isInteger(step.number))
        section.append(element("span", `${step.number}.`, "step-number"));
      if (step.action || step.heading)
        section.append(element("h3", step.action || step.heading));
      for (const text of step.instructions || [])
        section.append(articleParagraph({ text }, g));
      for (const image of step.images || [])
        addImage(section, image, { alt: image.alt }, g, null, true);
      for (const id of step.image_ids || []) {
        const image = images.find((i) => assetID(i) === id);
        if (image) addImage(section, image, { alt: image.alt }, g, null, true);
      }
      parent.append(section);
    }
  } else if (presentation.blocks.length) {
    const outline = articleHeadingOutline(presentation.blocks, 3);
    for (const b of presentation.blocks) {
      if (b.type === "step") {
        const section = element("section", undefined, "procedure-step");
        section.append(element("span", `${b.number}.`, "step-number"));
        for (const part of b.parts || []) {
          if (part.type === "callout") renderBlocks(section, [part], imagesByID, g);
          else section.append(articleParagraph(part, g));
        }
        parent.append(section);
      } else renderBlocks(parent, [b], imagesByID, g, null, outline);
    }
  } else parent.append(element("p", "No readable content is available yet."));
}
function retryImage(img, images) {
  const found = images.find(
    (image) => image.status !== "unavailable" && assetID(image) === img.dataset.assetId,
  );
  const url = localImageURL(found?.url, location.origin, { authMode: session.state.mode });
  if (!url || img.src === url) return false;
  img.dataset.replacement = "1";
  img.src = url;
  figureWatches.get(img)?.arm();
  return true;
}
function showUnavailableImage(img) {
  const placeholder = element(
    "p",
    "Illustration unavailable. Refresh this article to try again.",
    "image-missing",
  );
  if (img.parentElement?.classList.contains("positioned-figure")) {
    const placement = img.parentElement;
    placement.before(placeholder);
    placement.classList.remove("positioned-figure");
    placement.style.removeProperty("aspect-ratio");
    for (const label of placement.querySelectorAll(".figure-label")) label.removeAttribute("style");
    img.remove();
  } else img.replaceWith(placeholder);
  img.dispatchEvent(new Event("figureunavailable"));
}
const articleDetailOrders = new WeakMap();
const articleDetailSequence = Symbol();
const structuredArticleHeaders = { "X-Workshop-Article-Projection": "document" };
function articleDetailOrder(g, id) {
  const current = articleDetailOrders.get(g.signal);
  if (current?.id === id) return current;
  const order = { id, issued: 0, accepted: null };
  articleDetailOrders.set(g.signal, order);
  return order;
}
async function requestArticleDetail(order, path, options = {}) {
  const sequence = ++order.issued;
  if ((options.method ?? "GET") === "GET")
    options = { ...options, headers: { ...structuredArticleHeaders, ...options.headers } };
  const response = await requestArticleJSON(path, options);
  return { ...response, [articleDetailSequence]: sequence };
}
function acceptArticleDetail(order, response) {
  if (!response?.data?.article || typeof response.data.article !== "object") return response;
  // Overlapping detail reads can arrive in either order. A late success can
  // use the newer accepted view without replaying an earlier snapshot.
  if (order.accepted?.[articleDetailSequence] > response[articleDetailSequence]) return order.accepted;
  const { article, configuration } = response.data;
  // Legacy details omit the configuration. When supplied, it must match the
  // purchased vehicle on initial load, during updates and on diagram renewal.
  if (article.id !== order.id || configuration &&
      (configuration.id !== vehicle?.id || configuration.region !== vehicle?.region))
    throw new Error("The article response does not match the selected vehicle.");
  order.accepted = response;
  return response;
}
function articleViewRevision(article) {
  return article.view_revision ||
    `${article.content_origin || "legacy"}:${article.source_revision_id || ""}:${article.canonical_revision_id || ""}`;
}
function renderArticle(article, g, { redraw = false, configuration, failedImage } = {}) {
  if (!g.current() || Object.hasOwn($("reader").dataset, "rechecking")) return;
  const revision = articleViewRevision(article);
  const sourceChanged = currentArticle?.id !== article.id ||
    currentArticle?.source_revision_id !== article.source_revision_id;
  const viewer = activeFigurePreview;
  if (viewer?.first) viewer.publication = null;
  let update;
  if (redraw || revision !== renderedRevision || sourceChanged) {
    const fragment = document.createDocumentFragment();
    const figures = (openDemo || session.state.mode === "firebase") && article.document?.blocks?.length ? [] : null;
    renderContent(fragment, article, g, figures);
    if (!g.current()) return;
    const publishingSameSource = !sourceChanged && uuid(article.source_revision_id) &&
      currentArticle?.content_origin === "source" && article.content_origin === "canonical";
    update = { fragment, figures, revision, publishingSameSource };
    if (publishingSameSource && viewer?.first && viewer.current(configuration) &&
        hasRetainedArticleRevision(article) && figures && deferredArticleFigures?.signal === g.signal) {
      // Keep zoom, pan and fullscreen only while every drawing reachable by
      // the viewer's arrows is still present in the authorized publication.
      const replacement = publishedFigureTarget(fragment, viewer.first);
      const available = new Map(figures.map(({ img, digest }) => [img.dataset.assetId, digest]));
      const retained = ({ img, digest }) => digest && available.get(img.dataset.assetId) === digest;
      if (replacement && deferredArticleFigures.figures.every(retained)) {
        viewer.publication = { article, configuration, update, replacement };
        return;
      }
    }
  }
  applyArticle(g, { article, configuration, update, failedImage });
}
function applyArticle(g, { article, configuration, update, failedImage }) {
  const processing = processingArticle(article);
  let jumpTarget, restoreReference = false;
  if (update) {
    const { fragment, figures, revision, publishingSameSource } = update;
    const loaded = publishingSameSource ? loadedArticleFigureURLs(deferredArticleFigures, g) : null;
    const focused = document.activeElement;
    const jump = publishingSameSource && publicationJumps.get(focused);
    if (jump && jump.readerSignal === g.signal && !jump.signal.aborted) {
      if (figurePlacements.has(focused)) jumpTarget = publishedFigureTarget(fragment, focused);
      else restoreReference = true;
    }
    deferredArticleFigures?.stopWatching?.();
    activePartRender?.abort();
    activeFigurePreview?.close();
    $("article-content").replaceChildren(fragment);
    linkFigureReferences($("article-content"), g, article.id);
    bindPartRenders($("article-content"), article, g);
    renderReaderSections(readerSectionHeadings());
    deferredArticleFigures = figures ? startArticleFigures(figures, g, loaded, { loadSecond: true }) : null;
    $("print-status").hidden = true;
    articleImageRefresh = null;
    renderedRevision = revision;
  } else if (deferredArticleFigures?.signal === g.signal && article.view_revision && configuration &&
      configuration.id === vehicle?.id && configuration.region === vehicle?.region) {
    // A verified detail can renew signed URLs without rebuilding this reader.
    refreshPendingFigures(deferredArticleFigures, indexRenderableImages(imageMap(article)), failedImage);
  }
  // A retained preview can outlive the job without changing its view revision.
  if (article.source_body_preview && (update || processing !== processingArticle(currentArticle))) {
    const message = processing ? pendingSourceImageText : unavailableImageText;
    for (const placeholder of $("article-content").querySelectorAll("[data-pending-source-image]")) {
      if (placeholder.textContent !== message) placeholder.textContent = message;
    }
  }
  currentArticle = article;
  const universal = article.content_origin === "canonical" && !article.source_body_preview && article.document?.universal_article;
  const heading = universal?.schema_version === "1.0" && typeof universal.title === "string" && universal.title.trim()
    ? universal.title.trim() : article.title;
  const title = displayArticleTitle(heading, article.component) || "Article";
  $("article-title").textContent = title;
  $("article-kind").textContent = article.service_schedule || "";
  showReaderVehicle();
  const readable = readableArticle(article);
  $("article-limits").hidden = !readable || (article.complete !== false && !article.source_body_preview);
  $("print").disabled = !readable;
  document.body.dataset.printable = String(readable);
  document.title = `${title} | AutoData`;
  if (jumpTarget) jumpToFigure(jumpTarget);
  else if (restoreReference) restoreArticleReference(article.id, g);
}
function showArticleReadStatus(id, article, timedOut = false) {
  if (!readableArticle(article)) {
    if (timedOut && processingArticle(article) && !openDemo &&
        ["queued", "fetching_source"].includes(article.processing.state)) {
      const queued = article.processing.state === "queued";
      status(queued ? "Your article is still queued. You can return to the list and check later."
        : "Your article is still being prepared. You can return to the list and check later.", {
        retry: () => openArticle(id, null, { preferRetained: true }),
        retryText: "Check status",
      });
      return;
    }
    const message = timedOut
      ? "This article is taking longer to load. Try again."
      : "This article is currently unavailable.";
    status(message, { retry: () => openArticle(id) });
    return;
  }
  const canRefresh = !openDemo && session.state.mode === "firebase" &&
    !readyReprojectedSource(article) && (timedOut || article.content_origin === "source");
  status("Article ready.", {
    complete: true,
    announceOnly: !canRefresh,
    retry: canRefresh ? () => openArticle(id, null, { refreshOnly: true }) : null,
    retryText: "Check for an update",
  });
}
async function loadArticle(id, g, options) {
  if ((!openDemo && !session.state.authenticated) || !g.current()) return;
  const order = articleDetailOrder(options?.readerGeneration ?? g, id);
  order.loading = g;
  try {
    return await loadArticleView(id, g, order, options);
  } catch (error) {
    const terminal = error.status === 409 && error.retryable === false &&
      ["CATALOG_PROCESSING_FAILED", "CATALOG_REVIEW_REQUIRED"].includes(error.code);
    if (!terminal) throw error;
    if (!g.current()) return;
    // Preparing the same terminal job again cannot restart it.
    if (readableArticle(currentArticle)) {
      status("An updated version is unavailable. You can keep reading this article.", { complete: true });
    } else {
      if (!currentArticle && !options?.indexedArticle?.title?.trim() && !options?.referenceTitle?.trim()) {
        clearUnavailableArticle();
        showReaderVehicle();
      }
      status("This article is unavailable. Choose another title from the list.", { error: true });
    }
    return true;
  } finally {
    if (order.loading === g) order.loading = false;
  }
}
function canReturnToRelatedArticle(id) {
  if (!uuid(id) || !uuid(history.state?.workshopRelatedFrom) || history.state.workshopRelatedFrom === id ||
      (!openDemo && !session.state.authenticated)) return false;
  const params = new URLSearchParams(location.search);
  return params.get("article") === id && params.get("configuration") === vehicle?.id &&
    params.get("region") === vehicle?.region;
}
async function loadArticleView(id, g, order, {
  savedLink = false, refreshOnly = false, preferRetained = false, verifiedDetail = null,
  initialDemoDetail = null, indexedArticle = null, initialRetainedReader = null,
  referenceTitle = "", readerGeneration = g,
} = {}) {
  const sameArticle = currentArticle?.id === id;
  let refreshVisibleArticle = sameArticle && !$("reader").hidden && readableArticle(currentArticle);
  const heading = $("article-title");
  if (!refreshVisibleArticle) resetReaderContent();
  if (!sameArticle) {
    const indexedTitle = indexedArticle?.id === id && typeof indexedArticle.title === "string"
      ? displayArticleTitle(indexedArticle.title.trim(), indexedArticle.component) : "";
    const title = indexedTitle || referenceTitle.trim();
    heading.textContent = title || "Opening article…";
    document.title = title ? `${title} | AutoData` : "AutoData — The workshop reference";
    showReaderVehicle();
  }
  const backRelated = $("back-related");
  backRelated.hidden = !canReturnToRelatedArticle(id);
  backRelated.disabled = false;
  show("reader");
  stage("article");
  if (!verifiedDetail) {
    if (refreshVisibleArticle) status("Checking for an article update…", { cancelable: true });
    else {
      status("Opening article…", { busy: true });
      heading.focus();
    }
  }
  let readerAlignment = sameArticle ? null : new AbortController();
  if (readerAlignment) {
    const controller = readerAlignment;
    const signal = AbortSignal.any([g.signal, controller.signal]);
    cancelOnReaderInput(() => controller.abort(), signal);
  }
  const selected = vehicle;
  const matchesConfiguration = (configuration) =>
    configuration?.id === selected.id && configuration?.region === selected.region;
  const detailPath = articleRequestPath(id);
  const savedDemo = openDemo && savedLink;
  const preferPreviewSourceCheck = !openDemo && session.state.mode === "firebase";
  const readOptions = {
    signal: g.signal, preferShortPublicationCheck: true, preferPreviewSourceCheck,
    ...(savedDemo && { headers: { Prefer: "workshop-short-publication-check, workshop-demo-fitment" } }),
  };
  const readInitialDetail = async () => {
    if (openDemo && (savedDemo || indexedArticle?.id === id) && initialDemoDetail?.path === detailPath) {
      const reply = await initialDemoDetail.response;
      g.signal.throwIfAborted();
      if (reply) {
        const directDemo = savedDemo && location.origin === "https://autodata.cars.tk"
          ? new URL(detailPath + "&fitment=1", "https://autodata.curtis.click") : null;
        const response = await requestArticleDetail(order, detailPath, {
          ...readOptions, fetcher: async (_path, request) => directDemo
            ? recoverSavedDemoBody(reply, directDemo, { configuration: selected, articleId: id, signal: request.signal })
            : reply,
        }).catch((error) => {
          g.signal.throwIfAborted();
          if (error.status === 0) return null;
          throw error;
        });
        if (savedDemo && response) return response;
        // Publication may have changed while the index and detail were in flight.
        const article = response?.data?.article;
        if (response?.status === 200 && article?.id === id && readableArticle(article) &&
            (article.source_revision_id ?? null) === (indexedArticle.source_revision_id ?? null) &&
            (article.canonical_revision_id ?? null) === (indexedArticle.canonical_revision_id ?? null)) return response;
      }
    }
    return requestArticleDetail(order, detailPath, readOptions);
  };
  const deniesArticle = (status) => [401, 403, 404, 410].includes(status);
  const showSavedConfiguration = (configuration) => {
    vehicle = configuration;
    access = "owned";
    renderPurchase();
  };
  let retained = null;
  const olderThanRetained = (response) =>
    retained && retained[articleDetailSequence] > response[articleDetailSequence];
  const handleReadError = (error) => {
    if (g.current() && (retained && deniesArticle(error.status) ||
        error.status === 404 && error.code === "CATALOG_NOT_FOUND"))
      clearUnavailableArticle();
    throw error;
  };
  let retainedReadStartedAt;
  let pendingRetainedRead, retainedSession;
  const pendingRequest = indexedArticle?.availability === "pending" && indexedArticle.content_status === "list_only" &&
    !indexedArticle.source_revision_id && !indexedArticle.canonical_revision_id;
  const readFirst = preferRetained || (indexedArticle?.id === id && (hasSupplierPreview(indexedArticle) || pendingRequest));
  if ((readFirst || initialRetainedReader) && !verifiedDetail && !refreshOnly && !openDemo &&
      session.state.mode === "firebase" && (savedLink || access === "owned") &&
      validScope({ configuration_id: selected.id, region: selected.region })) {
    // A saved route can already have a body authorized for the restored session.
    const startedAt = performance.now();
    try {
      let response;
      if (initialRetainedReader) {
        retainedSession = session.state.csrf;
        const sequence = ++order.issued;
        const verifyRetained = async (early) => {
          if (!early || !g.current() || !session.state.authenticated) return null;
          if (early.failure) return session.state.csrf === retainedSession ? early : null;
          const sameSession = await matchesRetainedReaderSession(early, retainedSession);
          if (sameSession && g.current() && session.state.authenticated && session.state.csrf === retainedSession &&
              early.data?.article?.id === id && matchesConfiguration(early.data?.configuration) &&
              hasRetainedArticleRevision(early.data.article) && !early.data.article.source_body_preview &&
              readableArticle(early.data.article))
            return { ...early, [articleDetailSequence]: sequence };
          return null;
        };
        const early = await initialRetainedReader((pending) => {
          pendingRetainedRead = pending.then(verifyRetained).catch(() => null);
        });
        response = await verifyRetained(early);
        if (!g.current() || !session.state.authenticated) return;
        if (response?.failure) throw response.failure;
      }
      if (!response && readFirst) response = await requestArticleDetail(order, detailPath, readOptions);
      if (response) {
        const article = response.data?.article;
        if (article?.id !== id || !matchesConfiguration(response.data?.configuration))
          throw new Error("The article response does not match the selected vehicle.");
        if (response.status === 200 && readableArticle(article) ||
            response.status === 202 && processingArticle(article)) {
          verifiedDetail = response;
          retainedReadStartedAt = startedAt;
        }
      }
    } catch (error) {
      if (!g.current()) return;
      if (savedLink && error.status === 404) return false;
      const unavailable = error.status === 503 && error.retryable === true &&
        ["CATALOG_SOURCE_UNAVAILABLE", "CATALOG_UNAVAILABLE"].includes(error.code);
      const transport = error.status === 0 && error.code === "NETWORK_UNAVAILABLE";
      const gateway = [502, 503, 504].includes(error.status) && error.code === "HTTP_ERROR" && !error.retryAfterSeconds;
      if (!unavailable && !transport && !gateway) handleReadError(error);
    }
    if (!g.current()) return;
  }
  const prepare = !verifiedDetail && !refreshOnly && !openDemo && session.state.mode !== "local";
  let readingStatus = "Opening article…";
  let captureJob;
  const updateReader = (response, early = false) => {
    if (!g.current() || Object.hasOwn($("reader").dataset, "rechecking")) return;
    const article = response.data.article;
    const readable = readableArticle(article);
    if (retained && (!readable || olderThanRetained(response))) return;
    const phase = article.processing?.state;
    if (prepare && article.id === id && !article.source_revision_id &&
        (phase === "queued" || phase === "fetching_source") && article.processing.job_id)
      captureJob = article.processing.job_id;
    // Keep a live reader's controls, zoom and decoded images. A failed drawing
    // replaced by a placeholder needs a new element even on the same revision.
    const redraw = refreshVisibleArticle && !verifiedDetail &&
      (readerGeneration === g || deferredArticleFigures?.figures.some(({ img }) => !img.isConnected));
    renderArticle(article, readerGeneration, { redraw, configuration: response.data.configuration });
    rememberIndexArticleReadiness(response, readerGeneration);
    rememberRetainedReader(response);
    refreshVisibleArticle = false;
    if (readerAlignment && readable) {
      const controller = readerAlignment;
      readerAlignment = null;
      requestAnimationFrame(() => {
        if (controller.signal.aborted) return;
        if (!g.current() || document.activeElement !== heading) return controller.abort();
        if (restoreArticleReference(id, g)) return controller.abort();
        const hasFragment = location.hash && new URLSearchParams(location.search).get("article") === id;
        const figure = hasFragment && figureFromFragment($("article-content"), location.hash);
        // A text preview can arrive before the linked drawing. Keep the
        // original input guard until it arrives or the reader moves on.
        if (hasFragment && !figure && currentArticle?.source_body_preview && processingArticle(currentArticle)) {
          readerAlignment = controller;
          return;
        }
        controller.abort();
        const pastHeading = heading.getBoundingClientRect().bottom <= 0;
        if (figure) return jumpToFigure(figure, { preservePosition: pastHeading });
        if (!pastHeading) $("reader").scrollIntoView({ behavior: "instant", block: "start" });
      });
    }
    if (paidOrder && article.id === id && readable &&
        paidOrder.configuration_id === selected.id && paidOrder.region === selected.region)
      completePaidOrder(paidOrder.id);
    if (!early && !processingArticle(article)) return;
    let message = readable ? "Article ready." : "Opening article…";
    if (!readable && !openDemo && response.status === 202) {
      if (phase === "queued") message = "Article requested. You can return to the list while you wait.";
      else if (phase === "fetching_source") message = "Preparing your article…";
    }
    if (message === readingStatus) return;
    readingStatus = message;
    status(message, readable ? { complete: true, cancelable: true } : { busy: true });
  };
  const canCheckRetained = prepare && session.state.mode === "firebase" &&
    validScope({ configuration_id: selected.id, region: selected.region });
  const earlyCheck = canCheckRetained && !refreshVisibleArticle ? new AbortController() : null;
  const earlySignal = earlyCheck && AbortSignal.any([g.signal, earlyCheck.signal]);
  let preparing = prepare;
  let keepEarlyRead = false;
  let initialReadStartedAt = retainedReadStartedAt ?? performance.now();
  let detailRead, detailStartedAt, detailPending = false;
  const pendingDetail = (response) => response?.status === 202 &&
    response.data?.article?.id === id && matchesConfiguration(response.data.configuration) &&
    processingArticle(response.data.article);
  const recoverDetail = (signal, preferEarlySourceCheck = false) => {
    if (!detailRead) {
      detailStartedAt = performance.now();
      detailPending = true;
      detailRead = requestArticleDetail(order, detailPath, {
        ...readOptions, signal, preferShortSourceCheck: true, preferEarlySourceCheck,
      })
        .catch((error) => {
          g.signal.throwIfAborted();
          if (deniesArticle(error.status)) throw error;
          return null;
        }).finally(() => { detailPending = false; });
    }
    return detailRead;
  };
  const primary = (verifiedDetail ? Promise.resolve(verifiedDetail) : prepare
    ? requestArticleDetail(order, articleRequestPath(id, "/prepare"), {
        ...readOptions,
        method: "POST",
        body: {},
        preferShortSourceCheck: true,
        reportBodyNetworkError: true,
        onResponseStatus(status) {
          if ((status === 200 || status === 202) && !detailRead || deniesArticle(status)) earlyCheck?.abort();
        },
        headers: { "X-CSRF-Token": session.state.csrf },
      })
    : readInitialDetail()).then((response) => {
      preparing = false;
      keepEarlyRead = Boolean(earlySignal && detailPending && pendingDetail(response));
      return response;
    }, async (error) => {
      const recover = preparing && g.current();
      preparing = false;
      const transport = error.status === 0 && error.code === "NETWORK_UNAVAILABLE";
      const catalogUnavailable = error.status === 503 && error.retryable === true &&
        ["CATALOG_SCHEDULING_UNAVAILABLE", "CATALOG_UNAVAILABLE"].includes(error.code);
      const gatewayUnavailable = [502, 503, 504].includes(error.status) &&
        error.code === "HTTP_ERROR" && !error.retryAfterSeconds;
      const prepareUnavailable = catalogUnavailable || gatewayUnavailable;
      if (recover && (transport || canCheckRetained && prepareUnavailable)) {
        // Reuse a check already in flight. Prepare may have committed despite the failure.
        const exact = Boolean(detailRead) || prepareUnavailable || savedLink;
        const recovered = await recoverDetail(g.signal);
        initialReadStartedAt = detailStartedAt;
        if (!g.current()) return null;
        const article = recovered?.data?.article;
        const configuration = recovered?.data?.configuration;
        if (article?.id === id && (matchesConfiguration(configuration) || !exact && !configuration) &&
            (recovered.status === 200 && readableArticle(article) ||
             recovered.status === 202 && processingArticle(article))) {
          return error.retryAfterSeconds > (recovered.retryAfterSeconds ?? 0)
            ? { ...recovered, retryAfterSeconds: error.retryAfterSeconds }
            : recovered;
        }
      }
      const demoWithoutBody = savedDemo && ["CATALOG_SOURCE_UNAVAILABLE", "CATALOG_REVIEW_REQUIRED",
        "CATALOG_PROCESSING_FAILED"].includes(error.code);
      if ((savedLink && error.status === 404) || demoWithoutBody) {
        if (retained && g.current()) clearUnavailableArticle();
        return null;
      }
      throw error;
    });
  // A fast prepare still supplies the first view. Only a slow, in-flight
  // prepare can start an optional exact read. Reuse the saved route's
  // authorized read when it completes before another request is due.
  const retainedPrepareDelayMs = 250;
  const retainedReadDelay = earlySignal && delay(retainedPrepareDelayMs, earlySignal).then(() => null);
  const retainedReadTrigger = retainedReadDelay && (pendingRetainedRead
    ? Promise.race([retainedReadDelay, pendingRetainedRead.then(response =>
        response?.status === 200 || response?.failure ? response : retainedReadDelay)])
    : retainedReadDelay);
  const earlyRead = retainedReadTrigger && retainedReadTrigger.then(async (savedResponse) => {
    if (!preparing || !g.current() || earlySignal.aborted) return;
    if (savedResponse && (savedResponse.failure || !session.state.authenticated ||
        session.state.csrf !== retainedSession)) return;
    const response = savedResponse ?? await recoverDetail(earlySignal, true);
    if ((!preparing && !keepEarlyRead) || !g.current() || earlySignal.aborted) return;
    if (pendingDetail(response)) return response;
    const article = response?.data?.article;
    const configuration = response?.data?.configuration;
    if (response?.status !== 200 || !matchesConfiguration(configuration) ||
        article?.id !== id || !readableArticle(article)) return;
    if (order.accepted?.[articleDetailSequence] > response[articleDetailSequence]) return;
    retained = response;
    if (savedLink) showSavedConfiguration(configuration);
    updateReader(response, true);
    return response;
  }, () => {});
  const first = await (earlyRead ? Promise.race([primary, earlyRead.then(() => primary)]) : primary)
    .catch(handleReadError)
    .finally(() => {
      preparing = false;
      if (!keepEarlyRead) earlyCheck?.abort();
    });
  if (!g.current()) return;
  if (savedLink) {
    const configuration = first?.data?.configuration;
    const unconfirmedDemo = savedDemo && (first?.status !== 200 || first.data?.article?.id !== id ||
      !readableArticle(first.data.article));
    if (!matchesConfiguration(configuration) || unconfirmedDemo) {
      if (retained) clearUnavailableArticle();
      return false;
    }
    showSavedConfiguration(configuration);
  }
  let initial = first;
  let reuseEarlyRead = keepEarlyRead;
  const polling = readArticle(
    async (options) => {
      if (initial) {
        const value = initial;
        initial = null;
        return value;
      }
      if (reuseEarlyRead) {
        reuseEarlyRead = false;
        // Use the in-flight read at the next scheduled slot within its time budget.
        const wait = Math.min(retainedPrepareDelayMs, Math.floor(options.timeout / 2));
        if (wait > 0) {
          const startedAt = performance.now();
          const response = await Promise.race([earlyRead, delay(wait, earlySignal).then(() => null)]);
          if (response) return response;
          const elapsed = Math.ceil(performance.now() - startedAt);
          options = { ...options, timeout: Math.max(1, options.timeout - elapsed),
            readableBodyTimeout: options.readableBodyTimeout && Math.max(1, options.readableBodyTimeout - elapsed) };
        }
      }
      return requestArticleDetail(order, detailPath, { ...options, preferPreviewSourceCheck });
    },
    {
      signal: keepEarlyRead ? earlySignal : g.signal,
      initialReadStartedAt,
      selectResponse(response) {
        // An older prepare can confirm an active job without replacing the retained view.
        const keepRetained = olderThanRetained(response) && !processingArticle(response.data?.article);
        return acceptArticleDetail(order, keepRetained ? retained : response);
      },
      onUpdate: updateReader,
    },
  );
  const result = await (keepEarlyRead ? Promise.race([polling, earlyRead.then(() => polling)]) : polling)
    .catch(handleReadError)
    .finally(() => earlyCheck?.abort());
  if (!g.current()) return;
  const reader = $("reader");
  if (Object.hasOwn(reader.dataset, "rechecking")) return true;
  const article = retained ? activeFigurePreview?.publication?.article ?? currentArticle : result.data?.article;
  showArticleReadStatus(id, article, result.timedOut);
  if (result.timedOut || currentArticle !== article || !awaitingArticleRewrite(article) ||
      !article.processing.job_id ||
      result.retryAfterSeconds > 0 || article.processing.retry_after_seconds > 0) return true;
  const observedCapture = captureJob === article.processing.job_id;
  const savedOwnedSource = savedLink && !openDemo && session.state.mode === "firebase" &&
    session.state.authenticated && article.id === id && matchesConfiguration(result.data?.configuration);
  if (!observedCapture && !savedOwnedSource) return true;

  // A saved reader can reopen the stored source just before its rewrite publishes.
  const sourceStillOpen = () =>
    g.current() && currentArticle === article && !Object.hasOwn(reader.dataset, "rechecking");
  const matchesOpenSource = (response) => response?.status === 200 &&
    matchesConfiguration(response.data?.configuration) && response.data.article?.id === id &&
    response.data.article.source_revision_id === article.source_revision_id && readableArticle(response.data.article);
  const handlePublicationError = (error) => {
    if (sourceStillOpen() && deniesArticle(error.status)) {
      clearUnavailableArticle();
      throw error;
    }
    return null;
  };
  await delay(500, g.signal);
  if (!sourceStillOpen()) return true;
  let checked = await requestArticleDetail(order, detailPath, { ...readOptions, timeout: 2000 })
    .catch(handlePublicationError);
  const active = checked?.data?.article;
  if (sourceStillOpen() && matchesOpenSource(checked) && active.content_origin === "source" &&
      active.processing?.job_id &&
      ["normalizing", "rewriting", "validating", "publishing"].includes(active.processing.state)) {
    // The queued source now has an active rewrite. Follow its usual cadence
    // while keeping the current article open.
    let initial = checked;
    checked = await readArticle(async (options) => {
      if (!sourceStillOpen()) throw new DOMException("The open article changed.", "AbortError");
      const response = initial ?? await requestArticleDetail(order, detailPath, { ...readOptions, ...options });
      initial = null;
      if (!response.publicationStatus && !matchesOpenSource(response))
        throw new DOMException("The publication check changed source.", "AbortError");
      return response;
    }, { signal: g.signal, followingStoredRewrite: true }).catch(handlePublicationError);
  }
  if (!sourceStillOpen() || !matchesOpenSource(checked)) return true;
  const updated = checked.data.article;
  const published = updated.content_origin === "canonical" && updated.canonical_revision_id;
  const terminalSource = updated.content_origin === "source" && !processingArticle(updated) &&
    !awaitingArticleRewrite(updated) && ["needs_review", "failed"].includes(updated.processing?.state);
  if ((published || terminalSource) && acceptArticleDetail(order, checked) === checked) {
    updateReader(checked);
    showArticleReadStatus(id, updated);
  }
  return true;
}
function openArticle(id, indexLink = null, {
  refreshOnly = false, preferRetained = false, referenceTitle = "", referenceFigure = "",
} = {}) {
  if (refreshOnly && currentArticle?.id === id && readableArticle(currentArticle) &&
      !$("reader").hidden && viewGeneration?.current())
    return refreshOpenArticle(id, viewGeneration);
  const indexURL = location.href;
  const params = (indexLink || referenceTitle) && new URL(indexURL).searchParams;
  const sameVehicle = params && params.get("configuration") === vehicle?.id && params.get("region") === vehicle?.region;
  const previousArticle = referenceTitle && sameVehicle && uuid(currentArticle?.id) &&
    currentArticle.id !== id && params.get("article") === currentArticle.id ? currentArticle.id : "";
  let indexRow = previousArticle && readerIndexRow();
  const relatedIndex = indexRow?.marker && indexRow.marker === articleIndexHistorySession?.marker &&
    !openDemo && session.state.mode === "firebase" && session.state.csrf && access === "owned" && viewGeneration?.current();
  if (relatedIndex && articleIndexOrigin?.readerURL === indexURL && canReuseArticleIndex(articleIndexOrigin))
    applyIndexArticleReadiness(articleIndexOrigin);
  const indexedArticle = (indexLink || relatedIndex) && (searchItems?.find((item) => item.id === id) ||
    articles.find((item) => item.id === id));
  if (relatedIndex && indexedArticle) preferRetained = hasRetainedArticleRevision(indexedArticle);
  const indexOrigin = indexLink && sameVehicle && !params.has("article") && !params.has("order") &&
    access === "owned" && (openDemo || session.state.authenticated && session.state.csrf)
    ? { indexURL, indexLink, paged: Boolean(indexPage && !params.has("q")) }
    : null;
  if (indexOrigin && !indexOrigin.paged) rememberArticlePosition(id);
  if (indexOrigin?.paged && uuid(id)) {
    // Keep only a navigation hint for this tab's current session. The index
    // request still revalidates the grant and locates the article's current page.
    const marker = articleNavigationSession()?.marker;
    if (marker)
      history.replaceState({ ...history.state, workshopArticleIndex: { marker, indexURL, articleID: id } }, "");
  }
  if (indexOrigin || (previousArticle && !indexRow))
    indexRow = { articleID: indexOrigin ? id : previousArticle, marker: articleIndexHistorySession?.marker };
  updateURL({ article: id, previousArticle, indexRow, referenceFigure });
  if (indexURL !== location.href) {
    // A linked reader can refresh its own row without changing the original Back destination.
    articleIndexOrigin = indexOrigin || (relatedIndex && indexedArticle)
      ? { ...indexOrigin, readerURL: location.href, articleID: id, configuration: scope(), csrf: session.state.csrf }
      : null;
  }
  operation(
    (g) => {
      if (articleIndexOrigin && articleIndexOrigin.readerURL === location.href)
        articleIndexOrigin.generation = g;
      return loadArticle(id, g, { refreshOnly, preferRetained, indexedArticle, referenceTitle });
    },
    () => openArticle(id, null, { refreshOnly, preferRetained, referenceTitle, referenceFigure }),
  );
}
async function refreshOpenArticle(id, readerGeneration) {
  // A refresh belongs to the existing reader. Canceling or replacing the
  // request must leave its links, image listeners and Back destination alive.
  const order = articleDetailOrder(readerGeneration, id);
  order.refresh?.abort();
  const refresh = new AbortController();
  order.refresh = refresh;
  const signal = AbortSignal.any([readerGeneration.signal, refresh.signal]);
  const selected = scope();
  const csrf = session.state.csrf;
  try {
    await operation(
      g => loadArticle(id, g, { refreshOnly: true, readerGeneration }),
      () => openArticle(id, null, { refreshOnly: true }),
      { signal, current: () => !signal.aborted && readerGeneration.current() &&
        session.state.authenticated && session.state.csrf === csrf && sameScope(scope(), selected) },
    );
  } finally {
    if (order.refresh === refresh) order.refresh = null;
  }
}
function recentMediaURLs(issuedAt, now) {
  return issuedAt <= now && now - issuedAt < 30_000;
}

function refreshPendingFigures(view, images, failed = null) {
  const now = Date.now();
  if (recentMediaURLs(view.imagesRefreshedAt, now)) return false;
  // Routine checks refresh only the queue. Restart other pending transfers
  // only when a failed drawing indicates the earlier URLs may have expired.
  const pending = view.figures.filter(({ img }) => "figurePending" in img.dataset && !img.dataset.rasterFallback &&
    img !== failed && (figureWatches.get(img)?.queuedURL || failed && !img.complete));
  if (!pending.length) return false;
  // Lazy figures may make their first request after the earlier signed URLs
  // have expired. Leave downloaded figures in place and use the fresh read.
  view.imagesRefreshedAt = now;
  for (const { img } of pending) {
    const url = localImageURL(images.get(img.dataset.assetId)?.url, location.origin, { authMode: session.state.mode });
    const watch = figureWatches.get(img);
    if (!url || (watch?.queuedURL || img.src) === url) continue;
    issuedFigureURLs.delete(img);
    delete img.dataset.replacement;
    if (watch?.queuedURL) watch.queuedURL = url;
    else img.src = url;
    watch?.arm();
  }
  return true;
}

function recentImageRefresh(previous, refresh, preemptive) {
  const startedAt = Date.now();
  // Offscreen figures may first load long after the previous renewal's signed URLs have expired.
  return previous && recentMediaURLs(previous.startedAt, startedAt)
    ? previous : { startedAt, preemptive, images: refresh() };
}
async function renewMedia(g, failed, cause = "error") {
  if (!g.current() || !currentArticle || !failed.isConnected) return;
  const preemptive = cause === "expiry";
  if (failed.dataset.replacement === "1") {
    if (!preemptive) showUnavailableImage(failed);
    return;
  }
  const attemptedURL = failed.src;
  const revision = renderedRevision;
  const id = currentArticle.id;
  const detailPath = articleRequestPath(id);
  const sameArticle = () => g.current() && currentArticle?.id === id && articleRequestPath(id) === detailPath;
  const visible = () => sameArticle() && failed.isConnected;
  const current = () => visible() && renderedRevision === revision;
  const refresh = async () => {
    try {
      const figures = deferredArticleFigures;
      const order = articleDetailOrder(g, id);
      const canRefreshView = (openDemo || session.state.mode === "firebase") && Boolean(currentArticle.view_revision) &&
        order.accepted?.data?.article?.view_revision === revision && !processingArticle(currentArticle);
      const options = { signal: g.signal };
      let response = await requestArticleDetail(order, detailPath, canRefreshView
        ? { ...options, headers: { "X-Workshop-Article-Media-View": revision } } : options);
      if (!current()) return [];
      if (response.data.media_refresh !== undefined) {
        const media = response.data.media_refresh;
        const configuration = response.data.configuration;
        const images = indexRenderableImages(media?.images);
        if (canRefreshView && response.status === 200 && response.data.version === "v1" &&
            media?.article_id === id && media.view_revision === revision &&
            configuration?.id === vehicle.id && configuration.region === vehicle.region &&
            localImageURL(images.get(failed.dataset.assetId)?.url, location.origin, { authMode: session.state.mode })) {
          if (order.accepted[articleDetailSequence] > response[articleDetailSequence])
            return imageMap(order.accepted.data.article);
          // Only a full reply can supersede an in-flight article update.
          if (figures && deferredArticleFigures === figures) refreshPendingFigures(figures, images, failed);
          return media.images;
        }
        response = await requestArticleDetail(order, detailPath, options);
        if (!current() || !response.data.article) return [];
      }
      const article = response.data.article;
      if (acceptArticleDetail(order, response) === response) {
        renderArticle(article, g, { configuration: response.data.configuration, failedImage: failed });
        return imageMap(article);
      }
      // An earlier response can renew the same projection's capabilities.
      return imageMap(article.id === id && articleViewRevision(article) === renderedRevision ? article : currentArticle);
    } catch (error) {
      if (!sameArticle()) return [];
      if ([401, 403, 410].includes(error.status)) {
        invalidate();
        show("welcome");
        status(error.message || "This article is currently unavailable.", { error: true });
      } else if (error.status === 404 && error.code === "CATALOG_NOT_FOUND") {
        // Cancel any concurrent read of the article that just became unavailable.
        navigation.clear();
        clearUnavailableArticle();
        status(error.message, { error: true });
      }
      return [];
    }
  };
  // Coalesce a burst of failed figures while keeping later scrolls eligible for a fresh read.
  const pending = recentImageRefresh(articleImageRefresh, refresh, preemptive);
  articleImageRefresh = pending;
  const images = await pending.images;
  if (!current() || failed.dataset.replacement === "1" || failed.src !== attemptedURL ||
      cause !== "error" && failed.complete && failed.naturalWidth) return;
  if (retryImage(failed, images)) return;
  if (pending.preemptive) {
    // An image error may have joined this renewal before its failure arrived.
    if (articleImageRefresh === pending) articleImageRefresh = null;
    if (!preemptive) return renewMedia(g, failed, cause);
    return;
  }
  if (!preemptive) showUnavailableImage(failed);
}
async function library(g, append = false, {
  focusOnShow = false, initialAccountCheck = null, restorePrevious = false, pageSize = 20,
  initialPage = null, position = null,
} = {}) {
  if (!append) $("purchase").hidden = true;
  const accountCheck = initialAccountCheck ?? sessionRequest;
  if (accountCheck) {
    status("Checking your account…", { busy: true });
    const bundled = await accountCheck;
    if (!g.current()) return;
    if (!append) initialPage = bundled;
  }
  if (append && (!libraryCursor || libraryPageRequest)) return;
  if (!append) {
    clearReader();
    clearLibrary();
  }
  if (!session.state.authenticated) {
    show("welcome");
    status("Sign in to open My vehicles.");
    return;
  }
  show("library");
  status(append ? "Loading more vehicles…" : "Opening My vehicles…", { busy: true });
  const cursor = append ? libraryCursor : null;
  const previous = append ? null : position ?? (restorePrevious ? history.state?.workshopLibrary : null);
  const restoreCount = Number.isSafeInteger(previous?.visible) && previous.visible > 0 ? previous.visible : 0;
  const limit = Math.min(50, Math.max(pageSize, restoreCount));
  const more = $("library-more");
  const request = validLibrary(initialPage) ? Promise.resolve(initialPage) : requestJSON(
    `/v1/workshop/library?limit=${limit}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
    { signal: g.signal, headers: { Prefer: "workshop-library-catalog-empty" } },
  );
  libraryPageRequest = request;
  if (append) more.setAttribute("aria-disabled", "true");
  let data;
  try {
    data = await request;
  } finally {
    if (libraryPageRequest === request) {
      libraryPageRequest = null;
      if (append) more.removeAttribute("aria-disabled");
    }
  }
  if (!g.current()) return;
  if (!validLibrary(data))
    throw new Error("My vehicles is temporarily unavailable.");
  libraryCursor = data.next_cursor || null;
  const list = $("library-items");
  let firstHeading;
  for (const item of data.items) {
    const li = element("li");
    li.dataset.libraryItemId = item.library_item_id;
    const heading = element("h3", `${item.label} / ${item.region}`);
    firstHeading ??= heading;
    const catalogUnavailable = item.catalog_available === false;
    let summary = {
      paid: "Owned, ready to open",
      preparing: "Preparing articles",
      viewable: "Articles available",
      revoked: "Access revoked. Contact support.",
    }[item.access_state];
    if (catalogUnavailable) {
      summary = "Owned. Service information is currently unavailable.";
    } else if (item.catalog_empty) {
      summary = "Owned. No articles are currently available for this vehicle.";
    } else if (item.access_state === "viewable" && item.content_error_code) {
      summary = "Articles available. Some service information may be missing.";
    } else if (item.access_state === "preparing") {
      if (item.content_error_code === "CATALOG_PREPARATION_REVIEW") {
        summary = "Some articles are currently unavailable.";
      } else if (["CATALOG_PREPARATION_UNAVAILABLE", "CATALOG_SOURCE_UNAVAILABLE"].includes(item.content_error_code)) {
        summary = "Articles are temporarily unavailable.";
      }
    }
    li.append(heading, element("p", summary));
    if (item.access_state !== "revoked" && !catalogUnavailable) {
      const button = element("button", item.catalog_empty ? "Check article availability" : "Open articles");
      button.type = "button";
      button.addEventListener("click", () => {
        // Keep only the position. A return fetches the Library with current authorization.
        history.replaceState({
          ...history.state, workshopLibrary: { visible: list.children.length, selected: item.library_item_id },
        }, "");
        // A library item is an exact configuration/region route. A previous
        // browse hierarchy can belong to a different vehicle and must be cleared.
        for (const name of names) populate(name, []);
        $("search").value = "";
        articleCategory = "";
        vehicle = {
          id: item.configuration_id,
          region: item.region,
          engine: item.label,
        };
        quote = null;
        updateURL();
        show("welcome");
        const openIndex = () => operation(
          (g) => selectVehicle(g, "", { quoteMode: "if-needed", focusOnShow: true }), openIndex,
        );
        void openIndex();
      });
      li.append(button);
    }
    list.append(li);
  }
  const moveFocus = append && document.activeElement === more;
  more.hidden = !libraryCursor;
  if (moveFocus) {
    const target = firstHeading || (more.hidden ? $("library-title") : null);
    if (target) {
      target.setAttribute("tabindex", "-1");
      target.focus();
    }
  }
  $("library-message").textContent = list.children.length
    ? ""
    : "No vehicles purchased yet. Browse to choose a vehicle.";
  if (restoreCount) {
    while (g.current() && libraryCursor && list.children.length < restoreCount) {
      const loaded = list.children.length;
      await library(g, true, { pageSize: restoreCount - loaded });
      if (list.children.length === loaded) break;
    }
    if (!g.current()) return;
    focusLibraryItem(previous.selected);
  }
  if (!append && focusOnShow) {
    const title = $("library-title");
    title.focus({ preventScroll: true });
    title.scrollIntoView({ behavior: "instant", block: "start" });
  }
  status("My vehicles ready.", { complete: true, announceOnly: true });
}
function focusLibraryItem(id, preferButton = false) {
  if (!id) return false;
  const card = Array.from($("library-items").children).find(item => item.dataset.libraryItemId === id);
  const target = (preferButton && card?.querySelector("button")) || card?.firstElementChild;
  if (!target) return false;
  if (target.tagName === "H3") target.tabIndex = -1;
  target.focus({ preventScroll: true });
  target.scrollIntoView({ behavior: "instant", block: "nearest" });
  return true;
}
function loadMoreLibrary() {
  if (!libraryCursor || libraryPageRequest) return;
  return operation((g) => library(g, true), loadMoreLibrary);
}
function clearReader() {
  resetReaderContent();
  $("reader").hidden = true;
}
async function checkOrder(g, id, { earlyCheckoutCheck = false, returnedCheckout, resumeCheckoutFor } = {}) {
  if (paidOrder?.id !== id) paidOrder = null;
  if (unconfirmedOrder?.id !== id) unconfirmedOrder = null;
  currentOrder = id;
  $("check-order").hidden = false;
  status("Checking payment status…", { busy: true });
  const paidStatusUnavailable = "Payment was received, but order status is unavailable. Check payment status again or contact support; do not pay again.";
  const matchesSelection = (order) => order?.id === id &&
    vehicle?.id === order.configuration_id && vehicle?.region === order.region;
  let statusUnavailable = false;
  const rememberUnconfirmed = (order) => {
    const unresolved = ["creating", "open", "processing", "reconciliation_required"];
    if (unresolved.includes(order.state)) {
      unconfirmedOrder = {
        id, configuration_id: order.configuration_id, region: order.region,
        state: order.state,
        resumeUntil: resumableCheckoutURL(order) ? Date.parse(order.provider_expires_at) : 0,
      };
      selectOrderVehicle(order);
      renderPurchase();
    } else if (["paid", "expired", "canceled", "revoked"].includes(order.state) &&
      unconfirmedOrder?.id === id) {
      unconfirmedOrder = null;
    }
  };
  const updateOrder = (order) => {
    if (!g.current()) return;
    if (resumeCheckoutFor && (order.order_id !== id || !sameScope(resumeCheckoutFor, order)))
      throw new Error("This checkout could not be confirmed for the selected vehicle.");
    if (statusUnavailable) {
      statusUnavailable = false;
      status("Checking payment status…", { busy: true });
    }
    rememberUnconfirmed(order);
    if (order.state === "paid")
      $("purchase-message").textContent = "Payment received. Checking article access.";
  };
  const reading = resumeCheckoutFor
    ? readOrder(id, { signal: g.signal }).then(order => {
        updateOrder(order);
        return order;
      })
    : pollOrder(id, {
      signal: g.signal,
      earlyCheckoutCheck,
      returnedCheckout,
      onUpdate: updateOrder,
      onUnavailable() {
        if (!g.current()) return;
        statusUnavailable = true;
        const previous = matchesSelection(paidOrder) ? "Payment received. " :
          matchesSelection(unconfirmedOrder) ?
            unconfirmedOrder.state === "open" ? "Checkout was open at the last check. " : "Payment was pending at the last check. "
            : "";
        const message = previous ? `${previous}Status check is temporarily unavailable.` :
          "Payment status is temporarily unavailable.";
        status(`${message} Checking again…`, { busy: true });
      },
    });
  const result = await reading.catch((error) => {
    if (g.current() && error.status === 404) {
      if (paidOrder?.id === id) {
        rememberOrderRoute(id);
        clearProtected();
        access = "pending";
        renderPurchase();
        show("welcome");
        status(paidStatusUnavailable, { error: true });
        return null;
      }
      const knownOpen = matchesSelection(unconfirmedOrder) && ["open", "unavailable"].includes(unconfirmedOrder.state);
      if (resumeCheckoutFor || knownOpen) {
        unconfirmedOrder = { ...(resumeCheckoutFor || unconfirmedOrder), state: "unavailable", resumeUntil: 0 };
        renderPurchase();
        throw new Error("Checkout status could not be confirmed. Check payment status again.");
      }
      checkout.clear();
      currentOrder = "";
      paidOrder = null;
      unconfirmedOrder = null;
      $("check-order").hidden = true;
      clearOrderRoute(id);
      renderPurchase();
    }
    throw error;
  });
  if (!g.current() || !result) return;
  if (result.state && !resumeCheckoutFor) rememberUnconfirmed(result);
  const resumeURL = resumeCheckoutFor && checkoutToResume() && resumableCheckoutURL(result);
  if (resumeURL) {
    location.assign(resumeURL);
    return;
  }
  if (["expired", "canceled", "revoked"].includes(result.state)) {
    currentOrder = "";
    paidOrder = null;
    $("check-order").hidden = true;
    clearOrderRoute(id);
  }
  if (result.state === "paid") return openPaidOrder(g, result);
  if (["expired", "canceled"].includes(result.state)) {
    checkout.clear();
    const readyToBuy =
      access === "missing" &&
      validQuote(quote, scope()) &&
      purchaseConfigured();
    status(
      readyToBuy
        ? "The previous payment attempt ended. Choose Buy again only when you are ready."
        : "The previous payment attempt ended. Select your vehicle to check access before buying again.",
    );
    renderPurchase();
  } else if (result.state === "revoked") {
    invalidate();
    access = "revoked";
    renderPurchase();
    show("welcome");
    status("Access revoked. Contact support.", { error: true });
  } else {
    const confirmedPaid = matchesSelection(paidOrder);
    const pending = !confirmedPaid && matchesSelection(unconfirmedOrder);
    let message = "Payment status is temporarily unavailable. Try again.";
    if (confirmedPaid) message = paidStatusUnavailable;
    else if (pending && statusUnavailable) message = unconfirmedOrder.state === "open"
      ? "Checkout was open at the last check. The current status is unavailable. Try again."
      : "Payment was pending at the last check. The current status is unavailable. Try again.";
    else if (pending) message = unconfirmedOrder.state === "open"
      ? "Checkout is still open."
      : "Payment confirmation is still pending. Check payment status manually.";
    status(message, {
      error: !pending || statusUnavailable,
      retry: () => operation((g) => checkOrder(g, id)),
    });
  }
}
function checkPaymentStatus() {
  const button = $("check-order");
  const id = currentOrder;
  if (!id || button.getAttribute("aria-disabled") === "true") return;
  return operation(async (g) => {
    const enable = () => button.removeAttribute("aria-disabled");
    button.setAttribute("aria-disabled", "true");
    g.signal.addEventListener("abort", enable, { once: true });
    try {
      await checkOrder(g, id);
    } finally {
      g.signal.removeEventListener("abort", enable);
      if (g.current()) enable();
    }
  });
}
function selectOrderVehicle(order) {
  if (vehicle?.id !== order.configuration_id || vehicle?.region !== order.region) {
    clearProtected();
    vehicle = { id: order.configuration_id, region: order.region };
    quote = null;
  }
  if (typeof order.configuration_label === "string" && order.configuration_label.trim()) {
    const orderLabel = order.configuration_label;
    if (vehicle.orderLabel !== orderLabel) vehicle = { ...vehicle, orderLabel };
  }
}
async function openPaidOrder(g, order) {
  const id = order.order_id;
  currentOrder = id;
  paidOrder = { id, configuration_id: order.configuration_id, region: order.region };
  unconfirmedOrder = null;
  rememberOrderRoute(id);
  selectOrderVehicle(order);
  const firstIndex = order.article_index && !trimArticleSearch($("search").value)
    ? bundledIndexForVehicle(order.article_index, vehicle) : null;
  try {
    await selectVehicle(g, "", { quoteMode: "skip", firstIndex });
  } catch (error) {
    if (!g.current()) return;
    if (error.code === "ENTITLEMENT_REVOKED") {
      currentOrder = "";
      paidOrder = null;
      $("check-order").hidden = true;
      clearOrderRoute(id);
      throw error;
    }
    if (error.status === 401) throw error;
    rememberOrderRoute(id);
    clearProtected();
    access = "pending";
    renderPurchase();
    show("welcome");
    status(error.code === "ENTITLEMENT_REQUIRED"
      ? "Payment received. Access is not ready. Check payment status again; do not pay again."
      : "Payment received, but articles are unavailable. Check payment status again or contact support; do not pay again.", {
      error: true,
    });
    return;
  }
  if (g.current()) completePaidOrder(id);
}
function clearPaidOrderAction(id) {
  const button = $("check-order");
  if (document.activeElement === button && !$("catalog").hidden) $("catalog-title").focus();
  button.hidden = true;
  clearOrderRoute(id, true);
}
function completePaidOrder(id) {
  if (currentOrder !== id || paidOrder?.id !== id) return;
  currentOrder = "";
  paidOrder = null;
  clearPaidOrderAction(id);
}
async function purchase() {
  if (openDemo) return;
  if (!session.state.authenticated) {
    await signIn();
    return;
  }
  if (access === "owned") {
    operation((g) => loadArticles(g));
    return;
  }
  const resumeCheckoutFor = checkoutToResume();
  if (resumeCheckoutFor) {
    const csrf = session.state.csrf;
    const resume = () => {
      if (!session.state.authenticated || session.state.csrf !== csrf ||
          !sameScope(resumeCheckoutFor, scope()) || (currentOrder && currentOrder !== resumeCheckoutFor.id))
        return;
      return operation(async (g) => {
        $("purchase-action").disabled = true;
        try {
          await checkOrder(g, resumeCheckoutFor.id, { resumeCheckoutFor });
        } finally {
          if (g.current()) renderPurchase();
        }
      }, resume);
    };
    await resume();
    return;
  }
  if (
    !validQuote(quote, scope()) ||
    !purchaseConfigured() ||
    access !== "missing" ||
    (unconfirmedOrder?.id === currentOrder &&
      vehicle?.id === unconfirmedOrder.configuration_id &&
      vehicle?.region === unconfirmedOrder.region)
  )
    return;
  if (!$("agreement").checked) {
    $("agreement-error").textContent =
      "Agree to the purchase terms before continuing.";
    $("agreement").setAttribute("aria-invalid", "true");
    $("agreement").focus();
    return;
  }
  $("agreement-error").textContent = "";
  $("agreement").removeAttribute("aria-invalid");
  await operation(
    async (g) => {
      $("purchase-action").disabled = true;
      $("purchase-consent").hidden = true;
      $("agreement").disabled = true;
      const purchaseLabel = quote.configuration_label;
      const mode = merchant?.checkout_mode === "simulation" ? "simulation"
        : testStripeMode ? "stripe_test" : undefined;
      const result = await checkout.start(scope(), session.state.csrf, {
        signal: g.signal,
        ...(mode ? { mode } : {}),
      });
      if (!g.current()) return;
      if (result.state === "checkout") location.assign(result.checkout_url);
      else if (result.state === "owned") {
        await openPaidOrder(g, { ...result, configuration_label: purchaseLabel });
      } else {
        unconfirmedOrder = {
          id: result.order_id,
          configuration_id: result.configuration_id,
          region: result.region,
        };
        rememberOrderRoute(result.order_id);
        await checkOrder(g, result.order_id, { earlyCheckoutCheck: true });
      }
    },
    () => purchase(),
  );
  renderPurchase();
}
async function signIn() {
  if (openDemo) return;
  if (signingIn && !session.state.popupPending) return;
  const attempt = Symbol();
  signingIn = attempt;
  checkout.clear();
  const pathname = location.pathname;
  const route = location.search;
  const params = new URLSearchParams(route);
  const generation = viewGeneration;
  const matchesSelection = () => {
    const selected = scope();
    return location.pathname === pathname && location.search === route &&
      !params.has("order") && !params.has("view") && !params.has("article") &&
      validScope(selected) && selected.configuration_id === params.get("configuration") &&
      selected.region === params.get("region") &&
      names.every((name) => $(name).value === (params.get(name) || ""));
  };
  const canConfirmIndex = () => generation?.current() && !sessionRequest &&
    typeof selectedIndexSessionPreference === "string" && session.state.mode === "firebase" &&
    !params.has("q") && !params.has("category") && matchesSelection();
  let firstIndex, currentAttempt;
  try {
    firstIndex = await session.signIn(canConfirmIndex() ? {
      async confirmSelectedIndex(exchangeCSRF, signal) {
        if (!canConfirmIndex() || signal.aborted) return null;
        const selected = scope();
        const prefer = [
          selectedIndexSessionPreference,
          validQuote(quote, selected) && purchaseConfigured() && "workshop-purchase-quote",
          articleIndexPagePreferences,
        ].filter(Boolean).join(", ");
        let expiresAt;
        const firstIndex = await requestJSON(articleRequestPath(), {
          signal: AbortSignal.any([generation.signal, signal]),
          headers: { Prefer: prefer, "X-CSRF-Token": exchangeCSRF },
          onSelectedIndexSession(proof) { expiresAt = proof.expiresAt; },
        }).then(value => ({ value }), error => ({ error }));
        if (!canConfirmIndex() || signal.aborted) return null;
        if (Object.hasOwn(firstIndex, "value")) {
          const configuration = firstIndex.value?.configuration;
          if (configuration?.id !== selected.configuration_id || configuration?.region !== selected.region ||
              !Array.isArray(firstIndex.value?.items)) return { expiresAt, firstIndex: null };
        }
        return { expiresAt, firstIndex };
      },
    } : undefined);
    currentAttempt = signingIn === attempt;
  } finally {
    if (signingIn === attempt) signingIn = false;
  }
  if (!currentAttempt || !session.state.authenticated) return;
  if (!merchant || merchant.checkout_mode === "simulation") loadPurchaseConfiguration();
  if (matchesSelection() && !params.has("category")) {
    // Apply access only for the public selection retained through sign-in.
    const confirmed = canConfirmIndex() ? firstIndex : null;
    invalidate();
    await operation((g) => selectVehicle(g, "", { reuseQuote: true, firstIndex: confirmed }), () => restoreRoute());
    return;
  }
  await restoreRoute();
}
export async function bootstrap(initialYears, initialAccount, {
  preservePicker = false, initialSelectors = null, testCheckout, initialDemoIndex = null, initialYearPicker = null,
  initialPurchaseConfig = null, initialReaderRequest = null, publicAccess = null,
} = {}) {
  publicAccess?.then(async enabled => {
    if (!enabled) return;
    const { showPublicManuals } = await import("./public-manuals.mjs");
    selectPreview = showPublicManuals();
    renderPurchase();
  }).catch(() => {
    // The picker and account flow work independently of the public index.
  });
  if (testCheckout) checkoutModeReady = testCheckout.then(enabled => {
    testStripeMode = enabled;
    $("test-banner").hidden = !enabled;
  });
  invalidate();
  const params = new URLSearchParams(location.search);
  const early = openDemo || preservePicker ? null : initialSelectors;
  if (!early) initialSelectors?.abort();
  const years = preservePicker || early ? null : initialYears ?? requestInitialYears(params);
  if (openDemo) {
    const index = initialDemoIndex?.route === params.toString() ? initialDemoIndex : null;
    try {
      return await restoreRoute(years, { initialDemoIndex: index });
    } finally {
      initialDemoIndex?.abort();
    }
  }
  loadPurchaseConfiguration(initialPurchaseConfig);
  const accountCheck = checkAccount(initialAccount, preservePicker);
  if (preservePicker) {
    await Promise.all([accountCheck, operation((g) => selectVehicle(g), () => restoreRoute())]);
    return;
  }
  // The first route can restore public selectors while the account is checked.
  // Account actions wait for that same check and use the current navigation.
  if (sessionEstablished) await accountCheck;
  await Promise.all([accountCheck, restoreRoute(years, {
    initialSelectors: early, initialAccountCheck: accountCheck, initialYearPicker, initialReaderRequest,
  })]);
}
function retryablePurchaseRead(error) {
  return !error?.retryAfterSeconds && (
    error?.status === 0 && error.code === "NETWORK_UNAVAILABLE" ||
    [502, 503, 504].includes(error?.status) && (error.code === "HTTP_ERROR" || error.retryable === true)
  );
}
function readPurchaseJSON(path, { initial, signal, current, retry }) {
  const deadline = performance.now() + 10000;
  return (initial ?? requestJSON(path, { signal })).catch((error) => {
    const remaining = Math.floor(deadline - performance.now());
    if (!retry || remaining <= 0 || !current() || !retryablePurchaseRead(error)) throw error;
    return requestJSON(path, { signal, timeout: remaining });
  });
}
function loadPurchaseConfiguration(initial = null, { retry = true } = {}) {
  const read = readPurchaseJSON(purchaseConfigPath, {
    initial, retry, current: () => merchantRequest === configRequest,
  });
  const configRequest = read.then(async (config) => {
    if (config?.checkout_mode !== "simulation") await checkoutModeReady;
    if (merchantRequest !== configRequest) return;
    merchant = config;
    merchantRequest = null;
  }, (error) => {
    if (merchantRequest !== configRequest) return;
    merchantReadFailed = retryablePurchaseRead(error);
    merchantRequest = null;
  });
  merchant = null;
  merchantReadFailed = false;
  merchantRequest = configRequest;
}
async function retryPurchaseAvailability() {
  const g = viewGeneration;
  const selected = scope();
  if (purchaseRetrying || merchantRequest || !g?.current() || !validScope(selected) ||
      (!merchantReadFailed && !sameScope(failedQuoteScope, selected))) return;
  purchaseRetrying = true;
  $("agreement").checked = false;
  if (merchantReadFailed) loadPurchaseConfiguration(null, { retry: false });
  renderPurchase();
  try {
    await loadPurchaseQuote(g, selected, !session.state.authenticated && !vehicleIdentityLabel(), false);
  } finally {
    purchaseRetrying = false;
    renderPurchase();
  }
}
function checkAccount(initial, preserveGuestSignIn = false) {
  const accountCheck = session.bootstrap({ initial, preserveGuestSignIn }).then((library) => {
    if (sessionRequest !== accountCheck) return;
    sessionRequest = null;
    sessionEstablished = true;
    return library;
  });
  sessionRequest = accountCheck;
  return accountCheck;
}
async function confirmedSavedYear(desired, initial, region) {
  const year = Number(desired.year);
  if (!desired.model && !desired.configuration) {
    if (region !== "US") return null;
    const makes = await initial.make;
    // The makes endpoint only returns rows stored for the requested year and region.
    return Array.isArray(makes?.items) && makes.items.some(item =>
      typeof item?.id === "string" && item.id && (!desired.make || item.id === desired.make))
      ? { year } : null;
  }
  if (!desired.make || !desired.model || !initial.configuration) return null;
  const [makes, models, configurations] = await Promise.all([initial.make, initial.model, initial.configuration]);
  const includes = (result, id) => Array.isArray(result?.items) && result.items.some((item) => item?.id === id);
  if (!includes(makes, desired.make) || !includes(models, desired.model) ||
      !Array.isArray(configurations?.items) || !configurations.items.length ||
      (desired.configuration && !includes(configurations, desired.configuration))) return null;
  const slug = (value) => typeof value === "string"
    ? value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") : "";
  return configurations.items.every((item) => item?.complete === true && item.year === year &&
    item.region === region && slug(item.make) === desired.make && slug(item.model) === desired.model)
    ? { year } : null;
}

async function finishSavedYears(pending, confirmed) {
  const picker = pickerStates.get("year");
  const current = () => pickerStates.get("year") === picker &&
    $("year").value === String(confirmed.year);
  // Make, model, and engine changes leave this year picker in place.
  const refresh = { current };
  if (picker) picker.loading = refresh;
  try {
    const path = selectorPath("year");
    let response = await pending;
    if (!current()) return;
    response ??= await requestJSON(path);
    if (!current() || !Array.isArray(response?.items)) return;
    const includesYear = response.items.some((item) => item?.year === confirmed.year);
    populate("year", includesYear ? response.items : [...response.items, confirmed]);
    if (picker) picker.incomplete = !includesYear || response.complete !== true;
    if (includesYear) rememberSelector(path, "year", response);
  } catch {
    // The exact stored branch remains available if the broader year list fails.
  } finally {
    if (picker?.loading === refresh) picker.loading = null;
  }
}

async function restoreRoute(initialYears = null, {
  focusArticle = "", indexAnchor = "", initialSelectors = null, initialAccountCheck = null, initialDemoIndex = null,
  initialYearPicker = null, initialReaderRequest = null,
} = {}) {
  invalidate();
  show("welcome");
  const params = new URLSearchParams(location.search);
  const early = initialSelectors?.route === params.toString() ? initialSelectors : null;
  if (!early) initialSelectors?.abort();
  const readerStartup = initialReaderRequest?.route === params.toString() ? initialReaderRequest : null;
  if (!readerStartup) initialReaderRequest?.controller.abort();
  // The inline picker can already have an open Make menu before a make is chosen.
  const startupMake = initialYearPicker && canCachePublicSelectors() &&
    performance.now() < initialYearPicker.makeSnapshotExpires && $("make").value === (initialYearPicker.selectedMake ?? "")
    ? initialYearPicker.makeSnapshots.get($("year").value)
    : null;
  // URL state is authoritative on history, sign-in, and direct-link restores.
  // A prior vehicle must not leave usable descendants or filter another index.
  for (const name of names) {
    if ((name === "year" && initialYearPicker) || (name === "make" && startupMake)) continue;
    populate(name, []);
  }
  $("search").value = params.get("q") || "";
  const category = params.get("category") || "";
  if (params.has("configuration") && category.length <= 64 && /^[a-z][a-z0-9]*(-[a-z0-9]+)*$/.test(category))
    articleCategory = category;
  vehicle = null;
  quote = null;
  renderPurchase();
  let retry = () => restoreRoute();
  const restore = operation(
    async (g) => {
      if (early) g.signal.addEventListener("abort", early.abort, { once: true });
      if (initialYearPicker) {
        const { snapshot, makeRead, makeSnapshots, makeSnapshotExpires, selectedMake = "", modelRead } = initialYearPicker;
        populate("year", snapshot.items);
        rememberSelector(selectorPath("year"), "year", snapshot);
        if (performance.now() < makeSnapshotExpires) {
          for (const [year, makes] of makeSnapshots) {
            rememberSelector(selectorPath("make", { year }), "make", makes, makeSnapshotExpires);
          }
        }
        if (!$("year").value) {
          stage("year");
          status("Choose your vehicle to continue.", { announceOnly: true });
          return;
        }
        if (startupMake) {
          populate("make", startupMake.items, selectedMake);
          pickerStates.set("make", { path: selectorPath("make"), incomplete: false, loading: null });
        }
        updateURL();
        const abortReads = () => {
          makeRead?.abort();
          modelRead?.abort();
        };
        g.signal.addEventListener("abort", abortReads, { once: true });
        try {
          if (!startupMake) {
            if (!selectedMake) retry = retryPicker("make");
            await loadOptions("make", g, selectedMake, makeRead?.response, { initialIsLive: Boolean(makeRead), retry });
          } else if (!selectedMake) {
            stage("make");
            status("Choose your vehicle to continue.", { announceOnly: true });
          }
          if (g.current() && selectedMake && $("make").value === selectedMake) {
            updateURL();
            retry = retryPicker("model");
            await loadOptions("model", g, "", modelRead?.response, {
              initialIsLive: Boolean(modelRead), initialRequest: modelRead, retry,
            });
          }
        } finally {
          abortReads();
        }
        return;
      }
      const order = params.get("order");
      if (!openDemo && uuid(order)) {
        if (sessionRequest) {
          status("Checking your account…", { busy: true });
          await sessionRequest;
          if (!g.current()) return;
        }
        if (session.state.authenticated) {
          const attempt = checkout.read();
          const earlyCheckoutCheck = attempt?.order_id === order &&
            Date.parse(attempt.provider_expires_at) > Date.now() + 1000;
          await checkOrder(g, order, {
            earlyCheckoutCheck,
            returnedCheckout: earlyCheckoutCheck ? attempt : undefined,
          });
        } else status("Sign in to check this payment.");
        return;
      }
      if (!openDemo && params.get("view") === "library") {
        await library(g, false, { initialAccountCheck, restorePrevious: true });
        return;
      }
      const articleID = params.get("article") || "";
      const exact = { configuration_id: params.get("configuration"), region: params.get("region") };
      const hasHierarchy = Boolean(params.get("year"));
      const savedQuery = hasHierarchy && !articleID && validScope(exact) && params.get("q")?.trim();
      // History supplies a row only for this tab's verified vehicle and account.
      // Recheck the paid index directly even if the vehicle left the public picker.
      const indexRoute = location.search;
      const indexSession = !openDemo && !articleID && uuid(focusArticle) && validScope(exact) &&
        session.state.authenticated && session.state.mode === "firebase" && session.state.csrf;
      const returningToIndex = () => indexSession && session.state.authenticated && session.state.mode === "firebase" &&
        session.state.csrf === indexSession && location.search === indexRoute;
      if ((savedQuery || indexSession) && !openDemo && sessionRequest) {
        status("Checking your account…", { busy: true });
        await sessionRequest;
        if (!g.current()) return;
      }
      const scopedSearch = savedQuery && (openDemo || session.state.authenticated && session.state.mode === "firebase");
      const scopedReturn = returningToIndex();
      if (scopedReturn)
        retry = () => returningToIndex() ? restoreRoute(null, { focusArticle, indexAnchor }) : restoreRoute();
      const indexOptions = focusArticle && (!indexSession || scopedReturn)
        ? { quoteMode: "if-needed", focusArticle, indexAnchor } : {};
      if (uuid(exact.configuration_id) &&
          (!hasHierarchy || scopedSearch || scopedReturn || (uuid(articleID) && validScope(exact)))) {
        vehicle = { id: exact.configuration_id, region: exact.region };
        let firstIndex = null;
        if (!openDemo && initialAccountCheck && !hasHierarchy && !articleID && !params.has("q") && !articleCategory && validScope(exact)) {
          if (sessionRequest) status("Checking your account…", { busy: true });
          const result = await initialAccountCheck;
          if (!g.current()) return;
          if (session.state.authenticated && session.state.mode === "firebase")
            firstIndex = bundledIndexForVehicle(result, vehicle);
        }
        const preferRetained = uuid(articleID) && history.state?.workshopArticleReadable === true;
        const detailPath = uuid(articleID) && !openDemo && sessionRequest && validScope(exact)
          ? articleRequestPath(articleID) : "";
        const startup = detailPath && readerStartup?.path === detailPath ? readerStartup : null;
        const earlyReader = detailPath ? startup?.controller ?? new AbortController() : null;
        let initialRetainedReader = null;
        if (earlyReader) {
          const signal = AbortSignal.any([g.signal, earlyReader.signal]);
          const restoringAccount = sessionRequest;
          let candidateBinding = null;
          let preparingFromLink = false;
          let retriedReader = false;
          const matchesRestoredSession = async () => {
            const csrf = session.state.csrf;
            const current = () => g.current() && session.state.authenticated && session.state.mode === "firebase" &&
              session.state.csrf === csrf;
            return candidateBinding && current() && await matchesRetainedReaderSession(candidateBinding, csrf) && current();
          };
          const response = requestArticleJSON(detailPath, {
            retainedReaderSession: true, preferShortPublicationCheck: true, signal,
            headers: structuredArticleHeaders,
            fetcher: async (path, request) => {
              if (startup) request.signal.addEventListener("abort", () => earlyReader.abort(), { once: true });
              const reply = startup ? await startup.response : await fetch(path, request);
              request.signal.throwIfAborted();
              if (!reply) throw new TypeError("The initial article request did not return a response.");
              const readerSession = reply.headers.get("Workshop-Reader-Session");
              if (preparingFromLink || reply.status !== 200 || !reply.body || !readerSession ||
                  reply.headers.has("Retry-After")) return reply;
              candidateBinding = { status: reply.status, readerSession };
              if (await retainedReaderBodyComplete(reply, request.signal)) return reply;
              await restoringAccount;
              if (preparingFromLink || !await matchesRestoredSession())
                throw new TypeError("The stored article no longer matches the active session.");
              request.signal.throwIfAborted();
              retriedReader = true;
              return fetch(path, request);
            },
          }).catch(error => {
            const denied = retriedReader && [401, 403, 404, 410].includes(error?.status);
            return denied || error?.status === 429 || error?.retryAfterSeconds > 0 ? { failure: error } : null;
          });
          // A confirmed stored response can finish in the Reader. An unfamiliar
          // link without that confirmation still gets a short preparation window.
          initialRetainedReader = async (onPending) => {
            if (preferRetained) return response;
            const initial = await Promise.race([response, delay(100, signal).then(() => undefined)]);
            if (initial !== undefined) return initial;
            if (await matchesRestoredSession()) return response;
            preparingFromLink = true;
            onPending?.(response);
            return null;
          };
        }
        try {
          await selectVehicle(g, articleID, {
            savedLink: true, preferRetained, initialDemoIndex, initialRetainedReader,
            ...(firstIndex ? { firstIndex, quoteMode: "if-needed" } : {}), ...indexOptions,
          });
        } finally {
          earlyReader?.abort();
        }
        return;
      }
      // A saved selection can resolve the account before its public choices arrive.
      // Keep the page bound to that session until all four choices are confirmed.
      const savedIndex = !openDemo && hasHierarchy && initialAccountCheck && validScope(exact) &&
        !articleID && !params.has("q") && !articleCategory && initialAccountCheck.then(index =>
          index && session.state.authenticated && session.state.mode === "firebase" && session.state.csrf
            ? { index, csrf: session.state.csrf } : null);
      const desired = Object.fromEntries(names.map((name) => [name, params.get(name) || ""]));
      const initial = { year: initialYears, ...early?.reads };
      const year = Number(desired.year);
      if (/^\d{4}$/.test(desired.year) && year >= 1886 && year <= 2100) {
        // Read stored choices in parallel. A deeper list remains hidden until
        // the parent is confirmed, and only then may it queue missing data.
        for (const name of names) {
          const path = selectorPath(name, desired);
          if (!initial[name] && !cachedSelector(path, desired[name])) {
            const pending = name === "year" ? requestJSON(path) : readStoredSelector(path, g.signal);
            initial[name] = pending.catch(() => null);
          }
          if (!desired[name]) break;
        }
      }
      const fullYears = Promise.resolve(initial.year);
      // Verified stored choices can confirm the year while the broader list is in flight.
      const confirmed = initial.year && initial.make
        ? await Promise.race([
          fullYears.then(() => null),
          confirmedSavedYear(desired, initial, params.get("region") ?? "US"),
        ]) : null;
      if (!g.current()) return;
      if (confirmed) initial.year = { items: [confirmed], complete: false };
      let yearsRefresh;
      try {
        for (const name of names) {
          if (name !== "year" && !desired[name]) retry = retryPicker(name);
          await loadOptions(name, g, desired[name], initial[name], { retry });
          if (!g.current() || !desired[name]) return;
          if (name === "year" && confirmed) yearsRefresh = finishSavedYears(fullYears, confirmed);
        }
        const configuration = rows.configuration.find(
          (item) => item.id === $("configuration").value,
        );
        if (params.has("region") && configuration?.region !== exact.region) {
          const message = "This saved vehicle choice is unavailable in the selected region.";
          if (configuration?.region !== "US") throw new Error(message);
          $("configuration").value = "";
          showPickerSelection($("configuration"));
          status(`${message} Choose an available U.S. engine or trim.`, { error: true });
          return;
        }
        vehicle = configuration;
        if (savedIndex && configuration?.id === exact.configuration_id && configuration.region === exact.region) {
          if (sessionRequest) status("Checking your account…", { busy: true });
          const saved = await savedIndex;
          if (!g.current()) return;
          if (saved && !sessionRequest && session.state.authenticated && session.state.mode === "firebase" &&
              session.state.csrf === saved.csrf) {
            const firstIndex = bundledIndexForVehicle(saved.index, configuration);
            if (firstIndex) {
              indexOptions.firstIndex = firstIndex;
              indexOptions.quoteMode = "if-needed";
            }
          }
        }
        await selectVehicle(g, articleID, indexOptions);
      } finally {
        // Keep the startup reads alive until the year list has had time to fill.
        if (yearsRefresh) await yearsRefresh;
      }
    },
    () => retry(),
  );
  return early || readerStartup ? restore.finally(() => {
    early?.abort();
    readerStartup?.controller.abort();
  }) : restore;
}
for (const [index, name] of names.entries()) {
  const select = $(name);
  select.addEventListener("pointerdown", (event) => {
    if (event.button === 0) void refreshPicker(name);
  });
  select.addEventListener("keydown", (event) => {
    if (!event.repeat && ["ArrowDown", "ArrowUp", "Enter", " ", "F4"].includes(event.key))
      void refreshPicker(name);
  });
  select.addEventListener("change", () => {
    showPickerSelection(select);
    invalidate();
    vehicle = null;
    quote = null;
    selectPreview?.(null);
    $("purchase").hidden = true;
    for (const next of names.slice(index + 1)) {
      rows[next] = [];
      populate(next, []);
    }
    show("welcome");
    const next = names[index + 1];
    if (!next && select.value)
      vehicle = rows.configuration.find((item) => item.id === select.value);
    updateURL();
    if (!select.value) {
      status("Choose your vehicle to continue.", { announceOnly: true });
      return;
    }
    if (next) void retryPicker(next)();
    else {
      const selection = operation((g) => selectVehicle(g));
      const generation = viewGeneration;
      void selection.then(() => {
        if (generation.current() && document.activeElement === select && !$("purchase").hidden)
          $("purchase").scrollIntoView({ block: "nearest", behavior: "instant" });
      });
    }
  });
}
$("signin").addEventListener("click", (event) => {
  if (event?.detail > 1 && session.state.popupPending) return;
  void signIn();
});
$("signout").addEventListener("click", async () => {
  invalidate();
  checkout.clear();
  show("welcome");
  const confirmed = await session.logout();
  channel?.postMessage("invalidate");
  status(
    confirmed
      ? "Signed out."
      : "Sign-out could not be confirmed. Retry sign-out.",
    { error: !confirmed },
  );
  renderPurchase();
});
$("browse").addEventListener("click", () => {
  invalidate();
  show("welcome");
  history.pushState(null, "", openDemo ? "/workshop?demo=1" : "/workshop");
  void restoreRoute();
});
$("my-vehicles").addEventListener("click", () => {
  invalidate();
  updateURL({ library: true });
  const openLibrary = (g) => library(g, false, { focusOnShow: true });
  operation(openLibrary, () => operation(openLibrary));
});
$("library-more").addEventListener("click", loadMoreLibrary);
$("purchase-action").addEventListener("keydown", (event) => {
  // A held Enter must not activate the next action after an in-place retry.
  if (event.key === "Enter" && event.repeat) event.preventDefault();
});
$("purchase-action").addEventListener("click", (event) => {
  if (event.currentTarget.dataset.retryAvailability === "true") {
    void retryPurchaseAvailability();
    return;
  }
  if (event?.detail > 1 && session.state.popupPending) return;
  void purchase();
});
$("check-order").addEventListener("click", checkPaymentStatus);
$("article-prev").addEventListener("click", () => moveArticlePage(-1));
$("article-next").addEventListener("click", () => moveArticlePage(1));
$("search").addEventListener("input", onArticleSearchInput);
$("search").addEventListener("compositionstart", () => {
  composingSearch = true;
  searchNavigation.clear();
  clearTimeout(searchTimer);
  searchTimer = null;
  searchPending = false;
  searchRefreshPending = false;
});
$("search").addEventListener("compositionend", event => {
  // Some browsers mark even the final input event as composing.
  composingSearch = false;
  onArticleSearchInput(event);
});
function onArticleSearchInput(event) {
  if (composingSearch || event?.isComposing) return;
  const query = trimArticleSearch($("search").value);
  // Preserve the protected result when whitespace changes after dispatch.
  if (query && query === searchQuery && searchTimer === null && (searchPending || searchItems !== null)) return;
  if (pendingIndexPage?.current()) {
    navigation.clear();
    showArticleIndexStatus();
  }
  updateURL({ replace: true });
  const loadIndex = !query && (!indexLoaded || needsCategoryIndex()) && access === "owned";
  if (loadIndex) {
    indexComplete = false;
    indexFailed = false;
  }
  const immediate = event?.type === "compositionend" ||
    ["insertFromPaste", "insertFromDrop", "insertReplacementText"].includes(event?.inputType);
  scheduleArticleSearch({ immediate });
  if (loadIndex) void loadIndexPage();
}
$("search").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.isComposing || searchTimer === null) return;
  event.preventDefault();
  scheduleArticleSearch({ immediate: true });
});
$("article-category").addEventListener("change", () => chooseArticleCategory($("article-category").value));
$("retry").addEventListener("click", () => retryAction?.());
$("cancel").addEventListener("click", (event) => {
  const refresh = articleDetailOrders.get(viewGeneration?.signal)?.refresh;
  if (refresh && readableArticle(currentArticle)) {
    refresh.abort();
    showArticleReadStatus(currentArticle.id, currentArticle, true);
    return;
  }
  const retry = retryOnCancelAction ?? (() => restoreRoute());
  const restoreFocus = retryOnCancelAction && document.activeElement === event.currentTarget;
  navigation.clear();
  cancelPickerRefreshes();
  status("Loading stopped. You can try again.", {
    retry,
  });
  if (restoreFocus) {
    const button = $("retry");
    // Enter held on Cancel must not also activate the newly focused retry.
    const ignoreHeldEnter = key => {
      if (key.key === "Enter" && key.repeat) key.preventDefault();
    };
    button.addEventListener("keydown", ignoreHeldEnter);
    button.addEventListener("blur", () => button.removeEventListener("keydown", ignoreHeldEnter), { once: true });
    button.focus({ preventScroll: true });
  }
});
function rememberIndexArticleReadiness(response, g) {
  const origin = articleIndexOrigin;
  if (origin?.generation !== g || !canReuseArticleIndex(origin) || !g.current()) return;
  const { article, configuration } = response.data;
  if (article?.id !== origin.articleID || configuration?.id !== origin.configuration.configuration_id ||
      configuration?.region !== origin.configuration.region) return;
  if (!openDemo && response.status === 202 && article.processing?.job_id &&
      ["queued", "fetching_source"].includes(article.processing.state) &&
      !readableArticle(article) && !article.source_revision_id && !article.canonical_revision_id) {
    origin.readiness = { availability: "pending", content_status: "list_only" };
    return;
  }
  const preview = hasSupplierPreview(article);
  origin.readiness = response.status === 200 && readableArticle(article) &&
    (preview || !article.source_body_preview && hasRetainedArticleRevision(article)) ? {
      availability: article.availability,
      content_origin: article.content_origin,
      content_status: article.content_status,
      source_body_preview: preview || undefined,
      source_revision_id: article.source_revision_id,
      canonical_revision_id: article.canonical_revision_id,
    } : null;
}
// Keep return positions in this tab only. History gets an opaque key, never
// the link text, body, destination or session credential.
function articleNavigationSession() {
  const csrf = openDemo ? "" : session.state.csrf;
  if (!openDemo && (!session.state.authenticated || !csrf)) return null;
  if (articleIndexHistorySession?.csrf !== csrf) {
    const marker = globalThis.crypto?.randomUUID?.();
    if (!marker) return null;
    articleIndexHistorySession = { marker, csrf, positions: new Map() };
  }
  return articleIndexHistorySession;
}
function referenceTables(link) {
  const tables = [];
  const content = $("article-content");
  for (let node = link.parentNode; node && node !== content; node = node.parentNode) {
    if (node.matches(".table-scroll")) tables.push(node);
  }
  return tables;
}
function rememberArticlePosition(articleID, link = null) {
  if (!uuid(articleID)) return;
  const positions = articleNavigationSession()?.positions;
  if (!positions) return;
  const position = { articleID, url: location.href, configuration: scope() };
  if (link) {
    const links = Array.from($("article-content").querySelectorAll("a[data-article-target]"));
    const index = links.indexOf(link);
    if (index < 0) return;
    position.reference = { index, target: link.dataset.articleTarget, revision: renderedRevision,
      top: link.getBoundingClientRect().top, tableOffsets: referenceTables(link).map(table => table.scrollLeft) };
    // Across a rewrite, only a unique destination (including its figure) identifies a link.
    if (currentArticle?.content_origin === "source" && uuid(currentArticle.source_revision_id) &&
        !links.some(other => other !== link && other.href === link.href)) {
      position.reference.sourceRevision = currentArticle.source_revision_id;
      position.reference.href = link.href;
    }
  }
  const key = crypto.randomUUID();
  if (positions.size >= 32) positions.delete(positions.keys().next().value);
  positions.set(key, position);
  history.replaceState({ ...history.state, workshopPosition: key }, "");
}
function savedArticlePosition() {
  const position = articleIndexHistorySession?.positions.get(history.state?.workshopPosition);
  if (!position || position.url !== location.href || position.configuration.configuration_id !== vehicle?.id ||
      position.configuration.region !== vehicle?.region) return null;
  if (!openDemo && (!session.state.authenticated || session.state.csrf !== articleIndexHistorySession.csrf)) return null;
  return position;
}
function restoreArticleReference(id, g) {
  const position = savedArticlePosition();
  const ref = position?.reference;
  if (!ref || position.articleID !== id) return false;
  const links = $("article-content").querySelectorAll("a[data-article-target]");
  let link = links[ref.index];
  if (ref.revision !== renderedRevision) {
    if (!ref.href || currentArticle?.content_origin !== "canonical" ||
        currentArticle.source_revision_id !== ref.sourceRevision) return false;
    const matches = Array.from(links).filter(item => item.href === ref.href);
    if (matches.length !== 1) return false;
    [link] = matches;
  }
  if (link?.dataset.articleTarget !== ref.target) return false;
  focusReaderOpener(link);
  // Restore inner tables first. A resize can leave the link clipped at its old offset.
  for (const [index, table] of referenceTables(link).entries()) {
    table.scrollLeft = ref.tableOffsets[index] ?? 0;
    const bounds = table.getBoundingClientRect();
    const { left, right } = link.getBoundingClientRect();
    if (left < bounds.left + 8 || right > bounds.right - 8)
      table.scrollLeft += (left + right - bounds.left - bounds.right) / 2;
  }
  alignReaderTarget(link, () => {
    const rect = link.getBoundingClientRect();
    const viewport = window.visualViewport;
    const top = viewport?.offsetTop ?? 0;
    const bottom = top + (viewport?.height ?? window.innerHeight);
    // After rotation the sticky bar can wrap onto a second row. Measure its
    // height before scrolling, when it may still be below the top edge.
    const navHeight = $("reader").querySelector(".reader-nav")?.getBoundingClientRect().height ?? 0;
    if (ref.top > Math.max(top, navHeight) && ref.top + rect.height <= bottom)
      window.scrollBy({ top: rect.top - ref.top, behavior: "instant" });
    else link.scrollIntoView({ block: "center", behavior: "instant" });
  }, g?.signal);
  return true;
}
function readerIndexRow() {
  const row = globalThis.history?.state?.workshopIndexRow;
  if (!row || !uuid(row.articleID) || row.readerURL !== location.pathname + location.search) return null;
  const params = new URLSearchParams(location.search);
  if (params.get("configuration") !== vehicle?.id || params.get("region") !== vehicle?.region ||
      (params.get("q") || "") !== $("search").value || (params.get("category") || "") !== articleCategory) return null;
  if (!openDemo && (!session.state.authenticated ||
      articleIndexHistorySession && articleIndexHistorySession.csrf !== session.state.csrf)) return null;
  return row;
}
function returnToArticleIndex() {
  const origin = articleIndexOrigin;
  if (origin?.returning) return;
  const fromKnownReader = origin && origin.readerURL === location.href;
  if (fromKnownReader) {
    if (!canReuseArticleIndex(origin)) {
      updateURL({ replace: true });
      return restoreRoute();
    }
    if (origin.indexLink) {
      origin.returning = true;
      navigation.clear();
      history.back();
      return;
    }
    applyIndexArticleReadiness(origin);
  }
  articleIndexOrigin = null;
  const state = globalThis.history?.state;
  const row = readerIndexRow();
  const previous = state?.workshopRelatedFrom;
  const focusArticle = state?.workshopIndexRow ? row?.articleID : savedArticlePosition()?.articleID ||
    (previous && canReturnToRelatedArticle(currentArticle?.id) ? previous : "");
  // After a page reload the UUID only identifies a row in a newly authorized
  // index. Request a specific server page only within the original session.
  const indexAnchor = row?.marker && row.marker === articleIndexHistorySession?.marker ? focusArticle : "";
  // Forward restores the reader without its live index. Only a direct row
  // in this tab has the matching index immediately behind it. Let popstate
  // recheck access and refocus that row without overwriting the reader entry.
  if (indexAnchor && !previous && !location.hash && (openDemo || session.state.mode === "firebase") &&
      new URLSearchParams(location.search).get("article") === indexAnchor) {
    const back = $("back");
    if (back.disabled) return;
    back.disabled = true;
    navigation.clear();
    history.back();
    return;
  }
  const link = articleIndexLink(focusArticle);
  updateURL({ replace: true });
  return showReturnedArticleIndex(link, focusArticle, indexAnchor);
}
function canReuseArticleIndex(origin) {
  return access === "owned" && viewGeneration === origin.generation &&
    (openDemo || session.state.authenticated && session.state.csrf === origin.csrf) &&
    vehicle?.id === origin.configuration.configuration_id &&
    vehicle?.region === origin.configuration.region;
}
function applyIndexArticleReadiness(origin) {
  if (!origin.readiness || currentArticle?.id !== origin.articleID) return;
  // Only copy the authorized article's index metadata, never its body or signed URLs.
  for (const items of [articles, searchItems]) {
    const item = items?.find((article) => article.id === origin.articleID);
    if (item && (origin.readiness.availability !== "pending" || articleIsTitleOnly(item)))
      Object.assign(item, origin.readiness);
  }
}
function restoreHistoryEntry() {
  $("back").disabled = false;
  const origin = articleIndexOrigin;
  articleIndexOrigin = null;
  const sameIndex = origin && origin.indexURL === location.href && canReuseArticleIndex(origin);
  if (sameIndex && origin.returning) {
    applyIndexArticleReadiness(origin);
    return showReturnedArticleIndex(origin.indexLink);
  }
  const savedIndex = history.state?.workshopArticleIndex;
  const savedAnchor = savedIndex?.indexURL === location.href && uuid(savedIndex.articleID) &&
    session.state.authenticated && articleIndexHistorySession && articleIndexHistorySession.csrf === session.state.csrf &&
    articleIndexHistorySession.marker === savedIndex.marker ? savedIndex.articleID : "";
  const position = savedArticlePosition();
  const savedRow = position && !position.reference ? position.articleID : "";
  return restoreRoute(null, {
    focusArticle: sameIndex ? origin.articleID : savedAnchor || savedRow,
    indexAnchor: sameIndex && origin.paged && uuid(origin.articleID) ? origin.articleID : savedAnchor,
  });
}
function showReturnedArticleIndex(indexLink = null, focusArticle = "", indexAnchor = "") {
  navigation.clear();
  clearReader();
  $("completion-status").textContent = "";
  const needsIndex = !articles.length && !indexComplete && !searchItems;
  const refreshIndex = () => operation(async (g) => {
    const query = trimArticleSearch($("search").value);
    // Reloaded readers can return directly to the same scoped search as a saved index link.
    const canSearch = openDemo || session.state.authenticated && session.state.mode === "firebase";
    if (needsIndex && query && canSearch && await loadSavedSearch(g, query, focusArticle)) {
      if (g.current() && !focusArticle) focusArticleIndex();
      return;
    }
    await loadArticles(g, "", {
      focusOnShow: needsIndex && !focusArticle, focusArticle,
      indexAnchor: !openDemo && !query ? indexAnchor : "",
      offset: indexPage?.offset ?? null,
    });
  }, refreshIndex);
  if (needsIndex) return refreshIndex();
  show("catalog");
  // A late search can move the row to another page and replace its link while the reader is open.
  renderArticles({ focusLink: indexLink });
  const link = indexLink && $("articles").contains(indexLink) ? indexLink
    : searchItems && articleIndexLink(indexLink?.parentElement?.dataset.articleId);
  const target = link || $("catalog-title");
  target.focus({ preventScroll: true });
  target.scrollIntoView({ behavior: "instant", block: link ? "center" : "nearest" });
  if (indexHydrating) return refreshIndex();
  stage("articles");
  showArticleIndexStatus();
}
$("reader-sections")?.addEventListener("change", () => {
  const sections = $("reader-sections");
  const heading = readerSectionHeadings()[sections.selectedIndex - 1];
  sections.selectedIndex = 0;
  if (!heading) return;
  heading.tabIndex = -1;
  heading.focus({ preventScroll: true });
  heading.scrollIntoView({ behavior: "instant", block: "start" });
});
$("back").addEventListener("click", returnToArticleIndex);
$("back-related").addEventListener("click", () => {
  const back = $("back-related");
  const id = new URLSearchParams(location.search).get("article");
  if (back.hidden || back.disabled || !canReturnToRelatedArticle(id)) return;
  back.disabled = true;
  navigation.clear();
  history.back();
});
async function printArticle() {
  if (!readableArticle(currentArticle) || (!openDemo && !session.state.authenticated)) return;
  const deferred = deferredArticleFigures;
  if (!deferred) {
    window.print();
    return;
  }
  if (deferred.printing) return;
  const g = viewGeneration;
  if (!g?.current()) return;
  const printing = new AbortController();
  deferred.printing = printing;
  const signal = AbortSignal.any([g.signal, printing.signal]);
  const message = $("print-status");
  const waiting = ({ img }) => img.isConnected && (!img.complete || !img.naturalWidth);
  try {
    releaseArticleFigures(deferred);
    const pending = deferred.figures.filter(waiting);
    if (pending.length) {
      message.textContent = "Loading illustrations for printing…";
      message.hidden = false;
      await waitForPrintFigures(pending, g, signal);
    }
    if (!g.current() || deferred !== deferredArticleFigures || (!openDemo && !session.state.authenticated)) return;
    // A failed request replaces its image with a visible placeholder.
    if (deferred.figures.some(missingPrintFigure)) {
      message.textContent = "Some illustrations are still unavailable. Refresh the article and try printing again.";
      message.hidden = false;
      return;
    }
    message.hidden = true;
    // A diagram may have opened while the rest of the article was loading.
    if (document.body.dataset.printable === "true" && !document.querySelector(".figure-viewer[open]")) window.print();
  } catch (error) {
    if (!signal.aborted) throw error;
  } finally {
    printing.abort();
    deferred.printing = null;
  }
}
function missingPrintFigure({ img }) {
  return !img.isConnected || !img.complete || !img.naturalWidth;
}

function needsPrintFigures() {
  return document.body.dataset.printable === "true" && deferredArticleFigures?.figures.some(missingPrintFigure);
}

// Exact traces encode the original pixel grid as many paths. Printing the paths
// individually can turn a short procedure into a very large, slow PDF.
function preparePrintTraces(group, figures = group.figures) {
  if (group.clearPrintTraces || group.signal.aborted) return;
  const canvases = [];
  // Readback needs a second RGBA buffer for the current drawing. A set of
  // small sheets needs at most 8 MB for that buffer, so it can retain up to
  // 80 MB of canvases without the peak allocation of a single large trace.
  const smallSheets = figures.every(({ img }) => img.naturalWidth * img.naturalHeight <= 2_000_000);
  let pixelsLeft = smallSheets ? 20_000_000 : 16_000_000;
  for (const { img } of figures) {
    const width = img.naturalWidth, height = img.naturalHeight;
    if (!img.currentSrc || !width || !height || width > 8192 || height > 8192 || width * height > pixelsLeft) continue;
    const transfer = globalThis.performance?.getEntriesByName?.(img.currentSrc, "resource")?.at(-1);
    if (!transfer?.serverTiming?.some(metric => metric.name === "workshop-figure-trace") ||
        (transfer.responseStatus != null && transfer.responseStatus !== 200)) continue;
    const canvas = element("canvas", undefined, "print-trace");
    canvas.width = width;
    canvas.height = height;
    try {
      const context = canvas.getContext("2d");
      if (!context) continue;
      context.drawImage(img, 0, 0);
      if (context.isContextLost?.()) continue;
      // During beforeprint Chromium can keep drawImage as SVG commands. Replace
      // that recording with its native pixels so the PDF embeds one bitmap.
      const pixels = context.getImageData(0, 0, width, height);
      canvas.width = width;
      context.putImageData(pixels, 0, 0);
      if (context.isContextLost?.()) continue;
      canvas.setAttribute("role", "img");
      canvas.setAttribute("aria-label", img.alt);
      img.before(canvas);
      canvases.push(canvas);
      pixelsLeft -= width * height;
    } catch {
      // Keep the original SVG if the browser cannot allocate or draw this bitmap.
    } finally {
      if (!canvas.isConnected) canvas.width = canvas.height = 0;
    }
  }
  if (!canvases.length) return;
  const clear = () => {
    group.signal.removeEventListener("abort", clear);
    for (const canvas of canvases) {
      canvas.remove();
      canvas.width = canvas.height = 0;
    }
    group.clearPrintTraces = null;
  };
  group.clearPrintTraces = clear;
  group.signal.addEventListener("abort", clear, { once: true });
}

function suspendOffscreenFigures(group) {
  // Browsers start lazy images during print, even in the hidden article behind the viewer.
  const suspended = new Map();
  for (const { img } of group.figures) {
    if (img.loading !== "lazy" || !img.isConnected || img.complete || img.currentSrc || !img.src) continue;
    suspended.set(img, img.src);
    img.removeAttribute("src");
  }
  if (!suspended.size) return;
  window.addEventListener("afterprint", () => {
    if (group !== deferredArticleFigures) return;
    for (const [img, url] of suspended)
      if (img.isConnected && !img.src) img.src = url;
  }, { once: true, signal: group.signal });
}

$("print").addEventListener("click", printArticle);
window.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.altKey || event.shiftKey || !(event.ctrlKey || event.metaKey) ||
      event.key.toLowerCase() !== "p" || !needsPrintFigures() || document.querySelector(".figure-viewer[open]")) return;
  event.preventDefault();
  if (!event.repeat) void printArticle();
});
window.addEventListener("beforeprint", () => {
  // The browser menu opens a synchronous preview. Never present a partial procedure.
  const reader = $("reader");
  delete reader.dataset.printIncomplete;
  const group = deferredArticleFigures;
  if (document.body.dataset.printable !== "true" || !group) return;
  const viewer = document.querySelector(".figure-viewer[open]");
  if (viewer) {
    if (needsPrintFigures()) suspendOffscreenFigures(group);
    const img = viewer.querySelector("img");
    if (img) preparePrintTraces(group, [{ img }]);
    return;
  }
  if (needsPrintFigures()) {
    reader.dataset.printIncomplete = "";
    releaseArticleFigures(group);
    return;
  }
  preparePrintTraces(group);
});
window.addEventListener("afterprint", () => {
  delete $("reader").dataset.printIncomplete;
  deferredArticleFigures?.clearPrintTraces?.();
});
window.addEventListener("popstate", () => void restoreHistoryEntry());
window.addEventListener("pagehide", () => invalidate());
let lifecycleCheck = null;
let readerCheck = null;
function refreshOwnedIndex() {
  const catalog = $("catalog");
  if (catalog.hidden || access !== "owned" || !indexPage || indexHydrating || pendingIndexPage?.current() ||
      sessionRequest || !session.state.authenticated || session.state.mode !== "firebase" ||
      trimArticleSearch($("search").value)) return null;
  const route = new URLSearchParams(location.search);
  if (route.get("configuration") !== vehicle?.id || route.get("region") !== vehicle.region ||
      ["article", "order", "view", "q"].some((key) => route.has(key))) return null;

  const focused = document.activeElement;
  const restoreFocus = catalog.contains(focused);
  const row = $("articles").contains(focused) ? focused.closest("[data-article-id]") : null;
  const anchor = uuid(row?.dataset.articleId) ? row.dataset.articleId : "";
  const offset = indexPage.offset;
  const page = anchor ? { indexAnchor: anchor } : { offset };
  const selection = scope();
  return operation(async (g) => {
    clearProtected();
    articlePage = offset / articlePageSize;
    show("welcome");
    renderPurchase();
    status("Checking your account…", { busy: true });
    const confirmed = await session.readCurrentIndex({
      signal: g.signal, selection, anchor, offset, category: articleCategory,
    }).catch(() => null);
    if (!g.current()) return;
    if (!confirmed) return bootstrap();
    await loadArticles(g, "", { ...page, firstIndex: bundledIndexForVehicle(confirmed.page, vehicle, page) });
    if (!g.current() || !restoreFocus || catalog.hidden || document.activeElement !== document.body) return;
    if (!anchor && focused.getClientRects().length && !focused.disabled)
      focused.focus({ preventScroll: true });
    else focusArticleIndex(anchor);
  }, () => restoreRoute());
}
function refreshLibrary() {
  const route = new URLSearchParams(location.search);
  if (route.get("view") !== "library" || route.has("order")) return null;
  const view = $("library");
  if (view.hidden || !viewGeneration?.current() || libraryPageRequest || sessionRequest || !session.state.authenticated ||
      session.state.mode !== "firebase") return null;
  const list = $("library-items");
  const visible = list.children.length;
  const focused = document.activeElement;
  const restoreFocus = view.contains(focused);
  const item = list.contains(focused) ? focused.closest("[data-library-item-id]")?.dataset.libraryItemId : "";
  return operation(async (g) => {
    clearProtected();
    status("Checking your account…", { busy: true });
    const confirmed = await session.readCurrentLibrary({ signal: g.signal, limit: Math.min(50, visible) })
      .catch(() => null);
    if (!g.current()) return;
    if (!confirmed) return bootstrap();
    await library(g, false, { initialPage: confirmed.page, position: { visible } });
    if (!g.current() || !restoreFocus || view.hidden || document.activeElement !== document.body) return;
    if (focusLibraryItem(item, focused.tagName === "BUTTON")) return;
    const target = focused.getClientRects().length ? focused : $("library-title");
    target.focus({ preventScroll: true });
  }, () => restoreRoute());
}
async function recheck(preservePicker = false) {
  if (
    !sessionEstablished ||
    openDemo ||
    signingIn ||
    document.visibilityState === "hidden" ||
    lifecycleCheck
  )
    return;
  const viewCheck = preservePicker ? null : refreshLibrary() ?? refreshOwnedIndex();
  lifecycleCheck = viewCheck ?? (preservePicker && !validScope(scope())
    ? checkAccount(undefined, true)
    : bootstrap(undefined, undefined, { preservePicker }));
  try {
    await lifecycleCheck;
  } finally {
    lifecycleCheck = null;
  }
}
async function handleReaderCheckError(error, g, keepReadable = false) {
  if (!g.current()) return;
  const denied = [401, 403, 410].includes(error.status);
  if (keepReadable && !denied && error.status !== 404 && readableArticle(currentArticle)) {
    showArticleReadStatus(currentArticle.id, currentArticle, true);
    return;
  }
  invalidate();
  if (denied) {
    await operation(async () => { throw error; }, () => restoreRoute());
  } else {
    await recheck();
  }
}
async function recheckReader(g) {
  const opened = currentArticle;
  const selected = scope();
  const scopeMatches = (configuration) =>
    configuration?.id === selected.configuration_id && configuration?.region === selected.region;
  const reader = $("reader");
  const focused = document.activeElement;
  const restoreFocus = () => {
    if (reader.contains(focused) && document.activeElement === document.body)
      focused.focus({ preventScroll: true });
  };
  const order = articleDetailOrder(g, opened.id);
  const { signal } = g;
  const releaseLayout = () => { delete reader.dataset.rechecking; };
  signal.addEventListener("abort", releaseLayout, { once: true });
  // Preserve the reading position while rechecking access.
  activePartRender?.abort();
  activeFigurePreview?.close();
  reader.dataset.rechecking = "";
  reader.hidden = true;
  document.body.dataset.printable = "false";
  try {
    const csrf = session.state.csrf;
    const detail = await requestArticleDetail(order, articleRequestPath(opened.id), {
      signal, preferShortPublicationCheck: true, retainedReaderSession: true,
    });
    if (!g.current()) return;
    const checked = acceptArticleDetail(order, detail);
    // The authorized detail can bind itself to the session already held by this tab.
    const hasBinding = checked === detail && detail.readerSession && csrf && globalThis.crypto?.subtle;
    const sameSession = hasBinding
      ? await matchesRetainedReaderSession(detail, csrf)
      : await session.matchesCurrentSession({ signal });
    if (!g.current()) return;
    const article = checked?.data?.article;
    if (!sameSession || !session.state.authenticated || session.state.mode !== "firebase" || session.state.csrf !== csrf ||
        detail.status !== 200 || !scopeMatches(detail.data?.configuration) ||
        article?.id !== opened.id || !readableArticle(article)) {
      invalidate();
      await recheck();
      return;
    }
    vehicle = detail.data.configuration;
    renderPurchase();
    delete reader.dataset.rechecking;
    show("reader");
    renderArticle(article, g, { configuration: checked.data.configuration });
    rememberIndexArticleReadiness(checked, g);
    if (!processingArticle(article) && (articleViewRevision(opened) !== articleViewRevision(article) ||
        opened.processing?.state !== article.processing?.state))
      showArticleReadStatus(opened.id, article);
    restoreFocus();
    if (processingArticle(article) && !order.loading) {
      // A background tab can exhaust the first read's budget.
      void loadArticle(opened.id, g, { verifiedDetail: checked })
        .catch((error) => handleReaderCheckError(error, g, true));
    }
  } catch (error) {
    await handleReaderCheckError(error, g);
  } finally {
    signal.removeEventListener("abort", releaseLayout);
    if (g.current()) releaseLayout();
  }
}
function recheckOnFocus() {
  const g = viewGeneration;
  if (g && readerCheck === g) return;
  const route = new URLSearchParams(location.search);
  if (session.state.mode === 'firebase' && !$('welcome').hidden && !currentOrder &&
      !route.has('order') && !route.has('view') && !route.has('article') &&
      (!validScope(scope()) || (route.get('configuration') === vehicle.id && route.get('region') === vehicle.region))) {
    void recheck(true);
    return;
  }
  if (!g?.current() || lifecycleCheck || !sessionEstablished || openDemo || signingIn ||
      document.visibilityState === "hidden" || !session.state.authenticated ||
      session.state.mode !== "firebase" || $("reader").hidden || !readableArticle(currentArticle) ||
      document.body.dataset.busy === "true") {
    void recheck();
    return;
  }
  readerCheck = g;
  void recheckReader(g).finally(() => {
    if (readerCheck === g) readerCheck = null;
  });
}
window.addEventListener("pageshow", (event) => {
  if (event.persisted) void recheck();
});
window.addEventListener("focus", recheckOnFocus);
const channel =
  typeof BroadcastChannel === "function"
    ? new BroadcastChannel("autodata-session-invalidation")
    : null;
channel?.addEventListener("message", (event) => {
  if (!openDemo && event.data === "invalidate") {
    invalidate();
    session.clear();
    void recheck();
  }
});
