// Calorify's web page. No build step and no libraries: it reads the JSON API and draws the day.

const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const MEALS = { breakfast: ["Breakfast", "sunflower"], lunch: ["Lunch", "mint"], dinner: ["Dinner", "lilac"], snack: ["Snacks", "coral"] };
const MACROS = [["protein", "Protein", "coral"], ["carbohydrate", "Carbs", "sunflower"], ["total_fat", "Fat", "sky"]];
const UNITS = { serving: "servings", g: "g", ml: "mL", oz: "oz", fl_oz: "fl oz" };
const LB = 2.20462262;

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
const weightUnit = () => (store.get("weight-unit") === "lb" ? "lb" : "kg");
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

function addFood(day) {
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
              h("span", {}, food.name, food.estimate ? h("span", { class: "tag" }, "estimate") : null,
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
      const meal = mealSelect(mealNow());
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
      const meal = mealSelect(mealNow());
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
        attempt(save, async () => { await (food ? api("PATCH", `/api/foods/${id}`, read()) : api("POST", "/api/foods", read())); close(); draw(); }, problem);
      },
    }, fields, problem, h("div", { class: "actions" }, remove || h("span"), save));
  });
}

function editTargets(targets) {
  openDialog("Daily targets", "Changes apply from today on. Leave one empty for no target.", (close) => {
    const inputs = [["calories", "Calories"], ...MACROS.map(([id, label]) => [id, `${label} (g)`])]
      .map(([id, label]) => [id, label, numberInput({ value: targets[id] ?? "" })]);
    const problem = h("p", { class: "error", role: "alert" });
    const save = h("button", { class: "button main" }, "Save");
    return h("form", {
      onsubmit: (event) => {
        event.preventDefault();
        const amounts = Object.fromEntries(inputs.map(([id, , input]) => [id, input.value === "" ? null : input.valueAsNumber]));
        attempt(save, async () => { await api("PUT", "/api/targets", amounts); close(); draw(); }, problem);
      },
    }, h("div", { class: "pair" }, inputs.map(([, label, input]) => field(label, input))), problem, h("div", { class: "actions" }, h("span"), save));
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
          store.set("weight-unit", unit.value);
          close();
          toast(`Logged ${weightText(saved.kg)}`, "Undo", () => attempt(null, async () => { await api("DELETE", `/api/weights/${saved.id}`); draw(); }));
          draw();
        }, problem);
      },
    }, h("div", { class: "pair" }, field("Weight", weight), field("Unit", unit)), problem, h("div", { class: "actions" }, h("span"), save));
  });
}

// MARK: The cookie. The same bites, in the same order, as the iPhone app.

const BITES = [[140, 1, .13], [120, 1, .13], [160, 1, .13], [100, 1, .13], [180, 1, .13], [80, 1, .13], [200, 1, .13], [60, 1, .13],
  [140, .62, .16], [110, .62, .16], [170, .6, .16], [80, .62, .16], [200, .6, .16], [130, .25, .2], [60, .35, .2], [0, 0, .32]];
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
  return s("svg", { class: "cookie", viewBox: "-14 -2 116 130", "aria-hidden": "true" },
    s("defs", {}, mask("cookie-ink", -.8), mask("cookie-dough", .8)),
    s("rect", { x: -10, y: -10, width: 120, height: 120, fill: "var(--outline)", mask: "url(#cookie-ink)" }),
    s("g", { mask: "url(#cookie-dough)" }, s("rect", { x: -10, y: -10, width: 120, height: 120, fill: "var(--sunflower)" }),
      CHIPS.map(([x, y], index) => s("rect", { x: x - 4.2, y: y - 3.5, width: 8.5, height: 7, rx: 2, fill: "#5c3824", transform: `rotate(${index * 37} ${x} ${y})` }))),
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
      : s("path", { d: stuffed ? "M-4 7 Q-2 4.6 0 7 T4 7" : "M-5.6 5 Q0 11 5.6 5", ...ink }));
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

const LEFT = 46, HEIGHT = 230, TOP = 24, BOTTOM = 200;
let WIDTH = 520;  // narrower on a phone, so chart text stays readable

