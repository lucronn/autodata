import { highlightChanges } from "/workshop/admin/changes.mjs";
import { createSession } from "/workshop/auth.mjs";

const $ = id => document.getElementById(id);
const labels = {
  overview: "Overview", vehicles: "Vehicles", articles: "Articles",
  sources: "Sources", jobs: "Jobs", keys: "API keys", site: "Site settings",
};
const providers = { bankone: "Bank One", banktwo: "Bank Two" };
const filters = {
  vehicles: { indexed: "With articles", empty: "Without articles", captured: "With source copies", failed: "Source issues" },
  articles: { indexed: "Title only", captured: "Source only", published: "Published",
    below_target: "Below 90%", overall_only: "Overall score only", unscored: "No editable wording" },
  jobs: { attention: "Needs attention", active: "Queued or running", waiting_model: "Awaiting rewrite", completed: "Completed", needs_review: "Needs review", failed: "Failed", dead_letter: "Stopped", history: "History" },
};
const statuses = {
  ...filters.articles, ...filters.jobs, complete: "Complete", processing: "Processing",
  retry_scheduled: "Retry scheduled",
};
const number = n => Number(n).toLocaleString("en-US");
const human = s => s ? s.slice(0, 1).toUpperCase() + s.slice(1).toLowerCase().replaceAll("_", " ") : "";
const date = value => value ? new Date(value).toLocaleString(undefined, {
  month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit",
}) : "—";

function el(tag, className, ...children) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.append(...children.filter(child => child != null));
  return element;
}
const strong = text => el("strong", "", text);
const sub = text => text ? el("span", "sub", text) : null;
function button(label, click, style) {
  const b = el("button", style, label);
  b.type = "button";
  b.onclick = click;
  return b;
}
function path(section, params = {}) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value) search.set(key, value);
  }
  return "#" + section + (search.size ? "?" + search : "");
}
function link(text, section, params, style) {
  const a = el("a", style, text);
  a.href = path(section, params);
  return a;
}
function tag(status) {
  const tone = ["dead_letter", "failed", "needs_review", "rejected", "partial"].includes(status) ? "warning"
    : ["published", "completed", "complete", "approved"].includes(status) ? "success" : "neutral";
  return el("span", "tag " + tone, statuses[status] || human(status));
}
function card(title, action, body) {
  return el("section", "panel", el("div", "panel-title", el("h2", "", title), action), body);
}
function table(headings, rows, empty = "No matches. Try a different search or filter.") {
  if (!rows.length) return el("p", "empty", empty);
  return el("table", "",
    el("thead", "", el("tr", "", ...headings.map(h => el("th", "", h)))),
    el("tbody", "", ...rows.map(cells => el("tr", "", ...cells.map((cell, index) => {
      const td = el("td", "", cell);
      td.dataset.label = headings[index];
      return td;
    })))),
  );
}

let authorized = false;
let read;
let pending;
let submitting = false;
const session = createSession({
  onChange(state) {
    if (!state.authenticated && authorized) lock();
    $("login").hidden = state.authenticated || !state.available || Boolean(state.csrf);
    $("login").disabled = !state.ready;
    $("login").textContent = state.confirm ? "Confirm Google sign-in" : "Sign in with Google";
    $("switch").hidden = !state.authenticated && !state.csrf;
    $("retry").hidden = state.authenticated || state.ready || state.popupPending;
    $("auth-status").textContent = state.authenticated ? "Checking administrator access…"
      : state.message || "Use the Google account you chose for Workshop administration.";
  },
});

async function api(section, { params, body, signal } = {}) {
  const query = new URLSearchParams(params);
  const headers = { Accept: "application/json" };
  if (body) {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = session.state.csrf;
  }
  const timeout = AbortSignal.timeout(14000);
  const response = await fetch("/workshop/admin/api/" + section + (query.size ? "?" + query : ""), {
    method: body ? "POST" : "GET", cache: "no-store", redirect: "error",
    credentials: "same-origin", headers, body: body ? JSON.stringify(body) : undefined,
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  });
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 || response.status === 403) lock();
    throw new Error(data.message || data.error?.message || "Workshop could not complete this request.");
  }
  return data;
}

