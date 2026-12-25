// Calorify's web page. No build step and no libraries: it reads the JSON API and draws the day.

const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const MEALS = { breakfast: ["Breakfast", "sunflower"], lunch: ["Lunch", "mint"], dinner: ["Dinner", "lilac"], snack: ["Snacks", "coral"] };
const MACROS = [["protein", "Protein", "coral"], ["carbohydrate", "Carbs", "sunflower"], ["total_fat", "Fat", "sky"]];
const UNITS = { serving: "servings", g: "g", ml: "mL", oz: "oz", fl_oz: "fl oz" };
const LB = 2.20462262;
// Dashboard sizes and each metric's colour, the same as the iPhone app's.
const SIZES = { hero: "Hero", featured: "Featured", compact: "Compact" };
const COLOURS = {
  calories: "coral", protein: "mint", carbohydrate: "sunflower", total_fat: "sky", saturated_fat: "sky", trans_fat: "sky", fibre: "lime",
  sodium: "pink", cholesterol: "pink", sugars: "lilac", sugar_alcohols: "lilac", potassium: "lilac", calcium: "lilac", iron: "lilac",
  vitamin_a: "sunflower", vitamin_c: "sunflower", vitamin_d: "sunflower",
};
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");

let nutrients = {};       // id -> { label, unit }, from the server
let drawing = 0;          // so a slow reply never replaces a newer page
let toastTimer;

// MARK: Building pages. Text always goes in as text, never as HTML.

function make(namespace, tag, attributes, children) {
  const node = namespace ? document.createElementNS(namespace, tag) : document.createElement(tag);
  for (const [key, value] of Object.entries(attributes || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key.startsWith("--")) node.style.setProperty(key, value);
    else if (key === "value") node.value = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}
const h = (tag, attributes, ...children) => make(null, tag, attributes, children);
const s = (tag, attributes, ...children) => make(SVG, tag, attributes, children);

const whole = (value) => Math.round(value).toLocaleString("en-CA");
const listOf = (words) => new Intl.ListFormat("en-CA", { type: "disjunction" }).format(words);
const plain = (value) => Number(value.toFixed(2)).toLocaleString("en-CA");
/** A metric's name, unit and colour. Calories aren't in the server's nutrient list. */
const info = (id) => ({ ...(id === "calories" ? { label: "Calories", unit: "cal" } : nutrients[id] || { label: id, unit: "" }), colour: COLOURS[id] || "lilac" });
/** An amount as the dashboard shows it: whole numbers once they're big enough to need no decimals. */
const amountOf = (id, value) => (id === "calories" || value >= 100 ? whole(value) : plain(Math.round(value * 10) / 10));
const withUnit = (id, value) => `${amountOf(id, value)} ${info(id).unit}`;
const parseDay = (day) => { const [y, m, d] = day.split("-").map(Number); return new Date(y, m - 1, d); };
const addDays = (day, count) => {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + count)).toISOString().slice(0, 10);
};
const dayName = (day, options = { weekday: "long", month: "short", day: "numeric" }) => parseDay(day).toLocaleDateString("en-CA", options);
const store = {
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); } catch { /* private browsing */ } },
};
let theme = ["light", "dark"].includes(store.get("theme")) ? store.get("theme") : "system";
function applyTheme(next) {
  theme = ["light", "dark"].includes(next) ? next : "system";
  store.set("theme", theme);
  if (theme === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
}
applyTheme(theme);
// One setting for each person, shared with the app. Weights are always stored in kg.
let unit = "kg";
const weightUnit = () => unit;
/** Reads a day, and the person's weight unit that comes with it. */
const getDay = async (wanted) => {
  const day = await api("GET", `/api/day${wanted ? `?day=${encodeURIComponent(wanted)}` : ""}`);
  unit = day.weightUnit === "lb" ? "lb" : "kg";
  return day;
};
const inUnit = (kg) => (weightUnit() === "lb" ? kg * LB : kg);
const weightText = (kg) => `${inUnit(kg).toFixed(1)} ${weightUnit()}`;

// MARK: Server

class SignedOut extends Error {}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method, cache: "no-store", body: body === undefined ? undefined : JSON.stringify(body),
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
    });
  } catch { throw new Error("Can't reach the server. Check your connection."); }
  const reply = await response.json().catch(() => ({}));
  if (response.status === 401 && path !== "/api/login") { showLogin(); throw new SignedOut("Signed out"); }
  if (!response.ok) throw new Error(reply.error || `The server returned an error (${response.status}).`);
  return reply;
}

function toast(message, action, run) {
  const box = $("toast");
  clearTimeout(toastTimer);
  box.replaceChildren(h("span", {}, message), action ? h("button", { onclick: () => { box.hidden = true; run(); } }, action) : "");
  box.hidden = false;
  toastTimer = setTimeout(() => { box.hidden = true; }, action ? 9000 : 4000);
}

/** Runs something a button started: shows problems, and stops a second tap while it's working. */
async function attempt(button, run, problem) {
  if (button) button.disabled = true;
  try { await run(); } catch (error) {
    if (!(error instanceof SignedOut)) problem ? (problem.textContent = error.message) : toast(error.message);
  } finally { if (button) button.disabled = false; }
}

// MARK: Dialogs

function openDialog(title, subtitle, build) {
  const dialog = h("dialog", { "aria-label": title });
  // Removed right away: the close event can wait for the next frame, which a hidden tab may not draw.
  const close = () => { dialog.close(); dialog.remove(); };
  dialog.append(
    h("div", { class: "dialog-head" },
      h("div", {}, h("h2", {}, title), subtitle ? h("p", { class: "soft small" }, subtitle) : null),
      h("button", { class: "round", "aria-label": "Close", onclick: close }, "✕")),
    build(close));
  dialog.addEventListener("close", () => dialog.remove());
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", (event) => { pressedOutside = event.target === dialog && outside(dialog, event); });
  dialog.addEventListener("click", (event) => { if (pressedOutside && outside(dialog, event)) close(); });
  document.body.append(dialog);
  dialog.showModal();
  return dialog;
}
const outside = (dialog, { clientX: x, clientY: y }) => {
  const box = dialog.getBoundingClientRect();
  return x < box.left || x > box.right || y < box.top || y > box.bottom;
};
const field = (label, input) => h("label", {}, label, input);
const numberInput = (attributes) => h("input", { type: "number", inputmode: "decimal", step: "any", min: "0", ...attributes });
const checkbox = (label, checked) => {
  const input = h("input", { type: "checkbox" });
  input.checked = Boolean(checked);
  return [h("label", { class: "check" }, input, label), input];
};
function select(options, chosen) {
  const input = h("select", {}, Object.entries(options).map(([value, label]) => h("option", { value }, label)));
  input.value = chosen;
  return input;
}
const mealSelect = (chosen) => select(Object.fromEntries(Object.entries(MEALS).map(([id, [label]]) => [id, label])), chosen);

const portion = (item) => {
  if (item.unit !== "serving") return `${plain(item.quantity)} ${UNITS[item.unit] || item.unit}`;
  return item.quantity === 1 ? item.serving || "1 serving" : `${plain(item.quantity)} × ${item.serving || "1 serving"}`;
};

function editEntry(entry) {
  openDialog(entry.name, [entry.brand, `${dayName(entry.day)} at ${entry.time}`].filter(Boolean).join(" · "), (close) => {
    const quantity = numberInput({ value: entry.quantity, required: true });
    const units = { serving: "servings", g: "g", ml: "mL", [entry.unit]: UNITS[entry.unit] || entry.unit };
    const unit = select(units, entry.unit);
    const calories = numberInput({ value: Math.round(entry.calories), required: true });
    const meal = mealSelect(entry.meal);
    const [estimateRow, estimate] = checkbox("This is an estimate", entry.estimate);
    const problem = h("p", { class: "error", role: "alert" });
    let caloriesEdited = false;
    calories.addEventListener("input", () => { caloriesEdited = true; });
    // The server does the real scaling; this only previews it.
    const preview = () => {
      if (caloriesEdited) return;
      const known = unit.value === entry.unit && quantity.valueAsNumber > 0;
      calories.value = known ? Math.round(entry.calories * quantity.valueAsNumber / entry.quantity) : "";
      calories.required = known;
    };
    quantity.addEventListener("input", preview);
    unit.addEventListener("change", preview);

    const save = h("button", { class: "button main" }, "Save");
    const remove = h("button", { class: "button warn", type: "button" }, "Delete");
    remove.addEventListener("click", () => attempt(remove, async () => {
      await api("DELETE", `/api/entries/${entry.id}`);
      close();
      toast(`Deleted ${entry.name}`, "Undo", () => attempt(null, async () => {
        await api("POST", `/api/entries/${entry.id}/restore`);
        draw();
      }));
      draw();
    }, problem));
    const stated = Object.entries(nutrients).filter(([id]) => id in entry.nutrients);
    return h("form", {
      onsubmit: (event) => {
        event.preventDefault();
        const changes = {};
        if (quantity.valueAsNumber !== entry.quantity || unit.value !== entry.unit) Object.assign(changes, { quantity: quantity.valueAsNumber, unit: unit.value });
        if (caloriesEdited && !Number.isNaN(calories.valueAsNumber)) changes.calories = calories.valueAsNumber;
        if (meal.value !== entry.meal) changes.meal = meal.value;
        if (estimate.checked !== entry.estimate) changes.estimate = estimate.checked;
        if (!Object.keys(changes).length) return close();
        attempt(save, async () => { await api("PATCH", `/api/entries/${entry.id}`, changes); close(); draw(); }, problem);
      },
    },
      h("div", { class: "pair" }, field("Amount", quantity), field("Unit", unit)),
      entry.serving ? h("p", { class: "soft small" }, `One serving is ${entry.serving}.`) : null,
      h("div", { class: "pair" }, field("Calories", calories), field("Meal", meal)),
      estimateRow,
      stated.length ? h("details", { class: "more" }, h("summary", {}, "Nutrition"), nutrientList(entry.nutrients, stated)) : null,
      entry.note ? h("p", { class: "small" }, entry.note) : null,
      entry.source ? h("p", { class: "soft small" }, "Source: ",
        /^https?:\/\//.test(entry.sourceUrl || "") ? h("a", { href: entry.sourceUrl, target: "_blank", rel: "noreferrer" }, entry.source) : entry.source) : null,
      problem, h("div", { class: "actions" }, remove, save));
  });
}

const nutrientList = (amounts, list) => h("dl", {}, list.map(([id, { label, unit }]) =>
  [h("dt", {}, label), h("dd", { class: "number" }, `${plain(amounts[id])} ${unit}`)]));

const mealNow = () => {
  const hour = new Date().getHours();
  return hour >= 5 && hour < 11 ? "breakfast" : hour >= 11 && hour < 16 ? "lunch" : hour >= 16 && hour < 21 ? "dinner" : "snack";
};

function addFood(day, chosenMeal) {
  openDialog("Add food", null, (close) => {
    const body = h("div", { class: "form" });
    let searching = 0, timer;

    const showSearch = (query = "") => {
      const input = h("input", { type: "search", placeholder: "Search foods and menus", "aria-label": "Search foods", autocomplete: "off", value: query });
      const list = h("div", { class: "results", "aria-live": "polite" });
      const run = async (online) => {
        const mine = ++searching;
        if (online) list.replaceChildren(h("p", { class: "soft" }, "Searching Open Food Facts…"));
        try {
          const result = await api("GET", `/api/foods?${new URLSearchParams({ q: input.value, online: online ? "1" : "0" })}`);
          if (mine !== searching) return;
          list.replaceChildren(
            !input.value.trim() && result.foods.length ? h("p", { class: "soft small" }, "Logged most often") : "",
            h("ul", { class: "rows" }, result.foods.map((food) => h("li", {}, h("button", { class: "row", type: "button", onclick: () => showPortion(food, input.value) },
              h("span", {}, food.name, food.verified ? h("span", { class: "tag verified" }, "verified") : null, food.estimate ? h("span", { class: "tag" }, "estimate") : null,
                h("small", {}, [food.brand, food.serving.description].filter(Boolean).join(" · "))),
              h("span", { class: "number" }, whole(food.calories)))))),
            result.foods.length || !input.value.trim() ? "" : h("p", { class: "soft" }, online && result.note ? result.note : "Nothing matched."),
            input.value.trim() && !online ? h("button", { class: "link", type: "button", onclick: () => run(true) }, "Search packaged foods online") : "");
        } catch (error) { if (mine === searching) list.replaceChildren(h("p", { class: "error" }, error.message)); }
      };
      input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, 250); });
      body.replaceChildren(input, list, h("button", { class: "link", type: "button", onclick: () => showNew(input.value) }, "Enter a new food"));
      input.focus();
      run();
    };

    const finish = (item, meal, button, problem) => attempt(button, async () => {
      const result = await api("POST", "/api/entries", { items: [item], meal, day });
      close();
      toast(result.warnings[0] || `Logged ${result.logged[0].name}, ${whole(result.logged[0].calories)} calories`);
      draw();
    }, problem);

    const showPortion = (food, query) => {
      const quantity = numberInput({ value: food.usualQuantity || 1, required: true });
      const units = { serving: "servings", ...(food.serving.grams ? { g: "g", oz: "oz" } : {}), ...(food.serving.millilitres ? { ml: "mL", fl_oz: "fl oz" } : {}) };
      const unit = select(units, food.usualUnit in units ? food.usualUnit : "serving");
      if (unit.value !== food.usualUnit && food.usualUnit) quantity.value = 1;
      const meal = mealSelect(chosenMeal || mealNow());
      const [estimateRow, estimate] = checkbox("I'm guessing the amount", false);
      const problem = h("p", { class: "error", role: "alert" });
      const log = h("button", { class: "button main" }, "Log it");
      body.replaceChildren(h("form", {
        onsubmit: (event) => {
          event.preventDefault();
          const amount = { quantity: quantity.valueAsNumber, unit: unit.value, estimate: estimate.checked || food.estimate };
          // Something logged once without being saved has no ref, so its numbers are sent again.
          finish(food.ref ? { ref: food.ref, ...amount } : {
            name: food.name, brand: food.brand, calories: food.calories, nutrients: food.nutrients,
            serving_description: food.serving.description, source: food.source, source_url: food.sourceUrl, ...amount,
          }, meal.value, log, problem);
        },
      },
        h("div", {}, h("h3", {}, food.name), h("p", { class: "soft small" }, [food.brand, `${whole(food.calories)} calories per ${food.serving.description}`].filter(Boolean).join(" · "))),
        h("div", { class: "pair" }, field("Amount", quantity), field("Unit", unit), field("Meal", meal)),
        estimateRow, problem,
        h("div", { class: "actions" }, h("button", { class: "button", type: "button", onclick: () => showSearch(query) }, "Back"), log)));
      quantity.focus();
      quantity.select();
    };

    const showNew = (name) => {
      const [fields, read] = foodFields({ name });
      const quantity = numberInput({ value: 1, required: true });
      const meal = mealSelect(chosenMeal || mealNow());
      const [saveRow, save] = checkbox("Keep this food for next time", true);
      const problem = h("p", { class: "error", role: "alert" });
      const log = h("button", { class: "button main" }, "Log it");
      body.replaceChildren(h("form", {
        onsubmit: (event) => { event.preventDefault(); finish({ ...read(), quantity: quantity.valueAsNumber, save: save.checked, source: "Entered by hand" }, meal.value, log, problem); },
      }, fields, h("div", { class: "pair" }, field("Servings eaten", quantity), field("Meal", meal)), saveRow, problem,
        h("div", { class: "actions" }, h("button", { class: "button", type: "button", onclick: () => showSearch(name) }, "Back"), log)));
    };
    queueMicrotask(() => showSearch());
    return body;
  });
}

