import { basicSetup } from "codemirror";
import { Compartment, EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { oneDark } from "@codemirror/theme-one-dark";
import { javascript } from "@codemirror/lang-javascript";
import { python } from "@codemirror/lang-python";
import { markdown } from "@codemirror/lang-markdown";
import { html } from "@codemirror/lang-html";
import { css } from "@codemirror/lang-css";
import { json } from "@codemirror/lang-json";
import { classHighlighter, highlightTree } from "@lezer/highlight";

function language(path: string) {
  const ext = path.split(".").pop()?.toLowerCase() || "";
  if (["js","jsx","cjs","mjs","ts","tsx","mts","cts"].includes(ext)) {
    return javascript({typescript: ["ts","tsx","mts","cts"].includes(ext), jsx: ext.endsWith("x")});
  }
  if (["py","pyi","pyw"].includes(ext)) return python();
  if (["md","markdown"].includes(ext)) return markdown();
  if (["htm","html","vue"].includes(ext)) return html();
  if (["css","scss"].includes(ext)) return css();
  if (["json","jsonc"].includes(ext)) return json();
  return null;
}

/** Highlight each side in its own source order, with a plain-text fallback for large patches. */
export function tokensFor(path: string, values: string[]) {
  const text = values.join("\n");
  const lang = text.length <= 250000 && values.length <= 5000 && language(path);
  const spans: {from: number; to: number; token: string}[] = [];
  if (lang) {
    const tree = lang.language.parser.parse(text);
    highlightTree(tree, classHighlighter, (from, to, token) => spans.push({from,to,token}));
  }
  let index = 0, offset = 0;
  return values.map(value => {
    const parts: [string,string][] = [];
    const limit = offset + value.length;
    let pos = offset;
    while (index < spans.length && spans[index].from < limit) {
      const {from,to,token} = spans[index];
      if (from > pos) parts.push(["",text.slice(pos, from)]);
      if (to > pos) parts.push([token,text.slice(Math.max(pos,from),Math.min(limit,to))]);
      pos = Math.max(pos,to);
      if (to > limit) break;
      index++;
    }
    if (pos < limit) parts.push(["",text.slice(pos,limit)]);
    offset = limit + 1;
    return parts;
  });
}

export function createEditor(parent: HTMLElement, path: string, text: string, update: () => void) {
  const lock = new Compartment();
  const light = document.documentElement.dataset.theme === "light" || document.body.dataset.theme === "light";
  const view = new EditorView({
    parent, doc: text,
    extensions: [
      basicSetup, language(path) || [], light ? [] : oneDark, lock.of(EditorState.readOnly.of(false)),
      EditorView.contentAttributes.of({"aria-label": "文件内容", spellcheck: "false"}),
      EditorView.updateListener.of(change => {
        if (change.docChanged || change.selectionSet) update();
      }),
      EditorView.theme({
        "&": {height: "100%", fontSize: "13px", background: light ? "#fff" : "#11151c"},
        ".cm-scroller": {overflow: "auto", fontFamily: "var(--font-mono)", lineHeight: "1.6"},
        ".cm-gutters": {background: light ? "#f6f7fa" : "#171d26"},
      }),
    ],
  });
  const start = view.state.doc;
  return {
    text: () => view.state.doc.toString(),
    revision: () => view.state.doc,
    clean: start,
    readOnly(value: boolean) {
      if (view.state.readOnly !== value) view.dispatch({effects:lock.reconfigure(EditorState.readOnly.of(value))});
    },
    jump(number: number) {
      const line = view.state.doc.line(Math.max(1,Math.min(view.state.doc.lines,Math.trunc(number || 1))));
      view.dispatch({selection:{anchor:line.from,head:line.to},effects:EditorView.scrollIntoView(line.from,{y:"center"})});
      view.focus();
      return line.number;
    },
    cursor() {
      const pos = view.state.selection.main.head;
      const line = view.state.doc.lineAt(pos);
      return `行 ${line.number} · 列 ${pos - line.from + 1}`;
    },
    destroy: () => view.destroy(),
  };
}
