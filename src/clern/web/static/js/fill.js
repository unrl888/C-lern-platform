// Fill in the blanks: inputs grow with their text, and the answers are kept in
// localStorage per task and task version.

const SAVE_DELAY_MS = 400;
const MIN_SIZE = 6;
const MAX_SIZE = 60;

function load(key) {
  try {
    const value = JSON.parse(window.localStorage.getItem(key) || "null");
    return value && typeof value === "object" ? value : null;
  } catch {
    return null;
  }
}

function store(key, values) {
  try {
    if (Object.keys(values).length) window.localStorage.setItem(key, JSON.stringify(values));
    else window.localStorage.removeItem(key);
  } catch {
    // Storage full or disabled: the answers still post; they are just not kept.
  }
}

function fit(input) {
  input.size = Math.min(MAX_SIZE, Math.max(MIN_SIZE, input.value.length + 1));
}

export function mount(form) {
  const key = form.dataset.storageKey;
  const blanks = [...form.querySelectorAll("input[data-blank]")];
  const reset = form.querySelector("[data-reset-fill]");
  const status = form.querySelector("[data-editor-status]");

  function values() {
    const result = {};
    for (const input of blanks) if (input.value) result[input.dataset.blank] = input.value;
    return result;
  }

  let timer = 0;
  function save() {
    window.clearTimeout(timer);
    timer = 0;
    const current = values();
    store(key, current);
    if (reset) reset.hidden = Object.keys(current).length === 0;
  }

  const saved = load(key);
  let restored = false;
  for (const input of blanks) {
    const value = saved ? saved[input.dataset.blank] : undefined;
    if (typeof value === "string" && value) {
      input.value = value;
      restored = true;
    }
    fit(input);
    input.addEventListener("input", () => {
      fit(input);
      window.clearTimeout(timer);
      timer = window.setTimeout(save, SAVE_DELAY_MS);
    });
  }
  window.addEventListener("pagehide", () => {
    if (timer) save();
  });

  if (restored && status) status.textContent = "Восстановлены ваши ответы из этого браузера.";
  if (reset) {
    reset.hidden = !restored;
    reset.addEventListener("click", () => {
      if (!window.confirm("Очистить все пропуски?")) return;
      for (const input of blanks) {
        input.value = "";
        fit(input);
      }
      save();
      if (status) status.textContent = "Пропуски очищены.";
      if (blanks.length) blanks[0].focus();
    });
  }
}
