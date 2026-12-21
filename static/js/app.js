// Shared utilities: toast, fetchJSON, escapeHTML, date helpers, modal helpers.
window.king = window.king || {};

// ---- Date helpers (centralized; week.js + shopping.js consume these) ----
king.timezone = document.documentElement.dataset.timezone || "Europe/Dublin";
king.preparedShelfLifeDays = Math.max(
  1, Number(document.documentElement.dataset.preparedShelfLife || 4)
);
king.frozenShelfLifeDays = Math.max(
  1, Number(document.documentElement.dataset.frozenShelfLife || 90)
);
king.isoToday = () => {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: king.timezone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
};
king.mondayOf = (iso) => {
  const d = new Date(iso + "T00:00:00Z");
  const day = (d.getUTCDay() + 6) % 7;       // Mon = 0
  d.setUTCDate(d.getUTCDate() - day);
  return d.toISOString().slice(0, 10);
};
king.addDays = (iso, n) => {
  const d = new Date(iso + "T00:00:00Z");
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
};
king.formatNumber = (value) => {
  const n = Number(value);
  if (!Number.isFinite(n)) return "0";
  return Number.isInteger(n) ? String(n) : n.toFixed(1).replace(/\.0$/, "");
};

// A whole-number nutrition value, or "—" when it is unknown (null). Never
// prints 0 for a missing value (king.formatNumber would).
king.nutritionValue = (value) => {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? String(Math.round(n)) : "—";
};

// "1,850 / 2,000 kcal · 120 / 130 g protein (2 of 3 known)" for one day's
// or the week's totals ({kcal, protein_g, kcal_known, protein_known, count,
// target_kcal, target_protein_g}). Only known values are in the sums: an
// unknown is never printed as 0. "—" when neither macro is known.
king.nutritionTotalsText = (totals) => {
  const t = totals || {};
  const fmt = (value) => Number(value).toLocaleString("en-US", { maximumFractionDigits: 0 });
  const known = (value) => value !== null && value !== undefined && Number.isFinite(Number(value));
  const part = (value, target, unit) => {
    if (!known(value)) return null;
    return known(target) ? `${fmt(value)} / ${fmt(target)} ${unit}` : `${fmt(value)} ${unit}`;
  };
  const kcal = part(t.kcal, t.target_kcal, "kcal");
  const protein = part(t.protein_g, t.target_protein_g, "g protein");
  if (!kcal && !protein) {
    return Number(t.count) > 0 ? `— (0 of ${t.count} known)` : "—";
  }
  let text = [kcal || "— kcal", protein || "— g protein"].join(" · ");
  const count = Number(t.count) || 0;
  const kcalKnown = Number(t.kcal_known) || 0;
  const proteinKnown = Number(t.protein_known) || 0;
  if (kcalKnown === proteinKnown && kcalKnown < count) {
    text += ` (${kcalKnown} of ${count} known)`;
  } else if (kcalKnown !== proteinKnown) {
    text += ` (kcal ${kcalKnown} of ${count} known, protein ${proteinKnown} of ${count} known)`;
  }
  return text;
};

// The proposal review's day lines and week line, as HTML.
king.proposalTotalsHTML = (totals) => {
  if (!totals || !totals.week) return "";
  const days = Object.entries(totals.days || {}).filter(([, t]) => t.count > 0 || t.target_kcal);
  return `<div class="plan-totals" aria-label="Day and week totals">
    <p class="plan-totals-week num"><strong>Week</strong> ${king.escapeHTML(king.nutritionTotalsText(totals.week))}</p>
    ${days.map(([date, t]) => `<p class="plan-totals-day num"><span>${king.escapeHTML(date.slice(5))}</span> ${king.escapeHTML(king.nutritionTotalsText(t))}</p>`).join("")}
  </div>`;
};

// "650 kcal · 40g P · <note>" for one planned or proposed meal; an unknown
// macro prints "—", never 0.
king.mealNutritionText = (item) => {
  const protein = king.nutritionValue(item.protein_g);
  return [
    `${king.nutritionValue(item.kcal)} kcal`,
    // "15g P" when known, "— g P" when unknown.
    protein === "—" ? "— g P" : `${protein}g P`,
    item.nutrition_note || null,
  ].filter(Boolean).join(" · ");
};