/** The one number worth reading off a chart, above the plot where marks can't run into it. */
const chartNote = (text) => s("text", { x: WIDTH, y: 11, "text-anchor": "end", class: "strong" }, text);

function dayLabels(from, count, x) {
  const every = count <= 7 ? 1 : count <= 31 ? 7 : 21;
  return Array.from({ length: count }, (_, index) => index).filter((index) => (count - 1 - index) % every === 0).map((index) =>
    s("text", { x: x(index), y: BOTTOM + 21, "text-anchor": "middle", class: index === count - 1 ? "strong" : null },
      dayName(addDays(from, index), count <= 7 ? { weekday: "short" } : { month: "short", day: "numeric" })));
}

function caloriesChart(history, title, today) {
  const count = daysBetween(history.from, history.to) + 1;
  const target = history.days.at(-1)?.target;
  const card = h("section", { class: "card" }, h("h2", {}, title));
  if (!history.days.length) return card.append(h("p", { class: "soft" }, "Nothing logged in these days yet.")), card;
  const marks = ticks(0, Math.max(...history.days.map((day) => day.calories), target || 0, 500), 3);
  const slot = (WIDTH - LEFT) / count, bar = Math.min(28, slot * .7), y = (value) => BOTTOM - value / marks.at(-1) * (BOTTOM - TOP);
  const x = (index) => LEFT + slot * (index + .5);
  card.append(s("svg", { class: "chart", viewBox: `0 0 ${WIDTH} ${HEIGHT}`, role: "group", "aria-label": title },
    marks.map((mark) => [s("line", { class: "gridline", x1: LEFT, x2: WIDTH, y1: y(mark), y2: y(mark) }), s("text", { x: LEFT - 8, y: y(mark) + 4, "text-anchor": "end" }, whole(mark))]),
    history.days.map((day) => {
      const index = daysBetween(history.from, day.day), top = y(day.calories), left = x(index) - bar / 2, round = Math.min(4, bar / 2, BOTTOM - top);
      const label = `${dayName(day.day, { weekday: "short", month: "short", day: "numeric" })}${day.day === today ? ", so far" : ""}${day.target ? `, target ${whole(day.target + day.exercise)}` : ""}`;
      return s("g", { tabindex: 0, role: "img", "aria-label": `${whole(day.calories)} calories, ${label}`, ...tipEvents(`${whole(day.calories)} calories`, label) },
        s("rect", { class: "hit", x: x(index) - slot / 2, y: TOP, width: slot, height: BOTTOM - TOP }),
        s("path", { class: `column${day.target && day.calories > day.target + day.exercise ? " over" : ""}${bar < 9 ? " thin" : ""}`,
          d: `M${left} ${BOTTOM}V${top + round}q0 ${-round} ${round} ${-round}h${bar - round * 2}q${round} 0 ${round} ${round}V${BOTTOM}Z` }));
    }),
    target ? [s("line", { class: "target", x1: LEFT, x2: WIDTH, y1: y(target), y2: y(target) }),
      s("line", { class: "target", x1: WIDTH - 128, x2: WIDTH - 104, y1: 6, y2: 6 }), chartNote(`Target ${whole(target)}`)] : null,
    dayLabels(history.from, count, x)));
  card.append(table(["Day", "Calories", "Target"], history.days.toReversed().map((day) => [dayName(day.day), whole(day.calories), day.target ? whole(day.target + day.exercise) : "–"])));
  return card;
}