function lock() {
  authorized = false;
  closeKeyDialog();
  closeComparison();
  read?.abort();
  $("console").hidden = true;
  $("gate").hidden = false;
  $("claim").hidden = true;
  $("claim").reset();
  $("confirm").close();
  $("explanation").textContent = "";
  $("confirm").querySelector("form").reset();
  pending = null;
  $("content").replaceChildren();
  $("message").hidden = true;
  $("auth-status").textContent = "Your session changed. Check your access again.";
  $("retry").hidden = false;
}
async function checkAccess() {
  if (!session.state.authenticated) return;
  const csrf = session.state.csrf;
  try {
    const access = await api("access");
    if (session.state.csrf !== csrf) return;
    $("claim").hidden = !access.setup;
    if (!access.admin) {
      $("auth-status").textContent = access.setup
        ? "Enter the private setup code to make this Google account the Workshop administrator."
        : "This Google account does not have administrator access.";
      return;
    }
    authorized = true;
    $("gate").hidden = true;
    $("console").hidden = false;
    loadPage();
  } catch (error) {
    $("auth-status").textContent = error.message;
    $("retry").hidden = false;
  }
}
async function start() {
  lock();
  $("retry").hidden = true;
  $("auth-status").textContent = "Checking your session…";
  await session.bootstrap();
  await checkAccess();
}
$("login").onclick = async () => {
  await session.signIn();
  await checkAccess();
};
$("logout").onclick = $("switch").onclick = async () => {
  lock();
  await session.logout();
};
$("retry").onclick = start;
$("claim").onsubmit = async event => {
  event.preventDefault();
  const form = event.target;
  const code = form.elements.code.value.trim();
  form.reset();
  event.submitter.disabled = true;
  try {
    await api("claim", { body: { code } });
    await checkAccess();
  } catch (error) {
    $("auth-status").textContent = error.message;
  } finally {
    event.submitter.disabled = false;
  }
};

const comparison = $("comparison");
let comparisonRead;

function closeComparison() {
  comparisonRead?.abort();
  comparisonRead = null;
  comparison.close();
  $("copies").replaceChildren();
  $("compare-title").textContent = "";
  $("compare-context").textContent = "";
}
$("close-compare").onclick = closeComparison;
comparison.oncancel = event => {
  event.preventDefault();
  closeComparison();
};

async function openComparison(article) {
  comparisonRead?.abort();
  comparisonRead = new AbortController();
  const { signal } = comparisonRead;
  const copies = $("copies");
  $("compare-title").textContent = article.title || "Article";
  $("compare-context").textContent = article.vehicle;
  copies.replaceChildren(el("p", "empty", "Loading saved article…"));
  copies.setAttribute("aria-busy", "true");
  if (!comparison.open) comparison.showModal();
  try {
    const data = await api("compare", { params: { article: article.id }, signal });
    if (signal.aborted) return;
    $("compare-title").textContent = data.title || "Untitled article";
    $("compare-context").textContent = [data.vehicle, providers[data.provider]].filter(Boolean).join(" · ");
    renderComparison(data);
  } catch (error) {
    if (signal.aborted) return;
    const retry = button("Try again", () => openComparison(article));
    copies.replaceChildren(el("div", "empty", el("p", "", error.message), retry));
  } finally {
    if (!signal.aborted) copies.removeAttribute("aria-busy");
  }
}

function articlePane(title, timestamp, html, side) {
  const body = el("article", "copy-body");
  body.tabIndex = 0;
  body.setAttribute("aria-label", title);
  // Only the server's escaped block renderer supplies this markup. The
  // provider's original HTML and external media URLs never enter this view.
  const template = document.createElement("template");
  template.innerHTML = html;
  for (const image of template.content.querySelectorAll("img")) {
    image.loading = "lazy";
    image.decoding = "async";
    image.onerror = () => image.replaceWith(el("span", "small", "Image unavailable"));
  }
  for (const grid of template.content.querySelectorAll("table")) {
    const wrapper = el("div", "copy-scroll");
    grid.replaceWith(wrapper);
    wrapper.append(grid);
  }
  for (const heading of template.content.querySelectorAll('[data-kind="heading"] > p')) {
    heading.setAttribute("role", "heading");
    heading.setAttribute("aria-level", "4");
  }
  body.append(template.content);
  const header = el("div", "copy-heading", el("h3", "", title), sub(date(timestamp)));
  const panel = el("section", "copy " + side, header, body);
  return { panel, body };
}

function proseFieldLabel(path) {
  const [section, group, field, index] = path.split("/");
  switch (section) {
    case "summary": return "Summary";
    case "safety_and_alerts": return "Alert " + (Number(group) + 1);
    case "system_theory": return `Theory section ${Number(group) + 1}, point ${Number(index) + 1}`;
    case "tsb_context": return group === "affected_parts" ? "Affected part " + (Number(field) + 1) : human(group);
    default: {
      const label = section === "service_procedures" ? "Procedure" : "Diagnostic workflow";
      return `${label} ${Number(group) + 1}, step ${Number(index) + 1}`;
    }
  }
}

function passageLabel(path) {
  // Table rows can be arrays or objects with a cells property.
  const normalized = path.replace(/\/rows\/(\d+)\/(\d+)/g, "/rows/$1/cells/$2");
  const names = { blocks: "block", items: "item", rows: "row", cells: "column" };
  const parts = Array.from(normalized.matchAll(/\/(\w+)\/(\d+)/g),
    ([, kind, index]) => names[kind] + " " + (Number(index) + 1));
  return human(parts.join(", "));
}

