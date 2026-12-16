// The page for quarterly-ui. Plain JavaScript: no framework, no build step.
// Bank descriptions and the model's reasons are untrusted text (one benchmark line even
// tries to give the agent orders), so everything is added as text, never as HTML.

const main = document.getElementById("main");
const STEPS = ["Choose", "Check", "Approve", "Result"];
const WAITING = ["sorting", "preparing", "approve", "sending"];
let setup; // businesses and quarters
let run; // the run on screen
let timer;

// --- small helpers ---

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, "");
    else if (value !== false && value != null) el.setAttribute(key, value);
  }
  el.append(...children.flat().filter((child) => child != null && child !== false));
  return el;
}

const pounds = (text) => {
  const [whole, pence] = text.replace("-", "").split(".");
  const sign = text.startsWith("-") ? "−" : "";
  return `${sign}£${whole.replace(/\B(?=(\d{3})+$)/g, ",")}.${pence}`;
};
const day = (iso, options = { day: "numeric", month: "short", year: "numeric" }) =>
  new Date(`${iso}T12:00:00`).toLocaleDateString("en-GB", options);
const count = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
const reviewLines = () => run.lines.filter((line) => line.group === "review");

async function api(path, body) {
  const options = body && {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  let response;
  try {
    response = await fetch(`/api/${path}`, options);
  } catch {
    throw new Error("Quarterly has stopped. Start it again with: uv run quarterly-ui");
  }
  const data = await response.json().catch(() => ({ error: "Something went wrong in Quarterly." }));
  if (!response.ok) throw new Error(data.error);
  return data;
}

function show(step, ...content) {
  document.getElementById("steps").replaceChildren(
    ...STEPS.map((name, i) =>
      h("li", { class: i < step && "done", "aria-current": i === step && "step" }, `${i + 1}. ${name}`),
    ),
  );
  main.replaceChildren(h("div", { class: "stack" }, ...content));
  document.title = `${STEPS[step]} | Quarterly`;
  window.scrollTo(0, 0);
  main.focus({ preventScroll: true });
}

const title = (heading, lead) => h("div", {}, h("h1", {}, heading), h("p", { class: "lead" }, lead));
const problem = (text) => h("div", { class: "note bad", role: "alert" }, h("p", {}, text));
const button = (kind, text, onclick) => h("button", { class: `btn ${kind}`, type: "button", onclick }, text);

function choice(name, value, heading, detail, { checked = false, disabled = false } = {}) {
  return h("label", { class: "choice" },
    h("input", { type: "radio", name, value, checked, disabled }),
    h("span", {}, h("strong", {}, heading), h("small", {}, detail)));
}

function working(step, heading, detail) {
  show(step, h("div", { class: "card working", role: "status" },
    h("span", { class: "spin", "aria-hidden": "true" }), title(heading, detail)));
}

// --- step 1: choose ---

function chooseView(message) {
  run = null;
  history.replaceState(null, "", "/"); // forget the old run
  const sources = h("div", { class: "choices two" });
  const error = h("div", {}, message && problem(message));
  const start = h("button", { class: "btn main" });

  const form = h("form", { class: "stack", onsubmit: begin, onchange: refresh },
    h("fieldset", {}, h("legend", {}, "Which business?"),
      h("div", { class: "choices two" },
        setup.businesses.map((b) => choice("persona", b.id, b.trade, b.profile.replace(`${b.trade}. `, ""))))),
    h("fieldset", {}, h("legend", {}, "Up to the end of which quarter?"),
      h("div", { class: "choices four" },
        setup.quarters.map((q) => choice("quarter", q.number, `Quarter ${q.number}`,
          `To ${day(q.to)}${q.ended ? "" : " (not ended yet)"}`, { checked: q.number === 1 })))),
    h("fieldset", {}, h("legend", {}, "How should the bank lines be sorted?"), sources),
    error,
    h("div", { class: "actions" }, start));

  function refresh(event) {
    const persona = new FormData(form).get("persona");
    if (!event || event.target.name === "persona") {
      const business = setup.businesses.find((b) => b.id === persona);
      const saved = !business || business.saved;
      sources.replaceChildren(
        choice("source", "saved", "Open a saved example",
          saved ? "Free and instant. To look at only; it can't be submitted." : "There isn't one for this business on this computer.",
          { checked: saved, disabled: !saved }),
        choice("source", "claude", "Sort them now with Claude",
          "Makes a paid model call, about $0.20 for a full year. Can be submitted to the sandbox.",
          { checked: !saved }));
    }
    start.disabled = !persona;
    start.textContent = new FormData(form).get("source") === "claude" ? "Sort the bank lines" : "Open the example";
  }

  async function begin(event) {
    event.preventDefault();
    const data = new FormData(form);
    start.disabled = true;
    try {
      open(await api("runs", {
        persona: data.get("persona"), quarter: Number(data.get("quarter")), source: data.get("source"),
      }));
    } catch (e) {
      error.replaceChildren(problem(e.message));
      start.disabled = false;
    }
  }

  refresh();
  show(0,
    title("Prepare a quarterly update", "Pick a practice business. Quarterly sorts its bank lines, adds up the year so far and shows you anything it is unsure about. Nothing is sent unless you approve it."),
    form);
}

// --- step 2: check ---

function checkView() {
  const s = run.summary;
  const review = reviewLines();
  const tabs = [
    [`Needs your look (${review.length})`, () => reviewPanel(review)],
    ["Totals", () => totalsPanel(s)],
    [`All lines (${run.lines.length})`, linesPanel],
  ];
  const panel = h("div", { role: "tabpanel", id: "panel", tabindex: "0" });
  const buttons = tabs.map(([name], i) =>
    h("button", { role: "tab", id: `tab-${i}`, "aria-controls": "panel", onclick: () => pick(i), onkeydown: (e) => {
      const move = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!move) return;
      const next = (i + move + tabs.length) % tabs.length;
      pick(next);
      buttons[next].focus();
    } }, name));
  function pick(index) {
    buttons.forEach((b, i) => {
      b.setAttribute("aria-selected", i === index);
      b.tabIndex = i === index ? 0 : -1; // arrow keys move between tabs
    });
    panel.setAttribute("aria-labelledby", `tab-${index}`);
    panel.replaceChildren(tabs[index][1]());
  }
  pick(review.length ? 0 : 1);

  show(1,
    h("div", { class: "head" },
      title(run.trade, `Year so far, ${day(s.from)} to ${day(s.to)}. ${run.saved ? "Saved example, to look at only." : "Sorted by Claude in this run."}`),
      h("div", { class: "actions" },
        button("plain", "Start again", () => chooseView()),
        !run.saved && button("main", "Continue to approval", approveView))),
    figures(s, review.length),
    h("div", { class: "box" }, h("div", { class: "tabs", role: "tablist", "aria-label": "Results" }, buttons), panel));
}

