// The code editor: CodeMirror 6 over the form's textarea.
//
// The textarea stays in the form (hidden) and always holds the editor's text, so the form
// posts as it would without JavaScript. The text is kept in localStorage per task and
// task version until it is back to the starter code.

const SAVE_DELAY_MS = 400;

// Russian for the strings CodeMirror shows (search panel, screen-reader announcements).
const PHRASES = {
  "Go to line": "Перейти к строке",
  go: "перейти",
  Find: "Найти",
  Replace: "Заменить",
  next: "следующее",
  previous: "предыдущее",
  all: "все",
  "match case": "с учётом регистра",
  "by word": "слово целиком",
  regexp: "регулярное выражение",
  replace: "заменить",
  "replace all": "заменить все",
  close: "закрыть",
  "current match": "текущее совпадение",
  "replaced $ matches": "заменено совпадений: $",
  "replaced match on line $": "заменено совпадение в строке $",
  "on line": "в строке",
  "Control character": "Управляющий символ",
  "Selection deleted": "Выделение удалено",
  "Folded lines": "Свёрнутые строки",
  "Unfolded lines": "Развёрнутые строки",
};

const HELP =
  "Tab делает отступ. Чтобы уйти из редактора клавишей Tab, сначала нажмите Esc.";

function storage(key) {
  return {
    load() {
      try {
        return window.localStorage.getItem(key);
      } catch {
        return null;
      }
    },
    save(text) {
      try {
        window.localStorage.setItem(key, text);
      } catch {
        // Storage full or disabled: the code still posts; it is just not kept.
      }
    },
    clear() {
      try {
        window.localStorage.removeItem(key);
      } catch {
        // As above.
      }
    },
  };
}

function theme(cm) {
  return cm.EditorView.theme({
    "&": {
      color: "var(--code-fg)",
      backgroundColor: "transparent",
      fontSize: "0.8125rem",
    },
    "&.cm-focused": { outline: "none" },
    ".cm-scroller": { fontFamily: "var(--font-mono)", lineHeight: "1.7" },
    ".cm-content, .cm-gutter": { minHeight: "22rem" },
    ".cm-content": { caretColor: "var(--fg)", padding: "0.5rem 0" },
    ".cm-cursor, .cm-dropCursor": { borderLeftColor: "var(--fg)" },
    ".cm-gutters": {
      backgroundColor: "transparent",
      color: "var(--code-gutter)",
      border: "none",
    },
    ".cm-lineNumbers .cm-gutterElement": { padding: "0 1.1rem 0 1rem" },
    ".cm-activeLine": { backgroundColor: "var(--hover)" },
    ".cm-activeLineGutter": { backgroundColor: "var(--hover)", color: "var(--fg-soft)" },
    "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground, .cm-content ::selection":
      { backgroundColor: "var(--selection)" },
    "&.cm-focused .cm-matchingBracket": {
      backgroundColor: "var(--accent-soft)",
      outline: "1px solid var(--accent)",
    },
    "&.cm-focused .cm-nonmatchingBracket": { backgroundColor: "var(--bad-soft)" },
    ".cm-selectionMatch": { backgroundColor: "var(--accent-soft)" },
    ".cm-searchMatch": { backgroundColor: "var(--code-mark)", outline: "1px solid var(--warn)" },
    ".cm-searchMatch.cm-searchMatch-selected": { backgroundColor: "var(--selection)" },
    ".cm-panels": { backgroundColor: "var(--surface-2)", color: "var(--fg)" },
    ".cm-panels.cm-panels-top": { borderBottom: "1px solid var(--border)" },
    ".cm-panel input, .cm-panel button, .cm-panel label": { fontFamily: "var(--font-sans)" },
    ".cm-textfield": {
      backgroundColor: "var(--surface)",
      color: "var(--fg)",
      border: "1px solid var(--border-strong)",
      borderRadius: "4px",
    },
    ".cm-button": {
      backgroundImage: "none",
      backgroundColor: "var(--surface)",
      color: "var(--fg)",
      border: "1px solid var(--border-strong)",
      borderRadius: "4px",
    },
  });
}

