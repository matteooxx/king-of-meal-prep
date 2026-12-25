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
  const el = e.target.closest(".has-it[title], .recipe-title-it[title], .confidence-badge[title]");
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
// The control a dialog opens on: its first visible field, else its first
// visible enabled button other than Close, else Close. A hidden field (a
// mode's block the dialog is not showing) never takes the focus.
king.firstFocus = (modal) => {
  const visible = (node) => (
    typeof node.checkVisibility === "function"
      ? node.checkVisibility({ checkVisibilityCSS: true })
      : node.offsetParent !== null
  );
  const pick = (selector) => [...modal.querySelectorAll(selector)].find(visible) || null;
  return pick("input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea:not([disabled])")
    || pick("button:not([disabled]):not(.modal-x)")
    || pick(".modal-x");
};
// Focus goes back to the control that opened a dialog. A busy opener that
// disables itself loses the focus before the dialog opens, so the last
// control focused outside a dialog stands in for it.
let lastFocusOutside = null;
document.addEventListener("focusin", (event) => {
  if (!event.target.closest?.(".modal, dialog")) lastFocusOutside = event.target;
});
king.openModal = (id) => {
  const el = document.getElementById(id);
  if (!el) return;
  const active = document.activeElement;
  el._returnFocus = active && active !== document.body ? active : lastFocusOutside;
  el.setAttribute("role", el.getAttribute("role") || "dialog");
  el.setAttribute("aria-modal", "true");
  el.hidden = false;
  document.body.style.overflow = "hidden";
  requestAnimationFrame(() => {
    const target = king.firstFocus(el);
    if (target) target.focus();
  });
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
    return;
  }
  // A Close button that has no handler of its own closes its dialog.
  const close = event.target.closest?.("[data-modal-close]");
  const modal = close?.closest(".modal");
  if (modal?.id) king.closeModal(modal.id);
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

// Empty states and loading placeholders shared by the pages. `art` is
// "plate", "list" or "book"; the drawings are decorative (aria-hidden).
const EMPTY_ART = {
  plate: '<ellipse class="o" cx="100" cy="74" rx="62" ry="50"/><ellipse class="a" cx="100" cy="74" rx="44" ry="34" stroke-dasharray="6 8"/>' +
    '<path class="b" d="M22 34v30M16 34v14a6 6 0 0 0 12 0V34M22 64v52"/><path class="d" d="M178 34c-8 4-10 16-10 28h10v54"/>' +
    '<path class="c" d="M92 82c2-12 12-18 24-18 0 10-8 18-24 18zM92 82c6-6 12-10 18-12"/>',
  list: '<rect class="o" x="52" y="14" width="96" height="116" rx="14"/><path class="o" d="M82 14v-4h36v4"/>' +
    '<path class="a" d="M70 46l6 6 10-12"/><path class="o" d="M96 46h36"/><path class="b" d="M70 76h16"/><path class="o" d="M96 76h36"/>' +
    '<path class="c" d="M70 104h16"/><path class="o" d="M96 104h24"/><path class="d" d="M160 96c8-10 24-6 24 6s-14 18-24 8"/>',
  book: '<path class="o" d="M100 32c-18-12-44-14-64-8v92c20-6 46-4 64 8 18-12 44-14 64-8V24c-20-6-46-4-64 8zM100 32v92"/>' +
    '<path class="a" d="M50 50c12-3 26-2 36 3M50 70c12-3 26-2 36 3"/><path class="b" d="M114 53c10-5 24-6 36-3"/>' +
    '<path class="c" d="M132 76v24M120 88h24"/>',
};
king.emptyStateHTML = ({ art = "plate", title = "", text = "", actionHTML = "" } = {}) => (
  '<div class="empty-state"><svg class="il empty-art" viewBox="0 0 200 140" aria-hidden="true">' +
  `${EMPTY_ART[art] || ""}</svg><strong>${king.escapeHTML(title)}</strong>` +
  `${text ? `<p>${king.escapeHTML(text)}</p>` : ""}${actionHTML}</div>`
);
king.skeletonHTML = (kind = "row", count = 3) => (
  '<div class="skeleton-group"><span class="sr-only">Loading…</span>' +
  `<div class="skeleton skeleton-${kind}" aria-hidden="true"></div>`.repeat(count) + "</div>"
);

// A progress ring: consumed against a target. `size` is "kcal" (the big
// ring, with its caption in the centre) or "macro". The arc is drawn on a
// circle with pathLength 100, so its length is just the percentage in --v
// (capped at 100); with no target there is a track only. State words follow
// the old log thresholds: under 90 % none, to 110 % "On target", to 130 %
// "Slightly over", above "Over target".
king.ringHTML = ({ label = "", value = 0, target = 0, unit = "", size = "macro", colorVar = "--accent" } = {}) => {
  const fmt = (n) => Math.round(Number(n) || 0).toLocaleString("en-US");
  const current = Number(value) || 0;
  const goal = Number(target) || 0;
  const hasGoal = goal > 0;
  const pct = hasGoal ? (current / goal) * 100 : 0;
  let state = "";
  let tone = "";
  if (pct > 130) { state = "Over target"; tone = "over"; }
  else if (pct > 110) { state = "Slightly over"; tone = "warn"; }
  else if (hasGoal && pct >= 90) { state = "On target"; tone = "on"; }
  const arc = Math.round(Math.min(100, pct) * 100) / 100;
  const u = unit ? ` ${unit}` : "";
  const aria = hasGoal
    ? `${label}: ${fmt(current)} of ${fmt(goal)}${u}${state ? `, ${state.toLowerCase()}` : ""}`
    : `${label}: ${fmt(current)}${u}, no target set`;
  const big = size === "kcal";
  const r = big ? 42 : 41;
  const sw = big ? 11 : 13;
  const centre = big
    ? `<b>${fmt(current)}</b><span class="ring-caption">${hasGoal ? `of ${fmt(goal)}${u}` : "No target set"}</span>`
    : `<b>${fmt(current)}</b>`;
  let caption;
  if (big) {
    const left = Math.max(0, Math.round(goal - current));
    caption = !hasGoal ? "" : state
      ? `<strong class="ring-state">${state}</strong><span>${tone === "on" ? "within 10% of your target" : `by ${fmt(current - goal)}${u}`}</span>`
      : `<strong>${fmt(left)} to go</strong><span>${unit || "units"} to your target</span>`;
  } else {
    caption = `<strong>${king.escapeHTML(label)}</strong>` +
      `<span>${hasGoal ? `${fmt(current)} / ${fmt(goal)}${u}` : "No target set"}</span>` +
      (state ? `<span class="ring-state">${state}</span>` : "");
  }
  return `<figure class="ring ring-${size}${tone ? ` is-${tone}` : ""}" role="img" aria-label="${king.escapeHTML(aria)}" style="--ring: var(${king.escapeHTML(colorVar)})">
    <div class="ring-dial">
      <svg viewBox="0 0 100 100" aria-hidden="true"><circle class="tr" cx="50" cy="50" r="${r}" stroke-width="${sw}"/>${hasGoal && arc > 0 ? `<circle class="arc" cx="50" cy="50" r="${r}" pathLength="100" stroke-width="${sw}" style="--v:${arc}"/>` : ""}</svg>
      <div class="ring-in">${centre}</div>
    </div>${caption ? `<figcaption class="ring-cap">${caption}</figcaption>` : ""}
  </figure>`;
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