function figures(s, reviewCount) {
  const item = (name, value, style) => h("div", { class: style }, h("dt", {}, name), h("dd", {}, value));
  return h("dl", { class: "figures" },
    item("Income", pounds(s.totalIncome)),
    item("Expenses", pounds(s.totalExpenses)),
    item("Of which not allowable", pounds(s.totalNotAllowable)),
    item("Left out for you to check", count(reviewCount, "line"), reviewCount > 0 && "attention"));
}

const heads = (...names) => h("thead", {}, h("tr", {},
  names.filter(Boolean).map(([name, style]) => h("th", { scope: "col", class: style }, name))));

function linesTable(lines, withCategory) {
  return h("div", { class: "scroll" }, h("table", { class: "lines" },
    heads(["Date"], ["Bank line and reason"], withCategory && ["Sorted as"], ["Amount", "num"]),
    h("tbody", {}, lines.map((line) => h("tr", {},
      h("td", { class: "date" }, day(line.date, { day: "numeric", month: "short" })),
      h("td", { class: "what" }, h("div", { class: "desc" }, line.description), h("div", { class: "reason" }, line.reason)),
      withCategory && h("td", { class: "cat" }, sortedAs(line)),
      h("td", { class: "num" }, pounds(line.amount)))))));
}

function sortedAs(line) {
  if (line.group === "review") return h("span", { class: "tag review" }, "Needs your look");
  if (line.group === "excluded") return h("span", { class: "tag" }, "Not counted");
  return [line.category, line.notAllowable && h("div", {}, h("span", { class: "tag no" }, "Not allowable"))];
}