/** Inputs for one serving of a food, and a function that reads them. */
function foodFields(food) {
  const inputs = {
    name: h("input", { required: true, maxlength: 200, value: food.name || "" }), brand: h("input", { maxlength: 200, value: food.brand || "" }),
    serving_description: h("input", { maxlength: 200, placeholder: "1 bar (40 g)", value: food.serving?.description || "" }),
    serving_grams: numberInput({ value: food.serving?.grams ?? "" }), calories: numberInput({ required: true, value: food.calories ?? "" }),
  };
  const macros = MACROS.map(([id, label]) => [id, label, numberInput({ value: food.nutrients?.[id] ?? "" })]);
  const amount = (input) => (Number.isNaN(input.valueAsNumber) ? null : input.valueAsNumber);
  return [[
    field("Name", inputs.name), field("Brand", inputs.brand),
    h("div", { class: "pair" }, field("One serving", inputs.serving_description), field("Weight (g)", inputs.serving_grams)),
    h("div", { class: "pair" }, field("Calories", inputs.calories), macros.map(([, label, input]) => field(`${label} (g)`, input))),
  ], () => ({
    name: inputs.name.value, brand: inputs.brand.value, serving_description: inputs.serving_description.value,
    serving_grams: amount(inputs.serving_grams), calories: amount(inputs.calories),
    nutrients: Object.fromEntries(macros.map(([id, , input]) => [id, amount(input)]).filter(([, value]) => value !== null)),
  })];
}

function editFood(food) {
  openDialog(food ? "Edit food" : "New food", food ? "Days you've already logged keep their numbers." : null, (close) => {
    const [fields, read] = foodFields(food || {});
    const [verifiedRow, verified] = checkbox("Verified (from nutrition label or official menu)", Boolean(food?.verified));
    const problem = h("p", { class: "error", role: "alert" });
    const save = h("button", { class: "button main" }, "Save");
    const id = food?.ref.slice(3);
    const remove = food && h("button", { class: "button warn", type: "button" }, "Remove");
    remove?.addEventListener("click", () => {
      if (!confirm(`Remove ${food.name} from your foods? Logged days don't change.`)) return;
      attempt(remove, async () => { await api("DELETE", `/api/foods/${id}`); close(); draw(); }, problem);
    });
    return h("form", {
      onsubmit: (event) => {
        event.preventDefault();
        const body = { ...read(), verified: verified.checked };
        attempt(save, async () => { await (food ? api("PATCH", `/api/foods/${id}`, body) : api("POST", "/api/foods", body)); close(); draw(); }, problem);
      },
    }, fields, verifiedRow, problem, h("div", { class: "actions" }, remove || h("span"), save));
  });
}

// MARK: Customizing the dashboard

/** Lets rows be dragged into a new order with a mouse, finger or pen, or moved with the arrow keys on their grip. */
function sortable(list, moved) {
  // Rows that shift out of the way slide there, instead of jumping.
  const slide = (change) => {
    const rows = [...list.children], before = new Map(rows.map((row) => [row, row.getBoundingClientRect().top]));
    change();
    if (reduceMotion.matches) return;
    for (const row of rows) {
      const distance = before.get(row) - row.getBoundingClientRect().top;
      if (distance && !row.classList.contains("dragging")) row.animate([{ transform: `translateY(${distance}px)` }, { transform: "none" }], { duration: 160, easing: "ease-out" });
    }
  };
  // The neighbours move rather than the row itself, so it keeps the pointer and the keyboard focus.
  const shift = (row, by) => {
    if (!by) return;
    slide(() => {
      for (let count = by; count < 0; count++) row.after(row.previousElementSibling);
      for (let count = by; count > 0; count--) row.before(row.nextElementSibling);
    });
  };
  list.addEventListener("pointerdown", (event) => {
    const grip = event.target.closest(".grip");
    if (!grip || event.button > 0) return;
    event.preventDefault();
    const row = grip.closest("li"), scroller = list.closest("dialog");
    grip.setPointerCapture(event.pointerId);
    row.classList.add("dragging");
    // The row follows the pointer from wherever it was picked up.
    const grab = event.clientY - row.getBoundingClientRect().top;
    let offset = 0;
    const follow = (clientY) => {
      const natural = row.getBoundingClientRect().top - offset;
      offset = clientY - grab - natural;
      row.style.translate = `0 ${offset}px`;
    };
    const move = ({ clientY }) => {
      const box = scroller.getBoundingClientRect();
      if (clientY < box.top + 48) scroller.scrollTop -= 10;
      else if (clientY > box.bottom - 48) scroller.scrollTop += 10;
      const others = [...list.children].filter((other) => other !== row);
      const place = others.filter((other) => { const { top, height } = other.getBoundingClientRect(); return clientY > top + height / 2; }).length;
      shift(row, place - [...list.children].indexOf(row));
      follow(clientY);
    };
    const end = () => {
      row.classList.remove("dragging");
      row.style.translate = "";
      if (offset && !reduceMotion.matches) row.animate([{ translate: `0 ${offset}px` }, { translate: "0 0" }], { duration: 160, easing: "ease-out" });
      grip.removeEventListener("pointermove", move);
      grip.removeEventListener("lostpointercapture", end);
      moved(row);
    };
    grip.addEventListener("pointermove", move);
    grip.addEventListener("lostpointercapture", end);
  });
  list.addEventListener("keydown", (event) => {
    const grip = event.target.closest(".grip"), step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
    if (!grip || !step) return;
    event.preventDefault();
    const row = grip.closest("li");
    if (!(step < 0 ? row.previousElementSibling : row.nextElementSibling)) return;
    shift(row, step);
    moved(row);
  });
}

function customize(day) {
  openDialog("Customize dashboard", "Drag to change the order. Hero is the big card at the top. Targets are optional and apply from today on.", (close) => {
    const list = h("ol", { class: "metric-list" }), adding = h("div", { class: "add-metrics" }), said = h("p", { class: "visually-hidden", "aria-live": "polite" });
    const problem = h("p", { class: "error", role: "alert" }), save = h("button", { class: "button main" }, "Save");
    const chosen = () => [...list.children];

    const refresh = () => {
      const left = ["calories", ...Object.keys(nutrients)].filter((id) => !chosen().some((row) => row.dataset.nutrient === id));
      adding.replaceChildren(...(left.length ? [h("h3", {}, "Add a metric"), h("div", { class: "chip-list" }, left.map((id) =>
        h("button", { class: "button chip", type: "button", "--fill": `var(--${info(id).colour})`, "--on": `var(--${info(id).colour}-ink)`, onclick: () => {
          const row = metricRow({ nutrient: id, size: chosen().length ? "featured" : "hero" }, day.targets[id]);
          list.append(row);
          refresh();
          row.querySelector("select").focus();
        } }, "+ ", info(id).label)))] : []));
      save.disabled = !chosen().length;
      list.dataset.empty = chosen().length ? "" : "Add at least one metric below.";
    };

    const metricRow = ({ nutrient, size }, target) => {
      const { label, unit, colour } = info(nutrient);
      const sizes = select(SIZES, size), amount = numberInput({ value: target ?? "", placeholder: "No target", "aria-label": `${label} target in ${unit}` });
      sizes.setAttribute("aria-label", `${label} size`);
      sizes.addEventListener("change", () => {
        if (sizes.value !== "hero") return;
        // Only one hero: the old one becomes featured.
        for (const other of list.querySelectorAll("select")) if (other !== sizes && other.value === "hero") other.value = "featured";
      });
      const row = h("li", { "data-nutrient": nutrient, "--fill": `var(--${colour})`, "--on": `var(--${colour}-ink)` },
        h("button", { class: "grip", type: "button", "aria-label": `Move ${label}`, title: "Drag, or use the arrow keys" }, h("span", { "aria-hidden": "true" }, "⠿")),
        h("b", { class: "metric-name" }, label),
        h("button", { class: "round small-round", type: "button", "aria-label": `Remove ${label}`, onclick: () => {
          const next = row.nextElementSibling || row.previousElementSibling;
          row.remove();
          refresh();
          (next?.querySelector(".grip") || save).focus();
        } }, "✕"),
        h("div", { class: "metric-fields" }, sizes, h("label", { class: "target" }, amount, h("span", { class: "soft" }, unit))));
      return row;
    };

    list.append(...day.dashboard.map((metric) => metricRow(metric, day.targets[metric.nutrient])));
    sortable(list, (row) => {
      const place = chosen().indexOf(row) + 1;
      said.textContent = `${info(row.dataset.nutrient).label} moved to position ${place} of ${chosen().length}.`;
    });
    refresh();
    return h("form", {
      onsubmit: (event) => {
        event.preventDefault();
        problem.textContent = "";
        const rows = chosen().map((row) => ({ row, nutrient: row.dataset.nutrient, size: row.querySelector("select").value, amount: row.querySelector("input") }));
        const wrong = rows.find(({ amount }) => amount.value !== "" && !(amount.valueAsNumber > 0));
        if (wrong) {
          problem.textContent = `Enter a ${info(wrong.nutrient).label.toLowerCase()} target above zero, or leave it empty.`;
          return wrong.amount.focus();
        }
        const metrics = rows.map(({ nutrient, size }) => ({ nutrient, size }));
        const targets = Object.fromEntries(rows.map(({ nutrient, amount }) => [nutrient, amount.value === "" ? null : amount.valueAsNumber]));
        attempt(save, async () => { await api("PUT", "/api/dashboard", { metrics, targets }); close(); draw(); }, problem);
      },
    }, list, said, adding, problem, h("div", { class: "actions" }, h("button", { class: "button", type: "button", onclick: close }, "Cancel"), save));
  });
}