function qualitySummary(score) {
  const { minimum, new_phrases, phrases, formatted, blocks } = score;
  const byPassage = Array.isArray(score.passages_below_minimum);
  const byField = Array.isArray(score.fields_below_minimum);
  const failed = byPassage ? score.passages_below_minimum : score.fields_below_minimum;
  const unit = byPassage ? "passage" : "field";
  function measure(label, changed, total) {
    // Never round a failing grade up to the minimum.
    const percent = total ? Math.floor(changed * 1000 / total) / 10 : null;
    const value = percent === null ? "N/A" : percent + "%";
    const below = percent === null ? !byField : percent < minimum;
    return el("strong", below ? "issue" : "", label + " " + value);
  }
  const issues = failed?.length
    ? el("strong", "issue", `${number(failed.length)} ${unit}${failed.length === 1 ? "" : "s"} below ${minimum}%`)
    : null;
  const header = el("summary", "", issues, measure("Overall wording", new_phrases, phrases),
    measure("Layout coverage", formatted, blocks),
    el("span", "", !byField && !byPassage && phrases ? "No field scores" : minimum + "% minimum"));
  const wording = phrases
    ? number(new_phrases) + " of " + number(phrases) + " editable phrases differ. We compare three words at a time and use shorter phrases for short instructions."
    : "This article has no editable phrases to score.";
  const format = number(formatted) + " of " + number(blocks) + " source blocks have a Workshop layout assigned. The reader groups related steps and hides repeated headings.";
  let scope = "This report has no individual field scores. The overall check excludes protected wording, technical values and the added introduction.";
  if (byPassage) {
    scope = "Each editable passage and the article as a whole must pass. Protected wording, required labels, technical values and the added introduction are excluded.";
  } else if (byField) {
    scope = "Each prose field, including the summary, must pass separately. Technical values, specifications, identifiers and tools are excluded.";
  }
  const label = byPassage ? passageLabel : proseFieldLabel;
  const locations = issues ? el("ul", "", ...failed.map(path => el("li", "", label(path)))) : null;
  return el("details", "quality", header, locations, el("p", "", [wording, scope, format].join(" ")));
}

function renderComparison(data) {
  const copies = $("copies");
  const metrics = data.quality ? [qualitySummary(data.quality)] : [];
  const source = articlePane("Original", data.captured_at, data.original, "original");
  if (!data.workshop) {
    const status = data.state === "failed" ? "Rewrite failed"
      : data.state === "needs_review" ? "Needs review" : "No published rewrite yet";
    const notice = data.state === "waiting_model"
      ? el("div", "copy-notice", jobStatus({ disposition: data.state }))
      : el("div", "copy-notice", strong(status), sub(jobReasons[data.error]));
    copies.replaceChildren(...metrics, notice, source.panel);
    return;
  }

  const result = articlePane("Workshop", data.published_at, data.workshop, "workshop-copy");
  const layout = data.quality?.layout;
  if (layout?.length === result.body.children.length) {
    for (const [index, role] of layout.entries()) {
      if (role) result.body.children[index].dataset.layout = role;
    }
  }
  const pages = el("div", "copy-pair", source.panel, result.panel);
  const sync = el("input");
  sync.type = "checkbox";
  sync.checked = true;
  const changes = el("input");
  changes.type = "checkbox";
  let marked = false;
  const highlight = el("label", "", changes, "Highlight changes");
  changes.onchange = () => {
    if (!marked) {
      marked = highlightChanges(source.body, result.body);
      if (!marked) {
        highlight.replaceChildren("Too long to highlight");
        return;
      }
    }
    pages.classList.toggle("show-changes", changes.checked);
  };

  const originalTab = button("Original", () => selectSide(false));
  const workshopTab = button("Workshop", () => selectSide(true));
  const tabs = el("div", "copy-tabs", originalTab, workshopTab);
  const settings = el("div", "copy-controls", tabs, highlight, el("label", "sync", sync, "Sync scrolling"));
  copies.replaceChildren(...metrics, settings, pages);

  // Preserve the reading position when switching versions on a small screen.
  function progress(body) {
    return body.scrollTop / Math.max(1, body.scrollHeight - body.clientHeight);
  }
  function selectSide(workshop) {
    if (originalTab.getAttribute("aria-pressed") === String(!workshop)) return;
    const from = workshop ? source.body : result.body;
    const to = workshop ? result.body : source.body;
    const position = progress(from);
    originalTab.setAttribute("aria-pressed", String(!workshop));
    workshopTab.setAttribute("aria-pressed", String(workshop));
    pages.classList.toggle("show-workshop", workshop);
    if (to.clientHeight) to.scrollTop = position * (to.scrollHeight - to.clientHeight);
  }
  selectSide(false);
  let last = source.body;
  const synced = new WeakMap();
  function follow(from, to) {
    if (!sync.checked || !from.clientHeight || !to.clientHeight) return;
    to.scrollTop = progress(from) * (to.scrollHeight - to.clientHeight);
    synced.set(to, to.scrollTop);
  }
  for (const [from, to] of [[source.body, result.body], [result.body, source.body]]) {
    from.onscroll = () => {
      const expected = synced.get(from);
      synced.delete(from);
      if (expected === from.scrollTop) return;
      last = from;
      follow(from, to);
    };
  }
  sync.onchange = () => follow(last, last === source.body ? result.body : source.body);
}