function reviewPanel(lines) {
  if (!lines.length) return h("p", { class: "pad" }, "Nothing to check. Every line was sorted.");
  return h("div", {},
    h("p", { class: "pad muted" }, "The bank line alone doesn't show enough to decide, so these are not in the totals. You can't settle them here yet."),
    linesTable(lines, false));
}

function totalsPanel(s) {
  return h("div", {},
    h("h2", { class: "pad" }, "Income"),
    h("div", { class: "scroll" }, h("table", {},
      heads(["Category"], ["Total", "num"]),
      h("tbody", {}, s.income.map((row) => h("tr", {}, h("td", {}, row.name), h("td", { class: "num" }, pounds(row.amount))))),
      h("tfoot", {}, h("tr", {}, h("td", {}, "All income"), h("td", { class: "num" }, pounds(s.totalIncome)))))),
    h("h2", { class: "pad" }, "Expenses"),
    h("div", { class: "scroll" }, h("table", {},
      heads(["Category"], ["Not allowable", "num"], ["Total", "num"]),
      h("tbody", {}, s.expenses.map((row) => h("tr", {}, h("td", {}, row.name),
        h("td", { class: "num" }, row.notAllowable === "0.00" ? "–" : pounds(row.notAllowable)),
        h("td", { class: "num" }, pounds(row.amount))))),
      h("tfoot", {}, h("tr", {}, h("td", {}, "All expenses"),
        h("td", { class: "num" }, pounds(s.totalNotAllowable)), h("td", { class: "num" }, pounds(s.totalExpenses)))))),
    h("p", { class: "pad muted small" }, "Plain sums of the bank lines, not a tax calculation. Expense totals include the part that is not allowable."));
}

function linesPanel() {
  const search = h("input", { type: "search", placeholder: "Search descriptions", "aria-label": "Search bank lines", oninput: update });
  const group = h("select", { "aria-label": "Which lines to show", onchange: update },
    [["", "All lines"], ["income", "Income"], ["expense", "Expenses"], ["excluded", "Not counted"], ["review", "Needs your look"]]
      .map(([value, name]) => h("option", { value }, name)));
  const status = h("p", { class: "small muted pad", role: "status" });
  const list = h("div");
  function update() {
    const words = search.value.trim().toLowerCase();
    const found = run.lines.filter((line) =>
      (!group.value || line.group === group.value) && line.description.toLowerCase().includes(words));
    status.textContent = found.length ? `Showing ${count(found.length, "line")}` : "No bank lines match.";
    list.replaceChildren(found.length ? linesTable(found, true) : "");
  }
  update();
  return h("div", {}, h("div", { class: "pad filter" }, search, group), status, list);
}

// --- step 3: approve ---