function addWeight(day) {
  openDialog("Log weight", dayName(day), (close) => {
    const weight = numberInput({ required: true });
    const unit = select({ kg: "kg", lb: "lb" }, weightUnit());
    const problem = h("p", { class: "error", role: "alert" });
    const save = h("button", { class: "button main" }, "Save");
    return h("form", {
      onsubmit: (event) => {
        event.preventDefault();
        attempt(save, async () => {
          const saved = await api("POST", "/api/weights", { weight: weight.valueAsNumber, unit: unit.value, day, source: "Web" });
          close();
          toast(`Logged ${weightText(saved.kg)}`, "Undo", () => attempt(null, async () => { await api("DELETE", `/api/weights/${saved.id}`); draw(); }));
          draw();
        }, problem);
      },
    }, h("div", { class: "pair" }, field("Weight", weight), field("Unit", unit)), problem, h("div", { class: "actions" }, h("span"), save));
  });
}

// MARK: The cookie. Starts with the same bottom-left bites as the iPhone app, then finishes the unclipped top-right by 100%.

const BITES = [[140, 1, .14], [120, 1, .14], [160, 1, .14], [100, 1, .14], [180, 1, .14], [80, 1, .14], [200, 1, .14], [60, 1, .14],
  [140, .62, .16], [110, .62, .16], [170, .6, .16], [80, .62, .16], [200, .6, .16], [225, .95, .15], [35, .95, .15],
  [130, .25, .2], [60, .35, .2], [0, 0, .25], [245, .68, .19], [20, .68, .19], [275, .82, .18], [355, .82, .18],
  [315, .52, .22], [315, .92, .32]];
const CHIPS = [[28, 42], [50, 30], [45, 62], [70, 52], [25, 70], [60, 82], [78, 75], [15, 55]];
const CRUMBS = [[30, 104, 5], [44, 110, 3.5], [26, 116, 4], [56, 104, 3], [38, 122, 4.5], [64, 114, 3]];

function cookie(progress) {
  const eaten = Math.min(Math.max(progress, 0), 1);
  // Two layers make the outline: ink with smaller bites, then dough with slightly bigger ones.
  const mask = (id, inset) => s("mask", { id, maskUnits: "userSpaceOnUse", x: -10, y: -10, width: 120, height: 120 },
    s("circle", { cx: 50, cy: 50, r: 50 - inset, fill: "#fff" }),
    BITES.flatMap(([angle, distance, size], index) => {
      const growth = Math.min(Math.max(eaten * BITES.length - index, 0), 1);
      if (!growth) return [];
      const turn = angle * Math.PI / 180, radius = size * 100 * growth;
      const x = 50 + Math.cos(turn) * 50 * distance, y = 50 + Math.sin(turn) * 50 * distance;
      return [[x, y, radius], ...[-1, 1].map((side) => [x - Math.sin(turn) * radius * .85 * side, y + Math.cos(turn) * radius * .85 * side, radius * .55])]
        .map(([cx, cy, r]) => s("circle", { cx, cy, r: Math.max(0, r + inset), fill: "#000" }));
    }));
  const mood = progress >= 1.1 ? "stuffed" : eaten >= 1 ? "content" : "chewing";
  const remaining = eaten < 1 ? [
    s("defs", {}, mask("cookie-ink", -.8), mask("cookie-dough", .8)),
    s("rect", { x: -10, y: -10, width: 120, height: 120, fill: "var(--outline)", mask: "url(#cookie-ink)" }),
    s("g", { mask: "url(#cookie-dough)" }, s("rect", { x: -10, y: -10, width: 120, height: 120, fill: "var(--sunflower)" }),
      CHIPS.map(([x, y], index) => s("rect", { x: x - 4.2, y: y - 3.5, width: 8.5, height: 7, rx: 2, fill: "#5c3824", transform: `rotate(${index * 37} ${x} ${y})` }))),
  ] : [];
  return s("svg", { class: "cookie", viewBox: "-14 -2 116 130", "aria-hidden": "true" },
    ...remaining,
    CRUMBS.slice(0, Math.ceil(eaten * CRUMBS.length)).map(([cx, cy, size]) => s("circle", { cx, cy, r: size / 2, fill: "var(--sunflower)", stroke: "var(--outline)", "stroke-width": 1 })),
    eaten > 0 ? nibbles(mood) : null);
}

function nibbles(mood) {
  const stuffed = mood === "stuffed", ink = { stroke: "#2c2c2a", "stroke-width": 1.4, "stroke-linecap": "round", "stroke-linejoin": "round", fill: "none" };
  return s("g", { transform: `translate(6 96) rotate(${stuffed ? -16 : -8}) scale(${stuffed ? "1.14 .96" : "1"})` },
    s("circle", { r: 18, fill: "var(--lilac)", stroke: "var(--outline)", "stroke-width": 1.6 }),
    [-1, 1].map((side) => s("circle", { cx: side * 13, cy: 4, r: stuffed ? 4.4 : 2.7, fill: stuffed ? "var(--coral)" : "var(--pink)" })),
    [-1, 1].map((side) => stuffed
      ? s("path", { d: `M${side * 8} -7.5 L${side * 3.4} -4.8 L${side * 8} -2`, ...ink })
      : [s("circle", { cx: side * 5.7, cy: -4.6, r: 3.8, fill: "#fff", stroke: "#2c2c2a", "stroke-width": 1 }), s("circle", { cx: side * 5.7 + 1.4, cy: -6, r: 1.7, fill: "#2c2c2a" })]),
    mood === "chewing" ? s("ellipse", { cx: 0, cy: 7, rx: 3, ry: 2.5, fill: "#2c2c2a" })
      : s("path", { d: stuffed ? "M-4 7 Q-2 4.6 0 7 T4 7" : "M-5.6 5 Q0 11 5.6 5", ...ink }),
    s("circle", { cx: 5.8, cy: 12.2, r: 1.8, fill: "var(--sunflower)", stroke: "var(--outline)", "stroke-width": 1 }));
}

// MARK: Charts

function showTip(anchor, value, label) {
  const tip = $("tooltip"), box = anchor.getBoundingClientRect();
  tip.replaceChildren(h("b", {}, value), label);
  tip.hidden = false;
  const left = box.left + box.width / 2 - tip.offsetWidth / 2;
  tip.style.left = `${Math.min(Math.max(8, left), innerWidth - tip.offsetWidth - 8)}px`;
  tip.style.top = `${Math.max(8, box.top - tip.offsetHeight - 6)}px`;
}
const hideTip = () => { $("tooltip").hidden = true; };
const tipEvents = (value, label) => ({
  onpointerenter: (event) => showTip(event.currentTarget, value, label), onpointerleave: hideTip,
  onfocus: (event) => showTip(event.currentTarget, value, label), onblur: hideTip,
});

/** Round tick values covering a range. */
function ticks(low, high, count) {
  const rough = (high - low) / count || 1, power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((size) => size * power).find((size) => size >= rough);
  const first = Math.floor(low / step + 1e-9), last = Math.ceil(high / step - 1e-9);
  return Array.from({ length: last - first + 1 }, (_, index) => Number(((first + index) * step).toFixed(4)));
}

const daysBetween = (from, to) => Math.round((parseDay(to) - parseDay(from)) / 864e5);
const table = (headings, rows) => h("details", { class: "more" }, h("summary", {}, "Show as a table"),
  h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, headings.map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, rows.map((row) => h("tr", {}, row.map((text) => h("td", {}, text))))))));

const LEFT = 46, HEIGHT = 220, TOP = 12, BOTTOM = 190;
let WIDTH = 520;  // narrower on a phone, so chart text stays readable

const targetLegend = (label, dashed = true) => h("p", { class: "soft small target-legend" },
  h("span", {}, `Target ${label}`),
  dashed ? s("svg", { class: "target-swatch", viewBox: "0 0 28 6", width: 28, height: 6, "aria-hidden": "true" },
    s("line", { x1: 0, x2: 28, y1: 3, y2: 3 })) : null);

function dayLabels(from, count, x) {
  const every = count <= 7 ? 1 : count <= 31 ? 7 : 21;
  return Array.from({ length: count }, (_, index) => index).filter((index) => (count - 1 - index) % every === 0).map((index) =>
    s("text", { x: x(index), y: BOTTOM + 21, "text-anchor": "middle", class: index === count - 1 ? "strong" : null },
      dayName(addDays(from, index), count <= 7 ? { weekday: "short" } : { month: "short", day: "numeric" })));
}

/** Daily columns for one metric, with its target as a dashed line. Calories count exercise in each day's budget. */
function metricChart(history, id, title, today) {
  const count = daysBetween(history.from, history.to) + 1, isCalories = id === "calories", { label, colour } = info(id);
  const valueOf = (day) => (isCalories ? day.calories : day.nutrients[id]);
  const budgetOf = (day) => (isCalories ? (day.target ? day.target + day.exercise : null) : day.targets?.[id] ?? null);
  const words = (value) => (isCalories ? `${whole(value)} calories` : withUnit(id, value));
  const days = history.days.filter((day) => valueOf(day) !== undefined);
  const target = history.targets?.[id];
  const targetText = target ? (isCalories ? `${whole(target)} kcal` : withUnit(id, target)) : null;
  const heading = h("div", { class: "chart-title" },
    h("h2", {}, title),
    targetText ? targetLegend(targetText, Boolean(days.length)) : null);
  const card = h("section", { class: "card" }, h("div", { class: "chart-head" }, heading));
  if (!days.length) return card.append(h("p", { class: "soft" }, isCalories ? "Nothing logged in these days yet." : `No ${label.toLowerCase()} recorded in these days yet.`)), card;
  const marks = ticks(0, Math.max(...days.map(valueOf), target || 0, isCalories ? 500 : 1), 3);
  const slot = (WIDTH - LEFT) / count, width = Math.min(28, slot * .7), y = (value) => BOTTOM - value / marks.at(-1) * (BOTTOM - TOP);
  const x = (index) => LEFT + slot * (index + .5);
  card.append(s("svg", { class: "chart", viewBox: `0 0 ${WIDTH} ${HEIGHT}`, role: "group", "aria-label": title, "--fill": isCalories ? null : `var(--${colour})` },
    marks.map((mark) => [s("line", { class: "gridline", x1: LEFT, x2: WIDTH, y1: y(mark), y2: y(mark) }), s("text", { x: LEFT - 8, y: y(mark) + 4, "text-anchor": "end" }, amountOf(id, mark))]),
    days.map((day) => {
      const value = valueOf(day), budget = budgetOf(day), index = daysBetween(history.from, day.day), top = y(value), left = x(index) - width / 2, round = Math.min(4, width / 2, BOTTOM - top);
      const name = `${dayName(day.day, { weekday: "short", month: "short", day: "numeric" })}${day.day === today ? ", so far" : ""}${budget ? `, target ${amountOf(id, budget)}` : ""}`;
      return s("g", { tabindex: 0, role: "img", "aria-label": `${words(value)}, ${name}`, ...tipEvents(words(value), name) },
        s("rect", { class: "hit", x: x(index) - slot / 2, y: TOP, width: slot, height: BOTTOM - TOP }),
        // Going over is only a warning for calories: more protein or fibre can be the point.
        s("path", { class: `column${isCalories && budget && value > budget ? " over" : ""}${width < 9 ? " thin" : ""}`,
          d: `M${left} ${BOTTOM}V${top + round}q0 ${-round} ${round} ${-round}h${width - round * 2}q${round} 0 ${round} ${round}V${BOTTOM}Z` }));
    }),
    target ? s("line", { class: "target", x1: LEFT, x2: WIDTH, y1: y(target), y2: y(target) }) : null,
    dayLabels(history.from, count, x)));
  card.append(table(["Day", isCalories ? "Calories" : `${label} (${info(id).unit})`, "Target"],
    days.toReversed().map((day) => [dayName(day.day), amountOf(id, valueOf(day)), budgetOf(day) ? amountOf(id, budgetOf(day)) : "–"])));
  return card;
}
const caloriesChart = (history, title, today) => metricChart(history, "calories", title, today);

