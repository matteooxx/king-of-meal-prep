// /recipes/<id> — detail page. Read recipe, render in field-journal layout.
// Honors settings_kv.translation_mode: hover | side_by_side | italian_only.
(function () {
  const root = document.getElementById("recipeRoot");
  const rid = root?.dataset.rid;
  let recipe = null;
  let translationMode = "hover";

  async function load() {
    try {
      const [r, settings] = await Promise.all([
        king.fetchJSON(`/api/recipes/${rid}`),
        king.fetchJSON("/api/settings"),
      ]);
      recipe = r;
      translationMode = settings.kv?.translation_mode?.value || "hover";
      document.documentElement.dataset.translationMode = translationMode;
      render();
    } catch (e) {
      root.innerHTML = `<p class="result err">${king.escapeHTML(e.message)}</p>`;
    }
  }

  const SLOT_ICONS = { breakfast: "coffee", lunch: "soup", dinner: "moon", snack: "apple" };

  function render() {
    const r = recipe;
    const titleHTML = renderTitle(r);
    const pillsHTML = renderMacroPills(r);
    const nutritionTrust = renderNutritionTrust(r);
    const ingredientsHTML = renderIngredients(r);
    const stepsHTML = renderSteps(r);
    const feedbackHTML = renderFeedback(r);
    const slot = SLOT_ICONS[r.meal_slot] ? r.meal_slot : "";
    const portions = Number(r.prepared_portions || 0);
    const notesHTML = r.notes ? `<section class="card" aria-labelledby="recipeNotesTitle"><h2 id="recipeNotesTitle">Notes</h2><p>${king.escapeHTML(r.notes)}</p></section>` : "";
    const sourceHTML = r.source_url ? `<section class="card recipe-source" aria-labelledby="recipeSourceTitle"><h2 id="recipeSourceTitle">Source</h2><p><a href="${king.escapeHTML(r.source_url)}" target="_blank" rel="noreferrer">${king.escapeHTML(r.source_url)}</a></p></section>` : "";
    const favHTML = `<button class="btn" id="favBtn" type="button"><i data-lucide="bookmark"></i>${r.favorite ? "Favorited" : "Favorite"}</button>`;

    root.innerHTML = `
      <header class="recipe-detail-head${slot ? ` m-${slot}` : ""}">
        ${slot ? `<span class="chip"><i data-lucide="${SLOT_ICONS[slot]}"></i>${slot[0].toUpperCase()}${slot.slice(1)}</span>` : ""}
        ${titleHTML}
        <div class="page-head-actions">
          ${favHTML}
          <button class="btn" id="editBtn" type="button"><i data-lucide="pencil"></i>Edit</button>
          <button class="btn btn-danger" id="deleteBtn" type="button"><i data-lucide="archive"></i>Archive</button>
        </div>
      </header>
      ${pillsHTML}
      <div class="recipe-cta">
        <button class="btn btn-primary" id="cookNowBtn" type="button"><i data-lucide="cooking-pot"></i>Start cooking</button>
        <button class="btn" id="planSlotBtn" type="button"><i data-lucide="calendar-plus"></i>Plan a meal</button>
      </div>
      ${portions > 0
        ? `<div class="prepared-banner"><span class="banner-ico"><i data-lucide="package-check"></i></span><span class="banner-text"><strong>${king.formatNumber(portions)} portion${portions === 1 ? "" : "s"} ready</strong><small>Use these before cooking another batch.</small></span><button class="btn" id="usePreparedBtn" type="button">Use prepared</button></div>`
        : ""}
      ${nutritionTrust}
      <div class="nutrition-ai" id="nutritionAi" hidden></div>
      <div class="recipe-body">
        <section class="card recipe-ingredients" tabindex="0" aria-labelledby="recipeIngredientsTitle">
          <h2 id="recipeIngredientsTitle">Ingredients</h2>
          ${ingredientsHTML}
        </section>
        <div class="recipe-stack">
          <section class="card" aria-labelledby="recipeStepsTitle">
            <h2 id="recipeStepsTitle">Steps</h2>
            ${stepsHTML}
          </section>
          ${notesHTML}
          ${sourceHTML}
          ${feedbackHTML}
        </div>
      </div>

      <!-- Plan-into-slot picker (small inline modal) -->
      <div class="modal" id="planSlotModal" hidden role="dialog" aria-modal="true" aria-labelledby="planSlotTitle">
        <div class="modal-card">
          <div class="modal-head">
            <h2 id="planSlotTitle">Plan into a slot</h2>
            <button class="icon-btn modal-x" id="planSlotClose" type="button" aria-label="Close"><i data-lucide="x"></i></button>
          </div>
          <p class="dim">When do you want to cook this?</p>
          <div class="field-row">
            <div class="field"><label for="planSlotDate">Day</label><input type="date" id="planSlotDate"></div>
            <div class="field">
              <label for="planSlotSlot">Slot</label>
              <select id="planSlotSlot">
                <option value="breakfast">Breakfast</option>
                <option value="lunch">Lunch</option>
                <option value="dinner" selected>Dinner</option>
                <option value="snack">Snack</option>
              </select>
            </div>
            <div class="field"><label for="planSlotServings">Portions</label><input type="number" inputmode="decimal" id="planSlotServings" min="0.1" max="99" step="0.5" value="1"></div>
          </div>
          <div class="modal-foot">
            <div class="result" id="planSlotResult"></div>
            <div class="modal-actions">
              <button class="btn" id="planSlotCancel" type="button">Cancel</button>
              <button class="btn btn-primary" id="planSlotConfirm" type="button">Add to plan</button>
            </div>
          </div>
        </div>
      </div>
    `;
    mountIngredientTrust(r);
    mountNutritionAi(r);
    document.getElementById("favBtn").addEventListener("click", toggleFav);
    document.getElementById("deleteBtn").addEventListener("click", deleteRecipe);
    document.getElementById("editBtn").addEventListener("click", () => {
      window.location.href = `/recipes?edit=${rid}`;
    });
    document.getElementById("completeNutritionBtn")?.addEventListener("click", () => {
      window.location.href = `/recipes?edit=${rid}`;
    });
    document.getElementById("cookNowBtn").addEventListener("click", startGuidedCook);
    document.getElementById("usePreparedBtn")?.addEventListener("click", usePreparedNow);
    document.getElementById("planSlotBtn").addEventListener("click", openPlanSlot);
    document.getElementById("planSlotClose").addEventListener("click", () => king.closeModal("planSlotModal"));
    document.getElementById("planSlotCancel").addEventListener("click", () => king.closeModal("planSlotModal"));
    document.getElementById("planSlotConfirm").addEventListener("click", confirmPlanSlot);
    wireFeedback();
  }

  function likelySlot() {
    const h = new Date().getHours();
    if (h >= 5 && h < 10) return "breakfast";
    if (h >= 10 && h < 15) return "lunch";
    if (h >= 15 && h < 21) return "dinner";
    return "snack";
  }

  function startGuidedCook() {
    const params = new URLSearchParams({
      date: king.isoToday(),
      slot: likelySlot(),
      servings: "1",
    });
    window.location.href = `/recipes/${rid}/cook?${params.toString()}`;
  }

  // Log a stored portion without forcing the guided fresh-cook flow.
  function usePreparedNow() {
    const slot = likelySlot();
    const date = king.isoToday();
    king.openCook({
      date,
      slot,
      recipeId: Number(rid),
      name: recipe.name,
      servings: 1,
      recipeYield: recipe.servings || 1,
      preparedPortions: recipe.prepared_portions || 0,
      onComplete: load,
    });
  }

  function renderFeedback(r) {
    const feedback = r.feedback || { rating: null, preference: "neutral" };
    const status = feedback.preference === "avoid"
      ? "Avoided in automatic plans"
      : feedback.preference === "make_again"
        ? "Favored in automatic plans"
        : feedback.rating
          ? `Rated ${feedback.rating}/5`
          : "Not rated";
    return `<section class="card recipe-feedback-panel" aria-labelledby="recipeFeedbackTitle">
      <div class="recipe-feedback-head">
        <div>
          <p class="section-eyebrow">Your take</p>
          <h2 id="recipeFeedbackTitle">Plan feedback</h2>
        </div>
        <span class="dim" id="recipeFeedbackStatus">${king.escapeHTML(status)}</span>
      </div>
      <div class="recipe-feedback-controls">
        <div class="rating-control" id="detailFeedbackStars" aria-label="Recipe rating"></div>
        <button class="icon-btn" id="detailClearRating" type="button"
                aria-label="Clear rating" title="Clear rating"
                ${feedback.rating ? "" : "disabled"}>
          <i data-lucide="eraser"></i>
        </button>
        <div class="segmented feedback-preference" role="group" aria-label="Planning preference">
          ${[
            ["make_again", "repeat-2", "Make again"],
            ["neutral", "minus", "Neutral"],
            ["avoid", "ban", "Avoid"],
          ].map(([value, icon, label]) => `
            <button type="button" data-detail-preference="${value}"
                    class="${feedback.preference === value ? "active" : ""}"
                    aria-pressed="${feedback.preference === value}">
              <i data-lucide="${icon}"></i>${label}
            </button>`).join("")}
        </div>
      </div>
    </section>`;
  }

  function wireFeedback() {
    const feedback = recipe.feedback || { rating: null, preference: "neutral" };
    king.mountRatingControl(
      document.getElementById("detailFeedbackStars"),
      feedback.rating,
      (rating) => saveFeedback({ rating })
    );
    document.getElementById("detailClearRating")?.addEventListener(
      "click",
      () => saveFeedback({ rating: null })
    );
    document.querySelectorAll("[data-detail-preference]").forEach((button) => {
      button.addEventListener("click", () => saveFeedback({
        preference: button.dataset.detailPreference,
      }));
    });
  }

  async function saveFeedback(changes) {
    const current = recipe.feedback || { rating: null, preference: "neutral" };
    document.querySelectorAll(
      "#recipeRoot .rating-star, #recipeRoot [data-detail-preference], " +
      "#detailClearRating"
    ).forEach((button) => { button.disabled = true; });
    try {
      recipe.feedback = await king.saveRecipeFeedback(rid, {
        ...current,
        ...changes,
      });
      render();
      king.toast("Planning feedback updated.", "success");
    } catch (error) {
      king.toast(error.message, "error");
      render();
    }
  }

  // ---- "Plan into slot" — set recipe_id for date+slot, status stays planned ----
  function openPlanSlot() {
    document.getElementById("planSlotDate").value = king.isoToday();
    king.openModal("planSlotModal");
  }
  async function confirmPlanSlot() {
    const date = document.getElementById("planSlotDate").value;
    const slot = document.getElementById("planSlotSlot").value;
    const servings = Number(document.getElementById("planSlotServings").value);
    const out  = document.getElementById("planSlotResult");
    if (!date) { out.className = "result err"; out.textContent = "Pick a day."; return; }
    try {
      await king.fetchJSON(`/api/plan/${date}/${slot}`, {
        method: "PATCH", body: JSON.stringify({ recipe_id: rid, servings }),
      });
      king.closeModal("planSlotModal");
      king.toast(`Added to ${date} ${slot}.`, "success");
    } catch (e) {
      out.className = "result err";
      out.textContent = e.message;
    }
  }

  function renderTitle(r) {
    if (translationMode === "italian_only" && r.name_it) {
      return `<h1 class="recipe-title">${king.escapeHTML(r.name_it)}</h1>` +
             `<p class="recipe-title-it">${king.escapeHTML(r.name)}</p>`;
    }
    if (translationMode === "side_by_side" && r.name_it) {
      return `<h1 class="recipe-title">${king.escapeHTML(r.name)}</h1>` +
             `<p class="recipe-title-it">${king.escapeHTML(r.name_it)}</p>`;
    }
    // hover (default)
    return `<h1 class="recipe-title">${king.escapeHTML(r.name)}</h1>` +
           (r.name_it ? `<p class="recipe-title-it" title="${king.escapeHTML(r.name_it)}">${king.escapeHTML(r.name_it)}</p>` : "");
  }

  function renderMacroPills(r) {
    const pill = (num, text, cls = "") =>
      `<span class="pill${cls}">${num != null ? king.formatNumber(Math.round(num)) : "—"} ${text}</span>`;
    return `<div class="recipe-pills">
      ${pill(r.kcal, "kcal", " kcal")}
      ${pill(r.protein_g, "g protein")}
      ${pill(r.carbs_g, "g carbs")}
      ${pill(r.fat_g, "g fat")}
      ${pill(r.total_time_min, "min")}
      ${pill(r.servings, Number(r.servings) === 1 ? "serving" : "servings")}
    </div>`;
  }

  const STATUS_META = {
    missing_amount: ["Amount needed", "Add an amount to count this ingredient"],
    unknown_unit: ["Unit not supported", "Use grams or another supported unit"],
    no_match: ["Match needed", "Choose the correct food match"],
    no_nutrition: ["No nutrient data", "The selected source has no nutrient values"],
  };
  const STATUS_FALLBACK = ["Review needed", "Nutrition is incomplete"];

  function nutritionBadge(item, compact = false) {
    const status = item.nutrition_status;
    if (status && status !== "counted") {
      const statusMeta = STATUS_META[status] || STATUS_FALLBACK;
      return `<span class="confidence-badge confidence-low" ` +
        `title="${king.escapeHTML(statusMeta[1])}">${king.escapeHTML(statusMeta[0])}</span>`;
    }
    const confidence = ["high", "medium", "low", "unknown"].includes(
      item.nutrition_confidence
    ) ? item.nutrition_confidence : "unknown";
    const source = {
      usda: "USDA",
      off: "Open Food Facts",
      user: "Reviewed",
      manual: "Manual",
      summary: "Aggregate",
      unknown: "No source",
    }[item.nutrition_source] || "No source";
    const basis = (item.nutrition_basis || "unknown").replaceAll("_", " ");
    const label = compact ? `${source} · ${confidence}` : `${confidence} confidence`;
    return `<span class="confidence-badge confidence-${confidence}" ` +
      `title="${king.escapeHTML(`${source}; ${confidence} confidence; ${basis}`)}">` +
      `${king.escapeHTML(label)}</span>`;
  }

  function renderNutritionTrust(r) {
    const summary = r.nutrition_summary || {
      confidence: "unknown",
      sourced: 0,
      total: r.ingredients?.length || 0,
    };
    if (summary.complete) {
      return `<div class="nutrition-trust-summary">
        <span class="section-eyebrow">Nutrition per serving</span>
        ${nutritionBadge({
          nutrition_source: "summary",
          nutrition_confidence: summary.confidence,
          nutrition_basis: "lowest ingredient confidence",
          nutrition_status: "counted",
        })}
        <span class="dim">${summary.counted}/${summary.total} ingredients counted</span>
      </div>`;
    }
    const issueParts = [
      summary.missing_amount ? `${summary.missing_amount} need amounts` : null,
      summary.unknown_unit ? `${summary.unknown_unit} need units` : null,
      summary.no_match ? `${summary.no_match} need matches` : null,
      summary.no_nutrition ? `${summary.no_nutrition} lack data` : null,
    ].filter(Boolean).join(" · ");
    return `<div class="nutrition-completion-banner">
      <span class="banner-ico"><i data-lucide="triangle-alert"></i></span>
      <span class="banner-text">
        <strong>${summary.empty ? "Nutrition not calculated" : `${summary.counted}/${summary.total} ingredients counted`}</strong>
        <small>${king.escapeHTML(issueParts || "No ingredients have been added")}</small>
      </span>
      <button class="btn" id="completeNutritionBtn" type="button">
        <i data-lucide="list-checks"></i>Complete nutrition
      </button>
    </div>`;
  }

  function renderIngredients(r) {
    if (!r.ingredients?.length) return '<p class="dim">No ingredients yet.</p>';
    return `<div class="ingredient-list">${r.ingredients.map((i, index) => renderIngredientLine(i, index)).join("")}</div>`;
  }

  function renderIngredientLine(i, index) {
    const qty = i.quantity != null ? formatQty(i.quantity) : "";
    const unit = i.unit || "";
    const en = i.display_name || "";
    const it = i.display_name_it || "";
    let label;
    if (translationMode === "italian_only" && it) {
      label = `<span title="${king.escapeHTML(en)}">${king.escapeHTML(it)}</span>`;
    } else if (translationMode === "side_by_side" && it && it.toLowerCase() !== en.toLowerCase()) {
      label = `<span>${king.escapeHTML(en)}</span><span class="dim"> / ${king.escapeHTML(it)}</span>`;
    } else if (it && it.toLowerCase() !== en.toLowerCase()) {
      label = `<span title="${king.escapeHTML(it)}" class="has-it">${king.escapeHTML(en)}</span>`;
    } else {
      label = king.escapeHTML(en);
    }
    return `<div class="ingredient-line${i.optional ? " optional" : ""}">
      <span class="ing-amount num"><b class="ing-qty">${king.escapeHTML(qty)}</b> <small class="ing-unit">${king.escapeHTML(unit)}</small></span>
      <span class="ing-name">${label}</span>
      <span class="ing-trust" data-ing-trust="${index}"></span>
    </div>`;
  }

  // ---- Nutrition provenance and the AI pass (4.2.0) ----
  // Built with el() (text through textContent only): ingredient and
  // dataset names are data. The Recalculate button keeps focus while its
  // request runs (as Generate, #62): a flag ignores a second press and
  // aria-disabled says so; the outcome goes to a polite status region next
  // to it (Modern Web Guidance: accessibility, live regions).
  function el(tag, props = {}, children = []) {
    const node = document.createElement(tag);
    Object.entries(props).forEach(([k, v]) => {
      if (k === "text") node.textContent = v;
      else if (k === "className") node.className = v;
      else node.setAttribute(k, v);
    });
    children.forEach((c) => node.appendChild(c));
    return node;
  }

  const SOURCE_BADGES = { usda: "USDA", off: "Open Food Facts", ai: "AI estimate" };
  const NUTRITION_VALUES = ["kcal", "protein_g", "carbs_g", "fat_g", "fiber_g"];
  const AI_PENDING_NOTE = "Nutrition is being completed by AI.";
  const AI_RETRYING_NOTE =
    "Nutrition could not be completed by AI yet; it will be tried again.";
  const AI_NOT_FILLED_HINT = "Not filled yet. Recalculate to complete it with AI.";
  const RECALCULATE_LABEL = "Recalculate nutrition with AI";

  // Owner-typed values: 'user', or 'manual' with a value. A 'manual' line
  // with no values is an unmatched line, not the owner's.
  function ownerTyped(item) {
    const source = item.nutrition_source;
    return source === "user" ||
      (source === "manual" && NUTRITION_VALUES.some((k) => item[k] != null));
  }

  function sourceLabel(item) {
    return SOURCE_BADGES[item.nutrition_source] || (ownerTyped(item) ? "Manual" : null);
  }

  function badge(level, text, title) {
    return el("span", { className: `confidence-badge confidence-${level}`, title, text });
  }

  function ingredientBadges(item) {
    const nodes = [];
    const status = item.nutrition_status;
    if (status && status !== "counted") {
      const [text, title] = STATUS_META[status] || STATUS_FALLBACK;
      nodes.push(badge("low", text, title));
    } else {
      const confidence = ["high", "medium", "low", "unknown"].includes(
        item.nutrition_confidence
      ) ? item.nutrition_confidence : "unknown";
      const label = sourceLabel(item) || "No source";
      const basis = (item.nutrition_basis || "unknown").replaceAll("_", " ");
      nodes.push(badge(confidence, label, `${label}; ${confidence} confidence; ${basis}`));
      if (item.nutrition_match_name) {
        nodes.push(el("span", {
          className: "ing-match dim", title: item.nutrition_match_name,
          text: item.nutrition_match_name,
        }));
      }
    }
    if (item.grams_estimated && item.nutrition_grams != null) {
      nodes.push(badge("low", `≈ ${Math.round(item.nutrition_grams)} g (estimate)`,
        "Amount estimated for nutrition only"));
    }
    return nodes;
  }

  function mountIngredientTrust(r) {
    root.querySelectorAll("[data-ing-trust]").forEach((slot) => {
      const item = r.ingredients?.[Number(slot.dataset.ingTrust)];
      if (item) slot.replaceChildren(...ingredientBadges(item));
    });
  }

  // With no AI that could run, nothing is shown. The note claims a
  // background pass only when a private provider can make it (the retries
  // and the backlog never use a hosted one); after 3 failed passes it says
  // the pass will be tried again. With a hosted provider only, the hint
  // points to Recalculate, failed passes or not.
  function mountNutritionAi(r) {
    const box = document.getElementById("nutritionAi");
    const ai = r.nutrition_ai || {};
    const children = [];
    if (ai.pending && ai.completes_in_background && ai.retrying) {
      children.push(el("p", { className: "nutrition-ai-note", text: AI_RETRYING_NOTE }));
    } else if (ai.pending && ai.completes_in_background) {
      children.push(el("p", { className: "nutrition-ai-note", text: AI_PENDING_NOTE }));
    } else if (ai.pending && ai.can_recalculate) {
      children.push(el("p", { className: "nutrition-ai-note", text: AI_NOT_FILLED_HINT }));
    }
    if (ai.can_recalculate) {
      const button = el("button", { className: "btn", type: "button", id: "recalcNutritionBtn" },
        [el("i", { "data-lucide": "refresh-cw" })]);
      button.append(RECALCULATE_LABEL);
      const status = el("span", { className: "result", id: "recalcNutritionStatus",
        role: "status" });
      button.addEventListener("click", () => recalculate(button, status));
      children.push(el("div", { className: "nutrition-ai-actions" }, [button, status]));
    }
    box.replaceChildren(...children);
    box.hidden = !children.length;
  }

  let recalculating = false;
  async function recalculate(button, status) {
    if (recalculating) return;
    recalculating = true;
    button.setAttribute("aria-disabled", "true");
    try {
      const reply = await king.fetchJSON(`/api/recipes/${rid}/nutrition/recalculate`, {
        method: "POST", body: "{}",
      });
      if (reply.ai_ready) {
        status.className = "result ok";
        status.textContent =
          "Recalculation started. Reload the page in a moment to see the new values.";
      } else {
        status.className = "result";
        status.textContent = "AI is not available right now. The recipe stays pending.";
      }
    } catch (e) {
      status.className = "result err";
      status.textContent = e.message;
    } finally {
      recalculating = false;
      button.removeAttribute("aria-disabled");
    }
  }
  // ---- end of nutrition provenance ----

  function formatQty(q) {
    // Show clean fractions for halves/quarters
    if (Number.isInteger(q)) return String(q);
    const fracs = [[0.25, "¼"], [0.5, "½"], [0.75, "¾"], [0.33, "⅓"], [0.67, "⅔"]];
    for (const [v, sym] of fracs) {
      if (Math.abs(q - v) < 0.01) return sym;
      const w = Math.floor(q);
      if (Math.abs(q - w - v) < 0.01) return `${w} ${sym}`;
    }
    return q.toFixed(1).replace(/\.0$/, "");
  }

  function renderSteps(r) {
    if (!r.steps?.length) return `<p class="dim">No steps yet.</p>`;
    return `<ol class="recipe-steps">${r.steps.map((s) =>
      `<li>${king.escapeHTML(s)}</li>`).join("")}</ol>`;
  }

  async function toggleFav() {
    try {
      const r = await king.fetchJSON(`/api/recipes/${rid}/favorite`, { method: "POST", body: "{}" });
      recipe.favorite = r.favorite;
      render();
      king.toast(r.favorite ? "Favorited." : "Removed from favorites.", "success");
    } catch (e) { king.toast(e.message, "error"); }
  }

  async function deleteRecipe() {
    if (!confirm(`Archive "${recipe.name}"? Existing meal history will be kept.`)) return;
    try {
      await king.fetchJSON(`/api/recipes/${rid}`, { method: "DELETE" });
      window.location.href = "/recipes";
    } catch (e) { king.toast(e.message, "error"); }
  }

  document.addEventListener("DOMContentLoaded", load);
})();