king.proposalPicksHTML = (proposal) => {
  const labels = {
    breakfast: "Breakfast",
    lunch: "Lunch",
    dinner: "Dinner",
    snack: "Snack",
  };
  const picks = [];
  Object.entries(proposal.plan || {}).forEach(([date, slots]) => {
    Object.entries(slots || {}).forEach(([slot, item]) => {
      if (!item || item.preserved) return;
      picks.push({ date, slot, item });
    });
  });
  const totalsHTML = king.proposalTotalsHTML(proposal.totals);
  if (!picks.length) {
    return totalsHTML + '<p class="hint">No new picks in this proposal.</p>';
  }
  return totalsHTML + `<div class="proposal-picks" aria-label="Proposed meals">
    ${picks.map(({ date, slot, item }) => {
      const when = `<span class="proposal-pick-when num">${king.escapeHTML(date.slice(5))}<br>${king.escapeHTML(labels[slot] || slot)}</span>`;
      if (item.empty) {
        // An empty slot ({empty: true}): why, from the largest exclusion.
        return `<div class="proposal-pick is-empty">
        ${when}
        <span class="proposal-pick-meal"><strong>No pick</strong><small>${king.escapeHTML(item.hint || item.reason || "No eligible recipe")}</small></span>
      </div>`;
      }
      // A flagged repeat carries "repeat — nothing else fits this slot"
      // as its first reason.
      const reasons = (item.reasons || ["Best available fit"]).join(" · ");
      const nutrition = king.mealNutritionText(item);
      return `<div class="proposal-pick${item.repeat ? " is-repeat" : ""}">
        ${when}
        <span class="proposal-pick-meal"><strong>${king.escapeHTML(item.name || "Recipe")}</strong><small class="num">${king.escapeHTML(nutrition)}</small><small>${king.escapeHTML(reasons)}</small></span>
      </div>`;
    }).join("")}
  </div>`;
};

// The Swap dialog's list (B1 step 12) for GET
// /api/plan/<date>/<slot>/alternatives: one button per alternative (name,
// kcal, reasons), best first; when there is none, the reason why. A flagged
// repeat carries "repeat — nothing else fits this slot" as its first reason.
king.swapAlternativesHTML = (data) => {
  const items = data?.alternatives || [];
  if (!items.length) {
    return `<p class="hint">${king.escapeHTML(data?.hint || "No other recipe fits this slot.")}</p>`;
  }
  const note = data.repeat
    ? '<p class="hint">Nothing else fits this slot: these repeat a recipe from this week.</p>'
    : "";
  return note + items.map((item) => {
    const id = Number(item.recipe_id);
    const reasons = (item.reasons || ["Best available fit"]).join(" · ");
    return `<button type="button" class="recipe-pick swap-pick${item.repeat ? " is-repeat" : ""}" data-swap-rid="${Number.isFinite(id) ? id : ""}">
      <span class="swap-pick-meal"><strong>${king.escapeHTML(item.name || "Recipe")}</strong><small class="num">${king.escapeHTML(king.mealNutritionText(item))}</small><small>${king.escapeHTML(reasons)}</small></span>
    </button>`;
  }).join("");
};

king.icons = () => {
  if (!window.lucide || !document.querySelector("i[data-lucide]")) return;
  window.lucide.createIcons({
    attrs: {
      "aria-hidden": "true",
      "stroke-width": 1.75,
    },
  });
};

// ---- Italian tooltip on TAP (mobile) ----
// `title=` only works on desktop hover. Bind a click handler that surfaces
// the title via a quick toast on mobile so taps reveal the translation
// instead of doing nothing. Audit L10.
document.addEventListener("click", (e) => {
  const el = e.target.closest(".has-it[title], .recipe-title-it[title]");
  if (!el) return;
  const it = el.getAttribute("title");
  if (!it) return;
  // Only fire on touch (don't compete with desktop hover behavior).
  if (matchMedia("(hover: hover)").matches) return;
  king.toast(it, "info");
});

// ---- Translation helpers ----
// Read once on first call, cached for the page. Reset by full reload.
king._translationMode = null;
king.getTranslationMode = async () => {
  if (king._translationMode) return king._translationMode;
  try {
    const d = await king.fetchJSON("/api/settings");
    king._translationMode = d.kv?.translation_mode?.value || "hover";
  } catch { king._translationMode = "hover"; }
  return king._translationMode;
};