function weightTrendText(weight) {
  if (!weight) return "";
  const change = weight.weekChange;
  if (change === null || change === undefined) return dayName(weight.day, { month: "short", day: "numeric" });
  return Math.abs(inUnit(change)) < .05
    ? "same as last week"
    : `${change < 0 ? "↓" : "↑"} ${Math.abs(inUnit(change)).toFixed(1)} ${weightUnit()} this week`;
}

function weightChart(history, title, day = null) {
  const points = history.weights.map((point) => ({ ...point, value: inUnit(point.kg) }));
  const targetKg = day?.targetWeightKg ?? history.targetWeightKg ?? null;
  const targetValue = targetKg === null ? null : inUnit(targetKg);
  const latest = day?.weight ?? (points.length ? points.at(-1) : null);
  const sub = day?.weight ? weightTrendText(day.weight)
    : latest ? dayName(latest.day, { month: "short", day: "numeric" }) : "";
  const badge = day
    ? h("button", { class: "weight-badge", type: "button", onclick: () => addWeight(day.day), "aria-label": latest ? `Weight ${weightText(latest.kg)}, log a weigh-in` : "Log weight" },
        latest ? [h("b", { class: "number" }, weightText(latest.kg)), sub ? h("small", {}, sub) : null]
          : h("b", {}, "+ Log weight"))
    : latest
      ? h("span", { class: "weight-badge plain" }, h("b", { class: "number" }, weightText(latest.kg)), sub ? h("small", {}, sub) : null)
      : null;
  const values = points.map((point) => point.value);
  const minVal = points.length ? Math.min(...values) : 0, maxVal = points.length ? Math.max(...values) : 0;
  const minSpan = weightUnit() === "lb" ? 10 : 5, readingSpan = Math.max(maxVal - minVal, minSpan);
  const showTargetLine = points.length >= 2 && targetValue !== null && targetValue >= minVal - readingSpan * 2 && targetValue <= maxVal + readingSpan * 2;
  const heading = h("div", { class: "chart-title" },
    h("h2", {}, title),
    targetKg !== null ? targetLegend(weightText(targetKg), showTargetLine) : null);
  const card = h("section", { class: "card" }, h("div", { class: "chart-head" }, heading, badge));
  if (points.length < 2) {
    return card.append(h("p", { class: "soft" }, points.length ? `One weigh-in so far: ${weightText(points[0].kg)}.` : "No weigh-ins in these days yet.")), card;
  }
  const low = showTargetLine ? Math.min(minVal, targetValue) : minVal;
  const high = showTargetLine ? Math.max(maxVal, targetValue) : maxVal;
  const marks = ticks(low - .3, high + .3, 3);
  const count = daysBetween(history.from, history.to) + 1, right = WIDTH - 10;
  const x = (index) => LEFT + 6 + (right - LEFT - 6) * index / Math.max(1, count - 1), y = (value) => BOTTOM - (value - marks[0]) / (marks.at(-1) - marks[0]) * (BOTTOM - TOP);
  const places = points.map((point) => ({ ...point, x: x(daysBetween(history.from, point.day)), y: y(point.value) }));
  const line = places.map((place, index) => `${index ? "L" : "M"}${place.x} ${place.y}`).join(""), last = places.at(-1);
  const near = (index, step) => (places[index + step] ? (places[index].x + places[index + step].x) / 2 : places[index].x + step * 12);
  card.append(s("svg", { class: "chart", viewBox: `0 0 ${WIDTH} ${HEIGHT}`, role: "group", "aria-label": title },
    marks.map((mark) => [s("line", { class: "gridline", x1: LEFT, x2: WIDTH, y1: y(mark), y2: y(mark) }), s("text", { x: LEFT - 8, y: y(mark) + 4, "text-anchor": "end" }, plain(mark))]),
    showTargetLine ? s("line", { class: "target", x1: LEFT, x2: WIDTH, y1: y(targetValue), y2: y(targetValue) }) : null,
    s("path", { class: "weight-area", d: `${line}L${last.x} ${BOTTOM}L${places[0].x} ${BOTTOM}Z` }), s("path", { class: "weight-line", d: line }),
    places.map((place, index) => {
      const label = dayName(place.day, { weekday: "short", month: "short", day: "numeric" });
      return s("g", { tabindex: 0, role: "img", "aria-label": `${weightText(place.kg)}, ${label}`, ...tipEvents(weightText(place.kg), label) },
        s("rect", { class: "hit", x: near(index, -1), y: TOP, width: near(index, 1) - near(index, -1), height: BOTTOM - TOP }),
        index === places.length - 1 || places.length <= 12 ? s("circle", { class: "dot", cx: place.x, cy: place.y, r: 5 }) : null);
    }),
    dayLabels(history.from, count, x)));
  card.append(table(["Day", "Weight"], places.toReversed().map((place) => [dayName(place.day), weightText(place.kg)])));
  return card;
}

// MARK: Chat. The person's own agent answers, and logs what they ate.

const chat = { turns: [], connected: false, open: false, root: null, fab: null, panel: null, list: null, words: null, photo: null, sentPhotos: new Map(), following: null };

function previewPhoto(src, onRemove = null) {
  openDialog("Photo", null, (close) => h("div", { class: "form" },
    h("img", { class: "photo-full", src, alt: "Attached photo" }),
    h("div", { class: "actions" },
      onRemove ? h("button", { class: "button warn", type: "button", onclick: () => { onRemove(); close(); } }, "Remove") : h("span"),
      h("button", { class: "button main", type: "button", onclick: close }, "Done"))));
}

/** Shrinks a photo so it uploads quickly; labels stay readable at this size. */
async function shrink(file) {
  const picture = await createImageBitmap(file).catch(() => { throw new Error("That file isn't a photo this browser can read."); });
  const scale = Math.min(1, 1600 / Math.max(picture.width, picture.height));
  const canvas = h("canvas", { width: Math.round(picture.width * scale), height: Math.round(picture.height * scale) });
  const paper = canvas.getContext("2d");
  paper.fillStyle = "#fff"; // see-through images would turn black
  paper.fillRect(0, 0, canvas.width, canvas.height);
  paper.drawImage(picture, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL("image/jpeg", .85);
}

function chatTurn(turn) {
  const undo = (entry) => h("button", { class: "link", onclick: (event) => attempt(event.target, async () => {
    await api("DELETE", `/api/entries/${entry.id}`);
    toast(`Deleted ${entry.name}`, "Undo", () => attempt(null, async () => { await api("POST", `/api/entries/${entry.id}/restore`); draw(); }));
    await draw();
  }) }, "Undo");
  let photoEl = null;
  if (turn.photo) {
    const src = chat.sentPhotos.get(turn.id) || `/api/chat/${encodeURIComponent(turn.id)}/photo`;
    const img = h("img", { src, alt: "Sent photo" });
    photoEl = h("button", { class: "said-photo", type: "button", "aria-label": "View sent photo", onclick: () => previewPhoto(src) }, img);
    img.addEventListener("error", () => { photoEl.replaceWith(h("span", { class: "tag" }, "Photo")); }, { once: true });
  }
  return h("li", {},
    h("div", { class: "said" },
      photoEl,
      turn.text ? h("span", {}, turn.text) : null),
    h("div", { class: "answer" },
      turn.state === "waiting" ? h("p", { class: "soft" }, "Working on it…") : turn.error ? h("p", { class: "error" }, turn.error) : h("p", {}, turn.reply),
      turn.logged.map((entry) => h("div", { class: "logged" }, h("span", {}, entry.name, entry.estimate ? h("span", { class: "tag" }, "estimate") : null, h("small", {}, portion(entry))),
        h("span", { class: "number" }, whole(entry.calories)), undo(entry)))));
}

function showTurns() {
  if (!chat.list) return;
  const shown = chat.turns.slice(-20);
  if (shown.length) {
    chat.list.replaceChildren(...shown.map(chatTurn));
  } else {
    chat.list.replaceChildren(h("li", { class: "chat-hint" },
      h("p", { class: "soft small" }, "Say what you ate or add a photo of a nutrition label. Fix mistakes the same way: “actually it was a large”.")));
  }
  chat.list.scrollTop = chat.list.scrollHeight;
  if (chat.fab) chat.fab.classList.toggle("busy", chat.turns.some(({ state }) => state === "waiting"));
}

function setChatOpen(open) {
  const wasOpen = chat.open;
  chat.open = Boolean(open && chat.connected);
  if (!chat.panel || !chat.fab) return;
  chat.panel.hidden = !chat.open;
  chat.fab.setAttribute("aria-expanded", String(chat.open));
  chat.fab.hidden = chat.open || !chat.connected;
  if (chat.open) {
    showTurns();
    if (!wasOpen) chat.words?.focus();
  }
}

function ensureChatWidget() {
  if (chat.root) return;
  const words = h("textarea", { rows: 1, maxlength: 4000, "aria-label": "What did you eat?", placeholder: "Had a medium latte…", enterkeyhint: "send" });
  const file = h("input", { type: "file", accept: "image/*", class: "file", "aria-label": "Add a photo" });
  const attached = h("div", { class: "attached", hidden: true }), problem = h("p", { class: "error", role: "alert" }), send = h("button", { class: "button main" }, "Send");
  const grow = () => { words.style.height = "auto"; words.style.height = `${Math.min(words.scrollHeight + 4, 140)}px`; };
  const attach = (photo) => {
    chat.photo = photo;
    file.value = "";
    attached.hidden = !photo;
    attached.replaceChildren(...(photo ? [
      h("div", { class: "thumb-wrap" },
        h("button", { class: "thumb-btn", type: "button", "aria-label": "Preview attached photo", onclick: () => previewPhoto(photo, () => attach(null)) },
          h("img", { src: photo, alt: "Attached photo preview" })),
        h("button", { class: "thumb-x", type: "button", "aria-label": "Remove photo", onclick: () => attach(null) }, "✕")),
      h("div", { class: "attached-meta" }, h("strong", {}, "Photo attached"), h("small", {}, "Click to preview")),
      h("button", { class: "link warn-link", type: "button", onclick: () => attach(null) }, "Remove"),
    ] : []));
  };
  file.addEventListener("change", () => { if (file.files[0]) attempt(null, async () => { problem.textContent = ""; attach(await shrink(file.files[0])); }, problem); });
  words.addEventListener("input", grow);
  words.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); if (!send.disabled) form.requestSubmit(); } });
  let attemptId = null; // kept after a failed send, so trying again can't log it twice
  const form = h("form", { class: "chat-form", onsubmit: (event) => {
    event.preventDefault();
    problem.textContent = "";
    const body = { text: words.value.trim(), photo: chat.photo || undefined };
    if (!body.text && !body.photo) return words.focus();
    const same = attemptId && attemptId.text === body.text && attemptId.photo === body.photo;
    if (!same) attemptId = { ...body, id: Array.from(crypto.getRandomValues(new Uint8Array(12)), (byte) => byte.toString(16).padStart(2, "0")).join("") };
    attempt(send, async () => {
      const sentPhoto = attemptId.photo;
      const turn = await api("POST", "/api/chat", attemptId);
      attemptId = null;
      if (sentPhoto) chat.sentPhotos.set(turn.id, sentPhoto);
      words.value = "";
      grow();
      attach(null);
      chat.turns = [...chat.turns.filter(({ id }) => id !== turn.id), turn];
      showTurns();
      follow(turn.id);
    }, problem);
  } }, attached, problem, h("div", { class: "compose" }, words, h("label", { class: "button" }, "Photo", file), send));

  const list = h("ol", { class: "chat-turns", "aria-live": "polite" });
  const panel = h("section", { class: "chat-popup chat", role: "dialog", "aria-label": "What did you eat?", hidden: true },
    h("header", { class: "chat-head" },
      h("h2", {}, "What did you eat?"),
      h("button", { class: "round small-round", type: "button", "aria-label": "Close chat", onclick: () => setChatOpen(false) }, "✕")),
    list, form);
  const bubble = s("svg", { viewBox: "0 0 24 24", width: 20, height: 20, "aria-hidden": "true" },
    s("path", { fill: "currentColor", d: "M4 4h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 4v-4H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z" }));
  const fab = h("button", { class: "chat-fab", type: "button", "aria-label": "What did you eat?", "aria-expanded": "false", hidden: true, onclick: () => setChatOpen(true) },
    bubble, h("span", {}, "What did you eat?"));
  const root = h("div", { class: "chat-widget" }, panel, fab);
  document.body.append(root);
  Object.assign(chat, { root, fab, panel, list, words });
}