// Typing over a selection makes Chrome's own editing merge the selected lines, and it copies
// the highlighting colours onto the new line elements as inline `style` attributes. The
// Content Security Policy blocks those (CodeMirror redraws the lines from its state anyway)
// but reports a violation each time. So text typed over a selection is inserted here,
// through CodeMirror, as it would be without a selection.
function typeOverSelection(cm) {
  return cm.EditorView.domEventHandlers({
    beforeinput(event, view) {
      if (event.inputType !== "insertText" || typeof event.data !== "string") return false;
      if (event.isComposing || view.composing) return false;
      if (view.state.selection.ranges.every((range) => range.empty)) return false;
      event.preventDefault();
      const { from, to } = view.state.selection.main;
      const insert = () =>
        view.state.update(view.state.replaceSelection(event.data), {
          scrollIntoView: true,
          userEvent: "input.type",
        });
      const handlers = view.state.facet(cm.EditorView.inputHandler);
      if (!handlers.some((handler) => handler(view, from, to, event.data, insert))) {
        view.dispatch(insert());
      }
      return true;
    },
  });
}

export function mount(cm, textarea, submit) {
  const form = textarea.form;
  const starter = textarea.defaultValue;
  const store = storage(textarea.dataset.storageKey);
  const status = form.querySelector("[data-editor-status]");
  const reset = form.querySelector("[data-reset-code]");
  const draft = form.querySelector("[data-editor-draft]");
  const position = form.querySelector("[data-editor-position]");
  const label = document.getElementById(textarea.id + "-label");
  const nonceMeta = document.querySelector('meta[name="clern-style-nonce"]');
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const darkness = new cm.Compartment();

  const saved = store.load();
  const restored = saved !== null && saved !== starter;
  const initial = restored ? saved : starter;
  textarea.value = initial;

  let timer = 0;
  function save(text) {
    window.clearTimeout(timer);
    timer = 0;
    if (text === starter) store.clear();
    else store.save(text);
    if (reset) reset.hidden = text === starter;
    if (draft) draft.hidden = text === starter;
  }

  function showPosition(state) {
    if (!position) return;
    const head = state.selection.main.head;
    const line = state.doc.lineAt(head);
    position.textContent = `Стр ${line.number}, стлб ${head - line.from + 1} · `;
  }

  const extensions = [
    cm.lineNumbers(),
    cm.highlightActiveLineGutter(),
    cm.highlightSpecialChars(),
    cm.history(),
    cm.drawSelection(),
    cm.dropCursor(),
    cm.indentOnInput(),
    cm.syntaxHighlighting(cm.classHighlighter),
    cm.bracketMatching(),
    cm.closeBrackets(),
    cm.highlightActiveLine(),
    cm.highlightSelectionMatches(),
    cm.search({ top: true }),
    cm.EditorState.tabSize.of(4),
    cm.indentUnit.of("    "),
    cm.cpp(),
    cm.keymap.of([
      { key: "Mod-Enter", run: () => submit(textarea), preventDefault: true },
      ...cm.closeBracketsKeymap,
      ...cm.defaultKeymap,
      ...cm.searchKeymap,
      ...cm.historyKeymap,
      cm.indentWithTab,
    ]),
    cm.EditorState.phrases.of(PHRASES),
    typeOverSelection(cm),
    theme(cm),
    darkness.of(cm.EditorView.darkTheme.of(dark.matches)),
    cm.EditorView.contentAttributes.of({
      "aria-labelledby": label ? label.id : "",
      "aria-describedby": status && status.id ? status.id : "",
    }),
    cm.EditorView.updateListener.of((update) => {
      if (update.selectionSet || update.docChanged) showPosition(update.state);
      if (!update.docChanged) return;
      const text = update.state.doc.toString();
      textarea.value = text;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => save(text), SAVE_DELAY_MS);
    }),
  ];
  if (nonceMeta) extensions.push(cm.EditorView.cspNonce.of(nonceMeta.content));

  const shell = document.createElement("div");
  shell.className = "editor-shell";
  textarea.before(shell);
  textarea.hidden = true;
  const view = new cm.EditorView({
    state: cm.EditorState.create({ doc: initial, extensions }),
    parent: shell,
  });

  dark.addEventListener("change", (event) => {
    view.dispatch({ effects: darkness.reconfigure(cm.EditorView.darkTheme.of(event.matches)) });
  });

  // Save before the page goes away, even inside the debounce window.
  window.addEventListener("pagehide", () => {
    if (timer) save(view.state.doc.toString());
  });

  if (label) label.addEventListener("click", () => view.focus());

  if (status) {
    status.textContent = restored
      ? "Восстановлен ваш код, сохранённый в этом браузере. " + HELP
      : HELP;
  }
  showPosition(view.state);
  if (draft) draft.hidden = !restored;
  if (reset) {
    reset.hidden = !restored;
    reset.addEventListener("click", () => {
      if (!window.confirm("Вернуть исходный код задачи? Ваш текущий код пропадёт.")) return;
      view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: starter } });
      save(starter);
      if (status) status.textContent = "Вернули исходный код. " + HELP;
      view.focus();
    });
  }
  return view;
}