function weightChart(history, title) {
  const card = h("section", { class: "card" }, h("h2", {}, title)), points = history.weights.map((point) => ({ ...point, value: inUnit(point.kg) }));
  if (points.length < 2) {
    return card.append(h("p", { class: "soft" }, points.length ? `One weigh-in so far: ${weightText(points[0].kg)}.` : "No weigh-ins in these days yet.")), card;
  }
  const values = points.map((point) => point.value), marks = ticks(Math.min(...values) - .3, Math.max(...values) + .3, 3);
  const count = daysBetween(history.from, history.to) + 1, right = WIDTH - 10;
  const x = (index) => LEFT + 6 + (right - LEFT - 6) * index / Math.max(1, count - 1), y = (value) => BOTTOM - (value - marks[0]) / (marks.at(-1) - marks[0]) * (BOTTOM - TOP);
  const places = points.map((point) => ({ ...point, x: x(daysBetween(history.from, point.day)), y: y(point.value) }));
  const line = places.map((place, index) => `${index ? "L" : "M"}${place.x} ${place.y}`).join(""), last = places.at(-1);
  const near = (index, step) => (places[index + step] ? (places[index].x + places[index + step].x) / 2 : places[index].x + step * 12);
  card.append(s("svg", { class: "chart", viewBox: `0 0 ${WIDTH} ${HEIGHT}`, role: "group", "aria-label": title },
    marks.map((mark) => [s("line", { class: "gridline", x1: LEFT, x2: WIDTH, y1: y(mark), y2: y(mark) }), s("text", { x: LEFT - 8, y: y(mark) + 4, "text-anchor": "end" }, plain(mark))]),
    s("path", { class: "weight-area", d: `${line}L${last.x} ${BOTTOM}L${places[0].x} ${BOTTOM}Z` }), s("path", { class: "weight-line", d: line }),
    places.map((place, index) => {
      const label = dayName(place.day, { weekday: "short", month: "short", day: "numeric" });
      return s("g", { tabindex: 0, role: "img", "aria-label": `${weightText(place.kg)}, ${label}`, ...tipEvents(weightText(place.kg), label) },
        s("rect", { class: "hit", x: near(index, -1), y: TOP, width: near(index, 1) - near(index, -1), height: BOTTOM - TOP }),
        index === places.length - 1 || places.length <= 12 ? s("circle", { class: "dot", cx: place.x, cy: place.y, r: 5 }) : null);
    }),
    chartNote(`Latest ${weightText(last.kg)}`),
    dayLabels(history.from, count, x)));
  card.append(table(["Day", "Weight"], places.toReversed().map((place) => [dayName(place.day), weightText(place.kg)])));
  return card;
}

// MARK: Chat. The person's own agent answers, and logs what they ate.

const chat = { turns: [], card: null, photo: null, following: null, typing: null };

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
  return h("li", {},
    h("p", { class: "said" }, turn.photo ? h("span", { class: "tag" }, "Photo") : null, turn.text),
    h("div", { class: "answer" },
      turn.state === "waiting" ? h("p", { class: "soft" }, "Working on it…") : turn.error ? h("p", { class: "error" }, turn.error) : h("p", {}, turn.reply),
      turn.logged.map((entry) => h("div", { class: "logged" }, h("span", {}, entry.name, entry.estimate ? h("span", { class: "tag" }, "estimate") : null, h("small", {}, portion(entry))),
        h("span", { class: "number" }, whole(entry.calories)), undo(entry)))));
}

function showTurns() {
  const list = chat.card.querySelector("ol"), shown = chat.turns.slice(-3);
  list.replaceChildren(...shown.map(chatTurn));
  list.hidden = !shown.length;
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
      if (turn.state !== "waiting") break;
    }
  } finally { chat.following = null; }
  if (!document.querySelector("dialog")) await draw();
}