function removeChatWidget() {
  chat.root?.remove();
  Object.assign(chat, { turns: [], connected: false, open: false, root: null, fab: null, panel: null, list: null, words: null, photo: null, following: null });
}

function updateChatWidget(talk) {
  chat.connected = Boolean(talk?.connected);
  chat.turns = talk?.turns || [];
  if (!chat.connected) {
    if (chat.root) {
      setChatOpen(false);
      chat.fab.hidden = true;
    }
    return;
  }
  ensureChatWidget();
  showTurns();
  setChatOpen(chat.open);
  const waiting = chat.turns.find(({ state }) => state === "waiting");
  if (waiting) follow(waiting.id);
}

/** Waits for an answer without holding up the page, then brings the day up to date. */
async function follow(id) {
  if (chat.following) return;
  chat.following = id;
  let misses = 0;
  try {
    while (misses < 5) {
      let turn;
      try { turn = await api("GET", `/api/chat/${id}?wait=20`); misses = 0; } catch (error) {
        if (error instanceof SignedOut) return;
        misses++;
        await new Promise((done) => setTimeout(done, 3000));
        continue;
      }
      chat.turns = [...chat.turns.filter((item) => item.id !== turn.id), turn];
      showTurns();
      if (turn.state !== "waiting") break;
    }
  } finally { chat.following = null; }
  if (!document.querySelector("dialog")) await draw();
}

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && chat.open && !document.querySelector("dialog")) setChatOpen(false);
});

// MARK: Pages

/** What was recorded for a metric on a day, or null when nothing was: missing isn't the same as zero. */
const recorded = (day, id) => (id === "calories" ? (day.entryCount ? day.eaten.calories : null) : day.eaten.nutrients[id] ?? null);
const part = (value, target) => (target ? Math.min(100, Math.max(0, (value || 0) / target * 100)) : 0);
const bar = (value, target, fill) => h("span", { class: `track${part(value, target) ? "" : " empty"}` }, h("i", { "--part": `${part(value, target)}%`, "--fill": fill }));
const paint = (id) => ({ "--fill": `var(--${info(id).colour})`, "--on": `var(--${info(id).colour}-ink)` });

function heroCard(day, id) {
  const { label } = info(id), value = recorded(day, id);
  if (id === "calories") {
    // Exercise raises the day's budget, as it does in the app.
    const { exercise } = day, target = day.targets.calories, budget = target + exercise, eaten = day.eaten.calories;
    const gap = target ? Math.round(budget - eaten) : null;
    return h("section", { class: "card hero", ...paint(id) },
      h("div", { class: "hero-text" },
        h("p", { class: "what" }, label),
        h("strong", {}, day.entryCount ? whole(eaten) : "—"),
        target
          ? h("p", {}, `of ${whole(budget)} kcal${exercise >= .5 ? ` (${whole(target)} + ${whole(exercise)} exercise)` : ""}`)
          : h("button", { class: "link", onclick: () => customize(day) }, "Set a daily target"),
        target ? [
          bar(eaten, budget, "var(--on)"),
          h("p", { class: "small" }, !day.entryCount ? "No value recorded for this day"
            : gap > 0 ? `${whole(gap)} kcal to target` : gap < 0 ? `${whole(-gap)} kcal over target` : "Target reached"),
        ] : null),
      cookie(target ? eaten / budget : 0));
  }
  const target = day.targets[id], gap = target && value !== null ? target - value : null;
  return h("section", { class: "card hero", ...paint(id) },
    h("div", { class: "hero-text" }, h("p", { class: "what" }, label), h("strong", {}, value === null ? "—" : amountOf(id, value)),
      h("p", {}, target ? `of ${withUnit(id, target)}` : value === null ? "Nothing recorded" : info(id).unit),
      target ? [bar(value, target, "var(--on)"), h("p", { class: "small" }, value === null ? "Nothing recorded this day"
        : gap > 0 ? `${withUnit(id, gap)} to target` : gap < 0 ? `${withUnit(id, -gap)} over target` : "Target reached")] : null),
    cookie(target ? (value || 0) / target : 0));
}

function featuredTile(day, id) {
  const { label } = info(id), value = recorded(day, id), target = day.targets[id];
  return h("section", { class: "card tile-metric", ...paint(id) }, h("p", {}, label), h("b", {}, value === null ? "—" : withUnit(id, value)),
    target ? bar(value, target, "var(--on)") : null,
    h("p", { class: "small" }, value === null ? "Nothing recorded" : target ? `of ${withUnit(id, target)}` : "No target set"));
}

const compactRow = (day, id) => {
  const { label } = info(id), value = recorded(day, id), target = day.targets[id];
  return h("li", { ...paint(id) }, h("span", { class: "meter-text" }, h("span", {}, h("i", { class: "dot-mark", "aria-hidden": "true" }), label),
    h("span", { class: "number" }, value === null ? "—" : target ? `${amountOf(id, value)} of ${withUnit(id, target)}` : withUnit(id, value))),
  target ? bar(value, target, "var(--fill)") : null);
};

function dashboard(day) {
  const metrics = day.dashboard, chosen = new Set(metrics.map(({ nutrient }) => nutrient));
  const pick = (size) => metrics.filter((metric) => metric.size === size).map(({ nutrient }) => nutrient);
  const [hero] = pick("hero"), featured = pick("featured"), compact = pick("compact");
  const extra = Object.entries(nutrients).filter(([id]) => id in day.eaten.nutrients && !chosen.has(id));
  const incomplete = metrics.filter(({ nutrient }) => day.entryCount && day.eaten.partial.includes(nutrient)).map(({ nutrient }) => info(nutrient).label.toLowerCase());
  const notes = [
    incomplete.length ? h("p", { class: "soft small" }, `Some foods don't list ${listOf(incomplete)}, so the real total is higher.`) : null,
    extra.length ? h("details", { class: "more" }, h("summary", {}, "More nutrients"), nutrientList(day.eaten.nutrients, extra)) : null,
  ].filter(Boolean);
  return [
    h("div", { class: "dash-head" }, h("h2", {}, "Dashboard"), h("button", { class: "button", onclick: () => customize(day) }, "Customize")),
    hero ? heroCard(day, hero) : null,
    featured.length ? h("div", { class: "featured" }, featured.map((id) => featuredTile(day, id))) : null,
    compact.length || notes.length ? h("section", { class: "card" }, compact.length ? h("ul", { class: "meters" }, compact.map((id) => compactRow(day, id))) : null, notes) : null,
  ];
}

// MARK: Receipt. The day as a till receipt, like the app's.

/** A barcode that's the same every time for the same day. */
function barcode(day) {
  let seed = Number(day.replaceAll("-", "")), x = 0;
  const random = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; };
  const bars = [];
  while (x < 240) {
    const width = 1 + Math.floor(random() * 4);
    if (random() < .5) bars.push(s("rect", { x, y: 0, width, height: 34 }));
    x += width + 1;
  }
  return s("svg", { class: "barcode", viewBox: "0 0 240 34", preserveAspectRatio: "none", "aria-hidden": "true" }, bars);
}

function receiptNote(day, lines, items) {
  if (!items) return "nothing on the tab yet";
  const best = lines.filter((line) => line.value !== null && line.target).map((line) => ({ ...line, ratio: line.value / line.target })).sort((a, b) => b.ratio - a.ratio)[0];
  if (best?.ratio >= .7) return best.ratio >= 1 ? `${best.label.toLowerCase()} goal hit — nice!` : `${best.label.toLowerCase()} goal ${Math.floor(best.ratio * 100)}% — nice!`;
  const target = day.targets.calories;
  if (target && day.eaten.calories > target + day.exercise) return "tomorrow's a fresh page";
  return items === 1 ? "one item logged — it all counts" : `${items} items logged — tidy day`;
}

function showReceipt(day) {
  const calories = (value) => `${whole(value)} cal`;
  const items = day.meals.reduce((sum, meal) => sum + meal.entries.length, 0), target = day.targets.calories;
  const lines = day.dashboard.filter(({ nutrient }) => nutrient !== "calories")
    .map(({ nutrient }) => ({ id: nutrient, label: info(nutrient).label, value: recorded(day, nutrient), target: day.targets[nutrient] }));
  // Each row is [kind, left, right], so the same rows make the paper and the copied text.
  const rows = [["title", "CALORIFY"], ["centre", dayName(day.day, { weekday: "short", day: "numeric", month: "short", year: "numeric" }).toUpperCase()], ["rule"]];
  if (!items) rows.push(["centre", "NO ITEMS"]);
  for (const meal of day.meals) {
    rows.push(["meal", MEALS[meal.meal][0].toUpperCase()]);
    for (const entry of meal.entries) rows.push(["line", [entry.name, portion(entry)].filter((part) => part && part !== "1 serving").join(" "), calories(entry.calories)]);
  }
  rows.push(["rule"], ["line", "SUBTOTAL", calories(day.eaten.calories)]);
  if (target) {
    const change = target + day.exercise - day.eaten.calories;
    rows.push(["line", "BUDGET", calories(target)]);
    if (day.exercise >= .5) rows.push(["line", "ACTIVITY CREDIT", `+${calories(day.exercise)}`]);
    rows.push(["total", change >= 0 ? "CHANGE DUE" : "OVER BY", calories(Math.abs(change))]);
  }
  if (lines.length) {
    rows.push(["rule"]);
    for (const line of lines) rows.push(["line", line.label.toUpperCase(), line.value === null ? "—" : line.target ? `${amountOf(line.id, line.value)} / ${withUnit(line.id, line.target)}` : withUnit(line.id, line.value)]);
  }
  rows.push(["barcode"], ["centre", `${items} ${items === 1 ? "ITEM" : "ITEMS"} · THANK YOU`], ["note", receiptNote(day, lines, items)]);

  openDialog("Receipt", dayName(day.day), (close) => {
    const paper = h("div", { class: "receipt", role: "document" }, rows.map(([kind, left, right], index) => {
      const look = { "--row": index };
      if (kind === "rule") return h("hr", look);
      if (kind === "barcode") return h("div", look, barcode(day.day));
      if (kind === "line" || kind === "total") return h("p", { class: kind, ...look }, h("span", {}, left), h("span", {}, right));
      return h("p", { class: kind, ...look }, left);
    }));
    const text = rows.filter(([kind]) => kind !== "barcode").map(([kind, left, right]) => (kind === "rule" ? "-".repeat(32) : right ? `${left}  ${right}` : left)).join("\n");
    const copy = h("button", { class: "button", type: "button" }, "Copy");
    copy.addEventListener("click", () => attempt(copy, async () => {
      await navigator.clipboard.writeText(text).catch(() => { throw new Error("This browser wouldn't copy it."); });
      toast("Receipt copied");
    }));
    return h("div", { class: "form" }, paper, h("div", { class: "actions" }, copy, h("button", { class: "button main", type: "button", onclick: close }, "Done")));
  });
}