// Render a recipe title honoring the user's translation_mode. Used by both
// /recipes list rows and /recipes/<id> detail so the modes flow through
// uniformly (audit H3: list ignored translation_mode entirely).
//
// Returns an HTML string (titleHTML) that pairs the EN + IT names per mode.
king.renderRecipeTitle = (r, mode) => {
  const en = king.escapeHTML(r.name || "");
  const it = r.name_it ? king.escapeHTML(r.name_it) : "";
  if (!it) return en;
  if (mode === "italian_only") {
    return `<span title="${en}">${it}</span>`;
  }
  if (mode === "side_by_side") {
    return `${en}<span class="dim" style="font-style: italic; margin-left: 4px;"> · ${it}</span>`;
  }
  // hover (default): tooltip on the EN, dotted underline as affordance
  return `<span class="has-it" title="${it}">${en}</span>`;
};

// ---- Modal helpers (consistent body-overflow handling across pages) ----
king.openModal = (id) => {
  const el = document.getElementById(id);
  if (!el) return;
  el._returnFocus = document.activeElement;
  el.setAttribute("role", el.getAttribute("role") || "dialog");
  el.setAttribute("aria-modal", "true");
  el.hidden = false;
  document.body.style.overflow = "hidden";
  const focusable = el.querySelector(
    "button:not([disabled]), input:not([disabled]), select:not([disabled]), " +
    "textarea:not([disabled]), a[href], [tabindex]:not([tabindex='-1'])"
  );
  if (focusable) requestAnimationFrame(() => focusable.focus());
};
king.closeModal = (id) => {
  const el = document.getElementById(id);
  if (!el) return;
  el.hidden = true;
  // Only release scroll lock if no other modals remain open.
  const stillOpen = document.querySelectorAll(".modal:not([hidden])").length;
  if (!stillOpen) document.body.style.overflow = "";
  if (el._returnFocus?.focus) el._returnFocus.focus();
  // However it was closed (Escape, backdrop, a button), so a page can drop
  // what the dialog was for.
  el.dispatchEvent(new CustomEvent("king:modalclose"));
};

document.addEventListener("keydown", (event) => {
  const modal = [...document.querySelectorAll(".modal:not([hidden])")].pop();
  if (!modal) return;
  if (event.key === "Escape") {
    event.preventDefault();
    king.closeModal(modal.id);
    return;
  }
  if (event.key !== "Tab") return;
  const focusable = [...modal.querySelectorAll(
    "button:not([disabled]), input:not([disabled]), select:not([disabled]), " +
    "textarea:not([disabled]), a[href], [tabindex]:not([tabindex='-1'])"
  )].filter((el) => el.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});

document.addEventListener("click", (event) => {
  if (event.target.classList?.contains("modal") && event.target.id) {
    king.closeModal(event.target.id);
  }
});

king.idempotencyKey = () => (
  window.crypto?.randomUUID?.() ||
  `${Date.now()}-${Math.random().toString(36).slice(2)}`
);

king.escapeHTML = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
  { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
));

king.toast = (msg, kind = "info") => {
  const region = document.getElementById("toastRegion");
  if (!region) { console.log(msg); return; }
  const t = document.createElement("div");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  region.appendChild(t);
  if (kind !== "error") setTimeout(() => t.remove(), 3500);
  else t.addEventListener("click", () => t.remove());
};

// CSRF token: fetched once via /api/csrf-token on first state-changing call,
// cached in-memory. The server ties it to the session cookie; when that
// cookie expires the write answers 403 and we re-fetch.
king._csrf = null;
async function _ensureCsrf() {
  if (king._csrf) return king._csrf;
  try {
    const r = await fetch("/api/csrf-token", { headers: { "X-Requested-With": "XMLHttpRequest" } });
    if (r.ok) {
      const d = await r.json();
      if (d && d.csrf_token) king._csrf = d.csrf_token;
    }
  } catch {}
  return king._csrf;
}

// What a failed request says when the server sent no sentence of its own:
// never a browser's raw "Failed to fetch" or a bare "HTTP 502".
king.NETWORK_ERROR = "King could not be reached. Check the connection and try again.";
king.httpError = (status) =>
  `The server could not answer (HTTP ${status}). Try again in a moment.`;

async function _send(url, opts) {
  try {
    return await fetch(url, opts);
  } catch (cause) {
    const err = new Error(king.NETWORK_ERROR);
    err.status = 0;
    err.data = null;
    err.cause = cause;
    throw err;
  }
}

