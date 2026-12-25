// /recipes — list + filter + add modal + manual/URL form.
(function () {
  const $ = (id) => document.getElementById(id);
  let allItems = [];
  let activeFilter = "all";
  let editingRid = null;          // null = creating new, otherwise id being edited
  let formMode = "manual";
  let translationMode = "hover";  // refreshed on load via /api/settings
  let difficultyLabels = ["trivial", "easy", "medium", "hard", "project"];
  let ingredientDrafts = [];
  let ingredientSummary = null;
  let ingredientReviewActive = false;
  let allowIncompleteNutrition = false;

  // ---- list ----

  async function load() {
    try {
      // Fetch list + translation mode in parallel; mode flows through to the
      // shared renderRecipeTitle util.
      const [d, settings] = await Promise.all([
        king.fetchJSON("/api/recipes?limit=500"),
        king.fetchJSON("/api/settings"),
      ]);
      allItems = d.items || [];
      translationMode = settings.kv?.translation_mode?.value || "hover";
      difficultyLabels = settings.kv?.difficulty_labels?.value || difficultyLabels;
      configureDifficulty();
      render();
    } catch (e) {
      $("recipeList").innerHTML = `<p class="result err">${king.escapeHTML(e.message)}</p>`;
    }
  }

  function render() {
    const search = $("searchInput").value.trim().toLowerCase();
    let items = allItems;
    if (search) {
      items = items.filter((r) =>
        (r.name || "").toLowerCase().includes(search) ||
        (r.name_it || "").toLowerCase().includes(search) ||
        (r.cuisine || "").toLowerCase().includes(search)
      );
    }
    if (activeFilter === "favorites") items = items.filter((r) => r.favorite);
    else if (activeFilter === "quick") items = items.filter((r) => (r.total_time_min || 999) <= 30);
    else if (["breakfast","lunch","dinner","snack"].includes(activeFilter)) {
      items = items.filter((r) => (r.meal_slot || "").includes(activeFilter));
    }
    $("recipeCount").textContent = `${items.length} recipe${items.length === 1 ? "" : "s"}${activeFilter !== "all" ? ` · ${activeFilter}` : ""}`;
    if (!items.length) {
      const none = !allItems.length;
      $("recipeList").innerHTML = king.emptyStateHTML(none
        ? { art: "book", title: "No recipes yet", text: "Add your first recipe by hand, from a link or from pasted text.",
            actionHTML: '<button class="btn btn-primary" type="button" data-empty-add><i data-lucide="plus"></i>Recipe</button>' }
        : { art: "book", title: "No recipe matches", text: "Try another search or filter." });
      const add = $("recipeList").querySelector("[data-empty-add]");
      if (add) add.addEventListener("click", openAdd);
      return;
    }
    $("recipeList").innerHTML = items.map(rowHTML).join("");
  }

  const SLOT_ICONS = { breakfast: "coffee", lunch: "soup", dinner: "moon", snack: "apple" };

  // "12 Dec", or "12 Dec 2025" for an earlier year; never the raw ISO date.
  function lastCooked(iso) {
    const day = new Date(String(iso).slice(0, 10) + "T00:00:00Z");
    if (Number.isNaN(day.getTime())) return "";
    const sameYear = day.getUTCFullYear() === new Date().getUTCFullYear();
    return day.toLocaleDateString("en-IE", {
      timeZone: "UTC", day: "numeric", month: "short", ...(sameYear ? {} : { year: "numeric" }),
    });
  }

  function rowHTML(r) {
    // Use the shared title renderer so translation_mode (hover / side-by-
    // side / italian_only) flows through to the list, not just the detail
    // page. Audit H3: list previously hardcoded EN — IT regardless of mode.
    const titleHTML = king.renderRecipeTitle(r, translationMode);
    const slot = SLOT_ICONS[r.meal_slot] ? r.meal_slot : "";
    const fav = r.favorite
      ? '<i data-lucide="bookmark" class="recipe-fav"></i><span class="sr-only">Favorite</span>' : "";
    const stats = [
      r.total_time_min ? `${r.total_time_min} min` : null,
      r.cuisine || null,
      slot ? null : (r.meal_slot || null),
      r.preference === "avoid"
        ? "avoid"
        : r.rating
          ? `rated ${r.rating}/5`
          : null,
      Number(r.ingredient_count || 0) === 0 ||
      Number(r.nutrition_count || 0) < Number(r.ingredient_count || 0)
        ? "nutrition incomplete"
        : null,
    ].filter(Boolean).join(" · ");
    const when = r.last_cooked_at ? lastCooked(r.last_cooked_at) : "";
    const last = when ? `Last cooked ${when}` : "Never cooked";
    const prepared = Number(r.prepared_portions || 0) > 0
      ? `<span class="chip done"><i data-lucide="package-check"></i>${king.formatNumber(r.prepared_portions)} ready</span>`
      : "";
    const pills = [
      r.kcal ? `<span class="pill kcal">${Math.round(r.kcal)} kcal</span>` : "",
      r.protein_g ? `<span class="pill protein">${Math.round(r.protein_g)} g protein</span>` : "",
    ].join("");
    return `<a class="recipe-card${slot ? ` m-${slot}` : ""}" href="/recipes/${r.id}">
      <span class="recipe-bubble"><span class="recipe-ico"><i data-lucide="${SLOT_ICONS[slot] || "utensils"}"></i></span>${slot ? `<span>${slot[0].toUpperCase() + slot.slice(1)}</span>` : ""}${fav}</span>
      <span class="recipe-facts">
        <span class="recipe-heading">${titleHTML}</span>
        ${stats ? `<span class="recipe-meta">${king.escapeHTML(stats)}</span>` : ""}
        <span class="recipe-meta">${king.escapeHTML(last)}</span>
        ${pills || prepared ? `<span class="page-head-actions">${pills}${prepared}</span>` : ""}
      </span>
    </a>`;
  }

  // ---- modal helpers ----

  function openModal(id) { king.openModal(id); }
  function closeModal(id) { king.closeModal(id); }

  // ---- add modal ----

  function openAdd() {
    openModal("addModal");
    checkGenerateOption();
  }

  // Owner rule: AI is optional. With generation unable to run (no provider,
  // today's limit reached, paused), its option is disabled and says why,
  // pointing to the paths that need no AI.
  const NO_AI_PATHS = "Type by hand, import a URL or paste text instead.";
  let generateOptionHint = null;
  async function checkGenerateOption() {
    const option = $("generateOption");
    const hint = $("generateOptionHint");
    if (generateOptionHint === null) generateOptionHint = hint.textContent;
    const task = await king.generateTask();
    if (!task) return;  // unknown: leave it; the server answers with a sentence
    const ready = task.state === "ready";
    option.disabled = !ready;
    option.setAttribute("aria-disabled", String(!ready));
    hint.textContent = ready ? generateOptionHint
      : `${task.message || "AI is not available."} ${NO_AI_PATHS}`;
  }
  function pickMode(mode) {
    closeModal("addModal");
    editingRid = null;
    formMode = mode;
    resetForm();
    $("formTitle").textContent = mode === "url" ? "Import from URL"
                              : mode === "generate" ? "Generate with AI"
                              : mode === "paste" ? "Import pasted recipe"
                              : "New recipe";
    $("urlBlock").hidden = mode !== "url";
    $("generateBlock").hidden = mode !== "generate";
    $("pasteBlock").hidden = mode !== "paste";
    if (mode === "generate") showSentTo();
    if (mode === "url") showUrlFallback();
    openModal("formModal");
  }

  // The URL import's AI fallback: say whether it is on, and where a page
  // that recipe-scrapers cannot read would be sent.
  const URL_HINT_READY = "Tries recipe-scrapers first; falls back to AI when needed.";
  let urlFallbackReady = null;  // null: not known
  async function showUrlFallback() {
    const hint = $("urlHint");
    hint.textContent = URL_HINT_READY;
    urlFallbackReady = null;
    const task = await king.aiTask("recipe_import_page");
    if (!task) return;
    urlFallbackReady = task.state === "ready";
    hint.textContent = urlFallbackReady
      ? `Tries recipe-scrapers first; falls back to AI (Sent to: ${task.provider}) when needed.`
      : `Tries recipe-scrapers. The AI fallback is off: ${task.message || "AI is not available."} ` +
        "If a page cannot be read, copy the recipe and use Paste raw text.";
  }

  // Decision 1: say where a typed request goes before it is sent — the
  // first eligible provider (GET /api/ai/status), or why AI cannot answer.
  // R3.6: while typed requests stay on the local AI the task is personal and
  // its provider is a local AI the owner confirmed, or none ("Local AI
  // required"); a hosted provider is never named then.
  const LOCAL_AI_REQUIRED = "Local AI required.";
  let sentToRequest = 0;
  async function showSentTo() {
    const line = $("genSentTo");
    const request = ++sentToRequest;
    line.textContent = "";
    $("genGoBtn").disabled = false;
    const task = await king.generateTask();
    if (request !== sentToRequest || !task) return;
    const ready = task.state === "ready";
    const local = task.privacy === "personal";
    // Not ready: say why, offer the paths without AI, and do not send.
    $("genGoBtn").disabled = !ready;
    const why = `${task.message || "AI is not available."} ${NO_AI_PATHS}`;
    line.textContent = ready
      ? `Sent to: ${task.provider}${local ? " (your local AI only)" : ""}`
      : local && task.reason === "local_ai_required" ? `${LOCAL_AI_REQUIRED} ${why}` : why;
  }

  // Review #62 (as #58): the Generate button keeps focus while a run is in
  // flight (a local one can take up to 90 s), so it is never disabled then;
  // a flag ignores a second press and aria-disabled says so.
  let generating = false;
  async function generateRecipe() {
    if (generating) return;
    const p = document.getElementById("genPromptInput").value.trim();
    const out = document.getElementById("genResult");
    if (!p) { out.className = "result err"; out.textContent = "Type a prompt."; return; }
    out.className = "result"; out.textContent = "Generating…";
    const go = $("genGoBtn");
    generating = true;
    go.setAttribute("aria-disabled", "true");
    try {
      const r = await king.fetchJSON("/api/recipes/generate", {
        method: "POST", body: JSON.stringify({ prompt: p }),
      });
      fillFromProposal(r.proposal);
      out.className = "result ok";
      out.textContent = "Generated. Review + Save.";
    } catch (e) {
      out.className = "result err";
      out.textContent = e.message;  // the server's fixed sentence, or app.js's
    } finally {
      generating = false;
      go.removeAttribute("aria-disabled");
    }
  }

  async function importText() {
    const raw = $("pasteRecipeInput").value.trim();
    const out = $("pasteResult");
    if (!raw) {
      out.className = "result err";
      out.textContent = "Paste a recipe first.";
      return;
    }
    $("pasteImportBtn").disabled = true;
    out.className = "result";
    out.textContent = "Parsing...";
    try {
      const result = await king.fetchJSON("/api/recipes/from-text", {
        method: "POST",
        body: JSON.stringify({ text: raw }),
      });
      fillFromProposal(result.proposal);
      out.className = "result ok";
      out.textContent = "Parsed. Review the fields before saving.";
    } catch (error) {
      out.className = "result err";
      out.textContent = error.message;
    } finally {
      $("pasteImportBtn").disabled = false;
    }
  }

  function configureDifficulty() {
    const select = $("recipeDifficulty");
    const current = select.value;
    select.innerHTML = '<option value="">Not set</option>' +
      difficultyLabels.slice(0, 5).map((label, index) =>
        `<option value="${index + 1}">${index + 1} - ${king.escapeHTML(label)}</option>`
      ).join("");
    select.value = current;
  }

  // ---- form ----

  function resetForm() {
    $("urlInput").value = "";
    $("recipeName").value = "";
    $("recipeServings").value = 1;
    $("recipeTotalTime").value = "";
    $("recipeActiveTime").value = "";
    $("recipeCuisine").value = "";
    $("recipeMealSlot").value = "";
    $("recipeDifficulty").value = "";
    $("recipeEquipment").value = "";
    $("recipeIngredients").value = "";
    $("recipeIngredients").hidden = false;
    $("ingredientHint").hidden = false;
    $("ingredientReview").hidden = true;
    ingredientDrafts = [];
    ingredientSummary = null;
    ingredientReviewActive = false;
    allowIncompleteNutrition = false;
    $("formSaveBtn").textContent = "Save";
    $("recipeSteps").value = "";
    $("recipeNotes").value = "";
    $("urlResult").textContent = "";
    $("urlResult").className = "result";
    $("genPromptInput").value = "";
    $("genResult").textContent = "";
    $("genResult").className = "result";
    $("pasteRecipeInput").value = "";
    $("pasteResult").textContent = "";
    $("pasteResult").className = "result";
    $("formResult").textContent = "";
    $("formResult").className = "result";
  }

  function fillFromProposal(p) {
    $("recipeName").value = p.name || "";
    $("recipeServings").value = p.servings || 1;
    $("recipeTotalTime").value = p.total_time_min || "";
    $("recipeActiveTime").value = p.active_time_min || "";
    $("recipeCuisine").value = p.cuisine || "";
    $("recipeMealSlot").value = p.meal_slot || "";
    $("recipeDifficulty").value = p.difficulty || "";
    $("recipeEquipment").value = (p.equipment || []).join(", ");
    const ingredients = p.ingredients || [];
    $("recipeIngredients").value = ingredients.map(ingredientLine).join("\n");
    if (ingredients.some((item) => typeof item === "object")) {
      reviewIngredients(ingredients, true);
    } else {
      showRawIngredients(false);
    }
    $("recipeSteps").value = (p.steps || []).join("\n");
    $("recipeNotes").value = p.notes || "";
  }

  function ingredientLine(item) {
    if (typeof item === "string") return item;
    return [
      item.quantity != null ? item.quantity : "",
      item.unit || "",
      item.display_name || "",
    ].filter((part) => part !== "").join(" ");
  }

  function rawIngredientLines() {
    return $("recipeIngredients").value
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
  }

  function collectIngredientRows() {
    return [...$("ingredientReviewList").querySelectorAll("[data-ingredient-row]")]
      .map((row) => {
        const quantityValue = row.querySelector("[data-ingredient-quantity]").value;
        const item = {
          display_name: row.querySelector("[data-ingredient-name]").value.trim(),
          quantity: quantityValue === "" ? null : Number.parseFloat(quantityValue),
          unit: row.querySelector("[data-ingredient-unit]").value.trim() || null,
          ingredient_key: row.dataset.ingredientKey || null,
          optional: row.querySelector("[data-ingredient-optional]").checked,
        };
        // A dataset entry the owner picked in this review (4.2.0): never
        // filled by the AI. Sent only for a pick made now.
        if (row.dataset.nutritionPicked === "true") item.nutrition_picked = true;
        return item;
      })
      .filter((item) => item.display_name);
  }

  function nutritionStatusMeta(status) {
    return {
      counted: ["Counted", "circle-check", "complete"],
      missing_amount: ["Amount needed", "circle-alert", "warning"],
      unknown_unit: ["Unit not supported", "scale", "warning"],
      no_match: ["Food match needed", "search-x", "missing"],
      no_nutrition: ["No nutrient data", "database-zap", "missing"],
    }[status] || ["Review needed", "circle-help", "missing"];
  }

  function ingredientSummaryHTML(summary) {
    if (!summary || summary.empty) {
      return '<span class="nutrition-review-total">No ingredients</span>';
    }
    const issues = [
      ["missing_amount", "amount"],
      ["unknown_unit", "unit"],
      ["no_match", "match"],
      ["no_nutrition", "data"],
    ].filter(([key]) => summary[key]).map(([key, label]) =>
      `<span>${summary[key]} ${label}</span>`
    ).join("");
    return `<span class="nutrition-review-total ${summary.complete ? "is-complete" : ""}">
      ${summary.counted}/${summary.total} counted
    </span>${issues ? `<span class="nutrition-review-issues">${issues}</span>` : ""}`;
  }

  function renderIngredientReview() {
    ingredientReviewActive = true;
    $("recipeIngredients").hidden = true;
    $("ingredientHint").hidden = true;
    $("ingredientReview").hidden = false;
    $("ingredientReviewSummary").innerHTML = ingredientSummaryHTML(ingredientSummary);
    $("ingredientReviewList").innerHTML = ingredientDrafts.map((item, index) => {
      const [statusLabel, statusIcon, statusClass] = nutritionStatusMeta(
        item.nutrition_status
      );
      const macros = item.nutrition_status === "counted"
        ? [
            item.kcal != null ? `${Math.round(item.kcal)} kcal` : null,
            item.protein_g != null ? `${king.formatNumber(item.protein_g)}g P` : null,
            item.carbs_g != null ? `${king.formatNumber(item.carbs_g)}g C` : null,
            item.fat_g != null ? `${king.formatNumber(item.fat_g)}g F` : null,
          ].filter(Boolean).join(" · ")
        : "";
      const hasValues = ["kcal", "protein_g", "carbs_g", "fat_g", "fiber_g"]
        .some((key) => item[key] != null);
      const source = (item.nutrition_source === "manual" && hasValues ? "Manual" : {
        usda: "USDA",
        off: "Open Food Facts",
        ai: "AI estimate",
        user: "Manual",
        manual: "Unmatched",
        unknown: "Unmatched",
      }[item.nutrition_source] || "Unmatched") + (
        item.grams_estimated && item.nutrition_grams != null
          ? ` · ≈ ${Math.round(item.nutrition_grams)} g (estimate)` : "");
      return `<article class="ingredient-review-row nutrition-${statusClass}"
                       data-ingredient-row="${index}"
                       data-ingredient-key="${king.escapeHTML(item.ingredient_key || "")}">
        <div class="ingredient-review-fields">
          <input type="number" inputmode="decimal" step="any" min="0.000001" data-ingredient-quantity
                 aria-label="Ingredient amount" placeholder="Amount"
                 value="${item.quantity == null ? "" : king.escapeHTML(item.quantity)}">
          <input type="text" maxlength="30" data-ingredient-unit
                 aria-label="Ingredient unit" placeholder="g"
                 value="${king.escapeHTML(item.unit || "")}">
          <input type="text" maxlength="200" data-ingredient-name
                 aria-label="Ingredient name" placeholder="Ingredient"
                 value="${king.escapeHTML(item.display_name || "")}">
          <button class="icon-btn ingredient-match-btn" type="button"
                  aria-label="Choose food match" title="Choose food match">
            <i data-lucide="search"></i>
          </button>
          <button class="icon-btn ingredient-remove-btn" type="button"
                  aria-label="Remove ingredient" title="Remove ingredient">
            <i data-lucide="trash-2"></i>
          </button>
        </div>
        <div class="ingredient-review-meta">
          <span class="nutrition-state nutrition-${statusClass}">
            <i data-lucide="${statusIcon}"></i>${statusLabel}
          </span>
          <span class="num">${king.escapeHTML(macros)}</span>
          <span class="dim">${king.escapeHTML(source)}</span>
          <label class="ingredient-optional">
            <input type="checkbox" data-ingredient-optional ${item.optional ? "checked" : ""}>
            <span>Optional</span>
          </label>
        </div>
        <div class="ingredient-match-results" hidden></div>
      </article>`;
    }).join("");
    bindIngredientReview();
  }

  function markNutritionChanged(row) {
    row.classList.add("nutrition-stale");
    allowIncompleteNutrition = false;
    $("formSaveBtn").textContent = "Save";
  }

  function bindIngredientReview() {
    $("ingredientReviewList").querySelectorAll("[data-ingredient-row]").forEach((row) => {
      const index = Number(row.dataset.ingredientRow);
      if (ingredientDrafts[index]?.nutrition_picked === true) row.dataset.nutritionPicked = "true";
      row.querySelectorAll("input").forEach((input) => {
        input.addEventListener("input", () => markNutritionChanged(row));
      });
      row.querySelector(".ingredient-match-btn").addEventListener(
        "click", () => loadIngredientMatches(row)
      );
      row.querySelector(".ingredient-remove-btn").addEventListener("click", async () => {
        const rows = collectIngredientRows();
        rows.splice(Number(row.dataset.ingredientRow), 1);
        allowIncompleteNutrition = false;
        await reviewIngredients(rows);
      });
    });
  }

  async function loadIngredientMatches(row) {
    const query = row.querySelector("[data-ingredient-name]").value.trim();
    if (!query) return;
    const target = row.querySelector(".ingredient-match-results");
    const button = row.querySelector(".ingredient-match-btn");
    button.disabled = true;
    target.hidden = false;
    target.innerHTML = '<span class="dim">Searching...</span>';
    try {
      const result = await king.fetchJSON(
        `/api/nutrition/search?q=${encodeURIComponent(query)}`
      );
      if (!result.items.length) {
        target.innerHTML = '<span class="dim">No matches found.</span>';
        return;
      }
      target.innerHTML = result.items.map((match) => {
        const macros = [
          match.kcal_100g != null ? `${Math.round(match.kcal_100g)} kcal` : null,
          match.protein_100g != null ? `${king.formatNumber(match.protein_100g)}g P` : null,
        ].filter(Boolean).join(" · ");
        return `<button type="button" class="ingredient-match-option"
                        data-match-key="${king.escapeHTML(match.ingredient_key)}">
          <span>${king.escapeHTML(match.display_name)}</span>
          <small>${king.escapeHTML(macros)} per 100 g · ${king.escapeHTML((match.nutrition_source || "").toUpperCase())}</small>
        </button>`;
      }).join("");
      target.querySelectorAll("[data-match-key]").forEach((option) => {
        option.addEventListener("click", async () => {
          allowIncompleteNutrition = false;
          $("formSaveBtn").textContent = "Save";
          row.dataset.ingredientKey = option.dataset.matchKey;
          row.dataset.nutritionPicked = "true";
          await reviewIngredients(collectIngredientRows());
        });
      });
    } catch (error) {
      target.innerHTML = `<span class="result err">${king.escapeHTML(error.message)}</span>`;
    } finally {
      button.disabled = false;
    }
  }

  // Check nutrition keeps focus while its request runs (as Generate, #62):
  // its click handler reads this flag and aria-disabled says so; never
  // `disabled`, which drops the focus.
  let reviewing = false;
  async function reviewIngredients(input = null, quiet = false) {
    const ingredients = input || (
      ingredientReviewActive ? collectIngredientRows() : rawIngredientLines()
    );
    const button = $("ingredientReviewBtn");
    reviewing = true;
    button.setAttribute("aria-disabled", "true");
    try {
      // Editing: lines the owner did not change show what the recipe stores
      // (AI values, owner-typed values, picked entries), as Save keeps them.
      const body = { ingredients };
      if (editingRid) body.recipe_id = editingRid;
      const result = await king.fetchJSON("/api/nutrition/ingredients/preview", {
        method: "POST",
        body: JSON.stringify(body),
      });
      ingredientDrafts = result.items || [];
      ingredientSummary = result.summary;
      renderIngredientReview();
      return result;
    } catch (error) {
      if (!quiet) {
        $("formResult").className = "result err";
        $("formResult").textContent = error.message;
      }
      return null;
    } finally {
      reviewing = false;
      button.removeAttribute("aria-disabled");
    }
  }

  function showRawIngredients(preserveReview = true) {
    if (preserveReview && ingredientReviewActive) {
      $("recipeIngredients").value = collectIngredientRows()
        .map(ingredientLine)
        .join("\n");
    }
    ingredientReviewActive = false;
    ingredientDrafts = [];
    ingredientSummary = null;
    allowIncompleteNutrition = false;
    $("recipeIngredients").hidden = false;
    $("ingredientHint").hidden = false;
    $("ingredientReview").hidden = true;
    $("formSaveBtn").textContent = "Save";
  }

  function addIngredientRow() {
    const current = collectIngredientRows();
    ingredientDrafts = current.concat([{
      display_name: "",
      quantity: null,
      unit: "g",
      ingredient_key: "",
      optional: false,
      nutrition_status: "missing_amount",
    }]);
    ingredientSummary = null;
    allowIncompleteNutrition = false;
    renderIngredientReview();
    const name = $("ingredientReviewList")
      .lastElementChild?.querySelector("[data-ingredient-name]");
    name?.focus();
  }

  async function importUrl() {
    const url = $("urlInput").value.trim();
    if (!url) return;
    const btn = $("urlImportBtn");
    btn.disabled = true;
    $("urlResult").className = "result";
    $("urlResult").textContent = "Importing…";
    try {
      const r = await king.fetchJSON("/api/recipes/from-url", {
        method: "POST", body: JSON.stringify({ url }),
      });
      fillFromProposal(r.proposal);
      $("urlResult").className = "result ok";
      $("urlResult").textContent = r.used_llm
        ? "Parsed with AI (recipe-scrapers couldn't). Review + Save."
        : "Parsed. Review + Save.";
    } catch (e) {
      $("urlResult").className = "result err";
      $("urlResult").textContent = urlImportError(e);
    } finally {
      btn.disabled = false;
    }
  }

  // The server's "could not parse" answer, told with the way forward: with
  // the AI fallback off it is the only way; otherwise both readers failed.
  const URL_NOT_PARSED = "could not parse this URL";
  function urlImportError(e) {
    if (e.status !== 422 || e.data?.error !== URL_NOT_PARSED) return e.message;
    return urlFallbackReady === false
      ? "recipe-scrapers could not read this page, and the AI fallback is off. " +
        "Copy the recipe from the page and use Paste raw text instead."
      : "Could not read a recipe from this page. Copy the recipe from the page " +
        "and use Paste raw text instead.";
  }

  // Save checks the ingredients first (a request that can take a while),
  // then saves: the status says which step runs from the first press. The
  // button keeps focus throughout (as Generate, #62): a second press is
  // ignored by the flag and aria-disabled says so; never `disabled`.
  let saving = false;
  async function save() {
    if (saving) return;
    const btn = $("formSaveBtn");
    saving = true;
    btn.setAttribute("aria-disabled", "true");
    try {
      await saveSteps();
    } finally {
      saving = false;
      btn.removeAttribute("aria-disabled");
    }
  }

  async function saveSteps() {
    $("formResult").className = "result";
    $("formResult").textContent = "Checking ingredients…";
    const preview = await reviewIngredients();
    if (!preview) return;
    const nutritionIncomplete = !preview.summary.complete;
    if (nutritionIncomplete && !allowIncompleteNutrition) {
      allowIncompleteNutrition = true;
      $("formSaveBtn").textContent = "Save with gaps";
      $("formResult").className = "result warn";
      $("formResult").textContent = preview.summary.empty
        ? "This recipe has no ingredients. Save again to confirm."
        : `${preview.summary.incomplete} ingredient${preview.summary.incomplete === 1 ? "" : "s"} will not count toward nutrients. Fix the highlighted rows or save again.`;
      return;
    }
    const stepLines = $("recipeSteps").value.split("\n").map((s) => s.trim()).filter(Boolean);
    const body = {
      name: $("recipeName").value.trim(),
      servings: parseInt($("recipeServings").value, 10) || 1,
      total_time_min: parseInt($("recipeTotalTime").value, 10) || null,
      active_time_min: parseInt($("recipeActiveTime").value, 10) || null,
      cuisine: $("recipeCuisine").value.trim() || null,
      meal_slot: $("recipeMealSlot").value || null,
      difficulty: parseInt($("recipeDifficulty").value, 10) || null,
      equipment: $("recipeEquipment").value.split(",").map((s) => s.trim()).filter(Boolean),
      notes: $("recipeNotes").value.trim() || null,
      ingredients: preview.items,
      accept_incomplete_nutrition: nutritionIncomplete,
      steps: stepLines,
    };
    if (!editingRid) {
      body.source = formMode === "generate" ? "llm" : formMode === "url" ? "url" : "manual";
      body.source_url = formMode === "url" ? ($("urlInput").value.trim() || null) : null;
    }
    if (!body.name) { $("formResult").className = "result err"; $("formResult").textContent = "Title required."; return; }
    $("formResult").className = "result"; $("formResult").textContent = "Saving…";
    try {
      let id;
      if (editingRid) {
        await king.fetchJSON(`/api/recipes/${editingRid}`, { method: "PATCH", body: JSON.stringify(body) });
        id = editingRid;
      } else {
        const d = await king.fetchJSON("/api/recipes", { method: "POST", body: JSON.stringify(body) });
        id = d.id;
      }
      closeModal("formModal");
      window.location.href = `/recipes/${id}`;
    } catch (e) {
      $("formResult").className = "result err";
      $("formResult").textContent = e.data?.error || e.message;
    }
  }

  // ---- wiring ----

  // ?edit=<rid> opens the form modal pre-populated with that recipe.
  // Triggered by the "Edit" button on /recipes/<id>.
  async function maybeOpenEdit() {
    const params = new URLSearchParams(window.location.search);
    const rid = params.get("edit");
    if (!rid) return;
    try {
      const r = await king.fetchJSON(`/api/recipes/${rid}`);
      editingRid = +rid;
      formMode = "edit";
      resetForm();
      $("formTitle").textContent = `Edit: ${r.name}`;
      $("urlBlock").hidden = true;
      $("generateBlock").hidden = true;
      $("pasteBlock").hidden = true;
      // Pre-fill from the loaded recipe (same shape as a URL import proposal)
      fillFromProposal({
        name: r.name,
        servings: r.servings,
        total_time_min: r.total_time_min,
        active_time_min: r.active_time_min,
        cuisine: r.cuisine,
        meal_slot: r.meal_slot,
        difficulty: r.difficulty,
        equipment: r.equipment || [],
        notes: r.notes,
        ingredients: (r.ingredients || []).map(i => ({
          quantity: i.quantity,
          unit: i.unit,
          display_name: i.display_name,
          ingredient_key: i.ingredient_key,
          optional: !!i.optional,
          kcal: i.kcal,
          protein_g: i.protein_g,
          carbs_g: i.carbs_g,
          fat_g: i.fat_g,
          fiber_g: i.fiber_g,
          nutrition_source: i.nutrition_source,
          nutrition_confidence: i.nutrition_confidence,
          nutrition_basis: i.nutrition_basis,
        })),
        steps: r.steps || [],
      });
      // meal_slot select needs explicit set
      if (r.meal_slot) $("recipeMealSlot").value = r.meal_slot;
      openModal("formModal");
    } catch (e) {
      king.toast(`Couldn't load recipe ${rid}: ${e.message}`, "error");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("addRecipeBtn").addEventListener("click", openAdd);
    $("addModalClose").addEventListener("click", () => closeModal("addModal"));
    document.querySelectorAll(".add-option").forEach((b) => {
      if (b.disabled) return;
      b.addEventListener("click", () => pickMode(b.dataset.mode));
    });
    $("urlImportBtn").addEventListener("click", importUrl);
    $("genGoBtn").addEventListener("click", generateRecipe);
    $("pasteImportBtn").addEventListener("click", importText);
    $("ingredientReviewBtn").addEventListener("click", () => {
      if (reviewing) return;
      allowIncompleteNutrition = false;
      reviewIngredients();
    });
    $("ingredientRecalculateBtn").addEventListener("click", () => {
      allowIncompleteNutrition = false;
      reviewIngredients();
    });
    $("ingredientRawBtn").addEventListener("click", () => showRawIngredients());
    $("ingredientAddBtn").addEventListener("click", addIngredientRow);
    $("recipeIngredients").addEventListener("input", () => {
      allowIncompleteNutrition = false;
      $("formSaveBtn").textContent = "Save";
    });
    $("formSaveBtn").addEventListener("click", save);
    $("formCancelBtn").addEventListener("click", () => closeModal("formModal"));
    $("searchInput").addEventListener("input", render);
    document.querySelectorAll(".filter-chip").forEach((c) => {
      c.addEventListener("click", () => {
        document.querySelectorAll(".filter-chip").forEach((x) => x.setAttribute("aria-pressed", String(x === c)));
        activeFilter = c.dataset.filter;
        render();
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!$("addModal").hidden) closeModal("addModal");
        if (!$("formModal").hidden) closeModal("formModal");
      }
    });
    load();
    maybeOpenEdit();
  });
})();