const plusIcon = (size = 14) => s("svg", { viewBox: "0 0 16 16", width: size, height: size, "aria-hidden": "true" },
  s("path", { d: "M8 2.5v11M2.5 8h11", fill: "none", stroke: "currentColor", "stroke-width": 2.4, "stroke-linecap": "round" }));

const mealCard = ({ meal, calories, entries }, day) => {
  const [label, colour] = MEALS[meal];
  return h("section", { class: "card meal" }, h("header", { "--fill": `var(--${colour})`, "--on": `var(--${colour}-ink)` }, h("span", {}, label),
    h("span", { class: "meal-total" }, h("span", { class: "number" }, whole(calories)),
      h("button", { class: "add", "aria-label": `Add food to ${label.toLowerCase()}`, onclick: () => addFood(day.day, meal) }, plusIcon(14)))),
    entries.length ? h("ul", { class: "rows" }, entries.map((entry) => h("li", {}, h("button", { class: "row", onclick: () => editEntry(entry) },
      h("span", {}, entry.name, entry.estimate ? h("span", { class: "tag" }, "estimate") : null, h("small", {}, [entry.brand, portion(entry)].filter((part) => part && part !== "1 serving").join(" · "))),
      h("span", { class: "number" }, whole(entry.calories)))))) : h("p", { class: "soft nothing-yet" }, "Nothing yet"));
};

function activityCard(day) {
  const total = day.exercise || 0, health = day.healthExercise || 0;
  const manual = (day.exerciseEntries || []).reduce((sum, item) => sum + item.calories, 0);
  let detail = "Tap to add exercise calories";
  if (total >= .5) {
    if (health >= .5 && manual >= .5) detail = `Apple Health ${whole(health)} + manual ${whole(manual)} kcal`;
    else if (health >= .5) detail = "From Apple Health";
    else detail = "Manually entered";
  }
  return h("button", { class: "card activity", onclick: () => manageExercise(day) },
    h("span", {}, "Activity budget"),
    total >= .5 ? [h("b", {}, `+${whole(total)} kcal`), h("span", {}, detail)] : h("span", {}, detail));
}

function manageExercise(day) {
  openDialog("Activity budget", dayName(day.day), (close) => {
    const calories = numberInput({ required: true, min: 1, max: 20000, step: "1", placeholder: "250" });
    const note = h("input", { maxlength: 200, placeholder: "Evening run (optional)" });
    const problem = h("p", { class: "error", role: "alert" });
    const save = h("button", { class: "button main" }, "Add exercise");
    const entries = day.exerciseEntries || [], health = day.healthExercise || 0;
    const list = entries.length ? h("ul", { class: "rows" }, entries.map((item) => h("li", { class: "row plain" },
      h("span", {}, `+${whole(item.calories)} kcal`, item.note ? h("small", {}, item.note) : null),
      h("button", {
        class: "link", type: "button",
        onclick: (event) => attempt(event.target, async () => { await api("DELETE", `/api/exercise/${item.id}`); close(); draw(); }, problem),
      }, "Remove")))) : null;
    return h("form", {
      onsubmit: (event) => {
        event.preventDefault();
        attempt(save, async () => {
          await api("POST", "/api/exercise", { day: day.day, calories: calories.valueAsNumber, note: note.value || null });
          close();
          draw();
        }, problem);
      },
    },
      health >= .5 ? h("p", { class: "small soft" }, `Apple Health is already adding +${whole(health)} kcal today. Manual entries add on top — don't count the same workout twice.`) : null,
      list,
      h("div", { class: "pair" }, field("Calories burned", calories), field("Note", note)),
      problem,
      h("div", { class: "actions" }, h("button", { class: "button", type: "button", onclick: close }, "Done"), save));
  });
}

function weightCard(day) {
  const { weight } = day;
  return h("button", { class: "card weight", onclick: () => addWeight(day.day) }, h("span", {}, "Weight"),
    weight ? [h("b", {}, weightText(weight.kg)), h("span", {}, weightTrendText(weight))] : h("span", {}, "Tap to log it"));
}

/** The day's name with arrows to the days either side. Today and Meals share the day, as in the app. */
function dayBar(day, page) {
  const isToday = day.day === day.today;
  const go = (to) => { location.hash = to === day.today ? `#/${page}` : `#/${page}/${to}`; };
  return h("div", { class: "bar" }, h("button", { class: "round", "aria-label": "Previous day", onclick: () => go(addDays(day.day, -1)) }, "‹"),
    h("h1", {}, dayName(day.day), isToday ? null : h("a", { class: "back small", href: `#/${page}` }, "Go to today")),
    h("button", { class: "round", "aria-label": "Next day", disabled: day.day >= day.today, onclick: () => go(addDays(day.day, 1)) }, "›"));
}

async function todayPage(wanted) {
  const day = await getDay(wanted);
  const [week, month] = await Promise.all([api("GET", `/api/history?from=${addDays(day.day, -6)}&to=${day.day}`), api("GET", `/api/history?from=${addDays(day.day, -29)}&to=${day.day}`)]);
  return [
    dayBar(day, "today"),
    h("div", { class: "columns" },
      h("div", { class: "stack" }, dashboard(day),
        h("button", { class: "button main narrow-only", onclick: () => addFood(day.day) }, "Add food"),
        h("div", { class: "narrow-only" }, weightCard(day))),
      h("div", { class: "stack" },
        h("div", { class: "stack wide-only" }, caloriesChart(week, "Calories, last 7 days", day.today), weightChart(month, "Weight, last 30 days", day)),
        activityCard(day))),
  ];
}

async function mealsPage(wanted) {
  const day = await getDay(wanted);
  const target = day.targets.calories, budget = target + day.exercise, eaten = day.eaten.calories, left = budget - eaten;
  const figure = (label, value) => h("p", {}, h("b", { class: "number" }, whole(value)), label);
  const found = Object.fromEntries(day.meals.map((meal) => [meal.meal, meal]));
  return [
    dayBar(day, "meals"),
    h("div", { class: "stack" },
      h("section", { class: "card strip", ...paint("calories") }, figure("Eaten", eaten),
        target ? [figure(left < 0 ? "Over" : "Left", Math.abs(left)), figure(day.exercise >= .5 ? "Budget with exercise" : "Budget", budget)]
          : h("button", { class: "link", onclick: () => customize(day) }, "Set a daily target")),
      h("div", { class: "meal-grid" }, Object.keys(MEALS).map((meal) => mealCard(found[meal] || { meal, calories: 0, entries: [] }, day))),
      h("div", { class: "duo" }, h("button", { class: "button main", onclick: () => addFood(day.day) }, "Add food"), h("button", { class: "button", onclick: () => showReceipt(day) }, "Receipt"))),
  ];
}

async function trendsPage() {
  const range = [7, 30, 90].includes(Number(store.get("range"))) ? Number(store.get("range")) : 30;
  const { today, dashboard: metrics } = await getDay();
  const history = await api("GET", `/api/history?from=${addDays(today, 1 - range)}&to=${today}`);
  const complete = history.days.filter((day) => day.day !== today && !day.partial.includes("protein") && day.nutrients.protein !== undefined);
  const first = history.weights[0], last = history.weights.at(-1), change = first && last && first !== last ? inUnit(last.kg - first.kg) : null;
  const tile = (label, value, detail) => h("section", { class: "card tile" }, h("p", {}, label), h("b", {}, value), h("p", { class: "soft small" }, detail));
  return [
    h("div", { class: "bar" }, h("h1", {}, "Trends")),
    h("div", { class: "chips", role: "group", "aria-label": "Range" }, [7, 30, 90].map((days) => h("button", { class: "button", "aria-pressed": String(days === range), onclick: () => { store.set("range", days); draw(); } }, `${days} days`))),
    h("div", { class: "stack" },
      h("div", { class: "tiles" },
        tile("Average calories", history.averageCalories === null ? "–" : whole(history.averageCalories), history.averagedDays ? `${history.averagedDays} logged ${history.averagedDays === 1 ? "day" : "days"}, not counting today` : "No full days logged yet"),
        tile("Average protein", complete.length ? `${whole(complete.reduce((sum, day) => sum + day.nutrients.protein, 0) / complete.length)} g` : "–", complete.length ? `${complete.length} ${complete.length === 1 ? "day" : "days"} where every food lists it` : "No days where every food lists it"),
        tile("Weight change", change === null ? "–" : `${change > 0 ? "+" : change < 0 ? "−" : ""}${Math.abs(change).toFixed(1)} ${weightUnit()}`, change === null ? "Needs two weigh-ins" : `Since ${dayName(first.day, { month: "short", day: "numeric" })}`)),
      h("div", { class: "columns" }, metrics.map(({ nutrient }) => metricChart(history, nutrient, info(nutrient).label, today)), weightChart(history, "Weight"))),
  ];
}

async function foodsPage() {
  const { foods } = await api("GET", "/api/foods/saved");
  const list = h("ul", { class: "rows" });
  const filter = h("input", { type: "search", placeholder: "Filter your foods", "aria-label": "Filter your foods", autocomplete: "off" });
  const show = () => {
    const wanted = filter.value.trim().toLowerCase();
    const found = foods.filter((food) => [food.name, food.brand, ...food.aliases].join(" ").toLowerCase().includes(wanted));
    list.replaceChildren(...(found.length ? found.map((food) => h("li", {}, h("button", { class: "row", onclick: () => editFood(food) },
      h("span", {}, food.name, food.verified ? h("span", { class: "tag verified" }, "verified") : null, food.estimate ? h("span", { class: "tag" }, "estimate") : null, h("small", {}, [food.brand, food.serving.description].filter(Boolean).join(" · "))),
      h("span", { class: "number" }, whole(food.calories))))) : [h("li", {}, h("p", { class: "soft empty-day" }, foods.length ? "No foods match." : "Foods you or your agent save will show up here."))]));
  };
  filter.addEventListener("input", show);
  show();
  return [
    h("div", { class: "bar" }, h("h1", {}, "Your foods"), h("button", { class: "button main", onclick: () => editFood(null) }, "New food")),
    h("div", { class: "stack" }, foods.length > 6 ? filter : null, h("section", { class: "card meal" }, list)),
  ];
}

// MARK: Restaurant menus

const jobs = {};  // source -> { text, error, busy }: uploads keep running while pages are redrawn
const jobLine = (key) => h("p", { class: jobs[key]?.error ? "error" : "job", id: `job-${key}`, role: "status" }, jobs[key]?.text || "");
function setJob(key, job) {
  jobs[key] = job;
  $(`job-${key}`)?.replaceWith(jobLine(key));
  document.querySelectorAll(`[data-source="${key}"]`).forEach((control) => { control.disabled = Boolean(job.busy); });
}