function confirmAction(title, explanation, label, section, body) {
  pending = { section, body };
  $("prompt").textContent = title;
  $("explanation").textContent = explanation;
  $("continue").textContent = label;
  $("continue").classList.toggle("revoke", section === "revoke-key");
  const managed = section === "revoke-key" && body.confirm_managed;
  $("managed-confirm").hidden = !managed;
  const confirmation = $("confirm").querySelector("[name=confirmation]");
  confirmation.disabled = !managed;
  confirmation.required = managed;
  confirmation.value = "";
  $("reason-label").hidden = section !== "reviews";
  const reason = $("confirm").querySelector("textarea");
  reason.value = "";
  reason.required = section === "reviews";
  $("action-error").hidden = true;
  $("confirm").showModal();
}
$("cancel").onclick = () => $("confirm").close();
$("confirm").oncancel = event => { if (submitting) event.preventDefault(); };
$("confirm").querySelector("form").onsubmit = async event => {
  event.preventDefault();
  if (submitting || !authorized) return;
  const { section, body } = pending;
  if (section === "reviews") body.reason = event.target.elements.reason.value.trim();
  submitting = $("continue").disabled = $("cancel").disabled = true;
  try {
    const result = await api(section, { body });
    $("confirm").close();
    loadPage(section === "revoke-key" ? "API key revoked." : result.message);
  } catch (error) {
    $("action-error").hidden = false;
    $("action-error").textContent = error.message;
  } finally {
    submitting = $("continue").disabled = $("cancel").disabled = false;
  }
};

function sourceTable(data, full) {
  const rows = data.sources.map(s => {
    const provider = { provider: s.provider };
    const name = link(providers[s.provider], "articles", provider);
    const issues = link(number(s.failed), "jobs", { ...provider, status: "attention" }, s.failed ? "issue" : "");
    const values = [
      el("div", "", name, full ? sub("Updated " + date(s.updated_at)) : null),
      link(number(s.vehicles), "vehicles", { ...provider, status: "indexed" }),
      link(number(s.articles), "articles", provider), number(s.captured),
      link(number(s.published), "articles", { ...provider, status: "published" }), issues,
    ];
    if (full) values.push(link("Inspect jobs", "jobs", provider, "action"));
    return values;
  });
  const headings = ["Source", "Vehicles", "Titles", "Source copies", "Published", "Job issues"];
  if (full) headings.push("");
  return table(headings, rows);
}

const jobReasons = {
  MODEL_TRANSPORT_FAILED: "Workshop received no usable reply from the rewrite service.",
  MODEL_PAYMENT_REQUIRED: "The rewrite service rejected the request for billing or quota reasons.",
  MODEL_ACCESS_DENIED: "The rewrite service denied model access.",
  MODEL_RATE_LIMITED: "The rewrite request hit a rate limit.",
  MODEL_NOT_CONFIGURED: "The rewrite service was unavailable.",
  REWRITE_FIGURE_REFERENCE_MUTATION: "The draft changed a figure reference.",
  MODEL_CONFIGURATION_INVALID: "Check the rewrite request and model settings.",
  REWRITE_IMMUTABLE_PROSE: "Protected wording prevents a 90% rewrite. Review the original article.",
  REWRITE_ACTION_MUTATION: "The draft changed a required action.",
  REWRITE_QUALIFIER_MUTATION: "The draft changed a condition or exception.",
  REWRITE_UNCHANGED: "The draft repeated the source wording.",
  REWRITE_WORDING_BELOW_90: "The draft missed the 90% wording requirement.",
  ARTICLE_EXTRACTION_VALUE_MISMATCH: "The extracted article failed a technical value check.",
  ARTICLE_EXTRACTION_BINDING_MISMATCH: "The saved extraction no longer matches the source.",
  ARTICLE_EXTRACTION_PROSE_MISMATCH: "The rewritten prose could not be matched to the source fields.",
  REWRITE_WORDING_UNSCORABLE: "No editable wording to score. Review the source.",
  REWRITE_LAYOUT_BELOW_90: "Fewer than 90% of source blocks have a Workshop layout assigned.",
  REWRITE_PROSE_TOO_SIMILAR: "The draft copied too much source text.",
  REWRITE_TECHNICAL_MUTATION: "The draft changed technical details.",
  REWRITE_SPEC_SCOPE_MUTATION: "The draft changed which steps a specification applies to.",
  SOURCE_ONLY_REPROJECTION: "The source was saved for review without a rewritten draft.",
  INVALID_ARTICLE_BODY: "Workshop could not extract a usable article from the source.",
  INVALID_UPSTREAM_RESPONSE: "The source returned an invalid response.",
  UPSTREAM_UNAVAILABLE: "The source request could not be completed.",
  ASSET_STORAGE_UNAVAILABLE: "Workshop could not save the source files.",
  UNRESOLVED_CONFIGURATION: "The source could not be matched to an exact vehicle configuration.",
  PROSE_CANARY_CAPTURE_STOP: "A test capture was stopped.",
};