function chatCard({ turns }) {
  chat.turns = turns;
  if (!chat.card) {
    const words = h("textarea", { rows: 1, maxlength: 4000, "aria-label": "What did you eat?", placeholder: "Had a medium latte…", enterkeyhint: "send" });
    const file = h("input", { type: "file", accept: "image/*", class: "file", "aria-label": "Add a photo" });
    const attached = h("p", { class: "small", hidden: true }), problem = h("p", { class: "error", role: "alert" }), send = h("button", { class: "button main" }, "Send");
    const grow = () => { words.style.height = "auto"; words.style.height = `${Math.min(words.scrollHeight + 4, 160)}px`; };
    const attach = (photo) => {
      chat.photo = photo;
      file.value = "";
      attached.hidden = !photo;
      attached.replaceChildren(...(photo ? ["Photo added. ", h("button", { class: "link", type: "button", onclick: () => attach(null) }, "Remove")] : []));
    };
    file.addEventListener("change", () => { if (file.files[0]) attempt(null, async () => { problem.textContent = ""; attach(await shrink(file.files[0])); }, problem); });
    words.addEventListener("input", grow);
    words.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); if (!send.disabled) form.requestSubmit(); } });
    let attemptId = null; // kept after a failed send, so trying again can't log it twice
    const form = h("form", { onsubmit: (event) => {
      event.preventDefault();
      problem.textContent = "";
      const body = { text: words.value.trim(), photo: chat.photo || undefined };
      if (!body.text && !body.photo) return words.focus();
      const same = attemptId && attemptId.text === body.text && attemptId.photo === body.photo;
      if (!same) attemptId = { ...body, id: Array.from(crypto.getRandomValues(new Uint8Array(12)), (byte) => byte.toString(16).padStart(2, "0")).join("") };
      attempt(send, async () => {
        const turn = await api("POST", "/api/chat", attemptId);
        attemptId = null;
        words.value = "";
        grow();
        attach(null);
        chat.turns = [...chat.turns.filter(({ id }) => id !== turn.id), turn];
        showTurns();
        follow(turn.id);
      }, problem);
    } }, h("div", { class: "compose" }, words, h("label", { class: "button" }, "Photo", file), send), attached, problem);
    chat.card = h("section", { class: "card chat" }, h("h2", {}, "What did you eat?"), h("ol", { "aria-live": "polite" }), form);
  }
  showTurns();
  // Moving the card onto the redrawn page takes the cursor out of it; draw() puts it back.
  chat.typing = chat.card.contains(document.activeElement) ? document.activeElement : null;
  const waiting = turns.find(({ state }) => state === "waiting");
  if (waiting) follow(waiting.id);
  return chat.card;
}

// MARK: Pages

function hero(day) {
  const { exercise } = day, target = day.targets.calories, budget = target + exercise, eaten = day.eaten.calories, left = Math.round(budget - eaten);
  return h("section", { class: "card hero" },
    h("div", {}, h("strong", {}, whole(target ? Math.abs(left) : eaten)),
      h("p", { class: "what" }, target ? (left < 0 ? "calories over" : "calories left") : "calories eaten"),
      target ? h("p", { class: "soft" }, `${whole(eaten)} eaten of ${whole(target)}${exercise >= .5 ? ` + ${whole(exercise)} exercise` : ""}`) : h("button", { class: "link", onclick: () => editTargets(day.targets) }, "Set a daily target")),
    cookie(target ? eaten / budget : 0));
}

function macros(day) {
  const { eaten, targets } = day, extra = Object.entries(nutrients).filter(([id]) => id in eaten.nutrients && !MACROS.some(([macro]) => macro === id));
  const incomplete = MACROS.filter(([id]) => day.entryCount && eaten.partial.includes(id)).map(([, label]) => label.toLowerCase());
  return h("section", { class: "card" },
    h("button", { class: "meters", "aria-label": "Edit daily targets", onclick: () => editTargets(targets) }, MACROS.map(([id, label, colour]) => {
      const amount = eaten.nutrients[id] || 0, target = targets[id], part = target ? Math.min(100, amount / target * 100) : 0;
      return h("span", {}, h("span", { class: "meter-text" }, h("span", {}, label), h("span", { class: "number" }, target ? `${whole(amount)} of ${whole(target)} g` : `${whole(amount)} g`)),
        target ? h("span", { class: `track${part ? "" : " empty"}` }, h("i", { "--part": `${part}%`, "--fill": `var(--${colour})` })) : null);
    })),
    incomplete.length ? h("p", { class: "soft small" }, `Some foods don't list ${listOf(incomplete)}, so the real total is higher.`) : null,
    extra.length ? h("details", { class: "more" }, h("summary", {}, "More nutrients"), nutrientList(eaten.nutrients, extra)) : null);
}

const mealCard = ({ meal, calories, entries }) => {
  const [label, colour] = MEALS[meal];
  return h("section", { class: "card meal" }, h("header", { "--fill": `var(--${colour})`, "--on": `var(--${colour}-ink)` }, h("span", {}, label), h("span", { class: "number" }, whole(calories))),
    h("ul", { class: "rows" }, entries.map((entry) => h("li", {}, h("button", { class: "row", onclick: () => editEntry(entry) },
      h("span", {}, entry.name, entry.estimate ? h("span", { class: "tag" }, "estimate") : null, h("small", {}, [entry.brand, portion(entry)].filter((part) => part && part !== "1 serving").join(" · "))),
      h("span", { class: "number" }, whole(entry.calories)))))));
};