async function approveView() {
  working(2, "Finding your sandbox businesses", "Reading from HMRC's test environment. Nothing is being sent.");
  const stuck = (heading, detail, text, command) => show(2, title(heading, detail), text && problem(text),
    h("p", {}, "Run this in a terminal, then try again: ", h("code", {}, command)),
    h("div", { class: "actions" }, button("main", "Try again", approveView), button("plain", "Back", checkView)));
  let businesses;
  try {
    ({ businesses } = await api("sandbox"));
  } catch (e) {
    return stuck("The HMRC sandbox didn't answer", "You may need to sign in again.", e.message, "uv run quarterly-auth login");
  }
  if (!businesses.length) {
    return stuck("No sandbox business to submit to", "HMRC deletes test businesses after about 7 days, so you need a new one.", "", "uv run quarterly-auth create-business");
  }

  const held = h("div", { role: "status" });
  const error = h("div");
  const next = h("button", { class: "btn main", disabled: true }, "Prepare the update");
  const practice = h("input", { type: "checkbox", onchange: ready });
  let picked;
  let checked = false; // true once we know what HMRC holds for the picked business

  function ready() {
    next.disabled = !checked || (!run.ended && !practice.checked);
  }
  async function pickBusiness(event) {
    const id = event.target.value;
    picked = id;
    checked = false;
    ready();
    held.replaceChildren(h("p", { class: "muted" }, "Checking what HMRC already holds…"));
    try {
      const { held: now } = await api(`sandbox/${encodeURIComponent(id)}`);
      if (picked !== id) return; // another business was picked meanwhile
      held.replaceChildren(now ? comparison(now) : h("div", { class: "note" }, h("p", {}, "HMRC holds no update for this business yet.")));
      checked = true;
      ready();
    } catch (e) {
      if (picked === id) held.replaceChildren(problem(e.message));
    }
  }
  async function prepare(event) {
    event.preventDefault();
    next.disabled = true;
    try {
      open(await api(`runs/${run.id}/submit`, { businessId: picked, practice: !run.ended && practice.checked }));
    } catch (e) {
      error.replaceChildren(problem(e.message));
      ready();
    }
  }

  show(2,
    title("Where should this go?", `You are preparing: ${run.trade}, to ${day(run.summary.to)}. Pick the sandbox business that matches. You approve the final figures on the next screen.`),
    h("form", { class: "stack", onsubmit: prepare },
      h("fieldset", { onchange: pickBusiness }, h("legend", {}, "Sandbox business"),
        h("div", { class: "choices two" }, businesses.map((b) => choice("business", b.id, b.name, b.id)))),
      held,
      !run.ended && h("label", { class: "choice" }, practice, h("span", {},
        h("strong", {}, "This is a practice run"),
        h("small", {}, `The quarter ends on ${day(run.summary.to)}, so a real update could not be sent yet.`))),
      error,
      h("div", { class: "actions" }, next, button("plain", "Back", checkView))));
}

function comparison(now) {
  const s = run.summary;
  const row = (name, before, after) => h("tr", {}, h("td", {}, name), h("td", { class: "num" }, before), h("td", { class: "num" }, after));
  return h("div", { class: "stack" },
    h("div", { class: "note warn" }, h("p", {}, h("strong", {}, "This will replace what HMRC holds. "),
      s.to < now.to
        ? `HMRC has figures to ${day(now.to)}, later than this update. Sending it would leave only the figures to ${day(s.to)}.`
        : "Each update covers the whole year so far, so the new figures take the place of the old ones.")),
    h("div", { class: "box scroll" }, h("table", {},
      heads(["Figure"], ["HMRC holds now", "num"], ["This update", "num"]),
      h("tbody", {},
        row("Up to", day(now.to), day(s.to)),
        row("Income", pounds(now.totalIncome), pounds(s.totalIncome)),
        now.taxTakenOff !== "0.00" && row("Tax already taken off", pounds(now.taxTakenOff), pounds(s.taxTakenOff)),
        row("Expenses", pounds(now.totalExpenses), pounds(s.totalExpenses)),
        row("Of which not allowable", pounds(now.totalNotAllowable), pounds(s.totalNotAllowable))))));
}