function jobStatus(job) {
  if (job.disposition === "waiting_model") {
    return el("div", "job-status", tag("waiting_model"),
      sub("Source saved. Eligible articles are rewritten when capacity opens."));
  }
  const archived = job.disposition === "history";
  const status = archived || job.disposition === "retry_scheduled" ? job.disposition : job.status;
  const detail = job.detail || "";
  let reason = jobReasons[job.error] || human(job.error);
  if (detail === "MERCURY_HTTP_ERROR HTTP 402") reason = jobReasons.MODEL_PAYMENT_REQUIRED;
  const diagnostic = detail.match(/HTTP \d{3}$/)?.[0] || human(detail.replace(/^(MERCURY|OPENAI)_/, ""));
  const summary = [archived && human(job.status), reason, diagnostic].filter(Boolean).join(" · ");
  return el("div", "job-status", tag(status), sub(job.rewrite_model), sub(summary));
}

function rewriteAlert(error) {
  const denied = error === "MODEL_ACCESS_DENIED";
  const account = el("a", "", denied ? "Check API keys ↗" : "Check billing ↗");
  account.href = denied ? "https://platform.openai.com/api-keys" : "https://platform.openai.com/settings/organization/billing/overview";
  account.target = "_blank";
  account.rel = "noopener noreferrer";
  return el("aside", "rewrite-alert",
    el("div", "", strong(denied ? "OpenAI denied access to GPT-6.1 Terra" : "OpenAI rejected a rewrite for billing or quota reasons"),
      el("p", "", (denied ? "Check the API key and project access to Terra." : "Check the OpenAI account’s billing status and remaining quota.") +
        " Automatic rewrites pause for up to an hour. Workshop continues to save new articles.")),
    el("div", "stack", link("View affected jobs", "jobs", { q: "OpenAI " + error }), account),
  );
}

function jobsTable(items, recent = false) {
  return table(["Job", "Source", "Status", "Updated"], items.map(job => {
    const name = job.title || human(job.kind);
    const scope = job.vehicle_id ? link(job.vehicle, "vehicles", { vehicle: job.vehicle_id }, "sub") : sub(job.vehicle);
    return [
      el("div", "", strong(name), scope,
        !recent ? sub([human(job.kind), human(job.phase)].filter(Boolean).join(" · ")) : null,
        job.article_id ? button("View article", () => openComparison({ ...job, id: job.article_id }), "job-article") : null),
      link(providers[job.provider], "jobs", { provider: job.provider }),
      jobStatus(job), date(job.updated_at),
    ];
  }), recent ? "No jobs yet." : "No jobs match these filters.");
}

function overview(data) {
  function metric(label, count, note, section, params, style) {
    const item = link(label, section, params, style);
    item.append(strong(number(count)), sub(note));
    return item;
  }
  return [
    el("section", "metrics",
      metric("US vehicles", data.vehicles, number(data.indexed) + " with titles", "vehicles"),
      metric("Article titles", data.articles, number(data.captured) + " source copies", "articles"),
      metric("Published", data.published, "View articles →", "articles", { status: "published" }),
      metric("Jobs to review", data.attention, "Check queue →", "jobs", { status: "attention" }, data.attention ? "warn" : ""),
    ),
    ...(data.rewrite_alert ? [rewriteAlert(data.rewrite_alert)] : []),
    card("Source coverage", link("Manage sources →", "sources"), sourceTable(data, false)),
    card("Recent jobs", el("div", "stack",
      data.waiting_model > 0 ? link(number(data.waiting_model) + " awaiting rewrite", "jobs", { status: "waiting_model" }) : null,
      link("All jobs →", "jobs")), jobsTable(data.recent, true)),
  ];
}

