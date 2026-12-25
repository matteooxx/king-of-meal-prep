// /week - responsive week view, slot actions, recipe picker, proposal/commit.
(function () {
  const $ = (id) => document.getElementById(id);
  const SLOTS = ["breakfast", "lunch", "dinner", "snack"];
  const SLOT_LABELS = {
    breakfast: "Breakfast", lunch: "Lunch", dinner: "Dinner", snack: "Snack",
  };
  const SLOT_ICONS = { breakfast: "coffee", lunch: "soup", dinner: "moon", snack: "apple" };
  const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

  let currentStart = null;
  let currentData = null;
  let selected = null;
  let proposal = null;
  let recipes = null;
  // Swap (B1 step 12): the slot whose alternatives the Swap dialog shows,
  // {date, slot, version}, or null once it is closed; and whether a choice
  // is being saved.
  let swapping = null;
  let swapSaving = false;

  async function load(start) {
    currentStart = start;
    try {
      currentData = await king.fetchJSON(`/api/plan/week?start=${start}`);
      render(currentData);
    } catch (error) {
      $("weekRoot").innerHTML = `<p class="result err">${king.escapeHTML(error.message)}</p>`;
    }
  }

  // One total against its target: a line of text and a bar; no target, no fill.
  function barHTML(name, value, target, unit, known, count, tone) {
    const has = (v) => v !== null && v !== undefined && Number.isFinite(Number(v));
    const fmt = (v) => Number(v).toLocaleString("en-US", { maximumFractionDigits: 0 });
    const goal = has(target) && Number(target) > 0;
    const got = has(value) ? fmt(value) : "—";
    let text = goal ? `${got} / ${fmt(target)} ${unit}` : `${got} ${unit} · No target`;
    if (has(value) && known < count) text += ` (${known} of ${count} known)`;
    const fill = goal && has(value)
      ? `<i style="--v:${Math.round(Math.min(100, (Number(value) / Number(target)) * 100) * 10) / 10}%"></i>` : "";
    return `<div class="week-bar"><span>${name} <span>${king.escapeHTML(text)}</span></span><div class="progress${tone}" aria-hidden="true">${fill}</div></div>`;
  }

  function barsHTML(t) {
    t = t || {};
    return `<div class="week-bars">${barHTML("Calories", t.kcal, t.target_kcal, "kcal", t.kcal_known, t.count, "")}` +
      `${barHTML("Protein", t.protein_g, t.target_protein_g, "g", t.protein_known, t.count, " progress-p")}</div>`;
  }

  function render(data) {
    const today = king.isoToday();
    const days = Array.from({ length: 7 }, (_, index) => king.addDays(data.start, index));
    const part = (iso, opts) => new Date(iso + "T00:00:00Z").toLocaleDateString("en-IE", { timeZone: "UTC", ...opts });
    const end = king.addDays(data.start, 6);
    const sameMonth = data.start.slice(0, 7) === end.slice(0, 7);
    $("weekSub").textContent = sameMonth
      ? `${part(data.start, { day: "numeric" })} \u2013 ${part(end, { day: "numeric", month: "long" })}`
      : `${part(data.start, { day: "numeric", month: "long" })} \u2013 ${part(end, { day: "numeric", month: "long" })}`;

    const totals = data.totals || {};
    const dayLabel = (day) => new Date(day + "T00:00:00Z").toLocaleDateString("en-IE", {
      weekday: "long", day: "numeric", month: "long", timeZone: "UTC",
    });

    const strip = `<nav class="week-strip" aria-label="Days of this week">${days.map((day, index) =>
      `<a class="day-pill" href="#day-${day}"${day === today ? ' aria-current="date"' : ""} ` +
      `aria-label="${dayLabel(day)}${day === today ? " (today)" : ""}">` +
      `<span class="day-name">${DAYS[index]}</span><span class="day-num num">${day.slice(8)}</span>` +
      '<span class="day-dot" aria-hidden="true"></span></a>').join("")}</nav>`;

    const weekTotal = totals.week
      ? `<section class="week-total card"><h2>Week total</h2>${barsHTML(totals.week)}</section>`
      : "";

    let grid = '<div class="week-grid"><div class="week-slot-head"></div>';
    days.forEach((day, index) => {
      grid += `<div class="week-day-head${day === today ? " today" : ""}"><span>${DAYS[index]}</span><b class="num">${day.slice(8)}</b></div>`;
    });
    SLOTS.forEach((slot) => {
      grid += `<div class="week-slot-head m-${slot}"><i data-lucide="${SLOT_ICONS[slot]}"></i>${SLOT_LABELS[slot]}</div>`;
      days.forEach((day) => {
        grid += cellHTML(day, slot, data.plan[day]?.[slot] || null);
      });
    });
    grid += `<div class="week-slot-head">Total</div>${days.map((day) =>
      `<div class="week-total-cell">${barsHTML(totals.days?.[day])}</div>`).join("")}</div>`;

    const list = `<div class="week-day-list">${days.map((day, index) => `
      <section class="week-day-section card" id="day-${day}">
        <h2>${DAYS[index]} <span class="num">${day.slice(8)}</span>${day === today ? '<span class="chip done">Today</span>' : ""}</h2>
        ${SLOTS.map((slot) => mobileCellHTML(
          day, slot, data.plan[day]?.[slot] || null
        )).join("")}
        ${barsHTML(totals.days?.[day])}
      </section>`).join("")}</div>`;

    $("weekRoot").innerHTML = strip + weekTotal + grid + list;
    $("weekRoot").querySelectorAll("[data-week-cell]").forEach((button) => {
      button.addEventListener("click", () => openActions(button));
    });
    $("weekRoot").querySelectorAll("[data-week-swap]").forEach((button) => {
      button.addEventListener("click", () => openSwap(button.dataset.date, button.dataset.slot));
    });
  }

  // A planned meal from today on can be swapped (the server refuses the
  // past and cooked meals).
  function swappable(date, cell) {
    return Boolean(cell?.recipe_id) && cell.status === "planned" && date >= king.isoToday();
  }

  function swapButtonHTML(date, slot, cell) {
    if (!swappable(date, cell)) return "";
    return `<button type="button" class="btn week-swap-btn" data-week-swap ` +
      `data-date="${king.escapeHTML(date)}" data-slot="${king.escapeHTML(slot)}" ` +
      `aria-label="${king.escapeHTML(`Swap ${date} ${SLOT_LABELS[slot]}: ${cell.name || "recipe"}`)}">Swap</button>`;
  }

  function statusText(cell) {
    if (!cell) return "Choose recipe";
    const flags = [];
    if (cell.status && cell.status !== "planned") flags.push(cell.status);
    if (cell.locked) flags.push("locked");
    if (Number(cell.prepared_portions || 0) > 0) {
      flags.push(`${king.formatNumber(cell.prepared_portions)} ready`);
    }
    return flags.join(" · ") ||
      `${king.nutritionValue(cell.kcal)} kcal · ${king.formatNumber(cell.servings || 1)} portion${Number(cell.servings || 1) === 1 ? "" : "s"}`;
  }

  function cellAttrs(date, slot, cell) {
    return `data-week-cell data-date="${date}" data-slot="${slot}" ` +
      `data-rid="${cell?.recipe_id || ""}" data-version="${cell?.version || ""}"`;
  }

  function cellHTML(date, slot, cell) {
    const classes = [
      "week-cell",
      cell?.status === "cooked" ? "cooked" : "",
      cell?.locked ? "locked" : "",
    ].filter(Boolean).join(" ");
    const swap = swapButtonHTML(date, slot, cell);
    return `<div class="week-cell-wrap m-${slot}${cell ? "" : " meal-empty"}"><button type="button" class="${classes}" ${cellAttrs(date, slot, cell)}
      aria-label="${king.escapeHTML(`${date} ${SLOT_LABELS[slot]}: ${cell?.name || "empty"}`)}">
      <span class="recipe-name">${king.escapeHTML(cell?.name || "Choose recipe")}</span>
      ${cell ? `<span class="kcal">${king.escapeHTML(statusText(cell))}</span>` : ""}
    </button>${swap}</div>`;
  }

  function mobileCellHTML(date, slot, cell) {
    return `<div class="week-mobile-row m-${slot}${cell ? "" : " meal-empty"}"><button type="button" class="week-mobile-cell" ${cellAttrs(date, slot, cell)}>
      <span class="week-ico" aria-hidden="true"><i data-lucide="${SLOT_ICONS[slot]}"></i></span>
      <span><small>${SLOT_LABELS[slot]}${cell ? ` · ${king.escapeHTML(statusText(cell))}` : ""}</small>
      <span class="week-mobile-meal">${king.escapeHTML(cell?.name || "Choose recipe")}</span></span>
    </button>${swapButtonHTML(date, slot, cell)}</div>`;
  }

  function selectedCell() {
    return currentData?.plan?.[selected.date]?.[selected.slot] || null;
  }

  function openActions(button) {
    selected = {
      date: button.dataset.date,
      slot: button.dataset.slot,
    };
    const cell = selectedCell();
    $("cellActionTitle").textContent = `${selected.date} · ${SLOT_LABELS[selected.slot]}`;
    $("cellActionName").textContent = cell?.name || "Empty slot";
    $("cellChooseBtn").textContent = cell ? "Change recipe" : "Choose recipe";
    $("cellOpenBtn").hidden = !cell?.recipe_id;
    $("cellCookBtn").hidden = !cell?.recipe_id || cell.status === "cooked";
    $("cellSkipBtn").hidden = !cell?.recipe_id || cell.status === "skipped";
    $("cellResetBtn").hidden = !cell?.recipe_id || cell.status === "planned";
    $("cellLockBtn").hidden = !cell?.recipe_id;
    $("cellLockBtn").textContent = cell?.locked ? "Unlock" : "Lock";
    $("cellChooseBtn").disabled = cell?.status === "cooked";
    $("cellServingsField").hidden = !cell?.recipe_id;
    $("cellServings").value = cell?.servings || 1;
    if (cell?.recipe_id && cell.status !== "cooked") {
      const ready = Number(cell.prepared_portions || 0) >= Number(cell.servings || 1);
      $("cellCookBtn").innerHTML = ready
        ? '<i data-lucide="package-check"></i>Use prepared'
        : '<i data-lucide="cooking-pot"></i>Cook meal';
      king.icons();
    }
    king.openModal("cellActionModal");
  }

  async function patchSelected(payload) {
    const cell = selectedCell();
    if (cell?.version) payload.expected_version = cell.version;
    let result;
    try {
      result = await king.fetchJSON(
        `/api/plan/${selected.date}/${selected.slot}`,
        { method: "PATCH", body: JSON.stringify(payload) }
      );
    } catch (error) {
      if (error.status === 409) {
        // The slot changed since the week was loaded (or the change
        // conflicts with it): close the dialogs and show the week as it is
        // now. The caller still shows the error.
        king.closeModal("cellActionModal");
        king.closeModal("recipePickerModal");
        try {
          await load(currentStart);
        } catch {
          // The conflict is what the user needs to see, not the reload.
        }
      }
      throw error;
    }
    king.closeModal("cellActionModal");
    await load(currentStart);
    return result;
  }

  async function statusAction(status) {
    try {
      const payload = { status };
      if (status === "cooked") payload.idempotency_key = king.idempotencyKey();
      const result = await patchSelected(payload);
      const missing = result.pantry?.missing?.length || 0;
      king.toast(
        status === "cooked"
          ? (missing ? `Cooked; ${missing} pantry item(s) short.` : "Cooked. Pantry deducted.")
          : status === "skipped" ? "Skipped." : "Reset to planned.",
        "success"
      );
    } catch (error) {
      king.toast(error.message, "error");
    }
  }

  function openCook() {
    const cell = selectedCell();
    if (!cell?.recipe_id) return;
    king.closeModal("cellActionModal");
    const servings = Number(cell.servings || 1);
    const preparedPortions = Number(cell.prepared_portions || 0);
    if (preparedPortions + 0.000001 < servings) {
      const params = new URLSearchParams({
        date: selected.date,
        slot: selected.slot,
        servings: String(servings),
        version: String(cell.version),
      });
      window.location.href =
        `/recipes/${cell.recipe_id}/cook?${params.toString()}`;
      return;
    }
    king.openCook({
      date: selected.date,
      slot: selected.slot,
      recipeId: cell.recipe_id,
      name: cell.name,
      servings,
      recipeYield: cell.recipe_servings || 1,
      preparedPortions,
      expectedVersion: cell.version,
      onComplete: () => load(currentStart),
    });
  }

  async function openPicker() {
    king.closeModal("cellActionModal");
    king.openModal("recipePickerModal");
    $("recipePickerSearch").value = "";
    $("recipePickerList").innerHTML = '<p class="dim">Loading...</p>';
    try {
      if (!recipes) {
        recipes = (await king.fetchJSON("/api/recipes?limit=500")).items || [];
      }
      renderRecipePicker();
    } catch (error) {
      $("recipePickerList").innerHTML =
        `<p class="result err">${king.escapeHTML(error.message)}</p>`;
    }
  }

  function renderRecipePicker() {
    const query = $("recipePickerSearch").value.trim().toLowerCase();
    const matches = recipes.filter((recipe) => (
      !query ||
      (recipe.name || "").toLowerCase().includes(query) ||
      (recipe.cuisine || "").toLowerCase().includes(query)
    ));
    $("recipePickerList").innerHTML = matches.length
      ? matches.map((recipe) => `<button type="button" class="recipe-pick" data-rid="${recipe.id}">
          <span>${king.escapeHTML(recipe.name)}</span>
          <span class="dim">${recipe.total_time_min ? `${recipe.total_time_min} min` : ""}</span>
        </button>`).join("")
      : '<p class="dim">No matching recipes.</p>';
    $("recipePickerList").querySelectorAll("[data-rid]").forEach((button) => {
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await patchSelected({ recipe_id: Number(button.dataset.rid) });
          king.closeModal("recipePickerModal");
          king.toast("Meal assigned.", "success");
        } catch (error) {
          button.disabled = false;
          king.toast(error.message, "error");
        }
      });
    });
  }

  // --- Swap: the planner's best alternatives for one planned meal -------

  async function openSwap(date, slot) {
    if (swapSaving) return;
    const cell = currentData?.plan?.[date]?.[slot] || null;
    const request = { date, slot, version: cell?.version || null };
    swapping = request;
    $("swapTitle").textContent = `Swap · ${date} · ${SLOT_LABELS[slot] || slot}`;
    $("swapCurrent").textContent = cell?.name ? `Now: ${cell.name}` : "";
    $("swapList").innerHTML = '<p class="dim">Loading...</p>';
    king.openModal("swapModal");
    try {
      const data = await king.fetchJSON(
        `/api/plan/${encodeURIComponent(date)}/${encodeURIComponent(slot)}/alternatives`
      );
      if (swapping !== request) return;   // closed, or another slot opened
      $("swapList").innerHTML = king.swapAlternativesHTML(data);
      $("swapList").querySelectorAll("[data-swap-rid]").forEach((button) => {
        button.addEventListener("click", () => chooseSwap(request, button));
      });
    } catch (error) {
      if (swapping !== request) return;
      $("swapList").innerHTML =
        `<p class="result err">${king.escapeHTML(error.message)}</p>`;
    }
  }

  async function chooseSwap(request, button) {
    if (swapSaving || swapping !== request) return;
    const recipeId = Number(button.dataset.swapRid);
    if (!Number.isInteger(recipeId) || recipeId < 1) return;
    swapSaving = true;
    const buttons = [...$("swapList").querySelectorAll("[data-swap-rid]")];
    buttons.forEach((item) => { item.disabled = true; });
    try {
      // The existing slot PATCH: the row becomes a manual choice.
      const payload = { recipe_id: recipeId };
      if (request.version) payload.expected_version = request.version;
      await king.fetchJSON(
        `/api/plan/${encodeURIComponent(request.date)}/${encodeURIComponent(request.slot)}`,
        { method: "PATCH", body: JSON.stringify(payload) }
      );
      swapping = null;
      king.closeModal("swapModal");
      king.toast("Meal swapped.", "success");
      await load(currentStart);
    } catch (error) {
      if (error.status === 409) {
        // The slot changed since the week was loaded: the alternatives may
        // be stale, so close the dialog and show the week as it is now.
        swapping = null;
        king.closeModal("swapModal");
        king.toast(error.message, "error");
        try {
          await load(currentStart);
        } catch {
          // The conflict toast stays the message; never an unhandled rejection.
        }
      } else {
        buttons.forEach((item) => { item.disabled = false; });
        king.toast(error.message, "error");
      }
    } finally {
      swapSaving = false;
    }
  }

  function closeSwap() {
    swapping = null;
    king.closeModal("swapModal");
  }

  async function reviewProposal() {
    const button = $("planWeekBtn");
    button.disabled = true;
    try {
      proposal = await king.fetchJSON("/api/plan/week/proposal", {
        method: "POST",
        body: JSON.stringify({ start: currentStart }),
      });
      let generated = 0;
      let preserved = 0;
      Object.values(proposal.plan || {}).forEach((slots) => {
        Object.values(slots).forEach((item) => {
          if (!item || item.empty) return;
          if (item.preserved) preserved++;
          else generated++;
        });
      });
      $("weekProposalSummary").textContent =
        `${generated} new picks · ${preserved} preserved · ` +
        `${(proposal.skipped || []).length} empty`;
      $("weekProposalConflicts").textContent = (proposal.conflicts || []).length
        ? `Preserved: ${proposal.conflicts.map((item) =>
            `${item.date} ${item.slot} (${item.reason})`
          ).join(" · ")}`
        : "No existing slots need preservation.";
      $("weekProposalPicks").innerHTML = king.proposalPicksHTML(proposal);
      king.openModal("weekProposalModal");
    } catch (error) {
      king.toast(error.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  async function commitProposal() {
    if (!proposal) return;
    $("weekProposalConfirm").disabled = true;
    try {
      const result = await king.fetchJSON("/api/plan/week/commit", {
        method: "POST",
        body: JSON.stringify({
          proposal_id: proposal.proposal_id,
          expected_version: proposal.expected_version,
        }),
      });
      proposal = null;
      king.closeModal("weekProposalModal");
      king.toast(`Saved ${result.saved} planned slots.`, "success");
      await load(currentStart);
    } catch (error) {
      king.toast(error.message, "error");
    } finally {
      $("weekProposalConfirm").disabled = false;
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("prevWeekBtn").addEventListener("click", () => load(king.addDays(currentStart, -7)));
    $("nextWeekBtn").addEventListener("click", () => load(king.addDays(currentStart, 7)));
    $("todayBtn").addEventListener("click", () => load(king.mondayOf(king.isoToday())));
    $("planWeekBtn").addEventListener("click", reviewProposal);

    $("cellActionClose").addEventListener("click", () => king.closeModal("cellActionModal"));
    $("cellChooseBtn").addEventListener("click", openPicker);
    $("cellOpenBtn").addEventListener("click", () => {
      const cell = selectedCell();
      if (cell?.recipe_id) window.location.href = `/recipes/${cell.recipe_id}`;
    });
    $("cellCookBtn").addEventListener("click", openCook);
    $("cellSkipBtn").addEventListener("click", () => statusAction("skipped"));
    $("cellResetBtn").addEventListener("click", () => statusAction("planned"));
    $("cellLockBtn").addEventListener("click", async () => {
      try {
        await patchSelected({ locked: !selectedCell()?.locked });
        king.toast("Lock updated.", "success");
      } catch (error) {
        king.toast(error.message, "error");
      }
    });
    $("cellSaveServingsBtn").addEventListener("click", async () => {
      const servings = Number($("cellServings").value);
      if (!Number.isFinite(servings) || servings < 0.1) {
        king.toast("Enter a valid portion count.", "error");
        return;
      }
      try {
        await patchSelected({ servings });
        king.toast("Portions updated.", "success");
      } catch (error) {
        king.toast(error.message, "error");
      }
    });

    $("recipePickerClose").addEventListener("click", () => king.closeModal("recipePickerModal"));
    $("swapClose").addEventListener("click", closeSwap);
    // Closed any way (Escape, backdrop, the X): forget the slot, so a late
    // answer is dropped.
    $("swapModal").addEventListener("king:modalclose", () => { swapping = null; });
    $("recipePickerSearch").addEventListener("input", renderRecipePicker);
    $("weekProposalClose").addEventListener("click", () => king.closeModal("weekProposalModal"));
    $("weekProposalCancel").addEventListener("click", () => king.closeModal("weekProposalModal"));
    $("weekProposalConfirm").addEventListener("click", commitProposal);

    load(king.mondayOf(king.isoToday()));
  });
})();
