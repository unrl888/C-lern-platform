// clern: the settings page. Its forms work without this script (pick a file, then press
// the button; move the slider, then press «Применить»). With it they are a click shorter:
// a photo is sent as soon as it is chosen, the blur as soon as the slider is let go, and
// the slider's number follows it while it moves.

// Arrow keys move the slider a step at a time: steps that come quickly are sent as one.
const BLUR_DELAY_MS = 350;

function refuse(form, text) {
  let message = form.querySelector(".message");
  if (!message) {
    message = document.createElement("p");
    message.className = "message message--error";
    message.setAttribute("role", "alert");
    form.prepend(message);
  }
  message.textContent = text;
}

function busy(form) {
  form.setAttribute("aria-busy", "true");
  for (const button of form.querySelectorAll("button")) button.disabled = true;
}

for (const form of document.querySelectorAll("form[data-upload]")) {
  const input = form.querySelector('input[type="file"]');
  const pick = form.querySelector("[data-upload-pick]");
  const send = form.querySelector("[data-upload-send]");
  if (!(input instanceof HTMLInputElement) || !pick || !send) continue;
  // One button instead of the browser's file field and a button that sends the file.
  input.classList.add("upload__file--hidden");
  pick.hidden = false;
  send.hidden = true;
  input.addEventListener("change", () => {
    const file = input.files && input.files[0];
    if (!file) return;
    const limit = Number(input.dataset.maxBytes || "0");
    if (limit && file.size > limit) {
      refuse(form, input.dataset.tooLarge || "");
      input.value = "";
      return;
    }
    const label = pick.querySelector("[data-upload-label]");
    if (label) label.textContent = "Загружаю…";
    pick.setAttribute("aria-disabled", "true");
    form.requestSubmit();
    busy(form);
  });
}

for (const form of document.querySelectorAll("form[data-blur]")) {
  const range = form.querySelector('input[type="range"]');
  const output = form.querySelector("output");
  const apply = form.querySelector("[data-blur-apply]");
  if (!(range instanceof HTMLInputElement)) continue;
  if (apply) apply.hidden = true;
  let timer = 0;
  range.addEventListener("input", () => {
    if (output) output.textContent = range.value;
  });
  range.addEventListener("change", () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      form.requestSubmit();
      busy(form);
    }, BLUR_DELAY_MS);
  });
}