function vehiclesTable(items) {
  return table(["Vehicle", "Sources", "Titles", "Source copies", "Published", "Actions"], items.map(v => {
    const scope = { vehicle: v.id };
    const sources = v.sources.map(s => {
      const state = s.status === "complete" && !s.articles ? "No match" : s.error ? human(s.error) : human(s.status);
      return el("div", s.error ? "issue" : "", providers[s.provider] + " · " + state);
    });
    const actions = el("div", "stack", link("Jobs", "jobs", scope));
    if (v.can_index) actions.prepend(button("Start index", () => confirmAction(
      "Index this vehicle?", v.label + ". Workshop will request missing lists of article titles from the configured sources.",
      "Start index", "index", { vehicle_id: v.id },
    )));
    return [
      el("div", "", strong(v.label), !v.eligible ? sub("Configuration needs review") : null),
      sources.length ? el("div", "small", ...sources) : "No index yet",
      v.indexed ? link(number(v.indexed), "articles", scope) : "0",
      number(v.captured), number(v.published), actions,
    ];
  }));
}

function articlesTable(items) {
  return table(["Article", "Source", "Stage", "Updated", "Actions"], items.map(a => {
    const scope = { vehicle: a.vehicle_id };
    const vehicle = a.vehicle_id ? link(a.vehicle, "vehicles", scope, "sub") : sub(a.vehicle);
    const action = a.can_prepare ? button("Prepare", () => confirmAction(
      "Prepare this article?", a.title + " · " + a.vehicle + ". This starts a source request and may use paid provider capacity.",
      "Prepare article", "prepare", { vehicle_id: a.vehicle_id, article_id: a.id },
    )) : a.has_job && a.vehicle_id ? link("Vehicle jobs", "jobs", { ...scope, provider: a.provider }) : "—";
    const saved = a.status === "published" || a.status === "captured";
    const inspect = saved ? button(a.status === "published" ? "Compare" : "View original", () => openComparison(a)) : null;
    return [el("div", "", strong(a.title || "Untitled article"), vehicle),
      providers[a.provider], tag(a.status), date(a.updated_at),
      el("div", "stack", inspect, saved && action === "—" ? null : action)];
  }));
}

function select(name, label, options, value) {
  const field = el("select");
  field.name = name;
  field.setAttribute("aria-label", label);
  if (label) field.add(new Option(label, ""));
  for (const [key, text] of Object.entries(options)) field.add(new Option(text, key));
  field.value = value || "";
  return field;
}

function list(section, params, data) {
  const search = el("input");
  search.type = "search";
  search.name = "q";
  search.maxLength = 160;
  search.placeholder = { vehicles: "Year, make, model or trim", articles: "Article title, ID or vehicle", jobs: "Job, vehicle or error" }[section];
  search.setAttribute("aria-label", search.placeholder);
  search.value = params.q || "";
  const source = select("provider", "All sources", providers, params.provider);
  const status = select("status", "All statuses", filters[section], params.status);
  const form = el("form", "filters", search, source, status, el("button", "primary", "Search"));
  form.onsubmit = event => {
    event.preventDefault();
    location.hash = path(section, { vehicle: params.vehicle, ...Object.fromEntries(new FormData(form)) });
  };
  source.onchange = status.onchange = () => form.requestSubmit();
  const offset = Number(params.offset || 0);
  const page = change => path(section, { ...params, offset: Math.max(0, offset + change) });
  const previous = button("Previous", () => location.hash = page(-25));
  const next = button("Next", () => location.hash = page(25));
  previous.disabled = offset === 0;
  next.disabled = offset + data.items.length >= data.total;
  const count = data.items.length ? number(offset + 1) + "–" + number(offset + data.items.length) + " of " + number(data.total) : "0 shown";
  const context = params.vehicle ? data.items[0]?.vehicle || data.items[0]?.label || "Selected vehicle" : "";
  const header = el("div", "summary", el("span", "", [context, count].filter(Boolean).join(" · ")),
    Object.keys(params).length ? link("Clear filters", section) : null);
  const render = { vehicles: vehiclesTable, articles: articlesTable, jobs: jobsTable }[section];
  return [form, el("section", "panel", header, render(data.items),
    data.total > 25 || offset ? el("div", "pagination", previous, next) : null)];
}

function sourcesPage(data, reviews, status = "pending") {
  const tabs = el("div", "tabs");
  for (const key of ["pending", "approved", "rejected"]) {
    const tab = link(human(key), "sources", { status: key });
    if (key === status) tab.setAttribute("aria-current", "page");
    tabs.append(tab);
  }
  const rows = reviews.items.map(item => {
    const decision = action => button(human(action), () => confirmAction(
      human(action) + " this " + item.kind + "?",
      item.kind === "quarantine"
        ? action === "approve" ? "Approval lifts this quarantine and may make the linked content available." : "Rejection keeps this source in quarantine."
        : "This records your final decision on the source conflict.",
      human(action), "reviews", { decision: action, id: item.id },
    ));
    return [
      el("div", "", strong(human(item.reason_code)), sub(human(item.kind)), sub(item.article_id || item.id)),
      el("div", "", item.snapshots + " snapshots · " + item.evidence + " evidence records",
        item.similarity != null ? sub(Math.round(100 * item.similarity) + "% similarity") : null),
      date(item.updated_at),
      item.status === "pending" ? el("div", "stack", decision("approve"), decision("reject")) : tag(item.status),
    ];
  });
  const body = table(["Review", "Evidence", "Updated", "Decision"], rows, "No " + status + " source reviews.");
  return [
    card("Provider coverage", null, sourceTable(data, true)),
    card("Source reviews", tabs, el("div", "", body, reviews.has_more ? el("p", "empty", "Showing the oldest 50 reviews.") : null)),
  ];
}

