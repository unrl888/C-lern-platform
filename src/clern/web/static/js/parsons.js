// Parsons problems: build the program from lines, with buttons (and so the keyboard) or by
// dragging. One hidden `order` field per chosen line, in order, goes with the form; the
// chosen lines are kept in localStorage per task and task version.

const MAX_INDENT = 5;

function load(key) {
  try {
    const value = JSON.parse(window.localStorage.getItem(key) || "null");
    return Array.isArray(value) ? value.map(String) : null;
  } catch {
    return null;
  }
}

function store(key, ids) {
  try {
    if (ids.length) window.localStorage.setItem(key, JSON.stringify(ids));
    else window.localStorage.removeItem(key);
  } catch {
    // Storage full or disabled: the order still posts; it is just not kept.
  }
}

// Indentation from braces: the lines come without it, so it is worked out here for
// display only (the server assembles the program from the reference lines).
function indentLines(items) {
  let depth = 0;
  for (const item of items) {
    const text = item.dataset.text.trim();
    const leading = text.match(/^}+/);
    const closesFirst = leading ? leading[0].length : 0;
    depth = Math.max(0, depth - closesFirst);
    item.dataset.indent = String(Math.min(depth, MAX_INDENT));
    const opens = (text.match(/{/g) || []).length;
    const closes = (text.match(/}/g) || []).length - closesFirst;
    depth = Math.max(0, depth + opens - closes);
  }
}

export function mount(form) {
  const pool = form.querySelector("[data-parsons-pool]");
  const answer = form.querySelector("[data-parsons-answer]");
  const inputs = form.querySelector("[data-parsons-inputs]");
  const live = form.querySelector("[data-parsons-live]");
  const reset = form.querySelector("[data-reset-parsons]");
  const key = form.dataset.storageKey;
  const byId = new Map();
  for (const item of form.querySelectorAll("[data-parsons-item]")) byId.set(item.dataset.id, item);

  function chosen() {
    return [...answer.children];
  }

  function say(text) {
    if (live) live.textContent = text;
  }

  function lineName(item) {
    return "«" + item.dataset.text.trim() + "»";
  }

  function sync() {
    const items = chosen();
    inputs.replaceChildren(
      ...items.map((item) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = "order";
        input.value = item.dataset.id;
        return input;
      }),
    );
    indentLines(items);
    for (const item of pool.children) delete item.dataset.indent;
    store(key, items.map((item) => item.dataset.id));
    if (reset) reset.hidden = items.length === 0;
  }

  function returnToPool(item) {
    const position = Number(item.dataset.pos);
    const after = [...pool.children].find((other) => Number(other.dataset.pos) > position);
    pool.insertBefore(item, after || null);
  }

  function focusButton(item, action) {
    const button = item && item.querySelector('[data-action="' + action + '"]');
    if (button) button.focus();
  }

  function act(item, action) {
    const items = chosen();
    const index = items.indexOf(item);
    if (action === "add" && item.parentElement === pool) {
      const next = item.nextElementSibling || item.previousElementSibling;
      answer.append(item);
      sync();
      say("Добавлена строка " + lineName(item) + ", она " + answer.children.length + "-я.");
      if (next) focusButton(next, "add");
      else focusButton(item, "remove");
    } else if (action === "remove" && index >= 0) {
      const next = items[index + 1] || items[index - 1];
      returnToPool(item);
      sync();
      say("Строка " + lineName(item) + " убрана из программы.");
      if (next) focusButton(next, "remove");
      else focusButton(item, "add");
    } else if (action === "up" && index > 0) {
      answer.insertBefore(item, items[index - 1]);
      sync();
      say("Строка " + lineName(item) + " теперь " + index + "-я.");
      focusButton(item, index - 1 > 0 ? "up" : "down");
    } else if (action === "down" && index >= 0 && index < items.length - 1) {
      answer.insertBefore(item, items[index + 1].nextElementSibling);
      sync();
      say("Строка " + lineName(item) + " теперь " + (index + 2) + "-я.");
      focusButton(item, index + 2 < items.length ? "down" : "up");
    }
  }

  form.addEventListener("click", (event) => {
    const button = event.target instanceof Element ? event.target.closest("[data-action]") : null;
    if (!button || !form.contains(button)) return;
    const item = button.closest("[data-parsons-item]");
    if (item) act(item, button.dataset.action);
  });

  // Alt+Up / Alt+Down on a chosen line's buttons move it as well.
  answer.addEventListener("keydown", (event) => {
    if (!event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
    const item = event.target instanceof Element ? event.target.closest("[data-parsons-item]") : null;
    if (!item) return;
    event.preventDefault();
    act(item, event.key === "ArrowUp" ? "up" : "down");
  });

  // Drag and drop, for the mouse.
  let dragged = null;
  form.addEventListener("dragstart", (event) => {
    const item = event.target instanceof Element ? event.target.closest("[data-parsons-item]") : null;
    if (!item) return;
    dragged = item;
    item.classList.add("is-dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", item.dataset.text);
  });
  form.addEventListener("dragend", () => {
    if (dragged) dragged.classList.remove("is-dragging");
    dragged = null;
    for (const list of [pool, answer]) list.classList.remove("is-drop-target");
  });

  function dropBefore(list, y) {
    for (const item of list.children) {
      if (item === dragged) continue;
      const box = item.getBoundingClientRect();
      if (y < box.top + box.height / 2) return item;
    }
    return null;
  }

  for (const list of [pool, answer]) {
    list.addEventListener("dragover", (event) => {
      if (!dragged) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      list.classList.add("is-drop-target");
    });
    list.addEventListener("dragleave", (event) => {
      if (!list.contains(event.relatedTarget)) list.classList.remove("is-drop-target");
    });
    list.addEventListener("drop", (event) => {
      if (!dragged) return;
      event.preventDefault();
      list.classList.remove("is-drop-target");
      const item = dragged;
      if (list === answer) {
        answer.insertBefore(item, dropBefore(answer, event.clientY));
        const position = chosen().indexOf(item) + 1;
        say("Строка " + lineName(item) + " теперь " + position + "-я.");
      } else if (item.parentElement !== pool) {
        returnToPool(item);
        say("Строка " + lineName(item) + " убрана из программы.");
      }
      sync();
    });
  }

  if (reset) {
    reset.addEventListener("click", () => {
      if (!window.confirm("Вернуть все строки обратно и начать заново?")) return;
      for (const item of chosen()) returnToPool(item);
      sync();
      say("Все строки возвращены.");
      const first = pool.firstElementChild;
      if (first) focusButton(first, "add");
    });
  }

  const saved = load(key);
  if (saved) {
    for (const id of saved) {
      const item = byId.get(id);
      if (item && item.parentElement === pool) answer.append(item);
    }
  }
  sync();
}