king.fetchJSON = async (url, opts = {}) => {
  const headers = {
    "Content-Type": "application/json",
    "X-Requested-With": "XMLHttpRequest",
    ...(opts.headers || {}),
  };
  // Add CSRF for every state-changing request. GET/HEAD don't need it but
  // setting it doesn't hurt and keeps the path uniform.
  const method = (opts.method || "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    const tok = await _ensureCsrf();
    if (tok) headers["X-CSRF-Token"] = tok;
  }
  let res = await _send(url, { ...opts, headers });
  // Token rotation: the server issues a new one with each new session
  // cookie; on 403 refresh the cache and retry once.
  if (res.status === 403 && method !== "GET") {
    king._csrf = null;
    const tok = await _ensureCsrf();
    if (tok) {
      headers["X-CSRF-Token"] = tok;
      res = await _send(url, { ...opts, headers });
    }
  }
  let data = null;
  try { data = await res.json(); } catch {}
  if (!res.ok) {
    const err = new Error((data && typeof data.error === "string" && data.error)
                          || king.httpError(res.status));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
};

// AI is optional (owner rule: with no AI nothing may fail). An AI entry
// point asks whether its task can run now (GET /api/ai/status: state,
// fixed-sentence message, "Sent to" provider) and offers the non-AI path
// when it cannot. null when the status cannot be read: the entry point
// stays as it is and the server answers with its own sentence.
king.aiTask = async (name) => {
  try {
    const status = await king.fetchJSON("/api/ai/status");
    return (status && status.tasks && status.tasks[name]) || null;
  } catch {
    return null;
  }
};

// "Generate with AI" runs the task the server names (generate_task, R3.6):
// recipe_generate_local, a confirmed local AI only, while the owner keeps
// typed requests on the local AI; recipe_generate otherwise. Its status
// entry as king.aiTask gives it, or null.
king.generateTask = async () => {
  try {
    const status = await king.fetchJSON("/api/ai/status");
    return (status && status.tasks && status.tasks[status.generate_task]) || null;
  } catch {
    return null;
  }
};

king.fetchMultipart = async (url, formData, opts = {}) => {
  const method = (opts.method || "POST").toUpperCase();
  const headers = {
    "X-Requested-With": "XMLHttpRequest",
    ...(opts.headers || {}),
  };
  if (method !== "GET" && method !== "HEAD") {
    const token = await _ensureCsrf();
    if (token) headers["X-CSRF-Token"] = token;
  }
  let response = await _send(url, {
    ...opts,
    method,
    body: formData,
    headers,
  });
  if (response.status === 403 && method !== "GET") {
    king._csrf = null;
    const token = await _ensureCsrf();
    if (token) {
      headers["X-CSRF-Token"] = token;
      response = await _send(url, {
        ...opts,
        method,
        body: formData,
        headers,
      });
    }
  }
  let data = null;
  try { data = await response.json(); } catch {}
  if (!response.ok) {
    const error = new Error((data && typeof data.error === "string" && data.error)
                            || king.httpError(response.status));
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
};

king.fetchBlob = async (url, opts = {}) => {
  const method = (opts.method || "GET").toUpperCase();
  const headers = {
    "X-Requested-With": "XMLHttpRequest",
    ...(opts.headers || {}),
  };
  if (typeof opts.body === "string" && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && method !== "HEAD") {
    const token = await _ensureCsrf();
    if (token) headers["X-CSRF-Token"] = token;
  }
  let response = await _send(url, { ...opts, method, headers });
  if (response.status === 403 && method !== "GET") {
    king._csrf = null;
    const token = await _ensureCsrf();
    if (token) {
      headers["X-CSRF-Token"] = token;
      response = await _send(url, { ...opts, method, headers });
    }
  }
  if (!response.ok) {
    let data = null;
    try { data = await response.json(); } catch {}
    const error = new Error((data && typeof data.error === "string" && data.error)
                            || king.httpError(response.status));
    error.status = response.status;
    error.data = data;
    throw error;
  }
  const disposition = response.headers.get("Content-Disposition") || "";
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i);
  const plainMatch = disposition.match(/filename="?([^";]+)"?/i);
  const filename = utf8Match
    ? decodeURIComponent(utf8Match[1])
    : plainMatch?.[1] || "download";
  return { blob: await response.blob(), filename };
};

king.downloadBlob = ({ blob, filename }) => {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.hidden = true;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};

document.addEventListener("DOMContentLoaded", () => {
  king.icons();
  if ("serviceWorker" in navigator && (
    location.protocol === "https:" || location.hostname === "localhost"
  )) {
    navigator.serviceWorker.register("/static/sw.js").catch(() => {});
  }
});

let iconRefreshPending = false;
new MutationObserver(() => {
  if (iconRefreshPending || !document.querySelector("i[data-lucide]")) return;
  iconRefreshPending = true;
  requestAnimationFrame(() => {
    iconRefreshPending = false;
    king.icons();
  });
}).observe(document.documentElement, { childList: true, subtree: true });
