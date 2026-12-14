import { requestJSON } from "./catalog.mjs";
import { validScope, uuid } from "./commerce.mjs";

// Read only the public index. Opening the link starts a separate read-only
// navigation, so preview data never becomes a customer's owned index.
export async function publicArticleCount(scope, signal) {
  if (!validScope(scope)) return null;
  const { configuration_id: id, region } = scope;
  const result = await requestJSON(
    `/v1/catalog/vehicles/${id}/articles?region=${region}&demo=1`,
    {
      signal,
      headers: { Prefer: "workshop-demo-readable-index" },
      fetcher: (path, options) => fetch(path, { ...options, credentials: "omit" }),
    },
  );
  if (result?.configuration?.id !== id || result.configuration.region !== region ||
      !Array.isArray(result.items)) return null;
  return result.items.filter(item => item?.availability === "available" && uuid(item.id)).length;
}

function articleCount(count) {
  return `${count} ${count === 1 ? "article" : "articles"}`;
}

export function showPublicManuals() {
  const manuals = document.getElementById("public-manuals");
  const selected = document.getElementById("selected-preview");
  document.getElementById("welcome-intro").hidden = true;
  manuals.hidden = false;

  for (const link of manuals.querySelectorAll("a")) {
    const params = new URL(link.href).searchParams;
    const scope = { configuration_id: params.get("configuration"), region: params.get("region") };
    publicArticleCount(scope).then(count => {
      if (count > 0) link.querySelector("span").textContent = articleCount(count);
    }).catch(() => {
      // The full index can retry an unavailable count when the link is opened.
    });
  }

  let pending;
  let currentKey;
  return function selectPreview(scope) {
    const key = validScope(scope) ? `${scope.configuration_id}/${scope.region}` : null;
    if (key === currentKey) return;
    currentKey = key;
    pending?.abort();
    selected.hidden = true;
    selected.removeAttribute("href");
    if (!key) return;

    pending = new AbortController();
    const { signal } = pending;
    publicArticleCount(scope, signal).then(count => {
      if (signal.aborted || !count) return;
      selected.href = `/workshop?demo=1&configuration=${scope.configuration_id}&region=${scope.region}`;
      selected.textContent = `Read ${articleCount(count)} without signing in`;
      selected.hidden = false;
    }).catch(() => {
      // A public preview is optional. The account path remains available.
    });
  };
}