function codeView() {
  const review = reviewLines();
  const error = h("div");
  const send = h("button", { class: "btn main", disabled: true }, "Approve and send");
  const input = h("input", { class: "code", id: "code", maxlength: 4, autocomplete: "off", spellcheck: "false",
    "aria-describedby": "code-help", oninput: () => { send.disabled = input.value.trim().length !== 4; } });
  const until = new Date(run.approveBy * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });

  // Sends exactly what was typed. The agent's approval gate decides whether it is a yes.
  async function reply(typed) {
    send.disabled = true;
    try {
      open(await api(`runs/${run.id}/answer`, { typed }));
    } catch (e) {
      error.replaceChildren(problem(e.message));
      send.disabled = false;
    }
  }

  show(2,
    title("Approve these figures", `${run.trade}, ${day(run.summary.from)} to ${day(run.summary.to)}, for sandbox business ${run.businessId}. Nothing has been sent yet.`),
    figures(run.summary, review.length),
    h("div", { class: "box" }, totalsPanel(run.summary)),
    review.length > 0 && h("div", { class: "box" }, h("h2", { class: "pad" }, "Left out of these figures"), linesTable(review, false)),
    h("form", { class: "card stack", onsubmit: (e) => { e.preventDefault(); reply(input.value); } },
      h("div", {}, h("label", { class: "field", for: "code" }, "To approve, type the last 4 characters of the business ID"), input,
        h("p", { id: "code-help", class: "small muted" }, `The ID is ${run.businessId}. Anything else cancels the submission. Answer by ${until}.`)),
      error,
      h("div", { class: "actions" }, send, button("plain", "Cancel, send nothing", () => reply("")))));
}

// --- step 4: result ---

function resultView() {
  const { kind, message, agent_note: note } = run.outcome;
  const [heading, detail] = {
    verified: ["Submitted and checked", `HMRC's sandbox accepted the update for ${run.businessId}, and its copy matches every figure you approved.`],
    not_submitted: ["Not submitted", "The update was not approved, so nothing was sent."],
    check: ["Not confirmed", "The update may have reached HMRC, but its copy was not confirmed to match. Check what HMRC holds before trying again."],
  }[kind];
  show(3,
    h("div", { class: `card result ${kind === "verified" ? "good" : ""}` }, title(heading, detail)),
    kind === "verified" && figures(run.summary, reviewLines().length),
    h("details", {}, h("summary", {}, "Details from the run"),
      h("p", { class: "muted" }, message), note && h("p", { class: "muted" }, `Agent: ${note}`)),
    h("div", { class: "actions" }, button("main", "Prepare another update", () => chooseView())));
}

// --- moving between steps ---

const VIEWS = {
  sorting: () => working(1, "Sorting the bank lines", "Claude is reading every line against the labelling rules. One quarter takes under a minute; a full year takes longer. Nothing is being sent to HMRC."),
  review: checkView,
  preparing: () => working(2, "Preparing the update", "Checking the figures. You will be asked to approve them before anything is sent."),
  approve: codeView,
  sending: () => working(2, "Waiting for the result", "Quarterly only says it was submitted once HMRC's copy matches."),
  done: resultView,
  failed: () => chooseView(`The bank lines could not be sorted. ${run.error}`),
};

function open(next) {
  const changed = run?.id !== next.id || run.stage !== next.stage;
  run = next;
  if (changed) {
    history.replaceState(null, "", `#${run.id}`); // so a page reload comes back here
    VIEWS[run.stage]();
  }
  clearTimeout(timer);
  if (run && WAITING.includes(run.stage)) timer = setTimeout(poll, 1000, run.id);
}

async function poll(id) {
  try {
    const next = await api(`runs/${id}`);
    if (run?.id === id) open(next);
  } catch (e) {
    show(1, problem(e.message), h("div", { class: "actions" }, button("main", "Try again", () => location.reload())));
  }
}

try {
  setup = await api("setup");
  const id = location.hash.slice(1);
  const earlier = id && (await api(`runs/${encodeURIComponent(id)}`).catch(() => null));
  if (earlier) open(earlier);
  else chooseView();
} catch (e) {
  show(0, problem(e.message));
}
