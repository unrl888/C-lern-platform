// The parts of CodeMirror 6 that src/clern/web/static/js/editor.js uses, bundled into one
// ES module by build.mjs. Keep this a list of re-exports: the editor's behaviour lives in
// editor.js, which is served as is (no build step).

export { EditorState, Compartment } from "@codemirror/state";
export {
  EditorView,
  keymap,
  lineNumbers,
  highlightActiveLine,
  highlightActiveLineGutter,
  highlightSpecialChars,
  drawSelection,
  dropCursor,
  placeholder,
} from "@codemirror/view";
export { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
export {
  syntaxHighlighting,
  indentOnInput,
  indentUnit,
  bracketMatching,
} from "@codemirror/language";
export { closeBrackets, closeBracketsKeymap } from "@codemirror/autocomplete";
export { search, searchKeymap, highlightSelectionMatches } from "@codemirror/search";
export { cpp } from "@codemirror/lang-cpp";
export { classHighlighter } from "@lezer/highlight";