/** Uploads one file. Each restaurant has its own request and its own result, so several can run together. */
function uploadMenu(source, file) {
  if (jobs[source.source]?.busy) return;
  setJob(source.source, { busy: true, text: "Uploading…" });
  const finish = (job) => { setJob(source.source, job); if (location.hash === "#/menus") draw(); };
  const request = new XMLHttpRequest();
  request.open("POST", `/api/sources/${source.source}/upload`);
  request.upload.onprogress = ({ loaded, total }) => {
    setJob(source.source, { busy: true, text: loaded < total ? `Uploading… ${Math.floor(loaded / total * 100)}%` : "Reading the menu…" });
  };
  request.onerror = () => finish({ error: true, text: "Can't reach the server. Try that file again." });
  request.onload = () => {
    let reply = {};
    try { reply = JSON.parse(request.responseText); } catch { /* not from this server */ }
    if (request.status === 401) { finish({}); return showLogin(); }
    if (request.status !== 200) return finish({ error: true, text: reply.error || `The upload failed (${request.status}).` });
    const before = source.foodCount || 0, fewer = reply.foodCount < before * 0.8;
    finish({ error: fewer, text: `Updated: ${whole(reply.foodCount)} foods${before && before !== reply.foodCount ? `, was ${whole(before)}` : ""}.${fewer ? " Part of the menu may be missing from that file." : ""}` });
  };
  request.send(file);
}

/** Works out which restaurant each file is for from its type. */
function sortFiles(files, sources) {
  const unknown = [], taken = new Set();
  for (const file of files) {
    const ending = `.${file.name.split(".").pop().toLowerCase()}`;
    const source = sources.find((item) => item.kind === "upload" && item.accept.split(",").includes(ending));
    if (!source || taken.has(source.source)) { unknown.push(file.name); continue; }
    taken.add(source.source);
    uploadMenu(source, file);
  }
  if (unknown.length) toast(`Not sure which restaurant ${unknown.join(", ")} is for. Use that restaurant's own button.`);
}