function weightCard(day) {
  const { weight } = day, change = weight?.weekChange;
  const trend = change === null || change === undefined ? "" : Math.abs(inUnit(change)) < .05 ? "same as last week" : `${change < 0 ? "down" : "up"} ${Math.abs(inUnit(change)).toFixed(1)} ${weightUnit()} this week`;
  return h("button", { class: "card weight", onclick: () => addWeight(day.day) }, h("span", {}, "Weight"),
    weight ? [h("b", {}, weightText(weight.kg)), h("span", {}, trend || dayName(weight.day, { month: "short", day: "numeric" }))] : h("span", {}, "Tap to log it"));
}

async function todayPage(wanted) {
  const day = await api("GET", `/api/day${wanted ? `?day=${encodeURIComponent(wanted)}` : ""}`);
  const [week, month] = await Promise.all([api("GET", `/api/history?from=${addDays(day.day, -6)}&to=${day.day}`), api("GET", `/api/history?from=${addDays(day.day, -29)}&to=${day.day}`)]);
  const isToday = day.day === day.today;
  const talk = isToday ? await api("GET", "/api/chat") : {};
  const go = (to) => { location.hash = to === day.today ? "#/today" : `#/today/${to}`; };
  return [
    h("div", { class: "bar" }, h("button", { class: "round", "aria-label": "Previous day", onclick: () => go(addDays(day.day, -1)) }, "‹"),
      h("h1", {}, dayName(day.day), isToday ? null : h("a", { class: "back small", href: "#/today" }, "Go to today")),
      h("button", { class: "round", "aria-label": "Next day", disabled: day.day >= day.today, onclick: () => go(addDays(day.day, 1)) }, "›")),
    h("div", { class: "columns" },
      h("div", { class: "stack" }, hero(day), talk.connected ? chatCard(talk) : null, macros(day), day.meals.map(mealCard),
        day.entryCount ? null : h("section", { class: "card empty-day" }, h("p", { class: "soft" }, isToday ? "Nothing logged yet today." : "Nothing was logged this day.")),
        h("button", { class: "button main", onclick: () => addFood(day.day) }, "Add food"), weightCard(day)),
      h("div", { class: "stack wide-only" }, caloriesChart(week, "Calories, last 7 days", day.today), weightChart(month, "Weight, last 30 days"))),
  ];
}

async function trendsPage() {
  const range = [7, 30, 90].includes(Number(store.get("range"))) ? Number(store.get("range")) : 30;
  const { today } = await api("GET", "/api/day");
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
      h("div", { class: "columns" }, caloriesChart(history, "Calories", today), weightChart(history, "Weight"))),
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
      h("span", {}, food.name, food.estimate ? h("span", { class: "tag" }, "estimate") : null, h("small", {}, [food.brand, food.serving.description].filter(Boolean).join(" · "))),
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
    const key = h("input", { type: "password", autocomplete: "off", placeholder: agent?.hasKey ? "Leave empty to keep it" : "" });
    const model = h("input", { autocomplete: "off", placeholder: "Found automatically when there's one", value: agent?.model || "" });
    const problem = h("p", { class: "error", role: "alert" }), save = h("button", { class: "button main" }, agent ? "Save" : "Connect");
    const remove = agent && h("button", { class: "button warn", type: "button" }, "Disconnect");
    remove?.addEventListener("click", () => attempt(remove, async () => { await api("DELETE", `/api/people/${person.id}/agent`); close(); draw(); }, problem));
    return h("form", { onsubmit: (event) => {
      event.preventDefault();
      problem.textContent = "";
      attempt(save, async () => {
        await api("PUT", `/api/people/${person.id}/agent`, { url: url.value, key: key.value, model: model.value });
        close();
        toast("Agent connected");
        draw();
      }, problem);
    } }, field("Address", url), field("Key", key), field("Model", model),
      h("p", { class: "soft small" }, `It logs food with its own token, so give it one made for ${person.name} above. Only let it use tools you'd trust everyone with this page to use.`),
      problem, h("div", { class: "actions" }, remove || h("span"), save));
  });
}

