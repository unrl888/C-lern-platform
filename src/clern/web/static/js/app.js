// clern: the page script. Plain ES module, loaded on every page.
//
// The pages work without it (forms post and redirect); this adds the small comforts:
// local times, buttons that stay disabled while a request is in flight, Ctrl/Cmd+Enter,
// messages for failed requests, and the editors, which are loaded only where needed.

const RETRY_LIMIT = 20;

function modules() {
  const meta = document.querySelector('meta[name="clern-modules"]');
  return meta ? JSON.parse(meta.content) : {};
}

// -- Local times ------------------------------------------------------------------------

const dateTime = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric",
  month: "long",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});
const dateTimeThisYear = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric",
  month: "long",
  hour: "2-digit",
  minute: "2-digit",
});

function localTimes(root) {
  const thisYear = new Date().getFullYear();
  for (const node of root.querySelectorAll("time[data-local]")) {
    if (node.dataset.localDone) continue;
    const moment = new Date(node.getAttribute("datetime"));
    if (Number.isNaN(moment.getTime())) continue;
    node.title = node.textContent;
    const format = moment.getFullYear() === thisYear ? dateTimeThisYear : dateTime;
    node.textContent = format.format(moment);
    node.dataset.localDone = "1";
  }
}

// -- Requests in flight -----------------------------------------------------------------

function busyGroup(element) {
  if (!(element instanceof Element)) return null;
  // A pending result asking for itself is not the user's request: the buttons stay usable.
  if (element.closest("[data-pending]")) return null;
  return element.closest("[data-busy-group]");
}

function setBusy(group, busy) {
  group.toggleAttribute("aria-busy", busy);
  for (const button of group.querySelectorAll("button")) {
    if (busy) {
      if (!button.disabled) {
        button.disabled = true;
        button.dataset.busyDisabled = "1";
      }
    } else if (button.dataset.busyDisabled) {
      button.disabled = false;
      delete button.dataset.busyDisabled;
    }
  }
}

document.addEventListener("htmx:beforeRequest", (event) => {
  const group = busyGroup(event.detail.elt);
  if (group) setBusy(group, true);
});

document.addEventListener("htmx:afterRequest", (event) => {
  const group = busyGroup(event.detail.elt);
  if (group) setBusy(group, false);
});

// -- Failed requests --------------------------------------------------------------------
//
// Refusals (4xx) come back as a message fragment and are swapped in by htmx. Here are the
// rest: a server error or no connection. A pending result asks again a little later.

function showProblem(target, text) {
  if (!target) return;
  const message = document.createElement("p");
  message.className = "message message--error";
  message.setAttribute("role", "alert");
  message.textContent = text;
  target.replaceChildren(message);
}

function retryPending(element, text) {
  const tries = Number(element.dataset.tries || "0") + 1;
  element.dataset.tries = String(tries);
  const state = element.querySelector(".result__state");
  if (tries > RETRY_LIMIT) {
    element.removeAttribute("aria-busy");
    if (state) state.textContent = "Не удаётся получить результат. Обновите страницу позже.";
    return;
  }
  if (state) state.textContent = text;
  window.setTimeout(() => window.htmx.trigger(element, "clern-retry"), 3000);
}

function onFailure(event, text) {
  const element = event.detail.elt;
  if (element instanceof Element && element.matches("[data-pending]")) {
    retryPending(element, text + " Пробую ещё раз…");
    return;
  }
  // Panels that refresh themselves in the background keep what they show.
  if (element instanceof Element && (element.id === "attempts" || element.id === "rating")) {
    return;
  }
  showProblem(event.detail.target, text);
}

document.addEventListener("htmx:responseError", (event) => {
  const status = event.detail.xhr ? event.detail.xhr.status : 0;
  if (status >= 400 && status < 500) return; // the message fragment is already shown
  onFailure(event, "Сервер не смог обработать запрос (ошибка " + status + ").");
});

document.addEventListener("htmx:sendError", (event) => {
  onFailure(event, "Нет связи с сервером. Проверьте, что он запущен.");
});

document.addEventListener("htmx:timeout", (event) => {
  onFailure(event, "Сервер слишком долго не отвечает.");
});

// -- After a swap -----------------------------------------------------------------------

document.addEventListener("htmx:load", (event) => {
  localTimes(event.detail.elt.parentElement || document);
});

document.addEventListener("htmx:afterSettle", (event) => {
  const target = event.detail.target;
  if (!(target instanceof Element)) return;
  const scope = target.isConnected ? target : document;
  const focus = scope.querySelector("[data-focus-me]");
  if (focus) {
    focus.removeAttribute("data-focus-me");
    focus.focus({ preventScroll: false });
  }
});

// -- Ctrl/Cmd+Enter -----------------------------------------------------------------------
//
// Inside the code editor the editor handles it (and marks the event as handled).

function primaryAction(from) {
  const form = from instanceof Element ? from.closest("form") : null;
  const scoped = form ? form.querySelector("[data-primary-action]") : null;
  return scoped || document.querySelector("[data-primary-action]");
}

export function submitPrimary(from) {
  const button = primaryAction(from);
  if (button && !button.disabled) button.click();
  return Boolean(button);
}

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) {
    return;
  }
  if (submitPrimary(document.activeElement)) event.preventDefault();
});

// -- Editors ------------------------------------------------------------------------------

async function mountEditors() {
  const urls = modules();
  const jobs = [];
  const code = document.querySelectorAll("textarea[data-editor]");
  if (code.length && urls.editor && urls.codemirror) {
    jobs.push(
      Promise.all([import(urls.codemirror), import(urls.editor)]).then(([cm, editor]) => {
        for (const textarea of code) editor.mount(cm, textarea, submitPrimary);
      }),
    );
  }
  const fill = document.querySelectorAll("form[data-fill]");
  if (fill.length && urls.fill) {
    jobs.push(import(urls.fill).then((module) => fill.forEach(module.mount)));
  }
  const parsons = document.querySelectorAll("form[data-parsons]");
  if (parsons.length && urls.parsons) {
    jobs.push(import(urls.parsons).then((module) => parsons.forEach(module.mount)));
  }
  const results = await Promise.allSettled(jobs);
  for (const result of results) {
    if (result.status === "rejected") {
      console.error("clern: could not start the editor", result.reason);
    }
  }
}

// -- Folded sections ----------------------------------------------------------------------
//
// A link to a folded section (a lesson on the course page) opens it.

function openTarget() {
  const id = decodeURIComponent(window.location.hash.slice(1));
  const target = id ? document.getElementById(id) : null;
  if (target instanceof HTMLDetailsElement) target.open = true;
}

window.addEventListener("hashchange", openTarget);
openTarget();

localTimes(document);
mountEditors();