async function menusPage() {
  const sources = await api("GET", "/api/status");
  if (sources.some((source) => source.refreshing)) setTimeout(() => { if (location.hash === "#/menus") draw(); }, 3000);
  const picker = (attributes, chosen) => {
    const input = h("input", { type: "file", class: "file", ...attributes });
    input.addEventListener("change", () => { chosen([...input.files]); input.value = ""; });
    return input;
  };
  const drop = h("section", { class: "card drop" }, h("h2", {}, "Drop menu files here"),
    h("p", { class: "soft" }, "Add several at once. Each goes to the right restaurant."),
    h("label", { class: "button main" }, "Choose files", picker({ multiple: true }, (files) => sortFiles(files, sources))));
  drop.addEventListener("dragover", (event) => { event.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (event) => { event.preventDefault(); drop.classList.remove("over"); sortFiles([...event.dataTransfer.files], sources); });
  return [
    h("div", { class: "bar" }, h("a", { class: "back", href: "#/settings" }, "‹ Settings"), h("h1", {}, "Restaurant menus"), h("span")),
    h("div", { class: "stack" }, drop, h("div", { class: "columns" }, sources.map((source) => {
      const key = source.source, busy = Boolean(jobs[key]?.busy);
      return h("section", { class: "card" }, h("h2", {}, source.name),
        h("p", { class: "soft" }, source.available ? `${whole(source.foodCount || 0)} foods · updated ${ago(source.updatedAt)}` : "No menu yet"),
        source.lastError && !jobs[key]?.error ? h("p", { class: "error" }, `Last try failed: ${source.lastError}`) : null,
        source.refreshing ? h("p", { class: "job", role: "status" }, "Downloading. This can take a few minutes.") : jobLine(key),
        h("div", { class: "actions" }, source.kind === "upload"
          ? h("label", { class: "button" }, source.available ? "Upload a new file" : "Upload a file", picker({ accept: source.accept, "data-source": key, disabled: busy }, ([file]) => file && uploadMenu(source, file)))
          : h("button", { class: "button", disabled: source.refreshing, onclick: (event) => attempt(event.target, async () => { await api("POST", `/api/sources/${key}/refresh`); draw(); }) }, "Check for updates")),
        h("details", { class: "more" }, h("summary", {}, source.kind === "upload" ? "How to get the file" : "Details"),
          h("p", { class: "small" }, source.howTo),
          source.notes.length ? h("ul", { class: "notes small soft" }, source.notes.map((note) => h("li", {}, note))) : null,
          source.available ? h("p", { class: "small soft url" }, `${location.origin}${source.catalogPath}`) : null));
    }))),
  ];
}
// A file dropped beside the box would otherwise open in place of the page.
for (const type of ["dragover", "drop"]) addEventListener(type, (event) => event.preventDefault());
addEventListener("beforeunload", (event) => { if (Object.values(jobs).some((job) => job.busy)) event.preventDefault(); });

// MARK: Settings, people, and devices

function ago(time) {
  if (!time) return "never";
  const minutes = Math.round((Date.now() - new Date(time)) / 60_000), text = new Intl.RelativeTimeFormat("en-CA", { numeric: "auto" });
  return minutes < 1 ? "just now" : minutes < 60 ? text.format(-minutes, "minute") : minutes < 1440 ? text.format(-Math.round(minutes / 60), "hour") : text.format(-Math.round(minutes / 1440), "day");
}

function showToken(title, token, advice) {
  openDialog(title, "It's only shown now, so copy it before closing this.", (close) => {
    const box = h("input", { readonly: true, value: token, "aria-label": "Token", autocomplete: "off", spellcheck: "false" });
    const copy = h("button", { class: "button main" }, "Copy");
    copy.addEventListener("click", async () => {
      box.select();
      try { await navigator.clipboard.writeText(token); copy.textContent = "Copied"; } catch { copy.textContent = "Press copy on your keyboard"; }
    });
    return h("div", { class: "form" }, field("Token", box), h("p", { class: "soft small" }, advice), h("div", { class: "actions" }, h("button", { class: "button", onclick: close }, "Done"), copy));
  });
}

/** A dialog with one name in it. */
function askName(title, subtitle, label, value, action, run, extra) {
  openDialog(title, subtitle, (close) => {
    const input = h("input", { required: true, maxlength: 40, value, autocomplete: "off" }), problem = h("p", { class: "error", role: "alert" }), save = h("button", { class: "button main" }, action);
    return h("form", {
      onsubmit: (event) => { event.preventDefault(); attempt(save, async () => { const result = await run(input.value); close(); await draw(); result?.(); }, problem); },
    }, field(label, input), extra, problem, h("div", { class: "actions" }, h("span"), save));
  });
}

function addDevice(person) {
  const [row, manage] = checkbox("Can add people and devices", false);
  askName(`Add a device for ${person.name}`, "Give each app, agent or browser its own, so you can turn one off alone.", "What is it?", "", "Create token", async (label) => {
    const { token } = await api("POST", `/api/people/${person.id}/tokens`, { label, manage: manage.checked });
    return () => showToken(`Token for ${label}`, token, "Paste it where the app, agent or browser asks for a token.");
  }, row);
}

/** The agent that answers this person in the app and on this page. */
function connectAgent(person) {
  const { agent } = person;
  openDialog(`${person.name}'s agent`, `Answers "What did you eat?" here and in the app. Any agent with an OpenAI-style chat API works.`, (close) => {
    const url = h("input", { type: "url", required: true, placeholder: "https://agent.example.com/v1", autocomplete: "off", value: agent?.url || "" });
    const key = h("input", { type: "password", autocomplete: "off", placeholder: agent?.hasKey ? "Leave empty to keep it" : "API key for your agent (optional)" });
    const model = h("input", { autocomplete: "off", placeholder: "Found automatically when there's one", value: agent?.model || "" });
    const picker = h("select", { hidden: true, "aria-label": "Model" });
    const modelStatus = h("p", { class: "soft small model-status" });
    const refresh = h("button", { class: "link", type: "button" }, "Load models");
    const problem = h("p", { class: "error", role: "alert" }), save = h("button", { class: "button main" }, agent ? "Save" : "Connect");
    const remove = agent && h("button", { class: "button warn", type: "button" }, "Disconnect");
    const CUSTOM = "__custom__";
    let models = [], timer = null, seq = 0;

    const currentModel = () => (!picker.hidden && picker.value !== CUSTOM ? picker.value : model.value);
    const syncModelControl = () => {
      const selected = currentModel().trim();
      if (!models.length) {
        picker.hidden = true;
        model.hidden = false;
        return;
      }
      picker.replaceChildren(
        ...models.map((id) => h("option", { value: id }, id)),
        h("option", { value: CUSTOM }, "Custom model…"),
      );
      picker.hidden = false;
      if (!selected) {
        picker.value = models[0];
        model.value = models[0];
        model.hidden = true;
      } else if (models.includes(selected)) {
        picker.value = selected;
        model.hidden = true;
      } else {
        picker.value = CUSTOM;
        model.hidden = false;
      }
    };

    picker.addEventListener("change", () => {
      if (picker.value === CUSTOM) {
        model.hidden = false;
        model.focus();
      } else {
        model.value = picker.value;
        model.hidden = true;
      }
    });

    const loadModels = async (manual = false) => {
      const rawUrl = url.value.trim();
      if (!rawUrl) {
        if (manual) modelStatus.textContent = "Enter an address first.";
        return;
      }
      try {
        const parsed = new URL(rawUrl);
        if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return;
      } catch {
        if (manual) modelStatus.textContent = "Enter a valid http:// or https:// address.";
        return;
      }
      const mine = ++seq;
      refresh.disabled = true;
      modelStatus.textContent = "Checking models…";
      try {
        const reply = await api("POST", `/api/people/${person.id}/agent/models`, { url: rawUrl, key: key.value });
        if (mine !== seq) return;
        models = reply.models || [];
        syncModelControl();
        modelStatus.textContent = models.length
          ? `Found ${models.length} ${models.length === 1 ? "model" : "models"}.`
          : "This agent didn't list models — enter one manually.";
      } catch (error) {
        if (mine !== seq) return;
        models = [];
        syncModelControl();
        modelStatus.textContent = error.message;
      } finally {
        if (mine === seq) refresh.disabled = false;
      }
    };

    const scheduleLoad = () => {
      clearTimeout(timer);
      timer = setTimeout(() => loadModels(false), 450);
    };
    url.addEventListener("input", scheduleLoad);
    key.addEventListener("input", scheduleLoad);
    url.addEventListener("change", () => { clearTimeout(timer); loadModels(false); });
    key.addEventListener("change", () => { clearTimeout(timer); loadModels(false); });
    refresh.addEventListener("click", () => { clearTimeout(timer); loadModels(true); });
    if (agent) loadModels(false);

    const finish = () => { clearTimeout(timer); seq += 1; close(); };
    remove?.addEventListener("click", () => attempt(remove, async () => { await api("DELETE", `/api/people/${person.id}/agent`); finish(); draw(); }, problem));
    const modelField = h("div", { class: "model-field" },
      h("div", { class: "field-head" }, h("span", {}, "Model"), refresh),
      picker, model, modelStatus);
    return h("form", { onsubmit: (event) => {
      event.preventDefault();
      clearTimeout(timer);
      problem.textContent = "";
      attempt(save, async () => {
        await api("PUT", `/api/people/${person.id}/agent`, { url: url.value, key: key.value, model: currentModel() });
        finish();
        toast("Agent connected");
        draw();
      }, problem);
    } }, field("Agent API URL", url), field("Agent API Key", key), modelField,
      h("p", { class: "soft small" }, `Enter your agent's OpenAI-compatible API URL and key. Separately, configure your agent's MCP connection with a Calorify device token made for ${person.name} above. Only let it use tools you'd trust everyone with this page to use.`),
      problem, h("div", { class: "actions" }, remove || h("span"), save));
  });
}

async function settingsPage() {
  const [me, day] = await Promise.all([api("GET", "/api/me"), getDay()]);
  const { people } = me.manage ? await api("GET", "/api/people") : { people: [] };
  const targetInput = numberInput({
    step: "0.1", min: 20, max: 1100, placeholder: "Optional",
    value: day.targetWeightKg === null || day.targetWeightKg === undefined ? "" : inUnit(day.targetWeightKg).toFixed(1),
  });
  const targetProblem = h("p", { class: "error", role: "alert" });
  const targetSave = h("button", { class: "button main" }, "Save");
  const targetForm = h("form", {
    class: "inline-form",
    onsubmit: (event) => {
      event.preventDefault();
      const raw = targetInput.value.trim();
      const kg = raw ? targetInput.valueAsNumber * (unit === "lb" ? 0.45359237 : 1) : null;
      attempt(targetSave, async () => {
        await api("PUT", "/api/settings", { target_weight_kg: kg });
        toast(kg === null ? "Target weight cleared" : `Target weight set to ${weightText(kg)}`);
        await draw();
      }, targetProblem);
    },
  },
    h("div", { class: "inline-row" },
      field(`Target body weight (${unit})`, targetInput),
      targetSave),
    targetProblem);
  const units = h("section", { class: "card" }, h("h2", {}, "Weight"),
    h("div", { class: "chips", role: "group", "aria-label": "Show weight in" }, [["kg", "Kilograms"], ["lb", "Pounds"]].map(([value, label]) =>
      h("button", { class: "button", "aria-pressed": String(unit === value), onclick: (event) => attempt(event.currentTarget, async () => {
        if (unit === value) return;
        await api("PUT", "/api/settings", { weight_unit: value });
        toast(`Weights are now in ${label.toLowerCase()}`);
        await draw();
      }) }, `${label} (${value})`))),
    targetForm,
    h("p", { class: "soft small" }, `For ${me.name}, here, in the iPhone app and for your agent.`),
    h("p", { class: "soft small" }, me.lastSyncedAt ? `Last app sync: ${ago(me.lastSyncedAt)}${me.lastSyncedBy ? ` (${me.lastSyncedBy})` : ""}.` : "No iPhone app has synced yet."));
  const appearance = h("section", { class: "card" }, h("h2", {}, "Appearance"),
    h("div", { class: "chips", role: "group", "aria-label": "Appearance" }, [["system", "System"], ["light", "Light"], ["dark", "Dark"]].map(([value, label]) =>
      h("button", { class: "button", "aria-pressed": String(theme === value), onclick: () => {
        if (theme === value) return;
        applyTheme(value);
        draw();
      } }, label))),
    h("p", { class: "soft small" }, "Saved for this browser."));
  return [
    h("div", { class: "bar" }, h("h1", {}, "Settings"), h("button", { class: "button", onclick: () => attempt(null, async () => { await api("POST", "/api/logout"); showLogin(); }) }, "Sign out")),
    h("div", { class: "stack" }, units, appearance,
      h("a", { class: "card row-card", href: "#/menus" }, h("span", {}, h("b", {}, "Restaurant menus"), h("small", {}, "Update what restaurants serve · syncs automatically to connected iPhone apps")), "›"),
      me.manage ? null : h("section", { class: "card" }, h("p", {}, `Signed in as ${me.name}.`), h("p", { class: "soft" }, "This sign-in can't manage people and devices.")),
      people.map((person) => h("section", { class: "card meal" },
        h("header", { "--fill": "var(--lilac)", "--on": "var(--lilac-ink)" }, person.name, h("button", { class: "link", onclick: () => askName("Change name", null, "Name", person.name, "Save", async (name) => { await api("PATCH", `/api/people/${person.id}`, { name }); }) }, "Rename")),
        h("ul", { class: "rows" }, person.tokens.length ? person.tokens.map((token) => h("li", { class: "row plain" },
          h("span", {}, token.label, " ", token.id === me.tokenId ? h("span", { class: "tag" }, "you're using this") : null, token.manage ? h("span", { class: "tag" }, "can manage") : null, h("small", {}, token.lastUsedAt ? `Used ${ago(token.lastUsedAt)}` : "Not used yet")),
          h("button", { class: "link", onclick: () => {
            if (!confirm(`Revoke ${token.label}? It will be deleted and lose access right away.${token.id === me.tokenId ? " You'll be signed out here." : ""}`)) return;
            attempt(null, async () => { await api("DELETE", `/api/tokens/${token.id}`); draw(); });
          } }, "Revoke"))) : h("li", {}, h("p", { class: "soft empty-day" }, "No devices yet."))),
        person.agent ? h("p", { class: "agent" }, `Chat agent: ${person.agent.model} at ${new URL(person.agent.url).host}`) : null,
        h("div", { class: "foot" }, h("button", { class: "button", onclick: () => addDevice(person) }, "Add a device"),
          h("button", { class: "button", onclick: () => connectAgent(person) }, person.agent ? "Change agent" : "Connect an agent")))),
      me.manage ? h("div", {}, h("button", { class: "button main", onclick: () => askName("Add a person", "They get their own log, weight and targets. Saved foods and menus are shared.", "Name", "", "Add", async (name) => { await api("POST", "/api/people", { name }); }) }, "Add a person")) : null),
  ];
}

function shortAgo(time) {
  if (!time) return "never";
  const minutes = Math.max(0, Math.round((Date.now() - new Date(time)) / 60_000));
  return minutes < 1 ? "just now" : minutes < 60 ? `${minutes}m ago` : minutes < 1440 ? `${Math.round(minutes / 60)}h ago` : `${Math.round(minutes / 1440)}d ago`;
}

function renderTopStatus(me) {
  const bar = $("top-status");
  if (!bar) return;
  if (!me) return bar.replaceChildren();
  const syncedAt = me.lastSyncedAt ? new Date(me.lastSyncedAt) : null;
  const syncAgeHours = syncedAt ? (Date.now() - syncedAt.getTime()) / 3_600_000 : Infinity;
  const syncState = !syncedAt ? "off" : syncAgeHours < 24 ? "ok" : "stale";
  const syncLabel = syncedAt ? `Synced ${shortAgo(me.lastSyncedAt)}` : "Not synced";
  const syncTitle = syncedAt
    ? `${me.lastSyncedBy || "App"} · ${syncedAt.toLocaleString("en-CA", { dateStyle: "medium", timeStyle: "short" })}`
    : "No app has synced with this server yet";
  const syncPill = h("a", { class: `status-pill ${syncState}`, href: "#/settings", title: syncTitle },
    h("span", { class: "status-dot", "aria-hidden": "true" }), h("span", {}, syncLabel));

  const chatConnected = Boolean(me.chat?.connected);
  const chatPill = chatConnected
    ? h("button", {
      class: "status-pill ok", type: "button",
      title: `Chat agent connected${me.chat.model ? ` (${me.chat.model})` : ""} — click to open chat`,
      onclick: () => setChatOpen(!chat.open),
    }, h("span", { class: "status-dot", "aria-hidden": "true" }), h("span", {}, "Chat"))
    : h("a", {
      class: "status-pill off", href: "#/settings",
      title: "No chat agent connected — connect one in Settings",
    }, h("span", { class: "status-dot", "aria-hidden": "true" }), h("span", {}, "Chat off"));

  const addBtn = h("button", {
    class: "top-add", type: "button", title: "Add food", "aria-label": "Add food",
    onclick: () => addFood(shownDay || undefined),
  }, plusIcon(16));

  bar.replaceChildren(syncPill, chatPill, addBtn);
}

async function showLogin() {
  const mine = ++drawing;
  document.querySelectorAll("dialog").forEach((dialog) => dialog.close());
  $("top").hidden = true;
  renderTopStatus(null);
  removeChatWidget();
  if (document.querySelector(".login form")) return;
  if ((await api("GET", "/api/setup").catch(() => ({}))).needed) return showSetup();
  if (mine !== drawing) return;
  const token = h("input", { type: "password", required: true, autocomplete: "current-password" }), problem = h("p", { class: "error", role: "alert" }), button = h("button", { class: "button main" }, "Sign in");
  $("main").replaceChildren(h("section", { class: "card login" }, h("form", {
    onsubmit: (event) => {
      event.preventDefault();
      attempt(button, async () => { await api("POST", "/api/login", { token: token.value }); $("main").replaceChildren(); await draw(); }, problem);
    },
  }, h("div", {}, h("h1", {}, "Calorify"), h("p", { class: "soft" }, "Enter a token from this server. This browser will stay signed in.")), field("Token", token), problem, button)));
  token.focus();
}

function showSetup() {
  const code = h("input", { required: true, autocomplete: "off", spellcheck: "false" }), name = h("input", { required: true, maxlength: 40, autocomplete: "given-name" });
  const problem = h("p", { class: "error", role: "alert" }), button = h("button", { class: "button main" }, "Set up");
  $("main").replaceChildren(h("section", { class: "card login" }, h("form", {
    onsubmit: (event) => {
      event.preventDefault();
      attempt(button, async () => {
        const { token } = await api("POST", "/api/setup", { code: code.value, name: name.value });
        $("main").replaceChildren();
        await draw();
        showToken("You're set up", token, "Save it in your password manager. It's your way back in, here or on another browser. Add devices in Settings.");
      }, problem);
    },
  }, h("div", {}, h("h1", {}, "Set up Calorify"), h("p", { class: "soft" }, "The setup code is in the server's log.")), field("Setup code", code), field("Your name", name), problem, button)));
  code.focus();
}

/** Loads and shows the current page. While it loads, the old one stays put. */
let shownDay = null;  // the day Today and Meals are showing, when it isn't today
async function draw(moved = false) {
  WIDTH = innerWidth < 900 ? 350 : 520;
  const mine = ++drawing, [, page = "today", detail] = location.hash.split("/");
  try {
    if (!Object.keys(nutrients).length) nutrients = await api("GET", "/api/nutrients");
    const [content, talk, me] = await Promise.all([
      page === "trends" ? trendsPage() : page === "foods" ? foodsPage() : page === "settings" ? settingsPage() : page === "menus" ? menusPage()
        : page === "meals" ? mealsPage(detail) : todayPage(detail),
      api("GET", "/api/chat").catch((error) => { if (error instanceof SignedOut) throw error; return null; }),
      api("GET", "/api/me").catch((error) => { if (error instanceof SignedOut) throw error; return null; }),
    ]);
    if (mine !== drawing) return;
    // Opened details stay open when the page refreshes itself.
    const open = moved ? [] : [...$("main").querySelectorAll("details")].map((item) => item.open);
    hideTip();
    $("top").hidden = false;
    if (me) renderTopStatus(me);
    if (page === "today" || page === "meals") shownDay = detail || null;
    const current = page === "menus" ? "settings" : ["meals", "trends", "foods", "settings"].includes(page) ? page : "today";
    document.querySelectorAll("[data-page]").forEach((link) => {
      if (link.dataset.page === current) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
      // Switching between Today and Meals keeps the day, as in the app.
      if (["today", "meals"].includes(link.dataset.page)) link.href = `#/${link.dataset.page}${shownDay ? `/${shownDay}` : ""}`;
    });
    $("main").replaceChildren(...content);
    if (talk) updateChatWidget(talk);
    [...$("main").querySelectorAll("details")].forEach((item, index) => { item.open = Boolean(open[index]); });
    if (moved) scrollTo(0, 0);
  } catch (error) {
    if (mine !== drawing || error instanceof SignedOut) return;
    if ($("main").childElementCount) toast(error.message);
    else $("main").replaceChildren(h("section", { class: "card login" }, h("p", { class: "error" }, error.message), h("button", { class: "button", onclick: () => draw() }, "Try again")));
  }
}

// Food logged from Slack should appear without reloading, unless something is being typed or read.
const refresh = () => {
  if (document.visibilityState === "visible" && !$("top").hidden && !document.querySelector("dialog") && !$("main").contains(document.activeElement)) draw();
};
addEventListener("hashchange", () => draw(true));
document.addEventListener("visibilitychange", refresh);
setInterval(refresh, 60_000);
draw(true);