async function settingsPage() {
  const me = await api("GET", "/api/me");
  const { people } = me.manage ? await api("GET", "/api/people") : { people: [] };
  return [
    h("div", { class: "bar" }, h("h1", {}, "Settings"), h("button", { class: "button", onclick: () => attempt(null, async () => { await api("POST", "/api/logout"); showLogin(); }) }, "Sign out")),
    h("div", { class: "stack" },
      h("a", { class: "card row-card", href: "#/menus" }, h("span", {}, h("b", {}, "Restaurant menus"), h("small", {}, "Update what restaurants serve")), "›"),
      me.manage ? null : h("section", { class: "card" }, h("p", {}, `Signed in as ${me.name}.`), h("p", { class: "soft" }, "This sign-in can't manage people and devices.")),
      people.map((person) => h("section", { class: "card meal" },
        h("header", { "--fill": "var(--lilac)", "--on": "var(--lilac-ink)" }, person.name, h("button", { class: "link", onclick: () => askName("Change name", null, "Name", person.name, "Save", async (name) => { await api("PATCH", `/api/people/${person.id}`, { name }); }) }, "Rename")),
        h("ul", { class: "rows" }, person.tokens.length ? person.tokens.map((token) => h("li", { class: "row plain" },
          h("span", {}, token.label, " ", token.id === me.tokenId ? h("span", { class: "tag" }, "you're using this") : null, token.manage ? h("span", { class: "tag" }, "can manage") : null, h("small", {}, token.lastUsedAt ? `Used ${ago(token.lastUsedAt)}` : "Not used yet")),
          h("button", { class: "link", onclick: () => {
            if (!confirm(`Turn off ${token.label}? It loses access right away.${token.id === me.tokenId ? " You'll be signed out here." : ""}`)) return;
            attempt(null, async () => { await api("DELETE", `/api/tokens/${token.id}`); draw(); });
          } }, "Turn off"))) : h("li", {}, h("p", { class: "soft empty-day" }, "No devices yet."))),
        person.agent ? h("p", { class: "agent" }, `Chat agent: ${person.agent.model} at ${new URL(person.agent.url).host}`) : null,
        h("div", { class: "foot" }, h("button", { class: "button", onclick: () => addDevice(person) }, "Add a device"),
          h("button", { class: "button", onclick: () => connectAgent(person) }, person.agent ? "Change agent" : "Connect an agent")))),
      me.manage ? h("div", {}, h("button", { class: "button main", onclick: () => askName("Add a person", "They get their own log, weight and targets. Saved foods and menus are shared.", "Name", "", "Add", async (name) => { await api("POST", "/api/people", { name }); }) }, "Add a person")) : null),
  ];
}

async function showLogin() {
  const mine = ++drawing;
  document.querySelectorAll("dialog").forEach((dialog) => dialog.close());
  $("top").hidden = true;
  Object.assign(chat, { turns: [], card: null, photo: null });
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
async function draw(moved = false) {
  WIDTH = innerWidth < 900 ? 350 : 520;
  const mine = ++drawing, [, page = "today", detail] = location.hash.split("/");
  try {
    if (!Object.keys(nutrients).length) nutrients = await api("GET", "/api/nutrients");
    const content = await (page === "trends" ? trendsPage() : page === "foods" ? foodsPage() : page === "settings" ? settingsPage() : page === "menus" ? menusPage() : todayPage(detail));
    if (mine !== drawing) return;
    // Opened details stay open when the page refreshes itself.
    const open = moved ? [] : [...$("main").querySelectorAll("details")].map((item) => item.open);
    hideTip();
    $("top").hidden = false;
    document.querySelectorAll("[data-page]").forEach((link) => link.dataset.page === (page === "menus" ? "settings" : ["trends", "foods", "settings"].includes(page) ? page : "today") ? link.setAttribute("aria-current", "page") : link.removeAttribute("aria-current"));
    $("main").replaceChildren(...content);
    if (chat.typing?.isConnected) chat.typing.focus({ preventScroll: true });
    chat.typing = null;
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