const keyDialog = $("key-dialog");
const keyForm = $("new-key");

function closeKeyDialog() {
  $("key-secret").value = "";
  $("copy-status").textContent = "";
  $("issued-key").hidden = true;
  keyForm.hidden = false;
  keyForm.reset();
  $("key-error").hidden = true;
  $("create-key").disabled = $("cancel-key").disabled = false;
  keyDialog.close();
}

function newKey(service) {
  $("key-title").textContent = "Create " + providers[service] + " key";
  keyForm.dataset.service = service;
  keyDialog.showModal();
}

$("cancel-key").onclick = closeKeyDialog;
$("close-key").onclick = () => loadPage();
keyDialog.oncancel = event => {
  event.preventDefault();
  if ($("create-key").disabled) return;
  if ($("issued-key").hidden) closeKeyDialog();
  else loadPage();
};

keyForm.oninput = () => { $("key-error").hidden = true; };
keyForm.onsubmit = async event => {
  event.preventDefault();
  if (!authorized || $("create-key").disabled) return;
  const { signal } = read;
  const service = keyForm.dataset.service;
  const label = keyForm.elements.label.value.trim();
  const expires = keyForm.elements.expires.value;
  const error = $("key-error");
  error.hidden = true;
  $("create-key").disabled = $("cancel-key").disabled = true;
  try {
    if (!label) throw new Error("Enter a key name.");
    if (expires && !(Date.parse(expires) > Date.now())) throw new Error("Choose a future expiration time.");
    const body = { service, label, expires_at: expires ? new Date(expires).toISOString() : null };
    const result = await api("keys", { body, signal });
    if (signal.aborted) return;
    keyForm.hidden = true;
    $("key-title").textContent = providers[service] + " key created";
    $("key-secret").value = result.secret;
    $("issued-key").hidden = false;
    $("copy-key").focus();
  } catch (ex) {
    if (signal.aborted) return;
    error.textContent = ex.message;
    error.hidden = false;
  } finally {
    if (!signal.aborted) $("create-key").disabled = $("cancel-key").disabled = false;
  }
};

$("copy-key").onclick = async () => {
  const input = $("key-secret");
  const { signal } = read;
  try {
    await navigator.clipboard.writeText(input.value);
    if (!signal.aborted) $("copy-status").textContent = "Copied.";
  } catch {
    if (signal.aborted) return;
    input.focus();
    input.select();
    $("copy-status").textContent = "Copy the selected key manually.";
  }
};

function revokeKey(key) {
  const impact = key.managed
    ? "Workshop uses this key for " + providers[key.service] + ". Revoking it may interrupt vehicle and article requests."
    : "Applications using this key will immediately lose access to " + providers[key.service] + ".";
  confirmAction("Revoke “" + key.label + "”?", impact, "Revoke key", "revoke-key",
    { id: key.id, confirm_managed: key.managed });
}

function keysPage(data) {
  return Object.entries(providers).map(([service, name]) => {
    const create = button("Create key", () => newKey(service), "primary");
    create.setAttribute("aria-label", "Create " + name + " key");
    const rows = data.keys.filter(key => key.service === service).map(key => {
      const active = key.status === "active";
      const revoke = active ? button("Revoke", () => revokeKey(key), "revoke") : null;
      revoke?.setAttribute("aria-label", "Revoke " + key.label);
      return [
        el("div", "", strong(key.label), el("code", "key-prefix", key.prefix + "…"),
          key.managed && active ? sub("Powers Workshop") : null),
        el("div", "", el("span", "tag " + (active ? "success" : "neutral"), human(key.status)),
          key.revoked_at ? sub(date(key.revoked_at)) : null),
        date(key.created_at), key.last_used_at ? date(key.last_used_at) : "Never",
        key.expires_at ? date(key.expires_at) : "Never", revoke,
      ];
    });
    const list = table(["Key name", "Status", "Created", "Last used", "Expires", ""], rows, "No keys for " + name + ".");
    return card(name, create, el("div", "key-list", list));
  });
}

function sitePage(data) {
  const [live, ...previous] = data.versions;
  const draft = {};
  const form = el("form", "editor");
  const preview = el("div", "preview");
  const submit = el("button", "primary", "Publish changes");
  function update() {
    preview.replaceChildren(
      ...(draft.notice.value.trim() ? [el("aside", "", draft.notice.value)] : []),
      el("h3", "", draft.heading.value), el("p", "", draft.description.value),
    );
    submit.disabled = Object.entries(draft).every(([name, field]) => field.value.trim() === live[name]);
  }
  for (const [name, label, limit] of [
    ["heading", "Page heading", 80], ["description", "Introduction", 200], ["notice", "Site notice (optional)", 240],
  ]) {
    const input = el(name === "heading" ? "input" : "textarea");
    if (name !== "heading") input.rows = 3;
    input.value = live[name];
    input.maxLength = limit;
    input.required = name !== "notice";
    input.oninput = update;
    draft[name] = input;
    form.append(el("label", "", label, input));
  }
  function populate(revision) {
    for (const [name, input] of Object.entries(draft)) input.value = revision[name];
    update();
    draft.heading.focus();
  }
  form.append(sub("Clear the notice and publish to remove it from Workshop."),
    el("div", "actions", button("Reset", () => populate(live)), submit));
  form.onsubmit = event => {
    event.preventDefault();
    const body = { version: live.version };
    for (const [name, field] of Object.entries(draft)) body[name] = field.value.trim().replace(/[\r\n]+/g, " ");
    confirmAction("Publish these changes?", "Visitors will see the updated text when they next load Workshop.", "Publish", "site", body);
  };
  update();
  const checkout = data.simulation ? "Simulated checkout" : data.test_checkout ? "Test checkout" : "";
  const history = data.versions.map(v => [
    el("div", "", strong(v.heading), sub(v.description)), v.notice || "—", date(v.published_at),
    v === live ? tag("published") : button("Load as draft", () => populate(v)),
  ]);
  return [
    card("Workshop homepage", sub(checkout), el("div", "settings", form, el("div", "", el("h2", "", "Preview"), preview))),
    previous.length ? card("Recent versions", null, table(["Page", "Notice", "Published", ""], history)) : null,
  ].filter(Boolean);
}

async function loadPage(message = "") {
  if (!authorized) return;
  closeKeyDialog();
  closeComparison();
  read?.abort();
  read = new AbortController();
  const { signal } = read;
  const [requested, search] = location.hash.slice(1).split("?");
  const section = Object.hasOwn(labels, requested) ? requested : "overview";
  const params = Object.fromEntries(new URLSearchParams(search));
  const content = $("content");
  if (!submitting) $("confirm").close();
  $("sidebar").classList.remove("expanded");
  $("menu").setAttribute("aria-expanded", "false");
  for (const item of document.querySelectorAll("#navigation > a")) {
    if (item.hash === "#" + section) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  document.title = labels[section] + " · Workshop Admin";
  $("heading").textContent = labels[section];
  $("heading").focus({ preventScroll: true });
  $("message").hidden = !message;
  $("message").textContent = message;
  $("refresh").disabled = true;
  $("asof").textContent = "Loading…";
  content.setAttribute("aria-busy", "true");
  content.replaceChildren();
  window.scrollTo(0, 0);
  try {
    let nodes;
    if (section === "sources") {
      const [data, reviews] = await Promise.all([
        api("overview", { signal }), api("reviews", { signal, params }),
      ]);
      nodes = sourcesPage(data, reviews, params.status);
    } else {
      const data = await api(section, { signal, params });
      if (section === "keys") nodes = keysPage(data);
      else if (section === "site") nodes = sitePage(data);
      else if (section === "overview") nodes = overview(data);
      else nodes = list(section, params, data);
    }
    if (signal.aborted) return;
    content.replaceChildren(...nodes);
    $("asof").textContent = "Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  } catch (error) {
    if (signal.aborted) return;
    $("asof").textContent = "";
    content.replaceChildren(el("div", "empty panel", el("p", "", error.message),
      button("Try again", () => loadPage()), search ? link("Clear filters", section) : null));
  } finally {
    if (!signal.aborted) {
      content.removeAttribute("aria-busy");
      $("refresh").disabled = false;
    }
  }
}

$("menu").onclick = () => {
  const expanded = $("sidebar").classList.toggle("expanded");
  $("menu").setAttribute("aria-expanded", String(expanded));
};
$("navigation").addEventListener("click", event => {
  if (event.target.closest("a,button")) {
    $("sidebar").classList.remove("expanded");
    $("menu").setAttribute("aria-expanded", "false");
  }
});
$("refresh").onclick = () => loadPage();
addEventListener("hashchange", () => loadPage());
addEventListener("pagehide", lock);
addEventListener("pageshow", event => { if (event.persisted) start(); });
start();
